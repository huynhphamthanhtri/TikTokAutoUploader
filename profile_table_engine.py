"""
profile_table_engine.py - High-Performance Incremental Table Engine & Pure Row Model.

Features:
- Pure `build_row_model()` for deterministic row rendering and filter categorization.
- Revision tracking and thread-safe dirty profile registration.
- Dual-path refresh:
  - Fast Path: O(1) direct single-row tree update for visible profiles when no global filter/search/sort is active.
  - Slow Path: Debounced O(N) full reconciliation (150ms) when global filters, search, or pagination membership changes.
- Volatile health reconciliation for active/visible profiles.
"""

from datetime import datetime
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


def extract_daily_limit_state(
    profile: Dict[str, Any],
    today_str: Optional[str] = None,
) -> Tuple[int, int]:
    """Trả về (effective_today_count, max_uploads_per_day) an toàn, không mutate dict đầu vào."""
    if today_str is None:
        today_str = datetime.now().strftime("%Y-%m-%d")
    cfg = (profile or {}).get("config") or {}
    try:
        limit = int(cfg.get("max_uploads_per_day", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    same_day = (profile or {}).get("uploads_today_date") == today_str
    try:
        today_count = int((profile or {}).get("uploads_today_count", 0) or 0) if same_day else 0
    except (TypeError, ValueError):
        today_count = 0
    return max(0, today_count), max(0, limit)


def format_daily_limit_badge(
    profile: Dict[str, Any],
    today_str: Optional[str] = None,
) -> str:
    """Định dạng gọn cho cột Limit/Ngày: '0/3', '3/3', hoặc '2/∞' khi không giới hạn."""
    today_count, limit = extract_daily_limit_state(profile, today_str=today_str)
    return f"{today_count}/{limit}" if limit > 0 else f"{today_count}/∞"


def build_row_model(
    name: str,
    profile: Dict[str, Any],
    monetization_cache: Optional[Dict[str, Any]] = None,
    ensure_uuid_func: Optional[Any] = None,
    channel_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Pure row builder: returns structured row model without modifying UI or globals."""
    cfg = profile.get("config", {}) or {}
    ui = profile.get("ui", {}) or {}
    running = bool(profile.get("running", False))

    uuid = ensure_uuid_func(cfg) if ensure_uuid_func else str(cfg.get("account_uuid") or name)

    tiktok_id = str(cfg.get("tiktok_id", "") or cfg.get("tiktok_account", "") or "").lstrip("@")
    tiktok_display = f"@{tiktok_id}" if tiktok_id else ""
    region = str(cfg.get("region") or cfg.get("country") or "").upper()

    snap_mono = (monetization_cache or {}).get(name, {})
    auth_state = str(cfg.get("session_auth_state", "")).lower()
    cookie_raw = str(cfg.get("cookie_str", "") or "").strip()
    login_ui = str(ui.get("login", "")).lower()
    payout_st = snap_mono.get("payout_status", "")
    kyc_st = snap_mono.get("kyc_status", "")
    tax_st = snap_mono.get("tax_status", "")
    crp_st = snap_mono.get("crp_status", "")
    mono_st = snap_mono.get("status", "")
    inspection = cfg.get("tiktok_inspection", {}) or {}

    # Filter conditions
    is_no_cookie = (not cookie_raw) or (cookie_raw in ("[]", "{}", "null"))
    is_cookie_live = (
        not is_no_cookie
        and (
            auth_state in ("live", "verified")
            or mono_st == "SUCCESS"
            or payout_st in ("PAYOUT_READY", "PAYOUT_NOT_LINKED", "CRP_ACTIVE")
            or inspection.get("state") == "VALID"
        )
        and auth_state not in ("expired", "invalid", "dead")
    )
    is_cookie_die = (
        not is_no_cookie
        and not is_cookie_live
        and (
            auth_state in ("expired", "invalid", "dead")
            or mono_st == "COOKIE_EXPIRED"
            or payout_st in ("Cookie Die", "COOKIE_EXPIRED")
            or kyc_st == "Cookie Die"
            or "die" in login_ui
        )
    )
    is_kyc_ok = (
        kyc_st == "APPROVED"
        or inspection.get("identity", {}).get("verified") is True
        or inspection.get("payout", {}).get("verification_status") == "APPROVED"
    )
    is_tax_ok = (
        tax_st in ("TAX_VERIFIED", "APPROVED")
        or inspection.get("payout", {}).get("payout_status") in ("VERIFIED", "TAX_VERIFIED")
    )
    is_tktbm = crp_st == "TKTBM" or "tktbm" in str(inspection).lower()

    driver_alive = bool(profile.get("driver"))
    manual_driver_alive = bool(profile.get("manual_driver"))
    uploading = bool(profile.get("uploading", False))
    is_running = running or driver_alive or manual_driver_alive or uploading

    # Badges
    if is_no_cookie:
        cookie_badge = "⚪ Chưa có"
    elif is_cookie_live:
        cookie_badge = "🟢 Live"
    elif is_cookie_die:
        cookie_badge = "🔴 Die"
    else:
        cookie_badge = "🟡 Chưa check"

    if is_running:
        activity_badge = "⚡ Đang chạy"
    elif driver_alive or manual_driver_alive:
        activity_badge = "🌐 Đang mở"
    else:
        activity_badge = "⏸ Đã dừng"

    if is_tktbm:
        mono_badge = "🔴 TKTBM"
    elif crp_st in ("ENABLED", "ACTIVE") or payout_st in ("PAYOUT_READY", "CRP_ACTIVE"):
        mono_badge = "🏆 Đang bật"
    elif is_kyc_ok:
        mono_badge = "🟢 Đã KYC"
    elif is_tax_ok:
        mono_badge = "🟢 Đã Thuế"
    else:
        mono_badge = "⚪ Chưa bật"

    proxy_str = ui.get("proxy", "Tắt" if not cfg.get("use_proxy") else "Chưa kiểm tra")
    proxy_region_badge = f"[{region}] {proxy_str}" if (region and proxy_str) else (proxy_str or region or "Tắt")

    # Tag configuration
    if is_running:
        row_tag = "tag_running"
    elif is_cookie_die:
        row_tag = "tag_error"
    elif is_cookie_live:
        row_tag = "tag_ready"
    else:
        row_tag = "tag_stopped"

    last_err = str(ui.get("last_error", ""))
    short_err = last_err if len(last_err) <= 80 else last_err[:77] + "..."

    analytics = snap_mono.get("analytics", {}) if isinstance(snap_mono.get("analytics"), dict) else {}
    analytics_state = analytics.get("state", "NOT_AVAILABLE")
    views_state = analytics.get("views_state", analytics_state)
    follower_state = analytics.get("follower_state", analytics_state)
    views_30d = analytics.get("views_30d")
    follower_count = analytics.get("follower_count")
    if views_30d is not None or follower_count is not None:
        views_display = f"{int(views_30d):,}" if isinstance(views_30d, (int, float)) else "-"
        follower_display = f"{int(follower_count):,}" if isinstance(follower_count, (int, float)) else "-"
        if views_30d is not None and views_state != "SUCCESS":
            views_display += " (cũ)"
        if follower_count is not None and follower_state != "SUCCESS":
            follower_display += " (cũ)"
        analytics_display = f"👁 {views_display} | 👥 {follower_display}"
    elif analytics_state == "NOT_AVAILABLE":
        analytics_display = "—"
    else:
        analytics_display = "Không lấy được"

    yt_count = int((channel_counts or {}).get(name, 0) or 0)
    has_yt_channel = yt_count > 0
    yt_channel_badge = f"📺 {yt_count} kênh" if has_yt_channel else "⚪ Chưa gắn"
    daily_limit_badge = format_daily_limit_badge(profile)

    values = (
        name,
        tiktok_display,
        cookie_badge,
        activity_badge,
        mono_badge,
        analytics_display,
        proxy_region_badge,
        ui.get("upload", "Chờ video"),
        cfg.get("folder_path", ""),
        short_err,
        yt_channel_badge,
        daily_limit_badge,
    )

    filter_keys = {
        "is_no_cookie": is_no_cookie,
        "is_cookie_live": is_cookie_live,
        "is_cookie_die": is_cookie_die,
        "is_kyc_ok": is_kyc_ok,
        "is_tax_ok": is_tax_ok,
        "is_tktbm": is_tktbm,
        "is_running": is_running,
        "has_yt_channel": has_yt_channel,
    }

    return {
        "uuid": uuid,
        "name": name,
        "values": values,
        "tags": (row_tag,),
        "filter_keys": filter_keys,
        "project": cfg.get("project_name", "Mặc định"),
        "analytics_sort_value": views_30d if isinstance(views_30d, (int, float)) else -1,
        "search_blob": f"{name} {tiktok_id} {yt_channel_badge} {daily_limit_badge} {cookie_badge} {activity_badge} {mono_badge} {analytics_display} {proxy_str} {region} {cfg.get('folder_path', '')} {last_err}".lower(),
    }


class ProfileTableEngine:
    """Manages dirty rows, dual-path incremental updates, and revisioning."""

    def __init__(self):
        self._lock = threading.Lock()
        self._dirty_names: Set[str] = set()
        self._revisions: Dict[str, int] = {}
        self._row_cache: Dict[str, Dict[str, Any]] = {}

    def mark_dirty(self, profile_name: str):
        """Mark a profile as dirty (thread-safe)."""
        with self._lock:
            self._dirty_names.add(profile_name)
            self._revisions[profile_name] = self._revisions.get(profile_name, 0) + 1

    def pop_dirty(self) -> Set[str]:
        """Pop all dirty profile names."""
        with self._lock:
            dirty = set(self._dirty_names)
            self._dirty_names.clear()
            return dirty

    def get_revision(self, profile_name: str) -> int:
        with self._lock:
            return self._revisions.get(profile_name, 0)

    def update_cache(self, profile_name: str, row_model: Dict[str, Any]):
        with self._lock:
            self._row_cache[profile_name] = row_model

    def get_cached(self, profile_name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._row_cache.get(profile_name)


def calculate_filter_chip_counts(
    profile_names: Sequence[str],
    profiles: Dict[str, Any],
    monetization_cache: Optional[Dict[str, Any]] = None,
    engine: Optional[ProfileTableEngine] = None,
    search_keyword: str = "",
    channel_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Tính toán số lượng profile tương ứng cho từng filter chip, hỗ trợ kết hợp từ khóa tìm kiếm."""
    counts = {
        "ALL": 0,
        "HAS_CHANNEL": 0,
        "COOKIE_LIVE": 0,
        "COOKIE_DIE": 0,
        "NO_COOKIE": 0,
        "KYC_OK": 0,
        "TAX_OK": 0,
        "TKTBM": 0,
        "RUNNING": 0,
        "NEEDS_ATTENTION": 0,
    }

    kw = (search_keyword or "").strip().lower()

    for name in profile_names:
        prof = profiles.get(name)
        if not prof:
            continue

        model = engine.get_cached(name) if engine and channel_counts is None else None
        if not model:
            model = build_row_model(name, prof, monetization_cache, channel_counts=channel_counts)
            if engine and channel_counts is None:
                engine.update_cache(name, model)

        # Nếu có từ khóa tìm kiếm, kiểm tra search_blob
        if kw and kw not in model.get("search_blob", ""):
            continue

        fk = model.get("filter_keys", {})
        counts["ALL"] += 1
        if fk.get("has_yt_channel"):
            counts["HAS_CHANNEL"] += 1
        if fk.get("is_cookie_live"):
            counts["COOKIE_LIVE"] += 1
        if fk.get("is_cookie_die"):
            counts["COOKIE_DIE"] += 1
        if fk.get("is_no_cookie"):
            counts["NO_COOKIE"] += 1
        if fk.get("is_kyc_ok"):
            counts["KYC_OK"] += 1
        if fk.get("is_tax_ok"):
            counts["TAX_OK"] += 1
        if fk.get("is_tktbm"):
            counts["TKTBM"] += 1
        if fk.get("is_running"):
            counts["RUNNING"] += 1

        last_err = str(prof.get("ui", {}).get("last_error", ""))
        if fk.get("is_cookie_die") or fk.get("is_tktbm") or last_err:
            counts["NEEDS_ATTENTION"] += 1

    return counts


def resolve_treeview_profile_name(
    profiles_map: Optional[Dict[str, Any]],
    iid: Any,
    tree_widget: Any = None,
) -> Optional[str]:
    """Resolve the canonical str profile name from a Tkinter Treeview item id.

    Tkinter's ``Treeview.item(iid, 'values')`` auto-coerces numeric-only strings
    to ``int`` (e.g. ``'00123'`` -> ``123``), breaking lookups in ``profiles``.
    Resolving via ``iid`` (which stores either the exact profile name or its
    ``account_uuid``) preserves exact string keys including leading zeros.
    """
    if iid is None:
        return None
    iid_str = str(iid)
    if profiles_map and iid_str in profiles_map:
        return iid_str
    if profiles_map:
        for prof_name, prof_data in profiles_map.items():
            cfg = prof_data.get("config", {}) if isinstance(prof_data, dict) else {}
            if str((cfg or {}).get("account_uuid") or "") == iid_str:
                return prof_name
    if tree_widget is not None:
        try:
            try:
                vals = tree_widget.item(iid, "values")
            except TypeError:
                vals = tree_widget.item(iid)
            if isinstance(vals, dict):
                vals = vals.get("values")
            if vals:
                fallback = str(vals[0])
                if not profiles_map or fallback in profiles_map:
                    return fallback
                return fallback
        except Exception:
            pass
    return None

