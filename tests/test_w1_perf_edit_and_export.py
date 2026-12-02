#!/usr/bin/env python3
"""Wave 1 (W1.3) 回归测试：
1. 声画联合表演选 Take（step2_transcribe）：
   - 声学 F0 语调活力（IQR）+ 句首起音力度清晰度；
   - vision_backend 画面表现分（eye_open_ratio / mouth_open_ratio / Laplacian 清晰度方差），惩罚闭眼/虚焦；
   - 缺失视频文件安全降级为 0 分且保留既有评分与老单测行为，落盘 performance_scores。
2. 画外音张嘴穿帮硬拦截、动作峰值切点与 Eye-Trace（step4_build_edl）：
   - 预置元数据与 vision_backend 实时抽帧双路检出正面大脸持续张嘴说话镜头（哪怕已静音 has_audio=False），
     硬拦截 0 放行并记录 talking_broll_blocked；
   - 动作峰值切点（Match on Action）吸附到动作势能峰值并避开素材内部物理硬切；
   - Eye-Trace 视觉重心偏移与景别阶梯平滑度写入 EDL 诊断字段。
3. edit_grammar 双模式分治（replica vs editorial）：
   - replica 保持 100% 既有 durations_chrono 精确复刻与严格 7 项门禁；
   - editorial 降级为软护栏：不强拆完整语义句/动作峰值，仅拦截单镜 >8.0s 死屏与连续 <0.50s 频闪。
4. 三层合成（layered_cutout_over_broll）三端导出闭环 + 轻量 OTIO 导出器：
   - export_jianying_native：主视频轨放底层 B-roll (render_index=0) -> 中间 behind_person 花字 (render_index=10)
     -> 独立叠加前景人像轨 (render_index=20, matting.flag=2, 缩放位移) -> 字幕 (render_index=30)；
   - export_hyperframes：三层 z-index 叠放 (B-roll 10 -> 花字 20 -> 抠像前景 30 含缩放/透明通道/蒙版属性 -> 字幕 40)，
     并通过 independent_verifier 离线静态核查；
   - export_otio：纯 Python OpenTimelineIO Timeline.1 规范（V1/V2 分层轨、Voice/BGM/NatSound(08_nat_sound.wav)/SFX、
     字幕/花字 Markers）与 verify_otio_roundtrip() < 1 帧音画同步正/负校验。
"""

from __future__ import annotations

import json
import math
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

import common  # noqa: E402
import edit_grammar as EG  # noqa: E402
import export_hyperframes as EHF  # noqa: E402
import export_jianying_native as EJN  # noqa: E402
import export_otio as EOTIO  # noqa: E402
import independent_verifier as IV  # noqa: E402
import step2_transcribe as S2  # noqa: E402
import step4_build_edl as S4  # noqa: E402


def _write_mono_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(samples * 32767.0, -32768.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _synth_voice_tone(
    duration_sec: float,
    sr: int = 16000,
    *,
    f0_start: float = 170.0,
    f0_end: float = 170.0,
    amp: float = 0.28,
    slow_attack_sec: float = 0.01,
) -> np.ndarray:
    """合成可控 F0 曲线与起音包络的类人声谐波信号（纯 NumPy）。"""
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)
    # 线性扫频 + 适度语调弧线，确保 F0 IQR 可控
    freq = f0_start + (f0_end - f0_start) * (0.5 - 0.5 * np.cos(math.pi * t / max(duration_sec, 1e-3)))
    phase = 2.0 * math.pi * np.cumsum(freq) / float(sr)
    sig = 0.65 * np.sin(phase) + 0.25 * np.sin(2.0 * phase) + 0.10 * np.sin(3.0 * phase)
    env = np.ones(n, dtype=np.float64)
    atk_n = max(1, min(n, int(round(slow_attack_sec * sr))))
    env[:atk_n] = np.linspace(0.05, 1.0, atk_n)
    return (sig * env * amp).astype(np.float32)


