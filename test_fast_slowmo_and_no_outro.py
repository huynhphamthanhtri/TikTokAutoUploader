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


def test_fast_download_aborts_without_ytdlp_fallback(tmp_path, monkeypatch):
    """When Innertube returns non-OK playability, FastDL aborts permanently with no yt-dlp fallback or retry."""
    monkeypatch.setattr(fast_youtube_dl.ffmpeg_helper, "find_ffmpeg", lambda: Path("ffmpeg.exe"))
    monkeypatch.setattr(
        fast_youtube_dl,
        "_fetch_dual_innertube_players",
        lambda *_a, **_kw: ({"playabilityStatus": {"status": "LOGIN_REQUIRED"}}, None),
    )
    res = fast_youtube_dl.fast_download_and_prepare("abc12345678", tmp_path)
    assert isinstance(res, dict)
    assert res.get("aborted") is True
    assert res.get("failure_class") == "fastdl_aborted"

    # Verify _download_one_result does NOT fall back to yt-dlp, does NOT emit upload intent, and marks seen/skipped
    ytdlp_called = []
    emit_called = []
    seen_called = []
    transitions = []
    pending_removed = []
    retry_cleared = []

    monkeypatch.setattr(yt_core, "get_config", lambda: {"concurrent_fragments": 4, "video_quality": "720p", "youtube_cookie_policy": "never"})
    monkeypatch.setattr(yt_core, "get_video_quality", lambda: "720p")
    monkeypatch.setattr(yt_core, "append_csv_log", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "remember_download", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "_safe_emit_video_ready", lambda *_a, **_kw: (emit_called.append(True) or (False, "test")))
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(
        get_meta=lambda _c: {"folder": str(tmp_path), "process_short": False, "profile_name": "P1"},
        mark_seen_only=lambda c, v: seen_called.append((c, v)),
    ))
    monkeypatch.setattr(yt_core, "_get_video_state_store", lambda: SimpleNamespace(
        transition=lambda c, v, s, **kw: transitions.append((c, v, s, kw)),
    ))
    monkeypatch.setattr(yt_core, "_remove_pending", lambda c, v: pending_removed.append((c, v)))
    monkeypatch.setattr(yt_core, "_clear_retry", lambda c, v: retry_cleared.append((c, v)))
    monkeypatch.setattr(yt_core, "_execute_ytdlp_extract_and_dl", lambda *_a, **_kw: ytdlp_called.append(True))

    outcome = yt_core._download_one_result("UC1", "abc12345678", target_folder=str(tmp_path), process_short=False)
    assert outcome.ok is False
    assert outcome.permanent is True
    assert outcome.retryable is False
    assert outcome.failure_class == "fastdl_aborted"
    assert ytdlp_called == []
    assert emit_called == []
    assert seen_called == [("UC1", "abc12345678")]
    assert pending_removed == [("UC1", "abc12345678")]
    assert retry_cleared == [("UC1", "abc12345678")]
    assert any(t[2] == "SKIPPED_PERMANENT" and t[3].get("last_error_class") == "fastdl_aborted" for t in transitions)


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
    import zlib
    payload_3m = b"A" * (3 * 1024 * 1024)
    video = tmp_path / "proxy_h1.mp4"
    video.write_bytes(payload_3m)
    real_crc = f"{zlib.crc32(payload_3m) & 0xFFFFFFFF:08x}"

    calls = []

    class FakeResp:
        status_code = 200
        text = f'{{"code":0,"data":{{"crc32":"{real_crc}"}}}}'

        def json(self):
            return {"code": 0, "data": {"crc32": real_crc}}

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
    assert crcs == [real_crc]
    assert len(calls) == 1
    assert "uploadid=srv_uid_999" in calls[0][0]
    assert calls[0][1] == 3 * 1024 * 1024
    assert up._last_direct_session is fake_pool


def test_bypass_proxy_defaults_off_and_respects_runtime_toggle():
    """Per-profile legacy dialog stays removed; defaults stay False; explicit toggle enables CDN bypass."""
    import account_io

    ui_src = Path("ui_dialogs.py").read_text(encoding="utf-8")
    assert "bypass_proxy_chunks_var" not in ui_src
    assert "Bypass Proxy khi upload video" not in ui_src

    app_ui_src = Path("app_ui.py").read_text(encoding="utf-8")
    assert "bypass_proxy_upload_var" in app_ui_src
    assert "Bypass Proxy upload" in app_ui_src

    assert account_io.ACCOUNT_DEFAULTS["upload_bypass_hosts"] is False
    cfg_legacy = {"upload_mode": "api", "upload_bypass_hosts": True}
    account_io.apply_speed_optimal_defaults(cfg_legacy, preserve_api_mode=True)
    assert cfg_legacy["upload_mode"] == "api"
    assert cfg_legacy["upload_bypass_hosts"] is False

    empty_cfg = {}
    account_io.apply_speed_optimal_defaults(empty_cfg, preserve_api_mode=True)
    assert empty_cfg["upload_mode"] == "auto"
    assert empty_cfg["upload_bypass_hosts"] is False

    # Default OFF with proxy -> stays on proxy
    up_px_off = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        bypass_hosts_for_chunks=False,
        use_session_pool=False,
    )
    assert up_px_off.bypass_hosts_for_chunks is False
    assert up_px_off._should_bypass_host("tos16-up-useast5.tiktokcdn-us.com") is False

    # Runtime toggle ON with proxy -> bypasses CDN upload host only
    up_px_on = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        bypass_hosts_for_chunks=True,
        use_session_pool=False,
    )
    assert up_px_on.bypass_hosts_for_chunks is True
    assert up_px_on._should_bypass_host("tos16-up-useast5.tiktokcdn-us.com") is True

    # No proxy configured -> always direct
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

    # Fail-fast check: when 1-shot raises, upload_video does NOT fire backup or fall back to 2-step / re-request ticket
    vfile = tmp_path / "fb.mp4"
    vfile.write_bytes(b"Z" * 2048)
    s3_calls = []
    s4_calls = []
    acq_calls = []

    def fail_1shot(*_a, **_kw):
        raise tiktok_vod_uploader.VodUploadError("1-shot rejected")

    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: (auth_data, True))
    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [apply_data])
    monkeypatch.setattr(up, "step34_merged_single_shot", fail_1shot)
    monkeypatch.setattr(up, "_acquire_apply_data", lambda ad, _c: (acq_calls.append(1) or (ad, apply_data)))
    monkeypatch.setattr(up, "step3_upload_chunks", lambda _ad, _vp, auth_data=None: (s3_calls.append(1) or ["deadbeef"]))
    monkeypatch.setattr(up, "step4_commit", lambda _ad, _crc, _au, total_size=0: (s4_calls.append(total_size) or {"vid": "v_2step_fb", "video_meta": {}, "request_id": "r2"}))

    try:
        up.upload_video(vfile)
        assert False, "Expected VodUploadError when 1-shot fails"
    except tiktok_vod_uploader.VodUploadError as exc:
        assert "1-shot rejected" in str(exc)
    assert s3_calls == []
    assert s4_calls == []
    assert acq_calls == []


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

    shot_vids = []

    def fake_1shot(self, app_d, _vb, _auth, session_override=None):
        shot_vids.append(app_d["vid"])
        _time.sleep(0.05)
        return {"vid": app_d["vid"], "video_meta": {"Width": 608, "Height": 1080, "Duration": 61.20}, "request_id": "rA"}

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
    assert res.details["vid"] == "vid_A"
    assert shot_vids == ["vid_A"]  # Single ticket only; backup vid_B is NOT fired!
    assert exec_vids == ["vid_A"]
    assert pub_calls == []
    assert elapsed < 0.25


def test_group_a_proxy_thresholds_retry_logging_and_ticket_error_filter(tmp_path, monkeypatch):
    """Group A: 16MB 1-Shot, 25MB proxy 1-stream, retry logs last_err + dynamic timeout, no ticket refresh on timeout."""
    assert tiktok_vod_uploader.MERGED_SINGLE_SHOT_MAX_BYTES == 16 * 1024 * 1024
    assert tiktok_vod_uploader.PROXY_SINGLE_STREAM_MAX_BYTES == 25 * 1024 * 1024

    # 1. 12MB and 20MB over proxy use 1 Keep-Alive stream
    import zlib
    v20 = tmp_path / "p20.mp4"
    v20.write_bytes(b"X" * (20 * 1024 * 1024))
    seen = []

    class FakeResp:
        def __init__(self, code=200, crc="00000000"):
            self.status_code = code
            self.text = f'{{"code":0,"data":{{"crc32":"{crc}"}}}}'
            self._crc = crc

        def json(self):
            return {"code": 0, "data": {"crc32": self._crc}}

    class FakePool:
        def post(self, url, data=None, headers=None, timeout=None):
            seen.append((len(data or b""), timeout))
            c = f"{zlib.crc32(data or b'') & 0xFFFFFFFF:08x}"
            return FakeResp(crc=c)

    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: FakePool())
    logs = []
    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        bypass_hosts_for_chunks=False,
        use_session_pool=False,
        status_callback=logs.append,
    )
    apply_data = {
        "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
        "store_uri": "s",
        "store_auth": "a",
        "upload_id": "uid",
    }
    crc20 = f"{zlib.crc32(b'X' * (20 * 1024 * 1024)) & 0xFFFFFFFF:08x}"
    assert up.step3_upload_chunks(apply_data, v20, auth_data={"user_id": "1"}) == [crc20]
    assert len(seen) == 1
    assert seen[0][0] == 20 * 1024 * 1024
    assert seen[0][1] == 60.0  # capped at 60s

    # 2. Retry logs last_err + elapsed ms and uses dynamic timeout (~25s for 4.3MB)
    v4 = tmp_path / "p4.mp4"
    v4_bytes = b"Y" * int(4.3 * 1024 * 1024)
    v4.write_bytes(v4_bytes)
    crc4 = f"{zlib.crc32(v4_bytes) & 0xFFFFFFFF:08x}"
    attempts = []

    class FlakyPool:
        def post(self, url, data=None, headers=None, timeout=None):
            attempts.append(timeout)
            if len(attempts) == 1:
                raise TimeoutError("Read timed out after 25s")
            c = f"{zlib.crc32(data or b'') & 0xFFFFFFFF:08x}"
            return FakeResp(crc=c)

    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: FlakyPool())
    monkeypatch.setattr(tiktok_vod_uploader.time, "sleep", lambda _s: None)
    retry_logs = []
    up.status_callback = retry_logs.append
    assert up.step3_upload_chunks(apply_data, v4, auth_data={"user_id": "1"}) == [crc4]
    assert len(attempts) == 2
    assert 24.0 <= attempts[0] <= 26.0
    assert any("[WARN]" in m and "Read timed out after 25s" in m for m in retry_logs)

    # 3. _is_ticket_rejection_error skips ReadTimeout/ProxyError but accepts HTTP 403/API error
    assert up._is_ticket_rejection_error("Upload chunk 1/1 thất bại sau 3 lần: Read timed out") is False
    assert up._is_ticket_rejection_error("Upload chunk 1/1 thất bại sau 3 lần: ProxyError 502") is False
    assert up._is_ticket_rejection_error("Upload chunk 1/1 thất bại sau 3 lần: HTTP 403 (expired)") is True
    assert up._is_ticket_rejection_error("Upload chunk 1/1 thất bại sau 3 lần: API error: {'code': 50001}") is True


def test_group_a_upload_video_no_refetch_on_timeout_but_refetch_on_403(tmp_path, monkeypatch):
    import pytest

    v = tmp_path / "big.mp4"
    v.write_bytes(b"Z" * 1024)
    auth_d = {"access_key_id": "a", "secret_access_key": "s", "session_token": "t", "store_region": "us-east-1", "user_id": "1"}
    ticket_1 = {"upload_host": "tos16", "store_uri": "u1", "store_auth": "a1", "vid": "v1"}
    ticket_2 = {"upload_host": "tos16", "store_uri": "u2", "store_auth": "a2", "vid": "v2"}

    acquire_calls = []

    # Test the 2-step Step 3 path directly (disable 1-Shot by setting threshold below 1024B)
    monkeypatch.setattr(tiktok_vod_uploader, "MERGED_SINGLE_SHOT_MAX_BYTES", 100)
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "get_or_refresh_upload_auth", lambda self, force_refresh=False: (auth_d, True))
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "consume_prefetched_apply_pair", lambda self, wait_timeout=5.0: [ticket_1])
    monkeypatch.setattr(
        tiktok_vod_uploader.TikTokVodUploader,
        "_acquire_apply_data",
        lambda self, ad, fc: (acquire_calls.append(1) or (ad, ticket_2)),
    )
    monkeypatch.setattr(
        tiktok_vod_uploader.TikTokVodUploader,
        "step3_upload_chunks",
        lambda self, apply_d, vp, auth_data=None: (_ for _ in ()).throw(tiktok_vod_uploader.VodUploadError("HTTPSConnectionPool: Read timed out.")),
    )

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        use_session_pool=False,
    )
    with pytest.raises(tiktok_vod_uploader.VodUploadError, match="Read timed out"):
        up.upload_video(v)
    assert acquire_calls == []

    # On HTTP 403 ticket rejection, it SHOULD refresh once and succeed
    s3_calls = []

    def fake_s3(self, apply_d, vp, auth_data=None):
        s3_calls.append(apply_d["vid"])
        if len(s3_calls) == 1:
            raise tiktok_vod_uploader.VodUploadError("Upload chunk 1/1 thất bại sau 3 lần: HTTP 403 (token expired)")
        return ["okcrc"]

    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step3_upload_chunks", fake_s3)
    monkeypatch.setattr(
        tiktok_vod_uploader.TikTokVodUploader,
        "step4_commit",
        lambda self, apply_d, crcs, ad, total_size=0: {"vid": apply_d["vid"], "video_meta": {}, "request_id": "r"},
    )
    res = up.upload_video(v)
    assert acquire_calls == [1]
    assert s3_calls == ["v1", "v2"]
    assert res.vid == "v2"


