"""Regression tests for:
1. Complete removal of outro concatenation (100% Slow-Motion for 30s-60s Shorts, incl. 58s-60s).
2. fast_youtube_dl fallback to yt-dlp when Innertube playability != OK.
3. Parallel Step 5 pre-signing in run_direct_upload (hit when vid/duration match, fallback when vid differs).
4. VOD chunk worker cap (SHORT_MULTI_CHUNK_WORKERS == 3) and scoped SO_SNDBUF adapter.
"""

from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import tiktok_direct_uploader
import tiktok_vod_uploader
from tiktok_publish_client import PublishResult
from tiktok_vod_uploader import VodUploadResult, _DirectFastHTTPAdapter
from urllib3.connection import HTTPSConnection
from youtube_monitor import core as yt_core
from youtube_monitor import fast_youtube_dl


def test_slowdown_never_calls_outro_for_58_to_60s_shorts(tmp_path, monkeypatch):
    """58.0s, 59.5s, 60.0s Shorts (missing <= 4s) MUST use slow-motion, never outro concatenation."""
    for dur in (58.0, 59.5, 60.0):
        src = tmp_path / f"short_{dur}.mp4"
        src.write_bytes(b"fake_mp4")

        captured_cmds = []

        def fake_run_ffmpeg(args):
            captured_cmds.append(list(args))
            out_p = Path(args[-1])
            out_p.write_bytes(b"slowed_mp4")
            return SimpleNamespace(returncode=0), ""

        monkeypatch.setattr(yt_core, "TEMP_DIR", tmp_path)
        monkeypatch.setattr(yt_core, "_probe_dur_and_audio", lambda _p, d=dur: (d, True))
        monkeypatch.setattr(yt_core.ffmpeg_helper, "run_ffmpeg", fake_run_ffmpeg)
        monkeypatch.setattr(yt_core, "_fast_probe_output_duration", lambda _p: 61.15)
        monkeypatch.setattr(yt_core.fast_youtube_dl, "build_fast_audio_encoder_args", lambda *_a, **_kw: ["-ac", "1", "-c:a", "aac_mf", "-b:a", "96k"])

        out_path, created = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)
        assert out_path != str(src)
        assert len(created) == 1
        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        assert "-itsscale" in cmd
        assert "aac_mf" in cmd
        assert "concat:" not in " ".join(cmd)
        # Ensure audio tempo is inverted (< 1.0) when slowing down (> 1.0)
        af_idx = cmd.index("-af")
        atempo_str = cmd[af_idx + 1]
        tempo_val = float(atempo_str.split("=")[1])
        assert 0.5 <= tempo_val < 1.0
        its_idx = cmd.index("-itsscale")
        its_val = float(cmd[its_idx + 1])
        assert its_val > 1.0


