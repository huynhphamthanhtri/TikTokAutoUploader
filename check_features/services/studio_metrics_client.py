# -*- coding: utf-8 -*-
"""
check_features.services.studio_metrics_client - Thu thập chỉ số kênh TikTok Studio qua HTTP thuần.

Tối ưu tốc độ (1-Wave Parallel) và chính xác:
- ID / Region / Privacy: GET /tiktokstudio/api/web/user (fallback /setting ở CheckInfoService)
- Follow: GET /tiktokstudio/api/web/relation/multiGetFollowRelationCount
- Đếm video & Khóa cache: GET /tiktokstudio/api/web/counter/getHashCount
- Views 30 ngày chuẩn (Option A): GET /tiktok/v1/analytics/insights/ (insight_type=121,123,124,125; data_date_range=4)
  lấy 365 ngày theo ngày, cắt lát chính xác sum(list[-30:]) + giữ 7d/28d/60d/365d
- Tổng Views toàn kênh (Option A): Phân trang POST /tiktok/creator/manage/item_list/v1/ (size=50, max_pages=40,
  header agw-js-conv: str + X-Secsdk-Csrf-Token), lấy max(total_views_videos, views_365d) với cache 15 phút
  xác thực theo (counter_item_count, counter_total_item_count).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter

from core_helpers import format_requests_proxy
from .check_info_service import parse_studio_user_response
from .cookie_extractor import CookieExtractor, _tiktok_domain_priority

logger = logging.getLogger("TikTokStudioMetricsClient")

TOTAL_VIEWS_CACHE_TTL_SECONDS = 900
ITEM_LIST_PAGE_SIZE = 50
ITEM_LIST_MAX_PAGES = 40

STUDIO_USER_URL = "https://www.tiktok.com/tiktokstudio/api/web/user"
FOLLOW_RELATION_URL = "https://www.tiktok.com/tiktokstudio/api/web/relation/multiGetFollowRelationCount"
COUNTER_SUMMARY_URL = "https://www.tiktok.com/tiktokstudio/api/web/counter/getHashCount"
ANALYTICS_INSIGHTS_URL = "https://www.tiktok.com/tiktok/v1/analytics/insights/"
ITEM_LIST_URL = "https://www.tiktok.com/tiktok/creator/manage/item_list/v1/?locale=en&aid=1988&app_name=tiktok_creator_center"


def _safe_int(val: Any) -> Optional[int]:
    """Chuyển giá trị số hoặc chuỗi số không âm thành int; trả về None nếu không hợp lệ."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        return int(val) if val >= 0 else None
    text = str(val).strip()
    if not text:
        return None
    try:
        num = int(float(text))
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _base_resp_ok(payload: Any) -> bool:
    """Kiểm tra BaseResp.StatusCode == 0 (hoặc không có lỗi BaseResp) và status_code == 0."""
    if not isinstance(payload, dict):
        return False
    sc = payload.get("status_code")
    if sc is not None and _safe_int(sc) not in (0,):
        return False
    base_resp = payload.get("BaseResp")
    if isinstance(base_resp, dict) and "StatusCode" in base_resp:
        bc = _safe_int(base_resp.get("StatusCode"))
        if bc != 0:
            return False
    return True


def _pick_uid_bucket(mapping: Any, uid: str) -> Any:
    """Lấy giá trị từ dict theo key uid (fallback key duy nhất nếu dict chỉ có 1 phần tử)."""
    if not isinstance(mapping, dict) or not mapping:
        return None
    uid_str = str(uid or "").strip()
    if uid_str and uid_str in mapping:
        return mapping[uid_str]
    if len(mapping) == 1:
        return next(iter(mapping.values()))
    return None


def parse_follow_relation_count(payload: Any, uid: str) -> Tuple[Optional[int], Optional[int]]:
    """
    Bóc tách (follower_count, following_count) từ /multiGetFollowRelationCount.
    Schema thật: {"FollowerCount": {"<uid>": "1"}, "FollowingCount": {"<uid>": "0"}, "BaseResp": {"StatusCode": 0}}.
    """
    if not _base_resp_ok(payload):
        return None, None
    f_raw = _pick_uid_bucket(payload.get("FollowerCount"), uid)
    if f_raw is None and not isinstance(payload.get("FollowerCount"), dict):
        f_raw = payload.get("FollowerCount")
    g_raw = _pick_uid_bucket(payload.get("FollowingCount"), uid)
    if g_raw is None and not isinstance(payload.get("FollowingCount"), dict):
        g_raw = payload.get("FollowingCount")
    return _safe_int(f_raw), _safe_int(g_raw)


