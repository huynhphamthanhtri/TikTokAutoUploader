"""Centralized Vietnamese API pool and predictive polling controls."""
import queue
import re
import threading
import time
from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk

from ui_components import UIThemeTokens, fit_and_center_dialog
from ui_dialogs import SafeCTkToplevel
from .polling_settings import KEY_STATUS_LABELS, estimate_requests, normalize_settings


_STATUS_COLORS = {
    "ACTIVE": ("#15803d", "#dcfce7"),
    "QUOTA_EXCEEDED": ("#c2410c", "#ffedd5"),
    "RATE_LIMITED": ("#a16207", "#fef9c3"),
    "INVALID": ("#b91c1c", "#fee2e2"),
    "DISABLED": ("#991b1b", "#fee2e2"),
    "NETWORK_ERROR": ("#475569", "#e2e8f0"),
}

_FILTER_OPTIONS = (
    "Tất cả",
    "Hoạt động",
    "Hết hạn mức",
    "Tạm giới hạn",
    "Lỗi / Chưa bật",
)

_FEEDBACK_COLORS = {
    "info": UIThemeTokens.TEXT_MUTED,
    "success": "#15803d",
    "warning": "#c2410c",
    "error": "#b91c1c",
}


def format_number(value):
    return f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", "_").replace(".", ",").replace("_", ".")


def mask_key(key):
    return "••••••••" + (str(key)[-4:] if len(str(key)) > 8 else "")


def format_countdown(target_ts, now=None):
    if not target_ts:
        return "—"
    now_ts = time.time() if now is None else float(now)
    rem = int(round(float(target_ts) - now_ts))
    if rem <= 0:
        return "Sẵn sàng thử lại"
    h, rest = divmod(rem, 3600)
    m, s = divmod(rest, 60)
    dt_str = datetime.fromtimestamp(float(target_ts)).strftime("%H:%M")
    if h > 0:
        return f"Còn {h:02d}:{m:02d}:{s:02d} ({dt_str})"
    return f"Còn {m:02d}:{s:02d} ({dt_str})"


def format_last_used(ts):
    if not ts:
        return "Chưa dùng"
    dt = datetime.fromtimestamp(float(ts))
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%d/%m %H:%M")


def _status_matches_filter(status, selected_filter):
    if not selected_filter or selected_filter == "Tất cả":
        return True
    if selected_filter == "Hoạt động":
        return status == "ACTIVE"
    if selected_filter == "Hết hạn mức":
        return status == "QUOTA_EXCEEDED"
    if selected_filter == "Tạm giới hạn":
        return status == "RATE_LIMITED"
    if selected_filter == "Lỗi / Chưa bật":
        return status in ("INVALID", "DISABLED", "NETWORK_ERROR")
    return True


_TAB_POOL = "Pool API Key"
_TAB_POLLING = "Cài đặt quét video"

_RUNTIME_FILTER_OPTIONS = (
    "Tất cả",
    "Đang quét",
    "Đã phát hiện",
    "Ngoài khung giờ",
    "Tạm dừng",
)

_RUNTIME_COL_SPECS = (
    (0, "Profile / Kênh", 220, 2, "w", "w"),
    (1, "Trạng thái", 136, 0, "ew", "center"),
    (2, "Chi tiết", 140, 2, "w", "w"),
)

_POLLING_PRESETS = (
    ("Tiết kiệm (2s)", "2.0"),
    ("Cân bằng (1s)", "1.0"),
    ("Tốc độ (0.5s)", "0.5"),
)


def _classify_runtime_bucket(label):
    low = str(label or "").lower()
    if "đang quét" in low:
        return "scanning", "#15803d", "#dcfce7"
    if "đã phát hiện" in low or "đã hoàn thành" in low:
        return "detected", "#0369a1", "#e0f2fe"
    if "tạm dừng" in low:
        return "paused", "#a16207", "#fef9c3"
    return "idle", "#475569", "#e2e8f0"


def _runtime_matches_filter(bucket, selected_filter):
    if not selected_filter or selected_filter == "Tất cả":
        return True
    mapping = {
        "Đang quét": "scanning",
        "Đã phát hiện": "detected",
        "Ngoài khung giờ": "idle",
        "Tạm dừng": "paused",
    }
    return bucket == mapping.get(selected_filter)


def _format_channel_display(cid, title, prof):
    t = str(title or "").strip()
    p = str(prof or "").strip()
    cid_s = str(cid or "").strip()
    has_real_title = bool(t and t != cid_s)
    short_id = f"...{cid_s[-6:]}" if len(cid_s) > 8 else cid_s
    if p and has_real_title:
        return p, t
    if p and not has_real_title:
        return p, f"Chưa có tên · {short_id}"
    if has_real_title:
        return t, short_id
    return short_id or cid_s, "Chưa gắn profile"


def _configure_grid_specs(frame, specs, scaling=1.0):
    scale = float(scaling or 1.0)
    for col_idx, _title, minsize, weight, _sticky, _hanchor in specs:
        frame.grid_columnconfigure(col_idx, minsize=int(round(minsize * scale)), weight=weight)

# Cấu hình cột dùng chung cho cả header và từng dòng key (grid rigid alignment)
# (col_idx, header_text, minsize, weight, sticky, header_anchor)
_TABLE_COL_SPECS = (
    (0, "API Key (đầy đủ)", 280, 2, "w", "w"),
    (1, "Trạng thái", 102, 0, "ew", "center"),
    (2, "Reset / Thử lại", 124, 0, "ew", "center"),
    (3, "Dùng gần nhất", 78, 0, "ew", "center"),
    (4, "Lý do lỗi gần nhất", 140, 3, "w", "w"),
    (5, "Thao tác", 164, 0, "e", "center"),
)


def _short_err_text(msg, limit=56):
    text = " ".join(str(msg or "").split())
    if not text:
        return "—"
    return (text[: limit - 1] + "…") if len(text) > limit else text


def _format_short_key_error(msg, status="", limit=48):
    """Chuẩn hóa thông điệp lỗi key ngắn gọn bằng tiếng Việt và lọc lỗi kênh/caller."""
    text = " ".join(str(msg or "").split())
    if not text:
        return "—"
    low = text.lower()
    st = str(status or "").upper()

    is_invalid_key = (
        "keyinvalid" in low
        or "api_key_invalid" in low
        or "api key not valid" in low
        or "key not valid" in low
        or "[401 " in low
    )

    # Ẩn lỗi kênh/caller cũ còn sót trong config (vd: 404 playlistNotFound) khi key vẫn ACTIVE
    if st == "ACTIVE" and not is_invalid_key:
        if re.search(r"\[404\b", low) or "playlistnotfound" in low:
            return "—"
        if re.search(r"\[400\b", low) and "badrequest" in low:
            return "—"

    if "quotaexceeded" in low or "dailylimitexceeded" in low:
        return "Hết quota ngày"
    if "ratelimitexceeded" in low or "userratelimitexceeded" in low or "[429 " in low or re.search(r"\b429\b", low):
        return "Rate limit 429"
    if "accessnotconfigured" in low or "permission denied on the service" in low:
        return "API chưa bật / thiếu quyền"
    if "[403 forbidden]" in low:
        return "Bị từ chối quyền (403)"
    if is_invalid_key:
        return "Key không hợp lệ"
    m_5xx = re.search(r"\[(5\d\d)\b", text)
    if m_5xx:
        return f"Lỗi máy chủ Google {m_5xx.group(1)}"
    if "backenderror" in low or "backend error" in low:
        return "Lỗi máy chủ Google 5xx"
    if "[network]" in low or any(k in low for k in ("timed out", "timeout", "connection", "socket", "10054", "network down")):
        return "Lỗi mạng tạm thời"

    # Cắt phần JSON thô "{ \"error\": ..." nếu còn sót
    cleaned = re.split(r"\s*\{", text, maxsplit=1)[0].strip()
    if not cleaned:
        cleaned = text
    return _short_err_text(cleaned, limit=limit)


def _format_test_all_summary(summary):
    tot = int(summary.get("total") or 0)
    checked = int(summary.get("checked", tot))
    act = int(summary.get("active") or 0)
    q = int(summary.get("quota_exceeded") or 0)
    r = int(summary.get("rate_limited") or 0)
    inv = int(summary.get("invalid") or 0)
    dis = int(summary.get("disabled") or 0)
    net = int(summary.get("network_error") or 0)
    prefix = f"Đã dừng ({checked}/{tot} key):" if summary.get("cancelled") else f"Kiểm tra hoàn tất {tot} key:"
    stats = [f"✅ {act} hoạt động"]
    if q:
        stats.append(f"🟠 {q} hết quota")
    if r:
        stats.append(f"🟡 {r} tạm giới hạn")
    if inv:
        stats.append(f"🔴 {inv} key sai")
    if dis:
        stats.append(f"⛔ {dis} chưa bật API")
    if net:
        stats.append(f"🌐 {net} lỗi mạng")
    return f"{prefix} {' · '.join(stats)}"


def _configure_table_grid(frame, scaling=1.0):
    scale = float(scaling or 1.0)
    for col_idx, _title, minsize, weight, _sticky, _hanchor in _TABLE_COL_SPECS:
        frame.grid_columnconfigure(col_idx, minsize=int(round(minsize * scale)), weight=weight)