def test_fast_download_returns_none_and_core_falls_back_to_ytdlp(tmp_path, monkeypatch):
    """When Innertube returns non-OK playability, fast_download_and_prepare returns None."""
    monkeypatch.setattr(fast_youtube_dl.ffmpeg_helper, "find_ffmpeg", lambda: Path("ffmpeg.exe"))
    monkeypatch.setattr(
        fast_youtube_dl,
        "_innertube_ios_player",
        lambda *_a, **_kw: {"playabilityStatus": {"status": "LOGIN_REQUIRED"}},
    )
    res = fast_youtube_dl.fast_download_and_prepare("abc12345678", tmp_path)
    assert res is None

    # Verify _download_one_result falls back cleanly to yt-dlp when fast_download_and_prepare returns None
    fake_out = tmp_path / "fallback.mp4"
    fake_out.write_bytes(b"ok")
    ytdlp_called = []

    class FakeYdl:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def extract_info(self, *_a, **_kw):
            ytdlp_called.append(True)
            return {"title": "FB", "duration": 70, "requested_downloads": [{"filepath": str(fake_out)}]}

        def process_ie_result(self, info, download=True):
            return info

        def prepare_filename(self, _info):
            return str(fake_out)

    monkeypatch.setattr(yt_core, "_get_yt_dlp_class", lambda: FakeYdl)
    monkeypatch.setattr(yt_core, "get_config", lambda: {"concurrent_fragments": 4, "video_quality": "720p", "youtube_cookie_policy": "never"})
    monkeypatch.setattr(yt_core, "get_video_quality", lambda: "720p")
    monkeypatch.setattr(yt_core, "_build_attempt_plan", lambda *_a, **_kw: [SimpleNamespace(name="direct", route="direct", proxy="", use_cookies=False, format_selector="b", player_client="", cookies_path="", account_id="", triggers=())])
    monkeypatch.setattr(yt_core, "append_csv_log", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "remember_download", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "_safe_emit_video_ready", lambda *_a, **_kw: (False, "test"))
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(get_meta=lambda _c: {"folder": str(tmp_path), "process_short": False}, mark_seen_only=lambda *_a: None))
    monkeypatch.setattr(yt_core, "_get_video_state_store", lambda: SimpleNamespace(transition=lambda *_a, **_kw: None))
    monkeypatch.setattr(yt_core, "_probe_media", lambda _p: {"container": "mp4", "vcodec": "h264", "acodec": "aac", "duration": 70.0})
    monkeypatch.setattr(yt_core, "_choose_final_path_unlocked", lambda d, _t, v, e: str(Path(d) / f"{v}{e}"))

    # Bypass _run_ytdlp_download mock check by calling fake YoutubeDL directly
    monkeypatch.setattr(yt_core, "_execute_ytdlp_extract_and_dl", lambda _ydl, _vid, _url: (ytdlp_called.append(True) or {"title": "FB", "duration": 70}, str(fake_out), ""))
    outcome = yt_core._download_one_result("UC1", "abc12345678", target_folder=str(tmp_path), process_short=False)
    assert outcome.ok is True
    assert len(ytdlp_called) >= 1


def test_direct_upload_presign_hit_and_vid_mismatch_fallback(tmp_path, monkeypatch):
    """Parallel pre-sign executes directly when vid & duration match, and re-signs when vid differs."""
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"0" * 1024)

    monkeypatch.setattr(tiktok_direct_uploader, "get_profile_tiktok_cookies", lambda *_a, **_kw: {"sessionid": "sid"})
    monkeypatch.setattr(tiktok_direct_uploader, "read_profile_fingerprint", lambda *_a: None)
    monkeypatch.setattr(tiktok_direct_uploader, "get_fast_mp4_metadata", lambda *_a: {"width": 720, "height": 1280, "duration": 61.15})

    def _run_case(prefetched_vid: str, committed_vid: str):
        exec_calls = []
        pub_calls = []

        class FakeVod:
            def __init__(self, **_kw):
                self.proxy_session = MagicMock()

            def peek_prefetched_vid(self):
                return prefetched_vid

            def upload_video(self, _path):
                return VodUploadResult(
                    vid=committed_vid,
                    upload_host="tos16-up-useast5.tiktokcdn-us.com",
                    store_uri="uri",
                    video_meta={"Width": 720, "Height": 1280, "Duration": 61.18},
                    request_id="req",
                    store_region="us-east-1",
                )

        class FakePub:
            def __init__(self, **_kw):
                pass

            def build_signed_post_request(self, vid, video_meta, **_kw):
                return {"vid": vid, "duration_ms": int(float(video_meta["Duration"]) * 1000), "final_url": "u", "body_bytes": b"{}", "headers": {}}

            def execute_signed_post_request(self, req):
                exec_calls.append(req["vid"])
                return PublishResult(item_id="111", video_url="https://www.tiktok.com/video/111", raw_response={}, status_code=0, status_msg="")

            def publish_video(self, vid, **_kw):
                pub_calls.append(vid)
                return PublishResult(item_id="222", video_url="https://www.tiktok.com/video/222", raw_response={}, status_code=0, status_msg="")

        monkeypatch.setattr(tiktok_direct_uploader, "TikTokVodUploader", FakeVod)
        monkeypatch.setattr(tiktok_direct_uploader, "TikTokPublishClient", FakePub)
        res = tiktok_direct_uploader.run_direct_upload("RT 1", {}, video, caption="Test")
        return res, exec_calls, pub_calls

    # Case 1: Matching vid + duration -> uses pre-signed request directly (0 re-sign!)
    res1, exec1, pub1 = _run_case("v_match", "v_match")
    assert res1.outcome == "posted"
    assert res1.details["item_id"] == "111"
    assert exec1 == ["v_match"]
    assert pub1 == []

    # Case 2: Mismatched vid -> discards pre-signed request and falls back to publish_video()
    res2, exec2, pub2 = _run_case("v_old", "v_new")
    assert res2.outcome == "posted"
    assert res2.details["item_id"] == "222"
    assert exec2 == []
    assert pub2 == ["v_new"]


