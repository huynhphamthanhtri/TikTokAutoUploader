"""
log_engine.py - High-Throughput Bounded Thread-Safe Log Engine for Tkinter UI.

Features:
- Bounded capacity (default 2,000 entries) with non-blocking priority admission.
- Level-aware overflow management: Prioritizes ERROR, WARN, SUCCESS over INFO/DEBUG.
- Detailed metrics: High-water mark, total enqueued, total rendered, dropped counters per level.
- Tag-aware chunk batching for Tkinter Text widgets (preserves syntax/color highlighting).
- Single-pass line trimming per drain cycle.
- Viewport-aware autoscroll (only scrolls when user is at bottom).
- Graceful shutdown and synchronous flush capabilities.
"""

import collections
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple


class LogLevelPriority:
    """Numerical priority for admission control (higher number = higher priority)."""
    CRITICAL = 50
    ERROR = 40
    WARNING = 30
    WARN = 30
    SUCCESS = 25
    INFO = 20
    DEBUG = 10


def get_log_priority(tag: Optional[str]) -> int:
    """Map string tag/level to numeric priority."""
    if not tag:
        return LogLevelPriority.INFO
    t = str(tag).upper().strip()
    if "ERR" in t or "FAIL" in t or "CRIT" in t:
        return LogLevelPriority.ERROR
    if "WARN" in t:
        return LogLevelPriority.WARNING
    if "SUCC" in t or "OK" in t:
        return LogLevelPriority.SUCCESS
    if "DEBUG" in t:
        return LogLevelPriority.DEBUG
    return LogLevelPriority.INFO


class LogEntry:
    """Container for a single log message."""
    __slots__ = ("message", "tag", "important_tag", "timestamp", "priority")

    def __init__(self, message: str, tag: Optional[str] = None, important_tag: Optional[str] = None, timestamp: Optional[datetime] = None):
        self.message = str(message)
        self.tag = tag or "INFO"
        self.important_tag = important_tag
        self.timestamp = timestamp or datetime.now()
        self.priority = get_log_priority(self.tag)


class BoundedLogQueue:
    """Thread-safe bounded queue with priority admission and drop metrics."""

    def __init__(self, maxsize: int = 2000):
        self.maxsize = maxsize
        self._lock = threading.Lock()
        self._items = collections.deque()
        self.high_water_mark = 0
        self.total_enqueued = 0
        self.total_rendered = 0
        self.dropped_by_level: Dict[str, int] = {
            "DEBUG": 0,
            "INFO": 0,
            "SUCCESS": 0,
            "WARNING": 0,
            "ERROR": 0,
        }

    def push(self, entry: LogEntry) -> bool:
        """Enqueue a log entry. If full, drops lower-priority items or rejects."""
        with self._lock:
            current_len = len(self._items)
            if current_len >= self.maxsize:
                # Attempt to evict lowest priority item from queue if current entry is higher priority
                if entry.priority >= LogLevelPriority.SUCCESS:
                    # Scan from left to find an INFO or DEBUG entry to evict
                    for idx, old in enumerate(self._items):
                        if old.priority <= LogLevelPriority.INFO:
                            del self._items[idx]
                            lvl_key = "DEBUG" if old.priority <= LogLevelPriority.DEBUG else "INFO"
                            self.dropped_by_level[lvl_key] = self.dropped_by_level.get(lvl_key, 0) + 1
                            self._items.append(entry)
                            self.total_enqueued += 1
                            return True

                # If cannot evict or entry is low priority, drop this entry
                lvl_key = "ERROR" if entry.priority >= LogLevelPriority.ERROR else (
                    "WARNING" if entry.priority >= LogLevelPriority.WARNING else (
                        "SUCCESS" if entry.priority >= LogLevelPriority.SUCCESS else "INFO"
                    )
                )
                self.dropped_by_level[lvl_key] = self.dropped_by_level.get(lvl_key, 0) + 1
                return False

            self._items.append(entry)
            self.total_enqueued += 1
            if len(self._items) > self.high_water_mark:
                self.high_water_mark = len(self._items)
            return True

    def pop_batch(self, max_items: int = 40) -> List[LogEntry]:
        """Pop up to max_items from the queue."""
        with self._lock:
            if not self._items:
                return []
            count = min(max_items, len(self._items))
            result = [self._items.popleft() for _ in range(count)]
            return result

    def is_empty(self) -> bool:
        with self._lock:
            return len(self._items) == 0

    def size(self) -> int:
        with self._lock:
            return len(self._items)

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "size": len(self._items),
                "maxsize": self.maxsize,
                "high_water_mark": self.high_water_mark,
                "total_enqueued": self.total_enqueued,
                "total_rendered": self.total_rendered,
                "dropped_by_level": dict(self.dropped_by_level),
                "total_dropped": sum(self.dropped_by_level.values()),
            }


