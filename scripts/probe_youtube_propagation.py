"""Read-only Stage 1 propagation-lag probe (Bước 2.0).

Đo chính xác độ trễ (ms) lần đầu tiên một video YouTube mới xuất hiện trên 3 nguồn:
  1. YouTube Data API v3: activities.list (1 unit/call)
  2. YouTube Data API v3: playlistItems.list (1 unit/call)
  3. Innertube browse Shorts tab (0 quota)
  4. YouTube RSS feeds/videos.xml (0 quota)

An toàn tuyệt đối:
- KHÔNG in raw API key (AIza...).
- KHÔNG ghi đè bất kỳ file cấu hình live nào.
"""

from __future__ import annotations

import argparse
import json
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

API_BASE = "https://www.googleapis.com/youtube/v3"
INNERTUBE_BROWSE_URL = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
RSS_URL_TMPL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
VIDEO_ID_RE = re.compile(r'"videoId":"([A-Za-z0-9_-]{11})"')


def _load_api_keys(cfg_path: Path) -> List[str]:
    if not cfg_path.exists():
        return []
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    out: List[str] = []
    for item in raw.get("api_keys") or []:
        k = item.get("key") if isinstance(item, dict) else item
        k = str(k or "").strip()
        if k:
            out.append(k)
    return out


def _channel_to_uploads(cid: str) -> str:
    return ("UU" + cid[2:]) if cid.startswith("UC") and len(cid) > 2 else cid


def _poll_activities(sess: requests.Session, cid: str, key: str) -> Tuple[Optional[str], float, int]:
    t0 = time.perf_counter()
    r = sess.get(
        f"{API_BASE}/activities",
        params={
            "part": "contentDetails",
            "channelId": cid,
            "maxResults": 1,
            "fields": "items/contentDetails/upload/videoId",
            "key": key,
        },
        timeout=5.0,
    )
    ms = (time.perf_counter() - t0) * 1000.0
    vid = None
    if r.status_code == 200:
        items = (r.json() or {}).get("items") or []
        if items:
            vid = (((items[0].get("contentDetails") or {}).get("upload") or {}).get("videoId"))
    return vid, ms, r.status_code


def _poll_playlist_items(sess: requests.Session, cid: str, key: str) -> Tuple[Optional[str], float, int]:
    t0 = time.perf_counter()
    r = sess.get(
        f"{API_BASE}/playlistItems",
        params={
            "part": "contentDetails",
            "playlistId": _channel_to_uploads(cid),
            "maxResults": 1,
            "fields": "items/contentDetails(videoId,videoPublishedAt)",
            "key": key,
        },
        timeout=5.0,
    )
    ms = (time.perf_counter() - t0) * 1000.0
    vid = None
    if r.status_code == 200:
        items = (r.json() or {}).get("items") or []
        if items:
            vid = (items[0].get("contentDetails") or {}).get("videoId")
    return vid, ms, r.status_code


def _poll_innertube_browse(sess: requests.Session, cid: str) -> Tuple[Optional[str], float, int]:
    t0 = time.perf_counter()
    r = sess.post(
        INNERTUBE_BROWSE_URL,
        json={
            "browseId": cid,
            "params": "EgZzaG9ydHPyBgUKA5oBAA%3D%3D",
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20250101.00.00",
                    "hl": "en",
                    "gl": "US",
                }
            },
        },
        timeout=5.0,
    )
    ms = (time.perf_counter() - t0) * 1000.0
    vid = None
    if r.status_code == 200:
        m = VIDEO_ID_RE.search(r.text)
        if m:
            vid = m.group(1)
    return vid, ms, r.status_code


def _poll_rss(sess: requests.Session, cid: str) -> Tuple[Optional[str], float, int]:
    t0 = time.perf_counter()
    r = sess.get(RSS_URL_TMPL.format(cid), timeout=5.0)
    ms = (time.perf_counter() - t0) * 1000.0
    vid = None
    if r.status_code == 200:
        try:
            root = ET.fromstring(r.text)
            ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
            el = root.find("atom:entry/yt:videoId", ns)
            if el is not None and el.text:
                vid = el.text.strip()
        except ET.ParseError:
            pass
    return vid, ms, r.status_code


