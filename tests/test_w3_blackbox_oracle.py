#!/usr/bin/env python3
"""
Wave 3 (W3.1) 真黑盒独立验证器 + 轻量感知客观裁判 + 黄金基准打榜器单元测试。

覆盖范围：
1. 切断 final_bbox 自证回路硬用例（字幕实渲染故意右偏 60px + 伪造居中 final_bbox -> 必抓漂移 FAIL）
2. 语音感知质量客观裁判（清晰人声 vs 混响噪声显著拉开差距 + DNSMOS ONNX mock 路由与失败回退）
3. 跨镜 CIE ΔE2000 色彩连续性（3200K↔6000K 跳色 FAIL vs 对齐 PASS + 肤色违规检出）
4. 画外配音 B-roll 多帧正面大脸张嘴穿帮检测（张嘴 FAIL vs 闭嘴 PASS vs A-roll 不误伤 + 不可用三态）
5. qa_inspector 集成、blackbox_perceptual_checks 落盘、大白话防泄漏与旧 mock 兼容性
6. dev_tools/eval_benchmark.py 隔离无 forensic/ 模式打榜与可选 DOVER/NISQA v2 优雅降级
7. 零重型 ML、零隐私路径、零跨版本废弃参数红线静态守卫
"""

from __future__ import annotations

import ast
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
DEV_TOOLS_DIR = REPO_ROOT / "dev_tools"
for _p in (str(SCRIPTS_DIR), str(DEV_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import ASSETS_DIR, DELIVERABLE_META_RE, write_json
import independent_verifier as IV
import qa_inspector as QA
import vision_backend as VB
import eval_benchmark as EB


def _write_wav_16k(path: Path, samples: np.ndarray, sr: int = 16000) -> Path:
    clipped = np.clip(samples.astype(np.float32), -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _synth_clean_speech_16k(duration_sec: float = 4.0, sr: int = 16000) -> np.ndarray:
    """合成带清晰音节停顿与自然谐波共振峰的干净语音波形。"""
    n = int(round(duration_sec * sr))
    y = np.zeros(n, dtype=np.float32)
    bursts = [(0.15, 0.65), (1.10, 1.65), (2.10, 2.65), (3.05, 3.55)]
    for t0, t1 in bursts:
        i0, i1 = int(t0 * sr), min(n, int(t1 * sr))
        if i0 >= n or i1 <= i0 + 8:
            continue
        t = np.arange(i1 - i0, dtype=np.float32) / float(sr)
        f0 = 165.0 + 18.0 * np.sin(2.0 * np.pi * 2.5 * t)
        phase = 2.0 * np.pi * np.cumsum(f0) / float(sr)
        sig = (
            0.48 * np.sin(phase)
            + 0.28 * np.sin(2.0 * phase)
            + 0.16 * np.sin(3.0 * phase)
            + 0.08 * np.sin(5.0 * phase)
            + 0.04 * np.sin(7.0 * phase)
        )
        env = np.hanning(len(t)).astype(np.float32) ** 0.35
        y[i0:i1] += (0.38 * sig * env).astype(np.float32)
    return y


def _synth_reverb_noisy_speech_16k(clean: np.ndarray, sr: int = 16000) -> np.ndarray:
    """将干净语音施加物理归一化房间晚期混响 (RT60≈0.75s) + 明显宽带底噪退化。"""
    rng = np.random.default_rng(20261202)
    rir_len = int(0.65 * sr)
    t_rir = np.arange(rir_len, dtype=np.float32) / float(sr)
    decay = np.exp(-6.91 * t_rir / 0.75).astype(np.float32)
    tail = rng.standard_normal(rir_len - 1).astype(np.float32) * decay[1:]
    tail = tail / (float(np.sqrt(np.sum(tail ** 2))) + 1e-12) * 1.15
    rir = np.concatenate([np.array([1.0], dtype=np.float32), tail])
    wet = np.convolve(clean, rir, mode="full")[: len(clean)].astype(np.float32)
    noise = rng.standard_normal(len(clean)).astype(np.float32) * 0.035
    return np.clip(wet + noise, -1.0, 1.0).astype(np.float32)


def _render_subtitle_mp4(
    out_mp4: Path,
    *,
    text: str,
    center_x: int,
    center_y: int = 1320,
    duration_sec: float = 1.6,
    wav_path: Path | None = None,
) -> Path:
    """用 PIL + FFmpeg 渲染真实 1080x1920 字幕短视频（零废弃滤镜与参数）。"""
    img = Image.new("RGB", (1080, 1920), (26, 30, 38))
    draw = ImageDraw.Draw(img)
    font_candidates = [
        ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf",
        ASSETS_DIR / "fonts" / "SourceHanSansCN-Bold.otf",
        ASSETS_DIR / "fonts" / "NotoSansCJKsc-Bold.otf",
    ]
    font_path = next((p for p in font_candidates if p.is_file()), None)
    if font_path is not None:
        font = ImageFont.truetype(str(font_path), 54)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        tw, th = right - left, bottom - top
        dx = int(round(center_x - tw / 2.0 - left))
        dy = int(round(center_y - th / 2.0 - top))
        draw.text(
            (dx, dy),
            text,
            font=font,
            fill=(255, 255, 255),
            stroke_width=3,
            stroke_fill=(10, 12, 16),
        )
    else:
        # 兜底：绘制精确以 center_x 为中心的高对比字符笔画块组
        glyph_w, glyph_h, gap, count = 42, 62, 10, 8
        total_w = count * glyph_w + (count - 1) * gap
        x_start = int(round(center_x - total_w / 2.0))
        y_top = int(round(center_y - glyph_h / 2.0))
        for i in range(count):
            gx = x_start + i * (glyph_w + gap)
            draw.rectangle([gx, y_top, gx + glyph_w, y_top + glyph_h], fill=(255, 255, 255))
            draw.rectangle([gx + 8, y_top + 12, gx + glyph_w - 8, y_top + glyph_h - 12], fill=(26, 30, 38))

    frame_png = out_mp4.with_suffix(".frame.png")
    img.save(frame_png)
    if wav_path is not None and wav_path.is_file():
        audio_args = ["-i", str(wav_path)]
    else:
        audio_args = ["-f", "lavfi", "-i", f"sine=f=330:d={duration_sec:.2f}:r=48000"]

    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-loop", "1", "-framerate", "30", "-i", str(frame_png),
            *audio_args,
            "-t", f"{duration_sec:.2f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(out_mp4),
        ],
        check=True,
    )
    frame_png.unlink(missing_ok=True)
    return out_mp4


def _render_two_shot_color_mp4(
    out_mp4: Path,
    rgb1: tuple[int, int, int],
    rgb2: tuple[int, int, int],
    shot_dur: float = 1.0,
) -> Path:
    """用 PIL + FFmpeg 拼接两段不同色温/色彩的 1080x1920 实景帧测试视频。"""
    p1 = out_mp4.with_suffix(".s1.png")
    p2 = out_mp4.with_suffix(".s2.png")
    v1 = out_mp4.with_suffix(".s1.mp4")
    v2 = out_mp4.with_suffix(".s2.mp4")
    cat_list = out_mp4.with_suffix(".concat.txt")

    Image.new("RGB", (360, 640), rgb1).save(p1)
    Image.new("RGB", (360, 640), rgb2).save(p2)
    for png, seg in ((p1, v1), (p2, v2)):
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-loop", "1", "-framerate", "30", "-i", str(png),
                "-f", "lavfi", "-i", f"sine=f=330:d={shot_dur:.2f}:r=48000",
                "-t", f"{shot_dur:.2f}",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                str(seg),
            ],
            check=True,
        )
    cat_list.write_text(f"file '{v1.name}'\nfile '{v2.name}'\n", encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", str(cat_list),
            "-c", "copy", str(out_mp4),
        ],
        check=True,
    )
    for tmp_p in (p1, p2, v1, v2, cat_list):
        tmp_p.unlink(missing_ok=True)
    return out_mp4


