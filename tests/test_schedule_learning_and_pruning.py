import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from youtube_monitor.predictive_scheduler import (
    MAX_CONSECUTIVE_WINDOW_MISSES,
    RELEARN_INTERVAL_SECONDS,
    PredictiveScheduler,
)
from youtube_monitor.schedule_learner import PollingWindow, ScheduleLearner


class _FakeChannelStore:
    def __init__(self, items):
        self._items = dict(items)

    def all_items(self):
        return dict(self._items)

    def get_meta(self, cid):
        return self._items.get(cid)

    def update_meta(self, cid, **kwargs):
        self._items.setdefault(cid, {}).update(kwargs)


class TestScheduleLearningAndPruning(unittest.TestCase):
    def test_relearn_interval_is_one_day(self):
        self.assertEqual(RELEARN_INTERVAL_SECONDS, 86400)

    def test_age_pruning_drops_timestamps_older_than_45_days(self):
        learner = ScheduleLearner("Asia/Ho_Chi_Minh")
        old_1 = "2026-08-01T02:00:00+00:00"
        old_2 = "2026-08-02T02:00:00+00:00"
        recent_1 = "2026-11-28T10:00:00+00:00"
        recent_2 = "2026-11-29T10:00:00+00:00"
        new_pub = "2026-11-30T10:00:00+00:00"

        hist, wins, _ = learner.update_history_and_recluster(
            [old_1, old_2, recent_1, recent_2],
            new_pub,
            existing_windows=[],
            max_age_days=45,
        )
        self.assertNotIn(old_1, hist)
        self.assertNotIn(old_2, hist)
        self.assertEqual(len(hist), 3)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0].expected_time, "17:00")

    def test_dead_learned_window_pruned_after_consecutive_misses_while_locked_kept(self):
        base_dt = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
        now_box = [base_dt]
        store = _FakeChannelStore({
            "UC_TEST": {
                "active": True,
                "timezone": "UTC",
                "schedule_learned": {
                    "history": [],
                    "predicted_windows": [
                        PollingWindow(
                            id="w_dead",
                            start_time="09:50",
                            end_time="10:10",
                            expected_time="10:00",
                            days=[0, 1, 2, 3, 4, 5, 6],
                            source="LEARNED",
                            locked=False,
                        ).to_dict(),
                        PollingWindow(
                            id="w_locked",
                            start_time="09:50",
                            end_time="10:10",
                            expected_time="10:00",
                            days=[0, 1, 2, 3, 4, 5, 6],
                            source="LEARNED",
                            locked=True,
                        ).to_dict(),
                    ],
                },
            }
        })
        sched = PredictiveScheduler(
            channels_store=store,
            key_manager=MagicMock(),
            on_video_detected=lambda *a: True,
            clock=lambda: now_box[0],
        )

        # Simulate MAX_CONSECUTIVE_WINDOW_MISSES consecutive days entering and expiring without detection
        for day_i in range(MAX_CONSECUTIVE_WINDOW_MISSES):
            in_win_dt = base_dt + timedelta(days=day_i)
            now_box[0] = in_win_dt
            active = sched.current_windows("UC_TEST", in_win_dt)
            self.assertTrue(active)

            expired_dt = in_win_dt + timedelta(minutes=25)
            now_box[0] = expired_dt
            sched.current_windows("UC_TEST", expired_dt)

        remaining_ids = [w["id"] for w in store.get_meta("UC_TEST")["schedule_learned"]["predicted_windows"]]
        self.assertNotIn("w_dead", remaining_ids)
        self.assertIn("w_locked", remaining_ids)

    def test_record_detection_resets_miss_count_and_learns_in_channel_timezone(self):
        in_win_dt = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)  # 10:00 America/New_York (UTC-5)
        store = _FakeChannelStore({
            "UC_NY": {
                "active": True,
                "timezone": "America/New_York",
                "schedule_learned": {
                    "history": ["2026-11-28T15:00:00+00:00"],
                    "predicted_windows": [
                        PollingWindow(
                            id="w_ny",
                            start_time="09:50",
                            end_time="10:10",
                            expected_time="10:00",
                            days=[0, 1, 2, 3, 4, 5, 6],
                            source="LEARNED",
                            miss_count=2,
                        ).to_dict(),
                    ],
                },
            }
        })
        sched = PredictiveScheduler(
            channels_store=store,
            key_manager=MagicMock(),
            on_video_detected=lambda *a: True,
            clock=lambda: in_win_dt,
        )
        # WebSub-style detection passing published_iso at a new hour (18:00 UTC = 13:00 NY)
        sched.record_detection("UC_NY", "vid_new_1", published_iso="2026-11-30T15:00:00+00:00")
        learned = store.get_meta("UC_NY")["schedule_learned"]
        self.assertIn("2026-11-30T15:00:00+00:00", learned["history"])
        self.assertEqual(learned["predicted_windows"][0]["miss_count"], 0)

        # New hour published at 20:00 UTC = 15:00 America/New_York
        sched.record_detection("UC_NY", "vid_new_2", published_iso="2026-11-30T20:00:00+00:00")
        sched.record_detection("UC_NY", "vid_new_3", published_iso="2026-12-01T20:00:00+00:00")
        expected_times = [w["expected_time"] for w in store.get_meta("UC_NY")["schedule_learned"]["predicted_windows"]]
        self.assertIn("15:00", expected_times)


if __name__ == "__main__":
    unittest.main()
