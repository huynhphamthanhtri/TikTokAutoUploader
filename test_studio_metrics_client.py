# -*- coding: utf-8 -*-
"""
test_studio_metrics_client.py - Kiểm thử toàn diện cho Studio HTTP Metrics Engine (Option A + A).

Tuân thủ AGENTS.md:
- Fixture mô phỏng phản hồi thật đã ghi nhận từ profile RT 1 (2026-12-04).
- Mọi kiểm thử đều cô lập đĩa bằng tmp_path / TemporaryDirectory và mock HTTP, tuyệt đối không ghi configs.json thật.
"""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from check_features.services.cookie_extractor import CookieExtractor, _CHROMIUM_EPOCH_OFFSET_SECONDS
from check_features.services.studio_metrics_client import (
    TikTokStudioMetricsClient,
    compute_total_views_option_a,
    is_total_views_cache_valid,
    parse_analytics_insights,
    parse_counter_summary,
    parse_follow_relation_count,
)
from tiktok_analytics import format_views_follow_badge
from tiktok_analytics_client import TikTokAnalyticsClient


def _build_rt1_365d_insights_payload() -> dict:
    """
    Fixture tái hiện chính xác chuỗi analytics/insights ddr=4 trên profile RT 1:
    - 365 điểm (1 điểm/ngày)
    - 28 ngày cuối tổng = 119 (ZBETA ddr=2 bị hụt mất ngày thứ -29)
    - Ngày thứ -29 có 22 views -> 30 ngày cuối tổng = 141 (Option A)
    - Toàn 365 ngày tổng = 1,106 (gồm cả view video đã xóa)
    """
    base_ts = 1764806400  # mốc ngày bất kỳ tăng đều 86400s
    daily_views = [0] * 365
    # Đưa phần chênh lịch sử (1106 - 141 = 965) vào khoảng 40..55 ngày trước
    daily_views[310] = 788
    daily_views[315] = 177
    # Đúng ngày thứ 29 trước (index 335 = -30, tức là nằm trong 30D nhưng ngoài 28D)
    daily_views[335] = 22
    # 28 ngày cuối (index 337..364) tổng = 119
    recent_28 = [5, 12, 29, 28, 26, 14, 2, 0, 0, 2, 0, 0, 0, 0, 0, 0, 1]
    for offset, v in enumerate(recent_28):
        daily_views[337 + offset] = v

    list_items = [
        {"message": {"data_source": 2, "status": 1, "timestamp": base_ts + i * 86400}, "value": v}
        for i, v in enumerate(daily_views)
    ]
    likes_items = [
        {"message": {"timestamp": base_ts + i * 86400}, "value": (2 if i == 340 else 0)}
        for i in range(365)
    ]
    comments_items = [
        {"message": {"timestamp": base_ts + i * 86400}, "value": (1 if i == 340 else 0)}
        for i in range(365)
    ]
    shares_items = [
        {"message": {"timestamp": base_ts + i * 86400}, "value": 0}
        for i in range(365)
    ]
    return {
        "status_code": 0,
        "analytics_overview_views": {
            "total": {"message": {"data_source": 2, "status": 1}, "value": 1106},
            "list": {"message": {"data_source": 2, "status": 1}, "value": list_items},
        },
        "analytics_overview_likes": {"total": {"value": 10}, "list": {"value": likes_items}},
        "analytics_overview_comments": {"total": {"value": 3}, "list": {"value": comments_items}},
        "analytics_overview_shares": {"total": {"value": 0}, "list": {"value": shares_items}},
    }


def _rt1_web_user_payload() -> dict:
    return {
        "statusCode": 0,
        "userId": "7697274054550815758",
        "userExtra": {"isPrivate": False, "isU16": False, "isVerified": False},
        "userBaseInfo": {
            "BaseResp": {"StatusCode": 0, "StatusMessage": ""},
            "UserProfile": {
                "UserBase": {
                    "Id": "7697274054550815758",
                    "UniqId": "giannpbsljf",
                    "NickName": "giannpbsljf",
                    "SecUid": "MS4wLjABAAAA_TEST_SEC_UID",
                    "Region": {"Region": "MX", "RegistrationCountry": "us", "SystemRegion": "MX"},
                }
            },
        },
    }


