#!/usr/bin/env python3
"""
轻量级人声去噪去混响引擎（Neural Speech Enhance + STFT Wiener/Dereverb Fallback）

设计原则：
1. 优先支持 DeepFilterNet 3 / GTCRN ONNX 模型通过 onnxruntime CPU 实时推理
   （自动探测 SVS_SPEECH_ENHANCE_ONNX、~/.short-video-studio/models/speech_enhance/、
   <skill>/vendor/models/），零 PyTorch 依赖，绝不污染离线分发包。
2. 本地未安装 ONNX 模型或模型不可用时，无缝切入纯 NumPy（可选 SciPy 加速）高质量
   频域维纳谱减 + 晚期混响指数衰减抑制 + 轻柔噪声门控链。
3. 默认采用 wet_dry = 0.80（80% 干湿比混合）保护自然人声高频泛音与气口纹理，
   杜绝机械水声，彻底取代过去“噪底 > -28dB 直接跳过降噪”的妥协。
"""

from __future__ import annotations

import importlib.util
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import numpy as np

from common import (
    SVS_HOME_DIR,
    VENDOR_DIR,
    read_wav_as_48k_stereo,
    write_wav_48k_stereo,
)

DEFAULT_WET_DRY = 0.80
ENV_MODEL_KEY = "SVS_SPEECH_ENHANCE_ONNX"
_ONNX_SESSION_CACHE: Dict[str, Any] = {}
_SHERPA_DENOISER_CACHE: Dict[str, Any] = {}


def _force_ort_enabled() -> bool:
    return str(os.environ.get("SVS_SPEECH_ENHANCE_FORCE_ORT", "") or "").strip() == "1"


def _sherpa_denoiser_available(model_type: str = "") -> bool:
    if importlib.util.find_spec("sherpa_onnx") is None:
        return False
    try:
        import sherpa_onnx  # type: ignore

        if not hasattr(sherpa_onnx, "OfflineSpeechDenoiser"):
            return False
        if model_type == "dpdfnet":
            return hasattr(sherpa_onnx, "OfflineSpeechDenoiserDpdfNetModelConfig")
        if model_type == "gtcrn":
            return hasattr(sherpa_onnx, "OfflineSpeechDenoiserGtcrnModelConfig")
        return True
    except Exception:
        return False


def _detect_model_family(path: Path) -> str:
    name = path.name.lower()
    if "dpdfnet" in name:
        return "dpdfnet"
    if any(tok in name for tok in ("deepfilter", "df3", "dfn3", "dfn")):
        return "deepfilternet3"
    if "gtcrn" in name:
        return "gtcrn"
    return "onnx_generic"


def _pick_onnx_in_path(cand: Path) -> Optional[Path]:
    if cand.is_file() and cand.suffix.lower() == ".onnx":
        return cand
    if cand.is_dir():
        onnx_files = sorted(p for p in cand.glob("*.onnx") if p.is_file())
        if not onnx_files:
            onnx_files = sorted(p for p in cand.rglob("*.onnx") if p.is_file())
        if not onnx_files:
            return None
        # 优先选择 DeepFilterNet 3；若本机具备 sherpa_onnx 且未强制纯 ORT 则其次选 48kHz DPDFNet，再其次 GTCRN
        has_dpdf = (not _force_ort_enabled()) and _sherpa_denoiser_available("dpdfnet")
        pool = onnx_files if has_dpdf else ([fp for fp in onnx_files if "dpdfnet" not in fp.name.lower()] or onnx_files)
        keywords = (
            ("deepfilter", "df3", "dfn3", "dpdfnet", "dfn", "gtcrn")
            if has_dpdf
            else ("deepfilter", "df3", "dfn3", "dfn", "gtcrn")
        )
        for keyword in keywords:
            for fp in pool:
                low = fp.name.lower()
                if keyword == "dfn" and "dpdfnet" in low:
                    continue
                if keyword in low:
                    return fp
        return pool[0]
    return None


def discover_speech_enhance_model(model_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """
    自动探测可用的 ONNX 人声增强模型：
      1. 显式传入 model_path
      2. 环境变量 SVS_SPEECH_ENHANCE_ONNX
      3. ~/.short-video-studio/models/speech_enhance/
      4. <skill>/vendor/models/speech_enhance/ 与 <skill>/vendor/models/
    """
    search_roots: List[Tuple[str, Path]] = []
    if model_path is not None:
        search_roots.append(("explicit", Path(model_path).expanduser()))
    env_val = str(os.environ.get(ENV_MODEL_KEY, "") or "").strip()
    if env_val:
        search_roots.append(("env", Path(env_val).expanduser()))
    search_roots.append(("svs_home", SVS_HOME_DIR / "models" / "speech_enhance"))
    search_roots.append(("vendor_sub", VENDOR_DIR / "models" / "speech_enhance"))
    search_roots.append(("vendor", VENDOR_DIR / "models"))

    ort_ok = importlib.util.find_spec("onnxruntime") is not None
    for source, root in search_roots:
        picked = _pick_onnx_in_path(root)
        if picked is not None:
            family = _detect_model_family(picked)
            sherpa_ok = (
                family in ("dpdfnet", "gtcrn")
                and _sherpa_denoiser_available(family)
            )
            return {
                "path": picked.resolve(),
                "family": family,
                "source": source,
                "onnxruntime_available": ort_ok,
                "sherpa_onnx_available": sherpa_ok,
            }
    return None


def _choose_stft_params(sr: int) -> Tuple[int, int]:
    """按 ~20ms 窗长选取 2 的幂次 FFT 尺寸，75% 重叠保证严格 COLA 完美重建。"""
    target = max(256, int(round(sr * 0.020)))
    n_fft = 256
    while n_fft < target and n_fft < 2048:
        n_fft *= 2
    hop = n_fft // 4
    return n_fft, hop


def _stft_1d(x: np.ndarray, n_fft: int, hop: int) -> Tuple[np.ndarray, int, int]:
    """使用周期 sqrt-Hann 窗与边界零填充计算 STFT，返回 (spec[T, F], orig_len, pad_len)。"""
    arr = np.asarray(x, dtype=np.float64).reshape(-1)
    orig_len = len(arr)
    pad = n_fft
    padded = np.pad(arr, (pad, pad), mode="constant")
    if len(padded) < n_fft:
        padded = np.pad(padded, (0, n_fft - len(padded)), mode="constant")
    n_frames = 1 + (len(padded) - n_fft) // hop
    need_len = (n_frames - 1) * hop + n_fft
    if len(padded) < need_len:
        padded = np.pad(padded, (0, need_len - len(padded)), mode="constant")
    # 构造滑动帧视图（纯 NumPy stride_tricks，零额外拷贝）
    idx = np.arange(n_fft, dtype=np.int64)[None, :] + (np.arange(n_frames, dtype=np.int64) * hop)[:, None]
    frames = padded[idx]
    hann = 0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(n_fft, dtype=np.float64) / float(n_fft)))
    win = np.sqrt(np.maximum(hann, 0.0))
    spec = np.fft.rfft(frames * win[None, :], axis=1)
    return spec, orig_len, pad


