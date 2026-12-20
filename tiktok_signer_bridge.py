"""
tiktok_signer_bridge.py - Cầu nối Python điều khiển tiktok_signer_worker.js

Tự động tìm kiếm binary Node.js:
1. PyInstaller bundled: sys._MEIPASS / patchright / driver / node.exe
2. Package patchright: patchright/driver/node.exe
3. System PATH: shutil.which('node')

Cung cấp hàm sign_tiktok_url() trả về (x_bogus, x_gnarly).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

logger = logging.getLogger(__name__)

_CURRENT_DIR = Path(__file__).resolve().parent
_NODE_EXE_CACHE: Optional[str] = None
_FP_CACHE: Dict[str, Tuple[int, Optional[Dict[str, Any]]]] = {}
_FP_CACHE_LOCK = threading.Lock()


def get_worker_js_path() -> Path:
    if hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / "tiktok_signer_worker.js"
        if p.is_file():
            return p
    return _CURRENT_DIR / "tiktok_signer_worker.js"


def find_node_executable() -> Optional[str]:
    """Tìm đường dẫn binary Node.js khả dụng trên máy (có cache RAM)."""
    global _NODE_EXE_CACHE
    if _NODE_EXE_CACHE and Path(_NODE_EXE_CACHE).is_file():
        return _NODE_EXE_CACHE

    # 1. PyInstaller bundled path
    if hasattr(sys, "_MEIPASS"):
        bundled_node = Path(sys._MEIPASS) / "patchright" / "driver" / "node.exe"
        if bundled_node.is_file():
            _NODE_EXE_CACHE = str(bundled_node)
            return _NODE_EXE_CACHE

    # 2. Patchright internal driver node
    try:
        import patchright
        pr_node = Path(patchright.__file__).resolve().parent / "driver" / "node.exe"
        if pr_node.is_file():
            _NODE_EXE_CACHE = str(pr_node)
            return _NODE_EXE_CACHE
    except Exception:
        pass

    # 3. System PATH
    system_node = shutil.which("node")
    if system_node:
        _NODE_EXE_CACHE = system_node
        return _NODE_EXE_CACHE

    return None


def read_profile_fingerprint(profile_dir: Optional[Union[Path, str]]) -> Optional[Dict[str, Any]]:
    """Đọc file data.huynhthang hoặc data.orbita nếu có trong profile (cache RAM theo mtime)."""
    if not profile_dir:
        return None
    p = Path(profile_dir)
    if not p.is_dir():
        return None
    for name in ("data.huynhthang", "data.orbita"):
        fp_path = p / name
        if fp_path.is_file():
            try:
                mtime_ns = fp_path.stat().st_mtime_ns
                key = str(fp_path)
                with _FP_CACHE_LOCK:
                    cached = _FP_CACHE.get(key)
                    if cached is not None and cached[0] == mtime_ns:
                        return cached[1]
                data = json.loads(fp_path.read_text(encoding="utf-8"))
                with _FP_CACHE_LOCK:
                    _FP_CACHE[key] = (mtime_ns, data)
                return data
            except Exception:
                pass
    return None


class _PersistentSignerDaemon:
    """Giữ sống 1 process Node.js (--daemon) để ký URL tức thì không tốn cold-start V8."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._line_queue: Optional[queue.Queue] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._jit_warmed: bool = False

    def _start_locked(self, node_exe: str, worker_js: Path) -> None:
        self.stop_locked()
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        proc = subprocess.Popen(
            [node_exe, str(worker_js), "--daemon"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creationflags,
        )
        lq: queue.Queue = queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lq.put(line)
            except Exception:
                pass
            finally:
                lq.put(None)

        t = threading.Thread(target=_reader, daemon=True, name="TikTokSignerDaemonReader")
        t.start()
        self._proc = proc
        self._line_queue = lq
        self._reader_thread = t
        self._jit_warmed = False

    def warmup(self) -> bool:
        node_exe = find_node_executable()
        worker_js = get_worker_js_path()
        if not node_exe or not worker_js.is_file():
            return False
        need_jit = False
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start_locked(node_exe, worker_js)
                need_jit = True
            elif not self._jit_warmed:
                need_jit = True
        if need_jit:
            try:
                self.sign(
                    {
                        "url": "https://www.tiktok.com/tiktok/web/project/post/v1/?app_name=tiktok_web&aid=1988",
                        "body": "{}",
                        "fingerprint": None,
                        "user_agent": "",
                    },
                    timeout=8.0,
                )
                with self._lock:
                    self._jit_warmed = True
            except Exception as err:
                logger.debug(f"Signer JIT warmup skipped: {err}")
        return True

    def stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._line_queue = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def stop(self) -> None:
        with self._lock:
            self.stop_locked()

    def sign(self, payload: Dict[str, Any], timeout: float = 10.0) -> Tuple[str, str]:
        node_exe = find_node_executable()
        if not node_exe:
            raise RuntimeError("Không tìm thấy Node.js binary (cả trong patchright/driver và PATH hệ thống)")
        worker_js = get_worker_js_path()
        if not worker_js.is_file():
            raise RuntimeError(f"Không tìm thấy worker script tại: {worker_js}")

        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._line_queue is None:
                self._start_locked(node_exe, worker_js)

            assert self._proc is not None and self._proc.stdin is not None and self._line_queue is not None
            # Drain stale lines if any
            while not self._line_queue.empty():
                try:
                    self._line_queue.get_nowait()
                except queue.Empty:
                    break

            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
                line = self._line_queue.get(timeout=timeout)
            except queue.Empty:
                self.stop_locked()
                raise TimeoutError(f"Ký X-Bogus/X-Gnarly quá thời gian {timeout}s") from None
            except Exception:
                self.stop_locked()
                raise

            if line is None:
                self.stop_locked()
                raise RuntimeError("Persistent signer daemon đã thoát bất ngờ")

            data = json.loads(line.strip() or "{}")
            if not data.get("success"):
                raise RuntimeError(f"Lỗi ký MSSDK: {data.get('error', 'unknown error')}")

            return str(data.get("x_bogus") or ""), str(data.get("x_gnarly") or "")


_SIGNER_DAEMON = _PersistentSignerDaemon()
atexit.register(_SIGNER_DAEMON.stop)


def warmup_signer_daemon() -> bool:
    """Khởi động trước Node.js signer daemon để giảm độ trễ ký về ~20-50ms."""
    return _SIGNER_DAEMON.warmup()


def _sign_tiktok_url_oneshot(payload: Dict[str, Any], timeout: float = 10.0) -> Tuple[str, str]:
    node_exe = find_node_executable()
    if not node_exe:
        raise RuntimeError("Không tìm thấy Node.js binary (cả trong patchright/driver và PATH hệ thống)")

    worker_js = get_worker_js_path()
    if not worker_js.is_file():
        raise RuntimeError(f"Không tìm thấy worker script tại: {worker_js}")

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    proc = subprocess.Popen(
        [node_exe, str(worker_js)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=creationflags,
    )
    try:
        stdout, stderr = proc.communicate(input=json.dumps(payload), timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise TimeoutError(f"Ký X-Bogus/X-Gnarly quá thời gian {timeout}s") from None

    if proc.returncode != 0:
        raise RuntimeError(f"Worker process lỗi (code {proc.returncode}): {stderr.strip()}")

    data = json.loads(stdout.strip() or "{}")
    if not data.get("success"):
        raise RuntimeError(f"Lỗi ký MSSDK: {data.get('error', 'unknown error')}")

    return str(data.get("x_bogus") or ""), str(data.get("x_gnarly") or "")


def sign_tiktok_url(
    url: str,
    body: Optional[str] = None,
    profile_path: Optional[str | Path] = None,
    user_agent: Optional[str] = None,
    timeout: float = 10.0,
) -> Tuple[str, str]:
    """Ký URL với X-Bogus và X-Gnarly (hỗ trợ cả GET và POST có body).
    
    Ưu tiên dùng persistent Node.js daemon; tự động fallback one-shot nếu daemon lỗi.
    """
    pdir = Path(profile_path) if profile_path else None
    fingerprint = read_profile_fingerprint(pdir)

    payload = {
        "url": url,
        "body": body,
        "fingerprint": fingerprint,
        "user_agent": user_agent or "",
    }

    try:
        return _SIGNER_DAEMON.sign(payload, timeout=timeout)
    except Exception as daemon_err:
        logger.warning(f"Signer daemon fallback sang one-shot: {daemon_err}")
        try:
            return _sign_tiktok_url_oneshot(payload, timeout=timeout)
        except Exception as e:
            logger.error(f"Lỗi sign_tiktok_url: {e}")
            raise
