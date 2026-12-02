#!/usr/bin/env python3
"""Wave 2 (W2.2) 回归测试：
1. `tag_frames.py` 子时间段结构化标引：
   - 物理切镜切分与超长单镜动态细分 + 每段动作峰值帧 `peak_sec` 定位；
   - 基于 Wave 0 `vision_backend.detect_faces()` 的子段人脸/唇动方差/张嘴判定；
   - 纯 NumPy 现场声质量分类（清脆动作声 vs 静音 / 低频轰鸣 / 干扰人声）；
   - 大模型任务包、拼版图（`clip01-seg02` 编号）、`--apply` 合并（新子段格式 & 旧格式向后兼容）
     及 `00_visual_index.json` 完整 `subsegments` 落盘 + 与 `step4._hydrate_vision_semantics` 联动；
   - 保留 `--engine local` 拒用门禁与 `--engine vlm` 未配置拒绝降级门禁。
2. `benchmark_teardown.py` 实时爆款原片拆解器：
   - 物理镜头切分（镜数 / P10 / P50 / P90 / 前 3 秒切镜 / 节奏弧线）；
   - 音频节奏、呼吸气口/声学留白与 BGM 起落时机推测；
   - 前 3 秒三轨结构诊断（`vision_backend.run_ocr()`：三轨错位互补 vs 图文复读）；
   - 每 5 秒信息增量节点分布与多片聚合参照包络 `reference_envelope`；
   - Clean-Room 防抄袭门禁（高重合 FAIL / 跨片拼凑洗稿 FAIL / 0.15 临界拦截 / 原创 PASS / 输出零原片逐字台词泄漏）；
   - 合成多镜头视频端到端拆解 + 若存在 `test_output/benchmark_corpus/` 真实样本自动实跑验证。
3. 仓库红线守卫：零 CLIP / SigLIP / PyTorch 导入、零个人家目录绝对路径、零私有草稿字面量、零 FFmpeg 9.0.2 禁用滤镜。
"""

from __future__ import annotations

import ast
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import benchmark_teardown as BT  # noqa: E402
import common  # noqa: E402
import step4_build_edl as S4  # noqa: E402
import tag_frames as TF  # noqa: E402
import vision_agent as VA  # noqa: E402


def _write_mono_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(samples * 32767.0, -32768.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_crisp_action_audio(duration_sec: float = 2.0, sr: int = 16000, seed: int = 42) -> np.ndarray:
    """合成清脆高频动作环境声（2.2–7.0kHz 宽频高频突发，模拟切菜/煎烤滋啦声）。"""
    rng = np.random.default_rng(seed)
    n = int(round(duration_sec * sr))
    white = rng.standard_normal(n).astype(np.float64)
    spec = np.fft.rfft(white)
    freqs = np.fft.rfftfreq(n, d=1.0 / float(sr))
    mask = (freqs >= 2200.0) & (freqs <= 7000.0)
    spec[~mask] = 0.0
    hi = np.fft.irfft(spec, n=n)
    hi = hi / max(1e-6, float(np.std(hi)))

    t = np.arange(n, dtype=np.float64) / float(sr)
    env = np.full(n, 0.025, dtype=np.float64)
    for hit_t in np.arange(0.20, duration_sec - 0.10, 0.35):
        dt = t - hit_t
        pulse = np.where((dt >= 0.0) & (dt < 0.14), np.exp(-dt / 0.032), 0.0)
        env += 0.24 * pulse
    return np.clip(hi * env, -0.85, 0.85).astype(np.float32)


def _make_synthetic_multishot_mp4(
    ffmpeg: str,
    out_mp4: Path,
    segments: list[tuple[str, float]],
    audio_samples: np.ndarray,
    sr: int = 16000,
) -> Path:
    """用 FFmpeg 9.0.2 兼容基础滤镜合成多镜头带音轨 MP4（严禁 drawtext / -vsync）。"""
    wav_p = out_mp4.with_suffix(".wav")
    _write_mono_wav(wav_p, audio_samples, sr=sr)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    for hex_c, dur_s in segments:
        cmd.extend(["-f", "lavfi", "-i", f"color=c={hex_c}:s=160x284:r=24:d={dur_s:.2f}"])
    cmd.extend(["-i", str(wav_p)])
    n_seg = len(segments)
    in_labels = "".join(f"[{i}:v]" for i in range(n_seg))
    cmd.extend([
        "-filter_complex", f"{in_labels}concat=n={n_seg}:v=1:a=0[v]",
        "-map", "[v]", "-map", f"{n_seg}:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", "-shortest",
        str(out_mp4),
    ])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    wav_p.unlink(missing_ok=True)
    if res.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"合成测试 MP4 失败: {res.stderr[-400:]}")
    return out_mp4


