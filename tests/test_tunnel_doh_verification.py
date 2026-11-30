import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from youtube_monitor import core as yt_core


class TestTunnelDohVerification(unittest.TestCase):
    def setUp(self):
        yt_core._reset_ngrok_verification_log_state()

    def test_resolve_host_via_doh_falls_back_to_google_doh(self):
        resp_fail = MagicMock(status_code=503)
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {
            "Answer": [
                {"type": 5, "data": "cname.example.com."},
                {"type": 1, "data": "104.16.230.132"},
            ]
        }
        with patch.object(yt_core.requests, "get", side_effect=[resp_fail, resp_ok]) as mock_get:
            ip = yt_core._resolve_host_via_doh("grant-pcs-suited-trustees.trycloudflare.com")
        self.assertEqual(ip, "104.16.230.132")
        self.assertEqual(mock_get.call_count, 2)

    def test_verify_public_tunnel_recovers_via_doh_on_11001_dns_error(self):
        dns_exc = OSError("Failed to resolve 'x.trycloudflare.com' ([Errno 11001] getaddrinfo failed)")
        with patch.object(yt_core.requests, "get", side_effect=dns_exc), \
             patch.object(yt_core, "_verify_tunnel_via_doh", return_value=True) as mock_doh, \
             patch.object(yt_core, "log") as mock_log:
            ok = yt_core._verify_public_tunnel("https://x.trycloudflare.com", "Cloudflare", max_attempts=3)

        self.assertTrue(ok)
        self.assertTrue(yt_core._last_verify_was_dns_error)
        mock_doh.assert_called_once()
        self.assertTrue(any("DoH 1.1.1.1" in str(c.args[0]) for c in mock_log.call_args_list))

    def test_verify_cloudflare_tunnel_uses_extended_attempts_and_fails_when_both_fail(self):
        dns_exc = OSError("[Errno 11001] getaddrinfo failed")
        with patch.object(yt_core.requests, "get", side_effect=dns_exc) as mock_get, \
             patch.object(yt_core, "_verify_tunnel_via_doh", return_value=False) as mock_doh, \
             patch.object(yt_core.time, "sleep"), \
             patch.object(yt_core, "log"):
            ok = yt_core._verify_cloudflare_tunnel("https://dead.trycloudflare.com")

        self.assertFalse(ok)
        self.assertEqual(mock_get.call_count, 10)
        self.assertEqual(mock_doh.call_count, 10)


if __name__ == "__main__":
    unittest.main()