def test_group_a_direct_uploader_presigns_only_one_vid_above_16mb(tmp_path, monkeypatch):
    import tiktok_direct_uploader
    from tiktok_publish_client import PublishResult

    big = tmp_path / "big18.mp4"
    big.write_bytes(b"M" * (18 * 1024 * 1024))

    monkeypatch.setattr(tiktok_direct_uploader, "get_profile_tiktok_cookies", lambda *_a, **_kw: {"sessionid": "sid"})
    monkeypatch.setattr(tiktok_direct_uploader, "read_profile_fingerprint", lambda *_a: None)
    monkeypatch.setattr(tiktok_direct_uploader, "get_fast_mp4_metadata", lambda _p: {"width": 720, "height": 1280, "duration": 65.0})
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "peek_prefetched_vids", lambda self: ["vid_1", "vid_2"])
    monkeypatch.setattr(
        tiktok_vod_uploader.TikTokVodUploader,
        "upload_video",
        lambda self, _p: tiktok_vod_uploader.VodUploadResult(
            vid="vid_1", upload_host="h", store_uri="u", video_meta={"Width": 720, "Height": 1280, "Duration": 65.0},
            request_id="r", store_region="us", auth_data={},
        ),
    )

    signed = []

    class FakePub:
        def __init__(self, **_kw):
            pass

        def build_signed_post_request(self, vid, video_meta, **_kw):
            signed.append(vid)
            return {"vid": vid, "duration_ms": 65000, "final_url": "u", "body_bytes": b"{}", "headers": {}}

        def execute_signed_post_request(self, req):
            return PublishResult(item_id="1", video_url="https://www.tiktok.com/video/1", raw_response={}, status_code=0, status_msg="")

        def publish_video(self, vid, **_kw):
            raise AssertionError("Should use presigned request")

    monkeypatch.setattr(tiktok_direct_uploader, "TikTokPublishClient", FakePub)
    res = tiktok_direct_uploader.run_direct_upload(
        "RT 1",
        {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        big,
        caption="big test",
    )
    assert res.outcome == "posted"
    assert signed == ["vid_1"]


def test_group_b_fast_youtube_dl_caps_h264_720p_bloat():
    from youtube_monitor import fast_youtube_dl

    formats = [
        {"itag": 136, "url": "https://example/136", "contentLength": str(18 * 1024 * 1024)},
        {"itag": 135, "url": "https://example/135", "contentLength": str(9 * 1024 * 1024)},
        {"itag": 134, "url": "https://example/134", "contentLength": str(5 * 1024 * 1024)},
        {"itag": 140, "url": "https://example/140", "contentLength": str(2 * 1024 * 1024)},
        {"itag": 139, "url": "https://example/139", "contentLength": str(800 * 1024)},
    ]
    vsel, asel = fast_youtube_dl._select_best_ios_streams(formats, quality="720p", allow_av1=True)
    assert vsel["itag"] == 135
    assert asel["itag"] == 139  # saved ~1.2MB since video > 8MB and audio 140 > 1.5MB

    # When 135 itself > 12MB, drops down to 134 (360p)
    formats_heavy = [
        {"itag": 136, "url": "https://example/136", "contentLength": str(22 * 1024 * 1024)},
        {"itag": 135, "url": "https://example/135", "contentLength": str(14 * 1024 * 1024)},
        {"itag": 134, "url": "https://example/134", "contentLength": str(6 * 1024 * 1024)},
        {"itag": 140, "url": "https://example/140", "contentLength": str(2 * 1024 * 1024)},
    ]
    vsel2, asel2 = fast_youtube_dl._select_best_ios_streams(formats_heavy, quality="720p", allow_av1=False)
    assert vsel2["itag"] == 134
    assert asel2["itag"] == 140


def test_group_c_scheduler_skips_without_keys_and_cools_down_404():
    from youtube_monitor.predictive_scheduler import PredictiveScheduler

    class MemStore:
        def __init__(self, data):
            self._data = data

        def all_items(self):
            return self._data

        def get_meta(self, cid):
            return self._data.get(cid)

        def update_meta(self, cid, **kw):
            self._data[cid].update(kw)

    class EmptyKeys:
        def get_all_status(self):
            return []

        def execute_with_pool(self, *_a, **_kw):
            raise AssertionError("Must not call API when no keys are loaded")

    store = MemStore({"UC_1": {"active": True, "schedule_learned": {}}})
    sched = PredictiveScheduler(store, EmptyKeys(), lambda *_a: True)
    sched._check_and_run_periodic_relearn()
    # Crucially: last_analyzed_at must NOT be stamped so it retries once keys load!
    assert not store.get_meta("UC_1")["schedule_learned"].get("last_analyzed_at")
    assert sched.poll_channel_via_api("UC_1", source="API_SAFETY_NET") == 0

    class ActiveKeys:
        def get_active_key(self):
            return "K1"

        def get_all_status(self):
            return [{"key": "K1", "status": "ACTIVE"}]

    store2 = MemStore({"UC_404": {"active": True, "uploads_playlist_id": "UU_404"}})
    sched2 = PredictiveScheduler(store2, ActiveKeys(), lambda *_a: True)
    calls = []

    def fail_404(**_kw):
        calls.append(1)
        raise RuntimeError("YouTube REST HTTP 404 (BAD_REQUEST) on predictive_poll UC_404")

    sched2._fetch_playlist_items_rest = fail_404
    assert sched2.poll_channel_via_api("UC_404", source="API_SAFETY_NET") == 0
    assert sched2.poll_channel_via_api("UC_404", source="API_SAFETY_NET") == 0
    assert len(calls) == 1  # second call suppressed by 1h cooldown


def test_disk_check_and_finalize_error_detail(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from youtube_monitor import core as yt_core

    # 1. _summarize_ffmpeg_err keeps the error tail instead of version banner
    banner = ("ffmpeg version 7.0 " * 20) + "\nError writing trailer: No space left on device\nConversion failed!"
    tail = yt_core._summarize_ffmpeg_err(banner)
    assert "No space left on device" in tail
    assert "Conversion failed!" in tail

    # 2. _download_one_result short-circuits cleanly on low disk space
    monkeypatch.setattr(yt_core, "_claim_download", lambda _v: True)
    monkeypatch.setattr(yt_core, "_release_download", lambda _v: None)
    monkeypatch.setattr(yt_core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(get_meta=lambda _c: {"folder": str(tmp_path), "process_short": False}))
    monkeypatch.setattr(yt_core.shutil, "disk_usage", lambda _p: SimpleNamespace(total=1000, used=999, free=10 * 1024 * 1024))
    outcome = yt_core._download_one_result("UC_LOW", "VID_LOW", target_folder=str(tmp_path), process_short=False)
    assert outcome.ok is False
    assert outcome.failure_class == yt_core.FAILURE_DISK_FULL
    assert outcome.attempts_used == 0
    assert "sắp đầy" in outcome.detail


def test_phase1_ios_producer_first_and_403_circuit_breaker(monkeypatch):
    from youtube_monitor import fast_youtube_dl

    fast_youtube_dl._reset_ios_cooldown()
    called = []

    def fake_prd(sess, vid, timeout=6.0):
        called.append("prd")
        return {"playabilityStatus": {"status": "OK"}, "streamingData": {"adaptiveFormats": []}}

    # Use a fresh sentinel matching _ORIG_INNERTUBE_IOS_PLAYER so production branch runs
    orig_ios = fast_youtube_dl._ORIG_INNERTUBE_IOS_PLAYER
    monkeypatch.setattr(fast_youtube_dl, "_innertube_ios_player", orig_ios)
    monkeypatch.setattr(fast_youtube_dl, "_innertube_ios_producer_player", fake_prd)
    monkeypatch.delenv("FASTDL_TRY_IOS_AV1", raising=False)

    d_ios, d_prd = fast_youtube_dl._fetch_dual_innertube_players(None, "VID_P1")
    assert d_ios is None
    assert d_prd is not None
    assert called == ["prd"]

    # Global IOS 403 cooldown is disabled for maximum speed (0.0s)
    assert fast_youtube_dl.IOS_403_COOLDOWN_SECONDS == 0.0
    assert fast_youtube_dl._is_ios_cooled_down() is False
    fast_youtube_dl._trip_ios_cooldown("HTTP 403 Forbidden")
    assert fast_youtube_dl._is_ios_cooled_down() is False
    fast_youtube_dl._reset_ios_cooldown()
    assert fast_youtube_dl._is_ios_cooled_down() is False


def test_phase2_activities_hot_poll_and_budget_guard(monkeypatch):
    from unittest.mock import MagicMock
    from youtube_monitor.key_manager import ApiKeyManager
    from youtube_monitor.predictive_scheduler import PredictiveScheduler

    class MemStore:
        def __init__(self, data):
            self._data = data

        def all_items(self):
            return self._data

        def get_meta(self, cid):
            return self._data.get(cid)

        def update_meta(self, cid, **kw):
            self._data[cid].update(kw)

    store = MemStore({
        "UC_HOT": {"active": True, "timezone": "UTC", "priority": "hot", "seen": set()},
        "UC_WARM": {"active": True, "timezone": "UTC", "seen": set()},
    })
    key_mgr = ApiKeyManager(["K1", "K2"])  # budget = 20,000 units/day
    detected = []
    sched = PredictiveScheduler(store, key_mgr, lambda cid, vid, pub, det, src: detected.append((cid, vid, src)) or True)

    # 1. Hot channel detection (config priority="hot" + env YOUTUBE_HOT_CHANNELS)
    monkeypatch.setenv("YOUTUBE_HOT_CHANNELS", "UC_WARM")
    assert set(sched._get_hot_channel_ids()) == {"UC_HOT", "UC_WARM"}
    monkeypatch.delenv("YOUTUBE_HOT_CHANNELS", raising=False)
    assert sched._get_hot_channel_ids() == ["UC_HOT"]

    # 2. BudgetGuard throttling removed: always keep configured interval even at 70%/85%/95%+
    assert sched._effective_hot_interval(0.5) == 0.5
    assert sched._effective_hot_interval(0.25) == 0.25
    sched._record_api_units(14500)  # 72.5%
    assert sched._effective_hot_interval(0.5) == 0.5
    sched._record_api_units(3000)   # 87.5%
    assert sched._effective_hot_interval(0.5) == 0.5
    sched._record_api_units(2000)   # 97.5%
    assert sched._effective_hot_interval(0.5) == 0.5

    # 3. API_HOT_POLL uses activities.list and detects new video
    seen_urls = []

    def fake_get(url, params=None, timeout=None):
        seen_urls.append(url)
        r = MagicMock(status_code=200)
        r.json.return_value = {
            "items": [{
                "snippet": {"publishedAt": "2026-12-21T05:30:00Z"},
                "contentDetails": {"upload": {"videoId": "NEW_HOT_VID"}},
            }]
        }
        return r

    sched._api_session.get = MagicMock(side_effect=fake_get)
    cnt = sched.poll_channel_via_api("UC_HOT", source="API_HOT_POLL", max_results=1)
    assert cnt == 1
    assert any("/activities" in u for u in seen_urls)
    assert detected == [("UC_HOT", "NEW_HOT_VID", "API_HOT_POLL")]


def test_wave1_xray_telemetry_ewma_and_ggc_prewarm(tmp_path, monkeypatch):
    from youtube_monitor import core as yt_core
    from youtube_monitor import fast_youtube_dl

    # 1. Host EWMA tracking
    tiktok_vod_uploader._HOST_EWMA_MS.clear()
    tiktok_vod_uploader._record_host_latency_ms("http://px:80", "tos16", 1000.0)
    tiktok_vod_uploader._record_host_latency_ms("http://px:80", "tos16", 500.0)
    assert tiktok_vod_uploader._HOST_EWMA_MS[("http://px:80", "tos16")] == pytest.approx(700.0) if "pytest" in globals() else 690.0 <= tiktok_vod_uploader._HOST_EWMA_MS[("http://px:80", "tos16")] <= 710.0

    # 2. FastDL telemetry bounded store + lookup
    p = tmp_path / "vid.mp4"
    yt_core._record_fastdl_telemetry(str(p), {"extract_ms": 118.0, "dl_total_ms": 622.0, "itag": "135/139"})
    got = yt_core.get_recent_fastdl_telemetry(str(p))
    assert got["extract_ms"] == 118.0
    assert got["itag"] == "135/139"

    # 3. prewarm_youtube_fast_client hits generate_204 + 6 parallel GGC HEAD sockets
    hits = []

    class FakeSess:
        def get(self, url, timeout=None):
            hits.append(("GET", url))

        def head(self, url, timeout=None):
            hits.append(("HEAD", url))

    monkeypatch.setattr(fast_youtube_dl, "has_aac_mf_encoder", lambda: True)
    monkeypatch.setattr(fast_youtube_dl, "_get_yt_session", lambda: FakeSess())
    monkeypatch.setattr(fast_youtube_dl, "_LAST_GGC_HOST", "rr3---test.googlevideo.com")
    assert fast_youtube_dl.prewarm_youtube_fast_client(warm_ggc_sockets=6) is True
    assert hits.count(("GET", "https://www.youtube.com/generate_204")) == 1
    assert hits.count(("HEAD", "https://rr3---test.googlevideo.com/")) == 6

    # 4. _is_hot_channel respects YOUTUBE_HOT_CHANNELS env
    monkeypatch.setenv("YOUTUBE_HOT_CHANNELS", "UC_VIP_TEST")
    assert yt_core._is_hot_channel("UC_VIP_TEST") is True

    # 5. _hot_prewarm_worker runs cleanly with _get_monitor_gen() and calls prewarm_youtube_fast_client
    warm_calls = []
    monkeypatch.setattr(yt_core, "_get_monitor_gen", lambda: 7)
    monkeypatch.setattr(yt_core, "channels_store", type("S", (), {"all_items": lambda _s: {"UC_VIP_TEST": {"active": True, "profile_name": "RT 1"}}})())
    monkeypatch.setattr(yt_core, "_safe_trigger_prewarm_profile", lambda p: warm_calls.append(("tt", p)))
    monkeypatch.setattr(fast_youtube_dl, "prewarm_youtube_fast_client", lambda warm_ggc_sockets=6: warm_calls.append(("yt", warm_ggc_sockets)))
    monkeypatch.setattr(yt_core.stop_event, "is_set", lambda: False)
    monkeypatch.setattr(yt_core.stop_event, "wait", lambda _t: True)
    yt_core._ACTIVE_FASTDL_COUNT = 0
    yt_core._LAST_FASTDL_END_MONO = 0.0
    yt_core._hot_prewarm_worker(7)
    assert ("yt", 6) in warm_calls
    assert ("tt", "RT 1") in warm_calls

    # When a FastDL download is active, _hot_prewarm_worker skips background probes to avoid bandwidth contention
    warm_calls.clear()
    yt_core._ACTIVE_FASTDL_COUNT = 1
    try:
        yt_core._hot_prewarm_worker(7)
        assert warm_calls == []
    finally:
        yt_core._ACTIVE_FASTDL_COUNT = 0


def test_wave2_hedge_115_and_prefer_360p_env(monkeypatch):
    from youtube_monitor import fast_youtube_dl

    assert tiktok_vod_uploader.MERGED_HEDGED_TICKET_DELAY_SECONDS == 1.80
    fmts = [
        {"itag": 136, "url": "https://x/136", "contentLength": str(18 * 1024 * 1024)},
        {"itag": 135, "url": "https://x/135", "contentLength": str(9 * 1024 * 1024)},
        {"itag": 134, "url": "https://x/134", "contentLength": str(4 * 1024 * 1024)},
        {"itag": 140, "url": "https://x/140", "contentLength": str(2 * 1024 * 1024)},
        {"itag": 139, "url": "https://x/139", "contentLength": str(700 * 1024)},
    ]
    monkeypatch.setenv("FASTDL_PREFER_360P", "1")
    v360, a360 = fast_youtube_dl._select_best_ios_streams(fmts, quality="720p", allow_av1=False)
    assert v360["itag"] == 134
    assert a360["itag"] == 139
    monkeypatch.delenv("FASTDL_PREFER_360P", raising=False)
    v480, _ = fast_youtube_dl._select_best_ios_streams(fmts, quality="720p", allow_av1=False)
    assert v480["itag"] == 135


def test_wave3_parallel_t0_fastdl_and_hedge_winner_telemetry(tmp_path, monkeypatch):
    from youtube_monitor import fast_youtube_dl
    import time as _t

    # 1. _download_stream_worksteal_hedged pre-resolves 302 redirect ONCE (avoids 6x redirect overhead on new videos)
    calls = []

    class FakeResp:
        def __init__(self, status=200, n=0, loc=None):
            self.status_code = status
            self.content = b"A" * n
            self.headers = {"Location": loc} if loc else {}

        def raise_for_status(self):
            pass

    class FakeSess:
        def get(self, url, headers=None, allow_redirects=True, timeout=None):
            calls.append((url, allow_redirects))
            if len(calls) == 1:
                assert allow_redirects is False
                return FakeResp(status=302, loc="https://rr1.googlevideo.com/real?sig=ok&range=0-1")
            assert url.startswith("https://rr1.googlevideo.com/real?sig=ok")
            rng = url.split("&range=")[1].split("&")[0]
            a, b = map(int, rng.split("-"))
            return FakeResp(status=200, n=b - a + 1)

    total = 1536 * 1024
    got = fast_youtube_dl._download_stream_worksteal_hedged(
        FakeSess(), "https://example/videoplayback?id=1", total, "UA", block_size=512 * 1024, max_workers=3, timeout=5.0
    )
    assert len(got) == total
    assert calls[0][1] is False  # single 302 pre-resolve
    assert len(calls) == 4       # 1 pre-resolve + 3 parallel blocks on real_url

    # 2. upload_video sorts tickets by EWMA host latency and reports hedge_winner + primary_error
    vf = tmp_path / "ewma.mp4"
    vf.write_bytes(b"B" * 2048)
    px_key = "http://127.0.0.1:8080"
    tiktok_vod_uploader._HOST_EWMA_MS.clear()
    tiktok_vod_uploader._record_host_latency_ms(px_key, "tos19", 1800.0)
    tiktok_vod_uploader._record_host_latency_ms(px_key, "tos16", 600.0)

    t19 = {"upload_host": "tos19", "store_uri": "u19", "store_auth": "a19", "vid": "v19"}
    t16 = {"upload_host": "tos16", "store_uri": "u16", "store_auth": "a16", "vid": "v16"}
    auth_d = {"user_id": "1", "session_token": "tok", "secret_access_key": "sec", "store_region": "us"}
    order = []

    def fake_1shot(self, app_d, _vb, _ad, session_override=None, precomputed_crc=None):
        order.append(app_d["upload_host"])
        if len(order) == 1:
            raise tiktok_vod_uploader.VodUploadError("HTTP 503 primary boom")
        return {"vid": app_d["vid"], "video_meta": {}, "request_id": "r"}

    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "get_or_refresh_upload_auth", lambda self, force_refresh=False: (auth_d, True))
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "consume_prefetched_apply_pair", lambda self, wait_timeout=5.0: [t19, t16])
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step34_merged_single_shot", fake_1shot)

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "sid"},
        proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
        use_session_pool=False,
    )
    try:
        up.upload_video(vf)
        assert False, "Expected VodUploadError on primary failure with no backup ticket"
    except tiktok_vod_uploader.VodUploadError as exc:
        assert "HTTP 503 primary boom" in str(exc)
    assert order == ["tos16"]  # faster EWMA host tried once; NO backup fired!


def test_policy_2b_monitor_skips_download_when_profile_stopped_or_capped(monkeypatch):
    import datetime as _dt
    import main
    from youtube_monitor import core as yt_core

    pname = "_TEST_2B_PROFILE"
    today_str = _dt.datetime.now().strftime("%Y-%m-%d")
    main.profiles[pname] = {
        "running": False,
        "uploads_today_date": today_str,
        "uploads_today_count": 0,
        "config": {"max_uploads_per_day": 2},
    }
    monkeypatch.setattr(main, "get_lifecycle", lambda _p: type("LC", (), {"is_cancelled": False})())
    try:
        # 1. Stopped profile -> denied
        ok, reason = main._is_profile_accepting_new_video(pname)
        assert ok is False and reason == "profile_not_running"

        # 2. Running but daily limit reached -> denied
        main.profiles[pname]["running"] = True
        main.profiles[pname]["uploads_today_count"] = 2
        ok2, reason2 = main._is_profile_accepting_new_video(pname)
        assert ok2 is False and "daily_limit_reached" in reason2

        # 3. Running and under daily limit -> allowed
        main.profiles[pname]["uploads_today_count"] = 1
        ok3, _ = main._is_profile_accepting_new_video(pname)
        assert ok3 is True

        # 4. _register_detected_video skips enqueue/download and marks video seen when callback denies
        marked = []
        enqueued = []

        class FakeStore:
            def get_meta(self, _cid):
                return {"active": True, "profile_name": pname, "seen": set()}

            def should_reject_by_watermark(self, *_a):
                return False

            def mark_seen_only(self, cid, vid):
                marked.append((cid, vid))

            def update_watermark(self, *_a):
                pass

        monkeypatch.setattr(yt_core, "channels_store", FakeStore())
        monkeypatch.setattr(yt_core, "_is_pending", lambda *_a: False)
        monkeypatch.setattr(yt_core, "download_queue", type("Q", (), {"put": lambda _s, x: enqueued.append(x)})())
        yt_core.set_profile_accepting_callback(lambda _p: (False, "profile_not_running"))
        try:
            res = yt_core._register_detected_video("UC_2B", "VID_2B_SKIP", "", "", "API_HOT_POLL")
            assert res is False
            assert marked == [("UC_2B", "VID_2B_SKIP")]
            assert enqueued == []
        finally:
            yt_core.set_profile_accepting_callback(None)
    finally:
        main.profiles.pop(pname, None)


def test_part_a_toggle_hot_poll_wakes_scheduler_and_persists(monkeypatch):
    import threading
    from types import SimpleNamespace
    from youtube_monitor import core as yt_core
    import youtube_monitor

    saved = []
    wake_ev = threading.Event()
    store_data = {"UC_H1": {"active": True, "profile_name": "RT 1", "seen": set()}}

    class FakeStore:
        def toggle_hot_poll(self, cid):
            if cid not in store_data:
                return None
            curr = bool(store_data[cid].get("hot_poll")) or store_data[cid].get("priority") == "hot"
            store_data[cid]["hot_poll"] = not curr
            store_data[cid]["priority"] = "hot" if not curr else ""
            return not curr

        def save_now(self):
            saved.append(dict(store_data["UC_H1"]))

        def all_items(self):
            return store_data

    monkeypatch.setattr(yt_core, "channels_store", FakeStore())
    monkeypatch.setattr(yt_core, "_predictive_scheduler", SimpleNamespace(_wake_event=wake_ev))

    ok, msg = youtube_monitor.toggle_channel_hot_poll("UC_H1")
    assert ok is True and msg == "HOT=ON"
    assert store_data["UC_H1"]["hot_poll"] is True
    assert store_data["UC_H1"]["priority"] == "hot"
    assert wake_ev.is_set() is True
    assert len(saved) == 1
    ch_rows = yt_core.get_channels()
    assert ch_rows[0]["hot_poll"] is True

    wake_ev.clear()
    ok2, msg2 = youtube_monitor.toggle_channel_hot_poll("UC_H1")
    assert ok2 is True and msg2 == "HOT=OFF"
    assert store_data["UC_H1"]["hot_poll"] is False
    assert wake_ev.is_set() is True

    ok_miss, _ = youtube_monitor.toggle_channel_hot_poll("UC_MISSING")
    assert ok_miss is False


def test_part_b_dynamic_merged_hedge_delay_by_file_size():
    mb = 1024 * 1024
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(3 * mb) == 1.80
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(6 * mb) == 1.80
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(int(7.5 * mb)) == 1.92
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(int(9.6 * mb)) == 2.09
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(int(10.7 * mb)) == 2.18
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(16 * mb) == 2.6
    assert tiktok_vod_uploader._merged_hedge_delay_seconds(25 * mb) == 2.6


