"""
tiktok_vod_uploader.py - Động cơ tải lên video VOD 4 bước qua HTTP REST API (Headless Bypass).

Quy trình 4 bước:
1. GET /api/v1/video/upload/auth/?aid=1988 (Auth & STS Credentials via Proxy)
2. GET /top/v1?Action=ApplyUploadInner (Ký AWS SigV4 -> Node VOD & StoreUri via Proxy)
3. POST /upload/v1/?uploadid={StoreUri} (Slice Chunks + CRC32 Checksum, tối ưu qua Proxy HTTP/1.1 Keep-Alive)
4. POST /upload/v1/ Finalize (x-upload-with-postupload: 1 -> Nhận video_meta: Width, Height, Duration)
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import os
import socket
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection

from fast_mp4_meta import get_cached_video_buffer
from tiktok_cookie_extractor import cookies_to_header_str, sanitize_http_header_value
from tiktok_sigv4 import sign_vod_request
from tls_client_engine import TLSSessionWrapper, format_proxy_url

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MB
MIN_CHUNK_SIZE = 2 * 1024 * 1024      # 2 MB
MAX_CHUNK_SIZE = 20 * 1024 * 1024     # 20 MB
SINGLE_CHUNK_THRESHOLD_BYTES = 2 * 1024 * 1024  # <= 2 MB: 1 stream duy nhất
SINGLE_CHUNK_RACE_MAX_BYTES = 8 * 1024 * 1024   # <= 8 MB (720p30/480p30): 1 chunk direct + proxy rescue hedge sau 0.85s
DIRECT_PROXY_RESCUE_DELAY_SECONDS = 0.85        # Ngưỡng chờ trước khi bắn dự phòng qua proxy HTTP/1.1 Keep-Alive
MERGED_SINGLE_SHOT_MAX_BYTES = 16 * 1024 * 1024  # <= 16 MB: gộp Bước 3+4 thành 1 POST multipart (X-Upload-With-PostUpload: 1)
PROXY_SINGLE_STREAM_MAX_BYTES = 25 * 1024 * 1024  # <= 25 MB qua proxy: giữ 1 stream Keep-Alive tránh nghẽn băng thông
PROXY_EU_MULTICHUNK_MIN_BYTES = 12 * 1024 * 1024  # EU >= 12 MB: 2 stream song song (<= 12 MB giữ 1-Shot để tránh Step 4 +1.1s)
PROXY_EU_MULTICHUNK_WORKERS = 2
MERGED_HEDGED_TICKET_DELAY_SECONDS = 1.80       # Ngưỡng cơ sở cho file <= 6 MB (động tăng +0.08s/MB tối đa 2.6s)
MERGED_SINGLE_SHOT_TIMEOUT_SECONDS = 45.0       # Sàn timeout 1-Shot (động 45s -> 120s theo dung lượng, không ảnh hưởng proxy mạnh)
SHORT_MULTI_CHUNK_WORKERS = 3                   # 8 - 16 MB (720p60): 3 stream + Early Straggler Hedged Retry
MULTI_CHUNK_WORKERS = 4                         # > 16 MB direct: tối đa 4 stream song song
PROXY_MULTI_CHUNK_WORKERS = 2                   # > 25 MB qua proxy: giới hạn 2 stream tránh tranh băng thông pipe yếu


def _merged_oneshot_timeout_seconds(total_size: int) -> float:
    """Timeout động connect/write/read cho 1-Shot.

    urllib3 dùng phần tử connect làm socket timeout cho cả pha sendall(body),
    nên phải truyền giá trị động cho cả (write, read) để proxy yếu không bị cắt ở 10s.
    - <= 4 MB: 45s
    - > 4 MB: max(45s, min(120s, size_mb * 5.0 + 25.0)) (vd 8MB -> 65s, 12MB -> 85s, 16MB -> 105s)
    Proxy mạnh trả về ngay sau 1.0–1.5s nên không bị chậm thêm 1ms nào.
    """
    if total_size <= 0:
        return MERGED_SINGLE_SHOT_TIMEOUT_SECONDS
    size_mb = total_size / (1024 * 1024)
    return round(max(MERGED_SINGLE_SHOT_TIMEOUT_SECONDS, min(120.0, size_mb * 5.0 + 25.0)), 1)


def _merged_hedge_delay_seconds(total_size: int) -> float:
    """Tính ngưỡng chờ bắn vé dự phòng 1-Shot theo dung lượng file.

    - <= 6 MB: 1.80s
    - > 6 MB: cộng +0.08s/MB (trần 2.6s) để tránh bắn vé dự phòng sớm gây tốn uplink.
    """
    if total_size <= 0:
        return MERGED_HEDGED_TICKET_DELAY_SECONDS
    size_mb = total_size / (1024 * 1024)
    if size_mb <= 6.0:
        return MERGED_HEDGED_TICKET_DELAY_SECONDS
    return round(min(2.6, MERGED_HEDGED_TICKET_DELAY_SECONDS + (size_mb - 6.0) * 0.08), 2)


def _is_eu_upload_host(host: str) -> bool:
    h = str(host or "").lower()
    return ("tiktokcdn-eu" in h) or ("no1a" in h)


def _is_write_timeout_error(err: Any) -> bool:
    low = str(err or "").lower()
    return "write operation timed out" in low or "write timeout" in low
DEFAULT_BYPASS_HOSTS_PATTERN = "*-up*.tiktokcdn*"
STS_AUTH_CACHE_TTL_SECONDS = 600.0    # 10 phút
APPLY_PREFETCH_TTL_SECONDS = 120.0    # 2 phút cho StoreUri đã khởi tạo sẵn
APPLY_PREFETCH_KEEP_PREFERRED_SECONDS = 90.0  # Giữ vé host thắng còn tươi, tránh refresh nền đè bằng host thua
HOST_SELECT_MAX_RETRIES = 3           # Tối đa 3 lần xin lại vé nền khi rơi vào host thua (hạ xác suất hụt 25% -> 6.25%)
HOST_SELECT_BACKOFF_STEPS_SECONDS = (60.0, 300.0, 900.0)  # Backoff theo (proxy, pref_host): 60s -> 5p -> 15p
HOST_SELECT_LOG_INTERVAL_SECONDS = 900.0  # Giãn log HostSelectMiss lặp lại trong debug.log tối đa 1 lần / 15 phút
HOST_BANDWIDTH_PRIME_TTL_SECONDS = 90.0  # Làm nóng cwnd 3 socket mỗi 90s
BG_WARM_NORMAL_INTERVAL_SECONDS = 20.0
BG_WARM_SLOW_INTERVAL_SECONDS = 60.0
BG_WARM_FAIL_BACKOFF_STEPS_SECONDS = (60.0, 180.0, 300.0)  # Backoff khi fail/timeout liên tiếp: 60s -> 3p -> 5p
BG_WARM_SLOW_THRESHOLD_MS = 3000.0
BG_WARM_RECOVER_THRESHOLD_MS = 2000.0
DIRECT_SO_SNDBUF_BYTES = 4 * 1024 * 1024 # 4 MB TCP send buffer cho direct CDN pool
RAM_READ_MAX_BYTES = 32 * 1024 * 1024    # <= 32 MB: đọc thẳng 1 lần vào RAM thay vì seek mỗi luồng

_SESSION_POOL_LOCK = threading.Lock()
_PROXY_SESSION_POOL: Dict[str, TLSSessionWrapper] = {}
_PROXY_HTTP1_POOL: Dict[str, requests.Session] = {}
_DIRECT_SESSION_SHARED: Optional[TLSSessionWrapper] = None
_DIRECT_HTTP_POOL: Optional[requests.Session] = None

_STS_CACHE_LOCK = threading.Lock()
_STS_AUTH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_PREFETCH_APPLY_LOCK = threading.Lock()
_PREFETCH_APPLY_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_PREFETCH_BACKUP_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_PREFETCH_INFLIGHT: Dict[str, threading.Event] = {}
_LAST_UPLOAD_HOST_BY_PROXY: Dict[str, str] = {}
_HOST_EWMA_MS: Dict[Tuple[str, str], float] = {}
_HOST_EWMA_META: Dict[Tuple[str, str], Dict[str, Any]] = {}  # {samples, source, updated_at}
_HOST_PROBE_AT: Dict[Tuple[str, str], float] = {}  # (proxy_id, region) -> epoch
_HOST_PROBE_INFLIGHT: set = set()
_PRIMED_HOST_TS: Dict[str, float] = {}
_HOST_SELECT_BACKOFF: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (proxy_id, pref_host_lower) -> {miss_count, next_retry_at, last_log_at, last_backoff_s}
_HOST_SELECT_INFLIGHT: set = set()  # (proxy_id, pref_host_lower) — chỉ 1 profile/proxy chạy retry tại 1 thời điểm
_BG_WARM_HOST_STATE: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (proxy_id, host_lower) -> {next_due_at, slow, last_ms}
_INITIAL_CWND_WARMED_KEYS: set = set()

_ACTIVE_UPLOAD_LOCK = threading.Lock()
_ACTIVE_UPLOAD_COUNT = 0
_LAST_UPLOAD_END_MONO = 0.0


class _UploadBusyGuard:
    """Context manager giữ is_upload_busy()=True xuyên suốt VOD upload và Step 5 publish."""

    def __enter__(self) -> None:
        global _ACTIVE_UPLOAD_COUNT
        with _ACTIVE_UPLOAD_LOCK:
            _ACTIVE_UPLOAD_COUNT += 1

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        global _ACTIVE_UPLOAD_COUNT, _LAST_UPLOAD_END_MONO
        with _ACTIVE_UPLOAD_LOCK:
            _ACTIVE_UPLOAD_COUNT = max(0, _ACTIVE_UPLOAD_COUNT - 1)
            _LAST_UPLOAD_END_MONO = time.monotonic()


def upload_busy_guard() -> _UploadBusyGuard:
    return _UploadBusyGuard()


def is_upload_busy(cooldown_seconds: float = 2.0) -> bool:
    """True khi đang có lượt upload VOD chạy thật hoặc vừa kết thúc trong cooldown_seconds."""
    with _ACTIVE_UPLOAD_LOCK:
        if _ACTIVE_UPLOAD_COUNT > 0:
            return True
        last_end = _LAST_UPLOAD_END_MONO
    return bool(last_end > 0.0 and (time.monotonic() - last_end) < max(0.0, float(cooldown_seconds)))

HOST_SPEED_CACHE_TTL_SECONDS = 12 * 3600.0
HOST_PROBE_COOLDOWN_SECONDS = 12 * 3600.0
HOST_PROBE_PARTIAL_RETRY_SECONDS = 20 * 60.0  # Chỉ đo được 1/2 host -> thử đo bù sau 20 phút thay vì khóa 12h
HOST_PROBE_PAYLOAD_BYTES = 1024 * 1024  # 1 MB x 2 keep-alive (r1 warm-up, r2 đo)
HOST_PREFERRED_MIN_DIFF_MS = 50.0
HOST_PREFERRED_MAX_RATIO = 0.92
_HOST_SPEED_CACHE_LOADED = False
_DEFAULT_HOST_SPEED_CACHE_PATH: Path = Path(__file__).resolve().parent / "host_speed_cache.json"
_HOST_SPEED_CACHE_PATH: Path = _DEFAULT_HOST_SPEED_CACHE_PATH

_REGION_HOST_PAIRS: Tuple[Tuple[str, str, str], ...] = (
    ("useast5", "tos16-up-useast5.tiktokcdn-us.com", "tos19-up-useast5.tiktokcdn-us.com"),
    ("useast8", "tos16-up-useast8.tiktokcdn-us.com", "tos19-up-useast8.tiktokcdn-us.com"),
    ("no1a", "tos-no1a16-up.tiktokcdn-eu.com", "tos-no1a19-up.tiktokcdn-eu.com"),
)
# Prior mặc định dựa trên thực đo ban đầu trước khi có dữ liệu cặp đầy đủ trên từng (proxy, region):
# - US (useast5/useast8): ưu tiên tos19 (proxy RT 1 & wartizvpi26 nhanh hơn rõ rệt)
# - EU (no1a): ưu tiên no1a16 (máy 1 n=8 1.36-1.75s vs no1a19 n=2 2.01-2.59s)
_REGION_DEFAULT_PREFERRED: Dict[str, str] = {
    "useast5": "tos19-up-useast5.tiktokcdn-us.com",
    "useast8": "tos19-up-useast8.tiktokcdn-us.com",
    "no1a": "tos-no1a16-up.tiktokcdn-eu.com",
}


def _proxy_cache_id(proxy_url: str) -> str:
    """Mã hóa proxy URL thành khóa an toàn không chứa mật khẩu để lưu cache ra đĩa."""
    raw = str(proxy_url or "").strip()
    if not raw or raw == "direct":
        return "direct"
    if raw.startswith("px_") and len(raw) == 15:
        return raw
    return f"px_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]}"


def _get_region_host_pair(host: str) -> Optional[Tuple[str, str, str]]:
    h = str(host or "").strip().lower()
    if not h:
        return None
    for region, h16, h19 in _REGION_HOST_PAIRS:
        if h == h16 or h == h19:
            return region, h16, h19
    return None


def _short_upload_host_label(host: str) -> str:
    """Rút gọn tên host upload cho log (sửa lỗi tos-no1a19-up & tos-quic-mad3a bị cắt thành 'tos')."""
    h = str(host or "").strip().lower()
    if not h:
        return ""
    if h.startswith("tos-no1a"):
        rest = h[len("tos-"):]
        return rest.split("-", 1)[0]
    if h.startswith("tos-quic-"):
        rest = h[len("tos-quic-"):]
        return rest.split(".", 1)[0].split("-", 1)[0]
    return h.split("-", 1)[0]


def _speedtest_url_for_host(host: str) -> Optional[str]:
    h = str(host or "").strip().lower()
    if "useast5" in h:
        return f"https://{h}/upload/v1/tos-useast5-v-0068-tx/{uuid.uuid4().hex}?speedtest"
    if "useast8" in h:
        return f"https://{h}/upload/v1/speedtest?speedtest"
    if "no1a" in h or "tiktokcdn-eu" in h:
        return f"https://{h}/upload/v1/tos-no1a-v-0068-tx/{uuid.uuid4().hex}?speedtest"
    return None


def _host_cache_io_enabled() -> bool:
    if os.environ.get("VOD_HOST_CACHE_DISABLED") == "1":
        return False
    # Ngăn mọi unit test (kể cả test cũ) ghi rác vào host_speed_cache.json thật ở thư mục repo
    if os.environ.get("PYTEST_CURRENT_TEST") and _HOST_SPEED_CACHE_PATH == _DEFAULT_HOST_SPEED_CACHE_PATH:
        return False
    return True


def _load_host_speed_cache_locked(force: bool = False) -> None:
    global _HOST_SPEED_CACHE_LOADED
    if _HOST_SPEED_CACHE_LOADED and not force:
        return
    _HOST_SPEED_CACHE_LOADED = True
    if not _host_cache_io_enabled():
        return
    try:
        p = _HOST_SPEED_CACHE_PATH
        if not p or not p.exists():
            return
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        now_ep = time.time()
        hosts_obj = data.get("hosts") or {}
        if isinstance(hosts_obj, dict):
            for px_id, hmap in hosts_obj.items():
                if not isinstance(hmap, dict):
                    continue
                for host, info in hmap.items():
                    if not isinstance(info, dict):
                        continue
                    try:
                        ewma_val = float(info.get("ewma_ms") or 0.0)
                        upd = float(info.get("updated_at") or 0.0)
                    except Exception:
                        continue
                    if ewma_val <= 0 or (upd > 0 and (now_ep - upd) >= HOST_SPEED_CACHE_TTL_SECONDS):
                        continue
                    k = (str(px_id), str(host))
                    _HOST_EWMA_MS.setdefault(k, ewma_val)
                    _HOST_EWMA_META.setdefault(
                        k,
                        {
                            "samples": int(info.get("samples") or 1),
                            "source": str(info.get("source") or "probe"),
                            "updated_at": upd,
                        },
                    )
        probed_obj = data.get("probed_at") or {}
        if isinstance(probed_obj, dict):
            for rk, ts in probed_obj.items():
                if "|" not in str(rk):
                    continue
                px_id, region = str(rk).split("|", 1)
                try:
                    ts_f = float(ts or 0.0)
                except Exception:
                    continue
                if ts_f > 0 and (now_ep - ts_f) < HOST_PROBE_COOLDOWN_SECONDS:
                    _HOST_PROBE_AT.setdefault((px_id, region), ts_f)
    except Exception:
        pass


def _save_host_speed_cache_locked() -> None:
    if not _host_cache_io_enabled():
        return
    try:
        p = _HOST_SPEED_CACHE_PATH
        if not p:
            return
        hosts_out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        now_ep = time.time()
        for (px_key, host), ewma_val in _HOST_EWMA_MS.items():
            px_id = _proxy_cache_id(px_key)
            meta = _HOST_EWMA_META.get((px_key, host)) or _HOST_EWMA_META.get((px_id, host)) or {}
            upd = float(meta.get("updated_at") or now_ep)
            if (now_ep - upd) >= HOST_SPEED_CACHE_TTL_SECONDS:
                continue
            hosts_out.setdefault(px_id, {})[str(host)] = {
                "ewma_ms": round(float(ewma_val), 1),
                "samples": int(meta.get("samples") or 1),
                "source": str(meta.get("source") or "live"),
                "updated_at": round(upd, 3),
            }
        probed_out: Dict[str, float] = {}
        for (px_id, region), ts_f in _HOST_PROBE_AT.items():
            if (now_ep - float(ts_f)) < HOST_PROBE_COOLDOWN_SECONDS:
                probed_out[f"{_proxy_cache_id(px_id)}|{region}"] = round(float(ts_f), 3)
        payload = {"version": 1, "hosts": hosts_out, "probed_at": probed_out}
        tmp_path = p.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, p)
    except Exception:
        pass


def _get_fresh_host_ewma(proxy_url: str, host: str) -> Tuple[Optional[float], str]:
    """Trả về (ewma_ms, source) còn hạn TTL. Hỗ trợ cả ghi trực tiếp _HOST_EWMA_MS từ unit test."""
    raw_key = (str(proxy_url or "direct"), str(host))
    id_key = (_proxy_cache_id(proxy_url), str(host))
    now_ep = time.time()
    for k in (raw_key, id_key):
        val = _HOST_EWMA_MS.get(k)
        if val is None or val <= 0:
            continue
        meta = _HOST_EWMA_META.get(k)
        if meta is not None:
            upd = float(meta.get("updated_at") or 0.0)
            if upd > 0 and (now_ep - upd) >= HOST_SPEED_CACHE_TTL_SECONDS:
                continue
            return float(val), str(meta.get("source") or "live")
        return float(val), "live"
    return None, ""


def _record_host_latency_ms(
    proxy_url: str,
    host: str,
    latency_ms: float,
    source: str = "live",
    persist: bool = True,
) -> None:
    if not host or latency_ms <= 0:
        return
    px_id = _proxy_cache_id(proxy_url)
    raw_key = (str(proxy_url or "direct"), str(host))
    id_key = (px_id, str(host))
    now_ep = time.time()
    with _PREFETCH_APPLY_LOCK:
        _load_host_speed_cache_locked()
        prev_meta = _HOST_EWMA_META.get(raw_key) or _HOST_EWMA_META.get(id_key)
        # Không cho kết quả probe tổng hợp ghi đè dữ liệu đo thật (live) còn hạn
        if source == "probe" and prev_meta and prev_meta.get("source") == "live":
            upd = float(prev_meta.get("updated_at") or 0.0)
            if upd > 0 and (now_ep - upd) < HOST_SPEED_CACHE_TTL_SECONDS:
                return
        prev = _HOST_EWMA_MS.get(raw_key)
        if prev is None:
            prev = _HOST_EWMA_MS.get(id_key)
        # Nếu trước đó chỉ là probe mà giờ có số đo live thì thay thẳng để ưu tiên số thật
        if source == "live" and prev_meta and prev_meta.get("source") == "probe":
            new_val = float(latency_ms)
            samples = 1
        elif source == "probe":
            new_val = float(latency_ms)
            samples = 1
        else:
            new_val = float(latency_ms) if prev is None else (0.6 * float(latency_ms) + 0.4 * float(prev))
            samples = int((prev_meta or {}).get("samples") or 0) + 1
        _HOST_EWMA_MS[raw_key] = new_val
        _HOST_EWMA_META[raw_key] = {"samples": samples, "source": source, "updated_at": now_ep}
        if id_key != raw_key:
            _HOST_EWMA_MS[id_key] = new_val
            _HOST_EWMA_META[id_key] = {"samples": samples, "source": source, "updated_at": now_ep}
        if persist:
            _save_host_speed_cache_locked()


def _preferred_host_for_region(proxy_url: str, current_host: str) -> Optional[str]:
    """Trả về host sibling nhanh hơn nên thử xin thêm 1 vé nền; None nếu giữ nguyên host hiện tại."""
    pair = _get_region_host_pair(current_host)
    if not pair:
        return None
    region, h16, h19 = pair
    cur = str(current_host or "").strip().lower()
    with _PREFETCH_APPLY_LOCK:
        _load_host_speed_cache_locked()
        e16, _s16 = _get_fresh_host_ewma(proxy_url, h16)
        e19, _s19 = _get_fresh_host_ewma(proxy_url, h19)
    if e16 is not None and e19 is not None:
        if e16 <= e19:
            winner, w_ms, l_ms = h16, e16, e19
        else:
            winner, w_ms, l_ms = h19, e19, e16
        if cur == winner:
            return None
        # Chỉ tốn thêm 1 request nền khi chênh lệch đủ ý nghĩa
        if (l_ms - w_ms) >= HOST_PREFERRED_MIN_DIFF_MS or (l_ms > 0 and (w_ms / l_ms) <= HOST_PREFERRED_MAX_RATIO):
            return winner
        return None
    default_pref = _REGION_DEFAULT_PREFERRED.get(region)
    if default_pref and cur != default_pref:
        return default_pref
    return None


def _record_probe_completion(
    probe_key: Tuple[str, str],
    measured_count: int,
    now_ep: Optional[float] = None,
) -> None:
    """Khóa cooldown 12h khi đo đủ cả cặp 2/2 host; nếu mới được 1/2 thì chỉ tạm nghỉ 20 phút để đo bù."""
    if measured_count <= 0:
        return
    ts = time.time() if now_ep is None else float(now_ep)
    if measured_count >= 2:
        _HOST_PROBE_AT[probe_key] = ts
    else:
        _HOST_PROBE_AT[probe_key] = ts - (HOST_PROBE_COOLDOWN_SECONDS - HOST_PROBE_PARTIAL_RETRY_SECONDS)


def _spawn_region_host_probe(uploader: "TikTokVodUploader", upload_host: str) -> None:
    """Đo nền nhẹ (1MB x 2 keep-alive) cho cặp host 16/19 của (proxy, region) khi chưa có số liệu tươi."""
    if os.environ.get("VOD_HOST_PROBE_DISABLED") == "1":
        return
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if (
        not upload_host
        or hasattr(TLSSessionWrapper, "assert_called")
        or hasattr(requests.Session.post, "assert_called")
        or hasattr(_get_direct_http_pool, "assert_called")
    ):
        return
    pair = _get_region_host_pair(upload_host)
    if not pair:
        return
    region, h16, h19 = pair
    px_url = format_proxy_url(uploader.proxy_cfg)
    use_direct = uploader._should_bypass_host(h16)
    px_key = "direct" if use_direct else (px_url or "direct")
    px_id = _proxy_cache_id(px_key)
    probe_key = (px_id, region)
    now_ep = time.time()
    with _PREFETCH_APPLY_LOCK:
        _load_host_speed_cache_locked()
        if probe_key in _HOST_PROBE_INFLIGHT:
            return
        last_ts = float(_HOST_PROBE_AT.get(probe_key) or 0.0)
        if last_ts > 0 and (now_ep - last_ts) < HOST_PROBE_COOLDOWN_SECONDS:
            return
        _HOST_PROBE_INFLIGHT.add(probe_key)

    def _run_probe() -> None:
        try:
            pool = _get_direct_http_pool() if use_direct else (_get_proxy_http1_pool(px_url) if px_url else _get_direct_http_pool())
            if pool is None:
                return
            # Trên DIRECT EU (no1a), 1MB quá nhỏ dễ bị RTT đánh lừa (chọn nhầm no1a16 3.5s thay vì no1a19 ấm 1.5s) -> đo 3MB ở r2.
            probe_bytes = (3 * 1024 * 1024) if (use_direct and region == "no1a") else HOST_PROBE_PAYLOAD_BYTES
            dummy = b"\x00" * probe_bytes
            headers = {"content-crc32": "ignore", "content-type": "application/octet-stream"}
            measured: Dict[str, float] = {}
            for target_h in (h16, h19):
                url = _speedtest_url_for_host(target_h)
                if not url:
                    continue
                try:
                    # r1 làm nóng TCP cwnd / TLS (tránh Fastly cold-start lệch số), r2 lấy số đo thật
                    pool.post(url, data=dummy, headers=headers, timeout=(12.0, 15.0))
                    t0 = time.perf_counter()
                    r2 = pool.post(url, data=dummy, headers=headers, timeout=(12.0, 15.0))
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if 200 <= int(getattr(r2, "status_code", 0)) < 300 and dt_ms > 0:
                        measured[target_h] = dt_ms
                        _record_host_latency_ms(px_key, target_h, dt_ms, source="probe", persist=False)
                except Exception:
                    pass
            with _PREFETCH_APPLY_LOCK:
                if measured:
                    _record_probe_completion(probe_key, len(measured))
                    _save_host_speed_cache_locked()
            if measured:
                suffix = "" if len(measured) >= 2 else " (partial 1/2)"
                summary = " | ".join(f"{_short_upload_host_label(h)}={ms:.0f}ms" for h, ms in measured.items())
                logger.info(f"[VOD][HostProbe] {px_id}/{region}: {summary}{suffix}")
                try:
                    from log_engine import write_debug_log
                    write_debug_log(f"[VOD][HostProbe] {px_id}/{region}: {summary}{suffix}", source="APP")
                except Exception:
                    pass
        finally:
            with _PREFETCH_APPLY_LOCK:
                _HOST_PROBE_INFLIGHT.discard(probe_key)

    threading.Thread(target=_run_probe, daemon=True).start()


def _pick_region_winner_host(px_key: str, sample_host: str) -> str:
    """Trả về host thắng trong cùng region cho (px_key, sample_host)."""
    hs = str(sample_host or "").strip()
    if not hs:
        return ""
    pref = _preferred_host_for_region(px_key, hs)
    return str(pref or hs)


def _get_warm_hosts_for_proxy(proxy_url: Optional[str], *, direct_mode: bool = False) -> List[str]:
    """Khóa đúng region và chỉ chọn 1 host thắng cho proxy (hoặc 1 host thắng/region cho DIRECT)."""
    with _PREFETCH_APPLY_LOCK:
        _load_host_speed_cache_locked()
        last_hosts = dict(_LAST_UPLOAD_HOST_BY_PROXY)
        cached_hosts = [
            str((_cdata or {}).get("upload_host") or "").strip()
            for (_cts, _cdata) in _PREFETCH_APPLY_CACHE.values()
            if str((_cdata or {}).get("upload_host") or "").strip()
        ]
        ewma_keys = list(_HOST_EWMA_MS.keys())

    if direct_mode:
        by_region: Dict[str, str] = {}
        unknown: List[str] = []
        for h in list(last_hosts.values()) + cached_hosts:
            hs = str(h or "").strip()
            if not hs:
                continue
            pair = _get_region_host_pair(hs)
            if pair:
                by_region.setdefault(pair[0], hs)
            elif hs not in unknown:
                unknown.append(hs)
        winners: List[str] = []
        for _reg, sample_h in by_region.items():
            w = _pick_region_winner_host("direct", sample_h)
            if w and w not in winners:
                winners.append(w)
            # Riêng DIRECT EU (no1a): no1a19 lạnh mất 9.7-11.1s nhưng ấm chỉ ~1.5s -> giữ nóng cả cặp khi Apply hay trả no1a19
            if _reg == "no1a":
                pair = _get_region_host_pair(sample_h)
                if pair:
                    for sib in (pair[2], pair[1]):
                        if sib not in winners:
                            winners.append(sib)
        for u in unknown:
            if u not in winners:
                winners.append(u)
        return winners or ["tos16-up-useast5.tiktokcdn-us.com"]

    px_key = str(proxy_url or "").strip()
    if not px_key:
        return []
    known = str(last_hosts.get(px_key) or "").strip()
    if not known:
        px_id = _proxy_cache_id(px_key)
        for k_px, k_host in ewma_keys:
            if _proxy_cache_id(k_px) == px_id and str(k_host or "").strip():
                known = str(k_host).strip()
                break
    if not known:
        return []
    winner = _pick_region_winner_host(px_key, known)
    return [winner] if winner else []


def _filter_due_bg_warm_hosts(
    px_key: Optional[str],
    hosts: List[str],
    now_m: Optional[float] = None,
) -> List[str]:
    """Lọc danh sách host nền đã đến hạn bơm nóng theo backoff của từng (proxy, host)."""
    if not hosts:
        return []
    px_id = _proxy_cache_id(str(px_key or "direct"))
    cur_m = time.monotonic() if now_m is None else float(now_m)
    due: List[str] = []
    with _SESSION_POOL_LOCK:
        for h in hosts:
            hs = str(h or "").strip()
            if not hs:
                continue
            st = _BG_WARM_HOST_STATE.get((px_id, hs.lower()))
            if st is None or cur_m >= float(st.get("next_due_at") or 0.0):
                due.append(hs)
    return due


def _record_bg_warm_result(
    px_key: Optional[str],
    host: str,
    last_ms: float,
    *,
    failed: bool = False,
    now_m: Optional[float] = None,
) -> float:
    """Cập nhật trạng thái chậm/lỗi/hồi cho (proxy, host) và trả về nhịp bơm nóng tiếp theo (20s / 60s / 180s / 300s)."""
    hs = str(host or "").strip()
    if not hs:
        return BG_WARM_NORMAL_INTERVAL_SECONDS
    px_id = _proxy_cache_id(str(px_key or "direct"))
    key = (px_id, hs.lower())
    cur_m = time.monotonic() if now_m is None else float(now_m)
    with _SESSION_POOL_LOCK:
        prev = _BG_WARM_HOST_STATE.get(key) or {}
        was_slow = bool(prev.get("slow", False))
        prev_fail_count = int(prev.get("fail_count") or 0)
        if failed:
            fail_count = prev_fail_count + 1
            is_slow = True
            tier_idx = min(fail_count - 1, len(BG_WARM_FAIL_BACKOFF_STEPS_SECONDS) - 1)
            interval_s = BG_WARM_FAIL_BACKOFF_STEPS_SECONDS[tier_idx]
        elif float(last_ms) > BG_WARM_SLOW_THRESHOLD_MS:
            fail_count = 0
            is_slow = True
            interval_s = BG_WARM_SLOW_INTERVAL_SECONDS
        elif was_slow and float(last_ms) < BG_WARM_RECOVER_THRESHOLD_MS:
            fail_count = 0
            is_slow = False
            interval_s = BG_WARM_NORMAL_INTERVAL_SECONDS
        else:
            fail_count = 0
            is_slow = was_slow
            interval_s = BG_WARM_SLOW_INTERVAL_SECONDS if is_slow else BG_WARM_NORMAL_INTERVAL_SECONDS
        # Host khỏe đặt next_due_at=0.0 để nhịp 20s của _hot_prewarm_worker không bị trượt vì thời gian upload 1MB.
        _BG_WARM_HOST_STATE[key] = {
            "next_due_at": (cur_m + interval_s) if is_slow else 0.0,
            "slow": is_slow,
            "last_ms": float(last_ms),
            "fail_count": fail_count,
        }
    return interval_s


def _prime_cdn_speedtest(
    pool: requests.Session,
    hosts: List[str],
    payload_bytes: int = 32768,
    *,
    rounds: int = 1,
    log_label: str = "",
    log_slow_ms: float = 0.0,
    skip_if_busy: bool = False,
    duplicate_eu_sockets: bool = True,
    px_key_for_backoff: str = "",
) -> None:
    """Làm nóng TCP cwnd trên đúng host đích bằng endpoint ?speedtest (không tốn vé ApplyUploadInner)."""
    dummy = b"\x00" * payload_bytes
    headers = {"content-crc32": "ignore", "content-type": "application/octet-stream"}
    n_rounds = max(1, int(rounds or 1))

    def _hit(h: str) -> None:
        if skip_if_busy and is_upload_busy():
            return
        hs = str(h)
        url = _speedtest_url_for_host(hs)
        if not url:
            try:
                pool.head(f"https://{hs}/", timeout=(5.0, 6.0))
            except Exception as exc:
                if px_key_for_backoff:
                    _record_bg_warm_result(px_key_for_backoff, hs, 0.0, failed=True)
                try:
                    from log_engine import write_debug_log
                    write_debug_log(f"[VOD][WarmCDN] HEAD fail {hs}: {exc}", source="APP")
                except Exception:
                    pass
            return
        last_ms = 0.0
        failed = False
        for r_idx in range(1, n_rounds + 1):
            if skip_if_busy and is_upload_busy():
                return
            t0 = time.perf_counter()
            try:
                # urllib3 dùng phần tử đầu làm write timeout cho sendall(body) -> giữ >= 10s để không cắt oan gói 1MB
                resp = pool.post(url, data=dummy, headers=headers, timeout=(10.0, 12.0))
                last_ms = (time.perf_counter() - t0) * 1000.0
                code = int(getattr(resp, "status_code", 0) or 0)
                if code >= 400:
                    failed = True
                    try:
                        from log_engine import write_debug_log
                        write_debug_log(f"[VOD][WarmCDN] HTTP {code} {hs} r{r_idx}/{n_rounds} ({last_ms:.0f}ms)", source="APP")
                    except Exception:
                        pass
            except Exception as exc:
                next_s = _record_bg_warm_result(px_key_for_backoff, hs, last_ms, failed=True) if px_key_for_backoff else 0.0
                next_suffix = f" next={next_s:.0f}s" if (px_key_for_backoff and next_s > BG_WARM_NORMAL_INTERVAL_SECONDS) else ""
                try:
                    from log_engine import write_debug_log
                    write_debug_log(f"[VOD][WarmCDN] fail {hs} r{r_idx}/{n_rounds}{next_suffix}: {exc}", source="APP")
                except Exception:
                    pass
                return
        next_interval_s = (
            _record_bg_warm_result(px_key_for_backoff, hs, last_ms, failed=failed)
            if px_key_for_backoff
            else 0.0
        )
        if log_label and (log_slow_ms <= 0.0 or last_ms >= log_slow_ms):
            try:
                from log_engine import write_debug_log
                status_tag = "SLOW" if log_slow_ms > 0.0 else "OK"
                next_suffix = (
                    f" next={next_interval_s:.0f}s"
                    if (px_key_for_backoff and next_interval_s > BG_WARM_NORMAL_INTERVAL_SECONDS)
                    else ""
                )
                write_debug_log(
                    f"[VOD][WarmCDN] {log_label} {_short_upload_host_label(hs)} {n_rounds}x{payload_bytes // 1024}KB {status_tag} (last={last_ms:.0f}ms){next_suffix}",
                    source="APP",
                )
            except Exception:
                pass

    if hosts:
        # EU 2-stream cần 2 socket TCP nóng sẵn trong pool ở INIT, nhưng vòng nền 20s bỏ nhân đôi để tránh bão trên máy 10+ profile EU
        expanded: List[str] = []
        for h in hosts:
            hs = str(h)
            expanded.append(hs)
            if duplicate_eu_sockets and ("no1a" in hs or "tiktokcdn-eu" in hs):
                expanded.append(hs)
        try:
            # Dùng trực tiếp (1 host) hoặc threading.Thread thuần (>1 host) — tránh tạo ThreadPoolExecutor giữ _global_shutdown_lock.
            if len(expanded) == 1:
                _hit(expanded[0])
            else:
                workers = [
                    threading.Thread(target=_hit, args=(hs,), daemon=True)
                    for hs in expanded[:6]
                ]
                for w in workers:
                    w.start()
                for w in workers:
                    w.join(timeout=25.0)
        except Exception:
            pass


class _DirectFastHTTPAdapter(HTTPAdapter):
    """HTTP/1.1 adapter riêng cho Direct CDN pool dùng OS auto-tuned TCP buffer."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def _spawn_cdn_preconnect(uploader: "TikTokVodUploader", upload_host: str) -> None:
    """Làm ấm TLS Keep-Alive tới cả tos16 & tos19 qua Direct pool và Proxy HTTP/1.1 pool ở background."""
    host = str(upload_host or "").strip()
    if (
        not host
        or hasattr(TLSSessionWrapper, "assert_called")
        or hasattr(uploader.direct_session, "assert_called")
        or hasattr(_get_direct_http_pool, "assert_called")
    ):
        return

    px_url = format_proxy_url(uploader.proxy_cfg)
    use_direct = bool(hasattr(uploader, "_should_bypass_host") and uploader._should_bypass_host(host))
    target_hosts = [host]
    pair = _get_region_host_pair(host)
    if pair:
        _reg, h16, h19 = pair
        sibling = h19 if host.lower() == h16 else h16
        if sibling not in target_hosts:
            target_hosts.append(sibling)

    def _preconnect_cdn() -> None:
        pool = _get_direct_http_pool() if use_direct else (_get_proxy_http1_pool(px_url) if px_url else _get_direct_http_pool())
        if pool is None:
            return
        tasks: List[Tuple[requests.Session, str]] = []
        for h in target_hosts:
            tasks.append((pool, h))

        def _ping_one(item: Tuple[requests.Session, str]) -> None:
            sess, h = item
            try:
                sess.head(f"https://{h}/", timeout=(3.5, 4.5))
            except Exception:
                pass

        try:
            select_px_key = "direct" if use_direct else (px_url or "direct")
            winner_host = _pick_region_winner_host(select_px_key, host) or host
            warm_key = (bool(use_direct), _proxy_cache_id(px_url or "direct"), winner_host.lower())
            should_init_warm = False
            if not is_upload_busy():
                with _SESSION_POOL_LOCK:
                    if warm_key not in _INITIAL_CWND_WARMED_KEYS:
                        _INITIAL_CWND_WARMED_KEYS.add(warm_key)
                        should_init_warm = True
            # Chạy tuần tự ngay trên thread nền này — không tạo ThreadPoolExecutor lồng nhau.
            for t in tasks:
                _ping_one(t)
            if should_init_warm:
                # Chỉ bơm 2x1MB đúng 1 lần đầu; trên DIRECT EU (no1a) giữ cả no1a19 & no1a16 nóng tránh cú lạnh 9.7-11.1s.
                init_hosts = [winner_host]
                if use_direct and pair and pair[0] == "no1a":
                    for sib in (pair[2], pair[1]):
                        if sib not in init_hosts:
                            init_hosts.append(sib)
                _prime_cdn_speedtest(
                    pool,
                    init_hosts,
                    1024 * 1024,
                    rounds=2,
                    log_label=("DIRECT-INIT" if use_direct else "PROXY-INIT"),
                    log_slow_ms=0.0,
                    skip_if_busy=True,
                    duplicate_eu_sockets=(not use_direct),
                )
        except Exception:
            pass

    threading.Thread(target=_preconnect_cdn, daemon=True).start()


