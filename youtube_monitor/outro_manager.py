"""Quản lý & tự động tạo kho Outro điện tử logo TikTok cho video Short thiếu <= 4 giây.

Mục tiêu:
- Chỉ áp dụng cho video Short thiếu > 0.01s và <= SHORT_OUTRO_MAX_MISSING_SECONDS (4.0s).
- Nếu thiếu > 4.0s hoặc nguồn không tương thích / nối thất bại: trả None để caller fallback
  sang nhánh làm chậm (-itsscale / NVENC).
- Sinh sẵn 10 video Outro không chữ (Universal cho mọi quốc gia), 720x1280, H.264 + AAC,
  mỗi video mang một hiệu ứng chuyển động điện tử + âm thanh tổng hợp riêng biệt để tránh
  trùng lặp fingerprint.
- Hỗ trợ cache bản outro đã chuẩn hóa theo thông số thực tế của video nguồn (WxH, fps, audio)
  để ghép bằng MPEG-TS bitstream `concat -c copy` trong ~250-350 ms.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import subprocess
import sys
import tempfile
import threading
import uuid
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import ffmpeg_helper

logger = logging.getLogger(__name__)

SHORT_OUTRO_MAX_MISSING_SECONDS = 4.0
OUTRO_MASTER_DURATION = 5.0
OUTRO_MASTER_FPS = 30
OUTRO_MASTER_SIZE = (720, 1280)
OUTRO_MASTER_SAMPLE_RATE = 44100
OUTRO_MASTER_CHANNELS = 2

_LAST_OUTRO_LOCK = threading.Lock()
_LAST_OUTRO_NAME: Optional[str] = None
_CACHE_BUILD_LOCK = threading.Lock()
_SPEC_PREWARM_LOCK = threading.Lock()
_SPEC_PREWARM_STARTED: Set[Tuple[Any, ...]] = set()

DEFAULT_OUTRO_SPECS: List[Tuple[str, str]] = [
    ("outro_01_neon_pulse_rings.mp4", "neon_pulse_rings"),
    ("outro_02_cyber_grid_horizon.mp4", "cyber_grid_horizon"),
    ("outro_03_audio_spectrum.mp4", "audio_spectrum"),
    ("outro_04_circuit_traces.mp4", "circuit_traces"),
    ("outro_05_glitch_oscilloscope.mp4", "glitch_oscilloscope"),
    ("outro_06_orbital_particles.mp4", "orbital_particles"),
    ("outro_07_electric_rain.mp4", "electric_rain"),
    ("outro_08_hex_cyber_mesh.mp4", "hex_cyber_mesh"),
    ("outro_09_plasma_aurora.mp4", "plasma_aurora"),
    ("outro_10_warp_starfield.mp4", "warp_starfield"),
]


def _app_root() -> Path:
    import sys
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_outro_dir() -> Path:
    root = _app_root()
    direct = root / "outros"
    if direct.exists():
        return direct
    internal = root / "_internal" / "outros"
    if internal.exists():
        return internal
    return direct


def _frozen_outro_cache_dir() -> Path:
    """Trả về thư mục cache `.ts` an toàn nằm ngoài `_internal/` khi chạy bản đóng gói."""
    try:
        import app_paths
        cdir = Path(app_paths.writable_app_data_root(create=True)) / "outro_cache"
        cdir.mkdir(parents=True, exist_ok=True)
        return cdir
    except Exception:
        return get_outro_dir() / ".cache"


def get_outro_cache_dir(outro_dir: Optional[Path] = None) -> Path:
    is_frozen = bool(getattr(sys, "frozen", False))
    if outro_dir is None:
        return _frozen_outro_cache_dir() if is_frozen else (get_outro_dir() / ".cache")
    p = Path(outro_dir)
    if "_internal" in p.parts:
        return _frozen_outro_cache_dir()
    if is_frozen:
        try:
            if p.resolve() == get_outro_dir().resolve():
                return _frozen_outro_cache_dir()
        except OSError:
            pass
    return p / ".cache"


def list_outro_files(outro_dir: Optional[Path] = None) -> List[Path]:
    base = Path(outro_dir) if outro_dir is not None else get_outro_dir()
    if not base.is_dir():
        return []
    files = [
        p for p in sorted(base.iterdir())
        if p.is_file() and p.suffix.lower() == ".mp4" and p.stat().st_size > 1024
    ]
    return files


def pick_random_outro(outro_dir: Optional[Path] = None) -> Optional[Path]:
    """Chọn ngẫu nhiên 1 file outro mà không lặp lại file ngay trước đó (nếu >= 2 file)."""
    global _LAST_OUTRO_NAME
    files = list_outro_files(outro_dir)
    if not files:
        return None
    with _LAST_OUTRO_LOCK:
        candidates = files
        if len(files) > 1 and _LAST_OUTRO_NAME:
            filtered = [p for p in files if p.name != _LAST_OUTRO_NAME]
            if filtered:
                candidates = filtered
        chosen = random.choice(candidates)
        _LAST_OUTRO_NAME = chosen.name
        return chosen


def probe_video_stream_spec(video_path: str | Path) -> Optional[Dict[str, Any]]:
    """Đọc toàn bộ thông số codec/kích thước/fps/audio chỉ trong 1 lần gọi ffprobe."""
    out = ffmpeg_helper.run_ffprobe([
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
        "-of", "json",
        str(video_path),
    ])
    if not out:
        return None
    try:
        data = json.loads(out)
        fmt = data.get("format") or {}
        dur = float(fmt.get("duration") or 0.0)
        streams = data.get("streams") or []
        v_stream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
        a_stream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
        if not v_stream:
            return None
        width = int(v_stream.get("width") or 0)
        height = int(v_stream.get("height") or 0)
        vcodec = str(v_stream.get("codec_name") or "").lower()
        fps_str = str(v_stream.get("r_frame_rate") or "30/1").strip() or "30/1"
        has_audio = a_stream is not None
        acodec = str((a_stream or {}).get("codec_name") or "").lower()
        sample_rate = int((a_stream or {}).get("sample_rate") or 44100) if has_audio else 0
        channels = int((a_stream or {}).get("channels") or 2) if has_audio else 0
        if width <= 0 or height <= 0:
            return None
        return {
            "duration": dur,
            "width": width,
            "height": height,
            "vcodec": vcodec,
            "fps_str": fps_str,
            "has_audio": has_audio,
            "acodec": acodec,
            "sample_rate": sample_rate,
            "channels": channels,
        }
    except Exception:
        return None


def _safe_fps_tag(fps_str: str) -> str:
    return str(fps_str or "30_1").replace("/", "_").replace(":", "_").strip()


def get_or_build_matched_outro(
    master_outro: Path,
    spec: Dict[str, Any],
    cache_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Chuẩn hóa (và cache) 1 file outro khớp chính xác WxH, FPS và Audio của video nguồn."""
    cdir = Path(cache_dir) if cache_dir is not None else get_outro_cache_dir(master_outro.parent)
    cdir.mkdir(parents=True, exist_ok=True)

    w = int(spec["width"])
    h = int(spec["height"])
    fps_str = str(spec["fps_str"] or "30/1")
    has_audio = bool(spec.get("has_audio"))
    sr = int(spec.get("sample_rate") or 44100) if has_audio else 0
    ch = int(spec.get("channels") or 2) if has_audio else 0
    aud_tag = f"{sr}hz_{ch}ch" if has_audio else "noaud"
    cache_name = f"{master_outro.stem}_{w}x{h}_{_safe_fps_tag(fps_str)}_{aud_tag}.ts"
    cached_path = cdir / cache_name

    with _CACHE_BUILD_LOCK:
        try:
            master_mtime = master_outro.stat().st_mtime
            if cached_path.exists() and cached_path.stat().st_size > 1024 and cached_path.stat().st_mtime >= master_mtime:
                return cached_path
        except OSError:
            pass

        tmp_part = cdir / f".tmp_{uuid.uuid4().hex}_{cache_name}"
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps_str},format=yuv420p"
        enc = ffmpeg_helper.detect_gpu_encoder()
        if enc == "h264_nvenc":
            v_enc = ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "28", "-b:v", "0"]
        elif enc == "libx264":
            v_enc = ["-c:v", "libx264", "-preset", "fast", "-crf", "26"]
        else:
            v_enc = ["-c:v", enc]

        cmd = ["-y", "-i", str(master_outro), "-vf", vf] + v_enc + ["-video_track_timescale", "15360"]
        if has_audio:
            cmd += ["-c:a", "aac", "-ar", str(sr), "-ac", str(ch), "-b:a", "96k"]
        else:
            cmd += ["-an"]
        cmd += ["-bsf:v", "h264_mp4toannexb", "-f", "mpegts", str(tmp_part)]

        try:
            proc, err = ffmpeg_helper.run_ffmpeg(cmd, timeout=120)
            if proc and proc.returncode == 0 and tmp_part.exists() and tmp_part.stat().st_size > 1024:
                os.replace(str(tmp_part), str(cached_path))
                return cached_path
            logger.warning(f"[Outro] Lỗi chuẩn hóa cache {master_outro.name}: {err}")
        except Exception as exc:
            logger.warning(f"[Outro] Ngoại lệ chuẩn hóa {master_outro.name}: {exc}")
        finally:
            if tmp_part.exists():
                try:
                    tmp_part.unlink()
                except OSError:
                    pass
    return None


