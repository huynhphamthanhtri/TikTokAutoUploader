# -*- coding: utf-8 -*-
"""
check_features.services.cookie_extractor - Trích xuất Cookie và User-Agent/Fingerprint offline.
Đọc trực tiếp từ file dữ liệu của browser profile (Default/Network/Cookies) KHÔNG CẦN BẬT TRÌNH DUYỆT.
Hỗ trợ cả cookie plaintext (antidetect) lẫn giải mã Chromium DPAPI + AES-256-GCM (Windows).
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import hashlib
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

from tiktok_cookie_extractor import cookies_to_header_str, sanitize_http_header_value

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None

logger = logging.getLogger("CookieExtractor")

DEFAULT_FALLBACK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

_CHROMIUM_EPOCH_OFFSET_SECONDS = 11644473600


def _is_chromium_cookie_expired(expires_utc: Any, now_ts: Optional[float] = None) -> bool:
    """Kiểm tra cookie Chromium có hết hạn chưa (expires_utc <= 0 là session cookie hợp lệ)."""
    if expires_utc is None or isinstance(expires_utc, bool):
        return False
    try:
        exp_int = int(expires_utc)
    except (TypeError, ValueError):
        return False
    if exp_int <= 0:
        return False
    current_unix = time.time() if now_ts is None else float(now_ts)
    now_chromium_us = int((current_unix + _CHROMIUM_EPOCH_OFFSET_SECONDS) * 1_000_000)
    return exp_int < now_chromium_us


def _tiktok_domain_priority(host_key: str) -> int:
    """Ưu tiên domain chính www.tiktok.com / .tiktok.com lên trước .tiktokw.us / .tiktokw.eu."""
    host = str(host_key or "").strip().lower()
    if host in ("www.tiktok.com", ".www.tiktok.com"):
        return 0
    if host in (".tiktok.com", "tiktok.com"):
        return 1
    if host.endswith(".tiktok.com"):
        return 2
    return 3


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def win32_crypt_unprotect_data(encrypted_bytes: bytes) -> Optional[bytes]:
    """Giải mã dữ liệu Windows DPAPI bằng CryptUnprotectData qua ctypes."""
    if not encrypted_bytes:
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        data_in = DATA_BLOB(len(encrypted_bytes), ctypes.cast(ctypes.create_string_buffer(encrypted_bytes), ctypes.POINTER(ctypes.c_byte)))
        data_out = DATA_BLOB()

        if crypt32.CryptUnprotectData(ctypes.byref(data_in), None, None, None, None, 0, ctypes.byref(data_out)):
            size = int(data_out.cbData)
            buffer = (ctypes.c_byte * size)()
            ctypes.memmove(buffer, data_out.pbData, size)
            ctypes.windll.kernel32.LocalFree(data_out.pbData)
            return bytes(buffer)
    except Exception as e:
        logger.debug(f"win32_crypt_unprotect_data error: {e}")
    return None


class CookieExtractor:
    """Bộ trích xuất Cookie và Fingerprint offline từ thư mục profile trình duyệt."""

    @staticmethod
    def resolve_profile_dirs(profile_config: Dict[str, Any]) -> Tuple[Optional[Path], Optional[Path]]:
        """
        Xác định đường dẫn thư mục profile data và thư mục cha chứa Local State.
        Trả về (profile_dir, user_data_root).
        """
        candidates: List[Path] = []
        p_path = profile_config.get("browser_profile_path") or profile_config.get("chrome_profile")
        if p_path:
            candidates.append(Path(p_path))

        # Thử tìm theo cấu trúc TikTokManager nếu có
        profile_name = profile_config.get("name") or profile_config.get("tiktok_id") or ""
        if profile_name:
            ttm_path = Path(os.path.expanduser("~")) / "AppData" / "Roaming" / "tiktokmanager" / "profiles" / profile_name
            candidates.append(ttm_path)

        for c in candidates:
            if c.exists() and c.is_dir():
                # Profile dir có thể là Default hoặc chính thư mục đó
                if (c / "Default").exists() and (c / "Default").is_dir():
                    return c / "Default", c
                return c, c.parent

        return None, None

    @staticmethod
    def locate_cookies_db(profile_dir: Path) -> Optional[Path]:
        """Tìm file SQLite Cookies trong thư mục profile."""
        search_paths = [
            profile_dir / "Network" / "Cookies",
            profile_dir / "Default" / "Network" / "Cookies",
            profile_dir / "Cookies",
        ]
        for p in search_paths:
            if p.exists() and p.is_file():
                return p
        return None

    @classmethod
    def get_aes_key_from_local_state(cls, user_data_root: Optional[Path]) -> Optional[bytes]:
        """Đọc và giải mã master key AES-256 từ file Local State."""
        if not user_data_root or not user_data_root.exists():
            return None

        local_state_paths = [
            user_data_root / "Local State",
            user_data_root.parent / "Local State",
        ]

        local_state_file = None
        for p in local_state_paths:
            if p.exists() and p.is_file():
                local_state_file = p
                break

        if not local_state_file:
            return None

        try:
            with open(local_state_file, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            encrypted_key_b64 = state_data.get("os_crypt", {}).get("encrypted_key")
            if not encrypted_key_b64:
                return None

            encrypted_key = base64.b64decode(encrypted_key_b64)
            # Khóa mã hóa bắt đầu bằng tiền tố DPAPI (5 bytes: b'DPAPI')
            if encrypted_key.startswith(b"DPAPI"):
                raw_key = encrypted_key[5:]
                master_key = win32_crypt_unprotect_data(raw_key)
                return master_key
        except Exception as e:
            logger.debug(f"Không thể giải mã AES key từ {local_state_file}: {e}")

        return None

    @classmethod
    def decrypt_cookie_value(
        cls,
        encrypted_blob: bytes,
        aes_key: Optional[bytes],
        host_key: str = "",
        db_meta_version: int = 0,
    ) -> str:
        """Giải mã một giá trị cookie nhị phân Chromium Windows."""
        if not encrypted_blob:
            return ""

        # Trường hợp Chrome 127+ App-Bound Encryption (tiền tố v20)
        if encrypted_blob.startswith(b"v20"):
            logger.warning("Phát hiện App-Bound Encryption (v20). Cần phân loại UNSUPPORTED_ENCRYPTION.")
            return ""

        # Trường hợp Chrome 80+ AES-256-GCM (tiền tố v10 hoặc v11)
        if encrypted_blob.startswith(b"v10") or encrypted_blob.startswith(b"v11"):
            if not aes_key or not AESGCM:
                return ""
            try:
                nonce = encrypted_blob[3:15]
                ciphertext = encrypted_blob[15:]
                aesgcm = AESGCM(aes_key)
                decrypted = aesgcm.decrypt(nonce, ciphertext, None)
                if len(decrypted) >= 32:
                    if host_key and decrypted[:32] == hashlib.sha256(str(host_key).encode("utf-8")).digest():
                        decrypted = decrypted[32:]
                    elif int(db_meta_version or 0) >= 24:
                        decrypted = decrypted[32:]
                return sanitize_http_header_value(decrypted.decode("utf-8", errors="ignore"))
            except Exception as e:
                logger.debug(f"Lỗi giải mã AESGCM cookie: {e}")
                return ""

        # Trường hợp Chrome cũ DPAPI trực tiếp
        try:
            decrypted = win32_crypt_unprotect_data(encrypted_blob)
            if decrypted:
                if len(decrypted) >= 32:
                    if host_key and decrypted[:32] == hashlib.sha256(str(host_key).encode("utf-8")).digest():
                        decrypted = decrypted[32:]
                    elif int(db_meta_version or 0) >= 24:
                        decrypted = decrypted[32:]
                return sanitize_http_header_value(decrypted.decode("utf-8", errors="ignore"))
        except Exception:
            pass

        return ""

    @classmethod
    def _parse_cookie_payload_entries(cls, saved_cookie: Any) -> List[Dict[str, Any]]:
        """Chuyển cookie_str / JSON cookie list / dict thành danh sách entries có domain & path."""
        entries: List[Dict[str, Any]] = []
        if not saved_cookie:
            return entries

        if isinstance(saved_cookie, str):
            trimmed = saved_cookie.strip()
            if (trimmed.startswith("[") and trimmed.endswith("]")) or (trimmed.startswith("{") and trimmed.endswith("}")):
                try:
                    return cls._parse_cookie_payload_entries(json.loads(trimmed))
                except Exception:
                    pass
            for k, v in cls.parse_cookie_header(trimmed).items():
                entries.append({
                    "domain": ".tiktok.com",
                    "name": k,
                    "path": "/",
                    "value": v,
                    "expires_utc": 0,
                })
            return entries

        if isinstance(saved_cookie, dict):
            if "cookies" in saved_cookie and isinstance(saved_cookie["cookies"], list):
                return cls._parse_cookie_payload_entries(saved_cookie["cookies"])
            for k, v in saved_cookie.items():
                if k and v is not None:
                    entries.append({
                        "domain": ".tiktok.com",
                        "name": str(k).strip(),
                        "path": "/",
                        "value": str(v),
                        "expires_utc": 0,
                    })
            return entries

        if isinstance(saved_cookie, list):
            for item in saved_cookie:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                val = item.get("value")
                if name and val is not None and str(val) != "":
                    entries.append({
                        "domain": str(item.get("domain") or item.get("host_key") or ".tiktok.com").strip() or ".tiktok.com",
                        "name": name,
                        "path": str(item.get("path") or "/").strip() or "/",
                        "value": str(val),
                        "expires_utc": item.get("expires_utc") or 0,
                    })
        return entries

    @classmethod
    def _read_sqlite_cookie_entries(cls, profile_dir: Path, user_data_root: Optional[Path]) -> Tuple[bool, List[Dict[str, Any]], bool, str]:
        """Đọc danh sách cookie còn hạn kèm (domain, path, expires_utc) từ SQLite Cookies."""
        cookies_db = cls.locate_cookies_db(profile_dir)
        if not cookies_db:
            return False, [], False, f"Không tìm thấy file cơ sở dữ liệu Cookies tại {profile_dir}."

        aes_key = cls.get_aes_key_from_local_state(user_data_root)

        temp_dir = None
        db_to_open = cookies_db
        try:
            temp_dir = Path(tempfile.mkdtemp(prefix="cookie_read_"))
            temp_db = temp_dir / "Cookies"
            shutil.copy2(cookies_db, temp_db)

            wal_file = cookies_db.parent / (cookies_db.name + "-wal")
            shm_file = cookies_db.parent / (cookies_db.name + "-shm")
            journal_file = cookies_db.parent / (cookies_db.name + "-journal")
            if wal_file.exists():
                shutil.copy2(wal_file, temp_dir / wal_file.name)
            if shm_file.exists():
                shutil.copy2(shm_file, temp_dir / shm_file.name)
            if journal_file.exists():
                shutil.copy2(journal_file, temp_dir / journal_file.name)

            db_to_open = temp_db
        except Exception as e:
            logger.debug(f"Không thể tạo bản sao tạm, mở trực tiếp: {e}")
            db_to_open = cookies_db

        entries: List[Dict[str, Any]] = []
        has_v20_encryption = False
        now_ts = time.time()

        try:
            conn = sqlite3.connect(f"file:{db_to_open.resolve()}?mode=ro", uri=True, timeout=5.0)
            cur = conn.cursor()

            db_meta_version = 0
            try:
                ver_row = cur.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
                if ver_row and ver_row[0] is not None:
                    db_meta_version = int(ver_row[0])
            except Exception:
                db_meta_version = 0

            query = (
                "SELECT name, value, encrypted_value, host_key, path, expires_utc "
                "FROM cookies "
                "WHERE host_key LIKE '%.tiktok%'"
            )
            cur.execute(query)
            rows = cur.fetchall()
            conn.close()

            for name, val, enc_val, host_key, path, expires_utc in rows:
                if _is_chromium_cookie_expired(expires_utc, now_ts=now_ts):
                    continue

                final_val = ""
                if val:
                    final_val = sanitize_http_header_value(val)
                elif enc_val:
                    if isinstance(enc_val, bytes) and enc_val.startswith(b"v20"):
                        has_v20_encryption = True
                    final_val = cls.decrypt_cookie_value(
                        enc_val,
                        aes_key,
                        host_key=str(host_key or ""),
                        db_meta_version=db_meta_version,
                    )

                if final_val:
                    entries.append({
                        "domain": str(host_key or ".tiktok.com"),
                        "name": str(name),
                        "path": str(path or "/"),
                        "value": str(final_val),
                        "expires_utc": expires_utc,
                    })

        except Exception as e:
            logger.warning(f"Lỗi truy vấn SQLite Cookies: {e}")
            return False, [], False, f"Lỗi đọc cơ sở dữ liệu cookie: {e}"
        finally:
            if temp_dir and temp_dir.exists():
                try:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception:
                    pass

        return True, entries, has_v20_encryption, ""

    @classmethod
    def extract_cookie_entries(cls, profile_config: Dict[str, Any]) -> Tuple[bool, List[Dict[str, Any]], str]:
        """
        Trích xuất danh sách cookie TikTok giữ nguyên (domain, path, expires_utc) và lọc cookie hết hạn.
        Trả về (success, entries, message).
        """
        profile_dir, user_data_root = cls.resolve_profile_dirs(profile_config)
        saved_cookie = profile_config.get("cookie_str") or profile_config.get("cookies") or ""

        if not profile_dir:
            entries = cls._parse_cookie_payload_entries(saved_cookie)
            if entries:
                return True, entries, "Sử dụng cookie đã lưu trong cấu hình."
            return False, [], "Không tìm thấy thư mục profile dữ liệu trình duyệt."

        db_ok, entries, has_v20_encryption, db_err = cls._read_sqlite_cookie_entries(profile_dir, user_data_root)
        if not db_ok:
            if db_err.startswith("Không tìm thấy file cơ sở dữ liệu Cookies"):
                fallback_entries = cls._parse_cookie_payload_entries(saved_cookie)
                if fallback_entries:
                    return True, fallback_entries, "Sử dụng cookie đã lưu trong cấu hình."
            return False, [], db_err

        if not entries:
            if has_v20_encryption:
                return False, [], "UNSUPPORTED_ENCRYPTION: Profile sử dụng Chrome App-Bound Encryption (v20)."
            return False, [], "Không tìm thấy cookie TikTok nào trong profile."

        has_sid = any(e.get("name") == "sessionid" and e.get("value") for e in entries)
        if not has_sid:
            return True, entries, "Đã đọc cookie TikTok (Cảnh báo: Thiếu sessionid đăng nhập)."
        return True, entries, "Đã trích xuất cookie TikTok thành công."

    @classmethod
    def extract_cookies(cls, profile_config: Dict[str, Any]) -> Tuple[bool, str, Dict[str, str], str]:
        """
        Trích xuất cookie TikTok trực tiếp từ SQLite Cookies của profile mà KHÔNG mở trình duyệt.
        Trả về (success, cookie_header, cookies_map, error_message).
        """
        profile_dir, user_data_root = cls.resolve_profile_dirs(profile_config)
        saved_cookie = profile_config.get("cookie_str") or profile_config.get("cookies") or ""

        if not profile_dir:
            if saved_cookie:
                entries = cls._parse_cookie_payload_entries(saved_cookie)
                cookies_map: Dict[str, str] = {}
                for entry in sorted(entries, key=lambda e: _tiktok_domain_priority(e.get("domain", "")), reverse=True):
                    cookies_map[entry["name"]] = entry["value"]
                header = cookies_to_header_str(cookies_map) if cookies_map else sanitize_http_header_value(saved_cookie)
                return True, header, cookies_map, "Sử dụng cookie đã lưu trong cấu hình."
            return False, "", {}, "Không tìm thấy thư mục profile dữ liệu trình duyệt."

        db_ok, entries, has_v20_encryption, db_err = cls._read_sqlite_cookie_entries(profile_dir, user_data_root)
        if not db_ok:
            if db_err.startswith("Không tìm thấy file cơ sở dữ liệu Cookies") and saved_cookie:
                cookies_map = cls.parse_cookie_header(str(saved_cookie))
                return True, cookies_to_header_str(cookies_map), cookies_map, "Sử dụng cookie đã lưu trong cấu hình."
            return False, "", {}, db_err

        if not entries:
            if has_v20_encryption:
                return False, "", {}, "UNSUPPORTED_ENCRYPTION: Profile sử dụng Chrome App-Bound Encryption (v20)."
            return False, "", {}, "Không tìm thấy cookie TikTok nào trong profile."

        # Sắp xếp ưu tiên tăng dần cuối cùng (reverse=True => priority thấp hơn như www.tiktok.com ghi đè sau cùng và thắng)
        cookies_map: Dict[str, str] = {}
        for entry in sorted(entries, key=lambda e: _tiktok_domain_priority(e.get("domain", "")), reverse=True):
            cookies_map[entry["name"]] = entry["value"]

        # Xây dựng Cookie Header RFC (đã lọc sạch ký tự điều khiển)
        cookie_header = cookies_to_header_str(cookies_map)

        # Kiểm tra sự hiện diện của sessionid
        if "sessionid" not in cookies_map:
            return True, cookie_header, cookies_map, "Đã đọc cookie TikTok (Cảnh báo: Thiếu sessionid đăng nhập)."

        return True, cookie_header, cookies_map, "Đã trích xuất cookie TikTok thành công."

    @staticmethod
    def parse_cookie_header(cookie_str: str) -> Dict[str, str]:
        """Chuyển chuỗi Cookie Header thành dictionary."""
        res: Dict[str, str] = {}
        if not cookie_str:
            return res
        for item in str(cookie_str).split(";"):
            if "=" in item:
                k, v = item.strip().split("=", 1)
                if k.strip():
                    res[k.strip()] = v.strip()
        return res

    @staticmethod
    def extract_user_agent_and_fingerprint(profile_config: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """Trích xuất User-Agent và Client-Hints từ cấu hình fingerprint của profile."""
        ua = profile_config.get("user_agent") or ""
        fp = profile_config.get("fingerprint") or {}

        if not ua and isinstance(fp, dict):
            nav = fp.get("navigator") or {}
            ua = nav.get("userAgent") or fp.get("userAgent") or ""

        # Thử đọc từ data.huynhthang nếu có
        profile_path = profile_config.get("browser_profile_path") or profile_config.get("chrome_profile")
        if not ua and profile_path:
            fp_file = Path(profile_path) / "data.huynhthang"
            if fp_file.exists():
                try:
                    with open(fp_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    ua = data.get("navigator", {}).get("userAgent") or data.get("userAgent") or ""
                    if not fp:
                        fp = data
                except Exception:
                    pass

        ua = sanitize_http_header_value(ua)
        if not ua:
            ua = DEFAULT_FALLBACK_UA

        return ua, fp
