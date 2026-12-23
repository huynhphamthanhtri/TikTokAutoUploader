"""
fast_mp4_meta.py - Trích xuất siêu nhanh metadata MP4 (Width, Height, Duration) thuần Python (< 5ms).

Phân tích trực tiếp cấu trúc hộp ISO/IEC 14496-12 (moov -> mvhd, moov -> trak -> tkhd)
mà không cần gọi ffprobe hay opencv bên ngoài.
"""

from __future__ import annotations

import io
import logging
import os
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

logger = logging.getLogger(__name__)

_RAM_CACHE_LOCK = threading.Lock()
_RAM_CACHE_MAX_ENTRIES = 2
_RAM_CACHE_MAX_BYTES = 25 * 1024 * 1024
_RAM_CACHE_TTL_SECONDS = 30.0
# canonical_path -> (st_size, st_mtime_ns_or_None_if_pending, stored_mono, bytes_data)
_RECENT_VIDEO_BYTES_CACHE: "OrderedDict[str, Tuple[int, Optional[int], float, bytes]]" = OrderedDict()


def _canon_key(path: str | Path) -> str:
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except Exception:
        return str(path)


def cache_recent_video_buffer(path: str | Path, data: bytes, *, pending_write: bool = False) -> None:
    """Lưu tạm bytes MP4 vừa tạo vào RAM (tối đa 2 file, <=25MB, TTL 30s) để tránh đọc lại NTFS/USB.

    Khi ``pending_write=True`` (dùng với ``async_save=True``), lưu trước với ``mtime_ns=None``
    để upload đọc thẳng từ RAM ngay cả khi thread ghi nền chưa tạo xong file đích; sau khi
    ``os.replace()`` xong gọi ``confirm_cached_video_buffer_stat()`` để khóa ``mtime_ns``.
    """
    if not data or len(data) > _RAM_CACHE_MAX_BYTES:
        return
    st_mtime_ns: Optional[int] = None
    if not pending_write:
        try:
            st = os.stat(path)
        except OSError:
            return
        if st.st_size != len(data):
            return
        st_mtime_ns = st.st_mtime_ns
    else:
        try:
            st = os.stat(path)
            if st.st_size == len(data):
                st_mtime_ns = st.st_mtime_ns
        except OSError:
            st_mtime_ns = None
    key = _canon_key(path)
    with _RAM_CACHE_LOCK:
        _RECENT_VIDEO_BYTES_CACHE[key] = (len(data), st_mtime_ns, time.monotonic(), data)
        _RECENT_VIDEO_BYTES_CACHE.move_to_end(key)
        while len(_RECENT_VIDEO_BYTES_CACHE) > _RAM_CACHE_MAX_ENTRIES:
            _RECENT_VIDEO_BYTES_CACHE.popitem(last=False)


def confirm_cached_video_buffer_stat(path: str | Path, expected_size: int) -> None:
    """Cập nhật mtime_ns cho entry pending sau khi thread async_save ghi xong file ra đĩa."""
    try:
        st = os.stat(path)
    except OSError:
        return
    if st.st_size != expected_size:
        return
    key = _canon_key(path)
    with _RAM_CACHE_LOCK:
        entry = _RECENT_VIDEO_BYTES_CACHE.get(key)
        if entry is None:
            return
        c_size, _c_mtime_ns, stored_mono, data = entry
        if c_size == expected_size:
            _RECENT_VIDEO_BYTES_CACHE[key] = (c_size, st.st_mtime_ns, stored_mono, data)


def get_cached_video_buffer(path: str | Path, consume: bool = False) -> Optional[bytes]:
    """Lấy bytes từ RAM cache nếu còn hạn và khớp tuyệt đối (size, mtime_ns) hoặc đang pending_write."""
    key = _canon_key(path)
    with _RAM_CACHE_LOCK:
        entry = _RECENT_VIDEO_BYTES_CACHE.get(key)
        if entry is None:
            return None
        c_size, c_mtime_ns, stored_mono, data = entry
        if (time.monotonic() - stored_mono) > _RAM_CACHE_TTL_SECONDS:
            _RECENT_VIDEO_BYTES_CACHE.pop(key, None)
            return None
    try:
        st = os.stat(path)
    except OSError:
        if c_mtime_ns is None:
            # async_save chưa ghi xong file đích -> vẫn phục vụ an toàn từ RAM
            if consume:
                with _RAM_CACHE_LOCK:
                    _RECENT_VIDEO_BYTES_CACHE.pop(key, None)
            return data
        with _RAM_CACHE_LOCK:
            _RECENT_VIDEO_BYTES_CACHE.pop(key, None)
        return None
    if st.st_size != c_size or (c_mtime_ns is not None and st.st_mtime_ns != c_mtime_ns):
        with _RAM_CACHE_LOCK:
            _RECENT_VIDEO_BYTES_CACHE.pop(key, None)
        return None
    if c_mtime_ns is None:
        with _RAM_CACHE_LOCK:
            cur = _RECENT_VIDEO_BYTES_CACHE.get(key)
            if cur is not None and cur[0] == st.st_size and cur[1] is None:
                _RECENT_VIDEO_BYTES_CACHE[key] = (cur[0], st.st_mtime_ns, cur[2], cur[3])
    if consume:
        with _RAM_CACHE_LOCK:
            _RECENT_VIDEO_BYTES_CACHE.pop(key, None)
    return data