class TestStudioMetricsParsing(unittest.TestCase):
    """Kiểm tra bóc tách chính xác schema thật của từng API TikTok Studio."""

    def test_parse_follow_and_counter_uid_keyed_string_dicts(self):
        follow_raw = {
            "FollowingCount": {"7697274054550815758": "0"},
            "FollowerCount": {"7697274054550815758": "1"},
            "FriendCount": {},
            "BaseResp": {"StatusMessage": "", "StatusCode": 0},
        }
        fol, following = parse_follow_relation_count(follow_raw, "7697274054550815758")
        self.assertEqual(fol, 1)
        self.assertEqual(following, 0)

        counter_raw = {
            "NameSpace": "aweme_user_stats",
            "CountData": {
                "7697274054550815758": {"item_count": "14", "total_item_count": "41"}
            },
            "BaseResp": {"StatusMessage": "success", "StatusCode": 0},
        }
        ic, tc = parse_counter_summary(counter_raw, "7697274054550815758")
        self.assertEqual(ic, 14)
        self.assertEqual(tc, 41)

        # Lỗi BaseResp khác 0 phải bị từ chối
        err_follow = {"FollowerCount": {"7697274054550815758": "0"}, "BaseResp": {"StatusCode": 10001}}
        self.assertEqual(parse_follow_relation_count(err_follow, "7697274054550815758"), (None, None))

    def test_parse_analytics_insights_exact_30d_vs_28d_option_a(self):
        payload = _build_rt1_365d_insights_payload()
        parsed = parse_analytics_insights(payload)

        # Regression: ZBETA dùng ddr=2 ra 119 (28 ngày), Option A cắt lát đúng 30 ngày ra 141
        self.assertEqual(parsed["views_28d"], 119)
        self.assertEqual(parsed["views_30d"], 141)
        self.assertEqual(parsed["views_60d"], 1106)
        self.assertEqual(parsed["views_365d"], 1106)
        self.assertEqual(parsed["likes_30d"], 2)
        self.assertEqual(parsed["comments_30d"], 1)
        self.assertEqual(parsed["shares_30d"], 0)
        self.assertEqual(parsed["days_points"], 365)

    def test_compute_total_views_option_a_handles_deleted_and_old_videos(self):
        # Kênh đã xóa video cũ (item_list=0, 365d=1106) -> Option A lấy 1106 từ analytics_365d
        val1, src1 = compute_total_views_option_a(0, 1106)
        self.assertEqual((val1, src1), (1106, "analytics_365d"))

        # Kênh có video đăng > 1 năm vẫn còn view (item_list=50000, 365d=1106) -> lấy 50000 từ item_list
        val2, src2 = compute_total_views_option_a(50000, 1106)
        self.assertEqual((val2, src2), (50000, "item_list"))

        # Thiếu cả 2 -> (None, "none"), tuyệt đối không bịa số 0
        self.assertEqual(compute_total_views_option_a(None, None), (None, "none"))

    def test_total_views_cache_validation_and_invalidation(self):
        now = 1_800_000_000.0
        cache = {
            "total_views_videos": 127537,
            "counter_item_count": 14,
            "counter_total_item_count": 41,
            "updated_ts": now - 120,
        }
        self.assertTrue(is_total_views_cache_valid(cache, 14, 41, now_ts=now))
        # Hết hạn > 900s
        self.assertFalse(is_total_views_cache_valid(cache, 14, 41, now_ts=now + 900))
        # Số video thay đổi (khắc phục bug mismatch của ZBETA)
        self.assertFalse(is_total_views_cache_valid(cache, 15, 41, now_ts=now))
        self.assertFalse(is_total_views_cache_valid(cache, 14, 42, now_ts=now))