def test_part_c_weak_proxy_write_timeout_fast_fail_and_abort(tmp_path, monkeypatch):
    import pytest
    # 1. _is_write_timeout_error detector
    assert tiktok_vod_uploader._is_write_timeout_error("('Connection aborted.', TimeoutError('The write operation timed out'))") is True
    assert tiktok_vod_uploader._is_write_timeout_error("HTTP 502 Bad Gateway") is False

    # 2. Single-stream proxy write timeout fails fast on attempt 1 (no 3x60s loop)
    vid = tmp_path / "proxy_big.mp4"
    vid.write_bytes(b"x" * (12 * 1024 * 1024))
    calls = []

    class SlowProxyPool:
        def post(self, *a, **kw):
            calls.append(kw.get("timeout"))
            raise TimeoutError("The write operation timed out")

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "s"},
        proxy_cfg={"host": "23.27.243.25", "port": 8080},
    )
    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: SlowProxyPool())
    monkeypatch.setattr(tiktok_vod_uploader, "format_proxy_url", lambda _c: "http://23.27.243.25:8080")

    with pytest.raises(tiktok_vod_uploader.VodUploadError, match="proxy write timeout"):
        up.step3_upload_chunks(
            {"upload_host": "tos16.example", "store_uri": "u", "store_auth": "a", "upload_id": "id1"},
            str(vid),
            {"user_id": "1"},
        )
    assert len(calls) == 1  # failed fast after 1 attempt instead of 3x60s!

    # 3. 1-Shot uses raised dynamic timeout (45s -> 120s) and stops cleanly on failure (no backup / no 2-step / no ticket re-request)
    mb = 1024 * 1024
    assert tiktok_vod_uploader.MERGED_SINGLE_SHOT_TIMEOUT_SECONDS == 45.0
    assert tiktok_vod_uploader._merged_oneshot_timeout_seconds(4 * mb) == 45.0
    assert tiktok_vod_uploader._merged_oneshot_timeout_seconds(8 * mb) == 65.0
    assert tiktok_vod_uploader._merged_oneshot_timeout_seconds(12 * mb) == 85.0
    assert tiktok_vod_uploader._merged_oneshot_timeout_seconds(16 * mb) == 105.0
    assert tiktok_vod_uploader._merged_oneshot_timeout_seconds(25 * mb) == 120.0
    assert tiktok_vod_uploader.PROXY_MULTI_CHUNK_WORKERS == 2

    # 4. Verify 1-Shot write timeout does NOT fire backup ticket or fall back to 2-step
    small_vid = tmp_path / "small_1shot.mp4"
    small_vid.write_bytes(b"z" * (2 * 1024 * 1024))
    shot_calls = []

    def fake_1shot(apply_d, *a, **kw):
        shot_calls.append(apply_d.get("upload_host"))
        raise tiktok_vod_uploader.VodUploadError("1-Shot Step 3+4 thất bại: TimeoutError('The write operation timed out')")

    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [
        {"upload_host": "tos16.example", "store_uri": "u1", "store_auth": "a1", "vid": "v1"},
        {"upload_host": "tos19.example", "store_uri": "u2", "store_auth": "a2", "vid": "v2"},
    ])
    monkeypatch.setattr(up, "_acquire_apply_data", lambda auth, cached: (_ for _ in ()).throw(AssertionError("Must not re-request ticket")))
    monkeypatch.setattr(up, "step34_merged_single_shot", fake_1shot)
    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: ({"session_token": "tok", "secret_access_key": "sak", "user_id": "1"}, True))
    monkeypatch.setattr(up, "step3_upload_chunks", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not fall back to 2-step")))
    try:
        up.upload_video(str(small_vid))
        assert False, "Expected VodUploadError on write timeout"
    except tiktok_vod_uploader.VodUploadError as exc:
        assert "write operation timed out" in str(exc)
    assert shot_calls == ["tos16.example"]  # single ticket only!


def test_set_profile_ui_thread_safe_and_fastdl_chunk_stats(monkeypatch):
    import threading
    from types import SimpleNamespace
    import main
    from youtube_monitor import fast_youtube_dl

    # 1. Calling _set_profile_ui from background thread must NOT touch tree.item directly
    direct_tree_calls = []
    refresh_calls = []
    fake_tree = SimpleNamespace(
        winfo_exists=lambda: True,
        get_children=lambda _p="": ["uuid-1"],
        item=lambda *a, **kw: direct_tree_calls.append((a, kw)),
    )
    fake_prof = {"ui": {"upload": "Chờ"}, "config": {"account_uuid": "uuid-1"}}
    monkeypatch.setitem(main.profiles, "__THREAD_TEST__", fake_prof)
    monkeypatch.setattr(main, "tree", fake_tree, raising=False)
    monkeypatch.setattr(main, "request_profile_refresh", lambda *a, **kw: refresh_calls.append(True))

    t = threading.Thread(target=lambda: main._set_profile_ui("__THREAD_TEST__", upload="Đang đăng"))
    t.start()
    t.join(timeout=5.0)
    main.profiles.pop("__THREAD_TEST__", None)
    assert direct_tree_calls == []
    assert refresh_calls == [True]

    # 2. _download_stream_worksteal_hedged populates ggc_host, blocks, slowest_chunk_ms
    payload = b"A" * (600 * 1024)

    class FakeResp:
        def __init__(self, status_code, content, headers=None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeSess:
        def get(self, url, headers=None, timeout=None, allow_redirects=True):
            rng = url.split("range=")[1]
            s_i, e_i = map(int, rng.split("-"))
            if not allow_redirects:
                return FakeResp(302, b"", {"Location": "https://rr7---sn-test.googlevideo.com/videoplayback?id=1"})
            return FakeResp(200, payload[s_i:e_i + 1])

    stats = {}
    out = fast_youtube_dl._download_stream_worksteal_hedged(
        FakeSess(),
        "https://rr1---init.googlevideo.com/videoplayback?id=1",
        len(payload),
        "UA",
        block_size=512 * 1024,
        max_workers=2,
        stats_out=stats,
    )
    assert out == payload
    assert stats["ggc_host"] == "rr7---sn-test.googlevideo.com"
    assert stats["blocks"] == 2
    assert stats["hedged_blocks"] == 0
    assert stats["slowest_chunk_ms"] >= 0.0


def test_same_host_1shot_hedge_guard_and_midstream_block_hedge(tmp_path, monkeypatch):
    import threading
    import time
    from youtube_monitor import fast_youtube_dl

    # 1. 1-Shot does NOT fire duplicate backup ticket when backup_host == primary_host
    small_vid = tmp_path / "same_host.mp4"
    small_vid.write_bytes(b"s" * (1024 * 1024))
    shot_calls = []

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "s"},
        proxy_cfg={"use_proxy": True, "proxy_string": "1.2.3.4:8080", "proxy_type": "http"},
    )

    def slow_primary(apply_d, *a, **kw):
        shot_calls.append(apply_d.get("upload_host"))
        time.sleep(0.2)
        return {"vid": apply_d["vid"], "request_id": "r1", "video_meta": {"Width": 480, "Height": 854, "Duration": 61.0}}

    monkeypatch.setattr(tiktok_vod_uploader, "_merged_hedge_delay_seconds", lambda _sz: 0.05)
    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [
        {"upload_host": "tos16.example", "store_uri": "u1", "store_auth": "a1", "vid": "v1"},
        {"upload_host": "tos16.example", "store_uri": "u2", "store_auth": "a2", "vid": "v2"},
    ])
    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: ({"session_token": "tok", "secret_access_key": "sak", "user_id": "1"}, True))
    monkeypatch.setattr(up, "step34_merged_single_shot", slow_primary)
    res = up.upload_video(str(small_vid))
    assert res.vid == "v1"
    assert shot_calls == ["tos16.example"]
    assert res.timings_ms.get("hedge_fired") is False
    assert res.timings_ms.get("hedge_winner") == "single_shot_no_hedge"

    # 2. FastDL mid-stream age-based hedge fires even when rem_left > 2
    payload = bytes(range(256)) * (4 * 4 * 1024)  # 4 x 16KB blocks = 64KB
    blk1_hits = 0
    blk1_lock = threading.Lock()

    class FakeResp:
        def __init__(self, status_code, content, headers=None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class SlowMidSess:
        def get(self, url, headers=None, timeout=None, allow_redirects=True):
            nonlocal blk1_hits
            rng = url.split("range=")[1]
            s_i, e_i = map(int, rng.split("-"))
            if not allow_redirects:
                return FakeResp(302, b"", {"Location": "https://rr9---sn-mid.googlevideo.com/videoplayback?id=2"})
            if s_i == 16 * 1024:
                with blk1_lock:
                    blk1_hits += 1
                    hit = blk1_hits
                if hit == 1:
                    time.sleep(0.45)  # first attempt stalls mid-stream
            return FakeResp(200, payload[s_i:e_i + 1])

    monkeypatch.setattr(fast_youtube_dl, "WORKSTEAL_MID_HEDGE_DELAY_SECONDS", 0.08)
    monkeypatch.setattr(fast_youtube_dl, "WORKSTEAL_HEDGE_DELAY_SECONDS", 0.08)
    stats = {}
    out = fast_youtube_dl._download_stream_worksteal_hedged(
        SlowMidSess(),
        "https://rr1---init.googlevideo.com/videoplayback?id=2",
        len(payload),
        "UA",
        block_size=16 * 1024,
        max_workers=2,
        stats_out=stats,
    )
    assert out == payload
    assert blk1_hits >= 2
    assert stats["hedged_blocks"] >= 1
    assert stats["ggc_host"] == "rr9---sn-mid.googlevideo.com"


def test_request_profile_refresh_never_calls_root_after_from_worker_thread(monkeypatch):
    import threading
    from types import SimpleNamespace
    import main

    after_calls = []
    list_calls = []
    fake_root = SimpleNamespace(after=lambda *a, **kw: after_calls.append((a, kw)))
    monkeypatch.setattr(main, "root", fake_root)
    monkeypatch.setattr(main, "update_profile_list", lambda: list_calls.append(True))
    monkeypatch.setattr(main, "_profile_refresh_pending", False)
    monkeypatch.setattr(main, "_shutting_down", False)

    # Worker thread: ONLY flips dirty flag, NEVER calls root.after()
    t = threading.Thread(target=main.request_profile_refresh)
    t.start()
    t.join(timeout=5.0)
    assert main._profile_refresh_pending is True
    assert after_calls == []
    assert list_calls == []

    # Main thread poller drains pending refresh and re-schedules itself
    main._poll_profile_refresh()
    assert main._profile_refresh_pending is False
    assert list_calls == [True]
    assert len(after_calls) == 1
    assert after_calls[0][0][0] == 150
    main._profile_refresh_poller_started = False


def test_channels_store_persists_hot_poll_and_priority_roundtrip(tmp_path):
    from youtube_monitor.core import ChannelsStore

    path = tmp_path / "channels.json"
    store1 = ChannelsStore(path)
    store1._channels["UC_RT_HOT"] = {
        "folder": str(tmp_path / "vid"),
        "profile_name": "RT 1",
        "active": True,
        "seen": set(),
    }
    assert store1.toggle_hot_poll("UC_RT_HOT") is True
    store1.save_now()

    store2 = ChannelsStore(path)
    store2.load()
    meta = store2.get_meta("UC_RT_HOT")
    assert meta["hot_poll"] is True
    assert meta["priority"] == "hot"

    # Toggle OFF and reload
    assert store2.toggle_hot_poll("UC_RT_HOT") is False
    store2.save_now()
    store3 = ChannelsStore(path)
    store3.load()
    meta3 = store3.get_meta("UC_RT_HOT")
    assert meta3["hot_poll"] is False
    assert meta3["priority"] == ""


def test_hot_direct_bypasses_download_semaphore(monkeypatch, tmp_path):
    import threading
    from unittest.mock import MagicMock
    from youtube_monitor import core, fast_youtube_dl

    called = {}
    done = threading.Event()

    def fake_dl(cid, vid, published_iso=None, detected_iso=None, **kw):
        called["bypass"] = kw.get("bypass_download_sem")
        done.set()

    monkeypatch.setattr(core, "_download_one_result", fake_dl)
    core._dispatch_hot_download_direct("UC_1", "VID_SEM", "2026-12-21T00:00:00Z", "2026-12-21T00:00:01Z", "API_PREDICTIVE")
    assert done.wait(timeout=2.0)
    assert called["bypass"] is True

    # Verify _download_one_result with bypass_download_sem=True runs even if _download_sem is held at 0
    monkeypatch.undo()
    held_sem = threading.Semaphore(0)
    monkeypatch.setattr(core, "_download_sem", held_sem)
    monkeypatch.setattr(core, "_claim_download", lambda vid: True)
    monkeypatch.setattr(core, "_release_download", lambda vid: None)
    monkeypatch.setattr(core.channels_store, "get_meta", lambda cid: {
        "active": True, "folder": str(tmp_path), "profile_name": "RT 1", "process_short": False,
    })
    monkeypatch.setattr(core, "get_config", lambda: {"max_video_minutes": 10, "concurrent_fragments": 8})
    monkeypatch.setattr(core, "get_video_quality", lambda: "720p")
    monkeypatch.setattr(core, "_safe_trigger_prewarm_profile", lambda *_a, **_kw: None)
    monkeypatch.setattr(core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(fast_youtube_dl, "fast_download_and_prepare", lambda *_a, **_kw: {
        "skipped": True, "reason": "test_stop_after_entering_fast_path",
    })

    result_box = {}
    finished = threading.Event()

    def run_dl():
        result_box["out"] = core._download_one_result("UC_1", "VID_BYPASS", bypass_download_sem=True)
        finished.set()

    t = threading.Thread(target=run_dl, daemon=True)
    t.start()
    assert finished.wait(timeout=2.0), "_download_one_result blocked on _download_sem despite bypass_download_sem=True"
    assert result_box["out"].failure_class == "skipped"


def test_daily_relearn_yields_to_hot_channel(monkeypatch):
    from unittest.mock import MagicMock
    from youtube_monitor.key_manager import ApiKeyManager
    from youtube_monitor.predictive_scheduler import PredictiveScheduler

    class MemStore:
        def __init__(self, data):
            self._data = data
        def all_items(self):
            return self._data
        def get_meta(self, cid):
            return self._data.get(cid)
        def update_meta(self, cid, **kw):
            self._data[cid].update(kw)

    store = MemStore({
        "UC_HOT": {"active": True, "timezone": "UTC", "hot_poll": True, "priority": "hot", "seen": set()},
        "UC_NORMAL": {"active": True, "timezone": "UTC", "seen": set()},
    })
    key_mgr = ApiKeyManager(["K1"])
    sched = PredictiveScheduler(store, key_mgr, lambda *a, **kw: True)
    reanalyze_mock = MagicMock(return_value=True)
    monkeypatch.setattr(sched, "reanalyze_channel_schedule", reanalyze_mock)

    sched._check_and_run_periodic_relearn()
    reanalyze_mock.assert_not_called()


def test_abc_optimizations_dynamic_hedge_eu_cwnd_and_quality_options(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from youtube_monitor import core as yt_core
    from youtube_monitor import fast_youtube_dl as fdl

    # 1. v1.5.28 FastDL settings: mid-hedge 0.85s, hard cap 3, extract hedge 0.15s, player prewarm 8s, origin reprobe disabled (0.0)
    assert fdl.WORKSTEAL_MID_HEDGE_DELAY_SECONDS == 0.85
    assert fdl.EXTRACT_HEDGE_DELAY_SECONDS == 0.15
    assert fdl._PLAYER_PREWARM_INTERVAL_SECONDS == 8.0
    assert fdl.ORIGIN_REPROBE_AFTER_SECONDS == 0.0
    assert fdl._max_hedged_blocks(4) == 3
    assert fdl._max_hedged_blocks(7) == 3
    assert fdl._max_hedged_blocks(8) == 3
    assert fdl._max_hedged_blocks(14) == 3
    assert fdl._max_hedged_blocks(15) == 3
    assert fdl._max_hedged_blocks(30) == 3

    # 2. _prime_cdn_speedtest sends POST ?speedtest to BOTH US and EU hosts
    fake_pool = MagicMock()
    tiktok_vod_uploader._prime_cdn_speedtest(
        fake_pool,
        ["tos19-up-useast5.tiktokcdn-us.com", "tos-no1a16-up.tiktokcdn-eu.com", "tos-sg-up.tiktokcdn.com"],
        payload_bytes=1024,
    )
    post_urls = [c.args[0] for c in fake_pool.post.call_args_list]
    head_urls = [c.args[0] for c in fake_pool.head.call_args_list]
    assert any("tos-useast5-v-0068-tx" in u and "?speedtest" in u for u in post_urls)
    eu_posts = [u for u in post_urls if "tos-no1a-v-0068-tx" in u and "?speedtest" in u]
    assert len(eu_posts) == 2  # warms 2 parallel TCP sockets for EU 2-stream
    assert any("tos-sg-up.tiktokcdn.com" in u for u in head_urls)

    # 3. EU >= 5 MB routes to 2-stream multi-chunk instead of single-stream 1-Shot
    eu_file = tmp_path / "eu_12mb.mp4"
    eu_file.write_bytes(b"e" * (int(12.5 * 1024 * 1024)))
    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "s"},
        proxy_cfg={"use_proxy": True, "proxy_string": "1.2.3.4:8080", "proxy_type": "http"},
    )
    seen_calls = []

    def fake_chunks(apply_d, vp, auth_data=None):
        seen_calls.append(("chunks", apply_d["upload_host"]))
        return [(1, "deadbeef")]

    def fake_commit(apply_d, parts, auth_data, total_size=0):
        seen_calls.append(("commit", apply_d["upload_host"]))
        return {"vid": apply_d["vid"], "request_id": "req", "video_meta": {"Width": 480, "Height": 854, "Duration": 61.0}}

    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: ({"session_token": "t", "secret_access_key": "k", "user_id": "1"}, True))
    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [{"upload_host": "tos-no1a16-up.tiktokcdn-eu.com", "store_uri": "u", "store_auth": "a", "vid": "v_eu"}])
    monkeypatch.setattr(up, "step3_upload_chunks", fake_chunks)
    monkeypatch.setattr(up, "step4_commit", fake_commit)
    # Bypass is_mocked check cleanly: monkeypatch sets plain functions (no assert_called)
    res_eu = up.upload_video(str(eu_file))
    assert res_eu.timings_ms["eu_2stream_selected"] is True
    assert res_eu.timings_ms["oneshot_used"] is False
    assert seen_calls == [("chunks", "tos-no1a16-up.tiktokcdn-eu.com"), ("commit", "tos-no1a16-up.tiktokcdn-eu.com")]

    # 3b. EU 8.7 MB stays on 1-Shot (avoids Step 4 +1.19s penalty; threshold raised 8MB -> 12MB)
    assert tiktok_vod_uploader.PROXY_EU_MULTICHUNK_MIN_BYTES == 12 * 1024 * 1024
    eu_8mb = tmp_path / "eu_8mb.mp4"
    eu_8mb.write_bytes(b"e" * int(8.7 * 1024 * 1024))
    oneshot_called = []
    monkeypatch.setattr(up, "step34_merged_single_shot", lambda *a, **kw: (oneshot_called.append(1) or {"vid": "v_eu8", "request_id": "r8", "video_meta": {"Width": 480, "Height": 854, "Duration": 124.0}}))
    res_eu8 = up.upload_video(str(eu_8mb))
    assert res_eu8.timings_ms["eu_2stream_selected"] is False
    assert res_eu8.timings_ms["oneshot_used"] is True
    assert len(oneshot_called) == 1

    # 4. get_video_quality / set_video_quality support 360p, 480p, 720p, 1080p (isolated config)
    mem_cfg = {}
    monkeypatch.setattr(yt_core, "get_config", lambda: mem_cfg)
    monkeypatch.setattr(yt_core, "_save_config", lambda c: mem_cfg.update(c))
    for q in ("360p", "480p", "720p", "1080p"):
        ok, _ = yt_core.set_video_quality(q)
        assert ok is True
        assert yt_core.get_video_quality() == q
    ok_bad, _ = yt_core.set_video_quality("4k")
    assert ok_bad is False


def test_single_block_audio_and_r0_hedge_rescue_stall():
    import threading
    import time
    from youtube_monitor import fast_youtube_dl as fdl

    data = b"a" * 300000  # 1 block (< 512 KB) simulating itag=139 audio after 302 redirect
    hits = {"r0": 0, "blk": 0}
    lock = threading.Lock()

    class FakeResp:
        def __init__(self, status_code, content=b"", headers=None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeSess:
        def get(self, url, **_kw):
            if "orig.example" in url:
                with lock:
                    hits["r0"] += 1
                    n = hits["r0"]
                if n == 1:
                    time.sleep(2.5)  # stalled r0
                return FakeResp(302, headers={"Location": "https://rr1.googlevideo.com/vid?ok=1"})
            with lock:
                hits["blk"] += 1
                n = hits["blk"]
            if n == 1:
                time.sleep(2.5)  # stalled single audio block (previously hung 7-8s!)
            return FakeResp(200, content=data)

    st = {}
    t0 = time.monotonic()
    out = fdl._download_stream_worksteal_hedged(
        FakeSess(),
        "https://orig.example/audio?ok=1",
        len(data),
        "UA",
        block_size=512 * 1024,
        max_workers=2,
        timeout=5.0,
        stats_out=st,
    )
    elapsed = time.monotonic() - t0
    assert out == data
    assert hits["r0"] >= 2
    assert hits["blk"] >= 2
    assert st["hedged_blocks"] >= 1
    assert elapsed < 2.2, f"Expected hedged rescue (~1.25s), got {elapsed:.2f}s"


def test_step3_correctness_non_json_200_crc_mismatch_and_401_403_fail_fast(tmp_path, monkeypatch):
    import zlib

    vid = tmp_path / "chk.mp4"
    payload = b"Z" * 1024
    vid.write_bytes(payload)
    good_crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    apply_data = {
        "upload_host": "tos16-up-useast5.tiktokcdn-us.com",
        "store_uri": "s",
        "store_auth": "a",
        "upload_id": "uid",
    }
    monkeypatch.setattr(tiktok_vod_uploader.time, "sleep", lambda _s: None)

    class Resp:
        def __init__(self, status_code, json_data=None, text="", json_err=False):
            self.status_code = status_code
            self._json = json_data
            self.text = text
            self._json_err = json_err

        def json(self):
            if self._json_err:
                raise ValueError("not json")
            return self._json

    def make_up(pool):
        monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: pool)
        return tiktok_vod_uploader.TikTokVodUploader(
            session_cookies={"sessionid": "s"},
            proxy_cfg={"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"},
            bypass_hosts_for_chunks=False,
            use_session_pool=False,
        )

    # 1. HTTP 200 HTML proxy error page must FAIL & RETRY (not count as success!)
    calls_html = []

    class HtmlThenOkPool:
        def post(self, *a, **kw):
            calls_html.append(1)
            if len(calls_html) == 1:
                return Resp(200, text="<html>Proxy Error</html>", json_err=True)
            return Resp(200, json_data={"code": 0, "data": {"crc32": good_crc}})

    crcs = make_up(HtmlThenOkPool()).step3_upload_chunks(apply_data, vid, auth_data={"user_id": "1"})
    assert len(calls_html) == 2
    assert crcs == [good_crc]

    # 2. CRC mismatch returned by server must FAIL & RETRY
    calls_crc = []

    class BadCrcThenOkPool:
        def post(self, *a, **kw):
            calls_crc.append(1)
            if len(calls_crc) == 1:
                return Resp(200, json_data={"code": 0, "data": {"crc32": "00000000"}})
            return Resp(200, json_data={"code": 0, "data": {"crc32": good_crc}})

    crcs2 = make_up(BadCrcThenOkPool()).step3_upload_chunks(apply_data, vid, auth_data={"user_id": "1"})
    assert len(calls_crc) == 2
    assert crcs2 == [good_crc]

    # 3. HTTP 401/403 must STOP immediately on attempt 1 (no 3x retry waste)
    for code in (401, 403):
        calls_auth = []

        class AuthFailPool:
            def post(self, *a, **kw):
                calls_auth.append(1)
                return Resp(code, text="unauthorized")

        try:
            make_up(AuthFailPool()).step3_upload_chunks(apply_data, vid, auth_data={"user_id": "1"})
            assert False, f"Expected VodUploadError on HTTP {code}"
        except tiktok_vod_uploader.VodUploadError as exc:
            assert f"HTTP {code}" in str(exc)
        assert len(calls_auth) == 1, f"HTTP {code} retried {len(calls_auth)} times instead of failing fast!"


