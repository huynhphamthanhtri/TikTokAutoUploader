import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main
from profile_table_engine import build_row_model, calculate_filter_chip_counts


class TestChannelFilterAndBatchStart(unittest.TestCase):
    def test_build_row_model_and_chip_counts_with_channel_counts(self):
        profiles = {
            "RT 1": {"running": False, "config": {"tiktok_id": "rt1", "folder_path": "/a"}, "ui": {}},
            "NoChan": {"running": False, "config": {"tiktok_id": "nc", "folder_path": "/b"}, "ui": {}},
        }
        ch_counts = {"RT 1": 2}
        m1 = build_row_model("RT 1", profiles["RT 1"], channel_counts=ch_counts)
        m2 = build_row_model("NoChan", profiles["NoChan"], channel_counts=ch_counts)

        self.assertEqual(m1["values"][10], "📺 2 kênh")
        self.assertTrue(m1["filter_keys"]["has_yt_channel"])
        self.assertEqual(m2["values"][10], "⚪ Chưa gắn")
        self.assertFalse(m2["filter_keys"]["has_yt_channel"])

        counts = calculate_filter_chip_counts(["RT 1", "NoChan"], profiles, channel_counts=ch_counts)
        self.assertEqual(counts["ALL"], 2)
        self.assertEqual(counts["HAS_CHANNEL"], 1)

    def test_get_profile_channel_counts_matches_profile_name_and_folder(self):
        fake_store = MagicMock()
        fake_store.all_items.return_value = {
            "UC1": {"profile_name": "RT 1", "folder": r"H:\Videos\RT1"},
            "UC2": {"profile_name": "", "folder": r"H:\Videos\Legacy"},
            "UC3": {"profile_name": "Other", "folder": r"H:\Videos\Other"},
        }
        mock_profiles = {
            "RT 1": {"config": {"folder_path": r"H:\Videos\RT1"}},
            "LegacyProf": {"config": {"folder_path": r"H:\Videos\Legacy"}},
        }
        with patch.object(main, "profiles", mock_profiles), \
             patch("youtube_monitor.core.channels_store", fake_store):
            res = main.get_profile_channel_counts()

        self.assertEqual(res.get("RT 1"), 1)
        self.assertEqual(res.get("LegacyProf"), 1)
        self.assertEqual(res.get("Other"), 1)

    def test_thread_sequential_start_skips_profiles_without_channel(self):
        mock_profiles = {
            "RT 1": {"running": False, "config": {"folder_path": "/a"}, "ui": {}},
            "NoChan": {"running": False, "config": {"folder_path": "/b"}, "ui": {}},
        }
        snap_ok = MagicMock(can_start=True, blocking_reason="")
        with patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "_build_profile_snapshot", return_value=snap_ok), \
             patch.object(main, "batch_start_preflight", return_value=([("RT 1", snap_ok), ("NoChan", snap_ok)], [])), \
             patch.object(main, "get_profile_channel_counts", return_value={"RT 1": 1}), \
             patch.object(main, "start_profile") as mock_start, \
             patch.object(main, "_is_profile_ready_after_start", return_value=True), \
             patch.object(main, "update_status") as mock_status, \
             patch.object(main, "_set_start_buttons_state"), \
             patch.object(main, "root"):
            main._thread_sequential_start(["RT 1", "NoChan"], "Đã chọn")

        mock_start.assert_called_once_with("RT 1")
        status_msgs = [str(c.args[0]) for c in mock_status.call_args_list]
        self.assertTrue(any("NoChan" in m and "Chưa gắn kênh theo dõi" in m for m in status_msgs))


if __name__ == "__main__":
    unittest.main()
