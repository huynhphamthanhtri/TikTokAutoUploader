import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main
from youtube_monitor import core as yt_core


class TestBatchDistributeChannels(unittest.TestCase):
    def test_plan_round_robin_deduplicates_and_spreads_evenly(self):
        channels = ["https://yt/@c1", "https://yt/@c2", "https://yt/@c1", "https://yt/@c3", "https://yt/@c4"]
        targets = [("P1", "/f1"), ("P2", "/f2")]
        plan = yt_core.plan_channel_distribution(channels, targets, mode="round_robin")

        self.assertEqual(len(plan["assignments"]), 4)
        self.assertEqual(plan["unassigned"], [])
        self.assertEqual(
            [(a["channel_input"], a["profile_name"]) for a in plan["assignments"]],
            [
                ("https://yt/@c1", "P1"),
                ("https://yt/@c2", "P2"),
                ("https://yt/@c3", "P1"),
                ("https://yt/@c4", "P2"),
            ],
        )

    def test_plan_only_unlinked_profiles_skips_profiles_with_existing_channels(self):
        channels = ["ch1", "ch2"]
        targets = [("P_Has", "/f1"), ("P_Empty1", "/f2"), ("P_Empty2", "/f3")]
        plan = yt_core.plan_channel_distribution(
            channels,
            targets,
            existing_channel_counts={"P_Has": 2, "P_Empty1": 0},
            only_unlinked_profiles=True,
            mode="round_robin",
        )
        self.assertEqual(plan["eligible_profiles"], ["P_Empty1", "P_Empty2"])
        self.assertEqual([a["profile_name"] for a in plan["assignments"]], ["P_Empty1", "P_Empty2"])

    def test_plan_one_to_one_leaves_extra_channels_unassigned(self):
        plan = yt_core.plan_channel_distribution(
            ["c1", "c2", "c3"],
            [("P1", "/f1"), ("P2", "/f2")],
            mode="one_to_one",
        )
        self.assertEqual(len(plan["assignments"]), 2)
        self.assertEqual(plan["unassigned"], ["c3"])

    def test_batch_distribute_channels_executes_and_reports_progress(self):
        fake_store = MagicMock()
        fake_store.all_items.return_value = {"UC_OLD": {"profile_name": "P_Has"}}
        progress_events = []

        with patch.object(yt_core, "channels_store", fake_store), \
             patch.object(yt_core, "add_channel_for_profile", side_effect=[(True, "UC1"), (False, "Bad link")]) as mock_add:
            res = yt_core.batch_distribute_channels(
                ["@c1", "@c2"],
                [("P_Has", "/f0"), ("P1", "/f1"), ("P2", "/f2")],
                only_unlinked_profiles=True,
                mode="round_robin",
                progress_callback=lambda idx, total, ch, pn, ok, msg: progress_events.append((idx, total, pn, ok)),
            )

        self.assertEqual(res["total_planned"], 2)
        self.assertEqual(len(res["added"]), 1)
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(mock_add.call_count, 2)
        self.assertEqual(progress_events, [(1, 2, "P1", True), (2, 2, "P2", False)])

    def test_main_youtube_handlers_wired(self):
        self.assertIn("plan_distribute_channels", main.youtube_monitor_handlers)
        self.assertIn("batch_distribute_channels", main.youtube_monitor_handlers)


if __name__ == "__main__":
    unittest.main()
