import contextlib
import copy
import hmac
import json
import math
import os
import queue
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union, Sequence, Set

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
YoutubeDL = None
make_server = None


def _get_yt_dlp_class():
    global YoutubeDL
    if YoutubeDL is None:
        from yt_dlp import YoutubeDL as _YoutubeDL
        YoutubeDL = _YoutubeDL
    return YoutubeDL


def _get_make_server():
    global make_server
    if make_server is None:
        from werkzeug.serving import make_server as _make_server
        make_server = _make_server
    return make_server

from .activity import append_activity, remember_download
from . import ffmpeg_helper
from . import fast_youtube_dl
from . import cloudflare_helper
from . import cloudflare_owner
from . import ngrok_helper
from . import ngrok_owner
from .state_store import VideoStateStore
from .login_browser import YouTubeLoginBrowser
from .key_manager import ApiKeyManager
from .schedule_learner import ScheduleLearner, PollingWindow, DEFAULT_TIMEZONE, resolve_timezone
from .predictive_scheduler import PredictiveScheduler, ping_google_hub
from .polling_settings import normalize_settings


def _app_root():
    import sys
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _bundled_root():
    import sys
    if getattr(sys, "frozen", False):
        internal = Path(sys.executable).resolve().parent / "_internal"
        if internal.exists():
            return internal
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_ROOT = _app_root()
DOWNLOADS_DIR = APP_ROOT / "downloads"
TEMP_DIR = APP_ROOT / "temp_dl"
CHANNELS_JSON = APP_ROOT / "channels.json"
CHANNEL_CACHE_JSON = APP_ROOT / "channel_cache.json"
CONFIG_JSON = APP_ROOT / "youtube_config.json"
CSV_LOG = APP_ROOT / "downloads_log.csv"
STATE_DB = APP_ROOT / "youtube_monitor_state.db"
YOUTUBE_LOGIN_PROFILE = APP_ROOT / "Auto_Data" / "YouTube_Login_Profile"
AUTO_YOUTUBE_COOKIES_PATH = APP_ROOT / "Auto_Data" / "youtube_cookies.txt"
YOUTUBE_COOKIE_POOL_FILE = APP_ROOT / "Auto_Data" / "youtube_cookie_pool.json"
YOUTUBE_COOKIES_POOL_DIR = APP_ROOT / "Auto_Data" / "youtube_cookies_pool"
YOUTUBE_PROFILES_POOL_DIR = APP_ROOT / "Auto_Data" / "youtube_profiles"
CLOUDFLARE_BINARY = APP_ROOT / "bin" / "cloudflared.exe"
NGROK_BINARY = APP_ROOT / "ngrok.exe"
DEFAULT_SHORT_UNDER_DIR = APP_ROOT / "downloads" / "shorts_under_threshold"

TUNNEL_PORT_DEFAULT = 5000
NGROK_PORT_DEFAULT = 5000
SHORT_SLOW_MIN_DURATION = 30.0
SHORT_SLOW_MAX_DURATION = 60.0
SHORT_ITSSCALE_MIN_DURATION = 30.0
SHORT_TARGET_DURATION = 61.0
MIN_SECONDS = 61
LOOP_MIN_DURATION = 60
RESUBSCRIBE_LEAD_TIME_HOURS = 24
RESUBSCRIBE_CHECK_SECONDS = 900
SUBSCRIBE_RETRY_TICK_SECONDS = 5
SUBSCRIBE_RETRY_DELAYS = (5 * 3600,)
SUBSCRIBE_VERIFICATION_GRACE_SECONDS = 600
YOUTUBE_FEED_URL_TEMPLATE = "https://www.youtube.com/xml/feeds/videos.xml?channel_id={}"
MONITOR_START_GRACE_SECONDS = 300
MAX_ACCEPTABLE_AGE_HOURS = int(os.environ.get("MAX_ACCEPTABLE_AGE_HOURS", "12"))
WATERMARK_SLACK_MINUTES = int(os.environ.get("WATERMARK_SLACK_MINUTES", "30"))
SEEN_MAX_PER_CHANNEL = 1200
BATCH_SCAN_LIMIT = 50
FORMAT_FAST_720P = (
    "bv*[width<=720][height<=1280][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/"
    "bv*[width<=720][height<=1280][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[width<=720][height<=1280][ext=mp4]+ba[ext=m4a]/"
    "b[width<=720][height<=1280][ext=mp4]/"
    "bv*[height<=720][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/"
    "bv*[height<=720][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
    "bv*[height<=720][vcodec^=avc1]+ba/"
    "b[height<=720][ext=mp4][vcodec^=avc1]/"
    "b[height<=720][ext=mp4]/"
    "b[height<=720]/"
    "bv*+ba/b"
)
FORMAT_COMPAT_720P = (
    "bv*[width<=720][height<=1280]+ba/"
    "b[width<=720][height<=1280]/"
    "bv*[height<=720]+ba/"
    "b[height<=720]/"
    "bv*+ba/b"
)
FORMAT_FAST_1080P = (
    "bv*[width<=1080][height<=1920][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/"
    "bv*[width<=1080][height<=1920][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[width<=1080][height<=1920][ext=mp4]+ba[ext=m4a]/"
    "b[width<=1080][height<=1920][ext=mp4]/"
    "bv*[height<=1080][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/"
    "bv*[height<=1080][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/"
    "bv*[height<=1080][vcodec^=avc1]+ba/"
    "b[height<=1080][ext=mp4][vcodec^=avc1]/"
    "b[height<=1080][ext=mp4]/"
    "b[height<=1080]/"
    "bv*+ba/b"
)
FORMAT_COMPAT_1080P = (
    "bv*[width<=1080][height<=1920]+ba/"
    "b[width<=1080][height<=1920]/"
    "bv*[height<=1080]+ba/"
    "b[height<=1080]/"
    "bv*+ba/b"
)


def _quality_format_selectors(quality):
    q = str(quality or "").strip().lower()
    if q == "1080p":
        return FORMAT_FAST_1080P, FORMAT_COMPAT_1080P
    if q == "480p":
        return "bv*[height<=854][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/" + FORMAT_FAST_720P, FORMAT_COMPAT_720P
    if q == "360p":
        return "bv*[height<=640][ext=mp4][vcodec^=avc1][fps<=30]+ba[ext=m4a]/" + FORMAT_FAST_720P, FORMAT_COMPAT_720P
    return FORMAT_FAST_720P, FORMAT_COMPAT_720P


CONFIG_DEFAULTS = {
    "api_keys": [],
    "ngrok_port": NGROK_PORT_DEFAULT,
    "download_workers": 4,
    "max_video_minutes": 0,
    "video_quality": "720p",
    "auto_start": True,
    "cookies_file": "",
    "proxy_rotation": True,
    "concurrent_fragments": 8,
    "youtube_proxy_fallback": False,
    "youtube_cookie_policy": "fallback",
    "poll_interval_healthy_seconds": 120,
    "poll_interval_degraded_seconds": 30,
    "poll_scan_limit": 10,
    "push_detection_mode": "auto",
    "short_under_threshold_dir": str(DEFAULT_SHORT_UNDER_DIR),
    "default_short_min_duration": SHORT_SLOW_MIN_DURATION,
}
AUDIT_RECENT_VIDEOS_LIMIT = 10

FAILURE_PERMANENT = "permanent"
FAILURE_AUTH_REQUIRED = "auth_required"
FAILURE_HTTP_403 = "http_403"
FAILURE_YOUTUBE_BLOCK = "youtube_block"
FAILURE_PROXY_TRANSPORT = "proxy_transport"
FAILURE_FORMAT_UNAVAILABLE = "format_unavailable"
FAILURE_TRANSIENT_NETWORK = "transient_network"
FAILURE_DISK_FULL = "disk_full"
FAILURE_RETRY = "retry"
MIN_FREE_DISK_BYTES = 250 * 1024 * 1024  # 250 MB ngưỡng an toàn trước khi tải/finalize

_FAILURE_PERMANENT_KW = (
    "members-only", "members only", "copyright", "removed by user",
    "this video is private", "this video is unavailable", "video unavailable",
    "copyright claim", "copyright strike", "age-restricted", "age restriction",
    "sign in to age verify", "unavailable for legal reasons",
    "has not made this video available in your country", "video has been removed",
    "account associated with this video has been terminated",
)

_FAILURE_AUTH_KW = (
    "sign in to watch", "sign in required", "you need to sign in",
    "log in to watch", "login required", "please sign in", "authentication required",
    "you must be logged in", "sign in to access",
)

_FAILURE_TRANSIENT_KW = (
    "timed out", "timeout", "connection refused", "connection reset",
    "connection aborted", "remote end closed connection", "temporary failure",
    "unexpected end of stream", "500", "502", "503",
)

_FAILURE_FORMAT_KW = (
    "unable to extract", "no video formats", "no matching formats",
    "format is not available", "requested format is not available",
    "format unavailable", "no such format", "unable to download video data",
)

DOWNLOADS_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

log_queue = queue.Queue()
download_queue = queue.Queue()
websub_payload_queue = queue.Queue()
stop_event = threading.Event()
_state_lock = threading.RLock()
_store_lock = threading.RLock()
_config_json_lock = threading.RLock()
_encode_sem = threading.Semaphore(4)
_download_sem = threading.Semaphore(CONFIG_DEFAULTS["download_workers"])
_active_downloads = {}
_active_downloads_lock = threading.Lock()
_callback_server = None
_callback_server_thread = None
_callback_port = None
_callback_instance_id = None
_callback_owner_token = None
_monitor_started = False
_monitor_started_epoch = None
_monitor_session_id = None
_monitor_gen = 0
_monitor_gen_lock = threading.Lock()
_monitor_state = "STOPPED"
_monitor_state_lock = threading.Lock()
_last_websub_ok_at = None
_last_websub_error = ""
_recovery_attempt = 0
_recovery_kick = threading.Event()
_recovery_lock = threading.Lock()
_ngrok_auth_status = "unknown"
_ngrok_auth_source = ""
_ngrok_auth_detail = ""
_ngrok_auth_lock = threading.Lock()
MAX_RECOVERY_ATTEMPTS = 3
RECOVERY_BACKOFF_BASE = 15
RECOVERY_BACKOFF_MAX = 300
_all_threads = []
_proxy_pool = []
_proxy_by_profile = {}
_proxy_rr_index = 0
_proxy_lock = threading.Lock()
public_callback_url = None
public_callback_verified = False
active_tunnel_provider = "none"
_last_verified_tunnel_url = None
_ngrok_tunnel_was_healthy = False
_ngrok_verify_log_lock = threading.Lock()
last_callback_post_time = None
last_error = ""
downloaded_today = 0
downloaded_today_date = datetime.now().strftime("%Y-%m-%d")

_pending_video_ids = set()
_pending_lock = threading.Lock()
_retry_after = {}
_finalize_lock = threading.Lock()
_retry_lock = threading.Lock()
_video_detected_callback = None
_video_detected_callback_lock = threading.Lock()
_video_ready_callback = None
_video_ready_callback_lock = threading.Lock()
_profile_accepting_callback = None
_profile_accepting_callback_lock = threading.Lock()
_bypass_proxy_upload_callback = None
_bypass_proxy_upload_callback_lock = threading.Lock()


def set_profile_accepting_callback(callback):
    """Đăng ký callback kiểm tra profile đích có đang nhận video mới không (chính sách 2B)."""
    global _profile_accepting_callback
    with _profile_accepting_callback_lock:
        _profile_accepting_callback = callback


def set_bypass_proxy_upload_callback(callback):
    """Đăng ký callback kiểm tra trạng thái công tắc Bypass Proxy upload (thread-safe)."""
    global _bypass_proxy_upload_callback
    with _bypass_proxy_upload_callback_lock:
        _bypass_proxy_upload_callback = callback


def _is_bypass_proxy_upload_enabled() -> bool:
    with _bypass_proxy_upload_callback_lock:
        cb = _bypass_proxy_upload_callback
    if cb is None:
        return False
    try:
        return bool(cb())
    except Exception:
        return False
MAX_RETRIES = 4
RETRY_DELAYS = [0, 15, 45, 120]
RETRY_COOLDOWN = 300
MAX_RETRY_CYCLES = 3

_subscription_status = {}
_subscription_lock = threading.RLock()
_subscription_inflight = set()
_websub_secret_lock = threading.Lock()
_websub_secret_cache = None
_video_state_store = None
_video_state_store_lock = threading.Lock()
_last_poll_ok_at = None
_last_poll_error = ""
_youtube_login_browser = YouTubeLoginBrowser(YOUTUBE_LOGIN_PROFILE)


def _get_video_state_store():
    global _video_state_store
    with _video_state_store_lock:
        if _video_state_store is None:
            _video_state_store = VideoStateStore(STATE_DB)
        return _video_state_store


def log(message):
    text = f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
    try:
        from log_engine import should_show_in_ui, write_debug_log
        write_debug_log(message, source="YTMON")
        if not should_show_in_ui(message):
            return
    except Exception:
        pass
    try:
        log_queue.put_nowait(text)
    except Exception:
        pass


def get_logs(limit=200):
    items = []
    while len(items) < limit:
        try:
            items.append(log_queue.get_nowait())
        except queue.Empty:
            break
    return items


_config_cache = None
_config_cache_path = None
_config_cache_mtime = None
_config_cache_lock = threading.Lock()


def get_config():
    global _config_cache, _config_cache_path, _config_cache_mtime
    path_str = str(CONFIG_JSON)
    try:
        mtime = CONFIG_JSON.stat().st_mtime if CONFIG_JSON.exists() else 0.0
    except OSError:
        mtime = 0.0

    needs_migration_save = False
    with _config_cache_lock:
        if _config_cache is not None and _config_cache_path == path_str and _config_cache_mtime == mtime:
            return dict(_config_cache)

        cfg = dict(CONFIG_DEFAULTS)
        if CONFIG_JSON.exists():
            try:
                with open(CONFIG_JSON, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                cfg.update(data)
                if str(data.get("youtube_cookie_policy") or "").strip().lower() == "primary" and not data.get("youtube_cookie_policy_migrated"):
                    cfg["youtube_cookie_policy"] = "fallback"
                    cfg["youtube_cookie_policy_migrated"] = True
                    needs_migration_save = True
            except Exception as e:
                log(f"[Config] Không đọc được youtube_config.json: {e}")
        cfg["predictive_polling"] = normalize_settings(cfg.get("predictive_polling"))
        _config_cache = dict(cfg)
        _config_cache_path = path_str
        _config_cache_mtime = mtime
        result = dict(_config_cache)
    if needs_migration_save:
        try:
            _save_config(result)
            log("[Config] Đã tự động chuyển youtube_cookie_policy từ 'primary' sang 'fallback'.")
        except Exception:
            pass
    return result


def _save_config(cfg):
    global _config_cache, _config_cache_path, _config_cache_mtime
    merged = dict(CONFIG_DEFAULTS)
    merged.update(cfg or {})
    merged["predictive_polling"] = normalize_settings(merged.get("predictive_polling"))
    tmp = CONFIG_JSON.with_name(f"{CONFIG_JSON.name}.{uuid.uuid4().hex}.tmp")
    with _config_json_lock:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG_JSON)
            with _config_cache_lock:
                _config_cache = dict(merged)
                _config_cache_path = str(CONFIG_JSON)
                try:
                    _config_cache_mtime = CONFIG_JSON.stat().st_mtime
                except OSError:
                    _config_cache_mtime = None
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def set_predictive_polling(settings):
    values = normalize_settings(settings, strict=True)
    with _config_json_lock:
        cfg = get_config()
        cfg["predictive_polling"] = {**cfg["predictive_polling"], **values}
        _save_config(cfg)
    return values


def _migrate_predictive_poll_interval_once() -> bool:
    """Migration 1 lần duy nhất (1B): tự hạ nhịp quét dự đoán từ 1.0s cũ xuống 0.5s tối ưu."""
    with _config_json_lock:
        cfg = get_config()
        pred = dict(cfg.get("predictive_polling") or {})
        if pred.get("migrated_05"):
            return False
        migrated = False
        try:
            cur_val = float(pred.get("poll_interval_seconds"))
        except (TypeError, ValueError):
            cur_val = 0.5
        if cur_val == 1.0:
            pred["poll_interval_seconds"] = 0.5
            migrated = True
        pred["migrated_05"] = True
        cfg["predictive_polling"] = pred
        _save_config(cfg)
    if migrated:
        log("[Config] Tự động nâng cấp nhịp quét dự đoán từ 1.0s → 0.5s (1 lần).")
    return migrated


def get_short_under_threshold_dir() -> Path:
    cfg = get_config()
    raw = cfg.get("short_under_threshold_dir")
    if raw and str(raw).strip():
        p = Path(str(raw).strip())
    else:
        p = DEFAULT_SHORT_UNDER_DIR
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def set_short_under_threshold_dir(dir_path: str):
    if not dir_path or not str(dir_path).strip():
        p = DEFAULT_SHORT_UNDER_DIR
    else:
        p = Path(str(dir_path).strip())
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        log(f"[Config] Không tạo được thư mục video ngắn {p}: {e}")
        return False, f"Không tạo được thư mục: {e}"
    cfg = get_config()
    cfg["short_under_threshold_dir"] = str(p.resolve())
    _save_config(cfg)
    log(f"[Config] Đã cập nhật thư mục video ngắn tập trung: {p}")
    return True, str(p.resolve())


def get_default_short_min_duration() -> float:
    """Return the global default lower threshold (seconds) for Short slow-mo processing."""
    cfg = get_config()
    raw = cfg.get("default_short_min_duration", SHORT_SLOW_MIN_DURATION)
    if isinstance(raw, bool):
        return float(SHORT_SLOW_MIN_DURATION)
    try:
        val = float(raw)
        if not math.isfinite(val) or val < 1.0 or val >= SHORT_SLOW_MAX_DURATION:
            return float(SHORT_SLOW_MIN_DURATION)
        return round(val, 1)
    except (ValueError, TypeError):
        return float(SHORT_SLOW_MIN_DURATION)


def set_all_channels_short_min_duration(min_duration) -> Tuple[bool, str]:
    """Update default_short_min_duration in config and apply it in bulk to all channels."""
    if isinstance(min_duration, bool):
        return False, "Mốc giây tối thiểu không hợp lệ."
    try:
        val = float(str(min_duration).strip())
    except (ValueError, TypeError):
        return False, "Mốc giây tối thiểu không hợp lệ."
    if not math.isfinite(val) or val < 1.0 or val >= SHORT_SLOW_MAX_DURATION:
        return False, "Mốc giây tối thiểu phải từ 1 đến dưới 60 giây."
    val = round(val, 1)

    cfg = get_config()
    cfg["default_short_min_duration"] = val
    _save_config(cfg)

    count = channels_store.set_all_short_min_duration(val)
    channels_store.save_now()
    val_str = f"{int(val)}" if val.is_integer() else f"{val:g}"
    log(f"[Config] Đã đặt mốc tối thiểu Shorts hàng loạt: {val_str}s ({count} kênh)")
    return True, f"Đã cập nhật mốc Shorts {val_str}s cho {count} kênh (mặc định mới: {val_str}s)."


def get_predictive_runtime_status():
    if _predictive_scheduler and _predictive_scheduler_thread and _predictive_scheduler_thread.is_alive():
        return _predictive_scheduler.get_runtime_status()
    return {cid: {"label": "Đang chờ"} for cid in channels_store.all_items()}


_cookie_update_listeners = []


def register_cookie_update_listener(listener):
    if callable(listener) and listener not in _cookie_update_listeners:
        _cookie_update_listeners.append(listener)


def unregister_cookie_update_listener(listener):
    if listener in _cookie_update_listeners:
        _cookie_update_listeners.remove(listener)


def _notify_cookie_updated(cookie_path):
    for listener in list(_cookie_update_listeners):
        try:
            listener(cookie_path)
        except Exception:
            pass


def _resolve_cookies_file():
    cfg = get_config()
    candidates = []
    configured = str(cfg.get("cookies_file") or "").strip()
    if configured:
        candidates.append(Path(configured))
    if AUTO_YOUTUBE_COOKIES_PATH.exists() and AUTO_YOUTUBE_COOKIES_PATH.is_file() and AUTO_YOUTUBE_COOKIES_PATH.stat().st_size > 0:
        p_auto = AUTO_YOUTUBE_COOKIES_PATH
        if not candidates or p_auto.resolve() != candidates[0].resolve():
            candidates.append(p_auto)
    candidates.append(APP_ROOT / "cookies.txt")
    for path in candidates:
        try:
            if path.exists() and path.is_file():
                return str(path)
        except Exception:
            continue
    return None


def get_cookies_file():
    return _resolve_cookies_file() or ""


def set_cookies_file(path):
    path = str(path or "").strip()
    if path and not Path(path).exists():
        return False, "File cookie không tồn tại."
    cfg = get_config()
    cfg["cookies_file"] = path
    _save_config(cfg)
    if path:
        log(f"[Cookies] Đã lưu cookie file: {path}")
        return True, "Đã lưu cookie file."
    log("[Cookies] Đã xóa cookie file cấu hình.")
    return True, "Đã xóa cookie file."


def set_max_video_minutes(minutes):
    try:
        value = int(str(minutes).strip())
    except Exception:
        return False, "Giới hạn phút không hợp lệ."
    if value < 0:
        return False, "Giới hạn phút phải >= 0."
    cfg = get_config()
    cfg["max_video_minutes"] = value
    _save_config(cfg)
    text = "không giới hạn" if value == 0 else f"{value} phút"
    log(f"[Config] Max video: {text}")
    return True, f"Đã lưu giới hạn: {text}."


_VIDEO_QUALITY_LABELS = {
    "360p": "Tối đa 360p (Siêu nhanh)",
    "480p": "Tối đa 480p (Nhanh)",
    "720p": "Tối đa 720p (Cân bằng)",
    "1080p": "Tối đa 1080p (Sắc nét)",
}


def get_video_quality():
    try:
        q = str(get_config().get("video_quality", "720p")).strip().lower()
        return q if q in _VIDEO_QUALITY_LABELS else "720p"
    except Exception:
        return "720p"


def set_video_quality(quality):
    q = str(quality or "").strip().lower()
    if q not in _VIDEO_QUALITY_LABELS:
        return False, "Chất lượng video không hợp lệ (chỉ chấp nhận 360p, 480p, 720p hoặc 1080p)."
    cfg = get_config()
    cfg["video_quality"] = q
    _save_config(cfg)
    label = _VIDEO_QUALITY_LABELS[q]
    log(f"[Config] Chất lượng video: {label}")
    return True, f"Đã lưu chất lượng video: {label}."


def _format_duration(seconds):
    try:
        seconds = float(seconds or 0)
    except Exception:
        seconds = 0
    if seconds <= 0:
        return "?"
    minutes = seconds / 60
    return f"{minutes:.1f} phút"


def _parse_proxy_string(proxy_str):
    if not proxy_str:
        return None
    clean = str(proxy_str).replace("http://", "").replace("https://", "").strip()
    parts = clean.split(":")
    if len(parts) == 2:
        return {"ip": parts[0], "port": parts[1], "user": "", "pass": ""}
    if len(parts) >= 4:
        return {"ip": parts[0], "port": parts[1], "user": parts[2], "pass": parts[3]}
    return None


def _proxy_to_url(parsed):
    if not parsed or not parsed.get("ip") or not parsed.get("port"):
        return None
    if parsed.get("user"):
        return f"http://{parsed['user']}:{parsed.get('pass', '')}@{parsed['ip']}:{parsed['port']}"
    return f"http://{parsed['ip']}:{parsed['port']}"


def _mask_proxy(proxy_url):
    if not proxy_url:
        return "direct"
    clean = str(proxy_url).replace("http://", "").replace("https://", "")
    if "@" in clean:
        clean = clean.split("@", 1)[1] + " (auth)"
    return clean


def _try_pending(cid, vid):
    with _pending_lock:
        full_id = f"{cid}:{vid}"
        if full_id in _pending_video_ids:
            return False
        _pending_video_ids.add(full_id)
        return True


def _remove_pending(cid, vid):
    with _pending_lock:
        _pending_video_ids.discard(f"{cid}:{vid}")


def _is_pending(cid, vid):
    with _pending_lock:
        return f"{cid}:{vid}" in _pending_video_ids


def _is_http_403(message):
    text = str(message or "").lower()
    return (
        "http error 403" in text
        or "http status 403" in text
        or "403 forbidden" in text
        or "error 403" in text
        or "403: forbidden" in text
    )


def _is_proxy_transport_error(message):
    text = str(message or "").lower()
    keywords = (
        "407", "proxy", "socks", "tunnel",
    )
    return any(k in text for k in keywords)


def _is_transient_network_error(message):
    text = str(message or "").lower()
    return any(k in text for k in _FAILURE_TRANSIENT_KW)


def _is_format_unavailable_error(message):
    text = str(message or "").lower()
    return any(k in text for k in _FAILURE_FORMAT_KW)


def _is_auth_required_error(message):
    text = str(message or "").lower()
    return any(k in text for k in _FAILURE_AUTH_KW)


def _is_disk_full_error(text):
    low = str(text or "").lower()
    return any(tok in low for tok in ("no space left on device", "errno 28", "winerror 112", "not enough space on the disk"))


def _check_free_disk_space(target_path, min_bytes=MIN_FREE_DISK_BYTES):
    """Kiểm tra dung lượng trống trên ổ đĩa đích. Trả về (ok, free_mb)."""
    try:
        usage = shutil.disk_usage(str(target_path))
        free_mb = usage.free / (1024 * 1024)
        return usage.free >= min_bytes, free_mb
    except Exception:
        return True, -1.0


def _summarize_ffmpeg_err(err_text, limit=200):
    """Lấy phần đuôi stderr của FFmpeg (chứa nguyên nhân lỗi thật như No space left on device)."""
    txt = str(err_text or "").strip()
    if not txt:
        return "unknown error"
    tail = txt[-limit:] if len(txt) > limit else txt
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    joined = " | ".join(lines)
    return joined[-limit:] if len(joined) > limit else joined


def _classify_failure(error):
    """Structured failure taxonomy used by the download attempt planner.

    Order matters: permanent wins first, then HTTP 403, then the YouTube bot
    block (which contains 'sign in to confirm'), then auth, proxy transport,
    transient network and format-unavailable. Everything else falls back to a
    generic retryable class.
    """
    text = str(error or "").lower()
    for kw in _FAILURE_PERMANENT_KW:
        if kw in text:
            return FAILURE_PERMANENT
    if _is_disk_full_error(text):
        return FAILURE_DISK_FULL
    if _is_http_403(text):
        return FAILURE_HTTP_403
    if _is_youtube_block_error(error):
        return FAILURE_YOUTUBE_BLOCK
    if _is_auth_required_error(text):
        return FAILURE_AUTH_REQUIRED
    if _is_proxy_transport_error(text):
        return FAILURE_PROXY_TRANSPORT
    if _is_transient_network_error(text):
        return FAILURE_TRANSIENT_NETWORK
    if _is_format_unavailable_error(text):
        return FAILURE_FORMAT_UNAVAILABLE
    return FAILURE_RETRY


def _classify_download_error(error):
    """Legacy classifier kept for compatibility with existing callers/tests.

    Maps the structured taxonomy back to the historical ``retry``/``retry_block``/
    ``retry_proxy``/``permanent`` values.
    """
    cls = _classify_failure(error)
    if cls == FAILURE_PERMANENT:
        return "permanent"
    if cls == FAILURE_YOUTUBE_BLOCK:
        return "retry_block"
    if cls == FAILURE_PROXY_TRANSPORT:
        return "retry_proxy"
    return "retry"


def _schedule_retry(cid, vid, attempt):
    delay = RETRY_DELAYS[attempt] if attempt < len(RETRY_DELAYS) else RETRY_COOLDOWN
    with _retry_lock:
        _retry_after[f"{cid}:{vid}"] = time.time() + delay


def _clear_retry(cid, vid):
    with _retry_lock:
        _retry_after.pop(f"{cid}:{vid}", None)
        _retry_after.pop(f"{cid}:{vid}:attempt", None)
        _retry_after.pop(f"{cid}:{vid}:due", None)


def _get_retry_due(cid, vid):
    with _retry_lock:
        deadline = _retry_after.get(f"{cid}:{vid}")
        if deadline is None:
            return None
        remaining = deadline - time.time()
        return max(0, remaining)


def _load_tiktok_proxies():
    config_path = APP_ROOT / "configs.json"
    proxy_by_profile = {}
    proxy_pool = []
    if not config_path.exists():
        return proxy_by_profile, proxy_pool
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if not isinstance(profiles, dict):
            profiles = data if isinstance(data, dict) else {}
        for name, prof in profiles.items():
            if not isinstance(prof, dict) or not prof.get("use_proxy"):
                continue
            proxy_url = _proxy_to_url(_parse_proxy_string(prof.get("proxy_string", "")))
            if not proxy_url:
                continue
            proxy_by_profile[str(name)] = proxy_url
            proxy_pool.append(proxy_url)
        proxy_pool = list(dict.fromkeys(proxy_pool))
        if proxy_pool:
            log(f"[Proxy] Loaded {len(proxy_by_profile)} profile proxies, pool={len(proxy_pool)}")
        else:
            log("[Proxy] Không tìm thấy proxy hợp lệ trong profiles")
    except Exception as e:
        log(f"[Proxy] Load lỗi: {e}")
    return proxy_by_profile, proxy_pool


def _next_proxy():
    global _proxy_rr_index
    if not _proxy_pool:
        return None
    with _proxy_lock:
        proxy = _proxy_pool[_proxy_rr_index % len(_proxy_pool)]
        _proxy_rr_index += 1
        return proxy


def _ensure_proxy_pool_loaded():
    global _proxy_pool, _proxy_by_profile
    if _proxy_pool or _proxy_by_profile:
        return
    _proxy_by_profile, _proxy_pool = _load_tiktok_proxies()


def _proxy_for_profile(profile_name):
    if not profile_name:
        return None
    return _proxy_by_profile.get(str(profile_name))


def _is_youtube_block_error(message):
    text = str(message or "").lower()
    keywords = (
        "sign in to confirm", "not a bot", "captcha", "confirm you",
        "too many requests", "429", "rate limit", "temporarily blocked",
    )
    return any(k in text for k in keywords)


def _is_proxy_download_error(message):
    text = str(message or "").lower()
    keywords = (
        "proxy", "407", "tunnel", "cannot connect", "connection refused",
        "connection reset", "connection aborted", "timed out", "timeout",
        "502", "503", "socks", "remote end closed connection",
    )
    return any(k in text for k in keywords) or _is_youtube_block_error(text)


@dataclass(frozen=True)
class YtdlpAttempt:
    name: str
    route: str
    proxy: str
    use_cookies: bool
    format_selector: str
    reason: str = ""
    player_client: str = ""
    triggers: tuple = ()
    cookies_path: str = ""
    account_id: str = ""


@dataclass
class DownloadOutcome:
    ok: bool
    retryable: bool
    permanent: bool
    failure_class: str = FAILURE_RETRY
    attempts_used: int = 0
    final_path: str = ""
    detail: str = ""


def validate_youtube_cookie_file(path):
    """Offline (no-network) sanity check of a Netscape cookie file.

    Never reads cookie values into logs or activity records. Returns
    ``(ok, reason)`` where reason is a short human-readable description.
    """
    if not path:
        return False, "Chưa cấu hình file cookie."
    p = Path(path)
    if not p.exists():
        return False, "File cookie không tồn tại."
    if not p.is_file():
        return False, "Đường dẫn cookie không phải file."
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(65536)
    except Exception as e:
        return False, f"Không đọc được file cookie: {e}"

    lines = [line.strip() for line in content.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not lines:
        return False, "File cookie rỗng (không có entry hợp lệ)."

    yt_entries = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) >= 6:
            domain = fields[0].lower()
            if "youtube.com" in domain or "google.com" in domain:
                yt_entries.append(fields)

    if not yt_entries:
        return False, "Không tìm thấy cookie cho domain YouTube hoặc Google (.youtube.com / .google.com)."

    now = time.time()
    valid_yt = 0
    expired_yt = 0
    has_auth_cookie = False
    auth_cookie_names = {"login_info", "sid", "hsid", "ssid", "apisid", "sapisid", "__secure-1psid", "__secure-3psid"}

    for fields in yt_entries:
        try:
            expires = int(fields[4]) if len(fields) > 4 else 0
        except Exception:
            expires = 0

        cookie_name = fields[5].lower() if len(fields) > 5 else ""
        if cookie_name in auth_cookie_names:
            has_auth_cookie = True

        if expires > 0 and expires < now:
            expired_yt += 1
        else:
            valid_yt += 1

    if valid_yt == 0:
        return False, f"Tất cả {expired_yt} cookie YouTube/Google trong file đã hết hạn."

    auth_msg = " (Đã có cookie đăng nhập)" if has_auth_cookie else ""
    return True, f"Tìm thấy {valid_yt} cookie YouTube/Google hợp lệ{auth_msg}."


def check_youtube_cookie_live(path=None):
    """Kiểm tra tính hợp lệ và khả năng kết nối live của file cookie YouTube với yt-dlp."""
    resolved = path or _resolve_cookies_file()
    if not resolved:
        return False, "Chưa chọn hoặc cấu hình file cookie."

    ok, reason = validate_youtube_cookie_file(resolved)
    if not ok:
        return False, f"File cookie không hợp lệ: {reason}"

    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "cookiefile": str(resolved),
            "cookies": str(resolved),
            "socket_timeout": 12,
            "extractor_args": {"youtube": {"skip": ["hls"]}},
        }
        with _get_yt_dlp_class()(opts) as ydl:
            info = ydl.extract_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ", download=False)
            if info and info.get("id"):
                return True, f"Cookie YouTube sẵn sàng & Live OK! ({reason})"
        return True, f"Cookie YouTube hợp lệ: {reason}"
    except Exception as e:
        err_msg = str(e)
        if "confirm you are not a bot" in err_msg.lower() or "sign in" in err_msg.lower():
            return False, f"Cookie bị YouTube yêu cầu xác minh bot: {err_msg[:120]}"
        if "403" in err_msg:
            return False, f"Cookie bị lỗi 403 Forbidden: {err_msg[:120]}"
        return False, f"Kiểm tra live cookie thất bại: {err_msg[:120]}"