def _make_textured_frame(size: tuple[int, int] = (120, 160), *, sharp: bool = True) -> np.ndarray:
    """构造棋盘格纹理帧（清晰高 Laplacian 方差）或平滑低频帧（模拟虚焦）。"""
    h, w = size
    if sharp:
        yy, xx = np.indices((h, w))
        grid = (((xx // 4) + (yy // 4)) % 2).astype(np.uint8) * 210 + 20
        return np.stack([grid, grid, grid], axis=2)
    yy, xx = np.indices((h, w), dtype=np.float32)
    smooth = (120.0 + 10.0 * np.sin(xx / 25.0) + 10.0 * np.cos(yy / 25.0)).clip(0, 255).astype(np.uint8)
    return np.stack([smooth, smooth, smooth], axis=2)


class TestW1PerformanceTakeSelection(unittest.TestCase):
    """验证 step2_transcribe 声画联合多 Take 择优与安全降级。"""

    def test_vocal_f0_vitality_and_onset_prefers_expressive_take_over_monotone(self) -> None:
        sr = 16000
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "takes.wav"
            # Take 1 (0.0–1.6s): 抑扬顿挫 (F0 140->245Hz) + 干脆起音
            t1 = _synth_voice_tone(1.6, sr, f0_start=140.0, f0_end=245.0, amp=0.25, slow_attack_sec=0.015)
            gap = np.zeros(int(0.4 * sr), dtype=np.float32)
            # Take 2 (2.0–3.6s): 同音量但平淡单调读稿 (F0 175Hz 恒定) + 拖沓弱起音
            t2 = _synth_voice_tone(1.6, sr, f0_start=175.0, f0_end=176.0, amp=0.25, slow_attack_sec=0.55)
            full = np.concatenate([t1, gap, t2])
            _write_mono_wav(wav_p, full, sr)

            m1 = S2.compute_vocal_performance_metrics(full, sr, 0.0, 1.6)
            m2 = S2.compute_vocal_performance_metrics(full, sr, 2.0, 3.6)
            self.assertGreater(m1["f0_iqr_semitones"], 3.0, m1)
            self.assertLess(m2["f0_iqr_semitones"], 1.0, m2)
            self.assertGreater(m1["onset_clarity"], m2["onset_clarity"])
            self.assertGreater(m1["vocal_vitality_score"], m2["vocal_vitality_score"] + 2.0)

            # 相同文本的两条 Take：虽然 Take 2 在后（原本享 order_k*1.2 偏置），但声学表现力让 Take 1 胜出
            segs = [
                {
                    "id": "seg_001", "text": "这套方案能直接省下三成成本",
                    "start_sec": 0.0, "end_sec": 1.6,
                    "source_audio": str(wav_p), "source_media": str(Path(td) / "missing_video.mp4"),
                },
                {
                    "id": "seg_002", "text": "这套方案能直接省下三成成本",
                    "start_sec": 2.0, "end_sec": 3.6,
                    "source_audio": str(wav_p), "source_media": str(Path(td) / "missing_video.mp4"),
                },
            ]
            stats = S2.filter_offcamera_and_retakes(segs)
            self.assertEqual(stats["retake_dropped"], 1)
            self.assertFalse(segs[0].get("is_filler"), f"更有语调活力的 Take 1 应胜出: {segs}")
            self.assertTrue(segs[1].get("is_filler"))
            # 缺失视频文件必须安全降级为 0 分，且写入完整 performance_scores
            for seg in segs:
                ps = seg.get("performance_scores")
                self.assertIsInstance(ps, dict)
                self.assertEqual(ps["visual_performance_score"], 0.0)
                self.assertFalse(ps["visual_available"])
            self.assertTrue(segs[0]["performance_scores"]["selected"])
            self.assertFalse(segs[1]["performance_scores"]["selected"])

    def test_visual_performance_penalizes_closed_eyes_and_blur_via_vision_backend(self) -> None:
        sharp_frames = [_make_textured_frame(sharp=True) for _ in range(3)]
        blur_frames = [_make_textured_frame(sharp=False) for _ in range(3)]

        good_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.40, "h": 0.45},
                            "eye_open_ratio": 0.30, "mouth_open_ratio": 0.20}]}
                for _ in range(3)
            ],
        }
        bad_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.40, "h": 0.45},
                            "eye_open_ratio": 0.06, "mouth_open_ratio": 0.01}]}
                for _ in range(3)
            ],
        }

        with mock.patch("vision_backend.detect_faces", return_value=good_det):
            v_good = S2.compute_visual_performance_metrics(None, 0.0, 2.0, precomputed_frames=sharp_frames)
        with mock.patch("vision_backend.detect_faces", return_value=bad_det):
            v_bad = S2.compute_visual_performance_metrics(None, 0.0, 2.0, precomputed_frames=blur_frames)

        self.assertTrue(v_good["visual_available"])
        self.assertGreater(v_good["visual_performance_score"], 2.0, v_good)
        self.assertLess(v_bad["visual_performance_score"], -5.0, v_bad)
        self.assertIn("eyes_closed_or_looking_down", v_bad["penalties"])
        self.assertIn("out_of_focus_blur", v_bad["penalties"])

        # 多 Take 择优：Take 2 虽然在后但闭眼+虚焦，系统应保 Take 1 淘汰 Take 2
        segs = [
            {
                "id": "t1", "text": "我们先看最核心的三个细节", "start_sec": 0.0, "end_sec": 2.0,
                "visual_metrics": {"eye_open_ratio": 0.29, "mouth_open_ratio": 0.22, "laplacian_var": 220.0},
            },
            {
                "id": "t2", "text": "我们先看最核心的三个细节", "start_sec": 3.0, "end_sec": 5.0,
                "visual_metrics": {"eye_open_ratio": 0.05, "mouth_open_ratio": 0.01, "laplacian_var": 8.0},
            },
        ]
        S2.filter_offcamera_and_retakes(segs)
        self.assertFalse(segs[0].get("is_filler"))
        self.assertTrue(segs[1].get("is_filler"))
        self.assertGreater(
            segs[0]["performance_scores"]["visual_performance_score"],
            segs[1]["performance_scores"]["visual_performance_score"] + 8.0,
        )


