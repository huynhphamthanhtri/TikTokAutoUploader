"""
test_log_engine.py - Unit tests for BoundedLogQueue and LogEngine.
"""

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from log_engine import (
    BoundedLogQueue,
    LogEngine,
    LogEntry,
    LogLevelPriority,
    configure_debug_file_logger,
    format_publish_to_live_summary,
    get_log_priority,
    reset_debug_file_logger,
    should_show_in_ui,
    summarize_user_error,
    write_debug_log,
)


class TestLogEngine(unittest.TestCase):

    def test_log_priority_mapping(self):
        self.assertEqual(get_log_priority("ERROR"), LogLevelPriority.ERROR)
        self.assertEqual(get_log_priority("tag_warning"), LogLevelPriority.WARNING)
        self.assertEqual(get_log_priority("SUCCESS"), LogLevelPriority.SUCCESS)
        self.assertEqual(get_log_priority("DEBUG"), LogLevelPriority.DEBUG)
        self.assertEqual(get_log_priority("INFO"), LogLevelPriority.INFO)
        self.assertEqual(get_log_priority(None), LogLevelPriority.INFO)

    def test_bounded_queue_capacity_and_eviction(self):
        q = BoundedLogQueue(maxsize=3)
        # Push 3 INFO entries
        self.assertTrue(q.push(LogEntry("info 1", "INFO")))
        self.assertTrue(q.push(LogEntry("info 2", "INFO")))
        self.assertTrue(q.push(LogEntry("info 3", "INFO")))
        self.assertEqual(q.size(), 3)
        self.assertEqual(q.high_water_mark, 3)

        # Push 4th entry with ERROR priority -> should evict one INFO entry
        self.assertTrue(q.push(LogEntry("error 1", "ERROR")))
        self.assertEqual(q.size(), 3)
        self.assertEqual(q.dropped_by_level["INFO"], 1)

        # Push another INFO entry -> cannot evict because all are either INFO/ERROR and queue full
        # It should drop the incoming INFO entry
        result = q.push(LogEntry("info 4", "INFO"))
        self.assertFalse(result)
        self.assertEqual(q.dropped_by_level["INFO"], 2)

    def test_pop_batch(self):
        q = BoundedLogQueue(maxsize=10)
        for i in range(5):
            q.push(LogEntry(f"msg {i}", "INFO"))

        batch = q.pop_batch(max_items=3)
        self.assertEqual(len(batch), 3)
        self.assertEqual(q.size(), 2)

        batch2 = q.pop_batch(max_items=10)
        self.assertEqual(len(batch2), 2)
        self.assertTrue(q.is_empty())

    def test_metrics_collection(self):
        q = BoundedLogQueue(maxsize=5)
        q.push(LogEntry("test 1", "INFO"))
        q.push(LogEntry("test 2", "ERROR"))
        metrics = q.get_metrics()
        self.assertEqual(metrics["size"], 2)
        self.assertEqual(metrics["maxsize"], 5)
        self.assertEqual(metrics["total_enqueued"], 2)
        self.assertEqual(metrics["high_water_mark"], 2)

    def test_log_engine_drain_tick_with_mock_widgets(self):
        engine = LogEngine(maxsize=10, max_lines_per_tick=5)
        mock_root = MagicMock()
        mock_status = MagicMock()
        mock_status.winfo_exists.return_value = True
        mock_status.yview.return_value = (0.0, 1.0)
        mock_trim = MagicMock()

        engine.initialize_ui(
            root=mock_root,
            status_widget=mock_status,
            trim_func=mock_trim,
        )

        engine.post_log("line 1", tag="INFO")
        engine.post_log("line 2", tag="INFO")
        engine.post_log("line 3", tag="ERROR")

        engine.drain_tick()

        mock_status.configure.assert_called()
        self.assertTrue(mock_status.insert.called)
        mock_trim.assert_called_with(mock_status, 500)
        self.assertEqual(engine.queue.total_rendered, 3)

        engine.shutdown()