def test_vod_workers_and_scoped_sndbuf_adapter():
    assert tiktok_vod_uploader.SHORT_MULTI_CHUNK_WORKERS == 3
    orig_opts = list(HTTPSConnection.default_socket_options)
    adapter = _DirectFastHTTPAdapter(pool_connections=4, pool_maxsize=4)
    assert adapter is not None
    # Global HTTPSConnection.default_socket_options must NOT be mutated
    assert list(HTTPSConnection.default_socket_options) == orig_opts
    assert all(opt != (socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024) for opt in HTTPSConnection.default_socket_options)


def test_fast_mp4_ram_cache_and_stat_invalidation(tmp_path):
    """RAM handoff cache serves exact bytes only while file (size, mtime_ns) matches."""
    import os
    import time as _time
    from fast_mp4_meta import cache_recent_video_buffer, get_cached_video_buffer, get_fast_mp4_metadata_from_bytes

    p = tmp_path / "sample.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42" + b"X" * 128
    p.write_bytes(payload)
    cache_recent_video_buffer(p, payload)

    assert get_cached_video_buffer(p) == payload
    # In-memory parser returns valid defaults without crashing on minimal box
    meta = get_fast_mp4_metadata_from_bytes(payload)
    assert "width" in meta and "height" in meta and "duration" in meta

    # Mutate file content/size -> cache MUST invalidate automatically
    p.write_bytes(payload + b"changed")
    assert get_cached_video_buffer(p) is None

    # Restore and verify consume=True evicts entry
    p2 = tmp_path / "sample2.mp4"
    p2.write_bytes(payload)
    cache_recent_video_buffer(p2, payload)
    assert get_cached_video_buffer(p2, consume=True) == payload
    assert get_cached_video_buffer(p2) is None


def test_smart_30fps_stream_selection():
    """Prefers 136 (720p30); falls back to 135 (480p30) instead of >10MB 60fps 298."""
    # Case 1: 136 exists alongside 298 and 135 -> pick 136
    fmts_full = [
        {"itag": 298, "url": "http://v/298", "contentLength": str(13 * 1024 * 1024)},
        {"itag": 136, "url": "http://v/136", "contentLength": str(6 * 1024 * 1024)},
        {"itag": 135, "url": "http://v/135", "contentLength": str(3 * 1024 * 1024)},
        {"itag": 140, "url": "http://a/140", "contentLength": str(900 * 1024)},
        {"itag": 139, "url": "http://a/139", "contentLength": str(350 * 1024)},
    ]
    v, a = fast_youtube_dl._select_best_ios_streams(fmts_full, quality="720p")
    assert v["itag"] == 136 and a["itag"] == 140

    # Case 2: 60fps-only Short (no 136), 298 > 10MB, 135 exists -> pick 135 (anti-bloat)
    fmts_60 = [f for f in fmts_full if f["itag"] != 136]
    v2, a2 = fast_youtube_dl._select_best_ios_streams(fmts_60, quality="720p")
    assert v2["itag"] == 135 and a2["itag"] == 140

    # Case 3: 60fps-only Short where 298 <= 10MB -> keep 720p60 298
    fmts_60_small = [
        {"itag": 298, "url": "http://v/298", "contentLength": str(8 * 1024 * 1024)},
        {"itag": 135, "url": "http://v/135", "contentLength": str(3 * 1024 * 1024)},
        {"itag": 140, "url": "http://a/140", "contentLength": str(900 * 1024)},
    ]
    v3, _ = fast_youtube_dl._select_best_ios_streams(fmts_60_small, quality="720p")
    assert v3["itag"] == 298

    # Case 4: explicit 480p and 360p tiers
    v4, _ = fast_youtube_dl._select_best_ios_streams(fmts_full, quality="480p")
    assert v4["itag"] == 135
    v5, a5 = fast_youtube_dl._select_best_ios_streams(fmts_full, quality="360p")
    assert v5["itag"] == 134 or v5["itag"] == 135
    assert a5["itag"] == 139