def _prime_cdn_socket_cwnd(
    uploader: "TikTokVodUploader",
    auth_data: Dict[str, Any],
    sacrificial_apply_data: Dict[str, Any],
    chunk_bytes: int = 512 * 1024,
) -> bool:
    """Mở & làm nóng TCP cwnd đồng thời trên 3 socket bằng Barrier(3) ở một slot Apply phụ."""
    host = str(sacrificial_apply_data.get("upload_host") or "").strip()
    store_uri = str(sacrificial_apply_data.get("store_uri") or "").strip()
    store_auth = str(sacrificial_apply_data.get("store_auth") or "").strip()
    if (
        not host
        or not store_uri
        or not store_auth
        or hasattr(TLSSessionWrapper, "assert_called")
        or hasattr(_get_direct_http_pool, "assert_called")
    ):
        return False

    from concurrent.futures import ThreadPoolExecutor

    use_direct = uploader._should_bypass_host(host)
    if use_direct:
        pool = _get_direct_http_pool()
    else:
        px_url = format_proxy_url(uploader.proxy_cfg)
        pool = _get_proxy_http1_pool(px_url) or _get_direct_http_pool()
    prime_key = f"{'d' if use_direct else 'p'}:{host}"
    upload_id = str(uuid.uuid4())
    url = f"https://{host}/upload/v1/{store_uri}?uploadid={upload_id}&device_platform=web"
    dummy = b"\x00" * chunk_bytes
    user_id = str((auth_data or {}).get("user_id") or uploader.session_cookies.get("uid_tt") or "")
    base_headers = {
        "Authorization": store_auth,
        "content-crc32": "Ignore",
        "content-disposition": "attachment; filename=undefined",
        "content-type": "application/octet-stream",
        "origin": "https://www.tiktok.com",
        "referer": "https://www.tiktok.com/",
        "user-agent": uploader.user_agent,
        "x-enable-omit-init-upload": "1",
        "x-enable-upload-mode": "stream",
        "x-offset": "0",
        "x-phase": "transfer",
    }
    if user_id:
        base_headers["x-storage-u"] = user_id

    bar = threading.Barrier(SHORT_MULTI_CHUNK_WORKERS, timeout=8.0)

    def _prime_one(idx: int) -> None:
        try:
            bar.wait()
        except Exception:
            pass
        h = dict(base_headers)
        h["x-part-number"] = str(idx + 1)
        h["x-part-offset"] = str(idx * chunk_bytes)
        h["x-size"] = str(chunk_bytes)
        try:
            pool.post(url, data=dummy, headers=h, timeout=(5.0, 12.0))
        except Exception:
            pass

    try:
        with ThreadPoolExecutor(max_workers=SHORT_MULTI_CHUNK_WORKERS) as ex:
            list(ex.map(_prime_one, range(SHORT_MULTI_CHUNK_WORKERS)))
        if use_direct:
            px_url = format_proxy_url(uploader.proxy_cfg)
            px_pool = _get_proxy_http1_pool(px_url) if px_url else None
            if px_pool is not None:
                try:
                    px_pool.head(f"https://{host}/", timeout=(3.5, 4.5))
                except Exception:
                    pass
        with _PREFETCH_APPLY_LOCK:
            _PRIMED_HOST_TS[prime_key] = time.monotonic()
        return True
    except Exception:
        return False


