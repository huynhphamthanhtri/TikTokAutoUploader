# -*- coding: utf-8 -*-
"""Tests for bulk Short lower-threshold setting and >48h upload-compliance audit column."""
import copy
import math
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import tkinter as tk
import customtkinter as ctk

from youtube_monitor import core
from youtube_monitor.activity_dialog import ChannelActivityReviewDialog
from youtube_monitor.ui import YouTubeMonitorView


@pytest.fixture
def isolated_monitor_env(monkeypatch, tmp_path):
    """Redirect youtube_config.json and channels.json to tmp_path for zero live mutation (Rule 14)."""
    temp_channels_file = tmp_path / "channels.json"
    temp_channels_file.write_text("{}", encoding="utf-8")
    temp_config_file = tmp_path / "youtube_config.json"
    temp_config_file.write_text("{}", encoding="utf-8")

    core.channels_store._autosave_stop.set()
    if core.channels_store._autosave_thread and core.channels_store._autosave_thread.is_alive():
        core.channels_store._autosave_thread.join(timeout=2)

    orig_config_json = core.CONFIG_JSON
    with core._store_lock:
        orig_channels = copy.deepcopy(core.channels_store._channels)
        orig_dirty = core.channels_store._dirty
        orig_revision = core.channels_store._revision
        orig_path = core.channels_store.path

        core.CONFIG_JSON = temp_config_file
        core.channels_store.path = temp_channels_file
        core.channels_store._channels = {}
        core.channels_store._dirty = False
        core.channels_store._revision = 0

    try:
        yield tmp_path, temp_config_file, temp_channels_file
    finally:
        core.channels_store._autosave_stop.set()
        if core.channels_store._autosave_thread and core.channels_store._autosave_thread.is_alive():
            core.channels_store._autosave_thread.join(timeout=2)

        core.CONFIG_JSON = orig_config_json
        with core._store_lock:
            core.channels_store._channels = orig_channels
            core.channels_store._dirty = orig_dirty
            core.channels_store._revision = orig_revision
            core.channels_store.path = orig_path


@pytest.fixture(scope="module")
def tk_root():
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception:
        pytest.skip("Tkinter display not available")
    yield root
    try:
        root.destroy()
    except Exception:
        pass


def test_bulk_short_min_duration_default_apply_all_and_persist(isolated_monitor_env):
    _tmp, temp_cfg, temp_channels = isolated_monitor_env
    assert core.get_default_short_min_duration() == 30.0

    core.channels_store.add_channel("UC_1", "/tmp/1", profile_name="P1")
    core.channels_store.add_channel("UC_2", "/tmp/2", profile_name="P2")
    assert core.channels_store.get_meta("UC_1")["short_min_duration"] == 30.0
    assert core.channels_store.get_meta("UC_2")["short_min_duration"] == 30.0

    ok, msg = core.set_all_channels_short_min_duration(35)
    assert ok is True
    assert "35s" in msg
    assert "2 kênh" in msg
    assert core.get_default_short_min_duration() == 35.0
    assert core.channels_store.get_meta("UC_1")["short_min_duration"] == 35.0
    assert core.channels_store.get_meta("UC_2")["short_min_duration"] == 35.0

    # Newly added channels inherit the updated global default
    core.channels_store.add_channel("UC_3", "/tmp/3", profile_name="P3")
    assert core.channels_store.get_meta("UC_3")["short_min_duration"] == 35.0

    # Per-channel override still works after bulk setting
    ok_single, msg_single = core.set_channel_short_min_duration("UC_2", 22)
    assert ok_single is True
    assert "22s" in msg_single
    assert core.channels_store.get_meta("UC_2")["short_min_duration"] == 22.0
    assert core.channels_store.get_meta("UC_1")["short_min_duration"] == 35.0

    # Reload from isolated disk verifies persistence
    reloaded = core.ChannelsStore(temp_channels)
    reloaded.load()
    assert reloaded.get_meta("UC_1")["short_min_duration"] == 35.0
    assert reloaded.get_meta("UC_2")["short_min_duration"] == 22.0
    assert reloaded.get_meta("UC_3")["short_min_duration"] == 35.0


@pytest.mark.parametrize("bad_val", [0, 0.5, -5, 60, 65, "abc", "", True, False, float("nan"), float("inf")])
def test_bulk_short_min_duration_rejects_invalid_bounds(isolated_monitor_env, bad_val):
    ok, _msg = core.set_all_channels_short_min_duration(bad_val)
    assert ok is False
    assert core.get_default_short_min_duration() == 30.0

    core.channels_store.add_channel("UC_VALID", "/tmp/v")
    ok_single, _ = core.set_channel_short_min_duration("UC_VALID", bad_val)
    assert ok_single is False
    assert core.channels_store.get_meta("UC_VALID")["short_min_duration"] == 30.0


