"""
app_ui.py - Shell và Bố cục Giao diện Người Dùng cho VIBE_AUTO_UPLOAD-LP.

Kiến trúc Sidebar Layout hiện đại:
- Sidebar (220px) bên trái: Logo, Profiles, YouTube Monitor, Batch, Lịch sử, Thu nhập, Projects list.
- Header Bar phía trên: Tên dự án đang chọn, Tìm kiếm nhanh, Zoom control, Compatibility frame.
- Workspace Container: Frame stacking chuyển đổi tức thì không rebuild YouTube views.
- Profiles Workspace: 4 Summary Cards, Toolbar hành động, Bảng Treeview hiện đại.
- Collapsible Log Drawer: Chứa 3 tabs log (Quan trọng, Lỗi, Chi tiết), thu gọn 34px.
- Bảo tồn 100% handler và widget dictionary contract cho main.py.
"""

from __future__ import annotations

import customtkinter as ctk
from tkinter import ttk, Menu
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable, Dict

from ui_components import (
    CollapsibleLogDrawer,
    ProjectList,
    SidebarButton,
    SummaryCard,
    UIThemeTokens,
)


TABLE_PRESETS = {
    "Vận hành (Mặc định)": ('name', 'tiktok', 'yt_channel', 'cookie_st', 'activity', 'proxy_region', 'upload', 'daily_limit'),
    "Hiệu suất / Kênh": ('name', 'tiktok', 'yt_channel', 'analytics', 'upload', 'daily_limit', 'cookie_st', 'activity'),
    "Kiếm tiền / Thuế": ('name', 'tiktok', 'monetization', 'cookie_st', 'activity', 'proxy_region'),
    "Tất cả cột": ('name', 'tiktok', 'yt_channel', 'cookie_st', 'activity', 'monetization', 'analytics', 'proxy_region', 'upload', 'daily_limit', 'folder', 'last_error'),
}


def configure_ttk_styles() -> None:
    style = ttk.Style()
    try:
        style.theme_use('clam')
    except Exception:
        pass

    style.configure(
        'Modern.Treeview',
        background='#ffffff',
        fieldbackground='#ffffff',
        foreground='#0f172a',
        rowheight=34,
        borderwidth=0,
        relief='flat',
        font=('Segoe UI', 10),
    )
    style.map(
        'Modern.Treeview',
        background=[('selected', '#2563eb')],
        foreground=[('selected', '#ffffff')],
    )
    style.configure(
        'Modern.Treeview.Heading',
        background='#f1f5f9',
        foreground='#0f172a',
        relief='flat',
        borderwidth=0,
        font=('Segoe UI Semibold', 10),
    )
    style.map('Modern.Treeview.Heading', background=[('active', '#e2e8f0')])
    style.configure(
        'Vertical.TScrollbar',
        gripcount=0,
        background='#cbd5e1',
        darkcolor='#cbd5e1',
        lightcolor='#cbd5e1',
        troughcolor='#f8fafc',
        bordercolor='#f8fafc',
        arrowcolor='#334155',
    )


def build_card(parent: Any, title: str, subtitle: str | None = None) -> ctk.CTkFrame:
    card = ctk.CTkFrame(parent, corner_radius=10, fg_color='#ffffff', border_width=1, border_color='#e2e8f0')
    header = ctk.CTkFrame(card, fg_color='transparent')
    header.pack(fill='x', padx=12, pady=(8, 6))
    ctk.CTkLabel(header, text=title, font=('Segoe UI Semibold', 14), text_color='#0f172a').pack(anchor='w')
    if subtitle:
        ctk.CTkLabel(header, text=subtitle, font=('Segoe UI', 11), text_color='#64748b').pack(anchor='w', pady=(2, 0))
    return card


def build_stat_card(parent: Any, title: str, value_var: Any, accent: str) -> ctk.CTkFrame:
    card = ctk.CTkFrame(parent, corner_radius=10, fg_color='#ffffff', border_width=1, border_color='#e2e8f0')
    ctk.CTkLabel(card, text=title, font=('Segoe UI', 11), text_color='#64748b').pack(anchor='w', padx=12, pady=(10, 2))
    ctk.CTkLabel(card, textvariable=value_var, font=('Segoe UI Semibold', 22), text_color=accent).pack(anchor='w', padx=12, pady=(0, 10))
    return card


def classify_log_message(message: str) -> tuple[str, str | None]:
    msg_lower = str(message).lower()
    base_tag = 'INFO'
    important_tag = None

    if any(x in msg_lower for x in ('error', 'failed', 'lỗi', 'thất bại', 'exception', 'resource low', 'mismatch')):
        base_tag = 'ERROR'
    elif any(x in msg_lower for x in ('warning', 'cảnh báo', 'timeout', 'đợi')):
        base_tag = 'WARN'

    if any(x in msg_lower for x in (
        'khởi động ok', 'đang dừng', 'đang đăng', 'đã gửi lệnh đăng', 'đã đăng video:',
        'đã đăng', 'đang theo dõi', 'proxy ok', 'đã đăng nhập',
        'đã nạp', 'đã mở', 'sẵn sàng'
    )):
        important_tag = 'INFO'

    if any(x in msg_lower for x in (
        'không đăng', 'mất kết nối', 'ngắt phiên', 'driver lỗi', 'proxy sai',
        'lỗi nghiêm trọng', 'exception init', 'lỗi khởi tạo', 'mismatch',
        'không thể khởi động', 'api check lỗi', 'lỗi batch start', 'timeout. dừng'
    )):
        important_tag = 'CRITICAL'
    elif base_tag in ('ERROR', 'WARN') and important_tag is None:
        important_tag = base_tag

    return base_tag, important_tag


def _open_overflow_menu(btn: Any, actions: list[tuple[str, Callable[[], None]]]) -> None:
    menu = None
    try:
        menu = Menu(btn.master, tearoff=0)
        for label, command in actions:
            menu.add_command(label=label, command=command)
        x = btn.winfo_rootx()
        y = btn.winfo_rooty() + btn.winfo_height()
        menu.tk_popup(x, y)
    finally:
        if menu is not None:
            try:
                menu.grab_release()
            except Exception:
                pass