def _istft_1d(spec: np.ndarray, n_fft: int, hop: int, orig_len: int, pad: int) -> np.ndarray:
    """精确 COLA 归一化逆 STFT，完全消除边界畸变与振幅缩放偏差。"""
    n_frames = spec.shape[0]
    total_len = (n_frames - 1) * hop + n_fft
    out = np.zeros(total_len, dtype=np.float64)
    w_sum = np.zeros(total_len, dtype=np.float64)
    hann = 0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(n_fft, dtype=np.float64) / float(n_fft)))
    win = np.sqrt(np.maximum(hann, 0.0))
    win_sq = win * win
    frames = np.fft.irfft(spec, n=n_fft, axis=1) * win[None, :]
    for t in range(n_frames):
        s = t * hop
        out[s : s + n_fft] += frames[t]
        w_sum[s : s + n_fft] += win_sq
    out = out / np.maximum(w_sum, 1e-8)
    end = min(len(out), pad + orig_len)
    sliced = out[pad:end]
    if len(sliced) < orig_len:
        sliced = np.pad(sliced, (0, orig_len - len(sliced)), mode="constant")
    return sliced.astype(np.float32)


def _resample_1d(x: np.ndarray, src_sr: int, dst_sr: int, target_len: Optional[int] = None) -> np.ndarray:
    """高质量一维重采样（优先 scipy.signal.resample_poly，无 scipy 时回退线性插值）。"""
    arr = np.asarray(x, dtype=np.float64).reshape(-1)
    if len(arr) == 0:
        return np.zeros(target_len or 0, dtype=np.float32)
    if src_sr == dst_sr and (target_len is None or len(arr) == target_len):
        return arr.astype(np.float32)
    out_len = target_len if target_len is not None else max(1, int(round(len(arr) * float(dst_sr) / float(src_sr))))
    if importlib.util.find_spec("scipy") is not None:
        try:
            from scipy.signal import resample_poly
            g = math.gcd(int(src_sr), int(dst_sr))
            up = int(dst_sr) // g
            down = int(src_sr) // g
            y = resample_poly(arr, up, down)
            if len(y) > out_len:
                y = y[:out_len]
            elif len(y) < out_len:
                y = np.pad(y, (0, out_len - len(y)), mode="constant")
            return y.astype(np.float32)
        except Exception:
            pass
    old_x = np.linspace(0.0, 1.0, len(arr), dtype=np.float64)
    new_x = np.linspace(0.0, 1.0, out_len, dtype=np.float64)
    return np.interp(new_x, old_x, arr).astype(np.float32)


def _frame_rms_20ms(mono: np.ndarray, sr: int) -> np.ndarray:
    hop = max(1, int(round(0.020 * sr)))
    n_hops = len(mono) // hop
    if n_hops < 1:
        r = float(np.sqrt(np.mean(mono.astype(np.float64) ** 2) + 1e-12))
        return np.array([r], dtype=np.float64)
    frames = mono[: n_hops * hop].astype(np.float64).reshape(n_hops, hop)
    return np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)


def _detect_speech_release_edges(rms: np.ndarray) -> List[int]:
    """查找强语音突发结束转入衰减/停顿的帧索引，供统一口径估算混响拖尾。"""
    n = len(rms)
    if n < 20:
        return []
    peak_ref = float(np.percentile(rms, 90))
    floor_ref = float(np.percentile(rms, 10))
    if peak_ref < 5e-4:
        return []
    active_thr = max(floor_ref * 2.2, peak_ref * 0.42)
    edges: List[int] = []
    i = 2
    while i < n - 12:
        # 兼容厚混响场景：允许 20ms~40ms 内平滑跌落（单步 <0.75 或两步 <0.82 且一步 <0.92）
        falling = (rms[i + 1] < rms[i] * 0.75) or (
            rms[i + 1] < rms[i] * 0.92 and rms[i + 2] < rms[i] * 0.82
        )
        if rms[i] >= active_thr and falling:
            direct_rms = float(np.max(rms[max(0, i - 3) : i + 1]))
            tail_seg = rms[i + 3 : min(n, i + 12)]
            if len(tail_seg) >= 5 and float(np.max(tail_seg)) < direct_rms * 0.88:
                edges.append(i)
                i += 10
                continue
        i += 1
    return edges


def _reverb_ratio_at_edges(rms: np.ndarray, edges: List[int]) -> float:
    if not edges or len(rms) < 20:
        return 0.0
    floor_ref = float(np.percentile(rms, 10))
    n = len(rms)
    ratios: List[float] = []
    for i in edges:
        if i + 6 >= n:
            continue
        direct_rms = float(np.max(rms[max(0, i - 3) : i + 1]))
        tail_seg = rms[i + 3 : min(n, i + 12)]
        if len(tail_seg) < 3 or direct_rms < 5e-4:
            continue
        tail_pow = max(0.0, float(np.mean(tail_seg ** 2)) - (floor_ref ** 2) * 1.05)
        ratios.append(math.sqrt(tail_pow) / max(1e-6, direct_rms))
    return float(np.median(ratios)) if ratios else 0.0


def _measure_reverb_tail_ratio(mono: np.ndarray, sr: int) -> Tuple[float, int]:
    """
    估算强语音突发后的晚期拖尾比（60–240ms 残余 RMS / 突发直达 RMS）。
    用于客观检测房间混响并在处理前后度量去混响幅度。
    """
    rms = _frame_rms_20ms(mono, sr)
    edges = _detect_speech_release_edges(rms)
    if not edges:
        return 0.0, 0
    return _reverb_ratio_at_edges(rms, edges), len(edges)


