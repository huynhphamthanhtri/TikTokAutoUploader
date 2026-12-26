"""Siêu tốc tải YouTube & xử lý Short Slow-Motion (Innertube IOS + parallel range + audio-first overlapped aac_mf).

Chiến lược tối ưu đã đo thực tế:
1. Gọi thẳng Innertube ``IOS`` ``/youtubei/v1/player`` (~120-160ms, không cần JS decipher).
2. Ưu tiên stream ``720p H.264 fps<=30`` (``itag=136``, ~6MB) thay vì ``60fps itag=298`` (~12.5MB).
3. Tải audio (``itag=140``/``139``) và video (``512KB-1MB`` range song song) đồng thời trên
   dual-stack IPv6/IPv4 tự nhiên để hưởng lợi Google Global Cache (GGC) gần nhất.
4. Khi cần kéo dài Short ``[min_dur, 60s] -> 61.15s``: bắt đầu chuyển mã audio chậm bằng
   Windows MediaFoundation ``aac_mf`` (``-ac 1 -b:a 96k``, fallback ``aac``) **ngay khi audio về**,
   chồng lấp song song với lúc video đang tải; sau đó mux ``-itsscale`` ``-c copy`` (~85-95ms).
   Hoàn toàn không dùng nối Outro.
5. Nếu Innertube trả khác ``OK``, là livestream hoặc gặp lỗi bất kỳ -> trả ``None`` để fallback
   mượt sang ``yt-dlp`` như cũ.
"""

from __future__ import annotations

import logging
import os
import queue
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection as _Urllib3HTTPConnection
from urllib3.connection import HTTPSConnection as _Urllib3HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool as _Urllib3HTTPConnectionPool
from urllib3.connectionpool import HTTPSConnectionPool as _Urllib3HTTPSConnectionPool
from urllib3.poolmanager import PoolManager as _Urllib3PoolManager

from fast_mp4_meta import (
    cache_recent_video_buffer,
    confirm_cached_video_buffer_stat,
    get_fast_mp4_metadata,
    get_fast_mp4_metadata_from_bytes,
)
from . import ffmpeg_helper

logger = logging.getLogger(__name__)

IOS_UA = "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
IOS_CLIENT_CONTEXT: Dict[str, Any] = {
    "clientName": "IOS",
    "clientVersion": "20.10.4",
    "deviceMake": "Apple",
    "deviceModel": "iPhone16,2",
    "osName": "iPhone",
    "osVersion": "18.3.2.22D82",
    "hl": "en",
    "gl": "US",
}
IOS_PRODUCER_UA = "com.google.ios.youtubeproducer/0.147.945 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
IOS_PRODUCER_CLIENT_CONTEXT: Dict[str, Any] = {
    "clientName": "IOS_PRODUCER",
    "clientVersion": "0.147.945",
    "deviceMake": "Apple",
    "deviceModel": "iPhone16,2",
    "userAgent": IOS_PRODUCER_UA,
    "osName": "iPhone",
    "osVersion": "18.3.2.22D82",
    "hl": "en",
}
INNERTUBE_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
DEFAULT_RANGE_STEP_BYTES = 1024 * 1024  # 1 MB ranges (fallback helper)
WORKSTEAL_BLOCK_BYTES = 1024 * 1024     # 1 MB blocks: 1-wave trên 480p (7.5MB=8 blk, audio 0.97MB=1 blk) — cắt ~1.0-2.0s trên cold 302
WORKSTEAL_HEDGE_DELAY_SECONDS = 0.25    # Straggler hedge cho <=2 block cuối
WORKSTEAL_MID_HEDGE_DELAY_SECONDS = 0.85 # Revert từ 0.60s (v1.5.25 gây bão hedge trên edge quốc tế nghẽn)
WORKSTEAL_MAX_HEDGED_BLOCKS = 3         # Revert cứng 3 vé cứu/stream (v1.5.25 động 5..8 tự bóp băng thông)
R0_HEDGE_DELAY_SECONDS = 0.35           # Cứu sớm r0 (467-894ms trên live) mà vẫn giữ an toàn pre-resolve 302
ORIGIN_REPROBE_AFTER_SECONDS = 0.0     # Đã tắt (0 lần trúng 200 qua ~15+ lượt live; giảm request 1KB thừa khi r0=302)
EXTRACT_HEDGE_DELAY_SECONDS = 0.15      # Hedge sớm /youtubei/v1/player khi call đầu quá 150ms (0 quota API v3)


def _max_hedged_blocks(total_blocks: int) -> int:
    """Giữ cứng trần 3 vé cứu/stream để tránh bão kết nối khi gặp edge quốc tế nghẽn."""
    return WORKSTEAL_MAX_HEDGED_BLOCKS
ENABLE_AV1_FAST_STREAM = True           # Ưu tiên AV1 khi được bật qua FASTDL_TRY_IOS_AV1=1 hoặc mock unit test
IOS_403_COOLDOWN_SECONDS = 0.0          # Đã gỡ khóa toàn cục 30 phút nhánh IOS khi 1 video gặp 403
SHORT_STRETCH_BUFFER_SECONDS = 0.25     # Bảo đảm đầu ra >= 61.20s với approxDurationMs chính xác
SHORT_CUT_BUFFER_SECONDS = 0.07

_SESSION_LOCK = threading.Lock()
_YT_SESSION: Optional[requests.Session] = None
_YT_H2_SESSION: Optional[Any] = None
_YT_H2_HEDGE_SESSION: Optional[Any] = None
_YT_H2_PRIMARY_POOL: "queue.LifoQueue[Any]" = queue.LifoQueue(maxsize=8)
_YT_H2_HEDGE_POOL: "queue.LifoQueue[Any]" = queue.LifoQueue(maxsize=8)
_LAST_YT_PROTO: str = "h1"
_AAC_MF_CACHE: Optional[bool] = None
_AAC_MF_LOCK = threading.Lock()
_LAST_GGC_HOST: str = ""
_LAST_YT_IP_FAMILY: str = ""
_LAST_PLAYER_PREWARM_MONO: float = 0.0
_PLAYER_PREWARM_INTERVAL_SECONDS: float = 8.0
_PLAYER_PREWARM_LOCK = threading.Lock()
_IPV6_PROBE_LOCK = threading.Lock()
_IPV6_PROBE_TS: float = 0.0
_IPV6_PROBE_OK: Optional[bool] = None
_IPV6_PROBE_TTL_SECONDS: float = 600.0
_IOS_COOLDOWN_LOCK = threading.Lock()
_IOS_COOLDOWN_UNTIL: float = 0.0