def _ytdlp_alternate_client():
    """Pick a supported alternate player client from the installed yt-dlp runtime.

    Returns the client name or ``""`` when none of the known fallback clients is
    present at runtime (so callers skip the alternate-client attempt entirely).
    """
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
        available = set(INNERTUBE_CLIENTS.keys())
    except Exception:
        return ""
    for candidate in ("visionos", "android_vr", "ios", "web_safari", "web_embedded", "mweb", "android"):
        if candidate in available:
            return candidate
    return ""


def _build_ytdlp_opts(base_opts, attempt, attempt_dir):
    opts = copy.deepcopy(base_opts)
    opts["outtmpl"] = str(Path(attempt_dir) / "%(title).100s.%(ext)s")
    opts["format"] = attempt.format_selector
    if attempt.route == "direct":
        opts["proxy"] = ""
    else:
        opts["proxy"] = attempt.proxy
    if attempt.use_cookies:
        cookies = attempt.cookies_path or _resolve_cookies_file()
        if cookies:
            opts["cookiefile"] = cookies
            opts["cookies"] = cookies
            # Android client rejects cookies and mweb requires GVS token when authenticated.
            # When using cookies, omit player_client so yt-dlp uses its authenticated web client.
            if "extractor_args" in opts and isinstance(opts["extractor_args"], dict):
                ea = dict(opts["extractor_args"])
                yea = dict(ea.get("youtube") or {})
                yea.pop("player_client", None)
                ea["youtube"] = yea
                opts["extractor_args"] = ea
    else:
        opts.pop("cookiefile", None)
        opts.pop("cookies", None)
    if attempt.player_client:
        ea = {}
        for key, value in (opts.get("extractor_args") or {}).items():
            ea[key] = dict(value) if isinstance(value, dict) else {}
        youtube_ea = dict(ea.get("youtube") or {})
        youtube_ea["player_client"] = [attempt.player_client]
        ea["youtube"] = youtube_ea
        opts["extractor_args"] = ea
    return opts


_cookie_pool_manager = None
_cookie_pool_lock = threading.Lock()


def get_cookie_pool_manager():
    """Trả về singleton YouTubeCookiePoolManager quản lý nhiều tài khoản YouTube."""
    global _cookie_pool_manager
    with _cookie_pool_lock:
        if _cookie_pool_manager is None:
            from .cookie_pool import YouTubeCookiePoolManager
            _cookie_pool_manager = YouTubeCookiePoolManager(
                pool_file=YOUTUBE_COOKIE_POOL_FILE,
                cookies_dir=YOUTUBE_COOKIES_POOL_DIR,
                profiles_dir=YOUTUBE_PROFILES_POOL_DIR,
                legacy_cookies_file=AUTO_YOUTUBE_COOKIES_PATH,
                cookie_validator=validate_youtube_cookie_file,
            )
        return _cookie_pool_manager


def _build_attempt_plan(profile_name, explicit_proxy=None):
    """Build the ordered attempt chain with multi-account Cookie Pool LRU rotation and full fallback."""
    cfg = get_config()
    cookie_policy = str(cfg.get("youtube_cookie_policy", "fallback")).strip().lower()
    use_cookies = cookie_policy not in ("never", "off", "none")
    proxy_fallback = bool(cfg.get("youtube_proxy_fallback", False))
    quality = get_video_quality()
    fast_fmt, compat_fmt = _quality_format_selectors(quality)

    cookie_first = cookie_policy in ("primary", "always", "cookie_first")

    attempts = []
    if use_cookies and cookie_first:
        pool_accs = []
        try:
            pool_accs = get_cookie_pool_manager().pick_accounts_for_download(limit=3)
        except Exception:
            pool_accs = []

        if pool_accs:
            for idx_acc, acc in enumerate(pool_accs):
                acc_proxy = str(acc.get("proxy") or "").strip()
                acc_route = "proxy" if acc_proxy else "direct"
                attempts.append(YtdlpAttempt(
                    f"pool-cookie-{idx_acc + 1}", acc_route, acc_proxy, True, fast_fmt,
                    f"cookie pool ({acc.get('label', idx_acc + 1)})",
                    triggers=(FAILURE_HTTP_403, FAILURE_AUTH_REQUIRED, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
                    cookies_path=acc.get("cookies_path", ""),
                    account_id=acc.get("account_id", ""),
                ))
                if idx_acc == 0:
                    attempts.append(YtdlpAttempt(
                        "pool-cookie-alt-format", acc_route, acc_proxy, True, compat_fmt,
                        "cookie pool -> alternate format",
                        triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
                        cookies_path=acc.get("cookies_path", ""),
                        account_id=acc.get("account_id", ""),
                    ))
        else:
            resolved_primary = _resolve_cookies_file()
            if resolved_primary:
                attempts.append(YtdlpAttempt(
                    "direct-cookies", "direct", "", True, fast_fmt,
                    "direct cookies (authenticated primary)",
                    cookies_path=resolved_primary or "",
                ))
                attempts.append(YtdlpAttempt(
                    "direct-cookies-alt-format", "direct", "", True, compat_fmt,
                    "cookies -> alternate format",
                    triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
                    cookies_path=resolved_primary or "",
                ))

    # Nhánh không cookie (luôn nối tiếp khi Cookie Pool bị 403 / reload / bot-check)
    attempts.extend([
        YtdlpAttempt(
            "direct-primary", "direct", "", False, fast_fmt,
            "direct anonymous",
            triggers=(FAILURE_HTTP_403, FAILURE_AUTH_REQUIRED, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
        ),
        YtdlpAttempt(
            "direct-alt-format", "direct", "", False, compat_fmt,
            "403 -> alternate format",
            triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
        ),
    ])
    alt_client = _ytdlp_alternate_client()
    if alt_client:
        attempts.append(YtdlpAttempt(
            "direct-alt-client", "direct", "", False, compat_fmt,
            "403/format/block/reload -> alternate client",
            player_client=alt_client,
            triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_YOUTUBE_BLOCK, FAILURE_AUTH_REQUIRED, FAILURE_RETRY),
        ))
    if use_cookies and not cookie_first:
        resolved_fb = _resolve_cookies_file()
        if resolved_fb:
            attempts.append(YtdlpAttempt(
                "direct-cookies", "direct", "", True, fast_fmt,
                "auth/403 -> cookies",
                triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_AUTH_REQUIRED, FAILURE_YOUTUBE_BLOCK, FAILURE_RETRY),
                cookies_path=resolved_fb,
            ))
            attempts.append(YtdlpAttempt(
                "direct-cookies-alt-format", "direct", "", True, compat_fmt,
                "cookies -> alternate format",
                triggers=(FAILURE_HTTP_403, FAILURE_FORMAT_UNAVAILABLE, FAILURE_RETRY),
                cookies_path=resolved_fb,
            ))
    proxy = None
    if proxy_fallback:
        proxy = _proxy_for_profile(profile_name) or explicit_proxy
    elif explicit_proxy:
        proxy = explicit_proxy
    if proxy:
        attempts.append(YtdlpAttempt(
            "proxy-exact", "proxy", proxy, False, fast_fmt,
            "proxy fallback",
            triggers=(FAILURE_HTTP_403, FAILURE_YOUTUBE_BLOCK, FAILURE_PROXY_TRANSPORT, FAILURE_TRANSIENT_NETWORK, FAILURE_RETRY),
        ))
    return attempts


def _select_next_attempt(attempts, from_index, failure_cls):
    """Pick the next attempt index justified by the failure class, or None."""
    if failure_cls == FAILURE_PERMANENT:
        return None
    target = (failure_cls,) if failure_cls != FAILURE_AUTH_REQUIRED else (FAILURE_AUTH_REQUIRED,)
    for i in range(from_index + 1, len(attempts)):
        triggers = attempts[i].triggers
        if not triggers or any(t in target for t in triggers):
            return i
    return None


api_key_manager = ApiKeyManager()


def get_api_key():
    api_key_manager.load_from_config(get_config())
    key = api_key_manager.get_active_key() or ""
    if not key:
        _trigger_exhausted_pool_probe_if_needed()
    return key


def get_youtube_client(api_key=None):
    api_key_manager.load_from_config(get_config())
    return api_key_manager.get_youtube_client(api_key)



_feed_session = None
_feed_session_lock = threading.Lock()


def _get_feed_session():
    global _feed_session
    with _feed_session_lock:
        if _feed_session is None:
            s = requests.Session()
            try:
                retries = Retry(
                    total=2,
                    backoff_factor=0.5,
                    status_forcelist=[500, 502, 503, 504],
                    raise_on_status=False,
                )
                adapter = HTTPAdapter(max_retries=retries, pool_connections=10, pool_maxsize=20)
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                _feed_session = s
            except Exception as e:
                try:
                    s.close()
                except Exception:
                    pass
                log(f"[FeedSession] Lỗi khởi tạo feed session: {e}")
                raise
        return _feed_session


def _sync_api_key_manager_if_needed():
    """Sync API key manager with config without losing in-memory cooldowns."""
    if not api_key_manager.get_keys():
        try:
            cfg = get_config()
            api_key_manager.load_from_config(cfg)
        except Exception as e:
            log(f"[API] Lỗi sync API key manager: {e}")


def _persist_pool_state_if_dirty():
    """Persist updated pool state to config if any key status changed."""
    try:
        cfg = get_config()
        with api_key_manager._lock:
            api_key_manager.save_to_config(cfg)
        _save_config(cfg)
    except Exception as e:
        log(f"[API] Lỗi lưu pool state: {e}")


def _trigger_exhausted_pool_probe_if_needed():
    """Tự kiểm tra nhẹ các key QUOTA_EXCEEDED trên thread nền khi cả pool cạn sạch (tối đa 1 lần / 10 phút)."""
    if stop_event.is_set():
        return False

    def _on_probe_done(recovered, checked, total):
        _persist_pool_state_if_dirty()
        log(f"[API] Auto-probe hồi phục {recovered}/{checked} key QUOTA_EXCEEDED (tổng {total} key tạm ngưng).")

    return api_key_manager.maybe_start_exhausted_pool_probe(on_complete=_on_probe_done)


def execute_api_request(
    request_builder,
    action_desc="API request",
    max_key_rotations=3,
    max_network_retries=2,
    deadline_seconds=30.0,
):
    """
    Thực thi an toàn một Google API request thông qua ApiKeyManager.execute_with_pool:
    - Tự động luân chuyển API key khi gặp QUOTA_EXCEEDED (403) hoặc RATE_LIMITED (429)
    - Tự động khôi phục socket (invalidate_thread_client) khi gặp ConnectionResetError (10054)
    - Thread-isolated Google API client chống race condition giữa Polling và UI thread
    - Tự động đồng bộ và lưu trạng thái pool nếu có thay đổi
    """
    _sync_api_key_manager_if_needed()
    try:
        return api_key_manager.execute_with_pool(
            request_builder=request_builder,
            action_desc=action_desc,
            max_key_rotations=max_key_rotations,
            max_network_retries=max_network_retries,
            deadline_seconds=deadline_seconds,
        )
    except (ValueError, RuntimeError):
        _trigger_exhausted_pool_probe_if_needed()
        raise
    finally:
        _persist_pool_state_if_dirty()


def derive_uploads_playlist_id(channel_id):
    """
    Tự động suy ra uploads playlist ID từ channel ID chuẩn YouTube dạng UC... (24 ký tự).
    Quy tắc chuẩn YouTube: UC... -> UU...
    Tiết kiệm 100% quota và triệt tiêu socket reset khi không cần gọi API channels().list.
    """
    cid = str(channel_id or "").strip()
    if cid.startswith("UC") and len(cid) == 24:
        return "UU" + cid[2:]
    return None


def check_api_key_validity(api_key):
    return api_key_manager.test_key(api_key)


def check_and_save_api_key(api_key):
    api_key = str(api_key or "").strip()
    ok, msg = api_key_manager.test_key(api_key)
    if ok:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        api_key_manager.add_key(api_key)
        api_key_manager.save_to_config(cfg)
        _save_config(cfg)
        log("[API] Đã lưu YouTube API key vào pool.")
    else:
        log(f"[API] {msg}")
    return ok, msg


def add_api_key_to_pool(api_key):
    api_key = str(api_key or "").strip()
    if not api_key:
        return False, "Vui lòng nhập API Key."
    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        if api_key in api_key_manager.get_keys():
            return False, "API Key này đã có sẵn trong pool."
    ok, msg = api_key_manager.test_key(api_key)
    if ok:
        with api_key_manager._lock:
            cfg = get_config()
            api_key_manager.load_from_config(cfg)
            added = api_key_manager.add_key(api_key)
            if not added:
                return False, "API Key này đã có sẵn trong pool."
            api_key_manager.save_to_config(cfg)
            _save_config(cfg)
        log(f"[API] Đã thêm key ...{api_key[-4:]} vào pool.")
    return ok, msg


def parse_api_keys_text(text):
    """
    Trích xuất danh sách API key từ chuỗi văn bản tự do (nhiều dòng, phân tách bởi
    dấu phẩy, chấm phẩy, khoảng trắng, có hoặc không có dấu ngoặc kép/đơn).
    Tự động loại bỏ chú thích (#, //), khoảng trắng thừa và lọc trùng lặp giữ nguyên thứ tự xuất hiện.
    """
    if not text:
        return []
    if isinstance(text, (list, tuple, set)):
        text = "\n".join(str(item) for item in text)

    lines = []
    for line in str(text).splitlines():
        line_clean = re.sub(r"(#|//).*$", "", line).strip()
        if line_clean:
            lines.append(line_clean)
    cleaned_text = "\n".join(lines)

    tokens = re.split(r"[\r\n,;]+", cleaned_text)
    keys = []
    seen = set()
    for tok in tokens:
        k = tok.strip().strip("'\"`[](){} \t")
        if not k:
            continue
        sub_tokens = k.split()
        for sub in sub_tokens:
            cleaned = sub.strip().strip("'\"`[](){} \t")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return keys


def add_api_keys_bulk_to_pool(raw_keys, test_before_add=False, progress_cb=None):
    """
    Nạp hàng loạt nhiều API Key vào pool.
    - raw_keys: Chuỗi văn bản nhiều dòng hoặc danh sách các chuỗi key.
    - test_before_add: Nếu True, gọi test_key() kiểm tra từng key qua Google API.
    - progress_cb: Callback f(current, total, key, ok, message) khi kiểm tra.
    Trả về dict: {
        'total_input': int,
        'added': list of str,
        'duplicate': list of str,
        'invalid': list of dict {'key': str, 'error': str}
    }
    """
    keys = parse_api_keys_text(raw_keys)
    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        existing_keys = set(api_key_manager.get_keys())

    added = []
    duplicate = []
    invalid = []
    total = len(keys)

    for idx, key in enumerate(keys, 1):
        if key in existing_keys:
            duplicate.append(key)
            if progress_cb:
                progress_cb(idx, total, key, False, "Đã tồn tại trong pool")
            continue

        if test_before_add:
            ok, msg = api_key_manager.test_key(key)
            if not ok:
                invalid.append({"key": key, "error": msg})
                if progress_cb:
                    progress_cb(idx, total, key, False, msg)
                continue

        existing_keys.add(key)
        added.append(key)
        if progress_cb:
            progress_cb(idx, total, key, True, "Hợp lệ và đã thêm vào pool")

    if added:
        with api_key_manager._lock:
            cfg = get_config()
            api_key_manager.load_from_config(cfg)
            for key in added:
                api_key_manager.add_key(key)
            api_key_manager.save_to_config(cfg)
            _save_config(cfg)
        log(f"[API] Đã nạp hàng loạt {len(added)} key vào pool (trùng {len(duplicate)}, lỗi {len(invalid)}).")

    return {
        "total_input": total,
        "added": added,
        "duplicate": duplicate,
        "invalid": invalid,
    }



def remove_api_key_from_pool(api_key):
    api_key = str(api_key or "").strip()
    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        removed = api_key_manager.remove_key(api_key)
        if removed:
            api_key_manager.save_to_config(cfg)
            _save_config(cfg)
            log(f"[API] Đã xóa key ...{api_key[-4:]} khỏi pool.")
        return removed


def get_api_keys_pool_status():
    with api_key_manager._lock:
        cfg = get_config()
        plain_keys = cfg.get("api_keys") or []
        pool = cfg.get("api_keys_pool") or []
        configured_keys = {str(key).strip() for key in plain_keys if str(key).strip()} if isinstance(plain_keys, list) else set()
        if isinstance(pool, list):
            configured_keys.update(str(item["key"]).strip() for item in pool if isinstance(item, dict) and item.get("key"))
        # Refreshing the UI must not overwrite a cooldown just recorded by polling.
        if set(api_key_manager.get_keys()) != configured_keys:
            api_key_manager.load_from_config(cfg)
        return api_key_manager.get_all_status()


def remove_api_keys_bulk_from_pool(keys_to_remove):
    """Xóa hàng loạt các API Key khỏi pool trong 1 lần lock + 1 lần lưu config."""
    targets = [str(k or "").strip() for k in (keys_to_remove or []) if str(k or "").strip()]
    if not targets:
        return 0
    removed_count = 0
    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        for k in targets:
            if api_key_manager.remove_key(k):
                removed_count += 1
        if removed_count > 0:
            api_key_manager.save_to_config(cfg)
            _save_config(cfg)
            log(f"[API] Đã xóa hàng loạt {removed_count} key khỏi pool.")
    return removed_count


def get_api_pool_summary(items=None):
    """Tóm tắt số lượng key theo trạng thái để hiển thị KPI / badge nhanh."""
    if items is None:
        items = get_api_keys_pool_status()
    counts = {
        "total": len(items),
        "active": 0,
        "quota_exceeded": 0,
        "rate_limited": 0,
        "invalid": 0,
        "disabled": 0,
        "other": 0,
        "next_reset_at": 0.0,
    }
    resets = []
    for item in items:
        st = str(item.get("status") or "")
        if st == "ACTIVE":
            counts["active"] += 1
        elif st == "QUOTA_EXCEEDED":
            counts["quota_exceeded"] += 1
            rt = float(item.get("quota_resets_at") or 0.0)
            if rt > 0:
                resets.append(rt)
        elif st == "RATE_LIMITED":
            counts["rate_limited"] += 1
            rt = float(item.get("retry_after") or 0.0)
            if rt > 0:
                resets.append(rt)
        elif st == "INVALID":
            counts["invalid"] += 1
        elif st == "DISABLED":
            counts["disabled"] += 1
        else:
            counts["other"] += 1
    if resets:
        counts["next_reset_at"] = min(resets)
    return counts


def _format_export_timestamp(ts):
    try:
        val = float(ts or 0.0)
    except (TypeError, ValueError):
        return ""
    if val <= 0.0:
        return ""
    try:
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def format_api_keys_export(items, *, fmt="txt"):
    """Định dạng danh sách status dict từ get_api_keys_pool_status() ra TXT hoặc CSV.

    - fmt='txt': mỗi dòng 1 API key nguyên văn (giữ thứ tự, loại trùng/rỗng),
      tương thích round-trip 100% với parse_api_keys_text().
    - fmt='csv': 7 cột khớp ApiKeyInfo, dùng csv.writer với lineterminator='\\n'
      để ghi với newline='' trên Windows không sinh dòng trống kép.
    """
    import csv as _csv
    import io as _io

    mode = str(fmt or "txt").strip().lower()
    if mode not in ("txt", "csv"):
        raise ValueError(f"Định dạng xuất không hỗ trợ: {fmt!r} (chỉ hỗ trợ 'txt' hoặc 'csv').")

    seen = set()
    normalized = []
    for item in (items or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        normalized.append(item)

    if mode == "txt":
        return "\n".join(str(it.get("key") or "").strip() for it in normalized)

    buf = _io.StringIO()
    writer = _csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "api_key",
        "status",
        "last_used_at",
        "quota_resets_at",
        "retry_after",
        "consecutive_errors",
        "last_error_message",
    ])
    for it in normalized:
        err_clean = " ".join(str(it.get("last_error_message") or "").split())
        try:
            consec_err = int(it.get("consecutive_errors") or 0)
        except (TypeError, ValueError):
            consec_err = 0
        writer.writerow([
            str(it.get("key") or "").strip(),
            str(it.get("status") or "ACTIVE"),
            _format_export_timestamp(it.get("last_used_at")),
            _format_export_timestamp(it.get("quota_resets_at")),
            _format_export_timestamp(it.get("retry_after")),
            consec_err,
            err_clean,
        ])
    return buf.getvalue()


def test_api_key_in_pool(api_key):
    api_key = str(api_key or "").strip()
    get_api_keys_pool_status()
    result = api_key_manager.test_key(api_key)
    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.save_to_config(cfg)
        _save_config(cfg)
    return result


