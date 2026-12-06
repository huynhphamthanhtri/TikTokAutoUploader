# -*- mode: python ; coding: utf-8 -*-

import os
import site
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

def _collect_watchdog_files():
    """Recursively collect all files from the watchdog package directory."""
    result = []
    candidates = []
    try:
        import watchdog
        candidates.append(Path(watchdog.__file__).resolve().parent)
    except Exception:
        pass
    for p in site.getsitepackages():
        candidates.append(Path(p) / "watchdog")

    for src in candidates:
        if src.is_dir():
            for f in src.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(src.parent)
                    result.append((str(f), str(rel.parent)))
            break
    return result

def _collect_outro_masters():
    """Bundle 10 master outros (*.mp4), excluding generated runtime .cache/."""
    outro_dir = Path('outros')
    if not outro_dir.is_dir():
        return []
    return [
        (str(p).replace('\\', '/'), 'outros')
        for p in sorted(outro_dir.iterdir())
        if p.is_file() and p.suffix.lower() == '.mp4'
    ]

project_datas = [
    ('icon.ico', '.'),
    ('assets/templates', 'assets/templates'),
    ('assets/donglao_browser_logo.png', 'assets'),
    ('assets/donglao_browser_icon.ico', 'assets'),
    ('tiktok_mssdk.js', '.'),
    ('tiktok_signer_worker.js', '.'),
] + _collect_outro_masters()

datas = project_datas
datas += collect_data_files('customtkinter')
datas += _collect_watchdog_files()
datas += collect_data_files('charset_normalizer')
datas += collect_data_files('requests')
datas += collect_data_files('patchright')
datas += collect_data_files('curl_cffi')

hidden_imports = [
    'selenium.webdriver',
    'selenium.webdriver.chrome.webdriver',
    'selenium.webdriver.chrome.options',
    'selenium.webdriver.chrome.service',
    'selenium.webdriver.common.driver_finder',
    'selenium.webdriver.remote.webdriver',
    'selenium.webdriver.remote.webelement',
    'selenium.webdriver.remote.command',
    'selenium.webdriver.chromium.options',
    'selenium.webdriver.chromium.service',
    'selenium.webdriver.firefox.options',
    'selenium.webdriver.firefox.service',
    'selenium.webdriver.firefox.webdriver',
    'selenium.webdriver.ie.options',
    'selenium.webdriver.ie.service',
    'selenium.webdriver.ie.webdriver',
    'selenium.webdriver.edge.options',
    'selenium.webdriver.edge.service',
    'selenium.webdriver.edge.webdriver',
    'selenium.webdriver.safari.options',
    'selenium.webdriver.safari.service',
    'selenium.webdriver.safari.webdriver',
    'watchdog',
    'watchdog.observers.winapi',
    'watchdog.observers.read_directory_changes',
    'watchdog.observers.polling',
    'customtkinter',
    'gspread',
    'gspread.utils',
    'google.oauth2.service_account',
    'google.oauth2.credentials',
    'google.auth.transport.requests',
    'webdriver_manager.chrome',
    'psutil',
    'flask',
    'yt_dlp',

    'googleapiclient',
    'googleapiclient.discovery',
    'googleapiclient.http',
    'google_auth_httplib2',
    'googleapiclient.model',
    'googleapiclient.errors',
    'gspread.utils',
    'packaging',
    'packaging.version',
]

hidden_imports += [
    'watchdog',
    'watchdog.events',
    'watchdog.observers',
    'watchdog.observers.api',
    'watchdog.observers.fsevents',
    'watchdog.observers.fsevents2',
    'watchdog.observers.inotify',
    'watchdog.observers.inotify_buffer',
    'watchdog.observers.inotify_c',
    'watchdog.observers.kqueue',
    'watchdog.observers.polling',
    'watchdog.observers.read_directory_changes',
    'watchdog.observers.winapi',
    'watchdog.tricks',
    'watchdog.utils',
    'watchdog.utils.bricks',
    'watchdog.utils.delayed_queue',
    'watchdog.utils.dirsnapshot',
    'watchdog.utils.echo',
    'watchdog.utils.event_debouncer',
    'watchdog.utils.patterns',
    'watchdog.utils.platform',
    'watchdog.utils.process_watcher',
    'watchdog.version',
    'watchdog.watchmedo',
]
hidden_imports += collect_submodules('customtkinter')
hidden_imports += collect_submodules('yt_dlp')

hidden_imports += collect_submodules('googleapiclient')
hidden_imports += collect_submodules('charset_normalizer')
hidden_imports += collect_submodules('patchright')
hidden_imports += collect_submodules('youtube_monitor')
hidden_imports += collect_submodules('check_features')
hidden_imports += collect_submodules('curl_cffi')
hidden_imports += [
    'config_service',
    'log_engine',
    'profile_table_engine',
    'taskbar_manager',
    'watchdog_service',
    'youtube_monitor.ytdlp_updater',
    'youtube_monitor.cookie_pool',
    'upload_preparation',
    'youtube_monitor.cloudflare_owner',
    'youtube_monitor.cloudflare_helper',
    'youtube_monitor.ngrok_owner',
    'ui_statistics',
    'ui_guide',
    'werkzeug',
    'werkzeug.serving',
    'tiktok_analytics',
    'tiktok_analytics_client',
    'tiktok_dedup_engine',
    'tiktok_dedup_ui',
    'fast_mp4_meta',
    'tiktok_sigv4',
    'tiktok_cookie_extractor',
    'tiktok_signer_bridge',
    'tiktok_vod_uploader',
    'tiktok_publish_client',
    'tiktok_direct_uploader',
    'tls_client_engine',
    'schedule_calculator',
    'schedule_manager',
    'schedule_ui',
    'schedule_contracts',
    'schedule_service',
    'video_probe',
    'tiktok_account_discovery',
    'tiktok_account_inspection',
    'tiktok_capability_models',
    'tiktok_capability_requests',
    'tiktok_monetization_client',
    'tiktok_schema_adapters',
    'vibe_stealth_engine',
    'inspection_repository',
    'sqlite3',
    'app_paths',
    'readonly_policy',
    'account_session_runner',
    'browser_profile_quarantine',
]

a = Analysis(
    ['main.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['seleniumwire', 'pydivert', 'undetected_chromedriver'],
    noarchive=False,
    optimize=2,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TikTokAutoUploader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='icon.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='TikTokAutoUploader',
)
