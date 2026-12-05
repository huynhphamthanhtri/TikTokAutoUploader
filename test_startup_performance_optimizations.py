# -*- coding: utf-8 -*-
"""Regression tests for startup performance optimizations (O(N) list pass, lazy imports, lazy tabs)."""
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import customtkinter as ctk
import pytest

WORKSPACE = Path(__file__).resolve().parent


def test_heavy_libraries_not_imported_on_core_or_key_manager_import():
    """Fresh Python process importing youtube_monitor.core and key_manager must defer yt_dlp, flask, googleapiclient."""
    probe = (
        "import sys\n"
        f"sys.path.insert(0, {str(WORKSPACE)!r})\n"
        "import youtube_monitor.core\n"
        "import youtube_monitor.key_manager\n"
        "loaded = [m for m in ('yt_dlp', 'flask', 'werkzeug', 'googleapiclient') if any(k == m or k.startswith(m + '.') for k in sys.modules)]\n"
        "print('EAGER_HEAVY=' + ','.join(loaded))\n"
        "assert not loaded, f'Unexpected eager heavy imports: {loaded}'\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"


class _DefaultHandlers(dict):
    def __getitem__(self, key):
        if key in self:
            return super().__getitem__(key)
        return lambda *a, **kw: None


def _get_or_create_root():
    default_root = getattr(tk, "_default_root", None)
    if default_root is not None:
        try:
            if default_root.winfo_exists():
                return default_root
        except Exception:
            pass
    root = ctk.CTk()
    root.withdraw()
    return root


def test_build_dashboard_lazy_builds_hidden_tabs_on_demand():
    """Hidden tabs start as None at dashboard construction and materialize only on first switch_workspace."""
    from app_ui import build_dashboard

    try:
        root = _get_or_create_root()
    except Exception:
        pytest.skip("Tkinter display not available")

    schedule_calls = [0]
    dedup_calls = [0]

    def _schedule_builder(parent):
        schedule_calls[0] += 1
        return ctk.CTkFrame(parent)

    def _dedup_builder(parent):
        dedup_calls[0] += 1
        return ctk.CTkFrame(parent)

    container = ctk.CTkFrame(root)
    try:
        state = {
            "selected_project_var": tk.StringVar(master=root, value="Default"),
            "filter_var": tk.StringVar(master=root, value=""),
            "projects": ["Mặc định"],
            "header_total_label": tk.StringVar(master=root, value="0"),
            "header_running_label": tk.StringVar(master=root, value="0"),
            "header_project_label": tk.StringVar(master=root, value="Default"),
            "summary_cookie_var": tk.StringVar(master=root, value="0"),
            "summary_error_var": tk.StringVar(master=root, value="0"),
            "active_filter_chip": tk.StringVar(master=root, value="ALL"),
            "status_var": tk.StringVar(master=root, value=""),
            "scale_var": tk.StringVar(master=root, value="100%"),
        }
        handlers = _DefaultHandlers({
            "youtube_monitor": {"get_channels": lambda: []},
            "activity": {"get_logs": lambda: [], "get_stats": lambda: {}},
            "schedule_view_builder": _schedule_builder,
            "dedup_view_builder": _dedup_builder,
        })
        widgets = build_dashboard(container, state, handlers)

        # Contract keys exist but heavy hidden subviews are deferred (None) at startup
        for key in (
            "schedule_view",
            "youtube_monitor_view",
            "batch_download_view",
            "activity_view",
            "api_polling_view",
            "guide_view",
            "stats_view",
            "dedup_view",
        ):
            assert key in widgets
            assert widgets[key] is None

        assert schedule_calls[0] == 0
        assert dedup_calls[0] == 0

        switch_ws = widgets["switch_workspace"]

        switch_ws("guide")
        assert widgets["guide_view"] is not None
        assert widgets["stats_view"] is None

        switch_ws("statistics")
        assert widgets["stats_view"] is not None

        switch_ws("schedule")
        assert schedule_calls[0] == 1
        assert widgets["schedule_view"] is not None
        switch_ws("schedule")
        assert schedule_calls[0] == 1  # idempotent

        switch_ws("youtube_studio")
        assert widgets["youtube_monitor_view"] is not None
        assert widgets["batch_download_view"] is None
        switch_ws("batch")
        assert widgets["batch_download_view"] is not None
        switch_ws("history")
        assert widgets["activity_view"] is not None

        switch_ws("dedup")
        assert dedup_calls[0] == 1
        assert widgets["dedup_view"] is not None
    finally:
        try:
            container.destroy()
        except Exception:
            pass


def test_update_profile_list_is_linear_and_load_configs_renders_once(tmp_path):
    """In an isolated process with 20 mock profiles, update_profile_list calls conflict scan once & load_configs renders once."""
    probe = f"""
import json, sys, tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, {str(WORKSPACE)!r})
tmp = Path({str(tmp_path)!r})
cfg_file = tmp / "configs.json"
profiles_dict = {{f"P_{{i:02d}}": {{"project": "Mặc định", "chrome_profile": str(tmp / f"p{{i}}/Profile")}} for i in range(20)}}
cfg_file.write_text(json.dumps({{"profiles": profiles_dict, "projects": {{"Mặc định": list(profiles_dict.keys())}}}}), encoding="utf-8")

import main as m
m.CONFIGS_FILE = cfg_file
m.save_configs = lambda *a, **kw: None
m._migrate_profile_drivers = lambda: None
m._cleanup_expired_quarantines = lambda: None

conflict_calls = [0]
orig_conflicts = m._profile_conflict_blocked_names
def counted_conflicts():
    conflict_calls[0] += 1
    return orig_conflicts()
m._profile_conflict_blocked_names = counted_conflicts

upl_calls = [0]
orig_upl = m.update_profile_list
def counted_upl(*a, **kw):
    upl_calls[0] += 1
    return orig_upl(*a, **kw)
m.update_profile_list = counted_upl

m.load_configs()
print(f"RESULTS upl_calls={{upl_calls[0]}} conflict_calls={{conflict_calls[0]}}")
assert upl_calls[0] == 1, f"Expected 1 update_profile_list call, got {{upl_calls[0]}}"
assert conflict_calls[0] == 1, f"Expected 1 conflict scan for 20 profiles (O(N)), got {{conflict_calls[0]}}"
try:
    m.root.destroy()
except Exception:
    pass
"""
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert "RESULTS upl_calls=1 conflict_calls=1" in proc.stdout


def test_key_manager_lazy_google_build_supports_patch():
    """Patching youtube_monitor.key_manager.build still works transparently with lazy loader."""
    from youtube_monitor import key_manager

    with patch("youtube_monitor.key_manager.build") as mock_build:
        mock_build.return_value = "FAKE_YT_CLIENT"
        assert key_manager._get_google_build() is mock_build
        assert key_manager._get_google_build()("youtube", "v3") == "FAKE_YT_CLIENT"
        mock_build.assert_called_once_with("youtube", "v3")


def test_core_lazy_ytdlp_and_make_server_support_patch():
    """Patching youtube_monitor.core.YoutubeDL and make_server works seamlessly."""
    from youtube_monitor import core

    with patch("youtube_monitor.core.YoutubeDL") as mock_ydl:
        assert core._get_yt_dlp_class() is mock_ydl

    with patch("youtube_monitor.core.make_server") as mock_ms:
        assert core._get_make_server() is mock_ms