class TestCookieExtractorDomainAndExpiry(unittest.TestCase):
    """Kiểm tra lọc cookie hết hạn và ưu tiên domain www.tiktok.com / .tiktok.com."""

    def test_filters_expired_and_prioritizes_primary_tiktok_domain(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            net_dir = root / "Default" / "Network"
            net_dir.mkdir(parents=True, exist_ok=True)
            db_path = net_dir / "Cookies"

            now_unix = time.time()
            future_exp = int((now_unix + 86400 + _CHROMIUM_EPOCH_OFFSET_SECONDS) * 1_000_000)
            past_exp = int((now_unix - 3600 + _CHROMIUM_EPOCH_OFFSET_SECONDS) * 1_000_000)

            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE cookies (
                    creation_utc INTEGER NOT NULL,
                    host_key TEXT NOT NULL,
                    top_frame_site_key TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    encrypted_value BLOB NOT NULL DEFAULT x'',
                    path TEXT NOT NULL DEFAULT '/',
                    expires_utc INTEGER NOT NULL DEFAULT 0
                )
            """)
            rows = [
                (".tiktok.com", "sessionid", "live_sid", future_exp),
                (".tiktok.com", "tt_csrf_token", "session_csrf", 0),  # expires_utc=0 = session cookie hợp lệ
                (".tiktok.com", "expired_tok", "dead_val", past_exp),
                (".tiktokw.us", "msToken", "wrong_us_mstoken", future_exp),
                (".tiktok.com", "msToken", "dot_tiktok_mstoken", future_exp),
                ("www.tiktok.com", "msToken", "www_mstoken_wins", future_exp),
            ]
            for hk, nm, val, exp in rows:
                conn.execute(
                    "INSERT INTO cookies (creation_utc, host_key, name, value, expires_utc) VALUES (1, ?, ?, ?, ?)",
                    (hk, nm, val, exp),
                )
            conn.commit()
            conn.close()

            cfg = {"browser_profile_path": str(root)}
            ok_e, entries, _ = CookieExtractor.extract_cookie_entries(cfg)
            self.assertTrue(ok_e)
            entry_names = [e["name"] for e in entries]
            self.assertNotIn("expired_tok", entry_names)
            self.assertIn("tt_csrf_token", entry_names)
            self.assertEqual(sum(1 for e in entries if e["name"] == "msToken"), 3)

            ok_m, _, cmap, _ = CookieExtractor.extract_cookies(cfg)
            self.assertTrue(ok_m)
            self.assertNotIn("expired_tok", cmap)
            self.assertEqual(cmap["tt_csrf_token"], "session_csrf")
            # Header phẳng phải ưu tiên www.tiktok.com thay vì .tiktokw.us
            self.assertEqual(cmap["msToken"], "www_mstoken_wins")


class TestTikTokStudioMetricsClientFlow(unittest.TestCase):
    """Kiểm tra luồng 1-Wave Parallel, phân trang đa page, mã lỗi 20001 và tích hợp TikTokAnalyticsClient."""

    def _make_resp(self, status_code: int, payload: dict) -> MagicMock:
        r = MagicMock()
        r.status_code = status_code
        r.text = json.dumps(payload)
        r.json.return_value = payload
        return r

    def test_fetch_metrics_full_pagination_and_dedup(self):
        cfg = {
            "cookie_str": "sessionid=valid_sid_rt1; tt_csrf_token=csrf_rt1; store-country-code=us",
            "user_agent": "Mozilla/5.0 Test",
            "tiktok_user_id": "7697274054550815758",
        }
        insights_raw = _build_rt1_365d_insights_payload()

        def fake_get(url, params=None, headers=None, timeout=15):
            if "tiktokstudio/api/web/user" in url:
                return self._make_resp(200, _rt1_web_user_payload())
            if "multiGetFollowRelationCount" in url:
                return self._make_resp(200, {"FollowerCount": {"7697274054550815758": "1234"}, "FollowingCount": {"7697274054550815758": "5"}, "BaseResp": {"StatusCode": 0}})
            if "getHashCount" in url:
                return self._make_resp(200, {"CountData": {"7697274054550815758": {"item_count": "3", "total_item_count": "10"}}, "BaseResp": {"StatusCode": 0}})
            if "analytics/insights" in url:
                return self._make_resp(200, insights_raw)
            raise AssertionError(f"Unexpected GET {url}")

        def fake_post(url, json=None, headers=None, timeout=15):
            self.assertEqual(headers.get("agw-js-conv"), "str")
            self.assertEqual(headers.get("X-Secsdk-Csrf-Token"), "csrf_rt1")
            cur = (json or {}).get("cursor")
            if cur == 0:
                return self._make_resp(200, {
                    "status_code": 0,
                    "has_more": True,
                    "cursor": 2,
                    "item_list": [
                        {"item_id": "v1", "play_count": "1000", "like_count": "50", "comment_count": "5", "share_count": "2"},
                        {"item_id": "v2", "play_count": "500", "like_count": "10", "comment_count": "1", "share_count": "0"},
                    ],
                })
            # Trang 2 cố tình chứa 1 item trùng v2 để test dedup
            return self._make_resp(200, {
                "status_code": 0,
                "has_more": False,
                "cursor": 3,
                "item_list": [
                    {"item_id": "v2", "play_count": "500", "like_count": "10", "comment_count": "1", "share_count": "0"},
                    {"item_id": "v3", "play_count": "2000", "like_count": "90", "comment_count": "8", "share_count": "4"},
                ],
            })

        with patch("requests.Session.get", side_effect=fake_get), patch("requests.Session.post", side_effect=fake_post):
            res = TikTokStudioMetricsClient("RT 1", cfg).fetch_metrics(include_totals=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["uid"], "7697274054550815758")
        self.assertEqual(res["unique_id"], "giannpbsljf")
        self.assertEqual(res["follower_count"], 1234)
        self.assertEqual(res["views_30d"], 141)
        self.assertEqual(res["total_views_videos"], 3500)
        self.assertEqual(res["total_views"], 3500)
        self.assertEqual(res["total_views_source"], "item_list")
        self.assertFalse(res["total_views_truncated"])
        self.assertEqual(res["total_views_cache"]["scanned_video_count"], 3)

    def test_20001_user_not_found_marks_expired_without_fake_zero(self):
        cfg = {"cookie_str": "sessionid=dead_sid", "user_agent": "UA"}
        expired_resp = self._make_resp(200, {
            "statusCode": 0,
            "userBaseInfo": {"BaseResp": {"StatusCode": 20001, "StatusMessage": "user not found"}},
        })
        with patch("requests.Session.get", return_value=expired_resp):
            res = TikTokStudioMetricsClient("DeadProf", cfg).fetch_metrics(include_totals=True)

        self.assertFalse(res["ok"])
        self.assertEqual(res["auth_state"], "EXPIRED")
        self.assertIsNone(res["views_30d"])
        self.assertIsNone(res["follower_count"])
        self.assertIsNone(res["total_views"])

    def test_analytics_client_uses_http_primary_without_opening_browser(self):
        cfg = {
            "cookie_str": "sessionid=valid_sid_rt1; tt_csrf_token=csrf_rt1",
            "tiktok_id": "user_old_name",
            "tiktok_user_id": "7697274054550815758",
        }
        insights_raw = _build_rt1_365d_insights_payload()

        def fake_get(url, params=None, headers=None, timeout=15):
            if "tiktokstudio/api/web/user" in url:
                return self._make_resp(200, _rt1_web_user_payload())
            if "multiGetFollowRelationCount" in url:
                return self._make_resp(200, {"FollowerCount": {"7697274054550815758": "1"}, "FollowingCount": {"7697274054550815758": "0"}, "BaseResp": {"StatusCode": 0}})
            if "getHashCount" in url:
                return self._make_resp(200, {"CountData": {"7697274054550815758": {"item_count": "14", "total_item_count": "41"}}, "BaseResp": {"StatusCode": 0}})
            if "analytics/insights" in url:
                return self._make_resp(200, insights_raw)
            raise AssertionError(f"Unexpected GET {url}")

        def fake_post(url, json=None, headers=None, timeout=15):
            return self._make_resp(200, {
                "status_code": 0,
                "has_more": False,
                "cursor": 50,
                "item_list": [{"item_id": "1", "play_count": "0", "like_count": "0", "comment_count": "0", "share_count": "0"}],
            })

        with patch("browser_patchright_glue.open_session") as mock_open, \
             patch("requests.Session.get", side_effect=fake_get), \
             patch("requests.Session.post", side_effect=fake_post):
            res = TikTokAnalyticsClient("RT 1", cfg).fetch_analytics()

        mock_open.assert_not_called()
        self.assertEqual(res["state"], "SUCCESS")
        self.assertEqual(res["calculation_source"], "HTTP_STUDIO_ANALYTICS")
        self.assertEqual(res["views_30d"], 141)
        self.assertEqual(res["total_views"], 1106)
        self.assertEqual(res["total_views_source"], "analytics_365d")
        self.assertEqual(res["follower_count"], 1)
        self.assertEqual(res["unique_id"], "giannpbsljf")

    def test_format_views_follow_badge_with_total_views(self):
        self.assertEqual(format_views_follow_badge(125400, 15200), "👁️ 125.4K  |  👥 15.2K")
        self.assertEqual(format_views_follow_badge(141, 1, total_views=1106), "👁️ 141 (Σ 1.1K)  |  👥 1")
        self.assertEqual(format_views_follow_badge(None, 1, total_views=1106), "👁️ — (Σ 1.1K)  |  👥 1")