class BulkApiKeyModal(SafeCTkToplevel):
    """Hộp thoại nhập hàng loạt API Key vào pool."""

    def __init__(self, parent, on_success=None):
        super().__init__(parent)
        self.parent_view = parent
        self.title("📋 Nhập Hàng Loạt API Key")
        fit_and_center_dialog(self, 620, 590, parent=parent, min_w=500, min_h=450)
        self.transient(parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent)
        self.grab_set()

        self.on_success = on_success
        self._busy = False
        self._closed = False
        self._poll_timer = None
        self._last_text_sig = None

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=18, pady=16)

        ctk.CTkLabel(
            container,
            text="📋 Nhập Hàng Loạt YouTube API Key",
            font=("Arial", 16, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        ctk.CTkLabel(
            container,
            text=(
                "Dán danh sách API key vào khung bên dưới. Mỗi dòng một key, hoặc phân tách bằng dấu phẩy, chấm phẩy, khoảng trắng.\n"
                "Tự động loại bỏ chú thích (#, //), khoảng trắng thừa và lọc trùng lặp."
            ),
            font=("Arial", 12),
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
            justify="left",
            wraplength=560,
        ).pack(fill="x", pady=(0, 8))

        self.text_input = ctk.CTkTextbox(
            container,
            height=150,
            font=("Consolas", 12),
            fg_color="#ffffff",
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        self.text_input.pack(fill="both", expand=True, pady=(0, 6))
        self.text_input.bind("<KeyRelease>", lambda _e: self._update_count())
        self.text_input.bind("<<Paste>>", lambda _e: self.after(15, self._update_count))
        self.text_input.bind("<FocusIn>", lambda _e: self._update_count())

        self.count_lbl = ctk.CTkLabel(
            container,
            text="Đã phát hiện: 0 API Key",
            font=("Arial", 12, "bold"),
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        )
        self.count_lbl.pack(fill="x", pady=(0, 6))

        self.test_var = ctk.BooleanVar(value=False)
        self.test_chk = ctk.CTkCheckBox(
            container,
            text="Kiểm tra tính hợp lệ qua Google API trước khi thêm (khuyến nghị nếu ít key)",
            variable=self.test_var,
            font=("Arial", 12),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        self.test_chk.pack(anchor="w", pady=(0, 8))

        self.status_lbl = ctk.CTkLabel(
            container,
            text="",
            font=("Arial", 12),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
            justify="left",
            wraplength=560,
        )
        self.status_lbl.pack(fill="x", pady=(0, 4))

        self.progress_bar = ctk.CTkProgressBar(container, mode="determinate")
        self.progress_bar.set(0)

        self.detail_box = ctk.CTkTextbox(
            container,
            height=95,
            font=("Consolas", 11),
            fg_color="#f8fafc",
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        self.detail_box.configure(state="disabled")

        self.btn_row = ctk.CTkFrame(container, fg_color="transparent")
        self.btn_row.pack(fill="x", pady=(6, 0))

        self.btn_cancel = ctk.CTkButton(
            self.btn_row,
            text="Đóng",
            width=90,
            fg_color="#e2e8f0",
            hover_color="#cbd5e1",
            text_color=UIThemeTokens.TEXT_PRIMARY,
            command=self.destroy,
        )
        self.btn_cancel.pack(side="right", padx=(8, 0))

        self.btn_import = ctk.CTkButton(
            self.btn_row,
            text="Thêm vào Pool",
            width=140,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            text_color="#ffffff",
            command=self._start_import,
        )
        self.btn_import.pack(side="right")

        self._poll_input_changes()

    def _poll_input_changes(self):
        if self._closed:
            return
        try:
            if not self.winfo_exists():
                return
            raw = self.text_input.get("1.0", "end")
            if raw != self._last_text_sig:
                self._last_text_sig = raw
                self._update_count()
            self._poll_timer = self.after(300, self._poll_input_changes)
        except Exception:
            pass

    def destroy(self):
        self._closed = True
        if self._poll_timer:
            try:
                self.after_cancel(self._poll_timer)
            except Exception:
                pass
            self._poll_timer = None
        # Không tự ý mở khóa parent_view._busy khi luồng import nền còn đang ghi config
        super().destroy()

    def _update_count(self):
        from .core import parse_api_keys_text
        text = self.text_input.get("1.0", "end")
        self._last_text_sig = text
        keys = parse_api_keys_text(text)
        self.count_lbl.configure(text=f"Đã phát hiện: {len(keys)} API Key")
        return keys

    def _set_details(self, lines):
        if not lines:
            if self.detail_box.winfo_ismapped():
                self.detail_box.pack_forget()
            return
        if not self.detail_box.winfo_ismapped():
            self.detail_box.pack(fill="x", pady=(4, 6), before=self.btn_row)
        self.detail_box.configure(state="normal")
        self.detail_box.delete("1.0", "end")
        self.detail_box.insert("1.0", "\n".join(lines))
        self.detail_box.configure(state="disabled")

    def _start_import(self):
        if self._busy:
            return
        keys = self._update_count()
        if not keys:
            self.status_lbl.configure(
                text="⚠️ Vui lòng nhập hoặc dán ít nhất 1 API Key vào khung trên.",
                text_color="#dc2626",
            )
            return

        self._busy = True
        if hasattr(self.parent_view, "_bulk_import_running"):
            self.parent_view._bulk_import_running = True
        self.btn_import.configure(state="disabled")
        self.btn_cancel.configure(state="disabled")
        self.test_chk.configure(state="disabled")
        self._set_details([])

        if not self.progress_bar.winfo_ismapped():
            self.progress_bar.pack(fill="x", pady=(0, 6), before=self.btn_row)
        self.progress_bar.set(0)
        self.status_lbl.configure(
            text="Đang xử lý nạp API Key vào pool...",
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )

        test_before_add = bool(self.test_var.get())

        def progress_cb(cur, tot, k, ok, msg):
            def update_ui():
                if self._closed or not self.winfo_exists():
                    return
                frac = cur / max(tot, 1)
                self.progress_bar.set(frac)
                icon = "✅" if ok else "⚠️"
                self.status_lbl.configure(text=f"{icon} [{cur}/{tot}] {k}: {msg}")
            try:
                self.after(0, update_ui)
            except Exception:
                pass

        def worker():
            from .core import add_api_keys_bulk_to_pool
            try:
                res = add_api_keys_bulk_to_pool(
                    keys,
                    test_before_add=test_before_add,
                    progress_cb=progress_cb,
                )
            except Exception as exc:
                res = {"error": str(exc)}
            finally:
                if hasattr(self.parent_view, "_bulk_import_running"):
                    self.parent_view._bulk_import_running = False

            def on_finish():
                if self._closed or not self.winfo_exists():
                    return
                self._busy = False
                self.btn_cancel.configure(state="normal", text="Đóng")
                self.btn_import.configure(state="normal", text="Thêm tiếp")
                self.test_chk.configure(state="normal")
                self.progress_bar.set(1.0)

                if "error" in res:
                    self.status_lbl.configure(
                        text=f"❌ Lỗi khi nạp key: {res['error']}",
                        text_color="#dc2626",
                    )
                    return

                added = res.get("added", [])
                duplicate = res.get("duplicate", [])
                invalid = res.get("invalid", [])

                lines = [f"✅ Đã thêm thành công {len(added)} API Key vào pool."]
                if duplicate:
                    lines.append(f"• Bỏ qua {len(duplicate)} key đã có sẵn trong pool.")
                if invalid:
                    lines.append(f"• Có {len(invalid)} key bị lỗi hoặc không hoạt động.")

                self.status_lbl.configure(
                    text="\n".join(lines),
                    text_color="#15803d" if added else "#c2410c",
                )

                details = []
                for dk in duplicate:
                    details.append(f"[TRÙNG] {dk}")
                for item in invalid:
                    if isinstance(item, dict):
                        details.append(f"[LỖI] {item.get('key', '')} — {item.get('error', '')}")
                    else:
                        details.append(f"[LỖI] {item}")
                self._set_details(details)

                if added:
                    self.text_input.delete("1.0", "end")
                    self._update_count()

                if self.on_success:
                    try:
                        self.on_success(f"Đã thêm {len(added)} API Key mới (trùng {len(duplicate)}, lỗi {len(invalid)}).")
                    except Exception:
                        pass

            try:
                self.after(0, on_finish)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()


class ExportApiKeysModal(SafeCTkToplevel):
    """Hộp thoại xem trước, sao chép và xuất toàn bộ API Key từ pool (TXT/CSV)."""

    def __init__(self, parent, *, items, filtered_items=None, is_filtered=False):
        super().__init__(parent)
        self.title("📤 Xuất YouTube API Key")
        fit_and_center_dialog(self, 620, 470, parent=parent, min_w=500, min_h=380)
        self.transient(parent)
        try:
            self.grab_set()
        except Exception:
            pass

        self._items = list(items or [])
        self._filtered_items = list(filtered_items if filtered_items is not None else self._items)
        self._is_filtered = bool(is_filtered)
        self._active_items = [it for it in self._items if str(it.get("status") or "") == "ACTIVE"]

        from .core import get_api_pool_summary
        summary = get_api_pool_summary(self._items)
        bad_count = summary["invalid"] + summary["disabled"] + summary["other"]

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=16, pady=14)

        ctk.CTkLabel(
            container,
            text="📤 Xuất YouTube API Key",
            font=UIThemeTokens.FONT_TITLE,
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        ctk.CTkLabel(
            container,
            text=(
                f"Tổng: {summary['total']}  |  Hoạt động: {summary['active']}  |  "
                f"Hết quota: {summary['quota_exceeded']}  |  Tạm giới hạn: {summary['rate_limited']}  |  "
                f"Lỗi / Chưa bật: {bad_count}"
            ),
            font=UIThemeTokens.FONT_SUBTITLE,
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        opts_card = ctk.CTkFrame(
            container,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        opts_card.pack(fill="x", pady=(0, 8))

        # Phạm vi xuất
        scope_row = ctk.CTkFrame(opts_card, fg_color="transparent")
        scope_row.pack(fill="x", padx=12, pady=(8, 4))
        ctk.CTkLabel(
            scope_row,
            text="Phạm vi:",
            font=("Arial", 12, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            width=74,
            anchor="w",
        ).pack(side="left")

        self.scope_var = ctk.StringVar(value="all")
        self.rb_scope_all = ctk.CTkRadioButton(
            scope_row,
            text=f"Toàn bộ Pool ({len(self._items)})",
            variable=self.scope_var,
            value="all",
            command=self._refresh_preview,
        )
        self.rb_scope_all.pack(side="left", padx=(0, 12))

        self.rb_scope_active = ctk.CTkRadioButton(
            scope_row,
            text=f"Chỉ ACTIVE ({len(self._active_items)})",
            variable=self.scope_var,
            value="active",
            command=self._refresh_preview,
        )
        self.rb_scope_active.pack(side="left", padx=(0, 12))
        if not self._active_items:
            self.rb_scope_active.configure(state="disabled")

        self.rb_scope_filtered = ctk.CTkRadioButton(
            scope_row,
            text=f"Theo bộ lọc ({len(self._filtered_items)})",
            variable=self.scope_var,
            value="filtered",
            command=self._refresh_preview,
        )
        self.rb_scope_filtered.pack(side="left")
        if not self._is_filtered:
            self.rb_scope_filtered.configure(state="disabled")

        # Định dạng xuất
        fmt_row = ctk.CTkFrame(opts_card, fg_color="transparent")
        fmt_row.pack(fill="x", padx=12, pady=(2, 8))
        ctk.CTkLabel(
            fmt_row,
            text="Định dạng:",
            font=("Arial", 12, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            width=74,
            anchor="w",
        ).pack(side="left")

        self.fmt_var = ctk.StringVar(value="txt")
        self.rb_fmt_txt = ctk.CTkRadioButton(
            fmt_row,
            text="TXT (mỗi dòng 1 key — dán lại được ngay)",
            variable=self.fmt_var,
            value="txt",
            command=self._refresh_preview,
        )
        self.rb_fmt_txt.pack(side="left", padx=(0, 14))

        self.rb_fmt_csv = ctk.CTkRadioButton(
            fmt_row,
            text="CSV (kèm trạng thái, reset & lỗi)",
            variable=self.fmt_var,
            value="csv",
            command=self._refresh_preview,
        )
        self.rb_fmt_csv.pack(side="left")

        ctk.CTkLabel(
            container,
            text="Lưu ý: nội dung xuất chứa nguyên văn API Key để sao lưu / chuyển máy.",
            font=("Arial", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", pady=(0, 3))

        self.preview_box = ctk.CTkTextbox(container, font=("Consolas", 10), fg_color="#f8fafc")
        self.preview_box.pack(fill="both", expand=True, pady=(0, 8))

        self.status_var = ctk.StringVar(value="")
        self.status_lbl = ctk.CTkLabel(
            container,
            textvariable=self.status_var,
            font=("Arial", 11),
            text_color="#15803d",
            anchor="w",
        )
        self.status_lbl.pack(fill="x", pady=(0, 6))

        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Đóng",
            width=84,
            height=32,
            fg_color="#64748b",
            hover_color="#475569",
            command=self.destroy,
        ).pack(side="left")

        self.btn_save = ctk.CTkButton(
            btn_row,
            text="💾 Lưu file...",
            width=128,
            height=32,
            fg_color="#16a34a",
            hover_color="#15803d",
            command=self._save_file,
        )
        self.btn_save.pack(side="right", padx=(6, 0))

        self.btn_copy = ctk.CTkButton(
            btn_row,
            text="📋 Copy tất cả",
            width=128,
            height=32,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._copy_all,
        )
        self.btn_copy.pack(side="right")

        self._current_items = []
        self._current_text = ""
        self._refresh_preview()

    def _selected_items(self):
        scope = self.scope_var.get()
        if scope == "active":
            return list(self._active_items)
        if scope == "filtered":
            return list(self._filtered_items)
        return list(self._items)

    def _refresh_preview(self):
        from .core import format_api_keys_export

        selected = self._selected_items()
        fmt = self.fmt_var.get()
        self._current_items = selected
        self._current_text = format_api_keys_export(selected, fmt=fmt) if selected else ""

        self.preview_box.configure(state="normal")
        self.preview_box.delete("1.0", "end")
        if self._current_text:
            self.preview_box.insert("1.0", self._current_text)
        else:
            self.preview_box.insert("1.0", "(Không có API Key nào trong phạm vi đang chọn.)")
        self.preview_box.configure(state="disabled")

        state = "normal" if selected else "disabled"
        self.btn_copy.configure(state=state)
        self.btn_save.configure(state=state)

    def _copy_all(self):
        if not self._current_items or not self._current_text:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(self._current_text)
            self.update_idletasks()
            self.status_lbl.configure(text_color="#15803d")
            self.status_var.set(f"✅ Đã copy {len(self._current_items)} API Key vào clipboard ({self.fmt_var.get().upper()}).")
        except Exception as exc:
            self.status_lbl.configure(text_color="#b91c1c")
            self.status_var.set(f"❌ Không thể copy clipboard: {exc}")

    def _save_file(self):
        if not self._current_items or not self._current_text:
            return
        fmt = self.fmt_var.get()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_name = f"youtube_api_keys_{ts}.{fmt}"
        filetypes = (
            [("CSV files", "*.csv"), ("All files", "*.*")]
            if fmt == "csv"
            else [("Text files", "*.txt"), ("All files", "*.*")]
        )
        path = filedialog.asksaveasfilename(
            parent=self,
            initialfile=default_name,
            defaultextension=f".{fmt}",
            filetypes=filetypes,
        )
        if not path:
            return
        encoding = "utf-8-sig" if fmt == "csv" else "utf-8"
        try:
            with open(path, "w", encoding=encoding, newline="") as f:
                f.write(self._current_text)
        except OSError as exc:
            messagebox.showerror("Lỗi lưu file", f"Không thể ghi file:\n{exc}", parent=self)
            return
        self.status_lbl.configure(text_color="#15803d")
        self.status_var.set(f"✅ Đã lưu {len(self._current_items)} API Key tại: {path}")


class ApiPollingView(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, fg_color="transparent")
        from . import core

        self._results = queue.Queue()
        self._busy = False
        self._bulk_import_running = False
        self._testing_all = False
        self._cancel_test_event = None
        self._key_snapshot = None
        self._last_filter_sig = None
        self._runtime_snapshot = None
        self._runtime_filter_sig = None
        self._latest_items = []
        self._polling_saved_sig = None
        self._polling_stacked = None
        self._row_widgets = {}  # key -> {"countdown_lbl": ..., "target_ts": ..., "status": ...}
        self._timer = None
        self._destroyed = False

        # Hàng 1: Bộ chuyển tab canh trái + dải KPI pill canh phải (căn thẳng mép với subtab trên)
        self._top_bar = ctk.CTkFrame(self, fg_color="transparent")
        self._top_bar.pack(fill="x", padx=0, pady=(2, 6))

        self.tabs = ctk.CTkSegmentedButton(
            self._top_bar,
            values=[_TAB_POOL, _TAB_POLLING],
            command=self._switch_tab,
            height=30,
            font=("Arial", 12, "bold"),
            selected_color=UIThemeTokens.ACCENT_PRIMARY,
            selected_hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            unselected_color="#e2e8f0",
            unselected_hover_color="#cbd5e1",
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        self.tabs.pack(side="left")

        kpi_row = ctk.CTkFrame(self._top_bar, fg_color="transparent")
        kpi_row.pack(side="right")
        self.kpi_row = kpi_row
        self.kpi_labels = {}
        for k, title, fg, bg in (
            ("total", "Tổng: 0", UIThemeTokens.TEXT_PRIMARY, "#e2e8f0"),
            ("active", "● Hoạt động: 0", "#15803d", "#dcfce7"),
            ("quota_exceeded", "● Hết quota: 0", "#c2410c", "#ffedd5"),
            ("rate_limited", "● Tạm giới hạn: 0", "#a16207", "#fef9c3"),
            ("bad", "● Lỗi / Chưa bật: 0", "#b91c1c", "#fee2e2"),
        ):
            badge = ctk.CTkLabel(
                kpi_row,
                text=title,
                font=("Arial", 11, "bold"),
                text_color=fg,
                fg_color=bg,
                corner_radius=7,
                padx=9,
                pady=3,
            )
            badge.pack(side="left", padx=(6, 0))
            self.kpi_labels[k] = badge

        # Card trắng đồng bộ cho 2 tab
        self.tab_pool = ctk.CTkFrame(
            self,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=10,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        self.tab_polling = ctk.CTkFrame(
            self,
            fg_color=UIThemeTokens.BG_CARD,
            corner_radius=10,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )

        self._build_pool_tab(self.tab_pool)
        self._build_polling_tab(self.tab_polling, core.get_config()["predictive_polling"])

        self.tabs.set(_TAB_POOL)
        self._switch_tab(_TAB_POOL)

        self._update_estimate()
        self._refresh_keys()
        self._tick()
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _switch_tab(self, tab_name):
        if tab_name == _TAB_POLLING:
            self.tab_pool.pack_forget()
            if self.tab_polling.winfo_manager() != "pack":
                self.tab_polling.pack(fill="both", expand=True, padx=0, pady=(0, 2))
            if hasattr(self, "kpi_row"):
                self.kpi_row.pack_forget()
        else:
            self.tab_polling.pack_forget()
            if self.tab_pool.winfo_manager() != "pack":
                self.tab_pool.pack(fill="both", expand=True, padx=0, pady=(0, 2))
            if hasattr(self, "kpi_row") and self.kpi_row.winfo_manager() != "pack":
                self.kpi_row.pack(side="right")

    def _get_scaling(self):
        try:
            getter = getattr(self, "_get_widget_scaling", None)
            if callable(getter):
                return float(getter() or 1.0)
        except Exception:
            pass
        return 1.0

    def _scroll_keys_to_top(self):
        try:
            canvas = getattr(self.keys_frame, "_parent_canvas", None)
            if canvas is not None:
                canvas.yview_moveto(0.0)
        except Exception:
            pass

    def _build_pool_tab(self, parent):
        # Băng cảnh báo đỏ (chỉ hiện khi pool cạn key hoạt động)
        self.empty_warn_banner = ctk.CTkFrame(
            parent,
            fg_color="#fee2e2",
            corner_radius=8,
            border_width=1,
            border_color="#fca5a5",
        )
        self.empty_warn_lbl = ctk.CTkLabel(
            self.empty_warn_banner,
            text="⚠️ Pool đang không có API Key hoạt động — hệ thống chỉ dò video bằng WebSub / RSS.",
            font=("Arial", 12, "bold"),
            text_color="#991b1b",
            anchor="w",
        )
        self.empty_warn_lbl.pack(fill="x", padx=10, pady=4)

        # Hàng 2: Action Toolbar gọn (thêm nhanh 1 key + nhập hàng loạt + kiểm tra toàn bộ + xóa key lỗi)
        action_row = ctk.CTkFrame(parent, fg_color="transparent")
        action_row.pack(fill="x", padx=10, pady=(8, 4))
        self._action_row = action_row

        self.key_entry = ctk.CTkEntry(
            action_row,
            placeholder_text="Dán API Key YouTube để thêm vào pool",
            height=30,
        )
        self.key_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.key_entry.bind("<Return>", lambda _e: self._add_key())

        ctk.CTkButton(
            action_row,
            text="Thêm",
            width=72,
            height=30,
            command=self._add_key,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text="📋 Nhập hàng loạt",
            width=130,
            height=30,
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._open_bulk_dialog,
        ).pack(side="left", padx=(0, 6))

        self.btn_test_all = ctk.CTkButton(
            action_row,
            text="🔄 Kiểm tra toàn bộ",
            width=150,
            height=30,
            fg_color="#0284c7",
            hover_color="#0369a1",
            text_color="#ffffff",
            command=self._test_all_keys,
        )
        self.btn_test_all.pack(side="left", padx=(0, 6))

        self.btn_remove_bad = ctk.CTkButton(
            action_row,
            text="🧹 Xóa key lỗi",
            width=112,
            height=30,
            fg_color="#dc2626",
            hover_color="#b91c1c",
            text_color="#ffffff",
            command=self._remove_bad_keys,
        )
        self.btn_remove_bad.pack(side="left", padx=(0, 6))

        self.btn_export_keys = ctk.CTkButton(
            action_row,
            text="📤 Xuất key",
            width=102,
            height=30,
            fg_color="#475569",
            hover_color="#334155",
            text_color="#ffffff",
            command=self._open_export_dialog,
        )
        self.btn_export_keys.pack(side="left")

        # Hàng 3: Tiêu đề số lượng + Tìm kiếm + Lọc trạng thái (trái) + Phản hồi ngắn đổi màu (phải)
        filter_row = ctk.CTkFrame(parent, fg_color="transparent")
        filter_row.pack(fill="x", padx=10, pady=(2, 6))
        self._filter_row = filter_row

        self.pool_count_lbl = ctk.CTkLabel(
            filter_row,
            text="Danh sách (0 key):",
            font=("Arial", 12, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        )
        self.pool_count_lbl.pack(side="left", padx=(0, 8))

        self.search_var = ctk.StringVar(value="")
        self.search_entry = ctk.CTkEntry(
            filter_row,
            textvariable=self.search_var,
            placeholder_text="🔎 Tìm theo chuỗi hoặc đuôi key…",
            width=215,
            height=28,
        )
        self.search_entry.pack(side="left", padx=(0, 6))
        self.search_var.trace_add("write", lambda *_: self._refresh_keys(force=True))

        self.filter_var = ctk.StringVar(value="Tất cả")
        self.filter_menu = ctk.CTkOptionMenu(
            filter_row,
            variable=self.filter_var,
            values=list(_FILTER_OPTIONS),
            width=142,
            height=28,
            command=lambda _v: self._refresh_keys(force=True),
        )
        self.filter_menu.pack(side="left")

        self.feedback = ctk.StringVar(value="")
        self.feedback_lbl = ctk.CTkLabel(
            filter_row,
            textvariable=self.feedback,
            justify="right",
            anchor="e",
            font=("Arial", 12),
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        self.feedback_lbl.pack(side="right", fill="x", expand=True, padx=(10, 2))

        self.test_progress_bar = ctk.CTkProgressBar(parent, mode="determinate", height=7)
        self.test_progress_bar.set(0)

        # Header cột bảng key dùng grid() dùng chung _TABLE_COL_SPECS, chừa chỗ scrollbar bên phải
        header = ctk.CTkFrame(parent, fg_color="#e2e8f0", corner_radius=6)
        header.pack(fill="x", padx=(10, 26), pady=(0, 2))
        self._keys_header = header
        _configure_table_grid(header, self._get_scaling())
        for col_idx, text, _minsize, _weight, sticky, hanchor in _TABLE_COL_SPECS:
            padx = (8, 4) if col_idx == 0 else (4, 6) if col_idx == 5 else 4
            ctk.CTkLabel(
                header,
                text=text,
                font=("Arial", 11, "bold"),
                text_color=UIThemeTokens.TEXT_PRIMARY,
                anchor=hanchor,
            ).grid(row=0, column=col_idx, sticky=sticky, padx=padx, pady=6)

        # Danh sách key cuộn riêng (giữ nguyên tên self.keys_frame để tương thích test)
        self.keys_frame = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        self.keys_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    def _build_polling_tab(self, parent, cfg):
        self._polling_body = ctk.CTkFrame(parent, fg_color="transparent")
        self._polling_body.pack(fill="both", expand=True, padx=10, pady=10)

        # Cột trái: Thông số quét + Ước tính hạn mức (gọn, nền trắng viền nhẹ)
        self._polling_left = ctk.CTkFrame(self._polling_body, fg_color="transparent")
        self._polling_right = ctk.CTkFrame(
            self._polling_body,
            fg_color="#f8fafc",
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )

        # --- Card 1: Thông số quét dự đoán ---
        cfg_card = ctk.CTkFrame(
            self._polling_left,
            fg_color="#f8fafc",
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        cfg_card.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(
            cfg_card,
            text="Thông số quét dự đoán",
            font=("Arial", 15, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 2))
        ctk.CTkLabel(
            cfg_card,
            text=(
                "Tăng tần suất kiểm tra quanh giờ đăng dự kiến. "
                "Tự ngừng quét kênh đó trong phần còn lại của khung ngay khi thấy video mới."
            ),
            wraplength=420,
            justify="left",
            anchor="w",
            font=("Arial", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(fill="x", padx=14, pady=(0, 10))

        # 3 Preset nhanh
        preset_row = ctk.CTkFrame(cfg_card, fg_color="transparent")
        preset_row.pack(fill="x", padx=14, pady=(0, 8))
        ctk.CTkLabel(
            preset_row,
            text="Chọn nhanh:",
            font=("Arial", 11, "bold"),
            text_color=UIThemeTokens.TEXT_MUTED,
        ).pack(side="left", padx=(0, 6))
        self._preset_buttons = {}
        for p_label, p_val in _POLLING_PRESETS:
            btn = ctk.CTkButton(
                preset_row,
                text=p_label,
                width=102,
                height=26,
                font=("Arial", 11, "bold"),
                fg_color="#e2e8f0",
                hover_color="#cbd5e1",
                text_color=UIThemeTokens.TEXT_PRIMARY,
                command=lambda v=p_val: self._apply_polling_preset(v),
            )
            btn.pack(side="left", padx=(0, 5))
            self._preset_buttons[p_val] = btn

        self.fields = {}
        for key, label, unit in (
            ("poll_interval_seconds", "Khoảng cách giữa mỗi lần quét", "giây"),
            ("window_before_minutes", "Bắt đầu trước giờ dự kiến", "phút"),
            ("window_after_minutes", "Kết thúc sau giờ dự kiến", "phút"),
        ):
            row = ctk.CTkFrame(
                cfg_card,
                fg_color="#ffffff",
                corner_radius=6,
                border_width=1,
                border_color=UIThemeTokens.BORDER_LIGHT,
            )
            row.pack(fill="x", padx=14, pady=3)
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                row,
                text=label,
                anchor="w",
                font=("Arial", 12),
                text_color=UIThemeTokens.TEXT_PRIMARY,
            ).grid(row=0, column=0, sticky="w", padx=(10, 8), pady=6)
            var = ctk.StringVar(value=str(cfg[key]))
            self.fields[key] = var
            ctk.CTkEntry(
                row,
                textvariable=var,
                width=86,
                height=28,
                justify="right",
                font=("Consolas", 12),
                fg_color="#f8fafc",
                border_color=UIThemeTokens.BORDER_LIGHT,
            ).grid(row=0, column=1, padx=(0, 6), pady=5)
            ctk.CTkLabel(
                row,
                text=unit,
                width=38,
                anchor="w",
                font=("Arial", 12),
                text_color=UIThemeTokens.TEXT_MUTED,
            ).grid(row=0, column=2, padx=(0, 10), pady=6)
            var.trace_add("write", self._update_estimate)

        self.stop_var = ctk.BooleanVar(value=cfg["stop_after_detection"])
        self.stop_var.trace_add("write", lambda *_: self._refresh_save_dirty_state())
        ctk.CTkCheckBox(
            cfg_card,
            text="Ngừng quét khi đã phát hiện video mới",
            variable=self.stop_var,
            font=("Arial", 12),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 8))

        btn_row = ctk.CTkFrame(cfg_card, fg_color="transparent")
        btn_row.pack(fill="x", padx=14, pady=(0, 12))
        self.btn_save_polling = ctk.CTkButton(
            btn_row,
            text="Lưu cài đặt",
            width=124,
            height=32,
            font=("Arial", 12, "bold"),
            fg_color=UIThemeTokens.ACCENT_PRIMARY,
            hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            command=self._save,
        )
        self.btn_save_polling.pack(side="left")
        self.polling_feedback = ctk.StringVar(value="")
        self.polling_feedback_lbl = ctk.CTkLabel(
            btn_row,
            textvariable=self.polling_feedback,
            font=("Arial", 12),
            anchor="w",
            text_color=UIThemeTokens.TEXT_MUTED,
        )
        self.polling_feedback_lbl.pack(side="left", fill="x", expand=True, padx=(10, 0))

        # --- Card 2: Ước tính số lượt gọi API ---
        est_card = ctk.CTkFrame(
            self._polling_left,
            fg_color="#f8fafc",
            corner_radius=8,
            border_width=1,
            border_color=UIThemeTokens.BORDER_LIGHT,
        )
        est_card.pack(fill="x")

        ctk.CTkLabel(
            est_card,
            text="Ước tính số lượt gọi API",
            font=("Arial", 15, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 8))

        kpi_grid = ctk.CTkFrame(est_card, fg_color="transparent")
        kpi_grid.pack(fill="x", padx=14, pady=(0, 8))
        self._est_kpi_values = {}
        self._est_kpi_cards = {}
        for idx, (k, caption) in enumerate(
            (
                ("requests", "Lượt tối đa / khung"),
                ("duration", "Thời lượng khung"),
                ("interval", "Chu kỳ quét"),
            )
        ):
            kpi_grid.grid_columnconfigure(idx, weight=1, uniform="est_kpi")
            box = ctk.CTkFrame(
                kpi_grid,
                fg_color="#ffffff",
                corner_radius=8,
                border_width=1,
                border_color=UIThemeTokens.BORDER_LIGHT,
            )
            box.grid(row=0, column=idx, sticky="ew", padx=(0, 6) if idx < 2 else (0, 0))
            val_lbl = ctk.CTkLabel(
                box,
                text="—",
                font=("Arial", 16, "bold"),
                text_color=UIThemeTokens.TEXT_PRIMARY,
            )
            val_lbl.pack(padx=8, pady=(8, 1))
            ctk.CTkLabel(
                box,
                text=caption,
                font=("Arial", 11),
                text_color=UIThemeTokens.TEXT_MUTED,
            ).pack(padx=8, pady=(0, 8))
            self._est_kpi_values[k] = val_lbl
            self._est_kpi_cards[k] = box

        self._est_warn_banner = ctk.CTkFrame(
            est_card,
            fg_color="#fff7ed",
            corner_radius=6,
            border_width=1,
            border_color="#fdba74",
        )
        self._est_warn_lbl = ctk.CTkLabel(
            self._est_warn_banner,
            text="",
            font=("Arial", 11, "bold"),
            text_color="#c2410c",
            wraplength=390,
            justify="left",
            anchor="w",
        )
        self._est_warn_lbl.pack(fill="x", padx=10, pady=6)

        self._est_pool_lbl = ctk.CTkLabel(
            est_card,
            text="",
            font=("Arial", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
            wraplength=415,
            justify="left",
            anchor="w",
        )
        self._est_pool_lbl.pack(fill="x", padx=14, pady=(2, 4))

        ctk.CTkLabel(
            est_card,
            text="Ước tính tối đa cho một kênh trong một khung trước khi ngừng quét sớm. Khung thủ công giữ giờ đã nhập.",
            wraplength=415,
            justify="left",
            anchor="w",
            font=("Arial", 11),
            text_color="#64748b",
        ).pack(fill="x", padx=14, pady=(0, 12))

        self.estimate = ctk.StringVar()

        # --- Cột phải: Bảng Trạng thái quét từng kênh (cuộn độc lập) ---
        rt_top = ctk.CTkFrame(self._polling_right, fg_color="transparent")
        rt_top.pack(fill="x", padx=12, pady=(10, 6))
        ctk.CTkLabel(
            rt_top,
            text="Trạng thái quét từng kênh",
            font=("Arial", 15, "bold"),
            text_color=UIThemeTokens.TEXT_PRIMARY,
        ).pack(side="left")

        self._rt_kpi_labels = {}
        for k, text, fg, bg in (
            ("idle", "Ngoài khung: 0", "#475569", "#e2e8f0"),
            ("detected", "Đã phát hiện: 0", "#0369a1", "#e0f2fe"),
            ("scanning", "Đang quét: 0", "#15803d", "#dcfce7"),
        ):
            lbl = ctk.CTkLabel(
                rt_top,
                text=text,
                font=("Arial", 11, "bold"),
                text_color=fg,
                fg_color=bg,
                corner_radius=6,
                padx=8,
                pady=2,
            )
            lbl.pack(side="right", padx=(5, 0))
            self._rt_kpi_labels[k] = lbl

        rt_filter = ctk.CTkFrame(self._polling_right, fg_color="transparent")
        rt_filter.pack(fill="x", padx=12, pady=(0, 6))
        self.runtime_search_var = ctk.StringVar(value="")
        self.runtime_search_entry = ctk.CTkEntry(
            rt_filter,
            textvariable=self.runtime_search_var,
            placeholder_text="Tìm theo profile hoặc tên kênh…",
            width=230,
            height=28,
        )
        self.runtime_search_entry.pack(side="left", padx=(0, 6))
        self.runtime_search_var.trace_add("write", lambda *_: self._refresh_runtime_table(force=True))

        self.runtime_filter_var = ctk.StringVar(value="Tất cả")
        self.runtime_filter_menu = ctk.CTkOptionMenu(
            rt_filter,
            variable=self.runtime_filter_var,
            values=list(_RUNTIME_FILTER_OPTIONS),
            width=145,
            height=28,
            command=lambda _v: self._refresh_runtime_table(force=True),
        )
        self.runtime_filter_menu.pack(side="left")

        self._rt_count_lbl = ctk.CTkLabel(
            rt_filter,
            text="",
            font=("Arial", 11),
            text_color=UIThemeTokens.TEXT_MUTED,
            anchor="e",
        )
        self._rt_count_lbl.pack(side="right")

        rt_header = ctk.CTkFrame(self._polling_right, fg_color="#e2e8f0", corner_radius=6)
        rt_header.pack(fill="x", padx=(12, 26), pady=(0, 2))
        self._runtime_header = rt_header
        _configure_grid_specs(rt_header, _RUNTIME_COL_SPECS, self._get_scaling())
        for col_idx, text, _minsize, _weight, sticky, hanchor in _RUNTIME_COL_SPECS:
            padx = (8, 4) if col_idx == 0 else (4, 8) if col_idx == 2 else 4
            ctk.CTkLabel(
                rt_header,
                text=text,
                font=("Arial", 11, "bold"),
                text_color=UIThemeTokens.TEXT_PRIMARY,
                anchor=hanchor,
            ).grid(row=0, column=col_idx, sticky=sticky, padx=padx, pady=6)

        self.runtime_frame = ctk.CTkScrollableFrame(self._polling_right, fg_color="transparent")
        self.runtime_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.runtime = ctk.StringVar(value="Đang chờ")

        self._polling_saved_sig = self._current_polling_sig()
        self._apply_polling_layout(stacked=False)
        self.tab_polling.bind("<Configure>", self._on_polling_resize, add="+")
        self._refresh_runtime_table(force=True)

    def _apply_polling_layout(self, stacked):
        stacked = bool(stacked)
        if self._polling_stacked is stacked:
            return
        self._polling_stacked = stacked
        self._polling_left.grid_forget()
        self._polling_right.grid_forget()
        scaling = self._get_scaling()
        if stacked:
            self._polling_body.grid_columnconfigure(0, minsize=0, weight=1)
            self._polling_body.grid_columnconfigure(1, minsize=0, weight=0)
            self._polling_body.grid_rowconfigure(0, weight=0)
            self._polling_body.grid_rowconfigure(1, weight=1)
            self._polling_left.grid(row=0, column=0, sticky="ew", padx=0, pady=(0, 10))
            self._polling_right.grid(row=1, column=0, sticky="nsew", padx=0, pady=0)
        else:
            self._polling_body.grid_columnconfigure(0, minsize=int(round(450 * scaling)), weight=0)
            self._polling_body.grid_columnconfigure(1, minsize=int(round(440 * scaling)), weight=1)
            self._polling_body.grid_rowconfigure(0, weight=1)
            self._polling_body.grid_rowconfigure(1, weight=0)
            self._polling_left.grid(row=0, column=0, sticky="new", padx=(0, 12), pady=0)
            self._polling_right.grid(row=0, column=1, sticky="nsew", padx=0, pady=0)

    def _on_polling_resize(self, event=None):
        if self._destroyed or not hasattr(self, "_polling_body"):
            return
        try:
            w = int(event.width) if event is not None else int(self.tab_polling.winfo_width())
            if w <= 10:
                return
            self._apply_polling_layout(stacked=(w < 1020))
        except Exception:
            pass

    def _current_polling_sig(self):
        if not hasattr(self, "fields") or not hasattr(self, "stop_var"):
            return None
        return (
            self.fields["poll_interval_seconds"].get().strip().replace(",", "."),
            self.fields["window_before_minutes"].get().strip().replace(",", "."),
            self.fields["window_after_minutes"].get().strip().replace(",", "."),
            bool(self.stop_var.get()),
        )

    def _refresh_save_dirty_state(self):
        if not hasattr(self, "btn_save_polling"):
            return
        dirty = self._polling_saved_sig is not None and self._current_polling_sig() != self._polling_saved_sig
        if dirty:
            self.btn_save_polling.configure(
                text="Lưu thay đổi *",
                fg_color="#d97706",
                hover_color="#b45309",
            )
        else:
            self.btn_save_polling.configure(
                text="Lưu cài đặt",
                fg_color=UIThemeTokens.ACCENT_PRIMARY,
                hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER,
            )

    def _apply_polling_preset(self, interval_str):
        if "poll_interval_seconds" in self.fields:
            self.fields["poll_interval_seconds"].set(str(interval_str))

    def _refresh_preset_highlights(self, interval_val):
        if not hasattr(self, "_preset_buttons"):
            return
        for p_val, btn in self._preset_buttons.items():
            active = interval_val is not None and abs(float(interval_val) - float(p_val)) < 1e-6
            btn.configure(
                fg_color=UIThemeTokens.ACCENT_PRIMARY if active else "#e2e8f0",
                hover_color=UIThemeTokens.ACCENT_PRIMARY_HOVER if active else "#cbd5e1",
                text_color="#ffffff" if active else UIThemeTokens.TEXT_PRIMARY,
            )

    def _set_feedback(self, message, level="info"):
        self.feedback.set(str(message or ""))
        if hasattr(self, "feedback_lbl"):
            self.feedback_lbl.configure(text_color=_FEEDBACK_COLORS.get(level, UIThemeTokens.TEXT_MUTED))

    def _values(self):
        return normalize_settings(
            {**{k: v.get().replace(",", ".") for k, v in self.fields.items()}, "stop_after_detection": self.stop_var.get()},
            strict=True,
        )

    def _update_estimate_pool_context(self):
        if not hasattr(self, "_est_pool_lbl"):
            return
        try:
            active_keys = sum(1 for it in (self._latest_items or []) if it.get("status") == "ACTIVE")
            est_units = active_keys * 10000
            ch_count = len(self._get_runtime_rows())
            if active_keys > 0:
                self._est_pool_lbl.configure(
                    text=(
                        f"Pool hiện có {active_keys} key hoạt động (~{format_number(est_units)} units/ngày) · "
                        f"đang theo dõi {ch_count} kênh."
                    ),
                    text_color=UIThemeTokens.TEXT_MUTED,
                )
            else:
                self._est_pool_lbl.configure(
                    text=f"Pool hiện chưa có key hoạt động · đang theo dõi {ch_count} kênh (chỉ chạy WebSub / RSS).",
                    text_color="#b91c1c",
                )
        except Exception:
            pass

    def _update_estimate(self, *_):
        if not hasattr(self, "estimate"):
            return
        try:
            cfg = self._values()
            count = estimate_requests(cfg)
            dur_min = cfg["window_before_minutes"] + cfg["window_after_minutes"]
            interval = cfg["poll_interval_seconds"]
            text = (
                f"Tối đa mỗi khung: {format_number(count)} lượt\n"
                f"Thời lượng khung: {format_number(dur_min)} phút\n"
                f"Khoảng cách mỗi lần: {format_number(interval)} giây"
            )
            if count > 1200:
                text += "\n⚠️ Cấu hình này có thể sử dụng nhiều hạn mức API."
            self.estimate.set(text)
            self._refresh_preset_highlights(interval)

            if hasattr(self, "_est_kpi_values"):
                req_color = "#c2410c" if count > 1200 else "#15803d"
                self._est_kpi_values["requests"].configure(text=format_number(count), text_color=req_color)
                self._est_kpi_values["duration"].configure(text=f"{format_number(dur_min)} phút", text_color=UIThemeTokens.TEXT_PRIMARY)
                self._est_kpi_values["interval"].configure(text=f"{format_number(interval)} giây", text_color=UIThemeTokens.TEXT_PRIMARY)
            if hasattr(self, "_est_warn_banner"):
                if count > 1200:
                    self._est_warn_banner.configure(fg_color="#fff7ed", border_color="#fdba74")
                    self._est_warn_lbl.configure(
                        text=f"Cảnh báo: {format_number(count)} lượt/khung có thể tiêu tốn nhanh hạn mức API nếu nhiều kênh trùng giờ.",
                        text_color="#c2410c",
                    )
                    if self._est_warn_banner.winfo_manager() != "pack":
                        self._est_warn_banner.pack(fill="x", padx=14, pady=(0, 6), before=self._est_pool_lbl)
                else:
                    self._est_warn_banner.pack_forget()
            self._update_estimate_pool_context()
        except ValueError as exc:
            self.estimate.set(str(exc))
            self._refresh_preset_highlights(None)
            if hasattr(self, "_est_kpi_values"):
                self._est_kpi_values["requests"].configure(text="—", text_color="#b91c1c")
                self._est_kpi_values["duration"].configure(text="—", text_color=UIThemeTokens.TEXT_MUTED)
                self._est_kpi_values["interval"].configure(text="—", text_color=UIThemeTokens.TEXT_MUTED)
            if hasattr(self, "_est_warn_banner"):
                self._est_warn_banner.configure(fg_color="#fef2f2", border_color="#fca5a5")
                self._est_warn_lbl.configure(text=str(exc), text_color="#b91c1c")
                if self._est_warn_banner.winfo_manager() != "pack":
                    self._est_warn_banner.pack(fill="x", padx=14, pady=(0, 6), before=self._est_pool_lbl)
        self._refresh_save_dirty_state()

    def _save(self):
        from .core import set_predictive_polling
        try:
            set_predictive_polling(self._values())
            self._polling_saved_sig = self._current_polling_sig()
            self._refresh_save_dirty_state()
            msg = "✅ Đã lưu cài đặt quét video."
            self._set_feedback(msg, "success")
            if hasattr(self, "polling_feedback"):
                self.polling_feedback.set(msg)
                self.polling_feedback_lbl.configure(text_color="#15803d")
        except ValueError as exc:
            self._set_feedback(str(exc), "error")
            if hasattr(self, "polling_feedback"):
                self.polling_feedback.set(f"❌ {exc}")
                self.polling_feedback_lbl.configure(text_color="#b91c1c")
        except OSError:
            msg = "Không thể lưu cài đặt. Vui lòng kiểm tra quyền ghi tệp."
            self._set_feedback(msg, "error")
            if hasattr(self, "polling_feedback"):
                self.polling_feedback.set(f"❌ {msg}")
                self.polling_feedback_lbl.configure(text_color="#b91c1c")

    def _run_key_action(self, action, success, *, refresh_after=True):
        if self._busy or self._bulk_import_running:
            self._set_feedback("⏳ Đang thực thi thao tác khác, vui lòng đợi…", "warning")
            return
        self._busy = True
        self._set_feedback("Đang xử lý…", "info")

        def worker():
            try:
                result = action()
                if isinstance(result, tuple):
                    ok = bool(result[0])
                    detail = str(result[1] or "").strip()
                else:
                    ok = bool(result)
                    detail = ""
                if ok:
                    msg = f"✅ {success}" if not detail else f"✅ {success} ({detail})"
                    level = "success"
                else:
                    msg = f"⚠️ {detail}" if detail else "⚠️ Thao tác chưa thành công. Vui lòng kiểm tra API Key, hạn mức và kết nối mạng."
                    level = "warning"
                self._results.put((msg, level, refresh_after))
            except Exception as exc:
                self._results.put((f"❌ Không thể thực hiện thao tác: {exc}", "error", refresh_after))

        threading.Thread(target=worker, daemon=True).start()

    def _add_key(self):
        from .core import add_api_key_to_pool
        key = self.key_entry.get().strip()
        if not key:
            self._set_feedback("⚠️ Vui lòng nhập API Key.", "warning")
            return
        if self._busy or self._bulk_import_running:
            self._set_feedback("⏳ Đang xử lý thao tác khác, vui lòng đợi…", "warning")
            return
        self.key_entry.delete(0, "end")
        self._run_key_action(lambda: add_api_key_to_pool(key), "Đã thêm API Key.")

    def _copy_key(self, key):
        try:
            top = self.winfo_toplevel()
            top.clipboard_clear()
            top.clipboard_append(str(key))
            self._set_feedback(f"📋 Đã copy API Key ({str(key)[-6:] if len(str(key)) > 6 else key}).", "info")
        except Exception as exc:
            self._set_feedback(f"❌ Không thể copy key: {exc}", "error")

    def _confirm_and_remove_key(self, key):
        from .core import remove_api_key_from_pool
        ok = messagebox.askyesno(
            "Xác nhận xóa API Key",
            f"Bạn có chắc muốn xóa API Key này khỏi pool?\n\n{key}",
            parent=self.winfo_toplevel(),
        )
        if not ok:
            return
        self._run_key_action(lambda: remove_api_key_from_pool(key), "Đã xóa API Key khỏi pool.")

    def _remove_bad_keys(self):
        from .core import get_api_keys_pool_status, remove_api_keys_bulk_from_pool
        items = get_api_keys_pool_status()
        bad_keys = [it["key"] for it in items if it.get("status") in ("INVALID", "DISABLED")]
        if not bad_keys:
            self._set_feedback("ℹ️ Hiện không có key nào ở trạng thái Không hợp lệ / Chưa bật API.", "info")
            return
        ok = messagebox.askyesno(
            "Xác nhận xóa hàng loạt key lỗi",
            f"Sẽ xóa {len(bad_keys)} API Key đang ở trạng thái Không hợp lệ hoặc API chưa được bật.\n\nBạn có chắc chắn muốn tiếp tục?",
            parent=self.winfo_toplevel(),
        )
        if not ok:
            return
        self._run_key_action(
            lambda: (remove_api_keys_bulk_from_pool(bad_keys) > 0, f"{len(bad_keys)} key"),
            "Đã xóa hàng loạt key lỗi.",
        )

    def _test_single_key(self, key):
        from .core import test_api_key_in_pool
        self._run_key_action(lambda: test_api_key_in_pool(key), "Key hoạt động tốt.")

    def _open_bulk_dialog(self):
        def on_done(msg):
            self._set_feedback(f"✅ {msg}", "success")
            self._key_snapshot = None
            self._refresh_keys(force=True)
        BulkApiKeyModal(self, on_success=on_done)

    def _open_export_dialog(self):
        from .core import get_api_keys_pool_status
        items = get_api_keys_pool_status()
        if not items:
            self._set_feedback("ℹ️ Pool chưa có API Key nào để xuất.", "info")
            return
        search_q = self.search_var.get().strip().lower() if hasattr(self, "search_var") else ""
        selected_filter = self.filter_var.get() if hasattr(self, "filter_var") else "Tất cả"
        is_filtered = bool(search_q) or (selected_filter != "Tất cả")
        filtered = [
            it for it in items
            if _status_matches_filter(it.get("status", ""), selected_filter)
            and (not search_q or search_q in str(it.get("key") or "").lower())
        ]
        ExportApiKeysModal(
            self,
            items=items,
            filtered_items=filtered,
            is_filtered=is_filtered,
        )

    def _update_kpi_badges(self, items):
        from .core import get_api_pool_summary
        summary = get_api_pool_summary(items)
        bad_count = summary["invalid"] + summary["disabled"] + summary["other"]
        if hasattr(self, "kpi_labels"):
            self.kpi_labels["total"].configure(text=f"Tổng: {summary['total']}")
            self.kpi_labels["active"].configure(text=f"● Hoạt động: {summary['active']}")
            self.kpi_labels["quota_exceeded"].configure(text=f"● Hết quota: {summary['quota_exceeded']}")
            self.kpi_labels["rate_limited"].configure(text=f"● Tạm giới hạn: {summary['rate_limited']}")
            self.kpi_labels["bad"].configure(text=f"● Lỗi / Chưa bật: {bad_count}")
        if hasattr(self, "empty_warn_banner"):
            if summary["active"] == 0:
                if summary["total"] == 0:
                    self.empty_warn_lbl.configure(
                        text="⚠️ Pool chưa có API Key nào — hệ thống đang chạy hoàn toàn bằng WebSub / RSS."
                    )
                else:
                    reset_txt = f" (reset sớm nhất: {format_countdown(summary['next_reset_at'])})" if summary["next_reset_at"] else ""
                    self.empty_warn_lbl.configure(
                        text=f"⚠️ Pool đang cạn key hoạt động (0/{summary['total']}){reset_txt} — hệ thống chỉ dò bằng WebSub / RSS."
                    )
                if self.empty_warn_banner.winfo_manager() != "pack":
                    self.empty_warn_banner.pack(fill="x", padx=10, pady=(8, 0), before=self._action_row)
            else:
                self.empty_warn_banner.pack_forget()

    def _refresh_countdowns_in_place(self):
        now = time.time()
        by_key = {str(it.get("key") or ""): it for it in (self._latest_items or [])}
        for key, meta in list(self._row_widgets.items()):
            lbl = meta.get("countdown_lbl")
            ts = float(meta.get("target_ts") or 0.0)
            if lbl is not None and ts:
                try:
                    if lbl.winfo_exists():
                        lbl.configure(text=format_countdown(ts, now))
                except Exception:
                    pass
            used_lbl = meta.get("last_used_lbl")
            it = by_key.get(key)
            if used_lbl is not None and it is not None:
                try:
                    if used_lbl.winfo_exists():
                        used_lbl.configure(text=format_last_used(it.get("last_used_at") or 0.0))
                except Exception:
                    pass

    def _refresh_keys(self, force=False):
        if self._destroyed:
            return
        from .core import get_api_keys_pool_status
        items = get_api_keys_pool_status()
        self._latest_items = items
        self._update_kpi_badges(items)

        search_q = self.search_var.get().strip().lower() if hasattr(self, "search_var") else ""
        selected_filter = self.filter_var.get() if hasattr(self, "filter_var") else "Tất cả"

        filtered = [
            it for it in items
            if _status_matches_filter(it.get("status", ""), selected_filter)
            and (not search_q or search_q in str(it.get("key") or "").lower())
        ]

        if hasattr(self, "pool_count_lbl"):
            if len(filtered) == len(items):
                self.pool_count_lbl.configure(text=f"Danh sách ({len(items)} key):")
            else:
                self.pool_count_lbl.configure(text=f"Hiển thị {len(filtered)}/{len(items)} key:")

        filter_sig = (search_q, selected_filter)
        should_scroll_top = self._last_filter_sig is None or filter_sig != self._last_filter_sig
        self._last_filter_sig = filter_sig

        view_sig = (
            search_q,
            selected_filter,
            tuple(
                (
                    item.get("key", ""),
                    item.get("status", ""),
                    item.get("quota_resets_at", 0) if item.get("status") == "QUOTA_EXCEEDED" else 0,
                    item.get("retry_after", 0) if item.get("status") == "RATE_LIMITED" else 0,
                    int(item.get("consecutive_errors") or 0),
                    str(item.get("last_error_message") or ""),
                )
                for item in filtered
            ),
        )
        if not force and view_sig == self._key_snapshot:
            self._refresh_countdowns_in_place()
            return
        self._key_snapshot = view_sig
        self._row_widgets = {}

        for widget in self.keys_frame.winfo_children():
            widget.destroy()

        if not items:
            ctk.CTkLabel(
                self.keys_frame,
                text="Chưa có API Key nào trong pool. Hãy thêm 1 key hoặc bấm 'Nhập hàng loạt'.",
                text_color=UIThemeTokens.TEXT_MUTED,
            ).pack(pady=16)
            return
        if not filtered:
            ctk.CTkLabel(
                self.keys_frame,
                text="Không tìm thấy API Key khớp với bộ lọc hiện tại.",
                text_color=UIThemeTokens.TEXT_MUTED,
            ).pack(pady=16)
            return

        now = time.time()
        scaling = self._get_scaling()
        for row_idx, item in enumerate(filtered):
            key = str(item.get("key") or "")
            status = str(item.get("status") or "")
            fg_col, bg_col = _STATUS_COLORS.get(status, ("#334155", "#e2e8f0"))
            stamp = (
                float(item.get("quota_resets_at") or 0.0)
                if status == "QUOTA_EXCEEDED"
                else float(item.get("retry_after") or 0.0)
                if status == "RATE_LIMITED"
                else 0.0
            )
            row = ctk.CTkFrame(
                self.keys_frame,
                fg_color="#ffffff",
                border_width=1,
                border_color=UIThemeTokens.BORDER_LIGHT,
                corner_radius=6,
            )
            row.pack(fill="x", padx=2, pady=(4, 2) if row_idx == 0 else 2)
            _configure_table_grid(row, scaling)

            # Cột 0: API Key đầy đủ (không che theo yêu cầu nội bộ)
            ctk.CTkLabel(
                row,
                text=key,
                font=("Consolas", 11),
                text_color=UIThemeTokens.TEXT_PRIMARY,
                anchor="w",
            ).grid(row=0, column=0, sticky="w", padx=(8, 4), pady=4)

            # Cột 1: Badge trạng thái màu (độ rộng đồng nhất giữa mọi dòng)
            status_text = KEY_STATUS_LABELS.get(status, status or "Chưa xác định")
            ctk.CTkLabel(
                row,
                text=status_text,
                font=("Arial", 11, "bold"),
                text_color=fg_col,
                fg_color=bg_col,
                corner_radius=6,
                width=94,
                height=22,
                anchor="center",
            ).grid(row=0, column=1, padx=4, pady=4)

            # Cột 2: Đếm ngược Reset / Thử lại
            countdown_lbl = ctk.CTkLabel(
                row,
                text=format_countdown(stamp, now) if stamp else "—",
                font=("Arial", 11),
                text_color=fg_col if stamp else UIThemeTokens.TEXT_MUTED,
                anchor="center",
            )
            countdown_lbl.grid(row=0, column=2, sticky="ew", padx=4, pady=4)
            self._row_widgets[key] = {"countdown_lbl": countdown_lbl, "target_ts": stamp, "status": status}

            # Cột 3: Lần dùng gần nhất (cập nhật tại chỗ để không destroy/rebuild cả bảng mỗi giây khi polling)
            last_used_lbl = ctk.CTkLabel(
                row,
                text=format_last_used(item.get("last_used_at") or 0.0),
                font=("Arial", 11),
                text_color=UIThemeTokens.TEXT_MUTED,
                anchor="center",
            )
            last_used_lbl.grid(row=0, column=3, sticky="ew", padx=4, pady=4)
            self._row_widgets[key]["last_used_lbl"] = last_used_lbl

            # Cột 4: Lý do lỗi gần nhất (ngắn gọn tiếng Việt, ẩn lỗi kênh 404/400 cũ trên key ACTIVE)
            err_txt = _format_short_key_error(item.get("last_error_message") or "", status=status)
            ctk.CTkLabel(
                row,
                text=err_txt,
                font=("Arial", 11),
                text_color="#b91c1c" if err_txt != "—" else UIThemeTokens.TEXT_MUTED,
                anchor="w",
            ).grid(row=0, column=4, sticky="w", padx=4, pady=4)

            # Cột 5: Thao tác dòng (Copy / Kiểm tra / Xóa có xác nhận)
            act = ctk.CTkFrame(row, fg_color="transparent")
            act.grid(row=0, column=5, sticky="e", padx=(4, 6), pady=3)
            ctk.CTkButton(
                act,
                text="Copy",
                width=44,
                height=24,
                font=("Arial", 11),
                fg_color="#e2e8f0",
                hover_color="#cbd5e1",
                text_color=UIThemeTokens.TEXT_PRIMARY,
                command=lambda k=key: self._copy_key(k),
            ).pack(side="left", padx=2)
            ctk.CTkButton(
                act,
                text="Kiểm tra",
                width=62,
                height=24,
                font=("Arial", 11),
                fg_color="#0284c7",
                hover_color="#0369a1",
                text_color="#ffffff",
                command=lambda k=key: self._test_single_key(k),
            ).pack(side="left", padx=2)
            ctk.CTkButton(
                act,
                text="Xóa",
                width=44,
                height=24,
                font=("Arial", 11),
                fg_color="#ef4444",
                hover_color="#dc2626",
                text_color="#ffffff",
                command=lambda k=key: self._confirm_and_remove_key(k),
            ).pack(side="left", padx=2)

        try:
            self.keys_frame.update_idletasks()
        except Exception:
            pass
        if should_scroll_top:
            self._scroll_keys_to_top()

    def _test_all_keys(self):
        if self._testing_all:
            if self._cancel_test_event is not None:
                self._cancel_test_event.set()
                self._set_feedback("⏹ Đang dừng kiểm tra pool…", "warning")
            return
        if self._busy or self._bulk_import_running:
            self._set_feedback("⏳ Đang thực thi thao tác khác, vui lòng đợi…", "warning")
            return

        from .core import get_api_keys_pool_status, test_all_api_keys_in_pool
        items = get_api_keys_pool_status()
        if not items:
            self._set_feedback("ℹ️ Pool hiện chưa có API Key nào để kiểm tra.", "info")
            return

        self._busy = True
        self._testing_all = True
        self._cancel_test_event = threading.Event()
        self.btn_test_all.configure(text="⏹ Dừng kiểm tra", fg_color="#dc2626", hover_color="#b91c1c")
        if self.test_progress_bar.winfo_manager() != "pack":
            self.test_progress_bar.pack(fill="x", padx=10, pady=(0, 3), before=self._keys_header)
        self.test_progress_bar.set(0)
        self._set_feedback(f"Đang bắt đầu kiểm tra {len(items)} API Key trong pool…", "info")

        cancel_ev = self._cancel_test_event

        def progress_cb(cur, tot, k, status, msg):
            def update():
                if self._destroyed or not self.winfo_exists():
                    return
                self.test_progress_bar.set(cur / max(tot, 1))
                self._set_feedback(f"Đang kiểm tra [{cur}/{tot}] {k}: {msg}", "info")
            try:
                self.after(0, update)
            except Exception:
                pass

        def worker():
            try:
                summary = test_all_api_keys_in_pool(progress_cb=progress_cb, cancel_event=cancel_ev, max_workers=4)
                act = summary["active"]
                level = "success" if act > 0 else "warning"
                self._results.put((_format_test_all_summary(summary), level, True))
            except Exception as e:
                self._results.put((f"❌ Lỗi khi kiểm tra pool: {e}", "error", True))
            finally:
                def finish():
                    if self._destroyed or not self.winfo_exists():
                        return
                    self._busy = False
                    self._testing_all = False
                    self._cancel_test_event = None
                    self.btn_test_all.configure(text="🔄 Kiểm tra toàn bộ", fg_color="#0284c7", hover_color="#0369a1")
                    self.test_progress_bar.pack_forget()
                    self._key_snapshot = None
                    self._refresh_keys(force=True)
                try:
                    self.after(0, finish)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _get_runtime_rows(self):
        from .core import get_channels, get_predictive_runtime_status
        ch_meta = {}
        try:
            for ch in (get_channels() or []):
                cid = str(ch.get("channel_id") or "")
                if cid:
                    ch_meta[cid] = {
                        "title": str(ch.get("title") or "").strip(),
                        "profile": str(ch.get("profile_name") or "").strip(),
                    }
        except Exception:
            pass

        rows = []
        for cid, status in (get_predictive_runtime_status() or {}).items():
            meta = ch_meta.get(cid, {})
            label = str(status.get("label") or "Ngoài khung giờ quét")
            bucket, fg_col, bg_col = _classify_runtime_bucket(label)
            primary, secondary = _format_channel_display(cid, meta.get("title", ""), meta.get("profile", ""))
            detail = "—"
            if status.get("detected_at"):
                detail = f"Phát hiện {status['detected_at']} · tiết kiệm {format_number(status.get('skipped_seconds') or 0)}s"
            rows.append(
                {
                    "cid": cid,
                    "primary": primary,
                    "secondary": secondary,
                    "label": label,
                    "bucket": bucket,
                    "fg": fg_col,
                    "bg": bg_col,
                    "detail": detail,
                }
            )
        order = {"scanning": 0, "detected": 1, "paused": 2, "idle": 3}
        rows.sort(key=lambda r: (order.get(r["bucket"], 9), r["primary"].lower(), r["secondary"].lower()))
        return rows

    def _refresh_runtime_table(self, force=False):
        if self._destroyed or not hasattr(self, "runtime_frame"):
            return
        rows = self._get_runtime_rows()
        counts = {"scanning": 0, "detected": 0, "idle": 0, "paused": 0}
        for r in rows:
            counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1
        if hasattr(self, "_rt_kpi_labels"):
            self._rt_kpi_labels["scanning"].configure(text=f"Đang quét: {counts['scanning']}")
            self._rt_kpi_labels["detected"].configure(text=f"Đã phát hiện: {counts['detected']}")
            self._rt_kpi_labels["idle"].configure(text=f"Ngoài khung: {counts['idle']}")

        q = self.runtime_search_var.get().strip().lower() if hasattr(self, "runtime_search_var") else ""
        sel = self.runtime_filter_var.get() if hasattr(self, "runtime_filter_var") else "Tất cả"
        filtered = [
            r for r in rows
            if _runtime_matches_filter(r["bucket"], sel)
            and (not q or q in r["primary"].lower() or q in r["secondary"].lower() or q in r["cid"].lower())
        ]
        if hasattr(self, "_rt_count_lbl"):
            self._rt_count_lbl.configure(
                text=f"{len(filtered)}/{len(rows)} kênh" if len(filtered) != len(rows) else f"{len(rows)} kênh"
            )

        filter_sig = (q, sel)
        should_top = self._runtime_filter_sig is None or filter_sig != self._runtime_filter_sig
        self._runtime_filter_sig = filter_sig

        sig = (
            q,
            sel,
            tuple((r["cid"], r["primary"], r["secondary"], r["label"], r["detail"]) for r in filtered),
        )
        if not force and sig == self._runtime_snapshot:
            return
        self._runtime_snapshot = sig

        for w in self.runtime_frame.winfo_children():
            w.destroy()

        if not rows:
            ctk.CTkLabel(
                self.runtime_frame,
                text="Chưa có kênh nào đang được theo dõi.",
                text_color=UIThemeTokens.TEXT_MUTED,
            ).pack(pady=18)
            return
        if not filtered:
            ctk.CTkLabel(
                self.runtime_frame,
                text="Không tìm thấy kênh khớp bộ lọc hiện tại.",
                text_color=UIThemeTokens.TEXT_MUTED,
            ).pack(pady=18)
            return

        scaling = self._get_scaling()
        for idx, r in enumerate(filtered):
            row = ctk.CTkFrame(
                self.runtime_frame,
                fg_color="#ffffff",
                corner_radius=6,
                border_width=1,
                border_color=UIThemeTokens.BORDER_LIGHT,
            )
            row.pack(fill="x", padx=2, pady=(4, 2) if idx == 0 else 2)
            _configure_grid_specs(row, _RUNTIME_COL_SPECS, scaling)

            name_box = ctk.CTkFrame(row, fg_color="transparent")
            name_box.grid(row=0, column=0, sticky="w", padx=(8, 4), pady=4)
            ctk.CTkLabel(
                name_box,
                text=r["primary"],
                font=("Arial", 12, "bold"),
                text_color=UIThemeTokens.TEXT_PRIMARY,
                anchor="w",
            ).pack(anchor="w")
            if r["secondary"]:
                ctk.CTkLabel(
                    name_box,
                    text=r["secondary"],
                    font=("Arial", 10),
                    text_color=UIThemeTokens.TEXT_MUTED,
                    anchor="w",
                ).pack(anchor="w")

            ctk.CTkLabel(
                row,
                text=r["label"],
                font=("Arial", 11, "bold"),
                text_color=r["fg"],
                fg_color=r["bg"],
                corner_radius=6,
                width=126,
                height=24,
                anchor="center",
            ).grid(row=0, column=1, padx=4, pady=5)

            ctk.CTkLabel(
                row,
                text=r["detail"],
                font=("Arial", 11),
                text_color="#0369a1" if r["detail"] != "—" else UIThemeTokens.TEXT_MUTED,
                anchor="w",
            ).grid(row=0, column=2, sticky="w", padx=(4, 8), pady=5)

        if should_top:
            try:
                canvas = getattr(self.runtime_frame, "_parent_canvas", None)
                if canvas is not None:
                    canvas.yview_moveto(0.0)
            except Exception:
                pass

    def _format_runtime_lines(self):
        from .core import get_channels, get_predictive_runtime_status
        ch_map = {}
        try:
            for ch in (get_channels() or []):
                cid = str(ch.get("channel_id") or "")
                if cid:
                    title = str(ch.get("title") or "").strip() or cid
                    prof = str(ch.get("profile_name") or "").strip()
                    ch_map[cid] = f"{title} ({prof})" if prof else title
        except Exception:
            pass

        lines = []
        for cid, status in (get_predictive_runtime_status() or {}).items():
            display = ch_map.get(cid, cid)
            line = f"{display}: {status['label']}"
            if status.get("detected_at"):
                line += f" — Phát hiện lúc: {status['detected_at']}\n   ↳ Đã ngừng quét trong khung hiện tại. Tiết kiệm: {format_number(status['skipped_seconds'])} giây."
            lines.append(line)
        return "\n".join(lines) or "Đang chờ"

    def _tick(self):
        if self._destroyed:
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        need_force_refresh = False
        try:
            while True:
                item = self._results.get_nowait()
                if isinstance(item, tuple):
                    msg, level, do_refresh = item
                    self._set_feedback(msg, level)
                    if do_refresh:
                        need_force_refresh = True
                else:
                    self._set_feedback(item, "info")
                self._busy = False
        except queue.Empty:
            pass
        if not self._busy and not self._bulk_import_running:
            self._refresh_keys(force=need_force_refresh)
            self._update_estimate_pool_context()
        new_runtime = self._format_runtime_lines()
        if self.runtime.get() != new_runtime:
            self.runtime.set(new_runtime)
        self._refresh_runtime_table()
        self._timer = self.after(1000, self._tick)

    def _on_destroy(self, event):
        if event.widget is self:
            self._destroyed = True
            if self._cancel_test_event is not None:
                self._cancel_test_event.set()
            if self._timer:
                try:
                    self.after_cancel(self._timer)
                except Exception:
                    pass
                self._timer = None