def analyze_speech_degradation(audio: np.ndarray, sr: int = 48000) -> Dict[str, Any]:
    """
    分析输入人声的噪底、非平稳噪声波动与晚期混响退化程度，
    供 step8 决定是否运行神经/STFT 去噪去混响链。
    """
    arr = np.asarray(audio, dtype=np.float32)
    if arr.size == 0:
        return {
            "noise_floor_db": -90.0,
            "speech_rms_db": -90.0,
            "estimated_snr_db": 0.0,
            "nonstationary_noise_spread_db": 0.0,
            "reverb_tail_ratio": 0.0,
            "has_high_noise": False,
            "has_nonstationary_noise": False,
            "has_reverb": False,
            "needs_enhance": False,
        }
    mono = arr.mean(axis=1) if arr.ndim == 2 else arr.reshape(-1)
    rms = _frame_rms_20ms(mono, sr)
    p90 = float(np.percentile(rms, 90))
    p10 = float(np.percentile(rms, 10))
    speech_db = 20.0 * math.log10(max(1e-6, p90))
    noise_db = 20.0 * math.log10(max(1e-6, p10))

    # 非平稳噪声判定：仅在低于人声主体的背景帧里观察能量离散度（p75 / p15）
    bg_frames = rms[rms <= max(p10 * 3.5, p90 * 0.25)]
    nonstat_spread_db = 0.0
    if len(bg_frames) >= 10:
        bg_nz = bg_frames[bg_frames > 1e-4]
        if len(bg_nz) >= 8:
            b_lo = float(np.percentile(bg_nz, 15))
            b_hi = float(np.percentile(bg_nz, 80))
            nonstat_spread_db = 20.0 * math.log10(max(1e-6, b_hi) / max(1e-6, b_lo))

    reverb_ratio, n_edges = _measure_reverb_tail_ratio(mono, sr)
    est_snr_db = max(0.0, min(80.0, speech_db - noise_db))

    has_nonstationary = nonstat_spread_db >= 6.5 and noise_db > -58.0
    has_reverb = (reverb_ratio >= 0.075 and n_edges >= 1)
    # 对 100% 连续无停顿稳态发声/纯正弦测试信号（p10 落入发声帧导致 est_snr_db < 1.5 且无混响/非平稳噪声），
    # 避免误判为高底噪而将连续干声当成平稳噪声谱减压塌。
    continuous_no_pause = (est_snr_db < 1.5) and (not has_nonstationary) and (not has_reverb)
    has_high_noise = (noise_db > -28.0) and (not continuous_no_pause)
    has_moderate_noise = (-55.0 <= noise_db <= -28.0) and (not continuous_no_pause)
    needs_enhance = bool(has_high_noise or has_moderate_noise or has_nonstationary or has_reverb)

    return {
        "noise_floor_db": round(noise_db, 2),
        "speech_rms_db": round(speech_db, 2),
        "estimated_snr_db": round(est_snr_db, 2),
        "nonstationary_noise_spread_db": round(nonstat_spread_db, 2),
        "reverb_tail_ratio": round(reverb_ratio, 4),
        "reverb_edges_detected": int(n_edges),
        "continuous_no_pause": bool(continuous_no_pause),
        "has_high_noise": bool(has_high_noise),
        "has_nonstationary_noise": bool(has_nonstationary),
        "has_reverb": bool(has_reverb),
        "needs_enhance": needs_enhance,
    }