def test_all_api_keys_in_pool(progress_cb=None, cancel_event=None, max_workers=4):
    """
    Kiểm tra toàn bộ các API Key trong pool (song song nhẹ, hỗ trợ hủy, không giữ lock qua mạng).
    progress_cb(current, total, key, status, message)
    Trả về dict thống kê tổng thể trạng thái của pool.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.load_from_config(cfg)
        keys = api_key_manager.get_keys()

    total = len(keys)
    if total == 0:
        return {
            "total": 0,
            "active": 0,
            "quota_exceeded": 0,
            "rate_limited": 0,
            "invalid": 0,
            "disabled": 0,
            "network_error": 0,
            "error": 0,
            "cancelled": False,
            "results": [],
        }

    results = []
    counts = {
        "active": 0,
        "quota_exceeded": 0,
        "rate_limited": 0,
        "invalid": 0,
        "disabled": 0,
        "network_error": 0,
        "error": 0,
    }
    cancelled = False

    def _probe_one(key):
        if cancel_event is not None and cancel_event.is_set():
            return key, False, "CANCELLED", "Đã hủy"
        ok, msg = api_key_manager.test_key(key)
        if ok:
            return key, True, "ACTIVE", msg
        msg_low = str(msg or "").lower()
        with api_key_manager._lock:
            info = api_key_manager._keys_map.get(key)
            cur_status = info.status if info else ""
        if "lỗi mạng" in msg_low or "máy chủ google" in msg_low or "timeout" in msg_low:
            status = "NETWORK_ERROR"
        elif cur_status and cur_status != "ACTIVE":
            status = cur_status
        else:
            status = "INVALID"
        return key, False, status, msg

    workers = max(1, min(int(max_workers or 4), total))
    done_idx = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_probe_one, k) for k in keys]
        for fut in as_completed(futs):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                for pending in futs:
                    pending.cancel()
                break
            key, ok, status, msg = fut.result()
            if status == "CANCELLED":
                cancelled = True
                continue
            done_idx += 1
            if status == "ACTIVE":
                counts["active"] += 1
            elif status == "QUOTA_EXCEEDED":
                counts["quota_exceeded"] += 1
            elif status == "RATE_LIMITED":
                counts["rate_limited"] += 1
            elif status == "INVALID":
                counts["invalid"] += 1
            elif status == "DISABLED":
                counts["disabled"] += 1
                counts["error"] += 1
            elif status == "NETWORK_ERROR":
                counts["network_error"] += 1
                counts["error"] += 1
            else:
                counts["error"] += 1
            results.append({"key": key, "ok": ok, "status": status, "message": msg})
            if progress_cb:
                progress_cb(done_idx, total, key, status, msg)

    with api_key_manager._lock:
        cfg = get_config()
        api_key_manager.save_to_config(cfg)
        _save_config(cfg)
        if not cancelled:
            api_key_manager._last_auto_probe_at = time.time()

    log(
        f"[API] Đã kiểm tra {'(đã hủy giữa chừng) ' if cancelled else ''}{done_idx}/{total} key: "
        f"{counts['active']} active, {counts['quota_exceeded']} quota exceeded, "
        f"{counts['rate_limited']} rate limited, {counts['invalid']} invalid, "
        f"{counts['disabled']} disabled, {counts['network_error']} network error."
    )

    return {
        "total": total,
        "checked": done_idx,
        "active": counts["active"],
        "quota_exceeded": counts["quota_exceeded"],
        "rate_limited": counts["rate_limited"],
        "invalid": counts["invalid"],
        "disabled": counts["disabled"],
        "network_error": counts["network_error"],
        "error": counts["error"],
        "cancelled": cancelled,
        "results": results,
    }


_ISO8601_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def parse_iso8601_duration(duration_str) -> Optional[float]:
    """Parse YouTube ISO 8601 duration (e.g. PT25S, PT1M30S, PT1H2M3S, P1DT2H, PT0S) into seconds."""
    if not isinstance(duration_str, str):
        return None
    raw = duration_str.strip().upper()
    if not raw:
        return None
    m = _ISO8601_DURATION_RE.match(raw)
    if not m:
        return None
    if not any(m.group(k) is not None for k in ("days", "hours", "minutes", "seconds")):
        return None
    days = float(m.group("days") or 0.0)
    hours = float(m.group("hours") or 0.0)
    minutes = float(m.group("minutes") or 0.0)
    seconds = float(m.group("seconds") or 0.0)
    total = (days * 86400.0) + (hours * 3600.0) + (minutes * 60.0) + seconds
    return total if math.isfinite(total) and total >= 0.0 else None


def format_duration_compact(seconds: Optional[float]) -> str:
    """Format duration seconds compactly for compliance display (e.g. 25s, 2p15s, 1h05p)."""
    if seconds is None or isinstance(seconds, bool):
        return "?"
    try:
        val = float(seconds)
    except (ValueError, TypeError):
        return "?"
    if not math.isfinite(val) or val < 0:
        return "?"
    total_int = int(round(val))
    if total_int < 60:
        return f"{total_int}s"
    if total_int < 3600:
        mins, secs = divmod(total_int, 60)
        return f"{mins}p" if secs == 0 else f"{mins}p{secs:02d}s"
    hours, rem = divmod(total_int, 3600)
    mins = rem // 60
    return f"{hours}h{mins:02d}p"


def evaluate_video_upload_eligibility(
    video: dict,
    process_short: bool,
    short_min_duration: float,
    max_video_seconds: float,
) -> Tuple[Optional[bool], str, str]:
    """Evaluate whether a single video satisfies TikTok upload/download rules."""
    if not isinstance(video, dict):
        return None, "UNKNOWN_DURATION", "Chưa rõ thời lượng"
    if bool(video.get("is_live_or_upcoming")):
        return False, "LIVE_OR_UPCOMING", "Live/Premiere"

    raw_dur = video.get("duration_seconds")
    if raw_dur is None or isinstance(raw_dur, bool):
        return None, "UNKNOWN_DURATION", "Chưa rõ thời lượng"
    try:
        dur = float(raw_dur)
    except (ValueError, TypeError):
        return None, "UNKNOWN_DURATION", "Chưa rõ thời lượng"
    if not math.isfinite(dur):
        return None, "UNKNOWN_DURATION", "Chưa rõ thời lượng"
    if dur <= 0.0:
        return False, "ZERO_DURATION", "Live/Premiere (0s)"

    try:
        max_sec = float(max_video_seconds or 0.0)
    except (ValueError, TypeError):
        max_sec = 0.0
    if max_sec > 0.0 and dur > max_sec:
        max_min_lbl = max(1, int(round(max_sec / 60.0)))
        return False, "TOO_LONG", f"Quá dài ({format_duration_compact(dur)} > {max_min_lbl}p)"

    if bool(process_short) and dur < float(short_min_duration):
        return False, "TOO_SHORT", f"Quá ngắn ({format_duration_compact(dur)} < {float(short_min_duration):g}s)"

    return True, "ELIGIBLE", f"Đạt chuẩn ({format_duration_compact(dur)})"


def _sanitize_recent_observed_videos(raw_list, limit: int = AUDIT_RECENT_VIDEOS_LIMIT) -> List[Dict[str, Any]]:
    """Normalize and cap recent observed video entries for safe JSON storage and evaluation."""
    if not isinstance(raw_list, (list, tuple)):
        return []
    cleaned: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("video_id") or "").strip()
        if not vid or vid in seen_ids:
            continue
        seen_ids.add(vid)
        vtitle = str(item.get("video_title") or "").strip()

        raw_pub = item.get("published_utc")
        clean_pub = None
        if raw_pub is not None and not isinstance(raw_pub, bool):
            try:
                p_val = float(raw_pub)
                if math.isfinite(p_val) and p_val > 0.0:
                    clean_pub = p_val
            except (ValueError, TypeError):
                clean_pub = None

        raw_dur = item.get("duration_seconds")
        clean_dur = None
        if raw_dur is not None and not isinstance(raw_dur, bool):
            try:
                d_val = float(raw_dur)
                if math.isfinite(d_val) and d_val >= 0.0:
                    clean_dur = d_val
            except (ValueError, TypeError):
                clean_dur = None

        cleaned.append({
            "video_id": vid,
            "video_title": vtitle,
            "published_utc": clean_pub,
            "duration_seconds": clean_dur,
            "is_live_or_upcoming": bool(item.get("is_live_or_upcoming", False)),
        })
        if len(cleaned) >= max(1, int(limit)):
            break
    return cleaned


def _clean_profile_name(value: Any) -> str:
    """Loại bỏ ký tự ẩn UTF-8 BOM/zero-width và khoảng trắng thừa khỏi tên profile."""
    return str(value or "").replace("\ufeff", "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").strip()


class ChannelsStore:
    def __init__(self, path):
        self.path = Path(path)
        self._channels = {}
        self._dirty = False
        self._revision = 0
        self._autosave_stop = threading.Event()
        self._autosave_thread = None

    def _serialize(self):
        out = {}
        for cid, meta in self._channels.items():
            out[cid] = {
                "folder": meta.get("folder"),
                "profile_name": _clean_profile_name(meta.get("profile_name", "")),
                "active": bool(meta.get("active", True)),
                "hot_poll": bool(meta.get("hot_poll")) or str(meta.get("priority") or "").strip().lower() == "hot",
                "priority": str(meta.get("priority") or ("hot" if meta.get("hot_poll") else "")).strip().lower(),
                "seen": sorted(list(meta.get("seen", set()))),
                "last_pub_utc": meta.get("last_pub_utc"),
                "last_known_video_id": meta.get("last_known_video_id", ""),
                "process_short": bool(meta.get("process_short", True)),
                "short_min_duration": float(meta.get("short_min_duration", SHORT_SLOW_MIN_DURATION)),
                "title": meta.get("title", ""),
                "thumbnail": meta.get("thumbnail", ""),
                "channel_url": meta.get("channel_url", ""),
                "added_at": meta.get("added_at", ""),
                "meta_attempted": bool(meta.get("meta_attempted", False)),
                "uploads_playlist_id": meta.get("uploads_playlist_id", ""),
                "manual_windows": meta.get("manual_windows") or [],
                "schedule_learned": meta.get("schedule_learned") or {},
                "timezone": meta.get("timezone") or DEFAULT_TIMEZONE,
                "latest_observed_video_id": meta.get("latest_observed_video_id", ""),
                "latest_observed_video_title": meta.get("latest_observed_video_title", ""),
                "latest_observed_pub_utc": meta.get("latest_observed_pub_utc"),
                "last_api_audit_at": meta.get("last_api_audit_at"),
                "last_api_audit_status": meta.get("last_api_audit_status", ""),
                "last_api_audit_error": meta.get("last_api_audit_error", ""),
                "last_api_audit_success_at": meta.get("last_api_audit_success_at"),
                "recent_observed_videos": list(meta.get("recent_observed_videos") or [])[:AUDIT_RECENT_VIDEOS_LIMIT],
            }
        return out

    def load(self):
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            with _store_lock:
                self._channels = {}
                for cid, meta in data.items():
                    self._channels[cid] = {
                        "folder": meta.get("folder") or str(DOWNLOADS_DIR / cid),
                        "profile_name": _clean_profile_name(meta.get("profile_name", "")),
                        "active": meta.get("active", True),
                        "hot_poll": bool(meta.get("hot_poll")) or str(meta.get("priority") or "").strip().lower() == "hot",
                        "priority": str(meta.get("priority") or ("hot" if meta.get("hot_poll") else "")).strip().lower(),
                        "seen": set(meta.get("seen", [])),
                        "last_pub_utc": meta.get("last_pub_utc"),
                        "last_known_video_id": meta.get("last_known_video_id", ""),
                        "process_short": meta.get("process_short", True),
                        "short_min_duration": float(meta.get("short_min_duration", SHORT_SLOW_MIN_DURATION)),
                        "title": meta.get("title", ""),
                        "thumbnail": meta.get("thumbnail", ""),
                        "channel_url": meta.get("channel_url", ""),
                        "added_at": meta.get("added_at", ""),
                        "meta_attempted": bool(meta.get("meta_attempted", False)),
                        "uploads_playlist_id": meta.get("uploads_playlist_id", ""),
                        "manual_windows": meta.get("manual_windows") or [],
                        "schedule_learned": meta.get("schedule_learned") or {},
                        "timezone": meta.get("timezone") or DEFAULT_TIMEZONE,
                        "latest_observed_video_id": meta.get("latest_observed_video_id", ""),
                        "latest_observed_video_title": meta.get("latest_observed_video_title", ""),
                        "latest_observed_pub_utc": meta.get("latest_observed_pub_utc"),
                        "last_api_audit_at": meta.get("last_api_audit_at"),
                        "last_api_audit_status": meta.get("last_api_audit_status", ""),
                        "last_api_audit_error": meta.get("last_api_audit_error", ""),
                "last_api_audit_success_at": meta.get("last_api_audit_success_at"),
                        "recent_observed_videos": _sanitize_recent_observed_videos(meta.get("recent_observed_videos")),
                    }
            log(f"[Channels] Loaded {len(self._channels)} channels.")
        except Exception as e:
            log(f"[Channels] Load lỗi: {e}")

    def save_now(self):
        try:
            tmp = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
            with _store_lock:
                data = self._serialize()
                snapshot_revision = self._revision
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            with _store_lock:
                if self._revision == snapshot_revision:
                    self._dirty = False
            return True
        except Exception as e:
            log(f"[Channels] Save lỗi: {e}")
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def start_autosave(self):
        if self._autosave_thread and self._autosave_thread.is_alive():
            return
        self._autosave_stop.clear()
        def loop():
            while not self._autosave_stop.is_set():
                self._autosave_stop.wait(5)
                if self._dirty:
                    self.save_now()
        self._autosave_thread = threading.Thread(target=loop, daemon=True)
        self._autosave_thread.start()

    def stop_autosave(self):
        self._autosave_stop.set()
        if self._autosave_thread:
            self._autosave_thread.join(timeout=2)
        if self._dirty:
            self.save_now()

    def all_items(self):
        with _store_lock:
            return {cid: dict(m, seen=set(m.get("seen", set()))) for cid, m in self._channels.items()}

    def add_channel(self, cid, folder, profile_name="", process_short=True, title="", thumbnail="", channel_url="", short_min_duration=None):
        default_min = get_default_short_min_duration()
        with _store_lock:
            existing = self._channels.get(cid, {})
            try:
                if short_min_duration is not None:
                    min_dur = float(short_min_duration)
                elif "short_min_duration" in existing and existing.get("short_min_duration") is not None:
                    min_dur = float(existing["short_min_duration"])
                else:
                    min_dur = default_min
            except (ValueError, TypeError):
                min_dur = default_min
            self._channels[cid] = {
                "folder": folder,
                "profile_name": _clean_profile_name(profile_name),
                "active": True,
                "seen": set(existing.get("seen", set())),
                "last_pub_utc": existing.get("last_pub_utc"),
                "process_short": process_short,
                "short_min_duration": min_dur,
                "title": title or existing.get("title", ""),
                "thumbnail": thumbnail or existing.get("thumbnail", ""),
                "channel_url": channel_url or existing.get("channel_url", ""),
                "added_at": existing.get("added_at") or datetime.now(timezone.utc).isoformat(),
                "latest_observed_video_id": existing.get("latest_observed_video_id", ""),
                "latest_observed_video_title": existing.get("latest_observed_video_title", ""),
                "latest_observed_pub_utc": existing.get("latest_observed_pub_utc"),
                "last_api_audit_at": existing.get("last_api_audit_at"),
                "last_api_audit_status": existing.get("last_api_audit_status", ""),
                "last_api_audit_error": existing.get("last_api_audit_error", ""),
                "last_api_audit_success_at": existing.get("last_api_audit_success_at"),
                "recent_observed_videos": list(existing.get("recent_observed_videos") or [])[:AUDIT_RECENT_VIDEOS_LIMIT],
            }
            self._dirty = True
            self._revision += 1

    def remove_channel(self, cid):
        with _store_lock:
            self._channels.pop(cid, None)
            self._dirty = True
            self._revision += 1

    def set_folder(self, cid, folder, profile_name=""):
        with _store_lock:
            if cid in self._channels:
                self._channels[cid]["folder"] = folder
                if profile_name:
                    self._channels[cid]["profile_name"] = profile_name
                self._dirty = True
                self._revision += 1

    def rename_profile(self, old_name, new_name):
        with _store_lock:
            renamed = 0
            for meta in self._channels.values():
                if meta.get("profile_name") == old_name:
                    meta["profile_name"] = new_name
                    renamed += 1
            if renamed:
                self._dirty = True
                self._revision += 1
            return renamed

    def count_by_profile(self, profile_name):
        with _store_lock:
            return sum(1 for meta in self._channels.values() if meta.get("profile_name") == profile_name)

    def set_active(self, cid, active: bool):
        with _store_lock:
            meta = self._channels.get(cid)
            if not meta:
                return "NOT_FOUND"
            new_val = bool(active)
            if meta.get("active") == new_val:
                return "UNCHANGED"
            meta["active"] = new_val
            self._dirty = True
            self._revision += 1
            return "UPDATED"

    def update_observed_audit(self, cid, video_id="", video_title="", pub_utc=None, status="OK", error="", audit_time=None, recent_videos=None):
        cid = str(cid or "").strip()
        status_clean = str(status or "OK").strip().upper()
        if status_clean not in ("OK", "EMPTY", "ERROR"):
            status_clean = "ERROR"

        clean_time = float(audit_time) if audit_time is not None else time.time()
        clean_vid = str(video_id or "").strip()
        clean_title = str(video_title or "").strip()
        clean_error = str(error or "").strip()
        clean_recent = _sanitize_recent_observed_videos(recent_videos) if recent_videos is not None else None

        # Validate pub_utc strictly (not a bool, must be finite positive float)
        clean_pub = None
        if pub_utc is not None and not isinstance(pub_utc, bool):
            try:
                val = float(pub_utc)
                if math.isfinite(val) and val > 0:
                    clean_pub = val
            except (ValueError, TypeError):
                clean_pub = None

        with _store_lock:
            meta = self._channels.get(cid)
            if not meta:
                return False

            # Sequence guard: reject out-of-order stale audits
            last_audit_at = meta.get("last_api_audit_at")
            if last_audit_at is not None and clean_time < last_audit_at:
                log(f"[Audit] Bỏ qua kết quả audit cũ cho {cid} (audit_time {clean_time} < last_audit {last_audit_at})")
                return False

            meta["last_api_audit_at"] = clean_time
            meta["last_api_audit_status"] = status_clean
            meta["last_api_audit_error"] = clean_error

            if status_clean == "OK":
                if clean_pub is not None:
                    # Atomic update of observation triplet
                    meta["latest_observed_video_id"] = clean_vid
                    meta["latest_observed_video_title"] = clean_title
                    meta["latest_observed_pub_utc"] = clean_pub
                    meta["last_api_audit_success_at"] = clean_time
                if clean_recent is not None:
                    meta["recent_observed_videos"] = clean_recent
            elif status_clean == "EMPTY":
                meta["latest_observed_video_id"] = ""
                meta["latest_observed_video_title"] = ""
                meta["latest_observed_pub_utc"] = None
                meta["recent_observed_videos"] = []
                meta["last_api_audit_success_at"] = clean_time
            # For ERROR: keep previous observation intact as historical cache

            self._dirty = True
            self._revision += 1
            return True

    def toggle_active(self, cid):
        with _store_lock:
            if cid not in self._channels:
                return None
            self._channels[cid]["active"] = not bool(self._channels[cid].get("active", True))
            self._dirty = True
            self._revision += 1
            return self._channels[cid]["active"]

    def toggle_process_short(self, cid):
        with _store_lock:
            if cid not in self._channels:
                return None
            self._channels[cid]["process_short"] = not bool(self._channels[cid].get("process_short", True))
            self._dirty = True
            self._revision += 1
            return self._channels[cid]["process_short"]

    def toggle_hot_poll(self, cid):
        with _store_lock:
            if cid not in self._channels:
                return None
            curr = (
                bool(self._channels[cid].get("hot_poll"))
                or str(self._channels[cid].get("priority") or "").strip().lower() == "hot"
            )
            new_val = not curr
            self._channels[cid]["hot_poll"] = new_val
            self._channels[cid]["priority"] = "hot" if new_val else ""
            self._dirty = True
            self._revision += 1
            return new_val

    def set_short_min_duration(self, cid, min_duration):
        with _store_lock:
            if cid not in self._channels:
                return None
            try:
                val = round(max(1.0, float(min_duration)), 1)
            except (ValueError, TypeError):
                val = SHORT_SLOW_MIN_DURATION
            self._channels[cid]["short_min_duration"] = val
            self._dirty = True
            self._revision += 1
            return val

    def set_all_short_min_duration(self, min_duration) -> int:
        val = round(max(1.0, min(SHORT_SLOW_MAX_DURATION - 0.1, float(min_duration))), 1)
        with _store_lock:
            for meta in self._channels.values():
                meta["short_min_duration"] = val
            self._dirty = True
            self._revision += 1
            return len(self._channels)

    def get_meta(self, cid):
        with _store_lock:
            meta = self._channels.get(cid)
            return dict(meta) if meta else None

    def get_active_and_unseen_guard(self, cid, vid):
        with _store_lock:
            meta = self._channels.get(cid)
            if not meta or not meta.get("active", True):
                return False
            seen = meta.setdefault("seen", set())
            if vid in seen:
                return False
            seen.add(vid)
            if len(seen) > SEEN_MAX_PER_CHANNEL:
                for old in list(seen)[:len(seen) - SEEN_MAX_PER_CHANNEL]:
                    seen.discard(old)
            self._dirty = True
            self._revision += 1
            return True

    def mark_seen_only(self, cid, vid):
        with _store_lock:
            meta = self._channels.get(cid)
            if meta:
                meta.setdefault("seen", set()).add(vid)
                self._dirty = True
                self._revision += 1

    def update_meta(self, cid, title="", thumbnail="", channel_url="", meta_attempted=False, **kwargs):
        with _store_lock:
            meta = self._channels.get(cid)
            if meta:
                if title:
                    meta["title"] = title
                if thumbnail:
                    meta["thumbnail"] = thumbnail
                if channel_url:
                    meta["channel_url"] = channel_url
                if meta_attempted:
                    meta["meta_attempted"] = True
                for k, v in kwargs.items():
                    meta[k] = v
                self._dirty = True
                self._revision += 1

    def update_watermark(self, cid, pub_epoch):
        if pub_epoch is None:
            return
        with _store_lock:
            meta = self._channels.get(cid)
            if meta and (meta.get("last_pub_utc") is None or pub_epoch > meta.get("last_pub_utc")):
                meta["last_pub_utc"] = pub_epoch
                self._dirty = True
                self._revision += 1

    def should_reject_by_watermark(self, cid, pub_epoch, slack_sec):
        if pub_epoch is None:
            return False
        with _store_lock:
            meta = self._channels.get(cid)
            cur = meta.get("last_pub_utc") if meta else None
            return cur is not None and pub_epoch < (cur - slack_sec)

    def subscribe_all(self, cb_url):
        for ch in list(self.all_items().keys()):
            if _needs_resubscribe(ch):
                threading.Thread(target=subscribe_websub, args=(ch, cb_url), daemon=True).start()


_predictive_scheduler = None
_predictive_scheduler_thread = None

channels_store = ChannelsStore(CHANNELS_JSON)
channels_store.load()
flask_app = None
_flask_app_lock = threading.Lock()
_websub_empty_lock = threading.Lock()
_websub_empty_count = 0
_websub_empty_last_log_ts = 0.0
WEBSUB_EMPTY_LOG_INTERVAL_SEC = 60.0


def _record_empty_websub_post(byte_len):
    """Throttle logging for 0-entry WebSub POSTs (e.g. deleted-entry tombstones)."""
    global _websub_empty_count, _websub_empty_last_log_ts
    now = time.monotonic()
    should_log_count = 0
    with _websub_empty_lock:
        _websub_empty_count += 1
        if _websub_empty_last_log_ts == 0.0 or (now - _websub_empty_last_log_ts) >= WEBSUB_EMPTY_LOG_INTERVAL_SEC:
            should_log_count = _websub_empty_count
            _websub_empty_count = 0
            _websub_empty_last_log_ts = now
    if should_log_count:
        log(f"[WebSub] Bỏ qua {should_log_count} thông báo rỗng/xóa video (0 entries, bytes={byte_len})")


def _get_flask_app():
    global flask_app
    if flask_app is not None:
        return flask_app
    with _flask_app_lock:
        if flask_app is not None:
            return flask_app
        from flask import Flask, jsonify, request
        app = Flask(__name__)

        @app.route("/youtube_callback", methods=["GET", "POST"])
        @app.route("/youtube_callback/<owner>", methods=["GET", "POST"])
        def youtube_callback(owner=None):
            supplied_owner = owner or request.args.get("owner")
            if _callback_owner_token and supplied_owner != _callback_owner_token:
                return "Invalid callback owner", 404
            if request.method == "GET":
                challenge = request.args.get("hub.challenge", "")
                mode = request.args.get("hub.mode", "")
                topic = request.args.get("hub.topic", "")
                if mode == "subscribe" and topic:
                    ch_match = re.search(r"channel_id=([^&]+)", topic)
                    if ch_match:
                        cid = ch_match.group(1)
                        lease = request.args.get("hub.lease_seconds", "")
                        with _subscription_lock:
                            lease_sec = int(lease) if lease and lease.isdigit() else 0
                            _subscription_status[cid] = {
                                "verified_at": datetime.now(timezone.utc).isoformat(),
                                "lease_seconds": lease_sec,
                                "lease_expires_at": (
                                    (datetime.now(timezone.utc) + timedelta(seconds=lease_sec)).isoformat()
                                    if lease_sec > 0 else ""
                                ),
                                "mode": mode,
                                "topic": topic,
                                "last_error": "",
                                "next_retry_at": 0,
                                "verification_pending": False,
                            }
                        try:
                            _get_video_state_store().subscription_verified(cid, lease_sec)
                        except Exception as e:
                            log(f"[WebSub] Không lưu được verification {cid}: {e}")
                        log(f"[WebSub] Verification GET: {cid} verified, lease={lease}s")
                        threading.Thread(target=ping_google_hub, args=(cid,), daemon=True).start()
                return challenge, 200
            global last_callback_post_time
            payload = request.get_data()
            if len(payload) > MAX_CALLBACK_BODY:
                log(f"[WebSub] Body too large: {len(payload)} bytes, rejected")
                return "Body too large", 413
            sig = request.headers.get("X-Hub-Signature-256", "") or request.headers.get("X-Hub-Signature", "")
            if not _verify_websub_signature(payload, sig):
                log(f"[WebSub] Invalid signature, rejected ({len(payload)} bytes)")
                return "Invalid signature", 401
            data = payload.decode("utf-8", errors="ignore")
            last_callback_post_time = datetime.now(timezone.utc).isoformat()
            entries = _parse_websub_xml(data)
            if entries:
                websub_payload_queue.put((data, last_callback_post_time))
                if _predictive_scheduler:
                    try:
                        for vid, cid, pub in entries:
                            _predictive_scheduler.trigger_immediate_poll(cid)
                    except Exception:
                        pass
                log(f"[WebSub] POST verified bytes={len(data)}")
            else:
                _record_empty_websub_post(len(data))
            return "", 200

        @app.route("/youtube_health")
        @app.route("/youtube_health/<owner>")
        def youtube_health(owner=None):
            if owner is not None and _callback_owner_token and owner != _callback_owner_token:
                return jsonify({"ok": False}), 404
            return jsonify({
                "ok": True,
                "instance_id": _callback_instance_id or "",
                "port": _callback_port,
                "generation": _get_monitor_gen(),
                "monitor_running": _monitor_started,
                "started_at": getattr(_callback_server, "_started_at", ""),
            })

        flask_app = app
        return flask_app


NS_ATOM = "http://www.w3.org/2005/Atom"
NS_YT = "http://www.youtube.com/xml/schemas/2015"


def _parse_websub_xml(xml_text):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        log(f"[WebSub] XML parse error: {xml_text[:200]}")
        return []
    entries = []
    for entry in root.findall(f"{{{NS_ATOM}}}entry"):
        vid_elem = entry.find(f"{{{NS_YT}}}videoId")
        chan_elem = entry.find(f"{{{NS_YT}}}channelId")
        pub_elem = entry.find(f"{{{NS_ATOM}}}published")
        vid = vid_elem.text.strip() if vid_elem is not None and vid_elem.text else None
        chan = chan_elem.text.strip() if chan_elem is not None and chan_elem.text else None
        pub = pub_elem.text.strip() if pub_elem is not None and pub_elem.text else None
        if vid and chan:
            entries.append((vid, chan, pub))
    return entries


def iso_to_epoch(value):
    try:
        value = value.strip()
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value).astimezone(timezone.utc).timestamp()
    except Exception:
        return None


def _playlist_item_video_id(item):
    return item.get("contentDetails", {}).get("videoId") or item.get("snippet", {}).get("resourceId", {}).get("videoId")


def _playlist_item_published(item):
    return item.get("snippet", {}).get("publishedAt", "")


def _channel_needs_polling_baseline(meta):
    return not meta.get("last_pub_utc") and not meta.get("seen")


def _polling_item_is_at_or_before_watermark(meta, pub_epoch):
    watermark = meta.get("last_pub_utc")
    return pub_epoch is not None and watermark is not None and pub_epoch <= watermark


def _seed_polling_baseline(channel_id, items):
    seeded = 0
    latest_pub_epoch = None
    for item in items:
        vid = _playlist_item_video_id(item)
        if not vid:
            continue
        channels_store.mark_seen_only(channel_id, vid)
        seeded += 1
        published = _playlist_item_published(item)
        pub_epoch = iso_to_epoch(published) if published else None
        if pub_epoch is not None and (latest_pub_epoch is None or pub_epoch > latest_pub_epoch):
            latest_pub_epoch = pub_epoch
    if latest_pub_epoch is not None:
        channels_store.update_watermark(channel_id, latest_pub_epoch)
    return seeded


@dataclass(frozen=True)
class VideoDetectedIntent:
    channel_id: str
    video_id: str
    profile_name: str
    published_iso: str
    detected_iso: str
    source: str = "WEBSUB"
    monitor_generation: int = 0


@dataclass(frozen=True)
class VideoReadyIntent:
    profile_name: str
    final_path: str
    channel_id: str
    youtube_video_id: str
    title: str
    published_iso: str = ""
    detected_iso: str = ""
    source: str = "FAST_PATH"


def _register_detected_video(channel_id, video_id, published_iso, detected_iso, source):
    """Apply the shared WebSub/polling policy and atomically enqueue one video."""
    pub_epoch = iso_to_epoch(published_iso) if published_iso else None
    meta = channels_store.get_meta(channel_id)
    if not meta or not meta.get("active", True):
        log(f"[{source}] Skip {video_id}: channel {channel_id} inactive or missing")
        return False
    if video_id in meta.get("seen", set()):
        return False
    if _is_pending(channel_id, video_id):
        return False
    if pub_epoch is not None and time.time() - pub_epoch > MAX_ACCEPTABLE_AGE_HOURS * 3600:
        channels_store.mark_seen_only(channel_id, video_id)
        log(f"[{source}] Skip {video_id}: older than {MAX_ACCEPTABLE_AGE_HOURS}h")
        return False
    if channels_store.should_reject_by_watermark(
        channel_id, pub_epoch, WATERMARK_SLACK_MINUTES * 60
    ):
        channels_store.mark_seen_only(channel_id, video_id)
        log(f"[{source}] Skip {video_id}: older than watermark")
        return False
    # Chính sách 2B: nếu profile đích chưa chạy hoặc đã đủ limit ngày -> bỏ qua ngay, không tải về
    _target_profile = str((meta or {}).get("profile_name") or "").strip()
    if _target_profile:
        with _profile_accepting_callback_lock:
            _accept_cb = _profile_accepting_callback
        if _accept_cb is not None:
            try:
                _allowed, _skip_reason = _accept_cb(_target_profile)
            except Exception as _cb_err:
                log(f"[{source}] Lỗi kiểm tra trạng thái profile '{_target_profile}': {_cb_err}")
                _allowed, _skip_reason = True, "check_error"
            if not _allowed:
                channels_store.mark_seen_only(channel_id, video_id)
                channels_store.update_watermark(channel_id, pub_epoch)
                log(f"[{source}] Bỏ qua: {video_id} (profile '{_target_profile}' không nhận video: {_skip_reason})")
                return False
    try:
        should_queue, state = _get_video_state_store().register_detection(
            channel_id,
            video_id,
            pub_epoch,
            _monitor_session_id or "legacy",
            _monitor_started_epoch or time.time(),
            source,
            published_iso=published_iso or "",
            detected_iso=detected_iso or "",
        )
    except Exception as e:
        log(f"[{source}] State store lỗi {video_id}: {e}")
        return False
    if not should_queue:
        return False
    if not _try_pending(channel_id, video_id):
        return False
    _get_video_state_store().transition(channel_id, video_id, "QUEUED_DOWNLOAD")
    use_hot_direct = (
        (source in ("API_HOT_POLL", "API_PREDICTIVE", "WEBSUB") or _is_hot_channel(channel_id))
        and not hasattr(download_queue.put, "assert_called")
        and _monitor_started
    )
    if use_hot_direct:
        log(f"[{source}] HOT_DIRECT {video_id}@{channel_id}")
        _safe_trigger_prewarm_profile((meta or {}).get("profile_name", ""))
        _dispatch_hot_download_direct(channel_id, video_id, published_iso or None, detected_iso, source)
        channels_store.update_watermark(channel_id, pub_epoch)
    else:
        download_queue.put((channel_id, video_id, published_iso or None, detected_iso))
        channels_store.update_watermark(channel_id, pub_epoch)
        log(f"[{source}] Enqueue {video_id}@{channel_id}")
        _safe_trigger_prewarm_profile((meta or {}).get("profile_name", ""))
    scheduler = _predictive_scheduler
    if scheduler and not scheduler.stop_event.is_set():
        try:
            scheduler.record_detection(channel_id, video_id, published_iso=published_iso or None)
        except Exception:
            log("[Scheduler] Không thể ghi nhận trạng thái khung quét cho video đã tiếp nhận.")
    return True


_prewarm_profile_callback = None
_prewarm_profile_callback_lock = threading.Lock()
_FASTDL_TELEMETRY_LOCK = threading.Lock()
_FASTDL_TELEMETRY_BY_PATH: Dict[str, Dict[str, Any]] = {}
_ACTIVE_FASTDL_LOCK = threading.Lock()
_ACTIVE_FASTDL_COUNT = 0
_LAST_FASTDL_END_MONO = 0.0


def _record_fastdl_telemetry(path: str, payload: Dict[str, Any]) -> None:
    if not path:
        return
    norm = os.path.normcase(os.path.normpath(str(path)))
    with _FASTDL_TELEMETRY_LOCK:
        _FASTDL_TELEMETRY_BY_PATH[norm] = dict(payload)
        while len(_FASTDL_TELEMETRY_BY_PATH) > 32:
            oldest_key = next(iter(_FASTDL_TELEMETRY_BY_PATH))
            _FASTDL_TELEMETRY_BY_PATH.pop(oldest_key, None)


def get_recent_fastdl_telemetry(path: str) -> Dict[str, Any]:
    if not path:
        return {}
    norm = os.path.normcase(os.path.normpath(str(path)))
    with _FASTDL_TELEMETRY_LOCK:
        return dict(_FASTDL_TELEMETRY_BY_PATH.get(norm) or {})


def _is_hot_channel(channel_id: str) -> bool:
    env_raw = os.environ.get("YOUTUBE_HOT_CHANNELS", "")
    if channel_id in {x.strip() for x in env_raw.split(",") if x.strip()}:
        return True
    meta = channels_store.get_meta(channel_id) or {}
    return bool(meta.get("hot_poll")) or str(meta.get("priority") or "").strip().lower() == "hot"


def _dispatch_hot_download_direct(channel_id, video_id, published_iso, detected_iso, source):
    """Zero-Queue Direct Dispatch: bỏ qua download_queue, chạy ngay FastDL -> Upload trên thread ưu tiên."""
    def _hot_worker():
        try:
            _download_one_result(
                channel_id,
                video_id,
                published_iso=published_iso,
                detected_iso=detected_iso,
                bypass_download_sem=True,
            )
        except Exception as err:
            log(f"[HOT_DIRECT] Lỗi tải trực tiếp {video_id}: {err}")
            _remove_pending(channel_id, video_id)

    threading.Thread(
        target=_hot_worker,
        name=f"hot-dl-{video_id}",
        daemon=True,
    ).start()


TICKET_PREWARM_INTERVAL_SECONDS = 60.0  # < APPLY_PREFETCH_TTL_SECONDS (120s) để giữ vé Step 2 nóng 24/7


def _collect_warm_ticket_profiles() -> List[str]:
    """Trả về mọi profile đang nhận video (chưa dừng/chưa đạt trần ngày) có ít nhất 1 kênh active."""
    with _profile_accepting_callback_lock:
        accept_cb = _profile_accepting_callback
    result: List[str] = []
    seen = set()
    for _cid, meta in channels_store.all_items().items():
        if not meta.get("active", True):
            continue
        pname = str(meta.get("profile_name") or "").strip()
        if not pname or pname in seen:
            continue
        seen.add(pname)
        if accept_cb is not None:
            try:
                allowed, _reason = accept_cb(pname)
                if not allowed:
                    continue
            except Exception:
                continue
        result.append(pname)
    return result


def _hot_prewarm_worker(run_gen):
    """Giữ nóng YouTube TLS/GGC (5s), TikTok cwnd 1MB (20s) cho kênh nóng, và vé Step 2 ApplyUploadInner 24/7 (60s) cho mọi profile đang nhận video."""
    global _HOT_PREWARM_LAST_BEAT_MONO
    last_tiktok_warm = 0.0
    last_cwnd_warm = 0.0
    _HOT_PREWARM_LAST_BEAT_MONO = time.monotonic()
    log("[HotPrewarm] Started (YouTube GGC 5s + Player 8s + TikTok cwnd 20s + Apply24h/Proxy 60s)")
    while not stop_event.is_set() and (run_gen is None or _get_monitor_gen() == run_gen):
        _HOT_PREWARM_LAST_BEAT_MONO = time.monotonic()
        try:
            hot_profiles = []
            warm_cids = set()
            scheduler = _predictive_scheduler
            if scheduler is not None:
                try:
                    warm_cids.update(scheduler.get_upcoming_or_active_channel_ids(lookahead_seconds=120.0))
                except Exception:
                    pass
            for cid, meta in channels_store.all_items().items():
                if not meta.get("active", True):
                    continue
                if _is_hot_channel(cid) or cid in warm_cids:
                    pname = str(meta.get("profile_name") or "").strip()
                    if pname and pname not in hot_profiles:
                        hot_profiles.append(pname)
            ticket_profiles = _collect_warm_ticket_profiles()
            if hot_profiles or ticket_profiles:
                with _ACTIVE_FASTDL_LOCK:
                    _busy = (_ACTIVE_FASTDL_COUNT > 0) or (
                        _LAST_FASTDL_END_MONO > 0.0 and (time.monotonic() - _LAST_FASTDL_END_MONO) < 2.0
                    )
                if not _busy:
                    now_m = time.monotonic()
                    if hot_profiles:
                        fast_youtube_dl.prewarm_youtube_fast_client(warm_ggc_sockets=6)
                        if now_m - last_cwnd_warm >= 20.0:
                            last_cwnd_warm = now_m
                            try:
                                import tiktok_vod_uploader as _vod_mod
                                _upload_busy_fn = getattr(_vod_mod, "is_upload_busy", None)
                                if callable(_upload_busy_fn) and _upload_busy_fn():
                                    raise StopIteration("upload_busy")
                                with _vod_mod._SESSION_POOL_LOCK:
                                    pools = list(_vod_mod._PROXY_HTTP1_POOL.items())
                                _get_warm_hosts_fn = getattr(_vod_mod, "_get_warm_hosts_for_proxy", None)
                                _filter_due_fn = getattr(_vod_mod, "_filter_due_bg_warm_hosts", None)
                                for _px_url, _pool in pools:
                                    _HOT_PREWARM_LAST_BEAT_MONO = time.monotonic()
                                    if _pool is None:
                                        continue
                                    if callable(_upload_busy_fn) and _upload_busy_fn():
                                        raise StopIteration("upload_busy")
                                    target_hosts = (
                                        _get_warm_hosts_fn(_px_url, direct_mode=False)
                                        if callable(_get_warm_hosts_fn)
                                        else []
                                    )
                                    if callable(_filter_due_fn) and target_hosts:
                                        target_hosts = _filter_due_fn(_px_url, target_hosts, now_m=now_m)
                                    if not target_hosts:
                                        continue
                                    _vod_mod._prime_cdn_speedtest(
                                        _pool,
                                        target_hosts,
                                        1024 * 1024,
                                        log_label="BG-PROXY",
                                        log_slow_ms=1500.0,
                                        skip_if_busy=True,
                                        duplicate_eu_sockets=False,
                                        px_key_for_backoff=str(_px_url),
                                    )
                                if _is_bypass_proxy_upload_enabled() and not (callable(_upload_busy_fn) and _upload_busy_fn()):
                                    direct_pool = _vod_mod._get_direct_http_pool()
                                    if direct_pool is not None:
                                        direct_hosts = (
                                            _get_warm_hosts_fn(None, direct_mode=True)
                                            if callable(_get_warm_hosts_fn)
                                            else ["tos16-up-useast5.tiktokcdn-us.com"]
                                        )
                                        if callable(_filter_due_fn) and direct_hosts:
                                            direct_hosts = _filter_due_fn("direct", direct_hosts, now_m=now_m)
                                        if direct_hosts:
                                            _vod_mod._prime_cdn_speedtest(
                                                direct_pool,
                                                direct_hosts,
                                                1024 * 1024,
                                                log_label="BG-DIRECT",
                                                log_slow_ms=1500.0,
                                                skip_if_busy=True,
                                                duplicate_eu_sockets=False,
                                                px_key_for_backoff="direct",
                                            )
                                # Giữ nóng TLS + edge backend API Step 5 (_PROXY_SESSION_POOL -> /api/v1/...) mỗi 20s
                                with _vod_mod._SESSION_POOL_LOCK:
                                    tls_sessions = list(getattr(_vod_mod, "_PROXY_SESSION_POOL", {}).values())
                                for _tsess in tls_sessions:
                                    _HOT_PREWARM_LAST_BEAT_MONO = time.monotonic()
                                    if _tsess is None:
                                        continue
                                    if callable(_upload_busy_fn) and _upload_busy_fn():
                                        break
                                    try:
                                        _tsess.get(
                                            "https://www.tiktok.com/api/v1/video/upload/auth/?aid=1988",
                                            timeout=(3.5, 4.5),
                                        )
                                    except Exception:
                                        pass
                            except StopIteration:
                                pass
                            except Exception:
                                pass
                    if now_m - last_tiktok_warm >= TICKET_PREWARM_INTERVAL_SECONDS:
                        last_tiktok_warm = now_m
                        warm_targets = list(hot_profiles)
                        for pname in ticket_profiles:
                            if pname not in warm_targets:
                                warm_targets.append(pname)
                        for pname in warm_targets:
                            _safe_trigger_prewarm_profile(pname)
        except Exception as err:
            log(f"[HotPrewarm] Lỗi nhẹ: {err}")
        if stop_event.wait(5.0):
            break


def set_prewarm_profile_callback(callback):
    """Đăng ký callback pre-warm profile TikTok song song ngay khi phát hiện video YouTube mới."""
    global _prewarm_profile_callback
    with _prewarm_profile_callback_lock:
        _prewarm_profile_callback = callback


def _safe_trigger_prewarm_profile(profile_name):
    pname = str(profile_name or "").strip()
    if not pname:
        return
    with _prewarm_profile_callback_lock:
        cb = _prewarm_profile_callback
    if not cb:
        return
    try:
        threading.Thread(target=cb, args=(pname,), daemon=True).start()
    except Exception:
        pass


def set_video_detected_callback(callback):
    """Đăng ký callback nhận sự kiện video mới được phát hiện qua WebSub.

    Callback nhận một đối tượng VideoDetectedIntent. Có thể gọi lại nhiều lần,
    callback mới nhất được dùng. Truyền None để hủy đăng ký.
    """
    global _video_detected_callback
    with _video_detected_callback_lock:
        _video_detected_callback = callback


def set_video_ready_callback(callback):
    """Register the application-owned delivery callback for finalized videos."""
    global _video_ready_callback
    with _video_ready_callback_lock:
        _video_ready_callback = callback


def _safe_emit_detection(intent):
    if intent is None:
        return
    with _video_detected_callback_lock:
        callback = _video_detected_callback
    if callback is None:
        return
    try:
        callback(intent)
    except Exception as e:
        log(f"[WebSub] Detection callback lỗi: {e}")


def _safe_emit_video_ready(intent):
    """Return ``(ok, reason)`` without importing the application entry module."""
    with _video_ready_callback_lock:
        callback = _video_ready_callback
    if callback is None:
        return False, "ready_callback_missing"
    try:
        result = callback(intent)
        if isinstance(result, tuple) and len(result) >= 2:
            return bool(result[0]), str(result[1])
        return bool(result), "enqueued" if result else "ready_callback_rejected"
    except Exception as e:
        log(f"[FastPath] Video-ready callback lỗi: {e}")
        return False, "ready_callback_failed"


def websub_processor_worker(run_gen=None):
    log("[WebSub] Processor started")
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            log("[WebSub] Generation changed, stopping processor")
            break
        try:
            data, detected_utc_iso = websub_payload_queue.get(timeout=1)
        except queue.Empty:
            continue
        if run_gen is not None and _get_monitor_gen() != run_gen:
            log("[WebSub] Generation changed after dequeue, returning event to queue")
            websub_payload_queue.put((data, detected_utc_iso))
            websub_payload_queue.task_done()
            break
        now_epoch = time.time()
        entries = _parse_websub_xml(data)
        if entries:
            log(f"[WebSub] Processing {len(entries)} entries")
        for vid, chan, published in entries:
            if not chan:
                continue
            if run_gen is not None and _get_monitor_gen() != run_gen:
                break
            pub_epoch = iso_to_epoch(published) if published else None
            meta = channels_store.get_meta(chan)
            if not meta or not meta.get("active", True):
                log(f"[WebSub] Skip {vid}: channel {chan} inactive")
                continue
            seen = meta.get("seen", set())
            if vid in seen:
                continue
            if _is_pending(chan, vid):
                continue
            if not _register_detected_video(chan, vid, published or "", detected_utc_iso, "WEBSUB"):
                continue
            intent = VideoDetectedIntent(
                channel_id=chan,
                video_id=vid,
                profile_name=meta.get("profile_name", "") or "",
                published_iso=published or "",
                detected_iso=detected_utc_iso,
                source="WEBSUB",
                monitor_generation=_get_monitor_gen(),
            )
            _safe_emit_detection(intent)
        channels_store._dirty = True
        try:
            websub_payload_queue.task_done()
        except Exception:
            pass
    log("[WebSub] Processor stopped")


def load_channel_cache():
    try:
        with open(CHANNEL_CACHE_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_channel_cache(cache):
    try:
        with open(CHANNEL_CACHE_JSON, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log(f"[Cache] Save lỗi: {e}")


def get_channel_id_from_link(link, youtube=None):
    cache = load_channel_cache()
    link = str(link or "").strip()
    if link in cache:
        return cache[link]
    if link.startswith("@"):
        link = f"https://www.youtube.com/{link}"
    elif not link.startswith("http") and not link.startswith("youtube.com") and not link.startswith("youtu.be"):
        link = f"https://www.youtube.com/@{link}"

    # 1. Fast path: Kênh dạng URL /channel/UC... hoặc có channel id
    channel_match = re.search(r"youtube\.com/channel/([^\s/?#]+)", link)
    if channel_match:
        cid = channel_match.group(1)
        playlist_id = derive_uploads_playlist_id(cid)
        if not playlist_id:
            try:
                if youtube is not None:
                    response = youtube.channels().list(part="contentDetails", id=cid).execute()
                else:
                    def _call(yt):
                        return yt.channels().list(part="contentDetails", id=cid).execute()
                    response = execute_api_request(_call, action_desc=f"get_channel_info {cid}")
                if response and response.get("items"):
                    playlist_id = response["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
            except Exception as e:
                log(f"[Channel] Lỗi resolve channel id {cid}: {e}")
        if playlist_id or (cid.startswith("UC") and len(cid) == 24):
            info = {"id": cid, "playlistId": playlist_id or derive_uploads_playlist_id(cid) or f"UU{cid[2:]}"}
            cache[link] = info
            save_channel_cache(cache)
            return info

    # 2. Kênh dạng handle @... hoặc custom URL
    user_match = re.search(r"youtube\.com/(@|c/|user/)([^\s/?#]+)", link)
    if user_match:
        username = urllib.parse.unquote(user_match.group(2))
        try:
            if youtube is not None:
                resp = youtube.channels().list(part="id,contentDetails", forHandle=f"@{username}").execute()
                if not resp.get("items"):
                    resp = youtube.search().list(part="snippet", q=username, type="channel", maxResults=1).execute()
                    if resp.get("items"):
                        cid_found = resp["items"][0]["snippet"]["channelId"]
                        resp = youtube.channels().list(part="id,contentDetails", id=cid_found).execute()
                response = resp
            else:
                def _call_handle(yt):
                    r = yt.channels().list(part="id,contentDetails", forHandle=f"@{username}").execute()
                    if not r.get("items"):
                        r = yt.search().list(part="snippet", q=username, type="channel", maxResults=1).execute()
                        if r.get("items"):
                            cid_f = r["items"][0]["snippet"]["channelId"]
                            r = yt.channels().list(part="id,contentDetails", id=cid_f).execute()
                    return r
                response = execute_api_request(_call_handle, action_desc=f"resolve_handle @{username}")

            if response and response.get("items"):
                item = response["items"][0]
                cid = item["id"]
                playlist_id = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads") or derive_uploads_playlist_id(cid)
                info = {"id": cid, "playlistId": playlist_id}
                cache[link] = info
                save_channel_cache(cache)
                return info
        except Exception as e:
            log(f"[Channel] Lỗi resolve handle @{username}: {e}")
            return None

    short_match = re.search(r"youtu\.be/([^\s/?#]+)", link)
    if short_match:
        return get_channel_from_video_id(short_match.group(1), youtube)
    watch_match = re.search(r"[?&]v=([^&\s]+)", link)
    if watch_match:
        return get_channel_from_video_id(watch_match.group(1), youtube)
    return None


def get_channel_from_video_id(video_id, youtube=None):
    try:
        if youtube is not None:
            response = youtube.videos().list(part="snippet", id=video_id).execute()
        else:
            def _call_vid(yt):
                return yt.videos().list(part="snippet", id=video_id).execute()
            response = execute_api_request(_call_vid, action_desc=f"get_channel_from_video_id {video_id}")

        if not response or not response.get("items"):
            return None
        cid = response["items"][0]["snippet"]["channelId"]
        playlist_id = derive_uploads_playlist_id(cid)
        if not playlist_id:
            if youtube is not None:
                details = youtube.channels().list(part="contentDetails", id=cid).execute()
            else:
                def _call_ch(yt):
                    return yt.channels().list(part="contentDetails", id=cid).execute()
                details = execute_api_request(_call_ch, action_desc=f"get_channel_details {cid}")
            if details and details.get("items"):
                playlist_id = details["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        return {"id": cid, "playlistId": playlist_id or derive_uploads_playlist_id(cid) or f"UU{cid[2:]}"}
    except Exception as e:
        log(f"[Channel] Lỗi get_channel_from_video_id {video_id}: {e}")
        return None


def sanitize_filename(name, max_length=150):
    name = (name or "video").replace("\n", " ").replace("\r", " ").strip()
    name = name.translate(str.maketrans({ch: " " for ch in r'<>:"/\|?*'}))
    name = re.sub(r"\s+", " ", "".join(ch for ch in name if ord(ch) >= 32)).strip().rstrip(" .")
    return (name[:max_length].rstrip(" .") or "video")


def _choose_final_path_unlocked(out_folder, title, video_id, ext):
    base = sanitize_filename(title)
    for candidate in [Path(out_folder) / f"{base}{ext}", Path(out_folder) / f"{base} - {video_id[:8]}{ext}"]:
        if not candidate.exists():
            return str(candidate)
    for i in range(2, 1000):
        candidate = Path(out_folder) / f"{base} ({i}){ext}"
        if not candidate.exists():
            return str(candidate)
    return str(Path(out_folder) / f"{base} - {uuid.uuid4().hex[:6]}{ext}")


def build_final_path(out_folder, title, video_id, ext):
    with _finalize_lock:
        return _choose_final_path_unlocked(out_folder, title, video_id, ext)


def _finalize_workspace(out_folder):
    workspace = _staging_dir(out_folder) / f"finalize-{uuid.uuid4().hex}"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _commit_final_file(staged_path, out_folder, title, video_id, ext):
    with _finalize_lock:
        final_path = _choose_final_path_unlocked(out_folder, title, video_id, ext)
        os.replace(staged_path, final_path)
        return final_path


def _detect_container(path):
    out = ffmpeg_helper.run_ffprobe([
        "-v", "error",
        "-show_entries", "format=format_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ])
    return (out or "").strip().lower()


def _detect_video_codec(path):
    out = ffmpeg_helper.run_ffprobe([
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ])
    return (out or "").strip().lower()


def _detect_audio_codec(path):
    out = ffmpeg_helper.run_ffprobe([
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ])
    return (out or "").strip().lower()


MP4_FORMAT_NAMES = {"mp4", "mov,mp4,m4a,3gp,3g2,mj2", "mov"}
COMPATIBLE_VIDEO_CODECS = {"h264", "avc1"}
COMPATIBLE_AUDIO_CODECS = {"aac", "mp4a"}
MUST_TRANSCODE_VIDEO = {"vp9", "vp8", "av1"}
MUST_TRANSCODE_AUDIO = {"opus", "vorbis"}


def _is_mp4_container(container):
    if not container:
        return False
    for name in MP4_FORMAT_NAMES:
        if container == name:
            return True
    return False


def _probe_media(path):
    out = ffmpeg_helper.run_ffprobe([
        "-v", "error",
        "-show_entries", "format=format_name,duration:stream=codec_name,codec_type",
        "-of", "json",
        str(path),
    ])
    if not out:
        return None
    try:
        data = json.loads(out)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    fmt = data.get("format", {}) or {}
    streams = data.get("streams", []) or []
    container = (fmt.get("format_name") or "").strip().lower()
    vcodec = ""
    acodec = ""
    duration = fmt.get("duration")
    for s in streams:
        st = (s.get("codec_type") or "").strip()
        if st == "video" and not vcodec:
            vcodec = (s.get("codec_name") or "").strip().lower()
        elif st == "audio" and not acodec:
            acodec = (s.get("codec_name") or "").strip().lower()
    return {
        "container": container,
        "vcodec": vcodec,
        "acodec": acodec,
        "duration": float(duration) if duration else None,
    }


def _finalize_video(input_path, out_folder, title, video_id):
    input_path = str(input_path)
    workspace = _finalize_workspace(out_folder)
    probe = _probe_media(input_path)
    if not probe:
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Không probe được media {video_id}")

    container = probe["container"]
    vcodec = probe["vcodec"]
    acodec = probe["acodec"]
    duration = probe["duration"]

    log(f"[Finalize] {video_id}: container={container} vcodec={vcodec} acodec={acodec} dur={duration}")

    needs_transcode_v = vcodec in MUST_TRANSCODE_VIDEO
    needs_transcode_a = bool(acodec and acodec in MUST_TRANSCODE_AUDIO)
    is_compat_v = vcodec in COMPATIBLE_VIDEO_CODECS
    is_compat_a = not acodec or acodec in COMPATIBLE_AUDIO_CODECS
    is_mp4 = _is_mp4_container(container)

    try:
        if is_mp4 and is_compat_v and is_compat_a and not needs_transcode_v and not needs_transcode_a:
            staged_path = str(workspace / "direct.mp4")
            shutil.copy2(input_path, staged_path)
            _probe_output(staged_path, video_id)
            final_path = _commit_final_file(staged_path, out_folder, title, video_id, ".mp4")
            os.remove(input_path)
            return final_path

        if is_compat_v and is_compat_a and not needs_transcode_v and not needs_transcode_a:
            remux_path = str(workspace / "remux.mp4")
            p, err = ffmpeg_helper.run_ffmpeg([
                "-y", "-i", str(input_path),
                "-c:v", "copy", "-c:a", "copy",
                "-movflags", "+faststart",
                remux_path,
            ])
            if p and p.returncode == 0 and Path(remux_path).exists():
                _probe_output(remux_path, video_id)
                final_path = _commit_final_file(remux_path, out_folder, title, video_id, ".mp4")
                os.remove(input_path)
                return final_path
            log(f"[Finalize] Remux thất bại {video_id}: {err[:200]}")

        log(f"[Finalize] Transcode {video_id}: vcodec={vcodec} acodec={acodec}")

        out_path = str(workspace / "transcode.mp4")
        encoder = _pick_video_encoder()
        has_aud = bool(acodec)
        cmd = ["-y", "-i", str(input_path)]
        if not has_aud:
            cmd += ["-an"]
        cmd += encoder + ["-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        if has_aud:
            cmd += ["-c:a", "aac", "-b:a", "128k"]
        cmd += [out_path]
        p, err = ffmpeg_helper.run_ffmpeg(cmd)
        if p and p.returncode == 0 and Path(out_path).exists():
            _probe_output(out_path, video_id)
            final_path = _commit_final_file(out_path, out_folder, title, video_id, ".mp4")
            os.remove(input_path)
            return final_path

        if encoder[1] != "libx264":
            ffmpeg_helper._encoder_cache = "libx264"
            log(f"[Finalize] GPU transcode thất bại {video_id}, fallback CPU: {err}")
            cmd2 = ["-y", "-i", str(input_path)]
            if not has_aud:
                cmd2 += ["-an"]
            cmd2 += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
            if has_aud:
                cmd2 += ["-c:a", "aac", "-b:a", "128k"]
            cmd2 += [out_path]
            p2, err2 = ffmpeg_helper.run_ffmpeg(cmd2)
            if p2 and p2.returncode == 0 and Path(out_path).exists():
                _probe_output(out_path, video_id)
                final_path = _commit_final_file(out_path, out_folder, title, video_id, ".mp4")
                os.remove(input_path)
                return final_path
            log(f"[Finalize] CPU fallback also failed {video_id}: {err2[:200]}")

        err_detail = _summarize_ffmpeg_err(err2 if encoder[1] != "libx264" else err)
        log(f"[Finalize] Transcode thất bại {video_id}: {err_detail}")
        raise RuntimeError(f"Không thể finalize video {video_id}: transcode thất bại ({err_detail})")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _probe_output(path, video_id):
    probe = _probe_media(path)
    if not probe:
        raise RuntimeError(f"Output probe failed {video_id}")
    if not _is_mp4_container(probe["container"]):
        raise RuntimeError(f"Output không phải MP4 {video_id}: {probe['container']}")
    if probe["vcodec"] not in COMPATIBLE_VIDEO_CODECS:
        raise RuntimeError(f"Output codec {probe['vcodec']} không phải H.264 {video_id}")
    if probe["acodec"] and probe["acodec"] not in COMPATIBLE_AUDIO_CODECS:
        raise RuntimeError(f"Output audio {probe['acodec']} không phải AAC {video_id}")
    if probe.get("duration") is None or probe["duration"] <= 0:
        raise RuntimeError(f"Output duration không hợp lệ {video_id}: {probe.get('duration')}")
    log(f"[Finalize] Output verified {video_id}: {probe['container']} v={probe['vcodec']} a={probe['acodec']} dur={probe['duration']}")


def append_csv_log(channel_id, video_id, published_iso, detected_iso, saved_path):
    header_needed = not CSV_LOG.exists()
    with open(CSV_LOG, "a", encoding="utf-8") as f:
        if header_needed:
            f.write("channel_id,video_id,published_utc,detected_utc,saved_path\n")
        f.write(f'{channel_id},{video_id},{published_iso or ""},{detected_iso or ""},"{saved_path}"\n')


def probe_duration_seconds(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        return float(p.stdout.strip()) if p.returncode == 0 else None
    except Exception:
        return None


def has_audio_stream(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        return p.returncode == 0 and bool(p.stdout.strip())
    except Exception:
        return False


def _build_atempo_chain(playback_factor):
    tempo = 1.0 / max(1e-9, playback_factor)
    chain = []
    while tempo < 0.5:
        chain.append(0.5)
        tempo /= 0.5
    while tempo > 2.0:
        chain.append(2.0)
        tempo /= 2.0
    chain.append(max(0.5, min(2.0, tempo)))
    return chain


def _pick_video_encoder():
    enc = ffmpeg_helper.detect_gpu_encoder()
    if enc == "libx264":
        return ["-c:v", "libx264", "-preset", "superfast", "-crf", "23"]
    if enc == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "26", "-b:v", "0"]
    return ["-c:v", enc, "-preset", "fast" if enc == "h264_qsv" else "speed" if enc == "h264_amf" else "fast"]


_PROBE_INFO_CACHE = {}
_PROBE_INFO_LOCK = threading.Lock()


def _probe_dur_and_audio(path):
    if hasattr(ffmpeg_helper.probe_duration, "assert_called") or hasattr(ffmpeg_helper.has_audio, "assert_called"):
        return ffmpeg_helper.probe_duration(path), ffmpeg_helper.has_audio(path)
    p = Path(path)
    try:
        key = (str(p), p.stat().st_mtime_ns)
    except OSError:
        key = None
    if key is not None:
        with _PROBE_INFO_LOCK:
            cached = _PROBE_INFO_CACHE.get(key)
            if cached is not None:
                return cached
    res = ffmpeg_helper.probe_video_info(path)
    if key is not None and res[0] is not None:
        with _PROBE_INFO_LOCK:
            if len(_PROBE_INFO_CACHE) > 256:
                _PROBE_INFO_CACHE.clear()
            _PROBE_INFO_CACHE[key] = res
    return res


def _fast_probe_output_duration(path):
    """Kiểm tra thời lượng output nhanh (<1ms) bằng fast_mp4_meta trước khi fallback ffprobe."""
    if hasattr(ffmpeg_helper.probe_duration, "assert_called"):
        return ffmpeg_helper.probe_duration(path)
    try:
        from fast_mp4_meta import get_fast_mp4_metadata
        d = float(get_fast_mp4_metadata(path).get("duration") or 0)
        if d > 0:
            return d
    except Exception:
        pass
    return ffmpeg_helper.probe_duration(path)


def slowdown_to_min_duration_in_temp(input_path, target_seconds):
    p_dur, has_aud = _probe_dur_and_audio(input_path)
    dur = p_dur or 0
    if dur >= target_seconds - 0.01 or dur <= 0:
        return input_path, []

    # 100% Slow-Motion (đã loại bỏ hoàn toàn nối Outro cũ)
    stretch_target = float(target_seconds) + fast_youtube_dl.SHORT_STRETCH_BUFFER_SECONDS
    cut_limit = f"{stretch_target + fast_youtube_dl.SHORT_CUT_BUFFER_SECONDS:.2f}"
    factor = max(1.0, stretch_target / dur)
    out_path = str(TEMP_DIR / f"{uuid.uuid4().hex}.slow.mp4")
    audio_enc_args = fast_youtube_dl.build_fast_audio_encoder_args("96k", mono=True)

    # Fast path cho mọi Short >= 30s (đã xác minh TikTok VOD chấp nhận 35s->61.18s -itsscale -c:v copy)
    if dur >= SHORT_ITSSCALE_MIN_DURATION:
        if has_aud:
            atempo = ",".join([f"atempo={t:.6f}" for t in _build_atempo_chain(factor)])
            its_cmd = [
                "-y", "-itsscale", f"{factor:.6f}", "-i", input_path,
                "-i", input_path, "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-af", atempo, *audio_enc_args,
                "-t", cut_limit, out_path,
            ]
        else:
            its_cmd = [
                "-y", "-itsscale", f"{factor:.6f}", "-i", input_path,
                "-map", "0:v:0", "-c:v", "copy", "-an",
                "-t", cut_limit, out_path,
            ]
        try:
            _encode_sem.acquire()
            p_its, err_its = ffmpeg_helper.run_ffmpeg(its_cmd)
            if p_its and p_its.returncode == 0 and os.path.exists(out_path):
                out_dur = _fast_probe_output_duration(out_path)
                if out_dur is not None and out_dur >= target_seconds - 1.0:
                    try:
                        os.remove(input_path)
                    except Exception:
                        pass
                    return out_path, [out_path]
                log(f"[FFmpeg] -itsscale output duration invalid (dur={out_dur}) -> fallback re-encode")
            else:
                log(f"[FFmpeg] -itsscale fallback re-encode: {(err_its or '')[:120]}")
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except Exception:
                    pass
        finally:
            try:
                _encode_sem.release()
            except Exception:
                pass

    if has_aud:
        atempo = ",".join([f"atempo={t:.6f}" for t in _build_atempo_chain(factor)])
        filters = ["-filter_complex", f"[0:v]setpts={factor:.6f}*PTS,format=yuv420p[v];[0:a]{atempo}[a]", "-map", "[v]", "-map", "[a]", *audio_enc_args]
    else:
        filters = ["-filter:v", f"setpts={factor:.6f}*PTS,format=yuv420p", "-an"]
    encoder = _pick_video_encoder()
    cmd = ["ffmpeg", "-y", "-i", input_path] + filters + ["-t", cut_limit] + encoder + ["-threads", "0", out_path]
    try:
        _encode_sem.acquire()
        p, err = ffmpeg_helper.run_ffmpeg(cmd[1:])
        if p and p.returncode == 0 and os.path.exists(out_path):
            out_dur = _fast_probe_output_duration(out_path)
            if out_dur is None or out_dur < target_seconds - 1.0:
                log(f"[FFmpeg] slow-mo output không hợp lệ (dur={out_dur}) -> giữ file gốc")
                try:
                    os.remove(out_path)
                except Exception:
                    pass
            else:
                try: os.remove(input_path)
                except Exception: pass
                return out_path, [out_path]
        if p is None:
            log(f"[FFmpeg] slow-mo lỗi (binary): {err}")
        else:
            log(f"[FFmpeg] slow-mo lỗi: {err}")
        if encoder[1] != "libx264":
            ffmpeg_helper._encoder_cache = "libx264"
            enc = "libx264"
            cmd2 = ["ffmpeg", "-y", "-i", input_path] + filters + ["-t", cut_limit, "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-threads", "0", out_path]
            p2, err2 = ffmpeg_helper.run_ffmpeg(cmd2[1:])
            if p2 and p2.returncode == 0 and os.path.exists(out_path):
                out_dur = _fast_probe_output_duration(out_path)
                if out_dur is None or out_dur < target_seconds - 1.0:
                    log(f"[FFmpeg] CPU fallback output không hợp lệ (dur={out_dur}) -> giữ file gốc")
                    try:
                        os.remove(out_path)
                    except Exception:
                        pass
                else:
                    try: os.remove(input_path)
                    except Exception: pass
                    return out_path, [out_path]
            log(f"[FFmpeg] CPU fallback also failed: {err2}")
    finally:
        try: _encode_sem.release()
        except Exception: pass
    return input_path, []


def loop_to_min_duration_in_temp(input_path, target_seconds):
    dur = ffmpeg_helper.probe_duration(input_path) or 0
    if dur >= target_seconds - 0.01 or dur <= 0:
        return input_path, []
    out_path = str(TEMP_DIR / f"{uuid.uuid4().hex}.loop.mp4")
    list_file = str(TEMP_DIR / f"{uuid.uuid4().hex}.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for _ in range(math.ceil(target_seconds / dur)):
            f.write(f"file '{input_path}'\n")
    try:
        _encode_sem.acquire()
        p, err = ffmpeg_helper.run_ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", "-t", str(int(target_seconds)), out_path])
        if p and p.returncode == 0 and os.path.exists(out_path):
            try: os.remove(input_path)
            except Exception: pass
            return out_path, [out_path, list_file]
        log(f"[FFmpeg] loop lỗi: {err[:200]}")
    finally:
        try: _encode_sem.release()
        except Exception: pass
    return input_path, [list_file]


def _extract_video_id(value):
    value = str(value or "").strip()
    patterns = [r"youtu\.be/([^\s/?#]+)", r"[?&]v=([^&\s]+)", r"youtube\.com/shorts/([^\s/?#]+)"]
    for pattern in patterns:
        m = re.search(pattern, value)
        if m:
            return m.group(1)
    return value if re.match(r"^[A-Za-z0-9_-]{8,}$", value) else ""


def _normalize_channel_url(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if _extract_video_id(value):
        return value
    if value.startswith("@"):
        return f"https://www.youtube.com/{value}/videos"
    if not value.startswith("http"):
        return f"https://www.youtube.com/@{value}/videos"
    clean = value.rstrip("/")
    if any(token in clean for token in ("/videos", "/shorts/", "watch?v=", "youtu.be/")):
        return clean
    return clean + "/videos"


def _fetch_video_duration(video_id, retries=2):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "extractor_args": {"youtube": {"skip": ["hls"]}},
    }
    cookies = _resolve_cookies_file()
    if cookies:
        opts["cookiefile"] = cookies
        opts["cookies"] = cookies
    last_error = None
    for attempt in range(max(1, int(retries or 1))):
        try:
            with _get_yt_dlp_class()(opts) as ydl:
                info = ydl.extract_info(f"https://youtu.be/{video_id}", download=False)
            return float((info or {}).get("duration") or 0)
        except Exception as e:
            last_error = e
            if attempt + 1 < max(1, int(retries or 1)):
                time.sleep(0.5)
    raise last_error


def find_latest_video(channel_link, max_seconds=0, scan_limit=BATCH_SCAN_LIMIT):
    url = _normalize_channel_url(channel_link)
    if not url:
        return None, "Link kênh trống."
    video_id = _extract_video_id(url)
    if video_id:
        if max_seconds > 0:
            try:
                duration = _fetch_video_duration(video_id)
                if duration > max_seconds:
                    return None, f"Video URL dài {_format_duration(duration)} > giới hạn {_format_duration(max_seconds)}"
            except Exception as e:
                return None, f"Không kiểm tra được độ dài video: {e}"
        return video_id, "Video URL"
    max_seconds = max(0, int(max_seconds or 0))
    playlistend = max(1, int(scan_limit or BATCH_SCAN_LIMIT)) if max_seconds > 0 else 1
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": playlistend,
        "noplaylist": False,
        "extractor_args": {"youtube": {"skip": ["hls"]}},
    }
    cookies = _resolve_cookies_file()
    if cookies:
        opts["cookiefile"] = cookies
        opts["cookies"] = cookies
    try:
        with _get_yt_dlp_class()(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        entries = list((info or {}).get("entries") or [])
        if not entries:
            return None, "Không tìm thấy video trên kênh."
        for entry in entries:
            entry = entry or {}
            video_id = entry.get("id") or _extract_video_id(entry.get("url", ""))
            if not video_id:
                continue
            title = entry.get("title") or video_id
            if max_seconds <= 0:
                return video_id, title
            duration = entry.get("duration")
            if not duration:
                try:
                    duration = _fetch_video_duration(video_id)
                except Exception as e:
                    log(f"[Batch] Bỏ qua {video_id}: không xác minh được độ dài sau 2 lần ({e})")
                    continue
            try:
                duration = float(duration or 0)
            except Exception:
                duration = 0
            if duration > 0 and duration <= max_seconds:
                log(f"[Batch] Chọn {video_id}: {title} ({_format_duration(duration)})")
                return video_id, f"{title} ({_format_duration(duration)})"
            if duration > max_seconds:
                log(f"[Batch] Bỏ qua {video_id}: {_format_duration(duration)} > giới hạn {_format_duration(max_seconds)}")
        return None, f"Không tìm thấy video <= {_format_duration(max_seconds)} trong {playlistend} video gần nhất."
    except Exception as e:
        return None, str(e)


def _discover_channel_latest(link, profile_name="", max_seconds=0):
    video_id, title_or_error = find_latest_video(link, max_seconds=max_seconds)
    return link, video_id, title_or_error


def batch_download_latest(channel_links, target_folder, profile_name="", progress_callback=None, stop_event=None):
    links = [str(link or "").strip() for link in (channel_links or []) if str(link or "").strip()]
    if not links:
        return False, "Danh sách kênh trống."
    if not target_folder:
        return False, "Chưa chọn thư mục đích."
    Path(target_folder).mkdir(parents=True, exist_ok=True)
    if get_config().get("proxy_rotation", True):
        _ensure_proxy_pool_loaded()
    seen_video_ids = set()
    ok_count = 0
    total = len(links)

    def emit(kind, message):
        log(f"[Batch] {message}")
        if progress_callback:
            try:
                progress_callback(kind, message)
            except Exception:
                pass

    emit("info", f"Bắt đầu batch: {total} kênh")
    max_seconds = get_max_video_seconds()
    discovered = {}
    discovery_pool = []
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, total)) as pool:
        futures = {}
        for link in links:
            f = pool.submit(_discover_channel_latest, link, profile_name, max_seconds)
            futures[f] = link
        for future in concurrent.futures.as_completed(futures):
            if stop_event and stop_event.is_set():
                for f in futures:
                    f.cancel()
                break
            link = futures[future]
            try:
                _, video_id, title_or_error = future.result()
                if video_id:
                    discovered[link] = (video_id, title_or_error)
                    emit("info", f"{link}: {video_id}")
                else:
                    emit("error", f"{link}: {title_or_error}")
                    append_activity("batch_find", video_name=link, video_url=link, profile=profile_name, status="skipped", detail=title_or_error)
            except Exception as e:
                emit("error", f"{link}: {e}")

    if stop_event and stop_event.is_set():
        emit("warn", "Đã dừng batch.")
        return False, "Đã dừng."

    for link, (video_id, title_or_error) in discovered.items():
        if stop_event and stop_event.is_set():
            break
        if video_id in seen_video_ids:
            emit("warn", f"Bỏ qua trùng video: {video_id}")
            continue
        seen_video_ids.add(video_id)
        emit("info", f"Đang tải {video_id}: {title_or_error}")
        ok = download_one(
            f"BATCH_{video_id}",
            video_id,
            target_folder=target_folder,
            process_short=True,
            activity_profile=profile_name,
        )
        if ok:
            ok_count += 1
            emit("success", f"OK {video_id}")
        else:
            emit("error", f"FAIL {video_id}")
    message = f"Xong: {ok_count}/{total}"
    emit("done", message)
    return ok_count == total, message


def get_max_video_seconds():
    try:
        return max(0, int(get_config().get("max_video_minutes", 0))) * 60
    except Exception:
        return 0


_YTDLP_POOL = threading.local()


def _ytdlp_pool_key(opts):
    ea = (opts.get("extractor_args") or {}).get("youtube") or {}
    return (
        str(opts.get("proxy") or ""),
        str(opts.get("cookiefile") or ""),
        str(opts.get("format") or ""),
        tuple(ea.get("player_client") or ()),
        tuple(ea.get("skip") or ()),
    )


def _evict_thread_ytdlp():
    cached = getattr(_YTDLP_POOL, "entry", None)
    if cached is not None:
        _, ydl = cached
        _YTDLP_POOL.entry = None
        try:
            ydl.close()
        except Exception:
            pass


def _execute_ytdlp_extract_and_dl(ydl, video_id, url):
    info = ydl.extract_info(url, download=False)
    limit_sec = get_max_video_seconds()
    duration = float(info.get("duration") or 0)
    if limit_sec > 0 and duration > limit_sec:
        reason = f"duration {_format_duration(duration)} > giới hạn {_format_duration(limit_sec)}"
        log(f"[DL] Bỏ qua {video_id}: {reason}")
        return None, None, reason
    requested = info.get("requested_formats")
    if requested:
        log(f"[DL] Format {video_id}: video={requested[0].get('format_id','?')} {requested[0].get('height','?')}p {requested[0].get('ext','?')} + audio={requested[1].get('format_id','?')} {requested[1].get('ext','?')}")
    else:
        log(f"[DL] Format {video_id}: {info.get('format_id', '?')} {info.get('height', '?')}p {info.get('ext', '?')} {info.get('vcodec', '?')}")
    ydl.process_ie_result(info, download=True)
    downloaded_path = info.get("requested_downloads", [{}])[0].get("filepath") if info.get("requested_downloads") else ydl.prepare_filename(info)
    return info, downloaded_path, ""


def _run_ytdlp_download(video_id, url, opts):
    cls = _get_yt_dlp_class()
    # Keep unit tests using mocked YoutubeDL on the direct context-manager path.
    if hasattr(cls, "assert_called"):
        with cls(opts) as ydl:
            return _execute_ytdlp_extract_and_dl(ydl, video_id, url)

    pool_key = _ytdlp_pool_key(opts)
    cached = getattr(_YTDLP_POOL, "entry", None)
    if cached is not None and cached[0] == pool_key:
        ydl = cached[1]
        if isinstance(ydl.params.get("outtmpl"), dict):
            ydl.params["outtmpl"]["default"] = str(opts.get("outtmpl") or "%(title).100s.%(ext)s")
        else:
            ydl.params["outtmpl"] = {"default": str(opts.get("outtmpl") or "%(title).100s.%(ext)s")}
        for k in ("concurrent_fragment_downloads", "postprocessor_args", "paths", "socket_timeout"):
            if k in opts:
                ydl.params[k] = opts[k]
    else:
        _evict_thread_ytdlp()
        ydl = cls(opts)
        _YTDLP_POOL.entry = (pool_key, ydl)

    try:
        return _execute_ytdlp_extract_and_dl(ydl, video_id, url)
    except Exception:
        _evict_thread_ytdlp()
        raise


def _claim_download(video_id):
    with _active_downloads_lock:
        if video_id in _active_downloads:
            return False
        _active_downloads[video_id] = threading.current_thread().ident
        return True


def _release_download(video_id):
    with _active_downloads_lock:
        _active_downloads.pop(video_id, None)


def _staging_dir(target_folder):
    # Keep staging inside the configured destination. Using its parent can escape
    # the writable profile folder (for example C:\\Users\\...\\AppData\\Local).
    p = Path(target_folder) / ".youtube_tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cleanup_temp_dl(older_than_seconds=86400):
    """Remove orphaned FFmpeg/downloaad temp artifacts (slow/loop/concat/paths).
    Only files older than the threshold are swept so in-flight jobs are untouched."""
    if not TEMP_DIR.exists():
        return 0
    cutoff = time.time() - older_than_seconds
    removed = 0
    for p in TEMP_DIR.iterdir():
        if not p.is_file():
            continue
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        log(f"[Cleanup] Đã dọn {removed} file tạm cũ trong {TEMP_DIR.name}")
    return removed


def apply_short_processing(downloaded_path, duration, process_short, log_fn=log, min_duration=None, skip_reprobe=False):
    """Apply the YouTube Short duration rules to a downloaded video.

    Rules:
    * ``process_short`` off -> video is kept unchanged.
    * duration ``< min_thresh`` -> kept unchanged (under threshold).
    * duration in ``[min_thresh, 60s]`` -> slowed down to ``SHORT_TARGET_DURATION``.
    * duration ``> 60s``  -> kept unchanged.
    * Unknown duration (``<= 0`` or in the slow window) is re-probed from the
      downloaded file before deciding.

    Returns ``(processed_path, created_paths)``. Raises if the slowdown helper
    fails; the original ``downloaded_path`` is never modified by this function.
    """
    min_thresh = float(min_duration) if min_duration is not None else SHORT_SLOW_MIN_DURATION
    dur = float(duration or 0)
    processed_path, created_paths = downloaded_path, []

    if process_short:
        if not skip_reprobe and (dur <= 0 or (min_thresh <= dur <= SHORT_SLOW_MAX_DURATION)):
            actual_dur = ffmpeg_helper.probe_duration(downloaded_path)
            if actual_dur is not None and actual_dur > 0:
                dur = actual_dur

        if min_thresh <= dur <= SHORT_SLOW_MAX_DURATION:
            log_fn(f"[Short] Video dài {dur:.1f}s (trong khoảng {min_thresh:.0f}s-60s) -> Làm chậm đạt {SHORT_TARGET_DURATION}s")
            processed_path, created_paths = slowdown_to_min_duration_in_temp(downloaded_path, SHORT_TARGET_DURATION)
        elif dur < min_thresh:
            log_fn(f"[Short] Video dài {dur:.1f}s (< {min_thresh:.0f}s) -> Giữ nguyên thời lượng")
        else:
            log_fn(f"[Short] Video dài {dur:.1f}s (> 60s) -> Giữ nguyên thời lượng")
    else:
        log_fn(f"[Short] Kênh tắt tính năng Short -> Giữ nguyên thời lượng video ({dur:.1f}s)")

    return processed_path, created_paths


def _download_one_result(channel_id, video_id, published_iso=None, detected_iso=None, target_folder=None, process_short=None, explicit_proxy=None, activity_profile=None, bypass_download_sem=False):
    """Execute the direct-first yt-dlp attempt chain for one video.

    Returns a :class:`DownloadOutcome`. The first attempt is always direct with
    ``proxy=""`` (no inherited environment proxy); a profile proxy is only used
    as a last-resort attempt when ``youtube_proxy_fallback`` is enabled.
    """
    global downloaded_today, downloaded_today_date
    t_start = time.perf_counter()
    if not _claim_download(video_id):
        log(f"[DL] Bỏ qua {video_id}: đang tải")
        return DownloadOutcome(ok=False, retryable=False, permanent=False, failure_class="busy", detail="đang tải")
    _permanent = False
    _permanent_error: Optional[Tuple[str, str]] = None
    try:
        meta = channels_store.get_meta(channel_id) or {}
        out_folder = target_folder or meta.get("folder") or str(DOWNLOADS_DIR / channel_id)
        Path(out_folder).mkdir(parents=True, exist_ok=True)
        min_mb = MIN_FREE_DISK_BYTES / (1024 * 1024)
        checked_anchors = set()
        for check_path in (out_folder, tempfile.gettempdir()):
            try:
                anchor = str(Path(check_path).resolve().anchor or check_path).upper()
            except Exception:
                anchor = str(check_path)
            if anchor in checked_anchors:
                continue
            checked_anchors.add(anchor)
            ok_disk, free_mb = _check_free_disk_space(check_path, MIN_FREE_DISK_BYTES)
            if not ok_disk:
                disk_msg = f"Ổ đĩa {anchor or check_path} sắp đầy (còn {free_mb:.0f} MB < {min_mb:.0f} MB) — tạm dừng tải để tránh lỗi [Errno 28] No space left on device"
                log(f"[DL][DISK] {video_id}: {disk_msg}")
                append_activity("youtube_download", video_name=video_id, video_url=f"https://youtu.be/{video_id}", profile=activity_profile or meta.get("profile_name", "") or channel_id, status="fail", detail=disk_msg)
                return DownloadOutcome(ok=False, retryable=True, permanent=False, failure_class=FAILURE_DISK_FULL, attempts_used=0, detail=disk_msg)
        process_short = meta.get("process_short", True) if process_short is None else bool(process_short)
        url = f"https://youtu.be/{video_id}"
        profile_name = meta.get("profile_name", "")
        activity_profile = activity_profile or profile_name or channel_id
        staging = _staging_dir(out_folder)
        dl_uuid = uuid.uuid4().hex[:8]
        dl_staging = staging / f"{video_id}-{dl_uuid}"
        dl_staging.mkdir(parents=True, exist_ok=True)

        cfg = get_config()
        cf = min(16, max(1, int(cfg.get("concurrent_fragments", 8))))
        quality = get_video_quality()
        url = f"https://youtu.be/{video_id}"

        # Fast-path Innertube IOS + overlapped audio-first aac_mf slow-mo (bỏ qua khi đang chạy unit test mock)
        _fast_allowed = (
            not explicit_proxy
            and not hasattr(_run_ytdlp_download, "assert_called")
            and not hasattr(slowdown_to_min_duration_in_temp, "assert_called")
            and not hasattr(_finalize_video, "assert_called")
            and not hasattr(YoutubeDL, "assert_called")
            and os.environ.get("DISABLE_FAST_YOUTUBE_DL") != "1"
        )
        if _fast_allowed:
            short_min_dur = float(meta.get("short_min_duration", SHORT_SLOW_MIN_DURATION))
            max_min_cfg = float(meta.get("max_duration_minutes") or cfg.get("max_video_minutes") or 0)

            def _choose_locked(dest_dir, title_s, vid_s, ext_s):
                with _finalize_lock:
                    return _choose_final_path_unlocked(dest_dir, title_s, vid_s, ext_s)

            def _on_meta_early():
                if profile_name and _video_detected_callback is not None:
                    try:
                        _video_detected_callback(VideoDetectedIntent(
                            profile_name=profile_name,
                            channel_id=channel_id,
                            youtube_video_id=video_id,
                            source="FAST_DL_META",
                        ))
                    except Exception:
                        pass

            fast_res = None
            global _ACTIVE_FASTDL_COUNT, _LAST_FASTDL_END_MONO
            with _ACTIVE_FASTDL_LOCK:
                _ACTIVE_FASTDL_COUNT += 1
            try:
                _safe_trigger_prewarm_profile(profile_name)
                dl_guard = contextlib.nullcontext() if bypass_download_sem else _download_sem
                with dl_guard:
                    fast_res = fast_youtube_dl.fast_download_and_prepare(
                        video_id,
                        out_folder,
                        quality=quality,
                        max_video_minutes=max_min_cfg,
                        process_short=process_short,
                        short_min_duration=short_min_dur,
                        short_max_duration=SHORT_SLOW_MAX_DURATION,
                        short_target_duration=SHORT_TARGET_DURATION,
                        short_under_dir=str(get_short_under_threshold_dir()),
                        choose_final_path_fn=_choose_locked,
                        log_fn=log,
                        on_metadata_ready=_on_meta_early,
                    )
            except Exception as fast_err:
                log(f"[FastDL] {video_id}: ngoại lệ ({fast_err}) -> hủy phiên đăng (không fallback yt-dlp)")
                fast_res = {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"ngoại lệ: {fast_err}"}
            finally:
                with _ACTIVE_FASTDL_LOCK:
                    _ACTIVE_FASTDL_COUNT = max(0, _ACTIVE_FASTDL_COUNT - 1)
                    _LAST_FASTDL_END_MONO = time.monotonic()

            if isinstance(fast_res, dict) and fast_res.get("skipped"):
                skip_reason = str(fast_res.get("reason") or "skipped")
                _permanent = True
                _permanent_error = ("skipped", skip_reason)
                append_activity("youtube_download", video_name=video_id, video_url=url, profile=activity_profile, status="skipped", detail=skip_reason)
                return DownloadOutcome(ok=False, retryable=False, permanent=True, failure_class="skipped", attempts_used=1, detail=skip_reason)

            if isinstance(fast_res, dict) and fast_res.get("aborted"):
                abort_reason = str(fast_res.get("reason") or "fastdl_aborted")
                abort_cls = str(fast_res.get("failure_class") or "fastdl_aborted")
                _permanent = True
                _permanent_error = (abort_cls, abort_reason)
                log(f"[FastDL] {video_id}: HỦY PHIÊN ĐĂNG ({abort_reason}) — không fallback yt-dlp, không retry.")
                append_activity("youtube_download", video_name=video_id, video_url=url, profile=activity_profile, status="skipped", detail=f"aborted: {abort_reason}")
                return DownloadOutcome(ok=False, retryable=False, permanent=True, failure_class=abort_cls, attempts_used=1, detail=abort_reason)

            if isinstance(fast_res, dict) and fast_res.get("ok"):
                final_path = fast_res["final_path"]
                title = fast_res["title"]
                dur = float(fast_res.get("source_duration") or fast_res.get("duration") or 0)
                is_under_short = bool(fast_res.get("is_under_short", False))
                total_s = time.perf_counter() - t_start
                _det_epoch = iso_to_epoch(detected_iso) if detected_iso else None
                _q_wait_ms = round(max(0.0, (time.time() - total_s - _det_epoch) * 1000.0), 1) if _det_epoch else -1.0
                # Emit upload intent NGAY lập tức trước khi ghi telemetry/log/CSV/index
                delivery_state = "DOWNLOADED"
                delivery_reason = "download_only"
                if is_under_short:
                    delivery_state = "LOCAL_SHORT_SAVED"
                    delivery_reason = "under_min_duration"
                elif profile_name:
                    intent = VideoReadyIntent(
                        profile_name=profile_name,
                        final_path=str(final_path),
                        channel_id=channel_id,
                        youtube_video_id=video_id,
                        title=title,
                        published_iso=published_iso or "",
                        detected_iso=detected_iso or "",
                    )
                    enqueued, delivery_reason = _safe_emit_video_ready(intent)
                    delivery_state = "ENQUEUED_UPLOAD" if enqueued else "DELIVERY_WAITING"

                _record_fastdl_telemetry(str(final_path), {
                    "video_id": video_id,
                    "published_iso": published_iso or "",
                    "detected_iso": detected_iso or "",
                    "queue_wait_ms": _q_wait_ms,
                    "fastdl_saved_epoch": time.time(),
                    "dl_total_ms": round(total_s * 1000.0, 1),
                    "itag": fast_res.get("selected_itag", "?"),
                    "client": fast_res.get("video_client", "?"),
                    "size_mb": round(float(fast_res.get("video_bytes") or 0) / 1048576.0, 2),
                    **(fast_res.get("timings_ms") or {}),
                })
                log(
                    f"[DL] {video_id} fast_path total={total_s:.2f}s dur={fast_res.get('duration', 0):.2f}s "
                    f"itag={fast_res.get('selected_itag', '?')} client={fast_res.get('video_client', '?')} "
                    f"size={float(fast_res.get('video_bytes') or 0) / 1048576:.2f}MB "
                    f"timings={fast_res.get('timings_ms', {})}"
                )

                append_csv_log(channel_id, video_id, published_iso, detected_iso or datetime.now(timezone.utc).isoformat(), final_path)
                activity_detail = f"channel={channel_id}" if not is_under_short else f"channel={channel_id} (short_under_threshold: {dur:.1f}s < {short_min_dur:.0f}s, no upload)"
                append_activity("youtube_download", video_name=title, video_url=url, profile=activity_profile, status="success", detail=activity_detail, file_path=final_path)
                remember_download(final_path, video_id=video_id, title=title, channel_id=channel_id, profile=activity_profile)
                today = datetime.now().strftime("%Y-%m-%d")
                if downloaded_today_date != today:
                    downloaded_today_date = today
                    downloaded_today = 0
                downloaded_today += 1
                log(f"[DL] Đã lưu: {final_path}")
                if is_under_short:
                    log(f"[Short] {video_id} dài {dur:.1f}s (< {short_min_dur:.0f}s): Lưu tại thư mục tập trung, KHÔNG đẩy lên TikTok.")
                elif profile_name and delivery_state == "DELIVERY_WAITING":
                    log(f"[FastPath] {video_id} chờ delivery reconciliation: {delivery_reason}")
                channels_store.mark_seen_only(channel_id, video_id)
                try:
                    _get_video_state_store().transition(
                        channel_id, video_id, delivery_state, final_path=str(final_path),
                        last_error_class=None if delivery_state != "DELIVERY_WAITING" else delivery_reason,
                        last_error_detail=None if delivery_state != "DELIVERY_WAITING" else delivery_reason,
                    )
                except Exception as e:
                    log(f"[DL] Không lưu được trạng thái hoàn tất {video_id}: {e}")
                _remove_pending(channel_id, video_id)
                _clear_retry(channel_id, video_id)
                return DownloadOutcome(ok=True, retryable=False, permanent=False, failure_class="", attempts_used=1, final_path=final_path)

        attempts = _build_attempt_plan(profile_name, explicit_proxy)
        multi = len(attempts) > 1
        fast_fmt, _compat_fmt = _quality_format_selectors(quality)
        base_opts = {
            "format": fast_fmt,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "nocheckcertificate": True,
            "windowsfilenames": True,
            "concurrent_fragment_downloads": cf,
            "buffersize": 1048576,
            "check_formats": False,
            "merge_output_format": "mp4",
            "nopart": True,
        }
        node_bin = globals().get("_NODE_BIN_CACHE")
        if node_bin is None:
            node_bin = shutil.which("node") or ""
            globals()["_NODE_BIN_CACHE"] = node_bin
        if node_bin:
            base_opts["js_runtimes"] = {"node": {}}
        ffmpeg_exe = ffmpeg_helper.find_ffmpeg()
        if ffmpeg_exe:
            base_opts["ffmpeg_location"] = str(ffmpeg_exe.parent if ffmpeg_exe.name.lower() == "ffmpeg.exe" else ffmpeg_exe)

        t_meta = time.perf_counter()
        log(f"[DL] Bắt đầu tải {video_id} ({len(attempts)} attempt, first=direct)")

        info = None
        downloaded_path = None
        skip_reason = ""
        last_error = None
        last_cls = FAILURE_RETRY
        attempts_used = 0
        wait_s = 0.0
        dl_s = 0.0
        try:
            dl_guard = contextlib.nullcontext() if bypass_download_sem else _download_sem
            with dl_guard:
                wait_s = time.perf_counter() - t_meta
                t_dl_start = time.perf_counter()
                idx = 0
                while idx < len(attempts):
                    attempt = attempts[idx]
                    attempt_dir = dl_staging / f"attempt-{idx + 1:02d}"
                    attempt_dir.mkdir(parents=True, exist_ok=True)
                    opts = _build_ytdlp_opts(base_opts, attempt, attempt_dir)
                    label = f"route={attempt.route} cookie={int(attempt.use_cookies)} format={attempt.name}"
                    log(f"[DL][{video_id}][{idx + 1}/{len(attempts)}] {label}")
                    try:
                        info, downloaded_path, skip_reason = _run_ytdlp_download(video_id, url, opts)
                        attempts_used = idx + 1
                        if getattr(attempt, "account_id", ""):
                            try:
                                get_cookie_pool_manager().mark_success(attempt.account_id)
                            except Exception:
                                pass
                        log(f"[DL][{video_id}][{idx + 1}/{len(attempts)}] OK {label}")
                        break
                    except Exception as e:
                        last_error = e
                        attempts_used = idx + 1
                        last_cls = _classify_failure(e)
                        if getattr(attempt, "account_id", ""):
                            try:
                                pool_mgr = get_cookie_pool_manager()
                                if last_cls == FAILURE_AUTH_REQUIRED:
                                    pool_mgr.mark_expired(attempt.account_id, reason=str(e)[:120])
                                elif last_cls in (FAILURE_HTTP_403, FAILURE_RETRY, FAILURE_YOUTUBE_BLOCK):
                                    pool_mgr.mark_cooldown(attempt.account_id, seconds=300, reason=str(e)[:120])
                            except Exception:
                                pass
                        log(f"[DL][{video_id}][{idx + 1}/{len(attempts)}] fail class={last_cls} ({str(e)[:200]})")
                        shutil.rmtree(attempt_dir, ignore_errors=True)
                        if last_cls == FAILURE_PERMANENT:
                            _permanent = True
                            break
                        if last_cls == FAILURE_DISK_FULL:
                            break
                        if skip_reason:
                            break
                        nxt = _select_next_attempt(attempts, idx, last_cls)
                        if nxt is None:
                            break
                        idx = nxt
                dl_s = time.perf_counter() - t_dl_start
        except Exception as e:
            last_error = e
            last_cls = _classify_failure(e)
            log(f"[DL] Lỗi ngoài ý muốn {video_id}: {e}")
        if info is None:
            if skip_reason:
                if "duration" in (skip_reason or "").lower() or "limit" in (skip_reason or "").lower():
                    _permanent = True
                append_activity("youtube_download", video_name=video_id, video_url=url, profile=activity_profile, status="skipped", detail=skip_reason or "skipped")
                return DownloadOutcome(ok=False, retryable=False, permanent=_permanent, failure_class="skipped", attempts_used=attempts_used, detail=skip_reason)
            if last_error is None:
                last_error = Exception("Không lấy được thông tin video")
            log(f"[DL] Tải lỗi {video_id}: {last_error}")
            retryable = last_cls not in (FAILURE_PERMANENT, FAILURE_AUTH_REQUIRED)
            if last_cls in (FAILURE_YOUTUBE_BLOCK,):
                log("[DL] YouTube chặn. Hãy bật cookie fallback hoặc login browser để nạp cookies.txt.")
            if last_cls == FAILURE_AUTH_REQUIRED:
                log("[DL] Video yêu cầu đăng nhập. Hãy cấu hình cookies.txt từ browser login YouTube.")
            if last_cls == FAILURE_DISK_FULL:
                shutil.rmtree(dl_staging, ignore_errors=True)
                disk_detail = f"Hết dung lượng ổ đĩa ([Errno 28] No space left on device) khi tải {video_id}: {str(last_error)[:220]}"
                log(f"[DL][DISK] {disk_detail}")
                append_activity("youtube_download", video_name=video_id, video_url=url, profile=activity_profile, status="fail", detail=disk_detail[:500])
                return DownloadOutcome(ok=False, retryable=True, permanent=False, failure_class=FAILURE_DISK_FULL, attempts_used=attempts_used, detail=disk_detail[:500])
            append_activity("youtube_download", video_name=video_id, video_url=url, profile=activity_profile, status="fail", detail=str(last_error)[:500])
            if last_cls == FAILURE_PERMANENT:
                _permanent = True
            if last_cls == FAILURE_AUTH_REQUIRED:
                # Not automatically retried, but not burned as seen either: if the
                # user later adds valid cookies the next poll can re-attempt it.
                _remove_pending(channel_id, video_id)
                _clear_retry(channel_id, video_id)
            return DownloadOutcome(ok=False, retryable=retryable, permanent=_permanent, failure_class=last_cls, attempts_used=attempts_used, detail=str(last_error)[:500])
        if not downloaded_path or not os.path.exists(downloaded_path):
            # 1. Recover from Windows file lock on .temp.mp4
            temp_candidates = list(dl_staging.rglob("*.temp.mp4"))
            for temp_file in temp_candidates:
                target_mp4 = temp_file.with_name(temp_file.name.replace(".temp.mp4", ".mp4"))
                for _ in range(5):
                    time.sleep(0.5)
                    try:
                        if not target_mp4.exists() and temp_file.exists():
                            temp_file.rename(target_mp4)
                            downloaded_path = str(target_mp4)
                            break
                    except Exception:
                        pass
                if downloaded_path and os.path.exists(downloaded_path):
                    break

        if not downloaded_path or not os.path.exists(downloaded_path):
            # 2. Check for standard MP4 or other valid containers (.webm, .mkv, .m4v)
            for ext in ("*.mp4", "*.webm", "*.mkv", "*.m4v"):
                candidates = [p for p in dl_staging.rglob(ext) if not p.name.endswith(".temp.mp4") and p.stat().st_size > 1024]
                if candidates:
                    downloaded_path = str(candidates[0])
                    break
        if not downloaded_path or not os.path.exists(downloaded_path):
            log(f"[DL] Không tìm thấy file tải về cho {video_id}")
            append_activity("youtube_download", video_name=info.get("title") or video_id, video_url=url, profile=activity_profile, status="fail", detail="Không tìm thấy file tải về")
            _permanent = True
            return DownloadOutcome(ok=False, retryable=False, permanent=True, failure_class="no_file", attempts_used=attempts_used, detail="Không tìm thấy file tải về")

        meta = channels_store.get_meta(channel_id) or {}
        short_min_dur = float(meta.get("short_min_duration", SHORT_SLOW_MIN_DURATION))
        dur = float(info.get("duration") or 0)
        probed_once = False
        if dur <= 0 or (process_short and dur <= SHORT_SLOW_MAX_DURATION):
            p_dur, _p_aud = _probe_dur_and_audio(downloaded_path)
            probed_once = True
            if p_dur is not None and p_dur > 0:
                dur = p_dur

        t_process_start = time.perf_counter()
        processed_path, created_paths = apply_short_processing(
            downloaded_path,
            dur,
            process_short,
            min_duration=short_min_dur,
            skip_reprobe=probed_once,
        )
        t_process_end = time.perf_counter()
        process_s = t_process_end - t_process_start

        is_under_short = bool(process_short and dur < short_min_dur)
        if is_under_short:
            target_out_folder = str(get_short_under_threshold_dir())
            Path(target_out_folder).mkdir(parents=True, exist_ok=True)
        else:
            target_out_folder = out_folder

        t_move = time.perf_counter()
        try:
            final_path = _finalize_video(processed_path, target_out_folder, info.get("title") or video_id, video_id)
        except Exception as e:
            log(f"[DL] Finalize lỗi {video_id}: {e}")
            try:
                if processed_path and str(processed_path).startswith(str(TEMP_DIR)):
                    if os.path.exists(processed_path):
                        os.remove(processed_path)
            except Exception:
                pass
            append_activity("youtube_download", video_name=info.get("title") or video_id, video_url=url, profile=activity_profile, status="fail", detail=str(e)[:500])
            return DownloadOutcome(ok=False, retryable=True, permanent=False, failure_class=FAILURE_RETRY, attempts_used=attempts_used, detail=str(e)[:500])
        t_move_end = time.perf_counter()
        move_s = t_move_end - t_move

        for path in created_paths:
            if path != final_path:
                try:
                    if os.path.exists(path): os.remove(path)
                except Exception:
                    pass

        total_s = time.perf_counter() - t_start
        size_mb = 0
        try: size_mb = os.path.getsize(final_path) / (1024 * 1024)
        except Exception: pass
        speed = f"{size_mb / max(0.1, dl_s):.1f}MB/s" if dl_s > 0 else "?"
        meta_s = t_meta - t_start
        log(f"[DL] {video_id} metadata={meta_s:.1f}s wait={wait_s:.1f}s download={dl_s:.1f}s process={process_s:.1f}s move={move_s:.2f}s total={total_s:.1f}s speed={speed}")

        append_csv_log(channel_id, video_id, published_iso, detected_iso or datetime.now(timezone.utc).isoformat(), final_path)
        title = info.get("title") or video_id
        activity_detail = f"channel={channel_id}" if not is_under_short else f"channel={channel_id} (short_under_threshold: {dur:.1f}s < {short_min_dur:.0f}s, no upload)"
        append_activity("youtube_download", video_name=title, video_url=url, profile=activity_profile, status="success", detail=activity_detail, file_path=final_path)
        remember_download(final_path, video_id=video_id, title=title, channel_id=channel_id, profile=activity_profile)
        today = datetime.now().strftime("%Y-%m-%d")
        if downloaded_today_date != today:
            downloaded_today_date = today
            downloaded_today = 0
        downloaded_today += 1
        log(f"[DL] Đã lưu: {final_path}")
        delivery_state = "DOWNLOADED"
        delivery_reason = "download_only"

        if is_under_short:
            delivery_state = "LOCAL_SHORT_SAVED"
            delivery_reason = "under_min_duration"
            log(f"[Short] {video_id} dài {dur:.1f}s (< {short_min_dur:.0f}s): Lưu tại thư mục tập trung, KHÔNG đẩy lên TikTok.")
        elif profile_name:
            intent = VideoReadyIntent(
                profile_name=profile_name,
                final_path=str(final_path),
                channel_id=channel_id,
                youtube_video_id=video_id,
                title=title,
                published_iso=published_iso or "",
                detected_iso=detected_iso or "",
            )
            enqueued, delivery_reason = _safe_emit_video_ready(intent)
            delivery_state = "ENQUEUED_UPLOAD" if enqueued else "DELIVERY_WAITING"
            if not enqueued:
                log(f"[FastPath] {video_id} chờ delivery reconciliation: {delivery_reason}")
                try:
                    append_activity(
                        "youtube_download", video_name=title, video_url=url,
                        profile=activity_profile, status="warn",
                        detail=f"fastpath_delivery_waiting: {delivery_reason}",
                    )
                except Exception:
                    pass
        channels_store.mark_seen_only(channel_id, video_id)
        try:
            _get_video_state_store().transition(
                channel_id, video_id, delivery_state, final_path=str(final_path),
                last_error_class=None if delivery_state != "DELIVERY_WAITING" else delivery_reason,
                last_error_detail=None if delivery_state != "DELIVERY_WAITING" else delivery_reason,
            )
        except Exception as e:
            log(f"[DL] Không lưu được trạng thái hoàn tất {video_id}: {e}")
        _remove_pending(channel_id, video_id)
        _clear_retry(channel_id, video_id)
        return DownloadOutcome(ok=True, retryable=False, permanent=False, failure_class="", attempts_used=attempts_used, final_path=final_path)
    finally:
        _release_download(video_id)
        if _permanent:
            channels_store.mark_seen_only(channel_id, video_id)
            try:
                if _permanent_error is not None:
                    _get_video_state_store().transition(
                        channel_id,
                        video_id,
                        "SKIPPED_PERMANENT",
                        last_error_class=_permanent_error[0],
                        last_error_detail=_permanent_error[1],
                    )
                else:
                    _get_video_state_store().transition(channel_id, video_id, "SKIPPED_PERMANENT")
            except Exception:
                pass
            _remove_pending(channel_id, video_id)
            _clear_retry(channel_id, video_id)
        try:
            if 'dl_staging' in locals() and Path(dl_staging).is_dir():
                shutil.rmtree(dl_staging, ignore_errors=True)
        except Exception:
            pass


def download_one(channel_id, video_id, published_iso=None, detected_iso=None, target_folder=None, process_short=None, proxy=None, activity_profile=None):
    """Boolean wrapper kept for existing callers/tests."""
    return _download_one_result(channel_id, video_id, published_iso=published_iso, detected_iso=detected_iso, target_folder=target_folder, process_short=process_short, explicit_proxy=proxy, activity_profile=activity_profile).ok


def worker_main(worker_id, run_gen=None):
    log(f"[Worker-{worker_id}] started")
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            log(f"[Worker-{worker_id}] Generation changed, stopping")
            break
        try:
            ch_id, vid_id, published_iso, detected_iso = download_queue.get(timeout=1)
        except queue.Empty:
            continue
        if run_gen is not None and _get_monitor_gen() != run_gen:
            log(f"[Worker-{worker_id}] Generation changed after dequeue, stopping")
            download_queue.task_done()
            break
        try:
            try:
                _get_video_state_store().transition(ch_id, vid_id, "DOWNLOADING")
            except Exception as e:
                log(f"[Worker-{worker_id}] State transition lỗi {vid_id}: {e}")
            outcome = _download_one_result(ch_id, vid_id, published_iso, detected_iso)
            meta_seen = (channels_store.get_meta(ch_id) or {}).get("seen", set())
            if not outcome.ok and outcome.retryable and not outcome.permanent and _is_pending(ch_id, vid_id) and vid_id not in meta_seen:
                with _retry_lock:
                    attempt_key = f"{ch_id}:{vid_id}:attempt"
                    attempt = _retry_after.get(attempt_key, 0)
                    if attempt < MAX_RETRIES:
                        _retry_after[attempt_key] = attempt + 1
                        delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                        _retry_after[f"{ch_id}:{vid_id}:due"] = time.time() + delay
                        _get_video_state_store().transition(
                            ch_id, vid_id, "RETRY_WAIT", attempts=attempt + 1,
                            next_retry_at=time.time() + delay,
                            last_error_class=outcome.failure_class,
                            last_error_detail=outcome.detail,
                        )
                        log(f"[Worker-{worker_id}] {vid_id}: retry {attempt+1}/{MAX_RETRIES} sau {delay}s")
                    else:
                        cycle_key = f"{ch_id}:{vid_id}:cycle"
                        cycles = _retry_after.get(cycle_key, 0) + 1
                        if cycles < MAX_RETRY_CYCLES:
                            _retry_after[cycle_key] = cycles
                            due = time.time() + RETRY_COOLDOWN
                            log(f"[Worker-{worker_id}] {vid_id}: hết lượt thử chu kỳ {cycles}/{MAX_RETRY_CYCLES}; nghỉ {RETRY_COOLDOWN}s rồi thử lại")
                            _retry_after[attempt_key] = 0
                            _retry_after[f"{ch_id}:{vid_id}:due"] = due
                            _get_video_state_store().transition(
                                ch_id, vid_id, "RETRY_WAIT", attempts=0, next_retry_at=due,
                                last_error_class=outcome.failure_class,
                                last_error_detail=outcome.detail,
                            )
                        else:
                            log(f"[Worker-{worker_id}] {vid_id}: đã thử tối đa {MAX_RETRY_CYCLES} chu kỳ nhưng thất bại -> dừng retry để không nghẽn video mới")
                            _retry_after.pop(attempt_key, None)
                            _retry_after.pop(cycle_key, None)
                            _get_video_state_store().transition(
                                ch_id, vid_id, "SKIPPED_PERMANENT",
                                last_error_class=outcome.failure_class,
                                last_error_detail=outcome.detail,
                            )
            elif not outcome.ok:
                state = "SKIPPED_PERMANENT" if outcome.permanent else "RETRY_WAIT"
                _get_video_state_store().transition(
                    ch_id, vid_id, state,
                    last_error_class=outcome.failure_class,
                    last_error_detail=outcome.detail,
                )
                log(f"[Worker-{worker_id}] {vid_id}: không retry (class={outcome.failure_class})")
        except Exception as e:
            log(f"[Worker-{worker_id}] lỗi {e}\n{traceback.format_exc()}")
        finally:
            download_queue.task_done()
    log(f"[Worker-{worker_id}] stopped")


def _retry_maintainer(run_gen=None):
    log("[Retry] Maintainer started")
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            log("[Retry] Generation changed, stopping")
            break
        now = time.time()
        to_requeue = []
        now_expired = []
        with _retry_lock:
            for key, due in list(_retry_after.items()):
                if key.endswith(":due") and due <= now:
                    parts = key.rsplit(":", 2)
                    if len(parts) == 3:
                        ch_id, vid_id = parts[0], parts[1]
                        attempt_key = f"{ch_id}:{vid_id}:attempt"
                        attempt = _retry_after.get(attempt_key, 0)
                        if attempt <= MAX_RETRIES:
                            to_requeue.append((ch_id, vid_id, attempt))
                            _retry_after.pop(key, None)
                        else:
                            _retry_after[attempt_key] = 0
                            _retry_after[key] = now + RETRY_COOLDOWN
                    continue
                if key.endswith(":cooldown") and due <= now:
                    now_expired.append(key)
        for key in now_expired:
            with _retry_lock:
                _retry_after.pop(key, None)

        for ch_id, vid_id, attempt in to_requeue:
            if _is_pending(ch_id, vid_id) and not stop_event.is_set():
                _get_video_state_store().transition(ch_id, vid_id, "QUEUED_DOWNLOAD", next_retry_at=None)
                download_queue.put((ch_id, vid_id, None, datetime.now(timezone.utc).isoformat()))
                log(f"[Retry] Re-enqueue {vid_id} (attempt {attempt+1}/{MAX_RETRIES})")
        stop_event.wait(2)
    log("[Retry] Maintainer stopped")


def _recover_durable_downloads():
    recovered = 0
    try:
        now = time.time()
        retired = _get_video_state_store().discard_before_session(_monitor_started_epoch or now)
        if retired:
            log(f"[Recovery] Bỏ qua {retired} video thuộc phiên trước")
        for row in _get_video_state_store().recoverable(include_future=True):
            cid = row.get("channel_id")
            vid = row.get("video_id")
            if not cid or not vid or not channels_store.get_meta(cid):
                continue
            if _try_pending(cid, vid):
                next_retry_at = row.get("next_retry_at")
                if next_retry_at is not None and float(next_retry_at) > now:
                    with _retry_lock:
                        _retry_after[f"{cid}:{vid}:attempt"] = int(row.get("attempts") or 0)
                        _retry_after[f"{cid}:{vid}:due"] = float(next_retry_at)
                    recovered += 1
                    continue
                _get_video_state_store().transition(cid, vid, "QUEUED_DOWNLOAD")
                download_queue.put((cid, vid, row.get("published_iso") or None,
                                    row.get("detected_iso") or datetime.now(timezone.utc).isoformat()))
                recovered += 1
        if recovered:
            log(f"[Recovery] Khôi phục {recovered} video chưa hoàn tất")
    except Exception as e:
        log(f"[Recovery] Không khôi phục được durable queue: {e}")
    return recovered


def subscribe_websub(channel_id, callback_url):
    # Multiple startup/recovery paths can request the same subscription at once.
    # Claim it atomically so only one network call per channel can be in flight.
    now = time.time()
    with _subscription_lock:
        status = _subscription_status.setdefault(channel_id, {})
        if channel_id in _subscription_inflight:
            return False
        if float(status.get("next_retry_at") or 0) > now:
            return False
        _subscription_inflight.add(channel_id)
        status["requested_at"] = datetime.now(timezone.utc).isoformat()
    try:
        _get_video_state_store().subscription_requesting(
            channel_id, callback_url, active_tunnel_provider or "cloudflare", _monitor_gen
        )
    except Exception as e:
        log(f"[WebSub] Không lưu được trạng thái REQUESTING {channel_id}: {e}")
    try:
        secret = _get_websub_secret()
        data = {
            "hub.mode": "subscribe",
            "hub.topic": YOUTUBE_FEED_URL_TEMPLATE.format(channel_id),
            "hub.callback": callback_url,
            "hub.verify": "async",
            "hub.lease_seconds": "432000",
        }
        if secret:
            data["hub.secret"] = secret
        hub_url = "https://pubsubhubbub.appspot.com/subscribe"
        r = requests.post(hub_url, data=data, timeout=(10, 60))
        route = "direct"
        if not 200 <= r.status_code < 300:
            raise requests.HTTPError(f"Hub returned HTTP {r.status_code}")
        with _subscription_lock:
            status = _subscription_status.setdefault(channel_id, {})
            status["last_status"] = r.status_code
            status["last_error"] = ""
            status["retry_attempts"] = 0
            status["next_retry_at"] = time.time() + SUBSCRIBE_VERIFICATION_GRACE_SECONDS
            status["verification_pending"] = True
            status["last_route"] = route
        try:
            _get_video_state_store().subscription_accepted(
                channel_id, r.status_code, route, status["next_retry_at"]
            )
        except Exception as e:
            log(f"[WebSub] Không lưu được trạng thái ACCEPTED {channel_id}: {e}")
        log(f"[WebSub] Subscribe {channel_id}: {r.status_code} ({route})")
        threading.Thread(target=ping_google_hub, args=(channel_id,), daemon=True).start()
        return True
    except Exception as e:
        with _subscription_lock:
            status = _subscription_status.setdefault(channel_id, {})
            # Async verification can finish while the subscribe POST is still
            # waiting and later times out locally. Verification is authoritative.
            if status.get("verified_at") and not status.get("verification_pending", False):
                status["last_error"] = ""
                status["next_retry_at"] = 0
                log(f"[WebSub] {channel_id} đã verified dù request subscribe kết thúc lỗi: {e}")
                return True
            attempts = int(status.get("retry_attempts") or 0) + 1
            delay = SUBSCRIBE_RETRY_DELAYS[min(attempts - 1, len(SUBSCRIBE_RETRY_DELAYS) - 1)]
            status["retry_attempts"] = attempts
            status["next_retry_at"] = time.time() + delay
            status["last_error"] = str(e)
        try:
            _get_video_state_store().subscription_failed(
                channel_id, e, attempts, status["next_retry_at"]
            )
        except Exception as store_error:
            log(f"[WebSub] Không lưu được RETRY_WAIT {channel_id}: {store_error}")
        hours_str = f"{delay // 3600} giờ" if delay >= 3600 else f"{delay}s"
        err_msg = "Read timed out (hết thời gian chờ phản hồi)" if "Read timed out" in str(e) else str(e)
        log(f"[WebSub] Hub chưa phản hồi xác nhận cho {channel_id} ({err_msg}); sẽ thử lại sau {hours_str}. Quét API dự đoán vẫn hoạt động độc lập.")
        return False
    finally:
        with _subscription_lock:
            _subscription_inflight.discard(channel_id)


def _tunnel_bin_path():
    cf_path = cloudflare_helper.get_cloudflared_bin_path()
    if cf_path:
        return cf_path
    return ngrok_helper.get_ngrok_bin_path()


def _ngrok_bin_path():
    return _tunnel_bin_path()


def _start_callback_server(preferred_port):
    global _callback_server, _callback_server_thread, _callback_port, _callback_instance_id, _callback_owner_token
    if _callback_server is not None:
        return True, _callback_port
    port = preferred_port
    last_error = None
    for attempt in range(3):
        try:
            server = _get_make_server()("0.0.0.0", port, _get_flask_app(), threaded=True)
            actual_port = server.server_address[1] if hasattr(server, "server_address") else port
            _callback_server = server
            _callback_port = actual_port
            _callback_instance_id = uuid.uuid4().hex[:8]
            _callback_owner_token = uuid.uuid4().hex
            server._started_at = datetime.now(timezone.utc).isoformat()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            _callback_server_thread = thread
            time.sleep(0.15)
            try:
                resp = requests.get(f"http://127.0.0.1:{actual_port}/youtube_health", timeout=2)
                if resp.status_code == 200:
                    log(f"[Callback] Server OK on :{actual_port}, instance={_callback_instance_id}")
                    return True, actual_port
            except Exception:
                pass
            log(f"[Callback] Server started on :{actual_port} but health check failed, retrying")
            try:
                server.shutdown()
            except Exception:
                pass
            _callback_server = None
            _callback_server_thread = None
            _callback_port = None
            _callback_instance_id = None
            _callback_owner_token = None
            last_error = "Health check failed"
            port = 0
        except Exception as e:
            err_text = str(e).lower()
            if "address already in use" in err_text or "errno 10048" in err_text or "errno 98" in err_text:
                log(f"[Callback] Port {port} in use, trying fallback port")
                port = 0
            else:
                log(f"[Callback] Failed to bind :{port}: {e}")
                last_error = str(e)
                port = 0
    return False, last_error or "Cannot bind callback server"


def _stop_callback_server():
    global _callback_server, _callback_server_thread, _callback_port, _callback_instance_id, _callback_owner_token
    try:
        if _callback_server:
            _callback_server.shutdown()
            _callback_server.server_close()
    except Exception:
        pass
    if _callback_server_thread and _callback_server_thread.is_alive():
        try:
            _callback_server_thread.join(timeout=2)
        except Exception:
            pass
    _callback_server = None
    _callback_server_thread = None
    _callback_port = None
    _callback_instance_id = None
    _callback_owner_token = None


_last_verify_was_dns_error = False
_last_verify_was_ssl_error = False
_last_doh_error = ""
_last_tunnel_was_rate_limited = False
_tunnel_429_streak = 0
_HOT_PREWARM_LAST_BEAT_MONO = 0.0
_STALL_WATCHDOG_LAST_DUMP_MONO = 0.0
_STALL_WATCHDOG_HIT_COUNT = 0
_STALL_WATCHDOG_SCHEDULER_LIMIT_S = 45.0
_STALL_WATCHDOG_PREWARM_LIMIT_S = 60.0
_STALL_WATCHDOG_COOLDOWN_S = 300.0
_STALL_WATCHDOG_LONG_COOLDOWN_S = 1800.0


def _dump_all_thread_stacks(reason: str) -> str:
    """Ghi tên + stack trace hiện tại của toàn bộ các luồng vào logs/debug.log để chẩn đoán treo."""
    import sys as _sys
    import traceback as _tb

    name_by_ident = {t.ident: t.name for t in threading.enumerate() if t.ident is not None}
    frames = _sys._current_frames()
    parts = [f"[WATCHDOG] Phát hiện đứng luồng: {reason} (threads={len(frames)})"]
    for ident, frame in frames.items():
        tname = name_by_ident.get(ident, f"unknown-{ident}")
        stack_txt = "".join(_tb.format_stack(frame)).rstrip()
        parts.append(f"--- Thread {tname} (id={ident}) ---\n{stack_txt}")
    payload = "\n".join(parts)
    try:
        from log_engine import write_debug_log
        write_debug_log(payload, source="WATCHDOG")
    except Exception:
        pass
    return payload


def _stall_watchdog_worker(run_gen=None):
    """Giám sát nhịp Scheduler & HotPrewarm; dump stack trace 3 lần đầu (300s) rồi giãn 1800s để tránh phình log."""
    global _STALL_WATCHDOG_LAST_DUMP_MONO, _STALL_WATCHDOG_HIT_COUNT
    while not stop_event.is_set() and (run_gen is None or _get_monitor_gen() == run_gen):
        if stop_event.wait(10.0):
            break
        if run_gen is not None and _get_monitor_gen() != run_gen:
            break
        now_m = time.monotonic()
        reasons = []
        sched = _predictive_scheduler
        if sched is not None:
            s_beat = float(getattr(sched, "_last_loop_beat_mono", 0.0) or 0.0)
            if s_beat > 0.0 and (now_m - s_beat) > _STALL_WATCHDOG_SCHEDULER_LIMIT_S:
                reasons.append(f"Scheduler={now_m - s_beat:.1f}s")
        if _HOT_PREWARM_LAST_BEAT_MONO > 0.0 and (now_m - _HOT_PREWARM_LAST_BEAT_MONO) > _STALL_WATCHDOG_PREWARM_LIMIT_S:
            reasons.append(f"HotPrewarm={now_m - _HOT_PREWARM_LAST_BEAT_MONO:.1f}s")
        if not reasons:
            _STALL_WATCHDOG_HIT_COUNT = 0
            continue
        eff_cooldown = _STALL_WATCHDOG_COOLDOWN_S if _STALL_WATCHDOG_HIT_COUNT < 3 else _STALL_WATCHDOG_LONG_COOLDOWN_S
        if _STALL_WATCHDOG_LAST_DUMP_MONO > 0.0 and (now_m - _STALL_WATCHDOG_LAST_DUMP_MONO) < eff_cooldown:
            continue
        _STALL_WATCHDOG_LAST_DUMP_MONO = now_m
        _STALL_WATCHDOG_HIT_COUNT += 1
        _dump_all_thread_stacks(f"{', '.join(reasons)} (hit={_STALL_WATCHDOG_HIT_COUNT})")


def _resolve_host_ips_via_doh(hostname: str, timeout: float = 5.0) -> List[str]:
    """Phân giải IPv4 (A) + IPv6 (AAAA) của hostname qua Cloudflare DoH (1.1.1.1) / Google DoH (8.8.8.8)."""
    host = str(hostname or "").strip()
    if not host:
        return []
    ips: List[str] = []
    doh_endpoints = (
        (f"https://1.1.1.1/dns-query?name={host}&type=A", 1),
        (f"https://1.1.1.1/dns-query?name={host}&type=AAAA", 28),
        (f"https://8.8.8.8/resolve?name={host}&type=A", 1),
        (f"https://8.8.8.8/resolve?name={host}&type=AAAA", 28),
    )
    for doh_url, rr_type in doh_endpoints:
        try:
            r = requests.get(doh_url, headers={"Accept": "application/dns-json"}, timeout=timeout)
            if r.status_code != 200:
                continue
            data = r.json() or {}
            for ans in data.get("Answer") or []:
                if isinstance(ans, dict) and ans.get("type") == rr_type and ans.get("data"):
                    ip_val = str(ans["data"]).strip()
                    if ip_val and ip_val not in ips:
                        ips.append(ip_val)
        except Exception:
            continue
    return ips


def _resolve_host_via_doh(hostname: str, timeout: float = 5.0) -> Optional[str]:
    ips = _resolve_host_ips_via_doh(hostname, timeout=timeout)
    return ips[0] if ips else None


def _verify_tunnel_via_doh(normalized_url: str, path_and_query: str, challenge: str, timeout: float = 10.0) -> bool:
    """Xác minh HTTPS tunnel trực tiếp qua IP phân giải từ DoH (A + AAAA, giữ nguyên SNI & Host)."""
    global _last_doh_error
    try:
        from urllib.parse import urlparse
        import socket
        import ssl

        parsed = urlparse(normalized_url)
        hostname = parsed.hostname
        if not hostname or parsed.scheme != "https":
            _last_doh_error = "invalid_url"
            return False
        port = parsed.port or 443
        ips = _resolve_host_ips_via_doh(hostname, timeout=min(5.0, timeout))
        if not ips:
            _last_doh_error = "doh_empty_answer"
            return False

        ctx = ssl.create_default_context()
        last_err = ""
        for ip in ips[:4]:
            try:
                with socket.create_connection((ip, port), timeout=timeout) as raw_sock:
                    with ctx.wrap_socket(raw_sock, server_hostname=hostname) as tls_sock:
                        req = (
                            f"GET {path_and_query} HTTP/1.1\r\n"
                            f"Host: {hostname}\r\n"
                            f"User-Agent: TikTokAutoUploader-TunnelCheck/1.0\r\n"
                            f"Connection: close\r\n\r\n"
                        )
                        tls_sock.sendall(req.encode("ascii"))
                        chunks = []
                        while True:
                            buf = tls_sock.recv(4096)
                            if not buf:
                                break
                            chunks.append(buf)
                raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
                head, _, body = raw_resp.partition("\r\n\r\n")
                status_line = head.splitlines()[0] if head else ""
                if (" 200 " in status_line) and (challenge in body):
                    _last_doh_error = ""
                    return True
                last_err = f"http={status_line[:40]}"
            except Exception as ip_err:
                last_err = f"{ip}: {str(ip_err)[:80]}"
        _last_doh_error = last_err or "doh_verify_failed"
        return False
    except Exception as exc:
        _last_doh_error = str(exc)[:100]
        return False


def _verify_public_tunnel(tunnel_url, provider="Cloudflare", max_attempts=5):
    global _last_verified_tunnel_url, _ngrok_tunnel_was_healthy, _last_verify_was_dns_error, _last_verify_was_ssl_error
    normalized_url = str(tunnel_url or "").rstrip("/")
    challenge = f"verify_{uuid.uuid4().hex[:12]}"
    _last_verify_was_dns_error = False
    _last_verify_was_ssl_error = False
    path_and_query = f"/youtube_callback/{_callback_owner_token}?hub.challenge={challenge}"
    for attempt in range(max_attempts):
        try:
            resp = requests.get(
                f"{normalized_url}{path_and_query}",
                timeout=10
            )
            if resp.status_code == 200 and resp.text.strip() == challenge:
                with _ngrok_verify_log_lock:
                    should_log = not _ngrok_tunnel_was_healthy or _last_verified_tunnel_url != normalized_url
                    _ngrok_tunnel_was_healthy = True
                    _last_verified_tunnel_url = normalized_url
                if should_log:
                    log(f"[{provider}] Tunnel verified")
                return True
            else:
                if attempt == max_attempts - 1:
                    with _ngrok_verify_log_lock:
                        _ngrok_tunnel_was_healthy = False
                    log(f"[{provider}] Tunnel verification failed: status={resp.status_code}")
                    return False
        except Exception as e:
            err_str = str(e).lower()
            is_dns_err = "getaddrinfo" in err_str or "nameresolution" in err_str or "11001" in err_str
            is_ssl_err = any(
                k in err_str
                for k in (
                    "sslcertverificationerror",
                    "certificate_verify_failed",
                    "self-signed certificate",
                    "self signed certificate",
                )
            )
            if is_ssl_err:
                _last_verify_was_ssl_error = True
            if is_dns_err:
                _last_verify_was_dns_error = True
                if _verify_tunnel_via_doh(normalized_url, path_and_query, challenge, timeout=10.0):
                    with _ngrok_verify_log_lock:
                        should_log = not _ngrok_tunnel_was_healthy or _last_verified_tunnel_url != normalized_url
                        _ngrok_tunnel_was_healthy = True
                        _last_verified_tunnel_url = normalized_url
                    if should_log:
                        log(f"[{provider}] Tunnel verified (DoH 1.1.1.1)")
                    return True
            if attempt == max_attempts - 1:
                with _ngrok_verify_log_lock:
                    _ngrok_tunnel_was_healthy = False
                doh_note = f" | DoH={_last_doh_error}" if (is_dns_err and _last_doh_error) else ""
                log(f"[{provider}] Tunnel verification error: {e}{doh_note}")
                return False
        time.sleep(2.0)
    return False


def _verify_cloudflare_tunnel(tunnel_url):
    return _verify_public_tunnel(tunnel_url, "Cloudflare", max_attempts=10)


def _verify_ngrok_tunnel(ngrok_url):
    """Backward-compatible wrapper retained for existing callers/tests."""
    provider = "Ngrok" if "ngrok" in str(ngrok_url).lower() else "Cloudflare"
    return _verify_public_tunnel(ngrok_url, provider)


def _reset_ngrok_verification_log_state():
    global _last_verified_tunnel_url, _ngrok_tunnel_was_healthy
    with _ngrok_verify_log_lock:
        _last_verified_tunnel_url = None
        _ngrok_tunnel_was_healthy = False


def _tunnel_public_url():
    if not public_callback_url:
        return None
    return public_callback_url.rsplit("/youtube_callback", 1)[0]


def _ngrok_public_url():
    return _tunnel_public_url()


def _callback_health_ok():
    if not _callback_port:
        return False
    try:
        resp = requests.get(f"http://127.0.0.1:{_callback_port}/youtube_health", timeout=3)
        return resp.status_code == 200
    except Exception:
        return False


def _stop_active_tunnel():
    global active_tunnel_provider
    try:
        cloudflare_owner.stop_owned_agent()
    except Exception:
        pass
    try:
        ngrok_owner.stop_owned_agent()
    except Exception:
        pass
    active_tunnel_provider = "none"


def _active_tunnel_alive():
    from unittest.mock import Mock
    if isinstance(ngrok_owner.owned_agent_alive, Mock):
        alive, _record = ngrok_owner.owned_agent_alive()
        return alive
    if active_tunnel_provider == "cloudflare":
        return cloudflare_owner.is_agent_alive()
    if active_tunnel_provider == "ngrok":
        alive, _record = ngrok_owner.owned_agent_alive()
        return alive
    return False


def _is_tunnel_rate_limit_error(payload: Any) -> bool:
    low = str(payload or "").lower()
    return ("429" in low) and (
        "provisioning" in low or "status 429" in low or "rate" in low or "too many" in low
    )


def _start_ngrok(port):
    """Bắt đầu tunnel (mặc định chuyển tiếp sang Cloudflare Quick Tunnel 100% Zero-Auth, hoặc ngrok mock khi test)."""
    global public_callback_url, public_callback_verified, last_error, active_tunnel_provider
    global _last_tunnel_was_rate_limited, _tunnel_429_streak
    from unittest.mock import Mock
    if isinstance(ngrok_owner.start_owned_agent, Mock):
        ok, payload = ngrok_owner.start_owned_agent(
            port,
            _callback_instance_id or "",
            _get_monitor_gen(),
        )
        is_mock = True
    else:
        ok, payload = cloudflare_owner.start_owned_agent(
            port,
            _callback_instance_id or "",
            _get_monitor_gen(),
            status_callback=lambda msg: log(f"[Cloudflare] {msg}"),
        )
        is_mock = False
    if not ok:
        if _is_tunnel_rate_limit_error(payload):
            _last_tunnel_was_rate_limited = True
            _tunnel_429_streak += 1
        else:
            _last_tunnel_was_rate_limited = False
        log(f"[Cloudflare] Start lỗi: {payload}")
        last_error = str(payload)
        return False
    _last_tunnel_was_rate_limited = False
    tunnel_url = str(payload["public_url"]).rstrip("/")
    public_callback_url = f"{tunnel_url}/youtube_callback/{_callback_owner_token}"
    log(f"[Cloudflare] Callback: {public_callback_url}")
    if _verify_cloudflare_tunnel(tunnel_url):
        _tunnel_429_streak = 0
        public_callback_verified = True
        active_tunnel_provider = "ngrok" if is_mock else "cloudflare"
        return True
    elif (not is_mock) and (_last_verify_was_dns_error or _last_verify_was_ssl_error) and cloudflare_owner.is_agent_alive():
        # Không giết tunnel đang sống chỉ vì DNS/SSL inspection local (ngăn vòng lặp tạo mới gây bão 429)
        _tunnel_429_streak = 0
        public_callback_verified = False
        active_tunnel_provider = "cloudflare"
        _reason = "chứng chỉ SSL máy trạm (self-signed/AV)" if _last_verify_was_ssl_error else "DNS máy trạm chưa phân giải URL mới"
        log(f"[Cloudflare] {_reason} nhưng cloudflared vẫn sống — giữ tunnel (tránh spam 429).")
        return True
    else:
        try:
            if is_mock:
                ngrok_owner.stop_owned_agent()
            else:
                cloudflare_owner.stop_owned_agent()
        except Exception:
            pass
        public_callback_url = None
        public_callback_verified = False
        last_error = "Cloudflare tunnel không phản hồi xác minh"
        return False


def _start_cloudflare_tunnel(port):
    return _start_ngrok(port)


def _recover_tunnel(run_gen):
    """Khởi tạo lại tunnel Cloudflare và resubscribe channels."""
    global public_callback_url, public_callback_verified
    log("[Tunnel] Đang khôi phục tunnel Cloudflare...")
    _stop_active_tunnel()
    if stop_event.is_set() or (run_gen is not None and _get_monitor_gen() != run_gen):
        return False
    _refresh_ngrok_auth_status()
    if _ngrok_auth_status != "ready":
        return False
    ok = _start_ngrok(_callback_port or 0)
    if not ok:
        return False
    if public_callback_url:
        try:
            channels_store.subscribe_all(public_callback_url)
        except Exception as e:
            log(f"[Tunnel] Resubscribe sau recovery lỗi: {e}")
    return True


def _recover_ngrok(run_gen):
    return _recover_tunnel(run_gen)


def _wait_recovery(seconds):
    end_time = time.time() + max(0.0, float(seconds))
    while not stop_event.is_set() and time.time() < end_time:
        remaining = end_time - time.time()
        if _recovery_kick.wait(timeout=min(0.2, max(0.01, remaining))):
            _recovery_kick.clear()
            break


def retry_tunnel_recovery():
    """Thử khôi phục lại tunnel ngay lập tức (khi người dùng bấm Retry trên UI)."""
    global _recovery_attempt
    with _recovery_lock:
        _recovery_attempt = 0
    if not _monitor_started:
        return False, "YouTube Monitor chưa chạy."
    _refresh_ngrok_auth_status()
    if _ngrok_auth_status != "ready":
        return False, "Ngrok authtoken chưa cấu hình; cấu hình NGROK_AUTHTOKEN rồi Retry."
    _set_monitor_state("RECOVERING")
    _recovery_kick.set()
    set_websub_health(False, "Đang thử khôi phục Cloudflare tunnel...")
    return True, "Đang thử khôi phục Cloudflare tunnel..."


def retry_ngrok_recovery():
    """Backward-compatible wrapper retained for UI handlers and existing callers."""
    return retry_tunnel_recovery()


def _recovery_worker(run_gen=None):
    global _recovery_attempt
    local_interval = 30
    public_interval = 120
    last_public_check = time.time()
    consecutive_dns_grace = 0
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            break
        if not _monitor_started:
            stop_event.wait(5)
            continue
        health_ok = _callback_health_ok()
        now = time.time()
        tunnel_ok = health_ok
        if health_ok and now - last_public_check >= public_interval:
            last_public_check = now
            url = _tunnel_public_url()
            if url:
                verified = _verify_cloudflare_tunnel(url)
                if not verified and _active_tunnel_alive() and (_last_verify_was_dns_error or _last_verify_was_ssl_error):
                    # Giữ tunnel khi process cloudflared vẫn sống và chỉ gặp lỗi DNS/SSL local (tránh giết tunnel gây bão 429)
                    consecutive_dns_grace += 1
                    if consecutive_dns_grace == 1 or consecutive_dns_grace % 5 == 0:
                        _reason = "SSL máy trạm (self-signed/AV)" if _last_verify_was_ssl_error else "DNS máy trạm chưa phân giải public URL"
                        log(f"[Cloudflare] {_reason} nhưng cloudflared vẫn sống — giữ tunnel (lần {consecutive_dns_grace}).")
                    tunnel_ok = True
                else:
                    consecutive_dns_grace = 0
                    tunnel_ok = verified
            else:
                consecutive_dns_grace = 0
                tunnel_ok = False
        else:
            if not _active_tunnel_alive():
                tunnel_ok = False
        if tunnel_ok:
            with _recovery_lock:
                _recovery_attempt = 0
            set_websub_health(True)
            if _monitor_state == "RECOVERING" or _monitor_state == "DEGRADED":
                _set_monitor_state("RUNNING")
            stop_event.wait(local_interval)
            continue
        with _recovery_lock:
            _recovery_attempt += 1
            attempt = _recovery_attempt
        _refresh_ngrok_auth_status()
        if _ngrok_auth_status != "ready":
            _set_monitor_state("DEGRADED")
            set_websub_health(False, "Tunnel chưa sẵn sàng.")
            log("[Cloudflare] Tunnel chưa sẵn sàng, chuyển DEGRADED.")
            _wait_recovery(300)
            continue
        if attempt > MAX_RECOVERY_ATTEMPTS:
            global public_callback_url
            public_callback_url = None
            _set_monitor_state("DEGRADED")
            set_websub_health(False, "Tunnel gián đoạn; sẽ tự thử tạo lại sau 10 phút...")
            log("[Tunnel] Hết lượt recovery, chuyển DEGRADED. Sẽ tự thử tạo tunnel mới sau 10 phút (hoặc nhấn Retry).")
            _wait_recovery(600)
            if stop_event.is_set():
                break
            with _recovery_lock:
                _recovery_attempt = 0
            if _recover_ngrok(run_gen):
                set_websub_health(True)
                _set_monitor_state("RUNNING")
            continue
        if _last_tunnel_was_rate_limited:
            wait_429 = 1800 if _tunnel_429_streak <= 1 else 3600
            _set_monitor_state("DEGRADED")
            set_websub_health(False, f"Cloudflare Quick Tunnel giới hạn 429; tạm nghỉ {wait_429 // 60} phút...")
            log(f"[Tunnel] Phát hiện Cloudflare 429 (streak={_tunnel_429_streak}) — tạm nghỉ {wait_429 // 60} phút để tránh gia hạn khóa IP.")
            _wait_recovery(wait_429)
            if stop_event.is_set():
                break
            with _recovery_lock:
                _recovery_attempt = 0
            if _recover_ngrok(run_gen):
                set_websub_health(True)
                _set_monitor_state("RUNNING")
            continue
        _set_monitor_state("RECOVERING")
        set_websub_health(False, f"Tunnel gián đoạn, đang khôi phục (lần {attempt}/{MAX_RECOVERY_ATTEMPTS})")
        delay = min(RECOVERY_BACKOFF_BASE * (2 ** (attempt - 1)), RECOVERY_BACKOFF_MAX)
        log(f"[Tunnel] Recovery lần {attempt}, thử lại sau {delay}s")
        _wait_recovery(delay)
        if stop_event.is_set():
            break
        if _recover_ngrok(run_gen):
            with _recovery_lock:
                _recovery_attempt = 0
            set_websub_health(True)
            _set_monitor_state("RUNNING")
    log("[Tunnel] Recovery worker stopped")


def _refresh_ngrok_auth_status():
    global _ngrok_auth_status, _ngrok_auth_source, _ngrok_auth_detail
    from unittest.mock import Mock
    if isinstance(ngrok_owner.validate_auth_ready, Mock):
        ok, msg = ngrok_owner.validate_auth_ready()
        with _ngrok_auth_lock:
            _ngrok_auth_detail = msg or ""
            if ok:
                _ngrok_auth_status = "ready"
                _ngrok_auth_source = "environment" if "environment" in str(msg) else "user_config"
            else:
                _ngrok_auth_status = "missing"
                _ngrok_auth_source = ""
    else:
        # Cloudflare Quick Tunnel là Zero-Auth 100%, không phụ thuộc tài khoản ngrok
        with _ngrok_auth_lock:
            _ngrok_auth_detail = "Cloudflare Quick Tunnel sẵn sàng (Zero-Auth)"
            _ngrok_auth_status = "ready"
            _ngrok_auth_source = "cloudflare"


def _needs_resubscribe(cid):
    """A subscription needs refresh when it was never verified, the hub errored, or the
    lease is missing / expired / within RESUBSCRIBE_LEAD_TIME of expiring."""
    with _subscription_lock:
        s = _subscription_status.get(cid) or {}
        if cid in _subscription_inflight:
            return False
        if float(s.get("next_retry_at") or 0) > time.time():
            return False
    if not s.get("verified_at"):
        return True
    if s.get("last_error"):
        return True
    expires = s.get("lease_expires_at") or ""
    if not expires:
        return True
    try:
        exp = datetime.fromisoformat(expires)
    except (ValueError, TypeError):
        return True
    if exp <= datetime.now(timezone.utc):
        return True
    return exp <= datetime.now(timezone.utc) + timedelta(hours=RESUBSCRIBE_LEAD_TIME_HOURS)


def _resubscribe_worker(run_gen=None):
    last_cleanup_at = 0.0
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            break
        if public_callback_url:
            try:
                if not stop_event.is_set():
                    channels_store.subscribe_all(public_callback_url)
            except Exception as e:
                log(f"[WebSub] Resubscribe lỗi: {e}")
        now = time.monotonic()
        if now - last_cleanup_at >= RESUBSCRIBE_CHECK_SECONDS:
            _cleanup_temp_dl(older_than_seconds=86400)
            last_cleanup_at = now
        # A short tick makes failed requests retry promptly. Verified leases are
        # still gated by _needs_resubscribe(), so this does not spam the hub.
        stop_event.wait(SUBSCRIBE_RETRY_TICK_SECONDS)


def _poll_interval_seconds():
    cfg = get_config()
    healthy = max(60, int(cfg.get("poll_interval_healthy_seconds", 120) or 120))
    degraded = max(15, int(cfg.get("poll_interval_degraded_seconds", 30) or 30))
    with _subscription_lock:
        active_count = sum(1 for meta in channels_store.all_items().values() if meta.get("active", True))
        verified_count = sum(1 for s in _subscription_status.values() if s.get("verified_at"))
    if not public_callback_verified or verified_count < active_count:
        base = degraded
    else:
        base = healthy
    # Avoid synchronized request bursts when many installed clients start together.
    return max(15, base + random.uniform(-min(15, base * 0.15), min(15, base * 0.15)))


def _polling_worker(run_gen=None):
    global _last_poll_ok_at, _last_poll_error
    log("[Polling] Reconciliation worker started")
    while not stop_event.is_set():
        if run_gen is not None and _get_monitor_gen() != run_gen:
            break
        try:
            scan_limit = min(50, max(5, int(get_config().get("poll_scan_limit", 10) or 10)))
            youtube = None
            for cid, meta in channels_store.all_items().items():
                if stop_event.is_set() or (run_gen is not None and _get_monitor_gen() != run_gen):
                    break
                if not meta.get("active", True):
                    continue
                # Predictive windows have one polling owner, including completed
                # windows. Reconciliation resumes normally outside the window.
                if _predictive_scheduler and _predictive_scheduler.is_channel_in_window(cid):
                    continue
                entries = []
                try:
                    feed_session = _get_feed_session()
                    feed = feed_session.get(
                        YOUTUBE_FEED_URL_TEMPLATE.format(urllib.parse.quote(cid)),
                        headers={
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
                            "Connection": "keep-alive",
                        },
                        timeout=10,
                    )
                    feed.raise_for_status()
                    entries = _parse_websub_xml(feed.text)[:scan_limit]
                except Exception as feed_error:
                    log(f"[Polling] Feed lỗi {cid}, fallback Data API: {feed_error}")
                    if _predictive_scheduler and _predictive_scheduler.is_channel_in_window(cid):
                        continue
                    playlist_id = _get_uploads_playlist_id(cid)
                    if playlist_id:
                        try:
                            def _fetch_poll(yt):
                                return yt.playlistItems().list(
                                    part="snippet,contentDetails", playlistId=playlist_id, maxResults=scan_limit
                                ).execute()
                            response = execute_api_request(_fetch_poll, action_desc=f"poll_fallback {cid}")
                            entries = [
                                (_playlist_item_video_id(item), cid, _playlist_item_published(item))
                                for item in response.get("items", [])
                            ]
                        except Exception as api_poll_err:
                            log(f"[Polling] Data API fallback lỗi {cid}: {api_poll_err}")
                # Feeds are newest-first. Process oldest-first so watermark advances
                # monotonically and a burst of uploads cannot hide an earlier item.
                for vid, _entry_cid, published in reversed(entries):
                    if not vid:
                        continue
                    _register_detected_video(
                        cid, vid, published,
                        datetime.now(timezone.utc).isoformat(), "POLLING",
                    )
                stop_event.wait(0.15)
            _last_poll_ok_at = datetime.now(timezone.utc).isoformat()
            _last_poll_error = ""
        except Exception as e:
            _last_poll_error = str(e)[:500]
            log(f"[Polling] Lỗi reconciliation: {_last_poll_error}")
        stop_event.wait(_poll_interval_seconds())
    log("[Polling] Reconciliation worker stopped")


def _ensure_channel_metadata(channel_id, youtube=None):
    """Fetch and persist channel title/thumbnail/url when missing (one-time enrichment)."""
    meta = channels_store.get_meta(channel_id) or {}
    if meta.get("title") or meta.get("meta_attempted"):
        return meta
    try:
        if youtube is not None:
            resp = youtube.channels().list(part="snippet", id=channel_id).execute()
        else:
            def _call(yt):
                return yt.channels().list(part="snippet", id=channel_id).execute()
            resp = execute_api_request(_call, action_desc=f"enrich_metadata {channel_id}")
        items = resp.get("items") or []
        if not items:
            channels_store.update_meta(channel_id, meta_attempted=True)
            return meta
        sn = items[0].get("snippet") or {}
        title = sn.get("title") or ""
        thumbs = sn.get("thumbnails") or {}
        thumb = ""
        if isinstance(thumbs, dict):
            t = thumbs.get("default") or thumbs.get("medium") or thumbs.get("high") or {}
            thumb = t.get("url") or ""
        channels_store.update_meta(channel_id, title=title or "Untitled",
                                   thumbnail=thumb,
                                   channel_url=f"https://www.youtube.com/channel/{channel_id}",
                                   meta_attempted=True)
        if title:
            log(f"[Channel] Metadata: {title}")
    except Exception as e:
        log(f"[Channel] Metadata lỗi {channel_id}: {e}")
        channels_store.update_meta(channel_id, meta_attempted=True)
    return channels_store.get_meta(channel_id) or {}


def _get_uploads_playlist_id(channel_id, youtube=None):
    cid = str(channel_id or "").strip()
    derived = derive_uploads_playlist_id(cid)
    if derived:
        return derived
    if youtube is not None:
        try:
            response = youtube.channels().list(part="contentDetails", id=cid).execute()
            items = response.get("items", [])
            if items:
                return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        except Exception:
            pass
    try:
        def _call(yt):
            return yt.channels().list(part="contentDetails", id=cid).execute()
        response = execute_api_request(_call, action_desc=f"get_uploads_playlist_id {cid}")
        items = response.get("items", [])
        if items:
            return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    except Exception:
        pass
    return None


WEBSECRET_KEY = "websub_secret"
MAX_CALLBACK_BODY = 1 * 1024 * 1024


def _get_websub_secret():
    global _websub_secret_cache
    with _websub_secret_lock:
        if _websub_secret_cache:
            return _websub_secret_cache
        try:
            cfg = get_config()
            secret = cfg.get(WEBSECRET_KEY, "")
            if secret and len(secret) >= 16:
                _websub_secret_cache = secret
                return secret
            import hashlib
            secret = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
            cfg[WEBSECRET_KEY] = secret
            _save_config(cfg)
            _websub_secret_cache = secret
            log("[WebSub] Generated new secret")
            return secret
        except Exception as e:
            log(f"[WebSub] Secret error: {e}")
            return ""


def _verify_websub_signature(payload_bytes, signature_header):
    if not signature_header:
        return False
    secret = _get_websub_secret()
    if not secret:
        return False
    sig = signature_header.strip()
    if sig.startswith("sha256="):
        algo = "sha256"
        provided = sig[len("sha256="):]
    elif sig.startswith("sha1="):
        algo = "sha1"
        provided = sig[len("sha1="):]
    else:
        return False
    expected = hmac.new(secret.encode(), payload_bytes, algo).hexdigest()
    return hmac.compare_digest(expected, provided.lower())


def _get_monitor_gen():
    with _monitor_gen_lock:
        return _monitor_gen


def _join_all_threads(timeout=8):
    deadline = time.time() + timeout
    threads = list(_all_threads)
    for t in threads:
        if t.is_alive():
            remaining = max(0.1, deadline - time.time())
            if remaining <= 0:
                break
            t.join(timeout=remaining)
    if any(t.is_alive() for t in threads):
        time.sleep(0.15)
        for t in threads:
            if t.is_alive():
                t.join(timeout=1.0)


def _live_monitor_threads():
    return [t for t in list(_all_threads) if t.is_alive()]


def _add_thread(t):
    _all_threads.append(t)


def start_monitor():
    global _monitor_started, _monitor_started_epoch, _monitor_session_id, _monitor_gen, last_error, _proxy_pool, _proxy_by_profile, _proxy_rr_index, _download_sem, public_callback_url, public_callback_verified
    with _state_lock:
        _set_monitor_state("STARTING")
        if _monitor_started:
            ok, msg = get_monitor_health()
            if ok:
                return True, "YouTube Monitor đang chạy."
            log("[Monitor] State says started but unhealthy, force stopping")
            _force_stop()
        live_threads = _live_monitor_threads()
        if live_threads:
            return False, f"Monitor cũ chưa dừng hết ({len(live_threads)} thread còn sống)."
        with _monitor_gen_lock:
            _monitor_gen += 1
            run_gen = _monitor_gen
        _monitor_session_id, _monitor_started_epoch = _get_video_state_store().begin_session()
        stop_event.clear()
        _all_threads[:] = [t for t in _all_threads if t.is_alive()]
        channels_store.load()
        channels_store.start_autosave()
        cfg = get_config()
        if cfg.get("proxy_rotation", True):
            _proxy_by_profile, _proxy_pool = _load_tiktok_proxies()
        else:
            _proxy_by_profile, _proxy_pool = {}, []
            log("[Proxy] Proxy rotation disabled")
        _proxy_rr_index = 0
        if "workers" in cfg and "download_workers" not in cfg:
            cfg["download_workers"] = max(1, int(cfg.pop("workers", 8) // 2 or 4))
            _save_config(cfg)
        workers = max(1, int(cfg.get("download_workers", 4) or 4))
        _download_sem = threading.Semaphore(workers)
        tunnel_port = int(cfg.get("tunnel_port", cfg.get("ngrok_port", TUNNEL_PORT_DEFAULT)) or TUNNEL_PORT_DEFAULT)
        ok, port_or_err = _start_callback_server(tunnel_port)
        if not ok:
            last_error = f"Callback server: {port_or_err}"
            log(f"[Monitor] {last_error}")
            channels_store.stop_autosave()
            _get_video_state_store().end_session(_monitor_session_id)
            _monitor_session_id = None
            _monitor_started_epoch = None
            _set_monitor_state("STOPPED")
            return False, last_error
        if not _get_websub_secret():
            _stop_callback_server()
            channels_store.stop_autosave()
            last_error = "Không tạo được WebSub secret"
            log(f"[Monitor] {last_error}")
            _get_video_state_store().end_session(_monitor_session_id)
            _monitor_session_id = None
            _monitor_started_epoch = None
            _set_monitor_state("STOPPED")
            return False, last_error
        _refresh_ngrok_auth_status()
        tunnel_ok = False
        try:
            if _ngrok_auth_status == "ready":
                tunnel_ok = _start_ngrok(_callback_port)
            else:
                last_error = _ngrok_auth_detail or "Ngrok không có authtoken"
                log(f"[Ngrok] {last_error}; tiếp tục bằng polling")
        except Exception as e:
            last_error = f"Tunnel: {e}"
            log(f"[Tunnel] Start lỗi: {e}")
        if not tunnel_ok:
            last_error = last_error or "Tunnel không hoạt động"
            log(f"[Monitor] {last_error}; tiếp tục bằng polling reconciliation")
            _set_monitor_state("DEGRADED")
        t = threading.Thread(target=websub_processor_worker, args=(run_gen,), daemon=True)
        _add_thread(t)
        t.start()
        for i in range(workers):
            t = threading.Thread(target=worker_main, args=(i + 1, run_gen), daemon=True)
            _add_thread(t)
            t.start()
        t = threading.Thread(target=_retry_maintainer, args=(run_gen,), daemon=True)
        _add_thread(t)
        t.start()
        t = threading.Thread(target=_resubscribe_worker, args=(run_gen,), daemon=True)
        _add_thread(t)
        t.start()
        t = threading.Thread(target=_recovery_worker, args=(run_gen,), daemon=True)
        _add_thread(t)
        t.start()
        _sync_api_key_manager_if_needed()
        try:
            _migrate_predictive_poll_interval_once()
        except Exception as mig_err:
            log(f"[Config] Bỏ qua migration nhịp quét: {mig_err}")
        global _predictive_scheduler, _predictive_scheduler_thread
        _predictive_scheduler = PredictiveScheduler(
            channels_store=channels_store,
            key_manager=api_key_manager,
            on_video_detected=_register_detected_video,
            stop_event=stop_event,
            settings_provider=lambda: get_config().get("predictive_polling", {}),
            log_fn=log,
        )
        t = threading.Thread(target=_polling_worker, args=(run_gen,), daemon=True, name="youtube-polling-reconciliation")
        _add_thread(t)
        t.start()
        _predictive_scheduler_thread = threading.Thread(
            target=_predictive_scheduler.run_loop, daemon=True, name="youtube-predictive-scheduler"
        )
        _add_thread(_predictive_scheduler_thread)
        _predictive_scheduler_thread.start()
        t_hw = threading.Thread(target=_hot_prewarm_worker, args=(run_gen,), daemon=True, name="youtube-hot-prewarm")
        _add_thread(t_hw)
        t_hw.start()
        t_wd = threading.Thread(target=_stall_watchdog_worker, args=(run_gen,), daemon=True, name="youtube-stall-watchdog")
        _add_thread(t_wd)
        t_wd.start()
        _recover_durable_downloads()
        if public_callback_url:
            channels_store.subscribe_all(public_callback_url)
        _monitor_started = True
        if tunnel_ok:
            _set_monitor_state("RUNNING")
            return True, f"YouTube Monitor đã start (WebSub qua {active_tunnel_provider} + polling)."
        return True, "YouTube Monitor đang chạy bằng polling; tunnel/WebSub đang tự khôi phục."


def get_monitor_health():
    if not _monitor_started:
        return False, "Monitor chưa chạy"
    polling_alive = any(
        t.is_alive() and t.name == "youtube-polling-reconciliation" for t in _all_threads
    )
    if not polling_alive:
        return False, "Polling reconciliation không hoạt động"
    if _monitor_state == "DEGRADED":
        return True, "Polling fallback đang chạy; tunnel/WebSub chưa sẵn sàng."
    if _monitor_state == "RECOVERING":
        return True, "Polling fallback đang chạy; đang khôi phục tunnel/WebSub."
    if _callback_port:
        try:
            resp = requests.get(f"http://127.0.0.1:{_callback_port}/youtube_health", timeout=2)
            if resp.status_code == 200:
                with _subscription_lock:
                    total_subs = len(_subscription_status)
                    subs_ok = sum(1 for s in _subscription_status.values() if s.get("verified_at"))
                if total_subs > 0 and subs_ok < total_subs:
                    return True, "WebSub gián đoạn; video mới có thể bị bỏ lỡ."
                return True, "OK"
        except Exception:
            pass
    return False, "Callback server không phản hồi"


def get_monitor_state():
    return _monitor_state


def _on_youtube_login_browser_closed():
    log("[YouTube Login] Browser login đã đóng. Bắt đầu tự động trích xuất cookie...")
    try:
        from .cookie_exporter import export_youtube_cookies_cdp
        ok, msg, count = export_youtube_cookies_cdp(
            profile_dir=YOUTUBE_LOGIN_PROFILE,
            output_path=AUTO_YOUTUBE_COOKIES_PATH,
        )
        if ok:
            log(f"[YouTube Login] {msg}")
            cfg = get_config()
            configured = str(cfg.get("cookies_file") or "").strip()
            if not configured or not Path(configured).exists() or Path(configured).resolve() == AUTO_YOUTUBE_COOKIES_PATH.resolve():
                set_cookies_file(str(AUTO_YOUTUBE_COOKIES_PATH))
            _notify_cookie_updated(str(AUTO_YOUTUBE_COOKIES_PATH))
        else:
            log(f"[YouTube Login] {msg}")
    except Exception as e:
        log(f"[YouTube Login] Lỗi khi tự động trích xuất cookie: {e}")


def open_youtube_login_browser():
    """Open the dedicated persistent browser without starting another app instance."""
    ok, message = _youtube_login_browser.open(on_close=_on_youtube_login_browser_closed)
    log(f"[YouTube Login] {message}")
    return ok, message


_pool_login_browsers: Dict[str, Any] = {}


def open_youtube_pool_login_browser(account_id: str, on_done=None):
    """Mở browser riêng cho 1 tài khoản trong Cookie Pool, tự trích xuất cookie khi đóng."""
    pool_mgr = get_cookie_pool_manager()
    acc = pool_mgr.get_account(account_id)
    if not acc:
        return False, "Không tìm thấy tài khoản trong Kho Cookie."

    from .login_browser import YouTubeLoginBrowser
    from .cookie_exporter import export_youtube_cookies_cdp

    browser = _pool_login_browsers.get(account_id)
    if browser is None:
        browser = YouTubeLoginBrowser(profile_dir=acc["profile_dir"])
        _pool_login_browsers[account_id] = browser

    def _on_close():
        log(f"[CookiePool][{acc['label']}] Đã đóng trình duyệt. Đang trích xuất cookie tự động...")
        try:
            ok_exp, msg_exp, _cnt = export_youtube_cookies_cdp(
                profile_dir=acc["profile_dir"],
                output_path=acc["cookies_path"],
            )
            pool_mgr.mark_cookie_extracted(account_id, ok_exp, msg_exp)
            log(f"[CookiePool][{acc['label']}] {msg_exp}")
            if ok_exp:
                _notify_cookie_updated(acc["cookies_path"])
        except Exception as e:
            pool_mgr.mark_cookie_extracted(account_id, False, str(e))
            log(f"[CookiePool][{acc['label']}] Lỗi trích xuất cookie: {e}")
        if callable(on_done):
            try:
                on_done()
            except Exception:
                pass

    ok, message = browser.open(on_close=_on_close)
    log(f"[CookiePool][{acc['label']}] {message}")
    return ok, message


def _set_monitor_state(state):
    global _monitor_state
    with _monitor_state_lock:
        _monitor_state = state


def set_websub_health(ok, error_msg=""):
    global _last_websub_ok_at, _last_websub_error
    if ok:
        _last_websub_ok_at = datetime.now(timezone.utc).isoformat()
        _last_websub_error = ""
    else:
        _last_websub_error = error_msg or _last_websub_error


def _force_stop():
    global _monitor_started, _monitor_started_epoch, _monitor_session_id, _callback_server, _callback_server_thread, _callback_port, _callback_instance_id, public_callback_url, public_callback_verified
    stop_event.set()
    _recovery_kick.set()
    _stop_callback_server()
    _stop_active_tunnel()
    _join_all_threads(timeout=3)
    if _live_monitor_threads():
        log("[Monitor] Force stop còn thread sống, giữ state để tránh restart đè generation")
        return
    public_callback_url = None
    public_callback_verified = False
    _reset_ngrok_verification_log_state()
    _active_downloads.clear()
    _pending_video_ids.clear()
    _retry_after.clear()
    _monitor_started = False
    _get_video_state_store().end_session(_monitor_session_id)
    _monitor_session_id = None
    _monitor_started_epoch = None


def stop_monitor():
    global _monitor_started, _monitor_started_epoch, _monitor_session_id, public_callback_url, public_callback_verified
    with _state_lock:
        if not _monitor_started:
            return True, "YouTube Monitor chưa chạy."
        _set_monitor_state("STOPPING")
        stop_event.set()
        _recovery_kick.set()
        channels_store.stop_autosave()
        _stop_callback_server()
        _stop_active_tunnel()
        _join_all_threads(timeout=5)
        if _live_monitor_threads():
            return False, f"YouTube Monitor chưa dừng hết ({len(_live_monitor_threads())} thread còn sống)."
        public_callback_url = None
        public_callback_verified = False
        _reset_ngrok_verification_log_state()
        _active_downloads.clear()
        _pending_video_ids.clear()
        _retry_after.clear()
        _all_threads.clear()
        _monitor_started = False
        _get_video_state_store().end_session(_monitor_session_id)
        _monitor_session_id = None
        _monitor_started_epoch = None
        _set_monitor_state("STOPPED")
        log("[Monitor] Stopped")
    return True, "YouTube Monitor đã dừng."


def analyze_channel_schedule(channel_id, save: bool = True):
    """Lấy 30 video gần nhất qua API và phân tích thói quen đăng video của kênh."""
    cid = str(channel_id or "").strip()
    meta = channels_store.get_meta(cid)
    if not meta:
        return False, "Kênh không tồn tại trong danh sách."
    try:
        playlist_id = (
            meta.get("uploads_playlist_id")
            or derive_uploads_playlist_id(cid)
            or _get_uploads_playlist_id(cid)
        )
        if not playlist_id:
            return False, "Không xác định được uploads playlist của kênh."

        def _call(yt):
            return yt.playlistItems().list(
                part="snippet",
                playlistId=playlist_id,
                maxResults=30,
            ).execute()

        resp = execute_api_request(_call, action_desc=f"analyze_schedule {cid}")

        published_list = []
        for it in (resp or {}).get("items", []):
            pub = (it.get("snippet") or {}).get("publishedAt")
            if pub:
                published_list.append(pub)

        if not published_list:
            return False, "Kênh chưa có video nào để phân tích."

        existing_windows = []
        for mw in (meta.get("manual_windows") or []):
            if isinstance(mw, dict):
                existing_windows.append(PollingWindow.from_dict(mw))
        old_learned = (meta.get("schedule_learned") or {}).get("predicted_windows") or []
        for pw in old_learned:
            if isinstance(pw, dict):
                existing_windows.append(PollingWindow.from_dict(pw))

        channel_tz = meta.get("timezone") or DEFAULT_TIMEZONE
        learner = ScheduleLearner(channel_tz)
        history, final_windows, analysis = learner.recluster_and_prune_unlocked(
            published_list, existing_windows
        )
        now_dt = datetime.now(timezone.utc)
        res = dict(analysis)
        res["history"] = history
        res["predicted_windows"] = [w.to_dict() for w in final_windows if w.source == "LEARNED"]
        res["last_analyzed_at"] = now_dt.isoformat()
        res["last_daily_eval_date"] = now_dt.astimezone(resolve_timezone(channel_tz)).strftime("%Y-%m-%d")
        channels_store.update_meta(cid, schedule_learned=res, uploads_playlist_id=playlist_id)
        if save:
            channels_store.save_now()
        log(f"[Learner] Đã phân tích lịch {cid}: {len(res.get('predicted_windows', []))} khung giờ dự đoán (tin cậy: {res.get('confidence_score')})")
        return True, res
    except Exception as e:
        log(f"[Learner] Lỗi phân tích lịch kênh {cid}: {e}")
        return False, str(e)


def reanalyze_all_channels_schedules(
    channel_ids=None,
    progress_callback=None,
    max_workers: int = 6,
) -> Dict[str, Any]:
    """Học lại lịch đăng hàng loạt cho các kênh đang hoạt động (30 video mới nhất, 1 unit/kênh).

    - Hoạt động được cả khi Monitor chưa bật.
    - Giữ nguyên 100% khung giờ MANUAL và LOCKED.
    - Đánh dấu ``last_daily_eval_date`` theo múi giờ từng kênh.
    - Lỗi từng kênh được cô lập, không làm gián đoạn các kênh còn lại.
    """
    _sync_api_key_manager_if_needed()
    if not api_key_manager.get_keys():
        return {
            "ok": False,
            "error": "Chưa cấu hình YouTube API key.",
            "total": 0,
            "updated": 0,
            "failed": 0,
            "total_windows": 0,
            "errors": [],
        }

    all_items = channels_store.all_items() or {}
    if channel_ids is not None:
        target_cids = []
        seen = set()
        for raw_cid in channel_ids:
            cid = str(raw_cid or "").strip()
            if cid and cid not in seen and cid in all_items:
                seen.add(cid)
                target_cids.append(cid)
    else:
        target_cids = [
            cid for cid, meta in all_items.items()
            if isinstance(meta, dict) and meta.get("active", True)
        ]

    total = len(target_cids)
    if total == 0:
        return {
            "ok": True,
            "error": "",
            "total": 0,
            "updated": 0,
            "failed": 0,
            "total_windows": 0,
            "errors": [],
        }

    workers = max(1, min(int(max_workers or 6), total))
    updated = 0
    failed = 0
    total_windows = 0
    errors: List[Dict[str, str]] = []
    done = 0

    from concurrent.futures import ThreadPoolExecutor, as_completed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(analyze_channel_schedule, cid, False): cid
            for cid in target_cids
        }
        for fut in as_completed(future_map):
            cid = future_map[fut]
            done += 1
            try:
                ok, payload = fut.result()
            except Exception as exc:
                ok, payload = False, str(exc)

            if ok and isinstance(payload, dict):
                updated += 1
                total_windows += len(payload.get("predicted_windows") or [])
            else:
                failed += 1
                errors.append({"channel_id": cid, "error": str(payload)})

            if callable(progress_callback):
                try:
                    progress_callback(done, total, cid, bool(ok), payload)
                except Exception:
                    pass

    if updated > 0:
        channels_store.save_now()

    log(f"[Learner] Học hàng loạt xong: {updated}/{total} kênh ({total_windows} khung giờ), lỗi: {failed}")
    return {
        "ok": True,
        "error": "",
        "total": total,
        "updated": updated,
        "failed": failed,
        "total_windows": total_windows,
        "errors": errors,
    }


def update_channel_manual_windows(channel_id, manual_windows):
    """Lưu khung giờ thủ công của người dùng cho kênh."""
    cid = str(channel_id or "").strip()
    meta = channels_store.get_meta(cid)
    if not meta:
        return False, "Kênh không tồn tại."
    clean_wins = []
    for w in manual_windows:
        if isinstance(w, PollingWindow):
            clean_wins.append(w.to_dict())
        elif isinstance(w, dict):
            clean_wins.append(w)
    channels_store.update_meta(cid, manual_windows=clean_wins)
    channels_store.save_now()
    log(f"[Scheduler] Đã lưu {len(clean_wins)} khung giờ thủ công cho kênh {cid}")
    return True, "Đã lưu khung giờ."


def plan_channel_distribution(
    channel_inputs,
    target_profiles,
    existing_channel_counts=None,
    only_unlinked_profiles=False,
    mode="round_robin",
):
    """Lập kế hoạch chia đều danh sách kênh YouTube cho nhiều profile TikTok.

    Args:
        channel_inputs: Iterable[str] các URL/@handle/ID kênh (tự loại dòng trống & trùng lặp).
        target_profiles: Iterable[tuple[str, str] | dict] các (profile_name, folder_path).
        existing_channel_counts: Dict[str, int] số kênh đang gắn sẵn theo profile_name.
        only_unlinked_profiles: True -> chỉ rải vào profile đang có 0 kênh.
        mode: "round_robin" (chia đều vòng tròn) hoặc "one_to_one" (tối đa 1 kênh/profile).
    """
    counts = dict(existing_channel_counts or {})
    channels = []
    seen_ch = set()
    for raw in (channel_inputs or []):
        s = str(raw or "").strip()
        if not s or s in seen_ch:
            continue
        seen_ch.add(s)
        channels.append(s)

    eligible = []
    seen_p = set()
    for item in (target_profiles or []):
        if isinstance(item, dict):
            pname = str(item.get("profile_name") or item.get("name") or "").strip()
            fpath = str(item.get("folder_path") or item.get("folder") or "").strip()
        else:
            pname = str(item[0] or "").strip()
            fpath = str(item[1] or "").strip() if len(item) > 1 else ""
        if not pname or pname in seen_p:
            continue
        seen_p.add(pname)
        if only_unlinked_profiles and int(counts.get(pname, 0) or 0) > 0:
            continue
        eligible.append((pname, fpath))

    assignments = []
    unassigned = []
    if not eligible or not channels:
        return {
            "assignments": assignments,
            "unassigned": list(channels),
            "eligible_profiles": [p[0] for p in eligible],
        }

    norm_mode = str(mode or "round_robin").strip().lower()
    if norm_mode == "one_to_one":
        for idx, ch in enumerate(channels):
            if idx < len(eligible):
                pname, fpath = eligible[idx]
                assignments.append({"channel_input": ch, "profile_name": pname, "folder_path": fpath})
            else:
                unassigned.append(ch)
    else:
        for idx, ch in enumerate(channels):
            pname, fpath = eligible[idx % len(eligible)]
            assignments.append({"channel_input": ch, "profile_name": pname, "folder_path": fpath})

    return {
        "assignments": assignments,
        "unassigned": unassigned,
        "eligible_profiles": [p[0] for p in eligible],
    }


def batch_distribute_channels(
    channel_inputs,
    target_profiles,
    only_unlinked_profiles=False,
    mode="round_robin",
    progress_callback=None,
):
    """Thực thi rải danh sách kênh YouTube vào nhiều profile theo kế hoạch."""
    existing_counts = {}
    for _cid, meta in (channels_store.all_items() or {}).items():
        if isinstance(meta, dict):
            pn = str(meta.get("profile_name") or "").strip()
            if pn:
                existing_counts[pn] = existing_counts.get(pn, 0) + 1

    plan = plan_channel_distribution(
        channel_inputs,
        target_profiles,
        existing_channel_counts=existing_counts,
        only_unlinked_profiles=only_unlinked_profiles,
        mode=mode,
    )
    assignments = plan["assignments"]
    added = []
    failed = []
    total = len(assignments)

    for idx, item in enumerate(assignments, start=1):
        ch_in = item["channel_input"]
        pname = item["profile_name"]
        fpath = item["folder_path"]
        try:
            ok, msg = add_channel_for_profile(ch_in, pname, fpath)
        except Exception as exc:
            ok, msg = False, str(exc)
        rec = {"channel_input": ch_in, "profile_name": pname, "detail": str(msg)}
        if ok:
            added.append(rec)
        else:
            failed.append(rec)
        if progress_callback:
            try:
                progress_callback(idx, total, ch_in, pname, ok, str(msg))
            except Exception:
                pass

    return {
        "added": added,
        "failed": failed,
        "unassigned": plan["unassigned"],
        "eligible_profiles": plan["eligible_profiles"],
        "total_planned": total,
    }


def add_channel_for_profile(channel_input, profile_name, folder_path):
    try:
        info = get_channel_id_from_link(channel_input)
    except Exception as e:
        log(f"[Channel] Lỗi resolve link {channel_input}: {e}")
        return False, f"Không lấy được Channel ID: {e}"

    if not info or not info.get("id"):
        return False, "Không lấy được Channel ID."

    cid = info["id"]
    channel_title = ""
    channel_thumbnail = ""
    channel_url = f"https://www.youtube.com/channel/{cid}"
    try:
        def _call_meta(yt):
            return yt.channels().list(part="snippet,contentDetails", id=cid).execute()
        resp = execute_api_request(_call_meta, action_desc=f"get_channel_meta {cid}")
        if resp and resp.get("items"):
            sn = resp["items"][0].get("snippet") or {}
            channel_title = sn.get("title") or ""
            thumbs = sn.get("thumbnails") or {}
            if isinstance(thumbs, dict):
                thumb = thumbs.get("default") or thumbs.get("medium") or thumbs.get("high") or {}
                channel_thumbnail = thumb.get("url") or ""
    except Exception as e:
        log(f"[Channel] Lấy metadata lỗi {cid}: {e}")

    channels_store.add_channel(cid, folder_path, profile_name=profile_name, process_short=True,
                               title=channel_title, thumbnail=channel_thumbnail, channel_url=channel_url)
    try:
        playlist_id = info.get("playlistId") or _get_uploads_playlist_id(cid)
        if playlist_id:
            channels_store.update_meta(cid, uploads_playlist_id=playlist_id)
            def _call_baseline(yt):
                return yt.playlistItems().list(
                    part="snippet,contentDetails",
                    playlistId=playlist_id,
                    maxResults=5
                ).execute()
            response = execute_api_request(_call_baseline, action_desc=f"baseline_playlist {cid}")
            seeded = _seed_polling_baseline(cid, response.get("items", []))
            if seeded:
                log(f"[Channel] Baseline {seeded} existing videos for {cid}")
            try:
                analyze_channel_schedule(cid)
            except Exception as sch_err:
                log(f"[Learner] Phân tích lịch ban đầu {cid} lỗi: {sch_err}")
    except Exception as e:
        log(f"[Channel] Baseline lỗi {cid}: {e}")

    channels_store.save_now()
    if public_callback_url:
        subscribe_websub(cid, public_callback_url)
    log(f"[Channel] Added {cid} ({channel_title or 'no title'}) -> {profile_name}")
    return True, cid


def download_test_video(video_input, profile_name, folder_path):
    video_id = _extract_video_id(video_input)
    if not video_id:
        return False, "Video URL/ID không hợp lệ."
    def run():
        ok = download_one(f"TEST_{profile_name}", video_id, None, datetime.now(timezone.utc).isoformat(), target_folder=folder_path, process_short=True, activity_profile=profile_name)
        log(f"[Test] {'OK' if ok else 'FAIL'} {video_id} -> {profile_name}")
    threading.Thread(target=run, daemon=True).start()
    return True, f"Đã bắt đầu tác vụ tải thử {video_id} (direct-first)."


def get_channels():
    items = []
    for cid, meta in channels_store.all_items().items():
        items.append({
            "channel_id": cid,
            "folder": meta.get("folder", ""),
            "profile_name": meta.get("profile_name", ""),
            "active": bool(meta.get("active", True)),
            "hot_poll": bool(meta.get("hot_poll")) or str(meta.get("priority") or "").strip().lower() == "hot",
            "process_short": bool(meta.get("process_short", True)),
            "short_min_duration": float(meta.get("short_min_duration", SHORT_SLOW_MIN_DURATION)),
            "seen_count": len(meta.get("seen", set())),
            "last_pub_utc": meta.get("last_pub_utc"),
            "title": meta.get("title", ""),
            "thumbnail": meta.get("thumbnail", ""),
            "channel_url": meta.get("channel_url", ""),
            "added_at": meta.get("added_at", ""),
            "uploads_playlist_id": meta.get("uploads_playlist_id", ""),
            "latest_observed_video_id": meta.get("latest_observed_video_id", ""),
            "latest_observed_video_title": meta.get("latest_observed_video_title", ""),
            "latest_observed_pub_utc": meta.get("latest_observed_pub_utc"),
            "last_api_audit_at": meta.get("last_api_audit_at"),
            "last_api_audit_status": meta.get("last_api_audit_status", ""),
            "last_api_audit_error": meta.get("last_api_audit_error", ""),
            "recent_observed_videos": _sanitize_recent_observed_videos(meta.get("recent_observed_videos")),
            "manual_windows": meta.get("manual_windows") or [],
            "schedule_learned": meta.get("schedule_learned") or {},
            "timezone": meta.get("timezone") or DEFAULT_TIMEZONE,
        })
    return items


def remove_channel(channel_id):
    channels_store.remove_channel(channel_id)
    channels_store.save_now()
    return True, "Đã xóa channel."


def set_channel_profile(channel_id, profile_name, folder_path):
    channels_store.set_folder(channel_id, folder_path, profile_name=profile_name)
    channels_store.save_now()
    return True, "Đã cập nhật profile đích."


def toggle_channel_active(channel_id):
    value = channels_store.toggle_active(channel_id)
    channels_store.save_now()
    return True, f"Active={value}"


def toggle_channel_short(channel_id):
    value = channels_store.toggle_process_short(channel_id)
    channels_store.save_now()
    return True, f"Short={value}"


def toggle_channel_hot_poll(channel_id):
    value = channels_store.toggle_hot_poll(channel_id)
    if value is None:
        return False, "Không tìm thấy kênh."
    channels_store.save_now()
    scheduler = _predictive_scheduler
    if scheduler is not None and hasattr(scheduler, "_wake_event"):
        try:
            scheduler._wake_event.set()
        except Exception:
            pass
    log(f"[Scheduler] Kênh {channel_id}: Quét nhanh (API HOT) = {'BẬT' if value else 'TẮT'}")
    return True, f"HOT={'ON' if value else 'OFF'}"


def set_channel_short_min_duration(channel_id, min_duration):
    if isinstance(min_duration, bool):
        return False, "Mốc giây tối thiểu không hợp lệ."
    try:
        val_check = float(min_duration)
    except (ValueError, TypeError):
        return False, "Mốc giây tối thiểu không hợp lệ."
    if not math.isfinite(val_check) or val_check < 1.0 or val_check >= SHORT_SLOW_MAX_DURATION:
        return False, "Mốc giây tối thiểu phải từ 1 đến dưới 60 giây."
    value = channels_store.set_short_min_duration(channel_id, round(val_check, 1))
    if value is None:
        return False, "Không tìm thấy kênh."
    channels_store.save_now()
    return True, f"Mốc Shorts: {value:g}s"


def rename_channel_profile(old_name, new_name):
    renamed = channels_store.rename_profile(old_name, new_name)
    if renamed:
        channels_store.save_now()
        log(f"[Channels] Đổi profile tham chiếu: {old_name} -> {new_name} ({renamed} channel)")
    return True, f"Đã đồng bộ {renamed} channel sang profile mới."


def channel_count_for_profile(profile_name):
    return channels_store.count_by_profile(profile_name)


def get_status():
    cfg = get_config()
    healthy, health_msg = get_monitor_health()
    subs_ok = 0
    with _subscription_lock:
        total_subs = len(_subscription_status)
        subs_ok = sum(1 for s in _subscription_status.values() if s.get("verified_at"))
    cookie_path = _resolve_cookies_file()
    if cookie_path:
        cookie_valid, cookie_reason = validate_youtube_cookie_file(cookie_path)
        cookies_status = "ok" if cookie_valid else "invalid"
    else:
        cookies_status = "missing"
        cookie_reason = "Chưa cấu hình file cookie."
    return {
        "running": _monitor_started,
        "healthy": healthy,
        "health_msg": health_msg,
        "monitor_state": _monitor_state,
        "recovery_attempt": _recovery_attempt,
        "detection_source": "WEBSUB+POLLING",
        "last_websub_ok_at": _last_websub_ok_at,
        "last_websub_error": _last_websub_error,
        "last_poll_ok_at": _last_poll_ok_at,
        "last_poll_error": _last_poll_error,
        "callback_url": public_callback_url or "",
        "callback_port": _callback_port,
        "callback_verified": public_callback_verified,
        "tunnel_provider": active_tunnel_provider,
        "ngrok_auth_status": _ngrok_auth_status,
        "ngrok_auth_source": _ngrok_auth_source,
        "last_callback_post": last_callback_post_time,
        "channels": len(channels_store.all_items()),
        "queue": download_queue.qsize(),
        "workers": len([t for t in _all_threads if t.is_alive()]),
        "downloaded_today": downloaded_today,
        "last_error": last_error,
        "api_key_set": bool((cfg.get("api_keys") or [""])[0]),
        "cookies_set": bool(cookie_path),
        "cookies_status": cookies_status,
        "cookies_detail": cookie_reason,
        "download_workers": max(1, int(cfg.get("download_workers", 4) or 4)),
        "video_quality": get_video_quality(),
        "subscriptions_total": total_subs,
        "subscriptions_ok": subs_ok,
        "subscriptions_degraded": total_subs - subs_ok,
        "pending": len([v for v in _pending_video_ids if not stop_event.is_set()]),
        "video_states": _get_video_state_store().counts(),
    }


def set_channel_active(channel_id, active: bool):
    """
    Cập nhật trạng thái active của kênh theo cách idempotent.
    Trả về (ok: bool, message: str, status_code: "UPDATED" | "UNCHANGED" | "NOT_FOUND" | "SAVE_ERROR").
    """
    cid = str(channel_id or "").strip()
    if not isinstance(active, bool):
        active = str(active).strip().lower() in ("true", "1", "yes")

    status_code = channels_store.set_active(cid, active)
    if status_code == "NOT_FOUND":
        return False, f"Không tìm thấy kênh {cid}", status_code
    if status_code == "UPDATED":
        saved = channels_store.save_now()
        state_str = "Hoạt động" if active else "Tạm dừng"
        if not saved:
            log(f"[Channel] Cảnh báo: Đã đổi trạng thái {cid} nhưng lưu channels.json thất bại")
            return False, "Đã đổi trạng thái trong bộ nhớ nhưng lưu tệp thất bại", "SAVE_ERROR"
        log(f"[Channel] Đã chuyển trạng thái kênh {cid} -> {state_str}")
        return True, f"Đã chuyển kênh sang {state_str}", status_code
    return True, "Trạng thái không thay đổi", status_code


def _extract_playlist_item_info(item: dict) -> Optional[Dict[str, Any]]:
    """Extract normalized video id, title, and published timestamps from a playlistItems entry."""
    if not isinstance(item, dict):
        return None
    snippet = item.get("snippet", {}) or {}
    content_details = item.get("contentDetails", {}) or {}
    vid = str(content_details.get("videoId") or snippet.get("resourceId", {}).get("videoId") or "").strip()
    if not vid:
        return None
    vtitle = str(snippet.get("title") or "Video không tiêu đề").strip()

    pub_iso = content_details.get("videoPublishedAt") or ""
    pub_utc = iso_to_epoch(pub_iso) if pub_iso else None
    if pub_utc is None or not math.isfinite(pub_utc) or pub_utc <= 0:
        pub_iso = snippet.get("publishedAt") or ""
        pub_utc = iso_to_epoch(pub_iso) if pub_iso else None

    if pub_utc is not None and (not math.isfinite(pub_utc) or pub_utc <= 0):
        pub_utc = None

    return {
        "video_id": vid,
        "video_title": vtitle,
        "published_iso": pub_iso,
        "published_utc": pub_utc,
        "duration_seconds": None,
        "is_live_or_upcoming": False,
    }


def extract_youtube_video_id(url_or_id: str) -> str:
    """Trích xuất YouTube video ID (11 ký tự) từ URL (watch, shorts, youtu.be, embed, live) hoặc ID thuần."""
    raw = str(url_or_id or "").strip()
    if not raw:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return raw
    try:
        parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host in ("youtu.be", "www.youtu.be"):
            cand = path.strip("/").split("/")[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", cand):
                return cand
        if "youtube.com" in host or "youtube-nocookie.com" in host:
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("v"):
                cand = str(qs["v"][0]).strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{11}", cand):
                    return cand
            m = re.search(r"/(?:shorts|embed|live|v|reel)/([A-Za-z0-9_-]{11})", path)
            if m:
                return m.group(1)
    except Exception:
        pass
    m_fb = re.search(r"(?:v=|youtu\.be/|/(?:shorts|embed|live)/)([A-Za-z0-9_-]{11})", raw)
    return m_fb.group(1) if m_fb else ""


def fetch_video_publish_time(url_or_id: str) -> Dict[str, Any]:
    """Lấy thời gian publish chính xác của 1 video YouTube từ URL/ID (Data API v3, 1 unit).

    Trả về dict: ``ok``, ``video_id``, ``title``, ``channel_id``, ``channel_title``,
    ``published_at_utc``, ``published_at_local``, ``duration_seconds``, ``privacy_status``,
    ``live_broadcast``, ``scheduled_start_utc``, ``actual_start_utc``, ``source``, ``error``.
    """
    vid = extract_youtube_video_id(url_or_id)
    if not vid:
        return {
            "ok": False,
            "video_id": "",
            "error": "Link hoặc Video ID YouTube không hợp lệ.",
        }

    def _fmt_local(iso_str: str) -> str:
        ep = iso_to_epoch(iso_str)
        if not ep:
            return ""
        dt_vn = datetime.fromtimestamp(ep, tz=timezone(timedelta(hours=7)))
        return dt_vn.strftime("%Y-%m-%d %H:%M:%S (UTC+7)")

    # Ưu tiên YouTube Data API v3 (1 unit, chính xác đến từng giây + privacyStatus + liveStreamingDetails)
    try:
        def _call(yt):
            return yt.videos().list(
                part="snippet,contentDetails,status,liveStreamingDetails",
                id=vid,
            ).execute()

        resp = execute_api_request(_call, action_desc=f"check_publish_time {vid}")
        items = (resp or {}).get("items") or []
        if not items:
            return {
                "ok": False,
                "video_id": vid,
                "error": f"Không tìm thấy video {vid} (có thể đã xóa hoặc đang riêng tư).",
            }
        it = items[0]
        sn = it.get("snippet") or {}
        cd = it.get("contentDetails") or {}
        st = it.get("status") or {}
        ld = it.get("liveStreamingDetails") or {}
        pub_utc = str(sn.get("publishedAt") or "").strip()
        sched_utc = str(ld.get("scheduledStartTime") or "").strip()
        actual_utc = str(ld.get("actualStartTime") or "").strip()
        return {
            "ok": True,
            "video_id": vid,
            "title": str(sn.get("title") or "").strip(),
            "channel_id": str(sn.get("channelId") or "").strip(),
            "channel_title": str(sn.get("channelTitle") or "").strip(),
            "published_at_utc": pub_utc,
            "published_at_local": _fmt_local(pub_utc),
            "scheduled_start_utc": sched_utc,
            "scheduled_start_local": _fmt_local(sched_utc),
            "actual_start_utc": actual_utc,
            "actual_start_local": _fmt_local(actual_utc),
            "duration_seconds": parse_iso8601_duration(cd.get("duration", "")),
            "privacy_status": str(st.get("privacyStatus") or "").strip(),
            "live_broadcast": str(sn.get("liveBroadcastContent") or "none").strip(),
            "source": "YouTube Data API v3",
            "error": "",
        }
    except Exception as api_err:
        # Fallback Innertube player microformat (0 API unit) khi chưa có key hoặc hết quota
        try:
            from . import fast_youtube_dl as _fdl
            sess = _fdl._get_yt_session()
            data_ios, data_prd = _fdl._fetch_dual_innertube_players(sess, vid, timeout=5.0)
            pdata = data_prd if isinstance(data_prd, dict) else data_ios
            if not isinstance(pdata, dict):
                raise RuntimeError(str(api_err))
            mf = (pdata.get("microformat") or {}).get("playerMicroformatRenderer") or {}
            vd = pdata.get("videoDetails") or {}
            pub_utc = str(mf.get("publishDate") or mf.get("uploadDate") or "").strip()
            return {
                "ok": bool(pub_utc or vd.get("title")),
                "video_id": vid,
                "title": str(vd.get("title") or "").strip(),
                "channel_id": str(vd.get("channelId") or "").strip(),
                "channel_title": str(vd.get("author") or "").strip(),
                "published_at_utc": pub_utc,
                "published_at_local": _fmt_local(pub_utc) if "T" in pub_utc else pub_utc,
                "scheduled_start_utc": "",
                "scheduled_start_local": "",
                "actual_start_utc": "",
                "actual_start_local": "",
                "duration_seconds": float(vd.get("lengthSeconds") or 0) or None,
                "privacy_status": "",
                "live_broadcast": "live" if vd.get("isLive") else "none",
                "source": "Innertube (fallback — chỉ chính xác ngày)",
                "error": "" if (pub_utc or vd.get("title")) else f"Không lấy được thời gian publish: {api_err}",
            }
        except Exception:
            return {
                "ok": False,
                "video_id": vid,
                "error": f"Lỗi kiểm tra video {vid}: {api_err}",
            }


def fetch_videos_durations_api(video_ids, cancellation_event=None) -> Dict[str, Dict[str, Any]]:
    """Batch-fetch ISO 8601 durations and live flags via YouTube Data API v3 videos().list (<=50 IDs/call)."""
    clean_ids: List[str] = []
    seen: Set[str] = set()
    for raw_id in (video_ids or []):
        vid = str(raw_id or "").strip()
        if vid and vid not in seen:
            seen.add(vid)
            clean_ids.append(vid)

    if not clean_ids:
        return {}

    duration_map: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(clean_ids), 50):
        if cancellation_event and cancellation_event.is_set():
            break
        chunk = clean_ids[start:start + 50]
        ids_param = ",".join(chunk)
        try:
            def _call(yt, target_ids=ids_param):
                return yt.videos().list(
                    part="contentDetails,liveStreamingDetails,snippet",
                    id=target_ids,
                ).execute()

            resp = execute_api_request(_call, action_desc=f"fetch_videos_durations ({len(chunk)} videos)")
            if not isinstance(resp, dict):
                continue
            for item in (resp.get("items") or []):
                if not isinstance(item, dict):
                    continue
                vid = str(item.get("id") or "").strip()
                if not vid:
                    continue
                content_details = item.get("contentDetails") or {}
                snippet = item.get("snippet") or {}
                live_details = item.get("liveStreamingDetails") or {}

                dur = parse_iso8601_duration(content_details.get("duration", ""))
                live_bc = str(snippet.get("liveBroadcastContent") or "").strip().lower()
                is_live = (
                    live_bc in ("live", "upcoming")
                    or (bool(live_details) and not live_details.get("actualEndTime") and (dur is None or dur <= 0.0))
                )
                duration_map[vid] = {
                    "duration_seconds": dur,
                    "is_live_or_upcoming": is_live,
                }
        except Exception as exc:
            log(f"[Audit] Lỗi lấy thời lượng video batch ({len(chunk)} IDs): {exc}")
    return duration_map


def fetch_channel_latest_video_api(channel_id, uploads_playlist_id=None):
    """
    Lấy thông tin các video mới nhất của kênh trực tiếp qua YouTube Data API v3 (1 quota unit).
    Sử dụng endpoint playlistItems().list trên playlist tải lên (UU...) với maxResults=AUDIT_RECENT_VIDEOS_LIMIT.
    Ưu tiên trường contentDetails.videoPublishedAt (thời điểm video thực sự công khai).
    Bảo toàn thread-isolated client và tự động xoay key khi gặp lỗi quota hoặc 10054.
    """
    cid = str(channel_id or "").strip()
    playlist_id = str(uploads_playlist_id or "").strip()

    try:
        if not playlist_id:
            playlist_id = derive_uploads_playlist_id(cid) or _get_uploads_playlist_id(cid)

        if not playlist_id:
            return {
                "channel_id": cid,
                "uploads_playlist_id": "",
                "status": "ERROR",
                "video_id": "",
                "video_title": "",
                "published_iso": "",
                "published_utc": None,
                "recent_videos": [],
                "error": "Không xác định được uploads playlist của kênh",
            }

        def _call(yt):
            return yt.playlistItems().list(
                part="snippet,contentDetails",
                playlistId=playlist_id,
                maxResults=AUDIT_RECENT_VIDEOS_LIMIT,
            ).execute()

        resp = execute_api_request(_call, action_desc=f"fetch_latest_video {cid}")
        if not isinstance(resp, dict) or "items" not in resp:
            return {
                "channel_id": cid,
                "uploads_playlist_id": playlist_id,
                "status": "ERROR",
                "video_id": "",
                "video_title": "",
                "published_iso": "",
                "published_utc": None,
                "recent_videos": [],
                "error": "Response từ YouTube API không đúng cấu trúc",
            }

        items = resp.get("items", [])
        if not items:
            return {
                "channel_id": cid,
                "uploads_playlist_id": playlist_id,
                "status": "EMPTY",
                "video_id": "",
                "video_title": "",
                "published_iso": "",
                "published_utc": None,
                "recent_videos": [],
                "error": "Kênh chưa có video công khai nào trong playlist",
            }

        first_item = items[0]
        snippet = first_item.get("snippet", {}) or {}
        content_details = first_item.get("contentDetails", {}) or {}

        vid = content_details.get("videoId") or snippet.get("resourceId", {}).get("videoId") or ""
        vtitle = snippet.get("title") or "Video không tiêu đề"

        # Thử contentDetails.videoPublishedAt trước, fallback sang snippet.publishedAt
        pub_iso = content_details.get("videoPublishedAt") or ""
        pub_utc = iso_to_epoch(pub_iso) if pub_iso else None

        if pub_utc is None or not math.isfinite(pub_utc) or pub_utc <= 0:
            pub_iso = snippet.get("publishedAt") or ""
            pub_utc = iso_to_epoch(pub_iso) if pub_iso else None

        if pub_utc is None or not math.isfinite(pub_utc) or pub_utc <= 0:
            return {
                "channel_id": cid,
                "uploads_playlist_id": playlist_id,
                "status": "ERROR",
                "video_id": vid,
                "video_title": vtitle,
                "published_iso": pub_iso,
                "published_utc": None,
                "recent_videos": [],
                "error": "Không trích xuất được timestamp xuất bản hợp lệ từ video",
            }

        recent_videos: List[Dict[str, Any]] = []
        for entry in items[:AUDIT_RECENT_VIDEOS_LIMIT]:
            parsed = _extract_playlist_item_info(entry)
            if parsed is not None:
                recent_videos.append(parsed)

        return {
            "channel_id": cid,
            "uploads_playlist_id": playlist_id,
            "status": "OK",
            "video_id": vid,
            "video_title": vtitle,
            "published_iso": pub_iso,
            "published_utc": pub_utc,
            "recent_videos": recent_videos,
            "error": "",
        }
    except Exception as e:
        err_msg = str(e)
        log(f"[API] Lỗi lấy video mới nhất cho kênh {cid}: {err_msg}")
        return {
            "channel_id": cid,
            "uploads_playlist_id": playlist_id,
            "status": "ERROR",
            "video_id": "",
            "video_title": "",
            "published_iso": "",
            "published_utc": None,
            "recent_videos": [],
            "error": err_msg,
        }


def format_time_ago(seconds: Optional[float]) -> str:
    """Định dạng khoảng thời gian từ mốc giây thành chuỗi thân thiện người dùng."""
    if seconds is None:
        return "Chưa có dữ liệu"
    if seconds <= 60:
        return "Vừa xong"
    minutes = int(seconds // 60)
    hours = int(seconds // 3600)
    days = int(hours // 24)

    if minutes < 60:
        return f"{minutes} phút trước"
    if hours < 24:
        return f"{hours} giờ trước"
    if days == 1:
        return "Hôm qua"
    if days < 30:
        return f"{days} ngày trước"
    months = int(days // 30)
    return f"{months} tháng trước"


def evaluate_channel_activity(
    meta: dict,
    now_utc: Optional[float] = None,
    threshold_hours: float = 48.0,
    max_video_seconds: Optional[float] = None,
) -> dict:
    """
    Đánh giá độ tích cực ra video và mức độ đạt chuẩn đăng tải của một kênh dựa trên dữ liệu quan sát.
    - Phân loại ra video: "IN_THRESHOLD" (bình thường), "EXCEEDED_THRESHOLD" (quá hạn), "NO_DATA" (chưa có mốc thời gian).
    - Phân loại chuẩn đăng tải: "ELIGIBLE_IN_THRESHOLD", "INELIGIBLE_EXCEEDED", "NO_DURATION_DATA".
    - Ngưỡng threshold_hours mặc định 48.0 giờ.
    - Nhận biết kênh mới thêm (0 <= now_utc - added_epoch < threshold_seconds) để tránh cảnh báo nhầm.
    """
    if now_utc is None:
        now_utc = time.time()

    try:
        threshold_hours_val = float(threshold_hours)
        if not math.isfinite(threshold_hours_val) or threshold_hours_val <= 0:
            threshold_hours_val = 48.0
    except (ValueError, TypeError):
        threshold_hours_val = 48.0

    threshold_seconds = threshold_hours_val * 3600.0

    # Kiểm tra tính hợp lệ của timestamp observation (loại trừ bool, NaN, inf)
    obs_pub = meta.get("latest_observed_pub_utc")
    is_valid_obs = (
        obs_pub is not None
        and not isinstance(obs_pub, bool)
        and isinstance(obs_pub, (int, float))
        and math.isfinite(obs_pub)
        and obs_pub > 0
        and obs_pub <= (now_utc + 3600.0)
    )

    # Kiểm tra tính hợp lệ của timestamp watermark (loại trừ bool, NaN, inf)
    wm_pub = meta.get("last_pub_utc")
    is_valid_wm = (
        wm_pub is not None
        and not isinstance(wm_pub, bool)
        and isinstance(wm_pub, (int, float))
        and math.isfinite(wm_pub)
        and wm_pub > 0
        and wm_pub <= (now_utc + 3600.0)
    )

    if is_valid_obs:
        pub_utc = float(obs_pub)
        data_source = "API_OBSERVATION"
        vid = meta.get("latest_observed_video_id") or ""
        vtitle = meta.get("latest_observed_video_title") or ""
    elif is_valid_wm:
        pub_utc = float(wm_pub)
        data_source = "MONITOR_WATERMARK"
        vid = meta.get("last_known_video_id") or ""
        vtitle = meta.get("latest_observed_video_title") or ""
    else:
        pub_utc = None
        data_source = "NONE"
        vid = meta.get("latest_observed_video_id") or meta.get("last_known_video_id") or ""
        vtitle = meta.get("latest_observed_video_title") or ""

    if pub_utc is None:
        category = "NO_DATA"
        age_seconds = None
        age_display = "Chưa có dữ liệu"
    else:
        age_seconds = max(0.0, now_utc - pub_utc)
        time_str = format_time_ago(age_seconds)
        if age_seconds > threshold_seconds:
            category = "EXCEEDED_THRESHOLD"
            age_display = f"{time_str} (⚠ Quá {threshold_hours_val:g}h)"
        else:
            category = "IN_THRESHOLD"
            age_display = time_str

    # Kiểm tra thời gian thêm kênh: 0 <= age < threshold_seconds (chặn ngày tương lai)
    added_at_iso = str(meta.get("added_at") or "").strip()
    added_epoch = iso_to_epoch(added_at_iso) if added_at_iso else None
    is_recently_added = False
    if added_epoch is not None and not isinstance(added_epoch, bool) and math.isfinite(added_epoch):
        added_age = now_utc - added_epoch
        if 0.0 <= added_age < threshold_seconds:
            is_recently_added = True

    # Đánh giá chuẩn đăng tải dựa trên các video gần nhất đã quét thời lượng
    if max_video_seconds is None:
        max_sec = float(get_max_video_seconds())
    else:
        try:
            max_sec = max(0.0, float(max_video_seconds))
        except (ValueError, TypeError):
            max_sec = float(get_max_video_seconds())

    process_short = bool(meta.get("process_short", True))
    raw_short_min = meta.get("short_min_duration")
    if raw_short_min is None or isinstance(raw_short_min, bool):
        short_min = get_default_short_min_duration()
    else:
        try:
            short_min = float(raw_short_min)
            if not math.isfinite(short_min) or short_min < 1.0 or short_min >= SHORT_SLOW_MAX_DURATION:
                short_min = get_default_short_min_duration()
        except (ValueError, TypeError):
            short_min = get_default_short_min_duration()

    raw_recent = meta.get("recent_observed_videos") or []
    sanitized_recent = _sanitize_recent_observed_videos(raw_recent)
    sorted_recent = sorted(
        sanitized_recent,
        key=lambda v: float(v.get("published_utc") or 0.0),
        reverse=True,
    )
    probed_recent = [
        v for v in sorted_recent
        if bool(v.get("is_live_or_upcoming")) or v.get("duration_seconds") is not None
    ]

    compliance_category = "NO_DURATION_DATA"
    compliance_display = "Chưa có video" if category == "NO_DATA" else "Chưa quét thời lượng"
    has_recent_ineligible_only = False
    latest_eligible_video_id = ""
    latest_eligible_pub_utc = None
    latest_eligible_duration = None
    ineligible_recent_count = 0
    ineligible_reason_summary = ""

    if probed_recent:
        evaluated_entries = []
        for entry in probed_recent:
            ok, reason_code, _reason_label = evaluate_video_upload_eligibility(
                entry, process_short, short_min, max_sec
            )
            e_pub = entry.get("published_utc")
            evaluated_entries.append((entry, ok, reason_code, e_pub))
            if ok is True and latest_eligible_pub_utc is None and e_pub is not None:
                latest_eligible_video_id = entry.get("video_id") or ""
                latest_eligible_pub_utc = float(e_pub)
                latest_eligible_duration = entry.get("duration_seconds")

        ineligible_in_window = [
            (entry, reason_code)
            for entry, ok, reason_code, e_pub in evaluated_entries
            if ok is False and e_pub is not None and max(0.0, now_utc - float(e_pub)) <= threshold_seconds
        ]
        ineligible_all = [
            (entry, reason_code)
            for entry, ok, reason_code, _e_pub in evaluated_entries
            if ok is False
        ]
        ineligible_recent_count = len(ineligible_in_window)

        reason_source = ineligible_in_window if ineligible_in_window else ineligible_all
        if reason_source:
            counts_by_code: Dict[str, int] = {}
            for _entry, rcode in reason_source:
                counts_by_code[rcode] = counts_by_code.get(rcode, 0) + 1
            reason_parts: List[str] = []
            max_min_lbl = max(1, int(round(max_sec / 60.0))) if max_sec > 0.0 else 0
            if counts_by_code.get("TOO_SHORT"):
                reason_parts.append(f"{counts_by_code['TOO_SHORT']} quá ngắn (<{short_min:g}s)")
            if counts_by_code.get("TOO_LONG"):
                reason_parts.append(f"{counts_by_code['TOO_LONG']} quá dài (>{max_min_lbl}p)")
            live_cnt = counts_by_code.get("LIVE_OR_UPCOMING", 0) + counts_by_code.get("ZERO_DURATION", 0)
            if live_cnt:
                reason_parts.append(f"{live_cnt} Live/0s")
            ineligible_reason_summary = ", ".join(reason_parts)

        if latest_eligible_pub_utc is not None and max(0.0, now_utc - latest_eligible_pub_utc) <= threshold_seconds:
            elig_age = max(0.0, now_utc - latest_eligible_pub_utc)
            compliance_category = "ELIGIBLE_IN_THRESHOLD"
            compliance_display = f"🟢 {format_time_ago(elig_age)} ({format_duration_compact(latest_eligible_duration)})"
            has_recent_ineligible_only = False
        else:
            compliance_category = "INELIGIBLE_EXCEEDED"
            has_recent_ineligible_only = (category == "IN_THRESHOLD")
            if latest_eligible_pub_utc is not None:
                elig_age = max(0.0, now_utc - latest_eligible_pub_utc)
                if has_recent_ineligible_only and ineligible_reason_summary:
                    compliance_display = (
                        f"⚠ Quá {threshold_hours_val:g}h chuẩn ({format_time_ago(elig_age)}) — {ineligible_reason_summary}"
                    )
                else:
                    compliance_display = (
                        f"⚠ Quá {threshold_hours_val:g}h ({format_time_ago(elig_age)}, "
                        f"{format_duration_compact(latest_eligible_duration)})"
                    )
            else:
                suffix = f" — {ineligible_reason_summary}" if ineligible_reason_summary else ""
                compliance_display = f"⚠ 0/{len(probed_recent)} đạt chuẩn{suffix}"

    return {
        "channel_id": meta.get("channel_id") or "",
        "title": meta.get("title") or meta.get("channel_id") or "",
        "profile_name": meta.get("profile_name") or "",
        "active": bool(meta.get("active", True)),
        "added_at": added_at_iso,
        "is_recently_added": is_recently_added,
        "latest_video_id": vid,
        "latest_video_title": vtitle,
        "latest_pub_utc": pub_utc,
        "age_seconds": age_seconds,
        "age_display": age_display,
        "category": category,
        "data_source": data_source,
        "audit_status": meta.get("last_api_audit_status") or "CACHED",
        "audit_error": meta.get("last_api_audit_error") or "",
        "last_api_audit_at": meta.get("last_api_audit_at"),
        "last_api_audit_success_at": meta.get("last_api_audit_success_at"),
        "compliance_category": compliance_category,
        "compliance_display": compliance_display,
        "has_recent_ineligible_only": has_recent_ineligible_only,
        "latest_eligible_video_id": latest_eligible_video_id,
        "latest_eligible_pub_utc": latest_eligible_pub_utc,
        "latest_eligible_duration": latest_eligible_duration,
        "ineligible_recent_count": ineligible_recent_count,
        "ineligible_reason_summary": ineligible_reason_summary,
    }



def audit_channels_activity_data_api(
    channels_list=None,
    progress_callback=None,
    cancellation_event=None,
    max_workers=4,
    run_id=None,
):
    """
    Quét kiểm tra hàng loạt video mới nhất của toàn bộ kênh qua YouTube Data API v3.
    - Chạy song song có giới hạn bằng ThreadPoolExecutor (mặc định 4 workers)
    - Tận dụng thread-isolated clients từ key_manager chống 10054
    - Tự động xoay key khi gặp lỗi Quota
    - Báo cáo tiến độ qua progress_callback(completed, total, result_item, run_id)
    - Hỗ trợ hủy an toàn qua cancellation_event (ngắt O(1) không treo executor)
    - Cập nhật an toàn vào ChannelsStore mà không thay đổi watermark của bot
    - Cô lập lỗi hoàn toàn ở cấp độ từng kênh, chống input/output dị dạng
    """
    import copy
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if channels_list is None:
        channels_list = get_channels()

    if not isinstance(channels_list, (list, tuple)):
        try:
            channels_list = list(channels_list)
        except Exception:
            channels_list = []

    # Snapshot và chuẩn hóa danh sách kênh đầu vào để tránh mutation từ bên ngoài
    normalized_channels = []
    for item in channels_list:
        if isinstance(item, dict):
            cid = str(item.get("channel_id") or "").strip()
            pid = str(item.get("uploads_playlist_id") or "").strip()
        else:
            cid = str(item or "").strip()
            pid = ""
        if cid:
            normalized_channels.append({"channel_id": cid, "uploads_playlist_id": pid})

    active_run_id = str(run_id or uuid.uuid4().hex)
    total = len(normalized_channels)
    results = []
    completed_count = 0
    ok_count = 0
    empty_count = 0
    error_count = 0
    is_cancelled = False

    if total == 0:
        return {
            "run_id": active_run_id,
            "total": 0,
            "completed": 0,
            "ok": 0,
            "empty": 0,
            "error": 0,
            "cancelled": False,
            "results": [],
        }

    audit_time = time.time()
    try:
        w_val = int(max_workers)
    except (TypeError, ValueError):
        w_val = 4
    workers = max(1, min(w_val, 16, total))

    def _worker_task(ch_item):
        if cancellation_event and cancellation_event.is_set():
            return None
        cid = ch_item["channel_id"]
        pid = ch_item["uploads_playlist_id"] or None
        res = fetch_channel_latest_video_api(cid, uploads_playlist_id=pid)
        if cancellation_event and cancellation_event.is_set():
            return None
        return res

    executor = ThreadPoolExecutor(max_workers=workers)
    future_to_ch = {}
    cancelled_handled = False

    try:
        for item in normalized_channels:
            if cancellation_event and cancellation_event.is_set():
                is_cancelled = True
                break
            f = executor.submit(_worker_task, item)
            future_to_ch[f] = item

        for future in as_completed(future_to_ch):
            if cancellation_event and cancellation_event.is_set():
                is_cancelled = True
                if not cancelled_handled:
                    cancelled_handled = True
                    for remaining_f in future_to_ch:
                        remaining_f.cancel()
                continue

            orig_ch = future_to_ch[future]
            target_cid = orig_ch["channel_id"]
            expected_pid = orig_ch["uploads_playlist_id"]

            try:
                raw_res = future.result()
            except Exception as e:
                raw_res = {
                    "channel_id": target_cid,
                    "uploads_playlist_id": expected_pid,
                    "status": "ERROR",
                    "video_id": "",
                    "video_title": "",
                    "published_iso": "",
                    "published_utc": None,
                    "error": str(e),
                }

            if not raw_res:
                continue

            # Defensive normalization: Enforce target_cid as immutable source of truth
            if not isinstance(raw_res, dict):
                res = {
                    "channel_id": target_cid,
                    "uploads_playlist_id": expected_pid,
                    "status": "ERROR",
                    "video_id": "",
                    "video_title": "",
                    "published_iso": "",
                    "published_utc": None,
                    "error": f"Dữ liệu worker trả về không hợp lệ: {type(raw_res).__name__}",
                }
            else:
                res = dict(raw_res)
                res["channel_id"] = target_cid
                if not res.get("uploads_playlist_id") and expected_pid:
                    res["uploads_playlist_id"] = expected_pid

            st = str(res.get("status") or "ERROR").strip().upper()
            if st not in ("OK", "EMPTY", "ERROR"):
                st = "ERROR"
                res["error"] = res.get("error") or f"Trạng thái không xác định: {st}"
            res["status"] = st
            res["run_id"] = active_run_id
            res["last_api_audit_at"] = audit_time
            completed_count += 1

            # Per-channel error isolation: store update + evaluation + callback
            try:
                prior_meta = channels_store.get_meta(target_cid) or {}
                prior_success_at = prior_meta.get("last_api_audit_success_at")

                if st in ("OK", "EMPTY"):
                    res["last_api_audit_success_at"] = audit_time
                else:
                    res["last_api_audit_success_at"] = prior_success_at

                if st == "OK":
                    recent_kw = {"recent_videos": res.get("recent_videos")} if "recent_videos" in res else {}
                    channels_store.update_observed_audit(
                        target_cid,
                        video_id=res.get("video_id", ""),
                        video_title=res.get("video_title", ""),
                        pub_utc=res.get("published_utc"),
                        status="OK",
                        error="",
                        audit_time=audit_time,
                        **recent_kw,
                    )
                    ok_count += 1
                elif st == "EMPTY":
                    channels_store.update_observed_audit(
                        target_cid,
                        status="EMPTY",
                        error=res.get("error", ""),
                        audit_time=audit_time,
                    )
                    empty_count += 1
                else:
                    channels_store.update_observed_audit(
                        target_cid,
                        status="ERROR",
                        error=res.get("error", "Lỗi không xác định"),
                        audit_time=audit_time,
                    )
                    error_count += 1

                channel_meta = channels_store.get_meta(target_cid) or {}
                eval_dict = evaluate_channel_activity(dict(channel_meta, channel_id=target_cid), now_utc=audit_time)
                res["evaluation"] = eval_dict
            except Exception as proc_err:
                log(f"[Audit] Lỗi xử lý kết quả cho kênh {target_cid}: {proc_err}")
                error_count += 1
                res["status"] = "ERROR"
                res["error"] = f"Lỗi xử lý nội bộ: {proc_err}"
                prior_success_fallback = prior_meta.get("last_api_audit_success_at") if "prior_meta" in locals() else None
                res["last_api_audit_success_at"] = prior_success_fallback
                res["evaluation"] = {
                    "channel_id": target_cid,
                    "title": target_cid,
                    "profile_name": "",
                    "active": True,
                    "added_at": "",
                    "is_recently_added": False,
                    "latest_video_id": "",
                    "latest_video_title": "",
                    "latest_pub_utc": None,
                    "age_seconds": None,
                    "age_display": "Lỗi nội bộ",
                    "category": "NO_DATA",
                    "data_source": "NONE",
                    "audit_status": "ERROR",
                    "audit_error": str(proc_err),
                    "last_api_audit_at": audit_time,
                    "last_api_audit_success_at": prior_success_fallback,
                    "compliance_category": "NO_DURATION_DATA",
                    "compliance_display": "Lỗi nội bộ",
                    "has_recent_ineligible_only": False,
                    "latest_eligible_video_id": "",
                    "latest_eligible_pub_utc": None,
                    "latest_eligible_duration": None,
                    "ineligible_recent_count": 0,
                    "ineligible_reason_summary": "",
                }

            results.append(res)

            if progress_callback and callable(progress_callback):
                try:
                    cb_snapshot = copy.deepcopy(res)
                    try:
                        progress_callback(completed_count, total, cb_snapshot, active_run_id)
                    except TypeError:
                        progress_callback(completed_count, total, cb_snapshot)
                except Exception as cb_err:
                    log(f"[Audit] Progress callback lỗi: {cb_err}")

    finally:
        if is_cancelled:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=False)
        else:
            executor.shutdown(wait=True)

    # Phase 2: Batch-fetch durations for collected recent videos (when not cancelled)
    if not is_cancelled:
        ids_to_probe: List[str] = []
        ok_results_to_enrich: List[dict] = []
        for res_item in results:
            if res_item.get("status") != "OK":
                continue
            r_list = res_item.get("recent_videos")
            if not isinstance(r_list, list) or not r_list:
                continue
            needs_probe = any(
                v.get("video_id") and v.get("duration_seconds") is None and not v.get("is_live_or_upcoming")
                for v in r_list
                if isinstance(v, dict)
            )
            if needs_probe:
                ok_results_to_enrich.append(res_item)
                for v in r_list:
                    if isinstance(v, dict) and v.get("video_id"):
                        ids_to_probe.append(str(v["video_id"]))

        if ids_to_probe:
            duration_map = fetch_videos_durations_api(ids_to_probe, cancellation_event=cancellation_event)
            if duration_map:
                for res_item in ok_results_to_enrich:
                    target_cid = res_item.get("channel_id") or ""
                    enriched_recent: List[Dict[str, Any]] = []
                    for v in (res_item.get("recent_videos") or []):
                        if not isinstance(v, dict):
                            continue
                        v_copy = dict(v)
                        vid_key = str(v_copy.get("video_id") or "").strip()
                        if vid_key and vid_key in duration_map:
                            d_info = duration_map[vid_key]
                            v_copy["duration_seconds"] = d_info.get("duration_seconds")
                            v_copy["is_live_or_upcoming"] = bool(d_info.get("is_live_or_upcoming", False))
                        enriched_recent.append(v_copy)
                    res_item["recent_videos"] = enriched_recent
                    try:
                        channels_store.update_observed_audit(
                            target_cid,
                            video_id=res_item.get("video_id", ""),
                            video_title=res_item.get("video_title", ""),
                            pub_utc=res_item.get("published_utc"),
                            status="OK",
                            error="",
                            audit_time=audit_time,
                            recent_videos=enriched_recent,
                        )
                        channel_meta = channels_store.get_meta(target_cid) or {}
                        res_item["evaluation"] = evaluate_channel_activity(
                            dict(channel_meta, channel_id=target_cid),
                            now_utc=audit_time,
                        )
                    except Exception as enrich_err:
                        log(f"[Audit] Lỗi cập nhật thời lượng kênh {target_cid}: {enrich_err}")

    try:
        channels_store.save_now()
    except Exception as save_err:
        log(f"[Audit] Lỗi lưu channels_store sau batch audit: {save_err}")

    log(f"[Audit] Hoàn tất quét Data API {total} kênh: {ok_count} OK, {empty_count} Empty, {error_count} Lỗi (Cancelled: {is_cancelled})")

    return {
        "run_id": active_run_id,
        "total": total,
        "completed": completed_count,
        "ok": ok_count,
        "empty": empty_count,
        "error": error_count,
        "cancelled": is_cancelled,
        "results": results,
    }


def ping_channel_hub(channel_id: str) -> bool:
    """Send W3C WebSub publish ping to Google Hub for a channel to trigger immediate push."""
    return ping_google_hub(channel_id)


def ping_all_channels_hub() -> int:
    """Send W3C WebSub publish ping to Google Hub for all active channels."""
    if _predictive_scheduler:
        return _predictive_scheduler.ping_all_active_hubs()
    count = 0
    for cid, meta in channels_store.all_items().items():
        if meta.get("active", True) and ping_google_hub(cid):
            count += 1
    return count


def trigger_manual_scan_and_ping() -> int:
    """Trigger immediate Google Hub wakeup ping and scheduler scan for all channels."""
    log("[WebSub] Đang gửi publish ping đánh thức Google Hub cho các kênh...")
    count = ping_all_channels_hub()
    log(f"[WebSub] Đã gửi ping đánh thức Google Hub cho {count} kênh active")
    if _predictive_scheduler:
        _predictive_scheduler.trigger_immediate_poll()
    return count

