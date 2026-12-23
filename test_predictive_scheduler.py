import threading
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock
import unittest

from youtube_monitor.key_manager import ApiKeyManager
from youtube_monitor.predictive_scheduler import PredictiveScheduler
from youtube_monitor.schedule_learner import PollingWindow


class MockChannelsStore:
    def __init__(self, channels=None):
        self._channels = channels or {}

    def all_items(self):
        return self._channels

    def get_meta(self, cid):
        return self._channels.get(cid)

    def update_meta(self, cid, **kwargs):
        if cid in self._channels:
            self._channels[cid].update(kwargs)


class TestPredictiveScheduler(unittest.TestCase):
    def test_scheduler_active_channels_now(self):
        # Set up a channel with a window covering right now
        now_dt = datetime.fromisoformat("2026-09-07T18:00:00+07:00")
        channel_meta = {
            "active": True,
            "timezone": "Asia/Ho_Chi_Minh",
            "manual_windows": [
                {
                    "id": "win1",
                    "start_time": "17:50",
                    "end_time": "18:10",
                    "days": [0, 1, 2, 3, 4, 5, 6],
                    "enabled": True,
                }
            ],
        }

        store = MockChannelsStore({"UC_TEST_1": channel_meta})
        key_mgr = ApiKeyManager(["KEY_TEST"])
        on_detected = MagicMock(return_value=True)

        scheduler = PredictiveScheduler(store, key_mgr, on_detected)

        # In window -> UC_TEST_1 is returned
        active = scheduler.get_active_channels_now(now_dt)
        self.assertIn("UC_TEST_1", active)

        # Out of window (18:30)
        out_dt = datetime.fromisoformat("2026-09-07T18:30:00+07:00")
        active_out = scheduler.get_active_channels_now(out_dt)
        self.assertNotIn("UC_TEST_1", active_out)

    def test_scheduler_fast_track_trigger(self):
        channel_meta = {"active": True, "manual_windows": []}
        store = MockChannelsStore({"UC_FAST": channel_meta})
        key_mgr = ApiKeyManager(["KEY_TEST"])
        on_detected = MagicMock(return_value=True)

        scheduler = PredictiveScheduler(store, key_mgr, on_detected)

        # Not in window
        out_dt = datetime.fromisoformat("2026-09-07T12:00:00+07:00")
        self.assertNotIn("UC_FAST", scheduler.get_active_channels_now(out_dt))

        # Trigger immediate poll via WebSub callback
        scheduler.trigger_immediate_poll("UC_FAST")
        active = scheduler.get_active_channels_now(out_dt)
        self.assertIn("UC_FAST", active)

    def test_scheduler_poll_channel_via_api(self):
        channel_meta = {"active": True, "uploads_playlist_id": "UU_TEST"}
        store = MockChannelsStore({"UC_TEST": channel_meta})
        key_mgr = ApiKeyManager(["KEY_TEST"])

        # Mock youtube client
        mock_yt = MagicMock()
        mock_list_req = MagicMock()
        mock_list_req.execute.return_value = {
            "items": [
                {
                    "snippet": {"publishedAt": "2026-09-07T11:00:00Z"},
                    "contentDetails": {"videoId": "VID_123"},
                }
            ]
        }
        mock_yt.playlistItems().list.return_value = mock_list_req
        key_mgr.get_youtube_client = MagicMock(return_value=mock_yt)

        detected_calls = []

        def on_detected(cid, vid, pub, det, src):
            detected_calls.append((cid, vid, src))
            return True

        scheduler = PredictiveScheduler(store, key_mgr, on_detected)
        count = scheduler.poll_channel_via_api("UC_TEST", source="API_PREDICTIVE")

        self.assertEqual(count, 1)
        self.assertEqual(len(detected_calls), 1)
        self.assertEqual(detected_calls[0], ("UC_TEST", "VID_123", "API_PREDICTIVE"))

    def test_api_predictive_uses_activities_and_daily_date_rollover(self):
        channel_meta = {
            "active": True,
            "timezone": "Asia/Ho_Chi_Minh",
            "uploads_playlist_id": "UU_PRED",
            "schedule_learned": {
                "last_analyzed_at": "2026-12-21T16:59:00+00:00",  # 23:59 VN on 2026-12-21
                "last_daily_eval_date": "2026-12-21",
            },
        }
        store = MockChannelsStore({"UC_PRED": channel_meta})
        key_mgr = ApiKeyManager(["K1", "K2"])
        detected = []
        clock_val = [datetime.fromisoformat("2026-12-21T23:59:30+07:00")]
        sched = PredictiveScheduler(store, key_mgr, lambda c, v, p, d, s: detected.append((c, v, s)) or True, clock=lambda: clock_val[0])

        # 1. API_PREDICTIVE hits /activities endpoint (same ~92ms fast path as HOT)
        seen_urls = []

        def fake_get(url, params=None, timeout=None):
            seen_urls.append(url)
            r = MagicMock(status_code=200)
            r.json.return_value = {
                "items": [{
                    "snippet": {"publishedAt": "2026-12-21T16:59:25Z"},
                    "contentDetails": {"upload": {"videoId": "PRED_ACT_1"}},
                }]
            }
            return r

        sched._api_session.get = MagicMock(side_effect=fake_get)
        cnt = sched.poll_channel_via_api("UC_PRED", source="API_PREDICTIVE", max_results=1)
        self.assertEqual(cnt, 1)
        self.assertTrue(any("/activities" in u for u in seen_urls))
        self.assertEqual(detected, [("UC_PRED", "PRED_ACT_1", "API_PREDICTIVE")])

        # 2. Same calendar day (23:59 VN) -> does NOT need daily eval; after midnight (00:01 VN) -> MUST eval
        self.assertFalse(sched._channel_needs_daily_eval(channel_meta, clock_val[0]))
        clock_val[0] = datetime.fromisoformat("2026-12-22T00:01:00+07:00")
        self.assertTrue(sched._channel_needs_daily_eval(channel_meta, clock_val[0]))

    def test_core_uses_hot_direct_for_api_predictive(self):
        from unittest.mock import patch
        from youtube_monitor import core as yt_core

        dispatched = []
        enqueued = []

        class FakeStore:
            def get_meta(self, _cid):
                return {"active": True, "profile_name": "RT 1", "seen": set()}

            def should_reject_by_watermark(self, *_a):
                return False

            def update_watermark(self, *_a):
                pass

        with patch.object(yt_core, "channels_store", FakeStore()), \
             patch.object(yt_core, "_monitor_started", True), \
             patch.object(yt_core, "_is_hot_channel", return_value=False), \
             patch.object(yt_core, "_try_pending", return_value=True), \
             patch.object(yt_core, "_safe_trigger_prewarm_profile"), \
             patch.object(yt_core, "_dispatch_hot_download_direct", side_effect=lambda *a: dispatched.append(a)), \
             patch.object(yt_core, "_get_video_state_store") as mock_vs, \
             patch.object(yt_core, "download_queue") as mock_q:
            mock_vs.return_value.register_detection.return_value = (True, {})
            mock_q.put = lambda x: enqueued.append(x)  # plain function (no assert_called)
            ok = yt_core._register_detected_video("UC_SCHED", "VID_DIRECT_1", "", "", "API_PREDICTIVE")

        self.assertTrue(ok)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(enqueued, [])

    def test_current_windows_uses_dynamic_margin_minutes_and_lookahead(self):
        class MemStore:
            def __init__(self, data):
                self._data = data

            def all_items(self):
                return self._data

            def get_meta(self, cid):
                return self._data.get(cid)

            def update_meta(self, cid, **kw):
                self._data[cid].update(kw)

        store = MemStore({
            "UC_DYN": {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "schedule_learned": {
                    "predicted_windows": [
                        {
                            "id": "dyn_1700",
                            "expected_time": "17:00",
                            "start_time": "16:57",
                            "end_time": "17:03",
                            "days": [0, 1, 2, 3, 4, 5, 6],
                            "enabled": True,
                            "source": "LEARNED",
                            "margin_minutes": 3,
                        }
                    ]
                },
            },
            "UC_LEGACY": {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "schedule_learned": {
                    "predicted_windows": [
                        {
                            "id": "leg_1700",
                            "expected_time": "17:00",
                            "start_time": "16:50",
                            "end_time": "17:10",
                            "days": [0, 1, 2, 3, 4, 5, 6],
                            "enabled": True,
                            "source": "LEARNED",
                        }
                    ]
                },
            },
        })
        settings = {"poll_interval_seconds": 0.5, "window_before_minutes": 10, "window_after_minutes": 10, "stop_after_detection": True}
        sched = PredictiveScheduler(store, None, lambda *a: True, settings_provider=lambda: settings)

        # At 16:55 VN: dynamic ±3m is CLOSED, legacy ±10m is OPEN
        dt_1655 = datetime.fromisoformat("2026-12-22T16:55:00+07:00")
        self.assertEqual(sched.current_windows("UC_DYN", dt_1655), {})
        self.assertTrue(sched.current_windows("UC_LEGACY", dt_1655))

        # Lookahead 120s at 16:55:00 -> 16:57:00 hits dynamic ±3m window!
        self.assertIn("UC_DYN", sched.get_upcoming_or_active_channel_ids(lookahead_seconds=120.0, dt=dt_1655))
        self.assertNotIn("UC_DYN", sched.get_upcoming_or_active_channel_ids(lookahead_seconds=60.0, dt=dt_1655))
        # Probing future lookahead MUST NOT mutate _active_learned_occurrences for UC_DYN
        self.assertNotIn(("UC_DYN", "dyn_1700", "2026-12-22"), sched._active_learned_occurrences)

        # Inside 16:57–17:03: OPEN; at 17:04: CLOSED
        dt_1658 = datetime.fromisoformat("2026-12-22T16:58:00+07:00")
        dt_1704 = datetime.fromisoformat("2026-12-22T17:04:00+07:00")
        self.assertTrue(sched.current_windows("UC_DYN", dt_1658))
        self.assertEqual(sched.current_windows("UC_DYN", dt_1704), {})

        # Legacy window still respects global settings override (e.g. ±3m)
        settings["window_before_minutes"] = 3
        settings["window_after_minutes"] = 3
        self.assertEqual(sched.current_windows("UC_LEGACY", dt_1655), {})

    def test_extract_video_id_and_fetch_publish_time(self):
        from unittest.mock import patch
        from youtube_monitor import core as yt_core

        self.assertEqual(yt_core.extract_youtube_video_id("https://www.youtube.com/watch?v=2SKtgzKlkgU&t=5s"), "2SKtgzKlkgU")
        self.assertEqual(yt_core.extract_youtube_video_id("https://youtube.com/shorts/2SKtgzKlkgU?feature=share"), "2SKtgzKlkgU")
        self.assertEqual(yt_core.extract_youtube_video_id("https://youtu.be/2SKtgzKlkgU"), "2SKtgzKlkgU")
        self.assertEqual(yt_core.extract_youtube_video_id("2SKtgzKlkgU"), "2SKtgzKlkgU")
        self.assertEqual(yt_core.extract_youtube_video_id("https://example.com/not-a-video"), "")

        fake_resp = {
            "items": [{
                "id": "2SKtgzKlkgU",
                "snippet": {
                    "title": "Test Video",
                    "channelId": "UC_TEST",
                    "channelTitle": "Test Channel",
                    "publishedAt": "2026-12-21T19:18:08Z",
                    "liveBroadcastContent": "none",
                },
                "contentDetails": {"duration": "PT46S"},
                "status": {"privacyStatus": "public"},
                "liveStreamingDetails": {},
            }]
        }
        with patch.object(yt_core, "execute_api_request", return_value=fake_resp):
            info = yt_core.fetch_video_publish_time("https://youtube.com/shorts/2SKtgzKlkgU")
        self.assertTrue(info["ok"])
        self.assertEqual(info["video_id"], "2SKtgzKlkgU")
        self.assertEqual(info["published_at_utc"], "2026-12-21T19:18:08Z")
        self.assertEqual(info["published_at_local"], "2026-12-22 02:18:08 (UTC+7)")
        self.assertEqual(info["duration_seconds"], 46.0)
        self.assertEqual(info["privacy_status"], "public")

    def test_reanalyze_all_channels_schedules_isolated_and_preserves_locked(self):
        from unittest.mock import patch
        from youtube_monitor import core as yt_core

        class MemStore:
            def __init__(self, data):
                self._data = data
                self.save_count = 0

            def all_items(self):
                return self._data

            def get_meta(self, cid):
                return self._data.get(cid)

            def update_meta(self, cid, **kw):
                if cid in self._data:
                    self._data[cid].update(kw)

            def save_now(self):
                self.save_count += 1

        # 15 videos around 10:01 VN (03:01 UTC) + 15 videos around 16:00 VN (09:00 UTC)
        items_ok = []
        for day in range(1, 16):
            items_ok.append({"snippet": {"publishedAt": f"2026-12-{day:02d}T03:01:{day % 50:02d}Z"}})
            items_ok.append({"snippet": {"publishedAt": f"2026-12-{day:02d}T09:00:{day % 10:02d}Z"}})

        cid_ok = "UC" + "A" * 22
        cid_fail = "UC" + "B" * 22
        cid_paused = "UC" + "C" * 22
        manual_win = {
            "id": "m_1800",
            "start_time": "17:50",
            "end_time": "18:10",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "enabled": True,
            "source": "MANUAL",
            "locked": True,
        }
        locked_learned = {
            "id": "lk_2000",
            "expected_time": "20:00",
            "start_time": "19:55",
            "end_time": "20:05",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "enabled": True,
            "source": "LEARNED",
            "locked": True,
        }
        store = MemStore({
            cid_ok: {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "manual_windows": [manual_win],
                "schedule_learned": {"predicted_windows": [locked_learned]},
            },
            cid_fail: {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "schedule_learned": {"predicted_windows": []},
            },
            cid_paused: {
                "active": False,
                "timezone": "Asia/Ho_Chi_Minh",
            },
        })

        def fake_exec(req_builder, action_desc="", **_kw):
            if cid_fail in action_desc:
                raise RuntimeError("HTTP 404 playlist not found")
            return {"items": items_ok}

        progress_events = []
        with patch.object(yt_core, "channels_store", store), \
             patch.object(yt_core, "_sync_api_key_manager_if_needed"), \
             patch.object(yt_core.api_key_manager, "get_keys", return_value=["KEY_FAKE"]), \
             patch.object(yt_core, "execute_api_request", side_effect=fake_exec):
            summary = yt_core.reanalyze_all_channels_schedules(
                progress_callback=lambda d, t, c, ok, _i: progress_events.append((d, t, c, ok)),
                max_workers=2,
            )

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["total"], 2)  # skips cid_paused
        self.assertEqual(summary["updated"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertEqual(summary["errors"][0]["channel_id"], cid_fail)
        self.assertEqual(store.save_count, 1)  # saved once at the end
        self.assertEqual(len(progress_events), 2)

        # MANUAL + LOCKED learned window preserved + new 10:01 & 16:00 windows learned
        meta_ok = store.get_meta(cid_ok)
        self.assertEqual(meta_ok["manual_windows"], [manual_win])
        learned = meta_ok["schedule_learned"]
        self.assertTrue(learned.get("last_daily_eval_date"))
        preds = learned.get("predicted_windows") or []
        self.assertTrue(any(w.get("id") == "lk_2000" and w.get("locked") for w in preds))
        times = {w.get("expected_time") for w in preds}
        self.assertTrue(any(t in times for t in ("10:01", "10:00")))
        self.assertIn("16:00", times)

        # Missing API key returns clean error without crashing
        with patch.object(yt_core, "channels_store", store), \
             patch.object(yt_core, "_sync_api_key_manager_if_needed"), \
             patch.object(yt_core.api_key_manager, "get_keys", return_value=[]):
            no_key_res = yt_core.reanalyze_all_channels_schedules()
        self.assertFalse(no_key_res["ok"])
        self.assertIn("API key", no_key_res["error"])

    def test_concurrent_poll_non_blocking_slow_channel_and_pool_size_64(self):
        # 1. HTTPAdapter pool size matches max_workers=64
        https_adapter = PredictiveScheduler(MockChannelsStore({}), ApiKeyManager(["K1"]), lambda *a: True)._api_session.get_adapter("https://www.googleapis.com")
        self.assertEqual(https_adapter._pool_connections, 64)
        self.assertEqual(https_adapter._pool_maxsize, 64)

        # 2. One slow channel (0.8s) MUST NOT block sibling healthy channel from polling every 0.1s
        now_dt = datetime.fromisoformat("2026-12-22T18:00:00+07:00")
        win = [{
            "id": "w1",
            "start_time": "17:50",
            "end_time": "18:10",
            "days": [0, 1, 2, 3, 4, 5, 6],
            "enabled": True,
        }]
        store = MockChannelsStore({
            "UC_SLOW": {"active": True, "timezone": "Asia/Ho_Chi_Minh", "manual_windows": win},
            "UC_FAST": {"active": True, "timezone": "Asia/Ho_Chi_Minh", "manual_windows": win},
        })
        sched = PredictiveScheduler(
            store,
            ApiKeyManager(["K1"]),
            lambda *a: False,
            settings_provider=lambda: {"poll_interval_seconds": 0.1, "stop_after_detection": False},
            clock=lambda: now_dt,
        )
        counts = {"UC_SLOW": 0, "UC_FAST": 0}
        lock = threading.Lock()
        slow_entered = threading.Event()
        release_slow = threading.Event()

        def fake_poll(cid, **_kw):
            with lock:
                counts[cid] += 1
            if cid == "UC_SLOW":
                slow_entered.set()
                release_slow.wait(timeout=2.0)
            return 0

        sched.poll_channel_via_api = fake_poll
        sched.run_safety_net_check = lambda: 0
        t = threading.Thread(target=sched.run_loop, daemon=True)
        t.start()
        try:
            self.assertTrue(slow_entered.wait(timeout=1.0))
            time.sleep(0.45)  # UC_SLOW is still blocked!
            with lock:
                fast_while_slow_blocked = counts["UC_FAST"]
                slow_calls = counts["UC_SLOW"]
        finally:
            release_slow.set()
            sched.stop_event.set()
            sched._wake_event.set()
            t.join(timeout=2.0)

        self.assertGreaterEqual(fast_while_slow_blocked, 3, f"UC_FAST blocked by UC_SLOW: {counts}")
        self.assertEqual(slow_calls, 1, "Inflight slow channel must not pile up duplicate polls")

    def test_activities_playlist_interleaving_2_to_1_and_empty_fallback(self):
        now_dt = datetime.fromisoformat("2026-12-22T22:00:00+07:00")
        store = MockChannelsStore({
            "UC_INT": {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "manual_windows": [{"id": "w1", "start_time": "21:55", "end_time": "22:05", "days": [0, 1, 2, 3, 4, 5, 6], "enabled": True}],
            }
        })
        sched = PredictiveScheduler(
            store,
            ApiKeyManager(["K1"]),
            lambda *a: False,
            settings_provider=lambda: {"poll_interval_seconds": 0.5, "stop_after_detection": False},
            clock=lambda: now_dt,
        )
        # Force REST path (not mocked google client)
        sched._use_mocked_google_client = lambda: False
        calls = []

        def fake_act(channel_id, max_results, action_desc="", max_key_rotations=3):
            calls.append("activities")
            if len(calls) == 2:
                return {"items": []}  # trigger immediate fallback!
            return {"items": [{"contentDetails": {"videoId": "V_OLD"}, "snippet": {"publishedAt": "2026-12-22T12:00:00Z"}}]}

        def fake_pl(uploads_id, max_results, action_desc="", max_key_rotations=3):
            calls.append("playlistItems")
            return {"items": [{"contentDetails": {"videoId": "V_OLD"}, "snippet": {"publishedAt": "2026-12-22T12:00:00Z"}}]}

        sched._fetch_activities_rest = fake_act
        sched._fetch_playlist_items_rest = fake_pl

        sched.poll_channel_via_api("UC_INT", source="API_PREDICTIVE", max_results=3, prefer_activities=True)
        sched.poll_channel_via_api("UC_INT", source="API_PREDICTIVE", max_results=3, prefer_activities=True)
        sched.poll_channel_via_api("UC_INT", source="API_PREDICTIVE", max_results=3, prefer_activities=True)
        # Call 1 -> activities; Call 2 -> activities (empty) -> fallback playlistItems; Call 3 -> interleaved playlistItems
        self.assertEqual(calls, ["activities", "activities", "playlistItems", "playlistItems"])

    def test_window_health_heartbeat_and_warning_no_key_log(self):
        now_dt = datetime.fromisoformat("2026-12-22T22:00:00+07:00")
        store = MockChannelsStore({
            "UC_WH": {
                "active": True,
                "timezone": "Asia/Ho_Chi_Minh",
                "manual_windows": [{"id": "w1", "start_time": "21:55", "end_time": "22:05", "days": [0, 1, 2, 3, 4, 5, 6], "enabled": True}],
            }
        })
        emitted = []
        sched = PredictiveScheduler(
            store,
            ApiKeyManager([]),
            lambda *a: False,
            settings_provider=lambda: {"poll_interval_seconds": 0.1, "stop_after_detection": False},
            clock=lambda: now_dt,
            log_fn=emitted.append,
        )
        with self.assertLogs("youtube_monitor.predictive_scheduler", level="WARNING") as cm:
            sched._log_no_key_throttled("API_PREDICTIVE")
        self.assertTrue(any("WARNING" in msg and "chưa có YouTube API key" in msg for msg in cm.output))
        self.assertTrue(any("chưa có YouTube API key" in msg for msg in emitted))

        # Trigger WindowHealth log by backdating _wh_window_start > 30s
        sched._wh_last_tick_mono = time.monotonic() - 0.5
        sched._wh_window_start = time.monotonic() - 31.0
        sched._wh_req_count = 12
        sched.poll_channel_via_api = lambda *a, **kw: 0
        sched.run_safety_net_check = lambda: 0
        with self.assertLogs("youtube_monitor.predictive_scheduler", level="INFO") as cm_info:
            t = threading.Thread(target=sched.run_loop, daemon=True)
            t.start()
            time.sleep(0.15)
            sched.stop_event.set()
            sched._wake_event.set()
            t.join(timeout=2.0)
        self.assertTrue(any("WindowHealth:" in msg and "req=12/" in msg and "max_gap=" in msg and "err=0/60s" in msg for msg in cm_info.output), cm_info.output)
        self.assertTrue(any("WindowHealth:" in msg and "req=12/" in msg for msg in emitted), emitted)

    def test_api_hot_poll_continues_after_detection_in_active_window(self):
        """Tái hiện bug P0 Máy 1 (20:48:35 req=0/30s): API_HOT_POLL phải quét tiếp dù cửa sổ lịch đã completed."""
        from datetime import datetime, timezone
        from youtube_monitor.predictive_scheduler import PredictiveScheduler

        now_dt = datetime(2026, 12, 23, 13, 48, 24, tzinfo=timezone.utc)  # 20:48 ICT
        cid = "UCaaFDideMQlPqtZized4kIQ"
        meta = {
            "active": True,
            "hot_poll": True,
            "timezone": "Asia/Ho_Chi_Minh",
            "last_known_video_id": "OLDVID00001",
            "seen": set(),
            "manual_windows": [
                {
                    "id": "w_2045",
                    "start_time": "20:40",
                    "end_time": "21:10",
                    "days": [0, 1, 2, 3, 4, 5, 6],
                    "enabled": True,
                    "source": "MANUAL",
                    "locked": True,
                }
            ],
        }

        class _Store:
            def all_items(self):
                return {cid: meta}

            def get_meta(self, c):
                return meta if c == cid else {}

            def update_meta(self, c, **kw):
                if c == cid:
                    meta.update(kw)

        feed = {"items": [{"contentDetails": {"videoId": "E2JEVo13S_Q", "videoPublishedAt": "2026-12-23T13:48:23Z"}}]}
        seen_vids = []

        class _KM:
            def get_active_keys(self):
                return ["FAKE_KEY"]

            def get_keys(self):
                return ["FAKE_KEY"]

            def execute_with_pool(self, fn, action_desc=""):
                return feed

        def _on_det(c, v, p, d, src):
            seen_vids.append((v, src))
            meta["seen"].add(v)
            return True

        sched = PredictiveScheduler(
            channels_store=_Store(),
            key_manager=_KM(),
            on_video_detected=_on_det,
            settings_provider=lambda: {"poll_interval_seconds": 0.5, "stop_after_detection": True},
            clock=lambda: now_dt,
        )
        sched._use_mocked_google_client = lambda: False
        sched._fetch_activities_rest = lambda **kw: feed
        sched._fetch_playlist_items_rest = lambda **kw: feed
        sched._has_usable_api_key = lambda: True

        # Video #1 completes the active window
        self.assertEqual(sched.poll_channel_via_api(cid, source="API_HOT_POLL"), 1)
        self.assertTrue(sched._window_completed(cid))

        # Video #2 arrives while window is marked completed:
        # - API_PREDICTIVE MUST respect stop_after_detection and skip
        feed = {"items": [{"contentDetails": {"videoId": "5phxlwqo1Mg", "videoPublishedAt": "2026-12-23T13:48:59Z"}}]}
        self.assertEqual(sched.poll_channel_via_api(cid, source="API_PREDICTIVE"), 0)
        # - API_HOT_POLL MUST keep polling and catch video #2 & video #3!
        self.assertEqual(sched.poll_channel_via_api(cid, source="API_HOT_POLL"), 1)
        feed = {"items": [{"contentDetails": {"videoId": "jj-AXaIHdws", "videoPublishedAt": "2026-12-23T13:50:22Z"}}]}
        self.assertEqual(sched.poll_channel_via_api(cid, source="API_HOT_POLL"), 1)
        self.assertEqual(seen_vids, [
            ("E2JEVo13S_Q", "API_HOT_POLL"),
            ("5phxlwqo1Mg", "API_HOT_POLL"),
            ("jj-AXaIHdws", "API_HOT_POLL"),
        ])

        # Burst of 2 new videos in ONE API_HOT_POLL response -> both caught immediately (no break!)
        feed = {
            "items": [
                {"contentDetails": {"videoId": "BURST_NEW_2", "videoPublishedAt": "2026-12-23T13:51:01Z"}},
                {"contentDetails": {"videoId": "BURST_OLD_1", "videoPublishedAt": "2026-12-23T13:51:00Z"}},
            ]
        }
        self.assertEqual(sched.poll_channel_via_api(cid, source="API_HOT_POLL"), 2)
        self.assertEqual([v for v, _ in seen_vids[-2:]], ["BURST_OLD_1", "BURST_NEW_2"])

    def test_api_hot_poll_run_loop_keeps_polling_after_window_completed(self):
        """Integration test trên run_loop() thật: hot_poll=True vẫn gọi API sau khi bắt video #1 trong cửa sổ lịch."""
        import threading
        import time
        from datetime import datetime, timezone
        from youtube_monitor.predictive_scheduler import PredictiveScheduler

        now_dt = datetime(2026, 12, 23, 13, 48, 24, tzinfo=timezone.utc)
        cid = "UCaaFDideMQlPqtZized4kIQ"
        meta = {
            "active": True,
            "hot_poll": True,
            "timezone": "Asia/Ho_Chi_Minh",
            "last_known_video_id": "OLDVID00000",
            "seen": set(),
            "manual_windows": [
                {
                    "id": "w_2045",
                    "start_time": "20:40",
                    "end_time": "21:10",
                    "days": [0, 1, 2, 3, 4, 5, 6],
                    "enabled": True,
                    "source": "MANUAL",
                    "locked": True,
                }
            ],
        }

        class _Store:
            def all_items(self):
                return {cid: meta}

            def get_meta(self, c):
                return meta if c == cid else {}

            def update_meta(self, c, **kw):
                if c == cid:
                    meta.update(kw)

        class _KM:
            def get_active_keys(self):
                return ["FAKE_KEY"]

            def get_keys(self):
                return ["FAKE_KEY"]

            def get_all_status(self):
                return [{"status": "ACTIVE"}]

        state = {"stage": 0, "poll_calls": 0}
        stages = [
            "E2JEVo13S_Q",
            "5phxlwqo1Mg",
            "jj-AXaIHdws",
        ]
        detected = []
        done_ev = threading.Event()
        stop_ev = threading.Event()

        def _fake_fetch(**_kw):
            state["poll_calls"] += 1
            idx = min(state["stage"], len(stages) - 1)
            vid = stages[idx]
            return {"items": [{"contentDetails": {"videoId": vid, "videoPublishedAt": "2026-12-23T13:48:23Z"}}]}

        def _on_det(c, v, p, d, src):
            detected.append((v, src))
            meta["seen"].add(v)
            state["stage"] += 1
            if len(detected) >= 3:
                done_ev.set()
            return True

        sched = PredictiveScheduler(
            channels_store=_Store(),
            key_manager=_KM(),
            on_video_detected=_on_det,
            stop_event=stop_ev,
            settings_provider=lambda: {
                "poll_interval_seconds": 0.1,
                "hot_poll_interval_seconds": 0.1,
                "stop_after_detection": True,
            },
            clock=lambda: now_dt,
        )
        sched._use_mocked_google_client = lambda: False
        sched._fetch_activities_rest = _fake_fetch
        sched._fetch_playlist_items_rest = _fake_fetch
        sched._has_usable_api_key = lambda: True
        sched.ping_all_active_hubs_async = lambda: False
        sched._last_safety_net_at = time.time() + 3600.0

        t = threading.Thread(target=sched.run_loop, daemon=True)
        t.start()
        try:
            self.assertTrue(done_ev.wait(timeout=3.0), f"poll_calls={state['poll_calls']} detected={detected}")
        finally:
            stop_ev.set()
            sched._wake_event.set()
            t.join(timeout=2.0)

        self.assertTrue(sched._window_completed(cid))
        self.assertGreaterEqual(state["poll_calls"], 3)
        self.assertEqual(detected, [
            ("E2JEVo13S_Q", "API_HOT_POLL"),
            ("5phxlwqo1Mg", "API_HOT_POLL"),
            ("jj-AXaIHdws", "API_HOT_POLL"),
        ])


if __name__ == "__main__":
    unittest.main()
