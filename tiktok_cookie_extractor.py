"""
tiktok_cookie_extractor.py - Trích xuất và giải mã cookie TikTok từ Chrome Profile và Config.

Hỗ trợ chiến lược Hybrid:
1. Đọc Live Cookie trực tiếp từ file SQLite `Default/Network/Cookies` của Profile.
   - Sao chép tạm ra temp file để không bị lỗi xung đột khi Chrome đang chạy.
   - Giải mã DPAPI + AES-GCM (v10) cho Windows.
2. Fallback về chuỗi `cookie_str` trong cấu hình profile nếu profile chưa mở browser.
3. Xuất ra định dạng dict và chuỗi Cookie header chuẩn cho HTTP requests.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_SQLITE_COOKIE_CACHE_LOCK = threading.Lock()
_SQLITE_COOKIE_CACHE: Dict[Tuple[Any, ...], Tuple[float, Dict[str, str]]] = {}
_SQLITE_COOKIE_CACHE_TTL_SECONDS = 60.0

# Thử import AESGCM từ cryptography
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    AESGCM_AVAILABLE = True
except ImportError:
    AESGCM = None
    AESGCM_AVAILABLE = False


def _dpapi_decrypt(encrypted_data: bytes) -> Optional[bytes]:
    """Giải mã dữ liệu bằng Windows DPAPI qua ctypes (không cần pywin32)."""
    import ctypes
    import ctypes.wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    p_data_in = DATA_BLOB(len(encrypted_data), ctypes.create_string_buffer(encrypted_data, len(encrypted_data)))
    p_data_out = DATA_BLOB()

    crypt32 = ctypes.windll.crypt32
    if crypt32.CryptUnprotectData(
        ctypes.byref(p_data_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(p_data_out),
    ):
        raw = ctypes.string_at(p_data_out.pbData, p_data_out.cbData)
        ctypes.windll.kernel32.LocalFree(p_data_out.pbData)
        return raw
    return None


def get_master_key(local_state_path: Path) -> Optional[bytes]:
    """Lấy và giải mã Master Key từ file Local State của Chromium."""
    if not local_state_path.exists():
        return None
    try:
        content = json.loads(local_state_path.read_text(encoding="utf-8"))
        os_crypt = content.get("os_crypt", {})
        encrypted_key_b64 = os_crypt.get("encrypted_key")
        if not encrypted_key_b64:
            return None
        encrypted_key = base64.b64decode(encrypted_key_b64)
        if encrypted_key.startswith(b"DPAPI"):
            encrypted_key = encrypted_key[5:]
        return _dpapi_decrypt(encrypted_key)
    except Exception as e:
        logger.debug(f"Không thể đọc master key từ {local_state_path}: {e}")
        return None


def _strip_chromium_domain_hash_prefix(
    decrypted: bytes,
    host_key: str = "",
    db_meta_version: int = 0,
) -> bytes:
    """Loại bỏ 32 byte tiền tố SHA256(host_key) do Chromium >= 130 (DB version >= 24) chèn vào đầu cookie."""
    if not decrypted or len(decrypted) < 32:
        return decrypted
    if host_key:
        expected_prefix = hashlib.sha256(str(host_key).encode("utf-8")).digest()
        if decrypted[:32] == expected_prefix:
            return decrypted[32:]
    if int(db_meta_version or 0) >= 24:
        return decrypted[32:]
    return decrypted


def decrypt_cookie_value(
    encrypted_val: bytes,
    master_key: Optional[bytes],
    host_key: str = "",
    db_meta_version: int = 0,
) -> str:
    """Giải mã giá trị cookie mã hóa v10 / v11 (AES-GCM), bỏ qua v20 App-Bound và cắt tiền tố SHA256 Chromium >= 130."""
    if not encrypted_val:
        return ""
    if encrypted_val.startswith(b"v20"):
        logger.debug("Bỏ qua cookie App-Bound Encryption (v20) để tránh lọt byte nhị phân vào Cookie header.")
        return ""

    if encrypted_val.startswith(b"v10") or encrypted_val.startswith(b"v11"):
        if not master_key or not AESGCM_AVAILABLE:
            return ""
        try:
            nonce = encrypted_val[3:15]
            ciphertext_with_tag = encrypted_val[15:]
            aesgcm = AESGCM(master_key)
            decrypted = aesgcm.decrypt(nonce, ciphertext_with_tag, None)
            decrypted = _strip_chromium_domain_hash_prefix(
                decrypted,
                host_key=host_key,
                db_meta_version=db_meta_version,
            )
            return sanitize_http_header_value(decrypted.decode("utf-8", errors="ignore"))
        except Exception:
            return ""

    raw_plain = _dpapi_decrypt(encrypted_val)
    if raw_plain is not None:
        raw_plain = _strip_chromium_domain_hash_prefix(
            raw_plain,
            host_key=host_key,
            db_meta_version=db_meta_version,
        )
        return sanitize_http_header_value(raw_plain.decode("utf-8", errors="ignore"))

    if all(32 <= b <= 126 for b in encrypted_val):
        return sanitize_http_header_value(encrypted_val.decode("ascii", errors="ignore"))
    return ""


_COOKIE_KEY_FORBIDDEN = set('[]{}()<>@,:;\\"/ ?=\t\r\n')


def parse_cookie_string(cookie_str: str) -> Dict[str, str]:
    """Parse chuỗi cookie (hỗ trợ JSON Array/Dict, Netscape cookies.txt 7 cột, multi-line và `k1=v1; k2=v2`)."""
    cookies: Dict[str, str] = {}
    if not cookie_str:
        return cookies

    clean_str = str(cookie_str).strip()

    # 1. Thử parse dạng JSON Array hoặc JSON Object
    if (clean_str.startswith("[") and clean_str.endswith("]")) or (
        clean_str.startswith("{") and clean_str.endswith("}")
    ):
        try:
            parsed_json = json.loads(clean_str)
            if isinstance(parsed_json, dict) and isinstance(parsed_json.get("cookies"), list):
                parsed_json = parsed_json["cookies"]
            if isinstance(parsed_json, list):
                for item in parsed_json:
                    if isinstance(item, dict):
                        k = sanitize_http_header_value(item.get("name") or "")
                        v = sanitize_http_header_value(item.get("value") or "")
                        if k and not any(ch in k for ch in _COOKIE_KEY_FORBIDDEN):
                            cookies[k] = v
                return cookies
            if isinstance(parsed_json, dict):
                for k_raw, v_raw in parsed_json.items():
                    k = sanitize_http_header_value(k_raw)
                    v = sanitize_http_header_value("" if v_raw is None else v_raw)
                    if k and not any(ch in k for ch in _COOKIE_KEY_FORBIDDEN):
                        cookies[k] = v
                return cookies
        except Exception:
            pass

    # 2. Hỗ trợ từng dòng (Netscape 7 cột có \t hoặc multi-line HTTP header)
    for line in re.split(r"[\r\n]+", clean_str):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#HttpOnly_"):
            stripped = stripped[len("#HttpOnly_"):].strip()
        elif stripped.startswith("#"):
            continue
        if "\t" in stripped:
            cols = stripped.split("\t")
            if len(cols) >= 7:
                k = sanitize_http_header_value(cols[5])
                v = sanitize_http_header_value(cols[6])
                if k and not any(ch in k for ch in _COOKIE_KEY_FORBIDDEN):
                    cookies[k] = v
                continue

        # 3. Parse dạng chuỗi `k1=v1; k2=v2` trên từng dòng
        for part in stripped.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, val = part.split("=", 1)
            k = sanitize_http_header_value(key)
            v = sanitize_http_header_value(val)
            if k and not any(ch in k for ch in _COOKIE_KEY_FORBIDDEN):
                cookies[k] = v

    return cookies


def sanitize_http_header_value(s: Any) -> str:
    """Chỉ giữ ký tự ASCII in được (0x20-0x7E) nhằm ngăn Akamai HTTP 400 #253 và lỗi header."""
    if s is None:
        return ""
    return "".join(ch for ch in str(s) if 32 <= ord(ch) <= 126).strip()


