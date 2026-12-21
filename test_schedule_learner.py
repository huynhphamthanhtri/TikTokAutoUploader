from datetime import datetime, timezone
import unittest
from youtube_monitor.schedule_learner import (
    PollingWindow,
    ScheduleLearner,
    _time_str_to_minutes,
    _minutes_to_time_str,
    merge_time_ranges,
    is_time_in_windows,
)


class TestScheduleLearner(unittest.TestCase):
    def test_time_conversions(self):
        self.assertEqual(_time_str_to_minutes("18:00"), 18 * 60)
        self.assertEqual(_time_str_to_minutes("00:15"), 15)
        self.assertEqual(_minutes_to_time_str(18 * 60 + 5), "18:05")
        self.assertEqual(_minutes_to_time_str(0), "00:00")

    def test_merge_time_ranges(self):
        ranges = [(1070, 1090), (1085, 1110), (1200, 1220)]
        merged = merge_time_ranges(ranges)
        self.assertEqual(merged, [(1070, 1110), (1200, 1220)])

    def test_is_time_in_windows(self):
        win = PollingWindow(
            id="test_win",
            start_time="17:50",
            end_time="18:10",
            days=[0, 1, 2, 3, 4, 5, 6],
            enabled=True,
        )
        # 18:00 UTC+7 on a Monday (2026-09-07 is Monday)
        dt_inside = datetime.fromisoformat("2026-09-07T18:00:00+07:00")
        self.assertTrue(is_time_in_windows(dt_inside, [win], tz_str="Asia/Ho_Chi_Minh"))

        # 17:45 (Before window)
        dt_before = datetime.fromisoformat("2026-09-07T17:45:00+07:00")
        self.assertFalse(is_time_in_windows(dt_before, [win], tz_str="Asia/Ho_Chi_Minh"))

        # 18:15 (After window)
        dt_after = datetime.fromisoformat("2026-09-07T18:15:00+07:00")
        self.assertFalse(is_time_in_windows(dt_after, [win], tz_str="Asia/Ho_Chi_Minh"))

    def test_analyze_timestamps_clustering(self):
        learner = ScheduleLearner(timezone_str="Asia/Ho_Chi_Minh")
        # Simulate 10 videos published around 18:00 (11:00 UTC) and 5 videos around 12:00 (05:00 UTC)
        timestamps = [
            "2026-08-01T11:02:00Z",
            "2026-08-02T10:58:00Z",
            "2026-08-03T11:05:00Z",
            "2026-08-04T11:00:00Z",
            "2026-08-05T10:59:00Z",
            "2026-08-06T11:01:00Z",
            "2026-08-07T11:04:00Z",
            "2026-08-08T11:00:00Z",
            "2026-08-09T10:57:00Z",
            "2026-08-10T11:03:00Z",
            # 12:00 group
            "2026-08-01T05:01:00Z",
            "2026-08-02T04:59:00Z",
            "2026-08-03T05:02:00Z",
            "2026-08-04T05:00:00Z",
        ]

        res = learner.analyze_timestamps(timestamps)
        windows = res["predicted_windows"]
        self.assertEqual(len(windows), 2)
        # Check that 18:00 and 12:00 clusters are detected
        expected_times = {w["expected_time"] for w in windows}
        self.assertTrue(any("18:0" in t for t in expected_times))
        self.assertTrue(any("12:0" in t for t in expected_times))

    def test_locked_window_preservation(self):
        learner = ScheduleLearner(timezone_str="Asia/Ho_Chi_Minh")
        manual_win = PollingWindow(
            id="manual_custom",
            start_time="20:00",
            end_time="20:30",
            days=[0, 1, 2, 3, 4, 5, 6],
            enabled=True,
            locked=True,
            source="MANUAL",
        )

        history = ["2026-08-01T11:00:00Z", "2026-08-02T11:00:00Z"]
        new_ts = "2026-08-03T11:00:00Z"

        updated_history, final_windows, _ = learner.update_history_and_recluster(
            history, new_ts, [manual_win]
        )

        self.assertIn(new_ts, updated_history)
        # manual_win must be kept intact
        self.assertTrue(any(w.id == "manual_custom" and w.locked for w in final_windows))

    def test_circular_midnight_clustering_and_dynamic_margin(self):
        from youtube_monitor.schedule_learner import compute_dynamic_window_margin

        learner = ScheduleLearner(timezone_str="UTC")
        # Midnight wrap cluster: 23:58..00:02 across 10 days -> must merge into ~00:00 with tight ±3m margin
        ts_midnight = [
            f"2026-12-{d:02d}T23:59:00Z" if d % 2 == 0 else f"2026-12-{d:02d}T00:01:00Z"
            for d in range(1, 11)
        ]
        res = learner.analyze_timestamps(ts_midnight)
        wins = res["predicted_windows"]
        self.assertEqual(len(wins), 1)
        w = wins[0]
        self.assertIn(w["expected_time"], ("23:59", "00:00", "00:01"))
        self.assertEqual(w["margin_minutes"], 4)  # std=1.0, p90=1.0 -> ceil(2*1 + 2) = 4
        self.assertEqual(res["explained_ratio"], 1.0)
        self.assertIsNotNone(res["day_gap_median_hours"])

        # Exact-on-the-dot schedule -> floor ±3m; noisy cluster -> capped ±15m
        self.assertEqual(compute_dynamic_window_margin(0.2, 0.3), 3)
        self.assertEqual(compute_dynamic_window_margin(18.0, 26.0), 15)

        ts_exact = [f"2026-12-{d:02d}T10:00:05Z" for d in range(1, 15)]
        res_exact = learner.analyze_timestamps(ts_exact)
        self.assertEqual(res_exact["predicted_windows"][0]["margin_minutes"], 3)
        self.assertEqual(res_exact["predicted_windows"][0]["start_time"], "09:57")
        self.assertEqual(res_exact["predicted_windows"][0]["end_time"], "10:03")
        self.assertGreaterEqual(res_exact["confidence_score"], 0.95)


if __name__ == "__main__":
    unittest.main()