def _estimate_spectral_noise_profile(
    power: np.ndarray,
    sr: int,
    hop: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    结合全局静音低分位与 ~1.2s 滑窗最小值跟踪，估计时变噪底功率谱 N(t, f)。
    同时支持平稳噪声与非平稳波动背景声，且在数字纯零停顿上返回近零噪底以零损伤保护干声。
    """
    n_frames, n_bins = power.shape
    frame_pow = np.mean(power, axis=1)
    p90 = float(np.percentile(frame_pow, 90))
    p10 = float(np.percentile(frame_pow, 10))
    if p90 < 1e-11:
        return np.zeros_like(power), np.zeros(n_frames, dtype=bool)

    # 识别真实噪声/停顿帧
    quiet_thr = max(p10 * 2.4, p90 * 0.04)
    quiet_mask = frame_pow <= quiet_thr
    if int(np.count_nonzero(quiet_mask)) >= max(4, n_frames // 25):
        n_base = np.percentile(power[quiet_mask], 50, axis=0)
    else:
        n_base = np.percentile(power, 12, axis=0)

    # 滑窗低分位跟踪非平稳噪声起伏（步长分段插值，O(T*F) 极速实现）
    win_f = max(12, int(round(1.2 * sr / float(hop))))
    step_f = max(4, win_f // 3)
    if n_frames <= win_f:
        n_track = np.broadcast_to(n_base[None, :], (n_frames, n_bins)).copy()
    else:
        centers: List[int] = []
        vals: List[np.ndarray] = []
        for s in range(0, n_frames, step_f):
            e = min(n_frames, s + win_f)
            seg = power[s:e]
            # 局部窗口最低 15% 能量帧
            seg_fp = frame_pow[s:e]
            k_low = max(2, int(math.ceil(len(seg_fp) * 0.18)))
            low_idx = np.argpartition(seg_fp, k_low - 1)[:k_low]
            vals.append(np.median(seg[low_idx], axis=0))
            centers.append((s + e) // 2)
        c_arr = np.asarray(centers, dtype=np.float64)
        v_arr = np.asarray(vals, dtype=np.float64)
        t_idx = np.arange(n_frames, dtype=np.float64)
        n_track = np.empty((n_frames, n_bins), dtype=np.float64)
        for bi in range(n_bins):
            n_track[:, bi] = np.interp(t_idx, c_arr, v_arr[:, bi])

    # 在干净数字静音上避免高估底噪；有明显非平稳变化时让 n_track 占主导
    n_est = np.maximum(0.55 * n_base[None, :] + 0.45 * n_track, 0.35 * n_base[None, :])
    # 语音活性帧标记（供后续能量校准）
    speech_mask = frame_pow >= max(float(np.mean(n_base)) * 3.0, p90 * 0.22)
    return n_est, speech_mask


def _enhance_stft_wiener_dereverb(
    mono: np.ndarray,
    sr: int,
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    纯 NumPy 高质量人声去噪去混响链：
      1) 时变噪声谱估计 + Ephraim-Malah 决策导向（Decision-Directed）维纳谱减；
      2) STFT 延迟指数衰减晚期混响估计与自适应去混响掩膜；
      3) 频域 3-tap 平滑去音乐噪声 + 温和攻击/释放噪声门控；
      4) 活性人声段 RMS 能量校准（确保直达声不塌陷、不漂移）。
    """
    arr = np.asarray(mono, dtype=np.float32).reshape(-1)
    if len(arr) < 128 or float(np.max(np.abs(arr))) < 1e-6:
        return arr.copy(), {"reverb_strength_applied": 0.0, "gate_applied": False}

    n_fft, hop = _choose_stft_params(sr)
    spec, orig_len, pad = _stft_1d(arr, n_fft, hop)
    power = (spec.real * spec.real + spec.imag * spec.imag)
    n_frames, n_bins = power.shape

    noise_pow, speech_frames = _estimate_spectral_noise_profile(power, sr, hop)

    # 检测晚期混响存在程度，决定去混响强度（干声不误伤，混响声精准衰减拖尾）
    rev_ratio, rev_edges = _measure_reverb_tail_ratio(arr, sr)
    # 延迟 ~48ms 对应早期反射结束、晚期混响起始点
    delay_frames = max(2, int(round(0.048 * sr / float(hop))))
    # 指数衰减时间常数 ~170ms
    beta_rev = math.exp(-float(hop) / max(1.0, float(sr) * 0.17))
    if rev_ratio >= 0.06 and rev_edges >= 1:
        # 混响越重，衰减权重越强（最高 0.92），保证拖尾真实压低
        dereverb_alpha = min(0.92, max(0.45, rev_ratio * 2.6))
    else:
        dereverb_alpha = 0.08

    # 1) 逐帧 Decision-Directed 维纳去噪 + 晚期混响估计
    alpha_dd = 0.92
    gain_floor_nr = 0.12  # -18.4 dB 底噪抑制下限，配合 80% 干湿比无机械水声
    gain_floor_dr = 0.18  # -14.9 dB 晚期混响拖尾压制下限
    eps = 1e-12

    gains = np.ones((n_frames, n_bins), dtype=np.float64)
    prev_clean_pow = np.zeros(n_bins, dtype=np.float64)
    late_rev_pow = np.zeros(n_bins, dtype=np.float64)

    for t in range(n_frames):
        pt = power[t]
        nt = noise_pow[t]

        # 仅在确实存在非零底噪时执行维纳谱减（纯数字零噪底保持 G_nr = 1.0）
        has_noise_bin = nt > 1e-10
        if np.any(has_noise_bin):
            safe_nt = np.maximum(nt, eps)
            gamma = np.minimum(1000.0, pt / safe_nt)
            xi = alpha_dd * (prev_clean_pow / safe_nt) + (1.0 - alpha_dd) * np.maximum(gamma - 1.0, 0.0)
            g_nr = xi / (1.0 + xi)
            g_nr = np.where(has_noise_bin, np.clip(g_nr, gain_floor_nr, 1.0), 1.0)
        else:
            g_nr = np.ones(n_bins, dtype=np.float64)

        # 晚期混响指数衰减外推：以 delay_frames 之前的功率谱作为房间混响激励源
        if t >= delay_frames:
            delayed_p = np.maximum(0.0, power[t - delay_frames] - noise_pow[t - delay_frames])
            late_rev_pow = beta_rev * late_rev_pow + (1.0 - beta_rev) * delayed_p
        else:
            late_rev_pow *= beta_rev

        if dereverb_alpha > 0.10:
            est_late = dereverb_alpha * late_rev_pow
            # 仅在当前能量低于/接近晚期混响预期（即处于衰减拖尾期而非直达声起音期）强压拖尾
            decay_weight = np.clip((est_late / np.maximum(pt, eps) - 0.15) / 0.85, 0.0, 1.0)
            # 衰减功率减去晚期估计
            ratio_clean = np.maximum(gain_floor_dr * gain_floor_dr, 1.0 - decay_weight * (est_late / np.maximum(pt, eps)))
            g_dr = np.sqrt(ratio_clean)
        else:
            g_dr = np.ones(n_bins, dtype=np.float64)

        g_tot = np.maximum(0.10, g_nr * g_dr)
        gains[t] = g_tot
        prev_clean_pow = (g_tot * g_tot) * pt

    # 频域 3-tap 轻度平滑 + 时间轴轻度抗抖动平滑，消除音乐噪声
    if n_bins >= 3:
        g_pad = np.pad(gains, ((0, 0), (1, 1)), mode="edge")
        gains = 0.20 * g_pad[:, :-2] + 0.60 * g_pad[:, 1:-1] + 0.20 * g_pad[:, 2:]
    if n_frames >= 3:
        gt_pad = np.pad(gains, ((1, 1), (0, 0)), mode="edge")
        gains = 0.15 * gt_pad[:-2, :] + 0.70 * gt_pad[1:-1, :] + 0.15 * gt_pad[2:, :]

    enhanced_spec = spec * gains

    # 2) 轻柔噪声门控（仅在存在底噪且非纯零静音时生效，15ms 攻击 / 85ms 释放平滑）
    enh_frame_rms = np.sqrt(np.mean(np.abs(enhanced_spec) ** 2, axis=1) + eps)
    noise_floor_rms = float(np.sqrt(np.mean(np.percentile(noise_pow, 50, axis=0)) + eps))
    gate_applied = False
    if noise_floor_rms > 1e-5 and np.any(speech_frames):
        speech_med = float(np.median(enh_frame_rms[speech_frames]))
        gate_thr = max(noise_floor_rms * 2.2, speech_med * 0.075)
        gate_span = max(1e-6, gate_thr * 0.85)
        min_gate = 0.45  # 温和衰减 ~ -7 dB，防止截断气口
        raw_gate = min_gate + (1.0 - min_gate) * np.clip((enh_frame_rms - gate_thr * 0.45) / gate_span, 0.0, 1.0)
        dt = float(hop) / float(sr)
        a_atk = 1.0 - math.exp(-dt / 0.015)
        a_rel = 1.0 - math.exp(-dt / 0.085)
        sm_gate = np.empty(n_frames, dtype=np.float64)
        cur_g = float(raw_gate[0])
        for t in range(n_frames):
            tgt = float(raw_gate[t])
            cur_g += (a_atk if tgt > cur_g else a_rel) * (tgt - cur_g)
            sm_gate[t] = cur_g
        enhanced_spec = enhanced_spec * sm_gate[:, None]
        gate_applied = True

    out_mono = _istft_1d(enhanced_spec, n_fft, hop, orig_len, pad)

    # 3) 活性语音段 RMS 能量校准（保持直达人声电平，杜绝降噪后音量骤跌）
    dry_rms_frames = _frame_rms_20ms(arr, sr)
    enh_rms_frames = _frame_rms_20ms(out_mono, sr)
    p85_dry = float(np.percentile(dry_rms_frames, 85))
    act_f = dry_rms_frames >= max(5e-4, p85_dry * 0.55)
    if int(np.count_nonzero(act_f)) >= 3:
        r_dry = float(np.sqrt(np.mean(dry_rms_frames[act_f] ** 2) + eps))
        r_enh = float(np.sqrt(np.mean(enh_rms_frames[act_f] ** 2) + eps))
        # 仅当原始信号并非极低 SNR 时才精确补偿电平，避免把底噪也抬回原电平
        n_est_lin = float(np.percentile(dry_rms_frames, 10))
        sig_clean_est = math.sqrt(max(1e-10, r_dry * r_dry - n_est_lin * n_est_lin))
        scale = min(1.22, max(0.85, sig_clean_est / max(1e-6, r_enh)))
        out_mono = (out_mono * scale).astype(np.float32)

    # 安全防削波
    pk = float(np.max(np.abs(out_mono))) if len(out_mono) else 0.0
    if pk > 0.99:
        out_mono = (out_mono * (0.99 / pk)).astype(np.float32)

    return out_mono, {
        "reverb_strength_applied": round(dereverb_alpha, 3),
        "gate_applied": gate_applied,
    }


def _get_onnx_session(model_path: Path) -> Any:
    key = str(model_path.resolve())
    if key in _ONNX_SESSION_CACHE:
        return _ONNX_SESSION_CACHE[key]
    import onnxruntime as ort  # type: ignore

    sess_opts = ort.SessionOptions()
    if hasattr(sess_opts, "intra_op_num_threads"):
        sess_opts.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2)))
    sess = ort.InferenceSession(key, sess_options=sess_opts, providers=["CPUExecutionProvider"])
    _ONNX_SESSION_CACHE[key] = sess
    return sess


