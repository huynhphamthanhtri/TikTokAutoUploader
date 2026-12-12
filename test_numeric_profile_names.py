"""Regression tests for numeric-only TikTok/account profile names (e.g. '12345', '00123').

Verifies the real Tkinter ttk.Treeview coercion bug is bypassed across:
- Main profile tree (iid = account_uuid)
- Monetization/Inspection trees (iid = profile_name)
- Batch start preflight (batch_start_preflight)
- Account import parsing (account_io.parse_data_into_records)
"""

import tkinter as tk
from tkinter import ttk
import unittest

import account_io
from profile_runtime_status import (
    AutomationState,
    OperationState,
    RuntimeSignals,
    UploadState,
    batch_start_preflight,
    build_runtime_snapshot,
)
from profile_table_engine import resolve_treeview_profile_name


class TestNumericProfileNames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._owns_root = tk._default_root is None
        if cls._owns_root:
            cls.root = tk.Tk()
            cls.root.withdraw()
        else:
            cls.root = tk._default_root

    @classmethod
    def tearDownClass(cls):
        if cls._owns_root and cls.root is not None:
            try:
                cls.root.destroy()
            except Exception:
                pass

    def setUp(self):
        self.tree = ttk.Treeview(self.root, columns=("name", "status"), show="headings")

    def tearDown(self):
        try:
            self.tree.destroy()
        except Exception:
            pass

    def test_treeview_numeric_and_leading_zero_names_resolved_via_uuid_iid(self):
        profiles_map = {
            "12345": {"config": {"account_uuid": "uuid-num-12345"}},
            "00123": {"config": {"account_uuid": "uuid-lz-00123"}},
        }
        self.tree.insert("", "end", iid="uuid-num-12345", values=("12345", "Đã dừng"))
        self.tree.insert("", "end", iid="uuid-lz-00123", values=("00123", "Đã dừng"))

        # Confirm the underlying Tcl/Tkinter int coercion bug exists on 1-arg item(iid)['values'][0]
        raw_num = self.tree.item("uuid-num-12345")["values"][0]
        raw_lz = self.tree.item("uuid-lz-00123")["values"][0]
        self.assertEqual(raw_num, 12345)
        self.assertIsInstance(raw_num, int)
        self.assertEqual(raw_lz, 123)
        self.assertIsInstance(raw_lz, int)

        # Resolver preserves exact string keys including leading zeros
        self.assertEqual(resolve_treeview_profile_name(profiles_map, "uuid-num-12345", self.tree), "12345")
        self.assertEqual(resolve_treeview_profile_name(profiles_map, "uuid-lz-00123", self.tree), "00123")

    def test_treeview_mono_tree_name_as_iid_preserves_leading_zeros(self):
        profiles_map = {
            "00123": {"config": {"account_uuid": "uuid-lz-00123"}},
        }
        self.tree.insert("", "end", iid="00123", values=("00123", "OK"))

        self.assertEqual(self.tree.item("00123")["values"][0], 123)
        self.assertEqual(resolve_treeview_profile_name(profiles_map, "00123", self.tree), "00123")

    def test_batch_start_preflight_succeeds_for_numeric_names_after_resolution(self):
        profiles_map = {
            "12345": {"config": {"account_uuid": "uuid-num-12345"}},
            "00123": {"config": {"account_uuid": "uuid-lz-00123"}},
        }
        self.tree.insert("", "end", iid="uuid-num-12345", values=("12345", "Đã dừng"))
        self.tree.insert("", "end", iid="uuid-lz-00123", values=("00123", "Đã dừng"))
        self.tree.selection_set(["uuid-num-12345", "uuid-lz-00123"])

        # Old buggy path using raw tree.item(iid)['values'][0]
        raw_targets = [self.tree.item(iid)["values"][0] for iid in self.tree.selection()]
        snapshots = {}
        for nm in profiles_map:
            sig = RuntimeSignals(running=False)
            snapshots[nm] = build_runtime_snapshot(sig)

        startable_old, skipped_old = batch_start_preflight(snapshots, raw_targets)
        self.assertEqual(startable_old, [])
        self.assertEqual([reason for _, reason in skipped_old], ["Không tồn tại", "Không tồn tại"])

        # Fixed path using resolve_treeview_profile_name
        fixed_targets = [resolve_treeview_profile_name(profiles_map, iid, self.tree) for iid in self.tree.selection()]
        startable_new, skipped_new = batch_start_preflight(snapshots, fixed_targets)
        self.assertEqual([name for name, _ in startable_new], ["12345", "00123"])
        self.assertEqual(skipped_new, [])

    def test_account_io_import_preserves_numeric_names(self):
        raw_text = "12345|a@b.com|pw1|tk1\n00123|c@d.com|pw2|tk2"
        records, errors = account_io.parse_data_into_records(raw_text, ["name", "email", "password", "idTiktok"])
        self.assertEqual(errors, [])
        self.assertEqual([r["name"] for r in records], ["12345", "00123"])
        self.assertTrue(all(isinstance(r["name"], str) for r in records))

    def test_main_start_selected_batch_and_start_profile_preserve_numeric_names(self):
        import tempfile
        from unittest.mock import MagicMock, patch
        import main

        orig_profiles = dict(main.profiles)
        orig_tree = main.tree
        orig_batch_flag = main._batch_start_in_progress
        orig_running = set(main.running_profiles)

        temp_tree = ttk.Treeview(main.root, columns=("name", "status"), show="headings")
        try:
            with tempfile.TemporaryDirectory() as td:
                main.profiles.clear()
                main.profiles["12345"] = {
                    "running": False,
                    "session_busy": False,
                    "manual_driver": None,
                    "config": {
                        "account_uuid": "uuid-main-12345",
                        "folder_path": td,
                        "browser_profile_path": td,
                        "upload_mode": "auto",
                        "open_only_when_video": False,
                    },
                }
                main.profiles["00123"] = {
                    "running": False,
                    "session_busy": False,
                    "manual_driver": None,
                    "config": {
                        "account_uuid": "uuid-main-00123",
                        "folder_path": td,
                        "browser_profile_path": td,
                        "upload_mode": "auto",
                        "open_only_when_video": False,
                    },
                }

                temp_tree.insert("", "end", iid="uuid-main-12345", values=("12345", "Đã dừng"))
                temp_tree.insert("", "end", iid="uuid-main-00123", values=("00123", "Đã dừng"))
                temp_tree.selection_set(["uuid-main-12345", "uuid-main-00123"])
                main.tree = temp_tree

                # Confirm raw 1-arg values would have corrupted both names
                self.assertEqual([temp_tree.item(i)["values"][0] for i in temp_tree.selection()], [12345, 123])

                captured_batch_targets = []
                with patch.object(main, "_license_guard", return_value=True), \
                     patch.object(main, "_set_start_buttons_state"), \
                     patch.object(main, "_set_stop_buttons_state"), \
                     patch.object(main, "_thread_sequential_start", side_effect=lambda targets, ctx: captured_batch_targets.append(list(targets))):
                    main._batch_start_in_progress = False
                    main.start_selected_batch()
                self.assertEqual(captured_batch_targets, [["12345", "00123"]])

                # Verify single-profile start_profile() when only '00123' is selected
                temp_tree.selection_set(["uuid-main-00123"])
                with patch.object(main, "_license_guard", return_value=True), \
                     patch.object(main, "_blocked_by_profile_conflict", return_value=False), \
                     patch.object(main, "_find_profile_with_same_data_dir", return_value=None), \
                     patch.object(main, "_ensure_patchright_profile_with_recovery"), \
                     patch.object(main, "_sync_patchright_migration"), \
                     patch.object(main, "save_configs"), \
                     patch.object(main, "update_profile_list"), \
                     patch.object(main, "_set_profile_ui"), \
                     patch.object(main, "threading") as mock_th:
                    main.start_profile()
                    self.assertTrue(main.profiles["00123"]["running"])
                    self.assertIn("00123", main.running_profiles)
                    mock_th.Thread.assert_called_once()
                main.get_lifecycle("00123").cancel()
        finally:
            try:
                temp_tree.destroy()
            except Exception:
                pass
            main.tree = orig_tree
            main._batch_start_in_progress = orig_batch_flag
            main.running_profiles.clear()
            main.running_profiles.update(orig_running)
            main.profiles.clear()
            main.profiles.update(orig_profiles)


if __name__ == "__main__":
    unittest.main()