class TestW1TalkingBrollAndActionPeakAndEyeTrace(unittest.TestCase):
    """验证张嘴穿帮硬拦截（含静音张嘴）、动作峰值切点、Eye-Trace 与景别平滑诊断。"""

    def test_muted_talking_broll_blocked_via_vision_backend_and_metadata(self) -> None:
        # 1) 已被静音 (-an / has_audio=False) 的正面大脸持续张嘴镜头 -> vision_backend 实时抽帧必拦
        dummy_frames = [_make_textured_frame(sharp=True) for _ in range(4)]
        talking_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.38, "h": 0.42}, "mouth_open_ratio": m}]}
                for m in (0.04, 0.24, 0.06, 0.29)
            ],
        }
        muted_talking_item = {
            "id": "b_muted_talk",
            "role": "b_roll",
            "has_audio": False,
            "description": "人物特写镜头",
        }
        with mock.patch("vision_backend.detect_faces", return_value=talking_det):
            res_talk = S4.detect_talking_broll_face(muted_talking_item, precomputed_frames=dummy_frames)
        self.assertTrue(res_talk["blocked"], res_talk)
        self.assertEqual(res_talk["reason"], "talking_broll_blocked")
        self.assertGreater(res_talk["mouth_open_var"], 0.002)

        # 2) 安静微笑不张嘴的人物镜头 -> 正常放行不误杀
        quiet_det = {
            "ok": True,
            "backend": "mock_vb",
            "frames": [
                {"faces": [{"bbox": {"x": 0.25, "y": 0.15, "w": 0.38, "h": 0.42}, "mouth_open_ratio": m}]}
                for m in (0.02, 0.025, 0.02, 0.022)
            ],
        }
        with mock.patch("vision_backend.detect_faces", return_value=quiet_det):
            res_quiet = S4.detect_talking_broll_face(muted_talking_item, precomputed_frames=dummy_frames)
        self.assertFalse(res_quiet["blocked"], res_quiet)

        # 3) 预置元数据（00_visual_index.json / 00_inventory.json）静音张嘴镜头必拦
        meta_talk = {
            "id": "b_meta_talk",
            "role": "b_roll",
            "has_audio": False,
            "talking_face_detected": True,
            "mouth_open_var": 0.0082,
        }
        res_meta = S4.detect_talking_broll_face(meta_talk)
        self.assertTrue(res_meta["blocked"])
        self.assertEqual(res_meta["reason"], "talking_broll_blocked")

    def test_step4_hard_blocks_talking_broll_even_when_muted_and_semantically_matching(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "pipeline"
            pdir.mkdir()
            a_mp4 = pdir / "a_main.mp4"
            b_talk = pdir / "b_talking_muted.mp4"
            b_clean = pdir / "b_clean_dish.mp4"
            for p in (a_mp4, b_talk, b_clean):
                p.write_bytes(b"fake_mp4_stub")

            common.write_json(pdir / "01_manifest.json", {
                "items": [
                    {
                        "id": "ar_01", "role": "a_roll", "normalized_mp4": str(a_mp4),
                        "duration_sec": 12.0, "video_grade": "usable",
                        "sharpness_score": 450.0, "stability_score": 0.95,
                        "eye_anchor": {"cx": 0.50, "cy": 0.36},
                    },
                    {
                        "id": "br_talk", "role": "b_roll", "normalized_mp4": str(b_talk),
                        "duration_sec": 10.0, "video_grade": "usable", "has_audio": False,
                        "description": "老板对着镜头张嘴介绍招牌烤羊排",
                        "semantic_tags": ["烤羊排", "招牌", "炭火"],
                        "sharpness_score": 520.0, "stability_score": 0.96,
                        "safe_in_sec": 0.2, "safe_out_sec": 9.5,
                    },
                    {
                        "id": "br_clean", "role": "b_roll", "normalized_mp4": str(b_clean),
                        "duration_sec": 10.0, "video_grade": "usable", "has_audio": False,
                        "description": "炭火慢烤鲜嫩羊排特写镜头",
                        "semantic_tags": ["烤羊排", "炭火"],
                        "sharpness_score": 460.0, "stability_score": 0.92,
                        "safe_in_sec": 0.2, "safe_out_sec": 9.5,
                        "talking_face_detected": False, "mouth_open_var": 0.0,
                        "shot_size": "closeup", "visual_centroid": [0.52, 0.42],
                    },
                ]
            })
            # 通过 00_visual_index.json 注入静音张嘴标记，检验 _hydrate_vision_semantics 透传 + 硬拦截
            common.write_json(pdir / "00_visual_index.json", {
                "clips": [
                    {
                        "filename": b_talk.name,
                        "description": "老板对着镜头张嘴介绍招牌烤羊排",
                        "tags": ["烤羊排", "招牌"],
                        "talking_face_detected": True,
                        "mouth_open_var": 0.0095,
                    }
                ]
            })
            sents = [
                {"id": "s1", "text": "炭火烤羊排要提前腌制两小时", "keywords": ["炭火", "烤羊排"],
                 "start_sec": 0.0, "end_sec": 3.0, "source_media": str(a_mp4), "source_in_sec": 0.0, "source_out_sec": 3.0},
                {"id": "s2", "text": "刷油锁汁烤羊排外焦里嫩", "keywords": ["烤羊排"],
                 "start_sec": 3.0, "end_sec": 6.0, "source_media": str(a_mp4), "source_in_sec": 3.0, "source_out_sec": 6.0},
                {"id": "s3", "text": "现切上桌香气扑鼻", "keywords": ["现切"],
                 "start_sec": 6.0, "end_sec": 9.0, "source_media": str(a_mp4), "source_in_sec": 6.0, "source_out_sec": 9.0},
            ]
            evts = [
                {"id": "e1", "type": "sentence_start", "sentence_id": "s1", "time_sec": 0.0, "frame": 0},
                {"id": "e2", "type": "keyword_accent", "sentence_id": "s1", "time_sec": 1.2, "frame": 36},
                {"id": "e3", "type": "sentence_start", "sentence_id": "s2", "time_sec": 3.0, "frame": 90},
                {"id": "e4", "type": "keyword_accent", "sentence_id": "s2", "time_sec": 4.5, "frame": 135},
                {"id": "e5", "type": "sentence_start", "sentence_id": "s3", "time_sec": 6.0, "frame": 180},
            ]
            common.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 9.0,
                "locked_duration_frames": 270,
                "sentences": sents,
                "events": evts,
            })

            with mock.patch("face_framing.anchor_for", return_value=None):
                edl = S4.run_step4(pdir, track="store", style_id="style_01", j_cut_frames=0, creative_mode="editorial")

            # 0 放行：EDL 中任何镜头都绝不允许出现 b_talking_muted.mp4
            for clip in edl["clips"]:
                self.assertNotEqual(clip.get("media_path"), str(b_talk), clip)
                self.assertNotEqual((clip.get("pip_layout") or {}).get("secondary_media_path"), str(b_talk), clip)
            self.assertEqual(edl["talking_broll_blocked_count"], 1)
            self.assertEqual(edl["talking_broll_rejected"][0]["reject_reason"], "talking_broll_blocked")
            self.assertEqual(edl["talking_broll_rejected"][0]["clip_id"], "br_talk")
            self.assertIn("eye_trace_diagnostics", edl)
            self.assertEqual(edl["creative_mode"], "editorial")

    def test_action_peak_snap_and_scene_cut_avoidance_and_eye_trace_diagnostics(self) -> None:
        # 构造 36 帧（6fps -> 6.0s）合成视频帧：
        # 0..1.5s 静态背景 -> 2.5s 处右侧出现显著动作位移（动作势能峰值）-> 4.5s 处出现全画幅亮度反转（物理硬切）
        fps_s = 6.0
        frames = []
        for fi in range(36):
            img = np.full((60, 48), 40, dtype=np.uint8)
            if fi >= 27:
                # 4.5s 物理硬切为完全不同亮度画面
                img[:] = 220
            else:
                # 运动方块：在 fi=14..18 (2.33s..3.0s) 快速大步移动制造明显动作势能峰
                if 14 <= fi <= 18:
                    x0 = 6 + (fi - 14) * 7
                else:
                    x0 = 6 if fi < 14 else 34
                img[20:36, x0 : min(46, x0 + 10)] = 210
            frames.append(img)

        info = S4.analyze_broll_action_peaks(precomputed_frames=frames, lo_sec=0.0, sample_fps=fps_s)
        self.assertTrue(info["action_peaks"], info)
        self.assertTrue(info["scene_cuts_sec"], f"应检出 4.5s 物理硬切: {info}")
        self.assertTrue(any(abs(t - 4.5) <= 0.35 for t in info["scene_cuts_sec"]), info["scene_cuts_sec"])
        # 最高动作峰值应落在 2.1s..3.2s 区间
        best_pk = info["best_peak_sec"]
        self.assertIsNotNone(best_pk)
        self.assertTrue(2.0 <= best_pk <= 3.3, info)

        # 截取 1.5s 片段：fallback 在 0.2s（静止区），吸附后应前移到动作峰值前 ~0.18s 且不跨 4.5s 硬切
        snapped, meta = S4.snap_broll_in_to_action_peak(0.0, 5.8, 1.5, 0.2, info)
        self.assertTrue(meta["snapped"], meta)
        self.assertGreater(snapped, 1.8)
        self.assertLess(snapped + 1.5, 4.5)

        # Eye-Trace 视觉重心连续性与景别阶梯平滑度诊断
        clips = [
            {"clip_id": "c1", "media_path": "m1", "shot_size": "medium", "visual_centroid": [0.50, 0.40]},
            {"clip_id": "c2", "media_path": "m2", "shot_size": "closeup", "visual_centroid": [0.53, 0.42]},
            {"clip_id": "c3", "media_path": "m3", "shot_size": "extreme_wide", "visual_centroid": [0.10, 0.85]},
        ]
        diag = S4.compute_eye_trace_and_shot_scale_diagnostics(clips)
        self.assertEqual(diag["transition_count"], 2)
        self.assertLess(clips[1]["eye_trace_shift"], 0.06)
        self.assertEqual(clips[1]["scale_smoothness"], 1.0)
        self.assertGreater(clips[2]["eye_trace_shift"], 0.50)
        self.assertEqual(diag["large_jump_count"], 1)
        self.assertEqual(diag["jarring_scale_jumps"], 1)

    def test_action_peak_snap_skips_shaky_motion_profile_spike_and_preserves_smooth_window(self) -> None:
        # 0.0–2.0s 为剧烈起拍甩镜抖动（acc=6.5, spd=19.0），2.0–5.83s 为稳态推进（acc=0.25, spd=1.0）
        motion_profile = {
            "fps": 6.0,
            "acc": [6.5] * 12 + [0.25] * 24,
            "spd": [19.0] * 12 + [1.0] * 24,
            "mean_acc": 1.8,
        }
        smooth_in = S4._pick_smoothest_window(motion_profile, 0.0, 5.8, 1.5)
        self.assertIsNotNone(smooth_in)
        self.assertGreaterEqual(smooth_in, 1.8)

        # 1) 仅有落在 0.8s 甩镜抖动区的假高 MAD 峰值 -> 必须拒绝并保留 smooth_in，绝不吸回抖动区
        action_only_shaky = {
            "scene_cuts_sec": [],
            "action_peaks": [{"time_sec": 0.8, "energy": 0.42, "centroid": [0.42, 0.50]}],
            "visual_centroid": [0.5, 0.5],
        }
        in_kept, meta_kept = S4.snap_broll_in_to_action_peak(
            0.0, 5.8, 1.5, smooth_in, action_only_shaky, motion_profile=motion_profile,
        )
        self.assertFalse(meta_kept["snapped"], meta_kept)
        self.assertEqual(meta_kept["rejected_shaky_peaks"], 1)
        self.assertAlmostEqual(in_kept, smooth_in, places=3)

        # 2) 同时存在 0.8s 甩镜假峰与 3.4s 稳态真实动作峰 -> 跳过甩镜假峰，精准吸附到 3.4s 稳态峰值
        action_mixed = {
            "scene_cuts_sec": [],
            "action_peaks": [
                {"time_sec": 0.8, "energy": 0.42, "centroid": [0.42, 0.50]},
                {"time_sec": 3.4, "energy": 0.14, "centroid": [0.56, 0.48]},
            ],
            "visual_centroid": [0.5, 0.5],
        }
        in_ok, meta_ok = S4.snap_broll_in_to_action_peak(
            0.0, 5.8, 1.5, smooth_in, action_mixed, motion_profile=motion_profile,
        )
        self.assertTrue(meta_ok["snapped"], meta_ok)
        self.assertEqual(meta_ok["rejected_shaky_peaks"], 1)
        self.assertAlmostEqual(meta_ok["peak_time_sec"], 3.4, places=2)
        self.assertAlmostEqual(in_ok, 3.22, places=2)

        # 3) 端到端 run_step4 校验：带高抖动 motion_profile 与抖动区假动作峰的 B-roll，选点不被吸回抖动区
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "pipeline"
            pdir.mkdir()
            b_mp4 = pdir / "b_shaky_head.mp4"
            b_mp4.write_bytes(b"fake_mp4_stub")
            common.write_json(pdir / "01_manifest.json", {
                "items": [
                    {
                        "id": "br_shaky", "role": "b_roll", "normalized_mp4": str(b_mp4),
                        "duration_sec": 6.0, "video_grade": "usable", "has_audio": False,
                        "description": "炭火慢烤鲜嫩羊排特写",
                        "semantic_tags": ["烤羊排", "炭火"],
                        "sharpness_score": 480.0, "stability_score": 0.88,
                        "safe_in_sec": 0.0, "safe_out_sec": 5.8,
                        "talking_face_detected": False, "mouth_open_var": 0.0,
                        "motion_profile": motion_profile,
                        "action_peaks": [{"time_sec": 0.8, "energy": 0.45, "centroid": [0.45, 0.50]}],
                    }
                ]
            })
            common.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 2.0,
                "locked_duration_frames": 60,
                "sentences": [
                    {"id": "s1", "text": "炭火烤羊排外焦里嫩", "keywords": ["烤羊排"],
                     "start_sec": 0.0, "end_sec": 2.0, "source_media": str(b_mp4),
                     "source_in_sec": 0.0, "source_out_sec": 2.0},
                ],
                "events": [
                    {"id": "e1", "type": "sentence_start", "sentence_id": "s1", "time_sec": 0.0, "frame": 0},
                ],
            })
            with mock.patch("face_framing.anchor_for", return_value=None):
                edl = S4.run_step4(
                    pdir, track="store", j_cut_frames=0,
                    prefer_broll_only=True, grammar="dynamic", creative_mode="editorial",
                )
            b_clips = [c for c in edl["clips"] if c.get("media_path") == str(b_mp4)]
            self.assertTrue(b_clips, edl["clips"])
            self.assertGreaterEqual(b_clips[0]["source_in_sec"], 1.8, b_clips[0])
            self.assertEqual(b_clips[0]["action_peak_snap"]["rejected_shaky_peaks"], 1)


