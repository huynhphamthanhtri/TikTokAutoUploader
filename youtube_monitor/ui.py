import os

import re

import threading

import time

import webbrowser

from datetime import datetime

from pathlib import Path

import tkinter as tk

from tkinter import filedialog, messagebox, ttk

from tkinter import Menu as TkMenu

from tkinter.scrolledtext import ScrolledText

from typing import Any, Dict, List, Optional, Sequence, Tuple



import customtkinter as ctk

from ui_components import (

    UIThemeTokens,

    ProfilePickerField,

    load_live_profile_names,

    normalize_profile_names,

)





class YouTubeMonitorView(ctk.CTkFrame):

    """

    YouTubeMonitorView - Giao diện Giám Sát Tự Động YouTube Studio.

    Bố cục 2 cột Responsive, áp dụng Design System UIThemeTokens,

    Bảng kênh mở rộng với Context Menu, Searchable Profile Picker Modal và View Mode (Grouped / Flat).

    """



    def __init__(self, parent, handlers):

        super().__init__(parent, fg_color="transparent")

        self.handlers = handlers or {}

        self.selected_channel_id = None

        self.profile_names: List[str] = []

        self._channels_data: List[Dict[str, Any]] = []

        self._channels_snapshot = None

        self._first_channel_render = True

        self._is_stacked_layout = False

        self._context_channel_id: Optional[str] = None



        # State Variables

        self.status_var = ctk.StringVar(value="Monitor: Chưa chạy")

        self.health_var = ctk.StringVar(value="Health: -")

        self.callback_var = ctk.StringVar(value="Callback: -")

        self.stats_var = ctk.StringVar(value="Kênh: 0 | Hàng chờ: 0 | Worker: 0 | Hôm nay: 0")

        self.api_status_var = ctk.StringVar(value="API: -")

        self.cookie_var = ctk.StringVar(value="")

        self.cookie_display_var = ctk.StringVar(value="Chưa chọn cookie")

        self.max_minutes_var = ctk.StringVar(value="0")

        self.video_quality_var = ctk.StringVar(value="720p")

        self.channel_filter_var = ctk.StringVar(value="Tất cả")

        self.search_var = ctk.StringVar(value="")

        self.channel_view_mode_var = ctk.StringVar(value="grouped")

        self.short_under_dir_var = ctk.StringVar(value="")

        self.short_min_bulk_var = ctk.StringVar(value="30")



        self._build()

        self.refresh_profiles()

        self._load_max_minutes()

        self._load_video_quality()

        self._load_short_under_dir()

        self._load_default_short_min_duration()



        # Initial render: Nap du lieu kenh ngay khi tao view (Defense-in-depth)
        try:
            self.refresh_data()
        except Exception:
            pass

        try:
            from .core import register_cookie_update_listener
            register_cookie_update_listener(self._on_cookie_file_auto_updated)
        except Exception:
            pass

        # Bind responsive layout handler

        self.bind("<Configure>", self._on_configure)



    def _build(self):

        # 1. Top Summary Card (Header Status Bar)

        top_card = ctk.CTkFrame(

            self,

            corner_radius=10,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        top_card.pack(fill="x", pady=(0, 6))



        top_inner = ctk.CTkFrame(top_card, fg_color="transparent")

        top_inner.pack(fill="x", padx=12, pady=8)



        self.status_label = ctk.CTkLabel(

            top_inner,

            textvariable=self.status_var,

            text_color=UIThemeTokens.STATUS_ERROR,

            font=UIThemeTokens.FONT_TITLE,

        )

        self.status_label.pack(side="left", padx=(0, 14))



        ctk.CTkLabel(

            top_inner,

            textvariable=self.stats_var,

            text_color=UIThemeTokens.TEXT_PRIMARY,

            font=UIThemeTokens.FONT_BODY,

        ).pack(side="left", padx=10)



        ctk.CTkLabel(

            top_inner,

            textvariable=self.health_var,

            text_color=UIThemeTokens.TEXT_MUTED,

            font=UIThemeTokens.FONT_SUBTITLE,

        ).pack(side="left", padx=10)



        ctk.CTkLabel(

            top_inner,

            textvariable=self.api_status_var,

            text_color=UIThemeTokens.ACCENT_PRIMARY,

            font=UIThemeTokens.FONT_BUTTON,

        ).pack(side="right", padx=6)



        # 2. Main Content Area (2-Column Responsive Layout)

        self.main_split = ctk.CTkFrame(self, fg_color="transparent")

        self.main_split.pack(fill="both", expand=True, pady=(0, 6))

        self.main_split.grid_rowconfigure(0, weight=1)

        self.main_split.grid_columnconfigure(0, weight=1)

        self.main_split.grid_columnconfigure(1, weight=0)



        # 2A. LEFT COLUMN: Channel Table & Search Filter Toolbar

        self.left_col = ctk.CTkFrame(self.main_split, fg_color="transparent")

        self.left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 4))

        self.left_col.grid_rowconfigure(1, weight=1)

        self.left_col.grid_columnconfigure(0, weight=1)



        # Filter & Search Bar

        filter_card = ctk.CTkFrame(

            self.left_col,

            corner_radius=8,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

            height=38,

        )

        filter_card.grid(row=0, column=0, sticky="ew", pady=(0, 4))



        filter_inner = ctk.CTkFrame(filter_card, fg_color="transparent")

        filter_inner.pack(fill="x", padx=8, pady=5)



        # View Mode Segmented Switch

        self.view_mode_seg = ctk.CTkSegmentedButton(

            filter_inner,

            values=["📁 Nhóm", "📄 Phẳng"],

            width=115,

            height=28,

            font=UIThemeTokens.FONT_BUTTON,

            command=self._on_view_mode_change,

        )

        self.view_mode_seg.set("📁 Nhóm")

        self.view_mode_seg.pack(side="left", padx=(0, 8))



        ctk.CTkLabel(

            filter_inner,

            text="Profile:",

            font=UIThemeTokens.FONT_BODY,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(side="left", padx=(0, 4))



        self.channel_filter_combo = ctk.CTkComboBox(

            filter_inner,

            variable=self.channel_filter_var,

            values=["Tất cả"],

            width=135,

            height=28,

            font=UIThemeTokens.FONT_BODY,

            command=self._on_channel_filter_change,

        )

        self.channel_filter_combo.pack(side="left", padx=(0, 8))



        self.search_entry = ctk.CTkEntry(

            filter_inner,

            textvariable=self.search_var,

            placeholder_text="Tìm kênh, Channel ID hoặc Profile...",

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.search_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.search_var.trace_add("write", lambda *_: self._on_search_change())



        self.btn_check_activity = ctk.CTkButton(

            filter_inner,

            text="🔍 Kiểm Tra Kênh (>48h)",

            font=UIThemeTokens.FONT_BUTTON,

            height=28,

            fg_color=UIThemeTokens.ACCENT_PRIMARY,

            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,

            command=self._open_channel_activity_dialog,

        )

        self.btn_check_activity.pack(side="right", padx=(4, 6))



        ctk.CTkLabel(

            filter_inner,

            textvariable=self.callback_var,

            text_color=UIThemeTokens.TEXT_MUTED,

            font=UIThemeTokens.FONT_BADGE,

        ).pack(side="right", padx=(4, 0))



        # Channel Treeview Table Card

        table_card = ctk.CTkFrame(

            self.left_col,

            corner_radius=10,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        table_card.grid(row=1, column=0, sticky="nsew")

        table_card.grid_rowconfigure(0, weight=1)

        table_card.grid_columnconfigure(0, weight=1)



        self.tree = ttk.Treeview(

            table_card,

            style="Modern.Treeview",

            columns=("channel_id", "active", "short", "seen"),

            show="tree headings",

            selectmode="browse",

        )

        self.tree.heading("#0", text="Cấu Trúc / Kênh", anchor="w")

        self.tree.column("#0", width=360, minwidth=220, stretch=True)



        cols_def = (

            ("channel_id", "Channel ID", 240, 160, True, "w"),

            ("active", "Trạng Thái", 130, 100, False, "center"),

            ("short", "Xử Lý Shorts", 160, 120, False, "center"),

            ("seen", "Đã Tải", 90, 70, False, "center"),

        )

        for col, text, width, minwidth, stretch, anchor in cols_def:

            self.tree.heading(col, text=text, anchor=anchor)

            self.tree.column(col, width=width, minwidth=minwidth, stretch=stretch, anchor=anchor)



        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)



        vsb = ttk.Scrollbar(table_card, orient="vertical", command=self.tree.yview)

        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=6)

        hsb = ttk.Scrollbar(table_card, orient="horizontal", command=self.tree.xview)

        hsb.grid(row=1, column=0, sticky="ew", padx=(6, 0), pady=(0, 6))

        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)



        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        self.tree.bind("<Double-1>", self._open_channel_link)

        self.tree.bind("<Button-3>", self._show_context_menu)



        # Configure Row Tags for styling

        self.tree.tag_configure("tag_active", foreground="#16a34a")

        self.tree.tag_configure("tag_inactive", foreground="#64748b")

        self.tree.tag_configure("tag_group", font=("Segoe UI Semibold", 10))



        # Context Menu for Channel Rows (single instance, commands read _context_channel_id)

        self.ctx_menu = TkMenu(self, tearoff=0, font=("Segoe UI", 9))

        self.ctx_menu.add_command(label="🌐 Mở kênh trên YouTube", command=lambda: self._open_channel_link())

        self.ctx_menu.add_command(label="📁 Mở thư mục lưu video", command=lambda: self._open_folder())

        self.ctx_menu.add_separator()

        self.ctx_menu.add_command(label="🔄 Đổi Profile đích...", command=lambda: self._open_profile_picker())

        self.ctx_menu.add_command(label="⚡ Bật/Tắt theo dõi kênh", command=lambda: self._toggle_active())

        self.ctx_menu.add_command(label="🚀 Bật/Tắt Quét nhanh (API HOT)", command=lambda: self._toggle_hot_poll())

        self.ctx_menu.add_command(label="✂️ Bật/Tắt xử lý Shorts", command=lambda: self._toggle_short())

        self.ctx_menu.add_command(label="⏱️ Đổi mốc giây Shorts...", command=lambda: self._set_channel_short_duration())

        self.ctx_menu.add_separator()

        self.ctx_menu.add_command(label="🔍 Kiểm tra hoạt động toàn bộ kênh (>48h)...", command=lambda: self._open_channel_activity_dialog())

        self.ctx_menu.add_command(label="📊 Xem / Sửa lịch đăng & Khung giờ...", command=lambda: self._open_schedule_dialog())
        self.ctx_menu.add_command(label="⚡ Ping Google Hub (Thức tỉnh WebSub)", command=lambda: self._ping_channel_hub())


        self.ctx_menu.add_separator()

        self.ctx_menu.add_command(label="🗑️ Xóa kênh khỏi danh sách", command=lambda: self._remove_with_confirm())



        # 2B. RIGHT COLUMN: Control Panel Cards

        self.right_col = ctk.CTkScrollableFrame(

            self.main_split,

            width=340,

            corner_radius=10,

            fg_color="transparent",

        )

        self.right_col.grid(row=0, column=1, sticky="nsew", padx=(4, 0))



        # CARD 1: Vận Hành Hệ Thống (System Operations)

        card_ops = ctk.CTkFrame(

            self.right_col,

            corner_radius=10,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        card_ops.pack(fill="x", pady=(0, 6))



        ctk.CTkLabel(

            card_ops,

            text="⚡ VẬN HÀNH HỆ THỐNG",

            font=UIThemeTokens.FONT_TITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", padx=12, pady=(10, 6))



        ops_btn_row = ctk.CTkFrame(card_ops, fg_color="transparent")

        ops_btn_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkButton(

            ops_btn_row,

            text="▶ Bắt Đầu Giám Sát",

            font=UIThemeTokens.FONT_BUTTON,

            height=34,

            fg_color=UIThemeTokens.STATUS_LIVE,

            hover_color="#15803d",

            command=self._start,

        ).pack(side="left", fill="x", expand=True, padx=(0, 4))

        ctk.CTkButton(
            ops_btn_row,
            text="⚡ Quét Ngay",
            font=UIThemeTokens.FONT_BUTTON,
            height=34,
            width=95,
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._trigger_manual_ping,
        ).pack(side="left", padx=(0, 4))



        ctk.CTkButton(

            ops_btn_row,

            text="⏹ Dừng",

            font=UIThemeTokens.FONT_BUTTON,

            height=34,

            width=80,

            fg_color=UIThemeTokens.STATUS_ERROR,

            hover_color="#b91c1c",

            command=self._stop,

        ).pack(side="right", padx=(4, 0))

        self.btn_relearn_all = ctk.CTkButton(
            card_ops,
            text="🧠 Học lại lịch tất cả kênh",
            font=UIThemeTokens.FONT_BUTTON,
            height=32,
            fg_color="#4f46e5",
            hover_color="#4338ca",
            command=self._relearn_all_schedules,
        )
        self.btn_relearn_all.pack(fill="x", padx=10, pady=(0, 10))





        # CARD 2: Thêm Kênh Nhanh (Add Channel)

        card_add = ctk.CTkFrame(

            self.right_col,

            corner_radius=10,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        card_add.pack(fill="x", pady=(0, 6))



        ctk.CTkLabel(

            card_add,

            text="➕ THÊM KÊNH THEO DÕI",

            font=UIThemeTokens.FONT_TITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", padx=12, pady=(10, 6))



        self.channel_entry = ctk.CTkEntry(

            card_add,

            placeholder_text="URL kênh / @handle / Channel ID",

            height=30,

            font=UIThemeTokens.FONT_BODY,

        )

        self.channel_entry.pack(fill="x", padx=10, pady=(0, 6))



        add_profile_row = ctk.CTkFrame(card_add, fg_color="transparent")

        add_profile_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkLabel(

            add_profile_row,

            text="Gán Profile:",

            font=UIThemeTokens.FONT_BODY,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(side="left", padx=(0, 4))



        self.profile_var = ctk.StringVar(value="")

        self.add_profile_picker_field = ProfilePickerField(

            add_profile_row,

            variable=self.profile_var,

            command=self._open_add_channel_profile_picker,

            placeholder_text="Chưa chọn profile",

            button_text="🔍 Chọn",

            height=30,

        )

        self.add_profile_picker_field.pack(side="left", fill="x", expand=True)

        self.add_profile_picker_btn = self.add_profile_picker_field.btn_picker



        ctk.CTkButton(

            card_add,

            text="+ Thêm Kênh Vào Hệ Thống",

            font=UIThemeTokens.FONT_BUTTON,

            height=32,

            fg_color=UIThemeTokens.ACCENT_PRIMARY,

            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,

            command=self._add_channel,

        ).pack(fill="x", padx=10, pady=(4, 4))

        self.btn_batch_distribute = ctk.CTkButton(
            card_add,
            text="🔀 Rải Kênh Cho Nhiều Profile...",
            font=UIThemeTokens.FONT_BUTTON,
            height=30,
            fg_color="#0f766e",
            hover_color="#115e59",
            command=self._open_batch_distribute_modal,
        )
        self.btn_batch_distribute.pack(fill="x", padx=10, pady=(2, 10))



        # CARD 3: Cấu Hình & Tiện Ích (Config & Tools)

        card_cfg = ctk.CTkFrame(

            self.right_col,

            corner_radius=10,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        card_cfg.pack(fill="x", pady=(0, 6))



        ctk.CTkLabel(

            card_cfg,

            text="⚙️ CẤU HÌNH & TIỆN ÍCH",

            font=UIThemeTokens.FONT_TITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", padx=12, pady=(10, 6))



        # API Key Row

        ctk.CTkLabel(

            card_cfg,

            text="Thêm nhanh 1 API Key vào Pool:",

            font=UIThemeTokens.FONT_SUBTITLE,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(anchor="w", padx=10, pady=(2, 2))



        api_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        api_row.pack(fill="x", padx=10, pady=(0, 4))



        self.api_key_entry = ctk.CTkEntry(

            api_row,

            placeholder_text="Nhập API Key YouTube",

            show="*",

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.api_key_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))



        ctk.CTkButton(

            api_row,

            text="Lưu/Kiểm",

            font=UIThemeTokens.FONT_BUTTON,

            width=70,

            height=28,

            command=self._save_api_key,

        ).pack(side="left", padx=(0, 4))



        ctk.CTkButton(

            api_row,

            text="🔑 Nhóm API Key",

            font=UIThemeTokens.FONT_BUTTON,

            width=80,

            height=28,

            fg_color=UIThemeTokens.BG_HOVER,

            hover_color=UIThemeTokens.BORDER_LIGHT,

            text_color=UIThemeTokens.TEXT_PRIMARY,

            command=self._open_keys_dialog,

        ).pack(side="right")

        self.api_pool_badge_var = ctk.StringVar(value="API Pool: —")
        self.api_pool_badge_lbl = ctk.CTkLabel(
            card_cfg,
            textvariable=self.api_pool_badge_var,
            font=("Arial", 11, "bold"),
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        )
        self.api_pool_badge_lbl.pack(fill="x", padx=10, pady=(0, 6))



        # Kho Tài Khoản YouTube (Multi-Account Cookie Pool - Xoay vòng tải)
        ctk.CTkLabel(
            card_cfg,
            text="🍪 Kho Tài Khoản YouTube (Xoay vòng tải):",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(anchor="w", padx=10, pady=(4, 2))

        self.yt_pool_summary_var = ctk.StringVar(value="🟢 Sẵn sàng: 0 | ⏳ Nghỉ: 0 | 🔴 Hết hạn: 0")
        self.lbl_yt_pool_summary = ctk.CTkLabel(
            card_cfg,
            textvariable=self.yt_pool_summary_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_yt_pool_summary.pack(fill="x", padx=10, pady=(0, 4))

        pool_btn_row = ctk.CTkFrame(card_cfg, fg_color="transparent")
        pool_btn_row.pack(fill="x", padx=10, pady=(0, 8))

        self.btn_open_cookie_pool = ctk.CTkButton(
            pool_btn_row,
            text="🍪 Quản Lý Kho Cookie",
            font=UIThemeTokens.FONT_BUTTON,
            height=30,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._open_cookie_pool_dialog,
        )
        self.btn_open_cookie_pool.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_quick_add_yt_cookie = ctk.CTkButton(
            pool_btn_row,
            text="+ Đăng Nhập Nhanh",
            font=UIThemeTokens.FONT_BUTTON,
            width=125,
            height=30,
            fg_color=UIThemeTokens.STATUS_LIVE,
            hover_color="#15803d",
            command=self._quick_login_new_youtube_account,
        )
        self.btn_quick_add_yt_cookie.pack(side="right")

        # Duration Limit Row

        dur_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        dur_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkLabel(

            dur_row,

            text="Giới hạn video (phút):",

            font=UIThemeTokens.FONT_BODY,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(side="left", padx=(0, 6))



        self.max_minutes_entry = ctk.CTkEntry(

            dur_row,

            textvariable=self.max_minutes_var,

            placeholder_text="0 = tất cả",

            width=65,

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.max_minutes_entry.pack(side="left", padx=(0, 4))



        ctk.CTkButton(

            dur_row,

            text="Lưu",

            font=UIThemeTokens.FONT_BUTTON,

            width=50,

            height=28,

            command=self._save_max_minutes,

        ).pack(side="left")



        # Bulk Short Minimum Threshold Row

        short_min_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        short_min_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkLabel(

            short_min_row,

            text="Mốc Short tối thiểu (s):",

            font=UIThemeTokens.FONT_BODY,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(side="left", padx=(0, 6))



        self.short_min_bulk_entry = ctk.CTkEntry(

            short_min_row,

            textvariable=self.short_min_bulk_var,

            placeholder_text="30",

            width=58,

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.short_min_bulk_entry.pack(side="left", padx=(0, 4))



        self.btn_apply_bulk_short_min = ctk.CTkButton(

            short_min_row,

            text="Áp dụng tất cả",

            font=UIThemeTokens.FONT_BUTTON,

            width=106,

            height=28,

            command=self._save_bulk_short_min_duration,

        )

        self.btn_apply_bulk_short_min.pack(side="left")



        # Download Quality Row

        quality_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        quality_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkLabel(

            quality_row,

            text="Độ phân giải tải:",

            font=UIThemeTokens.FONT_BODY,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(side="left", padx=(0, 6))



        self.quality_menu = ctk.CTkOptionMenu(

            quality_row,

            values=[
                "Tối đa 360p (Siêu nhanh)",
                "Tối đa 480p (Nhanh)",
                "Tối đa 720p (Cân bằng)",
                "Tối đa 1080p (Sắc nét)",
            ],

            font=UIThemeTokens.FONT_BODY,

            height=28,

            command=self._on_quality_change,

        )

        self.quality_menu.set("Tối đa 720p (Cân bằng)")

        self.quality_menu.pack(side="left", fill="x", expand=True)



        # Short Under-Threshold Folder Row

        ctk.CTkLabel(

            card_cfg,

            text="Thư mục video ngắn (< mốc):",

            font=UIThemeTokens.FONT_SUBTITLE,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(anchor="w", padx=10, pady=(2, 2))



        short_dir_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        short_dir_row.pack(fill="x", padx=10, pady=(0, 6))



        self.short_dir_entry = ctk.CTkEntry(

            short_dir_row,

            textvariable=self.short_under_dir_var,

            placeholder_text="Mặc định: downloads/shorts_under_threshold",

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.short_dir_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))



        ctk.CTkButton(

            short_dir_row,

            text="Chọn...",

            font=UIThemeTokens.FONT_BUTTON,

            width=60,

            height=28,

            command=self._choose_short_under_dir,

        ).pack(side="left", padx=(0, 3))



        ctk.CTkButton(

            short_dir_row,

            text="📁 Mở",

            font=UIThemeTokens.FONT_BUTTON,

            width=48,

            height=28,

            fg_color=UIThemeTokens.BG_HOVER,

            hover_color=UIThemeTokens.BORDER_LIGHT,

            text_color=UIThemeTokens.TEXT_PRIMARY,

            command=self._open_short_under_dir,

        ).pack(side="right")



        # Video Publish Time Checker Row (quick lookup by YouTube link/ID)
        ctk.CTkLabel(
            card_cfg,
            text="🕒 Kiểm tra giờ publish video YouTube:",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(anchor="w", padx=10, pady=(4, 2))

        pub_check_row = ctk.CTkFrame(card_cfg, fg_color="transparent")
        pub_check_row.pack(fill="x", padx=10, pady=(0, 3))

        self.pub_check_url_var = ctk.StringVar(value="")
        self.pub_check_entry = ctk.CTkEntry(
            pub_check_row,
            textvariable=self.pub_check_url_var,
            placeholder_text="Dán link video / Shorts / Video ID...",
            height=28,
            font=UIThemeTokens.FONT_BODY,
        )
        self.pub_check_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.pub_check_entry.bind("<Return>", lambda _e: self._check_video_publish_time())

        self.btn_check_pub_time = ctk.CTkButton(
            pub_check_row,
            text="Check giờ",
            font=UIThemeTokens.FONT_BUTTON,
            width=76,
            height=28,
            command=self._check_video_publish_time,
        )
        self.btn_check_pub_time.pack(side="right")

        self.pub_check_result_var = ctk.StringVar(value="")
        self.lbl_pub_check_result = ctk.CTkLabel(
            card_cfg,
            textvariable=self.pub_check_result_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
            justify="left",
            wraplength=290,
        )
        self.lbl_pub_check_result.pack(fill="x", padx=10, pady=(0, 6))

        # Diagnostics & Status Badges

        diag_frame = ctk.CTkFrame(card_cfg, corner_radius=6, fg_color=UIThemeTokens.BG_HOVER)

        diag_frame.pack(fill="x", padx=10, pady=(0, 6))



        self.ffmpeg_status_label = ctk.CTkLabel(

            diag_frame,

            text="FFmpeg: Đang kiểm tra...",

            font=UIThemeTokens.FONT_BADGE,

            text_color=UIThemeTokens.TEXT_MUTED,

        )

        self.ffmpeg_status_label.pack(anchor="w", padx=8, pady=(4, 2))



        self.ytdlp_label = ctk.CTkLabel(

            diag_frame,

            text="yt-dlp: ?",

            font=UIThemeTokens.FONT_BADGE,

            text_color=UIThemeTokens.TEXT_MUTED,

        )

        self.ytdlp_label.pack(anchor="w", padx=8, pady=(0, 4))



        tool_btn_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        tool_btn_row.pack(fill="x", padx=10, pady=(0, 6))



        ctk.CTkButton(

            tool_btn_row,

            text="Cài FFmpeg",

            font=UIThemeTokens.FONT_BUTTON,

            height=26,

            fg_color=UIThemeTokens.BG_HOVER,

            text_color=UIThemeTokens.TEXT_PRIMARY,

            hover_color=UIThemeTokens.BORDER_LIGHT,

            command=self._install_ffmpeg,

        ).pack(side="left", fill="x", expand=True, padx=(0, 3))



        ctk.CTkButton(

            tool_btn_row,

            text="Cập nhật yt-dlp",

            font=UIThemeTokens.FONT_BUTTON,

            height=26,

            fg_color=UIThemeTokens.BG_HOVER,

            text_color=UIThemeTokens.TEXT_PRIMARY,

            hover_color=UIThemeTokens.BORDER_LIGHT,

            command=self._update_ytdlp,

        ).pack(side="left", fill="x", expand=True, padx=(3, 0))



        # Test Download Area

        ctk.CTkLabel(

            card_cfg,

            text="⚡ TẢI THỬ NGHIỆM 1 VIDEO",

            font=UIThemeTokens.FONT_TITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", padx=12, pady=(10, 6))



        self.test_entry = ctk.CTkEntry(

            card_cfg,

            placeholder_text="URL hoặc Video ID",

            height=28,

            font=UIThemeTokens.FONT_BODY,

        )

        self.test_entry.pack(fill="x", padx=10, pady=(0, 4))



        test_act_row = ctk.CTkFrame(card_cfg, fg_color="transparent")

        test_act_row.pack(fill="x", padx=10, pady=(0, 10))



        self.test_profile_var = ctk.StringVar(value="")

        self.test_profile_picker_field = ProfilePickerField(

            test_act_row,

            variable=self.test_profile_var,

            command=self._open_test_download_profile_picker,

            placeholder_text="Chưa chọn profile",

            button_text="🔍",

            height=28,

            compact_button=True,

        )

        self.test_profile_picker_field.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.test_profile_picker_btn = self.test_profile_picker_field.btn_picker



        ctk.CTkButton(

            test_act_row,

            text="Tải Thử",

            font=UIThemeTokens.FONT_BUTTON,

            height=28,

            width=75,

            command=self._download_test,

        ).pack(side="right")



        # Compatibility labels for test contracts

        self.quality_label = ctk.CTkLabel(self, text="")

        self.dl_workers_label = ctk.CTkLabel(self, text="")



        # 3. Bottom Operation Log Area

        log_card = ctk.CTkFrame(

            self,

            corner_radius=8,

            fg_color=UIThemeTokens.BG_CARD,

            border_width=1,

            border_color=UIThemeTokens.BORDER_LIGHT,

        )

        log_card.pack(fill="x", pady=(0, 0))



        log_header = ctk.CTkFrame(log_card, fg_color="transparent", height=24)

        log_header.pack(fill="x", padx=8, pady=(4, 2))

        ctk.CTkLabel(

            log_header,

            text="📋 NHẬT KÝ VẬN HÀNH MONITOR",

            font=UIThemeTokens.FONT_BADGE,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(side="left")



        self.log_text = ScrolledText(

            log_card,

            height=4,

            state="disabled",

            font=("Consolas", 9),

            relief="flat",

            bd=0,

            bg="#ffffff",

            fg="#0f172a",

        )

        self.log_text.pack(fill="x", padx=8, pady=(0, 6))

        self.log_text.tag_configure("ERROR", foreground="#b91c1c")

        self.log_text.tag_configure("WARN", foreground="#b45309")

        self.log_text.tag_configure("INFO", foreground="#0f172a")

        self.log_text.tag_configure("SUCCESS", foreground="#16a34a")



    def _on_configure(self, event=None):

        """Responsive breakpoint switching between 2-column and 1-column layout."""

        if not event:

            return

        width = event.width

        if width < 880 and not self._is_stacked_layout:

            self._is_stacked_layout = True

            self.left_col.grid(row=0, column=0, sticky="nsew", padx=0, pady=(0, 6))

            self.right_col.grid(row=1, column=0, sticky="nsew", padx=0, pady=(6, 0))

            self.main_split.grid_columnconfigure(1, weight=0)

            self.main_split.grid_rowconfigure(1, weight=0)

        elif width >= 880 and self._is_stacked_layout:

            self._is_stacked_layout = False

            self.left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 4), pady=0)

            self.right_col.grid(row=0, column=1, sticky="nsew", padx=(4, 0), pady=0)

            self.main_split.grid_columnconfigure(1, weight=0)

            self.main_split.grid_rowconfigure(1, weight=0)



    def _on_view_mode_change(self, value=None):

        mode = "flat" if value == "📄 Phẳng" else "grouped"

        if mode != self.channel_view_mode_var.get():

            self.channel_view_mode_var.set(mode)

            heading_text = "Tên Kênh / Handle" if mode == "flat" else "Cấu Trúc / Kênh"

            self.tree.heading("#0", text=heading_text, anchor="w")

            self._channels_snapshot = None

            self._render_current_channels()



    def _run_handler(self, name, *args):

        fn = self.handlers.get(name)

        if not fn:

            return False, f"Handler {name} chưa được cấu hình"

        try:

            return fn(*args)

        except Exception as e:

            self.append_log(f"Lỗi {name}: {e}", error=True)

            return False, str(e)



    def _on_select(self, _event=None):

        sel = self.tree.selection()

        if not sel or sel[0].startswith("__group__"):

            self.selected_channel_id = None

        else:

            self.selected_channel_id = sel[0]



    def _validate_channel_live_fail_closed(self, cid: str) -> Tuple[bool, str]:

        if not cid or cid.startswith("__group__"):

            return False, "ID kênh không hợp lệ."

        get_ch_fn = self.handlers.get("get_channels")

        if not get_ch_fn or not callable(get_ch_fn):

            return False, "Handler 'get_channels' chưa được cấu hình; không thể xác thực kênh live."

        try:

            live_channels = get_ch_fn()

        except Exception as e:

            return False, f"Lỗi khi xác thực danh sách kênh: {e}"



        if not hasattr(live_channels, "__iter__") or isinstance(live_channels, (str, bytes)):

            return False, "Dữ liệu danh sách kênh không hợp lệ (không thể duyệt)."



        found = False

        for c in live_channels:

            if isinstance(c, dict) and c.get("channel_id") == cid:

                found = True

                break

            elif hasattr(c, "get") and callable(getattr(c, "get", None)):

                try:

                    if c.get("channel_id") == cid:

                        found = True

                        break

                except Exception:

                    continue



        if not found:

            return False, f"Kênh '{cid}' không còn tồn tại trong danh sách theo dõi."

        return True, ""



    def _resolve_target_channel(self, cid: Optional[str] = None, require_tree: bool = False) -> Optional[str]:

        """Resolve the target channel ID from explicit argument, context menu click, selection, or tree selection.



        Args:

            cid: Explicit channel ID. If provided, used directly (optionally validated against tree).

            require_tree: If True, require the channel to exist in the tree. Only applies when cid is NOT explicitly provided.

        """

        explicit_cid = cid is not None

        if explicit_cid:

            target = cid

        elif self._context_channel_id:

            target = self._context_channel_id

        elif self.selected_channel_id:

            target = self.selected_channel_id

        else:

            sel = self.tree.selection()

            target = sel[0] if sel else None



        if not target or target.startswith("__group__"):

            return None

        if require_tree and not explicit_cid and not self.tree.exists(target):

            return None

        return target



    def _refresh_channels_after_action(self, preferred_cid: Optional[str] = None) -> bool:

        """Refresh channel data from live handler and re-render. Returns True if refresh succeeded."""

        get_ch_fn = self.handlers.get("get_channels")

        if not get_ch_fn or not callable(get_ch_fn):

            self.append_log("Không thể làm mới danh sách kênh: handler 'get_channels' chưa cấu hình", error=True)

            return False

        try:

            raw_channels = get_ch_fn()

            if raw_channels is None:

                self.append_log("Không thể tải danh sách kênh: handler trả về None", error=True)

                return False



            if isinstance(raw_channels, (str, bytes, dict)) or not hasattr(raw_channels, "__iter__"):

                self.append_log("Dữ liệu danh sách kênh không hợp lệ", error=True)

                return False



            live_channels = list(raw_channels)

        except Exception as e:

            self.append_log(f"Lỗi khi tải hoặc duyệt danh sách kênh: {e}", error=True)

            return False



        self._channels_data = [c for c in live_channels if isinstance(c, dict)]

        self._channels_snapshot = None

        try:

            self._render_current_channels()

        except Exception as render_err:

            self.append_log(f"Lỗi hiển thị danh sách kênh: {render_err}", error=True)

            return False



        # Restore selection if preferred_cid still exists, or clear stale selection

        if preferred_cid and self.tree.exists(preferred_cid):

            self.tree.selection_set(preferred_cid)

            self.tree.focus(preferred_cid)

            self.selected_channel_id = preferred_cid

        elif getattr(self, "selected_channel_id", None) and not self.tree.exists(self.selected_channel_id):

            self.selected_channel_id = None

        return True



    def _show_context_menu(self, event):

        iid = self.tree.identify_row(event.y)

        if not iid or iid.startswith("__group__"):

            return

        self.tree.selection_set(iid)

        self.tree.focus(iid)

        self.selected_channel_id = iid

        self._context_channel_id = iid

        try:

            self.ctx_menu.post(event.x_root, event.y_root)

        finally:

            try:

                self.ctx_menu.grab_release()

            except (tk.TclError, Exception):

                pass



    def refresh_profiles(self):

        """Dirty checking: Cập nhật độc lập field và combo khi danh sách profile thay đổi."""

        ok, live_profiles, _err = load_live_profile_names(self.handlers)

        if not ok:

            # Lỗi fetch tạm thời: giữ nguyên last-known-good profile_names và UI state

            return



        profiles = list(live_profiles)

        self.profile_names = profiles



        # Cập nhật validity và danh sách cho ProfilePickerFields

        if hasattr(self, "add_profile_picker_field"):

            self.add_profile_picker_field.set_profiles(self.profile_names)

        if hasattr(self, "test_profile_picker_field"):

            self.test_profile_picker_field.set_profiles(self.profile_names)



        # Cập nhật filter combo trên bảng kênh

        filter_values = ["Tất cả"] + self.profile_names + (["Chưa gán"] if "Chưa gán" not in self.profile_names else [])

        if hasattr(self, "channel_filter_combo"):

            self.channel_filter_combo.configure(values=filter_values)



        curr_filter = self.channel_filter_var.get()

        if curr_filter not in filter_values:

            self.channel_filter_var.set("Tất cả")

            self._channels_snapshot = None



    def refresh_data(self):

        self.refresh_profiles()

        status = self.handlers.get("get_status", lambda: {})()

        running = "Đang chạy" if status.get("running") else "Đã dừng"

        color = UIThemeTokens.STATUS_LIVE if status.get("running") else UIThemeTokens.STATUS_ERROR

        self.status_var.set(f"Monitor: {running}")

        self.status_label.configure(text_color=color)



        healthy = status.get("healthy", False) if status.get("running") else False

        if status.get("running"):

            mon_state = status.get("monitor_state", "RUNNING")

            if mon_state == "DEGRADED":

                health_text = "DEGRADED - polling đang bảo vệ"

            elif mon_state == "RECOVERING":

                attempt = status.get("recovery_attempt", 0)

                health_text = f"Đang khôi phục tunnel (lần {attempt})"

            elif healthy:

                tunnel_ok = status.get("callback_verified", False)

                subs_total = status.get("subscriptions_total", 0)

                subs_ok = status.get("subscriptions_ok", 0)

                degraded = subs_total - subs_ok

                if degraded > 0:

                    health_text = f"Suy giảm ({subs_ok}/{subs_total} WebSub)"

                elif not tunnel_ok:

                    health_text = "Chưa có tunnel"

                else:

                    health_text = "OK (WebSub Live)"

            else:

                health_text = f"Lỗi: {status.get('health_msg', '?')}"

        else:

            health_text = "-"

        self.health_var.set(f"Sức khỏe: {health_text}")



        self.stats_var.set(

            f"Kênh: {status.get('channels', 0)} | Hàng chờ: {status.get('queue', 0)} | Worker: {status.get('workers', 0)} | Hôm nay: {status.get('downloaded_today', 0)}"

        )



        cookie_status = status.get("cookies_status", "missing")

        if cookie_status == "ok":

            cookie_state = "Có (chưa xác minh live)"

        elif cookie_status == "invalid":

            cookie_state = "File không hợp lệ"

        else:

            cookie_state = "Chưa cấu hình"

        pool_items = None
        pool_getter = self.handlers.get("get_api_keys_pool")
        if callable(pool_getter):
            try:
                pool_items = pool_getter() or []
            except Exception:
                pool_items = None
        if isinstance(pool_items, list):
            total_k = len(pool_items)
            active_k = sum(1 for it in pool_items if it.get("status") == "ACTIVE")
            quota_k = sum(1 for it in pool_items if it.get("status") == "QUOTA_EXCEEDED")
            if total_k == 0:
                pool_txt = "API: Chưa có key"
                badge_col = "#b91c1c"
            elif active_k > 0:
                pool_txt = f"API: {active_k}/{total_k} sống"
                badge_col = "#15803d"
            elif quota_k > 0:
                pool_txt = f"API: 0/{total_k} sống ({quota_k} hết quota)"
                badge_col = "#c2410c"
            else:
                pool_txt = f"API: 0/{total_k} sống"
                badge_col = "#b91c1c"
            self.api_status_var.set(f"{pool_txt} | Cookie: {cookie_state}")
            if hasattr(self, "api_pool_badge_var"):
                self.api_pool_badge_var.set(f"● {pool_txt}")
                self.api_pool_badge_lbl.configure(text_color=badge_col)
        else:
            self.api_status_var.set(
                ("API: OK" if status.get("api_key_set") else "API: Chưa nhập") + f" | Cookie: {cookie_state}"
            )
            if hasattr(self, "api_pool_badge_var"):
                self.api_pool_badge_var.set("API Pool: OK" if status.get("api_key_set") else "API Pool: Chưa nhập")
                self.api_pool_badge_lbl.configure(text_color="#15803d" if status.get("api_key_set") else "#b91c1c")



        port = status.get("callback_port", "")

        cb_url = status.get("callback_url", "") or ""

        last_post = status.get("last_callback_post", "")

        cb_parts = [f"Port: {port}" if port else ""]

        if cb_url:

            provider = str(status.get("tunnel_provider", "tunnel") or "tunnel").title()

            cb_parts.append(f"{provider}: {'OK' if status.get('callback_verified') else '?'}")

        else:

            auth_status = status.get("ngrok_auth_status", "unknown")

            if True:

                cb_parts.append("Tunnel: Chờ kết nối")

        if last_post:

            cb_parts.append(f"POST: {last_post[11:19] if len(last_post) > 19 else last_post}")

        self.callback_var.set(f"Callback: {' | '.join(cb_parts) if cb_parts else '-'}")



        cookie_path = self.handlers.get("get_cookies_file", lambda: "")()

        if cookie_path and self.cookie_var.get() != cookie_path:

            self.cookie_var.set(cookie_path)

            self.cookie_display_var.set(Path(cookie_path).name)
        self._refresh_cookie_pool_summary()



        under_dir_fn = self.handlers.get("get_short_under_dir")

        if under_dir_fn:

            try:

                res = under_dir_fn()

                val = res[1] if isinstance(res, tuple) else str(res or "")

                if val and self.short_under_dir_var.get() != str(val):

                    self.short_under_dir_var.set(str(val))

            except Exception:

                pass



        try:

            self._channels_data = list(self.handlers.get("get_channels", lambda: [])() or [])

        except Exception:

            self._channels_data = []



        snapshot = self._build_channels_snapshot(self._channels_data)

        if snapshot != self._channels_snapshot:

            self._channels_snapshot = snapshot

            self._render_current_channels()



        logs = self.handlers.get("get_logs", lambda: [])()

        for line in logs:

            self.append_log(line, error=("lỗi" in line.lower() or "error" in line.lower() or "fail" in line.lower()))



        self._update_ffmpeg_status()

        self._refresh_ytdlp_status()



    def _update_ffmpeg_status(self):

        try:

            from . import ffmpeg_helper

            ok, msg, src = ffmpeg_helper.check_ffmpeg()

            if ok:

                label = f"FFmpeg: Sẵn sàng ({src})" if src else "FFmpeg: Sẵn sàng"

                self.ffmpeg_status_label.configure(text=label, text_color=UIThemeTokens.STATUS_LIVE)

            else:

                self.ffmpeg_status_label.configure(text="FFmpeg: Chưa cài", text_color=UIThemeTokens.STATUS_ERROR)

        except Exception:

            self.ffmpeg_status_label.configure(text="FFmpeg: ?", text_color=UIThemeTokens.TEXT_MUTED)



    def append_log(self, line, error=False):

        self.log_text.configure(state="normal")

        tag = "ERROR" if error else ("SUCCESS" if "thành công" in line.lower() else "INFO")

        self.log_text.insert("end", line + "\n", tag)

        self.log_text.see("end")

        lines = int(float(self.log_text.index("end-1c").split(".")[0]))

        if lines > 300:

            self.log_text.delete("1.0", "50.0")

        self.log_text.configure(state="disabled")



    def _append_threadsafe(self, line, error=False):

        try:

            self.after(0, lambda: self.append_log(line, error=error))

        except Exception:

            pass



    def _load_max_minutes(self):

        try:

            self.max_minutes_var.set(str(self.handlers.get("get_max_video_minutes", lambda: 0)()))

        except Exception:

            self.max_minutes_var.set("0")



    _QUALITY_DISPLAY_MAP = {
        "360p": "Tối đa 360p (Siêu nhanh)",
        "480p": "Tối đa 480p (Nhanh)",
        "720p": "Tối đa 720p (Cân bằng)",
        "1080p": "Tối đa 1080p (Sắc nét)",
    }

    def _load_video_quality(self):

        try:

            val = str(self.handlers.get("get_video_quality", lambda: "720p")() or "720p").strip().lower()
            norm_q = val if val in self._QUALITY_DISPLAY_MAP else "720p"
            display_val = self._QUALITY_DISPLAY_MAP[norm_q]

            if hasattr(self, "quality_menu"):

                self.quality_menu.set(display_val)

            self.video_quality_var.set(norm_q)

        except Exception:

            try:

                if hasattr(self, "quality_menu"):

                    self.quality_menu.set(self._QUALITY_DISPLAY_MAP["720p"])

                self.video_quality_var.set("720p")

            except Exception:

                pass



    def _load_short_under_dir(self):

        try:

            fn = self.handlers.get("get_short_under_dir")

            if fn:

                res = fn()

                val = res[1] if isinstance(res, tuple) else str(res or "")

                if val:

                    self.short_under_dir_var.set(str(val))

        except Exception:

            pass



    def _load_default_short_min_duration(self):

        try:

            raw = self.handlers.get("get_default_short_min_duration", lambda: 30.0)()

            val = float(raw)

            if 1.0 <= val < 60.0:

                disp = str(int(val)) if val.is_integer() else f"{val:g}"

                self.short_min_bulk_var.set(disp)

                return

        except Exception:

            pass

        self.short_min_bulk_var.set("30")



    def _choose_short_under_dir(self):

        curr = self.short_under_dir_var.get().strip()

        folder = filedialog.askdirectory(title="Chọn thư mục lưu video ngắn dưới mốc", initialdir=curr or None, parent=self)

        if folder:

            self.short_under_dir_var.set(folder)

            ok, msg = self._run_handler("set_short_under_dir", folder)

            if ok:

                self.append_log(f"Đã cập nhật thư mục video ngắn tập trung: {folder}", error=False)

            else:

                self.append_log(f"Lỗi lưu thư mục video ngắn: {msg}", error=True)



    def _open_short_under_dir(self):

        curr = self.short_under_dir_var.get().strip()

        if not curr:

            fn = self.handlers.get("get_short_under_dir")

            if fn:

                res = fn()

                curr = res[1] if isinstance(res, tuple) else str(res or "")

        if curr:

            folder = os.path.normpath(curr)

            if not os.path.exists(folder):

                try:

                    os.makedirs(folder, exist_ok=True)

                except Exception:

                    pass

            if os.path.exists(folder):

                try:

                    os.startfile(folder)

                    return

                except Exception as e:

                    self.append_log(f"Lỗi khi mở thư mục: {e}", error=True)

                    return

        self.append_log("Chưa cấu hình hoặc không tìm thấy thư mục video ngắn", error=True)



    def _on_channel_filter_change(self, _value=None):

        self._channels_snapshot = None

        self._render_current_channels()



    def _on_search_change(self):

        self._channels_snapshot = None

        self._render_current_channels()



    def _filtered_channels(self, channels: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:

        selected = self.channel_filter_var.get()

        query = self.search_var.get().strip().casefold()



        filtered = []

        for item in channels or []:

            # 1. Profile filter

            if selected != "Tất cả":

                if selected == "Chưa gán" and item.get("profile_name"):

                    continue

                if selected != "Chưa gán" and item.get("profile_name", "") != selected:

                    continue



            # 2. Text search query filter (channel_id, title, handle, profile_name)

            if query:

                cid = item.get("channel_id", "").casefold()

                title = (item.get("title") or "").casefold()

                handle = (item.get("handle") or "").casefold()

                pname = (item.get("profile_name") or "").casefold()

                if query not in cid and query not in title and query not in handle and query not in pname:

                    continue



            filtered.append(item)

        return filtered



    def _build_channels_snapshot(self, channels: Sequence[Dict[str, Any]]) -> Tuple:

        rows = []

        for item in channels or []:

            rows.append((

                item.get("channel_id", ""),

                item.get("title", ""),

                item.get("handle", ""),

                item.get("profile_name", ""),

                bool(item.get("active")),

                bool(item.get("hot_poll")),

                bool(item.get("process_short")),

                float(item.get("short_min_duration", 30.0)),

                int(item.get("seen_count", 0) or 0),

                item.get("folder", ""),

            ))

        return tuple(sorted(rows))



    def _group_iid(self, index, profile_name):

        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", profile_name or "Chua_gan").strip("_") or "Chua_gan"

        return f"__group__{safe}"



    def _render_current_channels(self):

        """Điều phối render channels theo view mode (Grouped / Flat) và dọn dẹp selection stale."""

        channels = self._filtered_channels(self._channels_data)

        mode = self.channel_view_mode_var.get()



        if mode == "flat":

            self._render_flat(channels)

        else:

            self._render_grouped(channels)



        # Dọn dẹp selection stale nếu kênh không còn hiển thị trong bảng

        visible_cids = {item.get("channel_id", "") for item in channels if item.get("channel_id")}

        if self.selected_channel_id:

            if self.selected_channel_id in visible_cids and self.tree.exists(self.selected_channel_id):

                self.tree.selection_set(self.selected_channel_id)

            else:

                self.selected_channel_id = None



    def _render_grouped(self, channels: List[Dict[str, Any]]):

        open_groups = {

            iid for iid in self.tree.get_children("")

            if iid.startswith("__group__") and self.tree.item(iid, "open")

        }

        self.tree.delete(*self.tree.get_children(""))

        grouped = {}

        for item in channels:

            profile = item.get("profile_name") or "Chưa gán"

            grouped.setdefault(profile, []).append(item)

        used_group_iids = set()

        for index, profile in enumerate(sorted(grouped.keys(), key=str.casefold)):

            items = sorted(grouped[profile], key=lambda x: (x.get("title") or x.get("channel_id", "")).casefold())

            group_iid = self._group_iid(index, profile)

            base_group_iid = group_iid

            suffix = 2

            while group_iid in used_group_iids:

                group_iid = f"{base_group_iid}_{suffix}"

                suffix += 1

            used_group_iids.add(group_iid)

            group_text = f"📁 [Profile] {profile} ({len(items)} kênh)"

            self.tree.insert(

                "",

                "end",

                iid=group_iid,

                text=group_text,

                values=("", "", "", ""),

                open=(self._first_channel_render or group_iid in open_groups),

                tags=("tag_group",),

            )

            for item in items:

                cid = item.get("channel_id", "")

                if not cid:

                    continue

                title = (item.get("title") or "").strip()

                display_name = title if title else cid

                status_text = "● Hoạt động" if item.get("active") else "Ⅱ Tạm dừng"
                if item.get("hot_poll"):
                    status_text += " • HOT"

                min_sec = int(round(float(item.get("short_min_duration", 30.0))))

                short_text = f"⚡ {min_sec}–60s -> 61s" if item.get("process_short") else "⚪ Giữ nguyên"

                tag = "tag_active" if item.get("active") else "tag_inactive"



                seen_val = item.get("seen_count", 0)

                try:

                    seen_count = int(seen_val)

                except (ValueError, TypeError):

                    seen_count = 0



                values = (

                    cid,

                    status_text,

                    short_text,

                    seen_count,

                )

                self.tree.insert(group_iid, "end", iid=cid, text=display_name, values=values, tags=(tag,))

        self._first_channel_render = False



    def _render_flat(self, channels: List[Dict[str, Any]]):

        self.tree.delete(*self.tree.get_children(""))

        # Sort flat: Profile name -> Channel title -> Channel ID

        sorted_channels = sorted(

            channels,

            key=lambda x: (

                (x.get("profile_name") or "zzz_chua_gan").casefold(),

                (x.get("title") or "").casefold(),

                x.get("channel_id", "").casefold(),

            ),

        )

        for item in sorted_channels:

            cid = item.get("channel_id", "")

            if not cid:

                continue

            title = (item.get("title") or "").strip()

            display_name = title if title else cid

            status_text = "● Hoạt động" if item.get("active") else "Ⅱ Tạm dừng"
            if item.get("hot_poll"):
                status_text += " • HOT"

            min_sec = int(round(float(item.get("short_min_duration", 30.0))))

            short_text = f"⚡ {min_sec}–60s -> 61s" if item.get("process_short") else "⚪ Giữ nguyên"

            tag = "tag_active" if item.get("active") else "tag_inactive"



            seen_val = item.get("seen_count", 0)

            try:

                seen_count = int(seen_val)

            except (ValueError, TypeError):

                seen_count = 0



            values = (

                cid,

                status_text,

                short_text,

                seen_count,

            )

            self.tree.insert("", "end", iid=cid, text=display_name, values=values, tags=(tag,))

        self._first_channel_render = False



    def _open_channel_link(self, event=None, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return



        # Get channel metadata from live data first, then cache

        channel_item = next((c for c in self._channels_data if c.get("channel_id") == target_cid), {})

        channel_url = channel_item.get("channel_url", "").strip()

        if channel_url:

            url = channel_url

        else:

            url = f"https://www.youtube.com/channel/{target_cid}"



        try:

            ok = webbrowser.open(url)

            if not ok:

                self.append_log(f"Không mở được kênh YouTube: {url} (trình duyệt mặc định không phản hồi)", error=True)

        except Exception as e:

            self.append_log(f"Lỗi khi mở kênh YouTube: {e}", error=True)



    def _open_folder(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return



        # Get folder from channel metadata first (may have full path), fallback to tree if column exists

        channel_item = next((c for c in self._channels_data if c.get("channel_id") == target_cid), {})

        folder = channel_item.get("folder", "").strip()

        if not folder and self.tree.exists(target_cid):

            cols = self.tree["columns"]

            if "folder" in cols:

                folder = self.tree.set(target_cid, "folder")



        if not folder:

            self.append_log(f"Kênh {target_cid} chưa có thư mục lưu video được cấu hình", error=True)

            return



        folder = os.path.normpath(folder)

        if not os.path.exists(folder):

            self.append_log(f"Thư mục không tồn tại: {folder}", error=True)

            return



        try:

            os.startfile(folder)

        except Exception as e:

            self.append_log(f"Lỗi khi mở thư mục: {e}", error=True)



    def _get_picker_metadata(self) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[str]]]:

        """Trích xuất metadata dự án và bản đồ các kênh đang liên kết với từng profile."""

        meta_getter = self.handlers.get("get_profiles_meta")

        profile_meta = meta_getter() if callable(meta_getter) else {}

        if not isinstance(profile_meta, dict):

            profile_meta = {}



        channel_assignments: Dict[str, List[str]] = {}

        for ch in getattr(self, "_channels_data", []) or []:

            if not isinstance(ch, dict):

                continue

            pname = str(ch.get("profile_name") or "").strip()

            ch_title = str(ch.get("title") or ch.get("channel_id") or "").strip()

            if pname and ch_title:

                channel_assignments.setdefault(pname, []).append(ch_title)



        return profile_meta, channel_assignments



    def _open_profile_picker(self, cid: Optional[str] = None):

        """Mở Searchable Profile Picker Modal để đổi Profile đích cho kênh đang chọn."""

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return



        # Tra cứu metadata kênh từ cache an toàn

        channel_item = next((c for c in self._channels_data if c.get("channel_id") == target_cid), {})

        tree_text = self.tree.item(target_cid, "text") if self.tree.exists(target_cid) else ""

        title = channel_item.get("title") or tree_text or target_cid

        current_prof = channel_item.get("profile_name") or ""

        profile_meta, channel_assignments = self._get_picker_metadata()



        from ui_dialogs import SearchableProfilePickerModal



        def _on_confirm_profile(new_profile: str) -> Tuple[bool, str]:

            # 1. Revalidate channel exists live before dispatch (fail-closed)

            valid, err = self._validate_channel_live_fail_closed(target_cid)

            if not valid:

                return False, err



            # 2. Revalidate profile live (fail-closed)

            ok_live, live_profiles, msg_live = load_live_profile_names(self.handlers)

            if not ok_live:

                return False, msg_live

            if not live_profiles:

                return False, "Hệ thống hiện không có profile nào khả dụng."

            if new_profile not in live_profiles:

                return False, "Profile không còn tồn tại trong hệ thống; vui lòng chọn lại."



            ok, msg = self._run_handler("set_profile", target_cid, new_profile)

            if ok:

                self.append_log(f"Đã gán profile '{new_profile}' cho kênh {target_cid}", error=False)

                # Refresh từ live data để lấy cả folder/profile mới

                self._refresh_channels_after_action(preferred_cid=target_cid)

            return ok, msg



        SearchableProfilePickerModal(

            parent=self,

            profiles=self.profile_names,

            current_profile=current_prof,

            channel_title=title,

            channel_id=target_cid,

            profile_metadata=profile_meta,

            channel_assignments=channel_assignments,

            return_focus_to=self.tree,

            on_confirm=_on_confirm_profile,

        )



    def _open_add_channel_profile_picker(self):

        """Mở Searchable Profile Picker để chọn nhanh Profile gán cho kênh mới."""

        from ui_dialogs import SearchableProfilePickerModal

        profile_meta, channel_assignments = self._get_picker_metadata()



        def _on_confirm(selected_profile: str) -> Tuple[bool, str]:

            ok, live_profiles, msg = load_live_profile_names(self.handlers)

            if not ok:

                return False, msg

            if not live_profiles:

                return False, "Hệ thống hiện không có profile nào khả dụng."

            if selected_profile not in live_profiles:

                return False, "Profile không còn tồn tại trong hệ thống; vui lòng chọn lại."

            self.profile_var.set(selected_profile)

            return True, ""



        SearchableProfilePickerModal(

            parent=self,

            profiles=self.profile_names,

            current_profile=self.profile_var.get(),

            profile_metadata=profile_meta,

            channel_assignments=channel_assignments,

            title_text="Chọn Profile Cho Kênh Mới",

            header_text="➕ CHỌN PROFILE CHO KÊNH MỚI",

            subject_text="🎯 Chọn profile TikTok sẽ nhận video từ kênh này",

            confirm_text="Chọn Profile",

            return_focus_to=getattr(self, "add_profile_picker_btn", None),

            on_confirm=_on_confirm,

        )



    def _open_test_download_profile_picker(self):

        """Mở Searchable Profile Picker để chọn nhanh Profile cho tải thử nghiệm."""

        from ui_dialogs import SearchableProfilePickerModal

        profile_meta, channel_assignments = self._get_picker_metadata()



        def _on_confirm(selected_profile: str) -> Tuple[bool, str]:

            ok, live_profiles, msg = load_live_profile_names(self.handlers)

            if not ok:

                return False, msg

            if not live_profiles:

                return False, "Hệ thống hiện không có profile nào khả dụng."

            if selected_profile not in live_profiles:

                return False, "Profile không còn tồn tại trong hệ thống; vui lòng chọn lại."

            self.test_profile_var.set(selected_profile)

            return True, ""



        SearchableProfilePickerModal(

            parent=self,

            profiles=self.profile_names,

            current_profile=self.test_profile_var.get(),

            profile_metadata=profile_meta,

            channel_assignments=channel_assignments,

            title_text="Chọn Profile Tải Thử",

            header_text="⚡ CHỌN PROFILE TẢI THỬ NGHIỆM",

            subject_text="🎯 Chọn profile TikTok nhận video tải thử",

            confirm_text="Chọn Profile",

            return_focus_to=getattr(self, "test_profile_picker_btn", None),

            on_confirm=_on_confirm,

        )



    def _save_api_key(self):

        key = self.api_key_entry.get().strip()

        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("save_api_key", key)[1]),

            daemon=True,

        ).start()



    def _start(self):

        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("start")[1]),

            daemon=True,

        ).start()



    def _stop(self):

        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("stop")[1]),

            daemon=True,

        ).start()



    def _retry_ngrok(self):

        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("retry_ngrok")[1]),

            daemon=True,

        ).start()



    def _add_channel(self):

        channel = self.channel_entry.get().strip()

        if not channel:

            self.append_log("Vui lòng nhập URL / @handle / ID kênh YouTube", error=True)

            return



        profile = self.profile_var.get().strip()

        if not profile:

            self.append_log("Vui lòng chọn một profile TikTok trước khi thêm kênh", error=True)

            return



        ok_live, live_profiles, msg_live = load_live_profile_names(self.handlers)

        if not ok_live:

            self.append_log(f"Không thể xác thực danh sách profile: {msg_live}", error=True)

            return

        if profile not in live_profiles:

            if hasattr(self, "add_profile_picker_field"):

                self.add_profile_picker_field.set_profiles(live_profiles)

            self.append_log("Profile đã chọn không còn tồn tại trong hệ thống; vui lòng chọn lại", error=True)

            return



        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("add_channel", channel, profile)[1]),

            daemon=True,

        ).start()

    def _open_batch_distribute_modal(self):
        ok_live, live_profiles, msg_live = load_live_profile_names(self.handlers)
        if not ok_live or not live_profiles:
            self.append_log(f"Không lấy được danh sách profile: {msg_live or 'Trống'}", error=True)
            return

        # Đếm số kênh hiện tại của từng profile để hiển thị gợi ý & lọc nhanh
        cur_channels = self._run_handler("get_channels") or []
        chan_counts = {}
        for ch in cur_channels:
            pn = str((ch or {}).get("profile_name") or "").strip()
            if pn:
                chan_counts[pn] = chan_counts.get(pn, 0) + 1

        dlg = ctk.CTkToplevel(self)
        dlg.title("Rải Kênh YouTube Cho Nhiều Profile")
        dlg.geometry("760x640")
        dlg.minsize(640, 520)
        try:
            dlg.transient(self.winfo_toplevel())
            dlg.grab_set()
        except Exception:
            pass

        body = ctk.CTkFrame(dlg, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=14, pady=12)
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(1, weight=1)

        # Cột trái: Danh sách link kênh + chế độ
        left = ctk.CTkFrame(body, corner_radius=8)
        left.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 8))
        ctk.CTkLabel(left, text="1. Danh sách Kênh YouTube (mỗi dòng 1 link/@handle/ID)", font=UIThemeTokens.FONT_SUBTITLE).pack(anchor="w", padx=10, pady=(8, 4))
        txt_channels = ctk.CTkTextbox(left, height=220, border_width=1)
        txt_channels.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        mode_var = ctk.StringVar(value="round_robin")
        ctk.CTkLabel(left, text="Chế độ chia kênh:", font=UIThemeTokens.FONT_BUTTON).pack(anchor="w", padx=10)
        ctk.CTkRadioButton(left, text="Chia đều vòng tròn (Round-Robin)", variable=mode_var, value="round_robin").pack(anchor="w", padx=14, pady=2)
        ctk.CTkRadioButton(left, text="Tối đa 1 kênh / 1 profile (1-1)", variable=mode_var, value="one_to_one").pack(anchor="w", padx=14, pady=2)

        only_unlinked_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(left, text="Chỉ rải vào profile chưa có kênh (0 kênh)", variable=only_unlinked_var).pack(anchor="w", padx=10, pady=(6, 10))

        # Cột phải: Chọn nhiều Profile
        right = ctk.CTkFrame(body, corner_radius=8)
        right.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(8, 0))
        ctk.CTkLabel(right, text="2. Chọn Profile Đích", font=UIThemeTokens.FONT_SUBTITLE).pack(anchor="w", padx=10, pady=(8, 4))

        search_var = ctk.StringVar(value="")
        ctk.CTkEntry(right, textvariable=search_var, placeholder_text="🔍 Tìm nhanh profile...").pack(fill="x", padx=10, pady=(0, 6))

        btn_row = ctk.CTkFrame(right, fg_color="transparent")
        btn_row.pack(fill="x", padx=10, pady=(0, 4))

        prof_vars = {p: ctk.BooleanVar(value=(chan_counts.get(p, 0) == 0)) for p in live_profiles}
        prof_scroll = ctk.CTkScrollableFrame(right, height=240)
        prof_scroll.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        prof_widgets = {}
        for p in live_profiles:
            cnt = chan_counts.get(p, 0)
            lbl = f"{p} ({cnt} kênh)" if cnt > 0 else f"{p} (chưa có kênh)"
            cb = ctk.CTkCheckBox(prof_scroll, text=lbl, variable=prof_vars[p])
            cb.pack(anchor="w", pady=2)
            prof_widgets[p] = cb

        def _filter_profiles(*_):
            q = search_var.get().strip().casefold()
            for p, cb in prof_widgets.items():
                if not q or q in p.casefold():
                    cb.pack(anchor="w", pady=2)
                else:
                    cb.pack_forget()

        search_var.trace_add("write", _filter_profiles)

        def _select_all(val: bool, only_zero: bool = False):
            for p, var in prof_vars.items():
                if only_zero:
                    var.set(chan_counts.get(p, 0) == 0)
                else:
                    var.set(val)

        ctk.CTkButton(btn_row, text="Chọn tất cả", width=82, height=26, command=lambda: _select_all(True)).pack(side="left", padx=(0, 4))
        ctk.CTkButton(btn_row, text="Chưa có kênh", width=96, height=26, command=lambda: _select_all(True, only_zero=True)).pack(side="left", padx=4)
        ctk.CTkButton(btn_row, text="Bỏ chọn", width=72, height=26, fg_color="#64748b", command=lambda: _select_all(False)).pack(side="left", padx=4)

        # Khung xem trước & trạng thái
        lbl_status = ctk.CTkLabel(dlg, text="Nhập danh sách kênh và bấm Xem trước hoặc Bắt đầu rải.", anchor="w")
        lbl_status.pack(fill="x", padx=14, pady=(0, 4))
        txt_preview = ctk.CTkTextbox(dlg, height=110, border_width=1)
        txt_preview.pack(fill="x", padx=14, pady=(0, 8))
        txt_preview.configure(state="disabled")

        footer = ctk.CTkFrame(dlg, fg_color="transparent")
        footer.pack(fill="x", padx=14, pady=(0, 12))

        def _collect_inputs():
            raw_lines = [ln.strip() for ln in txt_channels.get("1.0", "end").splitlines() if ln.strip()]
            sel_profiles = [p for p in live_profiles if prof_vars[p].get()]
            return raw_lines, sel_profiles

        def _preview():
            raw_lines, sel_profiles = _collect_inputs()
            plan = self._run_handler(
                "plan_distribute_channels",
                raw_lines,
                sel_profiles,
                only_unlinked_var.get(),
                mode_var.get(),
            ) or {"assignments": [], "unassigned": [], "eligible_profiles": []}
            lines = [f"• {a['channel_input']}  ->  {a['profile_name']}" for a in plan.get("assignments", [])]
            if plan.get("unassigned"):
                lines.append(f"--- Dư chưa gán ({len(plan['unassigned'])}): " + ", ".join(plan["unassigned"][:5]))
            txt_preview.configure(state="normal")
            txt_preview.delete("1.0", "end")
            txt_preview.insert("1.0", "\n".join(lines) if lines else "Không có phân bổ hợp lệ (kiểm tra lại danh sách kênh hoặc profile được chọn).")
            txt_preview.configure(state="disabled")
            lbl_status.configure(text=f"Dự kiến rải {len(plan.get('assignments', []))} kênh vào {len(plan.get('eligible_profiles', []))} profile.")

        btn_run = ctk.CTkButton(footer, text="🔀 Bắt Đầu Rải", width=140, height=32, fg_color="#0f766e", hover_color="#115e59")

        def _run_distribute():
            raw_lines, sel_profiles = _collect_inputs()
            if not raw_lines:
                lbl_status.configure(text="⚠️ Vui lòng nhập ít nhất 1 kênh YouTube.")
                return
            if not sel_profiles:
                lbl_status.configure(text="⚠️ Vui lòng chọn ít nhất 1 profile đích.")
                return
            btn_run.configure(state="disabled", text="Đang rải...")
            lbl_status.configure(text="⏳ Đang rải kênh & lấy baseline...")

            def _progress(idx, total, ch_in, pname, ok, detail):
                mark = "✅" if ok else "❌"
                self.after(0, lambda: lbl_status.configure(text=f"[{idx}/{total}] {mark} {ch_in} -> {pname}"))

            def _worker():
                res = self._run_handler(
                    "batch_distribute_channels",
                    raw_lines,
                    sel_profiles,
                    only_unlinked_var.get(),
                    mode_var.get(),
                    _progress,
                ) or {}
                added_cnt = len(res.get("added", []))
                fail_cnt = len(res.get("failed", []))
                unassigned_cnt = len(res.get("unassigned", []))
                msg = f"Hoàn tất rải kênh: ✅ {added_cnt} thành công | ❌ {fail_cnt} lỗi"
                if unassigned_cnt:
                    msg += f" | ⚪ {unassigned_cnt} dư"
                self._append_threadsafe(msg)

                def _finish_ui():
                    btn_run.configure(state="normal", text="🔀 Bắt Đầu Rải")
                    lbl_status.configure(text=msg)
                    try:
                        self._refresh_channels()
                    except Exception:
                        pass

                self.after(0, _finish_ui)

            threading.Thread(target=_worker, daemon=True).start()

        btn_run.configure(command=_run_distribute)
        ctk.CTkButton(footer, text="👁️ Xem Trước", width=110, height=32, fg_color="#2563eb", command=_preview).pack(side="left")
        btn_run.pack(side="right")
        ctk.CTkButton(footer, text="Đóng", width=80, height=32, fg_color="#64748b", command=dlg.destroy).pack(side="right", padx=(0, 8))



    def _download_test(self):

        video = self.test_entry.get().strip()

        if not video:

            self.append_log("Vui lòng nhập URL hoặc Video ID để tải thử", error=True)

            return



        profile = self.test_profile_var.get().strip()

        if not profile:

            self.append_log("Vui lòng chọn một profile TikTok trước khi tải thử", error=True)

            return



        ok_live, live_profiles, msg_live = load_live_profile_names(self.handlers)

        if not ok_live:

            self.append_log(f"Không thể xác thực danh sách profile: {msg_live}", error=True)

            return

        if profile not in live_profiles:

            if hasattr(self, "test_profile_picker_field"):

                self.test_profile_picker_field.set_profiles(live_profiles)

            self.append_log("Profile đã chọn không còn tồn tại trong hệ thống; vui lòng chọn lại", error=True)

            return



        self.append_log(self._run_handler("download_test", video, profile)[1])



    def _choose_cookie_file(self):

        path = filedialog.askopenfilename(

            title="Chọn cookies.txt YouTube",

            filetypes=[("Cookies txt", "*.txt"), ("All files", "*.*")],

        )

        if path:

            self.cookie_var.set(path)

            self.cookie_display_var.set(Path(path).name)



    def _open_youtube_login_browser(self):

        self.append_log("[YouTube Login] Đang mở browser riêng...")



        def run():

            ok, message = self._run_handler("open_youtube_login_browser")

            self._append_threadsafe(f"[YouTube Login] {message}")

            if not ok:

                try:

                    self.after(0, lambda: messagebox.showerror("YouTube Login", message))

                except Exception:

                    pass



        threading.Thread(target=run, daemon=True).start()



    def _save_cookie_file(self):

        path = self.cookie_var.get().strip()

        threading.Thread(

            target=lambda: self._append_threadsafe(self._run_handler("set_cookies_file", path)[1]),

            daemon=True,

        ).start()



    def _clear_cookie_file(self):

        self.cookie_var.set("")

        self.cookie_display_var.set("Chưa chọn cookie")

        self.append_log(self._run_handler("set_cookies_file", "")[1])



    def _refresh_cookie_pool_summary(self):
        try:
            from .core import get_cookie_pool_manager
            counts = get_cookie_pool_manager().get_summary_counts()
            txt = (
                f"🟢 Sẵn sàng: {counts['ready']}  |  "
                f"⏳ Nghỉ: {counts['cooldown']}  |  "
                f"🔴 Hết hạn: {counts['expired']}"
            )
            if hasattr(self, "yt_pool_summary_var"):
                self.yt_pool_summary_var.set(txt)
        except Exception:
            pass

    def _open_cookie_pool_dialog(self):
        YouTubeCookiePoolDialog(
            self,
            on_pool_changed=self._refresh_cookie_pool_summary,
            log_fn=self._append_threadsafe,
        )

    def _quick_login_new_youtube_account(self):
        from .core import get_cookie_pool_manager, open_youtube_pool_login_browser
        pool_mgr = get_cookie_pool_manager()
        acc = pool_mgr.add_account()
        self._refresh_cookie_pool_summary()
        self.append_log(f"[CookiePool] Tạo tài khoản mới '{acc['label']}', đang mở trình duyệt đăng nhập...")

        def run():
            ok, msg = open_youtube_pool_login_browser(
                acc["account_id"],
                on_done=lambda: self.after(0, self._refresh_cookie_pool_summary),
            )
            if not ok:
                try:
                    self.after(0, lambda: messagebox.showerror("Đăng Nhập YouTube", msg))
                except Exception:
                    pass

        threading.Thread(target=run, daemon=True).start()

    def _on_cookie_file_auto_updated(self, cookie_path):
        def update():
            try:
                if cookie_path:
                    self.cookie_var.set(str(cookie_path))
                    self.cookie_display_var.set(Path(cookie_path).name)
                    self._append_threadsafe(f"[CookiePool] Đã tự động nạp cookie: {Path(cookie_path).name}")
                self._refresh_cookie_pool_summary()
            except Exception:
                pass
        try:
            self.after(0, update)
        except Exception:
            pass

    def destroy(self):
        try:
            from .core import unregister_cookie_update_listener
            unregister_cookie_update_listener(self._on_cookie_file_auto_updated)
        except Exception:
            pass
        super().destroy()

    def _check_cookie_file(self):
        path = self.cookie_var.get().strip()
        self.append_log("[Cookies] Đang kiểm tra tính hợp lệ & kết nối Live của cookie YouTube...")

        def run():
            check_path = path if path else None
            if not check_path:
                from .core import AUTO_YOUTUBE_COOKIES_PATH, YOUTUBE_LOGIN_PROFILE, _youtube_login_browser
                if AUTO_YOUTUBE_COOKIES_PATH.exists() and AUTO_YOUTUBE_COOKIES_PATH.stat().st_size > 0:
                    check_path = str(AUTO_YOUTUBE_COOKIES_PATH)
                    self._on_cookie_file_auto_updated(check_path)
                elif YOUTUBE_LOGIN_PROFILE.exists() and not _youtube_login_browser.is_open():
                    self._append_threadsafe("[Cookies] Chưa có file cookie, đang tự động trích xuất từ Profile...")
                    from .cookie_exporter import export_youtube_cookies_cdp
                    exp_ok, exp_msg, _ = export_youtube_cookies_cdp(YOUTUBE_LOGIN_PROFILE, AUTO_YOUTUBE_COOKIES_PATH)
                    if exp_ok:
                        check_path = str(AUTO_YOUTUBE_COOKIES_PATH)
                        self._on_cookie_file_auto_updated(check_path)
                    else:
                        self._append_threadsafe(f"[Cookies] {exp_msg}", error=True)

            check_fn = self.handlers.get("check_cookies", None)
            if callable(check_fn):
                ok, msg = check_fn(check_path)
            else:
                from .core import check_youtube_cookie_live
                ok, msg = check_youtube_cookie_live(check_path)

            self._append_threadsafe(f"[Cookies] {msg}", error=not ok)
            try:
                from tkinter import messagebox
                if ok:
                    self.after(0, lambda: messagebox.showinfo("Kiểm tra Cookie", f"Cookie YouTube hoạt động tốt!\n{msg}"))
                else:
                    self.after(0, lambda: messagebox.showerror("Lỗi Cookie", f"Kiểm tra thất bại:\n{msg}"))
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()



    def _relearn_all_schedules(self):
        if getattr(self, "_relearn_all_running", False):
            return
        self._relearn_all_running = True
        try:
            self.btn_relearn_all.configure(state="disabled", text="⏳ Đang học lại lịch...")
        except Exception:
            pass
        self.append_log("[Learner] Bắt đầu học lại lịch đăng hàng loạt (30 video mới nhất/kênh)...")

        def _on_progress(done, total, _cid, _ok, _info):
            def _upd():
                try:
                    self.btn_relearn_all.configure(text=f"⏳ Đang học ({done}/{total})...")
                except Exception:
                    pass
            try:
                self.after(0, _upd)
            except Exception:
                pass

        def _run():
            try:
                from .core import reanalyze_all_channels_schedules
                summary = reanalyze_all_channels_schedules(progress_callback=_on_progress)
            except Exception as exc:
                summary = {
                    "ok": False,
                    "error": str(exc),
                    "total": 0,
                    "updated": 0,
                    "failed": 0,
                    "total_windows": 0,
                    "errors": [],
                }

            def _apply():
                self._relearn_all_running = False
                try:
                    self.btn_relearn_all.configure(state="normal", text="🧠 Học lại lịch tất cả kênh")
                except Exception:
                    pass
                if not summary.get("ok"):
                    self.append_log(
                        f"[Learner] Học hàng loạt thất bại: {summary.get('error') or 'Lỗi không xác định'}",
                        error=True,
                    )
                    return
                total = int(summary.get("total") or 0)
                updated = int(summary.get("updated") or 0)
                failed = int(summary.get("failed") or 0)
                total_windows = int(summary.get("total_windows") or 0)
                self.append_log(
                    f"[Learner] Đã học lại {updated}/{total} kênh (tổng {total_windows} khung giờ), lỗi: {failed}."
                )
                for err in (summary.get("errors") or [])[:5]:
                    self.append_log(
                        f"[Learner] Lỗi {err.get('channel_id')}: {err.get('error')}",
                        error=True,
                    )
                if updated > 0:
                    try:
                        self._refresh_channels_after_action(self.selected_channel_id)
                    except Exception:
                        pass

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_run, daemon=True).start()

    def _check_video_publish_time(self):
        raw = self.pub_check_url_var.get().strip() if hasattr(self, "pub_check_url_var") else ""
        if not raw:
            self.pub_check_result_var.set("Vui lòng dán link video YouTube hoặc ID.")
            return
        self.pub_check_result_var.set("Đang kiểm tra thời gian publish...")
        try:
            self.btn_check_pub_time.configure(state="disabled")
        except Exception:
            pass

        def _run():
            try:
                from .core import fetch_video_publish_time
                info = fetch_video_publish_time(raw)
            except Exception as exc:
                info = {"ok": False, "error": str(exc)}

            def _apply():
                try:
                    self.btn_check_pub_time.configure(state="normal")
                except Exception:
                    pass
                if not info.get("ok"):
                    err = str(info.get("error") or "Không kiểm tra được.")
                    self.pub_check_result_var.set(f"❌ {err}")
                    self.append_log(f"[PubCheck] {err}", error=True)
                    return
                lines = []
                title = str(info.get("title") or "").strip()
                if title:
                    lines.append(title[:60] + ("..." if len(title) > 60 else ""))
                pub_local = str(info.get("published_at_local") or "").strip()
                pub_utc = str(info.get("published_at_utc") or "").strip()
                if pub_local:
                    lines.append(f"🕒 Publish (VN): {pub_local}")
                if pub_utc:
                    lines.append(f"🌐 UTC: {pub_utc}")
                sched_local = str(info.get("scheduled_start_local") or "").strip()
                if sched_local:
                    lines.append(f"📅 Lịch hẹn: {sched_local}")
                actual_local = str(info.get("actual_start_local") or "").strip()
                if actual_local:
                    lines.append(f"▶ Thực tế phát: {actual_local}")
                extra = []
                if info.get("channel_title"):
                    extra.append(str(info["channel_title"]))
                if info.get("privacy_status"):
                    extra.append(str(info["privacy_status"]))
                if info.get("duration_seconds"):
                    extra.append(f"{float(info['duration_seconds']):.0f}s")
                if extra:
                    lines.append(" | ".join(extra))
                self.pub_check_result_var.set("\n".join(lines))
                self.append_log(
                    f"[PubCheck] {info.get('video_id')} | Publish: {pub_local or pub_utc} | UTC: {pub_utc} | {title}"
                )

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_run, daemon=True).start()

    def _save_max_minutes(self):

        value = self.max_minutes_var.get().strip()



        def run():

            ok, msg = self._run_handler("set_max_video_minutes", value)

            if ok:

                try:

                    self.after(0, lambda: self.max_minutes_var.set(str(value)))

                except Exception:

                    pass

            self._append_threadsafe(msg, error=not ok)



        threading.Thread(target=run, daemon=True).start()



    def _save_bulk_short_min_duration(self):

        raw = self.short_min_bulk_var.get().strip()

        try:

            val_float = float(raw)

            if val_float < 1.0 or val_float >= 60.0:

                messagebox.showerror(

                    "Giá trị không hợp lệ",

                    "Mốc giây tối thiểu phải từ 1 đến dưới 60 giây (ví dụ: 30).",

                    parent=self,

                )

                return

        except ValueError:

            messagebox.showerror(

                "Giá trị không hợp lệ",

                "Mốc giây tối thiểu phải từ 1 đến dưới 60 giây (ví dụ: 30).",

                parent=self,

            )

            return



        val_clean = round(val_float, 1)

        disp = str(int(val_clean)) if val_clean.is_integer() else f"{val_clean:g}"



        def run():

            ok, msg = self._run_handler("set_all_short_min_duration", val_clean)

            if ok:

                def _apply_ui():

                    try:

                        self.short_min_bulk_var.set(disp)

                        self._refresh_channels_after_action()

                    except Exception:

                        pass



                try:

                    self.after(0, _apply_ui)

                except Exception:

                    pass

            self._append_threadsafe(msg, error=not ok)



        threading.Thread(target=run, daemon=True).start()



    def _on_quality_change(self, choice):
        low = str(choice or "").lower()
        if "360p" in low:
            target_q = "360p"
        elif "480p" in low:
            target_q = "480p"
        elif "1080p" in low:
            target_q = "1080p"
        else:
            target_q = "720p"

        old_q = self.video_quality_var.get()

        if target_q == old_q:

            return



        def run():

            ok, msg = self._run_handler("set_video_quality", target_q)

            if ok:

                try:

                    self.after(0, lambda: self.video_quality_var.set(target_q))

                except Exception:

                    pass

            else:

                old_display = self._QUALITY_DISPLAY_MAP.get(old_q, self._QUALITY_DISPLAY_MAP["720p"])

                try:

                    self.after(0, lambda: self.quality_menu.set(old_display))

                except Exception:

                    pass

            self._append_threadsafe(msg, error=not ok)



        threading.Thread(target=run, daemon=True).start()



    def _install_ffmpeg(self):

        def _run():

            try:

                self.after(0, lambda: self.ffmpeg_status_label.configure(

                    text="FFmpeg: Đang tải...",

                    text_color=UIThemeTokens.STATUS_WARN,

                ))

            except Exception:

                pass

            self._append_threadsafe("Đang tải FFmpeg...", error=False)

            from . import ffmpeg_helper

            try:

                ffmpeg_helper.ensure_ffmpeg(progress_callback=lambda msg, pct: self._append_threadsafe(msg, error=False))

                self._append_threadsafe("FFmpeg đã cài đặt thành công", error=False)

                self._update_ffmpeg_status()

            except Exception as e:

                self._append_threadsafe(f"Lỗi cài FFmpeg: {e}", error=True)

                self._update_ffmpeg_status()



        threading.Thread(target=_run, daemon=True).start()



    def _refresh_ytdlp_status(self):

        try:

            from . import ytdlp_updater

            version = ytdlp_updater.get_ytdlp_version()

            text = f"yt-dlp: {version}" if version else "yt-dlp: ?"

            try:

                self.after(0, lambda: self.ytdlp_label.configure(text=text))

            except Exception:

                pass

        except Exception:

            pass



    def _update_ytdlp(self):

        def _run():

            from . import ytdlp_updater

            self._append_threadsafe(f"yt-dlp hiện tại: {ytdlp_updater.get_ytdlp_version()}", error=False)

            ok, msg = ytdlp_updater.update_ytdlp()

            self._append_threadsafe(msg, error=not ok)

            self._refresh_ytdlp_status()



        threading.Thread(target=_run, daemon=True).start()



    def _toggle_active(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return

        valid, err = self._validate_channel_live_fail_closed(target_cid)

        if not valid:

            self.append_log(f"Không thể đổi trạng thái theo dõi: {err}", error=True)

            return

        ok, msg = self._run_handler("toggle_active", target_cid)

        if ok:

            self.append_log(f"Đã đổi trạng thái theo dõi kênh {target_cid}: {msg}", error=False)

            self._refresh_channels_after_action(preferred_cid=target_cid)

        else:

            self.append_log(f"Lỗi đổi trạng thái theo dõi {target_cid}: {msg}", error=True)



    def _toggle_hot_poll(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return

        valid, err = self._validate_channel_live_fail_closed(target_cid)

        if not valid:

            self.append_log(f"Không thể đổi Quét nhanh (API HOT): {err}", error=True)

            return

        ok, msg = self._run_handler("toggle_hot_poll", target_cid)

        if ok:

            self.append_log(f"Đã đổi Quét nhanh (API HOT) kênh {target_cid}: {msg}", error=False)

            self._refresh_channels_after_action(preferred_cid=target_cid)

        else:

            self.append_log(f"Lỗi đổi Quét nhanh (API HOT) {target_cid}: {msg}", error=True)



    def _toggle_short(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return

        valid, err = self._validate_channel_live_fail_closed(target_cid)

        if not valid:

            self.append_log(f"Không thể đổi trạng thái Shorts: {err}", error=True)

            return

        ok, msg = self._run_handler("toggle_short", target_cid)

        if ok:

            self.append_log(f"Đã đổi trạng thái Shorts kênh {target_cid}: {msg}", error=False)

            self._refresh_channels_after_action(preferred_cid=target_cid)

        else:

            self.append_log(f"Lỗi đổi trạng thái Shorts {target_cid}: {msg}", error=True)



    def _set_channel_short_duration(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return

        valid, err = self._validate_channel_live_fail_closed(target_cid)

        if not valid:

            self.append_log(f"Không thể đổi mốc Shorts: {err}", error=True)

            return



        channel_item = next((c for c in self._channels_data if c.get("channel_id") == target_cid), {})

        curr_min = channel_item.get("short_min_duration", 30.0)

        title = channel_item.get("title") or target_cid



        from tkinter import simpledialog

        new_val = simpledialog.askstring(

            "Cài đặt mốc Shorts",

            f"Nhập mốc thời gian tối thiểu (giây) để xử lý Shorts cho kênh:\n'{title}'\n(Video từ mốc này đến 60s sẽ làm chậm lên 61s, dưới mốc sẽ lưu vào thư mục tập trung):",

            initialvalue=str(int(curr_min) if float(curr_min).is_integer() else curr_min),

            parent=self,

        )

        if new_val is None:

            return

        try:

            val_float = float(new_val.strip())

            if val_float <= 0 or val_float >= 60:

                messagebox.showerror("Giá trị không hợp lệ", "Mốc giây tối thiểu phải lớn hơn 0 và nhỏ hơn 60 giây.", parent=self)

                return

        except ValueError:

            messagebox.showerror("Giá trị không hợp lệ", "Vui lòng nhập một số hợp lệ (ví dụ: 30 hoặc 40).", parent=self)

            return



        ok, msg = self._run_handler("set_short_min_duration", target_cid, val_float)

        if ok:

            self.append_log(f"Đã cập nhật mốc Shorts kênh {title} ({target_cid}) thành {val_float:.0f}s: {msg}", error=False)

            self._refresh_channels_after_action(preferred_cid=target_cid)

        else:

            self.append_log(f"Lỗi đổi mốc Shorts {target_cid}: {msg}", error=True)



    def _remove_with_confirm(self, cid: Optional[str] = None):

        target_cid = self._resolve_target_channel(cid, require_tree=True)

        if not target_cid:

            return

        valid, err = self._validate_channel_live_fail_closed(target_cid)

        if not valid:

            self.append_log(f"Không thể xóa kênh: {err}", error=True)

            return

        # Get channel title for confirmation dialog

        channel_item = next((c for c in self._channels_data if c.get("channel_id") == target_cid), {})

        title = channel_item.get("title", target_cid)

        if messagebox.askyesno("Xác nhận xóa kênh", f"Bạn có chắc muốn xóa kênh '{title}' ({target_cid}) khỏi danh sách theo dõi?"):

            self._remove(target_cid=target_cid)



    def _remove(self, target_cid: Optional[str] = None):

        cid = self._resolve_target_channel(target_cid, require_tree=True)

        if not cid:

            return

        valid, err = self._validate_channel_live_fail_closed(cid)

        if not valid:

            self.append_log(f"Không thể xóa kênh: {err}", error=True)

            return

        ok, msg = self._run_handler("remove_channel", cid)

        if ok:

            self.append_log(f"Đã xóa kênh {cid}: {msg}", error=False)

            # Clear context and selection since channel is removed

            self._context_channel_id = None

            self.selected_channel_id = None

            self._refresh_channels_after_action(preferred_cid=None)

        else:

            self.append_log(f"Lỗi xóa kênh {cid}: {msg}", error=True)



    def _open_keys_dialog(self):

        """Mở modal quản lý danh sách nhiều API Key (Pool)."""

        shortcut = self.handlers.get("open_api_polling")

        if shortcut:

            shortcut()

            return

        from .polling_ui import ApiPollingView

        dialog = ctk.CTkToplevel(self)

        dialog.title("⚡ API & Quét Video")

        dialog.geometry("920x760")

        ApiPollingView(dialog).pack(fill="both", expand=True)



    def _open_channel_activity_dialog(self):

        """Mở modal kiểm tra hoạt động kênh & lọc các kênh quá 48h chưa ra video."""

        if getattr(self, "_activity_dialog", None) is not None:

            try:

                if self._activity_dialog.winfo_exists():

                    self._activity_dialog.lift()

                    self._activity_dialog.focus()

                    return

            except Exception:

                pass

        from .activity_dialog import ChannelActivityReviewDialog

        self._activity_dialog = ChannelActivityReviewDialog(self, on_channels_changed=self._refresh_channels_after_action)



    def _ping_channel_hub(self, cid=None):
        target_cid = self._context_channel_id if cid is None else cid
        if not target_cid:
            self.append_log("[WebSub] Vui lòng chọn một kênh để gửi ping Google Hub", error=True)
            return
        self.append_log(f"[WebSub] Đang gửi ping đánh thức Google Hub cho {target_cid}...")
        import threading
        def _run():
            ok = self._run_handler("ping_channel_hub", target_cid)
            if ok:
                self._append_threadsafe(f"[WebSub] Google Hub đã nhận ping cho kênh {target_cid} (HTTP 204)")
            else:
                self._append_threadsafe(f"[WebSub] Không gửi được ping tới Google Hub cho {target_cid}", error=True)
        threading.Thread(target=_run, daemon=True).start()

    def _trigger_manual_ping(self):
        self.append_log("[WebSub] Kích hoạt quét ngay & đánh thức Google Hub toàn bộ kênh...")
        import threading
        def _run():
            count = self._run_handler("trigger_manual_scan_and_ping")
            self._append_threadsafe(f"[WebSub] Hoàn tất kích hoạt Google Hub ({count or 0} kênh active)")
        threading.Thread(target=_run, daemon=True).start()

    def _open_schedule_dialog(self):

        """Mở modal xem lịch học đăng video & quản lý khung giờ thủ công."""

        cid = self._context_channel_id or self.selected_channel_id

        if not cid:

            self.append_log("Vui lòng chọn một kênh để xem lịch.", error=True)

            return



        channel_item = next((c for c in self._channels_data if c.get("channel_id") == cid), {})

        title = channel_item.get("title") or cid



        top = ctk.CTkToplevel(self)

        top.title(f"📊 Lịch Đăng Video - {title}")

        top.geometry("680x540")

        top.grab_set()



        ctk.CTkLabel(

            top,

            text=f"LỊCH ĐĂNG VIDEO & CỬA SỔ POLLING: {title}",

            font=UIThemeTokens.FONT_TITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", padx=16, pady=(12, 2))



        ctk.CTkLabel(

            top,

            text=f"Channel ID: {cid} | Múi giờ: {channel_item.get('timezone', 'Asia/Ho_Chi_Minh')}",

            font=UIThemeTokens.FONT_BADGE,

            text_color=UIThemeTokens.TEXT_MUTED,

        ).pack(anchor="w", padx=16, pady=(0, 8))



        content_scroll = ctk.CTkScrollableFrame(top)

        content_scroll.pack(fill="both", expand=True, padx=16, pady=(0, 10))



        learned = channel_item.get("schedule_learned") or {}

        pred_wins = learned.get("predicted_windows") or []

        conf = learned.get("confidence_score", 0.0)



        ctk.CTkLabel(

            content_scroll,

            text=f"🤖 KHUNG GIỜ DỰ ĐOÁN (Tự học: {len(pred_wins)} khung, Độ tin cậy: {int(conf*100)}%)",

            font=UIThemeTokens.FONT_SUBTITLE,

            text_color=UIThemeTokens.ACCENT_PRIMARY,

        ).pack(anchor="w", pady=(6, 4))



        if not pred_wins:

            ctk.CTkLabel(

                content_scroll,

                text="Chưa có dữ liệu lịch học (bấm nút 'Phân tích lại lịch' bên dưới).",

                font=UIThemeTokens.FONT_BODY,

                text_color=UIThemeTokens.TEXT_MUTED,

            ).pack(anchor="w", pady=(0, 8))

        else:

            for pw in pred_wins:

                p_row = ctk.CTkFrame(content_scroll, fg_color=UIThemeTokens.BG_CARD, corner_radius=6)

                p_row.pack(fill="x", pady=2)

                exp = pw.get("expected_time", "")

                st = pw.get("start_time", "")

                et = pw.get("end_time", "")

                sm = pw.get("sample_count", 0)

                cf = int(float(pw.get("confidence", 0)) * 100)

                try:
                    from .core import get_config as _get_yc
                    _pi = float((_get_yc().get("predictive_polling") or {}).get("poll_interval_seconds", 0.5))
                    _pi_lbl = f"{_pi:g}s"
                except Exception:
                    _pi_lbl = "0.5s"
                ctk.CTkLabel(p_row, text=f"⏰ Giờ dự kiến: {exp}  ➔  Quét {_pi_lbl} từ {st} đến {et}", font=("Segoe UI Semibold", 10), text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=8, pady=4)

                ctk.CTkLabel(p_row, text=f"Mẫu: {sm} video | Tin cậy: {cf}%", font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_MUTED).pack(side="right", padx=8)



        ctk.CTkLabel(
            content_scroll,
            text="Lịch đang được tự động phân tích & cập nhật lại mỗi ngày từ 30 video gần nhất.",
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(anchor="w", pady=(4, 10))



        ctk.CTkLabel(

            content_scroll,

            text="✍️ KHUNG GIỜ THỦ CÔNG (Người dùng tự thêm / khóa)",

            font=UIThemeTokens.FONT_SUBTITLE,

            text_color=UIThemeTokens.TEXT_PRIMARY,

        ).pack(anchor="w", pady=(6, 4))



        manual_wins = list(channel_item.get("manual_windows") or [])

        manual_container = ctk.CTkFrame(content_scroll, fg_color="transparent")

        manual_container.pack(fill="x", pady=(0, 8))



        def _render_manual():

            for w in manual_container.winfo_children():

                w.destroy()

            if not manual_wins:

                ctk.CTkLabel(manual_container, text="Chưa có khung giờ thủ công nào.", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_MUTED).pack(anchor="w")

                return

            for idx, mw in enumerate(manual_wins):

                m_row = ctk.CTkFrame(manual_container, fg_color=UIThemeTokens.BG_CARD, corner_radius=6)

                m_row.pack(fill="x", pady=2)

                st = mw.get("start_time", "00:00")

                et = mw.get("end_time", "00:00")

                lk = "🔒 Khóa" if mw.get("locked") else "Mở"

                try:
                    from .core import get_config as _get_yc_m
                    _pi_m = float((_get_yc_m().get("predictive_polling") or {}).get("poll_interval_seconds", 0.5))
                    _pi_m_lbl = f"{_pi_m:g}s"
                except Exception:
                    _pi_m_lbl = "0.5s"
                ctk.CTkLabel(m_row, text=f"Quét {_pi_m_lbl} từ {st} đến {et} ({lk})", font=("Segoe UI Semibold", 10), text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=8, pady=4)



                def _del_mw(i=idx):

                    manual_wins.pop(i)

                    from .core import update_channel_manual_windows

                    update_channel_manual_windows(cid, manual_wins)

                    _render_manual()



                ctk.CTkButton(m_row, text="Xóa", width=50, height=22, fg_color=UIThemeTokens.STATUS_ERROR, command=_del_mw).pack(side="right", padx=6)



        _render_manual()



        form_frame = ctk.CTkFrame(content_scroll, fg_color=UIThemeTokens.BG_CARD, corner_radius=6)

        form_frame.pack(fill="x", pady=(6, 12), padx=2)



        ctk.CTkLabel(form_frame, text="Thêm khung giờ mới:", font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", padx=8, pady=(6, 2))

        inputs_row = ctk.CTkFrame(form_frame, fg_color="transparent")

        inputs_row.pack(fill="x", padx=8, pady=(0, 8))



        ctk.CTkLabel(inputs_row, text="Từ:", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=(0, 4))

        start_entry = ctk.CTkEntry(inputs_row, width=65, height=26, placeholder_text="17:50")

        start_entry.pack(side="left", padx=(0, 8))



        ctk.CTkLabel(inputs_row, text="Đến:", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=(0, 4))

        end_entry = ctk.CTkEntry(inputs_row, width=65, height=26, placeholder_text="18:10")

        end_entry.pack(side="left", padx=(0, 8))



        locked_var = ctk.BooleanVar(value=True)

        ctk.CTkCheckBox(inputs_row, text="Khóa (Locked)", variable=locked_var, font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=(0, 8))



        def _add_manual():

            st_val = start_entry.get().strip()

            et_val = end_entry.get().strip()

            if not st_val or not et_val:

                return

            new_mw = {

                "id": f"man_{st_val.replace(':', '')}_{int(time.time())}",

                "start_time": st_val,

                "end_time": et_val,

                "days": [0, 1, 2, 3, 4, 5, 6],

                "enabled": True,

                "locked": locked_var.get(),

                "source": "MANUAL",

            }

            manual_wins.append(new_mw)

            from .core import update_channel_manual_windows

            update_channel_manual_windows(cid, manual_wins)

            start_entry.delete(0, "end")

            end_entry.delete(0, "end")

            _render_manual()



        ctk.CTkButton(inputs_row, text="+ Thêm", width=70, height=26, command=_add_manual).pack(side="right")

        ctk.CTkButton(top, text="Đóng", width=100, height=30, command=top.destroy).pack(pady=(0, 12))


class YouTubeCookiePoolDialog(ctk.CTkToplevel):
    """Cửa sổ quản lý Kho Tài Khoản YouTube (Multi-Account Cookie Pool)."""

    def __init__(self, parent, on_pool_changed=None, log_fn=None):
        super().__init__(parent)
        self.title("🍪 Kho Tài Khoản YouTube (Xoay Vòng Tải Video)")
        self.geometry("820x520")
        self.minsize(700, 420)
        self.transient(parent)
        self.grab_set()
        self.on_pool_changed = on_pool_changed
        self.log_fn = log_fn or (lambda _m: None)
        self._build_ui()
        self._reload_table()

    def _build_ui(self):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=14, pady=(12, 6))

        ctk.CTkLabel(
            header,
            text="🍪 Quản Lý Kho Cookie YouTube (Tự động xoay vòng & cách ly 403)",
            font=UIThemeTokens.FONT_TITLE if hasattr(UIThemeTokens, "FONT_TITLE") else ("Segoe UI", 14, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        ).pack(side="left")

        self.lbl_status = ctk.CTkLabel(
            header,
            text="",
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        self.lbl_status.pack(side="right")

        # Action toolbar
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=14, pady=(0, 6))

        ctk.CTkButton(
            bar, text="+ Thêm & Đăng Nhập Chrome", height=30,
            fg_color=UIThemeTokens.STATUS_LIVE, hover_color="#15803d",
            font=UIThemeTokens.FONT_BUTTON, command=self._add_and_login,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            bar, text="📁 Nhập File .txt", height=30, width=120,
            fg_color=UIThemeTokens.ACCENT_PRIMARY, hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            font=UIThemeTokens.FONT_BUTTON, command=self._import_txt,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            bar, text="🔄 Đăng Nhập Lại", height=30, width=120,
            font=UIThemeTokens.FONT_BUTTON, command=self._relogin_selected,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            bar, text="🌐 Gắn Proxy", height=30, width=95,
            fg_color="#64748b", hover_color="#475569",
            font=UIThemeTokens.FONT_BUTTON, command=self._set_proxy_selected,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            bar, text="🩺 Kiểm Tra Live", height=30, width=115,
            fg_color="#0ea5e9", hover_color="#0284c7",
            font=UIThemeTokens.FONT_BUTTON, command=self._check_live_all,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            bar, text="🗑️ Xóa", height=30, width=70,
            fg_color=UIThemeTokens.STATUS_ERROR, hover_color="#b91c1c",
            font=UIThemeTokens.FONT_BUTTON, command=self._delete_selected,
        ).pack(side="right")

        # Table
        table_frame = ctk.CTkFrame(self, fg_color=UIThemeTokens.BG_CARD, corner_radius=8, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        table_frame.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        cols = ("label", "status", "proxy", "stats", "note")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("label", text="Tên Tài Khoản")
        self.tree.column("label", width=130, stretch=False)
        self.tree.heading("status", text="Trạng Thái")
        self.tree.column("status", width=130, stretch=False)
        self.tree.heading("proxy", text="Proxy (Tùy chọn)")
        self.tree.column("proxy", width=160, stretch=False)
        self.tree.heading("stats", text="Thành công / Lỗi")
        self.tree.column("stats", width=115, anchor="center", stretch=False)
        self.tree.heading("note", text="Ghi Chú")
        self.tree.column("note", width=230, stretch=True)

        self.tree.tag_configure("ready", foreground="#16a34a")
        self.tree.tag_configure("cooldown", foreground="#d97706")
        self.tree.tag_configure("expired", foreground="#dc2626")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=6)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=14, pady=(0, 12))
        ctk.CTkLabel(
            footer,
            text="💡 Mẹo: Nên đăng nhập 3–10 tài khoản YouTube khác nhau. Khi 1 acc dính 403/Reload, tool tự cách ly 5 phút và xoay ngay sang acc khác.",
            font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(side="left")
        ctk.CTkButton(footer, text="Đóng", width=90, height=28, command=self.destroy).pack(side="right")

    def _reload_table(self):
        from .core import get_cookie_pool_manager
        pool_mgr = get_cookie_pool_manager()
        accs = pool_mgr.list_accounts()
        for item in self.tree.get_children():
            self.tree.delete(item)

        now = time.time()
        for acc in accs:
            st = acc.get("status", "NO_COOKIE")
            if st == "READY":
                st_txt, tag = "🟢 Sẵn sàng", "ready"
            elif st == "COOLDOWN":
                rem = max(0, int(float(acc.get("cooldown_until") or 0) - now))
                st_txt, tag = f"⏳ Nghỉ ({rem}s)", "cooldown"
            elif st == "EXPIRED":
                st_txt, tag = "🔴 Hết hạn", "expired"
            else:
                st_txt, tag = "⚪ Chưa đăng nhập", "expired"

            proxy_raw = str(acc.get("proxy") or "").strip()
            proxy_disp = proxy_raw.split(":")[0] + ":" + proxy_raw.split(":")[1] if ":" in proxy_raw else (proxy_raw or "Direct (Mặc định)")
            stats_txt = f"{acc.get('success_count', 0)} OK / {acc.get('fail_count', 0)} lỗi"
            note_txt = acc.get("last_error") or ("Đã có file cookie" if Path(acc.get("cookies_path", "")).is_file() else "Bấm Đăng Nhập Lại")

            self.tree.insert(
                "", "end", iid=acc["account_id"],
                values=(acc.get("label", acc["account_id"]), st_txt, proxy_disp, stats_txt, note_txt),
                tags=(tag,),
            )

        counts = pool_mgr.get_summary_counts()
        self.lbl_status.configure(text=f"Tổng: {counts['total']} acc | Sẵn sàng: {counts['ready']}")
        if callable(self.on_pool_changed):
            try:
                self.on_pool_changed()
            except Exception:
                pass

    def _get_selected_id(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def _add_and_login(self):
        from tkinter import simpledialog
        label = simpledialog.askstring("Thêm Tài Khoản YouTube", "Nhập tên gợi nhớ (để trống để tự đặt):", parent=self)
        if label is None:
            return
        from .core import get_cookie_pool_manager, open_youtube_pool_login_browser
        acc = get_cookie_pool_manager().add_account(label=label.strip() or None)
        self._reload_table()
        self.log_fn(f"[CookiePool] Đang mở trình duyệt cho '{acc['label']}'...")

        def run():
            ok, msg = open_youtube_pool_login_browser(
                acc["account_id"],
                on_done=lambda: self.after(0, self._reload_table),
            )
            if not ok:
                try:
                    self.after(0, lambda: messagebox.showerror("Lỗi", msg, parent=self))
                except Exception:
                    pass

        threading.Thread(target=run, daemon=True).start()

    def _relogin_selected(self):
        acc_id = self._get_selected_id()
        if not acc_id:
            messagebox.showwarning("Chưa chọn", "Vui lòng chọn 1 tài khoản trong danh sách.", parent=self)
            return
        from .core import open_youtube_pool_login_browser
        threading.Thread(
            target=lambda: open_youtube_pool_login_browser(acc_id, on_done=lambda: self.after(0, self._reload_table)),
            daemon=True,
        ).start()

    def _import_txt(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Chọn file cookie YouTube (.txt)",
            filetypes=[("Netscape Cookie TXT", "*.txt"), ("All Files", "*.*")],
        )
        if not path:
            return
        from .core import get_cookie_pool_manager
        ok, msg, _acc = get_cookie_pool_manager().import_cookie_file(path)
        self._reload_table()
        if ok:
            messagebox.showinfo("Thành công", msg, parent=self)
        else:
            messagebox.showerror("Lỗi", msg, parent=self)

    def _set_proxy_selected(self):
        acc_id = self._get_selected_id()
        if not acc_id:
            messagebox.showwarning("Chưa chọn", "Vui lòng chọn 1 tài khoản để gắn Proxy.", parent=self)
            return
        from tkinter import simpledialog
        from .core import get_cookie_pool_manager
        pool_mgr = get_cookie_pool_manager()
        acc = pool_mgr.get_account(acc_id)
        cur_p = acc.get("proxy", "") if acc else ""
        new_p = simpledialog.askstring(
            "Gắn Proxy Cho Tài Khoản YouTube",
            "Nhập Proxy (ip:port:user:pass) hoặc để trống để dùng mạng trực tiếp (Direct):",
            initialvalue=cur_p,
            parent=self,
        )
        if new_p is None:
            return
        pool_mgr.set_account_proxy(acc_id, new_p.strip())
        self._reload_table()

    def _check_live_all(self):
        from .core import get_cookie_pool_manager, check_youtube_cookie_live
        pool_mgr = get_cookie_pool_manager()
        accs = pool_mgr.list_accounts()
        if not accs:
            return
        self.lbl_status.configure(text="⏳ Đang kiểm tra Live...")

        def run():
            for acc in accs:
                cp = acc.get("cookies_path", "")
                if cp and Path(cp).is_file():
                    ok, msg = check_youtube_cookie_live(cp)
                    pool_mgr.mark_cookie_extracted(acc["account_id"], ok, "" if ok else msg)
            try:
                self.after(0, self._reload_table)
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()

    def _delete_selected(self):
        acc_id = self._get_selected_id()
        if not acc_id:
            messagebox.showwarning("Chưa chọn", "Vui lòng chọn 1 tài khoản để xóa.", parent=self)
            return
        if not messagebox.askyesno("Xác nhận xóa", "Xóa tài khoản này khỏi Kho Cookie YouTube?", parent=self):
            return
        from .core import get_cookie_pool_manager
        get_cookie_pool_manager().remove_account(acc_id, delete_files=True)
        self._reload_table()