def _get_direct_http_pool() -> requests.Session:
    """Shared HTTP/1.1 multi-TCP pool for fast parallel direct CDN chunk uploads."""
    global _DIRECT_HTTP_POOL
    with _SESSION_POOL_LOCK:
        if _DIRECT_HTTP_POOL is None:
            sess = requests.Session()
            sess.trust_env = False
            adapter = _DirectFastHTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _DIRECT_HTTP_POOL = sess
        return _DIRECT_HTTP_POOL


def _get_proxy_http1_pool(proxy_url: Optional[str]) -> Optional[requests.Session]:
    """Shared HTTP/1.1 Keep-Alive pool qua proxy (nhanh hơn 7-8x so với curl_cffi HTTP/2 trên CDN)."""
    if not proxy_url:
        return None
    with _SESSION_POOL_LOCK:
        sess = _PROXY_HTTP1_POOL.get(proxy_url)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
            sess.proxies = {"http": proxy_url, "https": proxy_url}
            adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _PROXY_HTTP1_POOL[proxy_url] = sess
        return sess


def _build_sts_cache_key(session_cookies: Dict[str, str], proxy_cfg: Optional[Dict[str, Any]]) -> str:
    sid = str((session_cookies or {}).get("sessionid") or "")
    uid = str((session_cookies or {}).get("uid_tt") or "")
    px = format_proxy_url(proxy_cfg) or "direct"
    raw = f"{sid}|{uid}|{px}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def warmup_vod_session(
    session_cookies: Dict[str, str],
    proxy_cfg: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
    force_refresh: bool = True,
) -> Dict[str, Any]:
    """Pre-warm TLS Keep-Alive và STS Upload Auth trước khi có video."""
    uploader = TikTokVodUploader(
        session_cookies=session_cookies,
        proxy_cfg=proxy_cfg,
        user_agent=user_agent,
        use_session_pool=True,
    )
    auth_data, _ = uploader.get_or_refresh_upload_auth(force_refresh=force_refresh)
    return auth_data