def parse_counter_summary(payload: Any, uid: str) -> Tuple[Optional[int], Optional[int]]:
    """
    Bóc tách (item_count, total_item_count) từ /counter/getHashCount.
    Schema thật: {"CountData": {"<uid>": {"item_count": "14", "total_item_count": "41"}}, "BaseResp": {"StatusCode": 0}}.
    """
    if not _base_resp_ok(payload):
        return None, None
    bucket = _pick_uid_bucket(payload.get("CountData"), uid)
    if not isinstance(bucket, dict):
        return None, None
    return _safe_int(bucket.get("item_count")), _safe_int(bucket.get("total_item_count"))


def _extract_daily_series(section: Any) -> Tuple[List[int], Optional[int]]:
    """Trích chuỗi giá trị theo ngày đã sort theo timestamp và giá trị total của 1 metric analytics."""
    if not isinstance(section, dict):
        return [], None
    total_obj = section.get("total")
    api_total = _safe_int(total_obj.get("value")) if isinstance(total_obj, dict) else _safe_int(total_obj)

    list_obj = section.get("list")
    raw_items = list_obj.get("value") if isinstance(list_obj, dict) else None
    if not isinstance(raw_items, list):
        return [], api_total

    dated_points: List[Tuple[int, int]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            continue
        val = _safe_int(entry.get("value"))
        if val is None:
            continue
        msg = entry.get("message")
        ts = _safe_int(msg.get("timestamp")) if isinstance(msg, dict) else None
        sort_key = ts if ts is not None else idx
        dated_points.append((sort_key, val))

    dated_points.sort(key=lambda pair: pair[0])
    return [v for _, v in dated_points], api_total


def parse_analytics_insights(payload: Any) -> Dict[str, Any]:
    """
    Bóc tách /tiktok/v1/analytics/insights/ (data_date_range=4 -> tối đa 365 ngày theo ngày).
    Tính chuẩn Views 30D = sum(list[-30:]) (Option A), cùng 7d/28d/60d/365d và likes/comments/shares 30d.
    """
    out: Dict[str, Any] = {
        "views_30d": None,
        "views_28d": None,
        "views_7d": None,
        "views_60d": None,
        "views_365d": None,
        "likes_30d": None,
        "comments_30d": None,
        "shares_30d": None,
        "days_points": 0,
    }
    if not isinstance(payload, dict):
        return out
    sc = payload.get("status_code")
    if sc is not None and _safe_int(sc) != 0:
        return out

    daily_views, api_total = _extract_daily_series(payload.get("analytics_overview_views"))
    if daily_views:
        out["days_points"] = len(daily_views)
        out["views_7d"] = sum(daily_views[-7:])
        out["views_28d"] = sum(daily_views[-28:])
        out["views_30d"] = sum(daily_views[-30:])
        out["views_60d"] = sum(daily_views[-60:])
        out["views_365d"] = api_total if api_total is not None else sum(daily_views)
    elif api_total is not None:
        # Chỉ có total mà không có chuỗi theo ngày -> không tự suy diễn thành views_30d
        out["views_365d"] = api_total

    for metric_key, out_key in (
        ("analytics_overview_likes", "likes_30d"),
        ("analytics_overview_comments", "comments_30d"),
        ("analytics_overview_shares", "shares_30d"),
    ):
        series, _ = _extract_daily_series(payload.get(metric_key))
        if series:
            out[out_key] = sum(series[-30:])

    return out


def compute_total_views_option_a(
    total_views_videos: Optional[int],
    views_365d: Optional[int],
) -> Tuple[Optional[int], str]:
    """
    Option A cho Tổng Views: ưu tiên max(tổng view video còn trên kênh, tổng view 365 ngày Analytics).
    Giúp kênh từng xóa video cũ không bị tụt về 0 đồng thời vẫn phản ánh đúng kênh có video > 365 ngày.
    """
    has_vid = total_views_videos is not None and not isinstance(total_views_videos, bool) and total_views_videos >= 0
    has_365 = views_365d is not None and not isinstance(views_365d, bool) and views_365d >= 0
    if has_vid and has_365:
        if int(total_views_videos) >= int(views_365d):
            return int(total_views_videos), "item_list"
        return int(views_365d), "analytics_365d"
    if has_vid:
        return int(total_views_videos), "item_list"
    if has_365:
        return int(views_365d), "analytics_365d"
    return None, "none"


def is_total_views_cache_valid(
    cache: Any,
    counter_item_count: Optional[int],
    counter_total_item_count: Optional[int],
    now_ts: Optional[float] = None,
    ttl_seconds: int = TOTAL_VIEWS_CACHE_TTL_SECONDS,
) -> bool:
    """Kiểm tra cache Tổng Views còn hạn 15 phút và khớp bộ đếm getHashCount."""
    if not isinstance(cache, dict):
        return False
    if _safe_int(cache.get("total_views_videos")) is None:
        return False
    updated_raw = cache.get("updated_ts")
    if updated_raw is None or isinstance(updated_raw, bool):
        return False
    try:
        updated_ts = float(updated_raw)
    except (TypeError, ValueError):
        return False
    current_ts = time.time() if now_ts is None else float(now_ts)
    age = current_ts - updated_ts
    if age < 0 or age > ttl_seconds:
        return False
    if counter_item_count is not None and _safe_int(cache.get("counter_item_count")) != counter_item_count:
        return False
    if counter_total_item_count is not None and _safe_int(cache.get("counter_total_item_count")) != counter_total_item_count:
        return False
    return True


class TikTokStudioMetricsClient:
    """Client HTTP thuần đọc nhanh 4 nhóm chỉ số TikTok Studio (ID, Follow, Views 30D, Tổng Views)."""

    def __init__(self, profile_name: str, profile_config: Dict[str, Any], timeout: float = 15.0):
        self.profile_name = profile_name
        self.config = profile_config or {}
        self.timeout = timeout
        self._cookie_entries: Optional[List[Dict[str, Any]]] = None
        self._cookie_msg: str = ""
        self._user_agent: Optional[str] = None

    def _ensure_cookies_loaded(self) -> List[Dict[str, Any]]:
        if self._cookie_entries is None:
            ok, entries, msg = CookieExtractor.extract_cookie_entries(self.config)
            self._cookie_entries = entries if ok else []
            self._cookie_msg = msg
        return self._cookie_entries

    def has_sessionid(self) -> bool:
        """Kiểm tra profile có cookie phiên sessionid hợp lệ (không mở browser)."""
        entries = self._ensure_cookies_loaded()
        return any(e.get("name") == "sessionid" and str(e.get("value") or "").strip() for e in entries)

    def _get_user_agent(self) -> str:
        if self._user_agent is None:
            ua, _ = CookieExtractor.extract_user_agent_and_fingerprint(self.config)
            self._user_agent = ua
        return self._user_agent

    def _get_cookie_value(self, name: str, domain_hint: Optional[str] = None) -> str:
        entries = self._ensure_cookies_loaded()
        cands = [e for e in entries if e.get("name") == name and e.get("value")]
        if not cands:
            return ""
        if domain_hint:
            hint = domain_hint.lstrip(".").lower()
            for e in cands:
                if str(e.get("domain") or "").lstrip(".").lower() == hint:
                    return str(e["value"])
        cands_sorted = sorted(cands, key=lambda e: _tiktok_domain_priority(e.get("domain", "")))
        return str(cands_sorted[0]["value"])

    def _build_session(self) -> requests.Session:
        """Tạo requests.Session với CookieJar giữ nguyên domain/path, proxy profile và pool keep-alive."""
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)

        sess.headers.update({
            "User-Agent": self._get_user_agent(),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.8",
        })

        for entry in self._ensure_cookies_loaded():
            sess.cookies.set(
                entry["name"],
                entry["value"],
                domain=entry.get("domain") or ".tiktok.com",
                path=entry.get("path") or "/",
            )

        proxy_str = str(self.config.get("proxy_string") or self.config.get("proxy") or "").strip()
        if proxy_str and self.config.get("use_proxy", True):
            p_scheme = str(self.config.get("proxy_type", "http") or "http").strip().lower()
            proxies = format_requests_proxy(proxy_str, scheme=p_scheme)
            if proxies:
                sess.proxies = proxies

        return sess

    def _fetch_user_profile(self, session: requests.Session) -> Dict[str, Any]:
        resp = session.get(
            STUDIO_USER_URL,
            params={"aid": "1988", "needIsVerified": "true", "needProfileBio": "true"},
            headers={"Referer": "https://www.tiktok.com/tiktokstudio/analytics"},
            timeout=self.timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return {"ok": False, "error": f"web/user HTTP {resp.status_code}"}
        raw = resp.json()
        parsed = parse_studio_user_response(raw)
        if not parsed:
            return {"ok": False, "error": "web/user schema invalid"}
        if parsed.get("_error_type") == "USER_NOT_FOUND":
            return {"ok": False, "expired": True, "error": "STUDIO_USER_NOT_FOUND (20001)"}
        user_extra = raw.get("userExtra") if isinstance(raw, dict) else {}
        is_private = bool(user_extra.get("isPrivate")) if isinstance(user_extra, dict) and "isPrivate" in user_extra else None
        return {"ok": True, "user": parsed, "is_private": is_private}

    def _fetch_follow_count(self, session: requests.Session, uid: str) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        resp = session.get(
            FOLLOW_RELATION_URL,
            params={"user_ids": str(uid)},
            headers={"Referer": "https://www.tiktok.com/tiktokstudio/analytics"},
            timeout=self.timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return None, None, f"follow HTTP {resp.status_code}"
        fol, following = parse_follow_relation_count(resp.json(), uid)
        if fol is None and following is None:
            return None, None, "follow schema invalid"
        return fol, following, None

    def _fetch_counter(self, session: requests.Session, uid: str) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        resp = session.get(
            COUNTER_SUMMARY_URL,
            params={"userId": str(uid)},
            headers={"Referer": "https://www.tiktok.com/tiktokstudio/content"},
            timeout=self.timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return None, None, f"counter HTTP {resp.status_code}"
        item_cnt, total_cnt = parse_counter_summary(resp.json(), uid)
        if item_cnt is None and total_cnt is None:
            return None, None, "counter schema invalid"
        return item_cnt, total_cnt, None

    def _analytics_params(self, region: str, type_requests: List[Dict[str, int]]) -> Dict[str, str]:
        offset_delta = datetime.now().astimezone().utcoffset()
        tz_offset = int(offset_delta.total_seconds()) if offset_delta is not None else 0
        reg = (region or "US").upper()
        return {
            "locale": "en-US",
            "aid": "1988",
            "priority_region": reg,
            "region": reg,
            "tz_name": "Asia/Saigon",
            "app_name": "tiktok_creator_center",
            "app_language": "en",
            "device_platform": "web_pc",
            "channel": "tiktok_web",
            "device_id": "",
            "os": "win",
            "screen_width": "1400",
            "screen_height": "900",
            "browser_language": "en-US",
            "browser_platform": "Win32",
            "browser_name": "Mozilla",
            "browser_version": self._get_user_agent(),
            "type_requests": json.dumps(type_requests, ensure_ascii=False, separators=(",", ":")),
            "time_offset": str(tz_offset),
            "is_dark_mode": "false",
        }

    def _fetch_analytics(self, session: requests.Session, region: str) -> Tuple[Dict[str, Any], Optional[str]]:
        batched = [
            {"insight_type": 121, "data_date_range": 4},
            {"insight_type": 123, "data_date_range": 4},
            {"insight_type": 124, "data_date_range": 4},
            {"insight_type": 125, "data_date_range": 4},
        ]
        headers = {"Referer": "https://www.tiktok.com/tiktokstudio/analytics"}
        resp = session.get(
            ANALYTICS_INSIGHTS_URL,
            params=self._analytics_params(region, batched),
            headers=headers,
            timeout=self.timeout,
        )
        if resp.status_code != 200 or not resp.text:
            return {}, f"analytics HTTP {resp.status_code}"
        data = resp.json()
        parsed = parse_analytics_insights(data)
        if parsed.get("views_30d") is None and parsed.get("views_365d") is None:
            # Fallback an toàn: thử gọi lẻ chỉ insight_type=121 (views)
            resp2 = session.get(
                ANALYTICS_INSIGHTS_URL,
                params=self._analytics_params(region, [{"insight_type": 121, "data_date_range": 4}]),
                headers=headers,
                timeout=self.timeout,
            )
            if resp2.status_code == 200 and resp2.text:
                parsed = parse_analytics_insights(resp2.json())
        if parsed.get("views_30d") is None and parsed.get("views_365d") is None:
            sc = data.get("status_code") if isinstance(data, dict) else None
            return parsed, f"analytics empty/status_code={sc}"
        return parsed, None

    def _fetch_all_video_totals(
        self,
        session: requests.Session,
        max_pages: int = ITEM_LIST_MAX_PAGES,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        csrf = self._get_cookie_value("tt_csrf_token") or self._get_cookie_value("csrf_token")
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Referer": "https://www.tiktok.com/",
            "Origin": "https://www.tiktok.com",
            "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";q=0.99',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "agw-js-conv": "str",
        }
        if csrf:
            headers["X-Secsdk-Csrf-Token"] = csrf

        cursor = 0
        seen_ids = set()
        total_views = 0
        total_likes = 0
        total_comments = 0
        total_shares = 0
        scanned_count = 0
        truncated = False

        for _ in range(max(1, max_pages)):
            body = {
                "cursor": cursor,
                "size": ITEM_LIST_PAGE_SIZE,
                "query": {
                    "sort_orders": [{"field_name": "post_time", "order": 2}],
                    "conditions": [],
                    "is_recent_posts": False,
                },
            }
            resp = session.post(ITEM_LIST_URL, json=body, headers=headers, timeout=self.timeout)
            if resp.status_code != 200 or not resp.text:
                return None, f"item_list HTTP {resp.status_code}"
            try:
                data = resp.json()
            except Exception as exc:
                return None, f"item_list invalid JSON ({exc})"

            sc = data.get("status_code") if isinstance(data, dict) else None
            if sc is not None and _safe_int(sc) != 0:
                msg = str(data.get("status_msg") or "")
                return None, f"item_list API {sc}: {msg}".strip()

            batch = data.get("item_list") if isinstance(data, dict) else None
            if batch is None and isinstance(data, dict):
                batch = data.get("itemList")
            if not isinstance(batch, list):
                return None, "item_list schema missing list"

            for item in batch:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("item_id") or item.get("id") or "").strip()
                if iid:
                    if iid in seen_ids:
                        continue
                    seen_ids.add(iid)
                scanned_count += 1
                total_views += _safe_int(item.get("play_count")) or 0
                total_likes += _safe_int(item.get("like_count")) or 0
                total_comments += _safe_int(item.get("comment_count")) or 0
                total_shares += _safe_int(item.get("share_count")) or 0

            has_more = bool(data.get("has_more") or data.get("hasMore"))
            if not has_more:
                truncated = False
                break

            next_cursor = data.get("cursor") if data.get("cursor") is not None else data.get("max_cursor")
            try:
                next_cursor_int = int(next_cursor)
            except (TypeError, ValueError):
                truncated = True
                break
            if next_cursor_int == cursor or not batch:
                truncated = bool(has_more)
                break
            cursor = next_cursor_int
        else:
            truncated = True

        return {
            "total_views_videos": total_views,
            "total_likes_videos": total_likes,
            "total_comments_videos": total_comments,
            "total_shares_videos": total_shares,
            "scanned_video_count": scanned_count,
            "truncated": truncated,
        }, None

    def fetch_metrics(
        self,
        include_totals: bool = True,
        known_uid: Optional[str] = None,
        cached_total_views: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Thu thập đồng thời ID, Follow, Counter, Analytics (30D/365D) và Tổng Views toàn kênh qua HTTP.
        Không mở trình duyệt, không ghi đĩa trực tiếp.
        """
        errors: List[str] = []
        result: Dict[str, Any] = {
            "ok": False,
            "auth_state": "UNKNOWN",
            "uid": "",
            "unique_id": "",
            "nickname": "",
            "region": "",
            "sec_uid": "",
            "is_private": None,
            "follower_count": None,
            "following_count": None,
            "video_count": None,
            "video_count_total": None,
            "views_30d": None,
            "views_28d": None,
            "views_7d": None,
            "views_60d": None,
            "views_365d": None,
            "likes_30d": None,
            "comments_30d": None,
            "shares_30d": None,
            "total_views": None,
            "total_views_videos": None,
            "total_views_source": "none",
            "total_views_truncated": False,
            "total_views_cache": None,
            "total_views_cache_hit": False,
            "errors": errors,
        }

        if not self.has_sessionid():
            result["auth_state"] = "NOT_LOGGED_IN"
            errors.append(self._cookie_msg or "Missing sessionid cookie")
            return result

        session = self._build_session()
        hint_region = (
            str(self.config.get("region") or "").strip().upper()
            or self._get_cookie_value("store-country-code").upper()
            or "US"
        )
        effective_uid = str(known_uid or self.config.get("tiktok_user_id") or "").strip()
        cache_time_fresh = include_totals and is_total_views_cache_valid(cached_total_views, None, None)

        def _safe_call(label: str, fn, *args):
            try:
                return fn(*args)
            except requests.exceptions.ProxyError as exc:
                errors.append(f"{label}: ProxyError {exc}")
                return None
            except requests.exceptions.Timeout:
                errors.append(f"{label}: Timeout")
                return None
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {exc}")
                return None

        user_res: Optional[Dict[str, Any]] = None
        follow_res = (None, None, None)
        counter_res = (None, None, None)
        analytics_res: Tuple[Dict[str, Any], Optional[str]] = ({}, None)
        totals_res: Tuple[Optional[Dict[str, Any]], Optional[str]] = (None, None)

        if effective_uid:
            # 1-Wave Parallel: chạy đồng thời tất cả API ngay từ đợt 1
            with ThreadPoolExecutor(max_workers=5) as executor:
                fut_user = executor.submit(_safe_call, "web/user", self._fetch_user_profile, session)
                fut_follow = executor.submit(_safe_call, "follow", self._fetch_follow_count, session, effective_uid)
                fut_counter = executor.submit(_safe_call, "counter", self._fetch_counter, session, effective_uid)
                fut_analytics = executor.submit(_safe_call, "analytics", self._fetch_analytics, session, hint_region)
                fut_totals = (
                    executor.submit(_safe_call, "item_list", self._fetch_all_video_totals, session)
                    if (include_totals and not cache_time_fresh)
                    else None
                )
                user_res = fut_user.result()
                follow_res = fut_follow.result() or (None, None, None)
                counter_res = fut_counter.result() or (None, None, None)
                analytics_res = fut_analytics.result() or ({}, None)
                if fut_totals is not None:
                    totals_res = fut_totals.result() or (None, None)
        else:
            user_res = _safe_call("web/user", self._fetch_user_profile, session)
            if isinstance(user_res, dict) and user_res.get("expired"):
                result["auth_state"] = "EXPIRED"
                errors.append(str(user_res.get("error") or "SESSION_INVALID"))
                return result
            parsed_user = user_res.get("user") if isinstance(user_res, dict) and user_res.get("ok") else {}
            effective_uid = str((parsed_user or {}).get("uid") or "").strip()
            actual_region = str((parsed_user or {}).get("region") or hint_region).upper()
            with ThreadPoolExecutor(max_workers=4) as executor:
                fut_follow = (
                    executor.submit(_safe_call, "follow", self._fetch_follow_count, session, effective_uid)
                    if effective_uid
                    else None
                )
                fut_counter = (
                    executor.submit(_safe_call, "counter", self._fetch_counter, session, effective_uid)
                    if effective_uid
                    else None
                )
                fut_analytics = executor.submit(_safe_call, "analytics", self._fetch_analytics, session, actual_region)
                fut_totals = (
                    executor.submit(_safe_call, "item_list", self._fetch_all_video_totals, session)
                    if (include_totals and not cache_time_fresh)
                    else None
                )
                if fut_follow is not None:
                    follow_res = fut_follow.result() or (None, None, None)
                if fut_counter is not None:
                    counter_res = fut_counter.result() or (None, None, None)
                analytics_res = fut_analytics.result() or ({}, None)
                if fut_totals is not None:
                    totals_res = fut_totals.result() or (None, None)

        if isinstance(user_res, dict) and user_res.get("expired"):
            result["auth_state"] = "EXPIRED"
            errors.append(str(user_res.get("error") or "SESSION_INVALID"))
            return result

        if isinstance(user_res, dict) and user_res.get("ok"):
            u = user_res["user"]
            result["auth_state"] = "VALID"
            actual_uid = str(u.get("uid") or "").strip()
            result["uid"] = actual_uid
            result["unique_id"] = str(u.get("uniqueId") or "")
            result["nickname"] = str(u.get("nickName") or "")
            result["region"] = str(u.get("region") or hint_region)
            result["sec_uid"] = str(u.get("secUid") or "")
            result["is_private"] = user_res.get("is_private")

            # Nếu config từng lưu UID cũ khác với UID thật mới nhận được -> gọi lại follow & counter theo UID thật
            if actual_uid and effective_uid and actual_uid != effective_uid:
                follow_res = _safe_call("follow_refresh", self._fetch_follow_count, session, actual_uid) or (None, None, None)
                counter_res = _safe_call("counter_refresh", self._fetch_counter, session, actual_uid) or (None, None, None)
            elif actual_uid:
                effective_uid = actual_uid
        elif isinstance(user_res, dict) and user_res.get("error"):
            errors.append(str(user_res["error"]))

        fol_cnt, following_cnt, fol_err = follow_res
        if fol_err:
            errors.append(fol_err)
        result["follower_count"] = fol_cnt
        result["following_count"] = following_cnt

        item_cnt, total_item_cnt, cnt_err = counter_res
        if cnt_err:
            errors.append(cnt_err)
        result["video_count"] = item_cnt
        result["video_count_total"] = total_item_cnt

        a_data, a_err = analytics_res
        if a_err:
            errors.append(a_err)
        if a_data:
            for key in (
                "views_30d", "views_28d", "views_7d", "views_60d", "views_365d",
                "likes_30d", "comments_30d", "shares_30d",
            ):
                result[key] = a_data.get(key)
            if result["auth_state"] == "UNKNOWN" and a_data.get("views_30d") is not None:
                result["auth_state"] = "VALID"

        if include_totals:
            if cache_time_fresh and is_total_views_cache_valid(cached_total_views, item_cnt, total_item_cnt):
                result["total_views_cache_hit"] = True
                result["total_views_videos"] = _safe_int(cached_total_views.get("total_views_videos"))
                result["total_views_truncated"] = bool(cached_total_views.get("truncated"))
                result["total_views_cache"] = dict(cached_total_views)
            else:
                if totals_res == (None, None) and cache_time_fresh:
                    totals_res = _safe_call("item_list", self._fetch_all_video_totals, session) or (None, None)
                tot_data, tot_err = totals_res
                if tot_err:
                    errors.append(tot_err)
                if isinstance(tot_data, dict):
                    vid_views = _safe_int(tot_data.get("total_views_videos"))
                    result["total_views_videos"] = vid_views
                    result["total_views_truncated"] = bool(tot_data.get("truncated"))
                    if result["video_count"] is None:
                        result["video_count"] = _safe_int(tot_data.get("scanned_video_count"))
                    now_ts = time.time()
                    result["total_views_cache"] = {
                        "total_views_videos": vid_views,
                        "total_likes_videos": _safe_int(tot_data.get("total_likes_videos")),
                        "total_comments_videos": _safe_int(tot_data.get("total_comments_videos")),
                        "total_shares_videos": _safe_int(tot_data.get("total_shares_videos")),
                        "scanned_video_count": _safe_int(tot_data.get("scanned_video_count")),
                        "counter_item_count": item_cnt,
                        "counter_total_item_count": total_item_cnt,
                        "truncated": bool(tot_data.get("truncated")),
                        "updated_ts": now_ts,
                        "updated_at": datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S"),
                    }

        total_val, total_src = compute_total_views_option_a(
            result["total_views_videos"],
            result["views_365d"],
        )
        result["total_views"] = total_val
        result["total_views_source"] = total_src

        result["ok"] = any(
            v is not None
            for v in (
                result["views_30d"],
                result["follower_count"],
                result["total_views"],
            )
        ) or bool(result["uid"])
        return result
