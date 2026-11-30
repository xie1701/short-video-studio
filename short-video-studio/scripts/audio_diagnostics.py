#!/usr/bin/env python3
"""
[程序化音效合成与声学频谱体检诊断]
整合 Sound-Skills `procedural-audio` 纯 Python 能力（不绑定任何个人路径或原生 VST 插件）：
- `noise_sweep`: STFT 带通噪声扫频（riser / whoosh）
- `sub_drop`: 指数衰减低频正弦下潜冲击
- `reverse`: 双端裁剪静音后安全倒放
- `fade`: 平滑淡入与平方包络淡出
- `kweighted_db`: ITU-R BS.1770 K 加权电平测量（优先 pyloudnorm，缺包时自动降级纯滤波器）
- `check_audio`: 峰值 / 截波 / LUFS（无 pyloudnorm 时自动降级 FFmpeg ebur128）/ L-R 相位 / 分拍响度 / 波形+对数频谱图 PNG
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import (
    maybe_reexec_in_venv,
    measure_lufs_ebur128,
    read_wav_as_48k_stereo,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np

SR = 48000


def _split_layout(audio: np.ndarray) -> Tuple[np.ndarray, bool]:
    """统一识别 (N, 2) 与 (2, N)，内部转为 (2, N) float32 运算并记录原始布局。"""
    a = np.asarray(audio, dtype=np.float32)
    if a.ndim == 1:
        return np.vstack([a, a]).astype(np.float32), False
    if a.ndim == 2 and a.shape[0] == 2 and a.shape[1] != 2:
        return a.copy(), True
    if a.ndim == 2 and a.shape[1] == 1:
        return np.vstack([a[:, 0], a[:, 0]]).astype(np.float32), False
    if a.ndim == 2:
        return a[:, :2].T.copy(), False
    raise ValueError(f"不支持的音频数组维度：{a.shape}")


def _restore_layout(ch2: np.ndarray, channels_first: bool) -> np.ndarray:
    return ch2.astype(np.float32) if channels_first else ch2.T.astype(np.float32)


def noise_sweep(
    seconds: float,
    f0: float = 400.0,
    f1: float = 9000.0,
    width_oct: float = 1.1,
    curve: float = 2.2,
    seed: int = 0,
    sr: int = SR,
    channels_first: bool = False,
) -> np.ndarray:
    """带通噪声中心频滑移（f1 > f0 上扬 riser；f1 < f0 下落 whoosh），默认返回 (N, 2)。"""
    dur = max(0.05, float(seconds))
    n = max(64, int(round(dur * sr)))
    rng = np.random.default_rng(seed)
    try:
        from scipy.signal import istft, stft

        nperseg = min(2048, max(256, 2 ** int(math.floor(math.log2(max(256, n // 2))))))
        out_ch = []
        for _ in range(2):
            f, t, zxx = stft(rng.standard_normal(n), fs=sr, nperseg=nperseg)
            x = np.clip(t / dur, 0.0, 1.0)
            centre = float(f0) * (float(f1) / max(1.0, float(f0))) ** x
            dist = np.log2(np.maximum(f[:, None], 20.0) / np.maximum(centre[None, :], 20.0))
            gain = np.exp(-0.5 * (dist / max(0.1, float(width_oct))) ** 2) * (x ** float(curve))[None, :]
            zxx *= gain
            _, rec = istft(zxx, fs=sr, nperseg=nperseg)
            if len(rec) < n:
                rec = np.pad(rec, (0, n - len(rec)))
            out_ch.append(rec[:n])
        arr = np.array(out_ch, dtype=np.float32)
    except Exception:
        t = np.arange(n, dtype=np.float64) / float(sr)
        x = np.clip(t / dur, 0.0, 1.0)
        centre = float(f0) * (float(f1) / max(1.0, float(f0))) ** x
        env = x ** float(curve)
        out_ch = []
        for _ in range(2):
            raw = rng.standard_normal(n)
            carrier = np.sin(2.0 * math.pi * np.cumsum(centre) / float(sr))
            sig = (0.6 * carrier + 0.4 * raw * 0.25) * env
            out_ch.append(sig.astype(np.float32))
        arr = np.array(out_ch, dtype=np.float32)

    pk = float(np.max(np.abs(arr)))
    if pk > 1e-8:
        arr = (arr / pk).astype(np.float32)
    return _restore_layout(arr, channels_first=channels_first)


def sub_drop(
    seconds: float = 1.3,
    f0: float = 73.42,
    f1: float = 36.71,
    glide: float = 0.7,
    decay: float = 0.45,
    drive: float = 1.5,
    sr: int = SR,
    channels_first: bool = False,
) -> np.ndarray:
    """指数衰减低频正弦下潜冲击（73Hz -> 37Hz），默认返回 (N, 2)。"""
    n = max(64, int(round(max(0.05, float(seconds)) * sr)))
    t = np.arange(n, dtype=np.float64) / float(sr)
    freq = float(f0) * (float(f1) / max(1.0, float(f0))) ** np.minimum(t / max(0.02, float(glide)), 1.0)
    mono = np.tanh(float(drive) * np.sin(2.0 * math.pi * np.cumsum(freq) / float(sr)))
    mono *= np.exp(-t / max(0.02, float(decay))) * np.minimum(t / 0.004, 1.0)
    norm_div = max(1e-4, math.tanh(float(drive)))
    mono = (mono / norm_div).astype(np.float32)
    arr = np.vstack([mono, mono]).astype(np.float32)
    return _restore_layout(arr, channels_first=channels_first)


def trim(audio: np.ndarray, threshold: float = 1e-3) -> np.ndarray:
    """裁剪首尾低于阈值的静音（保留原通道维度顺序）。"""
    ch2, ch_first = _split_layout(audio)
    idx = np.nonzero(np.max(np.abs(ch2), axis=0) > float(threshold))[0]
    if len(idx) == 0:
        return _restore_layout(ch2, ch_first)
    return _restore_layout(ch2[:, int(idx[0]): int(idx[-1]) + 1], ch_first)


def reverse(audio: np.ndarray, threshold: float = 1e-3) -> np.ndarray:
    """先裁剪首尾静音再安全倒放，确保渐强收尾精确卡在末端。"""
    ch2, ch_first = _split_layout(audio)
    idx = np.nonzero(np.max(np.abs(ch2), axis=0) > float(threshold))[0]
    core = ch2[:, int(idx[0]): int(idx[-1]) + 1] if len(idx) > 0 else ch2
    rev = core[:, ::-1].copy()
    return _restore_layout(rev, ch_first)


def fade(
    audio: np.ndarray,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    sr: int = SR,
) -> np.ndarray:
    """对音频施加线性淡入与平方平滑淡出（兼容 (N, 2) 与 (2, N)）。"""
    ch2, ch_first = _split_layout(audio)
    out = ch2.copy()
    n_len = out.shape[1]
    n_in = min(n_len, max(0, int(round(max(0.0, float(fade_in)) * sr))))
    n_out = min(n_len, max(0, int(round(max(0.0, float(fade_out)) * sr))))
    if n_in > 1:
        out[:, :n_in] *= np.linspace(0.0, 1.0, n_in, dtype=np.float32)[None, :]
    if n_out > 1:
        out[:, -n_out:] *= (np.linspace(1.0, 0.0, n_out, dtype=np.float32) ** 2)[None, :]
    return _restore_layout(out, ch_first)


def _itu_bs1770_k_filter(seg_nx2: np.ndarray, sr: int = SR) -> np.ndarray:
    """ITU-R BS.1770-4 两级 K 加权滤波（pyloudnorm 不可用时的纯 Python/SciPy 兜底）。"""
    x = seg_nx2.astype(np.float64)
    # Stage 1: High-shelf (+4 dB above ~1.5kHz) at 48kHz (or bilinear adapted)
    f0_s = 1681.974450955533
    G_s = 3.999843853973347
    Q_s = 0.7071752369554196
    K_s = math.tan(math.pi * f0_s / float(sr))
    Vh = 10.0 ** (G_s / 20.0)
    Vb = Vh ** 0.4996667741545416
    a0_s = 1.0 + K_s / Q_s + K_s * K_s
    b1_s = np.array([
        (Vh + Vb * K_s / Q_s + K_s * K_s) / a0_s,
        2.0 * (K_s * K_s - Vh) / a0_s,
        (Vh - Vb * K_s / Q_s + K_s * K_s) / a0_s,
    ], dtype=np.float64)
    a1_s = np.array([1.0, 2.0 * (K_s * K_s - 1.0) / a0_s, (1.0 - K_s / Q_s + K_s * K_s) / a0_s], dtype=np.float64)

    # Stage 2: RLB High-pass (~38Hz)
    f0_h = 38.13547087602444
    Q_h = 0.5003270373238773
    K_h = math.tan(math.pi * f0_h / float(sr))
    a0_h = 1.0 + K_h / Q_h + K_h * K_h
    b2_h = np.array([1.0, -2.0, 1.0], dtype=np.float64) / a0_h
    a2_h = np.array([1.0, 2.0 * (K_h * K_h - 1.0) / a0_h, (1.0 - K_h / Q_h + K_h * K_h) / a0_h], dtype=np.float64)

    try:
        from scipy.signal import lfilter
        y = lfilter(b1_s, a1_s, x, axis=0)
        y = lfilter(b2_h, a2_h, y, axis=0)
        return y
    except Exception:
        # 极简兜底高通近似
        return np.diff(x, axis=0, prepend=x[:1])


def kweighted_db(
    audio: np.ndarray,
    start: float = 0.0,
    end: Optional[float] = None,
    sr: int = SR,
) -> float:
    """计算区间 K 加权平均功率 (dB)；优先 pyloudnorm，缺包时自动降级纯滤波算法。"""
    ch2, _ = _split_layout(audio)
    i0 = max(0, int(round(float(start) * sr)))
    i1 = ch2.shape[1] if end is None else min(ch2.shape[1], int(round(float(end) * sr)))
    if i1 <= i0:
        return -120.0
    seg = ch2[:, i0:i1].T.astype(np.float64)
    try:
        import pyloudnorm as pyln  # type: ignore
        y = seg
        for flt in pyln.Meter(sr)._filters.values():
            y = flt.apply_filter(y)
        return round(float(10.0 * math.log10(float(np.mean(y ** 2)) + 1e-12)), 2)
    except Exception:
        y = _itu_bs1770_k_filter(seg, sr=sr)
        return round(float(10.0 * math.log10(float(np.mean(y ** 2)) + 1e-12)), 2)


def _measure_lufs_with_fallback(
    wav_path: Optional[Path],
    nx2: np.ndarray,
    sr: int,
) -> Tuple[float, float, float, str]:
    """优先使用 pyloudnorm 测量 LUFS；无 pyloudnorm 或短音频时自动降级 FFmpeg ebur128。"""
    dur = len(nx2) / float(sr) if sr > 0 else 0.0
    peak_lin = float(np.max(np.abs(nx2))) if len(nx2) else 0.0
    peak_dbfs = round(20.0 * math.log10(max(1e-7, peak_lin)), 2)

    pyln_lufs: Optional[float] = None
    try:
        if dur >= 0.4:
            import pyloudnorm as pyln  # type: ignore
            val = float(pyln.Meter(sr).integrated_loudness(nx2.astype(np.float64)))
            if math.isfinite(val):
                pyln_lufs = round(val, 2)
    except Exception:
        pyln_lufs = None

    if pyln_lufs is not None:
        tp_val = peak_dbfs
        lra_val = 0.0
        if wav_path is not None and wav_path.is_file():
            try:
                eb = measure_lufs_ebur128(wav_path, raise_on_error=False)
                if eb.get("valid"):
                    tp_val = float(eb.get("true_peak_dbtp", peak_dbfs))
                    lra_val = float(eb.get("lra_lu", 0.0))
            except Exception:
                pass
        return pyln_lufs, round(tp_val, 2), round(lra_val, 2), "pyloudnorm"

    # 自动降级 FFmpeg ebur128（当 pyloudnorm 缺失或不可用时）
    if wav_path is not None and wav_path.is_file():
        eb = measure_lufs_ebur128(wav_path, raise_on_error=False)
        if eb.get("valid"):
            return (
                round(float(eb["integrated_lufs"]), 2),
                round(float(eb["true_peak_dbtp"]), 2),
                round(float(eb["lra_lu"]), 2),
                "ffmpeg_ebur128",
            )
    else:
        import tempfile
        from common import write_wav_48k_stereo
        with tempfile.TemporaryDirectory(prefix="svs_ebur_") as td:
            tmp_w = Path(td) / "probe.wav"
            write_wav_48k_stereo(tmp_w, nx2, sr=sr, clip_limit=0.999)
            eb = measure_lufs_ebur128(tmp_w, raise_on_error=False)
            if eb.get("valid"):
                return (
                    round(float(eb["integrated_lufs"]), 2),
                    round(float(eb["true_peak_dbtp"]), 2),
                    round(float(eb["lra_lu"]), 2),
                    "ffmpeg_ebur128",
                )

    # 极端无 ffmpeg 环境兜底 K-weighted 估算
    kw_est = kweighted_db(nx2, sr=sr) - 0.691
    return round(kw_est, 2), peak_dbfs, 0.0, "kweighted_fallback"


def check_audio(
    path_or_audio: Any,
    bpm: Optional[float] = None,
    png: Optional[Path] = None,
    sr: int = SR,
) -> Dict[str, Any]:
    """
    全面声学体检：
    输出峰值 dBFS、截波采样数、LUFS（无 pyloudnorm 自动降级 FFmpeg ebur128）、
    L/R 相位相关性、分拍/分窗 K-weighted 响度、5–9kHz 刺耳度，并可选输出波形+对数频谱图 PNG。
    """
    wav_path: Optional[Path] = None
    if isinstance(path_or_audio, (str, Path)):
        wav_path = Path(path_or_audio)
        nx2, sr_eff = read_wav_as_48k_stereo(wav_path, target_sr=sr)
    else:
        ch2, _ = _split_layout(np.asarray(path_or_audio, dtype=np.float32))
        nx2 = ch2.T.copy()
        sr_eff = int(sr)

    n_samples = len(nx2)
    dur = n_samples / float(sr_eff) if sr_eff > 0 else 0.0
    abs_all = np.max(np.abs(nx2), axis=1) if n_samples else np.zeros(0, dtype=np.float32)
    peak_lin = float(np.max(abs_all)) if n_samples else 0.0
    peak_dbfs = round(20.0 * math.log10(max(1e-7, peak_lin)), 2)
    clipped = int(np.sum(abs_all >= 0.999)) if n_samples else 0

    if n_samples >= 8:
        l_ch = nx2[:, 0].astype(np.float64)
        r_ch = nx2[:, 1].astype(np.float64)
        denom = float(np.linalg.norm(l_ch) * np.linalg.norm(r_ch))
        corr = round(float(np.dot(l_ch, r_ch) / denom), 4) if denom > 1e-10 else 1.0
    else:
        corr = 1.0

    lufs, tp_dbtp, lra_lu, lufs_backend = _measure_lufs_with_fallback(wav_path, nx2, sr_eff)

    step = 60.0 / float(bpm) if (bpm and float(bpm) > 0.0) else 0.25
    beat_bins: List[Dict[str, float]] = []
    if dur > 0.0:
        edges = np.arange(0.0, dur, step)
        for st in edges:
            en = min(float(st) + step, dur)
            if en - float(st) < 0.02:
                continue
            val = kweighted_db(nx2, start=float(st), end=en, sr=sr_eff)
            beat_bins.append({
                "start_sec": round(float(st), 3),
                "end_sec": round(float(en), 3),
                "kweighted_db": val,
            })

    harsh_info: Dict[str, Any] = {}
    try:
        from sfx_curator import measure_harshness_5_9k
        harsh_info = measure_harshness_5_9k(nx2, sr=sr_eff)
    except Exception:
        harsh_info = {}

    png_out: Optional[str] = None
    png_error: Optional[str] = None
    if png is not None:
        png_p = Path(png)
        png_p.parent.mkdir(parents=True, exist_ok=True)
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            fig, (ax_w, ax_s) = plt.subplots(
                2, 1, figsize=(12, 6), sharex=True, gridspec_kw={"height_ratios": [1, 2.2]},
            )
            t_axis = np.arange(n_samples, dtype=np.float64) / float(sr_eff)
            mono = nx2.mean(axis=1) if n_samples else np.zeros(1, dtype=np.float32)
            ax_w.plot(t_axis, nx2[:, 0] if n_samples else mono, lw=0.35, color="#333333")
            ax_w.set_ylim(-1.05, 1.05)
            ax_w.set_ylabel("Amplitude")
            ax_w.set_title(
                f"{wav_path.name if wav_path else 'buffer'} | {dur:.2f}s | {lufs:.1f} LUFS ({lufs_backend}) | "
                f"peak {peak_dbfs:.2f} dBFS | L/R corr {corr:.2f}"
            )
            nfft = min(2048, max(256, 2 ** int(math.floor(math.log2(max(256, n_samples))))))
            nover = min(nfft - 64, int(nfft * 0.75))
            if n_samples >= nfft:
                ax_s.specgram(mono, NFFT=nfft, Fs=sr_eff, noverlap=nover, cmap="magma", vmin=-120)
            ax_s.set_yscale("symlog", linthresh=200)
            ax_s.set_ylim(30, min(16000, sr_eff // 2))
            ax_s.set_ylabel("Freq (Hz)")
            ax_s.set_xlabel("Time (s)")
            if bpm and float(bpm) > 0.0:
                for bi, bt in enumerate(np.arange(0.0, dur, step)):
                    col = "w" if bi % 4 == 0 else "c"
                    for ax in (ax_w, ax_s):
                        ax.axvline(float(bt), color=col, lw=0.6, alpha=0.55)
            plt.tight_layout()
            plt.savefig(str(png_p), dpi=90)
            plt.close(fig)
            if png_p.is_file() and png_p.stat().st_size > 0:
                png_out = str(png_p)
        except Exception as exc:
            png_error = f"{type(exc).__name__}: {exc}"

    out: Dict[str, Any] = {
        "file": str(wav_path) if wav_path else None,
        "sample_rate": sr_eff,
        "channels": 2,
        "duration_sec": round(dur, 4),
        "peak_linear": round(peak_lin, 6),
        "peak_dbfs": peak_dbfs,
        "clipped_samples": clipped,
        "integrated_lufs": lufs,
        "true_peak_dbtp": tp_dbtp,
        "lra_lu": lra_lu,
        "lufs_backend": lufs_backend,
        "lr_phase_corr": corr,
        "step_sec": round(step, 4),
        "beat_loudness_label": "beat" if (bpm and float(bpm) > 0.0) else "0.25s",
        "beat_loudness_db": [b["kweighted_db"] for b in beat_bins],
        "beat_bins": beat_bins,
        "harsh_5_9k": harsh_info,
        "png_path": png_out,
    }
    if png_error:
        out["png_error"] = png_error
    return out


def check(path: Any, bpm: Optional[float] = None, png: Optional[Path] = None) -> Dict[str, Any]:
    """兼容 procedural-audio `check()` 调用别名。"""
    return check_audio(path, bpm=bpm, png=png)


def main() -> None:
    parser = argparse.ArgumentParser(description="音频诊断与波形/对数频谱图体检工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_chk = sub.add_parser("check", help="检查 WAV 峰值、截波、LUFS、相位、分拍响度并输出频谱 PNG")
    p_chk.add_argument("wav")
    p_chk.add_argument("--bpm", type=float, default=None)
    p_chk.add_argument("--png", default=None)
    args = parser.parse_args()
    res = check_audio(Path(args.wav), bpm=args.bpm, png=Path(args.png) if args.png else None)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