class TestConciseUiAndDebugLog(unittest.TestCase):

    def tearDown(self):
        reset_debug_file_logger()

    def test_should_show_in_ui_filters_verbose_internals(self):
        hidden_samples = [
            "[WebSub] POST verified bytes=412",
            "[WebSub] Processing 1 entries",
            "[WebSub] Skip -YUVbZJHUD8: channel UC1 inactive",
            "[Retry] Re-enqueue SXXaOiLRM5U (attempt 1/4)",
            "[DL] Bắt đầu tải SXXaOiLRM5U (3 attempt, first=direct)",
            "[DL][SXXaOiLRM5U][1/3] route=direct cookie=0 format=direct-primary",
            "[Worker-4] SXXaOiLRM5U: retry 1/4 sau 0s",
            "[Worker-4] SXXaOiLRM5U: hết lượt thử chu kỳ 1/3; nghỉ 300s rồi thử lại",
            "[RT 1] Bước 1/4 (API): Xác thực quyền tải lên VOD...",
            "[RT 1] Bước 2/4 (API): Dùng phiên VOD đã khởi tạo sẵn (Vid: v123)",
            "[RT 1] Bước 3/4 (API): Tải 3 phần video (13.0 MB)",
            "[RT 1] Bước 3+4 (1-Shot): Upload & ghép mảnh hoàn tất (Vid: v123, 480x854, 61.324s)",
            "[RT 1] Bước 3+4 (1-Shot): Vé chính quá 1.27s -> bắn vé dự phòng (tos16)...",
            "[RT 1]   -> Đang tải phần 1/3 (4.3 MB)...",
            "[RT 1]   -> Ký số thành công (X-Bogus & X-Gnarly đã sẵn sàng)",
            "[RT 1] Bước 5/5 (API): ĐÃ ĐĂNG THÀNH CÔNG! Link: https://www.tiktok.com/video/123",
            "[RT 1] Đang đọc Cookie phiên đăng nhập TikTok...",
            "[RT 1] Mặc định đăng API: Sẵn sàng (Đã xác nhận sessionid hợp lệ).",
            "[RT 1] Đã đưa video vào hàng chờ xử lý: abc.mp4",
            "[RT 1] Đang tải lên qua API: abc.mp4",
            "[RT 1] (FAST_PATH) Nhận video mới: abc.mp4",
            "[RT 1] Đã đăng 3/3 hôm nay.",
            "[RT 1] [TIMING] api: 1.23s",
            "[HOT_DIRECT] abc@UC1",
            "[PREFETCH] warm",
            "[RT 1] Hết video mới trong hàng chờ, đã đóng trình duyệt để tiết kiệm tài nguyên.",
            "[RT 1] Có video mới, đang mở profile để đăng.",
            "[RT 1] Đang khởi động...",
            "[RT 1] Phát hiện video mới: Test Video",
            "Bắt đầu khởi động 1 hồ sơ (Đã chọn)...",
            "Hoàn tất khởi động batch (Đã chọn): Đã start 1, Đã chạy sẵn 0, bỏ qua 0.",
        ]
        for msg in hidden_samples:
            self.assertFalse(should_show_in_ui(msg), f"Expected hidden in UI: {msg}")

    def test_should_show_in_ui_keeps_concise_milestones(self):
        visible_samples = [
            "License OK. Hệ thống sẵn sàng.",
            "[YouTube] YouTube Monitor đã start (WebSub qua cloudflare + polling).",
            "[RT 1] Khởi động OK (0.5s).",
            "[RT 1] Không thể khởi động: cookie hết hạn.",
            "[RT 1] Đã đăng video: https://www.youtube.com/watch?v=abc123 | Tổng 8.2 giây (xử lý: 4.9 giây)",
            "[RT 1] Đăng lỗi: Test Video — lỗi kết nối proxy",
            "[RT 1] Chưa xác nhận đăng: Test Video — chưa xác nhận được kết quả từ TikTok",
            "[RT 1] Bỏ qua: abc.mp4 (đã xử lý trước đó)",
            "[RT 1] Bỏ qua video (không chờ đăng bù, đã xóa file): abc.mp4 (profile chưa chạy)",
            "[RT 1] Đã đạt giới hạn 3/3 hôm nay. Profile chuyển sang chờ ngày mới.",
            "[DL][DISK] vid: Ổ đĩa C:\\ sắp đầy (còn 100 MB < 250 MB)",
            "[Worker-2] vid: đã thử tối đa 3 chu kỳ nhưng thất bại -> dừng retry",
            "[RT 1] Lỗi nghiêm trọng: crashed",
        ]
        for msg in visible_samples:
            self.assertTrue(should_show_in_ui(msg), f"Expected visible in UI: {msg}")

    def test_debug_file_logger_writes_verbatim_and_rotates(self):
        with tempfile.TemporaryDirectory() as td:
            try:
                log_path = Path(td) / "logs" / "debug.log"
                logger = configure_debug_file_logger(log_path, max_bytes=300, backup_count=2)
                self.assertIsNotNone(logger)
                for i in range(25):
                    write_debug_log(f"[RT 1] Bước 3/4 (API): Tải phần {i} tiếng Việt đầy đủ", source="APP")
                self.assertTrue(log_path.exists())
                content = log_path.read_text(encoding="utf-8")
                self.assertIn("tiếng Việt đầy đủ", content)
                backups = list((Path(td) / "logs").glob("debug.log.*"))
                self.assertGreaterEqual(len(backups), 1)
            finally:
                reset_debug_file_logger()

    def test_summarize_user_error(self):
        self.assertEqual(summarize_user_error("[Errno 28] No space left on device"), "ổ đĩa đầy")
        self.assertEqual(summarize_user_error("post_uncertain: timeout after click"), "chưa xác nhận được kết quả từ TikTok")
        self.assertEqual(summarize_user_error("ProxyError: SOCKS5 connection refused"), "lỗi kết nối proxy")
        self.assertEqual(summarize_user_error("ReadTimeout: timed out"), "hết thời gian chờ (timeout)")
        self.assertEqual(summarize_user_error("login_required / invalid cookie"), "cookie/phiên đăng nhập hết hạn")
        self.assertEqual(summarize_user_error("ERROR: Postprocessing: Conversion failed!"), "lỗi xử lý/chuyển mã video")
        self.assertEqual(summarize_user_error("HTTP 403 Forbidden"), "bị chặn (HTTP 403)")
        self.assertEqual(summarize_user_error("Requested format is not available"), "chưa có định dạng video khả dụng")
        self.assertLessEqual(len(summarize_user_error("x" * 200)), 100)

    def test_format_publish_to_live_summary_option_b(self):
        t0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        pub_iso = "2026-12-21T12:00:00Z"
        det_iso = "2026-12-21T12:00:03.300Z"
        finished = t0 + 8.2

        self.assertEqual(
            format_publish_to_live_summary(pub_iso, det_iso, finished_epoch=finished),
            "Tổng 8.2 giây (xử lý: 4.9 giây)",
        )
        self.assertEqual(
            format_publish_to_live_summary(pub_iso, "", finished_epoch=finished),
            "Tổng 8.2 giây",
        )
        self.assertEqual(
            format_publish_to_live_summary("", det_iso, finished_epoch=finished),
            "xử lý: 4.9 giây",
        )
        self.assertEqual(
            format_publish_to_live_summary("", "", finished_epoch=finished, enqueued_epoch=finished - 2.4),
            "xử lý: 2.4 giây",
        )
        self.assertEqual(format_publish_to_live_summary("", "", finished_epoch=finished), "")

    def test_main_update_status_and_yt_log_route_to_debug_file(self):
        import main
        from youtube_monitor import core as yt_core

        with tempfile.TemporaryDirectory() as td:
            try:
                log_path = Path(td) / "logs" / "debug.log"
                configure_debug_file_logger(log_path)
                fake_engine = MagicMock()

                while not yt_core.log_queue.empty():
                    try:
                        yt_core.log_queue.get_nowait()
                    except Exception:
                        break

                with patch("log_engine.get_log_engine", return_value=fake_engine), \
                     patch.dict(main.LOG_RING_BUFFER, {"important": [], "failed": [], "detail": []}, clear=True):
                    main.update_status("[RT 1] Bước 2/4 (API): Khởi tạo phiên tải lên VOD (Ký SigV4)...")
                    main.update_status("[RT 1] Đã đăng video: https://www.youtube.com/watch?v=demo1 | Tổng 8.2 giây (xử lý: 4.9 giây)")
                    yt_core.log("[WebSub] POST verified bytes=412")
                    yt_core.log("[API_HOT_POLL] Bỏ qua: vid123 (profile 'RT 1' không nhận video: profile_not_running)")

                self.assertEqual(fake_engine.post_log.call_count, 1)
                self.assertIn("Đã đăng video: https://www.youtube.com/watch?v=demo1", fake_engine.post_log.call_args[0][0])

                yt_ui_lines = yt_core.get_logs(20)
                self.assertEqual(len(yt_ui_lines), 1)
                self.assertIn("Bỏ qua: vid123", yt_ui_lines[0])

                raw = log_path.read_text(encoding="utf-8")
                self.assertIn("Bước 2/4 (API): Khởi tạo phiên tải lên VOD", raw)
                self.assertIn("[WebSub] POST verified bytes=412", raw)
                self.assertIn("Đã đăng video: https://www.youtube.com/watch?v=demo1", raw)
                self.assertIn("Bỏ qua: vid123", raw)
            finally:
                reset_debug_file_logger()

    def test_on_youtube_video_ready_forwards_publish_and_detect_timestamps(self):
        import main
        from youtube_monitor.core import VideoReadyIntent

        intent = VideoReadyIntent(
            profile_name="RT 1",
            final_path=r"C:\tmp\demo_video.mp4",
            channel_id="UC123",
            youtube_video_id="vidABC",
            title="Demo Title",
            published_iso="2026-12-21T12:00:00Z",
            detected_iso="2026-12-21T12:00:02Z",
            source="FAST_PATH",
        )
        with patch.object(main, "enqueue_video", return_value=(True, "enqueued")) as mock_enq:
            main._on_youtube_video_ready(intent)
        mock_enq.assert_called_once_with(
            "RT 1",
            r"C:\tmp\demo_video.mp4",
            source="FAST_PATH",
            channel_id="UC123",
            youtube_video_id="vidABC",
            title="Demo Title",
            published_iso="2026-12-21T12:00:00Z",
            detected_iso="2026-12-21T12:00:02Z",
        )

    def test_upload_video_emits_concise_posted_and_error_lines(self):
        import main
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as td:
            try:
                vid_path = Path(td) / "sample_short.mp4"
                vid_path.write_bytes(b"video")
                log_path = Path(td) / "logs" / "debug.log"
                configure_debug_file_logger(log_path)

                now_dt = datetime.now(timezone.utc)
                pub_iso = datetime.fromtimestamp(now_dt.timestamp() - 8.5, tz=timezone.utc).isoformat()
                det_iso = datetime.fromtimestamp(now_dt.timestamp() - 4.2, tz=timezone.utc).isoformat()
                main._set_upload_source_timing(
                    str(vid_path),
                    published_iso=pub_iso,
                    detected_iso=det_iso,
                    title="My Short Title",
                    youtube_video_id="ytXYZ123",
                    source="FAST_PATH",
                )

                fake_engine = MagicMock()
                fake_prof = {
                    "running": True,
                    "driver": None,
                    "uploading": False,
                    "config": {"upload_mode": "api"},
                }
                fake_res = SimpleNamespace(
                    outcome="posted",
                    post_dispatched=True,
                    confirmation="api",
                    message="Đã đăng thành công lên TikTok",
                    details={"engine": "api_direct", "video_url": "https://www.tiktok.com/video/999"},
                )
                fake_lc = SimpleNamespace(is_cancelled=False, cancellation_event=None, _cancel_event=None)
                with patch.dict(main.profiles, {"RT 1": fake_prof}, clear=False), \
                     patch.object(main, "LICENSE_KEY", "HUYNHPHAMTHANHTRI"), \
                     patch.object(main, "get_lifecycle", return_value=fake_lc), \
                     patch.object(main, "run_direct_upload", return_value=fake_res), \
                     patch.object(main, "_set_profile_ui"), \
                     patch.object(main, "_advance_patchright_migration"), \
                     patch.object(main, "_cleanup_legacy_profile_after_verified_upload"), \
                     patch.object(main, "save_configs"), \
                     patch.object(main, "_write_upload_benchmark"), \
                     patch.object(main, "_complete_delivery_from_upload"), \
                     patch("log_engine.get_log_engine", return_value=fake_engine):
                    ok = main.upload_video("RT 1", str(vid_path))

                self.assertTrue(ok)
                posted_msgs = [c[0][0] for c in fake_engine.post_log.call_args_list]
                self.assertEqual(len(posted_msgs), 1, f"Expected 1 UI line on posted, got: {posted_msgs}")
                self.assertIn("[RT 1] Đã đăng video: https://www.youtube.com/watch?v=ytXYZ123", posted_msgs[0])
                self.assertIn("Tổng ", posted_msgs[0])
                self.assertIn(" giây (xử lý: ", posted_msgs[0])
                self.assertNotIn("tiktok.com/video/999", posted_msgs[0])
                # Source timing cleaned up after completion
                self.assertEqual(main._UPLOAD_SOURCE_TIMINGS.get(main._upload_timing_key(str(vid_path))), None)
            finally:
                reset_debug_file_logger()

    def test_upload_video_failure_emits_short_vietnamese_reason(self):
        import main
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as td:
            try:
                vid_path = Path(td) / "fail_short.mp4"
                vid_path.write_bytes(b"video")
                log_path = Path(td) / "logs" / "debug.log"
                configure_debug_file_logger(log_path)

                fake_engine = MagicMock()
                fake_prof = {
                    "running": True,
                    "driver": None,
                    "uploading": False,
                    "config": {"upload_mode": "api"},
                }
                fake_res = SimpleNamespace(
                    outcome="rejected",
                    post_dispatched=False,
                    confirmation="none",
                    message="ProxyError: SOCKS5 tunnel failed 10060",
                    details={},
                )
                fake_lc = SimpleNamespace(is_cancelled=False, cancellation_event=None, _cancel_event=None)
                with patch.dict(main.profiles, {"RT 1": fake_prof}, clear=False), \
                     patch.object(main, "LICENSE_KEY", "HUYNHPHAMTHANHTRI"), \
                     patch.object(main, "get_lifecycle", return_value=fake_lc), \
                     patch.object(main, "run_direct_upload", return_value=fake_res), \
                     patch.object(main, "_set_profile_ui"), \
                     patch.object(main, "_append_failed_upload_log"), \
                     patch.object(main, "_write_upload_benchmark"), \
                     patch.object(main, "_complete_delivery_from_upload"), \
                     patch("log_engine.get_log_engine", return_value=fake_engine):
                    ok = main.upload_video("RT 1", str(vid_path))

                self.assertFalse(ok)
                posted_msgs = [c[0][0] for c in fake_engine.post_log.call_args_list]
                self.assertEqual(len(posted_msgs), 1, f"Expected 1 UI line on failure, got: {posted_msgs}")
                self.assertIn("[RT 1] Đăng lỗi: fail_short.mp4 — lỗi kết nối proxy", posted_msgs[0])
            finally:
                reset_debug_file_logger()

    def test_upload_pacing_by_license_key(self):
        import main
        import threading

        # Priority owner key -> 0.0s (case/whitespace insensitive)
        for vip in ("HUYNHPHAMTHANHTRI", "huynhphamthanhtri", "  HuynhPhamThanhTri  "):
            with patch.object(main, "LICENSE_KEY", vip):
                self.assertEqual(main._get_upload_pacing_delay_seconds(), 0.0)

        # Other keys -> strictly inside [1.5, 2.0]
        with patch.object(main, "LICENSE_KEY", "CUSTOMER_KEY_123"):
            for _ in range(20):
                d = main._get_upload_pacing_delay_seconds()
                self.assertGreaterEqual(d, 1.5)
                self.assertLessEqual(d, 2.0)

        # Empty LICENSE_KEY falls back to cache
        with patch.object(main, "LICENSE_KEY", None), \
             patch.object(main, "_load_license_cache", return_value={"key": "HUYNHPHAMTHANHTRI"}):
            self.assertEqual(main._get_upload_pacing_delay_seconds(), 0.0)

        with patch.object(main, "LICENSE_KEY", None), \
             patch.object(main, "_load_license_cache", return_value={"key": "OTHER_USER"}):
            d = main._get_upload_pacing_delay_seconds()
            self.assertTrue(1.5 <= d <= 2.0)

        # _wait_upload_pacing_delay respects cancel_event immediately
        ev = threading.Event()
        ev.set()
        with patch.object(main, "LICENSE_KEY", "OTHER_USER"), \
             patch("log_engine.write_debug_log"):
            ret = main._wait_upload_pacing_delay("P1", cancel_event=ev)
            self.assertTrue(1.5 <= ret <= 2.0)

    def test_vod_connection_aborted_shows_single_ui_line_keeps_debug_detail(self):
        """Regression (uk.2611kgcog 08:00:48): collapse 3 VOD error lines to 1 UI line while keeping full traceback/10053 in debug.log."""
        import main

        raw_1shot = (
            "[uk.2611kgcog] 1-Shot Step 3+4 thất bại: ('Connection aborted.', "
            "ConnectionAbortedError(10053, 'An established connection was aborted by the software in your host machine', None, 10053, None)) "
            "— dừng, không bắn vé phụ / không xin lại vé."
        )
        raw_vod = (
            "[uk.2611kgcog] Lỗi tải lên VOD: 1-Shot Step 3+4 thất bại: ('Connection aborted.', "
            "ConnectionAbortedError(10053, 'An established connection was aborted by the software in your host machine', None, 10053, None))"
        )
        summary_line = "[uk.2611kgcog] Đăng lỗi: 遅刻したスバル.mp4 — lỗi mạng/kết nối"

        self.assertFalse(should_show_in_ui(raw_1shot))
        self.assertFalse(should_show_in_ui(raw_vod))
        self.assertFalse(should_show_in_ui("[uk.2611kgcog] Phiên đăng nhập hết hạn: token expired"))
        self.assertFalse(should_show_in_ui("[uk.2611kgcog] Tài khoản bị tạm khóa đăng: blocked"))
        self.assertFalse(should_show_in_ui("[uk.2611kgcog] TikTok từ chối xuất bản: bad caption"))
        self.assertFalse(should_show_in_ui("[uk.2611kgcog] Lỗi ngoại lệ trong Direct API Uploader: boom"))
        self.assertTrue(should_show_in_ui(summary_line))

        with tempfile.TemporaryDirectory() as td:
            try:
                log_path = Path(td) / "logs" / "debug.log"
                configure_debug_file_logger(log_path)
                fake_engine = MagicMock()
                with patch("log_engine.get_log_engine", return_value=fake_engine):
                    main.update_status(raw_1shot)
                    main.update_status(raw_vod)
                    main.update_status(summary_line)

                posted = [c[0][0] for c in fake_engine.post_log.call_args_list]
                self.assertEqual(posted, [summary_line])
                debug_txt = log_path.read_text(encoding="utf-8")
                self.assertIn("ConnectionAbortedError(10053", debug_txt)
                self.assertIn("Lỗi tải lên VOD:", debug_txt)
            finally:
                reset_debug_file_logger()


if __name__ == "__main__":
    unittest.main()