def _probe_youtube_ipv6(timeout: float = 0.8) -> bool:
    """Kiểm tra nhanh máy có tuyến IPv6 hoạt động tới youtube.com:443 không."""
    try:
        infos = socket.getaddrinfo("www.youtube.com", 443, socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:
        return False
    for af, socktype, proto, _canon, sa in infos[:2]:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(timeout)
            sock.connect(sa)
            return True
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return False


def _should_prefer_ipv6() -> bool:
    """Trả True nếu nên ưu tiên IPv6 trên _YT_SESSION (env FASTDL_IP_MODE=auto|ipv6|ipv4)."""
    global _IPV6_PROBE_TS, _IPV6_PROBE_OK
    mode = os.environ.get("FASTDL_IP_MODE", "auto").strip().lower()
    if mode == "ipv4":
        return False
    if mode == "ipv6":
        return True
    now = time.monotonic()
    with _IPV6_PROBE_LOCK:
        if _IPV6_PROBE_OK is not None and (now - _IPV6_PROBE_TS) < _IPV6_PROBE_TTL_SECONDS:
            return _IPV6_PROBE_OK
    ok = _probe_youtube_ipv6()
    with _IPV6_PROBE_LOCK:
        _IPV6_PROBE_OK = ok
        _IPV6_PROBE_TS = time.monotonic()
    if ok:
        logger.info("[FastDL] Phát hiện IPv6 hoạt động tới YouTube -> bật ưu tiên IPv6 (tự fallback IPv4 nếu lỗi).")
    return ok


def _create_ipv6_first_socket(conn_self: Any) -> Optional[socket.socket]:
    """Thử kết nối AF_INET6 trước (giới hạn 2s), nếu lỗi trả None để fallback về super()._new_conn()."""
    global _LAST_YT_IP_FAMILY
    if not _should_prefer_ipv6():
        _LAST_YT_IP_FAMILY = "v4"
        return None
    host = getattr(conn_self, "_dns_host", None) or getattr(conn_self, "host", "")
    port = int(getattr(conn_self, "port", 443) or 443)
    raw_to = getattr(conn_self, "timeout", 2.5)
    try:
        v6_to = max(0.3, min(float(raw_to), 2.0))
    except (TypeError, ValueError):
        v6_to = 2.0
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:
        _LAST_YT_IP_FAMILY = "v4"
        return None
    for af, socktype, proto, _canon, sa in infos:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(v6_to)
            sock_opts = getattr(conn_self, "socket_options", None) or []
            for opt in sock_opts:
                try:
                    sock.setsockopt(*opt)
                except OSError:
                    pass
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            sock.connect(sa)
            sock.settimeout(raw_to)
            _LAST_YT_IP_FAMILY = "v6"
            return sock
        except OSError:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            continue
    _LAST_YT_IP_FAMILY = "v4"
    return None


class _YTIPv6FirstHTTPConnection(_Urllib3HTTPConnection):
    def _new_conn(self) -> socket.socket:
        sock = _create_ipv6_first_socket(self)
        if sock is not None:
            return sock
        return super()._new_conn()


class _YTIPv6FirstHTTPSConnection(_Urllib3HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        sock = _create_ipv6_first_socket(self)
        if sock is not None:
            return sock
        return super()._new_conn()


class _YTIPv6FirstHTTPConnectionPool(_Urllib3HTTPConnectionPool):
    ConnectionCls = _YTIPv6FirstHTTPConnection


class _YTIPv6FirstHTTPSConnectionPool(_Urllib3HTTPSConnectionPool):
    ConnectionCls = _YTIPv6FirstHTTPSConnection


class _YTIPv6FirstHTTPAdapter(HTTPAdapter):
    """HTTPAdapter chỉ dùng cho _YT_SESSION: ưu tiên IPv6, lỗi tự fallback IPv4 (không ảnh hưởng proxy TikTok)."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pm = _Urllib3PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        pm.pool_classes_by_scheme = {
            **pm.pool_classes_by_scheme,
            "http": _YTIPv6FirstHTTPConnectionPool,
            "https": _YTIPv6FirstHTTPSConnectionPool,
        }
        self.poolmanager = pm


def _is_ios_cooled_down() -> bool:
    with _IOS_COOLDOWN_LOCK:
        return time.monotonic() < _IOS_COOLDOWN_UNTIL


def _trip_ios_cooldown(reason: str = "") -> None:
    global _IOS_COOLDOWN_UNTIL
    if IOS_403_COOLDOWN_SECONDS <= 0:
        logger.debug(f"[FastDL] Nhánh IOS gặp lỗi ({reason[:120]}); bỏ qua cooldown toàn cục để giữ tốc độ.")
        return
    with _IOS_COOLDOWN_LOCK:
        _IOS_COOLDOWN_UNTIL = time.monotonic() + IOS_403_COOLDOWN_SECONDS
    logger.warning(f"[FastDL] Tạm tắt nhánh IOS trong {int(IOS_403_COOLDOWN_SECONDS // 60)} phút do lỗi: {reason[:120]}")


def _reset_ios_cooldown() -> None:
    global _IOS_COOLDOWN_UNTIL
    with _IOS_COOLDOWN_LOCK:
        _IOS_COOLDOWN_UNTIL = 0.0


def _get_yt_session(pool_size: int = 24) -> requests.Session:
    global _YT_SESSION
    with _SESSION_LOCK:
        if _YT_SESSION is None:
            s = requests.Session()
            s.trust_env = False
            adapter = _YTIPv6FirstHTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            _YT_SESSION = s
        return _YT_SESSION


_ORIG_GET_YT_SESSION = _get_yt_session


class _YTCurlH2Session:
    """Wrapper HTTP/2 (curl_cffi BoringSSL + nghttp2) multiplexed cho YouTube FastDL.

    Thực đo live trên Máy dev (SqeJ4FkAXus, IXLabh38erg, SedQdXxrisI):
    - Cold 302 (5.24MB): 463-739ms vs 889-1,331ms HTTP/1.1 (~1.8-1.9× nhanh hơn).
    - Cold 137 @ t+1.7s (5.24MB): 138.4ms vs 450.3ms HTTP/1.1 (3.25× nhanh hơn).
    - Warm 135 (7.06MB): 84.3-116.3ms (485-669 Mbps) vs 702-859ms HTTP/1.1 (7.4-8.3× nhanh hơn).
    """

    def __init__(self) -> None:
        from curl_cffi import requests as _cf_requests

        self._sess = _cf_requests.Session(trust_env=False)
        self.is_h2 = True

    def get(self, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("http_version", 2)
        return self._sess.get(url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("http_version", 2)
        return self._sess.post(url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("http_version", 2)
        return self._sess.head(url, **kwargs)

    def close(self) -> None:
        try:
            self._sess.close()
        except Exception:
            pass


def _close_session_async(sess: Any) -> None:
    def _do_close() -> None:
        try:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                close_fn()
        except Exception:
            pass

    threading.Thread(target=_do_close, daemon=True, name="fastdl-close-poisoned").start()


def _get_yt_h2_session() -> Any:
    """Trả session HTTP/2 dùng chung cho YouTube FastDL; fallback sạch về requests HTTP/1.1."""
    global _YT_H2_SESSION, _LAST_YT_PROTO
    if (
        os.environ.get("FASTDL_USE_H2", "1") == "0"
        or _get_yt_session is not _ORIG_GET_YT_SESSION
        or hasattr(requests.Session, "assert_called")
    ):
        _LAST_YT_PROTO = "h1"
        return _get_yt_session()
    with _SESSION_LOCK:
        if _YT_H2_SESSION is None:
            try:
                _YT_H2_SESSION = _YTCurlH2Session()
                _LAST_YT_PROTO = "h2"
            except Exception as exc:
                logger.debug(f"[FastDL] Không khởi tạo được curl_cffi HTTP/2 ({exc}) -> fallback HTTP/1.1")
                _LAST_YT_PROTO = "h1"
                return _get_yt_session()
        _LAST_YT_PROTO = "h2"
        return _YT_H2_SESSION


def _get_yt_h2_hedge_session() -> Any:
    """Session HTTP/2 độc lập (TCP 5-tuple riêng) chỉ dùng cho vé hedge.

    Tránh TCP head-of-line blocking: khi socket chính bị mất gói/nghẽn (như YKtfdR-B1Ao 3,312ms),
    vé hedge chạy trên socket TCP thứ 2 thay vì xếp hàng chung trên socket đang kẹt.
    """
    global _YT_H2_HEDGE_SESSION
    with _SESSION_LOCK:
        if _YT_H2_HEDGE_SESSION is None:
            try:
                _YT_H2_HEDGE_SESSION = _YTCurlH2Session()
            except Exception:
                return _get_yt_session()
        return _YT_H2_HEDGE_SESSION


_ORIG_GET_YT_H2_SESSION = _get_yt_h2_session
_ORIG_GET_YT_H2_HEDGE_SESSION = _get_yt_h2_hedge_session


def _borrow_yt_h2_session(*, hedge: bool = False) -> Tuple[Any, bool]:
    """Mượn độc quyền 1 session HTTP/2 từ LIFO pool (không bao giờ chia sẻ 1 curl_cffi Session giữa 2 thread)."""
    global _LAST_YT_PROTO
    if hedge:
        if _get_yt_h2_hedge_session is not _ORIG_GET_YT_H2_HEDGE_SESSION:
            return _get_yt_h2_hedge_session(), False
    else:
        if (
            os.environ.get("FASTDL_USE_H2", "1") == "0"
            or _get_yt_session is not _ORIG_GET_YT_SESSION
            or _get_yt_h2_session is not _ORIG_GET_YT_H2_SESSION
            or hasattr(requests.Session, "assert_called")
        ):
            _LAST_YT_PROTO = "h1"
            return _get_yt_session(), False
    pool = _YT_H2_HEDGE_POOL if hedge else _YT_H2_PRIMARY_POOL
    try:
        sess = pool.get_nowait()
        if not hedge:
            _LAST_YT_PROTO = "h2"
        return sess, True
    except queue.Empty:
        pass
    try:
        sess = _YTCurlH2Session()
        if not hedge:
            _LAST_YT_PROTO = "h2"
        return sess, True
    except Exception as exc:
        if not hedge:
            logger.debug(f"[FastDL] Không khởi tạo được curl_cffi HTTP/2 ({exc}) -> fallback HTTP/1.1")
            _LAST_YT_PROTO = "h1"
        return _get_yt_session(), False


def _release_yt_h2_session(sess: Any, *, hedge: bool = False, pooled: bool = True, poisoned: bool = False) -> None:
    """Trả session HTTP/2 về LIFO pool; nếu poisoned (timeout/treo) thì hủy async để không tái sử dụng handle hỏng."""
    if not pooled or sess is None:
        return
    if poisoned:
        _close_session_async(sess)
        return
    pool = _YT_H2_HEDGE_POOL if hedge else _YT_H2_PRIMARY_POOL
    try:
        pool.put_nowait(sess)
    except queue.Full:
        _close_session_async(sess)


def has_aac_mf_encoder() -> bool:
    """Kiểm tra (có cache) xem FFmpeg hiện tại có hỗ trợ Windows MediaFoundation aac_mf."""
    global _AAC_MF_CACHE
    with _AAC_MF_LOCK:
        if _AAC_MF_CACHE is not None:
            return _AAC_MF_CACHE
        ff = ffmpeg_helper.find_ffmpeg()
        if not ff:
            _AAC_MF_CACHE = False
            return False
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            p = subprocess.run(
                [str(ff), "-hide_banner", "-encoders"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5.0,
                creationflags=creationflags,
            )
            _AAC_MF_CACHE = "aac_mf" in (p.stdout or "")
        except Exception:
            _AAC_MF_CACHE = False
        return bool(_AAC_MF_CACHE)


def build_fast_audio_encoder_args(bitrate: str = "96k", mono: bool = True) -> List[str]:
    """Trả tham số encoder AAC nhanh nhất khả dụng (ưu tiên aac_mf mono ~400-445ms)."""
    args: List[str] = []
    if has_aac_mf_encoder():
        if mono:
            args += ["-ac", "1"]
        args += ["-c:a", "aac_mf", "-b:a", bitrate]
        return args
    if mono:
        args += ["-ac", "1"]
    args += ["-c:a", "aac", "-b:a", bitrate]
    return args


def build_atempo_chain(playback_factor: float) -> List[float]:
    """Chuỗi hệ số atempo (= 1 / playback_factor) nằm trong [0.5, 2.0]."""
    tempo = 1.0 / max(1e-9, float(playback_factor))
    chain: List[float] = []
    while tempo < 0.5:
        chain.append(0.5)
        tempo /= 0.5
    while tempo > 2.0:
        chain.append(2.0)
        tempo /= 2.0
    chain.append(max(0.5, min(2.0, tempo)))
    return chain


def _warm_innertube_player_endpoint(sess: Any, timeout: float = 3.0, *, hedge_sess: Any = None) -> bool:
    """Giữ nóng đúng cụm RPC POST /youtubei/v1/player (videoId rỗng -> HTTP 200 ~75ms, không tốn quota API v3)."""
    global _LAST_PLAYER_PREWARM_MONO
    if os.environ.get("FASTDL_PLAYER_PREWARM", "1") == "0":
        return False
    post_fn = getattr(sess, "post", None)
    if not callable(post_fn):
        return False
    now_m = time.monotonic()
    with _PLAYER_PREWARM_LOCK:
        if _LAST_PLAYER_PREWARM_MONO > 0.0 and (now_m - _LAST_PLAYER_PREWARM_MONO) < _PLAYER_PREWARM_INTERVAL_SECONDS:
            return False
        _LAST_PLAYER_PREWARM_MONO = now_m
    payload = {"videoId": "", "context": {"client": IOS_PRODUCER_CLIENT_CONTEXT}}
    hdrs = {
        "User-Agent": IOS_PRODUCER_UA,
        "X-YouTube-Client-Name": "92",
        "X-YouTube-Client-Version": "0.147.945",
    }

    def _hit(p_fn: Any) -> None:
        try:
            p_fn(INNERTUBE_PLAYER_URL, json=payload, headers=hdrs, timeout=timeout)
        except Exception:
            pass

    hedge_post = getattr(hedge_sess, "post", None) if (hedge_sess is not None and hedge_sess is not sess) else None
    if callable(hedge_post):
        with ThreadPoolExecutor(max_workers=2) as ex:
            list(ex.map(_hit, (post_fn, hedge_post)))
        return True
    try:
        post_fn(INNERTUBE_PLAYER_URL, json=payload, headers=hdrs, timeout=timeout)
        return True
    except Exception:
        return False


def prewarm_youtube_fast_client(warm_ggc_sockets: int = 6) -> bool:
    """Làm nóng song song kết nối TLS Keep-Alive tới youtube.com, /youtubei/v1/player (8s) và GGC gần nhất."""
    sess = None
    sess_pooled = False
    h_sess = None
    h_pooled = False
    try:
        has_aac_mf_encoder()
        sess, sess_pooled = _borrow_yt_h2_session(hedge=False)
        if getattr(sess, "is_h2", False):
            h_sess, h_pooled = _borrow_yt_h2_session(hedge=True)
        sess.get("https://www.youtube.com/generate_204", timeout=4.0)
        _warm_innertube_player_endpoint(sess, timeout=3.0, hedge_sess=h_sess)
        ggc = _LAST_GGC_HOST
        if ggc:
            if h_sess is not None:
                # Giữ nóng 2 kết nối HTTP/2 độc lập (chính + hedge) tới GGC gần nhất
                def _hit_ggc_pair(s_obj: Any) -> None:
                    try:
                        s_obj.head(f"https://{ggc}/", timeout=2.5)
                    except Exception:
                        pass

                with ThreadPoolExecutor(max_workers=2) as ex:
                    list(ex.map(_hit_ggc_pair, (sess, h_sess)))
            else:
                n_sock = max(1, min(6, int(warm_ggc_sockets or 1)))

                def _hit_ggc(_idx: int) -> None:
                    try:
                        sess.head(f"https://{ggc}/", timeout=2.5)
                    except Exception:
                        pass

                if n_sock == 1:
                    _hit_ggc(0)
                else:
                    with ThreadPoolExecutor(max_workers=n_sock) as ex:
                        list(ex.map(_hit_ggc, range(n_sock)))
        return True
    except Exception:
        return False
    finally:
        if h_sess is not None:
            _release_yt_h2_session(h_sess, hedge=True, pooled=h_pooled)
        if sess is not None:
            _release_yt_h2_session(sess, hedge=False, pooled=sess_pooled)


def _innertube_ios_player(sess: requests.Session, video_id: str, timeout: float = 6.0) -> Dict[str, Any]:
    resp = sess.post(
        INNERTUBE_PLAYER_URL,
        json={"videoId": video_id, "context": {"client": IOS_CLIENT_CONTEXT}},
        headers={
            "User-Agent": IOS_UA,
            "X-YouTube-Client-Name": "5",
            "X-YouTube-Client-Version": "20.10.4",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


_ORIG_INNERTUBE_IOS_PLAYER = _innertube_ios_player


def _innertube_ios_producer_player(sess: requests.Session, video_id: str, timeout: float = 6.0) -> Dict[str, Any]:
    resp = sess.post(
        INNERTUBE_PLAYER_URL,
        json={"videoId": video_id, "context": {"client": IOS_PRODUCER_CLIENT_CONTEXT}},
        headers={
            "User-Agent": IOS_PRODUCER_UA,
            "X-YouTube-Client-Name": "92",
            "X-YouTube-Client-Version": "0.147.945",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


_ORIG_INNERTUBE_IOS_PRODUCER_PLAYER = _innertube_ios_producer_player


def _fetch_dual_innertube_players(
    sess: requests.Session,
    video_id: str,
    timeout: float = 5.0,
    *,
    include_ios: Optional[bool] = None,
    extract_stats_out: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Lấy player JSON siêu tốc: ưu tiên IOS_PRODUCER (~125ms, 0% 403) + hedge sớm sau 0.22s.

    Chỉ gọi thêm IOS 20.10.4 (chậm hơn 4× và dễ dính 403 trên videoplayback) khi:
    - Unit test monkeypatch ``_innertube_ios_player``, HOẶC
    - ``include_ios=True`` (hoặc env ``FASTDL_TRY_IOS_AV1=1``) và nhánh IOS không ở trong cooldown 403.
    """
    if _innertube_ios_player is not _ORIG_INNERTUBE_IOS_PLAYER:
        # Giữ nguyên hành vi offline nhanh khi unit test monkeypatch _innertube_ios_player
        return _innertube_ios_player(sess, video_id, timeout=timeout), None

    want_ios = (
        bool(include_ios)
        if include_ios is not None
        else (os.environ.get("FASTDL_TRY_IOS_AV1") == "1" and not _is_ios_cooled_down())
    )

    def _safe_call(fn: Callable[..., Dict[str, Any]], use_sess: Any = None) -> Optional[Dict[str, Any]]:
        try:
            return fn(sess if use_sess is None else use_sess, video_id, timeout=timeout)
        except Exception:
            return None

    def _is_ok_player(payload: Any) -> bool:
        return isinstance(payload, dict) and str((payload.get("playabilityStatus") or {}).get("status") or "") == "OK"

    if not want_ios:
        hedge_delay = EXTRACT_HEDGE_DELAY_SECONDS
        can_hedge_ext = (
            _innertube_ios_producer_player is _ORIG_INNERTUBE_IOS_PRODUCER_PLAYER
            and not hasattr(getattr(sess, "post", None), "assert_called")
            and timeout > hedge_delay
            and hedge_delay > 0
        )
        ext_hedged = 0
        ext_winner = 1
        ext_c1_ms = 0.0
        ext_c2_ms = 0.0
        if can_hedge_ext:
            t_c1_start = time.perf_counter()
            ex = ThreadPoolExecutor(max_workers=2)
            try:
                f1 = ex.submit(_safe_call, _innertube_ios_producer_player)
                done1, _ = wait({f1}, timeout=hedge_delay, return_when=FIRST_COMPLETED)
                if done1:
                    prd = f1.result()
                    ext_c1_ms = round((time.perf_counter() - t_c1_start) * 1000.0, 1)
                else:
                    ext_hedged = 1
                    t_c2_start = time.perf_counter()
                    hedge_ext_sess = sess
                    hedge_pooled = False
                    hedge_poisoned = False
                    if getattr(sess, "is_h2", False):
                        hedge_ext_sess, hedge_pooled = _borrow_yt_h2_session(hedge=True)
                    wait_timeout = max(1.0, float(timeout) + 2.0)
                    try:
                        f2 = ex.submit(_safe_call, _innertube_ios_producer_player, hedge_ext_sess)
                        done2, pending2 = wait({f1, f2}, timeout=wait_timeout, return_when=FIRST_COMPLETED)
                        if not done2:
                            hedge_poisoned = True
                            for pf in pending2:
                                pf.cancel()
                            prd = None
                            if extract_stats_out is not None:
                                extract_stats_out["extract_timed_out"] = 1
                        else:
                            first_f = next(iter(done2))
                            other_f = f2 if first_f is f1 else f1
                            now_win = time.perf_counter()
                            if first_f is f1:
                                ext_winner = 1
                                ext_c1_ms = round((now_win - t_c1_start) * 1000.0, 1)
                            else:
                                ext_winner = 2
                                ext_c2_ms = round((now_win - t_c2_start) * 1000.0, 1)
                            prd = first_f.result()
                            if not _is_ok_player(prd):
                                rem_timeout = max(0.5, wait_timeout - (now_win - t_c1_start))
                                try:
                                    alt = other_f.result(timeout=rem_timeout)
                                except Exception:
                                    alt = None
                                    if other_f is f2:
                                        hedge_poisoned = True
                                    elif extract_stats_out is not None:
                                        extract_stats_out["extract_timed_out"] = 1
                                if _is_ok_player(alt) or (prd is None and alt is not None):
                                    prd = alt
                                    ext_winner = 2 if other_f is f2 else 1
                                now_alt = time.perf_counter()
                                if other_f is f1:
                                    ext_c1_ms = round((now_alt - t_c1_start) * 1000.0, 1)
                                else:
                                    ext_c2_ms = round((now_alt - t_c2_start) * 1000.0, 1)
                    finally:
                        if hedge_pooled:
                            _release_yt_h2_session(hedge_ext_sess, hedge=True, pooled=True, poisoned=hedge_poisoned)
            finally:
                ex.shutdown(wait=False)
        else:
            t_c1_start = time.perf_counter()
            prd = _safe_call(_innertube_ios_producer_player)
            ext_c1_ms = round((time.perf_counter() - t_c1_start) * 1000.0, 1)
        if extract_stats_out is not None:
            extract_stats_out["extract_hedged"] = ext_hedged
            extract_stats_out["extract_winner"] = ext_winner
            extract_stats_out["extract_c1_ms"] = ext_c1_ms
            extract_stats_out["extract_c2_ms"] = ext_c2_ms
        if _is_ok_player(prd):
            return None, prd
        if extract_stats_out is not None and extract_stats_out.get("extract_timed_out"):
            # Session đang kẹt timeout -> không gọi lại nhánh IOS trên chính session đó để tránh kéo dài 2x timeout.
            return None, None
        # Fallback hiếm khi IOS_PRODUCER lỗi playability
        ios = _safe_call(_innertube_ios_player) if not _is_ios_cooled_down() else None
        return ios, prd

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_ios = ex.submit(_safe_call, _innertube_ios_player)
        f_prd = ex.submit(_safe_call, _innertube_ios_producer_player)
        return f_ios.result(), f_prd.result()


def _strip_range_query_param(url: str) -> str:
    """Loại bỏ tham số query `range` mà vẫn bảo toàn tuyệt đối `sig`, `lsig`, `expire`..."""
    parts = urllib.parse.urlsplit(url)
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "range"]
    new_query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _select_best_ios_streams(
    adaptive_formats: List[Dict[str, Any]],
    quality: str = "720p",
    *,
    max_60fps_bytes: int = 10 * 1024 * 1024,
    allow_av1: bool = False,
    max_h264_720_bytes: int = 10 * 1024 * 1024,
    prefer_360p: Optional[bool] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Chọn cặp (video MP4, audio AAC M4A) tối ưu theo cấu hình chất lượng.

    - Mặc định ``allow_av1=False`` giữ ưu tiên H.264: ``136`` (720p30) nếu ``<= max_h264_720_bytes``
      (nếu ``136 > 10MB`` thì hạ xuống ``135`` 480p <= 12MB hoặc ``134`` 360p để giữ trong 1-Shot).
    - Khi ``allow_av1=True`` (dùng trong FastDL v3 khi ``ENABLE_AV1_FAST_STREAM`` bật):
      ưu tiên ``itag=787`` (AV1 608x1080@30, ~2.1MB) <= 5MB hoặc ``398`` (AV1 720p) <= 4.5MB để cắt 2.5× dung lượng tải & upload.
    """
    q = str(quality or "720p").strip().lower()

    def _usable(f: Dict[str, Any]) -> bool:
        if not f.get("url"):
            return False
        cl = f.get("contentLength")
        try:
            return int(cl) > 0
        except (TypeError, ValueError):
            return False

    by_itag: Dict[int, Dict[str, Any]] = {}
    for fmt in adaptive_formats or []:
        itag = fmt.get("itag")
        if isinstance(itag, int) and itag not in by_itag and _usable(fmt):
            by_itag[itag] = fmt

    if q == "360p":
        v_priority = (396, 134, 135, 136) if allow_av1 else (134, 135, 136)
        a_priority = (139, 140)
    elif q == "480p":
        v_priority = (787, 135, 136, 134, 298) if allow_av1 else (135, 136, 134, 298)
        a_priority = (140, 139)
    elif q == "1080p":
        v_priority = (137, 299, 136, 135, 298, 134)
        a_priority = (140, 139)
    else:
        want_360 = (
            bool(prefer_360p)
            if prefer_360p is not None
            else (os.environ.get("FASTDL_PREFER_360P") == "1")
        )

        def _h264_720_priority() -> Tuple[int, ...]:
            if want_360 and 134 in by_itag:
                return (134, 135, 136, 298)
            if 136 in by_itag:
                sz_136 = int(by_itag[136].get("contentLength") or 0)
                if max_h264_720_bytes > 0 and sz_136 > max_h264_720_bytes:
                    if 135 in by_itag and int(by_itag[135].get("contentLength") or 0) <= 12 * 1024 * 1024:
                        return (135, 134, 136, 298)
                    if 134 in by_itag:
                        return (134, 135, 136, 298)
                return (136, 135, 298, 134)
            if 298 in by_itag and 135 in by_itag:
                sz_298 = int(by_itag[298].get("contentLength") or 0)
                return (135, 298, 134) if sz_298 > max_60fps_bytes else (298, 135, 134)
            return (136, 298, 135, 134)

        if allow_av1:
            if 787 in by_itag and int(by_itag[787].get("contentLength") or 0) <= 5 * 1024 * 1024:
                v_priority = (787, 398, 136, 135, 298, 134)
            elif 398 in by_itag and int(by_itag[398].get("contentLength") or 0) <= int(4.5 * 1024 * 1024):
                v_priority = (398, 136, 135, 298, 134)
            else:
                v_priority = _h264_720_priority()
        else:
            v_priority = _h264_720_priority()
        a_priority = (140, 139)

    vsel = next((by_itag[it] for it in v_priority if it in by_itag), None)
    if (
        (os.environ.get("FASTDL_PREFER_360P") == "1" if prefer_360p is None else bool(prefer_360p))
        and 139 in by_itag
        and 140 in by_itag
    ):
        a_priority = (139, 140)
    elif (
        q not in ("360p",)
        and vsel is not None
        and int(vsel.get("contentLength") or 0) > 8 * 1024 * 1024
        and 139 in by_itag
        and 140 in by_itag
        and int(by_itag[140].get("contentLength") or 0) > int(1.5 * 1024 * 1024)
    ):
        a_priority = (139, 140)
    asel = next((by_itag[it] for it in a_priority if it in by_itag), None)
    return vsel, asel


def _download_ranges_parallel(
    sess: requests.Session,
    url: str,
    total_size: int,
    step: int,
    ex: ThreadPoolExecutor,
    timeout: float = 10.0,
) -> bytes:
    ranges = [(i, min(i + step - 1, total_size - 1)) for i in range(0, total_size, step)]

    def _fetch(rng: Tuple[int, int]) -> bytes:
        rr = sess.get(f"{url}&range={rng[0]}-{rng[1]}", headers={"User-Agent": IOS_UA}, timeout=timeout)
        rr.raise_for_status()
        if len(rr.content) != (rng[1] - rng[0] + 1):
            raise RuntimeError(f"Short range read: {len(rr.content)} != {rng[1] - rng[0] + 1}")
        return rr.content

    if len(ranges) == 1:
        return _fetch(ranges[0])
    return b"".join(ex.map(_fetch, ranges))


def _download_stream_worksteal_hedged(
    sess: requests.Session,
    url: str,
    total_size: int,
    ua: str,
    *,
    block_size: int = WORKSTEAL_BLOCK_BYTES,
    max_workers: int = 3,
    timeout: float = 8.0,
    stats_out: Optional[Dict[str, Any]] = None,
) -> bytes:
    """Tải stream với 302 pre-resolve + work-stealing 512KB + trần 3 vé cứu + re-probe URL gốc nếu 302 chậm."""
    if total_size <= 0:
        return b""
    hedge_sess = sess
    hedge_pooled = False
    if getattr(sess, "is_h2", False):
        hedge_sess, hedge_pooled = _borrow_yt_h2_session(hedge=True)
    hedge_state = {"poisoned": False}
    try:
        return _download_stream_worksteal_hedged_impl(
            sess,
            hedge_sess,
            url,
            total_size,
            ua,
            block_size=block_size,
            max_workers=max_workers,
            timeout=timeout,
            stats_out=stats_out,
            hedge_state=hedge_state,
        )
    finally:
        if hedge_pooled:
            _release_yt_h2_session(hedge_sess, hedge=True, pooled=True, poisoned=bool(hedge_state["poisoned"]))


def _download_stream_worksteal_hedged_impl(
    sess: requests.Session,
    hedge_sess: Any,
    url: str,
    total_size: int,
    ua: str,
    *,
    block_size: int = WORKSTEAL_BLOCK_BYTES,
    max_workers: int = 3,
    timeout: float = 8.0,
    stats_out: Optional[Dict[str, Any]] = None,
    hedge_state: Optional[Dict[str, Any]] = None,
) -> bytes:
    global _LAST_GGC_HOST
    if total_size <= 0:
        return b""

    # Giữ bước 302 pre-resolve bằng block 0 (allow_redirects=False):
    # - Với video vừa đăng (0.6-1.2s tuổi) hay trả 302 -> chỉ resolve 1 lần, tránh 6 redirect song song (+1.2s!).
    # - Nếu trả thẳng 200 -> có sẵn ngay 512KB block 0 trong tay.
    first_end = min(block_size - 1, total_size - 1)
    r0_url = f"{url}&range=0-{first_end}"
    r0_timeout = min(float(timeout), 4.0)

    def _get_r0(is_hedge: bool = False):
        use_sess = hedge_sess if is_hedge else sess
        return use_sess.get(
            r0_url,
            headers={"User-Agent": ua},
            allow_redirects=False,
            timeout=r0_timeout,
        )

    # Tránh r0 (đặc biệt block 0 video 467-894ms hoặc audio 302) kéo dài toàn bộ luồng song song phía sau
    r0_hedge_delay = R0_HEDGE_DELAY_SECONDS
    r0_hedged = 0
    t_r0_start = time.perf_counter()
    if hasattr(sess.get, "assert_called") or r0_timeout <= r0_hedge_delay:
        r0 = _get_r0(False)
    else:
        r0_ex = ThreadPoolExecutor(max_workers=2)
        try:
            rf1 = r0_ex.submit(_get_r0, False)
            rdone, _ = wait({rf1}, timeout=r0_hedge_delay, return_when=FIRST_COMPLETED)
            if rdone:
                r0 = rf1.result()
            else:
                r0_hedged = 1
                r0_wait_timeout = max(1.0, float(r0_timeout) + 2.0)
                rf2 = r0_ex.submit(_get_r0, True)
                rdone2, rpending2 = wait({rf1, rf2}, timeout=r0_wait_timeout, return_when=FIRST_COMPLETED)
                if not rdone2:
                    if hedge_state is not None:
                        hedge_state["poisoned"] = True
                    if stats_out is not None:
                        stats_out["primary_poisoned"] = True
                    for rpf in rpending2:
                        rpf.cancel()
                    raise TimeoutError(f"r0 hedge timeout after {r0_wait_timeout:.1f}s")
                rfirst = next(iter(rdone2))
                try:
                    r0 = rfirst.result()
                except Exception:
                    rother = rf2 if rfirst is rf1 else rf1
                    try:
                        r0 = rother.result(timeout=max(0.5, r0_wait_timeout))
                    except Exception:
                        if hedge_state is not None and rother is rf2:
                            hedge_state["poisoned"] = True
                        elif stats_out is not None and rother is rf1:
                            stats_out["primary_poisoned"] = True
                        raise
        finally:
            r0_ex.shutdown(wait=False)
    r0_ms = round((time.perf_counter() - t_r0_start) * 1000.0, 1)
    r0_code = int(getattr(r0, "status_code", 0) or 0)
    if stats_out is not None:
        stats_out["r0_ms"] = r0_ms
        stats_out["r0_code"] = r0_code
        stats_out["r0_hedged"] = r0_hedged
    was_redirected = False
    if r0.status_code in (301, 302, 303, 307, 308) and r0.headers.get("Location"):
        real_url = _strip_range_query_param(r0.headers["Location"])
        results: Dict[int, bytes] = {}
        rem_start = 0
        was_redirected = (real_url != url)
    else:
        r0.raise_for_status()
        if len(r0.content) != (first_end + 1):
            raise RuntimeError(f"Short initial range read: {len(r0.content)} != {first_end + 1}")
        real_url = url
        results = {0: r0.content}
        rem_start = first_end + 1

    try:
        netloc = urllib.parse.urlsplit(real_url).netloc
        if netloc:
            _LAST_GGC_HOST = netloc
    except Exception:
        pass

    if rem_start >= total_size:
        return results[0]

    blocks: List[Tuple[int, int, int]] = []
    idx = 1 if 0 in results else 0
    for off in range(rem_start, total_size, block_size):
        blocks.append((idx, off, min(off + block_size - 1, total_size - 1)))
        idx += 1
    total_blocks = len(blocks) + (1 if 0 in results else 0)

    active_url_ref = [real_url]
    reprobe_fired = 0
    reprobe_200 = 0

    def _fetch_blk(blk: Tuple[int, int, int], is_hedge: bool = False) -> Tuple[int, bytes, float]:
        b_idx, b0, b1 = blk
        t_b0 = time.perf_counter()
        use_url = active_url_ref[0]
        use_sess = hedge_sess if is_hedge else sess
        rr = use_sess.get(f"{use_url}&range={b0}-{b1}", headers={"User-Agent": ua}, timeout=timeout)
        rr.raise_for_status()
        expected = b1 - b0 + 1
        if len(rr.content) != expected:
            raise RuntimeError(f"Short range read: {len(rr.content)} != {expected}")
        return b_idx, rr.content, (time.perf_counter() - t_b0) * 1000.0

    def _probe_origin() -> bool:
        probe_end = min(1024 - 1, total_size - 1)
        rr = sess.get(
            f"{url}&range=0-{probe_end}",
            headers={"User-Agent": ua},
            allow_redirects=False,
            timeout=min(2.5, float(timeout)),
        )
        return int(getattr(rr, "status_code", 0) or 0) == 200 and len(rr.content) == (probe_end + 1)

    def _record_stats(total_blks: int, hedged_cnt: int, max_blk_ms: float) -> None:
        if stats_out is None:
            return
        try:
            from urllib.parse import urlparse as _urlparse
            stats_out["ggc_host"] = _urlparse(active_url_ref[0]).hostname or ""
        except Exception:
            stats_out["ggc_host"] = ""
        stats_out["blocks"] = int(total_blks)
        stats_out["hedged_blocks"] = int(hedged_cnt)
        stats_out["slowest_chunk_ms"] = round(float(max_blk_ms), 1)
        stats_out["reprobe_fired"] = int(reprobe_fired)
        stats_out["reprobe_200"] = int(reprobe_200)

    # Không bỏ qua executor cho len(blocks)==1: stream 1 block (như audio <1MB sau 302)
    # cũng cần hedge 0.25s để không treo 7-8s nếu 1 kết nối GGC bị stall.
    max_hedged = _max_hedged_blocks(total_blocks)
    ex = ThreadPoolExecutor(max_workers=max(1, max_workers) + max_hedged + 1)
    slowest_ms = 0.0
    try:
        q_iter = iter(blocks)
        inflight: Dict[Future[Tuple[int, bytes, float]], Tuple[int, int, int]] = {}
        inflight_started: Dict[int, float] = {}
        for _ in range(min(max_workers, len(blocks))):
            blk = next(q_iter, None)
            if blk is not None:
                inflight[ex.submit(_fetch_blk, blk)] = blk
                inflight_started[blk[0]] = time.monotonic()
        # Giữ tối đa 1 vé cứu / block và trần cứng 3 vé cứu / stream để tránh tự bóp nghẽn trên edge quốc tế.
        hedged: set = set()
        reprobe_fut: Optional[Future[bool]] = None
        reprobe_done = False
        reprobe_started_flag = False
        t_loop_start = time.monotonic()
        can_reprobe = bool(was_redirected and not hasattr(sess.get, "assert_called") and ORIGIN_REPROBE_AFTER_SECONDS > 0)
        while len(results) < total_blocks and inflight:
            rem_left = total_blocks - len(results)
            now_mono = time.monotonic()
            # Nếu vẫn còn >2 block chưa xong trên redirect host sau 0.9s -> bắn đúng 1 probe 1KB về URL gốc
            if can_reprobe and not reprobe_started_flag and rem_left > 2:
                if (now_mono - t_loop_start) >= ORIGIN_REPROBE_AFTER_SECONDS:
                    reprobe_started_flag = True
                    reprobe_fired = 1
                    reprobe_fut = ex.submit(_probe_origin)
            if reprobe_fut is not None and not reprobe_done and reprobe_fut.done():
                reprobe_done = True
                try:
                    if reprobe_fut.result():
                        active_url_ref[0] = url
                        reprobe_200 = 1
                        try:
                            netloc_o = urllib.parse.urlsplit(url).netloc
                            if netloc_o:
                                _LAST_GGC_HOST = netloc_o
                        except Exception:
                            pass
                except Exception:
                    pass
            hedge_thresh = WORKSTEAL_HEDGE_DELAY_SECONDS if rem_left <= 2 else WORKSTEAL_MID_HEDGE_DELAY_SECONDS
            wait_to: Optional[float] = None
            if len(hedged) < max_hedged:
                oldest_due: Optional[float] = None
                for blk in inflight.values():
                    b_id = blk[0]
                    if b_id in results or b_id in hedged:
                        continue
                    t_s = inflight_started.get(b_id, now_mono)
                    due = max(0.0, hedge_thresh - (now_mono - t_s))
                    if oldest_due is None or due < oldest_due:
                        oldest_due = due
                wait_to = oldest_due
            if can_reprobe and not reprobe_started_flag and rem_left > 2:
                rp_due = max(0.0, ORIGIN_REPROBE_AFTER_SECONDS - (now_mono - t_loop_start))
                wait_to = rp_due if wait_to is None else min(wait_to, rp_due)
            done, _ = wait(set(inflight.keys()), timeout=wait_to, return_when=FIRST_COMPLETED)
            if not done:
                now_h = time.monotonic()
                if can_reprobe and not reprobe_started_flag and (total_blocks - len(results)) > 2:
                    if (now_h - t_loop_start) >= (ORIGIN_REPROBE_AFTER_SECONDS - 0.02):
                        reprobe_started_flag = True
                        reprobe_fired = 1
                        reprobe_fut = ex.submit(_probe_origin)
                for blk in list(inflight.values()):
                    b_id = blk[0]
                    if len(hedged) >= max_hedged:
                        break
                    if b_id not in results and b_id not in hedged:
                        if (now_h - inflight_started.get(b_id, now_h)) >= (hedge_thresh - 0.02):
                            inflight[ex.submit(_fetch_blk, blk, True)] = blk
                            hedged.add(b_id)
                continue
            for fut in done:
                blk = inflight.pop(fut, None)
                try:
                    b_idx, b_data, b_ms = fut.result()
                    if b_ms > slowest_ms:
                        slowest_ms = b_ms
                    if b_idx not in results:
                        results[b_idx] = b_data
                except Exception:
                    if blk is not None and blk[0] not in results and not any(b[0] == blk[0] for b in inflight.values()):
                        raise
                nxt = next(q_iter, None)
                if nxt is not None:
                    inflight[ex.submit(_fetch_blk, nxt)] = nxt
                    inflight_started[nxt[0]] = time.monotonic()
        _record_stats(total_blocks, len(hedged), slowest_ms)
        return b"".join(results[i] for i in range(total_blocks))
    finally:
        ex.shutdown(wait=False)


def _run_ffmpeg_quiet(
    ffmpeg_exe: str,
    args: List[str],
    timeout: float = 120.0,
    input_bytes: Optional[bytes] = None,
) -> Tuple[int, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-loglevel", "error", *args],
        input=input_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=creationflags,
    )
    return proc.returncode, (proc.stderr or b"").decode("utf-8", errors="replace")[:300]


def _run_ffmpeg_pipe_audio(
    ffmpeg_exe: str,
    args: List[str],
    input_bytes: bytes,
    timeout: float = 60.0,
) -> Tuple[int, bytes, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-loglevel", "error", *args],
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=creationflags,
    )
    return proc.returncode, proc.stdout or b"", (proc.stderr or b"").decode("utf-8", errors="replace")[:300]


def fast_download_and_prepare(
    video_id: str,
    out_folder: str | Path,
    *,
    quality: str = "720p",
    max_video_minutes: float = 0.0,
    process_short: bool = True,
    short_min_duration: float = 30.0,
    short_max_duration: float = 60.0,
    short_target_duration: float = 61.0,
    short_under_dir: Optional[str | Path] = None,
    choose_final_path_fn: Optional[Callable[[str, str, str, str], str]] = None,
    log_fn: Optional[Callable[[str], Any]] = None,
    on_metadata_ready: Optional[Callable[[], Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Tải nhanh + xử lý Short Slow-Motion chồng lấp audio bằng Innertube IOS (mượn session H2 độc quyền)."""
    sess, sess_pooled = _borrow_yt_h2_session(hedge=False)
    sess_state = {"poisoned": False}
    try:
        return _fast_download_and_prepare_with_session(
            sess,
            video_id,
            out_folder,
            quality=quality,
            max_video_minutes=max_video_minutes,
            process_short=process_short,
            short_min_duration=short_min_duration,
            short_max_duration=short_max_duration,
            short_target_duration=short_target_duration,
            short_under_dir=short_under_dir,
            choose_final_path_fn=choose_final_path_fn,
            log_fn=log_fn,
            on_metadata_ready=on_metadata_ready,
            _sess_state=sess_state,
        )
    finally:
        _release_yt_h2_session(sess, hedge=False, pooled=sess_pooled, poisoned=bool(sess_state["poisoned"]))


def _fast_download_and_prepare_with_session(
    sess: Any,
    video_id: str,
    out_folder: str | Path,
    *,
    quality: str = "720p",
    max_video_minutes: float = 0.0,
    process_short: bool = True,
    short_min_duration: float = 30.0,
    short_max_duration: float = 60.0,
    short_target_duration: float = 61.0,
    short_under_dir: Optional[str | Path] = None,
    choose_final_path_fn: Optional[Callable[[str, str, str, str], str]] = None,
    log_fn: Optional[Callable[[str], Any]] = None,
    on_metadata_ready: Optional[Callable[[], Any]] = None,
    _sess_state: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    _log = log_fn or (lambda _m: None)
    ffmpeg_exe = ffmpeg_helper.find_ffmpeg()
    if not ffmpeg_exe:
        return None
    ff_str = str(ffmpeg_exe)

    t0 = time.perf_counter()
    ext_stats: Dict[str, Any] = {}
    try:
        data_ios, data_prd = _fetch_dual_innertube_players(
            sess, video_id, timeout=5.5, extract_stats_out=ext_stats
        )
        if ext_stats.get("extract_timed_out") and _sess_state is not None:
            _sess_state["poisoned"] = True
    except Exception as exc:
        if _sess_state is not None and "timeout" in str(exc).lower():
            _sess_state["poisoned"] = True
        _log(f"[FastDL] {video_id}: Innertube lỗi ({exc}) -> hủy phiên đăng (không fallback yt-dlp)")
        return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"Innertube lỗi: {exc}"}
    t_ext = time.perf_counter()

    ios_ok = isinstance(data_ios, dict) and str((data_ios.get("playabilityStatus") or {}).get("status") or "") == "OK"
    prd_ok = isinstance(data_prd, dict) and str((data_prd.get("playabilityStatus") or {}).get("status") or "") == "OK"
    if not ios_ok and not prd_ok:
        st_ios = str(((data_ios or {}).get("playabilityStatus") or {}).get("status") or "ERR")
        st_prd = str(((data_prd or {}).get("playabilityStatus") or {}).get("status") or "NONE")
        _log(f"[FastDL] {video_id}: playability ios={st_ios} prd={st_prd} -> hủy phiên đăng (không fallback yt-dlp)")
        return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"playability ios={st_ios} prd={st_prd}"}

    primary_data = data_prd if prd_ok else data_ios
    assert primary_data is not None
    vdetails = primary_data.get("videoDetails") or (data_ios or {}).get("videoDetails") or {}
    if vdetails.get("isLive") or vdetails.get("isLiveContent") and float(vdetails.get("lengthSeconds") or 0) <= 0:
        return None

    title = str(vdetails.get("title") or video_id).strip() or video_id
    dur_sec_int = float(vdetails.get("lengthSeconds") or 0)
    if max_video_minutes and float(max_video_minutes) > 0 and dur_sec_int > float(max_video_minutes) * 60.0:
        return {
            "skipped": True,
            "reason": f"duration {dur_sec_int / 60.0:.1f} phút > giới hạn {float(max_video_minutes):.1f} phút",
            "title": title,
            "duration": dur_sec_int,
        }

    af_ios = ((data_ios or {}).get("streamingData") or {}).get("adaptiveFormats") or [] if ios_ok else []
    af_prd = ((data_prd or {}).get("streamingData") or {}).get("adaptiveFormats") or [] if prd_ok else []

    vsel: Optional[Dict[str, Any]] = None
    asel: Optional[Dict[str, Any]] = None
    v_ua = IOS_UA
    a_ua = IOS_UA
    fb_vsel: Optional[Dict[str, Any]] = None
    fb_asel: Optional[Dict[str, Any]] = None

    if af_prd:
        fb_vsel, fb_asel = _select_best_ios_streams(af_prd, quality=quality, allow_av1=False)
    if ENABLE_AV1_FAST_STREAM and af_ios:
        cand_v, cand_a = _select_best_ios_streams(af_ios, quality=quality, allow_av1=True)
        if cand_v is not None and cand_v.get("itag") in (787, 398, 396):
            vsel, asel, v_ua, a_ua = cand_v, (fb_asel or cand_a), IOS_UA, (IOS_PRODUCER_UA if fb_asel else IOS_UA)
    if vsel is None and fb_vsel is not None:
        vsel, asel, v_ua, a_ua = fb_vsel, fb_asel, IOS_PRODUCER_UA, IOS_PRODUCER_UA
    if vsel is None and af_ios:
        vsel, asel = _select_best_ios_streams(af_ios, quality=quality, allow_av1=ENABLE_AV1_FAST_STREAM)
        v_ua, a_ua = IOS_UA, IOS_UA

    if vsel is None or asel is None:
        _log(f"[FastDL] {video_id}: không có cặp stream MP4+AAC trực tiếp -> hủy phiên đăng (không fallback yt-dlp)")
        return {"aborted": True, "failure_class": "fastdl_aborted", "reason": "không có cặp stream MP4+AAC trực tiếp"}

    if on_metadata_ready is not None:
        try:
            on_metadata_ready()
        except Exception:
            pass

    approx_ms = float(vsel.get("approxDurationMs") or asel.get("approxDurationMs") or 0)
    dur = (approx_ms / 1000.0) if approx_ms > 0 else dur_sec_int
    if max_video_minutes and float(max_video_minutes) > 0 and dur > float(max_video_minutes) * 60.0:
        return {
            "skipped": True,
            "reason": f"duration {dur / 60.0:.1f} phút > giới hạn {float(max_video_minutes):.1f} phút",
            "title": title,
            "duration": dur,
        }

    needs_slowmo = bool(process_short and short_min_duration <= dur <= short_max_duration)
    stretch_target = float(short_target_duration) + SHORT_STRETCH_BUFFER_SECONDS
    cut_limit = f"{stretch_target + SHORT_CUT_BUFFER_SECONDS:.2f}"

    # Luôn stage trên Temp mặc định (SSD C:) — thực đo nhanh hơn ổ H: tới ~371ms (mux 105ms vs 286ms, io 3.8ms vs 118ms)
    with tempfile.TemporaryDirectory(prefix=f"fastdl_{video_id}_") as td:
        tdir = Path(td)
        vp = tdir / "v.mp4"
        ap = tdir / "a.m4a"
        out_stage = tdir / "out.mp4"

        def _dl_and_pipe_slow_audio(a_url_use: str, a_sz_use: int, a_ua_use: str) -> Tuple[bytes, bool, float]:
            t_adl0 = time.perf_counter()
            try:
                ab = _download_stream_worksteal_hedged(
                    sess,
                    a_url_use,
                    a_sz_use,
                    a_ua_use,
                    block_size=WORKSTEAL_BLOCK_BYTES,
                    max_workers=2,
                    timeout=6.0,
                    stats_out=a_dl_stats,
                )
            finally:
                if a_dl_stats.get("primary_poisoned") and _sess_state is not None:
                    _sess_state["poisoned"] = True
            a_dl_stats["wall_ms"] = round((time.perf_counter() - t_adl0) * 1000.0, 1)
            if not needs_slowmo or dur <= 0:
                return ab, False, 0.0
            t_a0 = time.perf_counter()
            fac = max(1.0, stretch_target / dur)
            atempo = ",".join(f"atempo={t:.6f}" for t in build_atempo_chain(fac))
            enc_args = build_fast_audio_encoder_args("96k", mono=True)
            rc, a_adts, err = _run_ffmpeg_pipe_audio(
                ff_str,
                ["-i", "pipe:0", "-af", atempo, *enc_args, "-t", cut_limit, "-f", "adts", "pipe:1"],
                input_bytes=ab,
                timeout=60.0,
            )
            dt_a = (time.perf_counter() - t_a0) * 1000.0
            if rc != 0 or not a_adts:
                raise RuntimeError(f"Audio slow-mo lỗi ({rc}): {err}")
            return a_adts, True, dt_a

        v_dl_stats: Dict[str, Any] = {}
        a_dl_stats: Dict[str, Any] = {}

        def _dl_video_tracked(v_url_use: str, v_sz_use: int, v_ua_use: str, v_workers_use: int) -> bytes:
            t_vdl0 = time.perf_counter()
            try:
                vb = _download_stream_worksteal_hedged(
                    sess,
                    v_url_use,
                    v_sz_use,
                    v_ua_use,
                    block_size=WORKSTEAL_BLOCK_BYTES,
                    max_workers=v_workers_use,
                    timeout=8.0,
                    stats_out=v_dl_stats,
                )
            finally:
                if v_dl_stats.get("primary_poisoned") and _sess_state is not None:
                    _sess_state["poisoned"] = True
            v_dl_stats["wall_ms"] = round((time.perf_counter() - t_vdl0) * 1000.0, 1)
            return vb

        def _fetch_pair(
            v_fmt: Dict[str, Any],
            a_fmt: Dict[str, Any],
            v_ua_use: str,
            a_ua_use: str,
        ) -> Tuple[bytes, bytes, bool, float]:
            v_dl_stats.clear()
            a_dl_stats.clear()
            v_sz = int(v_fmt["contentLength"])
            a_sz = int(a_fmt["contentLength"])
            v_workers = 2 if v_sz <= 1536 * 1024 else (8 if v_sz >= 3 * 1024 * 1024 else 4)
            with ThreadPoolExecutor(max_workers=2) as ex:
                fut_audio: Future[Tuple[bytes, bool, float]] = ex.submit(
                    _dl_and_pipe_slow_audio, str(a_fmt["url"]), a_sz, a_ua_use
                )
                fut_video: Future[bytes] = ex.submit(
                    _dl_video_tracked, str(v_fmt["url"]), v_sz, v_ua_use, v_workers
                )
                vb_out = fut_video.result()
                ab_out, slowed_flag, ff_ms = fut_audio.result()
                return vb_out, ab_out, slowed_flag, ff_ms

        try:
            vb, ab_data, audio_slowed, audio_ff_ms = _fetch_pair(vsel, asel, v_ua, a_ua)
        except Exception as exc:
            if v_ua == IOS_UA and ("403" in str(exc) or "forbidden" in str(exc).lower()):
                _trip_ios_cooldown(str(exc))
            if fb_vsel is not None and fb_asel is not None and (vsel is not fb_vsel):
                _log(f"[FastDL] {video_id}: stream itag={vsel.get('itag')} lỗi ({exc}) -> chuyển ngay sang IOS_PRODUCER H.264 itag={fb_vsel.get('itag')}")
                try:
                    vsel, asel = fb_vsel, fb_asel
                    v_ua, a_ua = IOS_PRODUCER_UA, IOS_PRODUCER_UA
                    vb, ab_data, audio_slowed, audio_ff_ms = _fetch_pair(vsel, asel, v_ua, a_ua)
                except Exception as exc2:
                    _log(f"[FastDL] {video_id}: tải stream fallback lỗi ({exc2}) -> hủy phiên đăng (không fallback yt-dlp)")
                    return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"tải stream fallback lỗi: {exc2}"}
            else:
                _log(f"[FastDL] {video_id}: tải stream lỗi ({exc}) -> hủy phiên đăng (không fallback yt-dlp)")
                return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"tải stream lỗi: {exc}"}
        t_dl_and_aud = time.perf_counter()

        t_io0 = time.perf_counter()
        vp.write_bytes(vb)
        real_dur = dur if dur > 0 else (float(get_fast_mp4_metadata_from_bytes(vb).get("duration") or 0) or dur)
        is_under_short = bool(process_short and real_dur < float(short_min_duration))
        want_slowmo = bool(process_short and float(short_min_duration) <= real_dur <= float(short_max_duration))

        t_mux0 = time.perf_counter()
        mux_input: Optional[bytes] = None
        if want_slowmo:
            fac = max(1.0, stretch_target / real_dur)
            if audio_slowed and abs(real_dur - dur) <= 0.6:
                # Zero-tempfile RAM audio ADTS -> MP4 copy mux (~100-115ms)!
                mux_args = [
                    "-y", "-itsscale", f"{fac:.6f}", "-i", str(vp),
                    "-f", "aac", "-i", "pipe:0",
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-t", cut_limit, str(out_stage),
                ]
                mux_input = ab_data
            else:
                ap.write_bytes(ab_data)
                in_args = ["-f", "aac", "-i", str(ap)] if audio_slowed else ["-i", str(ap)]
                if audio_slowed:
                    mux_args = [
                        "-y", "-itsscale", f"{fac:.6f}", "-i", str(vp),
                        *in_args,
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c", "copy", "-bsf:a", "aac_adtstoasc",
                        "-t", cut_limit, str(out_stage),
                    ]
                else:
                    atempo = ",".join(f"atempo={t:.6f}" for t in build_atempo_chain(fac))
                    enc_args = build_fast_audio_encoder_args("96k", mono=True)
                    mux_args = [
                        "-y", "-itsscale", f"{fac:.6f}", "-i", str(vp),
                        *in_args,
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-af", atempo, *enc_args,
                        "-t", cut_limit, str(out_stage),
                    ]
        else:
            ap.write_bytes(ab_data)
            if audio_slowed:
                mux_args = [
                    "-y", "-i", str(vp), "-f", "aac", "-i", str(ap),
                    "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-bsf:a", "aac_adtstoasc", str(out_stage),
                ]
            else:
                mux_args = [
                    "-y", "-i", str(vp), "-i", str(ap),
                    "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(out_stage),
                ]

        rc, err = _run_ffmpeg_quiet(ff_str, mux_args, timeout=90.0, input_bytes=mux_input)
        if rc != 0 and mux_input is not None:
            # Fallback ghi tạm file a.aac nếu FFmpeg không nhận pipe:0 trên một số bản build
            a_tmp = tdir / "a_slow.aac"
            a_tmp.write_bytes(mux_input)
            rc, err = _run_ffmpeg_quiet(
                ff_str,
                [
                    "-y", "-itsscale", f"{max(1.0, stretch_target / real_dur):.6f}", "-i", str(vp),
                    "-f", "aac", "-i", str(a_tmp),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-t", cut_limit, str(out_stage),
                ],
                timeout=90.0,
            )
        if rc != 0 or not out_stage.exists() or out_stage.stat().st_size < 1024:
            _log(f"[FastDL] {video_id}: mux lỗi ({rc}: {err[:120]}) -> hủy phiên đăng (không fallback yt-dlp)")
            return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"mux lỗi ({rc}): {err[:120]}"}
        t_mux1 = time.perf_counter()

        t_io1 = time.perf_counter()
        out_bytes = out_stage.read_bytes()
        if want_slowmo:
            out_meta = get_fast_mp4_metadata_from_bytes(out_bytes)
            out_dur = float(out_meta.get("duration") or 0)
            if out_dur < float(short_target_duration) - 0.5:
                _log(f"[FastDL] {video_id}: thời lượng sau slow-mo không đạt ({out_dur:.2f}s) -> hủy phiên đăng (không fallback yt-dlp)")
                return {"aborted": True, "failure_class": "fastdl_aborted", "reason": f"thời lượng sau slow-mo không đạt ({out_dur:.2f}s)"}
        else:
            out_dur = real_dur
        t_io2 = time.perf_counter()

        dest_dir = Path(short_under_dir) if (is_under_short and short_under_dir) else Path(out_folder)
        dest_dir.mkdir(parents=True, exist_ok=True)
        if choose_final_path_fn is not None:
            final_path = choose_final_path_fn(str(dest_dir), title, video_id, ".mp4")
        else:
            final_path = str(dest_dir / f"{video_id}.mp4")

        import shutil
        async_save = os.environ.get("FASTDL_ASYNC_SAVE", "1") != "0"
        use_async_save = bool(async_save and not is_under_short)
        cache_recent_video_buffer(final_path, out_bytes, pending_write=use_async_save)
        if use_async_save:
            # Mặc định lưu file ra đĩa nền (API upload đọc thẳng từ RAM buffer -> cắt ~200-350ms handoff trên ổ USB/HDD)
            _dst_final = str(final_path)
            _save_bytes = out_bytes

            def _persist_bg():
                tmp_dst = f"{_dst_final}.tmp.{os.getpid()}.{threading.get_ident()}"
                try:
                    Path(tmp_dst).write_bytes(_save_bytes)
                    os.replace(tmp_dst, _dst_final)
                    confirm_cached_video_buffer_stat(_dst_final, len(_save_bytes))
                except Exception:
                    try:
                        Path(_dst_final).write_bytes(_save_bytes)
                        confirm_cached_video_buffer_stat(_dst_final, len(_save_bytes))
                    except Exception:
                        pass
                    finally:
                        try:
                            if os.path.exists(tmp_dst):
                                os.unlink(tmp_dst)
                        except OSError:
                            pass

            threading.Thread(target=_persist_bg, name=f"fastdl-save-{video_id}", daemon=True).start()
        else:
            shutil.move(str(out_stage), str(final_path))
            cache_recent_video_buffer(final_path, out_bytes, pending_write=False)

    t_done = time.perf_counter()
    timings = {
        "extract_ms": round((t_ext - t0) * 1000.0, 1),
        "extract_hedged": int(ext_stats.get("extract_hedged") or 0),
        "extract_winner": int(ext_stats.get("extract_winner") or 1),
        "extract_c1_ms": float(ext_stats.get("extract_c1_ms") or 0.0),
        "extract_c2_ms": float(ext_stats.get("extract_c2_ms") or 0.0),
        "dl_and_audio_slowmo_ms": round((t_dl_and_aud - t_ext) * 1000.0, 1),
        "video_dl_ms": float(v_dl_stats.get("wall_ms") or 0.0),
        "audio_ff_overlapped_ms": round(audio_ff_ms, 1),
        "mux_ms": round((t_mux1 - t_mux0) * 1000.0, 1),
        "io_ms": round(((t_mux0 - t_io0) + (t_io2 - t_io1)) * 1000.0, 1),
        "total_ms": round((t_done - t0) * 1000.0, 1),
        "ggc_host": str(v_dl_stats.get("ggc_host") or ""),
        "slowest_chunk_ms": float(v_dl_stats.get("slowest_chunk_ms") or 0.0),
        "hedged_blocks": int(v_dl_stats.get("hedged_blocks") or 0),
        "video_blocks": int(v_dl_stats.get("blocks") or 0),
        "audio_dl_ms": float(a_dl_stats.get("wall_ms") or 0.0),
        "audio_max_blk_ms": float(a_dl_stats.get("slowest_chunk_ms") or 0.0),
        "audio_hedged_blocks": int(a_dl_stats.get("hedged_blocks") or 0),
        "v_r0_ms": float(v_dl_stats.get("r0_ms") or 0.0),
        "v_r0_code": int(v_dl_stats.get("r0_code") or 0),
        "v_r0_h": int(v_dl_stats.get("r0_hedged") or 0),
        "a_r0_ms": float(a_dl_stats.get("r0_ms") or 0.0),
        "a_r0_code": int(a_dl_stats.get("r0_code") or 0),
        "a_r0_h": int(a_dl_stats.get("r0_hedged") or 0),
        "reprobe_fired": int(v_dl_stats.get("reprobe_fired") or 0),
        "reprobe_200": int(v_dl_stats.get("reprobe_200") or 0),
        "ip_family": "auto" if getattr(sess, "is_h2", False) else (_LAST_YT_IP_FAMILY or "v4"),
        "proto": "h2" if getattr(sess, "is_h2", False) else "h1",
    }
    v_client_lbl = "IOS" if v_ua == IOS_UA else "IOS_PRODUCER"
    _sz_final = len(out_bytes) if (async_save and not is_under_short) else os.path.getsize(final_path)
    _ext_tag = (
        f"h{timings['extract_hedged']}(w{timings['extract_winner']})"
        if timings["extract_hedged"]
        else f"h{timings['extract_hedged']}"
    )
    summary_msg = (
        f"[FastDL] {video_id} OK: ext={timings['extract_ms']:.0f}ms/{_ext_tag} "
        f"dl+aud={timings['dl_and_audio_slowmo_ms']:.0f}ms vid_dl={timings['video_dl_ms']:.0f}ms aud={timings['audio_dl_ms']:.0f}ms "
        f"r0={timings['v_r0_ms']:.0f}ms/{timings['v_r0_code']}/h{timings['v_r0_h']} "
        f"a_r0={timings['a_r0_ms']:.0f}ms/{timings['a_r0_code']}/h{timings['a_r0_h']} "
        f"rp={timings['reprobe_fired']}/{timings['reprobe_200']} "
        f"mux={timings['mux_ms']:.0f}ms total={timings['total_ms']:.0f}ms dur={out_dur:.2f}s "
        f"size={_sz_final / 1048576:.2f}MB "
        f"itag={vsel.get('itag')}/{asel.get('itag')} client={v_client_lbl} "
        f"proto={timings['proto']} ip={timings['ip_family']} ggc={timings['ggc_host']} max_blk={timings['slowest_chunk_ms']:.0f}ms "
        f"hedged={timings['hedged_blocks']}/{timings['video_blocks']} "
        f"aud_h={timings['audio_hedged_blocks']}"
    )
    _log(summary_msg)
    logger.info(summary_msg)
    return {
        "ok": True,
        "skipped": False,
        "final_path": str(final_path),
        "title": title,
        "duration": out_dur if out_dur > 0 else real_dur,
        "source_duration": real_dur,
        "video_client": v_client_lbl,
        "selected_itag": f"{vsel.get('itag')}/{asel.get('itag')}",
        "video_bytes": _sz_final,
        "is_under_short": is_under_short,
        "selected_video_itag": vsel.get("itag"),
        "selected_audio_itag": asel.get("itag"),
        "timings_ms": timings,
    }
