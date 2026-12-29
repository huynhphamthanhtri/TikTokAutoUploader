import unittest
from unittest.mock import MagicMock, patch

from youtube_monitor.core import (
    parse_api_keys_text,
    add_api_keys_bulk_to_pool,
    api_key_manager,
)
from youtube_monitor.key_manager import ApiKeyManager


class TestBulkApiKeys(unittest.TestCase):
    def test_parse_api_keys_text_various_formats(self):
        sample = """
        AIzaSyA1234567890abcdef
        AIzaSyB1234567890abcdef, 'AIzaSyC1234567890abcdef'; "AIzaSyD1234567890abcdef"
        [AIzaSyE1234567890abcdef]
        AIzaSyA1234567890abcdef  # duplicate
        """
        keys = parse_api_keys_text(sample)
        self.assertEqual(
            keys,
            [
                "AIzaSyA1234567890abcdef",
                "AIzaSyB1234567890abcdef",
                "AIzaSyC1234567890abcdef",
                "AIzaSyD1234567890abcdef",
                "AIzaSyE1234567890abcdef",
            ],
        )

    def test_parse_api_keys_text_empty(self):
        self.assertEqual(parse_api_keys_text(""), [])
        self.assertEqual(parse_api_keys_text("   \n\n\t  "), [])
        self.assertEqual(parse_api_keys_text(None), [])

    def test_parse_api_keys_from_list(self):
        items = ["KEY_1, KEY_2", "KEY_3", "KEY_1"]
        self.assertEqual(parse_api_keys_text(items), ["KEY_1", "KEY_2", "KEY_3"])

    def test_add_bulk_fast_mode(self):
        fake_cfg = {"api_keys": ["KEY_EXISTING"], "api_keys_pool": [{"key": "KEY_EXISTING"}]}
        test_mgr = ApiKeyManager(["KEY_EXISTING"])

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config") as mock_save, \
             patch("youtube_monitor.core.api_key_manager", test_mgr):

            input_text = "KEY_EXISTING\nKEY_NEW_1\nKEY_NEW_2\nKEY_NEW_1"
            res = add_api_keys_bulk_to_pool(input_text, test_before_add=False)

            self.assertEqual(res["total_input"], 3)  # after deduplicating input: KEY_EXISTING, KEY_NEW_1, KEY_NEW_2
            self.assertEqual(res["added"], ["KEY_NEW_1", "KEY_NEW_2"])
            self.assertEqual(res["duplicate"], ["KEY_EXISTING"])
            self.assertEqual(res["invalid"], [])

            mock_save.assert_called_once()
            self.assertIn("KEY_NEW_1", fake_cfg["api_keys"])
            self.assertIn("KEY_NEW_2", fake_cfg["api_keys"])

    def test_add_bulk_verified_mode_with_invalid_keys(self):
        fake_cfg = {"api_keys": [], "api_keys_pool": []}
        test_mgr = ApiKeyManager()

        def mock_test(key):
            if key == "KEY_VALID":
                return True, "OK"
            return False, "Key không hợp lệ"

        progress_calls = []

        def on_progress(idx, total, key, ok, msg):
            progress_calls.append((idx, total, key, ok, msg))

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config"), \
             patch("youtube_monitor.core.api_key_manager", test_mgr), \
             patch.object(test_mgr, "test_key", side_effect=mock_test):

            raw = "KEY_VALID\nKEY_BAD"
            res = add_api_keys_bulk_to_pool(raw, test_before_add=True, progress_cb=on_progress)

            self.assertEqual(res["added"], ["KEY_VALID"])
            self.assertEqual(len(res["invalid"]), 1)
            self.assertEqual(res["invalid"][0]["key"], "KEY_BAD")
            self.assertEqual(len(progress_calls), 2)
            self.assertTrue(progress_calls[0][3])
            self.assertFalse(progress_calls[1][3])

    def test_concurrent_tick_does_not_wipe_keys(self):
        fake_cfg = {"api_keys": [], "api_keys_pool": []}
        test_mgr = ApiKeyManager()

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config"), \
             patch("youtube_monitor.core.api_key_manager", test_mgr):

            from youtube_monitor.core import get_api_keys_pool_status
            initial_status = get_api_keys_pool_status()
            self.assertEqual(initial_status, [])

            res = add_api_keys_bulk_to_pool("KEY_CONCURRENT_1\nKEY_CONCURRENT_2", test_before_add=False)
            self.assertEqual(res["added"], ["KEY_CONCURRENT_1", "KEY_CONCURRENT_2"])

            final_status = get_api_keys_pool_status()
            final_keys = [item["key"] for item in final_status]
            self.assertIn("KEY_CONCURRENT_1", final_keys)
            self.assertIn("KEY_CONCURRENT_2", final_keys)

    def test_test_all_api_keys_in_pool_summary(self):
        from youtube_monitor.core import test_all_api_keys_in_pool

        fake_cfg = {"api_keys": ["KEY_ACT", "KEY_ERR"], "api_keys_pool": [{"key": "KEY_ACT"}, {"key": "KEY_ERR"}]}
        test_mgr = ApiKeyManager(["KEY_ACT", "KEY_ERR"])

        def mock_test(key):
            if key == "KEY_ACT":
                return True, "Hợp lệ"
            return False, "Không hợp lệ"

        progress_items = []

        def on_progress(cur, tot, k, status, msg):
            progress_items.append((cur, tot, k, status, msg))

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config") as mock_save, \
             patch("youtube_monitor.core.api_key_manager", test_mgr), \
             patch.object(test_mgr, "test_key", side_effect=mock_test):

            summary = test_all_api_keys_in_pool(progress_cb=on_progress)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["active"], 1)
            self.assertEqual(summary["invalid"] + summary["error"], 1)
            self.assertEqual(len(progress_items), 2)
            mock_save.assert_called_once()