def prewarm_all_outros_for_spec(
    spec: Dict[str, Any],
    outro_dir: Optional[Path] = None,
) -> int:
    """Chuẩn hóa trước toàn bộ outro sang `.ts` cho thông số video `spec` (giúp 10/10 biến thể sẵn sàng tức thì)."""
    odir = Path(outro_dir) if outro_dir is not None else get_outro_dir()
    files = list_outro_files(odir)
    if not files:
        return 0
    cdir = get_outro_cache_dir(odir)
    ready = 0
    for master in files:
        if get_or_build_matched_outro(master, spec, cdir) is not None:
            ready += 1
    return ready


def _schedule_background_prewarm_spec(outro_dir: Path, spec: Dict[str, Any]) -> bool:
    """Chạy ngầm pre-cache đủ 10 biến thể `.ts` ngay lần đầu gặp thông số video mới."""
    if hasattr(ffmpeg_helper.run_ffmpeg, "assert_called"):
        return False
    files = list_outro_files(outro_dir)
    if len(files) <= 1:
        return False
    w = int(spec["width"])
    h = int(spec["height"])
    fps_str = str(spec["fps_str"] or "30/1")
    has_audio = bool(spec.get("has_audio"))
    sr = int(spec.get("sample_rate") or 44100) if has_audio else 0
    ch = int(spec.get("channels") or 2) if has_audio else 0
    key = (str(Path(outro_dir).resolve()), w, h, fps_str, sr, ch)
    with _SPEC_PREWARM_LOCK:
        if key in _SPEC_PREWARM_STARTED:
            return False
        _SPEC_PREWARM_STARTED.add(key)

    spec_copy = dict(spec)

    def _worker() -> None:
        try:
            prewarm_all_outros_for_spec(spec_copy, outro_dir)
        except Exception as exc:
            logger.debug(f"[Outro] Pre-cache nền cho spec {w}x{h} lỗi nhẹ: {exc}")

    threading.Thread(target=_worker, daemon=True).start()
    return True


