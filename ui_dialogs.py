"""
ui_dialogs.py - Bộ Hộp Thoại (Modal Dialogs) Chuẩn Hóa cho VIBE_AUTO_UPLOAD-LP.

Bao gồm:
1. BatchSetProxyModal: Gán proxy hàng loạt từ văn bản nhiều dòng, parse HTTP/SOCKS5,
   preview masked password (host:port:user:***), báo dòng lỗi cụ thể, atomic save/rollback.
2. MonetizationDetailModal: Xem chi tiết snapshot tài chính & KYC của một tài khoản.
3. CreateEditProfileModal: Form chia 3 tabs (Cơ bản, Proxy [password mask], Cookie & Session).
"""

from __future__ import annotations

import os
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from pathlib import Path
import customtkinter as ctk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core_helpers import parse_proxy_string
from ui_components import UIThemeTokens, redact_proxy_string, fit_and_center_dialog


class SafeCTkToplevel(ctk.CTkToplevel):
    """CTkToplevel subclass that tracks all scheduled after callbacks and cancels them on destruction.
    Prevents Tcl invalid command errors and access violations on Windows titlebar timers."""
    def __init__(self, *args, **kwargs):
        self._tracked_after_ids = []
        orig_after = self.after
        def _capturing_after(*a, **kw):
            aid = orig_after(*a, **kw)
            self._tracked_after_ids.append(aid)
            return aid
        self.after = _capturing_after
        try:
            super().__init__(*args, **kwargs)
        finally:
            self.after = _capturing_after

    def destroy(self):
        for aid in getattr(self, "_tracked_after_ids", []):
            try:
                self.after_cancel(aid)
            except Exception:
                pass
        if hasattr(self, "_tracked_after_ids"):
            self._tracked_after_ids.clear()
        try:
            super().destroy()
        except Exception:
            pass


# ==============================================================================
# 1. BATCH SET PROXY MODAL
# ==============================================================================