class TestW1EditGrammarDualMode(unittest.TestCase):
    """验证 edit_grammar 的 replica vs editorial 双模式差异。"""

    def test_replica_vs_editorial_soft_guardrail_behavior(self) -> None:
        # 构造一个快切型 replica 刀法（durations_chrono 短切 0.8s..1.4s）
        grammar = {
            "style_id": "style_fast_ref",
            "shot": {
                "p10": 0.70, "p50": 1.10, "p90": 1.80,
                "source_n": 20, "fast_ratio": 0.45, "bounds_synthetic": False,
                "durations_chrono": [0.8, 1.0, 0.9, 1.2, 0.85, 1.1],
            },
            "ab": {"b_ratio": 0.5, "b_band": [0.4, 0.6], "a_run_intervals_median": 1, "b_run_intervals_median": 1},
            "opening": {"cuts_in_first_3s": 2},
            "degraded": [],
        }
        # 3 句完整长语义句（每句 4.5s，句内夹杂大量 prio=3 重音候选），总长 13.5s
        cands = []
        for t_sent in (4.5, 9.0):
            cands.append({"time_sec": t_sent, "prio": 1, "kind": "sentence_start"})
        for k in range(1, 26):
            t_acc = round(0.5 * k, 3)
            if t_acc not in (4.5, 9.0) and t_acc < 13.2:
                cands.append({"time_sec": t_acc, "prio": 3, "kind": "keyword_accent"})

        b_rep = EG.plan_shot_budget(13.5, grammar, creative_mode="replica")
        b_ed = EG.plan_shot_budget(13.5, grammar, creative_mode="editorial")
        self.assertFalse(b_rep["soft_guardrail"])
        self.assertTrue(b_ed["soft_guardrail"])
        self.assertEqual(b_ed["shot_max_sec"], EG.EDITORIAL_MAX_SHOT_SEC)
        self.assertEqual(b_ed["shot_min_sec"], EG.EDITORIAL_MIN_SHOT_SEC)

        plan_rep = EG.select_cuts(cands, b_rep, grammar, creative_mode="replica")
        plan_ed = EG.select_cuts(cands, b_ed, grammar, creative_mode="editorial")

        # replica 严格复刻短镜高频刀法；editorial 不拆 4.5s 完整语义句，只在 [4.5, 9.0] 两处句界下刀
        self.assertGreaterEqual(plan_rep["stats"]["n_shots"], 8, plan_rep["stats"])
        self.assertEqual([c["time_sec"] for c in plan_ed["cuts"]], [4.5, 9.0], plan_ed)
        self.assertEqual(plan_ed["stats"]["n_shots"], 3)

        # check_edl 对比：完整 4.5s 语义句在 replica 下必 FAIL，在 editorial 软护栏下 PASS
        edl_semantic = {
            "style_id": "style_fast_ref",
            "total_duration_sec": 13.5,
            "clips": [
                {"timeline_in_sec": 0.0, "duration_sec": 4.5, "track_role": "a_roll"},
                {"timeline_in_sec": 4.5, "duration_sec": 4.5, "track_role": "b_roll"},
                {"timeline_in_sec": 9.0, "duration_sec": 4.5, "track_role": "a_roll"},
            ],
        }
        chk_rep = EG.check_edl(edl_semantic, grammar, creative_mode="replica")
        chk_ed = EG.check_edl(edl_semantic, grammar, creative_mode="editorial")
        self.assertFalse(chk_rep["pass"])
        self.assertTrue(chk_ed["pass"], chk_ed["fail_reasons"])

        # editorial 软护栏必须拦截 >8.0s 死屏与连续 <0.5s 频闪
        edl_dead = {
            "style_id": "style_fast_ref",
            "total_duration_sec": 12.0,
            "clips": [
                {"timeline_in_sec": 0.0, "duration_sec": 9.5, "track_role": "a_roll"},
                {"timeline_in_sec": 9.5, "duration_sec": 2.5, "track_role": "b_roll"},
            ],
        }
        chk_dead = EG.check_edl(edl_dead, grammar, creative_mode="editorial")
        self.assertFalse(chk_dead["pass"])
        self.assertTrue(any("8s" in r for r in chk_dead["fail_reasons"]), chk_dead["fail_reasons"])

        edl_flash = {
            "style_id": "style_fast_ref",
            "total_duration_sec": 4.0,
            "clips": [
                {"timeline_in_sec": 0.0, "duration_sec": 0.30, "track_role": "a_roll"},
                {"timeline_in_sec": 0.3, "duration_sec": 0.35, "track_role": "b_roll"},
                {"timeline_in_sec": 0.65, "duration_sec": 3.35, "track_role": "a_roll"},
            ],
        }
        chk_flash = EG.check_edl(edl_flash, grammar, creative_mode="editorial")
        self.assertFalse(chk_flash["pass"])
        self.assertTrue(any("频闪" in r for r in chk_flash["fail_reasons"]), chk_flash["fail_reasons"])

        # editorial select_cuts 遇到 >8s 超长段自动从候选安全破开防止死屏
        long_cands = [
            {"time_sec": 5.0, "prio": 3, "action_peak": True},
            {"time_sec": 10.5, "prio": 1},
        ]
        b_long = EG.plan_shot_budget(14.0, grammar, creative_mode="editorial")
        plan_long = EG.select_cuts(long_cands, b_long, grammar, creative_mode="editorial")
        self.assertLessEqual(plan_long["stats"]["max_sec"], EG.EDITORIAL_MAX_SHOT_SEC + 1e-6, plan_long)


