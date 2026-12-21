"""Module học thói quen đăng video của kênh YouTube (Schedule Learner).

Phân tích lịch sử 30-50 video gần nhất để tìm các cụm giờ đăng tập trung,
tính độ lệch chuẩn, nhận diện mẫu ngày trong tuần và sinh các cửa sổ
dự đoán (Predictive Windows) chuẩn giờ ± 10 phút.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_TIMEZONE = "Asia/Ho_Chi_Minh"
WINDOW_MARGIN_MINUTES = 10  # Giá trị fallback tương thích ngược
MIN_WINDOW_MARGIN_MINUTES = 3   # Sàn biên độ động: ±3 phút (kênh đăng chuẩn giờ)
MAX_WINDOW_MARGIN_MINUTES = 15  # Trần biên độ động: ±15 phút (kênh dao động rộng)
DEFAULT_MAX_HISTORY_AGE_DAYS = 45  # Loại bỏ video quá 45 ngày so với video mới nhất

_TIMEZONE_OFFSETS = {
    "Asia/Ho_Chi_Minh": 7,
    "Asia/Bangkok": 7,
    "Asia/Jakarta": 7,
    "Asia/Tokyo": 9,
    "Asia/Seoul": 9,
    "UTC": 0,
    "GMT": 0,
    "America/New_York": -5,
    "America/Chicago": -6,
    "America/Denver": -7,
    "America/Los_Angeles": -8,
    "Europe/London": 0,
    "Europe/Paris": 1,
    "Europe/Berlin": 1,
}


def resolve_timezone(tz_name: str) -> timezone:
    """Trả về đối tượng datetime.timezone tương thích Windows không cần gói tzdata."""
    name = str(tz_name or "").strip()
    if name in _TIMEZONE_OFFSETS:
        return timezone(timedelta(hours=_TIMEZONE_OFFSETS[name]))
    if name.startswith("+") or name.startswith("-"):
        try:
            parts = name[1:].split(":")
            h = int(parts[0])
            m = int(parts[1]) if len(parts) > 1 else 0
            sign = 1 if name.startswith("+") else -1
            return timezone(sign * timedelta(hours=h, minutes=m))
        except Exception:
            pass
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=7))


@dataclass
class PollingWindow:
    id: str
    start_time: str  # "HH:MM"
    end_time: str  # "HH:MM"
    days: List[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])  # 0=T2, 6=CN
    enabled: bool = True
    locked: bool = False  # Nếu True: thuật toán tự học không được tự ý sửa/xóa
    source: str = "LEARNED"  # "LEARNED" hoặc "MANUAL"
    expected_time: str = ""  # "HH:MM"
    std_dev_minutes: float = 0.0
    sample_count: int = 0
    confidence: float = 1.0
    miss_count: int = 0
    margin_minutes: int = WINDOW_MARGIN_MINUTES
    spread_p90_minutes: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PollingWindow":
        return cls(
            id=str(data.get("id") or ""),
            start_time=str(data.get("start_time") or "00:00"),
            end_time=str(data.get("end_time") or "23:59"),
            days=list(data.get("days") if data.get("days") is not None else [0, 1, 2, 3, 4, 5, 6]),
            enabled=bool(data.get("enabled", True)),
            locked=bool(data.get("locked", False)),
            source=str(data.get("source") or "LEARNED"),
            expected_time=str(data.get("expected_time") or ""),
            std_dev_minutes=float(data.get("std_dev_minutes") or 0.0),
            sample_count=int(data.get("sample_count") or 0),
            confidence=float(data.get("confidence") or 1.0),
            miss_count=int(data.get("miss_count") or 0),
            margin_minutes=int(data.get("margin_minutes") if data.get("margin_minutes") is not None else WINDOW_MARGIN_MINUTES),
            spread_p90_minutes=float(data.get("spread_p90_minutes") or 0.0),
        )


def _circular_mean_minutes(minutes: List[float]) -> float:
    if not minutes:
        return 0.0
    s = sum(math.sin(2.0 * math.pi * m / 1440.0) for m in minutes)
    c = sum(math.cos(2.0 * math.pi * m / 1440.0) for m in minutes)
    ang = math.atan2(s, c)
    if ang < 0.0:
        ang += 2.0 * math.pi
    return (ang * 1440.0 / (2.0 * math.pi)) % 1440.0


def _circular_distance_minutes(a: float, b: float) -> float:
    diff = abs(a - b) % 1440.0
    return min(diff, 1440.0 - diff)


def _percentile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[int(idx)])
    return float(ordered[lo] * (hi - idx) + ordered[hi] * (idx - lo))


def compute_dynamic_window_margin(std_dev_minutes: float, p90_minutes: float) -> int:
    """Tính biên độ hẹn lịch động ±X phút, chốt sàn ±3p và trần ±15p."""
    spread = max(float(p90_minutes or 0.0), 2.0 * float(std_dev_minutes or 0.0)) + 2.0
    return int(max(MIN_WINDOW_MARGIN_MINUTES, min(MAX_WINDOW_MARGIN_MINUTES, math.ceil(spread))))


def _time_str_to_minutes(t_str: str) -> int:
    parts = t_str.strip().split(":")
    h = int(parts[0]) if parts else 0
    m = int(parts[1]) if len(parts) > 1 else 0
    return (h * 60 + m) % 1440


def _minutes_to_time_str(total_minutes: int) -> str:
    total_minutes = int(total_minutes) % 1440
    h = total_minutes // 60
    m = total_minutes % 60
    return f"{h:02d}:{m:02d}"


def merge_time_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Gộp các khoảng thời gian (phút trong ngày [0..1440]) bị giao hoặc liền kề nhau."""
    if not ranges:
        return []
    # Chuẩn hoá và sắp xếp
    sorted_ranges = sorted(ranges, key=lambda r: r[0])
    merged: List[Tuple[int, int]] = []

    for start, end in sorted_ranges:
        if not merged:
            merged.append((start, end))
            continue
        last_start, last_end = merged[-1]
        if start <= last_end:  # Giao nhau hoặc nối tiếp
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def is_time_in_windows(
    dt: datetime,
    windows: List[PollingWindow],
    tz_str: str = DEFAULT_TIMEZONE,
) -> bool:
    """Kiểm tra thời điểm dt có nằm trong bất kỳ cửa sổ polling đang kích hoạt hay không."""
    tz = resolve_timezone(tz_str)
    local_dt = dt.astimezone(tz)
    weekday = local_dt.weekday()  # 0=Monday, 6=Sunday
    current_minute = local_dt.hour * 60 + local_dt.minute

    # Lọc các cửa sổ áp dụng cho ngày hôm nay
    active_ranges: List[Tuple[int, int]] = []
    for w in windows:
        if not w.enabled:
            continue
        if weekday not in w.days:
            continue
        start_min = _time_str_to_minutes(w.start_time)
        end_min = _time_str_to_minutes(w.end_time)
        if start_min <= end_min:
            active_ranges.append((start_min, end_min))
        else:
            # Cửa sổ vắt qua nửa đêm (vd 23:50 -> 00:10)
            active_ranges.append((start_min, 1440))
            active_ranges.append((0, end_min))

    merged = merge_time_ranges(active_ranges)
    for s, e in merged:
        if s <= current_minute <= e:
            return True
    return False