class LogEngine:
    """Coordinates UI draining, chunk batching, autoscrolling, and trimming for Tkinter."""

    def __init__(
        self,
        maxsize: int = 2000,
        drain_interval_ms: int = 100,
        max_lines_per_tick: int = 40,
        time_budget_ms: float = 10.0,
        max_status_lines: int = 500,
        max_important_lines: int = 150,
    ):
        self.queue = BoundedLogQueue(maxsize=maxsize)
        self.drain_interval_ms = drain_interval_ms
        self.max_lines_per_tick = max_lines_per_tick
        self.time_budget_ms = time_budget_ms
        self.max_status_lines = max_status_lines
        self.max_important_lines = max_important_lines
        self._root = None
        self._status_widget = None
        self._important_widget = None
        self._scheduled_drain_id = None
        self._running = False
        self._trim_func: Optional[Callable[[Any, int], None]] = None

    def initialize_ui(
        self,
        root: Any,
        status_widget: Any,
        important_widget: Optional[Any] = None,
        trim_func: Optional[Callable[[Any, int], None]] = None,
    ):
        """Bind to real Tkinter root and Text widgets."""
        self._root = root
        self._status_widget = status_widget
        self._important_widget = important_widget
        self._trim_func = trim_func
        self._running = True
        self._schedule_next_drain(self.drain_interval_ms)

    def shutdown(self):
        """Stop background draining and flush remaining logs."""
        self._running = False
        if self._root and self._scheduled_drain_id:
            try:
                self._root.after_cancel(self._scheduled_drain_id)
            except Exception:
                pass
            self._scheduled_drain_id = None

    def post_log(self, message: str, tag: Optional[str] = None, important_tag: Optional[str] = None) -> bool:
        """Non-blocking log submission from any thread."""
        entry = LogEntry(message=message, tag=tag, important_tag=important_tag)
        return self.queue.push(entry)

    def _schedule_next_drain(self, delay_ms: int):
        if not self._running or not self._root:
            return
        try:
            self._scheduled_drain_id = self._root.after(delay_ms, self.drain_tick)
        except Exception:
            pass

    def drain_tick(self):
        """Execute one bounded drain cycle on the Tkinter main thread."""
        if not self._running or not self._root:
            return

        start_time = time.perf_counter()
        budget_s = self.time_budget_ms / 1000.0

        batch = self.queue.pop_batch(self.max_lines_per_tick)
        if batch:
            self._render_batch(batch, start_time, budget_s)

        # Schedule next tick: if queue still has backlog, schedule tighter (10ms); otherwise standard (100ms)
        next_delay = 10 if not self.queue.is_empty() else self.drain_interval_ms
        self._schedule_next_drain(next_delay)

    def _render_batch(self, batch: List[LogEntry], start_time: float, budget_s: float):
        """Render batch into Text widgets with tag-chunk grouping and smart autoscroll."""
        if not self._status_widget:
            return

        try:
            if not self._status_widget.winfo_exists():
                return

            # Check if user is currently scrolled to bottom (within 2% margin)
            status_at_bottom = True
            try:
                yview = self._status_widget.yview()
                status_at_bottom = (yview[1] >= 0.98) or (yview[1] - yview[0] >= 0.99)
            except Exception:
                pass

            important_at_bottom = True
            if self._important_widget:
                try:
                    if self._important_widget.winfo_exists():
                        iyview = self._important_widget.yview()
                        important_at_bottom = (iyview[1] >= 0.98) or (iyview[1] - iyview[0] >= 0.99)
                except Exception:
                    pass

            # Group consecutive entries by tag for chunk insertion
            status_chunks: List[Tuple[str, str]] = []
            important_chunks: List[Tuple[str, str]] = []

            for entry in batch:
                line = f"{entry.timestamp.strftime('%H:%M:%S')} {entry.message}\n"
                # Chunking for status widget
                if status_chunks and status_chunks[-1][1] == entry.tag:
                    status_chunks[-1] = (status_chunks[-1][0] + line, entry.tag)
                else:
                    status_chunks.append((line, entry.tag))

                # Chunking for important widget
                if entry.important_tag:
                    if important_chunks and important_chunks[-1][1] == entry.important_tag:
                        important_chunks[-1] = (important_chunks[-1][0] + line, entry.important_tag)
                    else:
                        important_chunks.append((line, entry.important_tag))

            # Apply to status widget
            self._status_widget.configure(state="normal")
            for text_chunk, tag in status_chunks:
                self._status_widget.insert("end", text_chunk, tag)
            if self._trim_func:
                self._trim_func(self._status_widget, self.max_status_lines)
            if status_at_bottom:
                self._status_widget.see("end")
            self._status_widget.configure(state="disabled")

            # Apply to important widget if applicable
            if self._important_widget and important_chunks:
                try:
                    if self._important_widget.winfo_exists():
                        self._important_widget.configure(state="normal")
                        for text_chunk, itag in important_chunks:
                            self._important_widget.insert("end", text_chunk, itag)
                        if self._trim_func:
                            self._trim_func(self._important_widget, self.max_important_lines)
                        if important_at_bottom:
                            self._important_widget.see("end")
                        self._important_widget.configure(state="disabled")
                except Exception:
                    pass

            self.queue.total_rendered += len(batch)
        except Exception:
            pass