def test_dual_host_priming_and_server_upload_id(monkeypatch):
    """prefetch_vod_apply primes alternating hosts until the cached apply host is primed."""
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE.clear()
    tiktok_vod_uploader._PRIMED_HOST_TS.clear()

    hosts_seq = iter([
        "tos16-up-useast5.tiktokcdn-us.com",
        "tos19-up-useast5.tiktokcdn-us.com",
        "tos16-up-useast5.tiktokcdn-us.com",
    ])
    primed_hosts = []

    def fake_apply(self, _auth):
        h = next(hosts_seq)
        return {
            "upload_host": h,
            "store_uri": f"uri_{h[:5]}",
            "store_auth": "auth",
            "vid": f"vid_{h[:5]}",
            "upload_id": "srv_uid_123",
        }

    def fake_prime(uploader, _auth, apply_data, chunk_bytes=0):
        h = apply_data["upload_host"]
        primed_hosts.append(h)
        k = f"{'d' if uploader._should_bypass_host(h) else 'p'}:{h}"
        tiktok_vod_uploader._PRIMED_HOST_TS[k] = __import__("time").monotonic()
        return True

    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "get_or_refresh_upload_auth", lambda self, force_refresh=False: ({"user_id": "u1"}, False))
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step2_apply_upload", fake_apply)
    monkeypatch.setattr(tiktok_vod_uploader, "_prime_cdn_socket_cwnd", fake_prime)

    res = tiktok_vod_uploader.prefetch_vod_apply(
        session_cookies={"sessionid": "dual_host_test"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        prime_bandwidth=True,
        bypass_hosts_for_chunks=False,
    )
    assert res is not None
    # Primed tos16, then got tos19 (unprimed), primed tos19, then got tos16 (already primed!) -> stopped!
    assert primed_hosts == [
        "tos16-up-useast5.tiktokcdn-us.com",
        "tos19-up-useast5.tiktokcdn-us.com",
    ]
    assert res["upload_host"] == "tos16-up-useast5.tiktokcdn-us.com"
    assert res["upload_id"] == "srv_uid_123"


def test_step3_proxy_h1_single_chunk_uses_proxy_pool(tmp_path, monkeypatch):
    """When bypass_hosts_for_chunks=False and file <= 8MB, Step 3 uses _get_proxy_http1_pool as 1 stream."""
    video = tmp_path / "proxy_h1.mp4"
    video.write_bytes(b"A" * (3 * 1024 * 1024))

    calls = []

    class FakeResp:
        status_code = 200
        text = '{"code":0,"data":{"crc32":"deadbeef"}}'

        def json(self):
            return {"code": 0, "data": {"crc32": "deadbeef"}}

    class FakeProxyPool:
        def post(self, url, data=None, headers=None, timeout=None):
            calls.append((url, len(data or b""), headers.get("x-part-number")))
            return FakeResp()

    fake_pool = FakeProxyPool()
    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: fake_pool)

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        bypass_hosts_for_chunks=False,
        use_session_pool=False,
    )
    apply_data = {
        "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
        "store_uri": "store_1",
        "store_auth": "auth_1",
        "upload_id": "srv_uid_999",
    }
    crcs = up.step3_upload_chunks(apply_data, video, auth_data={"user_id": "u1"})
    assert crcs == ["deadbeef"]
    assert len(calls) == 1
    assert "uploadid=srv_uid_999" in calls[0][0]
    assert calls[0][1] == 3 * 1024 * 1024
    assert up._last_direct_session is fake_pool