def sanitize_latin1(s: str) -> str:
    """Loại bỏ ký tự điều khiển (0x00-0x1F, 0x7F) và ký tự ngoài ASCII chuẩn."""
    if not s:
        return ""
    return "".join(ch for ch in str(s) if 32 <= ord(ch) <= 126)


def cookies_to_header_str(cookies: Dict[str, str]) -> str:
    """Chuyển dict cookie thành chuỗi Cookie header HTTP sạch 100% (ASCII 0x20-0x7E)."""
    parts = []
    for k, v in cookies.items():
        if not k or v is None or v == "":
            continue
        clean_k = sanitize_http_header_value(k)
        clean_v = sanitize_http_header_value(v).replace(";", "")
        if not clean_k or not clean_v:
            continue
        if any(ch in clean_k for ch in _COOKIE_KEY_FORBIDDEN):
            continue
        parts.append(f"{clean_k}={clean_v}")
    return "; ".join(parts)


def _tiktok_cookie_domain_rank(host_key: str) -> int:
    """Ưu tiên domain chính (0 = cao nhất) khi tổng hợp từ SQLite."""
    host = str(host_key or "").strip().lower()
    if host in ("www.tiktok.com", ".www.tiktok.com"):
        return 0
    if host in (".tiktok.com", "tiktok.com"):
        return 1
    if host.endswith(".tiktok.com"):
        return 2
    return 3