class BatchSetProxyModal(SafeCTkToplevel):
    """Hộp thoại gán proxy hàng loạt cho các profile được chọn."""

    def __init__(
        self,
        parent: Any,
        selected_profiles: List[str],
        on_save: Callable[[Dict[str, Dict[str, Any]]], bool],
        proxy_type_default: str = "http",
    ):
        super().__init__(parent)
        self.title("Gán & Kiểm Tra Proxy Hàng Loạt")
        fit_and_center_dialog(self, 640, 560, parent=parent, min_w=520, min_h=420)
        self.transient(parent)
        self.grab_set()

        self.selected_profiles = selected_profiles
        self.on_save = on_save
        self._parsed_mapping: Dict[str, Dict[str, Any]] = {}
        self._probed_results: Dict[str, dict] = {}
        self._is_probing = False
        self._is_destroyed = False

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=16, pady=14)

        # Header info
        ctk.CTkLabel(
            container,
            text=f"🌐 Gán & Kiểm Tra Proxy ({len(selected_profiles)} Profile Đã Chọn)",
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        ctk.CTkLabel(
            container,
            text="Nhập danh sách proxy (mỗi dòng một proxy dạng IP:Port hoặc IP:Port:User:Pass):",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        # Controls row: Proxy Type, Check Proxy button, Disable Proxy toggle
        type_row = ctk.CTkFrame(container, fg_color="transparent")
        type_row.pack(fill="x", pady=(0, 6))

        ctk.CTkLabel(type_row, text="Loại:", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=(0, 6))
        self.proxy_type_var = ctk.StringVar(value=proxy_type_default.lower())
        self.type_menu = ctk.CTkOptionMenu(
            type_row,
            values=["http", "socks5"],
            variable=self.proxy_type_var,
            width=90,
            height=28,
            font=UIThemeTokens.FONT_BODY,
            command=lambda _: self._update_preview(),
        )
        self.type_menu.pack(side="left", padx=(0, 8))

        self.btn_check_proxy = ctk.CTkButton(
            type_row,
            text="⚡ Check Proxy",
            width=115,
            height=28,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=("#0284c7", "#0369a1"),
            hover_color=("#0369a1", "#075985"),
            command=self._start_probe,
        )
        self.btn_check_proxy.pack(side="left", padx=(0, 8))

        self.disable_proxy_var = ctk.BooleanVar(value=False)
        self.chk_disable = ctk.CTkCheckBox(
            type_row,
            text="Tắt proxy (Dùng mạng trực tiếp)",
            variable=self.disable_proxy_var,
            font=UIThemeTokens.FONT_BODY,
            command=self._on_toggle_disable_proxy,
        )
        self.chk_disable.pack(side="right")

        # Text input area
        self.text_input = ctk.CTkTextbox(container, height=130, font=("Consolas", 10))
        self.text_input.pack(fill="both", expand=True, pady=(4, 6))
        self.text_input.bind("<KeyRelease>", lambda e: self._on_text_changed())

        # Error / Status label
        self.status_label = ctk.CTkLabel(
            container,
            text="",
            font=UIThemeTokens.FONT_BODY,
            text_color=UIThemeTokens.STATUS_ERROR,
            anchor="w",
        )
        self.status_label.pack(fill="x", pady=(0, 4))

        # Preview list area
        ctk.CTkLabel(
            container,
            text="Bản Xem Trước Phân Bổ (Mật khẩu được che giấu):",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", pady=(2, 2))

        self.preview_box = ctk.CTkTextbox(container, height=120, font=("Consolas", 9), state="disabled", fg_color="#f8fafc")
        self.preview_box.pack(fill="both", expand=True, pady=(0, 10))

        # Action Buttons Row
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Hủy Bỏ",
            width=90,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color="#64748b",
            hover_color="#475569",
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        self.btn_save = ctk.CTkButton(
            btn_row,
            text="Áp Dụng & Lưu",
            width=120,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._apply_save,
        )
        self.btn_save.pack(side="right")

    def destroy(self):
        self._is_destroyed = True
        super().destroy()

    def _on_toggle_disable_proxy(self) -> None:
        if self.disable_proxy_var.get():
            self.type_menu.configure(state="disabled")
            self.text_input.configure(state="disabled")
            self.btn_check_proxy.configure(state="disabled")
        else:
            self.type_menu.configure(state="normal")
            self.text_input.configure(state="normal")
            self.btn_check_proxy.configure(state="normal")
        self._update_preview()

    def _on_text_changed(self) -> None:
        self._update_preview()

    def _parse_lines(self) -> Tuple[List[str], List[int]]:
        raw_text = self.text_input.get("1.0", "end").strip()
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        valid_proxies = []
        invalid_line_indices = []

        for idx, line in enumerate(lines, start=1):
            parsed = parse_proxy_string(line)
            if parsed and parsed.get("ip") and parsed.get("port"):
                valid_proxies.append(line)
            else:
                invalid_line_indices.append(idx)

        return valid_proxies, invalid_line_indices

    def _start_probe(self) -> None:
        if self._is_probing:
            return
        valid_proxies, _ = self._parse_lines()
        if not valid_proxies:
            self.status_label.configure(
                text="Vui lòng nhập ít nhất 1 proxy hợp lệ để kiểm tra.",
                text_color=UIThemeTokens.STATUS_ERROR,
            )
            return

        self._is_probing = True
        self.btn_check_proxy.configure(state="disabled", text="Đang check...")
        self.btn_save.configure(state="disabled")
        self.status_label.configure(
            text=f"🔄 Đang kiểm tra 0/{len(valid_proxies)} proxy...",
            text_color=UIThemeTokens.TEXT_MUTED,
        )

        threading.Thread(
            target=self._run_probe_worker,
            args=(valid_proxies,),
            daemon=True,
        ).start()

    def _run_probe_worker(self, proxies_to_probe: List[str]) -> None:
        from proxy_diagnostics import batch_probe_proxies

        def on_prog(done, total, _p_str, _res):
            if self._is_destroyed:
                return
            try:
                self.after(0, lambda d=done, t=total: self._on_probe_progress(d, t))
            except Exception:
                pass

        results = batch_probe_proxies(
            proxies_to_probe,
            max_workers=5,
            timeout=6,
            on_progress=on_prog,
        )

        if not self._is_destroyed:
            try:
                self.after(0, lambda r=results: self._on_probe_finished(r))
            except Exception:
                pass

    def _on_probe_progress(self, done: int, total: int) -> None:
        if self._is_destroyed:
            return
        self.status_label.configure(
            text=f"🔄 Đang kiểm tra {done}/{total} proxy...",
            text_color=UIThemeTokens.TEXT_MUTED,
        )

    def _on_probe_finished(self, results: Dict[str, dict]) -> None:
        if self._is_destroyed:
            return
        self._is_probing = False
        self._probed_results.update(results)
        self.btn_check_proxy.configure(state="normal", text="⚡ Check Proxy")
        self.btn_save.configure(state="normal")

        live_cnt = sum(1 for r in results.values() if r.get("ok"))
        die_cnt = len(results) - live_cnt
        if die_cnt == 0:
            self.status_label.configure(
                text=f"✔️ Hoàn tất kiểm tra: 🟢 {live_cnt}/{len(results)} Proxy Live",
                text_color=UIThemeTokens.STATUS_LIVE,
            )
        else:
            self.status_label.configure(
                text=f"⚠️ Hoàn tất kiểm tra: 🟢 {live_cnt} Live | 🔴 {die_cnt} Die",
                text_color=UIThemeTokens.STATUS_ERROR,
            )

        self._update_preview()

    def _update_preview(self) -> None:
        self._parsed_mapping.clear()

        # Case 1: Tắt proxy cho tất cả profile đã chọn
        if self.disable_proxy_var.get():
            self.status_label.configure(
                text="Chế độ Tắt Proxy: Sẽ gỡ bỏ proxy cho tất cả tài khoản được chọn.",
                text_color=UIThemeTokens.TEXT_PRIMARY,
            )
            preview_lines = []
            for prof_name in self.selected_profiles:
                preview_lines.append(f"[{prof_name}] -> ⚪ Tắt Proxy (Kết nối trực tiếp)")
                self._parsed_mapping[prof_name] = {
                    "use_proxy": False,
                    "proxy_type": "http",
                    "proxy_string": "",
                    "region": "",
                    "status_badge": "Tắt",
                }
            self.preview_box.configure(state="normal")
            self.preview_box.delete("1.0", "end")
            self.preview_box.insert("1.0", "\n".join(preview_lines))
            self.preview_box.configure(state="disabled")
            return

        # Case 2: Phân bổ danh sách proxy
        valid_proxies, invalid_lines = self._parse_lines()

        if not self._is_probing:
            if invalid_lines:
                self.status_label.configure(
                    text=f"⚠️ Dòng không hợp lệ: {', '.join(str(i) for i in invalid_lines[:5])}",
                    text_color=UIThemeTokens.STATUS_ERROR,
                )
            elif not valid_proxies:
                self.status_label.configure(
                    text="Chưa có proxy hợp lệ nào được nhập.",
                    text_color=UIThemeTokens.TEXT_MUTED,
                )
            elif not self._probed_results:
                self.status_label.configure(
                    text=f"✔️ Đã nhận diện {len(valid_proxies)} proxy hợp lệ.",
                    text_color=UIThemeTokens.STATUS_LIVE,
                )

        preview_lines = []
        p_type = self.proxy_type_var.get().lower()

        for idx, prof_name in enumerate(self.selected_profiles):
            if valid_proxies:
                chosen_proxy = valid_proxies[idx % len(valid_proxies)]
                masked = redact_proxy_string(chosen_proxy)

                probe_info = self._probed_results.get(chosen_proxy)
                if probe_info:
                    if probe_info.get("ok"):
                        geo = probe_info.get("geo") or {}
                        cc = geo.get("country_code") or geo.get("country") or ""
                        lat = probe_info.get("latency_ms")
                        lat_tag = f" ({lat}ms)" if lat is not None else ""
                        badge = f"🟢 Live [{cc}]{lat_tag}"
                        status_badge = f"[{cc}] Live" if cc else "🟢 Live"
                        region = cc
                    else:
                        err = probe_info.get("error") or "Lỗi kết nối"
                        badge = f"🔴 Die ({err[:25]})"
                        status_badge = "🔴 Die"
                        region = ""

                    preview_lines.append(f"[{prof_name}] -> {p_type}://{masked}  {badge}")
                    self._parsed_mapping[prof_name] = {
                        "use_proxy": True,
                        "proxy_type": p_type,
                        "proxy_string": chosen_proxy,
                        "region": region,
                        "exit_ip": probe_info.get("exit_ip", ""),
                        "status_badge": status_badge,
                    }
                else:
                    preview_lines.append(f"[{prof_name}] -> {p_type}://{masked}")
                    self._parsed_mapping[prof_name] = {
                        "use_proxy": True,
                        "proxy_type": p_type,
                        "proxy_string": chosen_proxy,
                    }
            else:
                preview_lines.append(f"[{prof_name}] -> (Chưa có proxy)")

        self.preview_box.configure(state="normal")
        self.preview_box.delete("1.0", "end")
        self.preview_box.insert("1.0", "\n".join(preview_lines))
        self.preview_box.configure(state="disabled")

    def _apply_save(self) -> None:
        self._update_preview()
        if not self._parsed_mapping:
            self.status_label.configure(text="Vui lòng nhập ít nhất 1 proxy hợp lệ hoặc chọn Tắt proxy trước khi lưu.")
            return

        success = self.on_save(self._parsed_mapping)
        if success:
            self.destroy()
        else:
            self.status_label.configure(text="❌ Lỗi khi lưu cấu hình proxy. Đã tự động rollback.")


# ==============================================================================
# 2. MONETIZATION DETAIL MODAL
# ==============================================================================

class MonetizationDetailModal(SafeCTkToplevel):
    """Xem thông tin chi tiết snapshot tài chính của 1 profile (học hỏi từ PayoutDialog)."""

    def __init__(self, parent: Any, profile_name: str, snapshot_data: Dict[str, Any]):
        super().__init__(parent)
        self.title(f"Chi Tiết Thu Nhập & Payout: {profile_name}")
        fit_and_center_dialog(self, 640, 680, parent=parent, min_w=520, min_h=450)
        self.transient(parent)
        self.grab_set()

        self.profile_name = profile_name
        self.data = snapshot_data or {}

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=14, pady=12)

        # Header Title
        head = ctk.CTkFrame(container, fg_color="transparent")
        head.pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(
            head,
            text=f"💰 Payout & Thu Nhập: {profile_name}",
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(side="left")

        reg = str(self.data.get("region", "US"))
        ctk.CTkLabel(
            head,
            text=f"Vùng: {reg}",
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(side="right")

        # Scrollable content area
        scroll = ctk.CTkScrollableFrame(container, fg_color="transparent")
        scroll.pack(fill="both", expand=True, pady=(0, 8))

        # Banner alert if Cookie Die / Error
        if self.data.get("status") == "COOKIE_EXPIRED" or "cookie die" in str(self.data.get("payout_status", "")).lower():
            err_box = ctk.CTkFrame(scroll, corner_radius=8, fg_color="#fef2f2", border_width=1, border_color="#f87171")
            err_box.pack(fill="x", pady=(0, 8))
            ctk.CTkLabel(
                err_box,
                text="🔴 CẢNH BÁO: Cookie phiên làm việc đã hết hạn (Cookie Die)!\nKhông thể kết nối máy chủ TikTok. Vui lòng mở trình duyệt và đăng nhập lại TikTok Studio.",
                font=UIThemeTokens.FONT_BODY,
                text_color="#b91c1c",
                justify="left",
            ).pack(padx=12, pady=8, anchor="w")

        # 1. Hero Card: Balance & Next Payout Date
        hero = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        hero.pack(fill="x", pady=(0, 8))

        hero_inner = ctk.CTkFrame(hero, fg_color="transparent")
        hero_inner.pack(fill="x", padx=14, pady=10)

        ctk.CTkLabel(hero_inner, text="Số Dư Khả Dụng (Estimated Amount):", font=UIThemeTokens.FONT_SUBTITLE, text_color=UIThemeTokens.TEXT_MUTED).pack(anchor="w")

        bal_val = float(self.data.get("balance", 0.0) or 0.0)
        sym = self.data.get("currency_symbol", "$")
        ctk.CTkLabel(hero_inner, text=f"{sym}{bal_val:,.2f}", font=("Segoe UI Semibold", 24), text_color=UIThemeTokens.STATUS_LIVE).pack(anchor="w", pady=(2, 4))

        meta_row = ctk.CTkFrame(hero_inner, fg_color="transparent")
        meta_row.pack(fill="x")
        next_date = self.data.get("next_payout_date", "N/A")
        rew_est = self.data.get("rewards_estimated", "$0.00")
        ctk.CTkLabel(meta_row, text=f"📅 Ngày Payout kế tiếp: {next_date}", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_MUTED).pack(side="left")
        ctk.CTkLabel(meta_row, text=f"🎁 Quỹ tác giả: {rew_est}", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_MUTED).pack(side="right")

        # 2. Quỹ Tác Giả & Tình Trạng Kiếm Tiền (CRP)
        sec_crp = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        sec_crp.pack(fill="x", pady=(0, 8))

        crp_inner = ctk.CTkFrame(sec_crp, fg_color="transparent")
        crp_inner.pack(fill="x", padx=14, pady=10)

        ctk.CTkLabel(crp_inner, text="🌟 Quỹ Tác Giả & Tình Trạng Kiếm Tiền (Creator Rewards - CRP):", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))

        crp_st = self.data.get("crp_status", "NOT_STARTED")
        crp_display = self.data.get("crp_display", "Chưa kiểm tra")
        f_cnt = int(self.data.get("crp_followers", 0) or 0)
        f_th = int(self.data.get("crp_followers_threshold", 10000) or 10000)
        v_cnt = int(self.data.get("crp_views", 0) or 0)
        v_th = int(self.data.get("crp_views_threshold", 100000) or 100000)
        all_met = bool(self.data.get("crp_all_met", False))

        f_icon = "✅ Đạt" if f_cnt >= f_th > 0 else "❌ Chưa đủ"
        v_icon = "✅ Đạt" if v_cnt >= v_th > 0 else "❌ Chưa đủ"
        can_apply_str = "🟢 Đủ điều kiện (Có thể gửi đơn)" if all_met else "Chưa đủ điều kiện"

        st_label = crp_display
        if crp_st == "TKTBM":
            st_label = "🔴 TKTBM (Tắt Kiếm Tiền Bảo Mật)"

        crp_rows = [
            ("Tình Trạng Hiện Tại:", st_label),
            ("Số Follower Hợp Lệ:", f"{f_cnt:,} / {f_th:,} ({f_icon})"),
            ("Số View Hợp Lệ (30 ngày):", f"{v_cnt:,} / {v_th:,} ({v_icon})"),
            ("Có Thể Gửi Đơn Duyệt:", can_apply_str),
        ]

        if self.data.get("crp_punishment"):
            crp_rows.append(("Tiêu Đề Vi Phạm:", str(self.data.get("crp_punishment"))))

        if self.data.get("crp_reapply_date"):
            crp_rows.append(("Ngày Được Đăng Ký Lại:", str(self.data.get("crp_reapply_date"))))

        rpm_val = float(self.data.get("crp_rpm", 0.0) or 0.0)
        qviews_val = int(self.data.get("crp_qualified_views", 0) or 0)
        if rpm_val > 0 or qviews_val > 0:
            crp_rows.append(("Chỉ Số RPM:", f"${rpm_val:.2f}"))
            crp_rows.append(("Lượt Xem Tính Tiền:", f"{qviews_val:,}"))

        for label, val in crp_rows:
            r = ctk.CTkFrame(crp_inner, fg_color="transparent")
            r.pack(fill="x", pady=1)
            ctk.CTkLabel(r, text=label, font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_MUTED, width=195, anchor="w").pack(side="left")
            ctk.CTkLabel(r, text=str(val), font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY, anchor="w").pack(side="left", fill="x", expand=True)

        analytics = self.data.get("analytics", {}) if isinstance(self.data.get("analytics"), dict) else {}
        if analytics:
            analytics_card = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
            analytics_card.pack(fill="x", pady=(0, 8))
            analytics_inner = ctk.CTkFrame(analytics_card, fg_color="transparent")
            analytics_inner.pack(fill="x", padx=14, pady=10)
            ctk.CTkLabel(analytics_inner, text="📊 Hiệu Suất Kênh 30 Ngày", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))
            state = str(analytics.get("state", "NOT_AVAILABLE"))
            rows = [
                ("Views 30 ngày:", f"{int(analytics['views_30d']):,}" if isinstance(analytics.get("views_30d"), (int, float)) else "—"),
                ("CRP qualified views:", f"{int(analytics['crp_qualified_views_30d']):,}" if isinstance(analytics.get("crp_qualified_views_30d"), (int, float)) else "—"),
                ("Follower:", f"{int(analytics['follower_count']):,}" if isinstance(analytics.get("follower_count"), (int, float)) else "—"),
                ("Nguồn tính:", str(analytics.get("calculation_source", "EMPTY"))),
                ("TB views/ngày:", f"{int(analytics['avg_daily_views']):,}" if isinstance(analytics.get("avg_daily_views"), (int, float)) else "—"),
                ("Views FYP:", f"{int(analytics['fyp_views']):,}" if isinstance(analytics.get("fyp_views"), (int, float)) else "—"),
                ("Tỷ lệ FYP:", f"{float(analytics['fyp_percent']):.2f}%" if isinstance(analytics.get("fyp_percent"), (int, float)) else "—"),
                ("Engagement rate:", f"{float(analytics['engagement_rate']):.2f}%" if isinstance(analytics.get("engagement_rate"), (int, float)) else "—"),
                ("Video 30 ngày:", str(analytics.get("videos_30d", "—"))),
                ("Views status:", str(analytics.get("views_state", state))),
                ("Follower status:", str(analytics.get("follower_state", state))),
                ("Cập nhật:", str(analytics.get("checked_at", "Chưa kiểm tra"))),
            ]
            for label, value in rows:
                row = ctk.CTkFrame(analytics_inner, fg_color="transparent")
                row.pack(fill="x", pady=1)
                ctk.CTkLabel(row, text=label, font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_MUTED, width=150, anchor="w").pack(side="left")
                ctk.CTkLabel(row, text=value, font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY, anchor="w").pack(side="left", fill="x", expand=True)
            if analytics.get("error_message"):
                ctk.CTkLabel(analytics_inner, text=str(analytics["error_message"]), font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_MUTED, wraplength=560, justify="left").pack(anchor="w", pady=(4, 0))

        # Punishment description alert box
        p_desc = self.data.get("crp_punishment_desc")
        if p_desc:
            p_box = ctk.CTkFrame(crp_inner, fg_color="#fff1f2", corner_radius=6, border_width=1, border_color="#fda4af")
            p_box.pack(fill="x", pady=(6, 2))
            ctk.CTkLabel(
                p_box,
                text=f"⚠️ Chi Tiết Vi Phạm:\n{p_desc}",
                font=UIThemeTokens.FONT_BODY,
                text_color="#9f1239",
                justify="left",
                wraplength=560,
            ).pack(padx=10, pady=6, anchor="w")

        # 3. Phương Thức Thanh Toán (PTTT) & Khai Báo Thuế (Tax)
        sec_pay_tax = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        sec_pay_tax.pack(fill="x", pady=(0, 8))

        pt_inner = ctk.CTkFrame(sec_pay_tax, fg_color="transparent")
        pt_inner.pack(fill="x", padx=14, pady=10)

        ctk.CTkLabel(pt_inner, text="💳 Thanh Toán & Khai Báo Thuế (Payout & Tax Compliance):", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))

        tax_st = str(self.data.get("tax_status", "NOT_STARTED"))
        if tax_st in ("TAX_VERIFIED", "APPROVED"):
            tax_label = "🟢 ĐÃ KHAI THUẾ (Tax Verified)"
        elif tax_st in ("TAX_PENDING", "PENDING"):
            tax_label = "🟡 ĐANG XÉT DUYỆT THUẾ"
        elif tax_st == "Cookie Die":
            tax_label = "🔴 Cookie Die"
        else:
            tax_label = "⚪ CHƯA KHAI THUẾ"

        p_st = str(self.data.get("payout_status", "N/A"))
        if p_st == "PAYOUT_READY":
            p_label = "🟢 SẴN SÀNG (PAYOUT READY)"
        elif p_st == "PAYOUT_PENDING":
            p_label = "🟡 ĐANG XÁC MINH (PENDING)"
        elif p_st == "PAYOUT_NOT_LINKED":
            p_label = "⚪ CHƯA LIÊN KẾT (NOT LINKED)"
        elif p_st == "Cookie Die":
            p_label = "🔴 Cookie Die"
        else:
            p_label = p_st

        pay_rows = [
            ("Trạng Thái Payout:", p_label),
            ("Phương Thức Thanh Toán:", str(self.data.get("payment_method", "N/A"))),
            ("Khai Báo Thuế (Tax):", tax_label),
            ("Cập Nhật Lần Cuối:", str(self.data.get("checked_at", "N/A"))),
        ]

        for label, val in pay_rows:
            r = ctk.CTkFrame(pt_inner, fg_color="transparent")
            r.pack(fill="x", pady=1)
            ctk.CTkLabel(r, text=label, font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_MUTED, width=195, anchor="w").pack(side="left")
            ctk.CTkLabel(r, text=str(val), font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY, anchor="w").pack(side="left", fill="x", expand=True)

        # 4. Xác Minh Danh Tính (KYC Identity Compliance)
        sec_kyc = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        sec_kyc.pack(fill="x", pady=(0, 8))

        kyc_inner = ctk.CTkFrame(sec_kyc, fg_color="transparent")
        kyc_inner.pack(fill="x", padx=14, pady=10)

        ctk.CTkLabel(kyc_inner, text="🪪 Xác Minh Danh Tính (KYC Identity):", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))

        k_st = str(self.data.get("kyc_status", "NOT_STARTED"))
        if k_st == "APPROVED":
            k_display_str = "🟢 ĐÃ KYC (APPROVED)"
        elif k_st == "PENDING":
            k_display_str = "🟡 ĐANG CHỜ DUYỆT (In Review)"
        elif k_st == "RESUBMIT":
            k_display_str = "🔴 CẦN NỘP LẠI (Lỗi Giấy Tờ / POA)"
        elif k_st == "WARNING":
            k_display_str = "🟠 CẦN KIỂM TRA (Warning)"
        elif k_st == "REJECTED":
            k_display_str = "🔴 BỊ TỪ CHỐI"
        elif k_st == "Cookie Die":
            k_display_str = "🔴 Cookie Die"
        else:
            k_display_str = "⚪ CHƯA KYC"

        kyc_rows = [
            ("Trạng Thái KYC:", k_display_str),
        ]

        if self.data.get("kyc_full_name"):
            kyc_rows.append(("Họ Tên Trên Giấy Tờ:", str(self.data.get("kyc_full_name"))))

        if self.data.get("kyc_id_type"):
            id_t = str(self.data.get("kyc_id_type"))
            id_c = str(self.data.get("kyc_id_country", ""))
            id_str = f"{id_t} (Quốc gia: {id_c})" if id_c else id_t
            kyc_rows.append(("Loại Giấy Tờ:", id_str))

        if self.data.get("kyc_birthday") and str(self.data.get("kyc_birthday")) != "0001-01-01":
            kyc_rows.append(("Ngày Sinh:", str(self.data.get("kyc_birthday"))))

        if self.data.get("unique_id"):
            kyc_rows.append(("TikTok Username (@):", f"@{self.data.get('unique_id')}"))

        if self.data.get("tiktok_user_id"):
            kyc_rows.append(("TikTok User ID (UID):", str(self.data.get("tiktok_user_id"))))

        for label, val in kyc_rows:
            r = ctk.CTkFrame(kyc_inner, fg_color="transparent")
            r.pack(fill="x", pady=1)
            ctk.CTkLabel(r, text=label, font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_MUTED, width=195, anchor="w").pack(side="left")
            ctk.CTkLabel(r, text=str(val), font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY, anchor="w").pack(side="left", fill="x", expand=True)

        # 4. Pending Earnings (Nếu có)
        pending_list = self.data.get("pending_earnings", [])
        if pending_list:
            sec_pending = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
            sec_pending.pack(fill="x", pady=(0, 8))

            p_inner = ctk.CTkFrame(sec_pending, fg_color="transparent")
            p_inner.pack(fill="x", padx=14, pady=10)

            ctk.CTkLabel(p_inner, text="⏳ Các Khoản Chờ Về Ví (Pending Earnings):", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))

            for p_item in pending_list:
                p_row = ctk.CTkFrame(p_inner, fg_color="#f8fafc", corner_radius=6)
                p_row.pack(fill="x", pady=2, padx=2)
                p_left = ctk.CTkFrame(p_row, fg_color="transparent")
                p_left.pack(side="left", padx=8, pady=4)
                ctk.CTkLabel(p_left, text=f"{p_item.get('title', 'Đợt Payout')} ({p_item.get('date', '')})", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w")
                if p_item.get("bill_id"):
                    ctk.CTkLabel(p_left, text=f"Bill ID: #{p_item.get('bill_id')}", font=UIThemeTokens.FONT_BADGE, text_color=UIThemeTokens.TEXT_MUTED).pack(anchor="w")
                
                ctk.CTkLabel(p_row, text=str(p_item.get("amount", "")), font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.STATUS_LIVE).pack(side="right", padx=10)

        # 4. Payout Breakdown (Nếu có)
        breakdown_list = self.data.get("payout_breakdown", [])
        if breakdown_list:
            sec_breakdown = ctk.CTkFrame(scroll, corner_radius=10, fg_color=UIThemeTokens.BG_CARD, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
            sec_breakdown.pack(fill="x", pady=(0, 8))

            b_inner = ctk.CTkFrame(sec_breakdown, fg_color="transparent")
            b_inner.pack(fill="x", padx=14, pady=10)

            ctk.CTkLabel(b_inner, text="📊 Phân Bổ Nguồn Doanh Thu (Breakdown):", font=UIThemeTokens.FONT_BUTTON, text_color=UIThemeTokens.TEXT_PRIMARY).pack(anchor="w", pady=(0, 4))

            for b_item in breakdown_list:
                b_row = ctk.CTkFrame(b_inner, fg_color="transparent")
                b_row.pack(fill="x", pady=1)
                ctk.CTkLabel(b_row, text=f"• {b_item.get('title', '')}", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_MUTED).pack(side="left")
                ctk.CTkLabel(b_row, text=str(b_item.get("amount", "")), font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="right")

        # Bottom Button Row
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Đóng",
            width=90,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self.destroy,
        ).pack(side="right")


# ==============================================================================
# 3. CREATE / EDIT PROFILE MODAL
# ==============================================================================

class CreateEditProfileModal(SafeCTkToplevel):
    """Hộp thoại tạo mới hoặc chỉnh sửa hồ sơ với form chia 3 tabs khoa học."""

    def __init__(
        self,
        parent: Any,
        title: str,
        initial_config: Optional[Dict[str, Any]] = None,
        available_projects: Optional[List[str]] = None,
        on_save: Optional[Callable[[Dict[str, Any]], bool]] = None,
        on_test_proxy: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
    ):
        super().__init__(parent)
        self.title(title)
        fit_and_center_dialog(self, 560, 480, parent=parent, min_w=460, min_h=380)
        self.transient(parent)
        self.grab_set()

        self.initial_config = initial_config or {}
        self.on_save = on_save
        self.on_test_proxy = on_test_proxy

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=14, pady=12)

        # Tabview
        self.tabview = ctk.CTkTabview(container)
        self.tabview.pack(fill="both", expand=True, pady=(0, 10))

        tab_basic = self.tabview.add("1. Cơ Bản")
        tab_proxy = self.tabview.add("2. Proxy & Mạng")
        tab_cookie = self.tabview.add("3. Cookie & Session")

        # --- TAB 1: Cơ Bản ---
        f1 = ctk.CTkFrame(tab_basic, fg_color="transparent")
        f1.pack(fill="both", expand=True, padx=8, pady=8)

        ctk.CTkLabel(f1, text="Tên Profile (*):", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        self.name_var = ctk.StringVar(value=str(self.initial_config.get("profile_name", "")))
        self.name_entry = ctk.CTkEntry(f1, textvariable=self.name_var, height=30)
        self.name_entry.pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(f1, text="Dự Án / Nhóm:", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        projects = available_projects or ["Mặc định"]
        cur_proj = str(self.initial_config.get("project_name", projects[0]))
        self.project_var = ctk.StringVar(value=cur_proj)
        self.project_menu = ctk.CTkOptionMenu(f1, values=projects, variable=self.project_var, height=30)
        self.project_menu.pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(f1, text="TikTok Username (@...):", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        self.tiktok_var = ctk.StringVar(value=str(self.initial_config.get("tiktok_account", "")))
        ctk.CTkEntry(f1, textvariable=self.tiktok_var, height=30).pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(f1, text="Ghi Chú:", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        self.note_var = ctk.StringVar(value=str(self.initial_config.get("note", "")))
        ctk.CTkEntry(f1, textvariable=self.note_var, height=30).pack(fill="x", pady=(0, 8))

        # Chế độ tải lên (Upload Engine)
        ctk.CTkLabel(f1, text="Chế Độ Đăng Video (Upload Engine):", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        raw_mode = str(self.initial_config.get("upload_mode", "auto")).lower()
        self._mode_reverse_map = {
            "Tự động (Ưu tiên API, lỗi sang Browser)": "auto",
            "Chỉ API (Nhanh, không mở Chrome)": "api",
            "Chỉ Trình duyệt (Patchright Chrome)": "browser",
        }
        mode_forward_map = {v: k for k, v in self._mode_reverse_map.items()}
        self.upload_mode_var = ctk.StringVar(value=mode_forward_map.get(raw_mode, mode_forward_map["auto"]))
        ctk.CTkOptionMenu(f1, values=list(self._mode_reverse_map.keys()), variable=self.upload_mode_var, height=30).pack(fill="x", pady=(0, 6))

        # --- TAB 2: Proxy & Mạng ---
        f2 = ctk.CTkFrame(tab_proxy, fg_color="transparent")
        f2.pack(fill="both", expand=True, padx=8, pady=8)

        self.use_proxy_var = ctk.BooleanVar(value=bool(self.initial_config.get("use_proxy", False)))
        ctk.CTkCheckBox(f2, text="Kích hoạt sử dụng Proxy cho Profile này", variable=self.use_proxy_var, font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 8))

        p_row = ctk.CTkFrame(f2, fg_color="transparent")
        p_row.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(p_row, text="Loại Proxy:", font=UIThemeTokens.FONT_BODY).pack(side="left", padx=(0, 6))
        self.proxy_type_var = ctk.StringVar(value=str(self.initial_config.get("proxy_type", "http")).lower())
        ctk.CTkOptionMenu(p_row, values=["http", "socks5"], variable=self.proxy_type_var, width=100, height=28).pack(side="left")

        ctk.CTkLabel(f2, text="Chuỗi Proxy (IP:Port hoặc IP:Port:User:Pass):", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(4, 2))
        self.proxy_str_var = ctk.StringVar(value=str(self.initial_config.get("proxy_string", "")))
        ctk.CTkEntry(f2, textvariable=self.proxy_str_var, height=30, show="*").pack(fill="x", pady=(0, 8))

        # Test proxy button & status
        test_row = ctk.CTkFrame(f2, fg_color="transparent")
        test_row.pack(fill="x", pady=(4, 0))
        self.test_proxy_btn = ctk.CTkButton(test_row, text="Kiểm Tra Proxy", width=110, height=28, command=self._test_proxy_clicked)
        self.test_proxy_btn.pack(side="left")
        self.proxy_test_status = ctk.CTkLabel(test_row, text="", font=UIThemeTokens.FONT_BODY)
        self.proxy_test_status.pack(side="left", padx=10)

        # --- TAB 3: Cookie & Session ---
        f3 = ctk.CTkFrame(tab_cookie, fg_color="transparent")
        f3.pack(fill="both", expand=True, padx=8, pady=8)

        ctk.CTkLabel(f3, text="TikTok Cookies String / JSON:", font=UIThemeTokens.FONT_BODY).pack(anchor="w", pady=(0, 2))
        self.cookie_text = ctk.CTkTextbox(f3, height=140, font=("Consolas", 9))
        self.cookie_text.pack(fill="both", expand=True, pady=(0, 6))
        if self.initial_config.get("cookie_str"):
            self.cookie_text.insert("1.0", str(self.initial_config.get("cookie_str")))

        # Error label at bottom
        self.error_label = ctk.CTkLabel(container, text="", font=UIThemeTokens.FONT_BODY, text_color=UIThemeTokens.STATUS_ERROR)
        self.error_label.pack(fill="x", pady=(0, 4))

        # Action Buttons
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Hủy",
            width=80,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color="#64748b",
            hover_color="#475569",
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            btn_row,
            text="Lưu Hồ Sơ",
            width=110,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._save_clicked,
        ).pack(side="right")

    def _test_proxy_clicked(self) -> None:
        p_str = self.proxy_str_var.get().strip()
        p_type = self.proxy_type_var.get().strip().lower()
        if not p_str:
            self.proxy_test_status.configure(text="Vui lòng nhập chuỗi proxy", text_color=UIThemeTokens.STATUS_ERROR)
            return

        if self.on_test_proxy:
            self.proxy_test_status.configure(text="Đang kiểm tra...", text_color=UIThemeTokens.TEXT_MUTED)
            ok, msg = self.on_test_proxy(p_str, p_type)
            if ok:
                self.proxy_test_status.configure(text=f"✔️ {msg}", text_color=UIThemeTokens.STATUS_LIVE)
            else:
                self.proxy_test_status.configure(text=f"❌ {msg}", text_color=UIThemeTokens.STATUS_ERROR)
        else:
            self.proxy_test_status.configure(text="Chức năng test proxy sẵn sàng", text_color=UIThemeTokens.STATUS_LIVE)

    def _save_clicked(self) -> None:
        name = self.name_var.get().strip()
        if not name:
            self.error_label.configure(text="Tên profile không được để trống")
            return

        # Prepare new config
        new_config = dict(self.initial_config)
        new_config["profile_name"] = name
        new_config["project_name"] = self.project_var.get().strip()
        new_config["tiktok_account"] = self.tiktok_var.get().strip()
        new_config["note"] = self.note_var.get().strip()
        new_config["upload_mode"] = self._mode_reverse_map.get(self.upload_mode_var.get(), "auto")
        new_config["upload_bypass_hosts"] = False
        new_config["use_proxy"] = self.use_proxy_var.get()
        new_config["proxy_type"] = self.proxy_type_var.get().strip().lower()
        new_config["proxy_string"] = self.proxy_str_var.get().strip()
        new_config["cookie_str"] = self.cookie_text.get("1.0", "end").strip()

        if self.on_save:
            success = self.on_save(new_config)
            if success:
                self.destroy()
            else:
                self.error_label.configure(text="Không thể lưu profile. Vui lòng kiểm tra lại dữ liệu.")
        else:
            self.destroy()


# ==============================================================================
# 4. LICENSE MODAL
# ==============================================================================

class LicenseModal(SafeCTkToplevel):
    """Hộp thoại kích hoạt & quản lý License bản quyền chuẩn Design System."""

    def __init__(
        self,
        parent: Any,
        check_func: Callable[[str], Tuple[bool, Dict[str, Any], str]],
        on_success: Callable[[str, Dict[str, Any]], None],
        initial_key: str = "",
        initial_status: str = "",
        initial_message: str = "",
        is_first_run: bool = True,
        on_close_app: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent)
        self.check_func = check_func
        self.on_success = on_success
        self.is_first_run = is_first_run
        self.on_close_app = on_close_app

        self.title("DONGLAO-TIKTOK — Bản Quyền & Kích Hoạt Phần Mềm")
        fit_and_center_dialog(self, 520, 310, parent=parent, min_w=460, min_h=280)
        self.configure(fg_color=UIThemeTokens.BG_ROOT)
        self.transient(parent)
        self.grab_set()
        self.focus_force()
        self.resizable(False, False)

        self._build_ui(initial_key, initial_status, initial_message)
        self.protocol("WM_DELETE_WINDOW", self._handle_close)
        self.bind("<Return>", lambda _e: self._do_activate())
        self.bind("<Escape>", lambda _e: self._handle_close())

    def _build_ui(self, initial_key: str, initial_status: str, initial_message: str):
        self.card = ctk.CTkFrame(
            self,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=12,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        self.card.pack(fill="both", expand=True, padx=14, pady=14)

        # Header Title
        lbl_title = ctk.CTkLabel(
            self.card,
            text="🔑 Kích Hoạt Bản Quyền Phần Mềm",
            font=("Segoe UI", 14, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        lbl_title.pack(anchor="w", padx=18, pady=(16, 4))

        lbl_desc = ctk.CTkLabel(
            self.card,
            text="Nhập mã License Key được cấp để mở khóa toàn bộ tính năng tự động hóa.",
            font=("Segoe UI", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        lbl_desc.pack(anchor="w", padx=18, pady=(0, 12))

        # License Key Entry
        self.key_var = ctk.StringVar(value=initial_key)
        self.entry_key = ctk.CTkEntry(
            self.card,
            textvariable=self.key_var,
            placeholder_text="Dán mã License Key (VD: USER-XXXX-YYYY-ZZZZ)",
            height=36,
            corner_radius=8,
            font=("Segoe UI", 12),
        )
        self.entry_key.pack(fill="x", padx=18, pady=(0, 6))
        self.entry_key.focus_set()

        # Status Message Label
        self.msg_var = ctk.StringVar(value=initial_message)
        self.lbl_msg = ctk.CTkLabel(
            self.card,
            textvariable=self.msg_var,
            font=("Segoe UI", 11),
            text_color=UIThemeTokens.STATUS_ERROR if initial_message else UIThemeTokens.TEXT_MUTED,
            wraplength=460,
            justify="left",
        )
        self.lbl_msg.pack(anchor="w", padx=18, pady=(0, 8))

        # Bottom Button Row (Pin to bottom)
        btn_row = ctk.CTkFrame(self.card, fg_color="transparent")
        btn_row.pack(side="bottom", fill="x", padx=18, pady=(0, 16))

        close_text = "Thoát Ứng Dụng" if self.is_first_run else "Đóng"
        self.btn_close = ctk.CTkButton(
            btn_row,
            text=close_text,
            fg_color="#ef4444" if self.is_first_run else UIThemeTokens.BG_HOVER,
            text_color="#ffffff" if self.is_first_run else UIThemeTokens.TEXT_PRIMARY,
            hover_color="#dc2626" if self.is_first_run else UIThemeTokens.BORDER_LIGHT,
            height=32,
            width=110,
            command=self._handle_close,
        )
        self.btn_close.pack(side="left")

        self.btn_activate = ctk.CTkButton(
            btn_row,
            text="⚡ Kích Hoạt Ngay",
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            height=32,
            width=140,
            font=("Segoe UI", 12, "bold"),
            command=self._do_activate,
        )
        self.btn_activate.pack(side="right")

    def _do_activate(self):
        key = self.key_var.get().strip()
        if not key:
            self.lbl_msg.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.msg_var.set("⚠️ Vui lòng nhập License Key.")
            return

        self.lbl_msg.configure(text_color=UIThemeTokens.TEXT_MUTED)
        self.msg_var.set("⏳ Đang xác thực bản quyền với máy chủ...")
        self.btn_activate.configure(state="disabled")
        self.update()

        try:
            ok, info, msg = self.check_func(key)
            if ok:
                self.lbl_msg.configure(text_color=UIThemeTokens.STATUS_LIVE)
                self.msg_var.set("✅ Kích hoạt bản quyền thành công!")
                self.btn_activate.configure(state="normal")
                if self.on_success:
                    self.on_success(key, info)
                self.after(500, self.destroy)
            else:
                self.lbl_msg.configure(text_color=UIThemeTokens.STATUS_ERROR)
                self.msg_var.set(f"❌ {msg or 'License Key không hợp lệ.'}")
                self.btn_activate.configure(state="normal")
        except Exception as e:
            self.lbl_msg.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.msg_var.set(f"❌ Lỗi: {e}")
            self.btn_activate.configure(state="normal")

    def _handle_close(self):
        if self.is_first_run and self.on_close_app:
            self.on_close_app()
        else:
            self.destroy()


# ==============================================================================
# 5. SEARCHABLE PROFILE PICKER MODAL
# ==============================================================================

class SearchableProfilePickerModal(SafeCTkToplevel):
    """
    SearchableProfilePickerModal - Hộp thoại tìm kiếm và gán Profile TikTok cho Kênh YouTube.
    Thiết kế thuần Presentation, lọc O(N) case-insensitive, hỗ trợ điều hướng bàn phím đầy đủ.
    """

    def __init__(
        self,
        parent: Any,
        profiles: Sequence[str],
        current_profile: str = "",
        channel_title: str = "",
        channel_id: str = "",
        on_confirm: Optional[Callable[[str], Tuple[bool, str]]] = None,
        title_text: Optional[str] = None,
        header_text: Optional[str] = None,
        subject_text: Optional[str] = None,
        confirm_text: Optional[str] = None,
        return_focus_to: Optional[Any] = None,
        profile_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
        channel_assignments: Optional[Dict[str, Sequence[str]]] = None,
    ):
        toplevel_parent = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent
        super().__init__(toplevel_parent)
        self.title(title_text or "Chọn Profile Đích Cho Kênh")
        fit_and_center_dialog(self, 650, 600, parent=toplevel_parent, min_w=540, min_h=460)
        self.transient(toplevel_parent)
        self.grab_set()
        try:
            self.update_idletasks()
        except Exception:
            pass

        # Immutable snapshot per modal lifecycle
        self._all_profiles: List[str] = list(dict.fromkeys(
            str(p).strip() for p in (profiles or []) if str(p).strip()
        ))
        self._filtered_profiles: List[str] = list(self._all_profiles)
        self._iid_to_profile: Dict[str, str] = {}
        self._project_iids: Set[str] = set()
        self.profile_metadata: Dict[str, Dict[str, Any]] = profile_metadata or {}
        self.channel_assignments: Dict[str, List[str]] = {}
        for k, v in (channel_assignments or {}).items():
            if k and v:
                self.channel_assignments[str(k)] = [str(c) for c in v if str(c).strip()]

        self._current_filter_chip: str = "ALL"  # "ALL" | "UNASSIGNED" | "ASSIGNED"
        self.current_profile: str = str(current_profile or "").strip()
        self._pending_selected_profile: Optional[str] = self.current_profile or None
        self._user_selected_profile: Optional[str] = None
        self._is_populating: bool = False
        self.channel_title: str = str(channel_title or "").strip()
        self.channel_id: str = str(channel_id or "").strip()
        self.on_confirm = on_confirm
        self.header_text = header_text
        self.subject_text = subject_text
        self.confirm_text = confirm_text
        self.return_focus_to = return_focus_to
        self._is_submitting = False
        self._closing = False

        self.search_var = ctk.StringVar(value="")
        self.count_var = ctk.StringVar(value="")
        self.error_var = ctk.StringVar(value="")
        self.warning_var = ctk.StringVar(value="")

        self._build_ui()
        self._populate_tree()

        # Keyboard shortcuts and window protocols
        self.protocol("WM_DELETE_WINDOW", self._handle_cancel)
        self.bind("<Escape>", lambda _e: self._handle_cancel())
        self.search_entry.focus_set()

    def _close_modal(self):
        """Hàm đóng modal thống nhất, giải phóng grab an toàn và schedule focus restoration."""
        if self._closing:
            return
        self._closing = True
        target = self.return_focus_to
        owner = self.master if (self.master and hasattr(self.master, "winfo_exists") and self.master.winfo_exists()) else None

        try:
            self.grab_release()
        except Exception:
            pass

        try:
            self.transient("")
        except Exception:
            pass

        try:
            self.destroy()
        except Exception:
            pass

        if target and owner:
            def _restore_focus():
                try:
                    if hasattr(target, "winfo_exists") and target.winfo_exists():
                        target.focus_set()
                except (tk.TclError, RuntimeError, Exception):
                    pass
            try:
                if hasattr(owner, "winfo_exists") and owner.winfo_exists():
                    owner.after_idle(_restore_focus)
            except (tk.TclError, RuntimeError, Exception):
                pass

    def _handle_cancel(self):
        self._close_modal()

    def _build_ui(self):
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=16, pady=14)

        # 1. Header Card with Channel / Purpose Metadata
        header_card = ctk.CTkFrame(
            container,
            corner_radius=10,
            fg_color=UIThemeTokens.BG_CARD,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        header_card.pack(fill="x", pady=(0, 8))

        h_inner = ctk.CTkFrame(header_card, fg_color="transparent")
        h_inner.pack(fill="x", padx=12, pady=10)

        header_title = self.header_text or "🔄 ĐỔI PROFILE ĐÍCH CHO KÊNH"
        ctk.CTkLabel(
            h_inner,
            text=header_title,
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
        ).pack(anchor="w", pady=(0, 4))

        if self.subject_text:
            ctk.CTkLabel(
                h_inner,
                text=self.subject_text,
                font=UIThemeTokens.FONT_BODY,
                text_color=UIThemeTokens.TEXT_PRIMARY,
            ).pack(anchor="w")
        else:
            display_name = self.channel_title if self.channel_title else (self.channel_id or "Chưa rõ")
            ctk.CTkLabel(
                h_inner,
                text=f"📺 Kênh: {display_name}",
                font=UIThemeTokens.FONT_BODY,
                text_color=UIThemeTokens.TEXT_PRIMARY,
            ).pack(anchor="w")

        curr_text = self.current_profile or "Chưa gán"
        if self.channel_id:
            meta_sub = f"ID: {self.channel_id}   |   Hiện tại: {curr_text}"
        else:
            meta_sub = f"Đang chọn: {curr_text}"
        ctk.CTkLabel(
            h_inner,
            text=meta_sub,
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        # 2. Search Input Box
        search_card = ctk.CTkFrame(container, fg_color="transparent")
        search_card.pack(fill="x", pady=(0, 4))

        self.search_entry = ctk.CTkEntry(
            search_card,
            textvariable=self.search_var,
            placeholder_text="🔍 Tìm theo profile, dự án, TikTok @username hoặc kênh...",
            height=32,
            font=UIThemeTokens.FONT_BODY,
        )
        self.search_entry.pack(fill="x")
        self.search_var.trace_add("write", lambda *_: self._on_search_change())
        self.search_entry.bind("<Down>", lambda _e: self._focus_tree())
        self.search_entry.bind("<Return>", lambda _e: self._on_search_return())

        # 3. Filter Chips & Quick Tree Action Row
        filter_row = ctk.CTkFrame(container, fg_color="transparent")
        filter_row.pack(fill="x", pady=(2, 6))

        self.btn_chip_all = ctk.CTkButton(
            filter_row,
            text="Tất cả",
            font=UIThemeTokens.FONT_BADGE,
            height=26,
            width=70,
            command=lambda: self._set_filter_chip("ALL"),
        )
        self.btn_chip_all.pack(side="left", padx=(0, 4))

        self.btn_chip_unassigned = ctk.CTkButton(
            filter_row,
            text="⚪ Chưa gắn",
            font=UIThemeTokens.FONT_BADGE,
            height=26,
            width=90,
            command=lambda: self._set_filter_chip("UNASSIGNED"),
        )
        self.btn_chip_unassigned.pack(side="left", padx=(0, 4))

        self.btn_chip_assigned = ctk.CTkButton(
            filter_row,
            text="🟢 Đã gắn kênh",
            font=UIThemeTokens.FONT_BADGE,
            height=26,
            width=100,
            command=lambda: self._set_filter_chip("ASSIGNED"),
        )
        self.btn_chip_assigned.pack(side="left", padx=(0, 4))

        self._update_chip_styles()

        # Tree expand/collapse controls on the right
        btn_collapse = ctk.CTkButton(
            filter_row,
            text="[-] Thu gọn",
            font=UIThemeTokens.FONT_BADGE,
            height=24,
            width=65,
            fg_color=UIThemeTokens.BG_HOVER,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            hover_color=UIThemeTokens.BORDER_LIGHT,
            command=self._collapse_all,
        )
        btn_collapse.pack(side="right", padx=(4, 0))

        btn_expand = ctk.CTkButton(
            filter_row,
            text="[+] Mở hết",
            font=UIThemeTokens.FONT_BADGE,
            height=24,
            width=65,
            fg_color=UIThemeTokens.BG_HOVER,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            hover_color=UIThemeTokens.BORDER_LIGHT,
            command=self._expand_all,
        )
        btn_expand.pack(side="right")

        # 4. Treeview Profile Table (Project Hierarchy + TikTok username + Channel status)
        from tkinter import ttk
        table_card = ctk.CTkFrame(
            container,
            corner_radius=10,
            fg_color=UIThemeTokens.BG_CARD,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        table_card.pack(fill="both", expand=True, pady=(0, 4))
        table_card.grid_rowconfigure(0, weight=1)
        table_card.grid_columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            table_card,
            style="Modern.Treeview",
            columns=("tiktok_account", "channel_status"),
            show="tree headings",
            selectmode="browse",
        )
        self.tree.heading("#0", text="Tên Profile / Nhóm Dự Án", anchor="w")
        self.tree.column("#0", stretch=True, minwidth=200, width=270)

        self.tree.heading("tiktok_account", text="Tài khoản TikTok", anchor="w")
        self.tree.column("tiktok_account", stretch=False, minwidth=110, width=130)

        self.tree.heading("channel_status", text="Trạng thái Kênh", anchor="w")
        self.tree.column("channel_status", stretch=True, minwidth=150, width=200)

        self.tree.tag_configure("project_group", font=UIThemeTokens.FONT_BUTTON)
        self.tree.tag_configure("assigned_profile", foreground=UIThemeTokens.STATUS_LIVE)
        self.tree.tag_configure("unassigned_profile", foreground=UIThemeTokens.TEXT_MUTED)

        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)

        vsb = ttk.Scrollbar(table_card, orient="vertical", command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=6)
        self.tree.configure(yscrollcommand=vsb.set)

        self._select_bind_id = self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _e: self._do_confirm())
        self.tree.bind("<Return>", lambda _e: self._do_confirm())

        # 5. Warning / Assignment Context Banner
        self.lbl_warning = ctk.CTkLabel(
            container,
            textvariable=self.warning_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.STATUS_WARN,
            anchor="w",
            justify="left",
        )
        self.lbl_warning.pack(fill="x", pady=(1, 3))

        # 6. Status, Count & Error Info
        info_row = ctk.CTkFrame(container, fg_color="transparent")
        info_row.pack(fill="x", pady=(0, 6))

        self.lbl_count = ctk.CTkLabel(
            info_row,
            textvariable=self.count_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        self.lbl_count.pack(side="left")

        self.lbl_error = ctk.CTkLabel(
            info_row,
            textvariable=self.error_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.STATUS_ERROR,
        )
        self.lbl_error.pack(side="right")

        # 7. Bottom Action Buttons
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", pady=(2, 0))

        self.btn_cancel = ctk.CTkButton(
            btn_row,
            text="Hủy (Esc)",
            font=UIThemeTokens.FONT_BUTTON,
            height=32,
            width=100,
            fg_color=UIThemeTokens.BG_HOVER,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            hover_color=UIThemeTokens.BORDER_LIGHT,
            command=self._handle_cancel,
        )
        self.btn_cancel.pack(side="left")

        self.btn_confirm = ctk.CTkButton(
            btn_row,
            text=self.confirm_text or "✓ Xác Nhận Gán",
            font=UIThemeTokens.FONT_BUTTON,
            height=32,
            width=135,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            state="disabled",
            command=self._do_confirm,
        )
        self.btn_confirm.pack(side="right")

    def _set_filter_chip(self, chip_mode: str):
        if self._current_filter_chip == chip_mode:
            return
        self._current_filter_chip = chip_mode
        self._update_chip_styles()
        self._populate_tree()

    def _update_chip_styles(self):
        chips = [
            ("ALL", getattr(self, "btn_chip_all", None)),
            ("UNASSIGNED", getattr(self, "btn_chip_unassigned", None)),
            ("ASSIGNED", getattr(self, "btn_chip_assigned", None)),
        ]
        for mode, btn in chips:
            if not btn:
                continue
            if mode == self._current_filter_chip:
                btn.configure(
                    fg_color=UIThemeTokens.ACCENT_PRIMARY,
                    text_color="#FFFFFF",
                    hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
                )
            else:
                btn.configure(
                    fg_color=UIThemeTokens.BG_CARD,
                    text_color=UIThemeTokens.TEXT_MUTED,
                    hover_color=UIThemeTokens.BG_HOVER,
                )

    def _expand_all(self):
        for iid in getattr(self, "_project_iids", set()):
            if self.tree.exists(iid):
                self.tree.item(iid, open=True)

    def _collapse_all(self):
        for iid in getattr(self, "_project_iids", set()):
            if self.tree.exists(iid):
                self.tree.item(iid, open=False)

    def _populate_tree(self):
        self._is_populating = True
        if getattr(self, "_select_bind_id", None):
            try:
                self.tree.unbind("<<TreeviewSelect>>", self._select_bind_id)
            except Exception:
                pass
            self._select_bind_id = None

        try:
            self.tree.delete(*self.tree.get_children())
            self._iid_to_profile.clear()
            self._project_iids.clear()

            total_profiles = len(self._all_profiles)
            total_unassigned = sum(1 for p in self._all_profiles if not self.channel_assignments.get(p))
            total_assigned = total_profiles - total_unassigned

            if hasattr(self, "btn_chip_all") and self.btn_chip_all:
                self.btn_chip_all.configure(text=f"Tất cả ({total_profiles})")
            if hasattr(self, "btn_chip_unassigned") and self.btn_chip_unassigned:
                self.btn_chip_unassigned.configure(text=f"⚪ Chưa gắn ({total_unassigned})")
            if hasattr(self, "btn_chip_assigned") and self.btn_chip_assigned:
                self.btn_chip_assigned.configure(text=f"🟢 Đã gắn ({total_assigned})")

            query = self.search_var.get().strip().casefold()
            filtered_profiles: List[str] = []
            for p in self._all_profiles:
                meta = self.profile_metadata.get(p, {}) if isinstance(self.profile_metadata, dict) else {}
                proj = str(meta.get("project") or "Mặc định")
                acc = str(meta.get("tiktok_account") or "")
                assigned_chans = self.channel_assignments.get(p, [])
                is_assigned = len(assigned_chans) > 0

                if self._current_filter_chip == "UNASSIGNED" and is_assigned:
                    continue
                if self._current_filter_chip == "ASSIGNED" and not is_assigned:
                    continue

                if query:
                    matches = (
                        query in p.casefold() or
                        query in proj.casefold() or
                        query in acc.casefold() or
                        any(query in str(c).casefold() for c in assigned_chans)
                    )
                    if not matches:
                        continue
                filtered_profiles.append(p)

            self._filtered_profiles = filtered_profiles
            filtered_count = len(filtered_profiles)
            self.count_var.set(f"Hiển thị {filtered_count} / {total_profiles} profile")

            if not filtered_profiles:
                self.btn_confirm.configure(state="disabled")
                self.warning_var.set("")
                return

            # Gom nhóm theo dự án
            project_groups: Dict[str, List[str]] = {}
            for p in filtered_profiles:
                meta = self.profile_metadata.get(p, {}) if isinstance(self.profile_metadata, dict) else {}
                proj = str(meta.get("project") or "Mặc định").strip() or "Mặc định"
                project_groups.setdefault(proj, []).append(p)

            # Sắp xếp danh sách dự án (Mặc định đưa lên trước nếu có)
            sorted_projects = sorted(
                project_groups.keys(),
                key=lambda x: (0 if x == "Mặc định" else 1, x.casefold()),
            )

            target_profile = self._user_selected_profile if self._user_selected_profile is not None else self._pending_selected_profile
            target_iid = None
            first_prof_iid = None

            for proj_idx, proj_name in enumerate(sorted_projects):
                p_list = project_groups[proj_name]
                proj_iid = f"proj_{proj_idx}"
                self._project_iids.add(proj_iid)
                self.tree.insert(
                    "",
                    "end",
                    iid=proj_iid,
                    text=f"📁 {proj_name} ({len(p_list)})",
                    values=("", ""),
                    open=True,
                    tags=("project_group",),
                )

                for p in p_list:
                    prof_idx = len(self._iid_to_profile)
                    prof_iid = f"prof_{prof_idx}"
                    self._iid_to_profile[prof_iid] = p
                    if first_prof_iid is None:
                        first_prof_iid = prof_iid

                    meta = self.profile_metadata.get(p, {}) if isinstance(self.profile_metadata, dict) else {}
                    acc = str(meta.get("tiktok_account") or "").strip()
                    acc_display = f"@{acc}" if acc else "-"
                    chans = self.channel_assignments.get(p, [])
                    if chans:
                        ch_summary = ", ".join(chans[:2])
                        if len(chans) > 2:
                            ch_summary += f" (+{len(chans) - 2})"
                        status_display = f"🟢 Đã gắn ({len(chans)}: {ch_summary})"
                        row_tag = "assigned_profile"
                    else:
                        status_display = "⚪ Chưa gắn"
                        row_tag = "unassigned_profile"

                    self.tree.insert(
                        proj_iid,
                        "end",
                        iid=prof_iid,
                        text=f"👤 {p}",
                        values=(acc_display, status_display),
                        tags=(row_tag,),
                    )
                    if p == target_profile and target_iid is None:
                        target_iid = prof_iid

            # Preselect profile mục tiêu hoặc profile đầu tiên
            select_iid = target_iid if target_iid else first_prof_iid
            if select_iid and self.tree.exists(select_iid):
                self.tree.selection_set(select_iid)
                self.tree.see(select_iid)
                self.btn_confirm.configure(state="normal")
                self._update_warning_banner(self._iid_to_profile.get(select_iid))
            else:
                self.btn_confirm.configure(state="disabled")
                self.warning_var.set("")
        finally:
            self._is_populating = False
            self._select_bind_id = self.tree.bind("<<TreeviewSelect>>", self._on_select)

    def _update_warning_banner(self, profile_name: Optional[str]):
        if not profile_name:
            self.warning_var.set("")
            return
        chans = self.channel_assignments.get(profile_name, [])
        if chans:
            ch_str = ", ".join(chans[:3])
            if len(chans) > 3:
                ch_str += f" (+{len(chans) - 3} kênh)"
            self.warning_var.set(f"⚠️ Profile này đang nhận video từ: {ch_str}")
        else:
            self.warning_var.set("✨ Profile trống, sẵn sàng nhận kênh mới.")

    def _on_search_change(self):
        self._populate_tree()

    def _focus_tree(self):
        children = self.tree.get_children()
        if children:
            if not self.tree.selection():
                # Focus vào profile con đầu tiên nếu có
                for child in children:
                    sub_children = self.tree.get_children(child)
                    if sub_children:
                        self.tree.selection_set(sub_children[0])
                        self.tree.focus(sub_children[0])
                        break
            else:
                self.tree.focus(self.tree.selection()[0])
            self.tree.focus_set()

    def _on_search_return(self):
        sel = self.tree.selection()
        if sel and sel[0] in self._iid_to_profile:
            self._do_confirm()
        elif self._iid_to_profile:
            # Chọn profile con đầu tiên
            first_iid = next(iter(self._iid_to_profile.keys()), None)
            if first_iid and self.tree.exists(first_iid):
                self.tree.selection_set(first_iid)
                self._do_confirm()

    def _on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            self.btn_confirm.configure(state="disabled")
            self.warning_var.set("")
            return
        iid = sel[0]
        if iid in getattr(self, "_project_iids", set()):
            # Click trúng dòng tiêu đề Thư mục Dự Án -> vô hiệu hóa xác nhận
            self.btn_confirm.configure(state="disabled")
            self.error_var.set("ℹ️ Vui lòng chọn profile con bên trong dự án.")
            self.warning_var.set("")
            return

        self.error_var.set("")
        selected_prof = self._iid_to_profile.get(iid)
        if selected_prof:
            if not self._is_populating:
                self._user_selected_profile = selected_prof
            self.btn_confirm.configure(state="normal")
            self._update_warning_banner(selected_prof)
        else:
            self.btn_confirm.configure(state="disabled")
            self.warning_var.set("")

    def _get_selected_profile(self) -> Optional[str]:
        sel = self.tree.selection()
        if not sel:
            return None
        iid = sel[0]
        return self._iid_to_profile.get(iid)

    def _do_confirm(self):
        if self._is_submitting or self._closing:
            return

        selected = self._get_selected_profile()
        if not selected:
            sel = self.tree.selection()
            if sel and sel[0] in getattr(self, "_project_iids", set()):
                self.error_var.set("⚠️ Vui lòng chọn một profile con, không chọn thư mục dự án.")
            else:
                self.error_var.set("⚠️ Vui lòng chọn một profile từ danh sách.")
            return

        if not self.on_confirm:
            self._close_modal()
            return

        self._is_submitting = True
        try:
            self.btn_confirm.configure(state="disabled")
            self.error_var.set("")
        except Exception:
            pass

        try:
            ok, msg = self.on_confirm(selected)
            if ok:
                self._close_modal()
            else:
                if not self._closing and hasattr(self, "error_var") and hasattr(self, "btn_confirm"):
                    # Nếu profile bị xóa/stale, tự động làm mới danh sách loại bỏ profile này
                    err_text = str(msg or "Gán profile thất bại")
                    if "không còn tồn tại" in err_text.lower() or "đã bị xóa" in err_text.lower():
                        if selected in self._all_profiles:
                            self._all_profiles = [p for p in self._all_profiles if p != selected]
                            self._user_selected_profile = None
                            self._pending_selected_profile = None
                            self._on_search_change()
                            # Không auto-select profile khác sau khi bị báo stale
                            self.tree.selection_remove(*self.tree.selection())
                    self.error_var.set(f"❌ {err_text}")
                    self._is_submitting = False
                    has_selection = bool(self.tree.selection() and self._get_selected_profile())
                    self.btn_confirm.configure(state="normal" if has_selection else "disabled")
        except Exception as e:
            if not self._closing and hasattr(self, "error_var") and hasattr(self, "btn_confirm"):
                self.error_var.set(f"❌ Lỗi: {e}")
                self._is_submitting = False
                has_selection = bool(self.tree.selection() and self._get_selected_profile())
                self.btn_confirm.configure(state="normal" if has_selection else "disabled")

    def _handle_cancel(self):
        self._close_modal()


# ==============================================================================
# 6. ASSIGN PROJECT MODAL
# ==============================================================================

class AssignProjectModal(SafeCTkToplevel):
    """Hộp thoại gán 1..N profile vào dự án với hỗ trợ tạo dự án mới trực tiếp."""

    def __init__(
        self,
        parent: Any,
        selected_profiles: Sequence[str],
        profile_projects: Dict[str, str],
        project_counts: Dict[str, int],
        on_create_project: Callable[[str], Tuple[bool, str]],
        on_assign: Callable[[List[str], str], Tuple[bool, str]],
        return_focus_to: Optional[Any] = None,
    ):
        super().__init__(parent)
        self.title("Gán Vào Dự Án")
        fit_and_center_dialog(self, 490, 480, parent=parent, min_w=420, min_h=380)
        self.transient(parent)
        self.grab_set()

        self.selected_profiles = [str(p) for p in selected_profiles if str(p).strip()]
        self.profile_projects = dict(profile_projects or {})
        self.project_counts = dict(project_counts or {})
        self.on_create_project = on_create_project
        self.on_assign = on_assign
        self.return_focus_to = return_focus_to
        self._closing = False
        self._is_submitting = False
        self._display_to_raw: Dict[str, str] = {}

        # State vars
        self.status_var = ctk.StringVar(value="")
        self.new_proj_name_var = ctk.StringVar(value="")
        self.selected_target_proj = ctk.StringVar(value="")
        self.combo_display_var = ctk.StringVar(value="")

        # Determine initial selection
        if len(self.selected_profiles) == 1:
            curr_proj = self.profile_projects.get(self.selected_profiles[0], "Mặc định")
            self.selected_target_proj.set(curr_proj)
        elif self.selected_profiles:
            distinct_projects = {self.profile_projects.get(p, "Mặc định") for p in self.selected_profiles}
            if len(distinct_projects) == 1:
                self.selected_target_proj.set(next(iter(distinct_projects)))
            else:
                self.selected_target_proj.set("")

        self.protocol("WM_DELETE_WINDOW", self._close_modal)
        self._build_ui()

    def _build_ui(self):
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=18, pady=16)

        # Header
        count = len(self.selected_profiles)
        ctk.CTkLabel(
            container,
            text="📁 GÁN VÀO DỰ ÁN",
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 2))

        ctk.CTkLabel(
            container,
            text=f"Đang gán {count} hồ sơ được chọn vào nhóm dự án",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 10))

        # Preview card
        preview_card = ctk.CTkFrame(
            container,
            corner_radius=8,
            fg_color=UIThemeTokens.BG_HOVER,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        preview_card.pack(fill="x", pady=(0, 12), padx=1)

        preview_header = ctk.CTkFrame(preview_card, fg_color="transparent")
        preview_header.pack(fill="x", padx=10, pady=(8, 4))
        ctk.CTkLabel(
            preview_header,
            text=f"📋 Danh sách hồ sơ ({count}):",
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(side="left")

        preview_body = ctk.CTkFrame(preview_card, fg_color="transparent")
        preview_body.pack(fill="x", padx=12, pady=(0, 8))

        preview_limit = 5
        for i, name in enumerate(self.selected_profiles[:preview_limit]):
            old_p = self.profile_projects.get(name, "Mặc định")
            row = ctk.CTkFrame(preview_body, fg_color="transparent")
            row.pack(fill="x", pady=1)
            ctk.CTkLabel(
                row,
                text=f"• {name}",
                font=UIThemeTokens.FONT_BODY,
                text_color=UIThemeTokens.TEXT_PRIMARY,
                anchor="w",
            ).pack(side="left")
            ctk.CTkLabel(
                row,
                text=f"[{old_p}]",
                font=UIThemeTokens.FONT_BADGE,
                text_color=UIThemeTokens.TEXT_MUTED,
                anchor="e",
            ).pack(side="right")

        if count > preview_limit:
            remaining = count - preview_limit
            ctk.CTkLabel(
                preview_body,
                text=f"… và {remaining} hồ sơ khác",
                font=UIThemeTokens.FONT_BADGE,
                text_color=UIThemeTokens.TEXT_MUTED,
                anchor="w",
            ).pack(fill="x", pady=(2, 0))

        # Project Selector Section
        sel_frame = ctk.CTkFrame(container, fg_color="transparent")
        sel_frame.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(
            sel_frame,
            text="Dự án đích (*):",
            font=UIThemeTokens.FONT_BODY,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        self.project_menu = ctk.CTkOptionMenu(
            sel_frame,
            values=["Mặc định (0)"],
            variable=self.combo_display_var,
            height=32,
            font=UIThemeTokens.FONT_BODY,
            command=self._on_project_menu_selected,
        )
        self.project_menu.pack(fill="x")
        self._refresh_project_menu_options()

        # Inline New Project Section
        new_proj_card = ctk.CTkFrame(
            container,
            corner_radius=8,
            fg_color=UIThemeTokens.BG_CARD,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        new_proj_card.pack(fill="x", pady=(0, 10), padx=1)

        np_row = ctk.CTkFrame(new_proj_card, fg_color="transparent")
        np_row.pack(fill="x", padx=8, pady=8)

        self.entry_new_proj = ctk.CTkEntry(
            np_row,
            textvariable=self.new_proj_name_var,
            placeholder_text="Tạo nhanh dự án mới...",
            height=30,
            font=UIThemeTokens.FONT_BODY,
        )
        self.entry_new_proj.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.entry_new_proj.bind("<Return>", lambda _e: self._handle_create_new_project())

        self.btn_create_proj = ctk.CTkButton(
            np_row,
            text="+ Tạo DA",
            width=76,
            height=30,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.BG_SIDEBAR_ACTIVE,
            hover_color=UIThemeTokens.BG_SIDEBAR_HOVER,
            command=self._handle_create_new_project,
        )
        self.btn_create_proj.pack(side="right")

        # Status / Error Label
        self.status_label = ctk.CTkLabel(
            container,
            textvariable=self.status_var,
            font=UIThemeTokens.FONT_BADGE,
            text_color=UIThemeTokens.STATUS_ERROR,
            anchor="w",
        )
        self.status_label.pack(fill="x", pady=(0, 8))

        # Action Buttons Footer
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        self.btn_cancel = ctk.CTkButton(
            btn_row,
            text="Hủy",
            width=90,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color="#64748b",
            hover_color="#475569",
            command=self._close_modal,
        )
        self.btn_cancel.pack(side="left")

        self.btn_save = ctk.CTkButton(
            btn_row,
            text="Lưu Thay Đổi",
            width=130,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._handle_save_assignment,
        )
        self.btn_save.pack(side="right")

        self._update_save_button_state()

    def _refresh_project_menu_options(self, select_raw: Optional[str] = None):
        self._display_to_raw.clear()
        options = []
        raw_list = sorted(self.project_counts.keys())
        if "Mặc định" not in raw_list:
            raw_list.insert(0, "Mặc định")

        # Prepend placeholder if mixed selection and nothing selected yet
        target = select_raw if select_raw is not None else self.selected_target_proj.get()
        if not target:
            options.append("-- Chọn dự án --")
            self._display_to_raw["-- Chọn dự án --"] = ""

        for raw_name in raw_list:
            cnt = self.project_counts.get(raw_name, 0)
            disp = f"{raw_name} ({cnt})"
            options.append(disp)
            self._display_to_raw[disp] = raw_name

        self.project_menu.configure(values=options)

        if target and target in self.project_counts:
            cnt = self.project_counts.get(target, 0)
            target_disp = f"{target} ({cnt})"
            self.combo_display_var.set(target_disp)
            self.selected_target_proj.set(target)
        elif not target and "-- Chọn dự án --" in options:
            self.combo_display_var.set("-- Chọn dự án --")
            self.selected_target_proj.set("")
        elif options:
            self.combo_display_var.set(options[0])
            self.selected_target_proj.set(self._display_to_raw.get(options[0], ""))

        self._update_save_button_state()

    def _on_project_menu_selected(self, choice: str):
        raw = self._display_to_raw.get(choice, "")
        self.selected_target_proj.set(raw)
        self.status_var.set("")
        self._update_save_button_state()

    def _update_save_button_state(self):
        target = self.selected_target_proj.get().strip()
        is_valid = bool(target and target in self.project_counts and not self._is_submitting)
        if hasattr(self, "btn_save"):
            self.btn_save.configure(state="normal" if is_valid else "disabled")

    def _handle_create_new_project(self):
        name = self.new_proj_name_var.get().strip()
        if not name:
            self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.status_var.set("⚠️ Tên dự án không được để trống.")
            return
        if name in self.project_counts or name == "Tất cả":
            self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.status_var.set(f"⚠️ Dự án '{name}' đã tồn tại hoặc không hợp lệ.")
            return

        if not self.on_create_project:
            self.status_var.set("⚠️ Không có hàm tạo dự án.")
            return

        ok, msg = self.on_create_project(name)
        if ok:
            self.project_counts[name] = 0
            self.new_proj_name_var.set("")
            self._refresh_project_menu_options(select_raw=name)
            self.status_label.configure(text_color=UIThemeTokens.STATUS_LIVE)
            self.status_var.set(f"✅ Đã tạo dự án '{name}'.")
        else:
            self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.status_var.set(f"❌ {msg or 'Không thể tạo dự án.'}")

    def _handle_save_assignment(self):
        if self._is_submitting or self._closing:
            return

        target = self.selected_target_proj.get().strip()
        if not target or target not in self.project_counts:
            self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.status_var.set("⚠️ Vui lòng chọn một dự án hợp lệ.")
            return

        if not self.on_assign:
            self._close_modal()
            return

        self._is_submitting = True
        self._update_save_button_state()
        self.status_var.set("")

        try:
            ok, msg = self.on_assign(self.selected_profiles, target)
            if ok:
                self._close_modal()
            else:
                self._is_submitting = False
                self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
                self.status_var.set(f"❌ {msg or 'Gán dự án thất bại.'}")
                self._update_save_button_state()
        except Exception as e:
            self._is_submitting = False
            self.status_label.configure(text_color=UIThemeTokens.STATUS_ERROR)
            self.status_var.set(f"❌ Lỗi: {e}")
            self._update_save_button_state()

    def _close_modal(self):
        if self._closing:
            return
        self._closing = True
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass
        if self.return_focus_to:
            try:
                self.return_focus_to.focus_set()
            except Exception:
                pass


# ==============================================================================
# 7. UNASSIGNED VIDEOS INSPECTION MODAL
# ==============================================================================

class UnassignedVideosModal(SafeCTkToplevel):
    """
    UnassignedVideosModal - Hộp thoại hiển thị chi tiết các video bị bỏ qua khi lên lịch.
    Hỗ trợ lọc theo nhóm lỗi, sao chép đường dẫn, mở Explorer và xuất báo cáo TXT (UTF-8 BOM).
    """

    def __init__(
        self,
        parent: Any,
        unassigned_videos: Sequence[Any],
        title_text: str = "Danh Sách Video Bị Bỏ Qua",
    ):
        super().__init__(parent)
        self.unassigned_videos = list(unassigned_videos or [])
        self.parent = parent
        self._closing = False

        self.title(f"DONGLAO-TIKTOK — {title_text}")
        fit_and_center_dialog(self, 980, 640, parent=parent, min_w=780, min_h=500)
        self.configure(fg_color=UIThemeTokens.BG_ROOT)
        self.transient(parent)
        try:
            self.grab_set()
        except Exception:
            pass

        self._active_category = "Tất cả"
        self._parsed_items: List[Dict[str, Any]] = []
        self._category_counts: Dict[str, int] = {}
        self._build_parsed_items()
        self._build_ui()
        self._populate_tree()

        self.protocol("WM_DELETE_WINDOW", self._close_modal)
        self.bind("<Escape>", lambda _e: self._close_modal())

    def _build_parsed_items(self):
        from video_probe import humanize_unassigned_reason
        self._category_counts.clear()
        self._parsed_items.clear()

        for idx, item in enumerate(self.unassigned_videos, start=1):
            p_str = getattr(item, "video_path", getattr(item, "file_path", str(item)))
            reason = getattr(item, "reason", "")
            details = getattr(item, "details", "")
            cat, human_det = humanize_unassigned_reason(reason, details)
            filename = os.path.basename(p_str) or p_str
            entry = {
                "idx": idx,
                "path": p_str,
                "filename": filename,
                "category": cat,
                "details": human_det,
                "raw_reason": reason,
                "raw_details": details,
            }
            self._parsed_items.append(entry)
            self._category_counts[cat] = self._category_counts.get(cat, 0) + 1

    def _build_ui(self):
        # Header Frame
        header_frame = ctk.CTkFrame(self, fg_color=UIThemeTokens.BG_CARD, corner_radius=10, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        header_frame.pack(side="top", fill="x", padx=14, pady=(12, 6))

        total_count = len(self._parsed_items)
        lbl_title = ctk.CTkLabel(
            header_frame,
            text=f"⚠️ Báo Cáo Video Bị Bỏ Qua ({total_count:,} file)",
            font=("Segoe UI", 15, "bold"),
            text_color=UIThemeTokens.STATUS_WARN,
        )
        lbl_title.pack(side="left", padx=14, pady=10)

        lbl_desc = ctk.CTkLabel(
            header_frame,
            text="Các video dưới đây không đạt điều kiện kỹ thuật của TikTok Studio hoặc bị xung đột lịch.",
            font=("Segoe UI", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        lbl_desc.pack(side="left", padx=(0, 14), pady=10)

        # Filter Chips Bar
        filter_frame = ctk.CTkFrame(self, fg_color="transparent")
        filter_frame.pack(side="top", fill="x", padx=14, pady=(2, 6))

        ctk.CTkLabel(filter_frame, text="Lọc theo nhóm lỗi:", font=("Segoe UI", 11, "bold"), text_color=UIThemeTokens.TEXT_PRIMARY).pack(side="left", padx=(2, 8))

        # Dynamic categories with counts (only show categories with count > 0)
        categories = [("Tất cả", total_count)]
        for cat in ("Thời lượng", "Sai Codec", "File lỗi / 0 Byte", "Xung đột lịch", "Hệ thống", "Khác"):
            cnt = self._category_counts.get(cat, 0)
            if cnt > 0:
                categories.append((cat, cnt))

        self._chip_buttons: Dict[str, ctk.CTkButton] = {}
        for cat_name, cnt in categories:
            btn = ctk.CTkButton(
                filter_frame,
                text=f"{cat_name} ({cnt:,})",
                height=28,
                corner_radius=14,
                font=("Segoe UI", 11, "bold" if cat_name == "Tất cả" else "normal"),
                fg_color=UIThemeTokens.ACCENT_PRIMARY if cat_name == "Tất cả" else "#e2e8f0",
                hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER if cat_name == "Tất cả" else "#cbd5e1",
                text_color="#ffffff" if cat_name == "Tất cả" else "#0f172a",
                command=lambda c=cat_name: self._set_category_filter(c),
            )
            btn.pack(side="left", padx=3)
            self._chip_buttons[cat_name] = btn

        # Table Frame (Treeview)
        table_frame = ctk.CTkFrame(self, fg_color=UIThemeTokens.BG_CARD, corner_radius=10, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        table_frame.pack(side="top", fill="both", expand=True, padx=14, pady=(0, 6))

        columns = ("idx", "filename", "category", "details", "path")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")

        self.tree.heading("idx", text="#")
        self.tree.column("idx", width=45, minwidth=35, anchor="center")

        self.tree.heading("filename", text="Tên File Video")
        self.tree.column("filename", width=250, minwidth=150, anchor="w")

        self.tree.heading("category", text="Phân Loại Lỗi")
        self.tree.column("category", width=130, minwidth=100, anchor="w")

        self.tree.heading("details", text="Chi Tiết Kỹ Thuật")
        self.tree.column("details", width=290, minwidth=180, anchor="w")

        self.tree.heading("path", text="Đường Dẫn Đầy Đủ")
        self.tree.column("path", width=220, minwidth=120, anchor="w")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self.tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=(8, 0))
        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=(8, 0))
        hsb.grid(row=1, column=0, sticky="ew", padx=(8, 0), pady=(0, 8))

        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        # Context menu
        self.ctx_menu = tk.Menu(self, tearoff=0)
        self.ctx_menu.add_command(label="📋 Sao chép đường dẫn file", command=self._copy_selected_paths)
        self.ctx_menu.add_command(label="📂 Mở thư mục chứa file trong Explorer", command=self._open_in_explorer)
        self.tree.bind("<Button-3>", self._show_context_menu)
        self.tree.bind("<Double-1>", lambda _e: self._open_in_explorer())

        # Footer Action Bar
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=14, pady=(6, 12))

        self.lbl_filtered_count = ctk.CTkLabel(footer, text=f"Đang hiển thị: {total_count:,} file", font=("Segoe UI", 11), text_color=UIThemeTokens.TEXT_MUTED)
        self.lbl_filtered_count.pack(side="left", padx=4)

        ctk.CTkButton(
            footer,
            text="Đóng",
            height=32,
            fg_color="transparent",
            hover_color="#e2e8f0",
            text_color=UIThemeTokens.TEXT_PRIMARY,
            border_width=1,
            border_color="#cbd5e1",
            command=self._close_modal,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            footer,
            text="📁 Xuất Báo Cáo TXT",
            height=32,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            text_color="#ffffff",
            font=("Segoe UI", 11, "bold"),
            command=self._export_txt_report,
        ).pack(side="right", padx=6)

        ctk.CTkButton(
            footer,
            text="📋 Sao Chép Đường Dẫn",
            height=32,
            fg_color="#64748b",
            hover_color="#475569",
            text_color="#ffffff",
            font=("Segoe UI", 11, "bold"),
            command=self._copy_current_paths,
        ).pack(side="right", padx=6)

    def _set_category_filter(self, category: str):
        self._active_category = category
        for cat_name, btn in self._chip_buttons.items():
            if cat_name == category:
                btn.configure(
                    fg_color=UIThemeTokens.ACCENT_PRIMARY,
                    hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
                    text_color="#ffffff",
                    font=("Segoe UI", 11, "bold"),
                )
            else:
                btn.configure(
                    fg_color="#e2e8f0",
                    hover_color="#cbd5e1",
                    text_color="#0f172a",
                    font=("Segoe UI", 11, "normal"),
                )
        self._populate_tree()

    def _get_filtered_items(self) -> List[Dict[str, Any]]:
        if self._active_category == "Tất cả":
            return list(self._parsed_items)
        return [item for item in self._parsed_items if item["category"] == self._active_category]

    def _populate_tree(self):
        for item in self.tree.get_children():
            self.tree.delete(item)

        filtered = self._get_filtered_items()
        for row_idx, item in enumerate(filtered, start=1):
            self.tree.insert(
                "",
                "end",
                values=(
                    row_idx,
                    item["filename"],
                    item["category"],
                    item["details"],
                    item["path"],
                ),
            )
        total = len(self._parsed_items)
        self.lbl_filtered_count.configure(text=f"Đang hiển thị: {len(filtered):,} / {total:,} file")

    def _show_context_menu(self, event):
        row_id = self.tree.identify_row(event.y)
        if row_id:
            if row_id not in self.tree.selection():
                self.tree.selection_set(row_id)
            self.ctx_menu.post(event.x_root, event.y_root)

    def _copy_selected_paths(self):
        sel = self.tree.selection()
        if not sel:
            return
        paths = []
        for item_id in sel:
            vals = self.tree.item(item_id, "values")
            if len(vals) >= 5:
                paths.append(str(vals[4]))
        if paths:
            self.clipboard_clear()
            self.clipboard_append("\n".join(paths))
            messagebox.showinfo("Đã Sao Chép", f"Đã sao chép đường dẫn của {len(paths)} file vào bộ nhớ tạm.", parent=self)

    def _copy_current_paths(self):
        filtered = self._get_filtered_items()
        if not filtered:
            messagebox.showwarning("Trống", "Không có file nào trong danh sách đang lọc.", parent=self)
            return
        paths = [item["path"] for item in filtered]
        self.clipboard_clear()
        self.clipboard_append("\n".join(paths))
        messagebox.showinfo("Đã Sao Chép", f"Đã sao chép đường dẫn của {len(paths):,} file vào bộ nhớ tạm.", parent=self)

    def _open_in_explorer(self):
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        if len(vals) < 5:
            return
        target_path = Path(vals[4])
        if not target_path.exists():
            messagebox.showwarning("File Không Tồn Tại", f"File không còn tồn tại trên ổ đĩa:\n{target_path}", parent=self)
            return
        try:
            norm = os.path.normpath(str(target_path.resolve()))
            subprocess.Popen(["explorer", f"/select,{norm}"])
        except Exception as e:
            messagebox.showerror("Lỗi", f"Không thể mở Explorer: {e}", parent=self)

    def _export_txt_report(self):
        if not self._parsed_items:
            messagebox.showwarning("Trống", "Không có dữ liệu để xuất báo cáo.", parent=self)
            return

        save_path = filedialog.asksaveasfilename(
            parent=self,
            title="Lưu Báo Cáo Video Bị Bỏ Qua",
            defaultextension=".txt",
            filetypes=[("Text File (*.txt)", "*.txt"), ("All Files (*.*)", "*.*")],
            initialfile="Bao_Cao_Video_Bi_Bo_Qua.txt",
        )
        if not save_path:
            return

        lines = [
            "=" * 68,
            "BÁO CÁO CHI TIẾT VIDEO BỊ BỎ QUA - DONGLAO TIKTOK AUTO UPLOADER",
            f"Tổng số video bị bỏ qua: {len(self._parsed_items):,} file",
            "Phân loại theo nhóm lỗi:",
        ]
        for cat, cnt in self._category_counts.items():
            lines.append(f"  • {cat}: {cnt:,} file")
        lines.append("=" * 68)
        lines.append("")
        lines.append("[DANH SÁCH CHI TIẾT TỪNG FILE]")

        for item in self._parsed_items:
            lines.append(f"#{item['idx']:04d} | [{item['category']}] {item['filename']}")
            lines.append(f"  Đường dẫn: {item['path']}")
            lines.append(f"  Lý do: {item['details']}")
            if item.get("raw_reason"):
                lines.append(f"  Mã kỹ thuật: {item['raw_reason']}")
            lines.append("")

        try:
            with open(save_path, "w", encoding="utf-8-sig") as f:
                f.write("\n".join(lines))
            messagebox.showinfo("Xuất File Thành Công", f"Đã lưu báo cáo chi tiết tại:\n{save_path}", parent=self)
        except Exception as e:
            messagebox.showerror("Lỗi Lưu File", f"Không thể ghi file báo cáo: {e}", parent=self)

    def _close_modal(self):
        if self._closing:
            return
        self._closing = True
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


# ==============================================================================
# 4. BATCH SET DAILY LIMIT MODAL
# ==============================================================================

_DAILY_LIMIT_QUICK_VALUES = (0, 1, 2, 3, 5, 10)
_DAILY_LIMIT_PREVIEW_MAX_ROWS = 300


def parse_daily_limit_input(raw_value: Any) -> Tuple[Optional[int], str]:
    """Validate chuỗi giới hạn video/ngày: bắt buộc số nguyên >= 0."""
    text = str(raw_value if raw_value is not None else "").strip()
    if not text:
        return None, "Vui lòng nhập số nguyên >= 0 (0 = không giới hạn)."
    if not text.isdigit():
        return None, "Giá trị không hợp lệ. Chỉ nhập số nguyên >= 0."
    val = int(text)
    if val < 0:
        return None, "Giới hạn phải là số nguyên >= 0."
    return val, ""


class BatchSetDailyLimitModal(SafeCTkToplevel):
    """Hộp thoại đặt giới hạn video đăng/ngày hàng loạt cho nhiều tài khoản."""

    def __init__(
        self,
        parent: Any,
        *,
        selected_profiles: Sequence[str],
        project_profiles: Sequence[str],
        all_profiles: Sequence[str],
        active_project_label: str,
        snapshot_by_name: Dict[str, Dict[str, Any]],
        on_apply: Callable[[List[str], int, bool], Tuple[bool, str]],
    ):
        super().__init__(parent)
        self.title("Đặt Giới Hạn Video/Ngày Hàng Loạt")
        fit_and_center_dialog(self, 700, 560, parent=parent, min_w=560, min_h=440)
        self.transient(parent)
        try:
            self.grab_set()
        except Exception:
            pass

        self.selected_profiles = list(selected_profiles)
        self.project_profiles = list(project_profiles)
        self.all_profiles = list(all_profiles)
        self.active_project_label = str(active_project_label or "Tất cả")
        self.snapshot_by_name = dict(snapshot_by_name or {})
        self.on_apply = on_apply
        self._applying = False
        self._current_limit: Optional[int] = None

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=16, pady=14)

        ctk.CTkLabel(
            container,
            text="📊 Đặt Giới Hạn Video / Ngày Hàng Loạt",
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))

        # --- Scope selector ---
        scope_card = ctk.CTkFrame(
            container,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        scope_card.pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(
            scope_card,
            text="Phạm vi áp dụng:",
            font=("Segoe UI", 11, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(8, 4))

        default_scope = "selected" if self.selected_profiles else (
            "project" if self.active_project_label not in ("Tất cả", "All", "") else "all"
        )
        self.scope_var = ctk.StringVar(value=default_scope)

        scope_row = ctk.CTkFrame(scope_card, fg_color="transparent")
        scope_row.pack(fill="x", padx=12, pady=(0, 8))

        self.rb_selected = ctk.CTkRadioButton(
            scope_row,
            text=f"Hồ sơ đã chọn ({len(self.selected_profiles)})",
            variable=self.scope_var,
            value="selected",
            command=self._refresh_preview,
        )
        self.rb_selected.pack(side="left", padx=(0, 14))
        if not self.selected_profiles:
            self.rb_selected.configure(state="disabled")

        self.rb_project = ctk.CTkRadioButton(
            scope_row,
            text=f"Dự án: {self.active_project_label} ({len(self.project_profiles)})",
            variable=self.scope_var,
            value="project",
            command=self._refresh_preview,
        )
        self.rb_project.pack(side="left", padx=(0, 14))

        self.rb_all = ctk.CTkRadioButton(
            scope_row,
            text=f"Tất cả hồ sơ ({len(self.all_profiles)})",
            variable=self.scope_var,
            value="all",
            command=self._refresh_preview,
        )
        self.rb_all.pack(side="left")

        # --- Limit input + quick picks ---
        input_card = ctk.CTkFrame(
            container,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        input_card.pack(fill="x", pady=(0, 8))

        input_row = ctk.CTkFrame(input_card, fg_color="transparent")
        input_row.pack(fill="x", padx=12, pady=(8, 4))

        ctk.CTkLabel(
            input_row,
            text="Giới hạn mới / ngày:",
            font=("Segoe UI", 11, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        ).pack(side="left", padx=(0, 8))

        self.limit_var = ctk.StringVar(value="")
        self.limit_entry = ctk.CTkEntry(
            input_row,
            textvariable=self.limit_var,
            placeholder_text="Nhập số >= 0 (0 = không giới hạn)",
            width=220,
            height=30,
        )
        self.limit_entry.pack(side="left", padx=(0, 8))
        self.limit_var.trace_add("write", lambda *_: self._refresh_preview())

        for qv in _DAILY_LIMIT_QUICK_VALUES:
            label = "0 (∞)" if qv == 0 else str(qv)
            ctk.CTkButton(
                input_row,
                text=label,
                width=52 if qv == 0 else 38,
                height=28,
                fg_color="#e2e8f0",
                hover_color="#cbd5e1",
                text_color=UIThemeTokens.TEXT_PRIMARY,
                font=("Segoe UI", 11, "bold"),
                command=lambda v=qv: self.limit_var.set(str(v)),
            ).pack(side="left", padx=2)

        self.validation_label = ctk.CTkLabel(
            input_card,
            text="Vui lòng nhập số nguyên >= 0 (0 = không giới hạn).",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        )
        self.validation_label.pack(fill="x", padx=12, pady=(0, 4))

        self.auto_wake_var = ctk.BooleanVar(value=True)
        self.chk_auto_wake = ctk.CTkCheckBox(
            input_card,
            text="Tự động đánh thức các hồ sơ đang 'Chờ ngày mới' nếu hạn mức mới cho phép (0 hồ sơ)",
            variable=self.auto_wake_var,
            font=UIThemeTokens.FONT_BODY,
            command=self._refresh_preview,
        )
        self.chk_auto_wake.pack(anchor="w", padx=12, pady=(0, 8))

        # --- Preview table ---
        preview_hdr = ctk.CTkFrame(container, fg_color="transparent")
        preview_hdr.pack(fill="x", pady=(2, 2))
        self.preview_summary_lbl = ctk.CTkLabel(
            preview_hdr,
            text="Xem trước thay đổi:",
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        )
        self.preview_summary_lbl.pack(side="left")

        table_wrap = ctk.CTkFrame(container, fg_color="#ffffff", corner_radius=6, border_width=1, border_color=UIThemeTokens.BORDER_LIGHT)
        table_wrap.pack(fill="both", expand=True, pady=(0, 10))
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)

        cols = ("name", "today", "change", "effect")
        self.preview_tree = ttk.Treeview(table_wrap, columns=cols, show="headings", height=9)
        self.preview_tree.heading("name", text="Hồ Sơ")
        self.preview_tree.heading("today", text="Đã đăng hôm nay")
        self.preview_tree.heading("change", text="Limit cũ → mới")
        self.preview_tree.heading("effect", text="Trạng thái dự kiến")
        self.preview_tree.column("name", width=185, minwidth=120, anchor="w", stretch=False)
        self.preview_tree.column("today", width=110, minwidth=90, anchor="center", stretch=False)
        self.preview_tree.column("change", width=120, minwidth=95, anchor="center", stretch=False)
        self.preview_tree.column("effect", width=230, minwidth=150, anchor="w", stretch=True)
        vsb = ttk.Scrollbar(table_wrap, orient="vertical", command=self.preview_tree.yview)
        self.preview_tree.configure(yscrollcommand=vsb.set)
        self.preview_tree.grid(row=0, column=0, sticky="nsew", padx=(4, 0), pady=4)
        vsb.grid(row=0, column=1, sticky="ns", pady=4, padx=(0, 2))

        # --- Footer buttons ---
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Hủy Bỏ",
            width=92,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color="#64748b",
            hover_color="#475569",
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        self.btn_apply = ctk.CTkButton(
            btn_row,
            text="💾 Áp dụng",
            width=190,
            height=32,
            font=UIThemeTokens.FONT_BUTTON,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._handle_apply,
            state="disabled",
        )
        self.btn_apply.pack(side="right")

        self._refresh_preview()

    def _get_target_profiles(self) -> List[str]:
        scope = self.scope_var.get()
        if scope == "selected":
            return list(self.selected_profiles)
        if scope == "project":
            return list(self.project_profiles)
        return list(self.all_profiles)

    def _describe_effect(self, info: Dict[str, Any], new_limit: Optional[int], auto_wake: bool) -> Tuple[str, bool, bool]:
        """Returns (effect_label, will_wake, will_auto_stop)."""
        old_limit = int(info.get("old_limit", 0) or 0)
        today_count = int(info.get("today_count", 0) or 0)
        running = bool(info.get("running", False))
        waiting = bool(info.get("auto_daily_resume", False))

        if new_limit is None:
            if waiting:
                return ("⏳ Đang Chờ ngày mới", False, False)
            if running:
                return ("⚡ Đang chạy", False, False)
            return ("—", False, False)

        if waiting and not running and (new_limit == 0 or today_count < new_limit):
            if auto_wake:
                return ("🚀 Sẽ đánh thức (Chờ ngày mới)", True, False)
            return ("⏳ Vẫn Chờ ngày mới (giữ nguyên)", False, False)

        if running and new_limit > 0 and today_count >= new_limit:
            return ("⚠️ Sẽ tự dừng -> Chờ ngày mới", False, True)

        if new_limit == old_limit:
            if new_limit == 0:
                return ("Không đổi (Không giới hạn)", False, False)
            return (f"Không đổi (còn {max(0, new_limit - today_count)} lượt)", False, False)

        if new_limit == 0:
            return ("Không giới hạn", False, False)
        if today_count >= new_limit:
            return ("Đã đạt giới hạn hôm nay", False, False)
        return (f"Còn {new_limit - today_count} lượt hôm nay", False, False)

    def _refresh_preview(self):
        targets = self._get_target_profiles()
        parsed, err_msg = parse_daily_limit_input(self.limit_var.get())
        self._current_limit = parsed
        auto_wake = bool(self.auto_wake_var.get())

        if err_msg:
            self.validation_label.configure(
                text=err_msg,
                text_color=UIThemeTokens.TEXT_MUTED if not self.limit_var.get().strip() else UIThemeTokens.STATUS_ERROR,
            )
        elif parsed is not None and parsed > 20:
            self.validation_label.configure(
                text=f"⚠️ Hạn mức khá cao ({parsed} video/ngày), hãy kiểm tra kỹ trước khi áp dụng.",
                text_color="#c2410c",
            )
        elif parsed == 0:
            self.validation_label.configure(
                text="✅ Hợp lệ: Không giới hạn số video đăng mỗi ngày (hiển thị dạng X/∞).",
                text_color="#15803d",
            )
        else:
            self.validation_label.configure(
                text=f"✅ Hợp lệ: Tối đa {parsed} video / ngày cho mỗi hồ sơ.",
                text_color="#15803d",
            )

        for iid in self.preview_tree.get_children():
            self.preview_tree.delete(iid)

        wake_count = 0
        stop_count = 0
        changed_count = 0
        for idx, name in enumerate(targets):
            info = self.snapshot_by_name.get(name, {})
            old_limit = int(info.get("old_limit", 0) or 0)
            today_count = int(info.get("today_count", 0) or 0)
            effect, will_wake, will_stop = self._describe_effect(info, parsed, auto_wake)
            if will_wake:
                wake_count += 1
            if will_stop:
                stop_count += 1
            if parsed is not None and parsed != old_limit:
                changed_count += 1
            if idx < _DAILY_LIMIT_PREVIEW_MAX_ROWS:
                old_txt = "∞" if old_limit == 0 else str(old_limit)
                new_txt = "—" if parsed is None else ("∞" if parsed == 0 else str(parsed))
                self.preview_tree.insert("", "end", values=(name, str(today_count), f"{old_txt} → {new_txt}", effect))

        if len(targets) > _DAILY_LIMIT_PREVIEW_MAX_ROWS:
            extra = len(targets) - _DAILY_LIMIT_PREVIEW_MAX_ROWS
            self.preview_tree.insert("", "end", values=(f"... và {extra} hồ sơ khác", "", "", ""))

        self.chk_auto_wake.configure(
            text=f"Tự động đánh thức các hồ sơ đang 'Chờ ngày mới' nếu hạn mức mới cho phép ({wake_count} hồ sơ)"
        )

        if parsed is None:
            self.preview_summary_lbl.configure(text=f"Xem trước ({len(targets)} hồ sơ):")
        else:
            parts = [f"{len(targets)} hồ sơ", f"thay đổi {changed_count}"]
            if wake_count:
                parts.append(f"đánh thức {wake_count}")
            if stop_count:
                parts.append(f"tự dừng {stop_count}")
            self.preview_summary_lbl.configure(text="Xem trước: " + " | ".join(parts))

        can_apply = (parsed is not None) and bool(targets) and (not self._applying)
        self.btn_apply.configure(
            state="normal" if can_apply else "disabled",
            text=f"💾 Áp dụng cho {len(targets)} hồ sơ" if targets else "💾 Áp dụng",
        )

    def _handle_apply(self):
        if self._applying:
            return
        parsed, err_msg = parse_daily_limit_input(self.limit_var.get())
        if parsed is None:
            self.validation_label.configure(text=err_msg, text_color=UIThemeTokens.STATUS_ERROR)
            return
        targets = self._get_target_profiles()
        if not targets:
            return
        self._applying = True
        self.btn_apply.configure(state="disabled", text="Đang lưu...")
        try:
            ok, msg = self.on_apply(targets, parsed, bool(self.auto_wake_var.get()))
        except Exception as exc:
            ok, msg = False, f"Lỗi khi lưu giới hạn: {exc}"
        finally:
            self._applying = False

        if ok:
            self.destroy()
        else:
            self.validation_label.configure(text=str(msg or "Không thể lưu giới hạn."), text_color=UIThemeTokens.STATUS_ERROR)
            self._refresh_preview()