class TestW3BlackboxOracle(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w3_test_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    # ── 1. 必测硬用例：切断 final_bbox 自证回路（故意右偏 60px + 伪造居中 final_bbox）──

    def test_subtitle_fullframe_catches_60px_right_shift_despite_forged_centered_final_bbox(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        shifted_mp4 = _render_subtitle_mp4(
            self.root / "shifted_60px.mp4",
            text="现切鲜羊排不隔夜",
            center_x=600,  # 画布中心 540px，故意右偏 +60px
            center_y=1320,
            duration_sec=1.6,
        )
        # 故意伪造 05_subtitles.json 里完全居中的 final_bbox=[340, 1280, 740, 1360] (中心X=540)
        forged_subs_list = self.root / "05_subtitles_forged_list.json"
        write_json(forged_subs_list, {
            "entries": [{
                "id": "sub_1",
                "text": "现切鲜羊排不隔夜",
                "start_sec": 0.1,
                "end_sec": 1.5,
                "final_bbox": [340, 1280, 740, 1360],
            }],
        })
        forged_subs_dict = {
            "entries": [{
                "id": "sub_1",
                "text": "现切鲜羊排不隔夜",
                "start_sec": 0.1,
                "end_sec": 1.5,
                "final_bbox": {"x": 340, "y": 1280, "w": 400, "h": 80},
            }],
        }

        # (a) 纯 NumPy 前景掩膜回退路径（即使 OCR 不可用，也必须精准检出 60px 漂移！）
        with mock.patch.object(
            VB, "run_ocr",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "texts": []},
        ), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            res_np = IV.verify_subtitles_independent_fullframe(shifted_mp4, forged_subs_list)
            self.assertFalse(res_np["passed"], f"未抓出 60px 伪造偏移: {res_np}")
            self.assertEqual(res_np["status"], "FAIL")
            self.assertTrue(res_np["blackbox_geometry_drift_detected"])
            self.assertGreaterEqual(res_np["max_claimed_vs_measured_drift_px"], 45.0)
            self.assertIn("numpy_foreground_mask", res_np["localization_backends"])

            # 同时验证 dict 格式 final_bbox 同样被抓出
            res_dict = IV.verify_subtitles_independent_fullframe(shifted_mp4, forged_subs_dict)
            self.assertFalse(res_dict["passed"])
            self.assertTrue(res_dict["blackbox_geometry_drift_detected"])

        # (b) 全帧 OCR 路径（返回真实右偏 60px 的归一化框 x=400/1080, w=400/1080）
        fake_ocr_shifted = {
            "ok": True,
            "status": "ok",
            "backend": "apple_vision",
            "width": 1080,
            "height": 1920,
            "texts": [{
                "text": "现切鲜羊排不隔夜",
                "confidence": 0.99,
                "bbox": {"x": 400.0 / 1080.0, "y": 1285.0 / 1920.0, "w": 400.0 / 1080.0, "h": 70.0 / 1920.0},
            }],
        }
        with mock.patch.object(VB, "run_ocr", return_value=fake_ocr_shifted), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            res_ocr = IV.verify_subtitles_independent_fullframe(shifted_mp4, forged_subs_list)
            self.assertFalse(res_ocr["passed"])
            self.assertTrue(res_ocr["blackbox_geometry_drift_detected"])
            self.assertGreaterEqual(res_ocr["max_claimed_vs_measured_drift_px"], 55.0)
            self.assertIn("ocr:apple_vision", res_ocr["localization_backends"])

        # (c) 对照组：真实居中渲染 (center_x=540) + 居中 final_bbox=[340, 1280, 740, 1360] -> PASS
        centered_mp4 = _render_subtitle_mp4(
            self.root / "centered_ok.mp4",
            text="现切鲜羊排不隔夜",
            center_x=540,
            center_y=1320,
            duration_sec=1.6,
        )
        with mock.patch.object(
            VB, "run_ocr",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "texts": []},
        ), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            res_ok = IV.verify_subtitles_independent_fullframe(centered_mp4, forged_subs_list)
            self.assertTrue(res_ok["passed"], f"居中对照组意外失败: {res_ok}")
            self.assertEqual(res_ok["status"], "PASS")
            self.assertFalse(res_ok["blackbox_geometry_drift_detected"])
            self.assertLessEqual(res_ok["max_claimed_vs_measured_drift_px"], 15.0)

    # ── 2. 轻量语音感知客观打分：清晰 vs 混响噪声 + ONNX mock 路由 ──

    def test_speech_perceptual_quality_signal_proxy_and_onnx_routing(self) -> None:
        clean_y = _synth_clean_speech_16k(duration_sec=4.0)
        degraded_y = _synth_reverb_noisy_speech_16k(clean_y)
        clean_wav = _write_wav_16k(self.root / "clean.wav", clean_y)
        bad_wav = _write_wav_16k(self.root / "reverb_noisy.wav", degraded_y)

        # 确保走 signal_proxy（屏蔽本机可能已装的 DNSMOS 模型）
        with mock.patch.object(IV, "discover_dnsmos_model", return_value=None):
            res_clean = IV.measure_speech_perceptual_quality(clean_wav)
            res_bad = IV.measure_speech_perceptual_quality(bad_wav)

        self.assertEqual(res_clean["backend"], "signal_proxy")
        self.assertEqual(res_bad["backend"], "signal_proxy")
        self.assertTrue(res_clean["passed"], f"清晰语音未通过: {res_clean}")
        self.assertGreaterEqual(res_clean["ovrl"], 3.6)
        self.assertGreaterEqual(res_clean["bak"], 3.9)

        self.assertFalse(res_bad["passed"], f"混响噪声毒丸意外通过: {res_bad}")
        self.assertGreaterEqual(res_clean["ovrl"] - res_bad["ovrl"], 0.8)
        self.assertGreaterEqual(res_clean["bak"] - res_bad["bak"], 1.0)
        self.assertGreater(
            res_bad["metrics"]["reverb_tail_ratio"],
            res_clean["metrics"]["reverb_tail_ratio"],
        )

        # Mock DNSMOS P.835 ONNX 路由：验证自动发现 SVS_DNSMOS_ONNX + CPU 推理 + 阈值判定 + 异常回退
        fake_onnx = self.root / "dnsmos_mock.onnx"
        fake_onnx.write_bytes(b"fake-onnx-header")

        class _FakeInput:
            def __init__(self) -> None:
                self.name = "input_1"
                self.shape = [1, 144160]

        def _make_fake_ort(score_triplet: list[float], raise_err: bool = False) -> types.ModuleType:
            mod = types.ModuleType("onnxruntime")

            class _FakeSession:
                def __init__(self, path: str, providers: list[str] | None = None) -> None:
                    self.path = path
                    self.providers = providers or []
                    if raise_err:
                        raise RuntimeError("simulated onnx load failure")

                def get_inputs(self) -> list[_FakeInput]:
                    return [_FakeInput()]

                def run(self, _out_names, feed_dict):
                    arr = next(iter(feed_dict.values()))
                    assert arr.shape == (1, 144160)
                    return [np.array([score_triplet], dtype=np.float32)]

            mod.InferenceSession = _FakeSession  # type: ignore[attr-defined]
            return mod

        with mock.patch.dict(os.environ, {"SVS_DNSMOS_ONNX": str(fake_onnx)}):
            with mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_ort([4.35, 4.45, 4.25])}):
                res_onnx_ok = IV.measure_speech_perceptual_quality(clean_wav)
                self.assertEqual(res_onnx_ok["backend"], "dnsmos_onnx")
                self.assertTrue(res_onnx_ok["passed"])
                self.assertAlmostEqual(res_onnx_ok["ovrl"], 4.25, places=2)
                self.assertAlmostEqual(res_onnx_ok["bak"], 4.45, places=2)

            with mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_ort([3.20, 3.10, 3.05])}):
                res_onnx_fail = IV.measure_speech_perceptual_quality(clean_wav)
                self.assertEqual(res_onnx_fail["backend"], "dnsmos_onnx")
                self.assertFalse(res_onnx_fail["passed"])

            with mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_ort([4.0, 4.0, 4.0], raise_err=True)}):
                res_fallback = IV.measure_speech_perceptual_quality(clean_wav)
                self.assertEqual(res_fallback["backend"], "signal_proxy")
                self.assertIn("onnx_unavailable_or_failed", res_fallback["fallback_reason"])

    def test_dnsmos_p835_bgm_separation_calibration_and_pure_tone_bypass(self) -> None:
        """验证 DNSMOS P.835 真实标尺门槛、混入 BGM 分轨评人声+终混防削波拦截、以及纯正弦测试音豁免。"""
        clean_y = _synth_clean_speech_16k(duration_sec=3.0)
        pdir = self.root / "bgm_sep_pipe"
        pdir.mkdir(parents=True, exist_ok=True)
        voice_wav = _write_wav_16k(pdir / "08_voice_master.wav", clean_y)
        _write_wav_16k(pdir / "08_bgm_ducked.wav", np.zeros_like(clean_y))
        final_wav = _write_wav_16k(pdir / "final_mix.wav", clean_y)

        # 构造模拟标准 sig_bak_ovr.onnx（>=50KB 触发官方 P.835 二阶多项式与 P.835 标尺门槛 2.8/3.2）
        fake_p835 = self.root / "sig_bak_ovr.onnx"
        fake_p835.write_bytes(b"0" * 60_000)

        class _FakeInput:
            name = "input_1"
            shape = [1, 144160]

        def _make_fake_p835_ort(raw_triplet: list[float]) -> types.ModuleType:
            mod = types.ModuleType("onnxruntime")

            class _FakeSession:
                def __init__(self, path: str, providers: list[str] | None = None) -> None:
                    self.path = path

                def get_inputs(self):
                    return [_FakeInput()]

                def run(self, _out_names, feed_dict):
                    return [np.array([raw_triplet], dtype=np.float32)]

            mod.InferenceSession = _FakeSession  # type: ignore[attr-defined]
            return mod

        # 1) 模拟微软 sig_bak_ovr.onnx 输出典型广播级干净中文人声原始值（二阶校准后 SIG≈3.64, BAK≈4.04, OVRL≈3.34）
        with mock.patch.dict(os.environ, {"SVS_DNSMOS_ONNX": str(fake_p835)}), \
             mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_p835_ort([4.15, 4.10, 3.85])}):
            audio_ctx_ok = {"y16": clean_y, "audio_48k": np.column_stack([clean_y, clean_y])}
            res_ok = IV._evaluate_pipeline_speech_quality(final_wav, pdir, audio_ctx_ok)
            self.assertEqual(res_ok["backend"], "dnsmos_onnx")
            self.assertTrue(res_ok["p835_polyfit_applied"])
            self.assertEqual(res_ok["evaluated_source"], "voice_master_bgm_separated")
            self.assertEqual(res_ok["thresholds"]["ovrl_min"], IV.DNSMOS_P835_ONNX_OVRL_MIN)
            self.assertEqual(res_ok["thresholds"]["bak_min"], IV.DNSMOS_P835_ONNX_BAK_MIN)
            self.assertTrue(res_ok["passed"], f"合格广播人声经 P.835 校准后意外失败: {res_ok}")

            # 终混发生严重硬削波时，即使人声分轨高分也必须硬判 FAIL
            clipped_ctx = {"y16": clean_y, "audio_48k": np.ones((len(clean_y), 2), dtype=np.float32)}
            res_clip = IV._evaluate_pipeline_speech_quality(final_wav, pdir, clipped_ctx)
            self.assertFalse(res_clip["passed"])
            self.assertTrue(res_clip.get("final_mix_clipping_violation"))

        # 2) 模拟高噪/混响毒丸（二阶校准后 OVRL≈1.85, BAK≈2.10）仍被 P.835 校准门槛 100% 拦下
        with mock.patch.dict(os.environ, {"SVS_DNSMOS_ONNX": str(fake_p835)}), \
             mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_p835_ort([2.2, 2.0, 1.8])}):
            res_bad = IV.measure_speech_perceptual_quality(voice_wav)
            self.assertEqual(res_bad["backend"], "dnsmos_onnx")
            self.assertFalse(res_bad["passed"])

        # 3) 纯正弦测试音跳过仅针对人声训练的 DNSMOS ONNX
        t_sine = np.arange(16000 * 3, dtype=np.float32) / 16000.0
        pure_sine = (0.35 * np.sin(2.0 * np.pi * 400.0 * t_sine)).astype(np.float32)
        sine_wav = _write_wav_16k(self.root / "pure_sine.wav", pure_sine)
        with mock.patch.dict(os.environ, {"SVS_DNSMOS_ONNX": str(fake_p835)}), \
             mock.patch.dict(sys.modules, {"onnxruntime": _make_fake_p835_ort([1.0, 1.0, 1.0])}):
            res_sine = IV.measure_speech_perceptual_quality(sine_wav)
            self.assertTrue(res_sine["is_pure_tone"])
            self.assertEqual(res_sine["backend"], "signal_proxy")
            self.assertIn("pure_tone", res_sine["fallback_reason"])

    def test_real_local_dnsmos_onnx_if_installed(self) -> None:
        """若本机已安装官方 sig_bak_ovr.onnx，实测缓存复用与混响高噪毒丸精确拦截。"""
        model_p = IV.SVS_HOME_DIR / "models" / "dnsmos" / "sig_bak_ovr.onnx"
        if not model_p.is_file():
            self.skipTest("本机未安装外置 dnsmos/sig_bak_ovr.onnx")
        clean_y = _synth_clean_speech_16k(duration_sec=3.0)
        degraded_y = _synth_reverb_noisy_speech_16k(clean_y)
        bad_wav = _write_wav_16k(self.root / "real_bad.wav", degraded_y)
        IV._DNSMOS_SESSION_CACHE.clear()
        res1 = IV.measure_speech_perceptual_quality(bad_wav, model_path=model_p)
        res2 = IV.measure_speech_perceptual_quality(bad_wav, model_path=model_p)
        self.assertEqual(res1["backend"], "dnsmos_onnx")
        self.assertTrue(res1["p835_polyfit_applied"])
        self.assertFalse(res1["passed"])
        self.assertEqual(res1["ovrl"], res2["ovrl"])
        self.assertEqual(len(IV._DNSMOS_SESSION_CACHE), 1)

    # ── 3. 跨镜 CIE ΔE2000 色差跳变与肤色合规 ──

    def test_cross_shot_color_continuity_delta_e2000_and_skin_sector(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        # 3200K 暖偏 -> 6000K 冷偏硬切（ΔE2000 远超 6.0）
        jump_mp4 = _render_two_shot_color_mp4(
            self.root / "wb_jump.mp4",
            rgb1=(215, 176, 128),
            rgb2=(150, 178, 218),
            shot_dur=1.0,
        )
        # 对齐两镜（ΔE2000 < 2.0）
        aligned_mp4 = _render_two_shot_color_mp4(
            self.root / "wb_aligned.mp4",
            rgb1=(178, 172, 166),
            rgb2=(174, 171, 168),
            shot_dur=1.0,
        )

        with mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            res_jump = IV.verify_cross_shot_color_continuity(jump_mp4, cut_times_sec=[1.0])
            self.assertFalse(res_jump["passed"], f"3200K->6000K 跳色未拦截: {res_jump}")
            self.assertEqual(res_jump["status"], "FAIL")
            self.assertGreaterEqual(res_jump["max_delta_e2000"], 15.0)
            self.assertEqual(len(res_jump["failed_cuts"]), 1)

            # 不传 cut_times_sec / edl 裸视频自动切点发现同样必须抓出跳色
            res_jump_auto = IV.verify_cross_shot_color_continuity(jump_mp4)
            self.assertFalse(res_jump_auto["passed"])
            self.assertGreaterEqual(res_jump_auto["max_delta_e2000"], 15.0)

            res_aligned = IV.verify_cross_shot_color_continuity(aligned_mp4, cut_times_sec=[1.0])
            self.assertTrue(res_aligned["passed"], f"对齐两镜误报失败: {res_aligned}")
            self.assertEqual(res_aligned["status"], "PASS")
            self.assertLess(res_aligned["max_delta_e2000"], 6.0)

        # 异常青绿人脸肤色扇区违规检出
        cyan_mp4 = _render_two_shot_color_mp4(
            self.root / "cyan_skin.mp4",
            rgb1=(60, 210, 210),
            rgb2=(62, 208, 208),
            shot_dur=1.0,
        )
        fake_face_frames = {
            "ok": True,
            "status": "ok",
            "backend": "mock",
            "frames": [{"faces": [{"bbox": {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.4}}]}],
        }
        with mock.patch.object(VB, "detect_faces", return_value=fake_face_frames):
            res_skin = IV.verify_cross_shot_color_continuity(cyan_mp4, cut_times_sec=[1.0])
            self.assertFalse(res_skin["skin_compliant"])
            self.assertGreaterEqual(res_skin["skin_sector_violations"], 1)
            self.assertFalse(res_skin["passed"])

    def test_cross_shot_color_continuity_edl_same_scene_vs_cross_role(self) -> None:
        """异源 a_roll 切 b_roll 且无 scene_id 不误杀；同 scene_id / 同源 / 连续 a_roll 跳色必抓 FAIL。"""
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        cross_mp4 = _render_two_shot_color_mp4(
            self.root / "warm_to_blue.mp4",
            rgb1=(215, 176, 128),  # 暖色人像场
            rgb2=(35, 62, 128),    # 深蓝冷调后厨/空镜
            shot_dur=1.0,
        )
        edl_cross_role = {
            "clips": [
                {
                    "clip_id": "c1", "media_path": "a_cam.mp4", "track_role": "a_roll",
                    "timeline_in_sec": 0.0, "timeline_out_sec": 1.0, "duration_sec": 1.0,
                },
                {
                    "clip_id": "c2", "media_path": "kitchen_b.mp4", "track_role": "b_roll",
                    "timeline_in_sec": 1.0, "timeline_out_sec": 2.0, "duration_sec": 1.0,
                },
            ],
        }
        edl_same_scene_id = {
            "clips": [
                {
                    "clip_id": "c1", "media_path": "a_cam.mp4", "track_role": "a_roll",
                    "scene_id": "kitchen_01",
                    "timeline_in_sec": 0.0, "timeline_out_sec": 1.0, "duration_sec": 1.0,
                },
                {
                    "clip_id": "c2", "media_path": "kitchen_b.mp4", "track_role": "b_roll",
                    "scene_id": "kitchen_01",
                    "timeline_in_sec": 1.0, "timeline_out_sec": 2.0, "duration_sec": 1.0,
                },
            ],
        }
        edl_consec_aroll = {
            "clips": [
                {
                    "clip_id": "a1", "media_path": "a_cam_1.mp4", "track_role": "a_roll",
                    "timeline_in_sec": 0.0, "timeline_out_sec": 1.0, "duration_sec": 1.0,
                },
                {
                    "clip_id": "a2", "media_path": "a_cam_2.mp4", "track_role": "a_roll",
                    "timeline_in_sec": 1.0, "timeline_out_sec": 2.0, "duration_sec": 1.0,
                },
            ],
        }
        edl_same_media = {
            "clips": [
                {
                    "clip_id": "b1", "media_path": "same_take.mp4", "track_role": "b_roll",
                    "timeline_in_sec": 0.0, "timeline_out_sec": 1.0, "duration_sec": 1.0,
                },
                {
                    "clip_id": "b2", "media_path": "same_take.mp4", "track_role": "b_roll",
                    "timeline_in_sec": 1.0, "timeline_out_sec": 2.0, "duration_sec": 1.0,
                },
            ],
        }

        with mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            res_cross = IV.verify_cross_shot_color_continuity(cross_mp4, edl=edl_cross_role, same_scene_only=True)
            self.assertTrue(res_cross["passed"], f"异源跨角色切镜不应误杀: {res_cross}")
            self.assertEqual(res_cross["status"], "PASS")
            self.assertEqual(res_cross["cuts_checked"], 0)
            self.assertEqual(res_cross["cross_scene_cuts_observed"], 1)

            res_sid = IV.verify_cross_shot_color_continuity(cross_mp4, edl=edl_same_scene_id, same_scene_only=True)
            self.assertFalse(res_sid["passed"])
            self.assertEqual(res_sid["status"], "FAIL")
            self.assertEqual(res_sid["cuts_checked"], 1)
            self.assertGreaterEqual(res_sid["max_delta_e2000"], 15.0)

            res_aroll = IV.verify_cross_shot_color_continuity(cross_mp4, edl=edl_consec_aroll, same_scene_only=True)
            self.assertFalse(res_aroll["passed"])
            self.assertEqual(res_aroll["status"], "FAIL")
            self.assertGreaterEqual(res_aroll["max_delta_e2000"], 15.0)

            res_same_m = IV.verify_cross_shot_color_continuity(cross_mp4, edl=edl_same_media, same_scene_only=True)
            self.assertFalse(res_same_m["passed"])
            self.assertEqual(res_same_m["status"], "FAIL")

    def test_run_blackbox_speech_quality_bgm_separated_pass_and_poison_fail(self) -> None:
        """带正常 BGM 成片在无 ONNX 时走人声主轨分轨校验不误杀，混响噪声毒丸与母带削波必拦 FAIL。"""
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        sr = 16000
        dur = 3.0
        clean_y = _synth_clean_speech_16k(duration_sec=dur, sr=sr)
        poison_y = _synth_reverb_noisy_speech_16k(clean_y, sr=sr)

        t = np.arange(len(clean_y), dtype=np.float32) / float(sr)
        bgm_bed = (
            0.075
            * (
                0.50 * np.sin(2.0 * np.pi * 220.0 * t)
                + 0.35 * np.sin(2.0 * np.pi * 330.0 * t)
                + 0.25 * np.sin(2.0 * np.pi * 440.0 * t)
                + 0.20 * np.sin(2.0 * np.pi * 660.0 * t)
            )
        ).astype(np.float32)
        mixed_y = np.clip(clean_y + bgm_bed, -0.95, 0.95).astype(np.float32)

        pdir = self.root / "bgm_sep_pipe"
        pdir.mkdir()
        mixed_wav = _write_wav_16k(self.root / "mixed_with_bgm.wav", mixed_y, sr=sr)
        _write_wav_16k(pdir / "08_bgm_ducked.wav", bgm_bed, sr=sr)
        _write_wav_16k(pdir / "08_voice_master.wav", clean_y, sr=sr)

        out_mp4 = _render_subtitle_mp4(
            pdir / "output_final.mp4",
            text="现切鲜羊排不隔夜",
            center_x=540,
            duration_sec=dur,
            wav_path=mixed_wav,
        )
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": dur,
            "locked_duration_frames": int(dur * 30),
            "sentences": [{"id": "s1", "text": "现切鲜羊排不隔夜", "start_sec": 0.15, "end_sec": 2.65}],
            "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.15, "frame": 5}],
        })
        write_json(pdir / "04_edl.json", {
            "fps": 30, "total_duration_sec": dur,
            "clips": [{
                "clip_id": "c1", "media_path": str(out_mp4), "track_role": "a_roll",
                "timeline_in_sec": 0.0, "timeline_out_sec": dur, "duration_sec": dur,
            }],
        })
        write_json(pdir / "05_subtitles.json", {"entries": []})
        write_json(pdir / "06_packaging.json", {"visual_elements": []})

        with mock.patch.object(IV, "discover_dnsmos_model", return_value=None), mock.patch.object(
            VB, "run_ocr",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "texts": []},
        ), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ):
            # (a) 清晰人声 + 正常 -18dB BGM 铺底 -> 分轨校验 PASS，不因 BGM 误杀
            bb_ok = IV.run_blackbox_verification(out_mp4, pipeline_dir=pdir, export_mode="mp4")
            sp_ok = bb_ok["blackbox_perceptual_checks"]["speech_perceptual_quality"]
            chk_ok = next(c for c in bb_ok["checks"] if c["id"] == "bb_speech_perceptual_quality")
            self.assertEqual(sp_ok["evaluated_source"], "voice_master_bgm_separated")
            self.assertTrue(sp_ok["passed"], f"带正常 BGM 清晰人声被误杀: {sp_ok}")
            self.assertEqual(chk_ok["status"], "PASS")

            # (b) 将 08_voice_master.wav 换成混响噪声毒丸 -> 严格拦截 FAIL
            _write_wav_16k(pdir / "08_voice_master.wav", poison_y, sr=sr)
            bb_bad = IV.run_blackbox_verification(out_mp4, pipeline_dir=pdir, export_mode="mp4")
            sp_bad = bb_bad["blackbox_perceptual_checks"]["speech_perceptual_quality"]
            chk_bad = next(c for c in bb_bad["checks"] if c["id"] == "bb_speech_perceptual_quality")
            self.assertEqual(sp_bad["evaluated_source"], "voice_master_bgm_separated")
            self.assertFalse(sp_bad["passed"], f"混响噪声人声主轨未被拦截: {sp_bad}")
            self.assertEqual(chk_bad["status"], "FAIL")

            # (c) 清晰人声主轨但成片自身发生严重混音硬削波 -> 同样拦截 FAIL
            _write_wav_16k(pdir / "08_voice_master.wav", clean_y, sr=sr)
            clipped_audio = np.ones((48000, 2), dtype=np.float32) * 0.995
            clipped_res = IV._evaluate_pipeline_speech_quality(
                out_mp4, pdir, {"y16": mixed_y, "audio_48k": clipped_audio}
            )
            self.assertEqual(clipped_res["evaluated_source"], "voice_master_bgm_separated")
            self.assertFalse(clipped_res["final_mix_clipping_ok"])
            self.assertFalse(clipped_res["passed"])
            self.assertEqual(clipped_res["status"], "FAIL")

    # ── 4. 画外配音多帧正面大脸张嘴穿帮检测 ──

    def test_voiceover_lip_flap_blackbox_detects_talking_broll_and_allows_quiet_or_aroll(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        mp4 = _render_two_shot_color_mp4(
            self.root / "broll_clip.mp4",
            rgb1=(120, 120, 120),
            rgb2=(122, 122, 122),
            shot_dur=1.0,
        )
        edl_broll = {
            "clips": [{
                "clip_id": "b1",
                "track_role": "b_roll",
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 2.0,
                "duration_sec": 2.0,
            }],
        }
        edl_aroll_only = {
            "clips": [{
                "clip_id": "a1",
                "track_role": "a_roll",
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 2.0,
                "duration_sec": 2.0,
            }],
        }

        def _make_face_seq(mouth_ratios: list[float]) -> dict:
            return {
                "ok": True,
                "status": "ok",
                "backend": "mediapipe",
                "frames": [
                    {
                        "faces": [{
                            "bbox": {"x": 0.30, "y": 0.20, "w": 0.32, "h": 0.36},
                            "mouth_open_ratio": r,
                            "confidence": 0.95,
                        }],
                    }
                    for r in mouth_ratios
                ],
            }

        # (a) B-roll 叠加大脸张嘴说话 -> FAIL + lip_flap_violation=True
        with mock.patch.object(VB, "detect_faces", return_value=_make_face_seq([0.04, 0.24, 0.05, 0.28, 0.04])):
            res_bad = IV.verify_voiceover_lip_flap_blackbox(mp4, edl=edl_broll)
            self.assertFalse(res_bad["passed"])
            self.assertEqual(res_bad["status"], "FAIL")
            self.assertTrue(res_bad["lip_flap_violation"])
            self.assertEqual(len(res_bad["violations"]), 1)

            # A-roll 正常出镜说话绝不误报
            res_aroll = IV.verify_voiceover_lip_flap_blackbox(mp4, edl=edl_aroll_only)
            self.assertTrue(res_aroll["passed"])
            self.assertFalse(res_aroll["lip_flap_violation"])
            self.assertEqual(res_aroll["segments_checked"], 0)

        # (b) B-roll 静默闭嘴 / 无张嘴 -> PASS
        with mock.patch.object(VB, "detect_faces", return_value=_make_face_seq([0.02, 0.021, 0.019, 0.022, 0.02])):
            res_quiet = IV.verify_voiceover_lip_flap_blackbox(mp4, edl=edl_broll)
            self.assertTrue(res_quiet["passed"])
            self.assertEqual(res_quiet["status"], "PASS")
            self.assertFalse(res_quiet["lip_flap_violation"])

        # (c) 视觉引擎不可用 -> 严格三态 SKIPPED_UNAVAILABLE（不伪装 PASS）
        with mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "frames": []},
        ):
            res_unavail = IV.verify_voiceover_lip_flap_blackbox(mp4, edl=edl_broll)
            self.assertEqual(res_unavail["status"], "SKIPPED_UNAVAILABLE")
            self.assertFalse(res_unavail["passed"])
            self.assertFalse(res_unavail["lip_flap_violation"])

    # ── 5. qa_inspector 集成、10_qa_report.json 落盘与大白话防泄漏 ──

    def test_qa_inspector_persists_blackbox_perceptual_checks_and_keeps_plain_cn(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        pdir = self.root / "qa_w3_pipe"
        pdir.mkdir()
        clean_wav = _write_wav_16k(self.root / "qa_clean.wav", _synth_clean_speech_16k(duration_sec=2.0))
        out_mp4 = _render_subtitle_mp4(
            pdir / "output_final.mp4",
            text="现切鲜羊排不隔夜",
            center_x=600,  # 故意偏 60px，验证 qa_inspector 门禁拦截
            center_y=1320,
            duration_sec=2.0,
            wav_path=clean_wav,
        )
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 2.0,
            "locked_duration_frames": 60,
            "sentences": [{"id": "s1", "text": "现切鲜羊排不隔夜", "start_sec": 0.1, "end_sec": 1.8}],
            "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
        })
        write_json(pdir / "04_edl.json", {
            "fps": 30,
            "total_duration_sec": 2.0,
            "total_frames": 60,
            "clips": [{
                "clip_id": "c1",
                "media_path": str(out_mp4),
                "track_role": "a_roll",
                "source_in_sec": 0.0,
                "source_out_sec": 2.0,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 2.0,
                "duration_sec": 2.0,
            }],
        })
        write_json(pdir / "05_subtitles.json", {
            "template_id": "style_01",
            "font_path": str(ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"),
            "entries": [{
                "id": "sub_1",
                "text": "现切鲜羊排不隔夜",
                "start_sec": 0.1,
                "end_sec": 1.8,
                "final_bbox": {"x": 340, "y": 1280, "w": 400, "h": 80},
            }],
        })
        write_json(pdir / "06_packaging.json", {"visual_elements": []})

        with mock.patch.object(
            VB, "run_ocr",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "texts": []},
        ), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ), mock.patch.object(IV, "discover_dnsmos_model", return_value=None):
            rep = QA.inspect_video(pdir, out_mp4, export_mode="mp4")

        self.assertIn("blackbox_perceptual_checks", rep)
        self.assertIn("blackbox_perceptual_summary", rep)
        for key in (
            "subtitle_independent_fullframe",
            "speech_perceptual_quality",
            "cross_shot_color_continuity",
            "voiceover_lip_flap",
        ):
            self.assertIn(key, rep["blackbox_perceptual_checks"])

        check_map = {c["id"]: c for c in rep["checks"]}
        # 验证旧核心检查项完好，新 4 项真黑盒检查入主并精准拦下字幕漂移
        for legacy_id in ("loudness", "black_frames", "ui_safe_zone", "forbidden_meta_text", "bb_audio_master"):
            self.assertIn(legacy_id, check_map)
        self.assertEqual(check_map["bb_subtitle_fullframe_drift"]["status"], "FAIL")
        self.assertIn("bb_subtitle_fullframe_drift", rep["blocking_checks"])
        self.assertFalse(rep["all_passed"])

        # 验证 10_qa_report.md 零黑话/内部术语/隐私路径泄漏
        qa_md = (pdir / "10_qa_report.md").read_text(encoding="utf-8")
        self.assertIsNone(
            DELIVERABLE_META_RE.search(qa_md),
            f"10_qa_report.md 命中禁词: {DELIVERABLE_META_RE.findall(qa_md)}",
        )
        self.assertEqual(check_map["forbidden_meta_text"]["status"], "PASS")

        # 兼容旧单测 mock run_blackbox_verification 返回最小 {"checks": []} 不崩溃
        pdir_mock = self.root / "qa_mock_compat"
        pdir_mock.mkdir()
        dummy_mp4 = pdir_mock / "output_final.mp4"
        dummy_mp4.write_bytes(b"0")
        write_json(pdir_mock / "03_audio_events.json", {"locked_duration_sec": 2.0, "sentences": [], "events": []})
        write_json(pdir_mock / "04_edl.json", {
            "fps": 30,
            "total_duration_sec": 2.0,
            "total_frames": 60,
            "clips": [{
                "clip_id": "c1",
                "media_path": str(dummy_mp4),
                "track_role": "a_roll",
                "source_in_sec": 0.0,
                "source_out_sec": 2.0,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 2.0,
                "timeline_in_frame": 0,
                "timeline_out_frame": 60,
                "duration_sec": 2.0,
            }],
        })
        write_json(pdir_mock / "05_subtitles.json", {"entries": []})
        write_json(pdir_mock / "06_packaging.json", {"visual_elements": []})
        with mock.patch.object(
            QA, "ffprobe_media",
            return_value={
                "format": {"duration": "2.0"},
                "streams": [
                    {"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1", "duration": "2.0"},
                    {"codec_type": "audio", "duration": "2.0"},
                ],
            },
        ), mock.patch.object(
            IV, "extract_audio_context_once",
            return_value={"r128": {"integrated_lufs": -14.0, "true_peak_dbtp": -1.5}, "long_silences": []},
        ), mock.patch.object(
            IV, "run_blackbox_verification",
            return_value={"checks": []},
        ), mock.patch.object(
            QA, "detect_black_intervals",
            return_value=("PASS", []),
        ), mock.patch.object(
            QA, "evaluate_cut_boundary_cleanliness",
            return_value=QA._mk_check("cut_boundary_cleanliness", "切点干净", "PASS", "ok", "ok"),
        ):
            rep_compat = QA.inspect_video(pdir_mock, dummy_mp4, export_mode="mp4")
            self.assertEqual(rep_compat["blackbox_perceptual_checks"], {})

    # ── 6. dev_tools/eval_benchmark.py 隔离无 forensic/ 打榜与可选 ML 优雅降级 ──

    def test_eval_benchmark_isolated_no_forensic_and_optional_ml_graceful(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        corpus = self.root / "isolated_corpus"
        raw_cat = corpus / "raw" / "catering"
        adv_noise = corpus / "adversarial" / "poison_reverb_noise"
        adv_wb = corpus / "adversarial" / "poison_log_mixed_wb"
        for d in (raw_cat, adv_noise, adv_wb):
            d.mkdir(parents=True)

        clean_wav = _write_wav_16k(self.root / "bench_clean.wav", _synth_clean_speech_16k(duration_sec=2.0))
        _render_subtitle_mp4(
            raw_cat / "clean_dish.mp4",
            text="现切鲜羊排不隔夜",
            center_x=540,
            duration_sec=1.8,
            wav_path=clean_wav,
        )
        _write_wav_16k(
            adv_noise / "noisy_reverb_speech.wav",
            _synth_reverb_noisy_speech_16k(_synth_clean_speech_16k(duration_sec=3.0)),
        )
        _render_two_shot_color_mp4(
            adv_wb / "mixed_wb_sequence.mp4",
            rgb1=(215, 176, 128),
            rgb2=(150, 178, 218),
            shot_dur=1.0,
        )
        write_json(adv_wb / "case_manifest.json", {
            "sequence_cuts_sec": [
                {"start": 0.0, "end": 1.0, "profile": "wb_3200k_warm"},
                {"start": 1.0, "end": 2.0, "profile": "wb_6000k_cool"},
            ],
        })

        out_dir = self.root / "leaderboard_out"
        with mock.patch.object(
            VB, "run_ocr",
            return_value={"ok": False, "status": "unavailable", "backend": "unavailable", "texts": []},
        ), mock.patch.object(
            VB, "detect_faces",
            return_value={"ok": True, "status": "ok", "backend": "mock", "frames": []},
        ), mock.patch.object(IV, "discover_dnsmos_model", return_value=None), mock.patch.dict(
            os.environ, {"SVS_DOVER_CMD": "", "SVS_NISQA_CMD": ""}
        ):
            res = EB.run_benchmark_evaluation(corpus, out_dir, run_optional_ml=True)

        json_p = Path(res["json_path"])
        md_p = Path(res["md_path"])
        self.assertTrue(json_p.is_file())
        self.assertTrue(md_p.is_file())

        report = json.loads(json_p.read_text(encoding="utf-8"))
        md_txt = md_p.read_text(encoding="utf-8")

        self.assertTrue(report["isolated_no_forensic_mode"])
        self.assertFalse(report["depends_on_forensic"])
        self.assertFalse(report["corpus_has_forensic_dir"])
        self.assertEqual(report["summary"]["total_cases"], 3)
        self.assertEqual(report["summary"]["raw_cases"], 1)
        self.assertEqual(report["summary"]["adversarial_cases"], 2)
        self.assertGreaterEqual(report["summary"]["adversarial_detected_count"], 2)

        # 验证可选 DOVER / NISQA v2 未安装时优雅标注 optional_not_installed 绝不崩溃
        for item in report["cases"]:
            if not item["rel_path"].endswith(".wav"):
                self.assertEqual(item["optional_ml"]["dover"]["status"], "optional_not_installed")
            self.assertEqual(item["optional_ml"]["nisqa_v2"]["status"], "optional_not_installed")

        # 确认排行榜中干净原材套件得分显著高于混响噪声与跳色毒丸套件
        by_suite = {r["suite_key"]: r["mean_composite_score"] for r in report["suite_leaderboard"]}
        self.assertGreater(by_suite["raw/catering"], by_suite["adversarial/poison_reverb_noise"])
        self.assertGreater(by_suite["raw/catering"], by_suite["adversarial/poison_log_mixed_wb"])

        # 报告内容严禁泄漏本机个人家目录路径
        home_pat = re.compile(r"/(?:" + "Users" + r"|" + "home" + r")/")
        self.assertIsNone(home_pat.search(json_p.read_text(encoding="utf-8")))
        self.assertIsNone(home_pat.search(md_txt))

    # ── 7. 零 PyTorch / 重型 ML、零隐私路径、零禁用词红线守卫 ──

    def test_redlines_zero_heavy_ml_zero_privacy_paths_and_dev_tool_placement(self) -> None:
        self.assertTrue((DEV_TOOLS_DIR / "eval_benchmark.py").is_file())
        self.assertFalse((REPO_ROOT / "short-video-studio" / "scripts" / "eval_benchmark.py").exists())

        forbidden_mods = {"torch", "torchvision", "torchaudio", "transformers", "timm", "open_clip", "clip"}
        target_files = [
            SCRIPTS_DIR / "independent_verifier.py",
            SCRIPTS_DIR / "qa_inspector.py",
            DEV_TOOLS_DIR / "eval_benchmark.py",
            Path(__file__).resolve(),
        ]
        home_marker = "/" + "Users" + "/"
        sf_marker = "Spectral" + " Flux"
        bad_ffmpeg_1 = "draw" + "text"
        bad_ffmpeg_2 = "-v" + "sync"

        for fpath in target_files:
            src = fpath.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden_mods, f"{fpath.name} 违规导入重型 ML: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden_mods, f"{fpath.name} 违规导入重型 ML: {node.module}")
                elif (
                    fpath.name in ("independent_verifier.py", "eval_benchmark.py")
                    and isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                ):
                    self.assertNotIn(bad_ffmpeg_1, node.value, f"{fpath.name} 含废弃滤镜字面量")
                    self.assertNotIn(bad_ffmpeg_2, node.value, f"{fpath.name} 含废弃参数字面量")
            self.assertNotIn(home_marker, src, f"{fpath.name} 含个人家目录绝对路径")
            if fpath.name == "independent_verifier.py":
                self.assertNotIn(sf_marker, src)


if __name__ == "__main__":
    unittest.main()
