"""Isolated unit and integration tests for Limit/Ngày column and bulk daily limit modal."""

import datetime
import unittest
from tkinter import ttk
from unittest.mock import MagicMock, patch

import customtkinter as ctk

from profile_table_engine import extract_daily_limit_state, format_daily_limit_badge
from ui_dialogs import BatchSetDailyLimitModal, parse_daily_limit_input


class TestDailyLimitHelpers(unittest.TestCase):
    def test_parse_daily_limit_input(self):
        self.assertEqual(parse_daily_limit_input("0"), (0, ""))
        self.assertEqual(parse_daily_limit_input(" 5 "), (5, ""))
        self.assertEqual(parse_daily_limit_input("100"), (100, ""))

        for bad in ("", "   ", "-1", "1.5", "abc", "3a", None):
            val, err = parse_daily_limit_input(bad)
            self.assertIsNone(val, f"Expected None for {bad!r}")
            self.assertTrue(bool(err), f"Expected error message for {bad!r}")

    def test_extract_and_format_handles_midnight_and_dirty_types(self):
        today = "2026-12-29"
        yesterday = "2026-12-28"

        p_same = {
            "uploads_today_date": today,
            "uploads_today_count": 3,
            "config": {"max_uploads_per_day": 5},
        }
        self.assertEqual(extract_daily_limit_state(p_same, today_str=today), (3, 5))
        self.assertEqual(format_daily_limit_badge(p_same, today_str=today), "3/5")

        # Midnight rollover: must return 0 without mutating dict in RAM
        p_old = {
            "uploads_today_date": yesterday,
            "uploads_today_count": 4,
            "config": {"max_uploads_per_day": "3"},
        }
        self.assertEqual(extract_daily_limit_state(p_old, today_str=today), (0, 3))
        self.assertEqual(format_daily_limit_badge(p_old, today_str=today), "0/3")
        self.assertEqual(p_old["uploads_today_count"], 4)
        self.assertEqual(p_old["uploads_today_date"], yesterday)

        # Unlimited and None config
        p_unlim = {
            "uploads_today_date": today,
            "uploads_today_count": 2,
            "config": {"max_uploads_per_day": None},
        }
        self.assertEqual(extract_daily_limit_state(p_unlim, today_str=today), (2, 0))
        self.assertEqual(format_daily_limit_badge(p_unlim, today_str=today), "2/∞")

        p_bad = {
            "uploads_today_date": today,
            "uploads_today_count": "oops",
            "config": {"max_uploads_per_day": "bad"},
        }
        self.assertEqual(extract_daily_limit_state(p_bad, today_str=today), (0, 0))
        self.assertEqual(format_daily_limit_badge(p_bad, today_str=today), "0/∞")


class TestBatchDailyLimitIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = ctk.CTk()
            cls.root.withdraw()
        except Exception:
            cls.root = None

    @classmethod
    def tearDownClass(cls):
        if cls.root:
            try:
                cls.root.destroy()
            except Exception:
                pass

    def test_sort_column_daily_limit_numeric_order(self):
        if not self.root:
            self.skipTest("Tkinter display not available")
        import main

        tv = ttk.Treeview(self.root, columns=("name", "daily_limit"), show="headings")
        try:
            samples = [
                ("p_unlim_2", "2/∞"),
                ("p_10", "10/10"),
                ("p_2", "0/2"),
                ("p_unlim_0", "0/∞"),
                ("p_3_full", "3/3"),
                ("p_3_empty", "0/3"),
                ("p_1", "1/1"),
            ]
            for idx, (nm, badge) in enumerate(samples):
                tv.insert("", "end", iid=f"id_{idx}", values=(nm, badge))

            main._treeview_sort_column(tv, "daily_limit", False)
            asc = [tv.set(iid, "daily_limit") for iid in tv.get_children("")]
            self.assertEqual(asc, ["1/1", "0/2", "0/3", "3/3", "10/10", "0/∞", "2/∞"])

            main._treeview_sort_column(tv, "daily_limit", True)
            desc = [tv.set(iid, "daily_limit") for iid in tv.get_children("")]
            self.assertEqual(desc, ["2/∞", "0/∞", "10/10", "3/3", "0/3", "0/2", "1/1"])
        finally:
            tv.destroy()

    def test_reconcile_impl_respects_target_names_scope(self):
        import main

        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        fake_profiles = {
            "in_scope_wake": {
                "running": False,
                "auto_daily_resume": True,
                "uploads_today_date": today_str,
                "uploads_today_count": 3,
                "config": {"max_uploads_per_day": 5, "auto_daily_resume": True},
            },
            "out_of_scope_wake": {
                "running": False,
                "auto_daily_resume": True,
                "uploads_today_date": today_str,
                "uploads_today_count": 0,
                "config": {"max_uploads_per_day": 3, "auto_daily_resume": True},
            },
            "in_scope_still_full": {
                "running": False,
                "auto_daily_resume": True,
                "uploads_today_date": today_str,
                "uploads_today_count": 5,
                "config": {"max_uploads_per_day": 5, "auto_daily_resume": True},
            },
        }
        started = []

        class SyncThread:
            def __init__(self, target, args=(), daemon=True):
                self._target = target
                self._args = args

            def start(self):
                self._target(*self._args)

        orig_profiles = main.profiles
        try:
            main.profiles = fake_profiles
            with patch("main._license_guard", return_value=True), \
                 patch("main.save_configs") as mock_save, \
                 patch("main.update_status"), \
                 patch("main.threading.Thread", SyncThread), \
                 patch("main.start_profile", side_effect=lambda n, skip_waiting_startup=True: started.append((n, skip_waiting_startup))):
                main._reconcile_daily_resumes_impl(["in_scope_wake", "in_scope_still_full"])

            self.assertEqual(started, [("in_scope_wake", True)])
            self.assertFalse(fake_profiles["in_scope_wake"]["auto_daily_resume"])
            self.assertTrue(fake_profiles["out_of_scope_wake"]["auto_daily_resume"])
            self.assertTrue(fake_profiles["in_scope_still_full"]["auto_daily_resume"])
            mock_save.assert_called_once()
        finally:
            main.profiles = orig_profiles

    def test_modal_scopes_validation_preview_and_apply(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        captured = []

        def on_apply(names, limit, auto_wake):
            captured.append((list(names), limit, auto_wake))
            return True, "OK"

        snap = {
            "A_waiting": {"old_limit": 3, "today_count": 3, "running": False, "auto_daily_resume": True},
            "B_running": {"old_limit": 5, "today_count": 3, "running": True, "auto_daily_resume": False},
            "C_idle": {"old_limit": 0, "today_count": 0, "running": False, "auto_daily_resume": False},
        }
        modal = BatchSetDailyLimitModal(
            self.root,
            selected_profiles=["A_waiting", "B_running"],
            project_profiles=["A_waiting", "B_running", "C_idle"],
            all_profiles=["A_waiting", "B_running", "C_idle"],
            active_project_label="JP",
            snapshot_by_name=snap,
            on_apply=on_apply,
        )
        try:
            # Empty input disables apply button; auto_wake defaults True
            self.assertEqual(modal.scope_var.get(), "selected")
            self.assertTrue(modal.auto_wake_var.get())
            self.assertEqual(modal.btn_apply.cget("state"), "disabled")

            # Invalid input stays disabled
            modal.limit_var.set("-2")
            self.assertEqual(modal.btn_apply.cget("state"), "disabled")
            modal.limit_var.set("1.5")
            self.assertEqual(modal.btn_apply.cget("state"), "disabled")

            # Limit=5 wakes A_waiting
            modal.limit_var.set("5")
            self.assertEqual(modal.btn_apply.cget("state"), "normal")
            effects = {modal.preview_tree.item(i, "values")[0]: modal.preview_tree.item(i, "values")[3] for i in modal.preview_tree.get_children()}
            self.assertIn("Sẽ đánh thức", effects["A_waiting"])

            # Unchecking auto_wake preserves waiting notice
            modal.auto_wake_var.set(False)
            modal._refresh_preview()
            effects = {modal.preview_tree.item(i, "values")[0]: modal.preview_tree.item(i, "values")[3] for i in modal.preview_tree.get_children()}
            self.assertIn("Vẫn Chờ ngày mới", effects["A_waiting"])

            # Limit=2 warns running B_running will auto-stop
            modal.auto_wake_var.set(True)
            modal.limit_var.set("2")
            effects = {modal.preview_tree.item(i, "values")[0]: modal.preview_tree.item(i, "values")[3] for i in modal.preview_tree.get_children()}
            self.assertIn("Sẽ tự dừng", effects["B_running"])

            # Switch to project scope and apply limit=5
            modal.scope_var.set("project")
            modal.limit_var.set("5")
            modal._handle_apply()
            self.assertEqual(captured, [(["A_waiting", "B_running", "C_idle"], 5, True)])
        finally:
            try:
                if modal.winfo_exists():
                    modal.destroy()
            except Exception:
                pass

    def test_batch_set_daily_limit_saves_once_and_skips_deleted_profiles(self):
        import main

        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        fake_profiles = {
            "P1_waiting": {
                "running": False,
                "auto_daily_resume": True,
                "uploads_today_date": today_str,
                "uploads_today_count": 3,
                "project": "JP",
                "config": {"max_uploads_per_day": 3, "project_name": "JP"},
            },
            "P2_running": {
                "running": True,
                "auto_daily_resume": False,
                "uploads_today_date": today_str,
                "uploads_today_count": 4,
                "project": "JP",
                "config": {"max_uploads_per_day": 0, "project_name": "JP"},
            },
        }
        captured_kwargs = {}

        def fake_modal(**kwargs):
            captured_kwargs.update(kwargs)

        orig_profiles = main.profiles
        orig_root = getattr(main, "root", None)
        fake_root = MagicMock()
        try:
            main.profiles = fake_profiles
            main.root = fake_root
            with patch("main._license_guard", return_value=True), \
                 patch("main._selected_tree_profile_names", return_value=["P1_waiting", "P2_running"]), \
                 patch("main.save_configs") as mock_save, \
                 patch("main.update_profile_list") as mock_update, \
                 patch("main.request_profile_refresh") as mock_refresh, \
                 patch("main.toast_manager") as mock_toast, \
                 patch("ui_dialogs.BatchSetDailyLimitModal", side_effect=fake_modal):
                main.batch_set_daily_limit()

                on_apply = captured_kwargs["on_apply"]
                # Bad input rejected without saving
                ok, _ = on_apply(["P1_waiting"], -1, True)
                self.assertFalse(ok)
                mock_save.assert_not_called()

                # Valid apply with a vanished profile name skips safely and saves ONCE
                ok, msg = on_apply(["P1_waiting", "P2_running", "VANISHED"], 5, True)
                self.assertTrue(ok)
                self.assertEqual(fake_profiles["P1_waiting"]["config"]["max_uploads_per_day"], 5)
                self.assertEqual(fake_profiles["P2_running"]["config"]["max_uploads_per_day"], 5)
                mock_save.assert_called_once()
                mock_update.assert_called_once()
                mock_refresh.assert_called_once()
                mock_toast.enqueue.assert_called_once()
                self.assertIn("2 hồ sơ", msg)
                # Scheduled wake callback for P1_waiting only
                fake_root.after.assert_called_once()
                self.assertEqual(fake_root.after.call_args[0][0], 200)

                # Lowering to 2 with auto_wake=False does NOT schedule wake and keeps auto_daily_resume
                fake_root.after.reset_mock()
                ok2, msg2 = on_apply(["P1_waiting", "P2_running"], 2, False)
                self.assertTrue(ok2)
                self.assertTrue(fake_profiles["P1_waiting"]["auto_daily_resume"])
                fake_root.after.assert_not_called()
                self.assertIn("tự chuyển Chờ ngày mới", msg2)
        finally:
            main.profiles = orig_profiles
            if orig_root is not None:
                main.root = orig_root


if __name__ == "__main__":
    unittest.main()