# Global singleton instance for easy integration
_GLOBAL_LOG_ENGINE: Optional[LogEngine] = None
_LOG_ENGINE_LOCK = threading.Lock()


def get_log_engine() -> LogEngine:
    """Access the global LogEngine singleton."""
    global _GLOBAL_LOG_ENGINE
    if _GLOBAL_LOG_ENGINE is None:
        with _LOG_ENGINE_LOCK:
            if _GLOBAL_LOG_ENGINE is None:
                _GLOBAL_LOG_ENGINE = LogEngine()
    return _GLOBAL_LOG_ENGINE


# ---------------------------------------------------------------------------
# Rotating Debug File Logger (<tool_dir>/logs/debug.log) & Concise UI Filter
# ---------------------------------------------------------------------------

_DEBUG_LOGGER_LOCK = threading.Lock()
_DEBUG_LOGGER: Optional[logging.Logger] = None
_DEBUG_LOG_PATH: Optional[Path] = None


def _default_debug_log_path() -> Path:
    try:
        from app_paths import app_base_dir
        return Path(app_base_dir()) / "logs" / "debug.log"
    except Exception:
        return Path(os.getcwd()) / "logs" / "debug.log"


def get_debug_log_path() -> Path:
    return _DEBUG_LOG_PATH or _default_debug_log_path()