class TestW2TagFramesSubsegments(unittest.TestCase):
    """验证 tag_frames.py 物理切镜、动作峰值、人脸唇动、现场声标引、--apply 合并及向后兼容。"""

    def test_segment_clip_subsegments_detects_cuts_and_action_peaks_and_long_subsplit(self) -> None:
        # 1) 36 帧 @ 4fps = 9.0s，含 3.0s 与 6.0s 两处物理硬切，且各段内有明显动作位移峰值
        fps_s = 4.0
        frames = []
        for fi in range(36):
            if fi < 12:
                # 镜头 1 (0.0-3.0s)：暗底 L=30，在 fi=5..7 (1.25-1.75s) 快速移动亮块
                img = np.full((64, 48), 30, dtype=np.uint8)
                x0 = 4 + (fi - 5) * 10 if 5 <= fi <= 7 else (4 if fi < 5 else 34)
                img[20:38, x0 : min(46, x0 + 10)] = 215
            elif fi < 24:
                # 镜头 2 (3.0-6.0s)：亮底 L=220，在 fi=17..19 (4.25-4.75s) 移动暗块
                img = np.full((64, 48), 220, dtype=np.uint8)
                y0 = 8 + (fi - 17) * 14 if 17 <= fi <= 19 else (8 if fi < 17 else 44)
                img[y0 : min(62, y0 + 14), 14:34] = 25
            else:
                # 镜头 3 (6.0-9.0s)：中暗棋盘格纹理，在 fi=30 处局部闪烁变化
                yy, xx = np.indices((64, 48))
                img = ((((xx // 8) + (yy // 8)) % 2) * 70 + 25).astype(np.uint8)
                if fi == 30:
                    img[20:44, 14:34] = 200
            frames.append(img)

        res = TF.segment_clip_subsegments(
            precomputed_frames=frames,
            clip_index=1,
            sample_fps=fps_s,
            min_subseg_sec=1.2,
            max_subseg_sec=6.0,
        )
        self.assertEqual(len(res["scene_cuts_sec"]), 2, res)
        self.assertTrue(any(abs(t - 3.0) <= 0.35 for t in res["scene_cuts_sec"]), res["scene_cuts_sec"])
        self.assertTrue(any(abs(t - 6.0) <= 0.35 for t in res["scene_cuts_sec"]), res["scene_cuts_sec"])
        subs = res["subsegments"]
        self.assertEqual(len(subs), 3, subs)
        self.assertEqual([s["seg_id"] for s in subs], ["clip01-seg01", "clip01-seg02", "clip01-seg03"])
        # 动作峰值应落在每段内部动作发生时刻，而非硬切边界
        self.assertTrue(1.0 <= subs[0]["peak_sec"] <= 2.25, subs[0])
        self.assertTrue(4.0 <= subs[1]["peak_sec"] <= 5.25, subs[1])
        self.assertTrue(6.5 <= subs[2]["peak_sec"] <= 8.5, subs[2])
        for s in subs:
            self.assertLessEqual(s["start_sec"], s["peak_sec"])
            self.assertLessEqual(s["peak_sec"], s["end_sec"])

        # 2) 超长单镜（12.0s 无硬切）应按 max_subseg_sec=4.5 自动细分
        long_frames = [np.full((48, 36), 110, dtype=np.uint8) for _ in range(48)]
        for fi in (8, 24, 40):
            long_frames[fi][10:30, 8:26] = 190
        res_long = TF.segment_clip_subsegments(
            precomputed_frames=long_frames,
            clip_index=2,
            sample_fps=4.0,
            min_subseg_sec=1.2,
            max_subseg_sec=4.5,
        )
        self.assertEqual(res_long["scene_cuts_sec"], [])
        self.assertGreaterEqual(len(res_long["subsegments"]), 3, res_long)
        self.assertTrue(all(s["split_reason"] == "duration_subsplit" for s in res_long["subsegments"]))
        self.assertTrue(res_long["subsegments"][0]["seg_id"].startswith("clip02-seg"))

    def test_analyze_subsegment_faces_via_vision_backend(self) -> None:
        dummy_frames = [np.zeros((64, 64, 3), dtype=np.uint8) for _ in range(4)]

        talking_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.40, "h": 0.42}, "mouth_open_ratio": m}]}
                for m in (0.04, 0.26, 0.05, 0.30)
            ],
        }
        with mock.patch("vision_backend.detect_faces", return_value=talking_det):
            f_talk = TF.analyze_subsegment_faces(dummy_frames)
        self.assertTrue(f_talk["has_face"])
        self.assertGreater(f_talk["face_max_ratio"], 0.15)
        self.assertGreater(f_talk["mouth_open_var"], 0.002)
        self.assertTrue(f_talk["talking_face_detected"], f_talk)

        quiet_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.36, "h": 0.40}, "mouth_open_ratio": m}]}
                for m in (0.02, 0.024, 0.021, 0.023)
            ],
        }
        with mock.patch("vision_backend.detect_faces", return_value=quiet_det):
            f_quiet = TF.analyze_subsegment_faces(dummy_frames)
        self.assertTrue(f_quiet["has_face"])
        self.assertFalse(f_quiet["talking_face_detected"], f_quiet)

        no_face_det = {"ok": True, "backend": "mock_vb", "frames": [{"faces": []} for _ in range(4)]}
        with mock.patch("vision_backend.detect_faces", return_value=no_face_det):
            f_none = TF.analyze_subsegment_faces(dummy_frames)
        self.assertFalse(f_none["has_face"])
        self.assertEqual(f_none["face_max_ratio"], 0.0)
        self.assertFalse(f_none["talking_face_detected"])

    def test_analyze_nat_sound_distinguishes_crisp_action_vs_silence_rumble_and_speech(self) -> None:
        sr = 16000
        dur = 2.0
        n = int(sr * dur)
        t = np.arange(n, dtype=np.float64) / float(sr)

        # 1) 清脆切菜/煎烤动作环境声 -> usable=True
        crisp = _make_crisp_action_audio(dur, sr, seed=7)
        r_crisp = TF.analyze_nat_sound_signal(crisp, sr=sr)
        self.assertTrue(r_crisp["has_usable_nat_sound"], r_crisp)
        self.assertEqual(r_crisp["sound_class"], "crisp_action_nat_sound")

        # 2) 静音 / 极微弱底噪 -> usable=False
        rng = np.random.default_rng(1)
        silent = (0.0004 * rng.standard_normal(n)).astype(np.float32)
        r_sil = TF.analyze_nat_sound_signal(silent, sr=sr)
        self.assertFalse(r_sil["has_usable_nat_sound"], r_sil)
        self.assertEqual(r_sil["sound_class"], "silent_or_weak")

        # 3) 低频轰鸣底噪 (55Hz + 85Hz) -> usable=False
        rumble = (0.16 * np.sin(2.0 * math.pi * 55.0 * t) + 0.14 * np.sin(2.0 * math.pi * 85.0 * t)).astype(np.float32)
        r_rumble = TF.analyze_nat_sound_signal(rumble, sr=sr)
        self.assertFalse(r_rumble["has_usable_nat_sound"], r_rumble)
        self.assertEqual(r_rumble["sound_class"], "low_freq_rumble")

        # 4) 干扰持续人声（180Hz 基频 + 2..6 次语音谐波，4Hz 音节调制）-> usable=False
        env_sp = 0.55 + 0.45 * np.sin(2.0 * math.pi * 4.0 * t)
        speech = (
            (
                0.22 * np.sin(2.0 * math.pi * 180.0 * t)
                + 0.35 * np.sin(2.0 * math.pi * 360.0 * t)
                + 0.30 * np.sin(2.0 * math.pi * 540.0 * t)
                + 0.20 * np.sin(2.0 * math.pi * 720.0 * t)
                + 0.12 * np.sin(2.0 * math.pi * 1080.0 * t)
            )
            * env_sp
            * 0.35
        ).astype(np.float32)
        r_speech = TF.analyze_nat_sound_signal(speech, sr=sr)
        self.assertFalse(r_speech["has_usable_nat_sound"], r_speech)
        self.assertEqual(r_speech["sound_class"], "speech_interference")

    def test_tasks_grids_apply_merge_subsegments_and_backward_compat_and_step4_hydration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "vision"
            out_dir.mkdir(parents=True)
            f1 = out_dir / "frames" / "clip01-seg01_peak.jpg"
            f2 = out_dir / "frames" / "clip01-seg02_peak.jpg"
            f3 = out_dir / "frames" / "clip02-seg01_peak.jpg"
            f1.parent.mkdir(parents=True)
            for fp, col in ((f1, (180, 70, 40)), (f2, (40, 120, 180)), (f3, (70, 150, 90))):
                Image.new("RGB", (160, 240), col).save(fp, quality=85)

            clips_raw = [
                {
                    "clip_id": "clip01",
                    "file": "kitchen_cook.mp4",
                    "path": str(out_dir / "kitchen_cook.mp4"),
                    "duration_sec": 6.0,
                    "frames": 2,
                    "frame_paths": [
                        {"path": str(f1), "t": 1.4, "seg_id": "clip01-seg01", "label": "clip01-seg01"},
                        {"path": str(f2), "t": 4.6, "seg_id": "clip01-seg02", "label": "clip01-seg02"},
                    ],
                    "subsegments": [
                        {
                            "seg_id": "clip01-seg01", "start_sec": 0.0, "end_sec": 3.0, "peak_sec": 1.4,
                            "peak_motion_energy": 0.12, "frame_path": str(f1),
                            "has_face": False, "face_max_ratio": 0.0, "mouth_open_ratio": 0.0,
                            "mouth_open_var": 0.0, "talking_face_detected": False, "has_usable_nat_sound": True,
                        },
                        {
                            "seg_id": "clip01-seg02", "start_sec": 3.0, "end_sec": 6.0, "peak_sec": 4.6,
                            "peak_motion_energy": 0.21, "frame_path": str(f2),
                            "has_face": True, "face_max_ratio": 0.16, "mouth_open_ratio": 0.22,
                            "mouth_open_var": 0.0085, "talking_face_detected": True, "has_usable_nat_sound": False,
                        },
                    ],
                },
                {
                    "clip_id": "clip02",
                    "file": "legacy_clip.mp4",
                    "path": str(out_dir / "legacy_clip.mp4"),
                    "duration_sec": 4.0,
                    "frames": 1,
                    "frame_paths": [{"path": str(f3), "t": 2.0, "seg_id": "clip02-seg01", "label": "clip02-seg01"}],
                    "subsegments": [
                        {
                            "seg_id": "clip02-seg01", "start_sec": 0.0, "end_sec": 4.0, "peak_sec": 2.0,
                            "peak_motion_energy": 0.09, "frame_path": str(f3),
                            "has_face": False, "face_max_ratio": 0.0, "mouth_open_ratio": 0.0,
                            "mouth_open_var": 0.0, "talking_face_detected": False, "has_usable_nat_sound": True,
                        }
                    ],
                },
            ]

            # 1) 写任务包与拼版图
            tasks_p = TF.write_subsegment_tasks(out_dir, clips_raw)
            tasks_doc = json.loads(tasks_p.read_text(encoding="utf-8"))
            self.assertEqual(tasks_doc["clips"][0]["subsegments"][1]["seg_id"], "clip01-seg02")
            grids = TF.build_grids(clips_raw, out_dir, cell_w=160)
            self.assertEqual(len(grids), 1)
            self.assertEqual([c["label"] for c in grids[0]["cells"]], ["clip01-seg01", "clip01-seg02", "clip02-seg01"])

            # 写初始 semantics 供 --apply 合并
            common.write_json(out_dir / VA.SEMANTICS_NAME, {
                "step": "frame_semantics",
                "engine": "agent_pending",
                "clips": [{k: v for k, v in r.items() if k != "frame_paths"} for r in clips_raw],
            })

            # 2) 混合输入：clip01 走新子段结构化标签，clip02 走老格式顶层 summary/tags
            labels_payload = {
                "clips": [
                    {
                        "file": "kitchen_cook.mp4",
                        "subsegments": [
                            {
                                "seg_id": "clip01-seg01",
                                "subject": "炭火烤架与羊排",
                                "action": "刷油翻烤冒烟",
                                "scene_type": "closeup",
                                "description": "炭火烤架上现烤羊排刷油冒烟",
                                "tags": ["炭火", "羊排", "后厨"],
                            },
                            {
                                "seg_id": "clip01-seg02",
                                "subject": "主厨正面出镜",
                                "action": "对着镜头说话讲解",
                                "scene_type": "medium",
                                "description": "主厨面对镜头介绍腌制工艺",
                                "tags": ["主厨", "讲解"],
                            },
                        ],
                    },
                    {
                        "file": "legacy_clip.mp4",
                        "summary": "干净整洁的木质展厅一角",
                        "tags": ["展厅", "实景"],
                        "evidence": ["clip02-seg01: 木质展台"],
                    },
                ]
            }
            rep = TF.apply_vision_labels(out_dir, labels_payload, engine_tag="agent")
            self.assertEqual(rep["clips"], 2)
            self.assertEqual(rep["subsegments_judged"], 2)
            self.assertTrue(Path(rep["visual_index"]).is_file())

            vi = common.read_json(Path(rep["visual_index"]))
            self.assertEqual(vi["step"], "visual_index")
            by_fn = {c["filename"]: c for c in vi["clips"]}

            # 检验新子段结构化落盘 + 物理元数据保留 + 顶层向后兼容字段
            c1 = by_fn["kitchen_cook.mp4"]
            self.assertTrue(c1["visual_indexed"])
            self.assertIn("炭火烤架上现烤羊排刷油冒烟", c1["description"])
            self.assertIn("羊排", c1["tags"])
            self.assertIn("羊排", c1["semantic_tags"])
            self.assertTrue(c1["talking_face_detected"])
            self.assertAlmostEqual(c1["mouth_open_var"], 0.0085, places=4)
            self.assertTrue(c1["has_usable_nat_sound"])
            self.assertEqual(len(c1["subsegments"]), 2)
            s1, s2 = c1["subsegments"]
            for req_k in (
                "seg_id", "start_sec", "end_sec", "peak_sec", "description", "subject", "action",
                "has_face", "talking_face_detected", "mouth_open_var", "has_usable_nat_sound",
            ):
                self.assertIn(req_k, s1)
                self.assertIn(req_k, s2)
            self.assertEqual(s1["subject"], "炭火烤架与羊排")
            self.assertTrue(s1["has_usable_nat_sound"])
            self.assertFalse(s1["talking_face_detected"])
            self.assertTrue(s2["talking_face_detected"])

            # 检验旧格式完全向后兼容
            c2 = by_fn["legacy_clip.mp4"]
            self.assertEqual(c2["description"], "干净整洁的木质展厅一角")
            self.assertIn("展厅", c2["semantic_tags"])
            self.assertEqual(c2["subsegments"][0]["description"], "干净整洁的木质展厅一角")

            # 检验下游 step4._hydrate_vision_semantics 直接无缝读取新 00_visual_index.json
            items = [{"id": "b1", "source_path": "/tmp/kitchen_cook.mp4", "normalized_mp4": "/tmp/kitchen_cook.mp4"}]
            n_hyd = S4._hydrate_vision_semantics(out_dir, items)
            self.assertEqual(n_hyd, 1)
            self.assertTrue(items[0]["talking_face_detected"])
            self.assertAlmostEqual(items[0]["mouth_open_var"], 0.0085, places=4)
            self.assertIn("羊排", items[0]["scene_tags_zh"])

    def test_cli_guards_refuse_unaccepted_local_and_unconfigured_vlm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "raw"
            out_dir = Path(td) / "out"
            src_dir.mkdir()
            Image.new("RGB", (120, 120), (80, 90, 100)).save(src_dir / "sample.jpg")

            with mock.patch.object(sys, "argv", ["tag_frames.py", "--input-dir", str(src_dir), "--out", str(out_dir), "--engine", "local"]):
                with self.assertRaises(SystemExit) as cm_loc:
                    TF.main()
                self.assertEqual(cm_loc.exception.code, 3)

            with (
                mock.patch.dict(os.environ, {"SVS_VLM_ENDPOINT": ""}, clear=False),
                mock.patch.object(sys, "argv", ["tag_frames.py", "--input-dir", str(src_dir), "--out", str(out_dir), "--engine", "vlm"]),
            ):
                with self.assertRaises(SystemExit) as cm_vlm:
                    TF.main()
                self.assertEqual(cm_vlm.exception.code, 4)

    def test_process_single_clip_on_synthetic_ffmpeg_video(self) -> None:
        ffmpeg = common.find_bin("ffmpeg")
        if not ffmpeg:
            self.skipTest("当前环境无 ffmpeg，跳过真实视频子段切分测试")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mp4 = td_p / "two_shot.mp4"
            audio = _make_crisp_action_audio(6.0, sr=16000, seed=11)
            _make_synthetic_multishot_mp4(
                ffmpeg,
                mp4,
                segments=[("0x101840", 3.0), ("0xF2F0D8", 3.0)],
                audio_samples=audio,
            )
            no_face = {"ok": True, "backend": "mock_vb", "frames": [{"faces": []} for _ in range(3)]}
            with mock.patch("vision_backend.detect_faces", return_value=no_face):
                rec = TF._process_single_clip(
                    0,
                    mp4,
                    ffmpeg=ffmpeg,
                    frames_root=td_p / "frames",
                    frames_per_clip=4,
                    sample_fps=4.0,
                    min_subseg_sec=1.2,
                    max_subseg_sec=6.0,
                )
            self.assertEqual(len(rec["subsegments"]), 2, rec)
            self.assertEqual(rec["subsegments"][0]["seg_id"], "clip01-seg01")
            self.assertEqual(rec["subsegments"][1]["seg_id"], "clip01-seg02")
            self.assertTrue(Path(rec["subsegments"][0]["frame_path"]).is_file())
            self.assertTrue(rec["has_usable_nat_sound"], rec["subsegments"])