class TestBulkApiKeyModal(unittest.TestCase):
    def setUp(self):
        import customtkinter as ctk
        try:
            self.root = ctk.CTk()
            self.root.withdraw()
        except Exception:
            self.root = None

    def tearDown(self):
        if self.root:
            try:
                self.root.destroy()
            except Exception:
                pass

    def test_modal_widgets_and_count_preview(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        from youtube_monitor.polling_ui import BulkApiKeyModal

        modal = BulkApiKeyModal(self.root)
        try:
            self.assertIsNotNone(modal.text_input)
            self.assertIsNotNone(modal.count_lbl)
            self.assertIsNotNone(modal.test_chk)
            self.assertIsNotNone(modal.btn_cancel)
            self.assertIsNotNone(modal.btn_import)

            # Insert sample keys
            modal.text_input.insert("1.0", "KEY_AAA, KEY_BBB\nKEY_CCC")
            detected = modal._update_count()
            self.assertEqual(detected, ["KEY_AAA", "KEY_BBB", "KEY_CCC"])
            self.assertIn("3", modal.count_lbl.cget("text"))

            # Empty text validation
            modal.text_input.delete("1.0", "end")
            modal._start_import()
            self.assertIn("Vui lòng nhập", modal.status_lbl.cget("text"))
        finally:
            modal.destroy()

    def test_unmasked_keys_and_test_all_button(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        from youtube_monitor.polling_ui import ApiPollingView
        import customtkinter as ctk

        sample_status = [
            {
                "key": "AIzaSyFULL_UNMASKED_KEY_12345",
                "status": "ACTIVE",
                "last_used_at": 1798180000.0,
                "last_error_message": "",
            },
            {
                "key": "AIzaSyQUOTA_OUT_KEY_67890",
                "status": "QUOTA_EXCEEDED",
                "quota_resets_at": 1798243200.0,
                "last_error_message": "[403 quotaExceeded] Daily Limit",
            },
        ]
        with patch("youtube_monitor.core.get_api_keys_pool_status", return_value=sample_status), \
             patch("youtube_monitor.core.get_config", return_value={"predictive_polling": {"poll_interval_seconds": 1.0, "window_before_minutes": 10.0, "window_after_minutes": 10.0, "stop_after_detection": True}}), \
             patch("youtube_monitor.core.get_channels", return_value=[{"channel_id": "UC_TEST_A", "title": "Kênh Test A", "profile_name": "RT 1"}]), \
             patch("youtube_monitor.core.get_predictive_runtime_status", return_value={"UC_TEST_A": {"label": "Đang chờ"}}):
            view = ApiPollingView(self.root)
            try:
                self.assertTrue(hasattr(view, "btn_test_all"))
                self.assertTrue(hasattr(view, "btn_remove_bad"))
                self.assertIn("Kiểm tra toàn bộ", view.btn_test_all.cget("text"))
                self.assertEqual(view.kpi_labels["total"].cget("text"), "Tổng: 2")
                self.assertEqual(view.kpi_labels["active"].cget("text"), "● Hoạt động: 1")
                self.assertEqual(view.kpi_labels["quota_exceeded"].cget("text"), "● Hết quota: 1")

                view._refresh_keys(force=True)
                rows = view.keys_frame.winfo_children()
                self.assertEqual(len(rows), 2)
                labels = [w for w in rows[0].winfo_children() if isinstance(w, ctk.CTkLabel)]
                self.assertTrue(any("AIzaSyFULL_UNMASKED_KEY_12345" in lbl.cget("text") for lbl in labels))

                # Row action buttons live in the rightmost frame: Copy / Kiểm tra / Xóa
                act_frames = [w for w in rows[0].winfo_children() if isinstance(w, ctk.CTkFrame)]
                self.assertEqual(len(act_frames), 1)
                buttons = [w for w in act_frames[0].winfo_children() if isinstance(w, ctk.CTkButton)]
                self.assertEqual([b.cget("text") for b in buttons], ["Copy", "Kiểm tra", "Xóa"])

                # Status filter works
                view.filter_var.set("Hết hạn mức")
                view._refresh_keys(force=True)
                self.assertEqual(len(view.keys_frame.winfo_children()), 1)

                # Search filter works
                view.filter_var.set("Tất cả")
                view.search_var.set("67890")
                view._refresh_keys(force=True)
                self.assertEqual(len(view.keys_frame.winfo_children()), 1)

                # Runtime text resolves channel title + profile instead of raw UC id
                runtime_txt = view._format_runtime_lines()
                self.assertIn("Kênh Test A (RT 1)", runtime_txt)
            finally:
                view.destroy()

    def test_empty_pool_shows_warning_banner(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        from youtube_monitor.polling_ui import ApiPollingView

        with patch("youtube_monitor.core.get_api_keys_pool_status", return_value=[]), \
             patch("youtube_monitor.core.get_config", return_value={"predictive_polling": {"poll_interval_seconds": 1.0, "window_before_minutes": 10.0, "window_after_minutes": 10.0, "stop_after_detection": True}}):
            view = ApiPollingView(self.root)
            try:
                view._refresh_keys(force=True)
                self.assertIn("chưa có API Key", view.empty_warn_lbl.cget("text"))
            finally:
                view.destroy()

    def test_key_manager_test_key_handles_429_and_network_error_without_invalidating(self):
        import json
        from unittest.mock import Mock
        import youtube_monitor.key_manager as km

        class _FakeHttpError(Exception):
            __module__ = "googleapiclient.errors"

            def __init__(self, status, reason):
                super().__init__(f"HTTP {status} {reason}")
                self.resp = type("Resp", (), {"status": status})()
                self.content = json.dumps({"error": {"errors": [{"reason": reason, "message": reason}]}}).encode("utf-8")

        _FakeHttpError.__name__ = "HttpError"

        mgr = ApiKeyManager(["KEY_429", "KEY_NET", "KEY_QUOTA"])

        def fake_build_429(*a, **kw):
            c = Mock()
            c.channels.return_value.list.return_value.execute.side_effect = _FakeHttpError(429, "rateLimitExceeded")
            return c

        with patch.object(km, "_get_google_build", return_value=fake_build_429):
            ok, msg = mgr.test_key("KEY_429")
            self.assertFalse(ok)
            self.assertIn("429", msg)
            info = mgr._keys_map["KEY_429"]
            self.assertEqual(info.status, "RATE_LIMITED")
            self.assertGreater(info.retry_after, 0)
            self.assertIn("429", info.last_error_message)

        def fake_build_net(*a, **kw):
            c = Mock()
            c.channels.return_value.list.return_value.execute.side_effect = ConnectionError("network down")
            return c

        with patch.object(km, "_get_google_build", return_value=fake_build_net):
            ok, msg = mgr.test_key("KEY_NET")
            self.assertFalse(ok)
            self.assertIn("Lỗi mạng", msg)
            # Active key must NOT be flipped to INVALID by transient network error
            self.assertEqual(mgr._keys_map["KEY_NET"].status, "ACTIVE")
            self.assertIn("[NETWORK]", mgr._keys_map["KEY_NET"].last_error_message)

    def test_add_duplicate_skips_test_key_and_bulk_remove(self):
        from youtube_monitor.core import add_api_key_to_pool, remove_api_keys_bulk_from_pool

        fake_cfg = {"api_keys": ["K_DUP", "K_BAD"], "api_keys_pool": [{"key": "K_DUP", "status": "ACTIVE"}, {"key": "K_BAD", "status": "INVALID"}]}
        test_mgr = ApiKeyManager()
        test_mgr.load_from_config(fake_cfg)

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config") as mock_save, \
             patch("youtube_monitor.core.api_key_manager", test_mgr), \
             patch.object(test_mgr, "test_key") as mock_test:
            ok, msg = add_api_key_to_pool("K_DUP")
            self.assertFalse(ok)
            self.assertIn("đã có sẵn", msg)
            mock_test.assert_not_called()

            removed = remove_api_keys_bulk_from_pool(["K_BAD"])
            self.assertEqual(removed, 1)
            self.assertEqual(test_mgr.get_keys(), ["K_DUP"])
            mock_save.assert_called_once()

    def test_test_all_supports_cancel_and_separates_disabled_network(self):
        import threading
        from youtube_monitor.core import test_all_api_keys_in_pool

        fake_cfg = {"api_keys": ["K_OK", "K_DIS", "K_NET"], "api_keys_pool": [{"key": "K_OK"}, {"key": "K_DIS"}, {"key": "K_NET"}]}
        test_mgr = ApiKeyManager(["K_OK", "K_DIS", "K_NET"])

        def mock_test(key):
            if key == "K_OK":
                return True, "OK"
            if key == "K_DIS":
                test_mgr._keys_map[key].status = "DISABLED"
                return False, "Chưa bật API"
            return False, "Lỗi mạng tạm thời khi kiểm tra key: timeout"

        with patch("youtube_monitor.core.get_config", return_value=fake_cfg), \
             patch("youtube_monitor.core._save_config"), \
             patch("youtube_monitor.core.api_key_manager", test_mgr), \
             patch.object(test_mgr, "test_key", side_effect=mock_test):
            res = test_all_api_keys_in_pool(max_workers=2)
            self.assertEqual(res["active"], 1)
            self.assertEqual(res["disabled"], 1)
            self.assertEqual(res["network_error"], 1)
            self.assertEqual(res["invalid"], 0)
            self.assertFalse(res["cancelled"])

            ev = threading.Event()
            ev.set()
            res_c = test_all_api_keys_in_pool(cancel_event=ev, max_workers=2)
            self.assertTrue(res_c["cancelled"])

    def test_bad_request_404_playlist_not_found_does_not_taint_key_error_or_count(self):
        import httplib2
        from googleapiclient.errors import HttpError

        mgr = ApiKeyManager(["KEY_CH_404"])
        mgr._keys_map["KEY_CH_404"].last_error_message = ""
        mgr._keys_map["KEY_CH_404"].consecutive_errors = 0

        resp_404 = httplib2.Response({"status": 404})
        body_404 = b'{"error": {"code": 404, "message": "The playlist identified with the request\'s playlistId parameter cannot be found.", "errors": [{"reason": "playlistNotFound", "message": "Playlist not found."}]}}'
        err_type = mgr.handle_api_error("KEY_CH_404", HttpError(resp_404, body_404))
        self.assertEqual(err_type, "BAD_REQUEST")
        info = mgr._keys_map["KEY_CH_404"]
        self.assertEqual(info.status, "ACTIVE")
        self.assertEqual(info.last_error_message, "")
        self.assertEqual(info.consecutive_errors, 0)

        # REST error path also ignores BAD_REQUEST for key error log / consecutive_errors
        err_type_rest = mgr.handle_rest_error("KEY_CH_404", 404, body_404.decode("utf-8"))
        self.assertEqual(err_type_rest, "BAD_REQUEST")
        self.assertEqual(info.last_error_message, "")
        self.assertEqual(info.consecutive_errors, 0)

        # Key-level errors (e.g. 403 quotaExceeded, 503) MUST still be recorded
        resp_503 = httplib2.Response({"status": 503})
        err_503 = mgr.handle_api_error("KEY_CH_404", HttpError(resp_503, b"Backend Error"))
        self.assertEqual(err_503, "SERVER_ERROR")
        self.assertIn("503", info.last_error_message)
        self.assertEqual(info.consecutive_errors, 1)

    def test_format_short_key_error_and_test_all_summary(self):
        from youtube_monitor.polling_ui import _format_short_key_error, _format_test_all_summary

        # Legacy persisted 404 playlistNotFound on ACTIVE key is hidden cleanly
        raw_404 = '[404 playlistNotFound] { "error": { "code": 404, "message": "playlist not found" } }'
        self.assertEqual(_format_short_key_error(raw_404, status="ACTIVE"), "—")
        raw_400 = '[400 badRequest] { "error": { "code": 400, "message": "invalid param" } }'
        self.assertEqual(_format_short_key_error(raw_400, status="ACTIVE"), "—")

        # True key errors map to concise Vietnamese strings without raw JSON
        self.assertEqual(_format_short_key_error('[403 quotaExceeded] { "error": ... }', status="QUOTA_EXCEEDED"), "Hết quota ngày")
        self.assertEqual(_format_short_key_error('[429 rateLimitExceeded] slow down', status="RATE_LIMITED"), "Rate limit 429")
        self.assertEqual(_format_short_key_error('[403 accessNotConfigured] API disabled', status="DISABLED"), "API chưa bật / thiếu quyền")
        self.assertEqual(_format_short_key_error('[400 badRequest] API key not valid', status="INVALID"), "Key không hợp lệ")
        self.assertEqual(_format_short_key_error('[503 backendError] oops', status="ACTIVE"), "Lỗi máy chủ Google 503")
        self.assertEqual(_format_short_key_error('[NETWORK] timed out', status="ACTIVE"), "Lỗi mạng tạm thời")

        # Completion summary has NO stray "| " right after ":"
        msg_single = _format_test_all_summary({"total": 20, "active": 20})
        self.assertEqual(msg_single, "Kiểm tra hoàn tất 20 key: ✅ 20 hoạt động")
        self.assertNotIn(": |", msg_single)

        msg_multi = _format_test_all_summary({"total": 20, "active": 18, "quota_exceeded": 2})
        self.assertEqual(msg_multi, "Kiểm tra hoàn tất 20 key: ✅ 18 hoạt động · 🟠 2 hết quota")
        self.assertNotIn(": |", msg_multi)

        msg_cancel = _format_test_all_summary({"total": 20, "checked": 7, "active": 6, "network_error": 1, "cancelled": True})
        self.assertEqual(msg_cancel, "Đã dừng (7/20 key): ✅ 6 hoạt động · 🌐 1 lỗi mạng")

    def test_grid_alignment_error_row_tab_switch_and_narrow_width(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        from youtube_monitor.polling_ui import ApiPollingView, _TABLE_COL_SPECS, _TAB_POLLING, _TAB_POOL
        import customtkinter as ctk

        sample_status = [
            {
                "key": "AIzaSyFAKE_TEST_KEY_0000000000000000001",
                "status": "ACTIVE",
                "last_used_at": 1798192663.0,
                "last_error_message": "",
            },
            {
                "key": "AIzaSyFAKE_TEST_KEY_0000000000000000002",
                "status": "ACTIVE",
                "last_used_at": 1798192663.0,
                "last_error_message": '[404 playlistNotFound] { "error": { "code": 404, "message": "not found" } }',
            },
            {
                "key": "AIzaSyQUOTA_OUT_KEY_LONG_ERR_1234567890",
                "status": "QUOTA_EXCEEDED",
                "quota_resets_at": 1798243200.0,
                "last_error_message": '[403 quotaExceeded] { "error": { "code": 403, "message": "exceeded" } }',
            },
        ]

        with patch("youtube_monitor.core.get_api_keys_pool_status", return_value=sample_status), \
             patch("youtube_monitor.core.get_config", return_value={"predictive_polling": {"poll_interval_seconds": 1.0, "window_before_minutes": 10.0, "window_after_minutes": 10.0, "stop_after_detection": True}}):
            view = ApiPollingView(self.root)
            try:
                view.pack(fill="both", expand=True)
                self.root.geometry("920x760")
                self.root.update_idletasks()
                view._refresh_keys(force=True)

                # Header and every row use identical grid() column count (0..5)
                header_children = view._keys_header.winfo_children()
                self.assertEqual(len(header_children), len(_TABLE_COL_SPECS))
                for col_idx, w in enumerate(header_children):
                    self.assertEqual(int(w.grid_info()["column"]), col_idx)

                rows = view.keys_frame.winfo_children()
                self.assertEqual(len(rows), 3)
                for r in rows:
                    r_children = r.winfo_children()
                    self.assertEqual(len(r_children), len(_TABLE_COL_SPECS))
                    for col_idx, w in enumerate(r_children):
                        self.assertEqual(int(w.grid_info()["column"]), col_idx)

                # Row 2 (index 1) with legacy 404 playlistNotFound shows "—" cleanly
                row2_err_lbl = [w for w in rows[1].winfo_children() if int(w.grid_info()["column"]) == 4][0]
                self.assertEqual(row2_err_lbl.cget("text"), "—")

                # Row 3 (index 2) with 403 quotaExceeded shows concise Vietnamese error (no raw JSON)
                row3_err_lbl = [w for w in rows[2].winfo_children() if int(w.grid_info()["column"]) == 4][0]
                self.assertEqual(row3_err_lbl.cget("text"), "Hết quota ngày")

                # Row 1 still has full unmasked key and all 3 action buttons
                row1_key_lbl = [w for w in rows[0].winfo_children() if int(w.grid_info()["column"]) == 0][0]
                self.assertEqual(row1_key_lbl.cget("text"), "AIzaSyFAKE_TEST_KEY_0000000000000000001")
                row1_act = [w for w in rows[0].winfo_children() if isinstance(w, ctk.CTkFrame)][0]
                self.assertEqual([b.cget("text") for b in row1_act.winfo_children()], ["Copy", "Kiểm tra", "Xóa"])

                # Tab switching toggles cleanly between Pool and Polling views
                view._switch_tab(_TAB_POLLING)
                self.root.update_idletasks()
                self.assertTrue(bool(view.tab_polling.winfo_manager()))
                self.assertFalse(bool(view.tab_pool.winfo_manager()))

                view._switch_tab(_TAB_POOL)
                self.root.geometry("1920x1080")
                self.root.update_idletasks()
                self.assertTrue(bool(view.tab_pool.winfo_manager()))
                self.assertFalse(bool(view.tab_polling.winfo_manager()))
            finally:
                view.destroy()

    def test_polling_tab_2col_presets_kpis_dirty_save_and_runtime_table(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        from youtube_monitor.polling_ui import ApiPollingView, _format_channel_display

        # Channel display prioritizes profile name and hides raw UC id prefix when title missing
        self.assertEqual(_format_channel_display("UCWp4H3So4FcKoOZaRqiqZDg", "", "Melody Mark"), ("Melody Mark", "Chưa có tên · ...qiqZDg"))
        self.assertEqual(_format_channel_display("UC_REAL_123456", "スカッとん", "NEW 43"), ("NEW 43", "スカッとん"))

        fake_channels = [
            {"channel_id": "UCWp4H3So4FcKoOZaRqiqZDg", "title": "", "profile_name": "Melody Mark"},
            {"channel_id": "UC_REAL_123456", "title": "スカッとん", "profile_name": "NEW 43"},
            {"channel_id": "UC_SCAN_999999", "title": "Kênh Đang Quét", "profile_name": "RT 1"},
        ]
        fake_runtime = {
            "UCWp4H3So4FcKoOZaRqiqZDg": {"label": "Ngoài khung giờ quét"},
            "UC_REAL_123456": {"label": "Đã phát hiện video", "detected_at": "18:00:00", "skipped_seconds": 600},
            "UC_SCAN_999999": {"label": "Đang quét"},
        }
        fake_pool = [{"key": "AIzaSyACTIVE1", "status": "ACTIVE"}]

        with patch("youtube_monitor.core.get_api_keys_pool_status", return_value=fake_pool), \
             patch("youtube_monitor.core.get_config", return_value={"predictive_polling": {"poll_interval_seconds": 0.5, "window_before_minutes": 10.0, "window_after_minutes": 10.0, "stop_after_detection": True}}), \
             patch("youtube_monitor.core.get_channels", return_value=fake_channels), \
             patch("youtube_monitor.core.get_predictive_runtime_status", return_value=fake_runtime), \
             patch("youtube_monitor.core.set_predictive_polling") as mock_save:
            view = ApiPollingView(self.root)
            try:
                # Default 0.5s / 20 min => 2.400 requests -> warning banner packed
                self.assertEqual(view._est_kpi_values["requests"].cget("text"), "2.400")
                self.assertEqual(view._est_warn_banner.winfo_manager(), "pack")
                self.assertIn("1 key hoạt động", view._est_pool_lbl.cget("text"))

                # Applying 2s preset lowers to 600 requests, hides warning banner, marks Save button dirty
                view._apply_polling_preset("2.0")
                self.assertEqual(view._est_kpi_values["requests"].cget("text"), "600")
                self.assertEqual(view._est_warn_banner.winfo_manager(), "")
                self.assertIn("*", view.btn_save_polling.cget("text"))

                # Saving resets dirty state
                view._save()
                mock_save.assert_called_once()
                self.assertEqual(view.btn_save_polling.cget("text"), "Lưu cài đặt")

                # Runtime table sorts scanning -> detected -> idle and filters cleanly
                view._refresh_runtime_table(force=True)
                self.assertEqual(view._rt_kpi_labels["scanning"].cget("text"), "Đang quét: 1")
                self.assertEqual(view._rt_kpi_labels["detected"].cget("text"), "Đã phát hiện: 1")
                self.assertEqual(view._rt_kpi_labels["idle"].cget("text"), "Ngoài khung: 1")
                self.assertEqual(len(view.runtime_frame.winfo_children()), 3)

                view.runtime_filter_var.set("Đang quét")
                view._refresh_runtime_table(force=True)
                self.assertEqual(len(view.runtime_frame.winfo_children()), 1)

                view.runtime_filter_var.set("Tất cả")
                view.runtime_search_var.set("melody")
                view._refresh_runtime_table(force=True)
                self.assertEqual(len(view.runtime_frame.winfo_children()), 1)

                # Responsive toggle between 2-column and stacked layout works without error
                view._apply_polling_layout(stacked=True)
                self.assertTrue(view._polling_stacked)
                view._apply_polling_layout(stacked=False)
                self.assertFalse(view._polling_stacked)
            finally:
                view.destroy()

    def test_format_api_keys_export_txt_roundtrip_and_csv_escaping(self):
        import csv
        import io
        from youtube_monitor.core import format_api_keys_export, parse_api_keys_text

        sample_items = [
            {
                "key": "AIzaSyEXPORT_TEST_1111111111111111",
                "status": "ACTIVE",
                "last_used_at": 1735450000.0,
                "quota_resets_at": 0.0,
                "retry_after": 0.0,
                "consecutive_errors": 0,
                "last_error_message": "",
            },
            {
                "key": "AIzaSyEXPORT_TEST_2222222222222222",
                "status": "QUOTA_EXCEEDED",
                "last_used_at": 1735450100.0,
                "quota_resets_at": 1735500000.0,
                "retry_after": 0.0,
                "consecutive_errors": 2,
                "last_error_message": 'Error "quota", exceeded\nline2',
            },
            # Duplicate & blank should be skipped cleanly
            {"key": "AIzaSyEXPORT_TEST_1111111111111111", "status": "ACTIVE"},
            {"key": "   ", "status": "INVALID"},
        ]

        txt = format_api_keys_export(sample_items, fmt="txt")
        self.assertEqual(
            txt,
            "AIzaSyEXPORT_TEST_1111111111111111\nAIzaSyEXPORT_TEST_2222222222222222",
        )
        # Round-trip 100% with parse_api_keys_text
        self.assertEqual(
            parse_api_keys_text(txt),
            ["AIzaSyEXPORT_TEST_1111111111111111", "AIzaSyEXPORT_TEST_2222222222222222"],
        )

        csv_out = format_api_keys_export(sample_items, fmt="csv")
        self.assertNotIn("\r\n", csv_out)
        rows = list(csv.reader(io.StringIO(csv_out)))
        self.assertEqual(
            rows[0],
            ["api_key", "status", "last_used_at", "quota_resets_at", "retry_after", "consecutive_errors", "last_error_message"],
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][0], "AIzaSyEXPORT_TEST_1111111111111111")
        self.assertEqual(rows[1][1], "ACTIVE")
        self.assertTrue(bool(rows[1][2]))
        self.assertEqual(rows[1][3], "")
        self.assertEqual(rows[2][5], "2")
        self.assertEqual(rows[2][6], 'Error "quota", exceeded line2')

        with self.assertRaises(ValueError):
            format_api_keys_export(sample_items, fmt="xml")

    def test_export_api_keys_modal_ui_copy_and_save(self):
        if not self.root:
            self.skipTest("Tkinter display not available")

        import tempfile
        from pathlib import Path
        from youtube_monitor.polling_ui import ApiPollingView, ExportApiKeysModal

        items = [
            {"key": "AIzaSyEXPORT_KEY_AAA_0000000000001", "status": "ACTIVE", "last_used_at": 0.0, "quota_resets_at": 0.0, "retry_after": 0.0, "consecutive_errors": 0, "last_error_message": ""},
            {"key": "AIzaSyEXPORT_KEY_BBB_0000000000002", "status": "QUOTA_EXCEEDED", "last_used_at": 0.0, "quota_resets_at": 0.0, "retry_after": 0.0, "consecutive_errors": 1, "last_error_message": "quotaExceeded"},
        ]

        # Toolbar has Export button and preserves "Kiểm tra toàn bộ"
        with patch("youtube_monitor.core.get_api_keys_pool_status", return_value=[]):
            view = ApiPollingView(self.root)
            try:
                self.assertTrue(hasattr(view, "btn_export_keys"))
                self.assertIn("Kiểm tra toàn bộ", view.btn_test_all.cget("text"))
                with patch("youtube_monitor.polling_ui.ExportApiKeysModal") as mock_modal:
                    view._open_export_dialog()
                    mock_modal.assert_not_called()
                    self.assertIn("chưa có API Key", view.feedback.get())
            finally:
                view.destroy()

        modal = ExportApiKeysModal(
            self.root,
            items=items,
            filtered_items=[items[1]],
            is_filtered=True,
        )
        try:
            # Default: all keys, TXT, raw unmasked
            self.assertEqual(modal.scope_var.get(), "all")
            self.assertEqual(modal.fmt_var.get(), "txt")
            self.assertIn("AIzaSyEXPORT_KEY_AAA_0000000000001", modal._current_text)
            self.assertIn("AIzaSyEXPORT_KEY_BBB_0000000000002", modal._current_text)

            # Active scope
            modal.scope_var.set("active")
            modal._refresh_preview()
            self.assertEqual(modal._current_text, "AIzaSyEXPORT_KEY_AAA_0000000000001")

            # Filtered scope + CSV
            modal.scope_var.set("filtered")
            modal.fmt_var.set("csv")
            modal._refresh_preview()
            self.assertIn("AIzaSyEXPORT_KEY_BBB_0000000000002,QUOTA_EXCEEDED", modal._current_text)

            # Copy keeps modal open and updates clipboard
            modal._copy_all()
            self.assertTrue(modal.winfo_exists())
            self.assertIn("Đã copy 1 API Key", modal.status_var.get())

            # Save CSV into isolated temp directory with UTF-8 BOM
            with tempfile.TemporaryDirectory() as tmp:
                out_path = str(Path(tmp) / "keys.csv")
                with patch("youtube_monitor.polling_ui.filedialog.asksaveasfilename", return_value=out_path):
                    modal._save_file()
                raw_bytes = Path(out_path).read_bytes()
                self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r\r\n", raw_bytes)
                self.assertIn("AIzaSyEXPORT_KEY_BBB_0000000000002", raw_bytes.decode("utf-8-sig"))

            # OSError keeps modal open and reports error
            with patch("youtube_monitor.polling_ui.filedialog.asksaveasfilename", return_value="C:/nonexistent/dir/keys.csv"), \
                 patch("builtins.open", side_effect=OSError("Permission denied")), \
                 patch("youtube_monitor.polling_ui.messagebox.showerror") as mock_err:
                modal._save_file()
                mock_err.assert_called_once()
                self.assertTrue(modal.winfo_exists())
        finally:
            if modal.winfo_exists():
                modal.destroy()


if __name__ == "__main__":
    unittest.main()