def test_bypass_proxy_completely_removed_from_ui_defaults_and_vod():
    """Bypass proxy UI checkbox is removed, defaults force False, and active proxy always disables bypass."""
    import account_io

    ui_src = Path("ui_dialogs.py").read_text(encoding="utf-8")
    assert "bypass_proxy_chunks_var" not in ui_src
    assert "Bypass Proxy khi upload video" not in ui_src

    assert account_io.ACCOUNT_DEFAULTS["upload_bypass_hosts"] is False
    cfg_legacy = {"upload_mode": "api", "upload_bypass_hosts": True}
    account_io.apply_speed_optimal_defaults(cfg_legacy, preserve_api_mode=True)
    assert cfg_legacy["upload_mode"] == "api"
    assert cfg_legacy["upload_bypass_hosts"] is False

    empty_cfg = {}
    account_io.apply_speed_optimal_defaults(empty_cfg, preserve_api_mode=True)
    assert empty_cfg["upload_mode"] == "auto"
    assert empty_cfg["upload_bypass_hosts"] is False

    up_px = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        bypass_hosts_for_chunks=True,
        use_session_pool=False,
    )
    assert up_px.bypass_hosts_for_chunks is False
    assert up_px._should_bypass_host("tos16-up-useast5.tiktokcdn-us.com") is False

    up_no_px = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg=None,
        use_session_pool=False,
    )
    assert up_no_px._should_bypass_host("tos16-up-useast5.tiktokcdn-us.com") is True