def build_dashboard(root: Any, state: Dict[str, Any], handlers: Dict[str, Any]) -> Dict[str, Any]:
    """Khởi tạo toàn bộ giao diện Sidebar Layout và trả về dictionary widgets theo contract."""
    widgets: Dict[str, Any] = {}

    # Root Container: horizontal layout (Sidebar | Main Area)
    app_shell = ctk.CTkFrame(root, fg_color="transparent", corner_radius=0)
    app_shell.pack(fill="both", expand=True)
    widgets["main_container"] = app_shell

    # ==========================================================================
    # 1. SIDEBAR (Width: 220px, Dark Slate Theme)
    # ==========================================================================
    sidebar = ctk.CTkFrame(
        app_shell,
        width=220,
        corner_radius=0,
        fg_color=UIThemeTokens.BG_SIDEBAR,
    )
    sidebar.pack(side="left", fill="y")
    sidebar.pack_propagate(False)
    widgets["sidebar"] = sidebar

    # Logo & Brand Header
    logo_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
    logo_frame.pack(fill="x", padx=14, pady=(16, 12))
    ctk.CTkLabel(
        logo_frame,
        text="DONGLAO-TIKTOK",
        font=("Segoe UI Semibold", 13),
        text_color="#38bdf8",
        anchor="w",
    ).pack(anchor="w")
    ctk.CTkLabel(
        logo_frame,
        text="Automation & Studio Suite",
        font=("Segoe UI", 10),
        text_color="#64748b",
        anchor="w",
    ).pack(anchor="w", pady=(1, 0))

    # Navigation Menu Section
    nav_container = ctk.CTkFrame(sidebar, fg_color="transparent")
    nav_container.pack(fill="x", padx=10, pady=4)

    sidebar_buttons: Dict[str, SidebarButton] = {}

    btn_nav_profiles = SidebarButton(
        nav_container,
        text="Hồ Sơ (Profiles)",
        icon_text="👤",
    )
    btn_nav_profiles.pack(fill="x", pady=2)
    sidebar_buttons["profiles"] = btn_nav_profiles

    btn_nav_schedule = SidebarButton(
        nav_container,
        text="Lịch Đăng",
        icon_text="📅",
    )
    btn_nav_schedule.pack(fill="x", pady=2)
    sidebar_buttons["schedule"] = btn_nav_schedule
    sidebar_buttons["scheduler"] = btn_nav_schedule
    sidebar_buttons["auto_schedule"] = btn_nav_schedule

    btn_nav_youtube = SidebarButton(
        nav_container,
        text="YouTube Studio",
        icon_text="🎬",
    )
    btn_nav_youtube.pack(fill="x", pady=2)
    sidebar_buttons["youtube"] = btn_nav_youtube
    sidebar_buttons["batch"] = btn_nav_youtube
    sidebar_buttons["history"] = btn_nav_youtube

    btn_nav_monetization = SidebarButton(
        nav_container,
        text="Thu Nhập / KYC",
        icon_text="💰",
    )
    btn_nav_monetization.pack(fill="x", pady=2)
    sidebar_buttons["monetization"] = btn_nav_monetization

    btn_nav_statistics = SidebarButton(
        nav_container,
        text="Thống Kê",
        icon_text="📊",
    )
    btn_nav_statistics.pack(fill="x", pady=2)
    sidebar_buttons["statistics"] = btn_nav_statistics
    sidebar_buttons["stats"] = btn_nav_statistics

    btn_nav_guide = SidebarButton(
        nav_container,
        text="Hướng Dẫn",
        icon_text="📖",
    )
    btn_nav_guide.pack(fill="x", pady=2)
    sidebar_buttons["guide"] = btn_nav_guide

    btn_nav_dedup = SidebarButton(
        nav_container,
        text="Quét Trùng / Gậy",
        icon_text="🛡️",
    )
    btn_nav_dedup.pack(fill="x", pady=2)
    sidebar_buttons["dedup"] = btn_nav_dedup
    sidebar_buttons["watchdog"] = btn_nav_dedup

    # Projects List Section on Sidebar
    proj_header_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
    proj_header_frame.pack(fill="x", padx=12, pady=(16, 4))
    ctk.CTkLabel(
        proj_header_frame,
        text="📁 DỰ ÁN",
        font=("Segoe UI Semibold", 10),
        text_color="#94a3b8",
        anchor="w",
    ).pack(side="left")

    ctk.CTkButton(
        proj_header_frame,
        text="+",
        width=22,
        height=22,
        font=("Segoe UI Semibold", 11),
        fg_color="#334155",
        hover_color="#475569",
        command=handlers["create_project"],
    ).pack(side="right", padx=1)
    ctk.CTkButton(
        proj_header_frame,
        text="-",
        width=22,
        height=22,
        font=("Segoe UI Semibold", 11),
        fg_color="#ef4444",
        hover_color="#dc2626",
        command=handlers["delete_project"],
    ).pack(side="right", padx=1)

    def _on_sidebar_project_selected(proj_name: str) -> None:
        state["selected_project_var"].set(proj_name)

    project_list_view = ProjectList(
        sidebar,
        on_select_project=_on_sidebar_project_selected,
    )
    project_list_view.pack(fill="both", expand=True, padx=6, pady=2)
    widgets["project_list_view"] = project_list_view

    # Bottom Settings in Sidebar
    settings_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
    settings_frame.pack(side="bottom", fill="x", padx=10, pady=12)

    bypass_var = state.get("bypass_proxy_upload_var")
    if bypass_var is not None:
        switch_bypass = ctk.CTkSwitch(
            settings_frame,
            text="Bypass Proxy upload",
            variable=bypass_var,
            onvalue=True,
            offvalue=False,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_SIDEBAR,
            progress_color="#f59e0b",
            command=handlers.get("toggle_bypass_proxy_upload", lambda: None),
        )
        switch_bypass.pack(fill="x", padx=4, pady=(0, 8))
        widgets["switch_bypass_proxy_upload"] = switch_bypass

    overflow_actions = [
        ("Cập nhật phần mềm", handlers["check_update"]),
        ("License Bản Quyền", handlers["change_license_key"]),
        ("Reset Browser Cache", handlers["clean_browser"]),
        ("Thống Kê Tổng Quan", handlers["show_statistics_board"]),
    ]
    btn_settings = SidebarButton(
        settings_frame,
        text="Cài Đặt & Khác ⋯",
        icon_text="⚙️",
        command=lambda: _open_overflow_menu(btn_settings, overflow_actions),
    )
    btn_settings.pack(fill="x")

    # ==========================================================================
    # 2. MAIN CONTENT AREA (Header + Workspaces Stack + Log Drawer)
    # ==========================================================================
    main_area = ctk.CTkFrame(app_shell, fg_color=UIThemeTokens.BG_ROOT, corner_radius=0)
    main_area.pack(side="left", fill="both", expand=True)

    # Compatibility project dropdown (hidden unmapped frame for main.py contract preservation)
    hidden_compat_frame = ctk.CTkFrame(main_area, fg_color="transparent")
    project_dropdown = ctk.CTkComboBox(hidden_compat_frame, variable=state["selected_project_var"], width=10)
    widgets["project_dropdown"] = project_dropdown

    # Workspace View Container (Frame Stacking)
    workspace_container = ctk.CTkFrame(main_area, fg_color="transparent", corner_radius=0)
    workspace_container.pack(fill="both", expand=True, padx=10, pady=(10, 0))
    workspace_container.grid_rowconfigure(0, weight=1)
    workspace_container.grid_columnconfigure(0, weight=1)
    widgets["workspace_container"] = workspace_container

    # --------------------------------------------------------------------------
    # WORKSPACE 1: PROFILES WORKSPACE (Streamlined Top)
    # --------------------------------------------------------------------------
    profiles_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    profiles_workspace.grid(row=0, column=0, sticky="nsew")

    # Action Toolbar (Top Toolbar for Profiles)
    topbar = ctk.CTkFrame(profiles_workspace, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
    topbar.pack(fill="x", pady=(0, 8))
    widgets["topbar"] = topbar

    topbar_inner = ctk.CTkFrame(topbar, fg_color="transparent")
    topbar_inner.pack(fill="x", padx=8, pady=8)

    manage_left = ctk.CTkFrame(topbar_inner, fg_color="transparent")
    manage_left.pack(side="left", fill="x", expand=True)
    widgets["manage_frame"] = manage_left

    neutral = ("#64748b", "#475569")
    danger = ("#ef4444", "#dc2626")
    success = ("#16a34a", "#15803d")

    ctk.CTkButton(
        manage_left,
        text="Thêm",
        width=72,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=neutral[0],
        hover_color=neutral[1],
        command=handlers['add_profile'],
    ).pack(side="left", padx=3)

    ctk.CTkButton(
        manage_left,
        text="Login/Mở trình duyệt",
        width=165,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=neutral[0],
        hover_color=neutral[1],
        command=handlers['open_browser'],
    ).pack(side="left", padx=3)

    btn_check_cookie = ctk.CTkButton(
        manage_left,
        text="Check Cookie",
        width=104,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=("#7c3aed", "#6d28d9"),
        command=handlers['check_cookie_live'],
    )
    btn_check_cookie.pack(side="left", padx=3)
    widgets["btn_check_cookie"] = btn_check_cookie

    btn_check_info = ctk.CTkButton(
        manage_left,
        text="🔍 Check Thông Tin",
        width=125,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=("#2563eb", "#1d4ed8"),
        hover_color=("#1d4ed8", "#1e40af"),
        command=handlers.get('batch_check_tiktok_info', lambda: None),
    )
    btn_check_info.pack(side="left", padx=3)
    widgets["btn_check_info"] = btn_check_info

    btn_check_post = ctk.CTkButton(
        manage_left,
        text="🔁 Check Post",
        width=104,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=("#0284c7", "#0369a1"),
        hover_color=("#0369a1", "#075985"),
        command=handlers.get('check_profile_posts_dialog', lambda: None),
    )
    btn_check_post.pack(side="left", padx=3)
    widgets["btn_check_post"] = btn_check_post

    btn_schedule = ctk.CTkButton(
        manage_left,
        text="📅 Lên Lịch",
        width=95,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=("#059669", "#047857"),
        hover_color=("#047857", "#065f46"),
        command=handlers.get('open_schedule_modal', lambda: None),
    )
    btn_schedule.pack(side="left", padx=3)
    widgets["btn_schedule"] = btn_schedule

    btn_optimize = ctk.CTkButton(
        manage_left,
        text="⚡ Tối Ưu Tốc Độ",
        width=122,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=("#d97706", "#b45309"),
        hover_color=("#b45309", "#92400e"),
        command=handlers.get('batch_optimize_profiles', lambda: None),
    )
    btn_optimize.pack(side="left", padx=3)
    widgets["btn_optimize"] = btn_optimize

    overflow_actions = [
        ("🔍 Check Thông Tin (Offline)", handlers.get('batch_check_tiktok_info', lambda: None)),
        ("🔁 Check Post (Trùng/Shadow)", handlers.get('check_profile_posts_dialog', lambda: None)),
        ("👤 Check User (Đổi tên/Cooldown)", handlers.get('open_check_user_dialog', lambda: None)),
        ("🎯 Check Thưởng VPCS (CRP)", handlers.get('open_video_rank_dialog', lambda: None)),
        ("🔎 Check Trùng Kênh Công Khai", handlers.get('open_check_dup_dialog', lambda: None)),
        ("Sửa", handlers['edit_profile']),
        ("Chi tiết", handlers['view_profile_details']),
        ("Đổi tên", handlers['rename_profile']),
        ("Xóa", handlers['delete_profile']),
        ("Gán DA", handlers['assign_to_project']),
        ("🌐 Gán Proxy", handlers.get('batch_set_proxy', lambda: None)),
        ("📊 Đặt Limit/Ngày", handlers.get('batch_set_daily_limit', lambda: None)),
        ("🌐 Check Proxy", handlers.get('batch_check_selected_proxies', lambda: None)),
        ("Import", handlers['batch_add_profiles']),
        ("Export", handlers['export_profiles']),
        ("Thống kê", handlers['show_statistics_board']),
        ("Reset Browser", handlers['clean_browser']),
        ("License", handlers['change_license_key']),
        ("Cập nhật", handlers['check_update']),
    ]
    more_btn = ctk.CTkButton(
        manage_left,
        text="⋯",
        width=40,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color="#475569",
        hover_color="#334155",
        command=lambda: _open_overflow_menu(more_btn, overflow_actions),
    )
    more_btn.pack(side="left", padx=3)

    # Search Box on Profiles Toolbar
    search_var = state.get("filter_var")
    search_entry = ctk.CTkEntry(
        manage_left,
        textvariable=search_var,
        placeholder_text="🔍 Tìm hồ sơ, @tiktok, proxy...",
        width=190,
        height=32,
        font=UIThemeTokens.FONT_BODY,
        corner_radius=6,
    )
    search_entry.pack(side="left", padx=(8, 2))
    widgets["search_entry"] = search_entry

    btn_clear_search = ctk.CTkButton(
        manage_left,
        text="✕",
        width=26,
        height=32,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#cbd5e1",
        hover_color="#94a3b8",
        text_color="#1e293b",
        command=lambda: search_var.set("") if search_var else None,
    )
    btn_clear_search.pack(side="left", padx=(0, 6))

    # View Preset Selector via Treeview displaycolumns
    def _apply_table_preset(preset_name: str) -> None:
        if "tree" in widgets:
            t = widgets["tree"]
            cols = TABLE_PRESETS.get(preset_name, TABLE_PRESETS["Vận hành (Mặc định)"])
            t["displaycolumns"] = cols

    preset_menu = ctk.CTkOptionMenu(
        manage_left,
        values=list(TABLE_PRESETS.keys()),
        width=150,
        height=32,
        font=UIThemeTokens.FONT_BADGE,
        command=_apply_table_preset,
    )
    preset_menu.pack(side="left", padx=(0, 4))
    widgets["preset_menu"] = preset_menu

    control_frame = ctk.CTkFrame(topbar_inner, fg_color="transparent")
    control_frame.pack(side="right")
    widgets["control_frame"] = control_frame

    btn_start_selected = ctk.CTkButton(
        control_frame,
        text="Start chọn",
        width=94,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=success[0],
        hover_color=success[1],
        command=handlers['start_selected_batch'],
    )
    btn_start_selected.pack(side="left", padx=3)
    widgets["btn_start_selected"] = btn_start_selected

    btn_stop_selected = ctk.CTkButton(
        control_frame,
        text="Stop chọn",
        width=94,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=danger[0],
        hover_color=danger[1],
        command=handlers['stop_selected_batch'],
    )
    btn_stop_selected.pack(side="left", padx=3)
    widgets["btn_stop_selected"] = btn_stop_selected

    btn_start_all = ctk.CTkButton(
        control_frame,
        text="Start tất cả",
        width=102,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=success[0],
        hover_color=success[1],
        command=handlers['start_all_in_project'],
    )
    btn_start_all.pack(side="left", padx=3)
    widgets["btn_start_all"] = btn_start_all

    btn_stop_all = ctk.CTkButton(
        control_frame,
        text="Stop tất cả",
        width=102,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=danger[0],
        hover_color=danger[1],
        command=handlers['stop_all_in_project'],
    )
    btn_stop_all.pack(side="left", padx=3)
    widgets["btn_stop_all"] = btn_stop_all

    # Filter Chips Row for Profiles
    filter_chips_frame = ctk.CTkFrame(profiles_workspace, fg_color="transparent")
    filter_chips_frame.pack(fill="x", pady=(0, 6))

    active_chip_var = state.get("active_filter_chip", ctk.StringVar(value="ALL"))
    state["active_filter_chip"] = active_chip_var

    chip_buttons: Dict[str, ctk.CTkButton] = {}
    chips = [
        ("ALL", "Tất Cả"),
        ("HAS_CHANNEL", "📺 Có Kênh YT"),
        ("COOKIE_LIVE", "🟢 Cookie Sống"),
        ("COOKIE_DIE", "🔴 Cookie Die"),
        ("NO_COOKIE", "⚪ Chưa Có Cookie"),
        ("KYC_OK", "🟢 Đã KYC"),
        ("TAX_OK", "🟢 Đã Khai Thuế"),
        ("TKTBM", "🔴 TKTBM (Bảo Mật)"),
        ("RUNNING", "⚡ Đang Chạy"),
        ("NEEDS_ATTENTION", "⚠️ Cần Xử Lý"),
    ]

    def _select_filter_chip(chip_key: str) -> None:
        active_chip_var.set(chip_key)
        for key, btn in chip_buttons.items():
            if key == chip_key:
                btn.configure(fg_color="#2563eb", text_color="#ffffff")
            else:
                btn.configure(fg_color="#e2e8f0", text_color="#334155")
        if "apply_filter_chip" in handlers:
            handlers["apply_filter_chip"](chip_key)

    for key, label in chips:
        btn = ctk.CTkButton(
            filter_chips_frame,
            text=label,
            height=26,
            font=("Segoe UI Semibold", 9),
            corner_radius=13,
            fg_color="#2563eb" if key == "ALL" else "#e2e8f0",
            text_color="#ffffff" if key == "ALL" else "#334155",
            hover_color="#3b82f6" if key == "ALL" else "#cbd5e1",
            command=lambda k=key: _select_filter_chip(k),
        )
        btn.pack(side="left", padx=2)
        chip_buttons[key] = btn
    widgets["filter_chip_buttons"] = chip_buttons

    def update_filter_chip_badges(counts: Dict[str, int]) -> None:
        chip_labels = {
            "ALL": f"Tất Cả ({counts.get('ALL', 0)})",
            "HAS_CHANNEL": f"📺 Có Kênh ({counts.get('HAS_CHANNEL', 0)})",
            "COOKIE_LIVE": f"🟢 Cookie Sống ({counts.get('COOKIE_LIVE', 0)})",
            "COOKIE_DIE": f"🔴 Cookie Die ({counts.get('COOKIE_DIE', 0)})",
            "NO_COOKIE": f"⚪ Chưa Có ({counts.get('NO_COOKIE', 0)})",
            "KYC_OK": f"🟢 Đã KYC ({counts.get('KYC_OK', 0)})",
            "TAX_OK": f"🟢 Đã Thuế ({counts.get('TAX_OK', 0)})",
            "TKTBM": f"🔴 TKTBM ({counts.get('TKTBM', 0)})",
            "RUNNING": f"⚡ Đang Chạy ({counts.get('RUNNING', 0)})",
            "NEEDS_ATTENTION": f"⚠️ Cần Xử Lý ({counts.get('NEEDS_ATTENTION', 0)})",
        }
        for k, btn in chip_buttons.items():
            if k in chip_labels:
                btn.configure(text=chip_labels[k])
    widgets["update_filter_chip_badges"] = update_filter_chip_badges

    # Contextual Bulk Action Bar (Hiển thị khi chọn >= 1 hồ sơ)
    bulk_action_bar = ctk.CTkFrame(
        profiles_workspace,
        corner_radius=8,
        fg_color="#1e293b",
        height=38,
        border_width=1,
        border_color="#334155",
    )
    widgets["bulk_action_bar"] = bulk_action_bar

    lbl_bulk_selected = ctk.CTkLabel(
        bulk_action_bar,
        text="Đã chọn: 0 hồ sơ",
        font=UIThemeTokens.FONT_BUTTON,
        text_color="#38bdf8",
    )
    lbl_bulk_selected.pack(side="left", padx=(12, 10))
    widgets["lbl_bulk_selected"] = lbl_bulk_selected

    ctk.CTkButton(
        bulk_action_bar,
        text="▶ Bắt đầu",
        width=78,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#16a34a",
        hover_color="#15803d",
        command=handlers['start_selected_batch'],
    ).pack(side="left", padx=2)

    ctk.CTkButton(
        bulk_action_bar,
        text="■ Dừng",
        width=70,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#ef4444",
        hover_color="#dc2626",
        command=handlers['stop_selected_batch'],
    ).pack(side="left", padx=2)

    ctk.CTkButton(
        bulk_action_bar,
        text="🌐 Browser",
        width=85,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#475569",
        hover_color="#334155",
        command=handlers['open_browser'],
    ).pack(side="left", padx=2)

    ctk.CTkButton(
        bulk_action_bar,
        text="🔍 Check Cookie",
        width=100,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#7c3aed",
        hover_color="#6d28d9",
        command=handlers['check_cookie_live'],
    ).pack(side="left", padx=2)

    ctk.CTkButton(
        bulk_action_bar,
        text="📅 Lên Lịch",
        width=80,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="#059669",
        hover_color="#047857",
        command=handlers.get('open_schedule_modal', lambda: None),
    ).pack(side="left", padx=2)

    def _clear_tree_selection():
        if "tree" in widgets:
            t = widgets["tree"]
            t.selection_remove(t.selection())
            _update_bulk_action_bar()

    ctk.CTkButton(
        bulk_action_bar,
        text="✕ Bỏ chọn",
        width=75,
        height=28,
        font=UIThemeTokens.FONT_BADGE,
        fg_color="transparent",
        text_color="#94a3b8",
        hover_color="#334155",
        command=_clear_tree_selection,
    ).pack(side="right", padx=(0, 10))

    # Profile Treeview Table Card (layout weight=78, weight=22)
    table_card = build_card(profiles_workspace, "Danh sách hồ sơ")
    table_card.pack(fill="both", expand=True, pady=(0, 6))

    table_frame = ctk.CTkFrame(table_card, fg_color="transparent")
    table_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
    table_frame.grid_rowconfigure(0, weight=1)
    table_frame.grid_columnconfigure(0, weight=1)
    table_frame.grid_columnconfigure(2, weight=0)

    tree = ttk.Treeview(
        table_frame,
        style="Modern.Treeview",
        columns=('name', 'tiktok', 'cookie_st', 'activity', 'monetization', 'analytics', 'proxy_region', 'upload', 'folder', 'last_error', 'yt_channel', 'daily_limit'),
        show="headings",
        selectmode="extended",
    )
    tree.heading('name', text='Tên Hồ Sơ', command=lambda: handlers['sort_tree'](tree, 'name', False))
    tree.heading('tiktok', text='TikTok ID', command=lambda: handlers['sort_tree'](tree, 'tiktok', False))
    tree.heading('cookie_st', text='Cookie', command=lambda: handlers['sort_tree'](tree, 'cookie_st', False))
    tree.heading('activity', text='Trạng Thái', command=lambda: handlers['sort_tree'](tree, 'activity', False))
    tree.heading('monetization', text='Kiếm Tiền / KYC', command=lambda: handlers['sort_tree'](tree, 'monetization', False))
    tree.heading('analytics', text='Views 30D | Follow', command=lambda: handlers['sort_tree'](tree, 'analytics', False))
    tree.heading('proxy_region', text='Proxy / Vùng', command=lambda: handlers['sort_tree'](tree, 'proxy_region', False))
    tree.heading('upload', text='Tiến Độ Đăng', command=lambda: handlers['sort_tree'](tree, 'upload', False))
    tree.heading('folder', text='Thư Mục Video', command=lambda: handlers['sort_tree'](tree, 'folder', False))
    tree.heading('last_error', text='Chi Tiết Lỗi', command=lambda: handlers['sort_tree'](tree, 'last_error', False))
    tree.heading('yt_channel', text='Kênh YT', command=lambda: handlers['sort_tree'](tree, 'yt_channel', False))
    tree.heading('daily_limit', text='Limit/Ngày', command=lambda: handlers['sort_tree'](tree, 'daily_limit', False))

    tree.column('name', width=140, minwidth=100, stretch=False)
    tree.column('tiktok', width=125, minwidth=90, anchor='center', stretch=False)
    tree.column('cookie_st', width=105, minwidth=85, anchor='center', stretch=False)
    tree.column('activity', width=110, minwidth=95, anchor='center', stretch=False)
    tree.column('monetization', width=130, minwidth=100, anchor='center', stretch=False)
    tree.column('analytics', width=165, minwidth=130, anchor='center', stretch=False)
    tree.column('proxy_region', width=140, minwidth=100, anchor='center', stretch=False)
    tree.column('upload', width=145, minwidth=110, anchor='center', stretch=False)
    tree.column('folder', width=130, minwidth=80, stretch=False)
    tree.column('last_error', width=170, minwidth=100, stretch=True)
    tree.column('yt_channel', width=92, minwidth=75, anchor='center', stretch=False)
    tree.column('daily_limit', width=95, minwidth=80, anchor='center', stretch=False)

    # Đặt mặc định 6 cột cốt lõi (~810px) cho Chế độ Vận hành
    tree["displaycolumns"] = TABLE_PRESETS["Vận hành (Mặc định)"]

    tree.grid(row=0, column=0, sticky="nsew")
    vsb = ttk.Scrollbar(table_frame, style='Vertical.TScrollbar', orient='vertical', command=tree.yview)
    vsb.grid(row=0, column=1, sticky='ns')
    hsb = ttk.Scrollbar(table_frame, orient='horizontal', command=tree.xview)
    hsb.grid(row=1, column=0, sticky='ew')
    tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
    widgets["tree"] = tree

    # Side Detail Drawer (Slide-out panel cạnh phải bảng)
    drawer_frame = ctk.CTkFrame(
        table_frame,
        width=340,
        corner_radius=10,
        fg_color=UIThemeTokens.BG_CARD,
        border_width=1,
        border_color=UIThemeTokens.BORDER_LIGHT,
    )
    drawer_frame.grid(row=0, column=2, rowspan=2, sticky="nsew", padx=(8, 0))
    drawer_frame.grid_propagate(False)
    drawer_frame.grid_remove()  # Ẩn ban đầu
    widgets["drawer_frame"] = drawer_frame

    # Header của Drawer
    d_header = ctk.CTkFrame(drawer_frame, fg_color="transparent")
    d_header.pack(fill="x", padx=10, pady=(8, 4))
    d_title_lbl = ctk.CTkLabel(d_header, text="Chi Tiết Hồ Sơ", font=("Segoe UI Semibold", 13), text_color=UIThemeTokens.TEXT_PRIMARY)
    d_title_lbl.pack(side="left")
    d_close_btn = ctk.CTkButton(
        d_header, text="✕", width=26, height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="transparent", text_color="#64748b", hover_color="#cbd5e1",
        command=lambda: drawer_frame.grid_remove()
    )
    d_close_btn.pack(side="right")

    # Nội dung cuộn của Drawer
    d_scroll = ctk.CTkScrollableFrame(drawer_frame, fg_color="transparent")
    d_scroll.pack(fill="both", expand=True, padx=6, pady=4)

    d_tiktok_lbl = ctk.CTkLabel(d_scroll, text="TikTok ID: --", font=UIThemeTokens.FONT_BODY, text_color="#2563eb", anchor="w")
    d_tiktok_lbl.pack(fill="x", padx=4, pady=(2, 6))

    # Card Trạng Thái
    d_card_status = ctk.CTkFrame(d_scroll, fg_color="#f8fafc", corner_radius=6, border_width=1, border_color="#e2e8f0")
    d_card_status.pack(fill="x", pady=4)
    d_badge_cookie = ctk.CTkLabel(d_card_status, text="Cookie: --", font=UIThemeTokens.FONT_SUBTITLE, anchor="w")
    d_badge_cookie.pack(fill="x", padx=8, pady=(4, 2))
    d_badge_act = ctk.CTkLabel(d_card_status, text="Trạng thái: --", font=UIThemeTokens.FONT_SUBTITLE, anchor="w")
    d_badge_act.pack(fill="x", padx=8, pady=2)
    d_badge_mono = ctk.CTkLabel(d_card_status, text="Kiếm tiền: --", font=UIThemeTokens.FONT_SUBTITLE, anchor="w")
    d_badge_mono.pack(fill="x", padx=8, pady=(2, 4))

    # Card Video Folder
    d_card_folder = ctk.CTkFrame(d_scroll, fg_color="#f8fafc", corner_radius=6, border_width=1, border_color="#e2e8f0")
    d_card_folder.pack(fill="x", pady=4)
    ctk.CTkLabel(d_card_folder, text="📁 Thư Mục Video:", font=("Segoe UI Semibold", 10), text_color="#334155", anchor="w").pack(fill="x", padx=8, pady=(6, 2))
    d_folder_lbl = ctk.CTkLabel(d_card_folder, text="--", font=UIThemeTokens.FONT_BADGE, text_color="#64748b", wraplength=300, justify="left", anchor="w")
    d_folder_lbl.pack(fill="x", padx=8, pady=(0, 6))
    ctk.CTkButton(
        d_card_folder, text="📂 Mở Thư Mục Video", height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="#0284c7", hover_color="#0369a1",
        command=lambda: handlers.get('open_video_folder', lambda: None)()
    ).pack(fill="x", padx=8, pady=(0, 6))

    # Card Lỗi Gần Nhất
    d_card_err = ctk.CTkFrame(d_scroll, fg_color="#f8fafc", corner_radius=6, border_width=1, border_color="#e2e8f0")
    d_card_err.pack(fill="x", pady=4)
    ctk.CTkLabel(d_card_err, text="⚠️ Chi Tiết Lỗi:", font=("Segoe UI Semibold", 10), text_color="#dc2626", anchor="w").pack(fill="x", padx=8, pady=(6, 2))
    d_err_text = ScrolledText(d_card_err, height=4, font=("Segoe UI", 9), relief="flat", borderwidth=0, wrap="word", bg="#f1f5f9", fg="#0f172a")
    d_err_text.pack(fill="x", padx=8, pady=(0, 6))

    # Card Proxy & Mạng
    d_card_net = ctk.CTkFrame(d_scroll, fg_color="#f8fafc", corner_radius=6, border_width=1, border_color="#e2e8f0")
    d_card_net.pack(fill="x", pady=4)
    d_proxy_lbl = ctk.CTkLabel(d_card_net, text="Proxy: --", font=UIThemeTokens.FONT_SUBTITLE, anchor="w")
    d_proxy_lbl.pack(fill="x", padx=8, pady=(6, 4))
    d_net_btns = ctk.CTkFrame(d_card_net, fg_color="transparent")
    d_net_btns.pack(fill="x", padx=8, pady=(0, 6))
    ctk.CTkButton(
        d_net_btns, text="📋 Copy Proxy", height=24, font=UIThemeTokens.FONT_BADGE,
        fg_color="#475569", hover_color="#334155",
        command=lambda: handlers.get('copy_proxy_string', lambda: None)()
    ).pack(side="left", expand=True, fill="x", padx=(0, 2))
    ctk.CTkButton(
        d_net_btns, text="📋 Copy UID", height=24, font=UIThemeTokens.FONT_BADGE,
        fg_color="#475569", hover_color="#334155",
        command=lambda: handlers.get('copy_tiktok_uid', lambda: None)()
    ).pack(side="left", expand=True, fill="x", padx=(2, 0))

    # Quick Actions cuối Drawer
    d_act_frame = ctk.CTkFrame(drawer_frame, fg_color="transparent")
    d_act_frame.pack(fill="x", padx=10, pady=(4, 8))
    ctk.CTkButton(
        d_act_frame, text="🌐 Mở Trình Duyệt", height=28, font=UIThemeTokens.FONT_BADGE,
        fg_color="#0284c7", hover_color="#0369a1", command=handlers['open_browser']
    ).pack(side="left", expand=True, fill="x", padx=(0, 2))
    ctk.CTkButton(
        d_act_frame, text="⚙️ Cấu Hình", height=28, font=UIThemeTokens.FONT_BADGE,
        fg_color="#475569", hover_color="#334155", command=handlers['edit_profile']
    ).pack(side="left", expand=True, fill="x", padx=(2, 0))

    def _show_drawer_for_profile(p_name: str) -> None:
        if not p_name:
            return
        info = handlers.get('get_profile_drawer_info', lambda p: {})(p_name)
        if not info:
            info = {"name": p_name, "tiktok_id": "", "folder_path": "", "last_error": "", "cookie_badge": "", "activity_badge": "", "mono_badge": "", "proxy_badge": ""}

        d_title_lbl.configure(text=f"👤 {p_name}")
        d_tiktok_lbl.configure(text=f"TikTok ID: {info.get('tiktok_id', '')}")
        d_badge_cookie.configure(text=f"Cookie: {info.get('cookie_badge', '')}")
        d_badge_act.configure(text=f"Trạng thái: {info.get('activity_badge', '')}")
        d_badge_mono.configure(text=f"Kiếm tiền: {info.get('mono_badge', '')}")
        d_proxy_lbl.configure(text=f"Proxy: {info.get('proxy_badge', '')}")

        folder = info.get('folder_path', '')
        d_folder_lbl.configure(text=folder if folder else "Chưa chọn thư mục video")

        err = info.get('last_error', '')
        d_err_text.configure(state="normal")
        d_err_text.delete("1.0", "end")
        d_err_text.insert("1.0", err if err else "Không có lỗi nào.")
        d_err_text.configure(state="disabled")

        drawer_frame.grid()

    widgets["show_drawer_for_profile"] = _show_drawer_for_profile

    def _resolve_selected_name(iid):
        resolver = handlers.get('resolve_tree_profile_name')
        if resolver:
            resolved = resolver(iid)
            if resolved:
                return resolved
        try:
            vals = tree.item(iid, "values")
        except TypeError:
            vals = tree.item(iid)
        if isinstance(vals, dict):
            vals = vals.get("values")
        return str(vals[0]) if vals else ""

    # Đồng bộ Bulk Action Bar và Drawer khi người dùng chọn dòng
    def _update_bulk_action_bar(event=None):
        sel = tree.selection()
        count = len(sel)
        if count > 0:
            lbl_bulk_selected.configure(text=f"Đã chọn: {count} hồ sơ")
            if not bulk_action_bar.winfo_ismapped():
                bulk_action_bar.pack(fill="x", pady=(0, 6), after=filter_chips_frame)
            if count == 1 and drawer_frame.winfo_ismapped():
                try:
                    p_name = _resolve_selected_name(sel[0])
                    _show_drawer_for_profile(p_name)
                except Exception:
                    pass
        else:
            if bulk_action_bar.winfo_ismapped():
                bulk_action_bar.pack_forget()

    tree.bind("<<TreeviewSelect>>", _update_bulk_action_bar, add="+")

    # Double-click và phím Enter mở Drawer chi tiết
    def _on_tree_double_click(event):
        sel = tree.selection()
        if sel:
            p_name = _resolve_selected_name(sel[0])
            _show_drawer_for_profile(p_name)

    def _on_tree_enter(event):
        sel = tree.selection()
        if sel:
            p_name = _resolve_selected_name(sel[0])
            _show_drawer_for_profile(p_name)
        return "break"

    tree.bind("<Double-1>", _on_tree_double_click, add="+")
    tree.bind("<Return>", _on_tree_enter, add="+")
    tree.bind("<KP_Enter>", _on_tree_enter, add="+")

    # Phím tắt Ctrl+F đưa con trỏ vào ô tìm kiếm
    def _focus_search(event=None):
        if "search_entry" in widgets:
            widgets["search_entry"].focus_set()
            return "break"

    root.bind("<Control-f>", _focus_search, add="+")
    root.bind("<Control-F>", _focus_search, add="+")

    # Phím tắt Escape đóng Drawer hoặc bỏ chọn hàng
    def _on_escape(event=None):
        if drawer_frame.winfo_ismapped():
            drawer_frame.grid_remove()
            return "break"
        if tree.selection():
            tree.selection_remove(tree.selection())
            _update_bulk_action_bar()
            return "break"

    root.bind("<Escape>", _on_escape, add="+")

    # Pagination Bar (Dưới đáy bảng hồ sơ)
    pagination_bar = ctk.CTkFrame(table_card, fg_color="transparent", height=32)
    pagination_bar.pack(fill="x", padx=10, pady=(0, 6), side="bottom")

    # Left: Page size selector
    p_left = ctk.CTkFrame(pagination_bar, fg_color="transparent")
    p_left.pack(side="left")
    ctk.CTkLabel(p_left, text="Hiển thị:", font=UIThemeTokens.FONT_SUBTITLE, text_color=UIThemeTokens.TEXT_MUTED).pack(side="left", padx=(0, 6))
    page_size_menu = ctk.CTkOptionMenu(
        p_left,
        values=["10 / trang", "25 / trang", "50 / trang", "100 / trang", "200 / trang", "Tất cả"],
        width=115,
        height=26,
        font=UIThemeTokens.FONT_BADGE,
        command=lambda val: handlers.get("change_page_size", lambda v: None)(val),
    )
    page_size_menu.pack(side="left")
    default_page_size = "50 / trang"
    if "page_size_var" in state and hasattr(state["page_size_var"], "get"):
        default_page_size = state["page_size_var"].get() or "50 / trang"
    page_size_menu.set(default_page_size)
    widgets["pagination_page_size_menu"] = page_size_menu

    # Right: Pagination navigation buttons & label
    p_right = ctk.CTkFrame(pagination_bar, fg_color="transparent")
    p_right.pack(side="right")

    btn_first = ctk.CTkButton(
        p_right, text="⏮", width=30, height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="#f1f5f9", text_color=UIThemeTokens.TEXT_PRIMARY, hover_color="#e2e8f0",
        command=lambda: handlers.get("go_first_page", lambda: None)(),
    )
    btn_first.pack(side="left", padx=2)
    widgets["pagination_btn_first"] = btn_first

    btn_prev = ctk.CTkButton(
        p_right, text="◀", width=30, height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="#f1f5f9", text_color=UIThemeTokens.TEXT_PRIMARY, hover_color="#e2e8f0",
        command=lambda: handlers.get("go_prev_page", lambda: None)(),
    )
    btn_prev.pack(side="left", padx=2)
    widgets["pagination_btn_prev"] = btn_prev

    page_info_label = ctk.CTkLabel(
        p_right, text="Trang 1 / 1 (Tổng 0 hồ sơ)", font=UIThemeTokens.FONT_BODY,
        text_color=UIThemeTokens.TEXT_PRIMARY,
    )
    page_info_label.pack(side="left", padx=10)
    widgets["pagination_page_info_label"] = page_info_label

    btn_next = ctk.CTkButton(
        p_right, text="▶", width=30, height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="#f1f5f9", text_color=UIThemeTokens.TEXT_PRIMARY, hover_color="#e2e8f0",
        command=lambda: handlers.get("go_next_page", lambda: None)(),
    )
    btn_next.pack(side="left", padx=2)
    widgets["pagination_btn_next"] = btn_next

    btn_last = ctk.CTkButton(
        p_right, text="⏭", width=30, height=26, font=UIThemeTokens.FONT_BADGE,
        fg_color="#f1f5f9", text_color=UIThemeTokens.TEXT_PRIMARY, hover_color="#e2e8f0",
        command=lambda: handlers.get("go_last_page", lambda: None)(),
    )
    btn_last.pack(side="left", padx=2)
    widgets["pagination_btn_last"] = btn_last

    # --------------------------------------------------------------------------
    # WORKSPACE SCHEDULE: AUTO SCHEDULE WORKSPACE (LAZY-BUILT ON FIRST VISIT)
    # --------------------------------------------------------------------------
    schedule_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    schedule_workspace.grid(row=0, column=0, sticky="nsew")
    schedule_workspace.grid_remove()
    schedule_workspace.grid_rowconfigure(0, weight=1)
    schedule_workspace.grid_columnconfigure(0, weight=1)
    widgets["schedule_view"] = None

    def _ensure_schedule_view():
        existing = widgets.get("schedule_view")
        if existing is not None:
            return existing
        if "schedule_view_builder" in handlers and callable(handlers["schedule_view_builder"]):
            view = handlers["schedule_view_builder"](schedule_workspace)
            view.pack(fill="both", expand=True)
            widgets["schedule_view"] = view
            return view
        return None

    # --------------------------------------------------------------------------
    # WORKSPACE 2: YOUTUBE STUDIO (UNIFIED WORKSPACE WITH LAZY SUB-TABS)
    # --------------------------------------------------------------------------
    youtube_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    youtube_workspace.grid(row=0, column=0, sticky="nsew")
    youtube_workspace.grid_remove()
    youtube_workspace.grid_rowconfigure(1, weight=1)
    youtube_workspace.grid_columnconfigure(0, weight=1)

    # Sub-tab Navigation Bar
    yt_subtab_bar = ctk.CTkFrame(youtube_workspace, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT, height=40)
    yt_subtab_bar.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 4))

    yt_subtab_buttons: Dict[str, ctk.CTkButton] = {}
    yt_subtabs = [
        ("monitor", "📡 Giám Sát Tự Động"),
        ("batch", "📦 Tải Hàng Loạt"),
        ("history", "📜 Lịch Sử Video"),
        ("api_polling", "⚡ API & Quét Video"),
    ]

    # Sub-tab Content Container
    yt_content_container = ctk.CTkFrame(youtube_workspace, fg_color="transparent")
    yt_content_container.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))
    yt_content_container.grid_rowconfigure(0, weight=1)
    yt_content_container.grid_columnconfigure(0, weight=1)

    subtab_monitor_frame = ctk.CTkFrame(yt_content_container, fg_color="transparent")
    subtab_monitor_frame.grid(row=0, column=0, sticky="nsew")

    subtab_batch_frame = ctk.CTkFrame(yt_content_container, fg_color="transparent")
    subtab_batch_frame.grid(row=0, column=0, sticky="nsew")
    subtab_batch_frame.grid_remove()

    subtab_history_frame = ctk.CTkFrame(yt_content_container, fg_color="transparent")
    subtab_history_frame.grid(row=0, column=0, sticky="nsew")
    subtab_history_frame.grid_remove()

    subtab_api_frame = ctk.CTkFrame(yt_content_container, fg_color="transparent")
    subtab_api_frame.grid(row=0, column=0, sticky="nsew")
    subtab_api_frame.grid_remove()

    widgets["youtube_monitor_view"] = None
    widgets["batch_download_view"] = None
    widgets["activity_view"] = None
    widgets["api_polling_view"] = None

    yt_subtab_frames = {
        "api_polling": subtab_api_frame,
        "monitor": subtab_monitor_frame,
        "batch": subtab_batch_frame,
        "history": subtab_history_frame,
    }
    _active_yt_subtab = ["monitor"]

    def _ensure_youtube_subtab(subtab_key: str) -> None:
        if subtab_key == "monitor" and widgets.get("youtube_monitor_view") is None:
            from youtube_monitor.ui import YouTubeMonitorView
            yt_handlers = dict(handlers.get('youtube_monitor', {}))
            yt_handlers["open_api_polling"] = lambda: _switch_youtube_subtab("api_polling")
            view = YouTubeMonitorView(subtab_monitor_frame, yt_handlers)
            view.pack(fill="both", expand=True)
            widgets["youtube_monitor_view"] = view
        elif subtab_key == "batch" and widgets.get("batch_download_view") is None:
            from youtube_monitor.batch_view import BatchDownloadView
            view = BatchDownloadView(subtab_batch_frame, handlers.get('youtube_monitor', {}))
            view.pack(fill="both", expand=True)
            widgets["batch_download_view"] = view
        elif subtab_key == "history" and widgets.get("activity_view") is None:
            from youtube_monitor.activity_view import ActivityLogView
            view = ActivityLogView(subtab_history_frame, handlers.get('activity', {}))
            view.pack(fill="both", expand=True)
            widgets["activity_view"] = view
        elif subtab_key == "api_polling" and widgets.get("api_polling_view") is None:
            from youtube_monitor.polling_ui import ApiPollingView
            view = ApiPollingView(subtab_api_frame)
            view.pack(fill="both", expand=True)
            widgets["api_polling_view"] = view

    def _switch_youtube_subtab(subtab_key: str) -> None:
        if subtab_key not in yt_subtab_frames:
            subtab_key = "monitor"
        _active_yt_subtab[0] = subtab_key
        _ensure_youtube_subtab(subtab_key)
        for key, frame in yt_subtab_frames.items():
            btn = yt_subtab_buttons.get(key)
            if key == subtab_key:
                frame.grid()
                if btn:
                    btn.configure(fg_color=UIThemeTokens.ACCENT_PRIMARY, text_color="#ffffff", hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER)
            else:
                frame.grid_remove()
                if btn:
                    btn.configure(fg_color=UIThemeTokens.BG_HOVER, text_color=UIThemeTokens.TEXT_PRIMARY, hover_color=UIThemeTokens.BORDER_LIGHT)

    for key, label in yt_subtabs:
        btn = ctk.CTkButton(
            yt_subtab_bar,
            text=label,
            height=28,
            font=UIThemeTokens.FONT_BUTTON,
            corner_radius=6,
            fg_color=UIThemeTokens.ACCENT_PRIMARY if key == "monitor" else UIThemeTokens.BG_HOVER,
            text_color="#ffffff" if key == "monitor" else UIThemeTokens.TEXT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER if key == "monitor" else UIThemeTokens.BORDER_LIGHT,
            command=lambda k=key: _switch_youtube_subtab(k),
        )
        btn.pack(side="left", padx=4, pady=6)
        yt_subtab_buttons[key] = btn

    widgets["switch_youtube_subtab"] = _switch_youtube_subtab

    # --------------------------------------------------------------------------
    # WORKSPACE 5: MONETIZATION WORKSPACE
    # --------------------------------------------------------------------------
    monetization_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    monetization_workspace.grid(row=0, column=0, sticky="nsew")
    monetization_workspace.grid_remove()

    # Monetization Summary Row (5 KPI Cards)
    mono_summary_row = ctk.CTkFrame(monetization_workspace, fg_color="transparent")
    mono_summary_row.pack(fill="x", pady=(0, 8))
    mono_summary_row.grid_columnconfigure((0, 1, 2, 3, 4), weight=1, uniform="mono_stat")

    mono_total_balance_var = state.get("mono_total_balance_var", ctk.StringVar(value="$0.00"))
    mono_crp_count_var = state.get("mono_crp_count_var", ctk.StringVar(value="0 Acc"))
    mono_kyc_count_var = state.get("mono_kyc_count_var", ctk.StringVar(value="0 Acc"))
    mono_tax_count_var = state.get("mono_tax_count_var", ctk.StringVar(value="0 Acc"))
    mono_tktbm_count_var = state.get("mono_tktbm_count_var", ctk.StringVar(value="0 Acc"))
    mono_ready_count_var = state.get("mono_ready_count_var", ctk.StringVar(value="0"))
    mono_action_needed_var = state.get("mono_action_needed_var", ctk.StringVar(value="0"))

    card_m_balance = SummaryCard(mono_summary_row, title="Tổng Số Dư Khả Dụng", value_var=mono_total_balance_var, accent_color="#10b981")
    card_m_balance.grid(row=0, column=0, padx=(0, 3), sticky="nsew")

    card_m_crp = SummaryCard(mono_summary_row, title="Quỹ Kiếm Tiền (CRP)", value_var=mono_crp_count_var, accent_color="#3b82f6")
    card_m_crp.grid(row=0, column=1, padx=3, sticky="nsew")

    card_m_kyc = SummaryCard(mono_summary_row, title="Đã KYC Danh Tính", value_var=mono_kyc_count_var, accent_color="#8b5cf6")
    card_m_kyc.grid(row=0, column=2, padx=3, sticky="nsew")

    card_m_tax = SummaryCard(mono_summary_row, title="Đã Khai Báo Thuế", value_var=mono_tax_count_var, accent_color="#06b6d4")
    card_m_tax.grid(row=0, column=3, padx=3, sticky="nsew")

    card_m_tktbm = SummaryCard(mono_summary_row, title="TKTBM / Cảnh Báo", value_var=mono_tktbm_count_var, accent_color="#ef4444")
    card_m_tktbm.grid(row=0, column=4, padx=(3, 0), sticky="nsew")

    widgets["mono_summary_cards"] = {
        "balance": card_m_balance,
        "crp": card_m_crp,
        "kyc": card_m_kyc,
        "tax": card_m_tax,
        "tktbm": card_m_tktbm,
    }

    # Monetization Toolbar
    mono_toolbar = ctk.CTkFrame(monetization_workspace, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
    mono_toolbar.pack(fill="x", pady=(0, 8))

    mono_tb_inner = ctk.CTkFrame(mono_toolbar, fg_color="transparent")
    mono_tb_inner.pack(fill="x", padx=8, pady=8)

    ctk.CTkButton(
        mono_tb_inner,
        text="🔄 Cập Nhật Tất Cả",
        width=130,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color=UIThemeTokens.ACCENT_PRIMARY,
        hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
        command=handlers.get('refresh_all_monetization', lambda: None),
    ).pack(side="left", padx=3)

    ctk.CTkButton(
        mono_tb_inner,
        text="📊 Cập Nhật Views & Follower",
        width=145,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color="#7c3aed",
        hover_color="#6d28d9",
        command=handlers.get('refresh_selected_analytics', lambda: None),
    ).pack(side="left", padx=3)

    ctk.CTkButton(
        mono_tb_inner,
        text="🔄 Cập Nhật Đã Chọn",
        width=130,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color="#475569",
        hover_color="#334155",
        command=handlers.get('refresh_selected_monetization', lambda: None),
    ).pack(side="left", padx=3)

    ctk.CTkButton(
        mono_tb_inner,
        text="🔍 Xem Chi Tiết",
        width=110,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color="#0284c7",
        hover_color="#0369a1",
        command=handlers.get('view_monetization_details', lambda: None),
    ).pack(side="left", padx=3)

    ctk.CTkButton(
        mono_tb_inner,
        text="🚀 Gửi Duyệt CRP",
        width=125,
        height=32,
        font=UIThemeTokens.FONT_BUTTON,
        fg_color="#10b981",
        hover_color="#059669",
        command=handlers.get('apply_crp_selected', lambda: None),
    ).pack(side="left", padx=3)

    mono_status_var = state.get("mono_status_var", ctk.StringVar(value=""))
    ctk.CTkLabel(
        mono_tb_inner,
        textvariable=mono_status_var,
        font=UIThemeTokens.FONT_BODY,
        text_color=UIThemeTokens.TEXT_MUTED,
        anchor="e",
    ).pack(side="right", padx=10)

    # Monetization Filter Chips Row
    mono_filter_chips_frame = ctk.CTkFrame(monetization_workspace, fg_color="transparent")
    mono_filter_chips_frame.pack(fill="x", pady=(0, 6))

    mono_active_chip_var = state.get("mono_active_filter_chip", ctk.StringVar(value="ALL"))
    state["mono_active_filter_chip"] = mono_active_chip_var

    mono_chip_buttons: Dict[str, ctk.CTkButton] = {}
    mono_chips = [
        ("ALL", "Tất Cả"),
        ("PAYOUT_READY", "🟢 Sẵn Sàng Rút"),
        ("CRP_ACTIVE", "🏆 Đang Kiếm Tiền"),
        ("TAX_OK", "🟢 Đã Khai Thuế"),
        ("KYC_OK", "🟢 Đã KYC"),
        ("TKTBM", "🔴 TKTBM (Bảo Mật)"),
    ]

    def _select_mono_filter_chip(chip_key: str) -> None:
        mono_active_chip_var.set(chip_key)
        for key, btn in mono_chip_buttons.items():
            if key == chip_key:
                btn.configure(fg_color="#2563eb", text_color="#ffffff")
            else:
                btn.configure(fg_color="#e2e8f0", text_color="#334155")
        if "apply_mono_filter_chip" in handlers:
            handlers["apply_mono_filter_chip"](chip_key)

    for key, label in mono_chips:
        btn = ctk.CTkButton(
            mono_filter_chips_frame,
            text=label,
            height=26,
            font=("Segoe UI Semibold", 9),
            corner_radius=13,
            fg_color="#2563eb" if key == "ALL" else "#e2e8f0",
            text_color="#ffffff" if key == "ALL" else "#334155",
            hover_color="#3b82f6" if key == "ALL" else "#cbd5e1",
            command=lambda k=key: _select_mono_filter_chip(k),
        )
        btn.pack(side="left", padx=2)
        mono_chip_buttons[key] = btn
    widgets["mono_filter_chip_buttons"] = mono_chip_buttons

    # Monetization Treeview Table Card
    mono_card = build_card(monetization_workspace, "Trung Tâm Thu Nhập & Payout (Monetization)")
    mono_card.pack(fill="both", expand=True, pady=(0, 6))

    mono_body = ctk.CTkFrame(mono_card, fg_color="transparent")
    mono_body.pack(fill="both", expand=True, padx=10, pady=(0, 10))
    mono_body.grid_rowconfigure(0, weight=1)
    mono_body.grid_columnconfigure(0, weight=1)

    mono_tree = ttk.Treeview(
        mono_body,
        style="Modern.Treeview",
        columns=('name', 'tiktok', 'region', 'crp_status', 'views_30d', 'follower_count', 'balance', 'payout_status', 'tax_status', 'kyc_status', 'payment_method', 'freshness'),
        show="headings",
        selectmode="extended",
    )
    mono_tree.heading('name', text='Tên Profile')
    mono_tree.heading('tiktok', text='TikTok ID')
    mono_tree.heading('region', text='Khu Vực')
    mono_tree.heading('crp_status', text='Quỹ Kiếm Tiền (CRP)')
    mono_tree.heading('views_30d', text='Views 30D')
    mono_tree.heading('follower_count', text='Follower')
    mono_tree.heading('balance', text='Số Dư ($)')
    mono_tree.heading('payout_status', text='Trạng Thái Payout')
    mono_tree.heading('tax_status', text='Khai Báo Thuế')
    mono_tree.heading('kyc_status', text='Xác Minh KYC')
    mono_tree.heading('payment_method', text='Phương Thức PTTT')
    mono_tree.heading('freshness', text='Cập Nhật Lúc')

    mono_tree.column('name', width=115, minwidth=85, anchor="w")
    mono_tree.column('tiktok', width=115, minwidth=85, anchor="w")
    mono_tree.column('region', width=60, minwidth=45, anchor="center")
    mono_tree.column('crp_status', width=160, minwidth=110, anchor="center")
    mono_tree.column('views_30d', width=90, minwidth=70, anchor="e")
    mono_tree.column('follower_count', width=90, minwidth=70, anchor="e")
    mono_tree.column('balance', width=80, minwidth=65, anchor="e")
    mono_tree.column('payout_status', width=115, minwidth=85, anchor="center")
    mono_tree.column('tax_status', width=115, minwidth=85, anchor="center")
    mono_tree.column('kyc_status', width=115, minwidth=85, anchor="center")
    mono_tree.column('payment_method', width=155, minwidth=100, anchor="w")
    mono_tree.column('freshness', width=125, minwidth=85, anchor="center")

    mono_tree.grid(row=0, column=0, sticky="nsew")
    mono_vsb = ttk.Scrollbar(mono_body, style='Vertical.TScrollbar', orient='vertical', command=mono_tree.yview)
    mono_vsb.grid(row=0, column=1, sticky='ns')
    mono_hsb = ttk.Scrollbar(mono_body, orient='horizontal', command=mono_tree.xview)
    mono_hsb.grid(row=1, column=0, sticky='ew')
    mono_tree.configure(yscrollcommand=mono_vsb.set, xscrollcommand=mono_hsb.set)

    widgets["monetization_tree"] = mono_tree

    # --------------------------------------------------------------------------
    # WORKSPACE 6: HƯỚNG DẪN SỬ DỤNG WORKSPACE
    # --------------------------------------------------------------------------
    guide_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    guide_workspace.grid(row=0, column=0, sticky="nsew")
    guide_workspace.grid_remove()
    widgets["guide_workspace"] = guide_workspace

    # --------------------------------------------------------------------------
    # WORKSPACE 7: THỐNG KÊ (STATISTICS & ANALYTICS) WORKSPACE
    # --------------------------------------------------------------------------
    stats_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    stats_workspace.grid(row=0, column=0, sticky="nsew")
    stats_workspace.grid_remove()
    widgets["stats_workspace"] = stats_workspace

    # --------------------------------------------------------------------------
    # WORKSPACE 8: DEDUP WATCHDOG (QUÉT TRÙNG & SHADOWBAN) WORKSPACE
    # --------------------------------------------------------------------------
    dedup_workspace = ctk.CTkFrame(workspace_container, fg_color="transparent")
    dedup_workspace.grid(row=0, column=0, sticky="nsew")
    dedup_workspace.grid_remove()
    widgets["dedup_workspace"] = dedup_workspace

    # ==========================================================================
    # WORKSPACE ROUTER LOGIC
    # ==========================================================================
    workspaces_map = {
        "profiles": (profiles_workspace, btn_nav_profiles),
        "youtube": (youtube_workspace, btn_nav_youtube),
        "youtube_studio": (youtube_workspace, btn_nav_youtube),
        "batch": (youtube_workspace, btn_nav_youtube),
        "history": (youtube_workspace, btn_nav_youtube),
        "monetization": (monetization_workspace, btn_nav_monetization),
        "statistics": (stats_workspace, btn_nav_statistics),
        "stats": (stats_workspace, btn_nav_statistics),
        "analytics": (stats_workspace, btn_nav_statistics),
        "guide": (guide_workspace, btn_nav_guide),
        "dedup": (dedup_workspace, btn_nav_dedup),
        "watchdog": (dedup_workspace, btn_nav_dedup),
    }

    widgets["guide_view"] = None
    widgets["stats_view"] = None
    widgets["dedup_view"] = None

    def _ensure_guide_view():
        existing = widgets.get("guide_view")
        if existing is not None:
            return existing
        from ui_guide import build_guide_workspace
        gv = build_guide_workspace(guide_workspace, on_navigate=switch_workspace)
        gv.pack(fill="both", expand=True, padx=6, pady=6)
        widgets["guide_view"] = gv
        return gv

    def _ensure_stats_view():
        existing = widgets.get("stats_view")
        if existing is not None:
            return existing
        from ui_statistics import build_statistics_workspace
        sv = build_statistics_workspace(stats_workspace, state, handlers)
        sv.pack(fill="both", expand=True, padx=6, pady=6)
        widgets["stats_view"] = sv
        return sv

    def _ensure_dedup_view():
        existing = widgets.get("dedup_view")
        if existing is not None:
            return existing
        if "dedup_view_builder" in handlers and callable(handlers["dedup_view_builder"]):
            dv = handlers["dedup_view_builder"](dedup_workspace)
            dv.pack(fill="both", expand=True, padx=6, pady=6)
            widgets["dedup_view"] = dv
            return dv
        return None

    def switch_workspace(target_name: str) -> None:
        # Route & lazy-build subviews on demand
        if target_name in ("schedule", "scheduler", "auto_schedule"):
            target_key = "schedule"
            sv = _ensure_schedule_view()
            if sv is not None and hasattr(sv, "_refresh_data"):
                try:
                    sv._refresh_data()
                except Exception:
                    pass
        elif target_name in ("youtube", "monitor"):
            _switch_youtube_subtab("monitor")
            target_key = "youtube"
        elif target_name == "batch":
            _switch_youtube_subtab("batch")
            target_key = "youtube"
        elif target_name == "history":
            _switch_youtube_subtab("history")
            target_key = "youtube"
        elif target_name == "youtube_studio":
            _ensure_youtube_subtab(_active_yt_subtab[0])
            target_key = "youtube"
        elif target_name in ("stats", "statistics", "analytics"):
            target_key = "statistics"
            sv = _ensure_stats_view()
            try:
                sv.reload_data(force=False)
            except Exception:
                pass
        elif target_name == "guide":
            target_key = "guide"
            _ensure_guide_view()
        elif target_name in ("dedup", "watchdog"):
            target_key = "dedup"
            dv = _ensure_dedup_view()
            if dv is not None and hasattr(dv, "refresh_data"):
                try:
                    dv.refresh_data()
                except Exception:
                    pass
        else:
            target_key = target_name

        primary_workspaces = {
            "profiles": (profiles_workspace, btn_nav_profiles),
            "schedule": (schedule_workspace, btn_nav_schedule),
            "youtube": (youtube_workspace, btn_nav_youtube),
            "monetization": (monetization_workspace, btn_nav_monetization),
            "statistics": (stats_workspace, btn_nav_statistics),
            "guide": (guide_workspace, btn_nav_guide),
            "dedup": (dedup_workspace, btn_nav_dedup),
        }

        for name, (ws_frame, nav_btn) in primary_workspaces.items():
            if name == target_key:
                ws_frame.grid()
                nav_btn.set_active(True)
            else:
                ws_frame.grid_remove()
                nav_btn.set_active(False)

    btn_nav_profiles.configure(command=lambda: switch_workspace("profiles"))
    btn_nav_schedule.configure(command=lambda: switch_workspace("schedule"))
    btn_nav_youtube.configure(command=lambda: switch_workspace("youtube_studio"))
    btn_nav_monetization.configure(command=lambda: switch_workspace("monetization"))
    btn_nav_statistics.configure(command=lambda: switch_workspace("statistics"))
    btn_nav_guide.configure(command=lambda: switch_workspace("guide"))
    btn_nav_dedup.configure(command=lambda: switch_workspace("dedup"))

    switch_workspace("profiles")  # Default to profiles
    widgets["switch_workspace"] = switch_workspace

    # ==========================================================================
    # 3. COLLAPSIBLE LOG DRAWER (Under Main Content)
    # ==========================================================================
    log_drawer = CollapsibleLogDrawer(main_area, collapsed_height=34, expanded_height=180)
    log_drawer.pack(fill="x", side="bottom", padx=10, pady=(4, 6))
    widgets["log_drawer"] = log_drawer

    # Tabview inside log drawer content
    log_tabview = ctk.CTkTabview(log_drawer.content_frame, height=140)
    log_tabview.pack(fill="both", expand=True)
    widgets["main_tabview"] = log_tabview  # Contract compatibility

    tab_important = log_tabview.add("Theo dõi")
    tab_failed = log_tabview.add("Lỗi")
    tab_log = log_tabview.add("Nhật ký chi tiết")

    # Important Log Text
    important_log_text = ScrolledText(tab_important, height=8, state='disabled', font=('Consolas', 10), relief='flat', bd=0)
    important_log_text.pack(fill='both', expand=True, padx=4, pady=4)
    important_log_text.tag_configure('DEBUG', foreground='#1d4ed8')
    important_log_text.tag_configure('INFO', foreground='black')
    important_log_text.tag_configure('WARN', foreground='#b45309')
    important_log_text.tag_configure('ERROR', foreground='#b91c1c')
    important_log_text.tag_configure('CRITICAL', foreground='#ffffff', background='#dc2626')
    widgets['important_log_text'] = important_log_text

    # Failed Log Text + Toolbar
    failed_toolbar = ctk.CTkFrame(tab_failed, fg_color='transparent')
    failed_toolbar.pack(fill='x', pady=(2, 4))
    ctk.CTkButton(
        failed_toolbar,
        text="Xóa log lỗi",
        width=110,
        height=24,
        font=UIThemeTokens.FONT_BADGE,
        command=handlers['clear_failed_uploads_panel'],
        fg_color="#64748b",
        hover_color="#475569",
    ).pack(side='right', padx=2)
    ctk.CTkButton(
        failed_toolbar,
        text="Xóa video",
        width=80,
        height=24,
        font=UIThemeTokens.FONT_BADGE,
        command=handlers['cleanup_failed_videos'],
        fg_color="#dc2626",
        hover_color="#b91c1c",
    ).pack(side='right', padx=2)

    failed_text = ScrolledText(tab_failed, height=8, state='disabled', font=('Consolas', 10), relief='flat', bd=0)
    failed_text.pack(fill='both', expand=True, padx=4, pady=2)
    failed_text.tag_configure('FAILED', foreground='#b91c1c')
    widgets['failed_uploads_text'] = failed_text

    # Detail Log Text
    status_text = ScrolledText(tab_log, height=8, state='disabled', font=('Consolas', 10), relief='flat', bd=0)
    status_text.pack(fill='both', expand=True, padx=4, pady=4)
    status_text.tag_configure('DEBUG', foreground='#1d4ed8')
    status_text.tag_configure('INFO', foreground='black')
    status_text.tag_configure('WARN', foreground='orange')
    status_text.tag_configure('ERROR', foreground='red')
    widgets['status_text'] = status_text
    log_drawer.set_expanded(True)

    # Super Context Menu for Profiles Tree (Cấu trúc 2 tầng phân cấp tinh gọn)
    ctx_menu = Menu(root, tearoff=0)
    ctx_menu.add_command(label="🌐 Login / Mở trình duyệt", command=handlers['open_browser'])
    ctx_menu.add_command(label="▶ Khởi động (Đã chọn)", command=handlers['start_selected_batch'])
    ctx_menu.add_command(label="■ Dừng (Đã chọn)", command=handlers['stop_selected_batch'])
    ctx_menu.add_separator()

    # Submenu: Kiểm tra
    menu_check = Menu(ctx_menu, tearoff=0)
    menu_check.add_command(label="🔍 Check Thông Tin (Lấy Cookie & 3-Tier)", command=handlers.get('batch_check_tiktok_info', lambda: None))
    menu_check.add_command(label="Kiểm tra Cookie (Đã chọn)", command=handlers['check_cookie_live'])
    menu_check.add_command(label="🔁 Kiểm tra bài đăng (Check Post / Check Trùng)", command=handlers.get('check_profile_posts_dialog', lambda: None))
    menu_check.add_command(label="👤 Check Thông Tin Tài Khoản (Đổi Tên)", command=handlers.get('open_check_user_dialog', lambda: None))
    menu_check.add_command(label="🎯 Check Điều Kiện Thưởng VPCS / Quỹ", command=handlers.get('open_video_rank_dialog', lambda: None))
    menu_check.add_command(label="🔎 Check Video Trùng Kênh (Công Khai)", command=handlers.get('open_check_dup_dialog', lambda: None))
    menu_check.add_command(label="Kiểm tra thông tin TikTok", command=handlers['inspect_tiktok_account'])
    menu_check.add_command(label="🌐 Kiểm Tra Proxy (Đã chọn)", command=handlers.get('batch_check_selected_proxies', lambda: None))
    menu_check.add_command(label="💰 Kiểm tra Thu nhập / KYC / CRP", command=handlers.get('check_monetization_selected', handlers.get('refresh_selected_monetization', lambda: None)))
    menu_check.add_command(label="📊 Cập nhật Views & Follower", command=handlers.get('refresh_selected_analytics', lambda: None))
    ctx_menu.add_cascade(label="🔍 Kiểm Tra Tài Khoản ▸", menu=menu_check)

    # Submenu: Lên lịch
    menu_sched = Menu(ctx_menu, tearoff=0)
    menu_sched.add_command(label="📅 Lên lịch đăng bài tự động...", command=handlers.get('open_schedule_modal', lambda: None))
    ctx_menu.add_cascade(label="📅 Lên Lịch Đăng ▸", menu=menu_sched)

    # Submenu: Sao chép
    menu_copy = Menu(ctx_menu, tearoff=0)
    menu_copy.add_command(label="📋 Sao chép TikTok UID", command=handlers.get('copy_tiktok_uid', lambda: None))
    menu_copy.add_command(label="📋 Sao chép Chuỗi Proxy", command=handlers.get('copy_proxy_string', lambda: None))
    menu_copy.add_command(label="Copy Folder Video", command=handlers['copy_folder_path'])
    menu_copy.add_command(label="Copy Link Kênh", command=handlers['copy_channel_link'])
    menu_copy.add_command(label="Lấy Cookie TikTok", command=handlers['get_tiktok_cookies'])
    ctx_menu.add_cascade(label="📋 Sao Chép ▸", menu=menu_copy)

    # Submenu: Quản lý hồ sơ
    menu_manage = Menu(ctx_menu, tearoff=0)
    menu_manage.add_command(label="Xem chi tiết", command=handlers['view_profile_details'])
    menu_manage.add_command(label="Sửa", command=handlers['edit_profile'])
    menu_manage.add_command(label="Đổi tên", command=handlers['rename_profile'])
    menu_manage.add_command(label="📁 Gán vào dự án...", command=handlers['assign_to_project'])
    menu_manage.add_command(label="🌐 Gán Proxy Hàng Loạt...", command=handlers.get('batch_set_proxy', lambda: None))
    menu_manage.add_command(label="📊 Đặt Limit/Ngày Hàng Loạt...", command=handlers.get('batch_set_daily_limit', lambda: None))
    menu_manage.add_command(label="⚡ Tối Ưu Tốc Độ (Đã chọn)", command=handlers.get('batch_optimize_profiles', lambda: None))
    menu_manage.add_command(label="📂 Mở thư mục Profile (User Data)", command=handlers.get('open_profile_folder', lambda: None))
    menu_manage.add_separator()
    menu_manage.add_command(label="Reset Browser", command=handlers['clean_browser'])
    menu_manage.add_command(label="Export tài khoản", command=handlers['export_profiles'])
    menu_manage.add_command(label="Xoá", command=handlers['delete_profile'])
    ctx_menu.add_cascade(label="📁 Quản Lý Hồ Sơ ▸", menu=menu_manage)

    widgets['ctx_menu'] = ctx_menu

    # Super Context Menu for Monetization Tree
    mono_ctx_menu = Menu(root, tearoff=0)
    mono_ctx_menu.add_command(label="🔍 Check Thông Tin (Lấy Cookie & 3-Tier)", command=handlers.get('batch_check_tiktok_info', lambda: None))
    mono_ctx_menu.add_command(label="🎯 Check Thưởng VPCS / Gậy Quỹ", command=handlers.get('open_video_rank_dialog', lambda: None))
    mono_ctx_menu.add_command(label="🔁 Kiểm tra bài đăng (Check Post / Check Trùng)", command=handlers.get('check_profile_posts_dialog', lambda: None))
    mono_ctx_menu.add_command(label="👤 Check Thông Tin Tài Khoản (Đổi Tên)", command=handlers.get('open_check_user_dialog', lambda: None))
    mono_ctx_menu.add_command(label="🔎 Check Video Trùng Kênh (Công Khai)", command=handlers.get('open_check_dup_dialog', lambda: None))
    mono_ctx_menu.add_command(label="🔍 Xem Chi Tiết Toàn Diện (Monetization & KYC)", command=handlers.get('view_monetization_details', lambda: None))
    mono_ctx_menu.add_command(label="🔄 Kiểm Tra Lại Tài Khoản Này", command=handlers.get('refresh_selected_monetization', lambda: None))
    mono_ctx_menu.add_command(label="📊 Cập nhật Views & Follower", command=handlers.get('refresh_selected_analytics', lambda: None))
    mono_ctx_menu.add_command(label="🚀 Gửi Duyệt Quỹ Kiếm Tiền (CRP)", command=handlers.get('apply_crp_selected', lambda: None))
    mono_ctx_menu.add_separator()
    mono_ctx_menu.add_command(label="📋 Sao chép TikTok UID", command=handlers.get('copy_tiktok_uid', lambda: None))
    mono_ctx_menu.add_command(label="📋 Sao chép Phương Thức PTTT", command=handlers.get('copy_payout_method', lambda: None))
    mono_ctx_menu.add_command(label="📂 Mở Thư Mục Profile", command=handlers.get('open_profile_folder', lambda: None))
    widgets['mono_ctx_menu'] = mono_ctx_menu

    # Status Bar
    status_bar = ctk.CTkFrame(main_area, height=24, fg_color="#e2e8f0", corner_radius=0)
    status_bar.pack(fill='x', side='bottom')
    status_count_label = ctk.CTkLabel(status_bar, text="Ready", font=UIThemeTokens.FONT_BADGE, text_color="#334155")
    status_count_label.pack(side='left', padx=10)
    clock_label = ctk.CTkLabel(status_bar, text="", font=UIThemeTokens.FONT_BADGE, text_color="#334155")
    clock_label.pack(side='right', padx=10)
    widgets['status_count_label'] = status_count_label
    widgets['clock_label'] = clock_label

    return widgets