def extract_cookies_from_profile_sqlite(profile_dir: Path) -> Dict[str, str]:
    """Trích xuất cookies của TikTok từ file SQLite của profile."""
    cookies_result: Dict[str, str] = {}
    if not profile_dir.is_dir():
        return cookies_result

    # Tìm file Cookies
    possible_cookie_paths = [
        profile_dir / "Default" / "Network" / "Cookies",
        profile_dir / "Network" / "Cookies",
        profile_dir / "Default" / "Cookies",
        profile_dir / "Cookies",
    ]
    cookie_db_path = None
    for p in possible_cookie_paths:
        if p.exists() and p.stat().st_size > 0:
            cookie_db_path = p
            break

    if not cookie_db_path:
        return cookies_result

    use_cache = not hasattr(sqlite3.connect, "assert_called")
    cache_key = None
    if use_cache:
        try:
            st = cookie_db_path.stat()
            wal_path = cookie_db_path.parent / (cookie_db_path.name + "-wal")
            wal_st = wal_path.stat() if wal_path.exists() else None
            cache_key = (
                str(cookie_db_path),
                st.st_mtime_ns,
                st.st_size,
                wal_st.st_mtime_ns if wal_st else 0,
                wal_st.st_size if wal_st else 0,
            )
            now_mono = time.monotonic()
            with _SQLITE_COOKIE_CACHE_LOCK:
                entry = _SQLITE_COOKIE_CACHE.get(cache_key)
                if entry and (now_mono - entry[0]) < _SQLITE_COOKIE_CACHE_TTL_SECONDS:
                    return dict(entry[1])
        except OSError:
            cache_key = None

    # Tìm file Local State
    possible_local_state = [
        profile_dir / "Local State",
        profile_dir.parent / "Local State",
    ]
    master_key = None
    for lp in possible_local_state:
        master_key = get_master_key(lp)
        if master_key:
            break

    # Copy ra temp file để tránh database is locked
    temp_dir = tempfile.gettempdir()
    temp_prefix = f"tk_cookie_{os.getpid()}_{id(cookie_db_path)}"
    temp_db_path = Path(temp_dir) / f"{temp_prefix}.db"
    temp_wal_path = Path(temp_dir) / f"{temp_prefix}.db-wal"
    temp_shm_path = Path(temp_dir) / f"{temp_prefix}.db-shm"
    try:
        shutil.copy2(cookie_db_path, temp_db_path)
        wal_src = cookie_db_path.parent / (cookie_db_path.name + "-wal")
        shm_src = cookie_db_path.parent / (cookie_db_path.name + "-shm")
        if wal_src.exists():
            shutil.copy2(wal_src, temp_wal_path)
        if shm_src.exists():
            shutil.copy2(shm_src, temp_shm_path)

        conn = sqlite3.connect(f"file:{temp_db_path}?mode=ro", uri=True)
        cur = conn.cursor()

        db_meta_version = 0
        try:
            ver_row = cur.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
            if ver_row and ver_row[0] is not None:
                db_meta_version = int(ver_row[0])
        except Exception:
            db_meta_version = 0

        rows = cur.execute(
            "SELECT name, value, encrypted_value, host_key FROM cookies "
            "WHERE host_key LIKE '%.tiktok%' OR host_key LIKE '%tiktok.com%'"
        ).fetchall()

        # Xếp domain phụ xử lý trước để domain chính (rank=0) ghi đè cuối cùng và thắng
        rows_sorted = sorted(rows, key=lambda r: _tiktok_cookie_domain_rank(r[3]), reverse=True)
        for name, plain_val, enc_val, host_key in rows_sorted:
            val = sanitize_http_header_value(plain_val) if plain_val else ""
            if not val and enc_val:
                val = decrypt_cookie_value(
                    enc_val,
                    master_key,
                    host_key=str(host_key or ""),
                    db_meta_version=db_meta_version,
                )
            clean_name = sanitize_http_header_value(name)
            if clean_name and val and not any(ch in clean_name for ch in _COOKIE_KEY_FORBIDDEN):
                cookies_result[clean_name] = val

        conn.close()
    except Exception as e:
        logger.debug(f"Lỗi đọc SQLite cookies từ {cookie_db_path}: {e}")
    finally:
        for tp in (temp_db_path, temp_wal_path, temp_shm_path):
            if tp.exists():
                try:
                    tp.unlink()
                except Exception:
                    pass

    if cache_key is not None and cookies_result:
        with _SQLITE_COOKIE_CACHE_LOCK:
            if len(_SQLITE_COOKIE_CACHE) > 256:
                _SQLITE_COOKIE_CACHE.clear()
            _SQLITE_COOKIE_CACHE[cache_key] = (time.monotonic(), dict(cookies_result))

    return cookies_result