def test_parse_iso8601_duration_variants():
    assert core.parse_iso8601_duration("PT25S") == 25.0
    assert core.parse_iso8601_duration("PT1M05S") == 65.0
    assert core.parse_iso8601_duration("PT1H2M3S") == 3723.0
    assert core.parse_iso8601_duration("P1DT2H") == 93600.0
    assert core.parse_iso8601_duration("P0D") == 0.0
    assert core.parse_iso8601_duration("PT0S") == 0.0
    assert core.parse_iso8601_duration("P") is None
    assert core.parse_iso8601_duration("PT") is None
    assert core.parse_iso8601_duration("") is None
    assert core.parse_iso8601_duration(None) is None
    assert core.parse_iso8601_duration("invalid") is None


def test_evaluate_channel_activity_upload_compliance_cases(isolated_monitor_env):
    now = 1700000000.0

    # Case 1: Posts within 48h, but ALL videos are < 30s (process_short=True) -> non-compliant
    meta_short_only = {
        "channel_id": "UC_SHORT_ONLY",
        "active": True,
        "process_short": True,
        "short_min_duration": 30.0,
        "latest_observed_pub_utc": now - (3 * 3600),
        "recent_observed_videos": [
            {"video_id": "v1", "video_title": "S1", "published_utc": now - (3 * 3600), "duration_seconds": 18.0},
            {"video_id": "v2", "video_title": "S2", "published_utc": now - (15 * 3600), "duration_seconds": 25.0},
        ],
    }
    ev_short = core.evaluate_channel_activity(meta_short_only, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_short["category"] == "IN_THRESHOLD"
    assert ev_short["compliance_category"] == "INELIGIBLE_EXCEEDED"
    assert ev_short["has_recent_ineligible_only"] is True
    assert ev_short["ineligible_recent_count"] == 2
    assert "quá ngắn" in ev_short["compliance_display"]

    # Case 1b: Instant re-evaluation after bulk threshold lowers to 15s -> becomes eligible without re-scanning API!
    meta_short_only["short_min_duration"] = 15.0
    ev_short_lowered = core.evaluate_channel_activity(meta_short_only, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_short_lowered["compliance_category"] == "ELIGIBLE_IN_THRESHOLD"
    assert ev_short_lowered["has_recent_ineligible_only"] is False

    # Case 1c: Turning process_short OFF makes short videos eligible
    meta_short_only["short_min_duration"] = 30.0
    meta_short_only["process_short"] = False
    ev_short_off = core.evaluate_channel_activity(meta_short_only, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_short_off["compliance_category"] == "ELIGIBLE_IN_THRESHOLD"

    # Case 2: Posts within 48h, but all videos > max_video_minutes (10p)
    meta_too_long = {
        "channel_id": "UC_LONG_ONLY",
        "active": True,
        "process_short": True,
        "short_min_duration": 30.0,
        "latest_observed_pub_utc": now - (4 * 3600),
        "recent_observed_videos": [
            {"video_id": "l1", "video_title": "Long 1", "published_utc": now - (4 * 3600), "duration_seconds": 1200.0},
        ],
    }
    ev_long = core.evaluate_channel_activity(meta_too_long, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_long["category"] == "IN_THRESHOLD"
    assert ev_long["compliance_category"] == "INELIGIBLE_EXCEEDED"
    assert ev_long["has_recent_ineligible_only"] is True
    assert "quá dài" in ev_long["compliance_display"]

    # Case 3: Latest video 2h ago is short (20s), previous video 10h ago is valid (45s) -> ELIGIBLE_IN_THRESHOLD
    meta_mixed_ok = {
        "channel_id": "UC_MIXED_OK",
        "active": True,
        "process_short": True,
        "short_min_duration": 30.0,
        "latest_observed_pub_utc": now - (2 * 3600),
        "recent_observed_videos": [
            {"video_id": "m1", "video_title": "Short 20s", "published_utc": now - (2 * 3600), "duration_seconds": 20.0},
            {"video_id": "m2", "video_title": "Valid 45s", "published_utc": now - (10 * 3600), "duration_seconds": 45.0},
        ],
    }
    ev_mixed_ok = core.evaluate_channel_activity(meta_mixed_ok, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_mixed_ok["compliance_category"] == "ELIGIBLE_IN_THRESHOLD"
    assert ev_mixed_ok["latest_eligible_video_id"] == "m2"
    assert ev_mixed_ok["has_recent_ineligible_only"] is False

    # Case 4: Latest video 2h ago is short (20s), last valid video was 72h ago -> INELIGIBLE_EXCEEDED with age
    meta_mixed_stale = {
        "channel_id": "UC_MIXED_STALE",
        "active": True,
        "process_short": True,
        "short_min_duration": 30.0,
        "latest_observed_pub_utc": now - (2 * 3600),
        "recent_observed_videos": [
            {"video_id": "ms1", "video_title": "Short 20s", "published_utc": now - (2 * 3600), "duration_seconds": 20.0},
            {"video_id": "ms2", "video_title": "Valid Old", "published_utc": now - (72 * 3600), "duration_seconds": 50.0},
        ],
    }
    ev_mixed_stale = core.evaluate_channel_activity(meta_mixed_stale, now_utc=now, threshold_hours=48.0, max_video_seconds=600)
    assert ev_mixed_stale["category"] == "IN_THRESHOLD"
    assert ev_mixed_stale["compliance_category"] == "INELIGIBLE_EXCEEDED"
    assert ev_mixed_stale["has_recent_ineligible_only"] is True
    assert "3 ngày trước" in ev_mixed_stale["compliance_display"]
    assert "quá ngắn" in ev_mixed_stale["compliance_display"]

    # Case 5: Live / 0s duration video only
    meta_live = {
        "channel_id": "UC_LIVE",
        "active": True,
        "latest_observed_pub_utc": now - (1 * 3600),
        "recent_observed_videos": [
            {"video_id": "lv1", "video_title": "Live", "published_utc": now - (1 * 3600), "duration_seconds": 0.0, "is_live_or_upcoming": True},
        ],
    }
    ev_live = core.evaluate_channel_activity(meta_live, now_utc=now, threshold_hours=48.0, max_video_seconds=0)
    assert ev_live["compliance_category"] == "INELIGIBLE_EXCEEDED"
    assert "Live/0s" in ev_live["compliance_display"]

    # Case 6: No duration data yet -> NO_DURATION_DATA (not falsely flagged)
    meta_nodur = {
        "channel_id": "UC_NODUR",
        "active": True,
        "latest_observed_pub_utc": now - (5 * 3600),
    }
    ev_nodur = core.evaluate_channel_activity(meta_nodur, now_utc=now, threshold_hours=48.0, max_video_seconds=0)
    assert ev_nodur["compliance_category"] == "NO_DURATION_DATA"
    assert ev_nodur["has_recent_ineligible_only"] is False


def test_fetch_videos_durations_api_batches_by_50():
    video_ids = [f"VID_{i:03d}" for i in range(75)]
    captured_chunks = []

    class _FakeExec:
        def __init__(self, payload):
            self._payload = payload

        def execute(self):
            return self._payload

    class _FakeVideos:
        def list(self, part=None, id=None):
            ids = id.split(",")
            captured_chunks.append(ids)
            return _FakeExec({
                "items": [
                    {
                        "id": vid,
                        "contentDetails": {"duration": "PT25S" if vid.endswith("0") else "PT45S"},
                        "snippet": {"liveBroadcastContent": "none"},
                    }
                    for vid in ids
                ]
            })

    class _FakeYT:
        def videos(self):
            return _FakeVideos()

    def fake_execute(call_fn, action_desc=""):
        return call_fn(_FakeYT())

    with patch("youtube_monitor.core.execute_api_request", side_effect=fake_execute):
        res = core.fetch_videos_durations_api(video_ids)

    assert len(captured_chunks) == 2
    assert len(captured_chunks[0]) == 50
    assert len(captured_chunks[1]) == 25
    assert len(res) == 75
    assert res["VID_000"]["duration_seconds"] == 25.0
    assert res["VID_001"]["duration_seconds"] == 45.0


def test_batch_audit_enriches_durations_and_compliance(isolated_monitor_env):
    now = time.time()
    core.channels_store.add_channel("UC_COMP_1", "/tmp/c1", process_short=True, short_min_duration=30.0)

    def fake_playlist_fetch(cid, uploads_playlist_id=None):
        return {
            "channel_id": cid,
            "uploads_playlist_id": "UU_COMP_1",
            "status": "OK",
            "video_id": "vid_short_recent",
            "video_title": "Tiny Short",
            "published_iso": "2026-12-05T10:00:00Z",
            "published_utc": now - (2 * 3600),
            "recent_videos": [
                {
                    "video_id": "vid_short_recent",
                    "video_title": "Tiny Short",
                    "published_iso": "2026-12-05T10:00:00Z",
                    "published_utc": now - (2 * 3600),
                    "duration_seconds": None,
                    "is_live_or_upcoming": False,
                },
                {
                    "video_id": "vid_short_recent_2",
                    "video_title": "Tiny Short 2",
                    "published_iso": "2026-12-05T08:00:00Z",
                    "published_utc": now - (4 * 3600),
                    "duration_seconds": None,
                    "is_live_or_upcoming": False,
                },
            ],
            "error": "",
        }

    with patch("youtube_monitor.core.fetch_channel_latest_video_api", side_effect=fake_playlist_fetch), \
         patch("youtube_monitor.core.fetch_videos_durations_api", return_value={
             "vid_short_recent": {"duration_seconds": 19.0, "is_live_or_upcoming": False},
             "vid_short_recent_2": {"duration_seconds": 24.0, "is_live_or_upcoming": False},
         }):
        audit_res = core.audit_channels_activity_data_api(channels_list=[{"channel_id": "UC_COMP_1"}])

    assert audit_res["ok"] == 1
    ev = audit_res["results"][0]["evaluation"]
    assert ev["category"] == "IN_THRESHOLD"
    assert ev["compliance_category"] == "INELIGIBLE_EXCEEDED"
    assert ev["has_recent_ineligible_only"] is True
    stored = core.channels_store.get_meta("UC_COMP_1")
    assert len(stored["recent_observed_videos"]) == 2
    assert stored["recent_observed_videos"][0]["duration_seconds"] == 19.0


def test_ui_bulk_short_min_widget_and_dialog_compliance_column(tk_root, isolated_monitor_env):
    _tmp, _temp_cfg, _temp_channels = isolated_monitor_env

    # 1. Verify YouTubeMonitorView bulk threshold UI wiring
    core.channels_store.add_channel("UC_UI_1", "/tmp/u1")
    core.channels_store.add_channel("UC_UI_2", "/tmp/u2")
    handlers = {
        "get_profiles": lambda: [],
        "get_status": lambda: {"running": False},
        "get_channels": core.get_channels,
        "get_logs": lambda: [],
        "get_cookies_file": lambda: "",
        "get_max_video_minutes": lambda: 0,
        "get_default_short_min_duration": core.get_default_short_min_duration,
        "set_all_short_min_duration": core.set_all_channels_short_min_duration,
    }
    parent = ctk.CTkFrame(tk_root)
    view = YouTubeMonitorView(parent, handlers)
    tk_root.update()
    try:
        assert view.short_min_bulk_var.get() == "30"
        view.short_min_bulk_var.set("42")
        view._save_bulk_short_min_duration()
        deadline = time.time() + 3.0
        while time.time() < deadline and core.get_default_short_min_duration() != 42.0:
            tk_root.update()
            time.sleep(0.02)
        tk_root.update()
        assert core.get_default_short_min_duration() == 42.0
        assert core.channels_store.get_meta("UC_UI_1")["short_min_duration"] == 42.0
        assert core.channels_store.get_meta("UC_UI_2")["short_min_duration"] == 42.0
    finally:
        parent.destroy()
        tk_root.update()

    # 2. Verify ChannelActivityReviewDialog compliance column, filter, badge, and bulk select
    now = time.time()
    with core._store_lock:
        core.channels_store._channels = {
            "UC_GOOD": {
                "title": "Good Channel",
                "profile_name": "P1",
                "active": True,
                "process_short": True,
                "short_min_duration": 30.0,
                "latest_observed_video_id": "v_good",
                "latest_observed_video_title": "Good 45s Video",
                "latest_observed_pub_utc": now - (2 * 3600),
                "last_api_audit_status": "OK",
                "recent_observed_videos": [
                    {"video_id": "v_good", "video_title": "Good 45s Video", "published_utc": now - (2 * 3600), "duration_seconds": 45.0},
                ],
            },
            "UC_BAD_SHORT": {
                "title": "Only Short Channel",
                "profile_name": "P2",
                "active": True,
                "process_short": True,
                "short_min_duration": 30.0,
                "latest_observed_video_id": "v_short",
                "latest_observed_video_title": "Too Short 18s",
                "latest_observed_pub_utc": now - (1 * 3600),
                "last_api_audit_status": "OK",
                "recent_observed_videos": [
                    {"video_id": "v_short", "video_title": "Too Short 18s", "published_utc": now - (1 * 3600), "duration_seconds": 18.0},
                ],
            },
        }

    dialog = ChannelActivityReviewDialog(tk_root)
    dialog.update()
    try:
        assert "🚫 Không đạt chuẩn: 1" in dialog.stat_ineligible_var.get()
        cols = dialog.tree["columns"]
        assert "upload_ready" in cols
        assert "tag_ineligible" in dialog.tree.item("UC_BAD_SHORT", "tags")

        bad_vals = dialog.tree.item("UC_BAD_SHORT", "values")
        assert "quá ngắn" in bad_vals[6]

        dialog.seg_filter.set("🚫 Không Đạt Chuẩn")
        dialog._render_table()
        assert list(dialog.tree.get_children()) == ["UC_BAD_SHORT"]

        dialog._select_all_ineligible()
        assert dialog._selected_cids == {"UC_BAD_SHORT"}
    finally:
        dialog._on_close()
        tk_root.update()
