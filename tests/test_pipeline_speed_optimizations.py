"""Comprehensive tests for full-pipeline speed optimizations (Stage 1, Stage 2, Stage 3, Overlap).

Follows AGENTS.md zero-live-mutation and realistic edge-case / fallback rules.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from youtube_monitor import core as yt_core
from youtube_monitor.key_manager import ApiKeyManager
from youtube_monitor.predictive_scheduler import PredictiveScheduler
from tiktok_publish_client import TikTokPublishClient
from tiktok_vod_uploader import (
    _PREFETCH_APPLY_CACHE,
    _STS_AUTH_CACHE,
    SINGLE_CHUNK_THRESHOLD_BYTES,
    TikTokVodUploader,
    VodUploadError,
    prefetch_vod_apply,
)


class _MemChannelsStore:
    def __init__(self, channels):
        self._channels = channels

    def all_items(self):
        return self._channels

    def get_meta(self, cid):
        return self._channels.get(cid)

    def update_meta(self, cid, **kwargs):
        if cid in self._channels:
            self._channels[cid].update(kwargs)


class TestStage1DetectionSpeed(unittest.TestCase):
    def test_parallel_safety_net_rss_and_404_api_fallback(self):
        store = _MemChannelsStore({
            "UC_RSS_1": {"active": True, "timezone": "UTC"},
            "UC_RSS_2": {"active": True, "timezone": "UTC"},
            "UC_404_3": {"active": True, "timezone": "UTC", "uploads_playlist_id": "UU_404_3"},
        })
        key_mgr = ApiKeyManager(["KEY_1"])
        detected = []
        lock = threading.Lock()

        def on_detected(cid, vid, pub, det, src):
            with lock:
                detected.append((cid, vid, src))
            return True

        scheduler = PredictiveScheduler(store, key_mgr, on_detected)

        def fake_rss_get(url, headers=None, timeout=None):
            resp = MagicMock()
            if "UC_404_3" in url:
                resp.status_code = 404
                resp.text = ""
                return resp
            vid = "VID_111" if "UC_RSS_1" in url else "VID_222"
            resp.status_code = 200
            resp.text = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
                'xmlns="http://www.w3.org/2005/Atom">'
                f'<entry><yt:videoId>{vid}</yt:videoId>'
                '<published>2026-12-06T10:00:00Z</published></entry></feed>'
            )
            return resp

        def fake_api_get(url, params=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "items": [
                    {
                        "snippet": {"publishedAt": "2026-12-06T10:01:00Z"},
                        "contentDetails": {"videoId": "VID_333", "videoPublishedAt": "2026-12-06T10:01:00Z"},
                    }
                ]
            }
            return resp

        scheduler._rss_session.get = MagicMock(side_effect=fake_rss_get)
        scheduler._api_session.get = MagicMock(side_effect=fake_api_get)

        count = scheduler.run_safety_net_check()
        self.assertEqual(count, 3)
        by_cid = {cid: (vid, src) for cid, vid, src in detected}
        self.assertEqual(by_cid["UC_RSS_1"], ("VID_111", "RSS_SAFETY_NET"))
        self.assertEqual(by_cid["UC_RSS_2"], ("VID_222", "RSS_SAFETY_NET"))
        self.assertEqual(by_cid["UC_404_3"], ("VID_333", "API_SAFETY_NET"))

    def test_direct_rest_poll_rotates_key_on_403_quota_and_429(self):
        store = _MemChannelsStore({"UC_ROT": {"active": True, "uploads_playlist_id": "UU_ROT"}})
        key_mgr = ApiKeyManager(["KEY_QUOTA", "KEY_RATE", "KEY_OK"])
        detected = []
        scheduler = PredictiveScheduler(
            store,
            key_mgr,
            lambda cid, vid, pub, det, src: detected.append((cid, vid, src)) or True,
        )

        calls = []

        def fake_api_get(url, params=None, timeout=None):
            k = (params or {}).get("key")
            calls.append((k, (params or {}).get("fields", "")))
            resp = MagicMock()
            if k == "KEY_QUOTA":
                resp.status_code = 403
                resp.text = json.dumps({
                    "error": {"code": 403, "errors": [{"reason": "quotaExceeded", "message": "Quota exceeded"}]}
                })
                return resp
            if k == "KEY_RATE":
                resp.status_code = 429
                resp.text = json.dumps({
                    "error": {"code": 429, "errors": [{"reason": "rateLimitExceeded", "message": "Rate limit"}]}
                })
                return resp
            resp.status_code = 200
            resp.json.return_value = {
                "items": [{
                    "snippet": {"publishedAt": "2026-12-06T10:05:00Z"},
                    "contentDetails": {"videoId": "VID_ROT_OK", "videoPublishedAt": "2026-12-06T10:05:00Z"},
                }]
            }
            return resp

        scheduler._api_session.get = MagicMock(side_effect=fake_api_get)
        cnt = scheduler.poll_channel_via_api("UC_ROT", source="API_PREDICTIVE", max_results=1)

        self.assertEqual(cnt, 1)
        self.assertEqual(detected, [("UC_ROT", "VID_ROT_OK", "API_PREDICTIVE")])
        self.assertEqual([k for k, _ in calls], ["KEY_QUOTA", "KEY_RATE", "KEY_OK"])
        self.assertTrue(all("publishedAt" in fields for _, fields in calls))
        statuses = {s["key"]: s["status"] for s in key_mgr.get_all_status()}
        self.assertEqual(statuses["KEY_QUOTA"], "QUOTA_EXCEEDED")
        self.assertEqual(statuses["KEY_RATE"], "RATE_LIMITED")
        self.assertEqual(statuses["KEY_OK"], "ACTIVE")


class TestStage2DownloadAndFFmpegSpeed(unittest.TestCase):
    def test_short_45s_uses_itsscale_zero_reencode(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "short45.mp4"
            src.write_bytes(b"mock_mp4_data")
            captured_cmds = []

            def fake_run_ffmpeg(args):
                captured_cmds.append(args)
                out_file = Path(args[-1])
                out_file.write_bytes(b"slowed_copy_mp4")
                proc = MagicMock(returncode=0)
                return proc, ""

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(45.0, True)), \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg", side_effect=fake_run_ffmpeg), \
                 patch.object(yt_core.ffmpeg_helper, "probe_duration", return_value=61.0):
                out_path, created = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            self.assertIn("-itsscale", cmd)
            self.assertIn("-c:v", cmd)
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertTrue(Path(out_path).exists())
            self.assertEqual(created, [out_path])
            self.assertFalse(src.exists())

    def test_short_45s_itsscale_failure_falls_back_to_reencode(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "short45_bad.mp4"
            src.write_bytes(b"mock_mp4_data")
            captured_cmds = []

            def fake_run_ffmpeg(args):
                captured_cmds.append(args)
                out_file = Path(args[-1])
                if "-itsscale" in args:
                    out_file.write_bytes(b"bad_short")
                    return MagicMock(returncode=0), ""
                out_file.write_bytes(b"good_nvenc")
                return MagicMock(returncode=0), ""

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(45.0, True)), \
                 patch.object(yt_core.ffmpeg_helper, "detect_gpu_encoder", return_value="h264_nvenc"), \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg", side_effect=fake_run_ffmpeg), \
                 patch.object(yt_core.ffmpeg_helper, "probe_duration", side_effect=[30.0, 61.0]):
                out_path, created = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            self.assertEqual(len(captured_cmds), 2)
            self.assertIn("-itsscale", captured_cmds[0])
            self.assertIn("h264_nvenc", captured_cmds[1])
            self.assertEqual(created, [out_path])

    def test_short_25s_skips_itsscale_and_uses_fast_nvenc_cq26(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "short25.mp4"
            src.write_bytes(b"mock_mp4_data")
            captured_cmds = []

            def fake_run_ffmpeg(args):
                captured_cmds.append(args)
                Path(args[-1]).write_bytes(b"nvenc_out")
                return MagicMock(returncode=0), ""

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(25.0, True)), \
                 patch.object(yt_core.ffmpeg_helper, "detect_gpu_encoder", return_value="h264_nvenc"), \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg", side_effect=fake_run_ffmpeg), \
                 patch.object(yt_core.ffmpeg_helper, "probe_duration", return_value=61.0):
                out_path, _ = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            self.assertNotIn("-itsscale", cmd)
            self.assertIn("h264_nvenc", cmd)
            self.assertEqual(cmd[cmd.index("-cq") + 1], "26")
            self.assertTrue(Path(out_path).exists())

    def test_download_one_result_uncaps_cf_and_drops_faststart(self):
        with tempfile.TemporaryDirectory() as tmp:
            captured_opts = []

            def fake_run_ytdlp(vid, url, opts):
                captured_opts.append(opts)
                dl_dir = Path(opts["outtmpl"]).parent
                dl_dir.mkdir(parents=True, exist_ok=True)
                p = dl_dir / "testvid.mp4"
                p.write_bytes(b"mp4data")
                return {"title": "BenchTitle", "duration": 90.0}, str(p), ""

            mock_store = MagicMock(get_meta=MagicMock(return_value={"folder": tmp, "process_short": False}), mark_seen_only=MagicMock())
            with patch.object(yt_core, "channels_store", mock_store), \
                 patch.object(yt_core, "get_config", return_value={"concurrent_fragments": 8}), \
                 patch.object(yt_core, "_claim_download", return_value=True), \
                 patch.object(yt_core, "_release_download"), \
                 patch.object(yt_core, "_build_attempt_plan", return_value=[yt_core.YtdlpAttempt("direct-primary", "direct", "", False, yt_core.FORMAT_FAST_720P)]), \
                 patch.object(yt_core, "_run_ytdlp_download", side_effect=fake_run_ytdlp), \
                 patch.object(yt_core, "_finalize_video", side_effect=lambda p, o, t, v: p), \
                 patch.object(yt_core, "append_activity"), \
                 patch.object(yt_core, "append_csv_log"), \
                 patch.object(yt_core, "remember_download"):
                outcome = yt_core._download_one_result("UC_X", "VID_FAST_8", target_folder=tmp, process_short=False)

            self.assertTrue(outcome.ok, outcome.detail)
            self.assertEqual(len(captured_opts), 1)
            self.assertEqual(captured_opts[0]["concurrent_fragment_downloads"], 8)
            self.assertNotIn("postprocessor_args", captured_opts[0])

    def test_thread_local_ytdlp_pool_reuses_and_evicts_on_error(self):
        created = []

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
                self.params = {"outtmpl": {"default": opts["outtmpl"]}, "format": opts.get("format")}
                self.closed = False
                self.calls = 0
                created.append(self)

            def extract_info(self, url, download=False):
                self.calls += 1
                if "ERR" in url:
                    raise RuntimeError("transient error")
                return {"id": "v1", "duration": 65, "format_id": "18", "height": 360, "ext": "mp4", "vcodec": "avc1"}

            def process_ie_result(self, info, download=True):
                return info

            def prepare_filename(self, info):
                return self.params["outtmpl"]["default"].replace("%(ext)s", "mp4")

            def close(self):
                self.closed = True

        yt_core._evict_thread_ytdlp()
        base = {"format": "18", "outtmpl": "/tmp/a/%(ext)s", "extractor_args": {"youtube": {"player_client": ["android"]}}}
        with patch.object(yt_core, "_get_yt_dlp_class", return_value=FakeYdl), \
             patch.object(yt_core, "get_max_video_seconds", return_value=0):
            _, p1, _ = yt_core._run_ytdlp_download("v1", "https://youtu.be/v1", dict(base, outtmpl="/tmp/a/%(ext)s"))
            _, p2, _ = yt_core._run_ytdlp_download("v2", "https://youtu.be/v2", dict(base, outtmpl="/tmp/b/%(ext)s"))
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].calls, 2)
            self.assertEqual(p1, "/tmp/a/mp4")
            self.assertEqual(p2, "/tmp/b/mp4")
            with self.assertRaises(RuntimeError):
                yt_core._run_ytdlp_download("vERR", "https://youtu.be/ERR", dict(base, outtmpl="/tmp/c/%(ext)s"))
            self.assertTrue(created[0].closed)
        yt_core._evict_thread_ytdlp()


class TestStage3VodAndPublishSpeed(unittest.TestCase):
    def setUp(self):
        _STS_AUTH_CACHE.clear()
        _PREFETCH_APPLY_CACHE.clear()
        self.cookies = {"sessionid": "sid_fast_123", "uid_tt": "99887766"}
        self.proxy_cfg = {"use_proxy": True, "proxy_string": "127.0.0.1:8888", "proxy_type": "http"}

    def test_step3_proxy_h1_routing_single_under_8mb_3_workers_shorts_and_4_workers_above_16mb(self):
        import zlib
        apply_data = {
            "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
            "store_uri": "tos/mock_uri",
            "store_auth": "mock_auth",
        }

        def _real_crc_resp(url, data=None, **kw):
            c = f"{zlib.crc32(data or b'') & 0xFFFFFFFF:08x}"
            r = MagicMock(status_code=200)
            r.json.return_value = {"code": 2000, "data": {"crc32": c}}
            return r

        def _forbid_direct():
            raise AssertionError("Must NOT use direct pool with proxy!")

        with tempfile.TemporaryDirectory() as tmp:
            # 1) 1.5 MB <= 8 MB -> 1 stream via Proxy HTTP/1.1 Keep-Alive (never direct!)
            up1 = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=True, use_session_pool=False)
            f1 = Path(tmp) / "v1_5.mp4"
            b1 = b"a" * int(1.5 * 1024 * 1024)
            f1.write_bytes(b1)
            mock_px_1 = MagicMock()
            mock_px_1.post.side_effect = _real_crc_resp
            with patch("tiktok_vod_uploader._get_proxy_http1_pool", return_value=mock_px_1), \
                 patch("tiktok_vod_uploader._get_direct_http_pool", new=_forbid_direct):
                crc1 = up1.step3_upload_chunks(apply_data, f1)
            self.assertEqual(crc1, [f"{zlib.crc32(b1) & 0xFFFFFFFF:08x}"])
            self.assertEqual(mock_px_1.post.call_count, 1)

            # 2) 5.5 MB <= 8 MB -> 1 stream via Proxy HTTP/1.1 Keep-Alive
            self.assertGreater(int(5.5 * 1024 * 1024), SINGLE_CHUNK_THRESHOLD_BYTES)
            up2 = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=True, use_session_pool=False)
            f5 = Path(tmp) / "v5_5.mp4"
            b5 = b"b" * int(5.5 * 1024 * 1024)
            f5.write_bytes(b5)
            mock_px_5 = MagicMock()
            mock_px_5.post.side_effect = _real_crc_resp
            with patch("tiktok_vod_uploader._get_proxy_http1_pool", return_value=mock_px_5), \
                 patch("tiktok_vod_uploader._get_direct_http_pool", new=_forbid_direct):
                crc5 = up2.step3_upload_chunks(apply_data, f5)
            self.assertEqual(crc5, [f"{zlib.crc32(b5) & 0xFFFFFFFF:08x}"])
            self.assertEqual(mock_px_5.post.call_count, 1)

            # 3) 12 MB <= 25 MB -> vẫn giữ 1 stream Keep-Alive qua Proxy HTTP/1.1 (tránh contention)
            up_m = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=True, use_session_pool=False)
            f12 = Path(tmp) / "v12.mp4"
            f12.write_bytes(b"m" * (12 * 1024 * 1024))
            mock_px_12 = MagicMock()
            mock_px_12.post.side_effect = _real_crc_resp
            with patch("tiktok_vod_uploader._get_proxy_http1_pool", return_value=mock_px_12), \
                 patch("tiktok_vod_uploader._get_direct_http_pool", new=_forbid_direct):
                crc12 = up_m.step3_upload_chunks(apply_data, f12)
            self.assertEqual(len(crc12), 1)
            self.assertEqual(mock_px_12.post.call_count, 1)

            # 4) 28 MB (> 25 MB) -> 4 chunks via Proxy HTTP/1.1 Keep-Alive (không hedge trùng lặp)
            up3 = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=True, use_session_pool=False)
            f28 = Path(tmp) / "v28.mp4"
            f28.write_bytes(b"c" * (28 * 1024 * 1024))
            mock_px_28 = MagicMock()
            mock_px_28.post.side_effect = _real_crc_resp
            with patch("tiktok_vod_uploader._get_proxy_http1_pool", return_value=mock_px_28), \
                 patch("tiktok_vod_uploader._get_direct_http_pool", new=_forbid_direct):
                crc28 = up3.step3_upload_chunks(apply_data, f28)
            self.assertEqual(len(crc28), 4)
            self.assertEqual(mock_px_28.post.call_count, 4)

    def test_step4_commit_reuses_proxy_h1_pool_then_proxy_session_fallback(self):
        up = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=False, use_session_pool=False)
        apply_data = {
            "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
            "store_uri": "tos/mock_uri",
            "store_auth": "mock_auth",
            "vid": "vid_initial",
        }
        auth_data = {"session_token": "st", "secret_access_key": "sk"}

        # 1) Reuse warm proxy HTTP/1.1 pool from Step 3 -> proxy_session.post is not touched!
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {
            "code": 2000,
            "data": {"post_upload_resp": {"results": [{"vid": "vid_h1_ok", "video_meta": {"Width": 720, "Height": 1280, "Duration": 61.0}}]}},
        }
        proxy_calls = []
        up.proxy_session = SimpleNamespace(post=lambda *a, **kw: proxy_calls.append(1))
        fake_h1_pool = SimpleNamespace(post=MagicMock(return_value=ok_resp))
        up._last_direct_session = fake_h1_pool
        res = up.step4_commit(apply_data, ["abcd1234"], auth_data, total_size=1234)
        self.assertEqual(res["vid"], "vid_h1_ok")
        fake_h1_pool.post.assert_called_once()
        self.assertEqual(proxy_calls, [])

        # 2) H1 pool commit raises timeout -> transparently falls back to proxy_session.post
        proxy_resp = MagicMock(status_code=200)
        proxy_resp.json.return_value = {
            "code": 2000,
            "data": {"post_upload_resp": {"results": [{"vid": "vid_proxy_fb", "video_meta": {"Width": 720, "Height": 1280, "Duration": 61.0}}]}},
        }
        up2 = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=False, use_session_pool=False)
        fallback_calls = []

        def fake_proxy_post(*a, **kw):
            fallback_calls.append(a[0])
            return proxy_resp

        up2.proxy_session = SimpleNamespace(post=fake_proxy_post)
        up2._last_direct_session = SimpleNamespace(post=MagicMock(side_effect=RuntimeError("Proxy H1 reset")))
        res2 = up2.step4_commit(apply_data, ["abcd1234"], auth_data, total_size=1234)
        self.assertEqual(res2["vid"], "vid_proxy_fb")
        self.assertEqual(len(fallback_calls), 1)

    def test_prefetch_vod_apply_single_use_and_stale_refresh(self):
        up = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, use_session_pool=False)
        auth_mock = {"access_key_id": "ak", "secret_access_key": "sk", "session_token": "tok", "store_region": "us-east-1"}
        prefetched_apply = {"upload_host": "tos.tiktokcdn.com", "store_uri": "prefetched", "store_auth": "pa", "vid": "v_pre"}
        fresh_apply = {"upload_host": "tos.tiktokcdn.com", "store_uri": "fresh", "store_auth": "fa", "vid": "v_fresh"}

        with tempfile.TemporaryDirectory() as tmp:
            vf = Path(tmp) / "u.mp4"
            vf.write_bytes(b"x" * 1024)

            with patch.object(TikTokVodUploader, "step1_upload_auth", return_value=auth_mock) as m_s1, \
                 patch.object(TikTokVodUploader, "step2_apply_upload", side_effect=[prefetched_apply, fresh_apply]) as m_s2:
                prefetch_vod_apply(self.cookies, proxy_cfg=self.proxy_cfg)
                self.assertEqual(m_s1.call_count, 1)
                self.assertEqual(m_s2.call_count, 1)

                # Simulate step3 failing on prefetched ticket then succeeding on refreshed ticket
                with patch.object(up, "step3_upload_chunks", side_effect=[VodUploadError("stale ticket"), ["11223344"]]) as m_s3, \
                     patch.object(up, "step4_commit", return_value={"vid": "v_fresh", "video_meta": {}, "request_id": "r1"}):
                    res = up.upload_video(vf)

            self.assertEqual(res.vid, "v_fresh")
            self.assertEqual(m_s3.call_count, 2)
            # First upload_video consumed prefetched ticket (0 calls), then refreshed once -> total step2 calls = 2
            self.assertEqual(m_s2.call_count, 2)
            self.assertIsNone(up.consume_prefetched_apply())

    def test_publish_client_reuses_injected_proxy_session(self):
        sentinel_session = MagicMock()
        with patch("tiktok_publish_client.TLSSessionWrapper") as mock_tls_cls:
            client = TikTokPublishClient(
                session_cookies=self.cookies,
                proxy_cfg=self.proxy_cfg,
                proxy_session=sentinel_session,
            )
        mock_tls_cls.assert_not_called()
        self.assertIs(client.proxy_session, sentinel_session)

    def test_cookie_cache_hits_and_invalidates_on_sqlite_update(self):
        import sqlite3
        from tiktok_cookie_extractor import _SQLITE_COOKIE_CACHE, extract_cookies_from_profile_sqlite

        _SQLITE_COOKIE_CACHE.clear()
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            db_dir = pdir / "Default" / "Network"
            db_dir.mkdir(parents=True)
            db_path = db_dir / "Cookies"

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE cookies (creation_utc INTEGER, host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, path TEXT)")
            conn.execute("INSERT INTO cookies VALUES (1, '.tiktok.com', 'sessionid', 'sid_v1', X'', '/')")
            conn.commit()
            conn.close()

            with patch("tiktok_cookie_extractor.shutil.copy2", wraps=__import__("shutil").copy2) as spy_copy:
                c1 = extract_cookies_from_profile_sqlite(pdir)
                c2 = extract_cookies_from_profile_sqlite(pdir)
                self.assertEqual(c1.get("sessionid"), "sid_v1")
                self.assertEqual(c2.get("sessionid"), "sid_v1")
                # 2nd read hit mtime cache -> shutil.copy2 only called once!
                self.assertEqual(spy_copy.call_count, 1)

                # Mutate DB content + ensure mtime advances -> cache must invalidate automatically!
                conn = sqlite3.connect(str(db_path))
                conn.execute("UPDATE cookies SET value = 'sid_v2_longer' WHERE name = 'sessionid'")
                conn.commit()
                conn.close()
                st = db_path.stat()
                os.utime(db_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

                c3 = extract_cookies_from_profile_sqlite(pdir)
                self.assertEqual(c3.get("sessionid"), "sid_v2_longer")
                self.assertEqual(spy_copy.call_count, 2)

    def test_consume_prefetched_apply_coalesces_inflight_worker(self):
        up = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, use_session_pool=False)
        auth_mock = {"access_key_id": "ak", "secret_access_key": "sk", "session_token": "tok", "store_region": "us-east-1"}
        inflight_apply = {"upload_host": "tos.tiktokcdn.com", "store_uri": "coalesced_uri", "store_auth": "ca", "vid": "v_coal"}

        def slow_step2(self_inst, auth_d):
            time.sleep(0.08)
            return inflight_apply

        with patch.object(TikTokVodUploader, "step1_upload_auth", return_value=auth_mock), \
             patch.object(TikTokVodUploader, "step2_apply_upload", slow_step2):
            bg = threading.Thread(target=prefetch_vod_apply, args=(self.cookies,), kwargs={"proxy_cfg": self.proxy_cfg}, daemon=True)
            bg.start()
            time.sleep(0.02)  # Ensure bg has registered _PREFETCH_INFLIGHT before finishing
            got = up.consume_prefetched_apply(wait_timeout=2.0)
            bg.join(timeout=2.0)

        self.assertEqual(got, inflight_apply)
        self.assertIsNone(up.consume_prefetched_apply(wait_timeout=0.05))

    def test_step4_reuses_proxy_h1_session_after_1stream_step3(self):
        up = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, bypass_hosts_for_chunks=False, use_session_pool=False)
        apply_data = {
            "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
            "store_uri": "tos/mock_uri",
            "store_auth": "mock_auth",
            "vid": "vid_initial",
        }
        auth_data = {"session_token": "st", "secret_access_key": "sk"}
        import zlib
        step4_resp = MagicMock(status_code=200)
        step4_resp.json.return_value = {
            "code": 2000,
            "data": {"post_upload_resp": {"results": [{"vid": "vid_reused", "video_meta": {"Width": 360, "Height": 640, "Duration": 61.0}}]}},
        }
        calls = []

        def fake_proxy_h1_post(url, **kwargs):
            calls.append(kwargs.get("json") is not None)
            if kwargs.get("json") is not None:
                return step4_resp
            r = MagicMock(status_code=200)
            r.json.return_value = {"code": 2000, "data": {"crc32": f"{zlib.crc32(kwargs.get('data') or b'') & 0xFFFFFFFF:08x}"}}
            return r

        def _forbid_direct():
            raise AssertionError("Should reuse proxy HTTP/1.1 pool, not direct pool")

        fake_px_pool = SimpleNamespace(post=fake_proxy_h1_post)
        with tempfile.TemporaryDirectory() as tmp:
            f1 = Path(tmp) / "v1.mp4"
            f1.write_bytes(b"a" * (1 * 1024 * 1024))
            with patch("tiktok_vod_uploader._get_proxy_http1_pool", return_value=fake_px_pool), \
                 patch("tiktok_vod_uploader._get_direct_http_pool", new=_forbid_direct):
                crcs = up.step3_upload_chunks(apply_data, f1, auth_data)
                res = up.step4_commit(apply_data, crcs, auth_data, total_size=1 * 1024 * 1024)
        self.assertEqual(calls, [False, True])
        self.assertEqual(res["vid"], "vid_reused")

    def test_upload_video_coalesces_inflight_prefetch_before_step1(self):
        from tiktok_vod_uploader import _STS_AUTH_CACHE, _PREFETCH_APPLY_CACHE, _PREFETCH_INFLIGHT

        _STS_AUTH_CACHE.clear()
        _PREFETCH_APPLY_CACHE.clear()
        _PREFETCH_INFLIGHT.clear()

        step1_calls = 0
        auth_mock = {
            "access_key_id": "ak",
            "secret_access_key": "sk",
            "session_token": "tok",
            "store_region": "us-east-1",
            "user_id": "123",
        }
        apply_mock = {
            "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
            "store_uri": "tos/coal_u",
            "store_auth": "ca",
            "vid": "v_coal_upload",
        }

        def slow_step1(self_inst):
            nonlocal step1_calls
            step1_calls += 1
            time.sleep(0.06)
            return auth_mock

        def fake_step2(self_inst, auth_d):
            time.sleep(0.04)
            return apply_mock

        up = TikTokVodUploader(self.cookies, proxy_cfg=self.proxy_cfg, use_session_pool=False)
        with tempfile.TemporaryDirectory() as tmp:
            vfile = Path(tmp) / "short.mp4"
            vfile.write_bytes(b"0" * 1024)
            with patch.object(TikTokVodUploader, "step1_upload_auth", slow_step1), \
                 patch.object(TikTokVodUploader, "step2_apply_upload", fake_step2), \
                 patch.object(TikTokVodUploader, "step3_upload_chunks", return_value=["deadbeef"]) as mock_s3, \
                 patch.object(TikTokVodUploader, "step4_commit", return_value={"vid": "v_coal_upload", "video_meta": {}, "request_id": "req_1"}) as mock_s4:
                bg = threading.Thread(target=prefetch_vod_apply, args=(self.cookies,), kwargs={"proxy_cfg": self.proxy_cfg}, daemon=True)
                bg.start()
                time.sleep(0.02)
                res = up.upload_video(vfile)
                bg.join(timeout=2.0)

        self.assertEqual(step1_calls, 1)
        mock_s3.assert_called_once()
        mock_s4.assert_called_once()
        self.assertEqual(res.vid, "v_coal_upload")


class TestStage2And3OverlapWiring(unittest.TestCase):
    def test_on_video_detected_triggers_api_prewarm_for_auto_without_browser(self):
        import main

        intent = MagicMock()
        intent.profile_name = "RT 1_TEST"
        main.profiles["RT 1_TEST"] = {"running": True, "config": {"upload_mode": "auto"}}
        try:
            with patch.object(main, "get_lifecycle", return_value=MagicMock(is_cancelled=False)), \
                 patch.object(main, "_submit_api_prewarm") as mock_api_pw, \
                 patch.object(main, "_preparation_coordinator") as mock_browser_coord:
                main._on_video_detected(intent)
            mock_api_pw.assert_called_once_with("RT 1_TEST")
            mock_browser_coord.submit.assert_not_called()
        finally:
            main.profiles.pop("RT 1_TEST", None)


if __name__ == "__main__":
    unittest.main()
