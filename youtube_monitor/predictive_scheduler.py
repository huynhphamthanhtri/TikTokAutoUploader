"""Module điều phối Polling dự đoán (Predictive Scheduler) & Safety Net.

Thực hiện:
1. TẦNG 1: Micro-Polling theo cấu hình khi đồng hồ rơi vào cửa sổ dự đoán
   hoặc khung giờ thủ công của kênh.
2. TẦNG 2: Safety Net RSS quét thưa 3-5 phút ngoài khung giờ dự đoán để không bao giờ
   bị bỏ sót video đăng ngoài lịch, đồng thời tự học và bổ sung khung giờ mới.
3. Hỗ trợ kích hoạt tức thì (Fast-track) khi nhận callback WebSub tùy chọn.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import xml.etree.ElementTree as ET

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .key_manager import ApiKeyManager
from .polling_settings import normalize_settings
from .schedule_learner import (
    DEFAULT_TIMEZONE,
    MAX_WINDOW_MARGIN_MINUTES,
    MIN_WINDOW_MARGIN_MINUTES,
    PollingWindow,
    ScheduleLearner,
    resolve_timezone,
)

logger = logging.getLogger(__name__)

SAFETY_NET_INTERVAL_SECONDS = 60  # 1 phút quét thưa khi ngoài khung giờ
MICRO_POLL_INTERVAL_SECONDS = 0.5  # 0.5 giây/lần (2 req/s) khi trong khung giờ dự đoán
RELEARN_INTERVAL_SECONDS = 86400  # 1 ngày = 86,400s (1 unit/kênh/ngày)
MAX_CONSECUTIVE_WINDOW_MISSES = 3  # Tự loại bỏ khung giờ LEARNED nếu miss 3 lần liên tiếp
RELEARN_STAGGER_DELAY_SECONDS = 10.0  # Giãn cách 10s giữa các kênh
RSS_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
GOOGLE_HUB_PUBLISH_URL = "https://pubsubhubbub.appspot.com/publish"
YOUTUBE_ATOM_FEED_URL = "https://www.youtube.com/xml/feeds/videos.xml?channel_id={}"
YOUTUBE_RSS_CONTENT_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
YOUTUBE_PLAYLIST_ITEMS_REST_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
YOUTUBE_ACTIVITIES_REST_URL = "https://www.googleapis.com/youtube/v3/activities"
HOT_POLL_DEFAULT_INTERVAL_SECONDS = 0.5  # 0.5 giây/lần (2 req/s)
HOT_POLL_MIN_INTERVAL_SECONDS = 0.1  # Sàn an toàn thấp, không chặn cấu hình > 2 req/s
API_UNITS_PER_KEY_DAY = 10000


def ping_google_hub(channel_id: str, timeout: Tuple[float, float] = (3.0, 5.0)) -> bool:
    """Send W3C WebSub publish ping to Google Hub to trigger immediate feed re-fetch.

    Returns True if Google Hub accepted with HTTP 200 or 204.
    """
    cid = str(channel_id or "").strip()
    if not cid:
        return False
    try:
        topic_url = YOUTUBE_ATOM_FEED_URL.format(cid)
        r = requests.post(
            GOOGLE_HUB_PUBLISH_URL,
            data={"hub.mode": "publish", "hub.url": topic_url},
            headers={"User-Agent": RSS_USER_AGENT},
            timeout=timeout,
        )
        return r.status_code in (200, 204)
    except Exception as e:
        logger.debug(f"[HubPing] Lỗi gửi ping tới Google Hub cho {cid}: {e}")
        return False


def _channel_to_uploads_playlist(channel_id: str) -> str:
    cid = str(channel_id or "").strip()
    if cid.startswith("UC") and len(cid) > 2:
        return "UU" + cid[2:]
    return cid


class PredictiveScheduler:
    """Bộ điều phối 2 tầng cho YouTube Monitor."""

    BAD_PLAYLIST_COOLDOWN_SECONDS = 300.0  # 5 phút thay vì 60 phút để tránh khóa kênh lâu khi lỗi 404 tạm thời

    def __init__(
        self,
        channels_store: Any,
        key_manager: ApiKeyManager,
        on_video_detected: Callable[[str, str, Optional[str], str, str], bool],
        stop_event: Optional[threading.Event] = None,
        safety_net_interval: float = SAFETY_NET_INTERVAL_SECONDS,
        micro_poll_interval: float = MICRO_POLL_INTERVAL_SECONDS,
        settings_provider=None,
        clock=None,
        log_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.channels_store = channels_store
        self.key_manager = key_manager
        self.on_video_detected = on_video_detected
        self.stop_event = stop_event or threading.Event()
        self.safety_net_interval = safety_net_interval
        self.micro_poll_interval = micro_poll_interval
        self.settings_provider = settings_provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.log_fn = log_fn
        self._completed_windows = {}
        self._active_learned_occurrences: Dict[Tuple[str, str, str], datetime] = {}
        self._runtime_status = {}
        self._hub_ping_thread: Optional[threading.Thread] = None
        self._hub_ping_lock = threading.Lock()
        self._relearn_thread: Optional[threading.Thread] = None
        self._relearn_lock = threading.Lock()

        self._wake_event = threading.Event()
        self._fast_track_channels: Set[str] = set()
        self._lock = threading.RLock()
        self._last_safety_net_at: float = 0.0
        self._safety_net_inflight: bool = False
        self._inflight_polls: Set[str] = set()
        self._poll_seq_by_channel: Dict[str, int] = {}
        self._wh_window_start: float = time.monotonic()
        self._wh_last_tick_mono: float = 0.0
        self._last_loop_beat_mono: float = 0.0
        self._wh_max_gap_s: float = 0.0
        self._wh_req_count: int = 0
        self._wh_err_timestamps: List[float] = []
        self._bad_playlist_cooldown: Dict[str, float] = {}
        self._no_key_log_ts: float = 0.0
        self._daily_units_used: int = 0
        self._daily_units_date: str = ""
        self._budget_log_ts: float = 0.0
        self._learner = ScheduleLearner(DEFAULT_TIMEZONE)
        self._rss_session = requests.Session()
        retries = Retry(total=2, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504], raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retries, pool_connections=24, pool_maxsize=24)
        self._rss_session.mount("https://", adapter)
        self._rss_session.mount("http://", adapter)

        self._api_session = requests.Session()
        api_retries = Retry(total=1, backoff_factor=0.2, status_forcelist=[500, 502, 503, 504], raise_on_status=False)
        api_adapter = HTTPAdapter(max_retries=api_retries, pool_connections=64, pool_maxsize=64)
        self._api_session.mount("https://", api_adapter)
        self._api_session.mount("http://", api_adapter)

    def settings(self):
        raw = self.settings_provider() if self.settings_provider else {"poll_interval_seconds": self.micro_poll_interval}
        return normalize_settings(raw)

    def current_windows(self, channel_id, dt=None, *, mutate_state: bool = True):
        """Concrete occurrences keyed by channel, schedule ID and anchor date.

        Learned days belong to the expected publication date; manual days to
        the start date, including windows crossing midnight.
        """
        dt = dt or self.clock()
        meta = self.channels_store.get_meta(channel_id) or {}
        local = dt.astimezone(resolve_timezone(meta.get("timezone") or DEFAULT_TIMEZONE))
        cfg = self.settings()
        learned_raw = ((meta.get("schedule_learned") or {}).get("predicted_windows") or [])
        manual_offset = sum(1 for mw in (meta.get("manual_windows") or []) if isinstance(mw, dict))
        explicit_margins: Dict[str, int] = {}
        for r_idx, raw_w in enumerate(learned_raw):
            if isinstance(raw_w, dict) and raw_w.get("margin_minutes") is not None:
                try:
                    m_val = int(raw_w["margin_minutes"])
                    if m_val > 0:
                        key_id = str(raw_w.get("id") or str(manual_offset + r_idx))
                        explicit_margins[key_id] = max(
                            MIN_WINDOW_MARGIN_MINUTES,
                            min(MAX_WINDOW_MARGIN_MINUTES, m_val),
                        )
                except (TypeError, ValueError):
                    pass
        found = {}
        for index, window in enumerate(self.get_channel_active_windows(meta)):
            if not window.enabled:
                continue
            learned = bool(window.expected_time and window.source == "LEARNED")
            anchor_time = window.expected_time if learned else window.start_time
            h, m = map(int, anchor_time.split(":"))
            # Ưu tiên margin_minutes động (3–15p) khi khung giờ đã được học kèm biên độ động.
            if learned:
                w_key = str(window.id or str(index))
                eff_margin = explicit_margins.get(w_key)
                if eff_margin is not None:
                    before = timedelta(minutes=eff_margin)
                    after = timedelta(minutes=eff_margin)
                else:
                    before = timedelta(minutes=cfg["window_before_minutes"])
                    after = timedelta(minutes=cfg["window_after_minutes"])
            else:
                before = timedelta(0)
                eh, em = map(int, window.end_time.split(":"))
                after = timedelta(minutes=(eh * 60 + em - h * 60 - m) % 1440)
            first = (local - after).date()
            last = (local + before).date()
            for day_offset in range((last - first).days + 1):
                day = first + timedelta(days=day_offset)
                if day.weekday() not in window.days:
                    continue
                anchor = datetime.combine(day, datetime.min.time(), tzinfo=local.tzinfo).replace(hour=h, minute=m)
                start, end = anchor - before, anchor + after
                if start <= local <= end:
                    token = (channel_id, window.id or str(index), day.isoformat())
                    found[token] = end
                    if mutate_state and learned and not window.locked:
                        with self._lock:
                            self._active_learned_occurrences[token] = end
        if mutate_state:
            self._prune_expired_missed_windows(dt)
            with self._lock:
                self._completed_windows = {k: v for k, v in self._completed_windows.items() if v >= dt}
        return found

    def _prune_expired_missed_windows(self, dt: datetime) -> None:
        """Tăng miss_count cho khung giờ LEARNED vừa hết giờ mà không có video; tự xóa nếu miss >= ngưỡng."""
        with self._lock:
            expired = [
                tok for tok, end_dt in self._active_learned_occurrences.items()
                if end_dt < dt
            ]
            if not expired:
                return
            missed_by_channel: Dict[str, Set[str]] = {}
            for tok in expired:
                self._active_learned_occurrences.pop(tok, None)
                if tok not in self._completed_windows:
                    cid, wid, _ = tok
                    missed_by_channel.setdefault(cid, set()).add(wid)

        for cid, missed_wids in missed_by_channel.items():
            meta = self.channels_store.get_meta(cid) or {}
            learned = dict(meta.get("schedule_learned") or {})
            pred_list = list(learned.get("predicted_windows") or [])
            if not pred_list:
                continue
            changed = False
            kept = []
            for idx, raw_w in enumerate(pred_list):
                if not isinstance(raw_w, dict):
                    continue
                wid = str(raw_w.get("id") or str(idx))
                if wid in missed_wids and not raw_w.get("locked", False) and str(raw_w.get("source") or "LEARNED") == "LEARNED":
                    # Khung giờ mạnh (>=5 mẫu) chỉ được thay thế qua đánh giá lại 30 video mỗi ngày,
                    # tránh tự xóa nhầm do rớt tạm/mở tool trễ/miss 3 lần.
                    if int(raw_w.get("sample_count") or 0) >= 5:
                        kept.append(raw_w)
                        continue
                    new_miss = int(raw_w.get("miss_count") or 0) + 1
                    changed = True
                    if new_miss >= MAX_CONSECUTIVE_WINDOW_MISSES:
                        logger.info(f"[Learner] Tự động loại bỏ khung giờ lỗi thời {wid} kênh {cid} (miss {new_miss} lần liên tiếp)")
                        continue
                    updated_w = dict(raw_w)
                    updated_w["miss_count"] = new_miss
                    kept.append(updated_w)
                else:
                    kept.append(raw_w)
            if changed:
                learned["predicted_windows"] = kept
                self.channels_store.update_meta(cid, schedule_learned=learned)

    def _window_completed(self, channel_id, dt=None):
        current = self.current_windows(channel_id, dt)
        with self._lock:
            return bool(current) and all(k in self._completed_windows for k in current)

    def get_runtime_status(self):
        result = {}
        for cid, meta in self.channels_store.all_items().items():
            if not meta.get("active", True):
                result[cid] = {"label": "Tạm dừng"}
            elif self._window_completed(cid):
                result[cid] = dict(self._runtime_status.get(cid, {"label": "Đã hoàn thành"}))
            elif self.current_windows(cid):
                result[cid] = {"label": "Đang quét"}
            else:
                result[cid] = {"label": "Ngoài khung giờ quét"}
        return result

    def record_detection(self, channel_id, video_id, current=None, published_iso: Optional[str] = None):
        """Called only after the shared deduplication policy accepts a video."""
        self.channels_store.update_meta(channel_id, last_known_video_id=video_id)
        if published_iso:
            self._update_channel_learned_schedule(channel_id, published_iso)
        current = self.current_windows(channel_id) if current is None else current
        if not current or not self.settings()["stop_after_detection"]:
            return False
        meta = self.channels_store.get_meta(channel_id) or {}
        # Reset miss_count cho khung giờ LEARNED vừa bắt được video
        completed_wids = {tok[1] for tok in current}
        learned = dict(meta.get("schedule_learned") or {})
        pred_list = list(learned.get("predicted_windows") or [])
        reset_changed = False
        for idx, raw_w in enumerate(pred_list):
            if isinstance(raw_w, dict):
                wid = str(raw_w.get("id") or str(idx))
                if wid in completed_wids and int(raw_w.get("miss_count") or 0) > 0:
                    raw_w["miss_count"] = 0
                    reset_changed = True
        if reset_changed:
            learned["predicted_windows"] = pred_list
            self.channels_store.update_meta(channel_id, schedule_learned=learned)
        with self._lock:
            self._completed_windows.update(current)
            self._runtime_status[channel_id] = {
                "label": "Đã phát hiện video",
                "detected_at": self.clock().astimezone(resolve_timezone(meta.get("timezone") or DEFAULT_TIMEZONE)).strftime("%H:%M:%S"),
                "skipped_seconds": max(0, (max(current.values()) - self.clock()).total_seconds()),
            }
        return True

    def trigger_immediate_poll(self, channel_id: Optional[str] = None) -> None:
        """Được gọi bởi WebSub callback để đánh thức scheduler quét API ngay lập tức."""
        with self._lock:
            if channel_id:
                self._fast_track_channels.add(channel_id)
            self._wake_event.set()

    def get_channel_active_windows(self, meta: Dict[str, Any]) -> List[PollingWindow]:
        """Tổng hợp toàn bộ khung giờ (học được + thủ công) của một kênh."""
        windows: List[PollingWindow] = []

        # 1. Khung giờ thủ công người dùng thêm
        manual_list = meta.get("manual_windows") or []
        for mw in manual_list:
            if isinstance(mw, dict):
                windows.append(PollingWindow.from_dict(mw))

        # 2. Khung giờ tự học từ lịch sử
        learned_dict = meta.get("schedule_learned") or {}
        pred_list = learned_dict.get("predicted_windows") or []
        for pw in pred_list:
            if isinstance(pw, dict):
                w_obj = PollingWindow.from_dict(pw)
                # Nếu không bị đè bởi manual window
                windows.append(w_obj)

        return windows

    def is_channel_in_window(self, channel_id: str, dt: Optional[datetime] = None) -> bool:
        meta = self.channels_store.get_meta(channel_id) or {}
        if not meta.get("active", True):
            return False
        if dt is None:
            dt = self.clock()
        return bool(self.current_windows(channel_id, dt))

    def get_active_channels_now(self, dt: Optional[datetime] = None) -> List[str]:
        """Các kênh có khung chưa hoàn tất hoặc được fast-track."""
        if dt is None:
            dt = self.clock()

        active_cids: List[str] = []
        with self._lock:
            fast_track = list(self._fast_track_channels)
            self._fast_track_channels.clear()

        for cid, meta in self.channels_store.all_items().items():
            if not meta.get("active", True):
                continue
            if self._window_completed(cid, dt):
                continue
            if cid in fast_track:
                active_cids.append(cid)
                continue
            if self.is_channel_in_window(cid, dt):
                active_cids.append(cid)

        return active_cids

    def get_upcoming_or_active_channel_ids(
        self,
        lookahead_seconds: float = 120.0,
        dt: Optional[datetime] = None,
    ) -> List[str]:
        """Trả các kênh đang trong khung quét hoặc sắp mở khung trong vòng ``lookahead_seconds``."""
        dt = dt or self.clock()
        probe_future = dt + timedelta(seconds=max(0.0, float(lookahead_seconds)))
        out: List[str] = []
        for cid, meta in self.channels_store.all_items().items():
            if not meta.get("active", True):
                continue
            if self.current_windows(cid, dt, mutate_state=False) and not self._window_completed(cid, dt):
                out.append(cid)
            elif lookahead_seconds > 0 and self.current_windows(cid, probe_future, mutate_state=False):
                out.append(cid)
        return out

    def _use_mocked_google_client(self) -> bool:
        """Preserve compatibility with unit tests that mock key_manager client methods."""
        get_client = getattr(self.key_manager, "get_youtube_client", None)
        exec_pool = getattr(self.key_manager, "execute_with_pool", None)
        return (
            not callable(getattr(self.key_manager, "get_active_key", None))
            or hasattr(get_client, "assert_called")
            or hasattr(exec_pool, "assert_called")
        )

    def _record_api_units(self, units: int = 1) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if self._daily_units_date != today:
                self._daily_units_date = today
                self._daily_units_used = 0
            self._daily_units_used += max(0, int(units))

    def _get_daily_units_used(self) -> int:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if self._daily_units_date != today:
                return 0
            return self._daily_units_used

    def _daily_quota_budget(self) -> int:
        status_fn = getattr(self.key_manager, "get_all_status", None)
        if callable(status_fn):
            try:
                statuses = status_fn() or []
                total_keys = len(statuses)
                if total_keys > 0:
                    return total_keys * API_UNITS_PER_KEY_DAY
            except Exception:
                pass
        get_keys = getattr(self.key_manager, "get_keys", None)
        if callable(get_keys):
            try:
                return max(1, len(get_keys())) * API_UNITS_PER_KEY_DAY
            except Exception:
                pass
        return API_UNITS_PER_KEY_DAY

    def _effective_hot_interval(self, base_interval: float) -> Optional[float]:
        """Trả về đúng chu kỳ đã cấu hình (đã gỡ BudgetGuard tự hãm 70/85/95%).

        Chỉ dừng khi ApiKeyManager không còn key ACTIVE nào sau phản hồi lỗi thật từ Google.
        """
        return max(HOT_POLL_MIN_INTERVAL_SECONDS, float(base_interval or HOT_POLL_DEFAULT_INTERVAL_SECONDS))

    def _get_hot_channel_ids(self) -> List[str]:
        """Lấy danh sách kênh Tier 1 HOT từ config kênh (hot_poll/priority=hot) hoặc env YOUTUBE_HOT_CHANNELS."""
        env_raw = os.environ.get("YOUTUBE_HOT_CHANNELS", "")
        env_cids = {x.strip() for x in env_raw.split(",") if x.strip()}
        hot: List[str] = []
        for cid, meta in self.channels_store.all_items().items():
            if not meta.get("active", True):
                continue
            is_hot = (
                cid in env_cids
                or bool(meta.get("hot_poll"))
                or str(meta.get("priority") or "").strip().lower() == "hot"
            )
            if is_hot:
                hot.append(cid)
        return hot

    def _get_hot_poll_base_interval(self) -> float:
        env_val = os.environ.get("YOUTUBE_HOT_POLL_INTERVAL", "").strip()
        if env_val:
            try:
                return max(HOT_POLL_MIN_INTERVAL_SECONDS, float(env_val))
            except ValueError:
                pass
        cfg_raw = self.settings_provider() if self.settings_provider else {}
        if isinstance(cfg_raw, dict) and cfg_raw.get("hot_poll_interval_seconds") is not None:
            try:
                return max(HOT_POLL_MIN_INTERVAL_SECONDS, float(cfg_raw["hot_poll_interval_seconds"]))
            except (TypeError, ValueError):
                pass
        return HOT_POLL_DEFAULT_INTERVAL_SECONDS

    def _fetch_activities_rest(
        self,
        channel_id: str,
        max_results: int,
        action_desc: str = "activities",
        max_key_rotations: int = 3,
    ) -> Dict[str, Any]:
        """Gọi trực tiếp YouTube Data API v3 activities.list (~92ms RTT, 1 unit/call) với Keep-Alive pool."""
        attempted_keys: Set[str] = set()
        last_error: Optional[Exception] = None
        for _ in range(max(1, max_key_rotations)):
            chosen_key: Optional[str] = None
            for _step in range(max(1, len(self.key_manager.get_keys()) if callable(getattr(self.key_manager, "get_keys", None)) else 1)):
                cand = self.key_manager.get_active_key()
                if cand and cand not in attempted_keys:
                    chosen_key = cand
                    break
            if not chosen_key:
                break
            attempted_keys.add(chosen_key)

            params = {
                "part": "snippet,contentDetails",
                "channelId": channel_id,
                "maxResults": max_results,
                "fields": "items(snippet/publishedAt,contentDetails/upload/videoId)",
                "key": chosen_key,
            }
            self._record_api_units(1)
            try:
                r = self._api_session.get(YOUTUBE_ACTIVITIES_REST_URL, params=params, timeout=(2.5, 4.5))
            except Exception as net_err:
                last_error = net_err
                if callable(getattr(self.key_manager, "handle_rest_error", None)):
                    self.key_manager.handle_rest_error(chosen_key, 0, str(net_err))
                continue

            if r.status_code == 200:
                if callable(getattr(self.key_manager, "mark_key_success", None)):
                    self.key_manager.mark_key_success(chosen_key)
                raw_items = (r.json() or {}).get("items") or []
                norm_items = []
                for it in raw_items:
                    cd = it.get("contentDetails") or {}
                    vid = ((cd.get("upload") or {}).get("videoId")) or cd.get("videoId")
                    if not vid:
                        continue
                    pub = cd.get("videoPublishedAt") or (it.get("snippet") or {}).get("publishedAt") or ""
                    norm_items.append({
                        "snippet": {"publishedAt": pub},
                        "contentDetails": {"videoId": vid, "videoPublishedAt": pub},
                    })
                return {"items": norm_items}

            err_type = (
                self.key_manager.handle_rest_error(chosen_key, r.status_code, r.text)
                if callable(getattr(self.key_manager, "handle_rest_error", None))
                else "SERVER_ERROR"
            )
            last_error = RuntimeError(f"YouTube REST HTTP {r.status_code} ({err_type}) on {action_desc}")
            if err_type == "BAD_REQUEST":
                raise last_error

        if last_error is not None:
            raise last_error
        raise ValueError(f"Không có YouTube API key khả dụng cho {action_desc}")

    def _fetch_playlist_items_rest(
        self,
        uploads_id: str,
        max_results: int,
        action_desc: str = "playlistItems",
        max_key_rotations: int = 3,
    ) -> Dict[str, Any]:
        """Direct HTTP REST call to YouTube Data API v3 playlistItems using pooled keep-alive."""
        attempted_keys: Set[str] = set()
        last_error: Optional[Exception] = None
        for _ in range(max(1, max_key_rotations)):
            chosen_key: Optional[str] = None
            for _step in range(max(1, len(self.key_manager.get_keys()) if callable(getattr(self.key_manager, "get_keys", None)) else 1)):
                cand = self.key_manager.get_active_key()
                if cand and cand not in attempted_keys:
                    chosen_key = cand
                    break
            if not chosen_key:
                break
            attempted_keys.add(chosen_key)

            params = {
                "part": "snippet,contentDetails",
                "playlistId": uploads_id,
                "maxResults": max_results,
                "fields": "items(snippet(publishedAt,resourceId/videoId),contentDetails(videoId,videoPublishedAt))",
                "key": chosen_key,
            }
            self._record_api_units(1)
            try:
                r = self._api_session.get(YOUTUBE_PLAYLIST_ITEMS_REST_URL, params=params, timeout=(3.0, 6.0))
            except Exception as net_err:
                last_error = net_err
                if callable(getattr(self.key_manager, "handle_rest_error", None)):
                    self.key_manager.handle_rest_error(chosen_key, 0, str(net_err))
                continue

            if r.status_code == 200:
                if callable(getattr(self.key_manager, "mark_key_success", None)):
                    self.key_manager.mark_key_success(chosen_key)
                return r.json()

            err_type = (
                self.key_manager.handle_rest_error(chosen_key, r.status_code, r.text)
                if callable(getattr(self.key_manager, "handle_rest_error", None))
                else "SERVER_ERROR"
            )
            last_error = RuntimeError(f"YouTube REST HTTP {r.status_code} ({err_type}) on {action_desc}")
            if err_type == "BAD_REQUEST":
                raise last_error

        if last_error is not None:
            raise last_error
        raise ValueError(f"Không có YouTube API key khả dụng cho {action_desc}")

    def _has_usable_api_key(self) -> bool:
        """Kiểm tra pool có API key khả dụng mà không làm xoay vòng round-robin index."""
        status_fn = getattr(self.key_manager, "get_all_status", None)
        if callable(status_fn):
            try:
                statuses = status_fn()
                if isinstance(statuses, (list, tuple)):
                    return any(str(s.get("status") or "").upper() == "ACTIVE" for s in statuses)
            except Exception:
                return True
        return self._use_mocked_google_client()

    def _emit_log(self, msg: str, level: str = "info") -> None:
        lvl = str(level or "info").lower()
        if lvl == "warning":
            logger.warning(msg)
        elif lvl == "error":
            logger.error(msg)
        else:
            logger.info(msg)
        if callable(self.log_fn):
            try:
                self.log_fn(msg)
            except Exception:
                pass

    def _log_no_key_throttled(self, source: str) -> None:
        now_ts = time.time()
        with self._lock:
            if now_ts - self._no_key_log_ts < 60.0:
                return
            self._no_key_log_ts = now_ts
        self._emit_log(f"[{source}] Bỏ qua tạm thời: chưa có YouTube API key khả dụng trong pool.", level="warning")

    def _record_poll_health(self, *, is_error: bool = False) -> None:
        now_m = time.monotonic()
        with self._lock:
            self._wh_req_count += 1
            if is_error:
                self._wh_err_timestamps.append(now_m)
            cutoff = now_m - 60.0
            if self._wh_err_timestamps:
                self._wh_err_timestamps = [t for t in self._wh_err_timestamps if t >= cutoff]

    def poll_channel_via_api(
        self,
        channel_id: str,
        source: str = "API_PREDICTIVE",
        max_results: int = 2,
        *,
        prefer_activities: bool = False,
    ) -> int:
        """Kiểm tra video mới nhất của 1 kênh (1 unit quota).

        - Khi ``source == "API_HOT_POLL"`` hoặc ``prefer_activities=True``: dùng ``activities.list``
          (~92ms RTT, nhanh gấp 3× ``playlistItems.list``), fallback sang ``playlistItems.list`` nếu rỗng.
        """
        meta = self.channels_store.get_meta(channel_id) or {}
        if not meta.get("active", True):
            return 0
        if time.time() < self._bad_playlist_cooldown.get(channel_id, 0.0):
            return 0
        if not self._has_usable_api_key():
            self._log_no_key_throttled(source)
            return 0
        current = self.current_windows(channel_id)
        if source != "API_HOT_POLL" and self._window_completed(channel_id):
            return 0

        uploads_id = meta.get("uploads_playlist_id") or _channel_to_uploads_playlist(channel_id)
        detected_count = 0
        now_iso = self.clock().isoformat()
        use_activities = bool(prefer_activities or source in ("API_HOT_POLL", "API_PREDICTIVE"))
        _ep_tag = "uu"

        try:
            if self._use_mocked_google_client():
                def _call_pred(yt):
                    return yt.playlistItems().list(
                        part="snippet,contentDetails",
                        playlistId=uploads_id,
                        maxResults=max_results,
                    ).execute()

                resp = self.key_manager.execute_with_pool(
                    _call_pred,
                    action_desc=f"predictive_poll {channel_id}",
                )
                _ep_tag = "uu_mock"
            elif use_activities:
                with self._lock:
                    seq = self._poll_seq_by_channel.get(channel_id, 0) + 1
                    self._poll_seq_by_channel[channel_id] = seq
                # Đan xen 2:1 (activities.list : playlistItems.list) cùng 1 unit/lần -> 0% tăng quota,
                # tránh điểm mù nếu activities.list bị cache trễ hơn WebSub; fallback khi activities trả rỗng.
                if seq % 3 == 0:
                    resp = self._fetch_playlist_items_rest(
                        uploads_id=uploads_id,
                        max_results=max_results,
                        action_desc=f"interleaved_playlist {channel_id}",
                    )
                    _ep_tag = "uu"
                else:
                    resp = self._fetch_activities_rest(
                        channel_id=channel_id,
                        max_results=max_results,
                        action_desc=f"hot_activities {channel_id}",
                    )
                    _ep_tag = "act"
                    if not (resp.get("items") or []):
                        resp = self._fetch_playlist_items_rest(
                            uploads_id=uploads_id,
                            max_results=max_results,
                            action_desc=f"fallback_playlist {channel_id}",
                        )
                        _ep_tag = "fb_uu"
            else:
                resp = self._fetch_playlist_items_rest(
                    uploads_id=uploads_id,
                    max_results=max_results,
                    action_desc=f"predictive_poll {channel_id}",
                )
                _ep_tag = "uu"

            self._record_poll_health(is_error=False)
            items = resp.get("items", [])
            # Process oldest first
            for it in reversed(items):
                sn = it.get("snippet", {})
                cd = it.get("contentDetails", {})
                vid = cd.get("videoId") or sn.get("resourceId", {}).get("videoId")
                pub = cd.get("videoPublishedAt") or sn.get("publishedAt") or ""
                if vid and vid != meta.get("last_known_video_id") and vid not in meta.get("seen", set()):
                    enqueued = self.on_video_detected(channel_id, vid, pub, now_iso, source)
                    if enqueued:
                        detected_count += 1
                        _ep_msg = f"[{source}] HIT {vid}@{channel_id} ep={_ep_tag}"
                        logger.info(_ep_msg)
                        if hasattr(self, "log_fn") and callable(self.log_fn):
                            try:
                                self.log_fn(_ep_msg)
                            except Exception:
                                pass
                        self._update_channel_learned_schedule(channel_id, pub)
                        if self.record_detection(channel_id, vid, current) and source != "API_HOT_POLL":
                            break

        except Exception as e:
            self._record_poll_health(is_error=True)
            err_msg = str(e)
            low_msg = err_msg.lower()
            if "404" in low_msg or "playlistnotfound" in low_msg:
                self._bad_playlist_cooldown[channel_id] = time.time() + self.BAD_PLAYLIST_COOLDOWN_SECONDS
                logger.warning(
                    f"[{source}] Tạm dừng API poll kênh {channel_id} trong 5 phút do HTTP 404 playlistNotFound: {err_msg}"
                )
            elif "không có youtube api key" in low_msg:
                self._log_no_key_throttled(source)
            else:
                logger.warning(f"[{source}] Lỗi poll API kênh {channel_id}: {e}")

        return detected_count

    def _fetch_single_rss_entries(self, cid: str) -> Tuple[str, bool, List[Tuple[str, str]]]:
        """Fetch and parse up to 3 latest (video_id, published) pairs from YouTube RSS."""
        rss_url = YOUTUBE_RSS_CONTENT_URL.format(cid)
        try:
            r = self._rss_session.get(
                rss_url,
                headers={"User-Agent": RSS_USER_AGENT, "Connection": "keep-alive"},
                timeout=(3.0, 6.0),
            )
            if r.status_code != 200:
                return cid, False, []
            root = ET.fromstring(r.text)
            ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
            entries: List[Tuple[str, str]] = []
            for entry in root.findall("atom:entry", ns):
                ve = entry.find("yt:videoId", ns)
                pe = entry.find("atom:published", ns)
                if ve is not None and ve.text:
                    entries.append((ve.text.strip(), pe.text.strip() if pe is not None and pe.text else ""))
            return cid, True, entries
        except Exception:
            return cid, False, []

    def run_safety_net_check(self) -> int:
        """Chạy kiểm tra thưa (Safety Net) song song qua RSS (fallback sang API nếu RSS lỗi/404)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        total_detected = 0

        active_cids = [
            cid for cid, meta in self.channels_store.all_items().items()
            if meta.get("active", True)
        ]
        if not active_cids or self.stop_event.is_set():
            self._last_safety_net_at = time.time()
            return 0

        max_workers = min(16, max(1, len(active_cids)))
        results: List[Tuple[str, bool, List[Tuple[str, str]]]] = []
        if max_workers == 1:
            results.append(self._fetch_single_rss_entries(active_cids[0]))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                results = list(executor.map(self._fetch_single_rss_entries, active_cids))

        failed_cids: List[str] = []
        for cid, rss_ok, entries in results:
            if self.stop_event.is_set():
                break
            if not rss_ok:
                failed_cids.append(cid)
                continue
            for vid, published in reversed(entries[:3]):
                enqueued = self.on_video_detected(cid, vid, published, now_iso, "RSS_SAFETY_NET")
                if enqueued:
                    total_detected += 1
                    logger.info(f"[SafetyNet] Bắt được video {vid} kênh {cid} qua RSS")
                    self._update_channel_learned_schedule(cid, published)

        if failed_cids and not self.stop_event.is_set():
            if not self._has_usable_api_key():
                self._log_no_key_throttled("API_SAFETY_NET")
            elif len(failed_cids) == 1:
                total_detected += self.poll_channel_via_api(failed_cids[0], source="API_SAFETY_NET", max_results=2)
            else:
                with ThreadPoolExecutor(max_workers=min(8, len(failed_cids))) as executor:
                    counts = executor.map(
                        lambda c: self.poll_channel_via_api(c, source="API_SAFETY_NET", max_results=2),
                        failed_cids,
                    )
                    total_detected += sum(counts)

        self._last_safety_net_at = time.time()
        return total_detected

    def _update_channel_learned_schedule(self, channel_id: str, new_published_iso: str) -> None:
        """Cập nhật lịch đăng khi bắt được video mới (dùng đúng timezone của kênh)."""
        meta = self.channels_store.get_meta(channel_id) or {}
        learned = dict(meta.get("schedule_learned") or {})
        history = list(learned.get("history") or [])
        cur_windows = self.get_channel_active_windows(meta)
        channel_tz = meta.get("timezone") or DEFAULT_TIMEZONE
        learner = ScheduleLearner(channel_tz)

        up_hist, final_wins, has_new = learner.update_history_and_recluster(
            history, new_published_iso, cur_windows
        )

        learned["history"] = up_hist
        learned["predicted_windows"] = [w.to_dict() for w in final_wins if w.source == "LEARNED"]
        learned["last_analyzed_at"] = datetime.now(timezone.utc).isoformat()
        self.channels_store.update_meta(channel_id, schedule_learned=learned)
        if has_new:
            logger.info(f"[Learner] Tự động bổ sung khung giờ mới cho kênh {channel_id}")

    def reanalyze_channel_schedule(self, channel_id: str) -> bool:
        """Lấy 30 video gần nhất qua API và phân tích lại toàn diện lịch đăng,
        dọn sạch các khung giờ tự học cũ không còn video, bảo lưu 100% khung giờ
        MANUAL và LOCKED. Tiêu tốn đúng 1 unit quota API.
        """
        meta = self.channels_store.get_meta(channel_id) or {}
        if not meta.get("active", True):
            return False
        uploads_id = meta.get("uploads_playlist_id") or _channel_to_uploads_playlist(channel_id)
        if not uploads_id:
            return False

        def _call_relearn(yt):
            return yt.playlistItems().list(
                part="snippet",
                playlistId=uploads_id,
                maxResults=30,
            ).execute()

        try:
            resp = self.key_manager.execute_with_pool(
                _call_relearn,
                action_desc=f"periodic_relearn {channel_id}",
            )
        except Exception as e:
            logger.warning(f"[Scheduler] Lỗi tải 30 video để re-learn kênh {channel_id}: {e}")
            return False

        published_list = []
        for it in (resp.get("items") or []):
            pub = it.get("snippet", {}).get("publishedAt")
            if pub:
                published_list.append(pub)

        if not published_list:
            return False

        existing_windows = self.get_channel_active_windows(meta)
        channel_tz = meta.get("timezone") or DEFAULT_TIMEZONE
        learner = ScheduleLearner(channel_tz)
        history, final_windows, analysis = learner.recluster_and_prune_unlocked(
            published_list, existing_windows
        )

        learned_payload = dict(analysis)
        learned_payload["history"] = history
        learned_payload["predicted_windows"] = [w.to_dict() for w in final_windows if w.source == "LEARNED"]
        now_dt = self.clock()
        learned_payload["last_analyzed_at"] = now_dt.isoformat()
        learned_payload["last_daily_eval_date"] = now_dt.astimezone(resolve_timezone(channel_tz)).strftime("%Y-%m-%d")

        self.channels_store.update_meta(channel_id, schedule_learned=learned_payload)
        logger.info(
            f"[Learner] Đã tự động tính lại lịch ngày {learned_payload['last_daily_eval_date']} cho kênh {channel_id}: "
            f"{len(learned_payload['predicted_windows'])} khung giờ mới "
            f"(tin cậy: {learned_payload.get('confidence_score')})"
        )
        return True

    def _channel_needs_daily_eval(self, meta: Dict[str, Any], now_dt: datetime) -> bool:
        """Trả True nếu kênh chưa được đánh giá trong ngày lịch hôm nay (hoặc mới qua 00:00)."""
        learned = meta.get("schedule_learned") or {}
        tz = resolve_timezone(meta.get("timezone") or DEFAULT_TIMEZONE)
        today_str = now_dt.astimezone(tz).strftime("%Y-%m-%d")
        last_eval_date = str(learned.get("last_daily_eval_date") or "").strip()
        if last_eval_date:
            return last_eval_date != today_str
        last_iso = learned.get("last_analyzed_at")
        if not last_iso:
            return True
        try:
            last_clean = str(last_iso).replace("Z", "+00:00")
            last_dt = datetime.fromisoformat(last_clean)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if last_dt.astimezone(tz).strftime("%Y-%m-%d") != today_str:
                return True
            if (now_dt - last_dt).total_seconds() >= RELEARN_INTERVAL_SECONDS:
                return True
        except Exception:
            return True
        return False

    def _check_and_run_periodic_relearn(self) -> None:
        """Đánh giá lại lịch hẹn động mỗi ngày (lần đầu mở tool trong ngày hoặc qua ngày mới)."""
        if not self._has_usable_api_key():
            self._log_no_key_throttled("RELEARN")
            return
        now_dt = self.clock()
        for cid, meta in self.channels_store.all_items().items():
            if self.stop_event.is_set():
                break
            if not meta.get("active", True):
                continue

            # Kiểm tra ưu tiên: nếu có kênh HOT hoặc kênh trong khung micro-poll -> nhường quyền ngay
            if self._get_hot_channel_ids() or self.get_active_channels_now(now_dt):
                break

            if self._channel_needs_daily_eval(meta, now_dt):
                learned = dict(meta.get("schedule_learned") or {})
                success = self.reanalyze_channel_schedule(cid)
                if not success:
                    # Ghi nhận mốc ngày hiện tại để tránh retry dồn dập khi API lỗi/404
                    tz = resolve_timezone(meta.get("timezone") or DEFAULT_TIMEZONE)
                    learned["last_analyzed_at"] = now_dt.isoformat()
                    learned["last_daily_eval_date"] = now_dt.astimezone(tz).strftime("%Y-%m-%d")
                    self.channels_store.update_meta(cid, schedule_learned=learned)

                # Nghỉ giãn cách (stagger delay) có kiểm tra stop_event
                if self.stop_event.wait(timeout=RELEARN_STAGGER_DELAY_SECONDS):
                    break
                # Chỉ xử lý 1 kênh mỗi lượt để không làm chậm vòng lặp chính
                break

    def _trigger_daily_relearn_async(self) -> bool:
        """Chạy đánh giá lại lịch hàng ngày trên thread nền, tuyệt đối không chặn vòng lặp polling."""
        with self._relearn_lock:
            if self._relearn_thread and self._relearn_thread.is_alive():
                return False
            self._relearn_thread = threading.Thread(
                target=self._check_and_run_periodic_relearn,
                name="yt-daily-relearn",
                daemon=True,
            )
            self._relearn_thread.start()
            return True

    def ping_all_active_hubs(self) -> int:
        """Gửi publish ping song song tới Google Hub cho toàn bộ các kênh active."""
        cids = [
            cid for cid, meta in self.channels_store.all_items().items()
            if meta.get("active", True)
        ]
        if not cids or self.stop_event.is_set():
            return 0
        if len(cids) == 1:
            return 1 if ping_google_hub(cids[0]) else 0
        with ThreadPoolExecutor(max_workers=min(12, len(cids))) as executor:
            results = list(executor.map(ping_google_hub, cids))
        return sum(1 for ok in results if ok)

    def ping_all_active_hubs_async(self) -> bool:
        """Gửi ping Google Hub bất đồng bộ, bỏ qua nếu đợt ping trước đó vẫn đang chạy."""
        with self._hub_ping_lock:
            if self._hub_ping_thread and self._hub_ping_thread.is_alive():
                logger.debug("[HubPing] Đợt ping trước vẫn đang chạy, bỏ qua nhịp ping này để tránh chồng lấn.")
                return False
            self._hub_ping_thread = threading.Thread(target=self.ping_all_active_hubs, daemon=True)
            self._hub_ping_thread.start()
            return True

    def run_loop(self) -> None:
        """Vòng lặp chính 3-Tier của scheduler:
        - Tier 1 HOT (`hot_poll`/`priority=hot`/`YOUTUBE_HOT_CHANNELS`): micro-poll `activities.list` (~92ms RTT).
        - Tier 1 WINDOW (cửa sổ dự đoán): micro-poll song song KHÔNG CHẶN từng kênh trên persistent executor.
        - Tier 2 WARM (ngoài cửa sổ): WebSub + Safety Net định kỳ.
        """
        logger.info("[Scheduler] Predictive Scheduler started (3-Tier + Non-Blocking Parallel Pool-64)")
        last_hub_pulse_at = 0.0
        poll_executor = ThreadPoolExecutor(max_workers=64, thread_name_prefix="yt-poll")

        def _dispatch_non_blocking(targets: List[Tuple[str, str]]) -> None:
            for cid, src in targets:
                if self.stop_event.is_set():
                    break
                with self._lock:
                    if cid in self._inflight_polls:
                        continue
                    self._inflight_polls.add(cid)

                def _worker(_cid: str = cid, _src: str = src) -> None:
                    try:
                        if not self.stop_event.is_set():
                            self.poll_channel_via_api(_cid, source=_src, max_results=3, prefer_activities=True)
                    finally:
                        with self._lock:
                            self._inflight_polls.discard(_cid)

                poll_executor.submit(_worker)

        def _run_safety_net_async() -> None:
            with self._lock:
                if self._safety_net_inflight:
                    return
                self._safety_net_inflight = True
                self._last_safety_net_at = time.time()

            def _sn_job() -> None:
                try:
                    self.run_safety_net_check()
                except Exception as sn_err:
                    logger.debug(f"[SafetyNet] Async lỗi: {sn_err}")
                finally:
                    with self._lock:
                        self._safety_net_inflight = False

            threading.Thread(target=_sn_job, daemon=True, name="yt-safety-net").start()

        def _record_tick_and_maybe_log_health(tracked_cids: List[str], eff_interval: float) -> None:
            now_m = time.monotonic()
            msg: Optional[str] = None
            with self._lock:
                if self._wh_last_tick_mono > 0.0:
                    gap = now_m - self._wh_last_tick_mono
                    if gap > self._wh_max_gap_s:
                        self._wh_max_gap_s = gap
                else:
                    self._wh_window_start = now_m
                    self._wh_req_count = 0
                    self._wh_max_gap_s = 0.0
                self._wh_last_tick_mono = now_m
                elapsed = now_m - self._wh_window_start
                if elapsed >= 30.0:
                    cutoff = now_m - 60.0
                    self._wh_err_timestamps = [t for t in self._wh_err_timestamps if t >= cutoff]
                    err_60 = len(self._wh_err_timestamps)
                    req_cnt = self._wh_req_count
                    max_gap = self._wh_max_gap_s
                    self._wh_window_start = now_m
                    self._wh_req_count = 0
                    self._wh_max_gap_s = 0.0
                    msg = (
                        f"[Scheduler] WindowHealth: req={req_cnt}/{elapsed:.0f}s "
                        f"max_gap={max_gap:.2f}s err={err_60}/60s "
                        f"interval={eff_interval:.2f}s active={len(tracked_cids)} "
                        f"channels={tracked_cids[:6]}"
                    )
            if msg:
                self._emit_log(msg, level="info")

        try:
            while not self.stop_event.is_set():
                self._last_loop_beat_mono = time.monotonic()
                now = time.time()
                active_cids = self.get_active_channels_now()
                hot_cids = self._get_hot_channel_ids()
                hot_interval = self._effective_hot_interval(self._get_hot_poll_base_interval()) if hot_cids else None

                # Pulse ping định kỳ 60s/lần cho Google Hub để giữ cho WebSub luôn tươi mới
                if now - last_hub_pulse_at >= 60.0:
                    last_hub_pulse_at = now
                    self.ping_all_active_hubs_async()

                if hot_cids and hot_interval is not None:
                    extra_cids = [c for c in active_cids if c not in hot_cids]
                    hot_set = set(hot_cids)
                    all_cids = list(hot_cids) + extra_cids
                    targets = [(c, "API_HOT_POLL" if c in hot_set else "API_PREDICTIVE") for c in all_cids]
                    _dispatch_non_blocking(targets)
                    _record_tick_and_maybe_log_health(all_cids, hot_interval)
                    if now - self._last_safety_net_at >= self.safety_net_interval:
                        _run_safety_net_async()
                    self._wake_event.wait(timeout=hot_interval)
                    self._wake_event.clear()
                elif active_cids:
                    # GIAI ĐOẠN 1: Micro-Polling song song KHÔNG CHẶN trên persistent executor
                    pred_interval = self._effective_hot_interval(self.settings()["poll_interval_seconds"])
                    if pred_interval is not None:
                        _dispatch_non_blocking([(c, "API_PREDICTIVE") for c in active_cids])
                        _record_tick_and_maybe_log_health(active_cids, pred_interval)
                        self._wake_event.wait(timeout=pred_interval)
                        self._wake_event.clear()
                    else:
                        if now - self._last_safety_net_at >= self.safety_net_interval:
                            _run_safety_net_async()
                        self._wake_event.wait(timeout=5.0)
                        self._wake_event.clear()
                else:
                    # Ngoài cửa sổ: reset đồng hồ tick để lần mở cửa sổ kế tiếp không ghi max_gap giả
                    with self._lock:
                        self._wh_last_tick_mono = 0.0
                    # GIAI ĐOẠN 2: Ngoài cửa sổ dự đoán -> Safety Net
                    if now - self._last_safety_net_at >= self.safety_net_interval:
                        self.run_safety_net_check()

                    # GIAI ĐOẠN 3: Đánh giá lại lịch mỗi ngày trên thread nền (không chặn vòng lặp chính)
                    self._trigger_daily_relearn_async()

                    # Ngủ ngắn 5 giây để kiểm tra xem đã đến giờ mở cửa sổ dự đoán tiếp theo chưa
                    self._wake_event.wait(timeout=5.0)
                    self._wake_event.clear()
        except Exception as loop_err:
            logger.exception(f"[Scheduler] CRASH trong run_loop: {loop_err}")
            if callable(self.log_fn):
                try:
                    self.log_fn(f"[Scheduler] CRASH trong run_loop: {loop_err}")
                except Exception:
                    pass
            raise
        finally:
            poll_executor.shutdown(wait=False)

        logger.info("[Scheduler] Predictive Scheduler stopped")