def run_probe(channel_id: str, interval: float = 0.5, duration: float = 120.0, config_path: str = "youtube_config.json") -> None:
    keys = _load_api_keys(Path(config_path))
    if not keys:
        print("WARN: Khong tim thay API key trong youtube_config.json; chi do Innertube + RSS.")
    sess = requests.Session()
    key_idx = 0

    def _next_key() -> Optional[str]:
        nonlocal key_idx
        if not keys:
            return None
        k = keys[key_idx % len(keys)]
        key_idx += 1
        return k

    def _sample_once() -> Dict[str, Tuple[Optional[str], float, int]]:
        k_act = _next_key()
        k_pl = _next_key()
        out: Dict[str, Tuple[Optional[str], float, int]] = {}
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {
                "innertube_shorts": ex.submit(_poll_innertube_browse, sess, channel_id),
                "rss": ex.submit(_poll_rss, sess, channel_id),
            }
            if k_act:
                futs["api_activities"] = ex.submit(_poll_activities, sess, channel_id, k_act)
            if k_pl:
                futs["api_playlistItems"] = ex.submit(_poll_playlist_items, sess, channel_id, k_pl)
            for name, fut in futs.items():
                try:
                    out[name] = fut.result()
                except Exception:
                    out[name] = (None, -1.0, 0)
        return out

    baseline_res = _sample_once()
    baseline_vids: Dict[str, Optional[str]] = {k: v[0] for k, v in baseline_res.items()}
    print(f"[{datetime.now(timezone.utc).isoformat()}] Baseline channel={channel_id} keys={len(keys)}:")
    for name, (vid, ms, code) in baseline_res.items():
        print(f"  {name:18s}: vid={vid} rtt={ms:.0f}ms http={code}")

    print(f"\nDang theo doi trong {duration:.0f}s (chu ky {interval:.2f}s) — hay dang video test ngay bay gio...")
    first_seen: Dict[str, Tuple[str, float, str]] = {}
    t_end = time.monotonic() + duration
    first_overall_mono: Optional[float] = None
    while time.monotonic() < t_end:
        t_tick = time.monotonic()
        snap = _sample_once()
        now_iso = datetime.now(timezone.utc).isoformat()
        for name, (vid, ms, code) in snap.items():
            if code == 200 and vid and vid != baseline_vids.get(name) and name not in first_seen:
                if first_overall_mono is None:
                    first_overall_mono = time.monotonic()
                delta_ms = (time.monotonic() - first_overall_mono) * 1000.0
                first_seen[name] = (vid, delta_ms, now_iso)
                print(f"  [FIRST] {name:18s} vid={vid} +{delta_ms:6.0f}ms (rtt={ms:.0f}ms) at {now_iso}")
        if first_seen and len(first_seen) >= len(baseline_res):
            break
        sleep_s = max(0.05, interval - (time.monotonic() - t_tick))
        time.sleep(sleep_s)

    print("\n=== KET QUA SO SANH PROPAGATION LAG ===")
    if not first_seen:
        print("Khong phat hien video moi trong khoang thoi gian do.")
        return
    for name, (vid, delta_ms, iso) in sorted(first_seen.items(), key=lambda kv: kv[1][1]):
        print(f"  {name:18s}: +{delta_ms:6.0f}ms  vid={vid}  at {iso}")


def main() -> None:
    p = argparse.ArgumentParser(description="Read-only YouTube Stage 1 propagation lag probe")
    p.add_argument("--channel", default="UCaaFDideMQlPqtZized4kIQ", help="YouTube Channel ID (UC...)")
    p.add_argument("--interval", type=float, default=0.5, help="Poll interval in seconds")
    p.add_argument("--duration", type=float, default=120.0, help="Max probe duration in seconds")
    p.add_argument("--config", default="youtube_config.json", help="Path to youtube_config.json")
    args = p.parse_args()
    run_probe(args.channel, interval=args.interval, duration=args.duration, config_path=args.config)


if __name__ == "__main__":
    main()
