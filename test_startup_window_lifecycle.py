# -*- coding: utf-8 -*-
"""
test_startup_window_lifecycle.py - Regression tests chống lỗi mở tool 2 lần lúc khởi động.

Kiểm chứng:
1. Tại thời điểm khởi tạo `root = ctk.CTk()`, `main.py` gọi `root.withdraw()` (không gọi `root.state("zoomed")`
   trước `build_dashboard()` / `mainloop()`), giữ `_withdraw_called_before_window_exists == True`.
2. `_reveal_main_window_once()` chỉ gọi `deiconify()` + `state("zoomed")` + `lift()` đúng 1 lần (idempotent).
3. Khi cache license hợp lệ, `require_license_then_boot()` KHÔNG gọi `_set_ui_enabled(False)` (tránh nháy disable/enable nút),
   và chỉ gọi `_reveal_main_window_once()` bên trong `_after_ok()` SAU khi `load_configs()` hoàn tất.
4. Khi thiếu/hết hạn license, `require_license_then_boot()` gọi `_set_ui_enabled(False)` và `_reveal_main_window_once()`
   trước khi mở `_license_dialog`.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import main


class StartupWindowLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.orig_revealed = main._main_window_revealed
        self.orig_license_ok = main.LICENSE_OK
        self.orig_license_key = main.LICENSE_KEY
        self.orig_license_req = main.LICENSE_REQUIRED
        main._main_window_revealed = False

    def tearDown(self):
        main._main_window_revealed = self.orig_revealed
        main.LICENSE_OK = self.orig_license_ok
        main.LICENSE_KEY = self.orig_license_key
        main.LICENSE_REQUIRED = self.orig_license_req

    def test_root_withdrawn_before_mainloop_without_early_zoom(self):
        # Xác nhận trên instance root đã tạo lúc import main
        self.assertTrue(getattr(main.root, "_withdraw_called_before_window_exists", False))

        # Xác nhận mã nguồn vùng khởi tạo UI Setup không còn gọi root.state("zoomed") trước build_dashboard()
        src = Path(main.__file__).read_text(encoding="utf-8")
        ui_start = src.index("root = ctk.CTk()")
        build_call = src.index("ui_widgets = build_dashboard(root, ui_state, ui_handlers)")
        startup_slice = src[ui_start:build_call]
        self.assertIn("root.withdraw()", startup_slice)
        self.assertNotIn('root.state("zoomed")', startup_slice)
        self.assertNotIn("root.state('zoomed')", startup_slice)

    def test_reveal_main_window_once_is_idempotent(self):
        mock_root = MagicMock()
        with patch.object(main, "root", mock_root), patch.dict(sys.modules):
            sys.modules.pop("pytest", None)
            main._reveal_main_window_once()
            main._reveal_main_window_once()
            main._reveal_main_window_once()

        self.assertTrue(main._main_window_revealed)
        mock_root.deiconify.assert_called_once_with()
        mock_root.state.assert_called_once_with("zoomed")
        mock_root.lift.assert_called_once_with()

    def test_cached_license_boot_avoids_disable_flash_and_reveals_after_load(self):
        now = int(time.time())
        valid_key = "TEST-CACHE-KEY-999"
        mock_cache = {
            "key": valid_key,
            "device_id": main._device_fingerprint(),
            "last_ok": now,
            "expiry_epoch": now + 86400 * 30,
        }
        scheduled = []
        call_order = []

        def fake_after(delay_ms, fn):
            scheduled.append((delay_ms, fn))

        main.LICENSE_REQUIRED = True
        with patch.object(main, "_load_license_cache", return_value=mock_cache), \
             patch.object(main, "_set_ui_enabled", side_effect=lambda v: call_order.append(("set_ui_enabled", v))) as mock_ui_en, \
             patch.object(main, "load_configs", side_effect=lambda: call_order.append(("load_configs", None))), \
             patch.object(main, "_reveal_main_window_once", side_effect=lambda: call_order.append(("reveal", None))) as mock_reveal, \
             patch.object(main, "_start_youtube_monitor_safe"), \
             patch.object(main, "_license_watchdog"), \
             patch.object(main, "_first_run_download_check_worker"), \
             patch.object(main, "_background_license_sync"), \
             patch.object(main, "_license_dialog") as mock_dlg, \
             patch.object(main.root, "after", side_effect=fake_after):

            main.require_license_then_boot()
            # Trước khi _after_ok chạy: không được disable UI gây nháy, chưa reveal sớm
            mock_ui_en.assert_not_called()
            mock_reveal.assert_not_called()
            mock_dlg.assert_not_called()

            # Chạy callback _after_ok (delay=0)
            after_ok_fns = [fn for d, fn in scheduled if d == 0]
            self.assertEqual(len(after_ok_fns), 1)
            after_ok_fns[0]()

        self.assertEqual(
            call_order,
            [("set_ui_enabled", True), ("load_configs", None), ("reveal", None)],
        )

    def test_missing_license_disables_ui_and_reveals_before_modal(self):
        scheduled = []
        main.LICENSE_REQUIRED = True
        with patch.object(main, "_load_license_cache", return_value={}), \
             patch.object(main, "_set_ui_enabled") as mock_ui_en, \
             patch.object(main, "_reveal_main_window_once") as mock_reveal, \
             patch.object(main, "_license_dialog") as mock_dlg, \
             patch.object(main.root, "after", side_effect=lambda d, fn: scheduled.append((d, fn))):

            main.require_license_then_boot()

            mock_ui_en.assert_called_once_with(False)
            mock_reveal.assert_called_once_with()
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(scheduled[0][0], 100)
            scheduled[0][1]()
            mock_dlg.assert_called_once()