def _read_onnx_metadata(sess: Any) -> Dict[str, str]:
    try:
        meta_fn = getattr(sess, "get_modelmeta", None)
        if not callable(meta_fn):
            return {}
        meta = meta_fn()
        cmap = getattr(meta, "custom_metadata_map", None)
        if isinstance(cmap, dict):
            return {str(k): str(v) for k, v in cmap.items()}
    except Exception:
        pass
    return {}


def _parse_pos_int(val: Any) -> Optional[int]:
    try:
        iv = int(str(val).strip())
        return iv if iv > 0 else None
    except Exception:
        return None


def _get_sherpa_denoiser(model_path: Path, model_type: str) -> Any:
    key = f"{model_type}:{model_path.resolve()}"
    if key in _SHERPA_DENOISER_CACHE:
        return _SHERPA_DENOISER_CACHE[key]
    import sherpa_onnx  # type: ignore

    threads = max(1, min(4, (os.cpu_count() or 2)))
    if model_type == "dpdfnet":
        model_cfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
            dpdfnet=sherpa_onnx.OfflineSpeechDenoiserDpdfNetModelConfig(model=str(model_path.resolve())),
            num_threads=threads,
            provider="cpu",
        )
    elif model_type == "gtcrn":
        model_cfg = sherpa_onnx.OfflineSpeechDenoiserModelConfig(
            gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path.resolve())),
            num_threads=threads,
            provider="cpu",
        )
    else:
        raise ValueError(f"sherpa_onnx 不支持的语音增强模型类型: {model_type}")
    denoiser = sherpa_onnx.OfflineSpeechDenoiser(
        sherpa_onnx.OfflineSpeechDenoiserConfig(model=model_cfg)
    )
    _SHERPA_DENOISER_CACHE[key] = denoiser
    return denoiser


def _run_sherpa_speech_enhance(
    mono: np.ndarray,
    sr: int,
    model_path: Path,
    model_type: str,
    meta: Dict[str, str],
) -> Tuple[np.ndarray, int]:
    denoiser = _get_sherpa_denoiser(model_path, model_type)
    model_sr = _parse_pos_int(meta.get("sample_rate")) or getattr(denoiser, "sample_rate", None) or sr
    work = _resample_1d(mono, sr, model_sr) if sr != model_sr else np.asarray(mono, dtype=np.float32)
    res = denoiser(work.astype(np.float32), int(model_sr))
    enh_work = np.asarray(res.samples, dtype=np.float32).reshape(-1)
    out_sr = int(getattr(res, "sample_rate", model_sr) or model_sr)
    if not np.all(np.isfinite(enh_work)):
        raise ValueError("sherpa_onnx 语音增强输出包含 NaN/Inf")
    enh_out = _resample_1d(enh_work, out_sr, sr, target_len=len(mono)) if sr != out_sr else enh_work
    if len(enh_out) > len(mono):
        enh_out = enh_out[: len(mono)]
    elif len(enh_out) < len(mono):
        enh_out = np.pad(enh_out, (0, len(mono) - len(enh_out)), mode="constant")
    return enh_out.astype(np.float32), int(out_sr)