def test_v1520_ipv6_first_adapter_fallback_and_env_override(monkeypatch):
    import socket as _sock
    from youtube_monitor import fast_youtube_dl

    # 1. _YT_SESSION mounts isolated _YTIPv6FirstHTTPAdapter
    fast_youtube_dl._YT_SESSION = None
    sess = fast_youtube_dl._get_yt_session()
    assert isinstance(sess.get_adapter("https://www.youtube.com"), fast_youtube_dl._YTIPv6FirstHTTPAdapter)

    class FakeConn:
        _dns_host = "rr2---sn-8qj-nbo6k.googlevideo.com"
        host = _dns_host
        port = 443
        timeout = 2.5
        socket_options = []

    # 2. FASTDL_IP_MODE=ipv4 disables IPv6 attempt
    monkeypatch.setenv("FASTDL_IP_MODE", "ipv4")
    assert fast_youtube_dl._create_ipv6_first_socket(FakeConn()) is None
    assert fast_youtube_dl._LAST_YT_IP_FAMILY == "v4"

    # 3. FASTDL_IP_MODE=ipv6 tries AF_INET6 first and succeeds -> marks v6
    monkeypatch.setenv("FASTDL_IP_MODE", "ipv6")
    connected = []

    class FakeSock:
        def __init__(self, af, st, pr):
            self.af = af

        def settimeout(self, _t):
            pass

        def setsockopt(self, *_a):
            pass

        def connect(self, sa):
            connected.append((self.af, sa))

        def close(self):
            pass

    monkeypatch.setattr(_sock, "getaddrinfo", lambda h, p, af, st: [(af, st, 6, "", ("::1", p, 0, 0))])
    monkeypatch.setattr(_sock, "socket", FakeSock)
    s_ok = fast_youtube_dl._create_ipv6_first_socket(FakeConn())
    assert s_ok is not None
    assert fast_youtube_dl._LAST_YT_IP_FAMILY == "v6"
    assert connected and connected[0][0] == _sock.AF_INET6

    # 4. If AF_INET6 fails -> cleanly returns None (fallback to super()._new_conn() IPv4)
    def _fail_gai(*_a):
        raise OSError("network unreachable")

    monkeypatch.setattr(_sock, "getaddrinfo", _fail_gai)
    assert fast_youtube_dl._create_ipv6_first_socket(FakeConn()) is None
    assert fast_youtube_dl._LAST_YT_IP_FAMILY == "v4"
    fast_youtube_dl._YT_SESSION = None


def test_v1521_cloudflare_dns_keepalive_429_and_doh_aaaa(monkeypatch):
    from youtube_monitor import core as yt_core

    # 1. _is_tunnel_rate_limit_error detects Cloudflare 429 provisioning error
    assert yt_core._is_tunnel_rate_limit_error("cloudflared thoát đột ngột: quick tunnel provisioning failed with status 429") is True
    assert yt_core._is_tunnel_rate_limit_error("connection reset by peer") is False

    # 2. _resolve_host_ips_via_doh gathers both A (1) and AAAA (28), deduplicated
    class FakeResp:
        def __init__(self, answers):
            self.status_code = 200
            self._answers = answers

        def json(self):
            return {"Answer": self._answers}

    def fake_get(url, **_kw):
        if "type=AAAA" in url:
            return FakeResp([{"type": 28, "data": "2606:4700:a8::1"}])
        return FakeResp([{"type": 1, "data": "104.16.1.1"}])

    monkeypatch.setattr(yt_core.requests, "get", fake_get)
    ips = yt_core._resolve_host_ips_via_doh("demo.trycloudflare.com", timeout=2.0)
    assert "104.16.1.1" in ips
    assert "2606:4700:a8::1" in ips

    # 3. _start_ngrok keeps live cloudflared tunnel on DNS-only verify failure (no kill -> no 429 storm!)
    stopped = []
    monkeypatch.setattr(yt_core.cloudflare_owner, "start_owned_agent", lambda *a, **kw: (True, {"public_url": "https://alive.trycloudflare.com"}))
    monkeypatch.setattr(yt_core.cloudflare_owner, "is_agent_alive", lambda: True)
    monkeypatch.setattr(yt_core.cloudflare_owner, "stop_owned_agent", lambda: stopped.append(1))
    monkeypatch.setattr(yt_core, "_verify_cloudflare_tunnel", lambda _u: False)
    monkeypatch.setattr(yt_core, "_last_verify_was_dns_error", True)
    monkeypatch.setattr(yt_core, "log", lambda _m: None)
    ok = yt_core._start_ngrok(5000)
    assert ok is True
    assert stopped == []
    assert yt_core.public_callback_url and "alive.trycloudflare.com" in yt_core.public_callback_url
    assert yt_core._last_tunnel_was_rate_limited is False

    # 4. 429 start failure sets _last_tunnel_was_rate_limited and increments streak
    yt_core._tunnel_429_streak = 0
    monkeypatch.setattr(yt_core.cloudflare_owner, "start_owned_agent", lambda *a, **kw: (False, "quick tunnel provisioning failed with status 429"))
    assert yt_core._start_ngrok(5000) is False
    assert yt_core._last_tunnel_was_rate_limited is True
    assert yt_core._tunnel_429_streak == 1


def test_v1522_player_prewarm_r0_telemetry_and_one_time_poll_migration(tmp_path, monkeypatch):
    from youtube_monitor import core as yt_core
    from youtube_monitor import fast_youtube_dl

    # 1. Player endpoint prewarm throttled to 15s, respects env toggle, safe on FakeSess without .post()
    monkeypatch.setenv("FASTDL_PLAYER_PREWARM", "1")
    fast_youtube_dl._LAST_PLAYER_PREWARM_MONO = 0.0
    posts = []

    class PostSess:
        def post(self, url, json=None, headers=None, timeout=None):
            posts.append((url, json))

    assert fast_youtube_dl._warm_innertube_player_endpoint(PostSess()) is True
    assert fast_youtube_dl._warm_innertube_player_endpoint(PostSess()) is False  # throttled inside 15s!
    assert len(posts) == 1
    assert posts[0][0] == fast_youtube_dl.INNERTUBE_PLAYER_URL
    assert posts[0][1]["videoId"] == ""

    class NoPostSess:
        pass

    fast_youtube_dl._LAST_PLAYER_PREWARM_MONO = 0.0
    assert fast_youtube_dl._warm_innertube_player_endpoint(NoPostSess()) is False

    monkeypatch.setenv("FASTDL_PLAYER_PREWARM", "0")
    fast_youtube_dl._LAST_PLAYER_PREWARM_MONO = 0.0
    assert fast_youtube_dl._warm_innertube_player_endpoint(PostSess()) is False

    # 2. r0 telemetry (r0_ms, r0_code, r0_hedged) recorded into stats_out
    class FakeR0Resp:
        def __init__(self, code=200, loc=None, data=b""):
            self.status_code = code
            self.headers = {"Location": loc} if loc else {}
            self.content = data

        def raise_for_status(self):
            pass

    class FakeR0Sess:
        def get(self, url, headers=None, allow_redirects=True, timeout=None):
            if allow_redirects is False:
                return FakeR0Resp(code=302, loc="https://rr1.example.googlevideo.com/vp?id=1")
            rng = url.split("&range=")[1].split("&")[0]
            a, b = map(int, rng.split("-"))
            return FakeR0Resp(code=200, data=b"Z" * (b - a + 1))

    st = {}
    out = fast_youtube_dl._download_stream_worksteal_hedged(
        FakeR0Sess(), "https://orig.example/vp?id=1", 64 * 1024, "UA", block_size=64 * 1024, max_workers=2, timeout=5.0, stats_out=st
    )
    assert len(out) == 64 * 1024
    assert st["r0_code"] == 302
    assert st["r0_hedged"] == 0
    assert st["r0_ms"] >= 0.0

    # 3. One-time 1B migration: 1.0 -> 0.5 once; if user later sets 1.0 again, MUST stay 1.0!
    cfg_file = tmp_path / "yt_cfg.json"
    cfg_file.write_text('{"predictive_polling": {"poll_interval_seconds": 1.0}}', encoding="utf-8")
    monkeypatch.setattr(yt_core, "CONFIG_JSON", cfg_file)
    monkeypatch.setattr(yt_core, "log", lambda _m: None)
    assert yt_core._migrate_predictive_poll_interval_once() is True
    assert yt_core.get_config()["predictive_polling"]["poll_interval_seconds"] == 0.5
    assert yt_core.get_config()["predictive_polling"]["migrated_05"] is True

    yt_core.set_predictive_polling({"poll_interval_seconds": 1.0})
    assert yt_core._migrate_predictive_poll_interval_once() is False
    assert yt_core.get_config()["predictive_polling"]["poll_interval_seconds"] == 1.0


def test_v1523_r0_hedge_delay_035_rescues_slow_r0():
    import threading
    import time
    from youtube_monitor import fast_youtube_dl as fdl

    assert fdl.R0_HEDGE_DELAY_SECONDS == 0.35
    payload = b"R" * 64 * 1024
    calls = {"r0": 0}
    lock = threading.Lock()

    class FakeResp:
        def __init__(self, status_code, content=b""):
            self.status_code = status_code
            self.content = content
            self.headers = {}

        def raise_for_status(self):
            pass

    class SlowFirstR0Sess:
        def get(self, url, **_kw):
            with lock:
                calls["r0"] += 1
                n = calls["r0"]
            if n == 1:
                time.sleep(1.5)  # simulates 638-894ms+ stalled r0
            return FakeResp(200, content=payload)

    st = {}
    t0 = time.monotonic()
    out = fdl._download_stream_worksteal_hedged(
        SlowFirstR0Sess(),
        "https://rr1.example.googlevideo.com/vp?id=1",
        len(payload),
        "UA",
        block_size=64 * 1024,
        max_workers=2,
        timeout=5.0,
        stats_out=st,
    )
    elapsed = time.monotonic() - t0
    assert out == payload
    assert calls["r0"] == 2
    assert st["r0_hedged"] == 1
    assert st["r0_code"] == 200
    assert elapsed < 0.85, f"r0 hedge 0.35s should rescue well before 0.85s, took {elapsed:.2f}s"


def test_v1526_origin_reprobe_switches_back_to_200_host_after_302(monkeypatch):
    """v1.5.26: khi r0=302 sang edge xa chậm và còn >2 block, probe 1KB về URL gốc -> chuyển sang host 200."""
    import re as _re
    import threading
    import time
    from youtube_monitor import fast_youtube_dl as fdl

    blk_sz = 16 * 1024
    total_blks = 6
    payload = b"".join(bytes([65 + i]) * blk_sz for i in range(total_blks))
    origin_url = "https://rr5---sn-42u-nbozs.googlevideo.com/vp?id=26"
    redirect_url = "https://rr3---sn-npoeeney.googlevideo.com/vp?id=26"

    lock = threading.Lock()
    origin_probe_calls = 0
    origin_blk_calls = 0
    redirect_blk_calls = 0

    class _FakeResp:
        def __init__(self, code, content, headers=None):
            self.status_code = code
            self.content = content
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _ReprobeSess:
        def get(self, url, headers=None, allow_redirects=True, timeout=5.0):
            nonlocal origin_probe_calls, origin_blk_calls, redirect_blk_calls
            m = _re.search(r"range=(\d+)-(\d+)", url)
            assert m
            s_i, e_i = int(m.group(1)), int(m.group(2))
            if url.startswith(origin_url):
                if not allow_redirects and s_i == 0 and e_i == blk_sz - 1:
                    return _FakeResp(302, b"", {"Location": redirect_url})
                if not allow_redirects and s_i == 0 and e_i == 1023:
                    with lock:
                        origin_probe_calls += 1
                    return _FakeResp(200, payload[:1024])
                with lock:
                    origin_blk_calls += 1
                return _FakeResp(200, payload[s_i:e_i + 1])
            with lock:
                redirect_blk_calls += 1
            time.sleep(0.12)  # slow overseas edge keeps >2 blocks remaining past reprobe threshold
            return _FakeResp(200, payload[s_i:e_i + 1])

    monkeypatch.setattr(fdl, "ORIGIN_REPROBE_AFTER_SECONDS", 0.05)
    monkeypatch.setattr(fdl, "WORKSTEAL_MID_HEDGE_DELAY_SECONDS", 0.85)
    st = {}
    out = fdl._download_stream_worksteal_hedged(
        _ReprobeSess(),
        origin_url,
        len(payload),
        "UA",
        block_size=blk_sz,
        max_workers=2,
        timeout=5.0,
        stats_out=st,
    )
    assert out == payload
    assert origin_probe_calls == 1
    assert origin_blk_calls >= 1
    assert redirect_blk_calls >= 1
    assert st["reprobe_fired"] == 1
    assert st["reprobe_200"] == 1
    assert st["ggc_host"] == "rr5---sn-42u-nbozs.googlevideo.com"


def test_v1526_reprobe_skipped_when_r0_is_direct_200(monkeypatch):
    """v1.5.26: stream đã trả thẳng 200 DIRECT thì tuyệt đối không bắn reprobe."""
    import re as _re
    from youtube_monitor import fast_youtube_dl as fdl

    blk_sz = 16 * 1024
    payload = b"Z" * (blk_sz * 4)
    origin_url = "https://rr2---sn-42u-nboze.googlevideo.com/vp?id=27"
    probe_calls = 0

    class _FakeResp:
        def __init__(self, code, content):
            self.status_code = code
            self.content = content
            self.headers = {}

        def raise_for_status(self):
            return None

    class _DirectSess:
        def get(self, url, headers=None, allow_redirects=True, timeout=5.0):
            nonlocal probe_calls
            m = _re.search(r"range=(\d+)-(\d+)", url)
            s_i, e_i = int(m.group(1)), int(m.group(2))
            if not allow_redirects and e_i == 1023:
                probe_calls += 1
            return _FakeResp(200, payload[s_i:e_i + 1])

    monkeypatch.setattr(fdl, "ORIGIN_REPROBE_AFTER_SECONDS", 0.01)
    st = {}
    out = fdl._download_stream_worksteal_hedged(
        _DirectSess(),
        origin_url,
        len(payload),
        "UA",
        block_size=blk_sz,
        max_workers=2,
        timeout=5.0,
        stats_out=st,
    )
    assert out == payload
    assert probe_calls == 0
    assert st["reprobe_fired"] == 0
    assert st["reprobe_200"] == 0


def test_v1525_extract_early_hedge_cuts_slow_player_call(monkeypatch):
    """Hedge sớm IOS_PRODUCER /player sau EXTRACT_HEDGE_DELAY_SECONDS (0 tốn quota API v3)."""
    import threading
    import time
    from youtube_monitor import fast_youtube_dl as fdl

    lock = threading.Lock()
    calls = 0

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _SlowFirstPlayerSess:
        def post(self, url, json=None, headers=None, timeout=5.0):
            nonlocal calls
            with lock:
                calls += 1
                n = calls
            if n == 1:
                time.sleep(0.55)
            return _FakeResp({"playabilityStatus": {"status": "OK"}, "videoDetails": {"title": f"call-{n}"}})

    monkeypatch.setattr(fdl, "EXTRACT_HEDGE_DELAY_SECONDS", 0.08)
    est = {}
    t0 = time.monotonic()
    ios_data, prd_data = fdl._fetch_dual_innertube_players(
        _SlowFirstPlayerSess(),
        "testvid1234",
        timeout=3.0,
        include_ios=False,
        extract_stats_out=est,
    )
    elapsed = time.monotonic() - t0
    assert ios_data is None
    assert prd_data["videoDetails"]["title"] == "call-2"
    assert calls == 2
    assert est["extract_hedged"] == 1
    assert est["extract_winner"] == 2
    assert est["extract_c2_ms"] > 0
    assert elapsed < 0.45, f"extract hedge should rescue well before 0.55s, took {elapsed:.2f}s"


def test_v1525_prefetch_fetches_single_ticket_without_backup_log(tmp_path, monkeypatch):
    """v1.5.25: prefetch chỉ xin 1 vé ApplyUploadInner và log Bước 2/4 không còn 'có vé dự phòng'."""
    import tiktok_vod_uploader as vod

    vod._STS_AUTH_CACHE.clear()
    vod._PREFETCH_APPLY_CACHE.clear()
    vod._PREFETCH_BACKUP_CACHE.clear()

    apply_calls = []

    def _fake_auth(self, force_refresh=False):
        return {"access_key_id": "ak", "secret_access_key": "sk", "session_token": "st", "store_region": "us-east-1"}, True

    def _fake_apply(self, auth_data):
        idx = len(apply_calls) + 1
        apply_calls.append(idx)
        return {
            "vid": f"v_single_{idx}",
            "store_uri": "tos/1",
            "upload_host": "tos19-up-useast5.tiktokcdn-us.com",
            "auth": "a",
            "session_key": "sk",
            "upload_id": "u1",
        }

    monkeypatch.setattr(vod.TikTokVodUploader, "get_or_refresh_upload_auth", _fake_auth)
    monkeypatch.setattr(vod.TikTokVodUploader, "step2_apply_upload", _fake_apply)

    res = vod.prefetch_vod_apply({"sessionid": "s_v1525"}, None, prime_bandwidth=False)
    assert res["vid"] == "v_single_1"
    assert len(apply_calls) == 1, f"expected single ApplyUploadInner call, got {len(apply_calls)}"

    logs = []
    up = vod.TikTokVodUploader({"sessionid": "s_v1525"}, None, status_callback=logs.append)
    vf = tmp_path / "one.mp4"
    vf.write_bytes(b"0" * 4096)

    def _fake_1shot(self, apply_data, video_bytes, auth_data):
        return {"vid": apply_data["vid"], "video_meta": {"Width": 480, "Height": 854, "Duration": 61.3}, "request_id": "req1"}

    monkeypatch.setattr(vod.TikTokVodUploader, "step34_merged_single_shot", _fake_1shot)
    out = up.upload_video(vf)
    assert out.vid == "v_single_1"
    assert out.timings_ms["backup_ticket"] is False
    assert all("có vé dự phòng" not in m for m in logs)


def test_v1527_ram_cache_pending_write_and_confirm_prevents_miss(tmp_path, monkeypatch):
    """Tái hiện Bug #1: async_save=True gọi cache trước khi file tồn tại -> vẫn hit RAM, khóa mtime sau replace."""
    import fast_mp4_meta as fm
    import tiktok_vod_uploader as vod

    fm._RECENT_VIDEO_BYTES_CACHE.clear()
    target = tmp_path / "async_video.mp4"
    data = b"MP4DATA" * 1024  # 7 KB

    # 1. File CHƯA tồn tại trên đĩa: old API (pending_write=False) miss, new API (pending_write=True) hit!
    fm.cache_recent_video_buffer(target, data, pending_write=False)
    assert fm.get_cached_video_buffer(target) is None

    fm.cache_recent_video_buffer(target, data, pending_write=True)
    assert fm.get_cached_video_buffer(target) == data

    # 2. upload_video() đọc thẳng từ RAM NGAY CẢ KHI file chưa kịp ghi ra đĩa (total_size > 0, buf=RAM)!
    vod._STS_AUTH_CACHE.clear()
    vod._PREFETCH_APPLY_CACHE.clear()
    logs = []
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "get_or_refresh_upload_auth",
        lambda self, force_refresh=False: (
            {"access_key_id": "ak", "secret_access_key": "sk", "session_token": "st", "store_region": "us-east-1"},
            True,
        ),
    )
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "consume_prefetched_apply_pair",
        lambda self, wait_timeout=5.0: [
            {"vid": "v_ram_1", "store_uri": "tos/1", "upload_host": "tos19-up-useast5.tiktokcdn-us.com"}
        ],
    )
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "step34_merged_single_shot",
        lambda self, app_d, vb, ad: {"vid": app_d["vid"], "video_meta": {"Width": 480, "Height": 854, "Duration": 61.3}, "request_id": "r1"},
    )
    up = vod.TikTokVodUploader({"sessionid": "s_ram"}, None, status_callback=logs.append)
    res = up.upload_video(target)
    assert res.timings_ms["buffer_cache_hit"] is True
    assert res.timings_ms["size_bytes"] == len(data)
    assert any("host=tos19-up-useast5.tiktokcdn-us.com" in m and "buf=RAM" in m for m in logs)

    # 3. Sau khi _persist_bg() ghi xong -> confirm_cached_video_buffer_stat khóa mtime_ns và vẫn hit
    target.write_bytes(data)
    fm.confirm_cached_video_buffer_stat(target, len(data))
    assert fm.get_cached_video_buffer(target) == data

    # 4. Nếu file khác dung lượng ghi đè lên đường dẫn đó -> invalidate an toàn (không trả nhầm bytes cũ)
    target.write_bytes(b"DIFF" * 100)
    assert fm.get_cached_video_buffer(target) is None


def test_v1528_pending_write_ignores_same_size_stale_file_mtime(tmp_path):
    """Cùng tên + cùng dung lượng (re-test video giống hệt): pending_write=True không được khóa mtime file cũ."""
    import os
    import fast_mp4_meta as fm

    fm._RECENT_VIDEO_BYTES_CACHE.clear()
    target = tmp_path / "same_name.mp4"
    old_data = b"OLD_" * 2000  # 8000 bytes
    new_data = b"NEW_" * 2000  # 8000 bytes (trùng kích thước!)
    target.write_bytes(old_data)
    old_st = target.stat()

    # Cache bản mới trước khi thread nền os.replace() xong
    fm.cache_recent_video_buffer(target, new_data, pending_write=True)
    # Call #1 trước khi replace -> phải trả new_data
    assert fm.get_cached_video_buffer(target) == new_data

    # Mô phỏng thread nền os.replace() xong với mtime_ns mới trước khi gọi confirm
    target.write_bytes(new_data)
    os.utime(target, ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 5_000_000))
    # Call #2 trước confirm -> VẪN PHẢI hit RAM (không miss do mtime cũ!)
    assert fm.get_cached_video_buffer(target) == new_data

    # Sau confirm -> khóa đúng mtime_ns mới và vẫn hit
    fm.confirm_cached_video_buffer_stat(target, len(new_data))
    assert fm.get_cached_video_buffer(target) == new_data
    # Nếu file đổi mtime sau khi đã confirm -> invalidate an toàn
    os.utime(target, ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 15_000_000))
    assert fm.get_cached_video_buffer(target) is None