def _parse_mp4_metadata_stream(f: Any, file_size: int) -> Dict[str, Any]:
    width = 1080
    height = 1920
    duration_sec = 15.0
    try:
        while f.tell() < file_size:
            pos = f.tell()
            header = f.read(8)
            if len(header) < 8:
                break
            size, btype = struct.unpack(">I4s", header)
            if size == 1:
                ext = f.read(8)
                if len(ext) < 8:
                    break
                size = struct.unpack(">Q", ext)[0]
            elif size == 0:
                size = file_size - pos
            if size < 8:
                break

            if btype == b"moov":
                moov_end = min(file_size, pos + size)
                while f.tell() < moov_end:
                    cpos = f.tell()
                    cheader = f.read(8)
                    if len(cheader) < 8:
                        break
                    csize, cbtype = struct.unpack(">I4s", cheader)
                    if csize == 1:
                        cext = f.read(8)
                        if len(cext) < 8:
                            break
                        csize = struct.unpack(">Q", cext)[0]
                    elif csize == 0:
                        csize = moov_end - cpos
                    if csize < 8:
                        break

                    if cbtype == b"mvhd":
                        ver = struct.unpack(">B", f.read(1))[0]
                        f.seek(3, os.SEEK_CUR)
                        if ver == 0:
                            f.seek(8, os.SEEK_CUR)
                            timescale, dur = struct.unpack(">II", f.read(8))
                        else:
                            f.seek(16, os.SEEK_CUR)
                            timescale, dur = struct.unpack(">IQ", f.read(12))
                        if timescale > 0:
                            duration_sec = round(dur / timescale, 3)

                    elif cbtype == b"trak":
                        trak_end = min(moov_end, cpos + csize)
                        while f.tell() < trak_end:
                            tpos = f.tell()
                            theader = f.read(8)
                            if len(theader) < 8:
                                break
                            tsize, tbtype = struct.unpack(">I4s", theader)
                            if tsize == 1:
                                text = f.read(8)
                                if len(text) < 8:
                                    break
                                tsize = struct.unpack(">Q", text)[0]
                            elif tsize == 0:
                                tsize = trak_end - tpos
                            if tsize < 8:
                                break

                            if tbtype == b"tkhd":
                                tver = struct.unpack(">B", f.read(1))[0]
                                f.seek(3, os.SEEK_CUR)
                                if tver == 0:
                                    f.seek(76, os.SEEK_CUR)
                                else:
                                    f.seek(88, os.SEEK_CUR)
                                w_int, _, h_int, _ = struct.unpack(">HHHH", f.read(8))
                                if w_int > 0 and h_int > 0:
                                    width, height = w_int, h_int
                            f.seek(tpos + tsize)

                    f.seek(cpos + csize)
                break
            else:
                f.seek(pos + size)
    except Exception as e:
        logger.debug(f"Không thể đọc MP4 atom nhanh: {e}")
    return {"width": width, "height": height, "duration": duration_sec}


def get_fast_mp4_metadata_from_bytes(data: Union[bytes, bytearray, memoryview]) -> Dict[str, Any]:
    """Đọc nhanh Width, Height, Duration trực tiếp từ bytes MP4 trong RAM (0 disk I/O)."""
    if not data:
        return {"width": 1080, "height": 1920, "duration": 15.0}
    bio = io.BytesIO(data)
    return _parse_mp4_metadata_stream(bio, len(data))


def get_fast_mp4_metadata(video_path: str | Path) -> Dict[str, Any]:
    """Đọc nhanh Width, Height, Duration (giây) từ file MP4 (ưu tiên RAM cache nếu khớp stat)."""
    filepath = str(video_path)
    if not os.path.isfile(filepath):
        return {"width": 1080, "height": 1920, "duration": 15.0}

    cached = get_cached_video_buffer(filepath, consume=False)
    if cached is not None:
        return get_fast_mp4_metadata_from_bytes(cached)

    try:
        file_size = os.path.getsize(filepath)
        with open(filepath, "rb") as f:
            return _parse_mp4_metadata_stream(f, file_size)
    except Exception as e:
        logger.debug(f"Không thể đọc MP4 atom nhanh: {e}")
        return {"width": 1080, "height": 1920, "duration": 15.0}