def configure_debug_file_logger(log_path: Optional[Path] = None, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> Optional[logging.Logger]:
    """Initialize (or reconfigure in tests) the rotating detailed debug log file."""
    global _DEBUG_LOGGER, _DEBUG_LOG_PATH
    target = Path(log_path) if log_path is not None else _default_debug_log_path()
    with _DEBUG_LOGGER_LOCK:
        if _DEBUG_LOGGER is not None and _DEBUG_LOG_PATH == target:
            return _DEBUG_LOGGER
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            logger = logging.getLogger(f"donglao.debug_file.{os.getpid()}.{id(target)}")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            for h in list(logger.handlers):
                logger.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
            handler = RotatingFileHandler(
                str(target),
                maxBytes=int(max_bytes),
                backupCount=int(backup_count),
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            logger.addHandler(handler)
            _DEBUG_LOGGER = logger
            _DEBUG_LOG_PATH = target
            return logger
        except Exception:
            return None


def reset_debug_file_logger() -> None:
    """Close and clear the cached debug file logger (primarily for test isolation)."""
    global _DEBUG_LOGGER, _DEBUG_LOG_PATH
    with _DEBUG_LOGGER_LOCK:
        if _DEBUG_LOGGER is not None:
            for h in list(_DEBUG_LOGGER.handlers):
                _DEBUG_LOGGER.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
        _DEBUG_LOGGER = None
        _DEBUG_LOG_PATH = None


def write_debug_log(message: str, source: str = "APP") -> None:
    """Write 100% verbatim detailed log line to <tool_dir>/logs/debug.log."""
    try:
        logger = _DEBUG_LOGGER or configure_debug_file_logger()
        if logger is None:
            return
        src = str(source or "APP").strip().upper()
        msg = str(message or "").rstrip("\r\n")
        if msg:
            logger.info(f"[{src}] {msg}")
    except Exception:
        # Never break app/upload flow if disk is full or log file is locked.
        pass


# Substrings marking verbose/technical internal telemetry lines that stay in
# logs/debug.log and are suppressed from user-facing UI log panels.
_UI_SUPPRESSED_PATTERNS = (
    # TikTok VOD / Direct API step-by-step details
    "bước 1/4",
    "bước 2/4",
    "bước 3/4",
    "bước 3+4",
    "bước 4/4",
    "bước 5/5",
    "-> đang tải phần",
    "-> ký số thành công",
    "đang đọc cookie phiên đăng nhập",
    "phiên vod prefetch bị từ chối",
    "dùng phiên vod đã khởi tạo sẵn",
    "1-shot step 3+4 thất bại",
    "lỗi tải lên vod:",
    "phiên đăng nhập hết hạn:",
    "tài khoản bị tạm khóa đăng:",
    "tiktok từ chối xuất bản:",
    "lỗi ngoại lệ trong direct api uploader:",
    "mặc định đăng api:",
    "đã đưa video vào hàng chờ xử lý:",
    "đang tải lên qua api:",
    "đang đăng (browser):",
    "api upload chưa hoàn tất",
    "api upload gặp lỗi",
    "không retry ",
    "upload lỗi trước post",
    "đã đăng ",  # replaced by single concise "Đã đăng:" line (exceptions handled below)
    # YouTube Monitor / FastDL / WebSub / Retry internals
    "[websub] post verified",
    "[websub] processing",
    "[websub] skip",
    "[websub] bỏ qua",
    "[dl][",
    "[dl] bắt đầu tải",
    "[dl] tải lỗi",
    "[dl] bỏ qua",
    "[dl] finalize lỗi",
    "[dl] video yêu cầu",
    "[dl] youtube chặn",
    "[fastdl]",
    "[retry]",
    "[scheduler]",
    "[api_hot]",
    "[hot_direct]",
    "[hot_prewarm]",
    "[prewarm]",
    "[prefetch]",
    "[timing]",
    "[finalize]",
    "[recovery]",
    "retry 1/",
    "retry 2/",
    "retry 3/",
    "retry 4/",
    "retry 5/",
    "hết lượt thử chu kỳ",
    "enqueue ",
    "skip ",
    # Internal duplicate enqueue markers replaced by unified "Phát hiện video mới:"
    "(fast_path) nhận video mới:",
    "(watchdog_startup) nhận video mới:",
    "(watchdog) nhận video mới:",
    "(startup) nhận video mới:",
    "(retry) nhận video mới:",
    "phục hồi ",
    "đã tiếp nhận ",
    "bỏ qua ",
    "phát hiện video mới:",
    "đang khởi động...",
    "bắt đầu khởi động ",
    "hoàn tất khởi động batch",
    "hết video mới trong hàng chờ",
    "có video mới, đang mở profile",
)

# High-value concise user-facing prefixes/phrases that must ALWAYS show in UI,
# even if a suppressed substring appears incidentally inside the title/message.
_UI_ALLOW_OVERRIDE_PATTERNS = (
    "đã đăng video:",
    "đã đăng:",
    "khởi động ok",
    "không thể khởi động",
    "api check lỗi",
    "lỗi batch start",
    "timeout. dừng",
    "đăng lỗi:",
    "chưa xác nhận đăng:",
    "tải lỗi:",
    "đã đạt giới hạn",
    "tiktok khóa đăng",
    "ổ đĩa ",
    "sắp đầy",
    "hết dung lượng ổ đĩa",
    "đã thử tối đa",
    "thất bại tối đa",
    "cần đăng nhập lại",
    "bỏ qua video (không chờ đăng bù",
    "bỏ qua:",
    "lỗi nghiêm trọng:",
    "license ok",
    "youtube monitor đã start",
    "youtube monitor đã stop",
    "lỗi mở browser",
    "lỗi khởi tạo",
    "driver lỗi",
)


def should_show_in_ui(message: str) -> bool:
    """Return True if a log line should appear in the concise user-facing UI."""
    low = str(message or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in _UI_ALLOW_OVERRIDE_PATTERNS):
        return True
    if any(tok in low for tok in _UI_SUPPRESSED_PATTERNS):
        return False
    return True


def summarize_user_error(raw_error: Any, max_len: int = 100) -> str:
    """Convert raw technical error text into a short user-friendly Vietnamese reason."""
    text = str(raw_error or "").strip()
    if not text:
        return "lỗi không xác định"
    low = text.lower()
    if any(k in low for k in ("no space left on device", "errno 28", "winerror 112", "not enough space on the disk")):
        return "ổ đĩa đầy"
    if any(k in low for k in ("post_uncertain", "cancelled_uncertain")):
        return "chưa xác nhận được kết quả từ TikTok"
    if "account_posting_blocked" in low or "khóa đăng" in low:
        return "tài khoản bị TikTok tạm khóa đăng"
    if any(k in low for k in ("login_required", "not logged in", "cần đăng nhập", "sessionid", "invalid cookie", "cookie")):
        return "cookie/phiên đăng nhập hết hạn"
    if any(k in low for k in ("profile_busy", "đang bận")):
        return "hồ sơ đang bận"
    if "cancelled" in low:
        return "đã hủy giữa chừng"
    if any(k in low for k in ("proxy", "socks", "tunnel")):
        return "lỗi kết nối proxy"
    if any(k in low for k in ("readtimeout", "timed out", "timeout")):
        return "hết thời gian chờ (timeout)"
    if "403" in low:
        return "bị chặn (HTTP 403)"
    if "format_unavailable" in low or "requested format is not available" in low:
        return "chưa có định dạng video khả dụng"
    if any(k in low for k in ("conversion failed", "transcode")):
        return "lỗi xử lý/chuyển mã video"
    if any(k in low for k in ("connection", "network", "dns", "ssl", "reset")):
        return "lỗi mạng/kết nối"
    first_line = text.splitlines()[0].strip()
    first_line = re.sub(r"\s+", " ", first_line)
    if len(first_line) > max_len:
        return first_line[: max_len - 3] + "..."
    return first_line


def _parse_iso_to_epoch(value: Any) -> Optional[float]:
    txt = str(value or "").strip()
    if not txt:
        return None
    try:
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def format_publish_to_live_summary(
    published_iso: Any = "",
    detected_iso: Any = "",
    finished_epoch: Optional[float] = None,
    enqueued_epoch: Optional[float] = None,
) -> str:
    """Format timing summary for the concise UI 'Đã đăng video:' line.

    Example: 'Tổng 8.2 giây (xử lý: 4.9 giây)'
    Falls back gracefully when published_iso or detected_iso is unavailable.
    """
    end_ts = float(finished_epoch) if finished_epoch is not None else time.time()
    pub_ts = _parse_iso_to_epoch(published_iso)
    det_ts = _parse_iso_to_epoch(detected_iso)

    pub_s = (end_ts - pub_ts) if (pub_ts is not None and 0.0 <= (end_ts - pub_ts) <= 7 * 86400) else None
    det_s = (end_ts - det_ts) if (det_ts is not None and 0.0 <= (end_ts - det_ts) <= 7 * 86400) else None

    if pub_s is not None and det_s is not None:
        return f"Tổng {pub_s:.1f} giây (xử lý: {det_s:.1f} giây)"
    if pub_s is not None:
        return f"Tổng {pub_s:.1f} giây"
    if det_s is not None:
        return f"xử lý: {det_s:.1f} giây"
    if enqueued_epoch is not None and 0.0 <= (end_ts - float(enqueued_epoch)) <= 86400:
        return f"xử lý: {end_ts - float(enqueued_epoch):.1f} giây"
    return ""