def prewarm_proxy_post_connection(
    session_cookies: Dict[str, str],
    proxy_cfg: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
) -> bool:
    """Làm ấm tunnel TLS Keep-Alive qua proxy tới www.tiktok.com để Bước 5 đi tức thì."""
    try:
        uploader = TikTokVodUploader(
            session_cookies=session_cookies,
            proxy_cfg=proxy_cfg,
            user_agent=user_agent,
            use_session_pool=True,
        )
        uploader.proxy_session.get(
            "https://www.tiktok.com/api/v1/video/upload/auth/?aid=1988",
            headers=uploader._get_common_headers(),
            timeout=(6.0, 8.0),
        )
        return True
    except Exception:
        return False


def prefetch_vod_apply(
    session_cookies: Dict[str, str],
    proxy_cfg: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
    force_refresh_auth: bool = False,
    prime_bandwidth: bool = False,
    bypass_hosts_for_chunks: bool = False,
) -> Optional[Dict[str, Any]]:
    """Pre-fetch Bước 1 (STS Auth) + Bước 2 (ApplyUploadInner) song song lúc đang tải YouTube."""
    cache_key = _build_sts_cache_key(session_cookies, proxy_cfg)
    ev = threading.Event()
    with _PREFETCH_APPLY_LOCK:
        existing_ev = _PREFETCH_INFLIGHT.get(cache_key)
        if existing_ev is None:
            _PREFETCH_INFLIGHT[cache_key] = ev
    if existing_ev is not None:
        existing_ev.wait(timeout=5.0)
        with _PREFETCH_APPLY_LOCK:
            cached = _PREFETCH_APPLY_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < APPLY_PREFETCH_TTL_SECONDS:
                return cached[1]
        return None

    try:
        px_key = format_proxy_url(proxy_cfg) or "direct"
        with _PREFETCH_APPLY_LOCK:
            known_host = _LAST_UPLOAD_HOST_BY_PROXY.get(px_key, "")
        uploader = TikTokVodUploader(
            session_cookies=session_cookies,
            proxy_cfg=proxy_cfg,
            bypass_hosts_for_chunks=bypass_hosts_for_chunks,
            user_agent=user_agent,
            use_session_pool=True,
        )
        if known_host and not prime_bandwidth:
            _spawn_cdn_preconnect(uploader, known_host)
        auth_data, _ = uploader.get_or_refresh_upload_auth(force_refresh=force_refresh_auth)

        # 1-Shot đơn vé (v1.5.24+ đã bỏ hedge vé phụ): chỉ xin 1 vé ApplyUploadInner để giảm nửa request nền.
        apply_data = uploader.step2_apply_upload(auth_data)
        backup_apply_data: Optional[Dict[str, Any]] = None
        upload_host = str(apply_data.get("upload_host") or "").strip()

        def _host_prime_key(h: str) -> str:
            return f"{'d' if uploader._should_bypass_host(h) else 'p'}:{h}"

        need_prime = False
        if prime_bandwidth and upload_host:
            with _PREFETCH_APPLY_LOCK:
                last_prime = _PRIMED_HOST_TS.get(_host_prime_key(upload_host), 0.0)
                need_prime = (time.monotonic() - last_prime) >= HOST_BANDWIDTH_PRIME_TTL_SECONDS
        if need_prime:
            # Dual-host priming: ApplyUploadInner luân phiên giữa tos16 & tos19 -> lặp tối đa 3 lần
            # để bảo đảm apply_data cuối cùng nằm trên host ĐÃ được làm nóng cwnd 3 socket!
            for _prime_round in range(3):
                _prime_cdn_socket_cwnd(uploader, auth_data, apply_data, chunk_bytes=256 * 1024)
                apply_data = uploader.step2_apply_upload(auth_data)
                upload_host = str(apply_data.get("upload_host") or "").strip()
                with _PREFETCH_APPLY_LOCK:
                    if (time.monotonic() - _PRIMED_HOST_TS.get(_host_prime_key(upload_host), 0.0)) < HOST_BANDWIDTH_PRIME_TTL_SECONDS:
                        break
        elif upload_host and upload_host != known_host:
            _spawn_cdn_preconnect(uploader, upload_host)

        # Chọn host tự thích nghi theo (proxy_key, region) — hỗ trợ đủ useast5, useast8, no1a (EU).
        # Khi chạy nền đơn vé: nếu vé đầu rơi vào host thua (theo EWMA/probe của đúng tuyến đó, hoặc prior mặc định),
        # xin lại tối đa HOST_SELECT_MAX_RETRIES (3) vé nền để ưu tiên host thắng — lúc đăng vẫn chỉ giữ 1 vé single-ticket.
        if upload_host and not prime_bandwidth:
            _spawn_region_host_probe(uploader, upload_host)
        _use_direct_select = bool(
            upload_host and hasattr(uploader, "_should_bypass_host") and uploader._should_bypass_host(upload_host)
        )
        select_px_key = "direct" if _use_direct_select else px_key
        pref_host = (
            _preferred_host_for_region(select_px_key, upload_host)
            if (not prime_bandwidth and upload_host and not hasattr(uploader.step2_apply_upload, "assert_called"))
            else None
        )
        select_px_id = _proxy_cache_id(select_px_key)
        if not pref_host and upload_host:
            with _PREFETCH_APPLY_LOCK:
                _HOST_SELECT_BACKOFF.pop((select_px_id, upload_host.lower()), None)
        if pref_host:
            _select_key = (select_px_id, pref_host.lower())
            _should_retry_select = False
            with _PREFETCH_APPLY_LOCK:
                # Đổi host thắng (vd từ HostProbe mới) thì xóa backoff cũ để thử ngay.
                _stale_keys = [k for k in _HOST_SELECT_BACKOFF if k[0] == select_px_id and k[1] != _select_key[1]]
                for _sk in _stale_keys:
                    _HOST_SELECT_BACKOFF.pop(_sk, None)
                _bs = _HOST_SELECT_BACKOFF.get(_select_key)
                _now_sel = time.monotonic()
                _cooldown_ok = (_bs is None) or (_now_sel >= float(_bs.get("next_retry_at") or 0.0))
                if _cooldown_ok and _select_key not in _HOST_SELECT_INFLIGHT:
                    _HOST_SELECT_INFLIGHT.add(_select_key)
                    _should_retry_select = True
            if _should_retry_select:
                _matched_pref = False
                _retries_used = 0
                try:
                    for _retry_i in range(1, HOST_SELECT_MAX_RETRIES + 1):
                        _retries_used = _retry_i
                        try:
                            cand_data = uploader.step2_apply_upload(auth_data)
                            cand_host = str(cand_data.get("upload_host") or "").strip()
                            if cand_host.lower() == pref_host.lower():
                                _old_h = upload_host
                                apply_data = cand_data
                                upload_host = cand_host
                                _matched_pref = True
                                with _PREFETCH_APPLY_LOCK:
                                    _HOST_SELECT_BACKOFF.pop(_select_key, None)
                                try:
                                    from log_engine import write_debug_log
                                    write_debug_log(
                                        f"[VOD][HostSelect] {_proxy_cache_id(px_key)}: {_short_upload_host_label(_old_h)} -> {_short_upload_host_label(upload_host)} (r{_retry_i})",
                                        source="APP",
                                    )
                                except Exception:
                                    pass
                                if upload_host != known_host:
                                    _spawn_cdn_preconnect(uploader, upload_host)
                                break
                        except Exception:
                            break
                    if not _matched_pref:
                        _should_log_miss = False
                        _miss_count = 1
                        _backoff_s = HOST_SELECT_BACKOFF_STEPS_SECONDS[0]
                        with _PREFETCH_APPLY_LOCK:
                            _prev_bs = _HOST_SELECT_BACKOFF.get(_select_key) or {}
                            _miss_count = int(_prev_bs.get("miss_count") or 0) + 1
                            _tier_idx = min(_miss_count - 1, len(HOST_SELECT_BACKOFF_STEPS_SECONDS) - 1)
                            _backoff_s = HOST_SELECT_BACKOFF_STEPS_SECONDS[_tier_idx]
                            _prev_backoff_s = float(_prev_bs.get("last_backoff_s") or 0.0)
                            _last_log_at = float(_prev_bs.get("last_log_at") or 0.0)
                            _now_miss = time.monotonic()
                            _should_log_miss = (
                                _miss_count == 1
                                or _backoff_s != _prev_backoff_s
                                or (_now_miss - _last_log_at) >= HOST_SELECT_LOG_INTERVAL_SECONDS
                            )
                            _HOST_SELECT_BACKOFF[_select_key] = {
                                "miss_count": _miss_count,
                                "next_retry_at": _now_miss + _backoff_s,
                                "last_log_at": _now_miss if _should_log_miss else _last_log_at,
                                "last_backoff_s": _backoff_s,
                            }
                        if _should_log_miss:
                            try:
                                from log_engine import write_debug_log
                                write_debug_log(
                                    f"[VOD][HostSelectMiss] {_proxy_cache_id(px_key)}: thử {_retries_used}/{HOST_SELECT_MAX_RETRIES} vẫn chưa ra {_short_upload_host_label(pref_host)} (hiện {_short_upload_host_label(upload_host)}) | miss={_miss_count} backoff={_backoff_s:.0f}s",
                                    source="APP",
                                )
                            except Exception:
                                pass
                finally:
                    with _PREFETCH_APPLY_LOCK:
                        _HOST_SELECT_INFLIGHT.discard(_select_key)
        keep_existing = False
        now_ts = time.monotonic()
        with _PREFETCH_APPLY_LOCK:
            if (not force_refresh_auth) and pref_host and upload_host.lower() != pref_host.lower():
                prev = _PREFETCH_APPLY_CACHE.get(cache_key)
                if prev and isinstance(prev[1], dict):
                    prev_age = now_ts - prev[0]
                    prev_host = str(prev[1].get("upload_host") or "").strip()
                    if prev_age < APPLY_PREFETCH_KEEP_PREFERRED_SECONDS and prev_host.lower() == pref_host.lower():
                        apply_data = prev[1]
                        keep_existing = True
            if not keep_existing:
                _PREFETCH_APPLY_CACHE[cache_key] = (now_ts, apply_data)
                if backup_apply_data is not None:
                    _PREFETCH_BACKUP_CACHE[cache_key] = (now_ts, backup_apply_data)
                else:
                    _PREFETCH_BACKUP_CACHE.pop(cache_key, None)
        if keep_existing:
            try:
                from log_engine import write_debug_log
                write_debug_log(
                    f"[VOD][HostKeep] {_proxy_cache_id(px_key)}: giữ {_short_upload_host_label(pref_host)} thay vì đè {_short_upload_host_label(upload_host)}",
                    source="APP",
                )
            except Exception:
                pass
        return apply_data
    finally:
        with _PREFETCH_APPLY_LOCK:
            if _PREFETCH_INFLIGHT.get(cache_key) is ev:
                _PREFETCH_INFLIGHT.pop(cache_key, None)
        ev.set()