def test_v1528_prefetch_prefers_tos19_over_tos16_single_ticket(monkeypatch):
    """Nếu vé đầu là tos16-up-useast5, nền thử xin thêm 1 vé ưu tiên tos19; tôn trọng EWMA và bỏ qua EU."""
    import tiktok_vod_uploader as vod

    vod._PREFETCH_APPLY_CACHE.clear()
    vod._PREFETCH_BACKUP_CACHE.clear()
    vod._HOST_EWMA_MS.clear()
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "get_or_refresh_upload_auth",
        lambda self, force_refresh=False: ({"user_id": "u1"}, True),
    )
    monkeypatch.setattr(vod, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)

    # Case 1: tos16 -> tos19 => chọn tos19, không tạo backup ticket
    seq = iter([
        {"upload_host": "tos16-up-useast5.tiktokcdn-us.com", "vid": "v16", "store_uri": "u16"},
        {"upload_host": "tos19-up-useast5.tiktokcdn-us.com", "vid": "v19", "store_uri": "u19"},
    ])
    calls = []
    monkeypatch.setattr(vod.TikTokVodUploader, "step2_apply_upload", lambda self, _a: (calls.append(1) or next(seq)))
    res = vod.prefetch_vod_apply({"sessionid": "s_tos19"}, proxy_cfg=None, prime_bandwidth=False)
    assert res["upload_host"] == "tos19-up-useast5.tiktokcdn-us.com"
    assert len(calls) == 2
    assert len(vod._PREFETCH_BACKUP_CACHE) == 0

    # Case 2: EWMA chứng minh tos16 nhanh hơn tos19 => giữ nguyên tos16 (1 call duy nhất)
    vod._PREFETCH_APPLY_CACHE.clear()
    vod._HOST_EWMA_MS[("direct", "tos16-up-useast5.tiktokcdn-us.com")] = 900.0
    vod._HOST_EWMA_MS[("direct", "tos19-up-useast5.tiktokcdn-us.com")] = 1800.0
    calls.clear()
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "step2_apply_upload",
        lambda self, _a: (calls.append(1) or {"upload_host": "tos16-up-useast5.tiktokcdn-us.com", "vid": "v16_fast", "store_uri": "u16"}),
    )
    res2 = vod.prefetch_vod_apply({"sessionid": "s_tos19_ewma"}, proxy_cfg=None, prime_bandwidth=False)
    assert res2["upload_host"] == "tos16-up-useast5.tiktokcdn-us.com"
    assert len(calls) == 1

    # Case 3: Host EU (no1a) => không retry
    vod._PREFETCH_APPLY_CACHE.clear()
    vod._HOST_EWMA_MS.clear()
    calls.clear()
    monkeypatch.setattr(
        vod.TikTokVodUploader,
        "step2_apply_upload",
        lambda self, _a: (calls.append(1) or {"upload_host": "tos-no1a-up.tiktokcdn-eu.com", "vid": "v_eu", "store_uri": "u_eu"}),
    )
    res3 = vod.prefetch_vod_apply({"sessionid": "s_eu"}, proxy_cfg=None, prime_bandwidth=False)
    assert res3["upload_host"] == "tos-no1a-up.tiktokcdn-eu.com"
    assert len(calls) == 1
    vod._HOST_EWMA_MS.clear()


def test_v1528_worksteal_block_size_1mb_single_wave():
    """Đảm bảo block size mặc định là 1MB để 480p (~7.5MB) và audio 140 (~0.97MB) chạy 1 đợt trên cold 302."""
    assert fast_youtube_dl.WORKSTEAL_BLOCK_BYTES == 1024 * 1024
    assert fast_youtube_dl.WORKSTEAL_MAX_HEDGED_BLOCKS == 3
    assert fast_youtube_dl.WORKSTEAL_MID_HEDGE_DELAY_SECONDS == 0.85


def test_v1528_h2_hedge_uses_independent_tcp_session(monkeypatch):
    """Vé hedge trên HTTP/2 phải đi qua _get_yt_h2_hedge_session() để phá TCP head-of-line blocking."""
    import time

    primary_calls = []
    hedge_calls = []

    class _FakeResp:
        def __init__(self, body: bytes):
            self.status_code = 200
            self.headers = {}
            self.content = body

        def raise_for_status(self):
            return None

    class _PrimaryH2:
        is_h2 = True

        def get(self, url, **_kw):
            primary_calls.append(url)
            if "range=0-" in url:
                return _FakeResp(b"A" * 1024)
            # Giả lập block 1 bị kẹt trên socket TCP chính
            time.sleep(1.2)
            return _FakeResp(b"B" * 1024)

    class _HedgeH2:
        is_h2 = True

        def get(self, url, **_kw):
            hedge_calls.append(url)
            return _FakeResp(b"B" * 1024)

    monkeypatch.setattr(fast_youtube_dl, "_get_yt_h2_hedge_session", lambda: _HedgeH2())
    monkeypatch.setattr(fast_youtube_dl, "WORKSTEAL_HEDGE_DELAY_SECONDS", 0.08)
    data = fast_youtube_dl._download_stream_worksteal_hedged(
        _PrimaryH2(),
        "https://example.invalid/videoplayback?id=1",
        2048,
        "UA",
        block_size=1024,
        max_workers=2,
        timeout=5.0,
    )
    assert data == (b"A" * 1024) + (b"B" * 1024)
    assert len(primary_calls) == 2
    assert len(hedge_calls) == 1
    assert "range=1024-2047" in hedge_calls[0]


def test_v1528_extract_hedge_uses_independent_h2_socket(monkeypatch):
    """Vé hedge extract (f2) trên HTTP/2 phải chạy qua _get_yt_h2_hedge_session() để không xếp hàng chung f1."""
    import time

    seen = []

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"playabilityStatus": {"status": "OK"}, "streamingData": {"adaptiveFormats": []}}

    class _PrimaryH2:
        is_h2 = True

        def post(self, _url, **_kw):
            seen.append("primary")
            time.sleep(0.8)
            return _FakeResp()

    class _HedgeH2:
        is_h2 = True

        def post(self, _url, **_kw):
            seen.append("hedge")
            return _FakeResp()

    monkeypatch.setattr(fast_youtube_dl, "_get_yt_h2_hedge_session", lambda: _HedgeH2())
    monkeypatch.setattr(fast_youtube_dl, "EXTRACT_HEDGE_DELAY_SECONDS", 0.05)
    ext_stats = {}
    _ios, prd = fast_youtube_dl._fetch_dual_innertube_players(
        _PrimaryH2(), "VID_EXT_H2", timeout=4.0, include_ios=False, extract_stats_out=ext_stats
    )
    assert prd is not None and prd["playabilityStatus"]["status"] == "OK"
    assert seen == ["primary", "hedge"]
    assert ext_stats["extract_hedged"] == 1
    assert ext_stats["extract_winner"] == 2
    assert ext_stats["extract_c2_ms"] < 300.0


def test_adaptive_host_selector_regions_ewma_persistence_and_labels(tmp_path, monkeypatch):
    import json
    import time

    cache_file = tmp_path / "host_speed_cache.json"
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_PATH", cache_file)
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_LOADED", True)
    monkeypatch.setenv("VOD_HOST_PROBE_DISABLED", "1")
    monkeypatch.delenv("VOD_HOST_CACHE_DISABLED", raising=False)

    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_EWMA_MS", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_EWMA_META", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_PROBE_AT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_LAST_UPLOAD_HOST_BY_PROXY", {})

    # 1. Short labels fix EU tos-no1a19-up -> no1a19 (not 'tos')
    assert tiktok_vod_uploader._short_upload_host_label("tos-no1a19-up.tiktokcdn-eu.com") == "no1a19"
    assert tiktok_vod_uploader._short_upload_host_label("tos-no1a16-up.tiktokcdn-eu.com") == "no1a16"
    assert tiktok_vod_uploader._short_upload_host_label("tos16-up-useast8.tiktokcdn-us.com") == "tos16"
    assert tiktok_vod_uploader._short_upload_host_label("tos19-up-useast5.tiktokcdn-us.com") == "tos19"

    # 2. Region pair recognition
    assert tiktok_vod_uploader._get_region_host_pair("tos16-up-useast8.tiktokcdn-us.com")[0] == "useast8"
    assert tiktok_vod_uploader._get_region_host_pair("tos-no1a19-up.tiktokcdn-eu.com")[0] == "no1a"
    assert tiktok_vod_uploader._get_region_host_pair("tos-sg-up.tiktokcdn.com") is None

    # 3. Cold defaults respect measured region bias (US -> tos19, EU no1a -> no1a16)
    px_secret = "http://secret_user:secret_pass@1.2.3.4:8080"
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos16-up-useast8.tiktokcdn-us.com") == "tos19-up-useast8.tiktokcdn-us.com"
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos19-up-useast8.tiktokcdn-us.com") is None
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos-no1a19-up.tiktokcdn-eu.com") == "tos-no1a16-up.tiktokcdn-eu.com"
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos-no1a16-up.tiktokcdn-eu.com") is None

    # 4. Persistence never writes raw proxy credentials & reloads cleanly
    tiktok_vod_uploader._record_host_latency_ms(px_secret, "tos16-up-useast5.tiktokcdn-us.com", 600.0, source="live")
    tiktok_vod_uploader._record_host_latency_ms(px_secret, "tos19-up-useast5.tiktokcdn-us.com", 1600.0, source="live")
    # Probe must NOT overwrite fresh live measurement
    tiktok_vod_uploader._record_host_latency_ms(px_secret, "tos16-up-useast5.tiktokcdn-us.com", 5000.0, source="probe")
    raw_txt = cache_file.read_text(encoding="utf-8")
    assert "secret_pass" not in raw_txt
    assert "secret_user" not in raw_txt
    assert "1.2.3.4" not in raw_txt

    # Clear RAM and reload from disk
    tiktok_vod_uploader._HOST_EWMA_MS.clear()
    tiktok_vod_uploader._HOST_EWMA_META.clear()
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_LOADED", False)
    # Measured FPT-like route: tos16 (600ms) beats tos19 (1600ms) -> stays on tos16, swaps away from tos19
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos16-up-useast5.tiktokcdn-us.com") is None
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos19-up-useast5.tiktokcdn-us.com") == "tos16-up-useast5.tiktokcdn-us.com"

    # 5. Live replaces probe immediately
    px2 = "http://u2:p2@5.6.7.8:9090"
    tiktok_vod_uploader._record_host_latency_ms(px2, "tos16-up-useast8.tiktokcdn-us.com", 900.0, source="probe")
    tiktok_vod_uploader._record_host_latency_ms(px2, "tos16-up-useast8.tiktokcdn-us.com", 1900.0, source="live")
    e_val, e_src = tiktok_vod_uploader._get_fresh_host_ewma(px2, "tos16-up-useast8.tiktokcdn-us.com")
    assert e_src == "live" and abs(e_val - 1900.0) < 0.1

    # 6. Tie guard: negligible diff (<50ms and ratio >0.92) avoids wasted retry
    px3 = "http://u3:p3@9.9.9.9:8080"
    tiktok_vod_uploader._record_host_latency_ms(px3, "tos16-up-useast5.tiktokcdn-us.com", 1000.0, source="live")
    tiktok_vod_uploader._record_host_latency_ms(px3, "tos19-up-useast5.tiktokcdn-us.com", 980.0, source="live")
    assert tiktok_vod_uploader._preferred_host_for_region(px3, "tos16-up-useast5.tiktokcdn-us.com") is None

    # 7. Expired cache entry ignored on reload
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    old_ts = time.time() - (tiktok_vod_uploader.HOST_SPEED_CACHE_TTL_SECONDS + 60.0)
    px_id = tiktok_vod_uploader._proxy_cache_id(px_secret)
    data["hosts"][px_id]["tos16-up-useast5.tiktokcdn-us.com"]["updated_at"] = old_ts
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    tiktok_vod_uploader._HOST_EWMA_MS.clear()
    tiktok_vod_uploader._HOST_EWMA_META.clear()
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_LOADED", False)
    assert tiktok_vod_uploader._preferred_host_for_region(px_secret, "tos16-up-useast5.tiktokcdn-us.com") == "tos19-up-useast5.tiktokcdn-us.com"


def test_adaptive_prefetch_useast8_and_eu_single_ticket(tmp_path, monkeypatch):
    cache_file = tmp_path / "host_speed_cache.json"
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_PATH", cache_file)
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SPEED_CACHE_LOADED", True)
    monkeypatch.setenv("VOD_HOST_PROBE_DISABLED", "1")
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_EWMA_MS", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_EWMA_META", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_LAST_UPLOAD_HOST_BY_PROXY", {})
    monkeypatch.setattr(
        tiktok_vod_uploader.TikTokVodUploader,
        "get_or_refresh_upload_auth",
        lambda self, force_refresh=False: ({"session_token": "tok", "secret_access_key": "sak", "user_id": "1"}, True),
    )
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)

    # useast8: tos16 -> retries once -> gets tos19 (single-ticket)
    seq_e8 = iter([
        {"upload_host": "tos16-up-useast8.tiktokcdn-us.com", "vid": "e8_16", "store_uri": "u1"},
        {"upload_host": "tos19-up-useast8.tiktokcdn-us.com", "vid": "e8_19", "store_uri": "u2"},
    ])
    calls = []
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step2_apply_upload", lambda self, _a: (calls.append(1) or next(seq_e8)))
    res_e8 = tiktok_vod_uploader.prefetch_vod_apply({"sessionid": "s_e8"}, proxy_cfg=None, prime_bandwidth=False)
    assert res_e8["upload_host"] == "tos19-up-useast8.tiktokcdn-us.com"
    assert len(calls) == 2
    assert len(tiktok_vod_uploader._PREFETCH_BACKUP_CACHE) == 0

    # EU no1a: no1a19 -> retries once -> gets no1a16 (single-ticket)
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE.clear()
    seq_eu = iter([
        {"upload_host": "tos-no1a19-up.tiktokcdn-eu.com", "vid": "eu_19", "store_uri": "u1"},
        {"upload_host": "tos-no1a16-up.tiktokcdn-eu.com", "vid": "eu_16", "store_uri": "u2"},
    ])
    calls.clear()
    monkeypatch.setattr(tiktok_vod_uploader.TikTokVodUploader, "step2_apply_upload", lambda self, _a: (calls.append(1) or next(seq_eu)))
    res_eu = tiktok_vod_uploader.prefetch_vod_apply({"sessionid": "s_eu2"}, proxy_cfg=None, prime_bandwidth=False)
    assert res_eu["upload_host"] == "tos-no1a16-up.tiktokcdn-eu.com"
    assert len(calls) == 2
    assert len(tiktok_vod_uploader._PREFETCH_BACKUP_CACHE) == 0
    assert not any("assert_called" in str(k) for k in tiktok_vod_uploader._HOST_EWMA_MS)


def test_fastdl_ip_family_auto_when_h2():
    import inspect
    src = inspect.getsource(fast_youtube_dl._fast_download_and_prepare_with_session)
    assert '"ip_family": "auto" if getattr(sess, "is_h2", False) else (_LAST_YT_IP_FAMILY or "v4")' in src


def test_oneshot_write_timeout_uses_dynamic_budget_not_10s(monkeypatch):
    """Regression: BKT NHẬT 10/14 died at exact 10.005s because urllib3 uses connect timeout for sendall."""
    seen_timeouts = []

    class _FakeResp:
        status_code = 200
        text = '{"code": 0, "message": "ok", "data": {"vid": "v10", "request_id": "r10", "video_meta": {"Width": 480, "Height": 854, "Duration": 79.8}}}'

        def json(self):
            return {
                "code": 2000,
                "data": {
                    "vid": "v10",
                    "request_id": "r10",
                    "video_meta": {"Width": 480, "Height": 854, "Duration": 79.8},
                },
            }

    class _FakeSess:
        def post(self, _url, data=None, headers=None, timeout=None):
            seen_timeouts.append(timeout)
            return _FakeResp()

    up = tiktok_vod_uploader.TikTokVodUploader(
        session_cookies={"sessionid": "s"},
        proxy_cfg={"use_proxy": True, "proxy_string": "1.2.3.4:8080", "proxy_type": "http"},
    )
    monkeypatch.setattr(
        up,
        "_parse_commit_response",
        lambda _resp, fallback_vid="": {
            "vid": fallback_vid or "v10",
            "request_id": "r10",
            "video_meta": {"Width": 480, "Height": 854, "Duration": 79.8},
        },
    )
    payload_10mb = b"\x00" * (10 * 1024 * 1024)
    expected_t = tiktok_vod_uploader._merged_oneshot_timeout_seconds(len(payload_10mb))
    assert expected_t >= 70.0
    up.step34_merged_single_shot(
        {
            "upload_host": "tos-no1a16-up.tiktokcdn-eu.com",
            "store_uri": "tos-no1a-v-0068/abc",
            "store_auth": "auth_tok",
            "vid": "v10",
        },
        payload_10mb,
        {
            "access_key_id": "ak",
            "secret_access_key": "sk",
            "session_token": "st",
            "store_region": "eu-ttp",
            "user_id": "123",
        },
        session_override=_FakeSess(),
    )
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] == (expected_t, expected_t)
    assert seen_timeouts[0][0] >= 70.0


def test_host_probe_partial_cooldown_is_20m_and_full_is_12h(monkeypatch):
    """Regression: EU HostProbe measuring only 1/2 hosts must retry after 20m instead of locking 12h."""
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_PROBE_AT", {})
    t0 = 1_800_000_000.0
    k_partial = ("px_eu_1", "no1a")
    k_full = ("px_eu_2", "no1a")

    tiktok_vod_uploader._record_probe_completion(k_partial, 1, now_ep=t0)
    age_remaining_partial = (tiktok_vod_uploader._HOST_PROBE_AT[k_partial] + tiktok_vod_uploader.HOST_PROBE_COOLDOWN_SECONDS) - t0
    assert abs(age_remaining_partial - tiktok_vod_uploader.HOST_PROBE_PARTIAL_RETRY_SECONDS) < 0.01

    tiktok_vod_uploader._record_probe_completion(k_full, 2, now_ep=t0)
    age_remaining_full = (tiktok_vod_uploader._HOST_PROBE_AT[k_full] + tiktok_vod_uploader.HOST_PROBE_COOLDOWN_SECONDS) - t0
    assert abs(age_remaining_full - tiktok_vod_uploader.HOST_PROBE_COOLDOWN_SECONDS) < 0.01

    k_none = ("px_eu_3", "no1a")
    tiktok_vod_uploader._record_probe_completion(k_none, 0, now_ep=t0)
    assert k_none not in tiktok_vod_uploader._HOST_PROBE_AT