def _run_onnx_speech_enhance(
    mono: np.ndarray,
    sr: int,
    model_info: Dict[str, Any],
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    通过 onnxruntime CPU（或原生 sherpa_onnx 加速通道）执行 DeepFilterNet 3 / DPDFNet / GTCRN / 通用 ONNX 语音增强模型。
    自动适配波形输入 ([1, N] / [N])、非流式复频谱 STFT 输入 ([1, F, T, 2] / [1, 2, F, T])
    以及流式单帧带状态缓存 STFT 输入（如官方 gtcrn_simple.onnx 的 [1, 257, 1, 2] + caches）。
    """
    model_path = Path(model_info["path"])
    family = str(model_info.get("family") or "onnx_generic")
    force_ort = _force_ort_enabled()

    # 若属于 sherpa_onnx 原生支持的模型家族（dpdfnet / gtcrn）且本机可用，优先直走 C++ 原生推理，
    # 不提前加载 onnxruntime Session（消除 10MB+ 双份权重驻留与冷启动损耗，且无需强依赖 onnxruntime 包）
    if (not force_ort) and family in ("dpdfnet", "gtcrn") and _sherpa_denoiser_available(family) and model_path.is_file():
        try:
            enh_out, model_sr = _run_sherpa_speech_enhance(mono, sr, model_path, family, {})
            return enh_out, {
                "model_path": str(model_path),
                "model_family": family,
                "model_sr": model_sr,
                "inference_engine": f"sherpa_onnx_{family}",
            }
        except Exception:
            if family == "dpdfnet" or not model_info.get("onnxruntime_available", True):
                raise
            # 非 sherpa 格式的 gtcrn 模型无缝回落到下方纯 onnxruntime 流式逐帧推理

    if family == "dpdfnet":
        raise RuntimeError(
            "dpdfnet ONNX 模型需要 sherpa_onnx 运行时支持（或关闭 SVS_SPEECH_ENHANCE_FORCE_ORT），当前无法走纯 onnxruntime 分支"
        )

    sess = _get_onnx_session(model_path)
    meta = _read_onnx_metadata(sess)
    meta_type = str(meta.get("model_type") or "").strip().lower()

    # 兼容未按文件名标出家族、但 ONNX metadata 显式声明 model_type 为 dpdfnet/gtcrn 的模型
    if (not force_ort) and meta_type in ("dpdfnet", "gtcrn") and _sherpa_denoiser_available(meta_type) and model_path.is_file():
        try:
            enh_out, model_sr = _run_sherpa_speech_enhance(mono, sr, model_path, meta_type, meta)
            return enh_out, {
                "model_path": str(model_path),
                "model_family": meta_type if family == "onnx_generic" else family,
                "model_sr": model_sr,
                "inference_engine": f"sherpa_onnx_{meta_type}",
            }
        except Exception:
            if meta_type == "dpdfnet":
                raise
    if meta_type == "dpdfnet":
        raise RuntimeError("dpdfnet ONNX 模型需要 sherpa_onnx 运行时支持，无法走纯 onnxruntime 分支")

    inputs = sess.get_inputs()
    if not inputs:
        raise ValueError("ONNX 模型未声明任何输入节点")

    main_in = inputs[0]
    in_shape = list(main_in.shape or [])
    rank = len(in_shape)

    # 优先尊重 ONNX metadata 中的采样率，否则按模型家族默认（GTCRN=16kHz, DeepFilterNet3/DPDFNet=48kHz）
    meta_sr = _parse_pos_int(meta.get("sample_rate"))
    if meta_sr is not None:
        model_sr = meta_sr
    elif family == "gtcrn":
        model_sr = 16000
    elif family in ("deepfilternet3", "dpdfnet"):
        model_sr = 48000
    else:
        model_sr = sr
    work = _resample_1d(mono, sr, model_sr) if sr != model_sr else np.asarray(mono, dtype=np.float32)

    feed: Dict[str, Any] = {}
    stft_mode = False
    streaming_single_frame = False
    stft_layout = "ft2"
    n_fft_m, hop_m, orig_w_len, pad_w = 512, 256, len(work), 0
    inference_engine = "onnxruntime"

    if rank in (1, 2):
        # 波形直入模型（如 DeepFilterNet3 waveform wrapper 或通用降噪 ONNX）
        feed[main_in.name] = work.astype(np.float32) if rank == 1 else work[None, :].astype(np.float32)
    elif rank == 4:
        # STFT 实虚部输入（支持非流式整段与流式单帧 [1, F, 1, 2] / [1, 2, F, 1] + recurrent caches）
        stft_mode = True
        if in_shape[-1] == 2:
            stft_layout = "ft2"
            freq_dim = in_shape[1] if isinstance(in_shape[1], int) and in_shape[1] > 2 else 257
            streaming_single_frame = (isinstance(in_shape[2], int) and in_shape[2] == 1)
        elif in_shape[1] == 2:
            stft_layout = "2ft"
            freq_dim = in_shape[2] if isinstance(in_shape[2], int) and in_shape[2] > 2 else 257
            streaming_single_frame = (isinstance(in_shape[3], int) and in_shape[3] == 1)
        else:
            raise ValueError(f"不支持的 4D ONNX 输入形状: {in_shape}")
        n_fft_m = _parse_pos_int(meta.get("n_fft")) or max(64, (int(freq_dim) - 1) * 2)
        meta_hop = _parse_pos_int(meta.get("hop_length"))
        if meta_hop is not None:
            hop_m = meta_hop
        elif streaming_single_frame or family == "gtcrn":
            hop_m = n_fft_m // 2
        else:
            hop_m = n_fft_m // 4
        spec_m, orig_w_len, pad_w = _stft_1d(work, n_fft_m, hop_m)  # (T, F)
        if streaming_single_frame:
            inference_engine = "onnxruntime_streaming"
            n_frames = spec_m.shape[0]
            aux_inputs = list(inputs[1:])
            state_bufs: Dict[str, np.ndarray] = {}
            for aux_in in aux_inputs:
                aux_shape = [int(d) if isinstance(d, int) and d > 0 else 1 for d in (aux_in.shape or [1])]
                state_bufs[aux_in.name] = np.zeros(aux_shape, dtype=np.float32)
            out_spec = np.empty_like(spec_m)
            for t in range(n_frames):
                ft = np.stack([spec_m[t].real, spec_m[t].imag], axis=-1).astype(np.float32)  # (F, 2)
                step_feed: Dict[str, Any] = dict(state_bufs)
                if stft_layout == "ft2":
                    step_feed[main_in.name] = ft[None, :, None, :]  # (1, F, 1, 2)
                else:
                    step_feed[main_in.name] = np.transpose(ft, (1, 0))[None, :, :, None]  # (1, 2, F, 1)
                step_outs = sess.run(None, step_feed)
                if not step_outs:
                    raise RuntimeError("流式 ONNX 推理返回空输出")
                y_step = np.asarray(step_outs[0], dtype=np.float32)
                if not np.all(np.isfinite(y_step)):
                    raise ValueError("流式 ONNX 输出包含 NaN/Inf")
                if y_step.ndim == 4 and stft_layout == "ft2" and y_step.shape[-1] == 2:
                    out_spec[t] = y_step[0, :, 0, 0] + 1j * y_step[0, :, 0, 1]
                elif y_step.ndim == 4 and stft_layout == "2ft" and y_step.shape[1] == 2:
                    out_spec[t] = y_step[0, 0, :, 0] + 1j * y_step[0, 1, :, 0]
                else:
                    raise ValueError(f"流式 STFT ONNX 输出形状不匹配: {y_step.shape}")
                if aux_inputs and len(step_outs) >= 1 + len(aux_inputs):
                    for idx_a, aux_in in enumerate(aux_inputs):
                        nxt = np.asarray(step_outs[1 + idx_a], dtype=np.float32)
                        if nxt.shape == state_bufs[aux_in.name].shape:
                            state_bufs[aux_in.name] = nxt
            enh_work = _istft_1d(out_spec, n_fft_m, hop_m, orig_w_len, pad_w)
        else:
            spec_ft = spec_m.T  # (F, T)
            ri = np.stack([spec_ft.real, spec_ft.imag], axis=-1).astype(np.float32)  # (F, T, 2)
            if stft_layout == "ft2":
                feed[main_in.name] = ri[None, :, :, :]
            else:
                feed[main_in.name] = np.transpose(ri, (2, 0, 1))[None, :, :, :]
    else:
        raise ValueError(f"不支持的 ONNX 输入维度 rank={rank}, shape={in_shape}")

    if not streaming_single_frame:
        # 为非流式/有状态模型的辅助隐藏状态输入提供零初值
        for aux_in in inputs[1:]:
            aux_shape = [int(d) if isinstance(d, int) and d > 0 else 1 for d in (aux_in.shape or [1])]
            feed[aux_in.name] = np.zeros(aux_shape, dtype=np.float32)

        outputs = sess.run(None, feed)
        if not outputs:
            raise RuntimeError("ONNX 推理返回空输出")
        y0 = np.asarray(outputs[0], dtype=np.float32)
        if not np.all(np.isfinite(y0)):
            raise ValueError("ONNX 输出包含 NaN/Inf")

        if stft_mode:
            if y0.ndim == 4 and stft_layout == "ft2" and y0.shape[-1] == 2:
                re_im = y0[0]  # (F, T, 2)
                out_spec = (re_im[:, :, 0] + 1j * re_im[:, :, 1]).T  # (T, F)
            elif y0.ndim == 4 and stft_layout == "2ft" and y0.shape[1] == 2:
                re_im = y0[0]  # (2, F, T)
                out_spec = (re_im[0] + 1j * re_im[1]).T
            else:
                raise ValueError(f"STFT ONNX 输出形状不匹配: {y0.shape}")
            enh_work = _istft_1d(out_spec, n_fft_m, hop_m, orig_w_len, pad_w)
        else:
            enh_work = y0.reshape(-1).astype(np.float32)
            if len(enh_work) > len(work):
                enh_work = enh_work[: len(work)]
            elif len(enh_work) < len(work):
                enh_work = np.pad(enh_work, (0, len(work) - len(enh_work)), mode="constant")

    enh_out = _resample_1d(enh_work, model_sr, sr, target_len=len(mono)) if sr != model_sr else enh_work
    if len(enh_out) > len(mono):
        enh_out = enh_out[: len(mono)]
    elif len(enh_out) < len(mono):
        enh_out = np.pad(enh_out, (0, len(mono) - len(enh_out)), mode="constant")

    return enh_out.astype(np.float32), {
        "model_path": str(model_path),
        "model_family": family,
        "model_sr": model_sr,
        "inference_engine": inference_engine,
    }


def _compute_comparative_metrics(
    dry_mono: np.ndarray,
    enh_mono: np.ndarray,
    sr: int,
) -> Dict[str, float]:
    """
    使用同一语音/底噪掩膜对比增强前后的 SNR 与混响拖尾抑制幅度，保证指标客观可比。
    """
    dry_rms = _frame_rms_20ms(dry_mono, sr)
    enh_rms = _frame_rms_20ms(enh_mono, sr)
    n = min(len(dry_rms), len(enh_rms))
    if n < 4:
        return {
            "snr_before_db": 0.0,
            "snr_after_db": 0.0,
            "noise_floor_before_db": -90.0,
            "noise_floor_after_db": -90.0,
            "reverb_reduction_db": 0.0,
        }
    dry_rms = dry_rms[:n]
    enh_rms = enh_rms[:n]

    # 以增强后包络划分活跃人声帧与非语音底噪帧，确保前后口径 100% 统一
    ref_p90 = float(np.percentile(enh_rms, 90))
    ref_p15 = float(np.percentile(enh_rms, 15))
    speech_mask = enh_rms >= max(5e-4, ref_p90 * 0.45)
    noise_mask = enh_rms <= max(ref_p15 * 1.8, ref_p90 * 0.14)
    # 排除交叠
    noise_mask = noise_mask & (~speech_mask)

    eps = 1e-12
    if int(np.count_nonzero(speech_mask)) >= 2 and int(np.count_nonzero(noise_mask)) >= 2:
        sp_before = float(np.sqrt(np.mean(dry_rms[speech_mask] ** 2) + eps))
        ns_before = float(np.sqrt(np.mean(dry_rms[noise_mask] ** 2) + eps))
        sp_after = float(np.sqrt(np.mean(enh_rms[speech_mask] ** 2) + eps))
        ns_after = float(np.sqrt(np.mean(enh_rms[noise_mask] ** 2) + eps))

        # 净语音功率扣除叠加底噪功率，避免低 SNR 时信号功率被噪声虚高
        net_sp_before = math.sqrt(max(1e-10, sp_before * sp_before - ns_before * ns_before))
        net_sp_after = math.sqrt(max(1e-10, sp_after * sp_after - ns_after * ns_after))
        snr_before = 20.0 * math.log10(max(1e-5, net_sp_before) / max(1e-5, ns_before))
        snr_after = 20.0 * math.log10(max(1e-5, net_sp_after) / max(1e-5, ns_after))
        nf_before_db = 20.0 * math.log10(max(1e-6, ns_before))
        nf_after_db = 20.0 * math.log10(max(1e-6, ns_after))
    else:
        p90_b = float(np.percentile(dry_rms, 90))
        p10_b = float(np.percentile(dry_rms, 10))
        p90_a = float(np.percentile(enh_rms, 90))
        p10_a = float(np.percentile(enh_rms, 10))
        snr_before = 20.0 * math.log10(max(1e-5, p90_b) / max(1e-5, p10_b))
        snr_after = 20.0 * math.log10(max(1e-5, p90_a) / max(1e-5, p10_a))
        nf_before_db = 20.0 * math.log10(max(1e-6, p10_b))
        nf_after_db = 20.0 * math.log10(max(1e-6, p10_a))

    edges = _detect_speech_release_edges(dry_rms)
    if edges:
        rev_before = _reverb_ratio_at_edges(dry_rms, edges)
        rev_after = _reverb_ratio_at_edges(enh_rms, edges)
        if rev_before > 1e-4:
            reverb_red_db = max(0.0, 20.0 * math.log10(max(1e-5, rev_before) / max(1e-5, rev_after)))
        else:
            reverb_red_db = 0.0
    else:
        reverb_red_db = 0.0

    return {
        "snr_before_db": round(max(-20.0, min(80.0, snr_before)), 2),
        "snr_after_db": round(max(-20.0, min(80.0, snr_after)), 2),
        "noise_floor_before_db": round(nf_before_db, 2),
        "noise_floor_after_db": round(nf_after_db, 2),
        "reverb_reduction_db": round(min(30.0, reverb_red_db), 2),
    }


def _enhance_mono_core(
    mono: np.ndarray,
    sr: int,
    *,
    mode: str,
    model_info: Optional[Dict[str, Any]],
) -> Tuple[np.ndarray, str, Dict[str, Any]]:
    eff_mode = str(mode or "auto").strip().lower()
    if eff_mode == "bypass":
        return mono.astype(np.float32, copy=True), "bypass", {}

    fallback_reason: Optional[str] = None
    if eff_mode in ("auto", "onnx"):
        runtime_ready = bool(
            model_info is not None
            and (
                model_info.get("onnxruntime_available")
                or ((not _force_ort_enabled()) and model_info.get("sherpa_onnx_available"))
            )
        )
        if model_info is not None and runtime_ready:
            try:
                enh, extra = _run_onnx_speech_enhance(mono, sr, model_info)
                backend = f"onnx_{extra.get('model_family') or model_info['family']}"
                return enh, backend, extra
            except Exception as exc:
                if eff_mode == "onnx":
                    raise
                fallback_reason = f"onnx_runtime_fallback: {exc}"
        elif eff_mode == "onnx":
            raise RuntimeError("mode='onnx' 需要可用的 ONNX 模型与 onnxruntime/sherpa_onnx 运行时。")
        else:
            fallback_reason = (
                "onnxruntime_not_installed"
                if model_info is not None
                else "no_onnx_model_found"
            )

    enh, extra = _enhance_stft_wiener_dereverb(mono, sr)
    if fallback_reason:
        extra["fallback_reason"] = fallback_reason
    return enh, "stft_wiener_dereverb", extra


def enhance_speech_array(
    audio: np.ndarray,
    sr: int,
    *,
    wet_dry: float = DEFAULT_WET_DRY,
    mode: str = "auto",
    model_path: Optional[Path] = None,
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    标准内存数组人声增强入口。

    参数：
      - audio: 一维 (N,) 或双声道 (N, 2) float 波形
      - sr: 采样率（Hz）
      - wet_dry: 干湿比 [0.0, 1.0]，默认 0.80（80% 增强 + 20% 原始干声，保自然泛音）
      - mode: "auto"（ONNX 优先、无模型回退 STFT）| "onnx" | "stft" | "bypass"
      - model_path: 可选显式指定 ONNX 模型文件或目录

    返回：
      (enhanced_audio_float32, diagnostics_dict)
    """
    arr = np.asarray(audio, dtype=np.float32)
    orig_ndim = arr.ndim
    w = max(0.0, min(1.0, float(wet_dry)))
    eff_mode = str(mode or "auto").strip().lower()

    if arr.size == 0 or len(arr) < 16 or eff_mode == "bypass" or w <= 0.0:
        mono_ref = arr.mean(axis=1) if arr.ndim == 2 else arr.reshape(-1)
        m = _compute_comparative_metrics(mono_ref, mono_ref, sr) if len(mono_ref) >= 16 else {
            "snr_before_db": 0.0,
            "snr_after_db": 0.0,
            "noise_floor_before_db": -90.0,
            "noise_floor_after_db": -90.0,
            "reverb_reduction_db": 0.0,
        }
        return arr.copy(), {
            "applied": False,
            "backend": "bypass",
            "wet_dry": round(w, 3),
            **m,
            "model_path": None,
            "model_family": None,
            "fallback_reason": "bypass_or_zero_wet_dry",
        }

    model_info = discover_speech_enhance_model(model_path=model_path) if eff_mode in ("auto", "onnx") else None

    if orig_ndim == 1:
        dry_mono = arr
        enh_mono, backend, extra = _enhance_mono_core(dry_mono, sr, mode=eff_mode, model_info=model_info)
        mixed_mono = (w * enh_mono + (1.0 - w) * dry_mono).astype(np.float32)
        out_arr = mixed_mono
        metric_dry = dry_mono
        metric_out = mixed_mono
    elif orig_ndim == 2 and arr.shape[1] >= 2:
        l_ch = arr[:, 0]
        r_ch = arr[:, 1]
        denom = float(np.linalg.norm(l_ch.astype(np.float64)) * np.linalg.norm(r_ch.astype(np.float64)))
        corr = float(np.dot(l_ch.astype(np.float64), r_ch.astype(np.float64)) / denom) if denom > 1e-10 else 1.0
        if corr >= 0.98:
            # 单声道口播（双声道高度同相）：用中心通道增强后再双通道输出，保完美单声道相位
            dry_mono = 0.5 * (l_ch + r_ch)
            enh_mono, backend, extra = _enhance_mono_core(dry_mono, sr, mode=eff_mode, model_info=model_info)
            mixed_l = (w * enh_mono + (1.0 - w) * l_ch).astype(np.float32)
            mixed_r = (w * enh_mono + (1.0 - w) * r_ch).astype(np.float32)
        else:
            enh_l, backend, extra = _enhance_mono_core(l_ch, sr, mode=eff_mode, model_info=model_info)
            enh_r, _, _ = _enhance_mono_core(r_ch, sr, mode=eff_mode, model_info=model_info)
            mixed_l = (w * enh_l + (1.0 - w) * l_ch).astype(np.float32)
            mixed_r = (w * enh_r + (1.0 - w) * r_ch).astype(np.float32)
        out_arr = np.column_stack([mixed_l, mixed_r]).astype(np.float32)
        metric_dry = 0.5 * (l_ch + r_ch)
        metric_out = 0.5 * (mixed_l + mixed_r)
    else:
        dry_mono = arr.reshape(-1)
        enh_mono, backend, extra = _enhance_mono_core(dry_mono, sr, mode=eff_mode, model_info=model_info)
        mixed_mono = (w * enh_mono + (1.0 - w) * dry_mono).astype(np.float32)
        out_arr = mixed_mono.reshape(arr.shape)
        metric_dry = dry_mono
        metric_out = mixed_mono

    pk = float(np.max(np.abs(out_arr))) if out_arr.size else 0.0
    if pk > 0.99:
        out_arr = (out_arr * (0.99 / pk)).astype(np.float32)

    metrics = _compute_comparative_metrics(metric_dry, metric_out, sr)
    diag: Dict[str, Any] = {
        "applied": True,
        "backend": backend,
        "wet_dry": round(w, 3),
        "snr_before_db": metrics["snr_before_db"],
        "snr_after_db": metrics["snr_after_db"],
        "snr_gain_db": round(metrics["snr_after_db"] - metrics["snr_before_db"], 2),
        "noise_floor_before_db": metrics["noise_floor_before_db"],
        "noise_floor_after_db": metrics["noise_floor_after_db"],
        "reverb_reduction_db": metrics["reverb_reduction_db"],
        "model_path": extra.get("model_path"),
        "model_family": extra.get("model_family"),
        "model_sr": extra.get("model_sr"),
        "inference_engine": extra.get("inference_engine"),
        "fallback_reason": extra.get("fallback_reason"),
    }
    return out_arr, diag


def enhance_speech_wav(
    in_wav: Path,
    out_wav: Path,
    *,
    wet_dry: float = DEFAULT_WET_DRY,
    mode: str = "auto",
    sr: int = 48000,
    model_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """WAV 文件级人声去噪去混响封装，复用 common 的 48kHz stereo 抗混叠读写。"""
    in_p = Path(in_wav)
    out_p = Path(out_wav)
    audio, actual_sr = read_wav_as_48k_stereo(in_p, target_sr=int(sr))
    enhanced, diag = enhance_speech_array(
        audio,
        actual_sr,
        wet_dry=wet_dry,
        mode=mode,
        model_path=model_path,
    )
    out_p.parent.mkdir(parents=True, exist_ok=True)
    write_wav_48k_stereo(out_p, enhanced, sr=actual_sr, clip_limit=0.985)
    diag["input_wav"] = str(in_p.resolve())
    diag["output_wav"] = str(out_p.resolve())
    diag["sample_rate"] = int(actual_sr)
    return diag
