"""Module quản lý danh sách YouTube Data API Keys (Multi-Key Pool).

Hỗ trợ nạp nhiều API key, tự động xoay tua thông minh, phân loại lỗi chính xác
(hết quota ngày -> tạm ngưng đến 00:00 UTC; rate limit -> cooldown; lỗi 5xx/timeout -> retry).
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

build = None
HttpError = None


def _get_google_build():
    global build
    if build is None:
        from googleapiclient.discovery import build as _build
        build = _build
    return build


def _is_google_http_error(exc: BaseException) -> bool:
    if HttpError is not None:
        return isinstance(exc, HttpError)
    cls = type(exc)
    return cls.__name__ == "HttpError" and "googleapiclient" in (getattr(cls, "__module__", "") or "")

logger = logging.getLogger(__name__)


def _redact_key(msg: str, key: Optional[str] = None) -> str:
    """Ẩn các chuỗi API key nhạy cảm trong error message hoặc url query params."""
    if not msg:
        return ""
    if key and len(key) >= 6:
        msg = msg.replace(key, f"...{key[-4:]}")
    msg = re.sub(r"([?&]key=)[^& '\"<>]*", r"\1[REDACTED]", msg, flags=re.IGNORECASE)
    msg = re.sub(r"AIza[0-9A-Za-z-_]{30,40}", "AIza[REDACTED]", msg)
    return msg


def _classify_google_api_error(
    info: "ApiKeyInfo",
    key: str,
    status_code: int,
    primary_reason: str,
    all_reasons: List[str],
    all_messages: List[str],
    sanitized_msg: str,
) -> str:
    """Apply consistent Google YouTube Data API v3 error classification to ApiKeyInfo."""
    now = time.time()
    is_invalid_key = (
        any(r in ("keyInvalid", "API_KEY_INVALID") for r in all_reasons)
        or any("api key not valid" in m.lower() or "key not valid" in m.lower() for m in all_messages)
    )
    err_summary = f"[{status_code} {primary_reason}] {sanitized_msg}"[:200]

    # 1. Hết Quota ngày
    if status_code == 403 and any(r in ("quotaExceeded", "dailyLimitExceeded") for r in all_reasons):
        reset_ts = _next_midnight_pacific(now)
        reset_local = datetime.fromtimestamp(reset_ts).strftime("%H:%M %d/%m")
        info.last_error_message = err_summary
        info.status = "QUOTA_EXCEEDED"
        info.quota_exceeded_at = now
        info.quota_resets_at = reset_ts
        info.retry_after = 0.0
        logger.warning(f"[ApiKeyManager] Key ...{key[-6:]} hết quota ngày, tạm ngưng đến 00:00 PT ({reset_local} giờ máy)")
        return "QUOTA_EXCEEDED"

    # 2. Rate Limit ngắn hạn
    if (status_code in (403, 429) and any(r in ("rateLimitExceeded", "userRateLimitExceeded") for r in all_reasons)) or status_code == 429:
        info.last_error_message = err_summary
        info.status = "RATE_LIMITED"
        info.retry_after = now + 60.0  # cooldown 1 phút
        logger.warning(f"[ApiKeyManager] Key ...{key[-6:]} bị rate-limit, cooldown 60s")
        return "RATE_LIMITED"

    # 3. Key không hợp lệ (400 badRequest với API key not valid, 400 keyInvalid, hoặc 401)
    if (status_code == 400 and is_invalid_key) or status_code == 401:
        info.last_error_message = err_summary
        info.status = "INVALID"
        info.quota_resets_at = 0.0
        info.quota_exceeded_at = 0.0
        info.retry_after = 0.0
        logger.error(f"[ApiKeyManager] Key ...{key[-6:]} không hợp lệ hoặc đã bị vô hiệu hóa bởi Google ({status_code} {primary_reason})")
        return "INVALID"

    # 4. API chưa được bật hoặc bị từ chối quyền dịch vụ trên Google Cloud
    if status_code == 403 and (
        any(r in ("accessNotConfigured", "forbidden") for r in all_reasons)
        or any("permission denied on the service" in str(m).lower() for m in all_messages)
    ):
        info.last_error_message = err_summary
        info.status = "DISABLED"
        info.quota_resets_at = 0.0
        info.quota_exceeded_at = 0.0
        info.retry_after = 0.0
        logger.error(f"[ApiKeyManager] Project của key ...{key[-6:]} chưa bật hoặc bị từ chối YouTube Data API v3 ({primary_reason})")
        return "DISABLED"

    # 5. Server error từ Google (500, 502, 503, 504)
    if 500 <= status_code < 600:
        info.last_error_message = err_summary
        logger.warning(f"[ApiKeyManager] Google 5xx ({status_code}) trên key ...{key[-6:]}, giữ key để retry")
        return "SERVER_ERROR"

    # 6. Các lỗi client khác (400 tham số caller, 404 playlistNotFound...) — KHÔNG ghi lên cột lỗi của API Key
    if 400 <= status_code < 500:
        logger.warning(f"[ApiKeyManager] Lỗi client ({status_code} {primary_reason}) trên key ...{key[-6:]}: {sanitized_msg}")
        return "BAD_REQUEST"

    info.last_error_message = err_summary
    return "NETWORK_ERROR"


def _parse_google_error_json(content_str: str) -> Tuple[str, List[str], List[str]]:
    """Parse Google JSON error body into (primary_reason, all_reasons, all_messages)."""
    all_reasons: List[str] = []
    all_messages: List[str] = []
    if content_str:
        all_messages.append(content_str)
        try:
            data = json.loads(content_str)
            if isinstance(data, dict):
                err = data.get("error", {})
                if isinstance(err, dict):
                    top_msg = err.get("message")
                    if top_msg:
                        all_messages.append(str(top_msg))
                    top_status = err.get("status")
                    if top_status:
                        all_reasons.append(str(top_status))

                    errors_list = err.get("errors", [])
                    if isinstance(errors_list, list):
                        for e_item in errors_list:
                            if isinstance(e_item, dict):
                                r = e_item.get("reason")
                                if r:
                                    all_reasons.append(str(r))
                                m = e_item.get("message")
                                if m:
                                    all_messages.append(str(m))
        except Exception:
            pass
    primary_reason = all_reasons[0] if all_reasons else "unknown"
    return primary_reason, all_reasons, all_messages


def _parse_google_http_error(exc: Any) -> Tuple[int, str, List[str], List[str]]:
    """Phân tích phòng thủ payload lỗi của Google HttpError.

    Trả về:
        (status_code, primary_reason, all_reasons, all_messages)
    """
    status_code = getattr(exc.resp, "status", 0) if hasattr(exc, "resp") else 0
    content_str = ""
    try:
        raw = getattr(exc, "content", b"")
        if isinstance(raw, (bytes, bytearray)):
            content_str = raw.decode("utf-8", errors="replace")
        elif raw:
            content_str = str(raw)
    except Exception:
        content_str = ""

    primary_reason, all_reasons, json_msgs = _parse_google_error_json(content_str)
    all_messages: List[str] = [str(exc)] + json_msgs
    return status_code, primary_reason, all_reasons, all_messages


def _us_pacific_dst_bounds_utc(year: int) -> Tuple[datetime, datetime]:
    """Trả về (dst_start_utc, dst_end_utc) theo luật DST Mỹ (2nd Sun Mar 02:00 PST, 1st Sun Nov 02:00 PDT)."""
    march_1 = datetime(year, 3, 1, tzinfo=timezone.utc)
    second_sun_mar = 1 + ((6 - march_1.weekday()) % 7) + 7
    dst_start = datetime(year, 3, second_sun_mar, 10, 0, 0, tzinfo=timezone.utc)

    nov_1 = datetime(year, 11, 1, tzinfo=timezone.utc)
    first_sun_nov = 1 + ((6 - nov_1.weekday()) % 7)
    dst_end = datetime(year, 11, first_sun_nov, 9, 0, 0, tzinfo=timezone.utc)
    return dst_start, dst_end


def _pacific_offset_hours(dt_utc: datetime) -> int:
    dst_start, dst_end = _us_pacific_dst_bounds_utc(dt_utc.year)
    return -7 if (dst_start <= dt_utc < dst_end) else -8


def _pacific_midnight_utc_ts_fallback(local_date) -> float:
    probe_utc = datetime(local_date.year, local_date.month, local_date.day, 8, 0, 0, tzinfo=timezone.utc)
    offset_hours = _pacific_offset_hours(probe_utc)
    midnight_utc = datetime(local_date.year, local_date.month, local_date.day, 0, 0, 0, tzinfo=timezone.utc) - timedelta(hours=offset_hours)
    return midnight_utc.timestamp()


def _pacific_tz():
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo("America/Los_Angeles")
    except Exception:
        return None


def _pacific_midnight_bounds(now_ts: Optional[float] = None) -> Tuple[float, float]:
    """Trả về (prev_midnight_pt, next_midnight_pt) theo timestamp UTC cho múi giờ America/Los_Angeles."""
    ts = time.time() if now_ts is None else float(now_ts)
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    tz = _pacific_tz()
    if tz is not None:
        pt_now = dt_utc.astimezone(tz)
        today = pt_now.date()
        tomorrow = today + timedelta(days=1)
        prev_ts = datetime(today.year, today.month, today.day, 0, 0, 0, tzinfo=tz).timestamp()
        next_ts = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, 0, tzinfo=tz).timestamp()
        return prev_ts, next_ts

    # Fallback thuần Python (không cần tzdata)
    offset_hours = _pacific_offset_hours(dt_utc)
    pt_date = (dt_utc + timedelta(hours=offset_hours)).date()
    return (
        _pacific_midnight_utc_ts_fallback(pt_date),
        _pacific_midnight_utc_ts_fallback(pt_date + timedelta(days=1)),
    )


def _prev_midnight_pacific(now_ts: Optional[float] = None) -> float:
    return _pacific_midnight_bounds(now_ts)[0]


def _next_midnight_pacific(now_ts: Optional[float] = None) -> float:
    """Trả về timestamp của 00:00 Pacific Time (PT) tiếp theo — đúng giờ Google reset quota YouTube Data API v3."""
    return _pacific_midnight_bounds(now_ts)[1]


def _next_midnight_utc() -> float:
    """Giữ lại để tương thích ngược; logic reset quota hiện dùng _next_midnight_pacific()."""
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


@dataclass
class ApiKeyInfo:
    key: str
    status: str = "ACTIVE"  # "ACTIVE", "QUOTA_EXCEEDED", "RATE_LIMITED", "INVALID", "DISABLED"
    last_used_at: float = 0.0
    retry_after: float = 0.0
    quota_resets_at: float = 0.0
    quota_exceeded_at: float = 0.0
    consecutive_errors: int = 0
    last_error_message: str = ""

    def _recover_quota_to_active(self) -> bool:
        self.status = "ACTIVE"
        self.quota_resets_at = 0.0
        self.quota_exceeded_at = 0.0
        self.consecutive_errors = 0
        self.last_error_message = ""
        return True

    def is_usable(self, now: Optional[float] = None) -> bool:
        now_ts = time.time() if now is None else float(now)
        if self.status == "ACTIVE":
            return True
        if self.status == "QUOTA_EXCEEDED":
            # 1. Đã tới hoặc vượt qua quota_resets_at đã lưu
            if self.quota_resets_at and now_ts >= self.quota_resets_at:
                return self._recover_quota_to_active()

            prev_pt, next_pt = _pacific_midnight_bounds(now_ts)
            # 2. Record mới có quota_exceeded_at nằm trước mốc 00:00 PT gần nhất -> Google đã reset
            if self.quota_exceeded_at > 0 and self.quota_exceeded_at < prev_pt:
                return self._recover_quota_to_active()

            # 3. Record cũ v1.5.32 lưu theo mốc 00:00 UTC (chưa có quota_exceeded_at)
            if (
                self.quota_exceeded_at == 0.0
                and self.quota_resets_at > 0.0
                and int(round(self.quota_resets_at)) % 86400 == 0
            ):
                if 0.0 < self.last_used_at < prev_pt and self.quota_resets_at <= prev_pt + 86400.0:
                    return self._recover_quota_to_active()
                if self.last_used_at >= prev_pt and self.quota_resets_at != next_pt:
                    self.quota_resets_at = next_pt
            return False
        if self.status == "RATE_LIMITED":
            if self.retry_after and now_ts >= self.retry_after:
                self.status = "ACTIVE"
                self.retry_after = 0.0
                self.consecutive_errors = 0
                return True
            return False
        return False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ApiKeyInfo":
        return cls(
            key=str(data.get("key") or "").strip(),
            status=str(data.get("status") or "ACTIVE"),
            last_used_at=float(data.get("last_used_at") or 0.0),
            retry_after=float(data.get("retry_after") or 0.0),
            quota_resets_at=float(data.get("quota_resets_at") or 0.0),
            quota_exceeded_at=float(data.get("quota_exceeded_at") or 0.0),
            consecutive_errors=int(data.get("consecutive_errors") or 0),
            last_error_message=str(data.get("last_error_message") or ""),
        )


class ApiKeyManager:
    """Quản lý thread-safe pool các API Key của YouTube."""

    AUTO_PROBE_COOLDOWN_SEC: float = 600.0
    AUTO_PROBE_CANARY_COUNT: int = 3
    VERIFIED_ACTIVE_GUARD_SEC: float = 30.0

    def __init__(self, keys: Optional[List[str]] = None) -> None:
        self._lock = threading.RLock()
        self._keys_map: Dict[str, ApiKeyInfo] = {}
        self._rr_index: int = 0
        self._client_cache: Dict[str, Any] = {}
        self._thread_local = threading.local()
        self._verified_active_at: Dict[str, float] = {}
        self._last_auto_probe_at: float = 0.0
        self._auto_probe_running: bool = False
        self._auto_probe_thread: Optional[threading.Thread] = None
        if keys:
            for k in keys:
                self.add_key(k)

    def _get_thread_client_cache(self) -> Dict[str, Any]:
        if not hasattr(self._thread_local, "clients"):
            self._thread_local.clients = {}
        return self._thread_local.clients

    def invalidate_thread_client(self, key: str) -> None:
        """Hủy client trong cache của thread hiện tại khi socket bị reset hoặc lỗi transport."""
        key = str(key or "").strip()
        cache = self._get_thread_client_cache()
        cache.pop(key, None)
        with self._lock:
            self._client_cache.pop(key, None)

    def add_key(self, key: str) -> bool:
        key = str(key or "").strip()
        if not key:
            return False
        with self._lock:
            if key not in self._keys_map:
                self._keys_map[key] = ApiKeyInfo(key=key)
                return True
            return False

    def remove_key(self, key: str) -> bool:
        key = str(key or "").strip()
        with self._lock:
            self._client_cache.pop(key, None)
            self._verified_active_at.pop(key, None)
            self.invalidate_thread_client(key)
            if key in self._keys_map:
                del self._keys_map[key]
                return True
            return False

    def get_keys(self) -> List[str]:
        with self._lock:
            return list(self._keys_map.keys())

    def get_all_status(self) -> List[Dict[str, Any]]:
        with self._lock:
            now = time.time()
            res = []
            for info in self._keys_map.values():
                prev_status = info.status
                usable = info.is_usable(now)
                if prev_status != "ACTIVE" and usable and info.status == "ACTIVE":
                    self._verified_active_at[info.key] = now
                res.append(info.to_dict())
            return res

    def get_active_key(self) -> Optional[str]:
        with self._lock:
            if not self._keys_map:
                return None
            now = time.time()
            keys_list = list(self._keys_map.values())
            n = len(keys_list)

            # Round-robin scan to find next usable key
            for step in range(n):
                idx = (self._rr_index + step) % n
                candidate = keys_list[idx]
                prev_status = candidate.status
                if candidate.is_usable(now):
                    if prev_status != "ACTIVE" and candidate.status == "ACTIVE":
                        self._verified_active_at[candidate.key] = now
                    self._rr_index = (idx + 1) % n
                    candidate.last_used_at = now
                    return candidate.key

            return None

    def get_youtube_client(self, api_key: Optional[str] = None):
        chosen_key = str(api_key or "").strip()
        if not chosen_key:
            chosen_key = self.get_active_key() or ""
        if not chosen_key:
            raise ValueError("Không có YouTube API key khả dụng (hết quota, rate limited hoặc chưa nhập)")

        # Ưu tiên client cách ly theo thread để tránh race condition trên socket httplib2
        cache = self._get_thread_client_cache()
        client = cache.get(chosen_key)
        if client is not None:
            return client

        client = _get_google_build()("youtube", "v3", developerKey=chosen_key, cache_discovery=False)
        cache[chosen_key] = client
        with self._lock:
            self._client_cache[chosen_key] = client
        return client

    def mark_key_success(self, key: str) -> None:
        """Đặt lại bộ đếm lỗi liên tiếp sau khi gọi API thành công."""
        key = str(key or "").strip()
        if not key:
            return
        with self._lock:
            info = self._keys_map.get(key)
            if info:
                info.consecutive_errors = 0

    def handle_rest_error(self, key: str, status_code: int, response_text: str) -> str:
        """Phân tích lỗi HTTP REST từ YouTube Data API v3 và cập nhật trạng thái key."""
        key = str(key or "").strip()
        with self._lock:
            info = self._keys_map.get(key)
            if not info:
                return "Key không tồn tại trong pool"
            primary_reason, all_reasons, all_messages = _parse_google_error_json(str(response_text or ""))
            sanitized_msg = _redact_key(str(response_text or "")[:200], key)
            err_type = _classify_google_api_error(
                info=info,
                key=key,
                status_code=int(status_code or 0),
                primary_reason=primary_reason,
                all_reasons=all_reasons,
                all_messages=all_messages,
                sanitized_msg=sanitized_msg,
            )
            if err_type != "BAD_REQUEST":
                info.consecutive_errors += 1
            return err_type

    def handle_api_error(self, key: str, exc: Exception) -> str:
        """Phân tích lỗi từ Google API và cập nhật trạng thái của key."""
        key = str(key or "").strip()
        with self._lock:
            info = self._keys_map.get(key)
            if not info:
                return "Key không tồn tại trong pool"

            if _is_google_http_error(exc):
                status_code, primary_reason, all_reasons, all_messages = _parse_google_http_error(exc)
                sanitized_msg = _redact_key(str(exc), key)
                err_type = _classify_google_api_error(
                    info=info,
                    key=key,
                    status_code=status_code,
                    primary_reason=primary_reason,
                    all_reasons=all_reasons,
                    all_messages=all_messages,
                    sanitized_msg=sanitized_msg,
                )
                if err_type != "BAD_REQUEST":
                    info.consecutive_errors += 1
                return err_type

            # Lỗi mạng / timeout / connection reset (socket exception thực tế)
            info.consecutive_errors += 1
            self.invalidate_thread_client(key)
            info.last_error_message = _redact_key(str(exc), key)[:200]
            logger.warning(f"[ApiKeyManager] Lỗi mạng/socket trên key ...{key[-6:]}: {_redact_key(str(exc), key)}")
            return "NETWORK_ERROR"

    def execute_with_pool(
        self,
        request_builder: Callable[[Any], Any],
        action_desc: str = "YouTube API Request",
        max_key_rotations: int = 3,
        max_network_retries: int = 2,
        deadline_seconds: float = 30.0,
    ) -> Any:
        """Thực thi một request Google YouTube API với cơ chế tự động xoay key và retry mạng.
        
        Quy trình:
        1. Thuê key khả dụng từ pool (round-robin).
        2. Dựng và gửi request qua client riêng của thread.
        3. Nếu gặp WinError 10054 / ConnectionResetError / timeout: hủy client cũ của thread và retry với backoff.
        4. Nếu gặp Quota Exceeded (403) hoặc Rate Limit (429): gọi handle_api_error và tự động xoay sang key kế tiếp.
        5. Nếu gặp lỗi tham số BadRequest (400) hoặc lỗi logic người dùng: ném lỗi ngay lập tức, không xoay key mù quáng.
        """
        start_time = time.monotonic()
        attempted_keys: Set[str] = set()
        rotations_left = max_key_rotations
        last_error: Optional[Exception] = None

        while rotations_left >= 0:
            if time.monotonic() - start_time > deadline_seconds:
                raise TimeoutError(f"Hết thời gian chờ {deadline_seconds}s khi thực thi {action_desc} qua API pool")

            # 1. Chọn key khả dụng chưa thử trong operation này
            chosen_key: Optional[str] = None
            with self._lock:
                now = time.time()
                keys_list = list(self._keys_map.values())
                n = len(keys_list)
                for step in range(n):
                    idx = (self._rr_index + step) % n
                    candidate = keys_list[idx]
                    if candidate.key not in attempted_keys and candidate.is_usable(now):
                        self._rr_index = (idx + 1) % n
                        candidate.last_used_at = now
                        chosen_key = candidate.key
                        break

            if not chosen_key:
                if not attempted_keys:
                    raise ValueError(f"Không có YouTube API key nào khả dụng trong pool để thực thi {action_desc}")
                break

            attempted_keys.add(chosen_key)

            # 2. Thử thực thi với key đã chọn (kèm retry mạng cho socket 10054)
            network_retries_left = max_network_retries

            while network_retries_left >= 0:
                if time.monotonic() - start_time > deadline_seconds:
                    raise TimeoutError(f"Hết thời gian chờ {deadline_seconds}s khi thực thi {action_desc}")

                client = self.get_youtube_client(chosen_key)
                try:
                    req = request_builder(client)
                    if hasattr(req, "execute") and callable(getattr(req, "execute")):
                        res = req.execute(num_retries=0)
                    else:
                        res = req
                    # Thành công: reset consecutive_errors cho key này
                    with self._lock:
                        if chosen_key in self._keys_map:
                            self._keys_map[chosen_key].consecutive_errors = 0
                    return res

                except (ConnectionResetError, ConnectionError, OSError, socket.error) as net_err:
                    last_error = net_err
                    # Đóng và loại bỏ transport client bị reset socket trong thread
                    self.invalidate_thread_client(chosen_key)
                    if network_retries_left > 0:
                        network_retries_left -= 1
                        logger.warning(
                            f"[ApiKeyManager] Socket bị reset ({net_err}) trên key ...{chosen_key[-4:]} khi {action_desc}, "
                            f"đang thử lại socket mới ({network_retries_left} lượt còn lại)..."
                        )
                        time.sleep(0.3)
                        continue
                    else:
                        # Hết lượt retry mạng trên key này -> ghi nhận network error và thử xoay key
                        self.handle_api_error(chosen_key, net_err)
                        break

                except Exception as unk_err:
                    if _is_google_http_error(unk_err):
                        http_err = unk_err
                        last_error = http_err
                        err_type = self.handle_api_error(chosen_key, http_err)
                        if err_type in ("QUOTA_EXCEEDED", "RATE_LIMITED", "INVALID", "DISABLED"):
                            logger.warning(
                                f"[ApiKeyManager] Key ...{chosen_key[-4:]} bị {err_type} khi {action_desc}. "
                                f"Đang tự động xoay sang key kế tiếp trong pool..."
                            )
                            break
                        elif err_type == "SERVER_ERROR":
                            if network_retries_left > 0:
                                network_retries_left -= 1
                                time.sleep(0.5)
                                continue
                            break
                        else:
                            # BadRequest (400) hoặc lỗi caller: ném ngay lập tức, không xoay key mù quáng
                            raise

                    last_error = unk_err
                    err_str = str(unk_err).lower()
                    if any(term in err_str for term in ("10054", "connection aborted", "forcibly closed", "reset by peer")):
                        self.invalidate_thread_client(chosen_key)
                        if network_retries_left > 0:
                            network_retries_left -= 1
                            time.sleep(0.3)
                            continue
                    raise

            rotations_left -= 1

        if last_error:
            raise last_error
        raise RuntimeError(f"Toàn bộ API key trong pool đều không thể hoàn thành {action_desc}")

    def test_key(self, api_key: str) -> Tuple[bool, str]:
        """Kiểm tra tính hợp lệ của một key độc lập (không giữ _lock khi gọi mạng)."""
        key = str(api_key or "").strip()
        if not key:
            return False, "Key rỗng"
        try:
            yt = _get_google_build()("youtube", "v3", developerKey=key, cache_discovery=False)
            yt.channels().list(part="id", id="UC_x5XG1OV2P6uZZ5FSM9Ttw").execute()
            with self._lock:
                info = self._keys_map.get(key)
                if info is not None:
                    info.status = "ACTIVE"
                    info.last_error_message = ""
                    info.consecutive_errors = 0
                    info.retry_after = 0.0
                    info.quota_resets_at = 0.0
                    info.quota_exceeded_at = 0.0
                    self._verified_active_at[key] = time.time()
            return True, "API Key hợp lệ và hoạt động tốt."
        except Exception as e:
            if not _is_google_http_error(e):
                safe_msg = _redact_key(str(e), key)[:180]
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        # Không ghi đè key đang ACTIVE thành INVALID khi lỗi mạng tạm thời
                        info.last_error_message = f"[NETWORK] {safe_msg}"[:200]
                return False, f"Lỗi mạng tạm thời khi kiểm tra key: {safe_msg}"
            status_code, primary_reason, all_reasons, all_messages = _parse_google_http_error(e)
            sanitized = _redact_key(str(e), key)
            err_summary = f"[{status_code} {primary_reason}] {sanitized}"[:200]
            if status_code == 403 and any(r in ("quotaExceeded", "dailyLimitExceeded") for r in all_reasons):
                now = time.time()
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        info.status = "QUOTA_EXCEEDED"
                        info.quota_exceeded_at = now
                        info.quota_resets_at = _next_midnight_pacific(now)
                        info.retry_after = 0.0
                        info.last_error_message = err_summary
                return False, "API Key hợp lệ nhưng đã hết quota ngày."
            if (status_code in (403, 429) and any(r in ("rateLimitExceeded", "userRateLimitExceeded") for r in all_reasons)) or status_code == 429:
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        info.status = "RATE_LIMITED"
                        info.retry_after = time.time() + 60.0
                        info.last_error_message = err_summary
                return False, "API Key tạm bị giới hạn tốc độ (429), cooldown 60 giây."
            if status_code == 403 and (
                any(r in ("accessNotConfigured", "forbidden") for r in all_reasons)
                or any("permission denied on the service" in str(m).lower() for m in all_messages)
            ):
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        info.status = "DISABLED"
                        info.quota_resets_at = 0.0
                        info.quota_exceeded_at = 0.0
                        info.retry_after = 0.0
                        info.last_error_message = err_summary
                return False, "Chưa bật hoặc bị từ chối quyền YouTube Data API v3 trên Google Cloud Console."
            is_invalid = (
                status_code == 401
                or any(r in ("keyInvalid", "API_KEY_INVALID") for r in all_reasons)
                or any("api key not valid" in m.lower() or "key not valid" in m.lower() for m in all_messages)
            )
            if (status_code in (400, 401)) and is_invalid:
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        info.status = "INVALID"
                        info.quota_resets_at = 0.0
                        info.quota_exceeded_at = 0.0
                        info.retry_after = 0.0
                        info.last_error_message = err_summary
                return False, "API Key không hợp lệ hoặc đã bị vô hiệu hóa bởi Google."
            if 500 <= status_code < 600:
                with self._lock:
                    info = self._keys_map.get(key)
                    if info is not None:
                        info.last_error_message = err_summary
                return False, f"Lỗi máy chủ Google ({status_code} {primary_reason}), giữ nguyên trạng thái key."
            with self._lock:
                info = self._keys_map.get(key)
                if info is not None:
                    info.last_error_message = err_summary
            return False, f"Lỗi Google API: {primary_reason} ({status_code})"

    def load_from_config(self, cfg: Dict[str, Any]) -> None:
        """Nạp danh sách keys từ config với cơ chế Non-Destructive Merge (bảo tồn trạng thái runtime)."""
        with self._lock:
            raw_keys = cfg.get("api_keys") or []
            meta_pool = cfg.get("api_keys_pool") or []

            # Tập hợp các key hợp lệ từ config (giữ nguyên thứ tự xuất hiện)
            ordered_keys: List[str] = []
            seen_keys: Set[str] = set()
            meta_dict: Dict[str, Dict[str, Any]] = {}
            if isinstance(meta_pool, list):
                for item in meta_pool:
                    if isinstance(item, dict) and item.get("key"):
                        k_str = str(item["key"]).strip()
                        if k_str and k_str not in seen_keys:
                            seen_keys.add(k_str)
                            ordered_keys.append(k_str)
                            meta_dict[k_str] = item

            if isinstance(raw_keys, list):
                for k in raw_keys:
                    k_str = str(k).strip()
                    if k_str and k_str not in seen_keys:
                        seen_keys.add(k_str)
                        ordered_keys.append(k_str)

            # 1. Loại bỏ các key không còn trong config
            for existing_key in list(self._keys_map.keys()):
                if existing_key not in seen_keys:
                    del self._keys_map[existing_key]
                    self._client_cache.pop(existing_key, None)
                    self.invalidate_thread_client(existing_key)

            # 2. Thêm key mới hoặc cập nhật key cũ mà KHÔNG ghi đè trạng thái runtime đang sống
            for k in ordered_keys:
                if k not in self._keys_map:
                    if k in meta_dict:
                        self._keys_map[k] = ApiKeyInfo.from_dict(meta_dict[k])
                    else:
                        self._keys_map[k] = ApiKeyInfo(key=k)
                else:
                    curr = self._keys_map[k]
                    # Nếu key trong bộ nhớ đang ACTIVE nhưng file config đã lưu trạng thái lỗi hợp lệ
                    # (bỏ qua nếu key vừa được xác thực/hồi phục trong RAM gần đây để tránh race ghi đè ngược)
                    if curr.status == "ACTIVE" and k in meta_dict:
                        now = time.time()
                        verified_at = self._verified_active_at.get(k, 0.0)
                        if verified_at > 0.0 and 0.0 <= (now - verified_at) < self.VERIFIED_ACTIVE_GUARD_SEC:
                            continue
                        meta_info = ApiKeyInfo.from_dict(meta_dict[k])
                        if meta_info.status != "ACTIVE":
                            if not meta_info.is_usable(now):
                                curr.status = meta_info.status
                                curr.retry_after = meta_info.retry_after
                                curr.quota_resets_at = meta_info.quota_resets_at
                                curr.quota_exceeded_at = meta_info.quota_exceeded_at
                                curr.last_error_message = meta_info.last_error_message

    def save_to_config(self, cfg: Dict[str, Any]) -> None:
        with self._lock:
            cfg["api_keys"] = [k for k in self._keys_map.keys()]
            cfg["api_keys_pool"] = [info.to_dict() for info in self._keys_map.values()]

    def maybe_start_exhausted_pool_probe(
        self,
        on_complete: Optional[Callable[[int, int, int], None]] = None,
        *,
        cooldown_sec: Optional[float] = None,
        canary_count: Optional[int] = None,
        max_workers: int = 2,
        force: bool = False,
    ) -> bool:
        """Khi cả pool cạn sạch (0 key khả dụng), tự probe nhẹ tối đa 3 canary QUOTA_EXCEEDED cũ nhất trên daemon thread.

        Nếu ít nhất 1 canary sống lại -> kiểm tra tiếp các key QUOTA_EXCEEDED còn lại.
        Không tự probe INVALID / DISABLED.
        """
        cd = self.AUTO_PROBE_COOLDOWN_SEC if cooldown_sec is None else float(cooldown_sec)
        c_count = self.AUTO_PROBE_CANARY_COUNT if canary_count is None else max(1, int(canary_count))
        with self._lock:
            if self._auto_probe_running:
                return False
            now = time.time()
            if not force and self._last_auto_probe_at > 0.0 and (now - self._last_auto_probe_at) < cd:
                return False
            if not self._keys_map:
                return False
            any_usable = False
            for info in self._keys_map.values():
                prev_status = info.status
                if info.is_usable(now):
                    if prev_status != "ACTIVE" and info.status == "ACTIVE":
                        self._verified_active_at[info.key] = now
                    any_usable = True
            if any_usable:
                return False
            quota_items = [
                (info.quota_exceeded_at or info.last_used_at or 0.0, k)
                for k, info in self._keys_map.items()
                if info.status == "QUOTA_EXCEEDED"
            ]
            if not quota_items:
                return False
            quota_items.sort(key=lambda pair: pair[0])
            quota_keys = [k for _ts, k in quota_items]
            self._auto_probe_running = True
            self._last_auto_probe_at = now

        def _probe_worker() -> None:
            recovered = 0
            checked = 0
            any_changed = False
            try:
                canaries = quota_keys[:c_count]
                rest = quota_keys[c_count:]
                any_canary_active = False

                for k in canaries:
                    with self._lock:
                        prev_st = self._keys_map[k].status if k in self._keys_map else ""
                    ok, _msg = self.test_key(k)
                    checked += 1
                    with self._lock:
                        new_st = self._keys_map[k].status if k in self._keys_map else ""
                    if ok:
                        recovered += 1
                        any_canary_active = True
                    if new_st != prev_st:
                        any_changed = True

                if any_canary_active and rest:
                    workers = max(1, min(int(max_workers or 2), len(rest)))
                    with ThreadPoolExecutor(max_workers=workers) as ex:
                        prev_map = {}
                        with self._lock:
                            for k in rest:
                                prev_map[k] = self._keys_map[k].status if k in self._keys_map else ""
                        futs = {ex.submit(self.test_key, k): k for k in rest}
                        for fut in as_completed(futs):
                            k = futs[fut]
                            checked += 1
                            try:
                                ok, _msg = fut.result()
                            except Exception:
                                ok = False
                            with self._lock:
                                new_st = self._keys_map[k].status if k in self._keys_map else ""
                            if ok:
                                recovered += 1
                            if new_st != prev_map.get(k, ""):
                                any_changed = True
            finally:
                with self._lock:
                    self._auto_probe_running = False
            if on_complete and (any_changed or recovered > 0):
                try:
                    on_complete(recovered, checked, len(quota_keys))
                except Exception:
                    pass

        th = threading.Thread(target=_probe_worker, name="api-pool-auto-probe", daemon=True)
        self._auto_probe_thread = th
        th.start()
        return True