class TestW1LayeredThreeLayerExportsAndOTIO(unittest.TestCase):
    """验证 layered_cutout_over_broll 在剪映原生 / HyperFrames / OTIO 三端导出闭环与 <1 帧音画同步。"""

    def _build_layered_pipeline(self, root: Path) -> Path:
        pdir = root / "demo_proj" / "pipeline"
        pdir.mkdir(parents=True, exist_ok=True)
        norm = pdir / "01_normalized"
        norm.mkdir(parents=True, exist_ok=True)

        aroll = norm / "aroll_host.mp4"
        broll = norm / "broll_detail.mp4"
        aroll.write_bytes(b"FAKE_AROLL_VIDEO_BYTES")
        broll.write_bytes(b"FAKE_BROLL_VIDEO_BYTES")
        mask_png = pdir / "portrait_mask.png"
        Image.new("L", (64, 112), 255).save(mask_png, format="PNG")

        # 4.0s 标准 16kHz 单声道分轨（含 08_nat_sound.wav！）
        sr = 16000
        dur = 4.0
        t = np.arange(int(sr * dur), dtype=np.float32) / float(sr)
        for name, freq in (
            ("08_voice_master.wav", 220.0),
            ("08_bgm_ducked.wav", 110.0),
            ("08_nat_sound.wav", 440.0),
            ("08_sfx_master.wav", 880.0),
        ):
            _write_mono_wav(pdir / name, (0.12 * np.sin(2.0 * math.pi * freq * t)).astype(np.float32), sr)

        common.write_json(pdir / "08_mix_metrics.json", {
            "voice_master_wav": str(pdir / "08_voice_master.wav"),
            "bgm_ducked_wav": str(pdir / "08_bgm_ducked.wav"),
            "nat_sound_wav": str(pdir / "08_nat_sound.wav"),
            "sfx_master_wav": str(pdir / "08_sfx_master.wav"),
        })
        common.write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": dur,
            "locked_duration_frames": 120,
            "sentences": [
                {"id": "s1", "text": "分层人像叠实拍细节", "start_sec": 0.0, "end_sec": 2.0},
                {"id": "s2", "text": "最后看全屏收尾", "start_sec": 2.0, "end_sec": 4.0},
            ],
        })
        common.write_json(pdir / "04_edl.json", {
            "step": "04_build_edl",
            "fps": 30,
            "style_id": "style_21",
            "canvas": {"width": 1080, "height": 1920},
            "total_duration_sec": dur,
            "total_frames": 120,
            "clips": [
                {
                    "clip_id": "clip_001",
                    "track_role": "a_roll",
                    "media_path": str(aroll),
                    "source_in_sec": 0.0,
                    "source_out_sec": 2.0,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 2.0,
                    "timeline_in_frame": 0,
                    "timeline_out_frame": 60,
                    "duration_sec": 2.0,
                    "b_roll_overlay": True,
                    "layered_role": "person_over_broll",
                    "cutout": True,
                    "pip_layout": {
                        "mode": "layered_cutout_over_broll",
                        "cutout": True,
                        "single_source": False,
                        "secondary_media_path": str(broll),
                        "secondary_in_sec": 0.5,
                        "secondary_out_sec": 2.5,
                        "fg_scale": 1.25,
                        "fg_transform_x": 0.05,
                        "fg_transform_y": -0.12,
                        "outline_px": 6,
                        "outline_hex": "#FFFFFF",
                        "cutout_mask_path": str(mask_png),
                    },
                },
                {
                    "clip_id": "clip_002",
                    "track_role": "a_roll",
                    "media_path": str(aroll),
                    "source_in_sec": 2.0,
                    "source_out_sec": 4.0,
                    "timeline_in_sec": 2.0,
                    "timeline_out_sec": 4.0,
                    "timeline_in_frame": 60,
                    "timeline_out_frame": 120,
                    "duration_sec": 2.0,
                },
            ],
        })
        common.write_json(pdir / "05_subtitles.json", {
            "template_id": "style_21",
            "entries": [
                {"id": "sub_1", "text": "分层人像叠实拍细节", "keywords": ["分层人像"], "start_sec": 0.1, "end_sec": 1.9},
                {"id": "sub_2", "text": "最后看全屏收尾", "keywords": ["全屏"], "start_sec": 2.1, "end_sec": 3.8},
            ],
        })
        common.write_json(pdir / "06_packaging.json", {
            "style_id": "style_21",
            "visual_elements": [
                {
                    "id": "el_behind",
                    "kind": "center_burst_title",
                    "text_or_asset": "核心揭秘",
                    "z_layer": "behind_person",
                    "behind_person": True,
                    "z_order": 20,
                    "start_frame": 6,
                    "end_frame": 54,
                    "fg_hex": "#FFF589",
                    "stroke_hex": "#000000",
                },
                {
                    "id": "el_front",
                    "kind": "stamp_tag",
                    "text_or_asset": "干货重点",
                    "z_layer": "foreground",
                    "start_frame": 66,
                    "end_frame": 110,
                    "fg_hex": "#FFE28A",
                },
            ],
        })
        return pdir

    def test_jianying_native_exports_layered_cutout_with_matting_and_z_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_layered_pipeline(Path(td))
            st = EJN.export_native_draft(pdir, Path(td) / "jy_out")
            self.assertEqual(st["status"], "success")
            self.assertEqual(st["counts"]["layered_cutout_segments"], 1)
            self.assertEqual(st["counts"]["behind_person_text_segments"], 1)

            content = common.read_json(Path(st["draft_content"]))
            tracks = content["tracks"]
            mats_vid = {m["id"]: m for m in content["materials"]["videos"]}
            mats_txt = {m["id"]: m for m in content["materials"]["texts"]}

            video_tracks = [t for t in tracks if t["type"] == "video"]
            self.assertEqual(len(video_tracks), 2, "应导出主视频轨（底层 B-roll）与独立叠加前景人像轨")
            bg_seg0 = video_tracks[0]["segments"][0]
            fg_seg0 = video_tracks[1]["segments"][0]

            # 1) 主轨首段放底层 B-roll，叠加轨放前景 A-roll 且 render_index > 0
            self.assertIn("broll_detail.mp4", mats_vid[bg_seg0["material_id"]]["material_name"])
            self.assertIn("aroll_host.mp4", mats_vid[fg_seg0["material_id"]]["material_name"])
            self.assertEqual(bg_seg0["render_index"], 0)
            self.assertGreater(fg_seg0["render_index"], 0)

            # 2) 前景素材含 matting 抠像与描边参数，segment 含前景缩放位移
            fg_mat = mats_vid[fg_seg0["material_id"]]
            self.assertEqual(fg_mat["matting"]["flag"], 2)
            self.assertTrue(fg_mat["matting"]["enable_matting_stroke"])
            self.assertEqual(len(fg_mat["matting"]["strokes"]), 1)
            self.assertAlmostEqual(fg_seg0["clip"]["scale"]["x"], 1.25, places=3)
            self.assertAlmostEqual(fg_seg0["clip"]["transform"]["y"], -0.12, places=3)

            # 3) 中间 behind_person 展示字严格介于背景(0)与前景人像(20)之间，常规字幕高于前景(30)
            behind_segs = [
                seg for t in tracks if t["type"] == "text" for seg in t["segments"]
                if "核心揭秘" in json.loads(mats_txt[seg["material_id"]]["content"])["text"]
            ]
            sub_segs = [
                seg for t in tracks if t["type"] == "text" for seg in t["segments"]
                if "分层人像叠实拍细节" in json.loads(mats_txt[seg["material_id"]]["content"])["text"]
            ]
            self.assertEqual(len(behind_segs), 1)
            self.assertEqual(len(sub_segs), 1)
            self.assertLess(bg_seg0["render_index"], behind_segs[0]["render_index"])
            self.assertLess(behind_segs[0]["render_index"], fg_seg0["render_index"])
            self.assertLess(fg_seg0["render_index"], sub_segs[0]["render_index"])

            # 4) 离线黑盒校验零报错
            self.assertEqual(IV._verify_jianying_native_dir(pdir), [])

    def test_hyperframes_exports_three_layer_z_index_stack_and_mask_props(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_layered_pipeline(Path(td))
            st = EHF.export_hyperframes_draft(pdir)
            self.assertEqual(st["status"], "success", st)
            self.assertEqual(st["layered_cutout_count"], 1)

            draft = Path(st["draft_dir"])
            entry = draft / "index.html"
            nodes = EHF.StudioMarkup(entry).nodes

            bg_vids = [a for tag, a in nodes if tag == "video" and a.get("data-layer-role") == "background_broll"]
            fg_vids = [a for tag, a in nodes if tag == "video" and a.get("data-layer-role") == "foreground_cutout"]
            behind_gfx = [a for tag, a in nodes if tag == "div" and a.get("data-z-layer") == "behind_person"]

            self.assertEqual(len(bg_vids), 1)
            self.assertEqual(len(fg_vids), 1)
            self.assertEqual(len(behind_gfx), 1)

            # 严格三层 z-index 叠放：底层 B-roll 10 -> 中间花字 20 -> 顶层人像抠像 30
            self.assertIn("z-index:10", bg_vids[0].get("style", ""))
            self.assertIn("z-index:20", behind_gfx[0].get("style", ""))
            self.assertIn("z-index:30", fg_vids[0].get("style", ""))
            self.assertEqual(fg_vids[0].get("data-cutout"), "true")
            self.assertEqual(fg_vids[0].get("data-alpha-channel"), "true")
            self.assertIn("scale(1.2500)", fg_vids[0].get("style", ""))
            self.assertIn("mask-image:url(", fg_vids[0].get("style", ""))

            # 校验 studio_export.json 与 HTML 片段计数一致，且所有引用资产均在 draft 内真实存在
            receipt = common.read_json(draft / "studio_export.json")
            self.assertEqual(receipt["counts"]["video"], 3)  # clip_001 bg + clip_001 fg + clip_002
            with mock.patch.object(IV, "_hyperframes_cli", return_value=None):
                chk = IV._verify_hyperframes(pdir)
            self.assertEqual(chk["status"], "SKIPPED_UNAVAILABLE", chk)
            self.assertEqual(chk["errors"], ["未找到可执行 HyperFrames CLI"])

    def test_otio_exports_timeline_v1_with_layered_and_natsound_and_roundtrip_under_1_frame(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_layered_pipeline(Path(td))
            st = EOTIO.export_otio_timeline(pdir)
            self.assertEqual(st["status"], "success", st)
            self.assertTrue(st["has_layered_cutout_track"])
            self.assertTrue(st["has_nat_sound_track"])
            self.assertEqual(st["counts"]["video_tracks"], 2)
            self.assertEqual(st["counts"]["audio_tracks"], 4)  # Voice / BGM / NatSound / SFX
            self.assertEqual(st["counts"]["markers"], 4)       # 2 subtitles + 2 graphics

            rt = st["roundtrip_verification"]
            self.assertTrue(rt["ok"], rt["errors"])
            self.assertLess(rt["duration_drift_frames"], 1.0)
            self.assertLess(rt["av_sync_drift_frames"], 1.0)

            doc = common.read_json(Path(st["otio_path"]))
            self.assertEqual(doc["OTIO_SCHEMA"], "Timeline.1")
            track_map = {t["name"]: t for t in doc["tracks"]["children"]}
            self.assertIn("V1_Main", track_map)
            self.assertIn("V2_Layered_Cutout_FG", track_map)
            self.assertIn("A1_Voice", track_map)
            self.assertIn("A2_BGM", track_map)
            self.assertIn("A3_NatSound", track_map)
            self.assertIn("A4_SFX", track_map)

            # 校验 V2 前景抠像元数据与 behind_person Marker
            v2_clips = [c for c in track_map["V2_Layered_Cutout_FG"]["children"] if c["OTIO_SCHEMA"] == "Clip.2"]
            self.assertEqual(len(v2_clips), 1)
            self.assertTrue(v2_clips[0]["metadata"]["cutout"])
            self.assertAlmostEqual(v2_clips[0]["metadata"]["fg_scale"], 1.25)
            self.assertEqual(track_map["A3_NatSound"]["metadata"]["source_file"], "08_nat_sound.wav")

            markers = doc["tracks"]["markers"]
            self.assertTrue(any(m["metadata"].get("marker_kind") == "subtitle" for m in markers))
            self.assertTrue(any(m["metadata"].get("behind_person") is True and m["metadata"].get("z_order") == 20 for m in markers))

            # 负例：故意将人声轨时长缩短 5 帧，verify_otio_roundtrip 必须 FAIL 拦截音画不同步
            bad_doc = json.loads(json.dumps(doc))
            for trk in bad_doc["tracks"]["children"]:
                if trk["name"] == "A1_Voice":
                    trk["children"][0]["source_range"]["duration"]["value"] = 115.0
            bad_rt = EOTIO.verify_otio_roundtrip(bad_doc, expected_duration_sec=4.0, fps=30.0)
            self.assertFalse(bad_rt["ok"])
            self.assertGreaterEqual(bad_rt["av_sync_drift_frames"], 5.0)

    def test_layered_cutout_preserves_zero_fg_transform_y_across_all_three_exporters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_layered_pipeline(Path(td))
            edl_p = pdir / "04_edl.json"
            edl_doc = common.read_json(edl_p)
            edl_doc["clips"][0]["pip_layout"]["fg_transform_x"] = 0.0
            edl_doc["clips"][0]["pip_layout"]["fg_transform_y"] = 0.0
            common.write_json(edl_p, edl_doc)

            # 1) 剪映原生：fg_transform_y=0.0 不得被 falsy 覆写为 -0.10
            st_jy = EJN.export_native_draft(pdir, Path(td) / "jy_zero_ty")
            content_jy = common.read_json(Path(st_jy["draft_content"]))
            video_tracks = [t for t in content_jy["tracks"] if t["type"] == "video"]
            fg_seg = video_tracks[1]["segments"][0]
            self.assertEqual(fg_seg["clip"]["transform"]["y"], 0.0)

            # 2) HyperFrames：data-fg-ty 与 translate 均保留 0.0
            st_hf = EHF.export_hyperframes_draft(pdir)
            nodes_hf = EHF.StudioMarkup(Path(st_hf["draft_dir"]) / "index.html").nodes
            fg_vids = [a for tag, a in nodes_hf if tag == "video" and a.get("data-layer-role") == "foreground_cutout"]
            self.assertEqual(fg_vids[0]["data-fg-ty"], "0.0000")
            self.assertIn("translate(0.00%, 0.00%)", fg_vids[0]["style"])

            # 3) OTIO：V2 前景元数据 fg_transform_y 保留 0.0
            st_otio = EOTIO.export_otio_timeline(pdir)
            doc_otio = common.read_json(Path(st_otio["otio_path"]))
            v2_trk = next(t for t in doc_otio["tracks"]["children"] if t["name"] == "V2_Layered_Cutout_FG")
            v2_clip = next(c for c in v2_trk["children"] if c["OTIO_SCHEMA"] == "Clip.2")
            self.assertEqual(v2_clip["metadata"]["fg_transform_y"], 0.0)


class TestW1RedlinesAndNoHeavyDeps(unittest.TestCase):
    """验证 W1.3 全部修改/新增脚本严守零隐私路径、零 PyTorch 重依赖红线。"""

    TARGET_FILES = (
        SCRIPTS_DIR / "step2_transcribe.py",
        SCRIPTS_DIR / "step4_build_edl.py",
        SCRIPTS_DIR / "edit_grammar.py",
        SCRIPTS_DIR / "export_jianying_native.py",
        SCRIPTS_DIR / "export_hyperframes.py",
        SCRIPTS_DIR / "export_otio.py",
    )

    def test_no_private_paths_or_torch_imports(self) -> None:
        private_prefixes = ("/" + "Users/", "/home/")
        for p in self.TARGET_FILES:
            src = p.read_text(encoding="utf-8")
            for pfx in private_prefixes:
                self.assertNotIn(pfx, src, msg=f"{p.name} 不得包含个人家目录路径前缀 {pfx!r}")
            self.assertNotIn("import torch", src, msg=f"{p.name} 不得引入 PyTorch 重依赖")
            self.assertNotIn("from torch", src, msg=f"{p.name} 不得引入 PyTorch 重依赖")


if __name__ == "__main__":
    unittest.main()
