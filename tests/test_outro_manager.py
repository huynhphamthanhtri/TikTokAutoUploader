"""Tests for automatic random electronic TikTok-logo outro manager & core routing."""

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from youtube_monitor import core as yt_core
from youtube_monitor import ffmpeg_helper, outro_manager


class TestOutroAssetsAndPicker(unittest.TestCase):
    def test_all_10_default_outros_exist_and_valid_spec(self):
        outro_dir = Path(_ROOT) / "outros"
        files = outro_manager.list_outro_files(outro_dir)
        self.assertEqual(len(files), 10)
        for p in files:
            self.assertGreater(p.stat().st_size, 50_000, f"{p.name} too small")
            spec = outro_manager.probe_video_stream_spec(p)
            self.assertIsNotNone(spec, f"ffprobe failed for {p.name}")
            self.assertEqual(spec["width"], 720)
            self.assertEqual(spec["height"], 1280)
            self.assertEqual(spec["vcodec"], "h264")
            self.assertTrue(spec["has_audio"])
            self.assertEqual(spec["acodec"], "aac")
            self.assertAlmostEqual(spec["duration"], 5.0, delta=0.25)

    def test_pick_random_outro_never_repeats_consecutive(self):
        outro_dir = Path(_ROOT) / "outros"
        prev = None
        for _ in range(25):
            chosen = outro_manager.pick_random_outro(outro_dir)
            self.assertIsNotNone(chosen)
            if prev is not None:
                self.assertNotEqual(chosen.name, prev)
            prev = chosen.name

    def test_get_outro_cache_dir_uses_appdata_when_frozen_or_internal(self):
        import app_paths

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            fake_appdata = tpath / "appdata"
            fake_app_root = tpath / "dist" / "TikTokAutoUploader"
            fake_internal_outros = fake_app_root / "_internal" / "outros"
            fake_internal_outros.mkdir(parents=True)
            custom_tmp_outros = tpath / "custom_outros"
            custom_tmp_outros.mkdir()

            with patch.object(app_paths, "writable_app_data_root", return_value=fake_appdata):
                # 1) Dev mode + explicit temp dir -> stays isolated in custom_tmp_outros/.cache
                with patch.object(outro_manager.sys, "frozen", False, create=True):
                    self.assertEqual(
                        outro_manager.get_outro_cache_dir(custom_tmp_outros),
                        custom_tmp_outros / ".cache",
                    )
                    # Even in non-frozen test, explicit _internal path redirects out of _internal
                    self.assertEqual(
                        outro_manager.get_outro_cache_dir(fake_internal_outros),
                        fake_appdata / "outro_cache",
                    )

                # 2) Frozen mode (PyInstaller): default None and get_outro_dir() both route to appdata/outro_cache
                with patch.object(outro_manager.sys, "frozen", True, create=True), \
                     patch.object(outro_manager, "get_outro_dir", return_value=fake_internal_outros):
                    self.assertEqual(outro_manager.get_outro_cache_dir(), fake_appdata / "outro_cache")
                    self.assertEqual(
                        outro_manager.get_outro_cache_dir(fake_internal_outros),
                        fake_appdata / "outro_cache",
                    )
                    # Custom isolated outro_dir still stays isolated
                    self.assertEqual(
                        outro_manager.get_outro_cache_dir(custom_tmp_outros),
                        custom_tmp_outros / ".cache",
                    )


class TestCoreOutroRouting(unittest.TestCase):
    def test_missing_3s_uses_outro_not_slowdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "v58.mp4"
            src.write_bytes(b"video_58s")
            out_file = Path(tmp) / "done.outro.mp4"
            out_file.write_bytes(b"done")

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(58.0, True)), \
                 patch.object(yt_core.outro_manager, "append_random_outro_in_temp", return_value=(str(out_file), [str(out_file)])) as mock_outro, \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg") as mock_ff:
                res_path, created = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            mock_outro.assert_called_once()
            mock_ff.assert_not_called()
            self.assertEqual(res_path, str(out_file))
            self.assertEqual(created, [str(out_file)])

    def test_missing_4s_boundary_uses_outro(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "v57.mp4"
            src.write_bytes(b"video_57s")
            out_file = Path(tmp) / "done57.outro.mp4"
            out_file.write_bytes(b"done")

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(57.0, True)), \
                 patch.object(yt_core.outro_manager, "append_random_outro_in_temp", return_value=(str(out_file), [str(out_file)])) as mock_outro:
                res_path, _ = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            mock_outro.assert_called_once()
            self.assertEqual(res_path, str(out_file))

    def test_missing_over_4s_skips_outro_and_uses_slowdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "v56_9.mp4"
            src.write_bytes(b"video_56_9s")

            def fake_ff(args):
                Path(args[-1]).write_bytes(b"slowed")
                return MagicMock(returncode=0), ""

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(56.9, True)), \
                 patch.object(yt_core.outro_manager, "append_random_outro_in_temp") as mock_outro, \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg", side_effect=fake_ff) as mock_ff, \
                 patch.object(yt_core.ffmpeg_helper, "probe_duration", return_value=61.0):
                res_path, _ = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            mock_outro.assert_not_called()
            mock_ff.assert_called_once()
            self.assertIn("-itsscale", mock_ff.call_args[0][0])
            self.assertTrue(Path(res_path).exists())

    def test_outro_failure_falls_back_cleanly_to_slowdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "v58_fb.mp4"
            src.write_bytes(b"video_58s")

            def fake_ff(args):
                Path(args[-1]).write_bytes(b"fallback_its")
                return MagicMock(returncode=0), ""

            with patch.object(yt_core, "TEMP_DIR", Path(tmp)), \
                 patch.object(yt_core, "_probe_dur_and_audio", return_value=(58.0, True)), \
                 patch.object(yt_core.outro_manager, "append_random_outro_in_temp", return_value=None) as mock_outro, \
                 patch.object(yt_core.ffmpeg_helper, "run_ffmpeg", side_effect=fake_ff) as mock_ff, \
                 patch.object(yt_core.ffmpeg_helper, "probe_duration", return_value=61.0):
                res_path, _ = yt_core.slowdown_to_min_duration_in_temp(str(src), 61.0)

            mock_outro.assert_called_once()
            mock_ff.assert_called_once()
            self.assertTrue(Path(res_path).exists())