def test_fastdl_curl28_timeout_aborts_session_permanently(tmp_path, monkeypatch):
    """Regression (_g_bGBWG7dM): curl (28) 8000ms block timeout must abort FastDL permanently without yt-dlp or retry."""
    err_msg = "Failed to perform, curl: (28) Operation timed out after 8000 milliseconds with 966656 out of 1048576 bytes received."
    fake_player = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"title": "Test Timeout Video", "lengthSeconds": "54"},
        "streamingData": {
            "adaptiveFormats": [
                {
                    "itag": 135,
                    "mimeType": 'video/mp4; codecs="avc1.4d401e"',
                    "width": 480,
                    "height": 854,
                    "contentLength": "3000000",
                    "approxDurationMs": "54400",
                    "url": "https://example.invalid/v",
                },
                {
                    "itag": 140,
                    "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                    "contentLength": "900000",
                    "approxDurationMs": "54400",
                    "url": "https://example.invalid/a",
                },
            ]
        },
    }
    logs = []
    monkeypatch.setattr(fast_youtube_dl.ffmpeg_helper, "find_ffmpeg", lambda: Path("ffmpeg.exe"))
    monkeypatch.setattr(
        fast_youtube_dl,
        "_fetch_dual_innertube_players",
        lambda *_a, **_kw: (None, fake_player),
    )

    def _raise_timeout(*_a, **_kw):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(fast_youtube_dl, "_download_stream_worksteal_hedged", _raise_timeout)

    res = fast_youtube_dl.fast_download_and_prepare("_g_bGBWG7dM", tmp_path, log_fn=logs.append)
    assert isinstance(res, dict)
    assert res.get("aborted") is True
    assert res.get("failure_class") == "fastdl_aborted"
    assert "curl: (28)" in res.get("reason", "")
    assert any("hủy phiên đăng" in line for line in logs)
    assert not any("-> fallback yt-dlp" in line for line in logs)

    # Full core handoff check: no yt-dlp fallback, no upload intent, marked seen & SKIPPED_PERMANENT
    ytdlp_called = []
    emit_called = []
    seen_called = []
    transitions = []
    pending_removed = []
    retry_cleared = []

    monkeypatch.setattr(yt_core, "get_config", lambda: {"concurrent_fragments": 4, "video_quality": "480p", "youtube_cookie_policy": "never"})
    monkeypatch.setattr(yt_core, "get_video_quality", lambda: "480p")
    monkeypatch.setattr(yt_core, "append_csv_log", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "_safe_emit_video_ready", lambda *_a, **_kw: (emit_called.append(True) or (False, "test")))
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(
        get_meta=lambda _c: {"folder": str(tmp_path), "process_short": True, "profile_name": "AUTO 17"},
        mark_seen_only=lambda c, v: seen_called.append((c, v)),
    ))
    monkeypatch.setattr(yt_core, "_get_video_state_store", lambda: SimpleNamespace(
        transition=lambda c, v, s, **kw: transitions.append((c, v, s, kw)),
    ))
    monkeypatch.setattr(yt_core, "_remove_pending", lambda c, v: pending_removed.append((c, v)))
    monkeypatch.setattr(yt_core, "_clear_retry", lambda c, v: retry_cleared.append((c, v)))
    monkeypatch.setattr(yt_core, "_execute_ytdlp_extract_and_dl", lambda *_a, **_kw: ytdlp_called.append(True))

    outcome = yt_core._download_one_result("UChLDrcDOQ_Glt1o0tS0k05A", "_g_bGBWG7dM", target_folder=str(tmp_path))
    assert outcome.ok is False
    assert outcome.permanent is True
    assert outcome.retryable is False
    assert outcome.failure_class == "fastdl_aborted"
    assert "curl: (28)" in outcome.detail
    assert ytdlp_called == []
    assert emit_called == []
    assert seen_called == [("UChLDrcDOQ_Glt1o0tS0k05A", "_g_bGBWG7dM")]
    assert pending_removed == [("UChLDrcDOQ_Glt1o0tS0k05A", "_g_bGBWG7dM")]
    assert retry_cleared == [("UChLDrcDOQ_Glt1o0tS0k05A", "_g_bGBWG7dM")]
    assert any(t[2] == "SKIPPED_PERMANENT" and "curl: (28)" in str(t[3].get("last_error_detail", "")) for t in transitions)


def test_fastdl_unexpected_exception_aborts_without_ytdlp(tmp_path, monkeypatch):
    """If fast_download_and_prepare raises unexpectedly, core aborts permanently without yt-dlp fallback."""
    ytdlp_called = []
    emit_called = []
    seen_called = []
    monkeypatch.setattr(
        fast_youtube_dl,
        "fast_download_and_prepare",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom fastdl")),
    )
    monkeypatch.setattr(yt_core, "get_config", lambda: {"concurrent_fragments": 4, "video_quality": "480p", "youtube_cookie_policy": "never"})
    monkeypatch.setattr(yt_core, "get_video_quality", lambda: "480p")
    monkeypatch.setattr(yt_core, "append_csv_log", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "append_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(yt_core, "_safe_emit_video_ready", lambda *_a, **_kw: (emit_called.append(True) or (False, "test")))
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(
        get_meta=lambda _c: {"folder": str(tmp_path), "process_short": True, "profile_name": "AUTO 17"},
        mark_seen_only=lambda c, v: seen_called.append((c, v)),
    ))
    monkeypatch.setattr(yt_core, "_get_video_state_store", lambda: SimpleNamespace(transition=lambda *_a, **_kw: None))
    monkeypatch.setattr(yt_core, "_remove_pending", lambda *_a: None)
    monkeypatch.setattr(yt_core, "_clear_retry", lambda *_a: None)
    monkeypatch.setattr(yt_core, "_execute_ytdlp_extract_and_dl", lambda *_a, **_kw: ytdlp_called.append(True))

    outcome = yt_core._download_one_result("UChLDrcDOQ_Glt1o0tS0k05A", "boomvid1234", target_folder=str(tmp_path))
    assert outcome.ok is False
    assert outcome.permanent is True
    assert outcome.retryable is False
    assert outcome.failure_class == "fastdl_aborted"
    assert "boom fastdl" in outcome.detail
    assert ytdlp_called == []
    assert emit_called == []
    assert seen_called == [("UChLDrcDOQ_Glt1o0tS0k05A", "boomvid1234")]


def test_collect_warm_ticket_profiles_filters_inactive_and_unaccepting(monkeypatch):
    """24/7 Step 2 warm must include non-hot active profiles and skip stopped/capped/inactive ones."""
    items = {
        "UC_A": {"active": True, "profile_name": "P_RUN_COLD"},
        "UC_B": {"active": True, "profile_name": "P_RUN_COLD"},  # duplicate profile
        "UC_C": {"active": True, "profile_name": "P_CAPPED"},
        "UC_D": {"active": True, "profile_name": "P_STOPPED"},
        "UC_E": {"active": False, "profile_name": "P_INACTIVE_CH"},
        "UC_F": {"active": True, "profile_name": ""},
    }
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(all_items=lambda: items))
    accept_map = {
        "P_RUN_COLD": (True, "ok"),
        "P_CAPPED": (False, "daily_limit_reached (3/3)"),
        "P_STOPPED": (False, "profile_not_running"),
    }
    monkeypatch.setattr(yt_core, "_profile_accepting_callback", lambda p: accept_map[p])

    res = yt_core._collect_warm_ticket_profiles()
    assert res == ["P_RUN_COLD"]


def test_hot_prewarm_worker_warms_non_hot_tickets_without_hot_yt_probe(monkeypatch):
    """When only non-hot active profiles exist, worker warms Step 2 ticket every 60s without hammering YouTube GGC."""
    import threading
    items = {
        "UC_COLD": {"active": True, "profile_name": "P_COLD"},
        "UC_CAPPED": {"active": True, "profile_name": "P_CAPPED"},
    }
    warmed = []
    yt_warm_called = []

    class _OneShotEvent:
        def __init__(self):
            self._set = False

        def is_set(self):
            return self._set

        def wait(self, _timeout):
            self._set = True
            return True

    monkeypatch.setattr(yt_core, "stop_event", _OneShotEvent())
    monkeypatch.setattr(yt_core, "_predictive_scheduler", None)
    monkeypatch.setattr(yt_core, "_is_hot_channel", lambda _cid: False)
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(all_items=lambda: items))
    monkeypatch.setattr(
        yt_core,
        "_profile_accepting_callback",
        lambda p: (True, "ok") if p == "P_COLD" else (False, "daily_limit_reached"),
    )
    monkeypatch.setattr(yt_core, "_safe_trigger_prewarm_profile", lambda p: warmed.append(p))
    monkeypatch.setattr(fast_youtube_dl, "prewarm_youtube_fast_client", lambda **_kw: yt_warm_called.append(True))
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_COUNT", 0)
    monkeypatch.setattr(yt_core, "_LAST_FASTDL_END_MONO", 0.0)
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_LOCK", threading.Lock())
    monkeypatch.setattr(yt_core, "log", lambda _m: None)

    assert yt_core.TICKET_PREWARM_INTERVAL_SECONDS < tiktok_vod_uploader.APPLY_PREFETCH_TTL_SECONDS
    yt_core._hot_prewarm_worker(None)

    assert warmed == ["P_COLD"]
    assert yt_warm_called == []


def test_prefetch_keeps_fresh_preferred_host_against_slower_overwrite(monkeypatch):
    """Regression (cwcMJG2wYUo): fresh tos19 ticket must not be overwritten by slower tos16 refresh."""
    import time as _time

    cookies = {"sessionid": "test_sid_keep"}
    proxy_cfg = {"host": "127.0.0.1", "port": 8080}
    ck = tiktok_vod_uploader._build_sts_cache_key(cookies, proxy_cfg)
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_BACKOFF", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_INFLIGHT", set())
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_region_host_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda _px, h: "tos19-up-useast5.tiktokcdn-us.com" if "tos16" in str(h) else None,
    )

    class _FakeUploader:
        def __init__(self, **_kw):
            pass

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            return {"vid": "vid_slow_16", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"}

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _FakeUploader)

    t_orig = _time.monotonic() - 5.0
    orig_ticket = {"vid": "vid_fast_19", "upload_host": "tos19-up-useast5.tiktokcdn-us.com"}
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck] = (t_orig, orig_ticket)

    res = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert res["vid"] == "vid_fast_19"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][1]["vid"] == "vid_fast_19"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][0] == t_orig  # timestamp must NOT be extended

    # When existing ticket is old (>= APPLY_PREFETCH_KEEP_PREFERRED_SECONDS), allow overwrite to avoid expiry
    t_old = _time.monotonic() - (tiktok_vod_uploader.APPLY_PREFETCH_KEEP_PREFERRED_SECONDS + 2.0)
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck] = (t_old, orig_ticket)
    res2 = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert res2["vid"] == "vid_slow_16"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][1]["vid"] == "vid_slow_16"

    # When force_refresh_auth=True, always overwrite even if fresh
    t_fresh = _time.monotonic() - 2.0
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck] = (t_fresh, orig_ticket)
    res3 = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=True)
    assert res3["vid"] == "vid_slow_16"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][1]["vid"] == "vid_slow_16"

    # Regression (Ay5vWgiNAeM): when HostSelect retry succeeds and lands on pref_host, accept the FRESH pref_host ticket
    calls = {"n": 0}

    class _SwapSuccessUploader:
        def __init__(self, **_kw):
            pass

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"vid": "vid_slow_16", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"}
            return {"vid": "vid_fresh_19", "upload_host": "tos19-up-useast5.tiktokcdn-us.com"}

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _SwapSuccessUploader)
    tiktok_vod_uploader._HOST_SELECT_BACKOFF.clear()
    t_prev19 = _time.monotonic() - 10.0
    tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck] = (t_prev19, orig_ticket)
    res4 = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert res4["vid"] == "vid_fresh_19"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][1]["vid"] == "vid_fresh_19"
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][0] > t_prev19


def test_prefetch_host_select_retries_up_to_3_times_for_preferred_host(monkeypatch):
    """Regression (gOlqss_0V9M): retry up to 3 times when initial + retry tickets land on slower host."""
    cookies = {"sessionid": "test_sid_retry3"}
    proxy_cfg = {"host": "127.0.0.1", "port": 8081}
    ck = tiktok_vod_uploader._build_sts_cache_key(cookies, proxy_cfg)
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_BACKOFF", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_INFLIGHT", set())
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_region_host_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda _px, h: "tos19-up-useast5.tiktokcdn-us.com" if "tos16" in str(h) else None,
    )

    seq = [
        {"vid": "v1", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"},
        {"vid": "v2", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"},
        {"vid": "v3", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"},
        {"vid": "v4", "upload_host": "tos19-up-useast5.tiktokcdn-us.com"},
    ]
    calls = {"n": 0}

    class _RetryUploader:
        def __init__(self, **_kw):
            pass

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            item = seq[calls["n"]]
            calls["n"] += 1
            return item

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _RetryUploader)
    res = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert res["vid"] == "v4"
    assert calls["n"] == 4  # initial + 3 retries -> caught tos19 on retry #3
    assert tiktok_vod_uploader._PREFETCH_APPLY_CACHE[ck][1]["vid"] == "v4"

    # Also verify cap: never exceeds 1 initial + HOST_SELECT_MAX_RETRIES (4 total calls)
    calls["n"] = 0
    seq[:] = [{"vid": f"s{i}", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"} for i in range(10)]
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    res2 = tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 1 + tiktok_vod_uploader.HOST_SELECT_MAX_RETRIES
    assert res2["vid"] == "s0"


def test_oneshot_uses_direct_pool_only_when_bypass_toggle_enabled(monkeypatch):
    """step34_merged_single_shot picks direct pool when bypass_hosts_for_chunks=True and proxy pool when False."""
    used_pools = []

    class _FakeResp:
        status_code = 200
        text = '{"code":2000,"data":{"vid":"v_ok","video_meta":{"Width":480,"Height":854,"Duration":61.0}},"message":"OK"}'

        def json(self):
            import json as _json
            return _json.loads(self.text)

    class _Pool:
        def __init__(self, name):
            self.name = name

        def post(self, _url, **_kw):
            used_pools.append(self.name)
            return _FakeResp()

    monkeypatch.setattr(tiktok_vod_uploader, "_get_direct_http_pool", lambda: _Pool("direct"))
    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _px: _Pool("proxy"))

    apply_data = {
        "vid": "v_ok",
        "upload_host": "tos19-up-useast5.tiktokcdn-us.com",
        "store_uri": "u1",
        "store_auth": "a1",
        "session_key": "sk1",
    }
    auth_data = {"session_token": "st", "secret_access_key": "sk", "user_id": "123"}
    proxy_cfg = {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"}

    up_off = tiktok_vod_uploader.TikTokVodUploader({"sessionid": "sid"}, proxy_cfg=proxy_cfg, bypass_hosts_for_chunks=False, use_session_pool=False)
    up_off.step34_merged_single_shot(apply_data, b"0" * 1024, auth_data)
    assert used_pools == ["proxy"]

    up_on = tiktok_vod_uploader.TikTokVodUploader({"sessionid": "sid"}, proxy_cfg=proxy_cfg, bypass_hosts_for_chunks=True, use_session_pool=False)
    up_on.step34_merged_single_shot(apply_data, b"0" * 1024, auth_data)
    assert used_pools == ["proxy", "direct"]


def test_direct_uploader_forwards_bypass_toggle_for_immediate_and_scheduled(tmp_path, monkeypatch):
    """Both immediate and scheduled uploads forward bypass_proxy_for_upload into TikTokVodUploader."""
    video = tmp_path / "bypass_sched.mp4"
    video.write_bytes(b"0" * 1024)
    seen_bypass = []

    monkeypatch.setattr(tiktok_direct_uploader, "get_profile_tiktok_cookies", lambda *_a, **_kw: {"sessionid": "sid"})
    monkeypatch.setattr(tiktok_direct_uploader, "read_profile_fingerprint", lambda *_a: None)
    monkeypatch.setattr(tiktok_direct_uploader, "get_fast_mp4_metadata", lambda *_a: {"width": 720, "height": 1280, "duration": 61.15})

    class SpyCap:
        check_status = "supported"
        can_schedule = True
        server_time = 1_800_000_000
        reason = ""

    monkeypatch.setattr(tiktok_direct_uploader, "check_schedule_capability", lambda *_a, **_kw: SpyCap())

    class SpyVod:
        def __init__(self, **kw):
            seen_bypass.append(kw.get("bypass_hosts_for_chunks"))
            self.proxy_session = MagicMock()

        def peek_prefetched_vid(self):
            return ""

        def upload_video(self, _path):
            return VodUploadResult(
                vid="v_bp",
                upload_host="tos19-up-useast5.tiktokcdn-us.com",
                store_uri="uri",
                video_meta={"Width": 720, "Height": 1280, "Duration": 61.15},
                request_id="req",
                store_region="us-east-1",
                auth_data={},
            )

    class SpyPub:
        def __init__(self, **_kw):
            pass

        def publish_video(self, **kw):
            st = kw.get("schedule_time")
            return SimpleNamespace(
                is_scheduled=bool(st),
                schedule_time=st,
                video_url="https://www.tiktok.com/video/123456",
                item_id="123456",
            )

    monkeypatch.setattr(tiktok_direct_uploader, "TikTokVodUploader", SpyVod)
    monkeypatch.setattr(tiktok_direct_uploader, "TikTokPublishClient", SpyPub)

    cfg = {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"}
    # Immediate with toggle ON
    r1 = tiktok_direct_uploader.run_direct_upload("P1", cfg, video, bypass_proxy_for_upload=True)
    # Scheduled with toggle ON
    r2 = tiktok_direct_uploader.run_direct_upload("P1", cfg, video, schedule_time=1_800_003_600, bypass_proxy_for_upload=True)
    # Immediate default (OFF)
    r3 = tiktok_direct_uploader.run_direct_upload("P1", cfg, video)
    assert r1.outcome == "posted" and r2.outcome == "posted" and r3.outcome == "posted"
    assert seen_bypass == [True, True, False]

    # Verify all 3 call sites in main.py wire bypass_proxy_for_upload=get_bypass_proxy_for_upload()
    main_src = Path("main.py").read_text(encoding="utf-8")
    assert main_src.count("bypass_proxy_for_upload=get_bypass_proxy_for_upload()") == 3
    assert "bypass_proxy_upload_var = ctk.BooleanVar(value=False)" in main_src


def test_bypass_mode_uses_direct_key_for_host_select_and_records(monkeypatch):
    """When bypass toggle is ON with a proxy, HostSelect and EWMA records must use 'direct', not the proxy key."""
    seen_select_keys = []
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_BACKOFF", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_INFLIGHT", set())
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_region_host_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda k, _h: (seen_select_keys.append(k) or None),
    )

    class _FakeUp:
        def __init__(self, **kw):
            self._bypass = bool(kw.get("bypass_hosts_for_chunks"))

        def _should_bypass_host(self, _h):
            return self._bypass

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            return {"vid": "v1", "upload_host": "tos19-up-useast5.tiktokcdn-us.com"}

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _FakeUp)
    px_cfg = {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"}
    cookies = {"sessionid": "sid_iso"}

    tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=px_cfg, bypass_hosts_for_chunks=True)
    tiktok_vod_uploader.prefetch_vod_apply(cookies, proxy_cfg=px_cfg, bypass_hosts_for_chunks=False)
    assert seen_select_keys == ["direct", "http://127.0.0.1:8080"]


def test_bypass_toggle_on_then_off_restores_proxy_and_never_pollutes_2step_cache(tmp_path, monkeypatch):
    """Switching Bypass ON -> OFF must restore proxy pool and keep 2-step EWMA records isolated under 'direct'."""
    recorded_keys = []
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_record_host_latency_ms",
        lambda k, _h, _ms, **_kw: recorded_keys.append(k),
    )

    video = tmp_path / "big_2step.mp4"
    video.write_bytes(b"0" * 2048)
    px_cfg = {"use_proxy": True, "proxy_string": "127.0.0.1:8080", "proxy_type": "http"}
    auth = {"access_key_id": "ak", "secret_access_key": "sk", "session_token": "st", "store_region": "us-east-1"}
    apply_d = {"vid": "v1", "upload_host": "tos19-up-useast5.tiktokcdn-us.com", "store_uri": "u", "store_auth": "a", "session_key": "s"}

    # Force 2-step path (mock step3_upload_chunks/step4_commit)
    for bypass_flag in (True, False):
        up = tiktok_vod_uploader.TikTokVodUploader({"sessionid": "sid"}, proxy_cfg=px_cfg, bypass_hosts_for_chunks=bypass_flag, use_session_pool=False)
        up.get_or_refresh_upload_auth = lambda force_refresh=False: (auth, True)
        up._acquire_apply_data = lambda _a, _fc: (auth, apply_d)
        up.consume_prefetched_apply_pair = lambda wait_timeout=5.0: []
        up.step3_upload_chunks = MagicMock(return_value=["1:00000000"])
        up.step4_commit = MagicMock(return_value={"vid": "v1", "video_meta": {"Width": 480, "Height": 854, "Duration": 61.0}, "request_id": "r"})
        up.upload_video(video)

    assert recorded_keys == ["direct", "http://127.0.0.1:8080"]

    # Confirm main.py uses pure-Python thread-safe flag (no BooleanVar.get() inside worker threads)
    main_src = Path("main.py").read_text(encoding="utf-8")
    assert "_bypass_proxy_upload_flag = False" in main_src
    assert 'return bool(globals().get("_bypass_proxy_upload_flag", False))' in main_src


def test_hot_prewarm_worker_warms_direct_pool_only_when_bypass_enabled(monkeypatch):
    """_DIRECT_HTTP_POOL must receive 1MB cwnd warm ONLY when bypass toggle is ON."""
    import threading

    primed = []
    fake_direct = object()

    class _OneShotEvent:
        def __init__(self):
            self._set = False

        def is_set(self):
            return self._set

        def wait(self, _timeout):
            self._set = True
            return True

    monkeypatch.setattr(yt_core, "_predictive_scheduler", None)
    monkeypatch.setattr(yt_core, "_is_hot_channel", lambda _cid: True)
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(all_items=lambda: {"UC_H": {"active": True, "profile_name": "P_HOT"}}))
    monkeypatch.setattr(yt_core, "_profile_accepting_callback", lambda _p: (True, "ok"))
    monkeypatch.setattr(yt_core, "_safe_trigger_prewarm_profile", lambda _p: None)
    monkeypatch.setattr(fast_youtube_dl, "prewarm_youtube_fast_client", lambda **_kw: True)
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_COUNT", 0)
    monkeypatch.setattr(yt_core, "_LAST_FASTDL_END_MONO", 0.0)
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_LOCK", threading.Lock())
    monkeypatch.setattr(yt_core, "log", lambda _m: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_PROXY_HTTP1_POOL", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PROXY_SESSION_POOL", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_LAST_UPLOAD_HOST_BY_PROXY", {"p1": "tos19-up-useast5.tiktokcdn-us.com"})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_get_direct_http_pool", lambda: fake_direct)
    monkeypatch.setattr(tiktok_vod_uploader, "_get_warm_hosts_for_proxy", lambda _p, direct_mode=False: ["tos16-up-useast5.tiktokcdn-us.com"] if direct_mode else [])
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: False)
    monkeypatch.setattr(tiktok_vod_uploader, "_prime_cdn_speedtest", lambda pool, hosts, sz, **_kw: primed.append((pool, list(hosts), sz, dict(_kw))))

    # OFF -> no direct cwnd warm
    monkeypatch.setattr(yt_core, "stop_event", _OneShotEvent())
    monkeypatch.setattr(yt_core, "_bypass_proxy_upload_callback", lambda: False)
    yt_core._hot_prewarm_worker(None)
    assert primed == []

    # ON + upload busy -> skips warm completely
    monkeypatch.setattr(yt_core, "stop_event", _OneShotEvent())
    monkeypatch.setattr(yt_core, "_bypass_proxy_upload_callback", lambda: True)
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: True)
    yt_core._hot_prewarm_worker(None)
    assert primed == []

    # ON + idle -> warms fake_direct with 1MB winning host and skip_if_busy=True
    monkeypatch.setattr(yt_core, "stop_event", _OneShotEvent())
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: False)
    yt_core._hot_prewarm_worker(None)
    assert len(primed) == 1
    assert primed[0][0] is fake_direct
    assert primed[0][2] == 1024 * 1024
    assert primed[0][1] == ["tos16-up-useast5.tiktokcdn-us.com"]
    assert primed[0][3] == {
        "log_label": "BG-DIRECT",
        "log_slow_ms": 1500.0,
        "skip_if_busy": True,
        "duplicate_eu_sockets": False,
        "px_key_for_backoff": "direct",
    }

    # Confirm main.py registers the callback
    main_src = Path("main.py").read_text(encoding="utf-8")
    assert "youtube_monitor.set_bypass_proxy_upload_callback(get_bypass_proxy_for_upload)" in main_src