class ScheduleLearner:
    """Thuật toán phân tích lịch sử đăng video và cập nhật lịch học."""

    def __init__(self, timezone_str: str = DEFAULT_TIMEZONE) -> None:
        self.timezone_str = timezone_str
        self.tz = resolve_timezone(timezone_str)

    def parse_iso_datetime(self, iso_str: str) -> Optional[datetime]:
        try:
            val = iso_str.strip()
            if val.endswith("Z"):
                val = val[:-1] + "+00:00"
            return datetime.fromisoformat(val).astimezone(self.tz)
        except Exception:
            return None

    def analyze_timestamps(
        self,
        published_iso_list: List[str],
        cluster_tolerance_minutes: int = 35,
        min_cluster_size: int = 2,
    ) -> Dict[str, Any]:
        """Phân tích danh sách thời điểm đăng video để tìm các khung giờ dự đoán."""
        valid_dts: List[datetime] = []
        for s in published_iso_list:
            dt = self.parse_iso_datetime(s)
            if dt:
                valid_dts.append(dt)

        if not valid_dts:
            return {
                "timezone": self.timezone_str,
                "confidence_score": 0.0,
                "predicted_windows": [],
                "analyzed_count": 0,
                "day_gap_median_hours": None,
                "day_gap_std_hours": None,
            }

        valid_dts_desc = sorted(valid_dts, reverse=True)
        gaps_h = [
            (valid_dts_desc[i] - valid_dts_desc[i + 1]).total_seconds() / 3600.0
            for i in range(len(valid_dts_desc) - 1)
            if (valid_dts_desc[i] - valid_dts_desc[i + 1]).total_seconds() > 0
        ]
        gap_median_h = round(_percentile(gaps_h, 0.5), 1) if gaps_h else None
        gap_std_h = None
        if gaps_h:
            g_mean = sum(gaps_h) / len(gaps_h)
            gap_std_h = round(math.sqrt(sum((g - g_mean) ** 2 for g in gaps_h) / len(gaps_h)), 1)

        # Đổi thành phút thực trong ngày [0..1440) giữ độ chính xác giây
        entries = [(dt.hour * 60 + dt.minute + dt.second / 60.0, dt.weekday(), dt) for dt in valid_dts]
        entries.sort(key=lambda x: x[0])

        # Gom cụm vòng tròn (Circular 1D clustering) xử lý chính xác qua nửa đêm (23:55 <-> 00:05)
        clusters: List[List[Tuple[float, int, datetime]]] = []
        for item in entries:
            minute = item[0]
            best_c = None
            best_diff = float("inf")
            for c in clusters:
                c_mean = _circular_mean_minutes([x[0] for x in c])
                diff = _circular_distance_minutes(minute, c_mean)
                if diff <= cluster_tolerance_minutes and diff < best_diff:
                    best_diff = diff
                    best_c = c
            if best_c is not None:
                best_c.append(item)
            else:
                clusters.append([item])

        if len(clusters) > 1:
            m_first = _circular_mean_minutes([x[0] for x in clusters[0]])
            m_last = _circular_mean_minutes([x[0] for x in clusters[-1]])
            if _circular_distance_minutes(m_first, m_last) <= cluster_tolerance_minutes:
                clusters[0].extend(clusters.pop())

        # Lọc cụm đạt kích thước tối thiểu & tính biên độ động ±[3..15] phút
        predicted_windows: List[PollingWindow] = []
        total_samples = len(valid_dts)

        for idx, cluster in enumerate(clusters):
            if len(cluster) < min_cluster_size and total_samples >= 5:
                continue

            c_minutes = [x[0] for x in cluster]
            mean_minute = _circular_mean_minutes(c_minutes)
            dists = [_circular_distance_minutes(m, mean_minute) for m in c_minutes]
            std_dev = math.sqrt(sum(d * d for d in dists) / len(dists))
            p90_min = _percentile(dists, 0.90)
            margin_min = compute_dynamic_window_margin(std_dev, p90_min)

            # Các thứ trong tuần xuất hiện
            weekdays = sorted(list({x[1] for x in cluster}))
            # Nếu cụm xuất hiện trên >= 4 ngày khác nhau -> xem như áp dụng cả tuần
            if len(weekdays) >= 4:
                weekdays = [0, 1, 2, 3, 4, 5, 6]

            center_int = int(round(mean_minute)) % 1440
            expected_time_str = _minutes_to_time_str(center_int)
            start_min = (center_int - margin_min) % 1440
            end_min = (center_int + margin_min) % 1440

            # Điểm tin cậy theo độ chặt chẽ của khung giờ (slot tightness) & số mẫu
            tightness = max(0.30, 1.0 - (std_dev / 45.0))
            sample_factor = min(1.0, len(cluster) / 5.0)
            confidence = min(1.0, tightness * (0.6 + 0.4 * sample_factor))

            pw = PollingWindow(
                id=f"pred_{expected_time_str.replace(':', '')}_{idx}",
                expected_time=expected_time_str,
                start_time=_minutes_to_time_str(start_min),
                end_time=_minutes_to_time_str(end_min),
                days=weekdays,
                enabled=True,
                locked=False,
                source="LEARNED",
                std_dev_minutes=round(std_dev, 1),
                sample_count=len(cluster),
                confidence=round(confidence, 2),
                margin_minutes=margin_min,
                spread_p90_minutes=round(p90_min, 1),
            )
            predicted_windows.append(pw)

        predicted_windows.sort(key=lambda w: (-w.sample_count, w.expected_time))

        # Điểm tin cậy tổng thể = tỷ lệ video nằm trong các cụm × độ chặt trung bình của cụm
        explained_samples = sum(w.sample_count for w in predicted_windows)
        overall_confidence = (
            sum(w.confidence * w.sample_count for w in predicted_windows) / total_samples
            if total_samples > 0 and predicted_windows
            else 0.0
        )

        return {
            "timezone": self.timezone_str,
            "confidence_score": round(min(1.0, overall_confidence), 2),
            "predicted_windows": [w.to_dict() for w in predicted_windows],
            "analyzed_count": total_samples,
            "explained_ratio": round(explained_samples / total_samples, 2) if total_samples > 0 else 0.0,
            "day_gap_median_hours": gap_median_h,
            "day_gap_std_hours": gap_std_h,
            "last_analyzed_at": datetime.now(self.tz).isoformat(),
        }

    def _filter_recent_history(
        self,
        iso_list: List[str],
        max_age_days: int = DEFAULT_MAX_HISTORY_AGE_DAYS,
    ) -> List[str]:
        """Giữ lại các timestamp nằm trong vòng max_age_days kể từ video mới nhất."""
        if not iso_list or max_age_days <= 0:
            return list(iso_list or [])
        parsed = []
        for s in iso_list:
            dt = self.parse_iso_datetime(s)
            if dt is not None:
                parsed.append((dt, s))
        if not parsed:
            return list(iso_list)
        newest_dt = max(dt for dt, _ in parsed)
        cutoff = newest_dt - timedelta(days=max_age_days)
        recent = [s for dt, s in parsed if dt >= cutoff]
        return recent or [s for _, s in parsed]

    def update_history_and_recluster(
        self,
        history_iso_list: List[str],
        new_published_iso: str,
        existing_windows: List[PollingWindow],
        max_history: int = 50,
        max_age_days: int = DEFAULT_MAX_HISTORY_AGE_DAYS,
    ) -> Tuple[List[str], List[PollingWindow], bool]:
        """Bổ sung video mới vào lịch sử, tính toán lại và bảo lưu các khung giờ LOCKED."""
        history = list(history_iso_list or [])
        if new_published_iso and new_published_iso not in history:
            history.append(new_published_iso)
        history.sort()
        history = self._filter_recent_history(history, max_age_days=max_age_days)
        if len(history) > max_history:
            history = history[-max_history:]

        # Phân tích lại trên lịch sử mới
        analysis = self.analyze_timestamps(history)
        new_learned = [PollingWindow.from_dict(w) for w in analysis.get("predicted_windows", [])]

        # Trong cập nhật gia tăng (incremental), bảo lưu 100% các khung giờ hiện có (cả MANUAL lẫn LEARNED)
        # để không làm thay đổi ID các window đang hoạt động trong ngày hoặc xóa các khung giờ khác trong ngày.
        final_windows = list(existing_windows)
        has_new_window = False

        for nlw in new_learned:
            overlap = False
            anchor_nlw = nlw.expected_time or nlw.start_time
            m_nlw = _time_str_to_minutes(anchor_nlw)
            for ew in final_windows:
                anchor_ew = ew.expected_time or ew.start_time
                diff = abs(m_nlw - _time_str_to_minutes(anchor_ew))
                if min(diff, 1440 - diff) <= 30:
                    overlap = True
                    break
            if not overlap:
                final_windows.append(nlw)
                has_new_window = True

        return history, final_windows, has_new_window

    def recluster_and_prune_unlocked(
        self,
        latest_published_iso_list: List[str],
        existing_windows: List[PollingWindow],
        max_history: int = 50,
        max_age_days: int = DEFAULT_MAX_HISTORY_AGE_DAYS,
    ) -> Tuple[List[str], List[PollingWindow], Dict[str, Any]]:
        """Phân tích toàn diện lịch sử video mới nhất, thay thế sạch sẽ các khung giờ

        LEARNED cũ (unlocked) không còn xuất hiện, đồng thời bảo lưu tuyệt đối 100%
        các khung giờ MANUAL và LOCKED.
        """
        history = list(latest_published_iso_list or [])
        history.sort()
        history = self._filter_recent_history(history, max_age_days=max_age_days)
        if len(history) > max_history:
            history = history[-max_history:]

        analysis = self.analyze_timestamps(history)
        new_learned = [PollingWindow.from_dict(w) for w in analysis.get("predicted_windows", [])]

        locked_or_manual = [w for w in existing_windows if w.locked or w.source == "MANUAL"]

        final_windows = list(locked_or_manual)
        for nlw in new_learned:
            overlap = False
            for lw in locked_or_manual:
                diff = abs(_time_str_to_minutes(nlw.start_time) - _time_str_to_minutes(lw.start_time))
                if min(diff, 1440 - diff) <= 15:
                    overlap = True
                    break
            if not overlap:
                final_windows.append(nlw)

        return history, final_windows, analysis