class TestOutroRealFFmpegIntegration(unittest.TestCase):
    def test_real_append_random_outro_cold_and_warm_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            # Isolated outro dir using just 1 real master outro from workspace (copied) so cache lives in tmp!
            src_master = Path(_ROOT) / "outros" / "outro_01_neon_pulse_rings.mp4"
            iso_outro_dir = tpath / "outros"
            iso_outro_dir.mkdir()
            (iso_outro_dir / src_master.name).write_bytes(src_master.read_bytes())

            def make_58s_clip(name: Path):
                p, err = ffmpeg_helper.run_ffmpeg([
                    "-y", "-f", "lavfi", "-i", "color=c=navy:s=360x640:r=30:d=58",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=58",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "96k", str(name),
                ])
                self.assertTrue(p and p.returncode == 0, err)

            clip1 = tpath / "c1.mp4"
            clip2 = tpath / "c2.mp4"
            make_58s_clip(clip1)
            make_58s_clip(clip2)

            # Cold cache run (normalizes 360x640 .ts cache once + concats)
            t0 = time.perf_counter()
            res1 = outro_manager.append_random_outro_in_temp(clip1, 61.0, tpath / "out1", outro_dir=iso_outro_dir)
            cold_ms = (time.perf_counter() - t0) * 1000
            self.assertIsNotNone(res1)
            cached_ts = list((iso_outro_dir / ".cache").glob("*.ts"))
            self.assertEqual(len(cached_ts), 1)
            spec1 = outro_manager.probe_video_stream_spec(res1[0])
            self.assertIsNotNone(spec1)
            self.assertGreaterEqual(spec1["duration"], 60.5)
            self.assertLessEqual(spec1["duration"], 61.3)
            self.assertEqual((spec1["width"], spec1["height"]), (360, 640))

            # Warm cache run (pure TS -c copy concat -> sub-second!)
            t1 = time.perf_counter()
            res2 = outro_manager.append_random_outro_in_temp(clip2, 61.0, tpath / "out2", outro_dir=iso_outro_dir)
            warm_ms = (time.perf_counter() - t1) * 1000
            self.assertIsNotNone(res2)
            spec2 = outro_manager.probe_video_stream_spec(res2[0])
            self.assertGreaterEqual(spec2["duration"], 60.5)
            self.assertLess(warm_ms, cold_ms + 500)

    def test_prewarm_all_outros_for_spec_builds_all_ts_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            iso_outro_dir = tpath / "outros"
            iso_outro_dir.mkdir()
            masters = outro_manager.list_outro_files(Path(_ROOT) / "outros")[:2]
            self.assertEqual(len(masters), 2)
            for m in masters:
                (iso_outro_dir / m.name).write_bytes(m.read_bytes())

            spec = {"width": 360, "height": 640, "fps_str": "30/1", "has_audio": True, "sample_rate": 48000, "channels": 1}
            ready1 = outro_manager.prewarm_all_outros_for_spec(spec, iso_outro_dir)
            self.assertEqual(ready1, 2)
            ts_files = list((iso_outro_dir / ".cache").glob("*.ts"))
            self.assertEqual(len(ts_files), 2)

            # Second call reuses cache with zero FFmpeg builds
            with patch.object(outro_manager.ffmpeg_helper, "run_ffmpeg", side_effect=AssertionError("Should hit cache")):
                ready2 = outro_manager.prewarm_all_outros_for_spec(spec, iso_outro_dir)
            self.assertEqual(ready2, 2)


if __name__ == "__main__":
    unittest.main()