class TestW2BenchmarkTeardownAndCleanRoom(unittest.TestCase):
    """验证 benchmark_teardown.py 物理拆解、前 3 秒三轨诊断、聚合包络与 Clean-Room 防抄袭门禁。"""

    def test_analyze_video_cuts_opening_cuts_and_pacing_arc(self) -> None:
        # 40 帧 @ 4fps = 10.0s；物理硬切落在 1.0s(f4), 2.0s(f8), 2.75s(f11), 6.0s(f24) -> 前 3 秒 3 刀、前密后稳
        frames = []
        for fi in range(40):
            if fi < 4:
                val = 25
            elif fi < 8:
                val = 230
            elif fi < 11:
                val = 30
            elif fi < 24:
                val = 225
            else:
                val = 40
            frames.append(np.full((48, 36), val, dtype=np.uint8))

        cuts = BT.analyze_video_cuts(precomputed_frames=frames, sample_fps=4.0)
        self.assertEqual(cuts["shot_count"], 5, cuts)
        self.assertEqual(cuts["first_3s_cut_count"], 3, cuts)
        self.assertEqual(cuts["arc_shape"], "front_loaded_hook", cuts)
        self.assertLessEqual(cuts["p10_shot_sec"], cuts["median_shot_sec"])
        self.assertLessEqual(cuts["median_shot_sec"], cuts["p90_shot_sec"])
        self.assertEqual(len(cuts["pacing_arc"]), 4)

    def test_analyze_audio_rhythm_pauses_whitespace_and_bgm_entry_and_drop(self) -> None:
        sr = 16000
        dur = 8.0
        n = int(sr * dur)
        t = np.arange(n, dtype=np.float64) / float(sr)
        sig = np.zeros(n, dtype=np.float64)

        # 0.0–1.5s：无 BGM，人声分短句带字间空隙与 0.27s 呼吸气口（确保 0.5s 谷值落在静音底）
        voice_wave = 0.22 * np.sin(2.0 * math.pi * 260.0 * t) + 0.14 * np.sin(2.0 * math.pi * 520.0 * t)
        for s_t, e_t in ((0.0, 0.26), (0.50, 0.78), (1.05, 1.30)):
            a, b = int(s_t * sr), int(e_t * sr)
            sig[a:b] = voice_wave[a:b]

        # 1.5–4.5s：BGM 延迟进入连续铺底 (amp=0.07 -> ~-26dB) + 人声叠加
        bgm_wave = 0.07 * np.sin(2.0 * math.pi * 196.0 * t) + 0.05 * np.sin(2.0 * math.pi * 392.0 * t)
        a_in, b_in = int(1.5 * sr), int(4.5 * sr)
        sig[a_in:b_in] = bgm_wave[a_in:b_in] + 0.65 * voice_wave[a_in:b_in]

        # 4.5–5.5s：1.0s 反转前抽真空撤乐留白（全 0）
        # 5.5–8.0s：BGM + 人声恢复
        a_res, b_res = int(5.5 * sr), n
        sig[a_res:b_res] = bgm_wave[a_res:b_res] + 0.65 * voice_wave[a_res:b_res]

        aud = BT.analyze_audio_rhythm(precomputed_audio=sig.astype(np.float32), sr=sr)
        self.assertTrue(aud["has_audio"])
        self.assertGreaterEqual(aud["breath_pause_count"], 2, aud)
        self.assertGreaterEqual(aud["whitespace_gap_count"], 1, aud)
        self.assertTrue(any(abs(g["start_sec"] - 4.5) <= 0.25 for g in aud["whitespace_gaps"]), aud["whitespace_gaps"])
        bgm = aud["bgm_profile"]
        self.assertTrue(bgm["has_bgm_bed"], bgm)
        self.assertEqual(bgm["bgm_entry_pattern"], "delayed_after_hook", bgm)
        self.assertIsNotNone(bgm["bgm_entry_sec"])
        self.assertTrue(1.0 <= float(bgm["bgm_entry_sec"]) <= 2.5, bgm)
        self.assertTrue(bgm["bgm_drop_events"], bgm)
        self.assertTrue(any(abs(d["start_sec"] - 4.5) <= 0.55 for d in bgm["bgm_drop_events"]), bgm["bgm_drop_events"])

    def test_diagnose_opening_three_track_complementary_vs_duplication_and_vision_backend_ocr(self) -> None:
        # 1) 三轨错位互补：画面大字抛结果数字，口播讲冲突原因
        comp = BT.diagnose_opening_three_track(
            opening_spoken_text="为什么附近开了五年的老店都干不过这家新铺",
            first_3s_visual_cuts=2,
            precomputed_ocr_texts=["成本直降38%"],
        )
        self.assertEqual(comp["pattern"], "three_track_complementary")
        self.assertEqual(comp["label_cn"], "三轨错位互补")
        self.assertTrue(comp["is_complementary"])
        self.assertTrue(comp["opening_text_has_number"])
        # Clean-Room：结果字典不含原片逐字台词
        self.assertNotIn("为什么附近开了五年", json.dumps(comp, ensure_ascii=False))

        # 2) 图文复读：画面大字与第一句口播几乎一字不差
        dup = BT.diagnose_opening_three_track(
            opening_spoken_text="为什么附近开了五年的老店都干不过这家新铺",
            first_3s_visual_cuts=1,
            precomputed_ocr_texts=["为什么附近开了五年的老店都干不过"],
        )
        self.assertEqual(dup["pattern"], "text_speech_duplication")
        self.assertEqual(dup["label_cn"], "图文复读")
        self.assertTrue(dup["is_duplication"])
        self.assertGreaterEqual(dup["overlap_score"], 0.55)

        # 3) 验证通过 vision_backend.run_ocr 走视频抽帧路径
        ffmpeg = common.find_bin("ffmpeg")
        if ffmpeg:
            with tempfile.TemporaryDirectory() as td:
                mp4 = Path(td) / "open_ocr.mp4"
                _make_synthetic_multishot_mp4(
                    ffmpeg,
                    mp4,
                    segments=[("0x182848", 3.5)],
                    audio_samples=np.zeros(16000 * 4, dtype=np.float32),
                )
                fake_ocr = {
                    "ok": True,
                    "backend": "mock_ocr",
                    "texts": [{"text": "单月省下2万", "confidence": 0.96, "bbox": {"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.1}}],
                    "full_text": "单月省下2万",
                }
                with mock.patch("vision_backend.run_ocr", return_value=fake_ocr) as m_ocr:
                    res_v = BT.diagnose_opening_three_track(
                        mp4,
                        duration_sec=3.5,
                        opening_spoken_text="很多人开店第一年就亏在盲目进货上",
                        first_3s_visual_cuts=2,
                    )
                self.assertGreaterEqual(m_ocr.call_count, 1)
                self.assertTrue(res_v["ocr_available"])
                self.assertEqual(res_v["pattern"], "three_track_complementary")

    def test_clean_room_originality_blocks_plagiarism_and_mosaic_and_passes_original(self) -> None:
        ref_a = (
            "很多人以为门店客流少是因为位置不够繁华，其实真正决定复购率的是后厨出餐稳定度与透明报价。"
            "我们把每份主材克重和进货单直接贴在明档口，老客带新客三个月涨了两倍。"
        )
        ref_b = (
            "装修选板材别只听导购念环保等级，一定要现场拿小样切开看内部基材密度和封边胶线，"
            "只要封边不严密，梅雨季不到半年柜门就会鼓包变形。"
        )

        # 1) 高重合洗稿 -> 必须 FAIL 标红
        copied_script = (
            "其实真正决定复购率的是后厨出餐稳定度与透明报价。"
            "我们把每份主材克重和进货单直接贴在明档口，老客带新客三个月涨了两倍，今天带你去看看。"
        )
        res_fail = BT.check_clean_room_originality(copied_script, [ref_a])
        self.assertFalse(res_fail["clean_room_passed"], res_fail)
        self.assertEqual(res_fail["status"], "FAIL")
        self.assertGreaterEqual(res_fail["max_overlap_ratio"], 0.15)
        self.assertTrue(res_fail["blocked_reason"])

        # 2) 跨两片拼凑洗稿 -> 并集 5-gram 照样必须拦截 FAIL
        mosaic_script = (
            "今天聊聊门店经营，我们把每份主材克重和进货单直接贴在明档口；"
            "另外提醒大家只要封边不严密，梅雨季不到半年柜门就会鼓包变形，千万注意验收细节。"
        )
        res_mosaic = BT.check_clean_room_originality(mosaic_script, [ref_a, ref_b])
        self.assertFalse(res_mosaic["clean_room_passed"], res_mosaic)
        self.assertGreaterEqual(res_mosaic["combined_overlap_ratio"], 0.15)

        # 3) 临界边界：恰好 0.15 重合 -> 必须拦截（>= 0.15）
        # 构造总计 20 个 5-gram（24字），其中恰好 3 个 5-gram 命中（3/20 = 0.15）
        ref_edge = "甲乙丙丁戊己庚"  # 5-grams: 甲乙丙丁戊, 乙丙丁戊己, 丙丁戊己庚 (3 个)
        target_edge = "甲乙丙丁戊己庚子丑寅卯辰巳午未申酉戌亥一二三四五"  # 24 字 -> 20 个 5-gram，前 3 个命中
        res_edge = BT.check_clean_room_originality(target_edge, [ref_edge], ngram_n=5, max_overlap_ratio=0.15)
        self.assertAlmostEqual(res_edge["max_overlap_ratio"], 0.15, places=4)
        self.assertFalse(res_edge["clean_room_passed"], res_edge)

        # 4) 纯原创同赛道脚本 -> 必须 PASS
        original_script = (
            "凌晨四点半批发行刚卸货，老板亲自挑出二十斤鲜切牛腩。"
            "炖足三小时的清汤底不靠重辣掩盖腥味，街坊端起碗喝一口就知道值不值回票价。"
        )
        res_ok = BT.check_clean_room_originality(original_script, [ref_a, ref_b])
        self.assertTrue(res_ok["clean_room_passed"], res_ok)
        self.assertEqual(res_ok["status"], "PASS")
        self.assertLess(res_ok["max_overlap_ratio"], 0.15)

    def test_end_to_end_run_benchmark_teardown_synthetic_and_clean_room_leak_free(self) -> None:
        ffmpeg = common.find_bin("ffmpeg")
        if not ffmpeg:
            self.skipTest("当前环境无 ffmpeg，跳过端到端爆款拆解测试")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            v1 = td_p / "viral_01.mp4"
            v2 = td_p / "viral_02.mp4"
            a1 = _make_crisp_action_audio(8.0, sr=16000, seed=21)
            a2 = _make_crisp_action_audio(10.0, sr=16000, seed=22)
            # 刻意在 a2 的 4.5-5.5s 留出声学空白
            a2[int(4.5 * 16000) : int(5.5 * 16000)] = 0.0

            _make_synthetic_multishot_mp4(
                ffmpeg, v1,
                segments=[("0x101840", 1.2), ("0xF0F0D8", 1.3), ("0x182038", 2.5), ("0xE8E8D0", 3.0)],
                audio_samples=a1,
            )
            _make_synthetic_multishot_mp4(
                ffmpeg, v2,
                segments=[("0x101840", 1.0), ("0xF2F2E0", 1.0), ("0x182038", 0.9), ("0xECECD8", 3.1), ("0x201828", 4.0)],
                audio_samples=a2,
            )

            # 同目录外挂 SRT 字幕（原片台词严禁漏入输出 JSON/MD！）
            secret_ref_line = "这条原片专属台词绝对不能被带进任何输出模板里否则就算洗稿泄漏"
            (td_p / "viral_01.srt").write_text(
                f"1\n00:00:00,000 --> 00:00:03,000\n{secret_ref_line}\n\n",
                encoding="utf-8",
            )
            comments_p = td_p / "comments.txt"
            comments_p.write_text(
                "请问这个多少钱一份？\n是不是预制菜还是现做的？\n地址在哪里周末想带家人去\n真假靠谱吗怕踩坑\n",
                encoding="utf-8",
            )

            out_ok = td_p / "out_ok"
            orig_script_p = td_p / "my_original.txt"
            orig_script_p.write_text(
                "今天带大家走进清晨五点的手工工坊，从筛选原料到最后装盘全流程透明公开。",
                encoding="utf-8",
            )
            fake_ocr = {
                "ok": True,
                "backend": "mock_ocr",
                "texts": [{"text": "单店月省3万", "confidence": 0.95, "bbox": {"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.1}}],
                "full_text": "单店月省3万",
            }
            with mock.patch("vision_backend.run_ocr", return_value=fake_ocr):
                rep_ok = BT.run_benchmark_teardown(
                    [v1, v2],
                    output_dir=out_ok,
                    comments_files=[comments_p],
                    target_script=orig_script_p,
                    sample_fps=4.0,
                )

            self.assertEqual(rep_ok["sample_count"], 2)
            self.assertTrue(rep_ok["clean_room"]["clean_room_passed"], rep_ok["clean_room"])
            self.assertTrue(rep_ok["clean_room_policy"]["verbatim_leak_check_passed"])
            self.assertFalse(rep_ok["clean_room_policy"]["verbatim_lines_exported"])

            env = rep_ok["reference_envelope"]
            self.assertEqual(env["sample_count"], 2)
            self.assertGreaterEqual(env["first_3s_cuts"]["recommended_range"][1], 2)
            self.assertGreater(env["shot_duration_band_sec"]["p50_median"], 0.0)
            self.assertIn("comment_focus_signals", env)
            self.assertEqual(env["comment_focus_signals"]["comment_count"], 4)

            json_raw = (out_ok / "benchmark_teardown.json").read_text(encoding="utf-8")
            md_raw = (out_ok / "benchmark_teardown.md").read_text(encoding="utf-8")
            self.assertNotIn(secret_ref_line, json_raw)
            self.assertNotIn(secret_ref_line, md_raw)
            self.assertIsNone(common.DELIVERABLE_META_RE.search(md_raw), f"人读总结不应含黑话或本机路径: {md_raw}")

            # 换用抄袭脚本 -> 必须标红拦截
            bad_script_p = td_p / "my_copied.txt"
            bad_script_p.write_text(
                f"大家好，{secret_ref_line}，快来点赞吧。",
                encoding="utf-8",
            )
            with mock.patch("vision_backend.run_ocr", return_value=fake_ocr):
                rep_bad = BT.run_benchmark_teardown(
                    [v1, v2],
                    output_dir=td_p / "out_bad",
                    target_script=bad_script_p,
                    sample_fps=4.0,
                )
            self.assertFalse(rep_bad["clean_room"]["clean_room_passed"], rep_bad["clean_room"])
            self.assertEqual(rep_bad["clean_room"]["status"], "FAIL")
            bad_json_raw = (td_p / "out_bad" / "benchmark_teardown.json").read_text(encoding="utf-8")
            bad_md_raw = (td_p / "out_bad" / "benchmark_teardown.md").read_text(encoding="utf-8")
            self.assertNotIn(secret_ref_line, bad_json_raw)
            self.assertNotIn(secret_ref_line, bad_md_raw)
            self.assertIsNone(common.DELIVERABLE_META_RE.search(bad_md_raw), f"拦截态人读总结也不应含黑话或本机路径: {bad_md_raw}")

    def test_optional_real_benchmark_corpus_if_present(self) -> None:
        corpus_dir = REPO_ROOT / "test_output" / "benchmark_corpus"
        if not corpus_dir.is_dir():
            self.skipTest("未检测到 test_output/benchmark_corpus/ 本地样本目录，跳过真实样本实跑")
        vids = [p for p in sorted(corpus_dir.rglob("*")) if p.is_file() and p.suffix.lower() in common.MEDIA_EXTS][:2]
        if not vids:
            self.skipTest("test_output/benchmark_corpus/ 中无可用视频文件")
        with tempfile.TemporaryDirectory() as td:
            rep = BT.run_benchmark_teardown(vids, output_dir=Path(td), sample_fps=3.0)
            self.assertEqual(rep["sample_count"], len(vids))
            self.assertGreater(rep["reference_envelope"]["shot_duration_band_sec"]["p50_median"], 0.0)
            self.assertTrue((Path(td) / "benchmark_teardown.json").is_file())
            self.assertTrue((Path(td) / "benchmark_teardown.md").is_file())


class TestW2RedlinesAndHygiene(unittest.TestCase):
    """红线硬核自检：零 CLIP/SigLIP/PyTorch 冒充多模态、零隐私路径、零 FFmpeg 9.0.2 禁用项。"""

    TARGET_FILES = (
        SCRIPTS_DIR / "tag_frames.py",
        SCRIPTS_DIR / "benchmark_teardown.py",
        Path(__file__).resolve(),
    )

    FORBIDDEN_ML_IMPORTS = {
        "torch",
        "torchvision",
        "torchaudio",
        "clip",
        "open_clip",
        "siglip",
        "transformers",
        "timm",
        "ultralytics",
        "sentence_transformers",
    }

    def test_zero_forbidden_ml_imports_in_w2_modules(self) -> None:
        for fpath in self.TARGET_FILES[:2]:
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0].lower())
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0].lower())
            bad = imported & self.FORBIDDEN_ML_IMPORTS
            self.assertEqual(bad, set(), f"{fpath.name} 严禁引入重型 ML/本地分类器替代多模态: {bad}")

    def test_zero_private_paths_or_deprecated_ffmpeg_flags(self) -> None:
        private_markers = (
            "/" + "Users/",
            "/" + "home/",
            "Jianying" + "Pro",
            "com.lveditor" + ".draft",
        )
        for fpath in self.TARGET_FILES:
            src = fpath.read_text(encoding="utf-8")
            for mk in private_markers:
                self.assertNotIn(mk, src, f"{fpath.name} 命中禁止隐私或草稿标识 {mk!r}")
        for script_p in self.TARGET_FILES[:2]:
            src = script_p.read_text(encoding="utf-8")
            self.assertNotIn("drawtext", src, f"{script_p.name} 严禁使用 FFmpeg 9.0.2 缺失滤镜 drawtext")
            self.assertNotIn('"-vsync"', src, f"{script_p.name} 严禁使用 FFmpeg 9.0.2 已弃用参数 -vsync")


if __name__ == "__main__":
    unittest.main()
