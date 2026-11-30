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


if __name__ == "__main__":
    unittest.main()
