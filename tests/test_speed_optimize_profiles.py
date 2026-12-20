import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import main


class TestSpeedOptimizeProfiles(unittest.TestCase):
    def test_apply_speed_optimal_defaults_sets_expected_flags(self):
        cfg = {"upload_mode": "browser", "upload_bypass_hosts": True, "headless": False, "open_only_when_video": False}
        out = main.apply_speed_optimal_defaults(cfg)
        self.assertEqual(out["upload_mode"], "auto")
        self.assertFalse(out["upload_bypass_hosts"])
        self.assertTrue(out["headless"])
        self.assertTrue(out["open_only_when_video"])
        self.assertEqual(out["browser_engine"], "patchright")

    def test_apply_speed_optimal_defaults_preserves_api_mode(self):
        cfg = {"upload_mode": "api"}
        out = main.apply_speed_optimal_defaults(cfg, preserve_api_mode=True)
        self.assertEqual(out["upload_mode"], "api")
        self.assertFalse(out["upload_bypass_hosts"])

    def test_import_plans_sets_optimal_speed_defaults(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            mock_profiles = {}
            mock_projects = {"Mặc định": set()}
            plans = [
                {
                    "action": "add",
                    "record": {
                        "name": "SpeedProf1",
                        "cookie_str": "",
                        "email": "",
                        "password": "",
                        "tiktok_id": "@speed1",
                        "auth2fa": "",
                        "passmail": "",
                        "mail_backup": "",
                        "pass_mail_backup": "",
                        "note": "",
                        "proxy_string": "1.2.3.4:8080:u:p",
                    },
                }
            ]
            with patch.object(main, "app_base_dir", return_value=tmp_root), \
                 patch.object(main, "profiles", mock_profiles), \
                 patch.object(main, "projects", mock_projects), \
                 patch.object(main, "_find_profile_with_data_dir", return_value=None), \
                 patch.object(main, "create_owned_root", lambda p: Path(p).mkdir(parents=True, exist_ok=True)):
                res = main._apply_import_plans(plans, proxy_type="http", default_project="Mặc định")

            self.assertEqual(res["added"], ["SpeedProf1"])
            cfg = mock_profiles["SpeedProf1"]["config"]
            self.assertEqual(cfg["upload_mode"], "auto")
            self.assertFalse(cfg["upload_bypass_hosts"])
            self.assertTrue(cfg["headless"])
            self.assertTrue(cfg["open_only_when_video"])
            self.assertEqual(cfg["browser_engine"], "patchright")

    @patch("main._selected_profile_names", return_value=[])
    @patch("main.messagebox.showinfo")
    def test_batch_optimize_profiles_empty_selection(self, mock_info, _mock_sel):
        with patch.object(main, "_license_guard", return_value=True):
            main.batch_optimize_profiles()
            mock_info.assert_called_once()

    @patch("main._selected_profile_names", return_value=["P1", "P2"])
    def test_batch_optimize_profiles_updates_configs_and_warms_up(self, _mock_sel):
        mock_profiles = {
            "P1": {"config": {"upload_mode": "browser", "upload_bypass_hosts": True, "headless": False, "open_only_when_video": False, "cookie_str": "sessionid=abc123;"}},
            "P2": {"config": {"upload_mode": "api", "upload_bypass_hosts": True, "cookie_str": ""}},
        }
        with patch.object(main, "_license_guard", return_value=True), \
             patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "save_configs") as mock_save, \
             patch.object(main, "update_profile_list") as mock_upd, \
             patch.object(main, "request_profile_refresh"), \
             patch.object(main, "update_status"), \
             patch.object(main, "toast_manager") as _mock_toast, \
             patch.object(main, "threading") as mock_threading:
            # Make Thread run synchronously in test
            def _sync_thread(target=None, daemon=None):
                t = MagicMock()
                t.start.side_effect = target
                return t
            mock_threading.Thread.side_effect = _sync_thread

            with patch("tiktok_signer_bridge.warmup_signer_daemon") as mock_warm_sign, \
                 patch("tiktok_cookie_extractor.get_profile_tiktok_cookies", side_effect=[{"sessionid": "abc123"}, {}]), \
                 patch("tiktok_vod_uploader.warmup_vod_session") as mock_warm_vod:
                main.batch_optimize_profiles()

            mock_save.assert_called_once()
            mock_upd.assert_called_once()
            self.assertEqual(mock_profiles["P1"]["config"]["upload_mode"], "auto")
            self.assertFalse(mock_profiles["P1"]["config"]["upload_bypass_hosts"])
            self.assertTrue(mock_profiles["P1"]["config"]["open_only_when_video"])
            self.assertEqual(mock_profiles["P2"]["config"]["upload_mode"], "api")
            self.assertFalse(mock_profiles["P2"]["config"]["upload_bypass_hosts"])
            mock_warm_sign.assert_called()
            mock_warm_vod.assert_called_once()

    def test_ui_handlers_contains_batch_optimize_profiles(self):
        self.assertIn("batch_optimize_profiles", main.ui_handlers)
        self.assertIs(main.ui_handlers["batch_optimize_profiles"], main.batch_optimize_profiles)

    def test_capture_after_manual_close_auto_optimizes_and_warms_up(self):
        mock_profiles = {
            "RT 1": {
                "running": False,
                "uploading": False,
                "session_busy": False,
                "config": {
                    "upload_mode": "browser",
                    "upload_bypass_hosts": True,
                    "headless": False,
                    "open_only_when_video": False,
                    "cookie_str": "sessionid=xyz789;",
                },
            }
        }
        with patch.object(main, "profiles", mock_profiles), \
             patch.object(main, "_capture_tiktok_cookies_worker", return_value=False), \
             patch.object(main, "_inspect_tiktok_account_worker"), \
             patch.object(main, "save_configs") as mock_save, \
             patch.object(main, "update_status") as mock_status, \
             patch("tiktok_signer_bridge.warmup_signer_daemon") as mock_warm_sign, \
             patch("tiktok_cookie_extractor.get_profile_tiktok_cookies", return_value={"sessionid": "xyz789"}), \
             patch("tiktok_vod_uploader.warmup_vod_session") as mock_warm_vod:
            main._capture_after_manual_close("RT 1")

        cfg = mock_profiles["RT 1"]["config"]
        self.assertEqual(cfg["upload_mode"], "auto")
        self.assertFalse(cfg["upload_bypass_hosts"])
        self.assertTrue(cfg["open_only_when_video"])
        mock_save.assert_called_once()
        mock_warm_sign.assert_called_once()
        mock_warm_vod.assert_called_once()
        self.assertFalse(mock_profiles["RT 1"]["session_busy"])
        self.assertTrue(any("tự động tối ưu" in str(c.args[0]) for c in mock_status.call_args_list))


if __name__ == "__main__":
    unittest.main()