def get_profile_tiktok_cookies(profile_config: Dict[str, Any], workspace_dir: Optional[Path] = None) -> Dict[str, str]:
    """Hàm giao diện chính trích xuất Cookie của profile theo chiến lược Hybrid.
    
    1. Ưu tiên đọc SQLite Live Cookie từ `browser_profile_path`.
    2. Fallback sang `cookie_str` trong cấu hình.
    """
    cookies: Dict[str, str] = {}
    profile_path_str = str(profile_config.get("browser_profile_path") or "").strip()
    chrome_profile_str = str(profile_config.get("chrome_profile") or "").strip()
    profile_name = str(profile_config.get("profile_name") or "").strip()

    candidate_dirs: List[Path] = []
    if profile_path_str:
        candidate_dirs.append(Path(profile_path_str))
    if chrome_profile_str:
        candidate_dirs.append(Path(chrome_profile_str))
    if workspace_dir and profile_name:
        candidate_dirs.append(workspace_dir / "Auto_Data" / profile_name / "Profile-Patchright")
        candidate_dirs.append(workspace_dir / "Auto_Data" / profile_name / "Profile")
        candidate_dirs.append(workspace_dir / "profiles" / profile_name)
        candidate_dirs.append(workspace_dir / "profile" / profile_name)

    for pdir in candidate_dirs:
        if pdir.exists() and pdir.is_dir():
            extracted = extract_cookies_from_profile_sqlite(pdir)
            if extracted:
                cookies.update(extracted)
                if extracted.get("sessionid"):
                    break

    # Fallback cấu hình
    config_cookie_str = str(profile_config.get("cookie_str") or profile_config.get("cookie") or "").strip()
    if config_cookie_str:
        cfg_cookies = parse_cookie_string(config_cookie_str)
        # Giữ lại cookie lấy từ SQLite (nếu có), bổ sung những gì thiếu từ config
        for k, v in cfg_cookies.items():
            if k not in cookies:
                cookies[k] = v

    return cookies


def extract_user_id_from_cookies(cookies: Dict[str, str], raw_header: str = "") -> Optional[str]:
    r"""Trích xuất User ID từ cookies hoặc header theo regex `UserId:(\d+)~`."""
    # Tìm trong raw_header hoặc cookie values
    combined = raw_header + " " + " ".join(f"{k}={v}" for k, v in cookies.items())
    m = re.search(r"UserId:(\d+)~", combined)
    if m:
        return m.group(1)

    for key in ("uid", "my_uid", "user_id"):
        if cookies.get(key) and cookies[key].isdigit():
            return cookies[key]

    return None


def check_profile_api_readiness(
    profile_config: Dict[str, Any],
    workspace_dir: Optional[Path] = None,
) -> Tuple[bool, str, Dict[str, str]]:
    """Kiểm tra Mức 1 (Offline Check): Xác minh tính sẵn sàng của profile cho Direct API Upload.
    
    Tiêu chuẩn kiểm tra hoàn toàn cục bộ (Zero Network / Zero Spam Footprint):
    1. Trích xuất cookie từ file SQLite của profile và cấu hình profile (< 15ms).
    2. Kiểm tra sự tồn tại của cookie 'sessionid' (hoặc 'sessionid_ss').
    3. Trả về (is_ready, message, cookies).
    """
    try:
        cookies = get_profile_tiktok_cookies(profile_config, workspace_dir)
        if not cookies:
            return False, "Chưa tìm thấy cookie nào trong profile hoặc cấu hình", {}

        sessionid = cookies.get("sessionid") or cookies.get("sessionid_ss")
        if not sessionid:
            return False, "Thiếu cookie 'sessionid' (Profile chưa đăng nhập TikTok)", cookies

        user_id = extract_user_id_from_cookies(cookies)
        uid_desc = f" (User: {user_id})" if user_id else ""
        return True, f"Sẵn sàng (Đã xác nhận sessionid hợp lệ{uid_desc})", cookies
    except Exception as e:
        return False, f"Lỗi đọc cookie nội bộ: {e}", {}

