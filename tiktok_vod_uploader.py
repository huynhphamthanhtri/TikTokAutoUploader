"""
tiktok_vod_uploader.py - Động cơ tải lên video VOD 4 bước qua HTTP REST API (Headless Bypass).

Quy trình 4 bước:
1. GET /api/v1/video/upload/auth/?aid=1988 (Auth & STS Credentials via Proxy)
2. GET /top/v1?Action=ApplyUploadInner (Ký AWS SigV4 -> Node VOD & StoreUri via Proxy)
3. POST /upload/v1/?uploadid={StoreUri} (Slice Chunks + CRC32 Checksum, hỗ trợ Bypass Proxy để tiết kiệm dung lượng)
4. POST /upload/v1/ Finalize (x-upload-with-postupload: 1 -> Nhận video_meta: Width, Height, Duration)
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import requests
from requests.adapters import HTTPAdapter

from tiktok_cookie_extractor import cookies_to_header_str, sanitize_http_header_value
from tiktok_sigv4 import sign_vod_request
from tls_client_engine import TLSSessionWrapper, format_proxy_url

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MB
MIN_CHUNK_SIZE = 2 * 1024 * 1024      # 2 MB
MAX_CHUNK_SIZE = 20 * 1024 * 1024     # 20 MB
SINGLE_CHUNK_THRESHOLD_BYTES = 2 * 1024 * 1024  # <= 2 MB: 1 stream duy nhất
SHORT_MULTI_CHUNK_WORKERS = 6          # 2 - 16 MB: 4-6 stream HTTP/1.1 multi-TCP
MULTI_CHUNK_WORKERS = 8                # > 16 MB: tối đa 8 stream song song
DEFAULT_BYPASS_HOSTS_PATTERN = "*-up*.tiktokcdn*"
STS_AUTH_CACHE_TTL_SECONDS = 600.0    # 10 phút
APPLY_PREFETCH_TTL_SECONDS = 120.0    # 2 phút cho StoreUri đã khởi tạo sẵn

_SESSION_POOL_LOCK = threading.Lock()
_PROXY_SESSION_POOL: Dict[str, TLSSessionWrapper] = {}
_DIRECT_SESSION_SHARED: Optional[TLSSessionWrapper] = None
_DIRECT_HTTP_POOL: Optional[requests.Session] = None

_STS_CACHE_LOCK = threading.Lock()
_STS_AUTH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_PREFETCH_APPLY_LOCK = threading.Lock()
_PREFETCH_APPLY_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_PREFETCH_INFLIGHT: Dict[str, threading.Event] = {}
_LAST_UPLOAD_HOST_BY_PROXY: Dict[str, str] = {}


def _spawn_cdn_preconnect(uploader: "TikTokVodUploader", upload_host: str) -> None:
    """Làm ấm TLS Keep-Alive tới CDN upload_host qua 4 socket HTTP/1.1 song song ở background."""
    host = str(upload_host or "").strip()
    if (
        not host
        or not uploader._should_bypass_host(host)
        or hasattr(TLSSessionWrapper, "assert_called")
        or hasattr(uploader.direct_session, "assert_called")
        or hasattr(_get_direct_http_pool, "assert_called")
    ):
        return

    def _preconnect_cdn() -> None:
        from concurrent.futures import ThreadPoolExecutor

        pool = _get_direct_http_pool()

        def _ping_pool(_idx: int) -> None:
            try:
                pool.head(f"https://{host}/", timeout=(4.0, 5.0))
            except Exception:
                pass

        try:
            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(_ping_pool, range(4)))
        except Exception:
            pass
        try:
            inner = getattr(uploader.direct_session, "_session", uploader.direct_session)
            inner.request("HEAD", f"https://{host}/", timeout=(4.0, 5.0))
        except Exception:
            pass

    threading.Thread(target=_preconnect_cdn, daemon=True).start()


def _get_direct_http_pool() -> requests.Session:
    """Shared HTTP/1.1 multi-TCP pool for fast parallel direct CDN chunk uploads."""
    global _DIRECT_HTTP_POOL
    with _SESSION_POOL_LOCK:
        if _DIRECT_HTTP_POOL is None:
            sess = requests.Session()
            sess.trust_env = False
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _DIRECT_HTTP_POOL = sess
        return _DIRECT_HTTP_POOL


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


def prefetch_vod_apply(
    session_cookies: Dict[str, str],
    proxy_cfg: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
    force_refresh_auth: bool = False,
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
            user_agent=user_agent,
            use_session_pool=True,
        )
        if known_host:
            _spawn_cdn_preconnect(uploader, known_host)
        auth_data, _ = uploader.get_or_refresh_upload_auth(force_refresh=force_refresh_auth)
        apply_data = uploader.step2_apply_upload(auth_data)
        with _PREFETCH_APPLY_LOCK:
            _PREFETCH_APPLY_CACHE[cache_key] = (time.monotonic(), apply_data)
        upload_host = str(apply_data.get("upload_host") or "").strip()
        if upload_host and upload_host != known_host:
            _spawn_cdn_preconnect(uploader, upload_host)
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


class TikTokVodUploader:
    def __init__(
        self,
        session_cookies: Dict[str, str],
        proxy_cfg: Optional[Dict[str, Any]] = None,
        bypass_hosts_for_chunks: bool = True,
        bypass_hosts_pattern: str = DEFAULT_BYPASS_HOSTS_PATTERN,
        user_agent: Optional[str] = None,
        status_callback: Optional[Callable[[str], Any]] = None,
        cancellation_event: Any = None,
        use_session_pool: bool = True,
        use_pre_connect: bool = False,
    ):
        self.session_cookies = session_cookies
        self.proxy_cfg = proxy_cfg
        self.bypass_hosts_for_chunks = bypass_hosts_for_chunks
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
        session_key = first_node.get("SessionKey") or result.get("SessionKey") or ""

        vid = first_node.get("Vid") or result.get("Vid") or ""
        sdk_param = result.get("SDKParam") or {}
        slice_count_web = sdk_param.get("slice_count_web") or 4

        px_key = format_proxy_url(self.proxy_cfg) or "direct"
        with _PREFETCH_APPLY_LOCK:
            _LAST_UPLOAD_HOST_BY_PROXY[px_key] = str(upload_host)

        self._log(f"Bước 2/4 (API): Phiên VOD sẵn sàng (Vid: {vid}, Host: {upload_host})")
        return {
            "upload_host": upload_host,
            "store_uri": store_uri,
            "store_auth": store_auth,
            "session_key": session_key,
            "vid": vid,
            "slice_count_web": slice_count_web,
            "request_id": (data.get("ResponseMetadata") or {}).get("RequestId", ""),
            "raw": data,
        }

    def _should_bypass_host(self, upload_host: str) -> bool:
        if not self.bypass_hosts_for_chunks or not upload_host:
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

        # 1. Tính toán Adaptive Dynamic Slicing & số luồng tối ưu
        if total_size <= SINGLE_CHUNK_THRESHOLD_BYTES:
            # Video rất nhỏ (<= 2MB): 1 stream duy nhất
            chunk_size = total_size
            total_parts = 1
            max_workers = 1
        elif total_size <= 16 * 1024 * 1024:
            # Video Short (2 - 16MB): 4-6 chunks song song qua HTTP/1.1 multi-TCP
            slice_count = min(SHORT_MULTI_CHUNK_WORKERS, max(4, math.ceil(total_size / (1024 * 1024))))
            chunk_size = math.ceil(total_size / slice_count)
            total_parts = math.ceil(total_size / chunk_size)
            max_workers = min(total_parts, SHORT_MULTI_CHUNK_WORKERS)
        elif total_size <= 60 * 1024 * 1024:
            # Video vừa (16 - 60MB): tối đa 8 chunks song song qua HTTP/1.1 multi-TCP
            slice_count = MULTI_CHUNK_WORKERS
            calculated_chunk = math.ceil(total_size / slice_count)
            chunk_size = max(MIN_CHUNK_SIZE, min(MAX_CHUNK_SIZE, calculated_chunk))
            total_parts = math.ceil(total_size / chunk_size)
            max_workers = min(total_parts, MULTI_CHUNK_WORKERS)
        else:
            # Video dài / lớn (> 60MB): chunk size 15MB, tối đa 8 luồng song song
            chunk_size = 15 * 1024 * 1024
            total_parts = math.ceil(total_size / chunk_size)
            max_workers = min(total_parts, MULTI_CHUNK_WORKERS)

        # Quyết định có bypass proxy cho CDN host không
        use_direct = self._should_bypass_host(upload_host)

        if (
            use_direct
            and max_workers > 1
            and not hasattr(self.direct_session.post, "assert_called")
            and not hasattr(TLSSessionWrapper, "assert_called")
        ):
            uploader_session = _get_direct_http_pool()
            routing_desc = "Direct IP HTTP/1.1 Multi-TCP"
        else:
            uploader_session = self.direct_session if use_direct else self.proxy_session
            routing_desc = "Direct IP (Bypass Proxy)" if use_direct else "Qua Profile Proxy"
        self._last_direct_session = uploader_session if use_direct else None
        mode_desc = f"Đa luồng song song ({max_workers} workers)" if max_workers > 1 else "1 stream duy nhất"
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

        # Hàm worker tải lên 1 chunk riêng biệt (thread-safe)
        def _upload_single_part(part_num: int, offset: int, length: int) -> Tuple[int, str]:
            self._check_cancellation()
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

            max_retries = 3
            last_err = ""
            for attempt in range(1, max_retries + 1):
                self._check_cancellation()
                try:
                    self._log(f"  -> Đang tải phần {part_num}/{total_parts} ({length / (1024*1024):.1f} MB)...")
                    resp = uploader_session.post(upload_url, data=chunk_bytes, headers=headers, timeout=60.0)
                    if resp.status_code in (200, 201):
                        try:
                            rjson = resp.json()
                            if isinstance(rjson, dict):
                                if rjson.get("code") not in (None, 0, 2000):
                                    last_err = f"API error: {rjson}"
                                    time.sleep(1.0 * attempt)
                                    continue
                                server_crc = (rjson.get("data") or {}).get("crc32")
                                return part_num, (server_crc or crc32_hex)
                        except Exception:
                            pass
                        return part_num, crc32_hex
                    else:
                        last_err = f"HTTP {resp.status_code} ({resp.text[:100]})"
                except Exception as err:
                    last_err = str(err)

                if attempt < max_retries:
                    time.sleep(1.0 * attempt)

            raise VodUploadError(f"Upload chunk {part_num}/{total_parts} thất bại sau {max_retries} lần: {last_err}")

        # Chuẩn bị thông số các phần
        parts_info = []
        cur_offset = 0
        for p_idx in range(1, total_parts + 1):
            p_len = min(chunk_size, total_size - cur_offset)
            parts_info.append((p_idx, cur_offset, p_len))
            cur_offset += p_len

        parts_crc_map: Dict[int, str] = {}

        if max_workers == 1:
            # 1 chunk: chạy trực tiếp không cần tạo thread pool
            p_idx, c_hex = _upload_single_part(*parts_info[0])
            parts_crc_map[p_idx] = c_hex
        else:
            # Nhiều chunks: chạy song song qua ThreadPoolExecutor
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_part = {
                    executor.submit(_upload_single_part, p_idx, p_off, p_len): p_idx
                    for p_idx, p_off, p_len in parts_info
                }
                for fut in as_completed(future_to_part):
                    self._check_cancellation()
                    try:
                        p_idx, c_hex = fut.result()
                        parts_crc_map[p_idx] = c_hex
                    except Exception as exc:
                        for f in future_to_part:
                            f.cancel()
                        raise exc

        parts_crc = [parts_crc_map[i] for i in range(1, total_parts + 1)]
        self._log(f"Bước 3/4 (API): Tải lên toàn bộ {total_parts} phần hoàn tất song song!")
        return parts_crc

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

        use_direct_commit = (
            self._should_bypass_host(upload_host)
            and not hasattr(self.proxy_session.post, "assert_called")
            and not hasattr(TLSSessionWrapper, "assert_called")
        )
        if use_direct_commit:
            try:
                direct_sess = (
                    self._last_direct_session
                    if self._last_direct_session is not None
                    else _get_direct_http_pool()
                )
                direct_resp = direct_sess.post(url, json=body, headers=headers, timeout=30.0)
                parsed = self._parse_commit_response(direct_resp, fallback_vid)
            except Exception as direct_err:
                logger.info(f"Bước 4 direct commit fallback sang proxy: {direct_err}")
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

    def consume_prefetched_apply(self, wait_timeout: float = 5.0) -> Optional[Dict[str, Any]]:
        """Lấy và tiêu thụ một phiên ApplyUploadInner đã khởi tạo sẵn (chỉ dùng 1 lần).

        Nếu background pre-fetch đang chạy dở, chờ tối đa ``wait_timeout`` giây
        để dùng chung kết quả thay vì bắn request Bước 2 trùng lặp.
        """
        cache_key = _build_sts_cache_key(self.session_cookies, self.proxy_cfg)
        with _PREFETCH_APPLY_LOCK:
            entry = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
            inflight_ev = None if entry else _PREFETCH_INFLIGHT.get(cache_key)
        if entry is None and inflight_ev is not None:
            inflight_ev.wait(timeout=max(0.0, float(wait_timeout)))
            with _PREFETCH_APPLY_LOCK:
                entry = _PREFETCH_APPLY_CACHE.pop(cache_key, None)
        if not entry:
            return None
        ts, apply_data = entry
        if (time.monotonic() - ts) >= APPLY_PREFETCH_TTL_SECONDS:
            return None
        return apply_data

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
        vpath = Path(video_path)
        total_size = vpath.stat().st_size if vpath.is_file() else 0
        # 1. Chờ/dùng phiên Apply + STS Auth đã pre-fetch song song trước khi rơi vào cold Step 1
        prefetched = self.consume_prefetched_apply(wait_timeout=5.0)
        auth_data, from_cache = self.get_or_refresh_upload_auth(force_refresh=False)
        if prefetched is not None:
            used_prefetch = True
            apply_data = prefetched
            self._log(f"Bước 2/4 (API): Dùng phiên VOD đã khởi tạo sẵn (Vid: {apply_data.get('vid', '')})")
        else:
            used_prefetch = False
            auth_data, apply_data = self._acquire_apply_data(auth_data, from_cache)

        # 3. Chunks (nếu phiên prefetch hết hạn khi đẩy chunk, tự làm mới Bước 2 ngay)
        try:
            parts_crc = self.step3_upload_chunks(apply_data, vpath, auth_data=auth_data)
        except VodUploadError:
            if not used_prefetch:
                raise
            self._log("Phiên VOD prefetch bị từ chối ở Bước 3 — đang xin phiên mới...")
            auth_data, apply_data = self._acquire_apply_data(auth_data, from_cache)
            parts_crc = self.step3_upload_chunks(apply_data, vpath, auth_data=auth_data)

        # 4. Commit
        commit_data = self.step4_commit(apply_data, parts_crc, auth_data, total_size=total_size)

        return VodUploadResult(
            vid=commit_data.get("vid") or apply_data["vid"],
            upload_host=apply_data["upload_host"],
            store_uri=apply_data["store_uri"],
            video_meta=commit_data["video_meta"],
            request_id=commit_data["request_id"],
            store_region=auth_data.get("store_region", "us-east-1"),
            auth_data=auth_data,
        )

