import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from youtube_monitor import core as yt_core


class TestCookiePolicyMigrationAndDegradedRecovery(unittest.TestCase):
    def test_get_config_migrates_legacy_primary_cookie_policy_once(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "youtube_config.json"
            cfg_path.write_text(json.dumps({"youtube_cookie_policy": "primary"}), encoding="utf-8")

            old_cfg_json = yt_core.CONFIG_JSON
            old_cache = yt_core._config_cache
            try:
                yt_core.CONFIG_JSON = cfg_path
                yt_core._config_cache = None
                cfg = yt_core.get_config()
                self.assertEqual(cfg["youtube_cookie_policy"], "fallback")
                self.assertTrue(cfg["youtube_cookie_policy_migrated"])

                # Verify persisted on disk in temp dir
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["youtube_cookie_policy"], "fallback")
                self.assertTrue(saved["youtube_cookie_policy_migrated"])

                # If user later explicitly sets primary AFTER migration, respect it
                saved["youtube_cookie_policy"] = "primary"
                cfg_path.write_text(json.dumps(saved), encoding="utf-8")
                yt_core._config_cache = None
                cfg2 = yt_core.get_config()
                self.assertEqual(cfg2["youtube_cookie_policy"], "primary")
            finally:
                yt_core.CONFIG_JSON = old_cfg_json
                yt_core._config_cache = old_cache

    def test_recovery_worker_clears_stale_url_and_recovers_from_degraded(self):
        old_pub = yt_core.public_callback_url
        old_attempt = yt_core._recovery_attempt
        old_state = yt_core._monitor_state
        old_auth = yt_core._ngrok_auth_status
        old_started = yt_core._monitor_started
        try:
            yt_core._monitor_started = True
            yt_core.public_callback_url = "https://dead-tunnel.trycloudflare.com/youtube_callback/tok"
            yt_core._recovery_attempt = yt_core.MAX_RECOVERY_ATTEMPTS
            yt_core._ngrok_auth_status = "ready"
            yt_core.stop_event.clear()

            calls = {"recover": 0, "waits": []}

            def _fake_wait(sec):
                calls["waits"].append(sec)

            def _fake_recover(_gen):
                calls["recover"] += 1
                yt_core.public_callback_url = "https://fresh-tunnel.trycloudflare.com/youtube_callback/tok"
                yt_core.stop_event.set()
                return True

            with patch.object(yt_core, "_callback_health_ok", return_value=True), \
                 patch.object(yt_core, "_active_tunnel_alive", return_value=False), \
                 patch.object(yt_core, "_refresh_ngrok_auth_status"), \
                 patch.object(yt_core, "_wait_recovery", side_effect=_fake_wait), \
                 patch.object(yt_core, "_recover_ngrok", side_effect=_fake_recover), \
                 patch.object(yt_core, "_get_monitor_gen", return_value=1), \
                 patch.object(yt_core, "set_websub_health"), \
                 patch.object(yt_core, "log"):
                yt_core._recovery_worker(1)

            self.assertEqual(calls["waits"], [600])
            self.assertEqual(calls["recover"], 1)
            self.assertEqual(yt_core._monitor_state, "RUNNING")
            self.assertIn("fresh-tunnel", yt_core.public_callback_url)
        finally:
            yt_core.stop_event.clear()
            yt_core._monitor_started = old_started
            yt_core.public_callback_url = old_pub
            yt_core._recovery_attempt = old_attempt
            yt_core._monitor_state = old_state
            yt_core._ngrok_auth_status = old_auth


if __name__ == "__main__":
    unittest.main()