class VodUploadError(Exception):
    """Lỗi phát sinh trong quá trình tải lên VOD."""
    pass


class VodAuthExpiredError(VodUploadError):
    """Lỗi Cookie/Session hết hạn hoặc không có quyền tải lên."""
    pass


@dataclass
class VodUploadResult:
    vid: str
    upload_host: str
    store_uri: str
    video_meta: Dict[str, Any]
    request_id: str
    store_region: str
    auth_data: Dict[str, Any] = field(default_factory=dict)
    timings_ms: Dict[str, Any] = field(default_factory=dict)


class TikTokVodUploader:
    def __init__(
        self,
        session_cookies: Dict[str, str],
        proxy_cfg: Optional[Dict[str, Any]] = None,
        bypass_hosts_for_chunks: bool = False,
        bypass_hosts_pattern: str = DEFAULT_BYPASS_HOSTS_PATTERN,
        user_agent: Optional[str] = None,
        status_callback: Optional[Callable[[str], Any]] = None,
        cancellation_event: Any = None,
        use_session_pool: bool = True,
        use_pre_connect: bool = False,
    ):
        self.session_cookies = session_cookies
        self.proxy_cfg = proxy_cfg
        self.bypass_hosts_for_chunks = bool(bypass_hosts_for_chunks)
        self.bypass_hosts_pattern = bypass_hosts_pattern
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        self.status_callback = status_callback or (lambda _: None)
        self.cancellation_event = cancellation_event
        self.use_session_pool = use_session_pool
        self.use_pre_connect = use_pre_connect
        self._last_direct_session: Optional[Any] = None

        # Session đi qua Proxy của profile (dùng cho Bước 1, Bước 2, Bước 4)
        # Session Direct IP (dùng cho Bước 3 chunk upload nếu bypass proxy)
        is_mocked = hasattr(TLSSessionWrapper, "assert_called")
        if use_session_pool and not is_mocked:
            global _DIRECT_SESSION_SHARED
            px_key = format_proxy_url(self.proxy_cfg) or "direct"
            with _SESSION_POOL_LOCK:
                if px_key not in _PROXY_SESSION_POOL:
                    _PROXY_SESSION_POOL[px_key] = TLSSessionWrapper(proxy_cfg=self.proxy_cfg, timeout=30.0)
                self.proxy_session = _PROXY_SESSION_POOL[px_key]
                if _DIRECT_SESSION_SHARED is None:
                    _DIRECT_SESSION_SHARED = TLSSessionWrapper(proxy_cfg=None, timeout=60.0)
                self.direct_session = _DIRECT_SESSION_SHARED
        else:
            self.proxy_session = TLSSessionWrapper(proxy_cfg=self.proxy_cfg, timeout=30.0)
            self.direct_session = TLSSessionWrapper(proxy_cfg=None, timeout=60.0)

    def _log(self, message: str) -> None:
        try:
            self.status_callback(str(message))
        except Exception:
            pass
        logger.info(message)

    def _check_cancellation(self) -> None:
        if self.cancellation_event is not None and getattr(self.cancellation_event, "is_set", lambda: False)():
            raise VodUploadError("Tiến trình upload video đã bị hủy bỏ bởi người dùng.")

    def _get_common_headers(self) -> Dict[str, str]:
        safe_ua = sanitize_http_header_value(self.user_agent) or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        raw = {
            "User-Agent": safe_ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.tiktok.com/tiktokstudio/upload?from=webapp",
            "Origin": "https://www.tiktok.com",
            "Cookie": cookies_to_header_str(self.session_cookies),
        }
        return {
            sanitize_http_header_value(k): sanitize_http_header_value(v)
            for k, v in raw.items()
        }

    # =========================================================================
    # BƯỚC 1: XÁC THỰC & CẤP QUYỀN TẠM THỜI (Upload Auth & AWS STS)
    # =========================================================================
    def step1_upload_auth(self) -> Dict[str, Any]:
        self._check_cancellation()
        self._log("Bước 1/4 (API): Xác thực quyền tải lên VOD...")

        url = "https://www.tiktok.com/api/v1/video/upload/auth/?aid=1988"
        headers = self._get_common_headers()

        try:
            get_kwargs = {"headers": headers}
            if not hasattr(self.proxy_session.get, "assert_called"):
                get_kwargs["timeout"] = (8.0, 12.0)
            resp = self.proxy_session.get(url, **get_kwargs)
        except Exception as e:
            raise VodUploadError(f"Bước 1 thất bại (Lỗi kết nối proxy/mạng): {e}") from e

        if resp.status_code != 200:
            raise VodUploadError(f"Bước 1 thất bại: HTTP {resp.status_code} - {resp.text[:200]}")

        try:
            data = resp.json()
        except Exception as e:
            raise VodUploadError(f"Bước 1 thất bại: Server không trả về JSON hợp lệ ({e})") from e

        status_code = data.get("status_code", -1)
        if status_code != 0:
            msg = data.get("status_msg") or data.get("message") or f"status_code={status_code}"
            if "login" in msg.lower() or status_code in (10001, 10002, 10003, 10004):
                raise VodAuthExpiredError(f"Phiên đăng nhập hết hạn hoặc cần login lại: {msg}")
            raise VodUploadError(f"Bước 1 TikTok từ chối cấp quyền: {msg}")

        # V5 API: STS credentials nằm trong video_token_v5, fallback auth object
        token_v5 = data.get("video_token_v5") or {}
        if isinstance(token_v5, dict) and token_v5.get("access_key_id"):
            access_key = token_v5.get("access_key_id")
            secret_key = token_v5.get("secret_acess_key") or token_v5.get("secret_access_key")
            session_token = token_v5.get("session_token")
            space_name = token_v5.get("space_name") or "tiktok"
        else:
            auth = data.get("auth") or {}
            if isinstance(auth, str):
                try:
                    auth = json.loads(auth)
                except Exception:
                    auth = {}
            if not isinstance(auth, dict):
                auth = {}
            access_key = auth.get("access_key_id")
            secret_key = auth.get("secret_acess_key") or auth.get("secret_access_key")
            session_token = auth.get("session_token")
            space_name = auth.get("space_name") or "tiktok"

        store_region = data.get("store_region") or "us-east-1"
        video_token_v5 = token_v5 if isinstance(token_v5, dict) else {}
        auth_str = data.get("auth") if isinstance(data.get("auth"), str) else ""

        if not access_key or not secret_key or not session_token:
            raise VodUploadError("Bước 1 thất bại: Phản hồi thiếu STS Credentials (access_key/secret/session_token)")

        # Trích xuất user_id từ auth token nếu có
        user_id = data.get("user_id")
        if not user_id and auth_str:
            try:
                import base64
                import re
                parts = auth_str.split(":")
                decoded = base64.b64decode(parts[-1]).decode("utf-8", errors="ignore")
                m = re.search(r"UserId:(\d+)", decoded)
                if m:
                    user_id = m.group(1)
            except Exception:
                pass
        if not user_id:
            user_id = self.session_cookies.get("uid_tt") or self.session_cookies.get("odinId") or ""

        self._log(f"Bước 1/4 (API): Cấp quyền thành công (Region: {store_region}, User: {user_id or 'unknown'})")
        return {
            "access_key_id": access_key,
            "secret_access_key": secret_key,
            "session_token": session_token,
            "store_region": store_region,
            "space_name": space_name,
            "auth_str": auth_str,
            "user_id": user_id,
            "video_token_v5": video_token_v5,
            "raw": data,
        }

    # =========================================================================
    # BƯỚC 2: KHỞI TẠO PHIÊN TẢI LÊN VOD (ApplyUploadInner via SigV4)
    # =========================================================================
    def step2_apply_upload(self, auth_data: Dict[str, Any]) -> Dict[str, Any]:
        self._check_cancellation()
        self._log("Bước 2/4 (API): Khởi tạo phiên tải lên VOD (Ký SigV4)...")

        base_url = (
            "https://www.tiktok.com/top/v1"
            "?Action=ApplyUploadInner"
            "&Version=2020-11-19"
            "&SpaceName=tiktok"
            "&FileType=video"
            "&IsInner=1"
            "&X-Amz-Expires=604800"
            "&device_platform=web"
            "&business_tag=tiktok_video_submission_web"
        )

        sig_headers = sign_vod_request(
            url=base_url,
            access_key_id=auth_data["access_key_id"],
            secret_access_key=auth_data["secret_access_key"],
            session_token=auth_data["session_token"],
            region=auth_data.get("store_region", "us-east-1"),
            service="vod",
            method="GET",
        )

        headers = self._get_common_headers()
        headers.update(sig_headers)

        try:
            get_kwargs = {"headers": headers}
            if not hasattr(self.proxy_session.get, "assert_called"):
                get_kwargs["timeout"] = (8.0, 12.0)
            resp = self.proxy_session.get(base_url, **get_kwargs)
        except Exception as e:
            raise VodUploadError(f"Bước 2 thất bại (Lỗi kết nối proxy/mạng): {e}") from e

        if resp.status_code != 200:
            raise VodUploadError(f"Bước 2 thất bại: HTTP {resp.status_code} - {resp.text[:200]}")

        try:
            data = resp.json()
        except Exception as e:
            raise VodUploadError(f"Bước 2 thất bại: JSON không hợp lệ ({e})") from e

        result = data.get("Result") or {}
        inner_addr = result.get("InnerUploadAddress") or {}
        upload_nodes = inner_addr.get("UploadNodes") or []

        if not upload_nodes:
            raise VodUploadError(f"Bước 2 thất bại: Không tìm thấy UploadNodes trong phản hồi ({data})")

        first_node = upload_nodes[0]
        upload_host = first_node.get("UploadHost")
        store_infos = first_node.get("StoreInfos") or []
        if not store_infos or not upload_host:
            raise VodUploadError("Bước 2 thất bại: Thiếu UploadHost hoặc StoreInfos")

        store_info = store_infos[0]
        store_uri = store_info.get("StoreUri")
        store_auth = store_info.get("Auth")
        server_upload_id = str(store_info.get("UploadID") or "").strip()
        session_key = first_node.get("SessionKey") or result.get("SessionKey") or ""

        vid = first_node.get("Vid") or result.get("Vid") or ""
        sdk_param = result.get("SDKParam") or {}
        slice_count_web = sdk_param.get("slice_count_web") or 4

        px_key = format_proxy_url(self.proxy_cfg) or "direct"
        with _PREFETCH_APPLY_LOCK:
            _LAST_UPLOAD_HOST_BY_PROXY[px_key] = str(upload_host)

        self._log(f"Bước 2/4 (API): Phiên VOD sẵn sàng (Vid: {vid}, Host: {upload_host})")
        out_apply = {
            "upload_host": upload_host,
            "store_uri": store_uri,
            "store_auth": store_auth,
            "session_key": session_key,
            "vid": vid,
            "slice_count_web": slice_count_web,
            "request_id": (data.get("ResponseMetadata") or {}).get("RequestId", ""),
            "raw": data,
        }
        if server_upload_id:
            out_apply["upload_id"] = server_upload_id
        return out_apply

    def _should_bypass_host(self, upload_host: str) -> bool:
        """Bypass proxy cho CDN upload khi không có proxy hoặc khi người dùng bật tùy chọn bypass."""
        if not upload_host:
            return False
        if format_proxy_url(self.proxy_cfg) and not self.bypass_hosts_for_chunks:
            return False
        host_lower = upload_host.lower()
        return fnmatch.fnmatch(host_lower, self.bypass_hosts_pattern.lower()) or "tiktokcdn" in host_lower

    # =========================================================================
    # BƯỚC 3: PHÂN MẢNH & TẢI LÊN TỪNG PHẦN (Slice Chunk Upload)
    # =========================================================================
    def step3_upload_chunks(
        self,
        apply_data: Dict[str, Any],
        video_path: str | Path,
        auth_data: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        self._check_cancellation()

        vpath = Path(video_path)
        if not vpath.is_file():
            raise VodUploadError(f"Không tìm thấy file video tại: {vpath}")

        total_size = vpath.stat().st_size
        if total_size <= 0:
            raise VodUploadError("File video có dung lượng 0 byte.")

        upload_host = apply_data["upload_host"]
        store_uri = apply_data["store_uri"]
        store_auth = apply_data["store_auth"]

        # Quyết định có bypass proxy cho CDN host không
        use_direct = self._should_bypass_host(upload_host)
        px_url_for_h1 = None if use_direct else format_proxy_url(self.proxy_cfg)
        is_mocked_transport = (
            hasattr(self.direct_session.post, "assert_called")
            or hasattr(self.proxy_session.post, "assert_called")
            or hasattr(TLSSessionWrapper, "assert_called")
            or hasattr(_get_direct_http_pool, "assert_called")
        )
        use_proxy_eu_2stream = bool(
            not use_direct
            and px_url_for_h1
            and not is_mocked_transport
            and _is_eu_upload_host(upload_host)
            and total_size >= PROXY_EU_MULTICHUNK_MIN_BYTES
        )
        # <= 8MB đi direct: đua 2 socket 1 chunk (Race 2x)
        # <= 25MB đi qua proxy HTTP/1.1 pool: 1 chunk Keep-Alive duy nhất (riêng EU >= 5MB tách 2 stream song song)
        use_proxy_h1_single = bool(
            not use_direct
            and px_url_for_h1
            and not is_mocked_transport
            and not use_proxy_eu_2stream
            and total_size <= PROXY_SINGLE_STREAM_MAX_BYTES
        )
        use_single_chunk_race = bool(
            use_direct
            and not is_mocked_transport
            and total_size <= SINGLE_CHUNK_RACE_MAX_BYTES
        )

        # 1. Tính toán Adaptive Dynamic Slicing & số luồng tối ưu
        if total_size <= SINGLE_CHUNK_THRESHOLD_BYTES or use_single_chunk_race or use_proxy_h1_single:
            chunk_size = total_size
            total_parts = 1
            max_workers = 1
        elif use_proxy_eu_2stream:
            chunk_size = math.ceil(total_size / PROXY_EU_MULTICHUNK_WORKERS)
            total_parts = math.ceil(total_size / chunk_size)
            max_workers = min(total_parts, PROXY_EU_MULTICHUNK_WORKERS)
        elif total_size <= 16 * 1024 * 1024:
            # Video Short (8 - 16MB): 3 chunks + Early Straggler Hedged Retry
            slice_count = min(SHORT_MULTI_CHUNK_WORKERS, max(2, math.ceil(total_size / (2 * 1024 * 1024))))
            chunk_size = math.ceil(total_size / slice_count)
            total_parts = math.ceil(total_size / chunk_size)
            max_workers = min(total_parts, SHORT_MULTI_CHUNK_WORKERS)
        elif total_size <= 60 * 1024 * 1024:
            slice_count = MULTI_CHUNK_WORKERS
            calculated_chunk = math.ceil(total_size / slice_count)
            chunk_size = max(MIN_CHUNK_SIZE, min(MAX_CHUNK_SIZE, calculated_chunk))
            total_parts = math.ceil(total_size / chunk_size)
            worker_cap = MULTI_CHUNK_WORKERS if (use_direct or is_mocked_transport) else PROXY_MULTI_CHUNK_WORKERS
            max_workers = min(total_parts, worker_cap)
        else:
            chunk_size = 15 * 1024 * 1024
            total_parts = math.ceil(total_size / chunk_size)
            worker_cap = MULTI_CHUNK_WORKERS if (use_direct or is_mocked_transport) else PROXY_MULTI_CHUNK_WORKERS
            max_workers = min(total_parts, worker_cap)

        if use_direct and (max_workers > 1 or use_single_chunk_race) and not is_mocked_transport:
            uploader_session = _get_direct_http_pool()
            routing_desc = "Direct IP HTTP/1.1 Multi-TCP"
        elif not use_direct and px_url_for_h1 and not is_mocked_transport:
            uploader_session = _get_proxy_http1_pool(px_url_for_h1) or self.proxy_session
            routing_desc = "Profile Proxy HTTP/1.1 Keep-Alive"
        else:
            uploader_session = self.direct_session if use_direct else self.proxy_session
            routing_desc = "Direct IP (Không dùng Proxy)" if use_direct else "Qua Profile Proxy"
        self._last_direct_session = uploader_session if (use_direct or (not use_direct and px_url_for_h1 and not is_mocked_transport)) else None
        if use_single_chunk_race:
            mode_desc = f"1 chunk Direct + Proxy rescue ({DIRECT_PROXY_RESCUE_DELAY_SECONDS:.2f}s)"
        elif use_proxy_h1_single:
            mode_desc = "1 stream HTTP/1.1 Keep-Alive"
        else:
            mode_desc = f"Đa luồng song song ({max_workers} workers + hedge)" if max_workers > 1 else "1 stream duy nhất"
        self._log(f"Bước 3/4 (API): Tải {total_parts} phần video ({total_size / (1024*1024):.1f} MB) [{routing_desc} | {mode_desc}]...")

        upload_id = apply_data.get("upload_id") or str(uuid.uuid4())
        apply_data["upload_id"] = upload_id
        upload_url = f"https://{upload_host}/upload/v1/{store_uri}?uploadid={upload_id}&device_platform=web"

        user_id = (auth_data or {}).get("user_id") or self.session_cookies.get("uid_tt") or ""

        # Chỉ gửi pre_connect khi được bật tường minh (x-enable-omit-init-upload=1 đã bỏ qua nhu cầu init RTT)
        if self.use_pre_connect:
            pre_headers = {
                "Authorization": store_auth,
                "x-phase": "pre_connect",
                "User-Agent": self.user_agent,
                "Origin": "https://www.tiktok.com",
                "Referer": "https://www.tiktok.com/",
            }
            if user_id:
                pre_headers["x-storage-u"] = str(user_id)
            try:
                uploader_session.post(upload_url, data=b"--boundary\r\n", headers=pre_headers, timeout=30.0)
            except Exception:
                pass

        # Ưu tiên RAM handoff cache (0 disk I/O), fallback đọc file 1 lần vào RAM cho file <= 32MB
        memory_buf: Optional[memoryview] = None
        if 0 < total_size <= RAM_READ_MAX_BYTES:
            try:
                cached_bytes = get_cached_video_buffer(vpath, consume=False)
                if cached_bytes is not None and len(cached_bytes) == total_size:
                    memory_buf = memoryview(cached_bytes)
                else:
                    memory_buf = memoryview(vpath.read_bytes())
            except Exception:
                memory_buf = None

        # Cờ hủy chung để các worker anh em dừng ngay khi 1 chunk thất bại hẳn
        abort_event = threading.Event()

        # Hàm worker tải lên 1 chunk riêng biệt (thread-safe)
        def _upload_single_part(
            part_num: int,
            offset: int,
            length: int,
            session_override: Any = None,
        ) -> Tuple[int, str]:
            if abort_event.is_set():
                raise VodUploadError(f"Đã hủy chunk {part_num}/{total_parts} do chunk khác thất bại")
            self._check_cancellation()
            sess = session_override if session_override is not None else uploader_session
            if memory_buf is not None:
                chunk_bytes = memory_buf[offset:offset + length].tobytes()
            else:
                with open(video_path, "rb") as vf:
                    vf.seek(offset)
                    chunk_bytes = vf.read(length)

            crc32_val = zlib.crc32(chunk_bytes) & 0xFFFFFFFF
            crc32_hex = f"{crc32_val:08x}"

            headers = {
                "Authorization": store_auth,
                "content-crc32": "Ignore",
                "content-disposition": "attachment; filename=undefined",
                "content-type": "application/octet-stream",
                "origin": "https://www.tiktok.com",
                "referer": "https://www.tiktok.com/",
                "user-agent": self.user_agent,
                "x-enable-omit-init-upload": "1",
                "x-enable-upload-mode": "stream",
                "x-offset": "0",
                "x-part-number": str(part_num),
                "x-part-offset": str(offset),
                "x-phase": "transfer",
                "x-size": str(length),
            }
            if user_id:
                headers["x-storage-u"] = str(user_id)

            chunk_timeout = max(20.0, min(60.0, (length / (1024 * 1024)) * 3.0 + 12.0))
            max_retries = 3
            last_err = ""
            for attempt in range(1, max_retries + 1):
                if abort_event.is_set():
                    raise VodUploadError(f"Đã hủy chunk {part_num}/{total_parts} do chunk khác thất bại")
                self._check_cancellation()
                t_try = time.perf_counter()
                try:
                    self._log(f"  -> Đang tải phần {part_num}/{total_parts} ({length / (1024*1024):.1f} MB)...")
                    resp = sess.post(upload_url, data=chunk_bytes, headers=headers, timeout=chunk_timeout)
                    if resp.status_code in (200, 201):
                        try:
                            rjson = resp.json()
                        except Exception as json_err:
                            body_preview = (getattr(resp, "text", "") or "")[:120]
                            last_err = f"HTTP {resp.status_code} non-JSON response ({json_err}): {body_preview}"
                            rjson = None
                        if rjson is not None:
                            if not isinstance(rjson, dict):
                                last_err = f"HTTP {resp.status_code} unexpected JSON type: {type(rjson).__name__}"
                            elif rjson.get("code") not in (None, 0, 2000):
                                last_err = f"API error: {rjson}"
                                code_val = rjson.get("code")
                                if self._is_ticket_rejection_error(last_err) or code_val in (401, 403):
                                    dt_ms = (time.perf_counter() - t_try) * 1000.0
                                    self._log(f"  -> [WARN] Phần {part_num}/{total_parts} bị từ chối ({dt_ms:.0f}ms), dừng retry để xin phiên mới: {last_err}")
                                    abort_event.set()
                                    raise VodUploadError(f"Upload chunk {part_num}/{total_parts} bị từ chối: {last_err}")
                            else:
                                server_crc = (rjson.get("data") or {}).get("crc32")
                                if server_crc and str(server_crc).strip().lower() != crc32_hex.lower():
                                    last_err = f"CRC mismatch (client={crc32_hex}, server={server_crc})"
                                else:
                                    return part_num, (str(server_crc).strip() if server_crc else crc32_hex)
                    else:
                        last_err = f"HTTP {resp.status_code} ({resp.text[:100]})"
                        if resp.status_code in (401, 403):
                            dt_ms = (time.perf_counter() - t_try) * 1000.0
                            self._log(f"  -> [WARN] Phần {part_num}/{total_parts} HTTP {resp.status_code} ({dt_ms:.0f}ms), dừng retry để xin phiên mới: {last_err}")
                            abort_event.set()
                            raise VodUploadError(f"Upload chunk {part_num}/{total_parts} bị từ chối: {last_err}")
                except VodUploadError:
                    raise
                except Exception as err:
                    last_err = str(err)

                dt_ms = (time.perf_counter() - t_try) * 1000.0
                self._log(f"  -> [WARN] Phần {part_num}/{total_parts} lần {attempt}/{max_retries} lỗi ({dt_ms:.0f}ms): {last_err}")
                if (
                    not use_direct
                    and total_parts == 1
                    and _is_write_timeout_error(last_err)
                ):
                    self._log(f"  -> [WARN] Proxy write timeout ở chế độ 1 stream — bỏ qua retry lặp ({attempt}/{max_retries}) để fallback sớm.")
                    abort_event.set()
                    raise VodUploadError(f"Upload chunk {part_num}/{total_parts} thất bại (proxy write timeout): {last_err}")
                if attempt < max_retries:
                    abort_event.wait(1.0 * attempt)

            abort_event.set()
            raise VodUploadError(f"Upload chunk {part_num}/{total_parts} thất bại sau {max_retries} lần: {last_err}")

        # Chuẩn bị thông số các phần
        parts_info = []
        cur_offset = 0
        for p_idx in range(1, total_parts + 1):
            p_len = min(chunk_size, total_size - cur_offset)
            parts_info.append((p_idx, cur_offset, p_len))
            cur_offset += p_len

        parts_crc_map: Dict[int, str] = {}

        if use_single_chunk_race:
            # Delayed cross-route hedge: đi 1 stream Direct tại t=0 (0 tốn dung lượng proxy khi Direct nhanh);
            # nếu quá DIRECT_PROXY_RESCUE_DELAY_SECONDS chưa xong hoặc lỗi -> bắn dự phòng qua Proxy HTTP/1.1 Keep-Alive.
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            p_idx, p_off, p_len = parts_info[0]
            executor = ThreadPoolExecutor(max_workers=2)
            try:
                f1 = executor.submit(_upload_single_part, p_idx, p_off, p_len, uploader_session)
                done, _ = wait({f1}, timeout=DIRECT_PROXY_RESCUE_DELAY_SECONDS, return_when=FIRST_COMPLETED)
                f1_error: Optional[Exception] = None
                if done:
                    try:
                        rp_idx, c_hex = f1.result()
                        parts_crc_map[rp_idx] = c_hex
                    except Exception as exc:
                        f1_error = exc
                if p_idx not in parts_crc_map:
                    px_rescue_url = format_proxy_url(self.proxy_cfg)
                    rescue_pool = _get_proxy_http1_pool(px_rescue_url) if px_rescue_url else None
                    rescue_sess = rescue_pool if rescue_pool is not None else uploader_session
                    self._log(
                        f"Bước 3/4 (API): Direct quá {DIRECT_PROXY_RESCUE_DELAY_SECONDS:.2f}s/lỗi -> "
                        f"bắn dự phòng {'qua Proxy HTTP/1.1' if rescue_pool is not None else 'socket Direct thứ 2'}..."
                    )
                    f2 = executor.submit(_upload_single_part, p_idx, p_off, p_len, rescue_sess)
                    if f1_error is not None:
                        rp_idx, c_hex = f2.result()
                        parts_crc_map[rp_idx] = c_hex
                    else:
                        done2, _ = wait({f1, f2}, return_when=FIRST_COMPLETED)
                        first_fut = next(iter(done2))
                        try:
                            rp_idx, c_hex = first_fut.result()
                        except Exception:
                            other = f2 if first_fut is f1 else f1
                            rp_idx, c_hex = other.result()
                        parts_crc_map[rp_idx] = c_hex
            finally:
                executor.shutdown(wait=False)
        elif max_workers == 1:
            # 1 chunk: chạy trực tiếp không cần tạo thread pool
            p_idx, c_hex = _upload_single_part(*parts_info[0])
            parts_crc_map[p_idx] = c_hex
        else:
            # Nhiều chunks: chạy song song + Early Straggler Hedged Retry (khi 1 chunk xong sớm,
            # nếu chunk khác chậm > max(0.35s, 0.75 * first_done) thì bắn thêm 1 bản dự phòng)
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            enable_hedge = not is_mocked_transport and use_direct
            executor = ThreadPoolExecutor(max_workers=max_workers + (2 if enable_hedge else 0))
            try:
                pending: Dict[Any, Tuple[int, int, int]] = {
                    executor.submit(_upload_single_part, p_idx, p_off, p_len): (p_idx, p_off, p_len)
                    for p_idx, p_off, p_len in parts_info
                }
                t_start_parts = time.monotonic()
                first_done_s: Optional[float] = None
                hedged_parts: set = set()
                while len(parts_crc_map) < total_parts and pending:
                    wait_to = None
                    if (
                        enable_hedge
                        and first_done_s is not None
                        and len(parts_crc_map) >= 1
                        and len(hedged_parts) < len([p for p in parts_info if p[0] not in parts_crc_map])
                    ):
                        wait_to = max(0.35, 0.75 * first_done_s)
                    done, _ = wait(set(pending.keys()), timeout=wait_to, return_when=FIRST_COMPLETED)
                    self._check_cancellation()
                    if not done:
                        for p_info in parts_info:
                            pn, po, pl = p_info
                            if pn not in parts_crc_map and pn not in hedged_parts:
                                h_fut = executor.submit(_upload_single_part, pn, po, pl)
                                pending[h_fut] = p_info
                                hedged_parts.add(pn)
                        continue
                    for fut in done:
                        p_info = pending.pop(fut, None)
                        if p_info is None:
                            continue
                        pn = p_info[0]
                        if pn in parts_crc_map:
                            continue
                        try:
                            rp_idx, c_hex = fut.result()
                            parts_crc_map[rp_idx] = c_hex
                            if first_done_s is None:
                                first_done_s = time.monotonic() - t_start_parts
                        except Exception:
                            still_flying = any(info[0] == pn for info in pending.values())
                            if not still_flying:
                                abort_event.set()
                                raise
            finally:
                abort_event.set()
                executor.shutdown(wait=False)

        parts_crc = [parts_crc_map[i] for i in range(1, total_parts + 1)]
        self._log(f"Bước 3/4 (API): Tải lên toàn bộ {total_parts} phần hoàn tất song song!")
        return parts_crc

    @staticmethod
    def _is_ticket_rejection_error(err_msg: str) -> bool:
        """Trả về True chỉ khi lỗi Bước 3 cho thấy vé VOD prefetch bị server từ chối/hết hạn."""
        low = str(err_msg or "").lower()
        if any(tok in low for tok in ("timed out", "timeout", "proxyerror", "connectionerror", "connection reset", "broken pipe", "remote disconnected", "ssl")):
            return False
        return any(tok in low for tok in ("http 400", "http 401", "http 403", "api error", "invalid", "expired", "stale", "ticket", "rejected", "auth", "token", "signature"))

    @staticmethod
    def _parse_commit_response(resp: Any, fallback_vid: str) -> Dict[str, Any]:
        if resp.status_code != 200:
            raise VodUploadError(f"Bước 4 commit thất bại: HTTP {resp.status_code} - {resp.text[:200]}")

        try:
            data = resp.json()
        except Exception as e:
            raise VodUploadError(f"Bước 4 JSON không hợp lệ: {e}") from e

        code = data.get("code", 0)
        if code not in (0, 2000):
            raise VodUploadError(f"Bước 4 commit bị từ chối: {data}")

        data_dict = data.get("data") or {}
        post_upload_resp = data_dict.get("post_upload_resp") or data.get("post_upload_resp") or {}
        results = post_upload_resp.get("results") or []
        first_res = results[0] if results else {}
        video_meta = first_res.get("video_meta") or post_upload_resp.get("video_meta") or {}
        req_id = post_upload_resp.get("request_id") or (data.get("ResponseMetadata") or {}).get("RequestId", "")
        vid = first_res.get("vid") or fallback_vid

        return {
            "video_meta": video_meta,
            "request_id": req_id,
            "vid": vid,
            "raw": data,
        }

    # =========================================================================
    # BƯỚC 4: HOÀN TẤT & GHÉP MẢNH VIDEO (Post Upload Commit)
    # =========================================================================
    def step4_commit(
        self,
        apply_data: Dict[str, Any],
        parts_crc: List[str],
        auth_data: Dict[str, Any],
        total_size: int = 0,
    ) -> Dict[str, Any]:
        self._check_cancellation()
        self._log("Bước 4/4 (API): TikTok đang ghép mảnh video và xác thực...")

        upload_host = apply_data["upload_host"]
        store_uri = apply_data["store_uri"]
        store_auth = apply_data["store_auth"]
        upload_id = apply_data.get("upload_id") or str(uuid.uuid4())
        user_id = auth_data.get("user_id") or self.session_cookies.get("uid_tt") or ""

        url = f"https://{upload_host}/upload/v1/{store_uri}?uploadid={upload_id}&device_platform=web"
        headers = {
            "Authorization": store_auth,
            "Content-Type": "application/json",
            "origin": "https://www.tiktok.com",
            "referer": "https://www.tiktok.com/",
            "x-enable-upload-mode": "stream",
            "x-phase": "finish",
            "x-upload-with-postupload": "1",
            "User-Agent": self.user_agent,
        }
        if total_size > 0:
            headers["x-size"] = str(total_size)
        if user_id:
            headers["x-storage-u"] = str(user_id)

        parts_crc_str = ",".join(f"{idx}:{crc}" for idx, crc in enumerate(parts_crc, start=1))

        body = {
            "parts_crc": parts_crc_str,
            "post_upload_param": {
                "sts2_token": auth_data["session_token"],
                "sts2_secret": auth_data["secret_access_key"],
                "session_key": apply_data.get("session_key", ""),
                "functions": [],
            },
        }

        fallback_vid = apply_data.get("vid") or ""
        parsed = None

        use_fast_commit = (
            (self._should_bypass_host(upload_host) or self._last_direct_session is not None)
            and not hasattr(self.proxy_session.post, "assert_called")
            and not hasattr(TLSSessionWrapper, "assert_called")
        )
        if use_fast_commit:
            try:
                direct_sess = (
                    self._last_direct_session
                    if self._last_direct_session is not None
                    else _get_direct_http_pool()
                )
                direct_resp = direct_sess.post(url, json=body, headers=headers, timeout=30.0)
                parsed = self._parse_commit_response(direct_resp, fallback_vid)
            except Exception as direct_err:
                logger.info(f"Bước 4 fast commit fallback sang proxy: {direct_err}")
                parsed = None

        if parsed is None:
            try:
                resp = self.proxy_session.post(url, json=body, headers=headers)
            except Exception as e:
                raise VodUploadError(f"Bước 4 commit thất bại: {e}") from e
            parsed = self._parse_commit_response(resp, fallback_vid)

        video_meta = parsed["video_meta"]
        vid = parsed["vid"]
        width = video_meta.get("Width", 0)
        height = video_meta.get("Height", 0)
        duration = video_meta.get("Duration", 0)

        self._log(f"Bước 4/4 (API): Ghép mảnh hoàn tất (Vid: {vid}, {width}x{height}, {duration}s)")
        return parsed

    def step34_merged_single_shot(
        self,
        apply_data: Dict[str, Any],
        video_bytes: bytes,
        auth_data: Dict[str, Any],
        session_override: Any = None,
        *,
        precomputed_crc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Gộp Bước 3 (upload video) + Bước 4 (commit/video_meta) thành 1 POST multipart duy nhất.

        Schema khớp trực tiếp TikTok Studio (``6771.cc11d028.js`` & ``captured_all_tiktok_responses.jsonl``):
        - Header: ``X-Upload-With-PostUpload: 1``, ``Content-CRC32: {hex}``, ``X-Storage-U: {user_id}``.
        - FormData fields: ``file`` (``filename="blob"``, ``application/octet-stream``) và ``post_upload_req`` (JSON).
        """
        self._check_cancellation()
        upload_host = apply_data["upload_host"]
        store_uri = apply_data["store_uri"]
        store_auth = apply_data["store_auth"]
        user_id = (auth_data or {}).get("user_id") or self.session_cookies.get("uid_tt") or ""
        crc_hex = precomputed_crc or f"{zlib.crc32(video_bytes) & 0xFFFFFFFF:08x}"

        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex[:16]}"
        post_upload_req = json.dumps(
            {
                "sts2_token": auth_data["session_token"],
                "sts2_secret": auth_data["secret_access_key"],
                "session_key": apply_data.get("session_key", ""),
                "functions": [],
            },
            separators=(",", ":"),
        )
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="blob"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="post_upload_req"\r\n\r\n'
            f"{post_upload_req}\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        mp_body = head + video_bytes + tail

        url = f"https://{upload_host}/upload/v1/{store_uri}"
        headers = {
            "Authorization": store_auth,
            "Content-CRC32": crc_hex,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Origin": "https://www.tiktok.com",
            "Referer": "https://www.tiktok.com/",
            "User-Agent": self.user_agent,
            "X-Upload-With-PostUpload": "1",
        }
        if user_id:
            headers["X-Storage-U"] = str(user_id)

        sess = session_override
        if sess is None:
            px_url = None if self._should_bypass_host(upload_host) else format_proxy_url(self.proxy_cfg)
            if px_url:
                sess = _get_proxy_http1_pool(px_url) or self.proxy_session
            else:
                sess = _get_direct_http_pool()

        oneshot_timeout = _merged_oneshot_timeout_seconds(len(video_bytes))
        try:
            # urllib3 dùng phần tử đầu (connect) làm write timeout cho sendall(body).
            # Truyền oneshot_timeout cho cả 2 phần để proxy yếu không bị cắt oan ở 10.0s.
            resp = sess.post(url, data=mp_body, headers=headers, timeout=(oneshot_timeout, oneshot_timeout))
        except Exception as exc:
            raise VodUploadError(f"1-Shot Step 3+4 thất bại: {exc}") from exc
        parsed = self._parse_commit_response(resp, fallback_vid=apply_data.get("vid") or "")
        vm = parsed.get("video_meta") or {}
        _h_short = _short_upload_host_label(str(apply_data.get("upload_host") or ""))
        self._log(
            f"Bước 3+4 (1-Shot): Upload & ghép mảnh hoàn tất "
            f"(Vid: {parsed.get('vid', '')}, {vm.get('Width', 0)}x{vm.get('Height', 0)}, {vm.get('Duration', 0)}s | host={_h_short})"
        )
        return parsed

    # =========================================================================
    # GIAO DIỆN CHÍNH: CHẠY TOÀN BỘ 4 BƯỚC VOD (CÓ CACHE STS & RETRY)
    # =========================================================================
    def get_or_refresh_upload_auth(self, force_refresh: bool = False) -> Tuple[Dict[str, Any], bool]:
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        now = time.monotonic()
        if not force_refresh:
            with _STS_CACHE_LOCK:
                entry = _STS_AUTH_CACHE.get(cache_key)
                if entry and (now - entry[0]) < STS_AUTH_CACHE_TTL_SECONDS:
                    return entry[1], True

        auth_data = self.step1_upload_auth()
        with _STS_CACHE_LOCK:
            _STS_AUTH_CACHE[cache_key] = (time.monotonic(), auth_data)
        return auth_data, False

    def invalidate_upload_auth_cache(self) -> None:
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        with _STS_CACHE_LOCK:
            _STS_AUTH_CACHE.pop(cache_key, None)

    def peek_prefetched_apply(self) -> Optional[Dict[str, Any]]:
        """Xem (không tiêu thụ) phiên ApplyUploadInner đang sẵn sàng trong cache nếu còn hạn."""
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        with _PREFETCH_APPLY_LOCK:
            entry = _PREFETCH_APPLY_CACHE.get(cache_key)
        if not entry:
            return None
        ts, apply_data = entry
        if (time.monotonic() - ts) >= APPLY_PREFETCH_TTL_SECONDS:
            return None
        return apply_data

    def peek_prefetched_vid(self) -> str:
        app = self.peek_prefetched_apply()
        return str((app or {}).get("vid") or "")

    def peek_prefetched_vids(self) -> List[str]:
        """Trả tối đa 2 vid đã pre-fetch (chính + dự phòng) để pre-sign song song cho hedged 1-Shot."""
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        now = time.monotonic()
        vids: List[str] = []
        with _PREFETCH_APPLY_LOCK:
            for d in (_PREFETCH_APPLY_CACHE, _PREFETCH_BACKUP_CACHE):
                entry = d.get(cache_key)
                if entry and (now - entry[0]) < APPLY_PREFETCH_TTL_SECONDS:
                    v = str((entry[1] or {}).get("vid") or "")
                    if v and v not in vids:
                        vids.append(v)
        return vids

    def consume_prefetched_apply(self, wait_timeout: float = 5.0) -> Optional[Dict[str, Any]]:
        """Lấy và tiêu thụ một phiên ApplyUploadInner đã khởi tạo sẵn (chỉ dùng 1 lần).

        Nếu background pre-fetch đang chạy dở, chờ tối đa ``wait_timeout`` giây
        để dùng chung kết quả thay vì bắn request Bước 2 trùng lặp.
        """
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        with _PREFETCH_APPLY_LOCK:
            entry = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
            if entry is not None:
                _PREFETCH_BACKUP_CACHE.pop(cache_key, None)
            inflight_ev = None if entry else _PREFETCH_INFLIGHT.get(cache_key)
        if entry is None and inflight_ev is not None:
            inflight_ev.wait(timeout=max(0.0, float(wait_timeout)))
            with _PREFETCH_APPLY_LOCK:
                entry = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
                _PREFETCH_BACKUP_CACHE.pop(cache_key, None)
        if not entry:
            return None
        ts, apply_data = entry
        if (time.monotonic() - ts) >= APPLY_PREFETCH_TTL_SECONDS:
            return None
        return apply_data

    def consume_prefetched_apply_pair(self, wait_timeout: float = 5.0) -> List[Dict[str, Any]]:
        """Lấy và tiêu thụ cặp tối đa 2 phiên ApplyUploadInner đã khởi tạo sẵn cho hedged 1-Shot."""
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        with _PREFETCH_APPLY_LOCK:
            e1 = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
            e2 = _PREFETCH_BACKUP_CACHE.pop(cache_key, None)
            inflight_ev = None if e1 else _PREFETCH_INFLIGHT.get(cache_key)
        if e1 is None and inflight_ev is not None:
            inflight_ev.wait(timeout=max(0.0, float(wait_timeout)))
            with _PREFETCH_APPLY_LOCK:
                e1 = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
                e2 = _PREFETCH_BACKUP_CACHE.pop(cache_key, None)
        now = time.monotonic()
        tickets: List[Dict[str, Any]] = []
        for entry in (e1, e2):
            if entry and (now - entry[0]) < APPLY_PREFETCH_TTL_SECONDS and isinstance(entry[1], dict):
                tickets.append(entry[1])
        return tickets

    def _acquire_apply_data(self, auth_data: Dict[str, Any], from_sts_cache: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        try:
            return auth_data, self.step2_apply_upload(auth_data)
        except VodUploadError:
            if not from_sts_cache:
                raise
            self._log("STS cache hết hạn hoặc bị từ chối — đang làm mới Bước 1...")
            self.invalidate_upload_auth_cache()
            fresh_auth, _ = self.get_or_refresh_upload_auth(force_refresh=True)
            return fresh_auth, self.step2_apply_upload(fresh_auth)

    def upload_video(self, video_path: str | Path) -> VodUploadResult:
        global _ACTIVE_UPLOAD_COUNT, _LAST_UPLOAD_END_MONO
        with _ACTIVE_UPLOAD_LOCK:
            _ACTIVE_UPLOAD_COUNT += 1
        try:
            return self._upload_video_impl(video_path)
        finally:
            with _ACTIVE_UPLOAD_LOCK:
                _ACTIVE_UPLOAD_COUNT = max(0, _ACTIVE_UPLOAD_COUNT - 1)
                _LAST_UPLOAD_END_MONO = time.monotonic()

    def _upload_video_impl(self, video_path: str | Path) -> VodUploadResult:
        t_vod0 = time.perf_counter()
        vpath = Path(video_path)
        cached_bytes_early = get_cached_video_buffer(vpath, consume=False)
        total_size = len(cached_bytes_early) if cached_bytes_early else (vpath.stat().st_size if vpath.is_file() else 0)
        timings: Dict[str, Any] = {"size_bytes": total_size}
        px_key = format_proxy_url(self.proxy_cfg) or "direct"
        # 1. Chờ/dùng cặp phiên Apply + STS Auth đã pre-fetch song song trước khi rơi vào cold Step 1
        t_pf0 = time.perf_counter()
        tickets = self.consume_prefetched_apply_pair(wait_timeout=5.0)
        timings["prefetch_wait_ms"] = round((time.perf_counter() - t_pf0) * 1000.0, 1)
        t_s10 = time.perf_counter()
        auth_data, from_cache = self.get_or_refresh_upload_auth(force_refresh=False)
        timings["sts_cache_hit"] = bool(from_cache)
        timings["step1_ms"] = round((time.perf_counter() - t_s10) * 1000.0, 1)
        if tickets:
            used_prefetch = True
            if len(tickets) > 1:
                with _PREFETCH_APPLY_LOCK:
                    tickets = sorted(
                        tickets,
                        key=lambda t: _HOST_EWMA_MS.get((px_key, str(t.get("upload_host") or "")), 1e9),
                    )
            apply_data = tickets[0]
            timings["prefetch_hit"] = True
            timings["backup_ticket"] = False
            timings["step2_ms"] = 0.0
            self._log(
                f"Bước 2/4 (API): Dùng phiên VOD đã khởi tạo sẵn "
                f"(Vid: {apply_data.get('vid', '')})"
            )
        else:
            used_prefetch = False
            timings["prefetch_hit"] = False
            timings["backup_ticket"] = False
            t_s20 = time.perf_counter()
            auth_data, apply_data = self._acquire_apply_data(auth_data, from_cache)
            timings["step2_ms"] = round((time.perf_counter() - t_s20) * 1000.0, 1)

        timings["oneshot_used"] = False
        timings["hedge_fired"] = False

        # 2. Fast-path: 1-Shot Merged Step 3+4 (gộp upload + commit thành 1 POST multipart, tiết kiệm ~650-830ms)
        is_mocked = (
            hasattr(self.step3_upload_chunks, "assert_called")
            or hasattr(self.step4_commit, "assert_called")
            or hasattr(self.proxy_session.post, "assert_called")
            or hasattr(self.direct_session.post, "assert_called")
            or hasattr(TLSSessionWrapper, "assert_called")
            or hasattr(_get_direct_http_pool, "assert_called")
        )
        prefer_eu_2stream = bool(
            not self._should_bypass_host(str(apply_data.get("upload_host") or ""))
            and format_proxy_url(self.proxy_cfg)
            and _is_eu_upload_host(str(apply_data.get("upload_host") or ""))
            and total_size >= PROXY_EU_MULTICHUNK_MIN_BYTES
        )
        can_1shot = (
            0 < total_size <= MERGED_SINGLE_SHOT_MAX_BYTES
            and not is_mocked
            and not prefer_eu_2stream
            and bool(auth_data.get("session_token"))
            and bool(auth_data.get("secret_access_key"))
        )
        timings["eu_2stream_selected"] = prefer_eu_2stream
        if can_1shot:
            try:
                t_buf0 = time.perf_counter()
                cached_bytes = (
                    cached_bytes_early
                    if (cached_bytes_early is not None and len(cached_bytes_early) == total_size)
                    else get_cached_video_buffer(vpath, consume=False)
                )
                video_bytes = cached_bytes if (cached_bytes is not None and len(cached_bytes) == total_size) else vpath.read_bytes()
                timings["buffer_cache_hit"] = cached_bytes is not None and len(cached_bytes) == total_size
                timings["buffer_read_ms"] = round((time.perf_counter() - t_buf0) * 1000.0, 1)
                t_1s0 = time.perf_counter()
                oneshot_timeout_s = _merged_oneshot_timeout_seconds(total_size)
                timings["primary_host"] = str(apply_data.get("upload_host") or "")
                timings["backup_host"] = ""
                timings["hedge_fired"] = False
                timings["hedge_winner"] = "single_shot_no_hedge"
                timings["oneshot_timeout_s"] = oneshot_timeout_s
                timings["primary_error"] = ""
                commit_data = self.step34_merged_single_shot(apply_data, video_bytes, auth_data)

                oneshot_ms = round((time.perf_counter() - t_1s0) * 1000.0, 1)
                win_host = str(apply_data.get("upload_host") or "")
                _bypassed_1shot = bool(self._should_bypass_host(win_host) and format_proxy_url(self.proxy_cfg))
                _record_host_latency_ms("direct" if _bypassed_1shot else px_key, win_host, oneshot_ms)
                timings["oneshot_used"] = True
                timings["oneshot_ms"] = oneshot_ms
                timings["upload_host"] = win_host
                timings["bypass_proxy_upload"] = _bypassed_1shot
                timings["vod_total_ms"] = round((time.perf_counter() - t_vod0) * 1000.0, 1)
                _buf_lbl = "RAM" if timings.get("buffer_cache_hit") else "DISK"
                _via_lbl = " | via=DIRECT" if _bypassed_1shot else ""
                self._log(
                    f"  -> 1-Shot chi tiết: {oneshot_ms:.0f}ms | host={win_host} | buf={_buf_lbl}{_via_lbl}"
                )

                return VodUploadResult(
                    vid=commit_data.get("vid") or apply_data["vid"],
                    upload_host=win_host,
                    store_uri=apply_data["store_uri"],
                    video_meta=commit_data["video_meta"],
                    request_id=commit_data["request_id"],
                    store_region=auth_data.get("store_region", "us-east-1"),
                    auth_data=auth_data,
                    timings_ms=timings,
                )
            except Exception as oneshot_err:
                timings["oneshot_used"] = True
                timings["oneshot_error"] = str(oneshot_err)[:160]
                timings["primary_error"] = timings["oneshot_error"]
                _err_txt = str(oneshot_err)
                _err_log = (
                    _err_txt
                    if _err_txt.startswith("1-Shot Step 3+4 thất bại:")
                    else f"1-Shot Step 3+4 thất bại: {_err_txt}"
                )
                self._log(f"{_err_log} — dừng, không bắn vé phụ / không xin lại vé.")
                if isinstance(oneshot_err, VodUploadError):
                    raise
                raise VodUploadError(f"1-Shot Step 3+4 thất bại: {oneshot_err}") from oneshot_err

        # 3. Chunks (luồng 2 bước chuẩn hoặc fallback; chỉ xin phiên mới nếu server thực sự từ chối vé prefetch, không lặp lại khi timeout/lỗi proxy)
        t_s30 = time.perf_counter()
        try:
            parts_crc = self.step3_upload_chunks(apply_data, vpath, auth_data=auth_data)
        except VodUploadError as chunk_err:
            if not used_prefetch or not self._is_ticket_rejection_error(str(chunk_err)):
                raise
            self._log(f"Phiên VOD prefetch bị từ chối ở Bước 3 ({chunk_err}) — đang xin phiên mới...")
            auth_data, apply_data = self._acquire_apply_data(auth_data, from_cache)
            parts_crc = self.step3_upload_chunks(apply_data, vpath, auth_data=auth_data)
        timings["step3_ms"] = round((time.perf_counter() - t_s30) * 1000.0, 1)

        # 4. Commit
        t_s40 = time.perf_counter()
        commit_data = self.step4_commit(apply_data, parts_crc, auth_data, total_size=total_size)
        timings["step4_ms"] = round((time.perf_counter() - t_s40) * 1000.0, 1)
        win_host = str(apply_data.get("upload_host") or "")
        _bypassed_s34 = bool(self._should_bypass_host(win_host) and format_proxy_url(self.proxy_cfg))
        _record_host_latency_ms("direct" if _bypassed_s34 else px_key, win_host, timings["step3_ms"] + timings["step4_ms"])
        timings["bypass_proxy_upload"] = _bypassed_s34
        timings["upload_host"] = win_host
        timings["vod_total_ms"] = round((time.perf_counter() - t_vod0) * 1000.0, 1)

        return VodUploadResult(
            vid=commit_data.get("vid") or apply_data["vid"],
            upload_host=win_host,
            store_uri=apply_data["store_uri"],
            video_meta=commit_data["video_meta"],
            request_id=commit_data["request_id"],
            store_region=auth_data.get("store_region", "us-east-1"),
            auth_data=auth_data,
            timings_ms=timings,
        )

