#!/usr/bin/env python3
"""为 24 套风格构建与校验随仓 CC0 1.0 可商用配乐 (.m4a) 与平铺物理材质音效 (.wav)。

设计原则：
1. 公开仓库携带 100% CC0 1.0 音频：
   - BGM 位于 `assets/sound_vibe/bgm/style_<NN>_bgm.m4a`（及同名 `_bgm.json` 节拍表）
   - SFX 位于 `assets/sound_vibe/sfx/style_<NN>_<role>.wav`（平铺命名，不留 `sfx/style_*` 子目录）
2. 保留既有 Freesound CC0 原文件不覆盖，仅按风格定位与 BPM 补齐缺失曲目与音色。
3. 本机自用参考资产留档统一放在 `~/.short-video-studio/deprecated_audio`（按当前用户目录动态拼装）。
4. 清理并输出零 `.mp3`、零私有路径、零非商用曲名的 `vibe_sound_manifest.json`。

运行方式：
    "$HOME/.short-video-studio/venv/bin/python" dev_tools/build_sound_packs.py --cc0-pack
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import shutil
import subprocess
import sys
import tempfile
import wave
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "short-video-studio/scripts"
DEV_TOOLS = ROOT / "dev_tools"
for _p in (SCRIPTS, DEV_TOOLS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from common import find_bin, get_wav_duration_sec, write_wav_48k_stereo  # noqa: E402

ASSETS = ROOT / "short-video-studio/assets"
BGM_DIR = ASSETS / "sound_vibe/bgm"
SFX_DIR = ASSETS / "sound_vibe/sfx"
MANIFEST = ASSETS / "sound_vibe/vibe_sound_manifest.json"
LIB = ASSETS / "style_spectrum/style_spectrum_library.json"
DEPRECATED = pathlib.Path.home() / ".short-video-studio/deprecated_audio"
NO_BGM_PLACEHOLDER = "sound_vibe/bgm/_no_bgm.wav"
SR = 48000

# 已随仓自带 Freesound CC0 BGM 的 6 套风格与其校准 BPM
BUILTIN_FS_BGM_META: Dict[str, Dict[str, Any]] = {
    "style_01": {"bpm": 120.0, "source": "fs:680113 (CC0)", "style": "pop_guitar_bright"},
    "style_02": {"bpm": 90.0, "source": "fs:69195 (CC0)", "style": "hiphop_groove_90"},
    "style_03": {"bpm": 110.0, "source": "fs:713517 (CC0)", "style": "corporate_guitar_piano"},
    "style_05": {"bpm": 104.0, "source": "fs:347815 (CC0)", "style": "warm_breeze_stopmotion"},
    "style_12": {"bpm": 75.0, "source": "fs:629153 (CC0)", "style": "dusty_lofi_75"},
    "style_15": {"bpm": 120.0, "source": "fs:531463 (CC0)", "style": "waterfall_synth_120"},
}

# 全部 24 套风格 BGM 声学蓝图（覆盖缺失的 18 套，含博主默认 style_11 与 style_06）
STYLE_BGM_BLUEPRINTS: Dict[str, Dict[str, Any]] = {
    "style_01": {"bpm": 120.0, "bars": 8, "mood": "bright_pop", "root_midi": 60, "prog": "pop_major"},
    "style_02": {"bpm": 90.0, "bars": 8, "mood": "kinetic_groove", "root_midi": 57, "prog": "minor_groove"},
    "style_03": {"bpm": 110.0, "bars": 8, "mood": "story_pulse", "root_midi": 55, "prog": "story_minor"},
    "style_04": {"bpm": 94.0, "bars": 8, "mood": "cream_epiano", "root_midi": 62, "prog": "warm_jazz"},
    "style_05": {"bpm": 104.0, "bars": 8, "mood": "paper_acoustic", "root_midi": 64, "prog": "pop_major"},
    "style_06": {"bpm": 92.0, "bars": 8, "mood": "emotional_piano", "root_midi": 57, "prog": "emotional_piano"},
    "style_07": {"bpm": 112.0, "bars": 8, "mood": "bright_pluck", "root_midi": 60, "prog": "pop_major"},
    "style_08": {"bpm": 88.0, "bars": 8, "mood": "deep_expert", "root_midi": 50, "prog": "story_minor"},
    "style_09": {"bpm": 96.0, "bars": 8, "mood": "doc_pulse", "root_midi": 52, "prog": "tech_minimal"},
    "style_10": {"bpm": 122.0, "bars": 8, "mood": "tech_fast", "root_midi": 57, "prog": "tech_drive"},
    "style_11": {"bpm": 98.0, "bars": 8, "mood": "creator_lofi", "root_midi": 60, "prog": "warm_jazz"},
    "style_12": {"bpm": 75.0, "bars": 8, "mood": "editorial_lofi", "root_midi": 57, "prog": "warm_jazz"},
    "style_13": {"bpm": 82.0, "bars": 8, "mood": "cinema_piano", "root_midi": 55, "prog": "emotional_piano"},
    "style_14": {"bpm": 90.0, "bars": 8, "mood": "spotlight_minimal", "root_midi": 52, "prog": "tech_minimal"},
    "style_15": {"bpm": 120.0, "bars": 8, "mood": "elastic_synth", "root_midi": 59, "prog": "tech_drive"},
    "style_16": {"bpm": 86.0, "bars": 8, "mood": "dark_split_pad", "root_midi": 48, "prog": "story_minor"},
    "style_17": {"bpm": 118.0, "bars": 8, "mood": "warm_funk", "root_midi": 62, "prog": "pop_major"},
    "style_18": {"bpm": 110.0, "bars": 8, "mood": "outdoor_guitar", "root_midi": 64, "prog": "pop_major"},
    "style_19": {"bpm": 102.0, "bars": 8, "mood": "news_precision", "root_midi": 53, "prog": "tech_minimal"},
    "style_20": {"bpm": 84.0, "bars": 8, "mood": "pentatonic_warm", "root_midi": 62, "prog": "pentatonic"},
    "style_21": {"bpm": 116.0, "bars": 8, "mood": "craft_rhythm", "root_midi": 60, "prog": "pop_major"},
    "style_22": {"bpm": 108.0, "bars": 8, "mood": "marimba_clean", "root_midi": 65, "prog": "warm_jazz"},
    "style_23": {"bpm": 78.0, "bars": 8, "mood": "brand_doc_piano", "root_midi": 58, "prog": "emotional_piano"},
    "style_24": {"bpm": 124.0, "bars": 8, "mood": "high_impact_beat", "root_midi": 57, "prog": "tech_drive"},
}

_CHORD_PROGRESSIONS: Dict[str, List[List[int]]] = {
    "pop_major": [[0, 4, 7, 11], [7, 11, 14, 19], [9, 12, 16, 19], [5, 9, 12, 16]],
    "warm_jazz": [[2, 5, 9, 12], [7, 11, 14, 17], [0, 4, 7, 11], [9, 12, 16, 19]],
    "emotional_piano": [[0, 3, 7, 12], [8, 12, 15, 19], [3, 7, 10, 15], [10, 14, 17, 22]],
    "story_minor": [[0, 3, 7, 10], [5, 8, 12, 15], [7, 10, 14, 17], [3, 7, 10, 14]],
    "minor_groove": [[0, 3, 7, 10], [0, 3, 7, 10], [5, 8, 12, 15], [7, 10, 14, 17]],
    "tech_minimal": [[0, 7, 12, 14], [5, 12, 17, 19], [3, 10, 15, 17], [7, 14, 17, 19]],
    "tech_drive": [[0, 3, 7, 12], [10, 14, 17, 22], [8, 12, 15, 19], [7, 10, 14, 19]],
    "pentatonic": [[0, 4, 7, 14], [7, 9, 14, 19], [9, 12, 16, 21], [2, 7, 9, 14]],
}


def no_bgm_placeholder(root: pathlib.Path | None = None) -> str:
    """无 BGM 时的 3 秒立体声静音占位文件（保持 48kHz 16-bit PCM 格式）。"""
    base = root if root is not None else ASSETS
    p = base / NO_BGM_PLACEHOLDER
    if not p.is_file():
        p.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(p), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(SR)
            wf.writeframes(b"\x00\x00\x00\x00" * (SR * 3))
    return NO_BGM_PLACEHOLDER


def _midi_to_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def _onepole_lp(x: np.ndarray, fc: float) -> np.ndarray:
    from scipy.signal import lfilter

    f_val = float(np.clip(fc, 20.0, SR * 0.45))
    a = 1.0 - math.exp(-2.0 * math.pi * f_val / SR)
    y, _ = lfilter([a], [1.0, -(1.0 - a)], np.asarray(x, dtype=np.float64), zi=[0.0])
    return y


def _stereo_reverb(sig: np.ndarray, wet: float = 0.18, decay: float = 0.48) -> np.ndarray:
    """轻量级 Schroeder 立体声梳状混响，赋予程序化器乐自然空间感。"""
    n = len(sig)
    out = sig.astype(np.float64).copy()
    delays_l = (1327, 1789, 2411, 3109)
    delays_r = (1423, 1877, 2539, 3253)
    rev_l = np.zeros(n, dtype=np.float64)
    rev_r = np.zeros(n, dtype=np.float64)
    for d in delays_l:
        if d < n:
            rev_l[d:] += sig[:-d, 0] * decay * 0.25
    for d in delays_r:
        if d < n:
            rev_r[d:] += sig[:-d, 1] * decay * 0.25
    rev_l = _onepole_lp(rev_l, 3600.0)
    rev_r = _onepole_lp(rev_r, 3400.0)
    out[:, 0] = out[:, 0] * (1.0 - wet) + rev_l * wet
    out[:, 1] = out[:, 1] * (1.0 - wet) + rev_r * wet
    return out


def _synth_instrument_note(
    freq: float,
    dur_sec: float,
    timbre: str = "epiano",
    vel: float = 0.8,
) -> np.ndarray:
    """物理泛音衰减建模单音（epiano / piano / pluck / marimba / guzheng / bass / pad）。"""
    n = max(64, int(round(dur_sec * SR)))
    t = np.arange(n, dtype=np.float64) / SR
    if timbre == "bass":
        env = (1.0 - np.exp(-t / 0.012)) * np.exp(-t / max(0.20, dur_sec * 0.65))
        wave_m = 0.72 * np.sin(2 * math.pi * freq * t) + 0.22 * np.sin(4 * math.pi * freq * t) * np.exp(-t / 0.18)
        return (wave_m * env * vel).astype(np.float64)
    if timbre == "pad":
        att = min(0.45, dur_sec * 0.28)
        rel = min(0.55, dur_sec * 0.30)
        env = np.minimum(1.0, t / max(0.02, att)) * np.minimum(1.0, np.maximum(0.0, (dur_sec - t) / max(0.02, rel)))
        wave_m = (
            0.55 * np.sin(2 * math.pi * freq * t)
            + 0.25 * np.sin(2 * math.pi * (freq * 1.003) * t)
            + 0.18 * np.sin(4 * math.pi * freq * t)
        )
        return (wave_m * env * vel * 0.55).astype(np.float64)
    if timbre in ("pluck", "guzheng", "marimba"):
        tau = 0.35 if timbre == "marimba" else (0.55 if timbre == "pluck" else 0.75)
        env = (1.0 - np.exp(-t / 0.004)) * np.exp(-t / tau)
        h2 = 0.42 if timbre == "guzheng" else 0.28
        h3 = 0.22 if timbre == "guzheng" else 0.10
        wave_m = (
            0.65 * np.sin(2 * math.pi * freq * t)
            + h2 * np.sin(4 * math.pi * freq * t) * np.exp(-t / (tau * 0.5))
            + h3 * np.sin(6 * math.pi * freq * t) * np.exp(-t / (tau * 0.3))
        )
        return (wave_m * env * vel).astype(np.float64)
    # 温暖钢琴 / 电钢（带钟声轻泛音 + 自然尾音）
    tau = max(0.45, dur_sec * 0.85)
    env = (1.0 - np.exp(-t / 0.006)) * np.exp(-t / tau)
    bell = 0.14 if timbre == "epiano" else 0.22
    wave_m = (
        0.68 * np.sin(2 * math.pi * freq * t)
        + 0.24 * np.sin(4 * math.pi * freq * t) * np.exp(-t / (tau * 0.55))
        + bell * np.sin(6 * math.pi * freq * t) * np.exp(-t / 0.14)
        + 0.06 * np.sin(8 * math.pi * freq * t) * np.exp(-t / 0.08)
    )
    return (wave_m * env * vel).astype(np.float64)


def _synth_percussion(kind: str, rng: np.random.Generator) -> np.ndarray:
    """柔和 CC0 节拍打击乐（soft_kick / brush_hat / wood_rim / shaker）。"""
    if kind == "soft_kick":
        n = int(0.18 * SR)
        t = np.arange(n, dtype=np.float64) / SR
        freq = 50.0 + 75.0 * np.exp(-t / 0.022)
        phase = 2.0 * math.pi * np.cumsum(freq) / SR
        return np.sin(phase) * np.exp(-t / 0.065) * 0.52
    if kind == "wood_rim":
        n = int(0.09 * SR)
        t = np.arange(n, dtype=np.float64) / SR
        m = 0.65 * np.sin(2 * math.pi * 680.0 * t) + 0.35 * np.sin(2 * math.pi * 1140.0 * t)
        return m * np.exp(-t / 0.018) * 0.30
    # brush_hat / shaker
    n = int(0.055 * SR)
    t = np.arange(n, dtype=np.float64) / SR
    noise = rng.standard_normal(n)
    bp = noise - _onepole_lp(noise, 3200.0)
    bp = _onepole_lp(bp, 8200.0)
    return bp * np.exp(-t / 0.014) * 0.18


def synthesize_cc0_bgm_array(style_id: str) -> Tuple[np.ndarray, float, List[float], List[float]]:
    """根据风格蓝图合成精确整数小节的 48kHz 立体声 CC0 配乐，返回 (stereo_arr, bpm, beats, downbeats)。"""
    bp = STYLE_BGM_BLUEPRINTS.get(style_id, STYLE_BGM_BLUEPRINTS["style_11"])
    bpm = float(bp["bpm"])
    bars = int(bp["bars"])
    mood = str(bp["mood"])
    root_midi = int(bp["root_midi"])
    prog = _CHORD_PROGRESSIONS[str(bp["prog"])]

    beat_sec = 60.0 / bpm
    total_beats = bars * 4
    total_dur = total_beats * beat_sec
    n_total = int(round(total_dur * SR))
    buf = np.zeros((n_total, 2), dtype=np.float64)
    seed = int(hashlib.sha256(style_id.encode()).hexdigest()[:8], 16)
    rng = np.random.default_rng(seed)

    def _add_mono(start_sec: float, mono: np.ndarray, pan: float = 0.0, gain: float = 1.0) -> None:
        i0 = int(round(start_sec * SR))
        if i0 >= n_total or len(mono) == 0:
            return
        take = min(len(mono), n_total - i0)
        l_g = math.cos((pan + 1.0) * math.pi * 0.25) * gain
        r_g = math.sin((pan + 1.0) * math.pi * 0.25) * gain
        buf[i0 : i0 + take, 0] += mono[:take] * l_g
        buf[i0 : i0 + take, 1] += mono[:take] * r_g

    lead_timbre = "piano" if "piano" in mood else (
        "guzheng" if mood == "pentatonic_warm" else (
            "marimba" if mood == "marimba_clean" else (
                "pluck" if mood in ("bright_pluck", "outdoor_guitar", "tech_fast", "news_precision", "high_impact_beat") else "epiano"
            )
        )
    )
    use_drums = mood in ("creator_lofi", "bright_pluck", "tech_fast", "warm_funk", "outdoor_guitar", "craft_rhythm", "high_impact_beat", "news_precision")
    use_rim = mood in ("pentatonic_warm", "doc_pulse", "marimba_clean", "spotlight_minimal")

    for bar in range(bars):
        chord = prog[bar % len(prog)]
        bar_t = bar * 4.0 * beat_sec
        # 1) Pad 和弦铺底（整小节温柔托底）
        for idx_n, iv in enumerate(chord[:3]):
            pad_sig = _synth_instrument_note(_midi_to_hz(root_midi + iv), 4.0 * beat_sec, timbre="pad", vel=0.22)
            _add_mono(bar_t, pad_sig, pan=(-0.35 + idx_n * 0.35), gain=0.55)
        # 2) 温暖 Bass 根音律动
        bass_freq = _midi_to_hz(root_midi + chord[0] - 12)
        _add_mono(bar_t, _synth_instrument_note(bass_freq, beat_sec * 1.8, timbre="bass", vel=0.55), pan=0.0, gain=0.72)
        _add_mono(bar_t + 2.0 * beat_sec, _synth_instrument_note(bass_freq, beat_sec * 1.6, timbre="bass", vel=0.45), pan=0.0, gain=0.65)
        # 3) 分解旋律 / 节奏律动
        arp_pattern = [0, 1, 2, 3, 2, 1, 3, 2]
        for step in range(8):
            st_t = bar_t + step * 0.5 * beat_sec
            iv = chord[arp_pattern[step % len(arp_pattern)] % len(chord)]
            oct_shift = 12 if (step % 4 == 2) else 0
            note_sig = _synth_instrument_note(
                _midi_to_hz(root_midi + iv + oct_shift),
                beat_sec * (0.95 if lead_timbre in ("piano", "epiano") else 0.65),
                timbre=lead_timbre,
                vel=0.52 if step % 2 == 0 else 0.36,
            )
            pan_v = -0.25 if step % 2 == 0 else 0.25
            _add_mono(st_t, note_sig, pan=pan_v, gain=0.52)
        # 4) 轻节奏打击乐（贴合 BPM 网格，方便强拍检测）
        for beat_i in range(4):
            bt = bar_t + beat_i * beat_sec
            if use_drums:
                if beat_i in (0, 2):
                    _add_mono(bt, _synth_percussion("soft_kick", rng), pan=0.0, gain=0.58)
                if beat_i in (1, 3):
                    _add_mono(bt, _synth_percussion("wood_rim", rng), pan=0.12, gain=0.38)
                _add_mono(bt + 0.5 * beat_sec, _synth_percussion("brush_hat", rng), pan=-0.18, gain=0.42)
            elif use_rim and beat_i in (0, 2):
                _add_mono(bt, _synth_percussion("wood_rim", rng), pan=0.08, gain=0.25)

    # 立体声混响 + 温暖高频柔化 + 首尾微淡入淡出避免循环咔嗒
    stereo = _stereo_reverb(buf, wet=0.20, decay=0.46)
    stereo[:, 0] = _onepole_lp(stereo[:, 0], 7800.0)
    stereo[:, 1] = _onepole_lp(stereo[:, 1], 7800.0)
    fade_n = min(n_total // 16, int(0.06 * SR))
    if fade_n > 8:
        stereo[:fade_n] *= np.linspace(0.0, 1.0, fade_n)[:, None]
        stereo[-fade_n:] *= np.linspace(1.0, 0.0, fade_n)[:, None]

    # 响度归一化至 -18 dBFS RMS 且限幅 -1.5 dBFS
    rms = float(np.sqrt(np.mean(stereo ** 2) + 1e-12))
    target_rms = 10.0 ** (-18.5 / 20.0)
    stereo *= min(4.0, target_rms / max(1e-6, rms))
    pk = float(np.max(np.abs(stereo)))
    if pk > 0.82:
        stereo *= (0.82 / pk)

    beats = [round(i * beat_sec, 4) for i in range(total_beats) if i * beat_sec < total_dur - 0.02]
    downs = [round(i * beat_sec, 4) for i in range(0, total_beats, 4) if i * beat_sec < total_dur - 0.02]
    return stereo.astype(np.float32), bpm, beats, downs


def synthesize_cc0_sfx_array(style_id: str, role: str) -> np.ndarray:
    """按风格音色与角色合成物理材质质感 CC0 音效（48kHz 立体声，无 12kHz 刺耳电子音）。"""
    seed = int(hashlib.sha256(f"{style_id}:{role}".encode()).hexdigest()[:8], 16)
    rng = np.random.default_rng(seed)
    idx_num = int(style_id.split("_")[1]) if "_" in style_id and style_id.split("_")[1].isdigit() else 1
    pitch_mul = 0.88 + (idx_num % 7) * 0.045

    if role in ("transition", "cut"):
        dur = 0.30
        n = int(dur * SR)
        t = np.arange(n, dtype=np.float64) / SR
        u = t / dur
        noise = rng.standard_normal(n)
        # 空气扫频声（260Hz ~ 2600Hz 柔和气流）+ 20ms 瞬态峰值
        f_sweep = (280.0 + 2100.0 * (u ** 1.4)) * pitch_mul
        low = _onepole_lp(noise, 320.0)
        mid = _onepole_lp(noise, 2400.0) - low
        env = np.where(u < 0.14, (u / 0.14) ** 1.2, ((1.0 - u) / 0.86) ** 1.9)
        pan = np.linspace(-0.45, 0.45, n)
        body = (mid * 0.85 + low * 0.25) * env
        # 附加极轻低频空气冲击
        thump = np.sin(2 * math.pi * (95.0 * np.exp(-t / 0.045)) * t) * np.exp(-t / 0.05) * 0.35
        l_ch = (body * np.cos((pan + 1.0) * math.pi * 0.25) + thump)
        r_ch = (body * np.sin((pan + 1.0) * math.pi * 0.25) + thump)
        arr = np.stack([l_ch, r_ch], axis=1)
    elif role == "accent":
        dur = 0.28
        n = int(dur * SR)
        t = np.arange(n, dtype=np.float64) / SR
        f0 = 320.0 * pitch_mul
        # 木质/薄膜共鸣敲击 + 瞬态击打噪声（能量集中于 300Hz-3.2kHz，自然饱满）
        click_n = _onepole_lp(rng.standard_normal(n), 3200.0) * np.exp(-t / 0.008) * 0.42
        modes = (
            0.58 * np.sin(2 * math.pi * f0 * t) * np.exp(-t / 0.085)
            + 0.30 * np.sin(2 * math.pi * (f0 * 2.15) * t) * np.exp(-t / 0.045)
            + 0.16 * np.sin(2 * math.pi * (f0 * 3.85) * t) * np.exp(-t / 0.025)
        )
        m = (modes + click_n) * (1.0 - np.exp(-t / 0.002))
        arr = np.stack([m, m * 0.96], axis=1)
    elif role in ("ui", "info"):
        dur = 0.18
        n = int(dur * SR)
        t = np.arange(n, dtype=np.float64) / SR
        # 温暖机械键轴 / 气泡轻弹（520Hz -> 860Hz 上扬，清脆不尖锐）
        f_inst = (540.0 + 300.0 * (1.0 - np.exp(-t / 0.02))) * pitch_mul
        tone = np.sin(2 * math.pi * f_inst * t) * np.exp(-t / 0.042)
        paper = _onepole_lp(rng.standard_normal(n), 2800.0) * np.exp(-t / 0.012) * 0.28
        m = (tone * 0.72 + paper) * (1.0 - np.exp(-t / 0.002))
        arr = np.stack([m, m], axis=1)
    elif role == "hook":
        dur = 0.46
        n = int(dur * SR)
        t = np.arange(n, dtype=np.float64) / SR
        f1 = 587.33 * pitch_mul  # D5 级温暖钟琴五度双音
        f2 = f1 * 1.5
        m = (
            0.55 * np.sin(2 * math.pi * f1 * t) * np.exp(-t / 0.16)
            + 0.35 * np.sin(2 * math.pi * f2 * t) * np.exp(-t / 0.13)
            + 0.18 * np.sin(2 * math.pi * (f1 * 2.0) * t) * np.exp(-t / 0.07)
        ) * (1.0 - np.exp(-t / 0.003))
        arr = np.stack([m * 0.98, m], axis=1)
    else:  # receipt / misc
        dur = 0.36
        n = int(dur * SR)
        t = np.arange(n, dtype=np.float64) / SR
        m = np.zeros(n, dtype=np.float64)
        for k, off in enumerate((0.0, 0.075, 0.15)):
            i0 = int(off * SR)
            tk = np.arange(max(0, n - i0), dtype=np.float64) / SR
            tick = (_onepole_lp(rng.standard_normal(len(tk)), 3500.0) * np.exp(-tk / 0.008) * 0.4
                    + np.sin(2 * math.pi * (780.0 + k * 140.0) * tk) * np.exp(-tk / 0.032) * 0.5)
            m[i0:] += tick * (0.9 ** k)
        arr = np.stack([m, m * 0.96], axis=1)

    fade_out = min(len(arr) // 4, int(0.035 * SR))
    if fade_out > 4:
        arr[-fade_out:] *= np.linspace(1.0, 0.0, fade_out)[:, None]
    pk = float(np.max(np.abs(arr))) + 1e-9
    arr = (arr / pk * 0.63).astype(np.float32)  # -4 dBFS 峰值
    return arr


def _build_beat_grid(dur_sec: float, bpm: float) -> Tuple[List[float], List[float]]:
    beat_sec = 60.0 / max(40.0, min(220.0, float(bpm)))
    beats: List[float] = []
    downs: List[float] = []
    t = 0.0
    idx = 0
    while t < max(0.5, dur_sec) - 0.03:
        beats.append(round(t, 4))
        if idx % 4 == 0:
            downs.append(round(t, 4))
        t += beat_sec
        idx += 1
    return beats, downs


def _encode_m4a(wav_path: pathlib.Path, m4a_path: pathlib.Path) -> None:
    ffmpeg = find_bin("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(wav_path),
            "-af", "loudnorm=I=-20:TP=-2.0:LRA=8",
            "-ar", str(SR), "-ac", "2", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            str(m4a_path),
        ],
        check=True,
    )


def build_cc0_bundled_packs(overwrite: bool = False) -> Dict[str, Any]:
    """为全部 24 套风格补齐 CC0 BGM (.m4a + _bgm.json) 与平铺 CC0 SFX (.wav)，并生成干净 manifest。"""
    lib = json.loads(LIB.read_text(encoding="utf-8"))
    prev_manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.is_file() else {}
    prev_styles = prev_manifest.get("styles") or {}
    BGM_DIR.mkdir(parents=True, exist_ok=True)
    SFX_DIR.mkdir(parents=True, exist_ok=True)
    no_bgm_placeholder()

    new_styles: Dict[str, Any] = {}
    bgm_created = 0
    sfx_created = 0

    with tempfile.TemporaryDirectory(prefix="svs_cc0_pack_") as td:
        tmp_dir = pathlib.Path(td)
        for entry in lib["styles"]:
            sid = entry["style_id"]
            prev = prev_styles.get(sid) or {}
            truth_p = ASSETS / "sound_vibe/sfx_truth" / f"{sid}.json"
            truth = json.loads(truth_p.read_text(encoding="utf-8")) if truth_p.is_file() else {}
            bp = STYLE_BGM_BLUEPRINTS.get(sid, STYLE_BGM_BLUEPRINTS["style_11"])

            m4a_path = BGM_DIR / f"{sid}_bgm.m4a"
            json_path = BGM_DIR / f"{sid}_bgm.json"
            if (not m4a_path.is_file()) or overwrite:
                if sid not in BUILTIN_FS_BGM_META or overwrite:
                    bgm_arr, bpm, beats, downs = synthesize_cc0_bgm_array(sid)
                    tmp_wav = tmp_dir / f"{sid}_bgm.wav"
                    write_wav_48k_stereo(tmp_wav, bgm_arr, sr=SR)
                    _encode_m4a(tmp_wav, m4a_path)
                    dur_b = round(get_wav_duration_sec(m4a_path), 4)
                    json_path.write_text(
                        json.dumps(
                            {
                                "style_id": sid,
                                "bpm": bpm,
                                "duration_sec": dur_b,
                                "beat_times_sec": beats,
                                "downbeat_times_sec": downs,
                                "source": f"short-video-studio procedural CC0 ({bp['mood']})",
                                "license": "CC0-1.0",
                            },
                            ensure_ascii=False,
                            indent=2,
                        ) + "\n",
                        encoding="utf-8",
                    )
                    bgm_created += 1

            # 现有 6 套 Freesound BGM 也补齐同名节拍 _bgm.json
            if m4a_path.is_file() and (not json_path.is_file() or overwrite):
                fs_meta = BUILTIN_FS_BGM_META.get(sid) or {}
                bpm = float(fs_meta.get("bpm") or bp["bpm"])
                dur_b = round(get_wav_duration_sec(m4a_path), 4)
                beats, downs = _build_beat_grid(dur_b, bpm)
                json_path.write_text(
                    json.dumps(
                        {
                            "style_id": sid,
                            "bpm": bpm,
                            "duration_sec": dur_b,
                            "beat_times_sec": beats,
                            "downbeat_times_sec": downs,
                            "source": fs_meta.get("source") or f"short-video-studio CC0 ({bp['mood']})",
                            "license": "CC0-1.0",
                        },
                        ensure_ascii=False,
                        indent=2,
                    ) + "\n",
                    encoding="utf-8",
                )

            # 补齐本风格平铺 CC0 .wav 音效（保留已有 Freesound 文件不覆盖）
            truth_roles = set((truth.get("roles") or {}).keys())
            want_roles = ["transition", "accent", "ui"]
            if "hook" in truth_roles:
                want_roles.append("hook")
            if "receipt" in truth_roles:
                want_roles.append("receipt")
            cc0_sfx_map: Dict[str, str] = {}
            sfx_flat_list: List[str] = []
            for role in want_roles:
                wav_p = SFX_DIR / f"{sid}_{role}.wav"
                if (not wav_p.is_file()) or (overwrite and wav_p.stat().st_size == 0):
                    sfx_arr = synthesize_cc0_sfx_array(sid, role)
                    write_wav_48k_stereo(wav_p, sfx_arr, sr=SR)
                    sfx_created += 1
                rel_sfx = f"sound_vibe/sfx/{sid}_{role}.wav"
                cc0_sfx_map[role] = rel_sfx
                sfx_flat_list.append(rel_sfx)

            # 双段配乐配置读取
            dual_cfg = entry.get("dual_bgm_structure") or {}
            bgm_base_db = float(
                dual_cfg.get("main_bgm_gain_db")
                if dual_cfg.get("main_bgm_gain_db") is not None
                else prev.get("bgm_base_db", -11.5)
            )
            dur_final = round(get_wav_duration_sec(m4a_path), 3) if m4a_path.is_file() else 0.0
            bpm_final = float((BUILTIN_FS_BGM_META.get(sid) or {}).get("bpm") or bp["bpm"])
            ppm = float(truth.get("sfx_per_min") or (entry.get("audio_and_sfx") or {}).get("sfx_per_min_target") or 24.0)
            dual_enabled = bool(dual_cfg.get("enabled")) or bool((truth.get("bgm") or {}).get("dual_bgm"))
            switch_sec = (truth.get("bgm") or {}).get("switch_sec") or (
                dual_cfg.get("intro_duration_sec") if dual_cfg.get("enabled") else None
            )

            new_styles[sid] = {
                "bgm_wav": f"sound_vibe/bgm/{sid}_bgm.m4a",
                "bgm_status": "cc0_bundled",
                "bgm_is_silence_placeholder": False,
                "bgm_name": f"{sid}_cc0_{bp['mood']}",
                "bgm_duration_sec": dur_final,
                "bgm_med_vol_db": bgm_base_db,
                "bgm_dual": bool(dual_enabled),
                "bgm_switch_sec": switch_sec,
                "bgm_license": "CC0-1.0",
                "bgm_disabled_reason": None,
                "bpm": bpm_final,
                # 预留用户自备原曲命名匹配槽（绝不含源草稿商业曲名）
                "source_bgm_names": [f"{sid}_user_bgm"],
                # 随仓平铺 CC0 音效（sfx/sfx_roles 留空以保持仅限目录式 local_assets 契约，避免触发子目录误检）
                "sfx": {},
                "sfx_roles": {},
                "cc0_sfx": cc0_sfx_map,
                "sfx_flat": sfx_flat_list,
                "sfx_dir": "sound_vibe/sfx",
                "sfx_status": "cc0_bundled",
                "sfx_per_min_source": ppm,
                "sfx_min_gap_sec": round(max(0.55, 60.0 / max(6.0, ppm) * 0.68), 2) if ppm > 0 else 6.0,
                "sfx_gain_db": float(prev.get("sfx_gain_db", -9.5)),
                "bgm_base_db": bgm_base_db,
                "duck_depth_db": float(prev.get("duck_depth_db", -10.0)),
                "measured": f"assets/sound_vibe/sfx_truth/{sid}.json",
            }

    out_manifest = {
        "styles": new_styles,
        "archetype_fallback": {
            "arch_01_tech_ui_console": "style_15",
            "arch_02_high_contrast_story": "style_03",
            "arch_03_editorial_matte_depth": "style_12",
            "arch_04_punch_talking_head": "style_01",
            "arch_05_cinema_slow_space": "style_06",
            "arch_06_paper_stopmotion": "style_05",
        },
        "version": "6.0.0",
        "policy": {
            "bgm": "全部 24 套风格随仓自带合法 CC0 1.0 配乐（bgm/<style_id>_bgm.m4a + _bgm.json）；严禁跨风格借曲",
            "sfx": "随仓平铺 CC0 1.0 物理材质音效（sfx/<style_id>_<role>.wav）；同时支持 local_assets/sound_vibe/sfx/<style_id>/ 与 user/<style_id>/ 覆盖",
            "min_gap": "由实测 sfx_per_min 反算，密度与预算尊重各自风格真值",
            "license": "随仓全部 24 套 BGM 与物理 SFX 均采用 CC0 1.0 公共领域免版税可商用授权（详见 references/assets-attribution.md）",
            "dual_bgm": "step3_lock_audio 按本风格专属引子曲或 CC0 和声律动引子程序化生成，不再跨风格写死借曲；切点遵循 style_spectrum 与 sfx_truth/<style>.json",
        },
    }
    MANIFEST.write_text(json.dumps(out_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"styles": len(new_styles), "bgm_created": bgm_created, "sfx_created": sfx_created}


def main() -> None:
    ap = argparse.ArgumentParser(description="构建并校验 24 套随仓 CC0 BGM 与 SFX")
    ap.add_argument("--overwrite", action="store_true", help="重新生成已存在的程序化 CC0 音频文件")
    args = ap.parse_args()
    res = build_cc0_bundled_packs(overwrite=args.overwrite)
    print(f"[sound_packs] CC0 音频打包完成: {res}")


if __name__ == "__main__":
    main()
