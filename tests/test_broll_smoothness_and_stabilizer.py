"""B-roll 运动平滑曲线、黄金窗口避抖避甩、Step1 持久化与温和轨迹稳像引擎单测。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "short-video-studio" / "scripts"))

from common import (  # noqa: E402
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    ffprobe_media,
    find_bin,
    maybe_reexec_in_venv,
    parse_video_stream_geometry,
    write_json,
)

maybe_reexec_in_venv()

from inventory_media import compute_motion_profile  # noqa: E402
from step1_normalize import run_step1  # noqa: E402
from step4_build_edl import _pick_smoothest_window, run_step4  # noqa: E402
from video_stabilizer import stabilize_broll_segment  # noqa: E402


def _make_textured_canvas(w: int, h: int) -> np.ndarray:
    """构造无纯黑边框的高对比纹理大图底布（RGB uint8），供任意平移裁剪而不露黑边。"""
    yy, xx = np.mgrid[0:h, 0:w]
    r = (128 + 60 * np.sin(xx * 0.045) * np.cos(yy * 0.035) + 35 * np.sin((xx + yy) * 0.09)).clip(40, 240)
    g = (135 + 55 * np.cos(xx * 0.032) + 35 * np.sin((xx - yy) * 0.07)).clip(45, 240)
    b = (120 + 50 * np.sin(yy * 0.055) + 35 * np.cos((xx * 0.6 + yy) * 0.08)).clip(40, 235)
    canvas = np.stack([r, g, b], axis=-1).astype(np.uint8)
    # 叠加清晰棋盘小块与标线，确保相位相关峰值尖锐且四周亮度充足
    block = 64
    checker = ((xx // block) + (yy // block)) % 2 == 0
    canvas[checker] = np.clip(canvas[checker].astype(np.int16) + 25, 45, 245).astype(np.uint8)
    return canvas


def _render_shifted_video(
    out_mp4: Path,
    duration: float,
    shift_fn,
    *,
    width: int = 540,
    height: int = 960,
    fps: int = DEFAULT_FPS,
) -> None:
    """用大底布按逐帧平移函数 shift_fn(t) -> (sx, sy) 渲染合成测试视频。"""
    ffmpeg = find_bin("ffmpeg")
    assert ffmpeg is not None
    pad = 160
    canvas = _make_textured_canvas(width + pad * 2, height + pad * 2)
    n_frames = max(1, int(round(duration * fps)))
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-crf", "16",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for i in range(n_frames):
            t = i / float(fps)
            sx, sy = shift_fn(t)
            ox = max(0, min(pad * 2, int(round(pad + sx))))
            oy = max(0, min(pad * 2, int(round(pad + sy))))
            frame = np.ascontiguousarray(canvas[oy:oy + height, ox:ox + width])
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
    stderr = (proc.stderr.read() if proc.stderr is not None else b"").decode("utf-8", "replace")
    if proc.stderr is not None:
        proc.stderr.close()
    if proc.wait() != 0:
        raise RuntimeError(f"合成测试视频失败: {stderr[-400:]}")


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
class BrollSmoothnessAndStabilizerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="svs_stab_")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)

        # 1) 前 2.0s 剧烈晃动甩镜，2.0s..6.0s 丝滑匀速
        cls.head_whip_mp4 = cls.root / "broll_head_whip.mp4"
        _render_shifted_video(
            cls.head_whip_mp4,
            6.0,
            lambda t: (
                (45.0 * np.sin(2.0 * np.pi * 2.5 * t) + 22.0 * np.cos(2.0 * np.pi * 4.2 * t),
                 28.0 * np.sin(2.0 * np.pi * 3.1 * t))
                if t < 2.0 else (0.0, 0.0)
            ),
            width=1080,
            height=1920,
        )

        # 2) 全段剧烈手持抖动（用于验证稳像降抖动 + EDL 降权）
        cls.all_shaky_mp4 = cls.root / "broll_all_shaky.mp4"
        _render_shifted_video(
            cls.all_shaky_mp4,
            4.5,
            lambda t: (
                26.0 * np.sin(2.0 * np.pi * 2.7 * t) + 12.0 * np.sin(2.0 * np.pi * 4.3 * t),
                18.0 * np.cos(2.0 * np.pi * 3.2 * t),
            ),
            width=1080,
            height=1920,
        )

        # 3) 平缓运镜 + 高频手持抖动（验证保留慢推趋势同时消除抖动）
        cls.pan_jitter_mp4 = cls.root / "broll_pan_jitter.mp4"
        _render_shifted_video(
            cls.pan_jitter_mp4,
            3.5,
            lambda t: (
                18.0 * (t / 3.5) + 18.0 * np.sin(2.0 * np.pi * 3.1 * t),
                12.0 * np.cos(2.0 * np.pi * 2.6 * t),
            ),
            width=1080,
            height=1920,
        )

        # 4) 全段丝滑静止（用于验证跳过稳像 + EDL 优先）
        cls.smooth_mp4 = cls.root / "broll_smooth.mp4"
        _render_shifted_video(
            cls.smooth_mp4,
            4.5,
            lambda _t: (0.0, 0.0),
            width=1080,
            height=1920,
        )

        # 5) 暗场微噪静态片（验证置信度加权防跳变）
        cls.dark_mp4 = cls.root / "broll_dark_flat.mp4"
        ffmpeg = find_bin("ffmpeg")
        subprocess.run([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=#080808:s=360x640:r=30:d=2.0",
            "-vf", "noise=alls=2:allf=t",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cls.dark_mp4),
        ], check=True)

        # 6) 静态图
        cls.static_png = cls.root / "static_card.png"
        Image.fromarray(_make_textured_canvas(540, 960)).save(cls.static_png)

    def test_1_compute_motion_profile_detects_head_whip_static_and_dark_guard(self):
        prof_whip = compute_motion_profile(str(self.head_whip_mp4))
        self.assertEqual(prof_whip["fps"], 6.0)
        self.assertGreater(len(prof_whip["acc"]), 20)
        self.assertEqual(len(prof_whip["acc"]), len(prof_whip["spd"]))
        self.assertGreater(prof_whip["max_acc"], 3.5, prof_whip)
        self.assertGreaterEqual(prof_whip["best_window_3s_sec"], 1.8, f"黄金窗必须避开前 2s 甩镜: {prof_whip}")

        prof_static = compute_motion_profile(str(self.static_png))
        self.assertEqual(prof_static["mean_acc"], 0.0)
        self.assertEqual(prof_static["p90_acc"], 0.0)
        self.assertEqual(prof_static["max_acc"], 0.0)
        self.assertEqual(prof_static["best_window_3s_sec"], 0.0)

        prof_dark = compute_motion_profile(str(self.dark_mp4))
        self.assertLess(prof_dark["mean_acc"], 0.5, f"暗场微噪不应出现相位跳变: {prof_dark}")
        self.assertLess(prof_dark["max_acc"], 1.5, prof_dark)

        prof_smooth = compute_motion_profile(str(self.smooth_mp4))
        self.assertLess(prof_smooth["mean_acc"], 0.3, prof_smooth)

    def test_2_step1_persists_motion_profile_and_step4_avoids_head_whip_and_penalizes_shaky(self):
        # Step 1：非代码 b_roll 自动计算并持久化 motion_profile / stability_score / accel_jitter_px / best_in_sec
        raw_dir = self.root / "step1_raw"
        raw_dir.mkdir()
        b_dir = raw_dir / "素材"
        b_dir.mkdir()
        shutil.copyfile(self.head_whip_mp4, b_dir / "wall_whip_head.mp4")
        pipe_s1 = self.root / "step1_pipe"
        manifest = run_step1([raw_dir], pipe_s1)
        item = manifest["items"][0]
        self.assertEqual(item["role"], "b_roll")
        self.assertIn("motion_profile", item)
        self.assertIn("stability_score", item)
        self.assertIn("accel_jitter_px", item)
        self.assertIn("best_in_sec", item)
        self.assertGreaterEqual(float(item["best_in_sec"]), 1.8, item)

        # Step 4：_pick_smoothest_window 主动避开前 2s 甩镜
        prof_whip = item["motion_profile"]
        picked_in = _pick_smoothest_window(prof_whip, 0.0, 6.0, 2.0)
        self.assertIsNotNone(picked_in)
        self.assertGreaterEqual(float(picked_in), 1.8, f"黄金窗口应跳过前 2s 甩镜: {picked_in}")

        # Step 4 端到端：在真实文件上验证 source_in_sec 避开前 2s，且高抖动素材被降权
        prof_shaky = compute_motion_profile(str(self.all_shaky_mp4))
        prof_smooth = compute_motion_profile(str(self.smooth_mp4))
        self.assertGreater(prof_shaky["mean_acc"], 2.2, prof_shaky)

        p_whip = self.root / "edl_whip"
        p_whip.mkdir()
        ar_fake = p_whip / "ar.mp4"
        ar_fake.write_bytes(b"fake")
        write_json(p_whip / "01_manifest.json", {
            "items": [
                {"id": "ar1", "role": "a_roll", "normalized_mp4": str(ar_fake), "duration_sec": 10.0},
                {
                    "id": "br_whip", "role": "b_roll",
                    "normalized_mp4": str(self.head_whip_mp4),
                    "duration_sec": 6.0,
                    "motion_profile": prof_whip,
                    "best_in_sec": prof_whip["best_window_3s_sec"],
                    "stability_score": 0.75,
                    "description": "墙面艺术漆施工质感特写",
                    "semantic_tags": ["墙面", "艺术漆"],
                },
            ]
        })
        write_json(p_whip / "03_audio_events.json", {
            "locked_duration_sec": 2.4,
            "locked_duration_frames": 72,
            "sentences": [{
                "id": "s1", "text": "看这面墙面艺术漆的质感", "keywords": ["墙面", "艺术漆"],
                "start_sec": 0.0, "end_sec": 2.4, "start_frame": 0, "end_frame": 72,
                "source_media": str(ar_fake), "source_in_sec": 0.0, "source_out_sec": 2.4,
            }],
            "events": [{"id": "e1", "type": "sentence_start", "sentence_id": "s1", "time_sec": 0.0, "frame": 0}],
        })
        with patch("step4_build_edl.clip_boundary_audit", create=True), \
             patch.dict(sys.modules, {"clip_boundary_audit": None}):
            edl_whip = run_step4(p_whip, style_id="style_01", grammar="dynamic", prefer_broll_only=True)
        clip0 = edl_whip["clips"][0]
        self.assertEqual(clip0["media_path"], str(self.head_whip_mp4))
        self.assertGreaterEqual(float(clip0["source_in_sec"]), 1.8, clip0)

        # 同语义对位下，全段高抖动（mean_acc > 2.2）被显著降权，优先选用丝滑素材
        p_rank = self.root / "edl_rank"
        p_rank.mkdir()
        write_json(p_rank / "01_manifest.json", {
            "items": [
                {"id": "ar1", "role": "a_roll", "normalized_mp4": str(ar_fake), "duration_sec": 10.0},
                {
                    "id": "br_shaky", "role": "b_roll",
                    "normalized_mp4": str(self.all_shaky_mp4),
                    "duration_sec": 4.5,
                    "motion_profile": prof_shaky,
                    "stability_score": 0.85,  # 故意设高，确保是由 motion_profile mean_acc > 2.2 触发降权
                    "sharpness_score": 500.0,
                    "description": "墙面艺术漆细节展示",
                    "semantic_tags": ["墙面", "艺术漆"],
                },
                {
                    "id": "br_smooth", "role": "b_roll",
                    "normalized_mp4": str(self.smooth_mp4),
                    "duration_sec": 4.5,
                    "motion_profile": prof_smooth,
                    "stability_score": 0.85,
                    "sharpness_score": 400.0,
                    "description": "墙面艺术漆细节展示",
                    "semantic_tags": ["墙面", "艺术漆"],
                },
            ]
        })
        write_json(p_rank / "03_audio_events.json", {
            "locked_duration_sec": 2.4,
            "locked_duration_frames": 72,
            "sentences": [{
                "id": "s1", "text": "墙面艺术漆细节展示", "keywords": ["墙面", "艺术漆"],
                "start_sec": 0.0, "end_sec": 2.4, "start_frame": 0, "end_frame": 72,
                "source_media": str(ar_fake), "source_in_sec": 0.0, "source_out_sec": 2.4,
            }],
            "events": [{"id": "e1", "type": "sentence_start", "sentence_id": "s1", "time_sec": 0.0, "frame": 0}],
        })
        edl_rank = run_step4(p_rank, style_id="style_01", grammar="dynamic", prefer_broll_only=True)
        self.assertEqual(edl_rank["clips"][0]["media_path"], str(self.smooth_mp4), edl_rank["clips"])

    def test_3_stabilize_broll_segment_skips_smooth_stabilizes_shaky_no_black_border_and_caches(self):
        # 1) 丝滑片段按需跳过
        skip_out = self.root / "should_not_exist.mp4"
        res_smooth = stabilize_broll_segment(self.smooth_mp4, 0.2, 2.5, skip_out)
        self.assertFalse(res_smooth["stabilized"], res_smooth)
        self.assertEqual(res_smooth["reason"], "already_smooth")
        self.assertFalse(skip_out.exists())

        # 2) 抖动片段稳像：抖动大幅下降 + 1080x1920 30fps BT.709 + 无黑边 + 缓存复用
        stab_out = self.root / "stabilized_shaky.mp4"
        res = stabilize_broll_segment(self.all_shaky_mp4, 0.2, 3.0, stab_out)
        self.assertTrue(res["stabilized"], res)
        self.assertEqual(res["reason"], "stabilized")
        self.assertEqual(res["out_path"], str(stab_out))
        self.assertTrue(stab_out.is_file())
        self.assertGreater(res["before_acc"], 1.8)
        self.assertLess(res["after_acc"], res["before_acc"] * 0.55, f"稳像后加速度应显著下降: {res}")

        probe = ffprobe_media(stab_out)
        v_s = next(s for s in probe["streams"] if s["codec_type"] == "video")
        geom = parse_video_stream_geometry(v_s)
        self.assertEqual(geom["display_width"], CANVAS_WIDTH)
        self.assertEqual(geom["display_height"], CANVAS_HEIGHT)
        self.assertEqual(v_s.get("pix_fmt"), "yuv420p")
        self.assertEqual(v_s.get("color_primaries"), "bt709")
        self.assertEqual(v_s.get("color_transfer"), "bt709")
        self.assertEqual(v_s.get("color_space"), "bt709")
        r_parts = str(v_s.get("r_frame_rate") or "0/1").split("/")
        fps_actual = float(r_parts[0]) / max(1.0, float(r_parts[1])) if len(r_parts) == 2 else float(r_parts[0])
        self.assertAlmostEqual(fps_actual, float(DEFAULT_FPS), places=2)

        # 抽帧校验四边 16px 外环无任何黑边
        ffmpeg = find_bin("ffmpeg")
        p_chk = subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-i", str(stab_out), "-vf", "fps=4", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ], stdout=subprocess.PIPE, check=True)
        fb = CANVAS_WIDTH * CANVAS_HEIGHT * 3
        n_chk = len(p_chk.stdout) // fb
        self.assertGreaterEqual(n_chk, 4)
        for fi in range(n_chk):
            arr = np.frombuffer(p_chk.stdout[fi * fb:(fi + 1) * fb], dtype=np.uint8).reshape((CANVAS_HEIGHT, CANVAS_WIDTH, 3))
            top = arr[:16, :, :]
            bot = arr[-16:, :, :]
            lft = arr[:, :16, :]
            rgt = arr[:, -16:, :]
            for edge_name, edge in (("top", top), ("bot", bot), ("lft", lft), ("rgt", rgt)):
                self.assertGreater(float(np.min(edge.mean(axis=2))), 25.0, f"帧 {fi} {edge_name} 边存在疑似黑边")

        # 缓存复用命中
        mtime_1 = os.stat(stab_out).st_mtime_ns
        res_cached = stabilize_broll_segment(self.all_shaky_mp4, 0.2, 3.0, stab_out)
        self.assertTrue(res_cached["stabilized"])
        self.assertEqual(res_cached["reason"], "cached_reuse")
        self.assertEqual(os.stat(stab_out).st_mtime_ns, mtime_1)

    def test_4_stabilize_broll_segment_handles_pan_plus_jitter(self):
        pan_out = self.root / "stabilized_pan.mp4"
        res = stabilize_broll_segment(self.pan_jitter_mp4, 0.0, 3.0, pan_out)
        self.assertTrue(res["stabilized"], res)
        self.assertLess(res["after_acc"], res["before_acc"] * 0.65, res)


if __name__ == "__main__":
    unittest.main()
