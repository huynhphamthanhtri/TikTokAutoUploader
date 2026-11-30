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
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .key_manager import ApiKeyManager
from .polling_settings import normalize_settings
from .schedule_learner import (
    DEFAULT_TIMEZONE,
    PollingWindow,
    ScheduleLearner,
    resolve_timezone,
)

logger = logging.getLogger(__name__)

SAFETY_NET_INTERVAL_SECONDS = 180  # 3 phút quét thưa khi ngoài khung giờ
MICRO_POLL_INTERVAL_SECONDS = 1.0  # 1 giây/lần khi trong khung giờ dự đoán
RELEARN_INTERVAL_SECONDS = 86400  # 1 ngày = 86,400s (1 unit/kênh/ngày)
MAX_CONSECUTIVE_WINDOW_MISSES = 3  # Tự loại bỏ khung giờ LEARNED nếu miss 3 lần liên tiếp
RELEARN_STAGGER_DELAY_SECONDS = 10.0  # Giãn cách 10s giữa các kênh
RSS_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
GOOGLE_HUB_PUBLISH_URL = "https://pubsubhubbub.appspot.com/publish"
YOUTUBE_ATOM_FEED_URL = "https://www.youtube.com/xml/feeds/videos.xml?channel_id={}"
YOUTUBE_RSS_CONTENT_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"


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
    ) -> None:
        self.channels_store = channels_store
        self.key_manager = key_manager
        self.on_video_detected = on_video_detected
        self.stop_event = stop_event or threading.Event()
        self.safety_net_interval = safety_net_interval
        self.micro_poll_interval = micro_poll_interval
        self.settings_provider = settings_provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._completed_windows = {}
        self._active_learned_occurrences: Dict[Tuple[str, str, str], datetime] = {}
        self._runtime_status = {}
        self._hub_ping_thread: Optional[threading.Thread] = None
        self._hub_ping_lock = threading.Lock()

        self._wake_event = threading.Event()
        self._fast_track_channels: Set[str] = set()
        self._lock = threading.RLock()
        self._last_safety_net_at: float = 0.0
        self._learner = ScheduleLearner(DEFAULT_TIMEZONE)
        self._rss_session = requests.Session()
        retries = Retry(total=2, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504], raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retries, pool_connections=5, pool_maxsize=10)
        self._rss_session.mount("https://", adapter)
        self._rss_session.mount("http://", adapter)

    def settings(self):
        raw = self.settings_provider() if self.settings_provider else {"poll_interval_seconds": self.micro_poll_interval}
        return normalize_settings(raw)

    def current_windows(self, channel_id, dt=None):
        """Concrete occurrences keyed by channel, schedule ID and anchor date.

        Learned days belong to the expected publication date; manual days to
        the start date, including windows crossing midnight.
        """
        dt = dt or self.clock()
        meta = self.channels_store.get_meta(channel_id) or {}
        local = dt.astimezone(resolve_timezone(meta.get("timezone") or DEFAULT_TIMEZONE))
        cfg = self.settings()
        found = {}
        for index, window in enumerate(self.get_channel_active_windows(meta)):
            if not window.enabled:
                continue
            learned = bool(window.expected_time and window.source == "LEARNED")
            anchor_time = window.expected_time if learned else window.start_time
            h, m = map(int, anchor_time.split(":"))
            # Find candidate anchor dates using the actual configured span.
            before = timedelta(minutes=cfg["window_before_minutes"]) if learned else timedelta(0)
            if learned:
                after = timedelta(minutes=cfg["window_after_minutes"])
            else:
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
                    if learned and not window.locked:
                        with self._lock:
                            self._active_learned_occurrences[token] = end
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

    def poll_channel_via_api(self, channel_id: str, source: str = "API_PREDICTIVE", max_results: int = 2) -> int:
        """Kiểm tra video mới nhất của 1 kênh qua playlist uploads (1 unit quota)."""
        meta = self.channels_store.get_meta(channel_id) or {}
        if not meta.get("active", True):
            return 0
        current = self.current_windows(channel_id)
        if self._window_completed(channel_id):
            return 0

        uploads_id = meta.get("uploads_playlist_id") or _channel_to_uploads_playlist(channel_id)
        detected_count = 0
        now_iso = self.clock().isoformat()

        try:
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
                        self._update_channel_learned_schedule(channel_id, pub)
                        if self.record_detection(channel_id, vid, current):
                            break
                        logger.info(f"[{source}] Phát hiện video mới {vid} kênh {channel_id}")

        except Exception as e:
            logger.warning(f"[{source}] Lỗi poll API kênh {channel_id}: {e}")

        return detected_count

    def run_safety_net_check(self) -> int:
        """Chạy kiểm tra thưa (Safety Net) qua RSS (fallback sang API nếu RSS 404)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        total_detected = 0

        for cid, meta in self.channels_store.all_items().items():
            if self.stop_event.is_set():
                break
            if not meta.get("active", True):
                continue

            rss_url = YOUTUBE_RSS_CONTENT_URL.format(cid)
            rss_ok = False
            entries = []

            # 1. Thử cào RSS nhẹ nhàng (0 quota)
            try:
                r = self._rss_session.get(rss_url, headers={"User-Agent": RSS_USER_AGENT, "Connection": "keep-alive"}, timeout=8)
                if r.status_code == 200:
                    rss_ok = True
                    # Bóc tách đơn giản regex videoId và published
                    import xml.etree.ElementTree as ET
                    root = ET.fromstring(r.text)
                    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
                    for entry in root.findall("atom:entry", ns):
                        ve = entry.find("yt:videoId", ns)
                        pe = entry.find("atom:published", ns)
                        if ve is not None and ve.text:
                            entries.append((ve.text.strip(), pe.text.strip() if pe is not None else ""))
            except Exception:
                rss_ok = False

            # 2. Nếu RSS lỗi/404 -> Fallback kiểm tra 1 request Data API
            if not rss_ok:
                c = self.poll_channel_via_api(cid, source="API_SAFETY_NET", max_results=2)
                total_detected += c
                continue

            # 3. Xử lý video tìm thấy từ RSS
            for vid, published in reversed(entries[:3]):
                enqueued = self.on_video_detected(cid, vid, published, now_iso, "RSS_SAFETY_NET")
                if enqueued:
                    total_detected += 1
                    logger.info(f"[SafetyNet] Bắt được video {vid} kênh {cid} qua RSS")
                    # Tự động cập nhật lịch học của kênh
                    self._update_channel_learned_schedule(cid, published)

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
        learned_payload["last_analyzed_at"] = self.clock().isoformat()

        self.channels_store.update_meta(channel_id, schedule_learned=learned_payload)
        logger.info(
            f"[Learner] Đã tự động tính lại lịch định kỳ cho kênh {channel_id}: "
            f"{len(learned_payload['predicted_windows'])} khung giờ mới "
            f"(tin cậy: {learned_payload.get('confidence_score')})"
        )
        return True

    def _check_and_run_periodic_relearn(self) -> None:
        """Kiểm tra và thực hiện tính lại lịch định kỳ 3 ngày cho kênh active."""
        now_dt = self.clock()
        for cid, meta in self.channels_store.all_items().items():
            if self.stop_event.is_set():
                break
            if not meta.get("active", True):
                continue

            # Kiểm tra ưu tiên: nếu có kênh cần micro-poll ngay -> nhường quyền
            if self.get_active_channels_now(now_dt):
                break

            learned = meta.get("schedule_learned") or {}
            last_iso = learned.get("last_analyzed_at")
            needs_relearn = False
            if not last_iso:
                needs_relearn = True
            else:
                try:
                    last_clean = last_iso.replace("Z", "+00:00")
                    last_dt = datetime.fromisoformat(last_clean)
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    if (now_dt - last_dt).total_seconds() >= RELEARN_INTERVAL_SECONDS:
                        needs_relearn = True
                except Exception:
                    needs_relearn = True

            if needs_relearn:
                success = self.reanalyze_channel_schedule(cid)
                if not success:
                    # Ghi nhận last_analyzed_at = now_dt để tránh retry dồn dập khi API lỗi
                    learned["last_analyzed_at"] = now_dt.isoformat()
                    self.channels_store.update_meta(cid, schedule_learned=learned)

                # Nghỉ giãn cách (stagger delay) có kiểm tra stop_event
                if self.stop_event.wait(timeout=RELEARN_STAGGER_DELAY_SECONDS):
                    break
                # Chỉ xử lý 1 kênh mỗi lượt để không làm chậm vòng lặp chính
                break

    def ping_all_active_hubs(self) -> int:
        """Gửi publish ping tới Google Hub cho toàn bộ các kênh active."""
        count = 0
        for cid, meta in self.channels_store.all_items().items():
            if self.stop_event.is_set():
                break
            if not meta.get("active", True):
                continue
            if ping_google_hub(cid):
                count += 1
        return count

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
        """Vòng lặp chính của scheduler."""
        logger.info("[Scheduler] Predictive Scheduler started with configurable polling")
        last_hub_pulse_at = 0.0
        while not self.stop_event.is_set():
            now = time.time()
            active_cids = self.get_active_channels_now()

            # Pulse ping định kỳ 60s/lần cho Google Hub để giữ cho WebSub luôn tươi mới
            if now - last_hub_pulse_at >= 60.0:
                last_hub_pulse_at = now
                self.ping_all_active_hubs_async()

            if active_cids:
                # GIAI ĐOẠN 1: Micro-Polling trong cửa sổ dự đoán
                for cid in active_cids:
                    if self.stop_event.is_set():
                        break
                    self.poll_channel_via_api(cid, source="API_PREDICTIVE", max_results=1)

                # Đọc lại khoảng cách quét sau mỗi lượt.
                self._wake_event.wait(timeout=self.settings()["poll_interval_seconds"])
                self._wake_event.clear()
            else:
                # GIAI ĐOẠN 2: Ngoài cửa sổ dự đoán -> Safety Net
                if now - self._last_safety_net_at >= self.safety_net_interval:
                    self.run_safety_net_check()

                # GIAI ĐOẠN 3: Kiểm tra định kỳ 3 ngày tự động tính lại lịch
                self._check_and_run_periodic_relearn()

                # Ngủ ngắn 5 giây để kiểm tra xem đã đến giờ mở cửa sổ dự đoán tiếp theo chưa
                self._wake_event.wait(timeout=5.0)
                self._wake_event.clear()

        logger.info("[Scheduler] Predictive Scheduler stopped")