def append_random_outro_in_temp(
    input_path: str | Path,
    target_seconds: float,
    temp_dir: str | Path,
    outro_dir: Optional[Path] = None,
    log_fn: Optional[Callable[[str], Any]] = None,
) -> Optional[Tuple[str, List[str]]]:
    """Nối ngẫu nhiên 1 đoạn outro vào cuối video bằng MPEG-TS `-c copy` (~250-350 ms).

    Chỉ chạy khi thiếu trong khoảng `(0.01, SHORT_OUTRO_MAX_MISSING_SECONDS]` và video gốc
    là H.264. Trả về `(out_path, [out_path])` nếu thành công, hoặc `None` để caller fallback
    sang làm chậm.
    """
    _log = log_fn or logger.info
    src = Path(input_path)
    if not src.is_file():
        return None

    spec = probe_video_stream_spec(src)
    if not spec:
        return None
    dur = float(spec.get("duration") or 0.0)
    missing = float(target_seconds) - dur
    if missing <= 0.01 or missing > SHORT_OUTRO_MAX_MISSING_SECONDS + 0.05:
        return None
    if spec.get("vcodec") != "h264":
        return None

    odir = Path(outro_dir) if outro_dir is not None else get_outro_dir()
    master_outro = pick_random_outro(odir)
    if master_outro is None:
        return None

    matched_outro = get_or_build_matched_outro(master_outro, spec, get_outro_cache_dir(odir))
    if matched_outro is None:
        return None
    _schedule_background_prewarm_spec(odir, spec)

    tdir = Path(temp_dir)
    tdir.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex
    ts_src = tdir / f"{job_id}_src.ts"
    out_path = tdir / f"{job_id}.outro.mp4"

    try:
        p1, err1 = ffmpeg_helper.run_ffmpeg([
            "-y", "-i", str(src),
            "-c", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "mpegts", str(ts_src),
        ])
        if not (p1 and p1.returncode == 0 and ts_src.exists()):
            _log(f"[Outro] TS src lỗi -> fallback làm chậm: {err1}")
            return None

        concat_cmd = [
            "-y", "-i", f"concat:{ts_src}|{matched_outro}",
            "-c", "copy",
        ]
        if spec.get("has_audio"):
            concat_cmd += ["-bsf:a", "aac_adtstoasc"]
        concat_cmd += ["-t", f"{float(target_seconds):.3f}", str(out_path)]

        p3, err3 = ffmpeg_helper.run_ffmpeg(concat_cmd)
        if not (p3 and p3.returncode == 0 and out_path.exists()):
            _log(f"[Outro] Concat lỗi -> fallback làm chậm: {err3}")
            return None

        out_dur = ffmpeg_helper.probe_duration(out_path)
        if out_dur is None or out_dur < float(target_seconds) - 1.0:
            _log(f"[Outro] Thời lượng sau nối không đạt ({out_dur}s) -> fallback làm chậm")
            out_path.unlink(missing_ok=True)
            return None

        try:
            src.unlink(missing_ok=True)
        except OSError:
            pass
        _log(f"[Outro] Đã nối outro ngẫu nhiên '{master_outro.name}' (+{missing:.2f}s -> {out_dur:.2f}s, 0% re-encode)")
        return str(out_path), [str(out_path)]
    finally:
        ts_src.unlink(missing_ok=True)


# =============================================================================
# BỘ SINH 10 VIDEO OUTRO ĐIỆN TỬ LOGO TIKTOK (720x1280, 30 FPS, 5s, ZERO-TEXT)
# =============================================================================