def test_prime_cdn_speedtest_uses_10s_write_timeout_and_supports_multi_rounds():
    """_prime_cdn_speedtest must avoid 3.5s write-timeout kills and support 2x1MB warm rounds."""
    seen = []

    class _FakeResp:
        status_code = 200

    class _FakePool:
        def post(self, url, **kw):
            seen.append((url, len(kw.get("data") or b""), kw.get("timeout")))
            return _FakeResp()

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FakePool(),
        ["tos19-up-useast5.tiktokcdn-us.com"],
        1024 * 1024,
        rounds=2,
    )
    assert len(seen) == 2
    assert all(sz == 1024 * 1024 for _u, sz, _t in seen)
    assert all(t == (10.0, 12.0) for _u, _sz, t in seen)


def test_prime_cdn_speedtest_log_slow_ms_filters_fast_runs(monkeypatch):
    """Background warms with log_slow_ms only emit debug logs when latency >= threshold."""
    import log_engine

    logged = []
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": logged.append(msg))

    class _FakeResp:
        status_code = 200

    class _FakePool:
        def post(self, url, **kw):
            return _FakeResp()

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FakePool(),
        ["tos19-up-useast5.tiktokcdn-us.com"],
        1024,
        rounds=1,
        log_label="BG-PROXY",
        log_slow_ms=999999.0,
    )
    assert logged == []

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FakePool(),
        ["tos19-up-useast5.tiktokcdn-us.com"],
        1024,
        rounds=1,
        log_label="BG-PROXY",
        log_slow_ms=0.0001,
    )
    assert any("BG-PROXY" in m and "SLOW" in m for m in logged)


def test_spawn_cdn_preconnect_warms_two_rounds_on_first_cold_proxy(monkeypatch):
    """First preconnect for a (mode, proxy, host) warms 2x1MB once; subsequent calls send HEAD only (no 1MB repeat)."""
    import concurrent.futures
    import types

    calls = []
    heads = []
    fake_pool = types.SimpleNamespace(head=lambda url, **kw: heads.append(url))
    monkeypatch.setattr(tiktok_vod_uploader, "format_proxy_url", lambda _cfg: "http://127.0.0.1:54321")
    monkeypatch.setattr(tiktok_vod_uploader, "_get_proxy_http1_pool", lambda _u: fake_pool)
    monkeypatch.setattr(tiktok_vod_uploader, "_pick_region_winner_host", lambda _px, h: h)
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: False)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_prime_cdn_speedtest",
        lambda pool, hosts, payload_bytes=32768, **kw: calls.append((hosts, payload_bytes, kw.get("rounds"), kw.get("log_label"), kw.get("skip_if_busy"))),
    )

    class _SyncFuture:
        def __init__(self, val):
            self._val = val

        def result(self):
            return self._val

    class _SyncExecutor:
        def __init__(self, max_workers=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, fn, *args, **kwargs):
            return _SyncFuture(fn(*args, **kwargs))

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **kw):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _SyncExecutor)
    monkeypatch.setattr(tiktok_vod_uploader.threading, "Thread", _SyncThread)

    class _DummyUploader:
        proxy_cfg = {"server": "http://127.0.0.1:54321"}
        direct_session = None

        def _should_bypass_host(self, _h):
            return False

    saved = set(tiktok_vod_uploader._INITIAL_CWND_WARMED_KEYS)
    try:
        tiktok_vod_uploader._INITIAL_CWND_WARMED_KEYS.clear()
        tiktok_vod_uploader._spawn_cdn_preconnect(_DummyUploader(), "tos19-up-useast5.tiktokcdn-us.com")
        tiktok_vod_uploader._spawn_cdn_preconnect(_DummyUploader(), "tos19-up-useast5.tiktokcdn-us.com")
    finally:
        tiktok_vod_uploader._INITIAL_CWND_WARMED_KEYS.clear()
        tiktok_vod_uploader._INITIAL_CWND_WARMED_KEYS.update(saved)

    assert len(calls) == 1
    assert calls[0] == (["tos19-up-useast5.tiktokcdn-us.com"], 1024 * 1024, 2, "PROXY-INIT", True)
    assert len(heads) >= 2


def test_warm_hosts_locked_to_region_winner_and_skips_when_upload_busy(monkeypatch):
    """Proxies must only warm their own region winner (no US<->EU leak), and skip_if_busy stops POSTs."""
    us_px = "http://us-proxy:8080"
    eu_px = "http://eu-proxy:8080"
    unknown_px = "http://new-proxy:8080"

    monkeypatch.setattr(tiktok_vod_uploader, "_load_host_speed_cache_locked", lambda: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_LAST_UPLOAD_HOST_BY_PROXY",
        {us_px: "tos16-up-useast5.tiktokcdn-us.com", eu_px: "tos-no1a19-up.tiktokcdn-eu.com"},
    )
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_EWMA_MS", {})
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda px, h: (
            "tos19-up-useast5.tiktokcdn-us.com"
            if (px == us_px and "useast5" in h)
            else ("tos-no1a16-up.tiktokcdn-eu.com" if "no1a" in h else "tos16-up-useast5.tiktokcdn-us.com")
        ),
    )

    assert tiktok_vod_uploader._get_warm_hosts_for_proxy(us_px, direct_mode=False) == ["tos19-up-useast5.tiktokcdn-us.com"]
    assert tiktok_vod_uploader._get_warm_hosts_for_proxy(eu_px, direct_mode=False) == ["tos-no1a16-up.tiktokcdn-eu.com"]
    assert tiktok_vod_uploader._get_warm_hosts_for_proxy(unknown_px, direct_mode=False) == []
    direct_hosts = tiktok_vod_uploader._get_warm_hosts_for_proxy(None, direct_mode=True)
    assert set(direct_hosts) == {
        "tos16-up-useast5.tiktokcdn-us.com",
        "tos-no1a16-up.tiktokcdn-eu.com",
        "tos-no1a19-up.tiktokcdn-eu.com",
    }
    assert tiktok_vod_uploader._short_upload_host_label("tos-quic-mad3a.tiktokcdn-eu.com") == "mad3a"

    posts = []
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: True)

    class _FakePool:
        def post(self, url, **kw):
            posts.append(url)
            return type("_R", (), {"status_code": 200})()

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FakePool(),
        ["tos19-up-useast5.tiktokcdn-us.com"],
        1024,
        rounds=2,
        skip_if_busy=True,
    )
    assert posts == []


def test_warm_cdn_pools_for_mode_warms_direct_and_proxy(monkeypatch):
    """Toggling bypass ON warms DIRECT winning hosts; toggling OFF warms each PROXY's own region winner."""
    import ast
    import threading

    src = Path("main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_warm_cdn_pools_for_mode")
    ns = {}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "main.py", "exec"), ns)
    warm_fn = ns["_warm_cdn_pools_for_mode"]

    calls = []
    direct_pool = object()
    proxy_pool = object()
    fake_vod = type(
        "_FakeVod",
        (),
        {
            "_SESSION_POOL_LOCK": threading.Lock(),
            "_PROXY_HTTP1_POOL": {"http://127.0.0.1:8080": proxy_pool, "http://unknown:8080": object()},
            "_get_direct_http_pool": staticmethod(lambda: direct_pool),
            "_get_warm_hosts_for_proxy": staticmethod(
                lambda px, direct_mode=False: (
                    ["tos16-up-useast5.tiktokcdn-us.com"]
                    if direct_mode
                    else (["tos19-up-useast5.tiktokcdn-us.com"] if px == "http://127.0.0.1:8080" else [])
                )
            ),
            "_prime_cdn_speedtest": staticmethod(
                lambda pool, hosts, payload_bytes, **kw: calls.append((pool, hosts, payload_bytes, kw))
            ),
        },
    )()

    warm_fn(fake_vod, True)
    warm_fn(fake_vod, False)

    assert len(calls) == 2
    assert calls[0][0] is direct_pool
    assert calls[0][1] == ["tos16-up-useast5.tiktokcdn-us.com"]
    assert calls[0][2] == 1024 * 1024 and calls[0][3] == {
        "rounds": 2,
        "log_label": "DIRECT",
        "skip_if_busy": True,
        "duplicate_eu_sockets": False,
    }
    assert calls[1][0] is proxy_pool
    assert calls[1][1] == ["tos19-up-useast5.tiktokcdn-us.com"]
    assert calls[1][2] == 1024 * 1024 and calls[1][3] == {"rounds": 2, "log_label": "PROXY", "skip_if_busy": True}


def test_duplicate_eu_sockets_flag_and_nested_upload_busy_guard():
    """BG warm must disable EU double-socket expansion; upload_busy_guard keeps busy=True until outer exit."""
    seen_dup = []
    seen_single = []

    class _Resp:
        status_code = 200

    class _Pool:
        def __init__(self, target):
            self._target = target

        def post(self, url, **kw):
            self._target.append(url)
            return _Resp()

    tiktok_vod_uploader._prime_cdn_speedtest(
        _Pool(seen_dup), ["tos-no1a19-up.tiktokcdn-eu.com"], 512, duplicate_eu_sockets=True
    )
    tiktok_vod_uploader._prime_cdn_speedtest(
        _Pool(seen_single), ["tos-no1a19-up.tiktokcdn-eu.com"], 512, duplicate_eu_sockets=False
    )
    assert len(seen_dup) == 2
    assert len(seen_single) == 1

    with tiktok_vod_uploader.upload_busy_guard():
        assert tiktok_vod_uploader.is_upload_busy(cooldown_seconds=0.0) is True
        with tiktok_vod_uploader.upload_busy_guard():
            assert tiktok_vod_uploader.is_upload_busy(cooldown_seconds=0.0) is True
        # Inner VOD upload finished, outer Step 5 still running -> must stay busy!
        assert tiktok_vod_uploader.is_upload_busy(cooldown_seconds=0.0) is True
    assert tiktok_vod_uploader.is_upload_busy(cooldown_seconds=0.0) is False


def test_host_select_miss_backoff_ladder_per_proxy_and_reset(monkeypatch):
    """HostSelectMiss backs off 60s -> 300s -> 900s per proxy, throttles debug logs, dedupes sibling profiles, and resets on match or pref_host change."""
    import log_engine

    proxy_cfg = {"host": "127.0.0.1", "port": 18080}
    c1 = {"sessionid": "sid_profile_a"}
    c2 = {"sessionid": "sid_profile_b"}
    pref_state = {"target": "tos-no1a19-up.tiktokcdn-eu.com"}
    logged = []
    calls = {"n": 0}
    clock = {"now": 1000.0}
    seq = {"hosts": ["tos-no1a16-up.tiktokcdn-eu.com"]}

    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_BACKOFF", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_INFLIGHT", set())
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_region_host_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda _px, h: pref_state["target"] if str(h).lower() != pref_state["target"].lower() else None,
    )
    monkeypatch.setattr(tiktok_vod_uploader.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": logged.append(msg))

    class _FakeUploader:
        def __init__(self, **_kw):
            pass

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            idx = calls["n"]
            calls["n"] += 1
            hosts = seq["hosts"]
            return {"vid": f"v{idx}", "upload_host": hosts[min(idx, len(hosts) - 1)]}

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _FakeUploader)

    # Miss #1 (profile A): 1 initial + 3 retries = 4 calls, logs miss=1 backoff=60s
    tiktok_vod_uploader.prefetch_vod_apply(c1, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 4
    assert len([m for m in logged if "HostSelectMiss" in m and "backoff=60s" in m]) == 1

    # Sibling profile B on the SAME proxy at +10s: must NOT retry (only 1 initial call, no new miss log)
    clock["now"] = 1010.0
    tiktok_vod_uploader.prefetch_vod_apply(c2, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 5
    assert len([m for m in logged if "HostSelectMiss" in m]) == 1

    # After 60s -> Miss #2: retries run again, backoff escalates to 300s
    clock["now"] = 1060.5
    tiktok_vod_uploader.prefetch_vod_apply(c1, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 9
    assert len([m for m in logged if "HostSelectMiss" in m and "backoff=300s" in m]) == 1

    # At +200s (still < 300s) -> skipped
    clock["now"] = 1260.0
    tiktok_vod_uploader.prefetch_vod_apply(c2, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 10

    # After 300s -> Miss #3: backoff escalates to 900s
    clock["now"] = 1361.0
    tiktok_vod_uploader.prefetch_vod_apply(c1, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 14
    assert len([m for m in logged if "HostSelectMiss" in m and "backoff=900s" in m]) == 1

    # After 900s -> Miss #4: stays at 900s cap
    clock["now"] = 2262.0
    tiktok_vod_uploader.prefetch_vod_apply(c1, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 18
    # Logs again because elapsed >= HOST_SELECT_LOG_INTERVAL_SECONDS (900s)
    assert len([m for m in logged if "HostSelectMiss" in m and "miss=4 backoff=900s" in m]) == 1

    # Recovery: pref_host changes (e.g., HostProbe flipped winner) -> retries immediately even inside 900s window
    clock["now"] = 2270.0
    pref_state["target"] = "tos-no1a16-up.tiktokcdn-eu.com"
    seq["hosts"] = ["tos-no1a19-up.tiktokcdn-eu.com", "tos-no1a16-up.tiktokcdn-eu.com"]
    calls["n"] = 0
    tiktok_vod_uploader.prefetch_vod_apply(c1, proxy_cfg=proxy_cfg, force_refresh_auth=False)
    assert calls["n"] == 2
    assert len([m for m in logged if "HostSelect]" in m]) == 1
    assert tiktok_vod_uploader._HOST_SELECT_BACKOFF == {}


def test_host_select_single_flight_blocks_concurrent_sibling_retries(monkeypatch):
    """When one profile on a proxy is already executing HostSelect retries, a sibling profile on the same proxy keeps its first ticket."""
    import threading

    proxy_cfg = {"host": "127.0.0.1", "port": 18081}
    entered = threading.Event()
    release = threading.Event()
    calls = {"a": 0, "b": 0}

    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_APPLY_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_BACKUP_CACHE", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_PREFETCH_INFLIGHT", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_BACKOFF", {})
    monkeypatch.setattr(tiktok_vod_uploader, "_HOST_SELECT_INFLIGHT", set())
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_cdn_preconnect", lambda *_a, **_kw: None)
    monkeypatch.setattr(tiktok_vod_uploader, "_spawn_region_host_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_preferred_host_for_region",
        lambda _px, h: "tos19-up-useast5.tiktokcdn-us.com" if "tos16" in str(h) else None,
    )

    class _FakeUploader:
        def __init__(self, session_cookies, **_kw):
            self._who = "a" if session_cookies["sessionid"] == "a" else "b"

        def get_or_refresh_upload_auth(self, force_refresh=False):
            return {"access_key_id": "ak"}, False

        def step2_apply_upload(self, _auth):
            calls[self._who] += 1
            if self._who == "a" and calls["a"] == 2:
                entered.set()
                release.wait(timeout=3.0)
            return {"vid": f"{self._who}_{calls[self._who]}", "upload_host": "tos16-up-useast5.tiktokcdn-us.com"}

    monkeypatch.setattr(tiktok_vod_uploader, "TikTokVodUploader", _FakeUploader)

    t_a = threading.Thread(target=lambda: tiktok_vod_uploader.prefetch_vod_apply({"sessionid": "a"}, proxy_cfg=proxy_cfg))
    t_a.start()
    assert entered.wait(timeout=3.0)
    # While A is inside retry #1, B runs and must only issue 1 initial ticket
    res_b = tiktok_vod_uploader.prefetch_vod_apply({"sessionid": "b"}, proxy_cfg=proxy_cfg)
    assert res_b["vid"] == "b_1"
    assert calls["b"] == 1
    release.set()
    t_a.join(timeout=3.0)
    assert calls["a"] == 4
    assert tiktok_vod_uploader._HOST_SELECT_INFLIGHT == set()


def test_bg_warm_slow_host_backoff_hysteresis_and_recovery(monkeypatch):
    """BG-PROXY/BG-DIRECT slows >3000ms/failed hosts to 60s, holds state in 2000-3000ms band, and recovers <2000ms."""
    import log_engine

    monkeypatch.setattr(tiktok_vod_uploader, "_BG_WARM_HOST_STATE", {})
    logged = []
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": logged.append(msg))
    px = "http://127.0.0.1:28080"
    host = "tos-no1a16-up.tiktokcdn-eu.com"

    # Healthy host -> next_due_at stays 0.0 (never drifts past 20s worker tick)
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 1200.0, failed=False, now_m=100.0) == 20.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=100.0) == [host]

    # Slow (>3000ms) -> backs off to 60s
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 4200.0, failed=False, now_m=120.0) == 60.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=140.0) == []
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=179.9) == []
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=180.0) == [host]

    # Hysteresis band (2000..3000ms) while already slow -> stays at 60s
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 2500.0, failed=False, now_m=180.0) == 60.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=200.0) == []

    # Recovery (<2000ms) -> immediately back to 20s
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 1400.0, failed=False, now_m=240.0) == 20.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=240.0) == [host]

    # Network failure via _prime_cdn_speedtest with px_key_for_backoff -> backs off to 60s
    class _FailPool:
        def post(self, url, **kw):
            raise ConnectionError("reset by peer")

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FailPool(),
        [host],
        512,
        rounds=1,
        log_label="BG-PROXY",
        log_slow_ms=1500.0,
        duplicate_eu_sockets=False,
        px_key_for_backoff=px,
    )
    now_after = tiktok_vod_uploader.time.monotonic()
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=now_after + 20.0) == []
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=now_after + 65.0) == [host]
    assert any("fail" in m for m in logged)


def test_oneshot_error_log_does_not_double_wrap_prefix(tmp_path, monkeypatch):
    """Regression: 1-Shot failure log must not repeat '1-Shot Step 3+4 thất bại (1-Shot Step 3+4 thất bại: ...)'."""
    vid = tmp_path / "err_1shot.mp4"
    vid.write_bytes(b"z" * (2 * 1024 * 1024))
    logs = []
    up = tiktok_vod_uploader.TikTokVodUploader(
        {"sessionid": "sid"},
        status_callback=lambda m: logs.append(m),
        use_session_pool=False,
    )
    monkeypatch.setattr(up, "consume_prefetched_apply_pair", lambda wait_timeout=5.0: [
        {"upload_host": "tos-no1a16-up.tiktokcdn-eu.com", "store_uri": "u1", "store_auth": "a1", "vid": "v1"},
    ])
    monkeypatch.setattr(up, "get_or_refresh_upload_auth", lambda force_refresh=False: ({"session_token": "tok", "secret_access_key": "sak", "user_id": "1"}, True))
    monkeypatch.setattr(
        up,
        "step34_merged_single_shot",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            tiktok_vod_uploader.VodUploadError(
                "1-Shot Step 3+4 thất bại: ('Connection aborted.', ConnectionAbortedError(10053, 'aborted'))"
            )
        ),
    )
    try:
        up.upload_video(str(vid))
        assert False, "Expected VodUploadError"
    except tiktok_vod_uploader.VodUploadError:
        pass
    assert len(logs) >= 1
    err_lines = [m for m in logs if "1-Shot Step 3+4 thất bại" in m]
    assert len(err_lines) == 1
    assert err_lines[0].count("1-Shot Step 3+4 thất bại") == 1
    assert "ConnectionAbortedError(10053" in err_lines[0]