def test_direct_uploader_ignores_legacy_true_upload_bypass_hosts_in_config(tmp_path, monkeypatch):
    """Legacy upload_bypass_hosts=True in configs.json must still pass bypass_hosts_for_chunks=False."""
    video = tmp_path / "legacy_cfg.mp4"
    video.write_bytes(b"0" * 1024)
    seen_bypass = []

    monkeypatch.setattr(tiktok_direct_uploader, "get_profile_tiktok_cookies", lambda *_a, **_kw: {"sessionid": "sid"})
    monkeypatch.setattr(tiktok_direct_uploader, "read_profile_fingerprint", lambda *_a: None)
    monkeypatch.setattr(tiktok_direct_uploader, "get_fast_mp4_metadata", lambda *_a: {"width": 720, "height": 1280, "duration": 61.15})

    class SpyVod:
        def __init__(self, **kw):
            seen_bypass.append(kw.get("bypass_hosts_for_chunks"))
            self.proxy_session = MagicMock()

        def peek_prefetched_vid(self):
            return ""

        def upload_video(self, _path):
            return VodUploadResult(
                vid="v_legacy",
                upload_host="tos16-up-useast5.tiktokcdn-us.com",
                store_uri="uri",
                video_meta={"Width": 720, "Height": 1280, "Duration": 61.15},
                request_id="req",
                store_region="us-east-1",
            )

    class FakePub:
        def __init__(self, **_kw):
            pass

        def publish_video(self, vid, **_kw):
            return PublishResult(item_id="333", video_url="https://www.tiktok.com/video/333", raw_response={}, status_code=0, status_msg="")

    monkeypatch.setattr(tiktok_direct_uploader, "TikTokVodUploader", SpyVod)
    monkeypatch.setattr(tiktok_direct_uploader, "TikTokPublishClient", FakePub)

    res = tiktok_direct_uploader.run_direct_upload(
        "RT 1",
        {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http", "upload_bypass_hosts": True},
        video,
        caption="Legacy test",
    )
    assert res.outcome == "posted"
    assert seen_bypass == [False]


def test_strip_range_query_param_preserves_trailing_sig_and_lsig():
    """Removing range= from 302 Location URLs must preserve trailing sig, lsig, and other params."""
    raw = "https://rr4---sn-42u.googlevideo.com/videoplayback?id=1&range=0-262143&sig=ABC%3D&lsig=XYZ"
    cleaned = fast_youtube_dl._strip_range_query_param(raw)
    assert "range=" not in cleaned
    assert "id=1" in cleaned
    assert "sig=ABC%3D" in cleaned
    assert "lsig=XYZ" in cleaned


def test_1shot_merged_step34_multipart_format_and_fallback_to_2step(tmp_path, monkeypatch):
    """step34_merged_single_shot sends exact TikTok Studio FormData schema; upload_video falls back cleanly."""
    captured = {}

    class FakeResp:
        status_code = 200
        text = '{"code":2000}'

        def json(self):
            return {
                "code": 2000,
                "data": {
                    "post_upload_resp": {
                        "request_id": "req_1shot",
                        "results": [
                            {
                                "vid": "v_1shot_ok",
                                "video_meta": {"Width": 608, "Height": 1080, "Duration": 61.22, "Codec": "av1"},
                            }
                        ],
                    }
                },
            }

    class FakePool:
        def post(self, url, data=None, headers=None, timeout=None):
            captured["url"] = url
            captured["data"] = data
            captured["headers"] = dict(headers or {})
            return FakeResp()

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid_1shot"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        use_session_pool=False,
    )
    apply_data = {
        "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
        "store_uri": "tos-useast5-v-0068-tx/obj123",
        "store_auth": "auth_1shot",
        "session_key": "skey_1",
        "vid": "v_pre",
    }
    auth_data = {"user_id": "u1", "session_token": "tok_1", "secret_access_key": "sec_1", "store_region": "us-east-1"}

    res = up.step34_merged_single_shot(apply_data, b"VIDEO_BYTES", auth_data, session_override=FakePool())
    assert res["vid"] == "v_1shot_ok"
    assert res["video_meta"]["Codec"] == "av1"
    assert captured["url"] == "https://tos16-up-useast5.tiktokcdn-us.com/upload/v1/tos-useast5-v-0068-tx/obj123"
    assert captured["headers"]["X-Upload-With-PostUpload"] == "1"
    assert "Content-CRC32" in captured["headers"]
    assert captured["headers"]["X-Storage-U"] == "u1"
    assert b'name="file"; filename="blob"' in captured["data"]
    assert b'name="post_upload_req"' in captured["data"]
    assert b'name="post_upload_param"' not in captured["data"]
    assert b"VIDEO_BYTES" in captured["data"]

    # Fallback check: when 1-shot raises, upload_video transparently falls back to 2-step flow
    vfile = tmp_path / "fb.mp4"
    vfile.write_bytes(b"Z" * 2048)
    s3_calls = []
    s4_calls = []

    def fail_1shot(*_a, **_kw):
        raise tiktok_vod_uploader.VodUploadError("1-shot rejected")

    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: (auth_data, True))
    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [apply_data])
    monkeypatch.setattr(up, "step34_merged_single_shot", fail_1shot)
    monkeypatch.setattr(up, "_acquire_apply_data", lambda ad, _c: (ad, apply_data))
    monkeypatch.setattr(up, "step3_upload_chunks", lambda _ad, _vp, auth_data=None: (s3_calls.append(1) or ["deadbeef"]))
    monkeypatch.setattr(up, "step4_commit", lambda _ad, _crc, _au, total_size=0: (s4_calls.append(total_size) or {"vid": "v_2step_fb", "video_meta": {}, "request_id": "r2"}))

    fb_res = up.upload_video(vfile)
    assert fb_res.vid == "v_2step_fb"
    assert s3_calls == [1]
    assert s4_calls == [2048]