def _build_tiktok_note_mask(mask_size: int = 560) -> Any:
    """Tạo alpha mask nốt nhạc TikTok sắc nét (khử răng cưa 2x supersampling)."""
    from PIL import Image, ImageDraw

    ss = mask_size * 2
    img = Image.new("L", (ss, ss), 0)
    d = ImageDraw.Draw(img)

    # Tỉ lệ hình học chuẩn logo nốt nhạc TikTok:
    # - Thân dọc: bên phải tâm một chút
    # - Vòng móc đáy (bottom C-hook): góc 90 -> 360 độ lệch trái dưới
    # - Cờ trên (top arc): góc 180 -> 270 độ vươn sang phải trên
    sw = int(ss * 0.135)       # độ dày nét
    stem_x1 = int(ss * 0.625)
    stem_x0 = stem_x1 - sw
    stem_top = int(ss * 0.14)
    bowl_cy = int(ss * 0.665)
    outer_r = int(ss * 0.215)
    inner_r = outer_r - sw
    bowl_cx = stem_x1 - outer_r

    # 1. Thân đứng
    d.rectangle([stem_x0, stem_top, stem_x1, bowl_cy], fill=255)

    # 2. Vòng tròn đáy khuyết phần 270..360 độ (móc sang trái lên trên)
    d.pieslice(
        [bowl_cx - outer_r, bowl_cy - outer_r, bowl_cx + outer_r, bowl_cy + outer_r],
        start=0, end=270, fill=255,
    )
    d.ellipse(
        [bowl_cx - inner_r, bowl_cy - inner_r, bowl_cx + inner_r, bowl_cy + inner_r],
        fill=0,
    )
    # Làm tròn 2 đầu nét cắt góc 270° và cạnh trên của vòng đáy
    cap_r = sw // 2
    cap_cx = bowl_cx
    cap_cy = bowl_cy - outer_r + cap_r
    d.ellipse([cap_cx - cap_r, cap_cy - cap_r, cap_cx + cap_r, cap_cy + cap_r], fill=255)

    # 3. Cờ uốn phía trên bên phải (nét cong góc phần tư từ gốc thân hướng xuống phải)
    flag_r_out = int(ss * 0.255)
    flag_r_in = flag_r_out - sw
    flag_cx = stem_x1 + flag_r_in
    flag_cy = stem_top
    d.pieslice(
        [flag_cx - flag_r_out, flag_cy - flag_r_out, flag_cx + flag_r_out, flag_cy + flag_r_out],
        start=90, end=180, fill=255,
    )
    d.pieslice(
        [flag_cx - flag_r_in - 2, flag_cy - flag_r_in - 2, flag_cx + flag_r_in + 2, flag_cy + flag_r_in + 2],
        start=80, end=190, fill=0,
    )
    # Bo đầu cờ phía phải & đỉnh thân
    d.ellipse([stem_x0, stem_top - cap_r // 2, stem_x1, stem_top + cap_r + cap_r // 2], fill=255)
    end_cap_x = flag_cx
    end_cap_y = flag_cy + flag_r_out - cap_r
    d.ellipse([end_cap_x - cap_r, end_cap_y - cap_r, end_cap_x + cap_r, end_cap_y + cap_r], fill=255)

    return img.resize((mask_size, mask_size), Image.Resampling.LANCZOS)


def _draw_tiktok_logo_layers(canvas: Any, mask: Any, cx: int, cy: int, scale: float, glitch_px: float) -> Any:
    """Vẽ logo TikTok 3 lớp (Cyan #25F4EE, Magenta #FE2C55, White #FFFFFF) có phát sáng & rung điện tử."""
    from PIL import Image, ImageChops, ImageFilter

    sz = int(round(mask.width * scale))
    m_scaled = mask.resize((sz, sz), Image.Resampling.BILINEAR) if sz != mask.width else mask
    m_ratio = mask.width / 560.0
    px_off = max(4, int(round((13.0 * scale + glitch_px) * m_ratio)))
    blur_rad = max(6, int(round(18.0 * m_ratio)))
    x0 = cx - sz // 2
    y0 = cy - sz // 2

    # Vòng halo mờ nhẹ phía sau logo
    glow_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    cyan_img = Image.new("RGBA", (sz, sz), (37, 244, 238, 255))
    pink_img = Image.new("RGBA", (sz, sz), (254, 44, 85, 255))
    white_img = Image.new("RGBA", (sz, sz), (255, 255, 255, 255))

    glow_layer.paste(cyan_img, (x0 - px_off, y0 - px_off), m_scaled)
    glow_layer.paste(pink_img, (x0 + px_off, y0 + px_off), m_scaled)
    glow_blur = glow_layer.filter(ImageFilter.GaussianBlur(radius=blur_rad))
    canvas = Image.alpha_composite(canvas, glow_blur)

    # Lớp Cyan + Magenta + lõi Trắng giao thoa sạch sẽ
    layer_c = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer_p = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer_w = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer_c.paste(cyan_img, (x0 - px_off, y0 - px_off), m_scaled)
    layer_p.paste(pink_img, (x0 + px_off, y0 + px_off), m_scaled)
    layer_w.paste(white_img, (x0, y0), m_scaled)

    canvas = Image.alpha_composite(canvas, layer_c)
    canvas = Image.alpha_composite(canvas, layer_p)
    # Điểm giao của cyan & pink + lõi trắng bật sắc nét
    overlap_alpha = ImageChops.darker(
        layer_c.split()[3],
        layer_p.split()[3],
    )
    overlap_w = Image.new("RGBA", canvas.size, (255, 255, 255, 255))
    overlap_w.putalpha(overlap_alpha)
    canvas = Image.alpha_composite(canvas, overlap_w)
    canvas = Image.alpha_composite(canvas, layer_w)
    return canvas


def _synthesize_electronic_wav(wav_path: Path, theme_idx: int, duration: float = OUTRO_MASTER_DURATION) -> None:
    """Sinh track âm thanh ambient điện tử riêng biệt cho từng theme (WAV stereo 44.1kHz)."""
    import numpy as np

    sr = OUTRO_MASTER_SAMPLE_RATE
    n = int(round(sr * duration))
    t = np.linspace(0.0, duration, n, endpoint=False, dtype=np.float64)

    chords = [
        (220.0, 277.18, 329.63, 440.0),   # A major glow
        (196.0, 246.94, 293.66, 392.0),   # G major cyber
        (174.61, 220.0, 261.63, 349.23),  # F major space
        (246.94, 293.66, 369.99, 493.88), # B minor tech
        (261.63, 311.13, 392.0, 523.25),  # C minor pulse
        (164.81, 207.65, 246.94, 329.63), # E major orbit
        (146.83, 174.61, 220.0, 293.66),  # D minor rain
        (207.65, 246.94, 311.13, 415.30), # G# minor hex
        (233.08, 293.66, 349.23, 466.16), # Bb aurora
        (185.0, 220.0, 277.18, 369.99),   # F# minor warp
    ]
    f1, f2, f3, f4 = chords[theme_idx % len(chords)]
    pulse_hz = 2.0 + (theme_idx % 5) * 0.65

    pad = (
        0.38 * np.sin(2.0 * math.pi * f1 * t)
        + 0.28 * np.sin(2.0 * math.pi * f2 * t + 0.4)
        + 0.22 * np.sin(2.0 * math.pi * f3 * t + 0.8)
    )
    shimmer_lfo = 0.5 + 0.5 * np.sin(2.0 * math.pi * pulse_hz * t)
    shimmer = 0.14 * shimmer_lfo * np.sin(2.0 * math.pi * f4 * t)

    # Nhịp arpeggio điện tử mảnh tạo khác biệt waveform giữa 10 file
    arp_freqs = [f1 * 2, f2 * 2, f3 * 2, f4 * 2]
    step = ((t * (4 + (theme_idx % 4))).astype(np.int32)) % 4
    arp_f = np.choose(step, arp_freqs)
    arp_env = np.exp(-8.0 * ((t * (4 + (theme_idx % 4))) % 1.0))
    arp = 0.12 * arp_env * np.sin(2.0 * math.pi * arp_f * t)

    # Hiệu ứng stereo tách kênh nhẹ theo pha
    left = 0.35 * (pad + shimmer + 0.9 * arp * (0.85 + 0.15 * np.sin(2.0 * math.pi * 0.7 * t)))
    right = 0.35 * (pad + 1.05 * shimmer + 0.9 * arp * (0.85 + 0.15 * np.cos(2.0 * math.pi * 0.7 * t)))

    fade_in = np.minimum(1.0, t / 0.35)
    fade_out = np.minimum(1.0, (duration - t) / 0.45)
    env = np.clip(fade_in * fade_out, 0.0, 1.0)
    stereo = np.stack([left * env, right * env], axis=1)
    pcm = np.clip(stereo * 32767.0 * 0.75, -32767, 32767).astype(np.int16)

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def _render_single_outro_frame(theme_name: str, frame_idx: int, total_frames: int, base_logo_mask: Any, state: Dict[str, Any]) -> bytes:
    """Render 1 frame RGBA -> RGB24 cho từng chủ đề chuyển động điện tử."""
    import numpy as np
    from PIL import Image, ImageDraw

    w, h = OUTRO_MASTER_SIZE
    s = w / 1080.0
    cx, cy = w // 2, h // 2 - int(round(40 * s))
    p = frame_idx / float(max(1, total_frames))
    ang = 2.0 * math.pi * p

    # Khởi tạo nền tối mượt theo từng theme
    bg_arr = state["bg_arr"].copy()
    canvas = Image.fromarray(bg_arr, mode="RGBA")
    draw = ImageDraw.Draw(canvas, "RGBA")

    CYAN = (37, 244, 238)
    PINK = (254, 44, 85)
    VIOLET = (139, 92, 246)

    if theme_name == "neon_pulse_rings":
        for i in range(6):
            r_prog = (p + i / 6.0) % 1.0
            rad = int((160 + r_prog * 760) * s)
            alpha = int(200 * (1.0 - r_prog) ** 1.4)
            col = (*CYAN, alpha) if i % 2 == 0 else (*PINK, alpha)
            draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=col, width=max(2, int(round(8 * s * (1.0 - r_prog)))))

    elif theme_name == "cyber_grid_horizon":
        horizon_y = cy + int(round(280 * s))
        # Đĩa/dải laser ngang phát sáng
        draw.line([(0, horizon_y), (w, horizon_y)], fill=(*CYAN, 170), width=max(2, int(round(5 * s))))
        draw.line([(0, horizon_y + max(2, int(round(4 * s)))), (w, horizon_y + max(2, int(round(4 * s))))], fill=(*PINK, 120), width=max(1, int(round(3 * s))))
        # Tia phối cảnh chạy dọc từ horizon xuống đáy
        for i in range(-7, 8):
            x_top = cx + int(round(i * 75 * s))
            x_bot = cx + int(round(i * 270 * s))
            draw.line([(x_top, horizon_y), (x_bot, h)], fill=(*VIOLET, 135), width=max(1, int(round(3 * s))))
        # Đường ngang cuộn tốc độ theo trục Z
        for j in range(10):
            zp = (j / 10.0 + p * 2.0) % 1.0
            yy = int(horizon_y + (zp ** 2.2) * (h - horizon_y))
            al = int(45 + 160 * zp)
            draw.line([(0, yy), (w, yy)], fill=(*CYAN, al), width=max(1, int(round(2 * s))))

    elif theme_name == "audio_spectrum":
        bar_y = cy + int(round(430 * s))
        num_bars = 26
        bar_w = max(8, int(round(24 * s)))
        gap = max(4, int(round(12 * s)))
        total_bw = num_bars * (bar_w + gap) - gap
        start_x = cx - total_bw // 2
        for i in range(num_bars):
            dist = abs(i - (num_bars - 1) / 2.0) / ((num_bars - 1) / 2.0)
            bh = int((45 + (1.0 - 0.55 * dist) * 230 * (0.5 + 0.5 * math.sin(ang * 3.0 + i * 0.55) * math.cos(ang * 2.0 - i * 0.3))) * s)
            bx0 = start_x + i * (bar_w + gap)
            c = CYAN if i % 2 == 0 else PINK
            al = 210
            draw.rounded_rectangle([bx0, bar_y - bh, bx0 + bar_w, bar_y + bh // 2], radius=max(4, int(round(10 * s))), fill=(*c, al))
        # Vòng nhịp bao logo
        ring_r = int((310 + 26 * math.sin(ang * 4.0)) * s)
        draw.ellipse([cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r], outline=(*CYAN, 110), width=max(2, int(round(4 * s))))

    elif theme_name == "circuit_traces":
        node_r = max(5, int(round(11 * s)))
        halo_r = max(10, int(round(22 * s)))
        for idx_t, (pts, col) in enumerate(state["circuits"]):
            draw.line(pts, fill=(*col, 75), width=max(2, int(round(4 * s))))
            # Nút tín hiệu chạy dọc theo mạch
            seg_prog = (p * 2.0 + idx_t * 0.17) % 1.0
            total_segs = len(pts) - 1
            f_seg = seg_prog * total_segs
            si = min(total_segs - 1, int(f_seg))
            t_loc = f_seg - si
            nx = int(pts[si][0] + (pts[si + 1][0] - pts[si][0]) * t_loc)
            ny = int(pts[si][1] + (pts[si + 1][1] - pts[si][1]) * t_loc)
            draw.ellipse([nx - node_r, ny - node_r, nx + node_r, ny + node_r], fill=(255, 255, 255, 230))
            draw.ellipse([nx - halo_r, ny - halo_r, nx + halo_r, ny + halo_r], outline=(*col, 160), width=max(2, int(round(4 * s))))

    elif theme_name == "glitch_oscilloscope":
        # Scanlines
        step_scan = max(10, int(round(18 * s)))
        for yy in range(0, h, step_scan):
            draw.line([(0, yy), (w, yy)], fill=(255, 255, 255, 14), width=1)
        x_step = max(12, int(round(24 * s)))
        for wave_idx, (col, base_y, freq, spd, amp) in enumerate([
            (CYAN, cy + int(round(430 * s)), 0.015 / s, 4.0, int(round(95 * s))),
            (PINK, cy + int(round(455 * s)), 0.021 / s, -3.0, int(round(75 * s))),
            (VIOLET, cy - int(round(440 * s)), 0.012 / s, 2.0, int(round(60 * s))),
        ]):
            pts = []
            for xx in range(0, w + x_step, x_step):
                yy = int(base_y + amp * math.sin(xx * freq + ang * spd) * math.sin(xx * (0.004 / s) + ang))
                pts.append((xx, yy))
            draw.line(pts, fill=(*col, 210), width=max(2, int(round(5 * s))))

    elif theme_name == "orbital_particles":
        # 2 quỹ đạo elip nghiêng xoay quanh logo
        for orb_i in range(28):
            ph = ang * (1.0 + (orb_i % 3)) + orb_i * 0.45
            rx = (260 + (orb_i % 5) * 65) * s
            ry = (120 + (orb_i % 4) * 55) * s
            tilt = 0.45 if orb_i % 2 == 0 else -0.45
            lx = rx * math.cos(ph)
            ly = ry * math.sin(ph)
            px = int(cx + lx * math.cos(tilt) - ly * math.sin(tilt))
            py = int(cy + lx * math.sin(tilt) + ly * math.cos(tilt))
            rad = max(3, int(round((6 + (orb_i % 4) * 4) * s)))
            col = CYAN if orb_i % 3 == 0 else (PINK if orb_i % 3 == 1 else (255, 255, 255))
            draw.ellipse([px - rad, py - rad, px + rad, py + rad], fill=(*col, 210))
            draw.ellipse([px - rad * 2, py - rad * 2, px + rad * 2, py + rad * 2], outline=(*col, 80), width=max(1, int(round(2 * s))))

    elif theme_name == "electric_rain":
        pad_rain = int(round(200 * s))
        dot_r = max(3, int(round(6 * s)))
        for sx, spd, ln, ph, col in state["streaks"]:
            yy = int(((ph + p * spd) % 1.2) * (h + pad_rain * 2) - pad_rain)
            draw.line([(sx, yy - ln), (sx, yy)], fill=(*col, 190), width=max(2, int(round(5 * s))))
            draw.ellipse([sx - dot_r, yy - dot_r, sx + dot_r, yy + dot_r], fill=(255, 255, 255, 230))

    elif theme_name == "hex_cyber_mesh":
        hex_r = max(32, int(round(74 * s)))
        dx = int(hex_r * 1.732)
        dy = int(hex_r * 1.5)
        wave_r = (p * 1300 * s) % (1300 * s)
        for row in range(0, h // dy + 2):
            for col_i in range(0, w // dx + 2):
                hx = col_i * dx + (dx // 2 if row % 2 else 0)
                hy = row * dy
                dist = math.hypot(hx - cx, hy - cy)
                band = max(0.0, 1.0 - abs(dist - wave_r) / (260.0 * s))
                if band > 0.05:
                    al = int(35 + 175 * band)
                    c = CYAN if (row + col_i) % 2 == 0 else PINK
                    pts = [(hx + int((hex_r - 4) * math.cos(math.radians(60 * k + 30))),
                            hy + int((hex_r - 4) * math.sin(math.radians(60 * k + 30)))) for k in range(6)]
                    draw.polygon(pts, outline=(*c, al), width=max(2, int(round(3 * s))))

    elif theme_name == "plasma_aurora":
        step_y = max(24, int(round(40 * s)))
        for band_i, (col, off, f_mul) in enumerate([(CYAN, 0.0, 2.0), (PINK, 2.1, -3.0), (VIOLET, 4.2, 2.0)]):
            pts = []
            for yy in range(0, h + step_y, step_y):
                xx = int(cx + (340 * s) * math.sin(yy * (0.0038 / s) + ang * f_mul + off) + (120 * s) * math.cos(yy * (0.008 / s) - ang))
                pts.append((xx, yy))
            draw.line(pts, fill=(*col, 155), width=max(18, int(round(42 * s))))
            draw.line(pts, fill=(255, 255, 255, 110), width=max(4, int(round(8 * s))))

    elif theme_name == "warp_starfield":
        for sx_dir, sy_dir, speed, ph, col in state["stars"]:
            rp = (ph + p * speed) % 1.0
            r1 = (120 + (rp ** 2.0) * 1050) * s
            r2 = r1 + (35 + rp * 180) * s
            x1, y1 = int(cx + sx_dir * r1), int(cy + sy_dir * r1)
            x2, y2 = int(cx + sx_dir * r2), int(cy + sy_dir * r2)
            al = int(220 * min(1.0, rp * 2.5))
            draw.line([(x1, y1), (x2, y2)], fill=(*col, al), width=max(2, int(round((2 + 5 * rp) * s))))

    # Logo TikTok đập nhịp + nháy lệch màu glitch nhẹ
    pulse_scale = 0.88 + 0.06 * math.sin(ang * 2.0)
    glitch_px = 5.0 * abs(math.sin(ang * 5.0)) ** 6
    jitter_x = int(round(4.0 * math.sin(ang * 11.0))) if glitch_px > 2.2 else 0
    canvas = _draw_tiktok_logo_layers(canvas, base_logo_mask, cx + jitter_x, cy, pulse_scale, glitch_px)

    # Trả về raw RGB24 bytes chuẩn xác
    rgb = canvas.convert("RGB")
    return rgb.tobytes()


def _init_theme_state(theme_name: str, seed: int) -> Dict[str, Any]:
    import numpy as np

    rng = random.Random(seed)
    w, h = OUTRO_MASTER_SIZE
    s = w / 1080.0
    cy_off = h // 2 - int(round(40 * s))
    y_grid = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    x_grid = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    # Nền Gradient tối sâu (thay đổi tone màu nhẹ giữa các theme)
    r_base = np.full((h, w), 8 + (seed % 4) * 3, dtype=np.uint8)
    g_base = np.clip(10 + (1.0 - np.abs(y_grid - 0.45) * 2.0) * (14 + (seed % 3) * 6), 0, 40).astype(np.uint8)
    b_base = np.clip(22 + (1.0 - np.abs(x_grid - 0.5) * 1.6) * (24 + (seed % 5) * 6), 0, 75).astype(np.uint8)
    a_base = np.full((h, w), 255, dtype=np.uint8)
    # Phát sóng broadcast nhẹ trên trục dọc+ngang
    r_full = np.broadcast_to(r_base, (h, w))
    g_full = np.broadcast_to(g_base, (h, w))
    b_full = np.broadcast_to(b_base, (h, w))
    bg_arr = np.stack([r_full, g_full, b_full, a_base], axis=-1).copy()

    circuits = []
    m150 = int(round(150 * s))
    m100 = int(round(100 * s))
    j80 = int(round(80 * s))
    j90 = int(round(90 * s))
    j180 = int(round(180 * s))
    for _ in range(14):
        side = rng.choice(["left", "right", "top", "bottom"])
        if side == "left":
            x1, y1 = 0, rng.randint(m150, h - m150)
            xm = rng.randint(int(round(180 * s)), int(round(420 * s)))
            pts = [(x1, y1), (xm, y1), (xm + j80, y1 + rng.randint(-j180, j180)), (w // 2, cy_off)]
        elif side == "right":
            x1, y1 = w, rng.randint(m150, h - m150)
            xm = rng.randint(w - int(round(420 * s)), w - int(round(180 * s)))
            pts = [(x1, y1), (xm, y1), (xm - j80, y1 + rng.randint(-j180, j180)), (w // 2, cy_off)]
        elif side == "top":
            x1, y1 = rng.randint(m100, w - m100), 0
            ym = rng.randint(int(round(180 * s)), int(round(480 * s)))
            pts = [(x1, y1), (x1, ym), (w // 2, ym + j90), (w // 2, cy_off)]
        else:
            x1, y1 = rng.randint(m100, w - m100), h
            ym = rng.randint(h - int(round(480 * s)), h - int(round(180 * s)))
            pts = [(x1, y1), (x1, ym), (w // 2, ym - j90), (w // 2, cy_off)]
        circuits.append((pts, rng.choice([(37, 244, 238), (254, 44, 85)])))

    streaks = [
        (rng.randint(max(12, int(round(30 * s))), w - max(12, int(round(30 * s)))), rng.uniform(1.0, 2.2), rng.randint(int(round(120 * s)), int(round(340 * s))), rng.random(), rng.choice([(37, 244, 238), (254, 44, 85), (139, 92, 246)]))
        for _ in range(36)
    ]

    stars = []
    for _ in range(64):
        th = rng.uniform(0, 2.0 * math.pi)
        stars.append((math.cos(th), math.sin(th), rng.uniform(1.0, 2.0), rng.random(), rng.choice([(37, 244, 238), (254, 44, 85), (255, 255, 255)])))

    return {"bg_arr": bg_arr, "circuits": circuits, "streaks": streaks, "stars": stars}


def generate_default_outros(
    outro_dir: Optional[Path] = None,
    overwrite: bool = False,
) -> List[Path]:
    """Sinh 10 video Outro điện tử không chữ có logo TikTok trong ``outros/``."""
    target_dir = Path(outro_dir) if outro_dir is not None else get_outro_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = ffmpeg_helper.find_ffmpeg()
    if not ffmpeg_exe:
        raise RuntimeError("Không tìm thấy FFmpeg để sinh video outro.")

    mask = _build_tiktok_note_mask(max(128, int(round(560 * OUTRO_MASTER_SIZE[0] / 1080.0))))
    enc = ffmpeg_helper.detect_gpu_encoder()
    if enc == "h264_nvenc":
        v_enc = ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "26", "-b:v", "0"]
    else:
        v_enc = ["-c:v", "libx264", "-preset", "fast", "-crf", "24"]

    total_frames = int(round(OUTRO_MASTER_DURATION * OUTRO_MASTER_FPS))
    generated: List[Path] = []
    tmp_dir = Path(tempfile.mkdtemp(prefix="gen_outro_"))

    try:
        for idx, (filename, theme_name) in enumerate(DEFAULT_OUTRO_SPECS):
            out_path = target_dir / filename
            if out_path.exists() and out_path.stat().st_size > 1024 and not overwrite:
                generated.append(out_path)
                continue

            wav_path = tmp_dir / f"{idx:02d}.wav"
            _synthesize_electronic_wav(wav_path, idx, duration=OUTRO_MASTER_DURATION)
            state = _init_theme_state(theme_name, seed=2026 + idx * 97)
            tmp_mp4 = target_dir / f".tmp_{uuid.uuid4().hex}_{filename}"

            cmd = [
                str(ffmpeg_exe), "-y", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{OUTRO_MASTER_SIZE[0]}x{OUTRO_MASTER_SIZE[1]}",
                "-r", str(OUTRO_MASTER_FPS),
                "-i", "pipe:0",
                "-i", str(wav_path),
                *v_enc,
                "-pix_fmt", "yuv420p",
                "-video_track_timescale", "15360",
                "-c:a", "aac", "-b:a", "128k",
                "-ar", str(OUTRO_MASTER_SAMPLE_RATE), "-ac", str(OUTRO_MASTER_CHANNELS),
                "-movflags", "+faststart",
                "-shortest",
                str(tmp_mp4),
            ]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                assert proc.stdin is not None
                for fi in range(total_frames):
                    raw_rgb = _render_single_outro_frame(theme_name, fi, total_frames, mask, state)
                    proc.stdin.write(raw_rgb)
                proc.stdin.close()
                _, stderr_bytes = proc.communicate(timeout=120)
                if proc.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size == 0:
                    raise RuntimeError(f"FFmpeg encode failed for {filename}: {stderr_bytes.decode('utf-8', 'ignore')[:300]}")
                os.replace(str(tmp_mp4), str(out_path))
                generated.append(out_path)
                logger.info(f"[OutroGen] Đã tạo {filename} ({out_path.stat().st_size / 1024:.0f} KB)")
            finally:
                if tmp_mp4.exists():
                    try:
                        tmp_mp4.unlink()
                    except OSError:
                        pass
                if wav_path.exists():
                    try:
                        wav_path.unlink()
                    except OSError:
                        pass
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return generated
