#!/usr/bin/env python3
"""
Wave 1 (W1.1 音频工艺跃迁) 回归测试套件：
1. neural_speech_enhance：ONNX DeepFilterNet3/GTCRN 探测与优雅兜底 + STFT 维纳谱减/晚期去混响 SNR 与自然度验证；
2. step3_lock_audio：句内 >0.45s 长卡顿安全自动压缩（保留 0.18–0.22s 自然气口 + 词级时间戳精准平移）
   与 editorial 反转 Beat Hold (0.35–0.48s) / 快节奏连续叙述 0.06s 下限；
3. step8_mix_audio：高噪底 (> -28dB) 前置神经/STFT 去噪、全 24 套风格 music_cues 解锁、
   editorial 反转 Beat Hold 自动联动撤乐 (-14~-18dB, 60ms 下潜 / 120ms 抬回)、
   B-roll J/L-cut 声桥延展、脏环境声质量过滤与 08_nat_sound.wav 独立分轨导出；
4. 仓库隐私与轻量依赖红线（零个人家目录绝对路径、零 PyTorch 依赖）。
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import neural_speech_enhance
import step3_lock_audio
import step8_mix_audio

SR = step3_lock_audio.SR


def _synth_speech_burst(dur_sec: float, sr: int = SR, amp: float = 0.25, f0: float = 185.0) -> np.ndarray:
    """合成类人声谐波+包络突发段（用于可复现声学测试）。"""
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = amp * (
        0.55 * np.sin(2.0 * math.pi * f0 * t)
        + 0.28 * np.sin(2.0 * math.pi * (f0 * 3.1) * t)
        + 0.17 * np.sin(2.0 * math.pi * (f0 * 9.5) * t)
    ) * (0.68 + 0.32 * np.sin(2.0 * math.pi * 4.5 * t))
    fade = min(n // 8, int(0.015 * sr))
    if fade > 2:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        sig[:fade] *= ramp
        sig[-fade:] *= ramp[::-1]
    return sig.astype(np.float32)


def _synth_bgm(dur_sec: float, sr: int = SR, amp: float = 0.18) -> np.ndarray:
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    l_ch = amp * (
        0.50 * np.sin(2.0 * math.pi * 110.0 * t)
        + 0.30 * np.sin(2.0 * math.pi * 330.0 * t)
        + 0.20 * np.sin(2.0 * math.pi * 880.0 * t)
    )
    r_ch = amp * (
        0.48 * np.sin(2.0 * math.pi * 110.0 * t + 0.08)
        + 0.32 * np.sin(2.0 * math.pi * 330.0 * t + 0.05)
        + 0.20 * np.sin(2.0 * math.pi * 880.0 * t + 0.03)
    )
    return np.column_stack([l_ch, r_ch]).astype(np.float32)


def _make_speech_with_high_noise(dur_sec: float = 4.0, sr: int = SR, noise_std: float = 0.075) -> tuple[np.ndarray, np.ndarray]:
    """构造噪底约 -22dBFS (> -28dB) 的人声测试信号，返回 (noisy_stereo, clean_mono)。"""
    rng = np.random.default_rng(1234)
    n = int(round(dur_sec * sr))
    clean = np.zeros(n, dtype=np.float32)
    for s0, s1 in ((0.45, 1.45), (2.25, 3.35)):
        i0 = max(0, int(s0 * sr))
        i1 = min(n, int(s1 * sr))
        if i0 >= n or i1 <= i0:
            continue
        seg_len = i1 - i0
        burst = _synth_speech_burst((seg_len + 2) / float(sr), sr=sr, amp=0.36)
        clean[i0:i1] = burst[:seg_len]
    noise = rng.normal(0.0, noise_std, n).astype(np.float32)
    noisy_mono = np.clip(clean + noise, -0.98, 0.98).astype(np.float32)
    return np.column_stack([noisy_mono, noisy_mono]), clean


class TestNeuralSpeechEnhance(unittest.TestCase):
    def test_stft_fallback_improves_snr_on_high_noise_floor(self) -> None:
        noisy, clean = _make_speech_with_high_noise(dur_sec=4.0, noise_std=0.075)
        degrad = neural_speech_enhance.analyze_speech_degradation(noisy, SR)
        self.assertGreater(degrad["noise_floor_db"], -28.0)
        self.assertTrue(degrad["has_high_noise"])
        self.assertTrue(degrad["needs_enhance"])

        with mock.patch.object(neural_speech_enhance, "discover_speech_enhance_model", return_value=None):
            out, diag = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto")

        self.assertEqual(out.shape, noisy.shape)
        self.assertEqual(out.dtype, np.float32)
        self.assertTrue(diag["applied"])
        self.assertEqual(diag["backend"], "stft_wiener_dereverb")
        self.assertAlmostEqual(diag["wet_dry"], 0.80, places=3)
        for req_k in ("backend", "wet_dry", "snr_before_db", "snr_after_db", "reverb_reduction_db"):
            self.assertIn(req_k, diag)
        self.assertGreater(diag["snr_after_db"], diag["snr_before_db"] + 2.0)

        # 验证静音区间噪声 RMS 明显下降，同时语音活性段与干净源高相关（自然度不崩坏）
        sil_before = float(np.sqrt(np.mean(noisy[int(1.6 * SR) : int(2.1 * SR)] ** 2)))
        sil_after = float(np.sqrt(np.mean(out[int(1.6 * SR) : int(2.1 * SR)] ** 2)))
        self.assertLess(sil_after, sil_before * 0.65)

        sp_clean = clean[int(0.55 * SR) : int(1.35 * SR)].astype(np.float64)
        sp_out = out[int(0.55 * SR) : int(1.35 * SR), 0].astype(np.float64)
        corr = float(np.dot(sp_clean, sp_out) / max(1e-10, np.linalg.norm(sp_clean) * np.linalg.norm(sp_out)))
        self.assertGreater(corr, 0.82)

    def test_stft_dereverb_reduces_late_reverb_tail(self) -> None:
        rng = np.random.default_rng(77)
        dur = 3.2
        n = int(dur * SR)
        dry = np.zeros(n, dtype=np.float32)
        for s0, s1 in ((0.30, 0.85), (1.70, 2.25)):
            i0, i1 = int(s0 * SR), int(s1 * SR)
            dry[i0:i1] = _synth_speech_burst(s1 - s0, sr=SR, amp=0.35)[: i1 - i0]

        # 构造 RT60 ~ 0.45s、DRR ~ +3dB 的物理真实指数衰减房间冲激响应
        rir_len = int(0.45 * SR)
        t_rir = np.arange(rir_len, dtype=np.float32) / float(SR)
        rir = rng.normal(0.0, 1.0, rir_len).astype(np.float32) * np.exp(-t_rir / 0.14) * 0.012
        rir[0] = 1.0
        reverb_mono = np.convolve(dry, rir, mode="full")[:n].astype(np.float32)
        pk = float(np.max(np.abs(reverb_mono)))
        if pk > 0.9:
            reverb_mono *= 0.9 / pk

        degrad = neural_speech_enhance.analyze_speech_degradation(reverb_mono, SR)
        self.assertTrue(degrad["has_reverb"], f"应检出显著晚期混响: {degrad}")

        out, diag = neural_speech_enhance.enhance_speech_array(reverb_mono, SR, wet_dry=0.80, mode="stft")
        self.assertGreaterEqual(diag["reverb_reduction_db"], 1.5, f"混响衰减偏弱: {diag}")

        # 实测句尾后 80–240ms 拖尾相对直达语段的比值显著降低
        def _tail_to_direct(sig: np.ndarray) -> float:
            direct = float(np.sqrt(np.mean(sig[int(0.40 * SR) : int(0.80 * SR)] ** 2) + 1e-12))
            tail = float(np.sqrt(np.mean(sig[int(0.93 * SR) : int(1.10 * SR)] ** 2) + 1e-12))
            return tail / max(1e-6, direct)

        self.assertLess(_tail_to_direct(out), _tail_to_direct(reverb_mono) * 0.78)

    def test_wet_dry_zero_and_bypass_preserve_dry_signal(self) -> None:
        noisy, _ = _make_speech_with_high_noise(dur_sec=1.5, noise_std=0.06)
        out_zero, diag_zero = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.0, mode="stft")
        self.assertFalse(diag_zero["applied"])
        self.assertEqual(diag_zero["backend"], "bypass")
        self.assertTrue(np.allclose(out_zero, noisy, atol=1e-6))

        out_byp, diag_byp = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="bypass")
        self.assertFalse(diag_byp["applied"])
        self.assertTrue(np.allclose(out_byp, noisy, atol=1e-6))

    def test_onnx_discovery_and_runtime_with_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td) / "speech_enhance"
            model_dir.mkdir(parents=True)
            fake_onnx = model_dir / "deepfilternet3_cpu.onnx"
            fake_onnx.write_bytes(b"FAKE_ONNX")

            with mock.patch.dict(os.environ, {neural_speech_enhance.ENV_MODEL_KEY: str(model_dir)}):
                info = neural_speech_enhance.discover_speech_enhance_model()
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["family"], "deepfilternet3")
                self.assertEqual(info["path"], fake_onnx.resolve())

                noisy, clean = _make_speech_with_high_noise(dur_sec=1.5, noise_std=0.06)
                # 1) 模拟 onnxruntime 成功推理路径
                fake_ort = types.ModuleType("onnxruntime")

                class _FakeInput:
                    def __init__(self, name: str, shape: list) -> None:
                        self.name = name
                        self.shape = shape

                class _FakeSessionOptions:
                    intra_op_num_threads = 1

                class _GoodSession:
                    def __init__(self, *args, **kwargs) -> None:
                        pass

                    def get_inputs(self):
                        return [_FakeInput("audio", [1, None])]

                    def run(self, _out, feed):
                        x = feed["audio"]
                        return [(x * 0.5).astype(np.float32)]

                fake_ort.SessionOptions = _FakeSessionOptions
                fake_ort.InferenceSession = _GoodSession

                neural_speech_enhance._ONNX_SESSION_CACHE.clear()
                with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                     mock.patch.object(neural_speech_enhance.importlib.util, "find_spec", side_effect=lambda name: object() if name == "onnxruntime" else None):
                    out_onnx, diag_onnx = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto")
                    self.assertEqual(diag_onnx["backend"], "onnx_deepfilternet3")
                    self.assertEqual(diag_onnx["model_family"], "deepfilternet3")
                    # wet_dry=0.80 混合：0.80 * (0.5 * dry) + 0.20 * dry = 0.60 * dry
                    self.assertTrue(np.allclose(out_onnx, noisy * 0.60, atol=1e-4))

                # 2) 模拟 ONNX 签名/推理异常 -> mode="auto" 无缝回退 STFT
                class _BadSession(_GoodSession):
                    def run(self, _out, feed):
                        raise RuntimeError("unsupported_op_signature")

                fake_ort.InferenceSession = _BadSession
                neural_speech_enhance._ONNX_SESSION_CACHE.clear()
                with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                     mock.patch.object(neural_speech_enhance.importlib.util, "find_spec", side_effect=lambda name: object() if name == "onnxruntime" else None):
                    out_fb, diag_fb = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto")
                    self.assertEqual(diag_fb["backend"], "stft_wiener_dereverb")
                    self.assertIn("onnx_runtime_fallback", str(diag_fb.get("fallback_reason") or ""))
                    self.assertEqual(out_fb.shape, noisy.shape)

    def test_enhance_speech_wav_roundtrip(self) -> None:
        noisy, _ = _make_speech_with_high_noise(dur_sec=2.0, noise_std=0.07)
        with tempfile.TemporaryDirectory() as td:
            in_wav = Path(td) / "in.wav"
            out_wav = Path(td) / "out.wav"
            step3_lock_audio.save_stereo_wav_np(in_wav, noisy, SR)
            with mock.patch.object(neural_speech_enhance, "discover_speech_enhance_model", return_value=None):
                diag = neural_speech_enhance.enhance_speech_wav(in_wav, out_wav, wet_dry=0.80, mode="auto", sr=SR)
            self.assertTrue(out_wav.is_file())
            loaded, loaded_sr = step3_lock_audio.load_stereo_wav_np(out_wav)
            self.assertEqual(loaded_sr, SR)
            self.assertEqual(len(loaded), len(noisy))
            self.assertGreater(diag["snr_after_db"], diag["snr_before_db"])

    def test_continuous_no_pause_signal_not_misclassified_as_high_noise(self) -> None:
        t = np.arange(int(2.0 * SR), dtype=np.float32) / float(SR)
        cont_sine = (0.25 * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
        degrad = neural_speech_enhance.analyze_speech_degradation(np.column_stack([cont_sine, cont_sine]), SR)
        self.assertTrue(degrad["continuous_no_pause"])
        self.assertFalse(degrad["has_high_noise"])
        self.assertFalse(degrad["needs_enhance"])

    def test_streaming_4d_gtcrn_onnx_state_feedback_pure_ort(self) -> None:
        """验证纯 onnxruntime 逐帧流式 4D STFT (T=1 + recurrent caches + metadata hop) 推理路径。"""
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td) / "speech_enhance"
            model_dir.mkdir(parents=True)
            fake_gtcrn = model_dir / "gtcrn_simple.onnx"
            fake_gtcrn.write_bytes(b"FAKE_GTCRN")

            noisy, _ = _make_speech_with_high_noise(dur_sec=0.6, noise_std=0.05)
            fake_ort = types.ModuleType("onnxruntime")
            seen_states: list[float] = []

            class _FakeInput:
                def __init__(self, name: str, shape: list) -> None:
                    self.name = name
                    self.shape = shape

            class _FakeMeta:
                custom_metadata_map = {
                    "model_type": "gtcrn",
                    "sample_rate": "16000",
                    "n_fft": "512",
                    "hop_length": "256",
                }

            class _FakeSessionOptions:
                intra_op_num_threads = 1

            class _StreamingGtcrnSession:
                def __init__(self, *args, **kwargs) -> None:
                    pass

                def get_modelmeta(self):
                    return _FakeMeta()

                def get_inputs(self):
                    return [
                        _FakeInput("mix", [1, 257, 1, 2]),
                        _FakeInput("conv_cache", [2, 1, 4]),
                        _FakeInput("tra_cache", [2, 3]),
                    ]

                def run(self, _out, feed):
                    mix = feed["mix"]
                    assert mix.shape == (1, 257, 1, 2), f"unexpected mix shape: {mix.shape}"
                    c_in = feed["conv_cache"]
                    t_in = feed["tra_cache"]
                    seen_states.append(float(c_in.flat[0]))
                    return [
                        (mix * 0.5).astype(np.float32),
                        (c_in + 1.0).astype(np.float32),
                        (t_in + 0.5).astype(np.float32),
                    ]

            fake_ort.SessionOptions = _FakeSessionOptions
            fake_ort.InferenceSession = _StreamingGtcrnSession

            neural_speech_enhance._ONNX_SESSION_CACHE.clear()
            with mock.patch.dict(os.environ, {
                neural_speech_enhance.ENV_MODEL_KEY: str(model_dir),
                "SVS_SPEECH_ENHANCE_FORCE_ORT": "1",
            }), mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                 mock.patch.object(neural_speech_enhance.importlib.util, "find_spec", side_effect=lambda name: object() if name == "onnxruntime" else None):
                out_s, diag_s = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto")

            self.assertEqual(diag_s["backend"], "onnx_gtcrn")
            self.assertEqual(diag_s["model_family"], "gtcrn")
            self.assertEqual(diag_s["model_sr"], 16000)
            self.assertEqual(diag_s["inference_engine"], "onnxruntime_streaming")
            self.assertIsNone(diag_s["fallback_reason"])
            self.assertEqual(out_s.shape, noisy.shape)
            self.assertTrue(np.all(np.isfinite(out_s)))
            # 验证逐帧递推状态确实从 0, 1, 2... 连续回传而非每帧清零
            self.assertGreater(len(seen_states), 10)
            self.assertEqual(seen_states[:4], [0.0, 1.0, 2.0, 3.0])

    def test_real_local_speech_enhance_onnx_models_if_installed(self) -> None:
        """若本机已安装外置 ONNX 语音增强模型，实测端到端推理零回退且真实提升 SNR。"""
        models_dir = common.SVS_HOME_DIR / "models" / "speech_enhance"
        gtcrn_p = models_dir / "gtcrn_simple.onnx"
        dpdf_p = models_dir / "dpdfnet2_48khz_hr.onnx"
        if not gtcrn_p.is_file() and not dpdf_p.is_file():
            self.skipTest("本机未安装外置 speech_enhance ONNX 模型")

        noisy, _ = _make_speech_with_high_noise(dur_sec=2.0, noise_std=0.06)
        neural_speech_enhance._ONNX_SESSION_CACHE.clear()
        neural_speech_enhance._SHERPA_DENOISER_CACHE.clear()

        if gtcrn_p.is_file():
            # 1) 验证纯 onnxruntime 流式模式跑通真实 gtcrn_simple.onnx
            with mock.patch.dict(os.environ, {"SVS_SPEECH_ENHANCE_FORCE_ORT": "1"}):
                out_ort, diag_ort = neural_speech_enhance.enhance_speech_array(
                    noisy, SR, wet_dry=0.80, mode="onnx", model_path=gtcrn_p
                )
            self.assertEqual(diag_ort["backend"], "onnx_gtcrn")
            self.assertEqual(diag_ort["inference_engine"], "onnxruntime_streaming")
            self.assertIsNone(diag_ort["fallback_reason"])
            self.assertTrue(np.all(np.isfinite(out_ort)))
            self.assertGreater(diag_ort["snr_after_db"], diag_ort["snr_before_db"] + 1.5)

        if dpdf_p.is_file() and neural_speech_enhance._sherpa_denoiser_available("dpdfnet"):
            # 2) 验证原生 48kHz dpdfnet2_48khz_hr.onnx 端到端跑通且零双份 ORT 加载
            neural_speech_enhance._ONNX_SESSION_CACHE.clear()
            neural_speech_enhance._SHERPA_DENOISER_CACHE.clear()
            out_dp, diag_dp = neural_speech_enhance.enhance_speech_array(
                noisy, SR, wet_dry=0.80, mode="onnx", model_path=dpdf_p
            )
            self.assertEqual(diag_dp["backend"], "onnx_dpdfnet")
            self.assertEqual(diag_dp["model_sr"], 48000)
            self.assertEqual(diag_dp["inference_engine"], "sherpa_onnx_dpdfnet")
            self.assertIsNone(diag_dp["fallback_reason"])
            self.assertEqual(len(neural_speech_enhance._ONNX_SESSION_CACHE), 0)
            self.assertEqual(len(neural_speech_enhance._SHERPA_DENOISER_CACHE), 1)
            self.assertTrue(np.all(np.isfinite(out_dp)))
            self.assertGreater(diag_dp["snr_after_db"], diag_dp["snr_before_db"] + 1.5)

    def test_dpdfnet_vs_gtcrn_selection_without_sherpa_onnx(self) -> None:
        """无 sherpa_onnx 或启用 SVS_SPEECH_ENHANCE_FORCE_ORT=1 时自动跳过 dpdfnet 并选中纯 ORT 可跑的 gtcrn。"""
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "speech_enhance"
            mdir.mkdir()
            (mdir / "dpdfnet2_48khz_hr.onnx").write_bytes(b"FAKE_DPDF")
            (mdir / "gtcrn_simple.onnx").write_bytes(b"FAKE_GTCRN")
            with mock.patch.dict(os.environ, {neural_speech_enhance.ENV_MODEL_KEY: str(mdir)}):
                with mock.patch.object(neural_speech_enhance, "_sherpa_denoiser_available", return_value=True):
                    info_sh = neural_speech_enhance.discover_speech_enhance_model()
                    self.assertIsNotNone(info_sh)
                    assert info_sh is not None
                    self.assertEqual(info_sh["family"], "dpdfnet")
                    self.assertEqual(info_sh["path"].name, "dpdfnet2_48khz_hr.onnx")
                    with mock.patch.dict(os.environ, {"SVS_SPEECH_ENHANCE_FORCE_ORT": "1"}):
                        info_ort = neural_speech_enhance.discover_speech_enhance_model()
                        self.assertIsNotNone(info_ort)
                        assert info_ort is not None
                        self.assertEqual(info_ort["family"], "gtcrn")
                        self.assertEqual(info_ort["path"].name, "gtcrn_simple.onnx")
                with mock.patch.object(neural_speech_enhance, "_sherpa_denoiser_available", return_value=False):
                    info_no = neural_speech_enhance.discover_speech_enhance_model()
                    self.assertIsNotNone(info_no)
                    assert info_no is not None
                    self.assertEqual(info_no["family"], "gtcrn")
                    self.assertEqual(info_no["path"].name, "gtcrn_simple.onnx")

    def test_sherpa_onnx_runs_without_onnxruntime_and_dpdfnet_rejects_pure_ort(self) -> None:
        """仅装 sherpa_onnx 而无 onnxruntime 时仍可走原生通道；显式强制纯 ORT 跑 dpdfnet 应清晰报错/回退而非维度崩坏。"""
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td) / "speech_enhance"
            mdir.mkdir()
            fake_dpdf = mdir / "dpdfnet2_48khz_hr.onnx"
            fake_dpdf.write_bytes(b"FAKE_DPDF")
            noisy, _ = _make_speech_with_high_noise(dur_sec=0.5, noise_std=0.05)

            class _FakeRes:
                def __init__(self, arr: np.ndarray, sr: int) -> None:
                    self.samples = arr
                    self.sample_rate = sr

            class _FakeDenoiser:
                sample_rate = 48000

                def __call__(self, x: np.ndarray, sr: int) -> _FakeRes:
                    return _FakeRes((x * 0.9).astype(np.float32), sr)

            with mock.patch.dict(os.environ, {neural_speech_enhance.ENV_MODEL_KEY: str(mdir)}), \
                 mock.patch.object(neural_speech_enhance.importlib.util, "find_spec", side_effect=lambda name: object() if name == "sherpa_onnx" else None), \
                 mock.patch.object(neural_speech_enhance, "_sherpa_denoiser_available", return_value=True), \
                 mock.patch.object(neural_speech_enhance, "_get_sherpa_denoiser", return_value=_FakeDenoiser()):
                out, diag = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto")
            self.assertEqual(diag["backend"], "onnx_dpdfnet")
            self.assertEqual(diag["inference_engine"], "sherpa_onnx_dpdfnet")
            self.assertIsNone(diag["fallback_reason"])
            self.assertEqual(out.shape, noisy.shape)

            # 强制纯 ORT 指定 dpdfnet 时清晰报错，mode="auto" 干净回退 STFT
            with mock.patch.dict(os.environ, {"SVS_SPEECH_ENHANCE_FORCE_ORT": "1"}):
                with self.assertRaises(RuntimeError):
                    neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="onnx", model_path=fake_dpdf)
                _, diag_fb = neural_speech_enhance.enhance_speech_array(noisy, SR, wet_dry=0.80, mode="auto", model_path=fake_dpdf)
                self.assertEqual(diag_fb["backend"], "stft_wiener_dereverb")
                self.assertIn("sherpa_onnx", str(diag_fb.get("fallback_reason") or ""))


class TestStep3InternalPauseAndBeatHold(unittest.TestCase):
    def test_compress_internal_long_pauses_preserves_breath_and_shifts_words(self) -> None:
        rng = np.random.default_rng(101)
        dur = 3.2
        n = int(dur * SR)
        # 带轻微真实房底（-56dB）
        buf = rng.normal(0.0, 0.0012, (n, 2)).astype(np.float32)
        w1_sig = _synth_speech_burst(0.75, sr=SR, amp=0.30, f0=180.0)
        w2_sig = _synth_speech_burst(0.80, sr=SR, amp=0.30, f0=220.0)
        # 语音1: [0.15, 0.90], 长卡顿: [0.90, 2.10] (1.20s > 0.45s), 语音2: [2.10, 2.90]
        i1_s, i1_e = int(0.15 * SR), int(0.15 * SR) + len(w1_sig)
        i2_s, i2_e = int(2.10 * SR), int(2.10 * SR) + len(w2_sig)
        buf[i1_s:i1_e] += w1_sig[:, None]
        buf[i2_s:i2_e] += w2_sig[:, None]

        words = [
            {"word": "今天", "start_sec": 0.20, "end_sec": 0.52},
            {"word": "讲重点", "start_sec": 0.54, "end_sec": 0.86},
            {"word": "核心", "start_sec": 2.14, "end_sec": 2.48},
            {"word": "真相", "start_sec": 2.50, "end_sec": 2.86},
        ]
        comp, shifted_words, details = step3_lock_audio.compress_internal_long_pauses(
            buf, words, sr=SR, min_pause_sec=0.45, target_keep_sec=0.20
        )
        self.assertEqual(len(details), 1)
        d0 = details[0]
        self.assertGreaterEqual(d0["kept_pause_sec"], 0.175)
        self.assertLessEqual(d0["kept_pause_sec"], 0.225)
        self.assertGreater(d0["removed_sec"], 0.80)
        self.assertAlmostEqual(len(comp) / float(SR), dur - d0["removed_sec"], delta=0.01)

        # 卡顿前词保持原位，卡顿后词精确前移 removed_sec
        self.assertAlmostEqual(shifted_words[0]["start_sec"], 0.20, delta=0.005)
        self.assertAlmostEqual(shifted_words[1]["end_sec"], 0.86, delta=0.005)
        self.assertAlmostEqual(shifted_words[2]["start_sec"], 2.14 - d0["removed_sec"], delta=0.01)
        self.assertAlmostEqual(shifted_words[3]["end_sec"], 2.86 - d0["removed_sec"], delta=0.01)

        # 确认卡顿后新词位置对应压缩后波形里的真实语音能量（未错位、未剪破辅音）
        w2_s_new = int(shifted_words[2]["start_sec"] * SR)
        w2_e_new = int(shifted_words[3]["end_sec"] * SR)
        w2_rms_new = float(np.sqrt(np.mean(comp[w2_s_new:w2_e_new] ** 2)))
        self.assertGreater(w2_rms_new, 0.08)

        # 确认接缝附近无剧烈阶跃爆音
        seam_i = int(d0["seam_at_sec"] * SR)
        seam_win = comp[max(1, seam_i - 500) : min(len(comp), seam_i + 500), 0]
        max_step = float(np.max(np.abs(np.diff(seam_win))))
        self.assertLess(max_step, 0.03)

    def test_resolve_dynamic_pause_editorial_and_backward_compat(self) -> None:
        # 1) editorial 反转/强钩子句前 Beat Hold 在 0.35–0.48s
        p_twist, reason_twist = step3_lock_audio.resolve_dynamic_pause(
            {"emotion": "info", "text": "很多人以为降价就行"},
            {"emotion": "twist", "text": "但是真相完全相反"},
            base_pause=0.20,
            creative_mode="editorial",
        )
        self.assertGreaterEqual(p_twist, 0.35)
        self.assertLessEqual(p_twist, 0.48)
        self.assertEqual(reason_twist, "editorial_beat_hold_before_twist")

        p_hook, _ = step3_lock_audio.resolve_dynamic_pause(
            {"emotion": "info", "text": "先看这个数字"},
            {"emotion": "hook", "text": "记住这三条"},
            base_pause=0.20,
            creative_mode="editorial",
        )
        self.assertGreaterEqual(p_hook, 0.35)
        self.assertLessEqual(p_hook, 0.48)

        # 2) 快节奏连续叙述句下限适度放开至 0.06s（保持不粘字）
        p_fast, reason_fast = step3_lock_audio.resolve_dynamic_pause(
            {"emotion": "info", "text": "第一步先把流程跑通"},
            {"emotion": "info", "text": "第二步再把数据复盘"},
            base_pause=0.10,
            creative_mode="editorial",
        )
        self.assertGreaterEqual(p_fast, 0.06)
        self.assertLess(p_fast, 0.10)
        self.assertEqual(reason_fast, "tight_narrative_pace")

        # 3) 默认模式向后兼容既有 test_studio 断言
        p_pers, _ = step3_lock_audio.resolve_dynamic_pause(
            {"emotion": "info"},
            {"emotion": "persona"},
            base_pause=0.22,
            account_profile={"sample_sufficient": True, "persona_pause_sec": 0.31},
        )
        self.assertGreaterEqual(p_pers, 0.28)

        p_default_nar, _ = step3_lock_audio.resolve_dynamic_pause(
            {"emotion": "info"},
            {"emotion": "info"},
            base_pause=0.20,
        )
        self.assertAlmostEqual(p_default_nar, 0.17, places=3)

    def test_run_step3_internal_pause_compression_and_beat_hold_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src_wav = td_p / "src_voice.wav"
            bgm_wav = td_p / "bgm.wav"

            # 构造 6.0s 源录音：句1 [0.2, 3.2] 含 1.1s 句内长卡顿；句2 [3.5, 5.2] 为反转句
            rng = np.random.default_rng(202)
            src_arr = rng.normal(0.0, 0.001, (int(6.0 * SR), 2)).astype(np.float32)
            s1_a = _synth_speech_burst(0.75, sr=SR, amp=0.28, f0=180.0)
            s1_b = _synth_speech_burst(0.75, sr=SR, amp=0.28, f0=205.0)
            s2 = _synth_speech_burst(1.40, sr=SR, amp=0.28, f0=230.0)
            src_arr[int(0.30 * SR) : int(0.30 * SR) + len(s1_a)] += s1_a[:, None]
            src_arr[int(2.25 * SR) : int(2.25 * SR) + len(s1_b)] += s1_b[:, None]
            src_arr[int(3.60 * SR) : int(3.60 * SR) + len(s2)] += s2[:, None]
            step3_lock_audio.save_stereo_wav_np(src_wav, src_arr, SR)
            step3_lock_audio.save_stereo_wav_np(bgm_wav, _synth_bgm(8.0, sr=SR), SR)

            transcript = {
                "step": "02_transcribe",
                "source_type": "real_recording",
                "primary_audio": str(src_wav.resolve()),
                "segments": [
                    {
                        "id": "seg_001",
                        "start_sec": 0.20,
                        "end_sec": 3.10,
                        "text": "第一句前面卡顿了一下后面继续说",
                        "emotion": "info",
                        "source_audio": str(src_wav.resolve()),
                        "words": [
                            {"word": "第一句", "start_sec": 0.32, "end_sec": 0.98},
                            {"word": "继续说", "start_sec": 2.28, "end_sec": 2.96},
                        ],
                    },
                    {
                        "id": "seg_002",
                        "start_sec": 3.55,
                        "end_sec": 5.05,
                        "text": "但是真相和你想的完全相反",
                        "emotion": "twist",
                        "source_audio": str(src_wav.resolve()),
                        "words": [
                            {"word": "但是", "start_sec": 3.62, "end_sec": 4.00},
                            {"word": "真相相反", "start_sec": 4.05, "end_sec": 4.95},
                        ],
                    },
                ],
            }

            # 1) 开启句内压缩 + editorial 模式
            pipe_on = td_p / "pipe_on"
            pipe_on.mkdir()
            (pipe_on / "02_transcript.json").write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
            (pipe_on / "style_spectrum_applied.json").write_text(
                json.dumps({"style_id": "style_03", "creative_mode": "editorial"}),
                encoding="utf-8",
            )
            ae_on = step3_lock_audio.run_step3(
                pipe_on,
                bgm_path=bgm_wav,
                style_id="style_03",
                pause_sec=0.20,
                compress_internal_pauses=True,
            )

            sent1_on = ae_on["sentences"][0]
            self.assertGreaterEqual(len(sent1_on["compressed_internal_pauses"]), 1)
            cp0 = sent1_on["compressed_internal_pauses"][0]
            for abs_key in ("source_cut_start_sec", "source_cut_end_sec", "timeline_seam_sec"):
                self.assertIn(abs_key, cp0)
            self.assertGreater(cp0["source_cut_end_sec"], cp0["source_cut_start_sec"])
            self.assertAlmostEqual(cp0["source_cut_end_sec"] - cp0["source_cut_start_sec"], cp0["removed_sec"], delta=0.002)
            self.assertGreaterEqual(cp0["timeline_seam_sec"], sent1_on["start_sec"])
            self.assertLessEqual(cp0["timeline_seam_sec"], sent1_on["end_sec"])
            self.assertGreater(ae_on["internal_pause_compression"]["total_removed_sec"], 0.70)
            self.assertGreaterEqual(sent1_on["pause_after_sec"], 0.35)
            self.assertLessEqual(sent1_on["pause_after_sec"], 0.48)
            self.assertTrue(sent1_on.get("music_silence_drop_hint"))
            self.assertGreaterEqual(float(sent1_on.get("beat_hold_sec") or 0.0), 0.35)

            # 检查事件表包含反转 Beat Hold 与 music_silence_drop_hint 标记
            hint_events = [e for e in ae_on["events"] if e.get("music_silence_drop_hint") is True]
            self.assertGreaterEqual(len(hint_events), 1)
            self.assertTrue(any(float(e.get("beat_hold_sec") or 0.0) >= 0.35 for e in hint_events))

            # 2) 关闭句内压缩对照：句1更长且 compressed_internal_pauses 为空
            pipe_off = td_p / "pipe_off"
            pipe_off.mkdir()
            (pipe_off / "02_transcript.json").write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
            (pipe_off / "style_spectrum_applied.json").write_text(
                json.dumps({"style_id": "style_03", "creative_mode": "editorial"}),
                encoding="utf-8",
            )
            ae_off = step3_lock_audio.run_step3(
                pipe_off,
                bgm_path=bgm_wav,
                style_id="style_03",
                pause_sec=0.20,
                compress_internal_pauses=False,
            )
            sent1_off = ae_off["sentences"][0]
            self.assertEqual(sent1_off["compressed_internal_pauses"], [])
            dur_on = sent1_on["end_sec"] - sent1_on["start_sec"]
            dur_off = sent1_off["end_sec"] - sent1_off["start_sec"]
            self.assertLess(dur_on, dur_off - 0.65)
            # 确认后半句词时间戳也随压缩准确缩短
            self.assertLess(sent1_on["words"][1]["start_sec"], sent1_off["words"][1]["start_sec"] - 0.65)


class TestStep8AudioCraft(unittest.TestCase):
    def test_planned_music_cues_unlocked_for_all_24_styles(self) -> None:
        sample_cues = [
            {"type": "delay_entry", "start_sec": 0.0, "end_sec": 1.2, "depth_db": -36.0, "fade_ms": 120.0},
            {"type": "silence_drop", "start_sec": 4.0, "end_sec": 4.4, "depth_db": -16.0, "fade_in_ms": 60.0, "fade_out_ms": 120.0},
            {"type": "section_swell", "start_sec": 7.0, "end_sec": 9.0, "depth_db": 2.5, "fade_ms": 200.0},
        ]
        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            for idx in range(1, 25):
                sid = f"style_{idx:02d}"
                (pipe / "03b_director_plan.json").write_text(
                    json.dumps({"style_id": sid, "music_cues": sample_cues}),
                    encoding="utf-8",
                )
                cues_from_plan = step8_mix_audio._planned_music_cues(pipe, sid, {"style_id": sid})
                self.assertEqual(len(cues_from_plan), 3, f"{sid} 应能读取 03b_director_plan.json 的 music_cues")

                cues_from_stage = step8_mix_audio._planned_music_cues(
                    pipe,
                    sid,
                    {"style_id": sid, "kinetic_stage": {"music_cues": sample_cues[:2]}},
                )
                self.assertEqual(len(cues_from_stage), 2, f"{sid} 应能读取 kinetic_stage.music_cues")

            # 不同风格的残留 plan 不应误复用
            (pipe / "03b_director_plan.json").write_text(
                json.dumps({"style_id": "style_05", "music_cues": sample_cues}),
                encoding="utf-8",
            )
            self.assertEqual(step8_mix_audio._planned_music_cues(pipe, "style_11", {"style_id": "style_11"}), [])

    def test_apply_music_cues_asymmetric_editorial_silence_drop(self) -> None:
        bgm = _synth_bgm(4.0, sr=SR, amp=0.25)
        cue = {
            "type": "silence_drop",
            "start_sec": 1.50,
            "end_sec": 1.90,
            "depth_db": -16.0,
            "fade_in_ms": 60.0,
            "fade_out_ms": 120.0,
            "source": "editorial_twist_beat_hold",
        }
        out, metrics = step8_mix_audio.apply_music_cues_envelope(bgm, [cue], sr=SR, return_metrics=True)
        self.assertEqual(metrics["applied_count"], 1)
        self.assertAlmostEqual(metrics["min_gain_db"], -16.0, delta=0.2)
        self.assertEqual(metrics["applied_cues"][0]["fade_in_ms"], 60.0)
        self.assertEqual(metrics["applied_cues"][0]["fade_out_ms"], 120.0)

        # 验证平台段实测衰减约 -16 dB（落在 -14 ~ -18 dB）
        ref_rms = float(np.sqrt(np.mean(out[int(0.4 * SR) : int(1.0 * SR)] ** 2)))
        drop_rms = float(np.sqrt(np.mean(out[int(1.55 * SR) : int(1.85 * SR)] ** 2)))
        drop_db = 20.0 * math.log10(max(1e-8, drop_rms) / max(1e-8, ref_rms))
        self.assertLessEqual(drop_db, -14.0)
        self.assertGreaterEqual(drop_db, -18.0)

        # 验证非对称淡入淡出：start 前 80ms 已在 60ms 下潜窗外（无衰减），end 后 80ms 仍在 120ms 抬回窗内（仍有衰减）
        pre_80_rms = float(np.sqrt(np.mean(out[int(1.41 * SR) : int(1.43 * SR)] ** 2)))
        post_80_rms = float(np.sqrt(np.mean(out[int(1.97 * SR) : int(1.99 * SR)] ** 2)))
        pre_db = 20.0 * math.log10(max(1e-8, pre_80_rms) / max(1e-8, ref_rms))
        post_db = 20.0 * math.log10(max(1e-8, post_80_rms) / max(1e-8, ref_rms))
        self.assertGreater(pre_db, -0.5)
        self.assertLess(post_db, -1.5)

    def test_broll_bridge_planner_and_nat_sound_quality_filter(self) -> None:
        # 1) 源素材与时间线前后都有余量 -> 0.20–0.25s J-cut + 0.25–0.30s L-cut
        clip = {
            "timeline_in_sec": 3.0,
            "timeline_out_sec": 5.0,
            "source_in_sec": 1.0,
            "source_out_sec": 3.0,
        }
        br = step8_mix_audio.compute_broll_ambient_bridge(clip, total_dur=10.0, src_total_dur=5.0)
        self.assertIsNotNone(br)
        assert br is not None
        self.assertGreaterEqual(br["j_bridge_sec"], 0.20)
        self.assertLessEqual(br["j_bridge_sec"], 0.25)
        self.assertGreaterEqual(br["l_bridge_sec"], 0.25)
        self.assertLessEqual(br["l_bridge_sec"], 0.30)
        self.assertAlmostEqual(br["ext_tl_in"], 3.0 - br["j_bridge_sec"], places=4)
        self.assertAlmostEqual(br["ext_tl_out"], 5.0 + br["l_bridge_sec"], places=4)

        # 2) 贴边裁剪：源起点余量仅 0.08s，时间线尾余量仅 0.10s -> 严守边界绝不越界
        edge_clip = {
            "timeline_in_sec": 0.50,
            "timeline_out_sec": 1.90,
            "source_in_sec": 0.08,
            "source_out_sec": 1.48,
        }
        br_edge = step8_mix_audio.compute_broll_ambient_bridge(edge_clip, total_dur=2.00, src_total_dur=1.55)
        self.assertIsNotNone(br_edge)
        assert br_edge is not None
        self.assertAlmostEqual(br_edge["j_bridge_sec"], 0.08, places=4)
        self.assertAlmostEqual(br_edge["l_bridge_sec"], 0.07, places=4)
        self.assertGreaterEqual(br_edge["ext_tl_in"], 0.0)
        self.assertLessEqual(br_edge["ext_tl_out"], 2.00)
        self.assertGreaterEqual(br_edge["ext_src_in"], 0.0)
        self.assertLessEqual(br_edge["ext_src_out"], 1.55)

        # 3) 质量过滤：纯直流、削波失真、极低频轰鸣全部拒收；干净中高频现场动作声放行
        n = int(1.0 * SR)
        t = np.arange(n, dtype=np.float32) / float(SR)
        dc_dirty = np.full((n, 2), 0.35, dtype=np.float32)
        q_dc = step8_mix_audio.assess_nat_sound_quality(dc_dirty, SR)
        self.assertFalse(q_dc["usable"])
        self.assertIn("dc_dominant", q_dc["reasons"])

        clip_dirty = np.clip(np.sin(2.0 * math.pi * 600.0 * t) * 5.0, -1.0, 1.0).astype(np.float32)
        q_clip = step8_mix_audio.assess_nat_sound_quality(np.column_stack([clip_dirty, clip_dirty]), SR)
        self.assertFalse(q_clip["usable"])
        self.assertIn("clipping_distortion", q_clip["reasons"])

        rumble_dirty = (0.35 * np.sin(2.0 * math.pi * 45.0 * t)).astype(np.float32)
        q_rumble = step8_mix_audio.assess_nat_sound_quality(np.column_stack([rumble_dirty, rumble_dirty]), SR)
        self.assertFalse(q_rumble["usable"])
        self.assertIn("low_freq_rumble_dominant", q_rumble["reasons"])

        clean_foley = (
            0.20 * np.sin(2.0 * math.pi * 950.0 * t)
            + 0.14 * np.sin(2.0 * math.pi * 2600.0 * t)
        ).astype(np.float32)
        q_clean = step8_mix_audio.assess_nat_sound_quality(np.column_stack([clean_foley, clean_foley]), SR)
        self.assertTrue(q_clean["usable"], f"干净动作声不应被误杀: {q_clean}")

    def test_step8_end_to_end_high_noise_editorial_drop_and_nat_sound_stem(self) -> None:
        if not common.find_bin("ffmpeg"):
            self.skipTest("ffmpeg unavailable")

        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td) / "pipe"
            pipe.mkdir()
            dur = 8.0
            fps = 30

            # 1) 高噪底 (> -28dB) 人声：句1 [0.5, 3.2]，Beat Hold 停顿 [3.2, 3.62]，反转句2 [3.62, 7.2]
            rng = np.random.default_rng(55)
            n = int(dur * SR)
            v_mono = rng.normal(0.0, 0.065, n).astype(np.float32)
            for s0, s1 in ((0.50, 3.20), (3.62, 7.20)):
                i0, i1 = int(s0 * SR), int(s1 * SR)
                v_mono[i0:i1] += _synth_speech_burst(s1 - s0, sr=SR, amp=0.32)[: i1 - i0]
            v_mono = np.clip(v_mono, -0.96, 0.96)
            voice_p = pipe / "03_locked_voice.wav"
            step3_lock_audio.save_stereo_wav_np(voice_p, np.column_stack([v_mono, v_mono]), SR)

            bgm_p = pipe / "03_locked_bgm.wav"
            step3_lock_audio.save_stereo_wav_np(bgm_p, _synth_bgm(dur, sr=SR, amp=0.22), SR)

            # 2) B-roll 现场声素材：一条干净带余量的动作声 + 一条纯直流脏环境声
            t_b = np.arange(int(5.0 * SR), dtype=np.float32) / float(SR)
            good_nat_sig = (
                0.24 * np.sin(2.0 * math.pi * 1200.0 * t_b)
                + 0.16 * np.sin(2.0 * math.pi * 3100.0 * t_b)
            ).astype(np.float32)
            good_nat_wav = pipe / "broll_good_nat.wav"
            step3_lock_audio.save_stereo_wav_np(good_nat_wav, np.column_stack([good_nat_sig, good_nat_sig]), SR)

            bad_nat_wav = pipe / "broll_dirty_dc.wav"
            step3_lock_audio.save_stereo_wav_np(bad_nat_wav, np.full((int(3.0 * SR), 2), 0.45, dtype=np.float32), SR)

            (pipe / "style_spectrum_applied.json").write_text(
                json.dumps({"style_id": "style_07", "creative_mode": "editorial"}),
                encoding="utf-8",
            )
            (pipe / "03_audio_events.json").write_text(json.dumps({
                "locked_voice_wav": str(voice_p.resolve()),
                "locked_bgm_wav": str(bgm_p.resolve()),
                "locked_duration_sec": dur,
                "sentences": [
                    {
                        "id": "sent_001", "start_sec": 0.50, "end_sec": 3.20,
                        "text": "大部分人只看表面价格",
                        "pause_after_sec": 0.42, "beat_hold_sec": 0.42, "music_silence_drop_hint": True,
                    },
                    {
                        "id": "sent_002", "start_sec": 3.62, "end_sec": 7.20,
                        "text": "但是真相往往藏在细节里",
                    },
                ],
                "events": [
                    {
                        "id": "evt_001", "type": "pause_start", "time_sec": 3.20, "frame": int(3.20 * fps),
                        "sentence_id": "sent_001", "beat_hold_sec": 0.42, "music_silence_drop_hint": True,
                    },
                ],
                "bgm": {"file": str(bgm_p.resolve()), "bpm": 100.0},
            }), encoding="utf-8")
            (pipe / "04_edl.json").write_text(json.dumps({
                "style_id": "style_07",
                "clips": [
                    {
                        "clip_id": "b_good",
                        "track_role": "b_roll",
                        "keep_broll_ambient": True,
                        "ambient_audio_path": str(good_nat_wav.resolve()),
                        "timeline_in_sec": 5.0,
                        "timeline_out_sec": 6.2,
                        "source_in_sec": 1.0,
                        "source_out_sec": 2.2,
                        "source_duration_sec": 5.0,
                    },
                    {
                        "clip_id": "b_dirty",
                        "track_role": "b_roll",
                        "keep_broll_ambient": True,
                        "ambient_audio_path": str(bad_nat_wav.resolve()),
                        "timeline_in_sec": 1.2,
                        "timeline_out_sec": 2.2,
                        "source_in_sec": 0.5,
                        "source_out_sec": 1.5,
                        "source_duration_sec": 3.0,
                    },
                ],
            }), encoding="utf-8")
            (pipe / "06_packaging.json").write_text(json.dumps({
                "step": "06_packaging",
                "style_id": "style_07",
                "sfx_mode": "editorial",
                "sfx_cues": [],
            }), encoding="utf-8")

            with mock.patch.object(neural_speech_enhance, "discover_speech_enhance_model", return_value=None):
                mix = step8_mix_audio.run_step8(pipe, mix_profile="editorial")

            # 1) 高噪底 (> -28dB) 不再跳过降噪，而是触发 neural_speech_enhance
            self.assertTrue(mix["voice_denoised"])
            self.assertTrue(mix["speech_enhance"]["applied"])
            self.assertAlmostEqual(mix["speech_enhance"]["wet_dry"], 0.80, places=2)
            self.assertGreater(mix["speech_enhance"]["snr_after_db"], mix["speech_enhance"]["snr_before_db"])
            self.assertTrue((pipe / "08_mix_metrics.json").is_file())
            self.assertTrue((pipe / "08_mix_report.json").is_file())
            rep = json.loads((pipe / "08_mix_report.json").read_text(encoding="utf-8"))
            self.assertIn("speech_enhance", rep)
            self.assertIn("nat_sound_wav", rep)
            self.assertIn("broll_ambient_bridges", rep)

            # 2) editorial 反转 Beat Hold 自动合成撤乐 cue 并生效
            cue_metrics = mix["music_cue_metrics"]
            self.assertGreaterEqual(cue_metrics["applied_count"], 1)
            self.assertTrue(any(c.get("source") == "editorial_twist_beat_hold" for c in cue_metrics["applied_cues"]))
            self.assertLessEqual(cue_metrics["min_gain_db"], -14.0)
            self.assertGreaterEqual(cue_metrics["min_gain_db"], -18.0)

            ducked_bgm, _ = step3_lock_audio.load_stereo_wav_np(pipe / "08_bgm_ducked.wav")
            # 反转骤降区间 [3.26, 3.56] 应显著低于正常稳态段 [1.6, 2.4]
            bgm_ref = float(np.sqrt(np.mean(ducked_bgm[int(1.6 * SR) : int(2.4 * SR)] ** 2) + 1e-12))
            bgm_drop = float(np.sqrt(np.mean(ducked_bgm[int(3.26 * SR) : int(3.56 * SR)] ** 2) + 1e-12))
            self.assertLess(bgm_drop, bgm_ref * 0.45)

            # 3) B-roll 现场声：脏直流被拦截、干净带 J/L-cut 声桥进入并独立导出 08_nat_sound.wav
            self.assertEqual(mix["broll_ambient_mixed_count"], 1)
            self.assertEqual(len(mix["broll_ambient_rejected"]), 1)
            self.assertEqual(mix["broll_ambient_rejected"][0]["clip_id"], "b_dirty")
            self.assertEqual(len(mix["broll_ambient_bridges"]), 1)
            br0 = mix["broll_ambient_bridges"][0]
            self.assertGreaterEqual(br0["j_bridge_sec"], 0.20)
            self.assertGreaterEqual(br0["l_bridge_sec"], 0.25)

            nat_path = pipe / "08_nat_sound.wav"
            self.assertTrue(nat_path.is_file())
            self.assertEqual(mix["nat_sound_wav"], str(nat_path.resolve()))
            self.assertTrue(mix["nat_sound_has_signal"])
            nat_arr, _ = step3_lock_audio.load_stereo_wav_np(nat_path)
            self.assertEqual(len(nat_arr), len(ducked_bgm))
            # J-cut 提前入区 [4.82, 4.95] 与 L-cut 滞后延出区 [6.25, 6.42] 均有真实信号，远离区 [0.5, 1.0] 静音
            j_rms = float(np.sqrt(np.mean(nat_arr[int(4.82 * SR) : int(4.95 * SR)] ** 2)))
            l_rms = float(np.sqrt(np.mean(nat_arr[int(6.25 * SR) : int(6.42 * SR)] ** 2)))
            quiet_rms = float(np.sqrt(np.mean(nat_arr[int(0.50 * SR) : int(1.00 * SR)] ** 2)))
            self.assertGreater(j_rms, 1e-4)
            self.assertGreater(l_rms, 1e-4)
            self.assertLess(quiet_rms, 1e-5)

            # 4) 验证 08_bgm_ducked.wav 与 08_nat_sound.wav 严格正交（无 B-roll 现场声双计）：
            # BGM 仅含 110/330/880Hz，B-roll 现场声含强 3100Hz；08_bgm_ducked 在 [5.1, 6.1] 的 3100Hz 应远低于 08_nat_sound
            sl0, sl1 = int(5.1 * SR), int(6.1 * SR)
            freqs = np.fft.rfftfreq(sl1 - sl0, d=1.0 / float(SR))
            band_3k = (freqs >= 3000.0) & (freqs <= 3200.0)
            nat_3k_pow = float(np.sum(np.abs(np.fft.rfft(nat_arr[sl0:sl1, 0]))[band_3k] ** 2))
            bgm_3k_pow = float(np.sum(np.abs(np.fft.rfft(ducked_bgm[sl0:sl1, 0]))[band_3k] ** 2))
            self.assertGreater(nat_3k_pow, 1e-2)
            self.assertLess(bgm_3k_pow, nat_3k_pow * 1e-3, "08_bgm_ducked.wav 不得重复包含 B-roll 现场声（避免 OTIO 双计）")

    def test_step8_creative_mode_editorial_triggers_twist_drop_under_auto_profile(self) -> None:
        """验证标准 --mode editorial（mix_profile='auto' + sfx_mode='style' + creative_mode='editorial'）自动触发反转撤乐。"""
        if not common.find_bin("ffmpeg"):
            self.skipTest("ffmpeg unavailable")

        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td) / "pipe_auto_ed"
            pipe.mkdir()
            dur = 6.0
            fps = 30
            n = int(dur * SR)
            v_mono = np.zeros(n, dtype=np.float32)
            for s0, s1 in ((0.40, 2.50), (2.92, 5.40)):
                i0, i1 = int(s0 * SR), int(s1 * SR)
                v_mono[i0:i1] = _synth_speech_burst(s1 - s0, sr=SR, amp=0.28)[: i1 - i0]
            voice_p = pipe / "03_locked_voice.wav"
            bgm_p = pipe / "03_locked_bgm.wav"
            step3_lock_audio.save_stereo_wav_np(voice_p, np.column_stack([v_mono, v_mono]), SR)
            step3_lock_audio.save_stereo_wav_np(bgm_p, _synth_bgm(dur, sr=SR, amp=0.22), SR)

            (pipe / "style_spectrum_applied.json").write_text(
                json.dumps({"style_id": "style_03", "creative_mode": "editorial"}),
                encoding="utf-8",
            )
            (pipe / "03_audio_events.json").write_text(json.dumps({
                "locked_voice_wav": str(voice_p.resolve()),
                "locked_bgm_wav": str(bgm_p.resolve()),
                "locked_duration_sec": dur,
                "sentences": [
                    {
                        "id": "sent_001", "start_sec": 0.40, "end_sec": 2.50,
                        "text": "前面铺垫内容",
                        "pause_after_sec": 0.42, "beat_hold_sec": 0.42, "music_silence_drop_hint": True,
                    },
                    {"id": "sent_002", "start_sec": 2.92, "end_sec": 5.40, "text": "但是真相在这里"},
                ],
                "events": [
                    {
                        "id": "evt_001", "type": "pause_start", "time_sec": 2.50, "frame": int(2.50 * fps),
                        "sentence_id": "sent_001", "beat_hold_sec": 0.42, "music_silence_drop_hint": True,
                    },
                ],
                "bgm": {"file": str(bgm_p.resolve()), "bpm": 100.0},
            }), encoding="utf-8")
            (pipe / "06_packaging.json").write_text(json.dumps({
                "step": "06_packaging",
                "style_id": "style_03",
                "sfx_mode": "style",
                "sfx_cues": [],
            }), encoding="utf-8")

            mix = step8_mix_audio.run_step8(pipe, mix_profile="auto")
            self.assertEqual(mix["mix_profile"], "legacy")
            self.assertEqual(mix["creative_mode"], "editorial")
            cue_metrics = mix["music_cue_metrics"]
            self.assertGreaterEqual(cue_metrics["applied_count"], 1)
            self.assertTrue(any(c.get("source") == "editorial_twist_beat_hold" for c in cue_metrics["applied_cues"]))
            self.assertLessEqual(cue_metrics["min_gain_db"], -14.0)
            self.assertGreaterEqual(cue_metrics["min_gain_db"], -18.0)

            ducked_bgm, _ = step3_lock_audio.load_stereo_wav_np(pipe / "08_bgm_ducked.wav")
            bgm_ref = float(np.sqrt(np.mean(ducked_bgm[int(1.0 * SR) : int(1.8 * SR)] ** 2) + 1e-12))
            bgm_drop = float(np.sqrt(np.mean(ducked_bgm[int(2.56 * SR) : int(2.86 * SR)] ** 2) + 1e-12))
            self.assertLess(bgm_drop, bgm_ref * 0.45)


class TestW1PrivacyAndDependencyRedlines(unittest.TestCase):
    def test_no_personal_home_paths_or_pytorch_imports(self) -> None:
        forbidden_home = "/" + "Users/"
        forbidden_ml = ("import torch", "from torch")
        targets = [
            SCRIPTS_DIR / "neural_speech_enhance.py",
            SCRIPTS_DIR / "step3_lock_audio.py",
            SCRIPTS_DIR / "step8_mix_audio.py",
            Path(__file__).resolve(),
        ]
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(forbidden_home, txt, f"{fp} 不得出现硬编码个人家目录路径")
            if fp != Path(__file__).resolve():
                for bad in forbidden_ml:
                    self.assertNotIn(bad, txt, f"{fp} 不得引入重型 ML 依赖 {bad}")


if __name__ == "__main__":
    unittest.main()