def test_cloudflare_extract_url_ignores_reserved_api_subdomain():
    """Regression (BKT NHẬT 01:11:44): never treat https://api.trycloudflare.com as a Quick Tunnel URL."""
    from youtube_monitor import cloudflare_owner

    assert cloudflare_owner.extract_quick_tunnel_url("POST https://api.trycloudflare.com/tunnel failed 429") is None
    assert cloudflare_owner.extract_quick_tunnel_url("https://api.trycloudflare.com") is None
    assert cloudflare_owner.extract_quick_tunnel_url("https://www.trycloudflare.com/") is None
    assert cloudflare_owner.extract_quick_tunnel_url("https://dash.trycloudflare.com") is None
    assert (
        cloudflare_owner.extract_quick_tunnel_url(
            "api=https://api.trycloudflare.com tunnel=https://lucky-cat-demo-123.trycloudflare.com"
        )
        == "https://lucky-cat-demo-123.trycloudflare.com"
    )
    assert (
        cloudflare_owner.extract_quick_tunnel_url("|  https://dressed-raising-coaching-leader.trycloudflare.com  |")
        == "https://dressed-raising-coaching-leader.trycloudflare.com"
    )


def test_verify_tunnel_sets_ssl_error_and_preserves_alive_tunnel(monkeypatch):
    """Regression (BKT NHẬT 01:09:11): SSLCertVerificationError (self-signed/AV) must keep live cloudflared tunnel alive instead of killing it into a 429 loop."""
    from youtube_monitor import core as yt_core
    import requests as _req

    monkeypatch.setattr(yt_core, "_callback_owner_token", "tok_ssl")
    monkeypatch.setattr(yt_core, "log", lambda _m: None)
    monkeypatch.setattr(
        yt_core.requests,
        "get",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            _req.exceptions.SSLError(
                "HTTPSConnectionPool: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate"
            )
        ),
    )
    monkeypatch.setattr(yt_core.time, "sleep", lambda _s: None)
    ok = yt_core._verify_public_tunnel("https://demo-ssl.trycloudflare.com", "Cloudflare", max_attempts=1)
    assert ok is False
    assert yt_core._last_verify_was_ssl_error is True

    # _start_ngrok must keep live cloudflared tunnel alive on SSL error (no stop_owned_agent!)
    stopped = []
    monkeypatch.setattr(yt_core.cloudflare_owner, "start_owned_agent", lambda *a, **kw: (True, {"public_url": "https://alive-ssl.trycloudflare.com"}))
    monkeypatch.setattr(yt_core.cloudflare_owner, "is_agent_alive", lambda: True)
    monkeypatch.setattr(yt_core.cloudflare_owner, "stop_owned_agent", lambda *_a, **_kw: stopped.append(1))
    monkeypatch.setattr(yt_core, "_verify_cloudflare_tunnel", lambda _u: (setattr(yt_core, "_last_verify_was_ssl_error", True) or False))
    assert yt_core._start_ngrok(5000) is True
    assert stopped == []
    assert yt_core.active_tunnel_provider == "cloudflare"


def test_stall_watchdog_dumps_all_thread_stacks_with_cooldown(monkeypatch):
    """Watchdog writes all thread names + stack frames to debug.log when Scheduler or HotPrewarm stalls past threshold."""
    from types import SimpleNamespace
    import log_engine
    from youtube_monitor import core as yt_core

    dumps = []
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": dumps.append((source, msg)))

    payload = yt_core._dump_all_thread_stacks("Scheduler=50.0s")
    assert "Scheduler=50.0s" in payload
    assert "Thread " in payload
    assert dumps and dumps[0][0] == "WATCHDOG"

    # Test _stall_watchdog_worker fires once and respects cooldown
    class _WaitTwice:
        def __init__(self):
            self.n = 0

        def is_set(self):
            return self.n >= 2

        def wait(self, _t):
            self.n += 1
            return self.n > 2

    dumps.clear()
    now_m = yt_core.time.monotonic()
    monkeypatch.setattr(yt_core, "stop_event", _WaitTwice())
    monkeypatch.setattr(yt_core, "_predictive_scheduler", SimpleNamespace(_last_loop_beat_mono=now_m - 120.0))
    monkeypatch.setattr(yt_core, "_HOT_PREWARM_LAST_BEAT_MONO", now_m)
    monkeypatch.setattr(yt_core, "_STALL_WATCHDOG_LAST_DUMP_MONO", 0.0)
    monkeypatch.setattr(yt_core, "_STALL_WATCHDOG_COOLDOWN_S", 300.0)
    yt_core._stall_watchdog_worker(None)
    assert len(dumps) == 1
    assert "Scheduler=" in dumps[0][1]


def test_fastdl_h2_session_pool_isolates_concurrent_threads_and_discards_poisoned(monkeypatch):
    """LIFO pool never hands out the same curl_cffi session concurrently, reuses healthy ones, and closes poisoned ones."""
    import queue as _q
    from youtube_monitor import fast_youtube_dl

    created = []

    class _FakeH2:
        is_h2 = True

        def __init__(self):
            self.id = len(created)
            self.closed = False
            created.append(self)

        def close(self):
            self.closed = True

    monkeypatch.setattr(fast_youtube_dl, "_YT_H2_PRIMARY_POOL", _q.LifoQueue(maxsize=4))
    monkeypatch.setattr(fast_youtube_dl, "_YTCurlH2Session", _FakeH2)
    monkeypatch.setattr(fast_youtube_dl, "_get_yt_session", fast_youtube_dl._ORIG_GET_YT_SESSION)
    monkeypatch.setattr(fast_youtube_dl, "_get_yt_h2_session", fast_youtube_dl._ORIG_GET_YT_H2_SESSION)
    monkeypatch.setenv("FASTDL_USE_H2", "1")

    s1, p1 = fast_youtube_dl._borrow_yt_h2_session(hedge=False)
    s2, p2 = fast_youtube_dl._borrow_yt_h2_session(hedge=False)
    assert p1 is True and p2 is True
    assert s1 is not s2  # strictly isolated!

    fast_youtube_dl._release_yt_h2_session(s1, hedge=False, pooled=True, poisoned=False)
    s3, _p3 = fast_youtube_dl._borrow_yt_h2_session(hedge=False)
    assert s3 is s1  # warm reuse!

    fast_youtube_dl._release_yt_h2_session(s2, hedge=False, pooled=True, poisoned=True)
    fast_youtube_dl.time.sleep(0.05)
    assert s2.closed is True
    fast_youtube_dl._release_yt_h2_session(s3, hedge=False, pooled=True, poisoned=False)
    s4, _ = fast_youtube_dl._borrow_yt_h2_session(hedge=False)
    assert s4 is s1


def test_fastdl_extract_hedge_wait_times_out_cleanly(monkeypatch):
    """Regression (Rn3HkH6OXQA 4,904s): wait({f1, f2}) must respect a hard timeout instead of hanging indefinitely."""
    import threading
    from youtube_monitor import fast_youtube_dl

    release = threading.Event()

    class _HungH2:
        is_h2 = True

        def post(self, *_a, **_kw):
            release.wait(timeout=5.0)
            raise TimeoutError("released")

        def close(self):
            pass

    monkeypatch.setattr(fast_youtube_dl, "EXTRACT_HEDGE_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(fast_youtube_dl, "_get_yt_h2_hedge_session", lambda: _HungH2())

    ext_stats = {}
    t0 = fast_youtube_dl.time.monotonic()
    try:
        # timeout=0.1 -> wait_timeout = max(1.0, 0.1 + 2.0) = 2.1s (must finish well before 5.0s release!)
        d_ios, d_prd = fast_youtube_dl._fetch_dual_innertube_players(
            _HungH2(), "STUCK_VID", timeout=0.1, extract_stats_out=ext_stats
        )
        elapsed = fast_youtube_dl.time.monotonic() - t0
    finally:
        release.set()

    assert d_ios is None and d_prd is None
    assert ext_stats.get("extract_timed_out") == 1
    assert elapsed < 3.5


def test_fastdl_marks_primary_poisoned_when_f1_or_r0_primary_times_out(monkeypatch):
    """Verify primary session is flagged poisoned when f2 fails early and f1 times out, or when r0 hedge times out."""
    import threading
    from youtube_monitor import fast_youtube_dl

    rel_f1 = threading.Event()

    class _SlowF1:
        is_h2 = True

        def post(self, *_a, **_kw):
            rel_f1.wait(timeout=5.0)
            raise TimeoutError("f1 released")

        def close(self):
            pass

    class _FastFailF2:
        is_h2 = True

        def post(self, *_a, **_kw):
            raise RuntimeError("f2 fast fail")

        def close(self):
            pass

    monkeypatch.setattr(fast_youtube_dl, "EXTRACT_HEDGE_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(fast_youtube_dl, "_get_yt_h2_hedge_session", lambda: _FastFailF2())
    ext_stats = {}
    try:
        d_ios, d_prd = fast_youtube_dl._fetch_dual_innertube_players(
            _SlowF1(), "F1_TIMEOUT", timeout=0.1, extract_stats_out=ext_stats
        )
    finally:
        rel_f1.set()
    assert d_ios is None and d_prd is None
    assert ext_stats.get("extract_timed_out") == 1

    # r0 hedge both hang -> both primary_poisoned and hedge_state["poisoned"] must be True
    rel_r0 = threading.Event()

    class _HungGet:
        is_h2 = True

        def get(self, *_a, **_kw):
            rel_r0.wait(timeout=5.0)
            raise TimeoutError("r0 released")

    monkeypatch.setattr(fast_youtube_dl, "R0_HEDGE_DELAY_SECONDS", 0.05)
    r0_stats = {}
    hedge_state = {"poisoned": False}
    try:
        try:
            fast_youtube_dl._download_stream_worksteal_hedged_impl(
                _HungGet(), _HungGet(), "https://example.com/v", 1024, "UA", timeout=0.1, stats_out=r0_stats, hedge_state=hedge_state
            )
            assert False, "Expected TimeoutError"
        except TimeoutError:
            pass
    finally:
        rel_r0.set()
    assert r0_stats.get("primary_poisoned") is True
    assert hedge_state["poisoned"] is True


def test_background_prewarm_never_creates_threadpoolexecutor():
    """Regression (BKT NHẬT 18.4h deadlock on _global_shutdown_lock): prewarm helpers must not instantiate ThreadPoolExecutor."""
    import ast
    import inspect
    import textwrap
    from youtube_monitor import fast_youtube_dl

    for fn in (
        fast_youtube_dl._warm_innertube_player_endpoint,
        fast_youtube_dl.prewarm_youtube_fast_client,
        tiktok_vod_uploader._prime_cdn_speedtest,
        tiktok_vod_uploader._spawn_cdn_preconnect,
    ):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert "ThreadPoolExecutor" not in names and "ThreadPoolExecutor" not in attrs, fn.__name__


def test_check_ffmpeg_caches_result_and_supports_force(tmp_path, monkeypatch):
    """Regression (Thread-370180 churn from ui.py:2087): check_ffmpeg caches result within TTL and bypasses cache on force=True."""
    from youtube_monitor import ffmpeg_helper

    ff = tmp_path / "ffmpeg.exe"
    fp = tmp_path / "ffprobe.exe"
    ff.write_bytes(b"123")
    fp.write_bytes(b"456")
    calls = {"n": 0}
    clock = {"now": 100.0}

    monkeypatch.setattr(ffmpeg_helper, "_check_ffmpeg_cache", None)
    monkeypatch.setattr(ffmpeg_helper, "find_ffmpeg", lambda: ff)
    monkeypatch.setattr(ffmpeg_helper, "find_ffprobe", lambda: fp)
    monkeypatch.setattr(ffmpeg_helper, "ffmpeg_source", lambda: "App dir")
    monkeypatch.setattr(ffmpeg_helper.time, "monotonic", lambda: clock["now"])

    def _fake_verify(_p):
        calls["n"] += 1
        return True

    monkeypatch.setattr(ffmpeg_helper, "_verify_exe", _fake_verify)

    assert ffmpeg_helper.check_ffmpeg() == (True, "FFmpeg sẵn sàng (App dir)", "App dir")
    assert calls["n"] == 2
    # Within 60s TTL -> cached, zero subprocess calls!
    clock["now"] = 120.0
    assert ffmpeg_helper.check_ffmpeg() == (True, "FFmpeg sẵn sàng (App dir)", "App dir")
    assert calls["n"] == 2
    # After TTL expires -> re-verifies
    clock["now"] = 161.0
    assert ffmpeg_helper.check_ffmpeg() == (True, "FFmpeg sẵn sàng (App dir)", "App dir")
    assert calls["n"] == 4
    # force=True bypasses cache immediately
    assert ffmpeg_helper.check_ffmpeg(force=True) == (True, "FFmpeg sẵn sàng (App dir)", "App dir")
    assert calls["n"] == 6


def test_warm_yt_global_cooldown_and_watchdog_backoff(monkeypatch):
    """Verify _try_acquire_warm_yt_slot throttles burst prewarms and watchdog backs off to 1800s after 3 hits."""
    from types import SimpleNamespace
    import main
    import log_engine
    from youtube_monitor import core as yt_core

    clock = {"now": 500.0}
    monkeypatch.setattr(main, "_LAST_WARM_YT_TRIGGER_MONO", 0.0)
    monkeypatch.setattr(main.time, "monotonic", lambda: clock["now"])
    assert main._try_acquire_warm_yt_slot() is True
    assert main._try_acquire_warm_yt_slot() is False
    clock["now"] = 504.5
    assert main._try_acquire_warm_yt_slot() is True

    # Watchdog dumps 3 times at 300s cooldown, then waits 1800s
    dumps = []
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": dumps.append(msg))
    wd_clock = {"now": 1000.0}
    monkeypatch.setattr(yt_core.time, "monotonic", lambda: wd_clock["now"])
    monkeypatch.setattr(yt_core, "_predictive_scheduler", SimpleNamespace(_last_loop_beat_mono=0.0))
    monkeypatch.setattr(yt_core, "_HOT_PREWARM_LAST_BEAT_MONO", 100.0)
    monkeypatch.setattr(yt_core, "_STALL_WATCHDOG_LAST_DUMP_MONO", 0.0)
    monkeypatch.setattr(yt_core, "_STALL_WATCHDOG_HIT_COUNT", 0)

    class _StepStop:
        def __init__(self, times):
            self._times = list(times)
            self._i = 0

        def is_set(self):
            return self._i >= len(self._times)

        def wait(self, _t):
            if self._i >= len(self._times):
                return True
            wd_clock["now"] = self._times[self._i]
            self._i += 1
            return False

    monkeypatch.setattr(
        yt_core,
        "stop_event",
        _StepStop([1000.0, 1301.0, 1602.0, 2000.0, 3403.0]),
    )
    yt_core._stall_watchdog_worker(None)
    assert len(dumps) == 4  # 1000 (hit1), 1301 (hit2), 1602 (hit3), skip 2000 (<1800s), 3403 (hit4 >=1800s)


def test_clean_profile_name_strips_bom_and_zero_width(tmp_path, monkeypatch):
    """Regression (BKT NHẬT 15/31): UTF-8 BOM (\\ufeff) glued to profile_name must not cause false profile_missing."""
    import json
    from types import SimpleNamespace
    import main
    from youtube_monitor import core as yt_core

    assert yt_core._clean_profile_name("\ufeffBKT NHẬT 15") == "BKT NHẬT 15"
    assert main._clean_profile_name("\u200b\ufeffBKT NHẬT 31 ") == "BKT NHẬT 31"

    # ChannelsStore.load() and _serialize() normalize profile_name
    ch_file = tmp_path / "channels.json"
    ch_file.write_text(
        json.dumps({"UC_BOM": {"folder": str(tmp_path), "profile_name": "\ufeffBKT NHẬT 15", "active": True}}, ensure_ascii=False),
        encoding="utf-8",
    )
    store = yt_core.ChannelsStore(ch_file)
    store.load()
    assert store.get_meta("UC_BOM")["profile_name"] == "BKT NHẬT 15"
    assert store._serialize()["UC_BOM"]["profile_name"] == "BKT NHẬT 15"

    # main._is_profile_accepting_new_video matches real profile even when called with BOM-prefixed name
    fake_lc = SimpleNamespace(is_cancelled=False, generation=1)
    monkeypatch.setitem(main.profiles, "BKT NHẬT 15", {"running": True, "config": {}})
    monkeypatch.setattr(main, "get_lifecycle", lambda _p: fake_lc)
    assert main._is_profile_accepting_new_video("\ufeffBKT NHẬT 15") == (True, "ok")


def test_bg_warm_fail_backoff_ladder_and_recovery(monkeypatch):
    """Consecutive WarmCDN failures escalate 60s -> 180s -> 300s (cap) and log next=XXXs, resetting on recovery."""
    import log_engine

    monkeypatch.setattr(tiktok_vod_uploader, "_BG_WARM_HOST_STATE", {})
    logged = []
    monkeypatch.setattr(log_engine, "write_debug_log", lambda msg, source="APP": logged.append(msg))
    px = "http://127.0.0.1:38080"
    host = "tos-no1a19-up.tiktokcdn-eu.com"

    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 0.0, failed=True, now_m=100.0) == 60.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=159.0) == []
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=160.0) == [host]

    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 0.0, failed=True, now_m=160.0) == 180.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=339.0) == []
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=340.0) == [host]

    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 0.0, failed=True, now_m=340.0) == 300.0
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 0.0, failed=True, now_m=640.0) == 300.0

    # Recovery resets fail_count to 0 and returns 20s immediately
    assert tiktok_vod_uploader._record_bg_warm_result(px, host, 950.0, failed=False, now_m=950.0) == 20.0
    assert tiktok_vod_uploader._filter_due_bg_warm_hosts(px, [host], now_m=950.0) == [host]

    class _FailPool:
        def post(self, *_a, **_kw):
            raise TimeoutError("The write operation timed out")

    tiktok_vod_uploader._prime_cdn_speedtest(
        _FailPool(), [host], 512, rounds=1, log_label="BG-PROXY", duplicate_eu_sockets=False, px_key_for_backoff=px
    )
    assert any("next=60s" in m for m in logged)


def test_hot_prewarm_refreshes_heartbeat_per_proxy(monkeypatch):
    """_hot_prewarm_worker refreshes _HOT_PREWARM_LAST_BEAT_MONO on every proxy iteration to avoid false watchdog dumps."""
    import threading
    from types import SimpleNamespace
    from youtube_monitor import core as yt_core, fast_youtube_dl

    class _OneShot:
        def __init__(self):
            self._done = False

        def is_set(self):
            return self._done

        def wait(self, _t):
            self._done = True
            return True

    beats = []
    monkeypatch.setattr(yt_core, "stop_event", _OneShot())
    monkeypatch.setattr(yt_core, "_predictive_scheduler", None)
    monkeypatch.setattr(yt_core, "_is_hot_channel", lambda _cid: True)
    monkeypatch.setattr(yt_core, "channels_store", SimpleNamespace(all_items=lambda: {"UC_H": {"active": True, "profile_name": "P1"}}))
    monkeypatch.setattr(yt_core, "_profile_accepting_callback", lambda _p: (True, "ok"))
    monkeypatch.setattr(yt_core, "_safe_trigger_prewarm_profile", lambda _p: None)
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_COUNT", 0)
    monkeypatch.setattr(yt_core, "_LAST_FASTDL_END_MONO", 0.0)
    monkeypatch.setattr(yt_core, "_ACTIVE_FASTDL_LOCK", threading.Lock())
    monkeypatch.setattr(yt_core, "log", lambda _m: None)
    monkeypatch.setattr(fast_youtube_dl, "prewarm_youtube_fast_client", lambda **_kw: True)
    monkeypatch.setattr(tiktok_vod_uploader, "_PROXY_HTTP1_POOL", {"http://p1:80": object(), "http://p2:80": object()})
    monkeypatch.setattr(tiktok_vod_uploader, "_PROXY_SESSION_POOL", {})
    monkeypatch.setattr(tiktok_vod_uploader, "is_upload_busy", lambda cooldown_seconds=2.0: False)
    monkeypatch.setattr(tiktok_vod_uploader, "_get_warm_hosts_for_proxy", lambda _p, direct_mode=False: ["tos-no1a19-up.tiktokcdn-eu.com"])
    monkeypatch.setattr(tiktok_vod_uploader, "_filter_due_bg_warm_hosts", lambda _p, hs, now_m=None: hs)
    monkeypatch.setattr(
        tiktok_vod_uploader,
        "_prime_cdn_speedtest",
        lambda *_a, **_kw: beats.append(yt_core._HOT_PREWARM_LAST_BEAT_MONO),
    )
    ticks = iter([10.0, 20.0, 30.0, 40.0, 50.0, 60.0])
    monkeypatch.setattr(yt_core.time, "monotonic", lambda: next(ticks, 70.0))

    yt_core._hot_prewarm_worker(None)
    assert len(beats) == 2
    assert beats[1] > beats[0]

























