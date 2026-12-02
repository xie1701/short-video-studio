#!/usr/bin/env python3
"""Iter 2 所见即所得「开头 5~8 秒 100% 真效果微试样」回归与真实渲染验证测试。"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

from common import maybe_reexec_in_venv

maybe_reexec_in_venv()

import render_mp4  # noqa: E402
from common import ffprobe_media, find_bin, media_duration_sec, read_json, write_json  # noqa: E402


def _write_warm_amber_cube_lut(out_cube: Path) -> Path:
    """生成真实有效的 3D .cube LUT（明显暖琥珀偏色：拉高红绿、压低蓝），用于像素级验证 LUT 真生效。"""
    lines = [
        'TITLE "TestWarmAmberLUT"',
        "LUT_3D_SIZE 2",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    # Adobe .cube 3D LUT 遍历顺序：B 最外层 -> G 中层 -> R 最内层
    for b_i in (0, 1):
        for g_i in (0, 1):
            for r_i in (0, 1):
                r_out = min(1.0, r_i * 0.85 + 0.28)
                g_out = min(1.0, g_i * 0.80 + 0.14)
                b_out = max(0.0, b_i * 0.45)
                lines.append(f"{r_out:.6f} {g_out:.6f} {b_out:.6f}")
    out_cube.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_cube


def _build_synthetic_15s_pipeline(
    pdir: Path,
    ffmpeg_bin: str,
) -> Tuple[Path, Path, Path]:
    """用 FFmpeg 合成 15s 真实竖屏测试管线（含 3D LUT、居中字幕、包装花字、多段 EDL 与 48kHz 混音母带）。"""
    pdir.mkdir(parents=True, exist_ok=True)
    clip_a = pdir / "clip_a.mp4"
    clip_b = pdir / "clip_b.mp4"
    master_wav = pdir / "08_mixed_master.wav"
    lut_path = _write_warm_amber_cube_lut(pdir / "test_warm.cube")

    # 合成冷灰蓝底色（R=70, G=115, B=185）和偏青色素材，均采用 FFmpeg 9.0.2 原生滤镜（零 drawtext / 零 -vsync）
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=0x4673B9:s=1080x1920:r=30:d=8",
        "-vf", "drawbox=x=260:y=420:w=560:h=520:color=0x8AA6C8:t=fill",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(clip_a),
    ], check=True)
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=0x386688:s=1080x1920:r=30:d=8",
        "-vf", "drawbox=x=180:y=560:w=720:h=640:color=0x90B8C8:t=fill",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(clip_b),
    ], check=True)
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=15",
        "-ac", "2", "-ar", "48000",
        str(master_wav),
    ], check=True)

    write_json(pdir / "01_manifest.json", {
        "items": [
            {
                "normalized_mp4": str(clip_a),
                "role": "a_roll",
                "duration_sec": 8.0,
                "faces": [],
                "eye_anchor": {"cx": 0.5, "cy": 0.36},
            },
            {
                "normalized_mp4": str(clip_b),
                "role": "b_roll",
                "duration_sec": 8.0,
                "faces": [],
                "eye_anchor": {"cx": 0.5, "cy": 0.42},
            },
        ]
    })

    # 5 段总长 15.0s EDL：前 3 段覆盖 [0, 8.0s]（其中第 2 段带真实小窗 PIP，第 1 段带真实微推拉）
    write_json(pdir / "04_edl.json", {
        "step": "step4",
        "style_id": "style_14",
        "fps": 30,
        "canvas": {"width": 1080, "height": 1920},
        "total_duration_sec": 15.0,
        "total_frames": 450,
        "clip_count": 5,
        "clips": [
            {
                "clip_id": "c1",
                "track_role": "a_roll",
                "media_path": str(clip_a),
                "source_in_sec": 0.0,
                "source_out_sec": 2.5,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 2.5,
                "timeline_in_frame": 0,
                "timeline_out_frame": 75,
                "duration_sec": 2.5,
                "ken_burns": {"zoom_start": 1.0, "zoom_end": 1.08},
            },
            {
                "clip_id": "c2",
                "track_role": "b_roll",
                "is_code_broll": True,
                "media_path": str(clip_b),
                "source_in_sec": 0.0,
                "source_out_sec": 2.5,
                "timeline_in_sec": 2.5,
                "timeline_out_sec": 5.0,
                "timeline_in_frame": 75,
                "timeline_out_frame": 150,
                "duration_sec": 2.5,
                "pip_layout": {
                    "mode": "blur_bg_center_card_pip",
                    "border_hex": "#FFF589",
                    "face_anchor": None,
                },
            },
            {
                "clip_id": "c3",
                "track_role": "a_roll",
                "media_path": str(clip_a),
                "source_in_sec": 1.0,
                "source_out_sec": 4.0,
                "timeline_in_sec": 5.0,
                "timeline_out_sec": 8.0,
                "timeline_in_frame": 150,
                "timeline_out_frame": 240,
                "duration_sec": 3.0,
            },
            {
                "clip_id": "c4",
                "track_role": "b_roll",
                "is_code_broll": True,
                "media_path": str(clip_b),
                "source_in_sec": 1.0,
                "source_out_sec": 5.0,
                "timeline_in_sec": 8.0,
                "timeline_out_sec": 12.0,
                "timeline_in_frame": 240,
                "timeline_out_frame": 360,
                "duration_sec": 4.0,
            },
            {
                "clip_id": "c5",
                "track_role": "a_roll",
                "media_path": str(clip_a),
                "source_in_sec": 2.0,
                "source_out_sec": 5.0,
                "timeline_in_sec": 12.0,
                "timeline_out_sec": 15.0,
                "timeline_in_frame": 360,
                "timeline_out_frame": 450,
                "duration_sec": 3.0,
            },
        ],
    })

    # 居中字幕：第 2 句精确落在 5.6s 句尾（位于 6.0±0.8s 吸附窗内！）
    write_json(pdir / "05_subtitles.json", {
        "step": "step5",
        "template_id": "style_14",
        "entries": [
            {
                "id": "sub_01",
                "text": "先把真实画面摆出来。",
                "keywords": ["真实画面"],
                "start_sec": 0.2,
                "end_sec": 2.5,
                "final_bbox": {"x": 220, "y": 1260, "w": 640, "h": 96},
            },
            {
                "id": "sub_02",
                "text": "这一步千万别省掉。",
                "keywords": ["别省掉"],
                "start_sec": 2.6,
                "end_sec": 5.6,
                "final_bbox": {"x": 220, "y": 1260, "w": 640, "h": 96},
            },
            {
                "id": "sub_03",
                "text": "后面再展开完整细节。",
                "keywords": ["完整细节"],
                "start_sec": 5.8,
                "end_sec": 9.2,
                "final_bbox": {"x": 220, "y": 1260, "w": 640, "h": 96},
            },
            {
                "id": "sub_04",
                "text": "第四句测试中间段落。",
                "keywords": ["中间段落"],
                "start_sec": 9.4,
                "end_sec": 12.2,
                "final_bbox": {"x": 220, "y": 1260, "w": 640, "h": 96},
            },
            {
                "id": "sub_05",
                "text": "最后一句收尾总结。",
                "keywords": ["收尾总结"],
                "start_sec": 12.4,
                "end_sec": 14.8,
                "final_bbox": {"x": 220, "y": 1260, "w": 640, "h": 96},
            },
        ],
    })

    # 包装花字：开头巨字 + 全片顶栏 + 仅出现在片尾的收尾召唤卡（应被裁剪过滤）
    write_json(pdir / "06_packaging.json", {
        "step": "step6",
        "style_id": "style_14",
        "visual_elements": [
            {
                "id": "pkg_top",
                "kind": "persistent_top_bar",
                "text_or_asset": "开头真效果实测",
                "fg_hex": "#FFF589",
                "start_frame": 0,
                "end_frame": 450,
                "final_bbox": {"x": 240, "y": 164, "w": 600, "h": 64},
            },
            {
                "id": "pkg_open",
                "kind": "center_burst_title",
                "text_or_asset": "核心实测",
                "fg_hex": "#FFE28A",
                "accent_hex": "#FF2438",
                "stroke_hex": "#000000",
                "start_frame": 6,
                "end_frame": 66,
                "final_bbox": {"x": 220, "y": 540, "w": 640, "h": 150},
            },
            {
                "id": "pkg_end_cta",
                "kind": "end_card_cta",
                "text_or_asset": "点关注看下期",
                "fg_hex": "#FFF589",
                "start_frame": 360,
                "end_frame": 450,
                "final_bbox": {"x": 220, "y": 760, "w": 640, "h": 120},
            },
        ],
    })

    lut_esc = str(lut_path).replace("\\", "/").replace(":", "\\:")
    color_vf = f"eq=saturation=1.25:contrast=1.08,lut3d='{lut_esc}'"
    write_json(pdir / "07_color_plan.json", {
        "step": "step7",
        "lut_path": str(lut_path),
        "clip_plans": [
            {"clip_id": f"c{i}", "apply_color_grade": True, "vf_filter": color_vf}
            for i in range(1, 6)
        ],
    })

    write_json(pdir / "08_mix_metrics.json", {
        "step": "step8",
        "master_wav": str(master_wav),
        "duration_sec": 15.0,
    })

    return clip_a, clip_b, master_wav


def _extract_rgb_frame(ffmpeg_bin: str, video_path: Path, at_sec: float, size: Tuple[int, int] = (540, 960)) -> np.ndarray:
    """抽单帧并缩放到统一尺寸，返回 uint8 RGB 数组。"""
    w, h = size
    res = subprocess.run([
        ffmpeg_bin, "-v", "error",
        "-ss", f"{at_sec:.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", f"scale={w}:{h}:flags=bilinear",
        "-pix_fmt", "rgb24",
        "-f", "rawvideo",
        "-",
    ], check=True, stdout=subprocess.PIPE)
    arr = np.frombuffer(res.stdout, dtype=np.uint8)
    return arr.reshape((h, w, 3))


def _decode_audio_pcm_mono(ffmpeg_bin: str, media_path: Path, sr: int = 48000) -> np.ndarray:
    """解码成片音轨为 float32 单声道 [-1, 1] 波形，用于校验尾部淡出。"""
    res = subprocess.run([
        ffmpeg_bin, "-v", "error",
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", str(sr),
        "-f", "f32le", "-",
    ], check=True, stdout=subprocess.PIPE)
    return np.frombuffer(res.stdout, dtype=np.float32)


class TestUxIter2HookSample(unittest.TestCase):
    def test_duration_clamping_and_sentence_end_snapping(self) -> None:
        subs = [
            {"id": "s1", "text": "第一句开头。", "start_sec": 0.0, "end_sec": 2.4},
            {"id": "s2", "text": "先看一半，", "start_sec": 2.5, "end_sec": 5.75},
            {"id": "s3", "text": "再把这句说完。", "start_sec": 5.75, "end_sec": 6.45},
            {"id": "s4", "text": "隐藏字幕。", "start_sec": 5.8, "end_sec": 6.0, "suppressed": True},
            {"id": "s5", "text": "最后一句。", "start_sec": 6.6, "end_sec": 11.4},
        ]
        # 优先吸附句尾标点（6.45）而非更近的逗号（5.75）且忽略 suppressed
        dur, snapped = render_mp4._resolve_hook_sample_duration(6.0, 15.0, subs_entries=subs)
        self.assertTrue(snapped)
        self.assertAlmostEqual(dur, 6.45, places=3)

        # 无句尾标点时吸附 ±0.8s 内最近字幕结尾
        no_punct_subs = [
            {"id": "a", "text": "第一段", "start_sec": 0.0, "end_sec": 2.4},
            {"id": "b", "text": "第二段", "start_sec": 2.4, "end_sec": 5.5},
            {"id": "c", "text": "第三段", "start_sec": 5.5, "end_sec": 9.5},
        ]
        dur2, snapped2 = render_mp4._resolve_hook_sample_duration(6.0, 15.0, subs_entries=no_punct_subs)
        self.assertTrue(snapped2)
        self.assertAlmostEqual(dur2, 5.5, places=3)

        # 超出 ±0.8s 窗不硬吸附
        far_subs = [
            {"id": "a", "text": "很短。", "start_sec": 0.0, "end_sec": 4.2},
            {"id": "b", "text": "很长。", "start_sec": 4.3, "end_sec": 8.9},
        ]
        dur3, snapped3 = render_mp4._resolve_hook_sample_duration(6.0, 15.0, subs_entries=far_subs)
        self.assertFalse(snapped3)
        self.assertAlmostEqual(dur3, 6.0, places=3)

        # 夹紧下限 [3.0] 与上限 [12.0]
        dur_lo, _ = render_mp4._resolve_hook_sample_duration(1.0, 15.0, subs_entries=[])
        self.assertAlmostEqual(dur_lo, 3.0, places=3)
        dur_hi, _ = render_mp4._resolve_hook_sample_duration(25.0, 30.0, subs_entries=[])
        self.assertAlmostEqual(dur_hi, 12.0, places=3)

        # 不超过片长
        dur_short, snapped_short = render_mp4._resolve_hook_sample_duration(6.0, 4.4, subs_entries=subs)
        self.assertFalse(snapped_short)
        self.assertAlmostEqual(dur_short, 4.4, places=3)

        # 显式关闭吸附
        dur_nosnap, snapped_no = render_mp4._resolve_hook_sample_duration(
            6.0, 15.0, subs_entries=subs, snap_to_sentence_end=False,
        )
        self.assertFalse(snapped_no)
        self.assertAlmostEqual(dur_nosnap, 6.0, places=3)

        # 字幕为空时回退 audio_sentences
        dur_ae, snapped_ae = render_mp4._resolve_hook_sample_duration(
            6.0, 15.0, subs_entries=[], audio_sentences=[{"end_sec": 5.65, "text": "完整一句！"}],
        )
        self.assertTrue(snapped_ae)
        self.assertAlmostEqual(dur_ae, 5.65, places=3)

        # 非法总时长抛 ValueError
        with self.assertRaises(ValueError):
            render_mp4._resolve_hook_sample_duration(6.0, 0.0)

    def test_timeline_clipping_edl_subtitles_and_packaging(self) -> None:
        edl = {
            "fps": 30,
            "total_duration_sec": 15.0,
            "clips": [
                {"clip_id": "c1", "media_path": "a.mp4", "source_in_sec": 0.0, "source_out_sec": 2.5,
                 "timeline_in_sec": 0.0, "timeline_out_sec": 2.5, "timeline_in_frame": 0, "timeline_out_frame": 75, "duration_sec": 2.5},
                {"clip_id": "c2", "media_path": "b.mp4", "source_in_sec": 0.0, "source_out_sec": 6.0, "speed": 2.0,
                 "timeline_in_sec": 2.5, "timeline_out_sec": 5.5, "timeline_in_frame": 75, "timeline_out_frame": 165, "duration_sec": 3.0},
                {"clip_id": "c3", "media_path": "a.mp4", "source_in_sec": 1.0, "source_out_sec": 5.0,
                 "timeline_in_sec": 5.5, "timeline_out_sec": 9.5, "timeline_in_frame": 165, "timeline_out_frame": 285, "duration_sec": 4.0},
                {"clip_id": "c4", "media_path": "b.mp4", "source_in_sec": 0.0, "source_out_sec": 5.5,
                 "timeline_in_sec": 9.5, "timeline_out_sec": 15.0, "timeline_in_frame": 285, "timeline_out_frame": 450, "duration_sec": 5.5},
            ],
        }
        clipped, trunc = render_mp4._clip_edl_to_duration(edl, 6.5, fps=30)
        self.assertEqual([c["clip_id"] for c in clipped["clips"]], ["c1", "c2", "c3"])
        self.assertEqual(trunc, {2})
        self.assertAlmostEqual(clipped["clips"][2]["timeline_out_sec"], 6.5, places=3)
        self.assertEqual(clipped["clips"][2]["timeline_out_frame"], 195)
        self.assertAlmostEqual(clipped["clips"][2]["duration_sec"], 1.0, places=3)
        self.assertAlmostEqual(clipped["clips"][2]["source_out_sec"], 2.0, places=3)
        self.assertEqual(clipped["total_frames"], 195)

        subs = {
            "entries": [
                {"id": "s1", "text": "前句", "start_sec": 0.0, "end_sec": 2.5},
                {"id": "s2", "text": "隐藏", "start_sec": 2.5, "end_sec": 5.0, "suppressed": True},
                {"id": "s3", "text": "跨界句", "start_sec": 5.0, "end_sec": 7.5},
                {"id": "s4", "text": "边界外", "start_sec": 6.49, "end_sec": 9.0},
            ]
        }
        c_subs = render_mp4._clip_subtitles_to_duration(subs, 6.5)
        self.assertEqual([e["id"] for e in c_subs["entries"]], ["s1", "s3"])
        self.assertAlmostEqual(c_subs["entries"][1]["end_sec"], 6.5, places=3)

        pkg = {
            "visual_elements": [
                {"id": "top", "kind": "persistent_top_bar", "start_frame": 0, "end_frame": 450},
                {"id": "late", "kind": "end_card_cta", "start_frame": 360, "end_frame": 450},
            ],
            "kinetic_stage": {
                "enabled": True,
                "items": [
                    {"id": "k1", "start_sec": 0.5, "end_sec": 2.0},
                    {"id": "k2", "start_sec": 8.0, "end_sec": 10.0},
                ],
            },
        }
        c_pkg = render_mp4._clip_packaging_to_duration(pkg, 6.5, fps=30)
        self.assertEqual([e["id"] for e in c_pkg["visual_elements"]], ["top"])
        self.assertEqual(c_pkg["visual_elements"][0]["end_frame"], 195)
        self.assertEqual([k["id"] for k in c_pkg["kinetic_stage"]["items"]], ["k1"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/ffprobe required")
    def test_render_hook_sample_e2e_wysiwyg_vs_preview_and_cache_isolation(self) -> None:
        ffmpeg_bin = find_bin("ffmpeg")
        self.assertIsNotNone(ffmpeg_bin)

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "proj_hook_e2e"
            _build_synthetic_15s_pipeline(pdir, str(ffmpeg_bin))

            # 捕获实际执行的 FFmpeg 命令，确认零 FFmpeg 9.0.2 禁用参数
            executed_cmds: List[List[str]] = []
            orig_run_cmd = render_mp4.run_cmd

            def _spy_run_cmd(cmd, *args, **kwargs):
                executed_cmds.append([str(x) for x in cmd])
                return orig_run_cmd(cmd, *args, **kwargs)

            with patch.object(render_mp4, "run_cmd", side_effect=_spy_run_cmd):
                meta = render_mp4.render_hook_sample(pdir, duration_sec=6.0)

            # 1) 结构化元数据与 09_hook_sample.json 完整校验
            self.assertTrue(meta["ok"])
            self.assertTrue(meta["full_effects_enabled"])
            self.assertEqual(meta["stripped_effects"], [])
            self.assertTrue(meta["snapped_to_sentence_end"])
            self.assertAlmostEqual(meta["effective_target_sec"], 5.6, delta=0.05)
            self.assertEqual(meta["clips_rendered"], 3)
            self.assertEqual(meta["subtitle_count"], 2)
            self.assertEqual(meta["resolution"], "1080x1920")

            sample_mp4 = Path(meta["output_mp4"])
            self.assertEqual(sample_mp4, pdir / "09_hook_sample.mp4")
            self.assertTrue(sample_mp4.is_file() and sample_mp4.stat().st_size > 10000)

            meta_json = pdir / "09_hook_sample.json"
            self.assertTrue(meta_json.is_file())
            self.assertEqual(read_json(meta_json)["output_mp4"], str(sample_mp4))
            self.assertTrue(read_json(meta_json)["full_effects_enabled"])
            self.assertEqual(read_json(meta_json)["stripped_effects"], [])

            # 2) ffprobe 真实验证：1080x1920、含音视频流、时长落在 [3.5, 8.0] 且精准截短至 ~5.6s
            probe = ffprobe_media(sample_mp4)
            streams = probe.get("streams") or []
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
            self.assertIsNotNone(v_stream, "微试样缺少视频流")
            self.assertIsNotNone(a_stream, "微试样缺少音频流")
            self.assertEqual((int(v_stream["width"]), int(v_stream["height"])), (1080, 1920))
            actual_dur = media_duration_sec(probe)
            self.assertGreaterEqual(actual_dur, 3.5)
            self.assertLessEqual(actual_dur, 8.0)
            self.assertAlmostEqual(actual_dur, 5.6, delta=0.18)

            # 3) 尾部 120ms 音频平滑淡出验证：中段响度高，末 15ms 显著衰减防爆音
            pcm = _decode_audio_pcm_mono(str(ffmpeg_bin), sample_mp4, sr=48000)
            self.assertGreater(len(pcm), 48000 * 4)
            mid_rms = float(np.sqrt(np.mean(pcm[48000 : 48000 * 2] ** 2)))
            tail_rms = float(np.sqrt(np.mean(pcm[-int(48000 * 0.015) :] ** 2)))
            self.assertGreater(mid_rms, 0.02)
            self.assertLess(tail_rms, mid_rms * 0.35, f"音频尾部未平滑淡出: mid={mid_rms:.4f}, tail={tail_rms:.4f}")

            # 4) 捕获到的所有真实 FFmpeg 命令严禁出现禁用项
            for cmd in executed_cmds:
                joined = " ".join(cmd)
                self.assertNotIn("drawtext", joined)
                self.assertNotIn("-vsync", cmd)
                self.assertNotIn("-filter_complex_script", cmd)

            # 5) 缓存隔离与段级缓存共享验证
            self.assertFalse((pdir / "_render_final" / "base_video.mp4").exists(), "不得污染全片 base_video.mp4")
            self.assertTrue((pdir / "_render_final" / "_hook_sample" / "base_sample.mp4").is_file())
            self.assertTrue((pdir / "_render_final" / "seg_000_f.mp4").is_file(), "未截断段应共享到 _render_final")
            self.assertTrue((pdir / "_render_final" / "seg_001_f.mp4").is_file(), "未截断段应共享到 _render_final")
            self.assertFalse((pdir / "_render_final" / "seg_002_f.mp4").exists(), "截断末段严禁污染 _render_final")
            self.assertTrue((pdir / "_render_final" / "_hook_sample" / "seg_002_f.mp4").is_file())
            self.assertFalse((pdir / "render_profile.json").exists(), "不得覆写全片 render_profile.json")
            self.assertFalse((pdir / "08_delivery_loudness.json").exists(), "不得覆写全片 08_delivery_loudness.json")

            # 二次运行命中微试样底轨缓存
            meta_warm = render_mp4.render_hook_sample(pdir, duration_sec=6.0)
            self.assertTrue(meta_warm["ok"])
            sample_prof = read_json(pdir / "_render_final" / "_hook_sample" / "render_profile.json")
            self.assertTrue(sample_prof["base_cache_hit"])

            # 双向缓存复用与零污染：全片底轨复用微试样前 2 段，随后换窗微试样不污染全片缓存
            full_edl = read_json(pdir / "04_edl.json")
            full_cp = read_json(pdir / "07_color_plan.json")
            full_mf = read_json(pdir / "01_manifest.json")
            master_wav = pdir / "08_mixed_master.wav"
            full_base = render_mp4.build_base_video_track(
                pdir, full_edl, full_cp, master_wav, manifest=full_mf, preview=False,
            )
            full_prof = read_json(pdir / "render_profile.json")
            self.assertGreaterEqual(full_prof["segments_reused"], 2, "全片渲染应直接复用微试样已产出的未截断段级缓存")
            full_base_sha = render_mp4.sha256_file(full_base)
            full_seg2_sha = render_mp4.sha256_file(pdir / "_render_final" / "seg_002_f.mp4")

            custom_7s = pdir / "09_hook_sample_7s.mp4"
            meta_re = render_mp4.render_hook_sample(
                pdir, output_path=custom_7s, duration_sec=7.0, snap_to_sentence_end=False,
            )
            self.assertTrue(meta_re["ok"])
            self.assertEqual(Path(meta_re["output_mp4"]), custom_7s)
            self.assertTrue(custom_7s.is_file())
            self.assertAlmostEqual(meta_re["effective_target_sec"], 7.0, delta=0.05)
            self.assertEqual(render_mp4.sha256_file(full_base), full_base_sha, "微试样严禁污染全片 base_video.mp4")
            self.assertEqual(
                render_mp4.sha256_file(pdir / "_render_final" / "seg_002_f.mp4"),
                full_seg2_sha,
                "微试样严禁覆盖全片 seg_002_f.mp4",
            )
            sample_prof_re = read_json(pdir / "_render_final" / "_hook_sample" / "render_profile.json")
            self.assertGreaterEqual(sample_prof_re["segments_reused"], 2, "换窗微试样应复用全片未截断段级缓存")

            # 6) 与 preview=True 假粗剪逐像素实测对比（证明 3D LUT + PIP 真生效，绝非光板假粗剪！）
            prev_mp4 = render_mp4.render_mp4(pdir, preview=True, max_duration_sec=5.6)
            self.assertTrue(prev_mp4.is_file())
            prev_probe = ffprobe_media(prev_mp4)
            prev_v = next(s for s in prev_probe["streams"] if s.get("codec_type") == "video")
            self.assertEqual((int(prev_v["width"]), int(prev_v["height"])), (540, 960))

            # t=1.2s：对比 3D LUT 暖琥珀调色 vs 假粗剪冷蓝原色
            fr_real_lut = _extract_rgb_frame(str(ffmpeg_bin), sample_mp4, at_sec=1.2).astype(np.float32)
            fr_prev_raw = _extract_rgb_frame(str(ffmpeg_bin), prev_mp4, at_sec=1.2).astype(np.float32)
            mean_abs_diff_lut = float(np.mean(np.abs(fr_real_lut - fr_prev_raw)))
            self.assertGreater(mean_abs_diff_lut, 20.0, f"微试样与假粗剪像素差异过小（LUT 未生效）: {mean_abs_diff_lut:.2f}")

            # 检查色偏方向：冷蓝原素材 R < B；叠加暖琥珀 LUT 后 R > B
            real_r_minus_b = float(np.mean(fr_real_lut[260:420, 60:480, 0] - fr_real_lut[260:420, 60:480, 2]))
            prev_r_minus_b = float(np.mean(fr_prev_raw[260:420, 60:480, 0] - fr_prev_raw[260:420, 60:480, 2]))
            self.assertGreater(real_r_minus_b - prev_r_minus_b, 40.0,
                               f"暖琥珀 3D LUT 色偏未体现: real(R-B)={real_r_minus_b:.1f}, prev(R-B)={prev_r_minus_b:.1f}")

            # t=3.5s：对比真实小窗 PIP + LUT vs 假粗剪无 PIP 光板
            fr_real_pip = _extract_rgb_frame(str(ffmpeg_bin), sample_mp4, at_sec=3.5).astype(np.float32)
            fr_prev_pip = _extract_rgb_frame(str(ffmpeg_bin), prev_mp4, at_sec=3.5).astype(np.float32)
            mean_abs_diff_pip = float(np.mean(np.abs(fr_real_pip - fr_prev_pip)))
            self.assertGreater(mean_abs_diff_pip, 20.0, f"PIP 镜头微试样与假粗剪像素差异过小: {mean_abs_diff_pip:.2f}")

    def test_legacy_render_mp4_path_and_cli_flags(self) -> None:
        self.assertIs(render_mp4.render_video, render_mp4.render_mp4)

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "proj_legacy"
            pdir.mkdir(parents=True, exist_ok=True)
            v = pdir / "a.mp4"
            w = pdir / "08_mixed_master.wav"
            v.write_bytes(b"0" * 64)
            w.write_bytes(b"0" * 64)
            write_json(pdir / "01_manifest.json", {"items": [{"normalized_mp4": str(v), "role": "a_roll", "duration_sec": 3.0}]})
            write_json(pdir / "04_edl.json", {
                "style_id": "style_14", "fps": 30, "total_duration_sec": 3.0,
                "clips": [{"clip_id": "c1", "media_path": str(v), "timeline_in_sec": 0.0, "timeline_out_sec": 3.0, "duration_sec": 3.0}],
            })
            write_json(pdir / "05_subtitles.json", {"template_id": "style_14", "entries": []})
            write_json(pdir / "06_packaging.json", {"style_id": "style_14", "visual_elements": []})
            write_json(pdir / "07_color_plan.json", {"clip_plans": []})

            seen_base_kwargs: Dict[str, Any] = {}

            def _fake_base(_pdir, _edl, _cp, _wav, **kw):
                seen_base_kwargs.update(kw)
                out_b = pdir / "_render_final" / "base_video.mp4"
                out_b.parent.mkdir(parents=True, exist_ok=True)
                out_b.write_bytes(b"0" * 64)
                return out_b

            with (
                patch.object(render_mp4, "find_bin", return_value="ffmpeg"),
                patch.object(render_mp4, "_resolve_master_wav", return_value=(w, {})),
                patch.object(render_mp4, "get_wav_duration_sec", return_value=3.0),
                patch.object(render_mp4, "build_base_video_track", side_effect=_fake_base),
                patch.object(render_mp4, "run_cmd", side_effect=lambda cmd, **_kw: Path(cmd[-1]).write_bytes(b"0" * 64)),
                patch.object(render_mp4, "_enforce_delivery_true_peak", side_effect=lambda _ff, p, **_kw: p),
            ):
                out = render_mp4.render_mp4(pdir, preview=False)
            self.assertEqual(out, pdir / "output_final.mp4")
            self.assertNotIn("max_duration_sec", seen_base_kwargs)
            self.assertNotIn("work_dir_override", seen_base_kwargs)

            # CLI --hook-sample 与 --max-duration-sec 参数路由验证
            with (
                patch.object(render_mp4, "maybe_reexec_in_venv"),
                patch.object(render_mp4, "render_hook_sample", return_value={
                    "output_mp4": str(pdir / "09_hook_sample.mp4"),
                    "duration_sec": 5.6, "clips_rendered": 2, "subtitle_count": 2,
                    "snapped_to_sentence_end": True,
                }) as mock_hs,
                patch.object(sys, "argv", ["render_mp4.py", "--pipeline-dir", str(pdir), "--hook-sample", "--duration-sec", "5.8"]),
            ):
                render_mp4.main()
            mock_hs.assert_called_once_with(pdir, output_path=None, duration_sec=5.8)

            with (
                patch.object(render_mp4, "maybe_reexec_in_venv"),
                patch.object(render_mp4, "render_mp4", return_value=pdir / "09_hook_sample.mp4") as mock_rm,
                patch.object(sys, "argv", ["render_mp4.py", "--pipeline-dir", str(pdir), "--max-duration-sec", "6.0"]),
            ):
                render_mp4.main()
            mock_rm.assert_called_once_with(pdir, preview=False, max_duration_sec=6.0, output_path=None)

    def test_redlines_zero_privacy_zero_banned_ffmpeg_zero_pytorch(self) -> None:
        rmp4_path = SCRIPTS / "render_mp4.py"
        this_test = Path(__file__).resolve()
        privacy_prefix = "/" + "Users/"
        banned_torch = {"torch", "torchvision", "torchaudio"}

        for p in (rmp4_path, this_test):
            src = p.read_text(encoding="utf-8")
            self.assertNotIn(privacy_prefix, src, f"{p.name} 严禁包含个人家目录绝对路径")
            tree = ast.parse(src, filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, banned_torch, f"{p.name} 严禁引入重依赖 {top}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, banned_torch, f"{p.name} 严禁引入重依赖 {top}")

        rmp4_src = rmp4_path.read_text(encoding="utf-8")
        self.assertNotIn("drawtext", rmp4_src)
        self.assertNotIn('"-vsync"', rmp4_src)

        # 新增微试样核心实现段中严禁包含 -filter_complex_script
        hook_idx = rmp4_src.find("HOOK_SAMPLE_MIN_SEC")
        hook_end = rmp4_src.find("def _enforce_delivery_true_peak")
        self.assertGreater(hook_idx, 0)
        self.assertGreater(hook_end, hook_idx)
        hook_slice = rmp4_src[hook_idx:hook_end]
        self.assertNotIn("filter_complex_script", hook_slice)
        self.assertNotIn("drawtext", hook_slice)
        self.assertNotIn("-vsync", hook_slice)


if __name__ == "__main__":
    unittest.main()