def test_dual_ticket_hedged_1shot_and_dual_vid_presign(tmp_path, monkeypatch):
    """Stalled primary ticket is rescued by backup ticket (vid_B) and reuses pre-signed vid_B Step 5 request."""
    import time as _time

    video = tmp_path / "dual_ticket.mp4"
    video.write_bytes(b"M" * 4096)

    tiktok_vod_uploader._PREFETCH_APPLY_CACHE.clear()
    tiktok_vod_uploader._PREFETCH_BACKUP_CACHE.clear()
    monkeypatch.setattr(tiktok_vod_uploader, "MERGED_HEDGED_TICKET_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(tiktok_direct_uploader, "get_profile_tiktok_cookies", lambda *_a, **_kw: {"sessionid": "sid_dual"})
    monkeypatch.setattr(tiktok_direct_uploader, "read_profile_fingerprint", lambda *_a: None)
    monkeypatch.setattr(tiktok_direct_uploader, "get_fast_mp4_metadata", lambda *_a: {"width": 608, "height": 1080, "duration": 61.20})

    ticket_a = {"upload_host": "tos16-up-useast5.tiktokcdn-us.com", "store_uri": "uA", "store_auth": "aA", "session_key": "kA", "vid": "vid_A"}
    ticket_b = {"upload_host": "tos19-up-useast5.tiktokcdn-us.com", "store_uri": "uB", "store_auth": "aB", "session_key": "kB", "vid": "vid_B"}
    auth_d = {"user_id": "u1", "session_token": "tok", "secret_access_key": "sec", "store_region": "us-east-1"}

    def fake_1shot(self, app_d, _vb, _auth, session_override=None):
        if app_d["vid"] == "vid_A":
            _time.sleep(0.30)
            return {"vid": "vid_A", "video_meta": {"Width": 608, "Height": 1080, "Duration": 61.20}, "request_id": "rA"}
        _time.sleep(0.01)
        return {"vid": "vid_B", "video_meta": {"Width": 608, "Height": 1080, "Duration": 61.20}, "request_id": "rB"}

    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "get_or_refresh_upload_auth", lambda self, force_refresh=False: (auth_d, True))
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "consume_prefetched_apply_pair", lambda self, wait_timeout=5.0: [ticket_a, ticket_b])
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "peek_prefetched_vids", lambda self: ["vid_A", "vid_B"])
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step34_merged_single_shot", fake_1shot)

    exec_vids = []
    pub_calls = []

    class FakePub:
        def __init__(self, **_kw):
            pass

        def build_signed_post_request(self, vid, video_meta, **_kw):
            return {"vid": vid, "duration_ms": int(float(video_meta["Duration"]) * 1000), "final_url": "u", "body_bytes": b"{}", "headers": {}}

        def execute_signed_post_request(self, req):
            exec_vids.append(req["vid"])
            return PublishResult(item_id="999", video_url="https://www.tiktok.com/video/999", raw_response={}, status_code=0, status_msg="")

        def publish_video(self, vid, **_kw):
            pub_calls.append(vid)
            return PublishResult(item_id="888", video_url="https://www.tiktok.com/video/888", raw_response={}, status_code=0, status_msg="")

    monkeypatch.setattr(tiktok_direct_uploader, "TikTokPublishClient", FakePub)

    t0 = _time.perf_counter()
    res = tiktok_direct_uploader.run_direct_upload(
        "RT 1",
        {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        video,
        caption="Dual hedge test",
    )
    elapsed = _time.perf_counter() - t0
    assert res.outcome == "posted"
    assert res.details["vid"] == "vid_B"
    assert exec_vids == ["vid_B"]
    assert pub_calls == []
    assert elapsed < 0.22



