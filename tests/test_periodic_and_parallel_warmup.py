import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main
from youtube_monitor import core as yt_core
from youtube_monitor.key_manager import ApiKeyManager


class TestPeriodicAndParallelWarmup(unittest.TestCase):
    def test_key_manager_marks_403_forbidden_permission_denied_disabled(self):
        from googleapiclient.errors import HttpError
        mgr = ApiKeyManager(keys=["AIzaSyTestForbiddenKey1234567890"])
        resp = MagicMock(status=403, reason="Forbidden")
        content = json.dumps({
            "error": {
                "code": 403,
                "message": "Permission denied on the service.",
                "errors": [{"reason": "forbidden", "message": "Permission denied on the service."}],
            }
        }).encode("utf-8")
        err = HttpError(resp, content)

        res_type = mgr.handle_api_error("AIzaSyTestForbiddenKey1234567890", err)
        self.assertEqual(res_type, "DISABLED")
        self.assertEqual(mgr._keys_map["AIzaSyTestForbiddenKey1234567890"].status, "DISABLED")

    def test_prewarm_profile_by_name_only_warms_api_or_auto(self):
        mock_profiles = {
            "RT 1": {"config": {"upload_mode": "auto"}},
            "BrowserOnly": {"config": {"upload_mode": "browser"}},
        }
        with patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "warmup_single_profile") as mock_warm:
            main._prewarm_profile_by_name("RT 1")
            main._prewarm_profile_by_name("BrowserOnly")
            main._prewarm_profile_by_name("NonExistent")

        mock_warm.assert_called_once_with("RT 1", mock_profiles["RT 1"]["config"], force_refresh=False, apply_defaults=False)

    def test_run_periodic_warmup_cycle_warms_only_running_api_auto_profiles(self):
        mock_profiles = {
            "P_Run_Auto": {"running": True, "config": {"upload_mode": "auto"}},
            "P_Run_Browser": {"running": True, "config": {"upload_mode": "browser"}},
            "P_Stopped_Auto": {"running": False, "config": {"upload_mode": "auto"}},
        }
        with patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "warmup_single_profile", return_value="warmed") as mock_warm, \
             patch("tiktok_signer_bridge.warmup_signer_daemon") as mock_sign, \
             patch.object(main.youtube_monitor.ffmpeg_helper, "detect_gpu_encoder") as mock_gpu:
            warmed = main.run_periodic_warmup_cycle()

        self.assertEqual(warmed, 1)
        mock_sign.assert_called_once()
        mock_gpu.assert_called_once()
        mock_warm.assert_called_once_with("P_Run_Auto", mock_profiles["P_Run_Auto"]["config"], True, False)

    def test_core_prewarm_callback_fires(self):
        seen = []
        done_ev = __import__("threading").Event()

        def _cb(name):
            seen.append(name)
            done_ev.set()

        yt_core.set_prewarm_profile_callback(_cb)
        try:
            yt_core._safe_trigger_prewarm_profile("RT 1")
            self.assertTrue(done_ev.wait(timeout=2.0))
            self.assertEqual(seen, ["RT 1"])
        finally:
            yt_core.set_prewarm_profile_callback(None)

    def test_prewarm_profile_by_name_starts_prefetch_immediately_in_parallel(self):
        import threading
        import time

        mock_profiles = {
            "RT 1": {"config": {"upload_mode": "api"}},
        }
        fake_cookies = {"sessionid": "fake_sess"}
        prefetch_started = threading.Event()
        release_slow_tasks = threading.Event()
        called = {"yt": 0, "post": 0, "signer": 0, "prefetch": 0, "warmup_vod": 0}
        lock = threading.Lock()

        def _slow_yt():
            with lock:
                called["yt"] += 1
            release_slow_tasks.wait(timeout=2.0)

        def _slow_post(**_kw):
            with lock:
                called["post"] += 1
            release_slow_tasks.wait(timeout=2.0)
            return True

        def _fast_signer():
            with lock:
                called["signer"] += 1

        def _prefetch(**kw):
            with lock:
                called["prefetch"] += 1
            self.assertEqual(kw["session_cookies"], fake_cookies)
            self.assertFalse(kw["prime_bandwidth"])
            prefetch_started.set()
            release_slow_tasks.set()  # chỉ mở khóa các tác vụ chậm SAU KHI prefetch đã bắt đầu!
            return {"vid": "v1"}

        def _dup_warmup_vod(**_kw):
            with lock:
                called["warmup_vod"] += 1
            return {}

        t0 = time.monotonic()
        with patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "_extract_vod_runtime_inputs", return_value=(fake_cookies, {"server": "http://127.0.0.1:8080"}, "UA")), \
             patch("youtube_monitor.fast_youtube_dl.prewarm_youtube_fast_client", side_effect=_slow_yt), \
             patch("tiktok_vod_uploader.prewarm_proxy_post_connection", side_effect=_slow_post), \
             patch("tiktok_signer_bridge.warmup_signer_daemon", side_effect=_fast_signer), \
             patch("tiktok_vod_uploader.prefetch_vod_apply", side_effect=_prefetch), \
             patch("tiktok_vod_uploader.warmup_vod_session", side_effect=_dup_warmup_vod):
            main._prewarm_profile_by_name("RT 1")
        elapsed = time.monotonic() - t0

        self.assertTrue(prefetch_started.is_set(), "prefetch_vod_apply must start without waiting on slow yt/post prewarm")
        self.assertLess(elapsed, 1.5)
        self.assertEqual(called["prefetch"], 1)
        self.assertEqual(called["post"], 1)
        self.assertEqual(called["signer"], 1)
        self.assertEqual(called["yt"], 1)
        self.assertEqual(called["warmup_vod"], 0)  # không gọi trùng step1_upload_auth


if __name__ == "__main__":
    unittest.main()
