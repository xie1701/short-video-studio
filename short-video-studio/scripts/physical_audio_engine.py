#!/usr/bin/env python3
"""
physical_audio_engine.py · 物理建模乐器与物质拟音引擎（Opuscar Wave 1）

基于仓内 MIT 物理音频内核（``opuscar_audio.pluck`` + ``opuscar_audio.sfx``），
为 6 大物理材质合成器提供 100% 离线、确定性、零 PyTorch 的物理声音设计能力：
1. 6 套材质专属物理声音配方（``MATERIAL_SOUND_RECIPES``），自动兼容 7 个历史 ``OPUS_PRESET_IDS`` 别名；
2. 19 种物质拟音原语（宣纸落墨/朱砂木印/滚筒扫纸/铅笔划纸/灯箱开关/水彩蘸水/显像管开机等），
   可供无实拍全屏动效与有实拍口播卡片共同复用；
3. 基于物理建模乐器的低密度、留白感有机配乐层（``compose_musical_cue``），告别死板循环电子 BGM；
4. 事件驱动 0ms 声画咬合音景合成器（``synthesize_soundscape``），支持转场 J-cut 声先入画与
   ``type == "silence"`` 真实 ``-60dB`` 静音呼吸留白；
5. 全仓统一母带响度与真峰防回抬精修（``master_audio_true_peak_safe``）：
   严格对齐 ``-14.0 ± 1.5 LUFS``、真峰 ``<= -0.5 dBTP``，若编码后 AAC/WAV 超真峰则仅从
   原始未压缩混合 WAV 调低 ``alimiter`` ceiling 重压（最多 2 轮），绝不二次重编有损 AAC；
6. Tier 2 可选采样乐器库检测与 CC-BY 署名钩子（``detect_tier2_sampler``）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import numpy as np
from scipy.signal import butter, sosfilt

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (  # noqa: E402
    LOUDNESS_TOLERANCE_LUFS,
    TARGET_LUFS,
    TP_MAX_DBTP,
    find_bin,
    measure_lufs_ebur128,
    read_wav_as_48k_stereo,
    run_cmd,
    write_wav_48k_stereo,
)
from opuscar_audio import HAS_NUMBA, pluck as P, sfx as S  # noqa: E402

SR = int(S.SR)  # 48000 Hz
DEFAULT_TARGET_LUFS = float(TARGET_LUFS)          # -14.0 LUFS
DEFAULT_LUFS_TOLERANCE = float(LOUDNESS_TOLERANCE_LUFS)  # ±1.5 LU
DEFAULT_MAX_DBTP = float(TP_MAX_DBTP)             # -0.5 dBTP

CANONICAL_MATERIALS: Tuple[str, ...] = (
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
)

# 兼容 6 大内置材质、7 大历史 OPUS_PRESET_IDS、连字符变体与常见中文简称
MATERIAL_ALIASES: Dict[str, str] = {
    # 1. ink_wash_paper
    "ink_wash_paper": "ink_wash_paper",
    "ink-wash-paper": "ink_wash_paper",
    "ink_wash": "ink_wash_paper",
    "ink-wash": "ink_wash_paper",
    "inkwash": "ink_wash_paper",
    "xuan_paper": "ink_wash_paper",
    "水墨": "ink_wash_paper",
    "水墨宣纸": "ink_wash_paper",
    "宣纸": "ink_wash_paper",
    # 2. risograph_print
    "risograph_print": "risograph_print",
    "risograph-print": "risograph_print",
    "risograph": "risograph_print",
    "riso": "risograph_print",
    "swiss_motion": "risograph_print",
    "swiss-motion": "risograph_print",
    "swissmotion": "risograph_print",
    "孔版": "risograph_print",
    "孔版印刷": "risograph_print",
    # 3. blueprint_draft
    "blueprint_draft": "blueprint_draft",
    "blueprint-draft": "blueprint_draft",
    "blueprint": "blueprint_draft",
    "blue-print": "blueprint_draft",
    "cyanotype": "blueprint_draft",
    "蓝图": "blueprint_draft",
    "蓝晒": "blueprint_draft",
    "工程蓝图": "blueprint_draft",
    # 4. archive_lighttable
    "archive_lighttable": "archive_lighttable",
    "archive-lighttable": "archive_lighttable",
    "archivelighttable": "archive_lighttable",
    "lighttable": "archive_lighttable",
    "briefing_board": "archive_lighttable",
    "briefing-board": "archive_lighttable",
    "briefingboard": "archive_lighttable",
    "档案": "archive_lighttable",
    "灯箱": "archive_lighttable",
    "档案灯箱": "archive_lighttable",
    # 5. watercolor_journal
    "watercolor_journal": "watercolor_journal",
    "watercolor-journal": "watercolor_journal",
    "watercolor": "watercolor_journal",
    "watercolor_brush": "watercolor_journal",
    "watercolor-brush": "watercolor_journal",
    "sketchnote": "watercolor_journal",
    "sketch-note": "watercolor_journal",
    "journal": "watercolor_journal",
    "水彩": "watercolor_journal",
    "水彩手账": "watercolor_journal",
    "手账": "watercolor_journal",
    # 6. crt_phosphor
    "crt_phosphor": "crt_phosphor",
    "crt-phosphor": "crt_phosphor",
    "crt": "crt_phosphor",
    "phosphor": "crt_phosphor",
    "dataviz_card": "crt_phosphor",
    "dataviz-card": "crt_phosphor",
    "dataviz": "crt_phosphor",
    "data-viz": "crt_phosphor",
    "terminal": "crt_phosphor",
    "显像管": "crt_phosphor",
    "荧光屏": "crt_phosphor",
}

_TRANSITION_EVENT_TYPES = frozenset({
    "transition",
    "scene_change",
    "scene_cut",
    "wipe",
    "chapter_turn",
    "page_turn",
    "sweep",
    "slide",
})

# 6 套材质专属物理声音配方
MATERIAL_SOUND_RECIPES: Dict[str, Dict[str, Any]] = {
    "ink_wash_paper": {
        "id": "ink_wash_paper",
        "name_cn": "水墨宣纸",
        "sound_family": "ink_organic",
        "foley_cues": ("ink_drop", "brush_sweep", "seal_stamp", "paper_turn"),
        "instruments": {
            "lead": "guqin",
            "accent": "pipa",
        },
        "event_cue_map": {
            "transition": "brush_sweep",
            "scene_change": "brush_sweep",
            "page_turn": "paper_turn",
            "chapter_turn": "paper_turn",
            "turn": "paper_turn",
            "impact": "ink_drop",
            "stamp": "seal_stamp",
            "seal": "seal_stamp",
            "reveal": "ink_drop",
            "accent": "ink_drop",
            "text": "paper_turn",
            "beat": "ink_drop",
            "default": "ink_drop",
        },
        "musical_profile": {
            "scale_lead": ["D3", "E3", "G3", "A3", "B3", "D4"],
            "scale_accent": ["A4", "B4", "D5", "E5", "G4"],
            "phrase_gap_sec": 2.35,
            "lead_vel": 0.62,
            "accent_vel": 0.44,
            "lead_gain": 0.56,
            "accent_gain": 0.32,
            "use_bend": True,
            "use_harmonic": True,
        },
        "ambience_profile": {
            "kind": "xuan_room",
            "lo_hz": 55.0,
            "hi_hz": 480.0,
            "rms_target": 0.018,
        },
    },
    "risograph_print": {
        "id": "risograph_print",
        "name_cn": "孔版油墨印刷",
        "sound_family": "print_tactile",
        "foley_cues": ("roller_sweep", "paper_feed", "plate_snap"),
        "instruments": {
            "lead": "acoustic_guitar",
            "accent": "kalimba",
        },
        "event_cue_map": {
            "transition": "roller_sweep",
            "scene_change": "roller_sweep",
            "page_turn": "paper_feed",
            "chapter_turn": "paper_feed",
            "impact": "plate_snap",
            "stamp": "plate_snap",
            "reveal": "paper_feed",
            "accent": "plate_snap",
            "text": "paper_feed",
            "beat": "plate_snap",
            "default": "plate_snap",
        },
        "musical_profile": {
            "scale_lead": ["G3", "B3", "D4", "E4", "G4", "A4"],
            "scale_accent": ["D5", "E5", "G5", "B4", "A4"],
            "phrase_gap_sec": 1.85,
            "lead_vel": 0.60,
            "accent_vel": 0.46,
            "lead_gain": 0.50,
            "accent_gain": 0.34,
            "use_strum": True,
        },
        "ambience_profile": {
            "kind": "print_studio",
            "lo_hz": 75.0,
            "hi_hz": 680.0,
            "rms_target": 0.018,
        },
    },
    "blueprint_draft": {
        "id": "blueprint_draft",
        "name_cn": "工程蓝晒制图",
        "sound_family": "drafting_precision",
        "foley_cues": ("pencil_draw", "ruler_tap", "dial_tick"),
        "instruments": {
            "lead": "music_box",
            "accent": "upright_bass_pizz",
        },
        "event_cue_map": {
            "transition": "pencil_draw",
            "scene_change": "pencil_draw",
            "draw": "pencil_draw",
            "impact": "ruler_tap",
            "stamp": "ruler_tap",
            "reveal": "dial_tick",
            "accent": "ruler_tap",
            "click": "dial_tick",
            "text": "dial_tick",
            "beat": "dial_tick",
            "default": "dial_tick",
        },
        "musical_profile": {
            "scale_lead": ["C5", "D5", "E5", "G5", "A5", "B4"],
            "scale_accent": ["C2", "G2", "A2", "F2", "D2"],
            "phrase_gap_sec": 1.95,
            "lead_vel": 0.52,
            "accent_vel": 0.64,
            "lead_gain": 0.38,
            "accent_gain": 0.52,
        },
        "ambience_profile": {
            "kind": "drafting_room",
            "lo_hz": 70.0,
            "hi_hz": 560.0,
            "rms_target": 0.017,
        },
    },
    "archive_lighttable": {
        "id": "archive_lighttable",
        "name_cn": "档案背光灯箱",
        "sound_family": "archive_mechanical",
        "foley_cues": ("lightbox_click", "slide_advance", "page_flip"),
        "instruments": {
            "lead": "upright_bass_pizz",
            "accent": "harp",
        },
        "event_cue_map": {
            "transition": "slide_advance",
            "scene_change": "slide_advance",
            "page_turn": "page_flip",
            "chapter_turn": "page_flip",
            "impact": "lightbox_click",
            "stamp": "lightbox_click",
            "click": "lightbox_click",
            "reveal": "slide_advance",
            "accent": "lightbox_click",
            "text": "page_flip",
            "beat": "lightbox_click",
            "default": "lightbox_click",
        },
        "musical_profile": {
            "scale_lead": ["A2", "C3", "D3", "E3", "G3", "A3"],
            "scale_accent": ["A4", "C5", "E5", "G4", "B4"],
            "phrase_gap_sec": 2.10,
            "lead_vel": 0.64,
            "accent_vel": 0.48,
            "lead_gain": 0.52,
            "accent_gain": 0.38,
            "use_arp": True,
        },
        "ambience_profile": {
            "kind": "lightbox_hum",
            "lo_hz": 65.0,
            "hi_hz": 520.0,
            "hum_hz": 120.0,
            "rms_target": 0.018,
        },
    },
    "watercolor_journal": {
        "id": "watercolor_journal",
        "name_cn": "冷压水彩手账",
        "sound_family": "journal_watercolor",
        "foley_cues": ("water_dip", "paper_fold", "wash_stroke"),
        "instruments": {
            "lead": "nylon_guitar",
            "accent": "harp",
        },
        "event_cue_map": {
            "transition": "wash_stroke",
            "scene_change": "wash_stroke",
            "page_turn": "paper_fold",
            "chapter_turn": "paper_fold",
            "impact": "water_dip",
            "stamp": "paper_fold",
            "reveal": "water_dip",
            "accent": "water_dip",
            "text": "paper_fold",
            "beat": "water_dip",
            "default": "water_dip",
        },
        "musical_profile": {
            "scale_lead": ["F3", "A3", "C4", "D4", "G4", "A4"],
            "scale_accent": ["C5", "D5", "F5", "A4", "G4"],
            "phrase_gap_sec": 2.20,
            "lead_vel": 0.58,
            "accent_vel": 0.45,
            "lead_gain": 0.52,
            "accent_gain": 0.36,
            "use_strum": True,
        },
        "ambience_profile": {
            "kind": "sunlit_journal",
            "lo_hz": 85.0,
            "hi_hz": 780.0,
            "rms_target": 0.017,
        },
    },
    "crt_phosphor": {
        "id": "crt_phosphor",
        "name_cn": "显像管荧光屏",
        "sound_family": "analog_crt",
        "foley_cues": ("crt_power", "tape_latch", "scan_blip"),
        "instruments": {
            "lead": "shamisen",
            "accent": "kalimba",
        },
        "event_cue_map": {
            "transition": "crt_power",
            "scene_change": "crt_power",
            "power": "crt_power",
            "impact": "tape_latch",
            "stamp": "tape_latch",
            "click": "scan_blip",
            "reveal": "scan_blip",
            "accent": "scan_blip",
            "text": "scan_blip",
            "beat": "scan_blip",
            "default": "scan_blip",
        },
        "musical_profile": {
            "scale_lead": ["D3", "Eb3", "G3", "A3", "C4", "D4"],
            "scale_accent": ["D5", "G5", "A4", "C5", "F5"],
            "phrase_gap_sec": 1.90,
            "lead_vel": 0.58,
            "accent_vel": 0.48,
            "lead_gain": 0.48,
            "accent_gain": 0.36,
        },
        "ambience_profile": {
            "kind": "crt_cabinet",
            "lo_hz": 55.0,
            "hi_hz": 1200.0,
            "hum_hz": 60.0,
            "rms_target": 0.019,
        },
    },
}

# Tier 2 可选采样乐器 CC-BY 署名规则（CC0 曲库无需强制署名，但 CC-BY 曲库必须落盘 CREDITS）
TIER2_SAMPLER_CREDIT_RULES: Dict[str, Dict[str, str]] = {
    "piano": {
        "library": "salamander",
        "license": "CC BY 3.0",
        "credit": (
            'Piano: "Salamander Grand Piano V3" by Alexander Holm, '
            "licensed under CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/)"
        ),
    },
    "grand_piano": {
        "library": "salamander",
        "license": "CC BY 3.0",
        "credit": (
            'Piano: "Salamander Grand Piano V3" by Alexander Holm, '
            "licensed under CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/)"
        ),
    },
    "drum_kit": {
        "library": "muldjord",
        "license": "CC BY 4.0",
        "credit": (
            'Drums: "MuldjordKit" by Lars Muldjord (drumgizmo.org), FreePats version, '
            "licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)"
        ),
    },
}


def normalize_material_id(name: Optional[str], default: str = "ink_wash_paper") -> str:
    """将材质 ID、7 大历史 OPUS_PRESET_IDS 别名或中文简称规范化至 6 套内置材质之一。"""
    fallback = default if default in MATERIAL_SOUND_RECIPES else "ink_wash_paper"
    if not name:
        return fallback
    raw = str(name).strip().lower()
    if raw in MATERIAL_SOUND_RECIPES:
        return raw
    if raw in MATERIAL_ALIASES:
        return MATERIAL_ALIASES[raw]
    under = raw.replace("-", "_").replace(" ", "_")
    if under in MATERIAL_SOUND_RECIPES:
        return under
    if under in MATERIAL_ALIASES:
        return MATERIAL_ALIASES[under]
    for key, target in MATERIAL_ALIASES.items():
        if key and len(key) >= 3 and key in raw:
            return target
    return fallback


# ---------------------------------------------------------------------------
# 1. 物质拟音核心（19 种 6 风格专属物理拟音）
# ---------------------------------------------------------------------------

def _bp(x: np.ndarray, lo: float, hi: float, order: int = 2, sr: int = SR) -> np.ndarray:
    nyq = sr * 0.5
    lo_c = max(20.0, min(float(lo), nyq * 0.92))
    hi_c = max(lo_c + 20.0, min(float(hi), nyq * 0.96))
    return sosfilt(butter(order, [lo_c, hi_c], "band", fs=sr, output="sos"), x)


def _lp(x: np.ndarray, fc: float, order: int = 2, sr: int = SR) -> np.ndarray:
    fc_c = max(25.0, min(float(fc), sr * 0.48))
    return sosfilt(butter(order, fc_c, "low", fs=sr, output="sos"), x)


def _hp(x: np.ndarray, fc: float, order: int = 2, sr: int = SR) -> np.ndarray:
    fc_c = max(15.0, min(float(fc), sr * 0.45))
    return sosfilt(butter(order, fc_c, "high", fs=sr, output="sos"), x)


def _norm_f32(x: np.ndarray, peak: float = 0.92) -> np.ndarray:
    arr = np.asarray(x, dtype=np.float64)
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    m = float(np.max(np.abs(arr))) if arr.size else 0.0
    if m > 1e-9:
        arr = arr * (float(peak) / m)
    # 末尾 8ms 柔收防爆音
    tail = min(len(arr), int(0.008 * SR))
    if tail > 2:
        arr[-tail:] *= np.linspace(1.0, 0.0, tail)
    return arr.astype(np.float32)


def _sweep_envelope(tt: np.ndarray, dur: float, peak_at_sec: Optional[float] = None) -> np.ndarray:
    """构造平滑扫频包络，允许把能量波峰精准锚定在 ``peak_at_sec``（匹配 J-cut 切点）。"""
    if peak_at_sec is None:
        return np.sin(np.pi * np.clip(tt / max(dur, 1e-4), 0.0, 1.0)) ** 1.6
    pk = float(np.clip(peak_at_sec, 0.006, max(0.012, dur - 0.02)))
    left = np.clip(tt / pk, 0.0, 1.0)
    right = np.clip((dur - tt) / max(dur - pk, 1e-4), 0.0, 1.0)
    env = np.where(tt <= pk, np.sin(0.5 * np.pi * left) ** 1.8, np.sin(0.5 * np.pi * right) ** 1.5)
    # 在切点 pk 处加一道极短的自然聚焦脉冲，保证峰值误差稳定 < 10ms
    focus = np.exp(-0.5 * ((tt - pk) / 0.012) ** 2)
    return env * (0.65 + 0.55 * focus)


def _swept_bandpass(
    rng: np.random.Generator,
    dur: float,
    f_lo: float,
    f_hi: float,
    peak_at_sec: Optional[float] = None,
    bw_ratio: float = 0.35,
) -> np.ndarray:
    n = max(64, int(round(dur * SR)))
    tt = np.arange(n, dtype=np.float64) / SR
    nz = rng.standard_normal(n)
    out = np.zeros(n, dtype=np.float64)
    block = 480
    pk_norm = (float(peak_at_sec) / max(dur, 1e-4)) if peak_at_sec is not None else 0.5
    pk_norm = float(np.clip(pk_norm, 0.05, 0.95))
    for i in range(0, n, block):
        hi = min(n, i + block)
        pos = i / max(n, 1)
        shape = math.sin(0.5 * math.pi * (pos / pk_norm)) if pos <= pk_norm else math.sin(
            0.5 * math.pi * ((1.0 - pos) / max(1.0 - pk_norm, 1e-4))
        )
        fc = f_lo + (f_hi - f_lo) * max(0.0, shape)
        lo_f = max(40.0, fc * (1.0 - bw_ratio))
        hi_f = min(SR * 0.45, fc * (1.0 + bw_ratio))
        seg = _bp(nz[max(0, i - 1600):hi], lo_f, hi_f)[-(hi - i):]
        out[i:hi] = seg
    env = _sweep_envelope(tt, dur, peak_at_sec=peak_at_sec)
    return out * env


def _synth_foley_mono(
    cue: str,
    rng: np.random.Generator,
    peak_at_sec: Optional[float] = None,
) -> np.ndarray:
    """纯 NumPy/SciPy 合成单个物质拟音原语（48kHz mono float32）。"""
    # —— 1. ink_wash_paper ——
    if cue == "ink_drop":
        # 宣纸落墨：水滴高瞬态微泡音 + 宣纸吸水柔润扩散尾
        d = 0.24
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        freq = 560.0 + 980.0 * (1.0 - np.exp(-tt / 0.018))
        bubble = np.sin(2.0 * np.pi * np.cumsum(freq) / SR) * np.exp(-tt / 0.022)
        impact = _hp(rng.standard_normal(n), 1800.0) * np.exp(-tt / 0.003) * 0.85
        soak = _bp(rng.standard_normal(n), 420.0, 2100.0) * np.exp(-tt / 0.065) * 0.42
        return _norm_f32(impact + bubble * 0.95 + soak)

    if cue == "brush_sweep":
        # 毛笔扫纸破风：羊毫掠过宣纸纤维的带通扫频 + 纸齿颗粒感
        d = 0.36
        pk = peak_at_sec if peak_at_sec is not None else 0.18
        sweep = _swept_bandpass(rng, d, 420.0, 2700.0, peak_at_sec=pk, bw_ratio=0.38)
        tt = np.arange(len(sweep), dtype=np.float64) / SR
        grain = 0.78 + 0.22 * np.sin(2.0 * np.pi * 34.0 * tt)
        soft_air = _lp(rng.standard_normal(len(sweep)), 520.0) * _sweep_envelope(tt, d, pk) * 0.28
        return _norm_f32(sweep * grain + soft_air)

    if cue == "seal_stamp":
        # 朱砂木印盖纸：沉实木墩压纸低频钝响 + 纸面干脆落印瞬态
        d = 0.28
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        wood = (
            np.sin(2.0 * np.pi * 105.0 * tt * (1.0 - 0.28 * tt)) * np.exp(-tt / 0.038)
            + 0.55 * np.sin(2.0 * np.pi * 245.0 * tt) * np.exp(-tt / 0.018)
        )
        press = _bp(rng.standard_normal(n), 850.0, 3200.0) * np.exp(-tt / 0.007) * 1.05
        paper_settle = _bp(rng.standard_normal(n), 320.0, 1200.0) * np.exp(-tt / 0.032) * 0.45
        return _norm_f32(wood * 0.95 + press + paper_settle)

    if cue == "paper_turn":
        # 宣纸轻翻：薄韧纸张轻拂双波包
        d = 0.30
        pk = peak_at_sec if peak_at_sec is not None else 0.14
        base = _swept_bandpass(rng, d, 680.0, 3400.0, peak_at_sec=pk, bw_ratio=0.42)
        tt = np.arange(len(base), dtype=np.float64) / SR
        flutter = 0.72 + 0.28 * np.abs(np.sin(2.0 * np.pi * 11.0 * tt))
        return _norm_f32(base * flutter)

    # —— 2. risograph_print ——
    if cue == "roller_sweep":
        # 油墨滚筒扫纸：低频机械滚轴声 + 刮墨摩擦扫频
        d = 0.36
        pk = peak_at_sec if peak_at_sec is not None else 0.18
        sweep = _swept_bandpass(rng, d, 380.0, 2400.0, peak_at_sec=pk, bw_ratio=0.35)
        tt = np.arange(len(sweep), dtype=np.float64) / SR
        env = _sweep_envelope(tt, d, pk)
        drum = (0.45 * np.sin(2.0 * np.pi * 115.0 * tt) + 0.25 * np.sin(2.0 * np.pi * 230.0 * tt)) * env
        return _norm_f32(sweep + drum * 0.55)

    if cue == "paper_feed":
        # 高速走纸：进纸轮轻咬瞬态 + 干脆纸张高速滑出
        d = 0.24
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        grab = _hp(rng.standard_normal(n), 2200.0) * np.exp(-tt / 0.004) * 1.1
        zip_body = _bp(rng.standard_normal(n), 1300.0, 4800.0) * np.exp(-tt / 0.055) * (0.7 + 0.3 * np.sin(2.0 * np.pi * 45.0 * tt))
        return _norm_f32(grab + zip_body * 0.75)

    if cue == "plate_snap":
        # 错版节拍弹跳：紧凑版面机械弹扣（复用 sfx.clack 物理骨架）
        S.seed(int(rng.integers(1, 100000)))
        base = S.clack(pitch=1.12, v=1.0)
        n = len(base)
        tt = np.arange(n, dtype=np.float64) / SR
        snap = np.sin(2.0 * np.pi * 1680.0 * tt) * np.exp(-tt / 0.009) * 0.45
        return _norm_f32(base + snap)

    # —— 3. blueprint_draft ——
    if cue == "pencil_draw":
        # 铅笔划纸：石墨笔尖划过绘图硫酸纸的高频颗粒摩擦
        d = 0.34
        pk = peak_at_sec if peak_at_sec is not None else 0.17
        scratch = _swept_bandpass(rng, d, 1400.0, 5200.0, peak_at_sec=pk, bw_ratio=0.36)
        tt = np.arange(len(scratch), dtype=np.float64) / SR
        tremor = 0.70 + 0.30 * np.sin(2.0 * np.pi * 58.0 * tt)
        return _norm_f32(scratch * tremor)

    if cue == "ruler_tap":
        # 金属直尺轻叩：阳极氧化铝直尺轻敲桌面的清脆模态共振
        d = 0.22
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        tap = _hp(rng.standard_normal(n), 2400.0) * np.exp(-tt / 0.0025) * 0.9
        modes = (
            1.0 * np.sin(2.0 * np.pi * 1420.0 * tt) * np.exp(-tt / 0.032)
            + 0.55 * np.sin(2.0 * np.pi * 2890.0 * tt) * np.exp(-tt / 0.018)
            + 0.30 * np.sin(2.0 * np.pi * 4680.0 * tt) * np.exp(-tt / 0.010)
            + 0.35 * np.sin(2.0 * np.pi * 310.0 * tt) * np.exp(-tt / 0.022)
        )
        return _norm_f32(tap + modes)

    if cue == "dial_tick":
        # 精密刻度咔嗒：游标卡尺/分度盘棘轮单格极短瞬态
        d = 0.075
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        tr = _hp(rng.standard_normal(n), 2800.0) * np.exp(-tt / 0.0018)
        ping = (
            0.75 * np.sin(2.0 * np.pi * 3350.0 * tt) * np.exp(-tt / 0.007)
            + 0.40 * np.sin(2.0 * np.pi * 5100.0 * tt) * np.exp(-tt / 0.004)
            + 0.30 * np.sin(2.0 * np.pi * 620.0 * tt) * np.exp(-tt / 0.009)
        )
        return _norm_f32(tr * 0.9 + ping)

    # —— 4. archive_lighttable ——
    if cue == "lightbox_click":
        # 灯箱机械开关：两段式拨动开关咔嗒 + 玻璃箱体轻微低频共振
        d = 0.14
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        c1 = (_hp(rng.standard_normal(n), 2000.0) * np.exp(-tt / 0.0022)
              + 0.7 * np.sin(2.0 * np.pi * 2150.0 * tt) * np.exp(-tt / 0.008))
        off = int(0.018 * SR)
        c2 = np.zeros(n, dtype=np.float64)
        tt2 = np.arange(n - off, dtype=np.float64) / SR
        c2[off:] = (
            _hp(rng.standard_normal(n - off), 1800.0) * np.exp(-tt2 / 0.0025) * 0.55
            + 0.45 * np.sin(2.0 * np.pi * 1650.0 * tt2) * np.exp(-tt2 / 0.010)
        )
        body = 0.42 * np.sin(2.0 * np.pi * 135.0 * tt) * np.exp(-tt / 0.025)
        return _norm_f32(c1 + c2 + body)

    if cue == "slide_advance":
        # 幻灯片滑轨推进：金属导轨平滑滑行 + 切点咔嗒落位
        d = 0.34
        pk = peak_at_sec if peak_at_sec is not None else 0.18
        glide = _swept_bandpass(rng, d, 820.0, 3200.0, peak_at_sec=pk, bw_ratio=0.32)
        n = len(glide)
        detent = np.zeros(n, dtype=np.float64)
        s_idx = min(n - 64, max(0, int(round(pk * SR))))
        rem = n - s_idx
        td = np.arange(rem, dtype=np.float64) / SR
        detent[s_idx:] = (
            _hp(rng.standard_normal(rem), 2200.0) * np.exp(-td / 0.003) * 0.9
            + 0.7 * np.sin(2.0 * np.pi * 1950.0 * td) * np.exp(-td / 0.011)
        )
        return _norm_f32(glide * 0.65 + detent)

    if cue == "page_flip":
        # 档案翻页：厚棉档案纸清脆翻动双峰
        d = 0.30
        pk = peak_at_sec if peak_at_sec is not None else 0.14
        flip = _swept_bandpass(rng, d, 560.0, 3800.0, peak_at_sec=pk, bw_ratio=0.44)
        tt = np.arange(len(flip), dtype=np.float64) / SR
        crisp = _bp(rng.standard_normal(len(flip)), 2200.0, 5600.0) * _sweep_envelope(tt, d, pk) * 0.35
        return _norm_f32(flip + crisp)

    # —— 5. watercolor_journal ——
    if cue == "water_dip":
        # 毛笔蘸水：瓷杯水面轻点气泡上扬 + 细微水波荡漾
        d = 0.28
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        f1 = 460.0 + 620.0 * (1.0 - np.exp(-tt / 0.022))
        b1 = np.sin(2.0 * np.pi * np.cumsum(f1) / SR) * np.exp(-tt / 0.026)
        splash = _bp(rng.standard_normal(n), 750.0, 3200.0) * np.exp(-tt / 0.014) * 0.65
        off = int(0.032 * SR)
        b2 = np.zeros(n, dtype=np.float64)
        tt2 = np.arange(n - off, dtype=np.float64) / SR
        f2 = 720.0 + 680.0 * (1.0 - np.exp(-tt2 / 0.018))
        b2[off:] = 0.50 * np.sin(2.0 * np.pi * np.cumsum(f2) / SR) * np.exp(-tt2 / 0.024)
        return _norm_f32(b1 + b2 + splash)

    if cue == "paper_fold":
        # 厚水彩纸翻折：300g 冷压纸温润折痕与低中频纸身回响
        d = 0.32
        pk = peak_at_sec if peak_at_sec is not None else 0.15
        fold = _swept_bandpass(rng, d, 380.0, 2300.0, peak_at_sec=pk, bw_ratio=0.40)
        tt = np.arange(len(fold), dtype=np.float64) / SR
        crease = _lp(rng.standard_normal(len(fold)), 420.0) * _sweep_envelope(tt, d, pk) * 0.45
        return _norm_f32(fold + crease)

    if cue == "wash_stroke":
        # 柔笔涂抹：饱满水彩大圆笔湿润铺色
        d = 0.38
        pk = peak_at_sec if peak_at_sec is not None else 0.18
        wash = _swept_bandpass(rng, d, 280.0, 1750.0, peak_at_sec=pk, bw_ratio=0.42)
        tt = np.arange(len(wash), dtype=np.float64) / SR
        velvet = _bp(rng.standard_normal(len(wash)), 180.0, 720.0) * _sweep_envelope(tt, d, pk) * 0.40
        return _norm_f32(wash + velvet)

    # —— 6. crt_phosphor ——
    if cue == "crt_power":
        # 显像管高压嗡鸣开机：切点开关弹响 + 消磁低频嗡鸣 + 柔和荧光扫描上扬
        d = 0.42
        pk = peak_at_sec if peak_at_sec is not None else 0.008
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        env = _sweep_envelope(tt, d, pk) if peak_at_sec is not None else np.exp(-tt / 0.16)
        hum = (
            0.75 * np.sin(2.0 * np.pi * 60.0 * tt)
            + 0.55 * np.sin(2.0 * np.pi * 120.0 * tt)
            + 0.25 * np.sin(2.0 * np.pi * 180.0 * tt)
        ) * env
        chirp_f = 3400.0 + 3800.0 * np.clip(tt / max(d, 1e-3), 0.0, 1.0)
        chirp = 0.18 * np.sin(2.0 * np.pi * np.cumsum(chirp_f) / SR) * env
        sw_idx = min(n - 64, max(0, int(round(pk * SR))))
        rem = n - sw_idx
        ts = np.arange(rem, dtype=np.float64) / SR
        sw = np.zeros(n, dtype=np.float64)
        sw[sw_idx:] = (
            _hp(rng.standard_normal(rem), 1900.0) * np.exp(-ts / 0.003) * 1.1
            + 0.65 * np.sin(2.0 * np.pi * 1450.0 * ts) * np.exp(-ts / 0.010)
        )
        return _norm_f32(hum * 0.65 + chirp + sw)

    if cue == "tape_latch":
        # 磁带仓咔嗒：扎实机械卡扣咬合 + 塑料金属腔体钝震
        S.seed(int(rng.integers(1, 100000)))
        clk = S.clack(pitch=0.92, v=1.0)
        d = 0.14
        n = max(len(clk), int(round(d * SR)))
        out = np.zeros(n, dtype=np.float64)
        out[:len(clk)] += clk
        tt = np.arange(n, dtype=np.float64) / SR
        chassis = 0.50 * np.sin(2.0 * np.pi * 145.0 * tt) * np.exp(-tt / 0.022)
        return _norm_f32(out + chassis)

    if cue == "scan_blip":
        # 模拟扫描脉冲：柔边示波器短促谐波脉冲（零刺耳削波）
        d = 0.11
        n = int(round(d * SR))
        tt = np.arange(n, dtype=np.float64) / SR
        atk = np.minimum(1.0, tt / 0.0025)
        dec = np.exp(-tt / 0.024)
        tone = (
            0.85 * np.sin(2.0 * np.pi * 1760.0 * tt)
            + 0.35 * np.sin(2.0 * np.pi * 880.0 * tt)
            + 0.18 * np.sin(2.0 * np.pi * 2640.0 * tt) * np.exp(-tt / 0.012)
        )
        click_edge = _hp(rng.standard_normal(n), 2800.0) * np.exp(-tt / 0.002) * 0.35
        return _norm_f32((tone * atk * dec) + click_edge)

    # 兜底：平滑短瞬态
    S.seed(int(rng.integers(1, 100000)))
    return _norm_f32(S.click(pitch=1.0, v=1.0))


def _resolve_cue_name(material_id: str, cue_type: str) -> str:
    mat = normalize_material_id(material_id)
    recipe = MATERIAL_SOUND_RECIPES[mat]
    raw = str(cue_type or "default").strip().lower().replace("-", "_")
    # 如果调用方直接传了任意 6 套材质中的具名拟音原语，优先直达
    for rec in MATERIAL_SOUND_RECIPES.values():
        if raw in rec["foley_cues"]:
            return raw
    ev_map = recipe["event_cue_map"]
    return ev_map.get(raw, ev_map["default"])


def render_foley_cue(
    material_id: str,
    cue_type: str,
    out_wav: Optional[Union[str, Path]] = None,
    intensity: float = 1.0,
    seed: int = 7,
    stereo: bool = False,
    pan: float = 0.0,
    peak_at_sec: Optional[float] = None,
) -> np.ndarray:
    """合成指定材质与类型的物理物质拟音（48kHz float32），可选直接写盘为 48kHz 立体声 WAV。"""
    mat = normalize_material_id(material_id)
    resolved_cue = _resolve_cue_name(mat, cue_type)
    rng = np.random.default_rng(int(seed))
    mono = _synth_foley_mono(resolved_cue, rng, peak_at_sec=peak_at_sec)
    gain = float(np.clip(float(intensity), 0.05, 1.5)) * 0.85
    mono = np.clip(mono * gain, -0.98, 0.98).astype(np.float32)

    p = float(np.clip(float(pan), -1.0, 1.0))
    l_gain = float(math.cos((p + 1.0) * math.pi * 0.25) * 1.41421356)
    r_gain = float(math.sin((p + 1.0) * math.pi * 0.25) * 1.41421356)
    st = np.column_stack([mono * l_gain, mono * r_gain]).astype(np.float32)
    pk = float(np.max(np.abs(st))) if st.size else 0.0
    if pk > 0.96:
        st *= np.float32(0.96 / pk)

    if out_wav is not None:
        write_wav_48k_stereo(Path(out_wav), st, SR)

    return st if stereo else mono


# ---------------------------------------------------------------------------
# 2. 物理建模乐器有机配乐层（低密度、强留白、有呼吸）
# ---------------------------------------------------------------------------

def _add_micro_room(stereo: np.ndarray, sr: int = SR, wet: float = 0.14) -> np.ndarray:
    """轻量纯 NumPy 早期反射空间感（两路错位短延迟 + 低通柔化，杜绝干涩直通单声道）。"""
    if len(stereo) < 64:
        return stereo
    d1 = int(0.017 * sr)
    d2 = int(0.031 * sr)
    ref = np.zeros_like(stereo, dtype=np.float64)
    if d1 < len(stereo):
        ref[d1:, 0] += stereo[:-d1, 1] * 0.65
        ref[d1:, 1] += stereo[:-d1, 0] * 0.55
    if d2 < len(stereo):
        ref[d2:, 0] += stereo[:-d2, 0] * 0.35
        ref[d2:, 1] += stereo[:-d2, 1] * 0.45
    ref[:, 0] = _lp(ref[:, 0], 3200.0, order=1, sr=sr)
    ref[:, 1] = _lp(ref[:, 1], 3200.0, order=1, sr=sr)
    return (stereo.astype(np.float64) + ref * float(wet)).astype(np.float32)


def _in_any_silence(t: float, silence_windows: Sequence[Tuple[float, float]], margin: float = 0.12) -> bool:
    for s0, s1 in silence_windows:
        if (s0 - margin) <= t <= (s1 + 0.05):
            return True
    return False


def compose_musical_cue(
    material_id: str,
    duration_sec: float,
    events: Optional[Sequence[Dict[str, Any]]] = None,
    seed: int = 11,
    sr: int = SR,
) -> np.ndarray:
    """用 ``pluck.py`` 物理建模乐器实时合成低密度、留白感极强的有机配乐层（48kHz stereo float32）。"""
    mat = normalize_material_id(material_id)
    recipe = MATERIAL_SOUND_RECIPES[mat]
    inst = recipe["instruments"]
    prof = recipe["musical_profile"]

    dur = max(0.5, float(duration_sec))
    n_samples = int(round(dur * sr))
    buf = np.zeros((n_samples, 2), dtype=np.float64)

    rng = np.random.default_rng(int(seed))
    P.seed(int(seed))

    # 解析静音区间与重要视觉落点（避免在静音窗口内起音，在视觉强调点轻柔点题）
    silence_windows: List[Tuple[float, float]] = []
    cue_times: List[float] = []
    for ev in (events or []):
        if not isinstance(ev, dict):
            continue
        et = str(ev.get("type", "")).strip().lower()
        t0 = float(ev.get("t", 0.0))
        if et == "silence":
            t1 = float(ev.get("t1", t0 + float(ev.get("duration", 0.0))))
            if t1 > t0:
                silence_windows.append((max(0.0, t0), min(dur, t1)))
        elif et in ("impact", "stamp", "reveal", "transition", "accent"):
            if 0.1 <= t0 <= dur - 0.25:
                cue_times.append(t0)

    lead_name = inst["lead"]
    accent_name = inst["accent"]
    lead_scale: List[str] = list(prof["scale_lead"])
    accent_scale: List[str] = list(prof["scale_accent"])
    phrase_gap = float(prof.get("phrase_gap_sec", 2.1))
    lead_vel = float(prof.get("lead_vel", 0.60))
    accent_vel = float(prof.get("accent_vel", 0.45))
    lead_gain = float(prof.get("lead_gain", 0.52))
    accent_gain = float(prof.get("accent_gain", 0.35))

    # 1) 呼吸感乐句主线（有起、承、留白、落尾）
    cur_t = 0.16 if dur >= 1.5 else 0.04
    note_idx = 0
    while cur_t < dur - 0.35:
        if not _in_any_silence(cur_t, silence_windows):
            # 呼吸弧线：中段稍丰满，首尾克制收束
            arc = 0.78 + 0.26 * math.sin(math.pi * min(1.0, cur_t / max(dur, 1e-3)))
            pitch = lead_scale[note_idx % len(lead_scale)]
            hold = min(1.8, max(0.45, dur - cur_t - 0.15))
            vel = float(np.clip(lead_vel * arc * (0.92 + 0.16 * rng.random()), 0.25, 0.85))
            kw: Dict[str, Any] = {}
            if lead_name == "guqin" and prof.get("use_bend") and (note_idx % 3 == 1) and hold >= 0.8:
                kw["bend"] = [(0.25, 0.0), (0.65, 2.0)]
                kw["vib"] = (4.5, 0.20, 0.7)
            elif lead_name == "guqin" and prof.get("use_harmonic") and (note_idx % 4 == 3):
                kw["harmonic"] = True

            if prof.get("use_strum") and (note_idx % 3 == 0) and len(lead_scale) >= 3:
                chord = [
                    lead_scale[note_idx % len(lead_scale)],
                    lead_scale[(note_idx + 2) % len(lead_scale)],
                ]
                sig = P.strum(lead_name, chord, dur=hold, vel=vel, spread=0.045)
            else:
                sig = P.pluck(lead_name, pitch, dur=hold, vel=vel, **kw)

            pan = -0.18 if (note_idx % 2 == 0) else 0.12
            S.add(buf, sig, cur_t, gain=lead_gain, pan=pan)

            # 副乐器留白点题：每隔一拍或错拍轻弹一音，保持稀疏通透
            acc_t = cur_t + phrase_gap * 0.48
            if acc_t < dur - 0.35 and not _in_any_silence(acc_t, silence_windows):
                acc_pitch = accent_scale[(note_idx + 1) % len(accent_scale)]
                acc_hold = min(1.2, max(0.35, dur - acc_t - 0.12))
                acc_vel = float(np.clip(accent_vel * arc, 0.22, 0.78))
                if prof.get("use_arp") and (note_idx % 2 == 1) and len(accent_scale) >= 2:
                    acc_sig = P.strum(
                        accent_name,
                        [accent_scale[note_idx % len(accent_scale)], accent_scale[(note_idx + 2) % len(accent_scale)]],
                        dur=acc_hold,
                        vel=acc_vel,
                        spread=0.055,
                    )
                else:
                    acc_sig = P.pluck(accent_name, acc_pitch, dur=acc_hold, vel=acc_vel)
                S.add(buf, acc_sig, acc_t, gain=accent_gain, pan=-pan * 1.1)

        # 乐句间自然呼吸：每 2 句留一次稍长空拍
        step_sec = phrase_gap * (1.28 if (note_idx % 3 == 2) else 0.92)
        cur_t += max(0.65, step_sec)
        note_idx += 1

    # 2) 对关键事件轻柔点缀（保持 >= 1.2s 间隔，绝不喧宾夺主）
    last_ev_note = -9.0
    for idx_e, et in enumerate(sorted(cue_times)):
        if (et - last_ev_note) < 1.25 or _in_any_silence(et, silence_windows):
            continue
        p_note = accent_scale[idx_e % len(accent_scale)]
        sig = P.pluck(accent_name, p_note, dur=min(0.85, max(0.25, dur - et - 0.08)), vel=accent_vel * 0.9)
        S.add(buf, sig, et, gain=accent_gain * 0.85, pan=0.22 if idx_e % 2 == 0 else -0.22)
        last_ev_note = et

    # 如果片段很短（例如 0.5~0.9s）兜底补一记起音，确保非静音
    if float(np.max(np.abs(buf))) < 1e-6:
        sig = P.pluck(lead_name, lead_scale[0], dur=max(0.25, dur * 0.7), vel=lead_vel)
        S.add(buf, sig, 0.02, gain=lead_gain, pan=0.0)

    # 早期反射微空间 + 边界柔入柔出 + 合理动态余量
    out = _add_micro_room(buf.astype(np.float32), sr=sr, wet=0.14)
    fi = min(len(out), int(0.03 * sr))
    fo = min(len(out), int(0.22 * sr))
    if fi > 2:
        out[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 2:
        out[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]

    pk = float(np.max(np.abs(out))) if out.size else 0.0
    if pk > 0.55:
        out *= np.float32(0.55 / pk)
    elif 1e-6 < pk < 0.28:
        out *= np.float32(0.38 / pk)
    return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)


# ---------------------------------------------------------------------------
# 3. 物理空间底噪铺底（低电平、自然透气）
# ---------------------------------------------------------------------------

def synthesize_ambience(
    material_id: str,
    duration_sec: float,
    seed: int = 23,
    sr: int = SR,
) -> np.ndarray:
    """合成贴合材质气质的极轻立体声物理空间底噪（48kHz stereo float32）。"""
    mat = normalize_material_id(material_id)
    prof = MATERIAL_SOUND_RECIPES[mat]["ambience_profile"]
    dur = max(0.5, float(duration_sec))
    n = int(round(dur * sr))
    rng = np.random.default_rng(int(seed))

    def _brown_ch() -> np.ndarray:
        w = np.cumsum(rng.standard_normal(n))
        w -= np.linspace(w[0], w[-1], n)
        return _bp(w, prof["lo_hz"], prof["hi_hz"], order=2, sr=sr)

    l_raw = _brown_ch()
    r_raw = _brown_ch()
    # 70/30 温和立体声去相关，保证良好单声道相位兼容
    left = 0.72 * l_raw + 0.28 * r_raw
    right = 0.72 * r_raw + 0.28 * l_raw

    # 缓慢有机呼吸起伏（避免完全静止白噪感）
    tt = np.arange(n, dtype=np.float64) / sr
    breathe = 0.88 + 0.12 * np.sin(2.0 * np.pi * 0.22 * tt + 0.4)
    left *= breathe
    right *= breathe

    if prof.get("hum_hz"):
        h0 = float(prof["hum_hz"])
        hum = (0.65 * np.sin(2.0 * np.pi * h0 * tt) + 0.25 * np.sin(2.0 * np.pi * (2.0 * h0) * tt))
        # 仅保留极克制低电平硬件底味
        std_l = float(np.std(left)) + 1e-9
        left += hum * std_l * 0.35
        right += hum * std_l * 0.35

    st = np.column_stack([left, right])
    rms = float(np.sqrt(np.mean(st ** 2) + 1e-12))
    target_rms = float(prof.get("rms_target", 0.018))
    if rms > 1e-9:
        st = st * (target_rms / rms)

    fi = min(n, int(0.08 * sr))
    fo = min(n, int(0.15 * sr))
    if fi > 2:
        st[:fi] *= np.linspace(0.0, 1.0, fi)[:, None]
    if fo > 2:
        st[-fo:] *= np.linspace(1.0, 0.0, fo)[:, None]
    return np.clip(st, -0.25, 0.25).astype(np.float32)


# ---------------------------------------------------------------------------
# 4. 事件驱动 0ms 声画咬合音景合成器（含 J-cut 与 Silence Drop）
# ---------------------------------------------------------------------------

def _load_events_payload(
    events: Union[str, Path, Sequence[Dict[str, Any]], Dict[str, Any], None],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if events is None:
        return [], {}
    if isinstance(events, (str, Path)):
        raw_obj = json.loads(Path(events).read_text(encoding="utf-8"))
    else:
        raw_obj = events
    if isinstance(raw_obj, dict):
        ev_list = raw_obj.get("events", [])
        return [dict(e) for e in ev_list if isinstance(e, dict)], raw_obj
    if isinstance(raw_obj, (list, tuple)):
        return [dict(e) for e in raw_obj if isinstance(e, dict)], {}
    raise TypeError(f"不支持的 events 输入类型: {type(events)!r}")


def _build_silence_envelope(
    n_samples: int,
    silence_windows: Sequence[Dict[str, Any]],
    sr: int = SR,
    drop_db: float = -60.0,
) -> np.ndarray:
    """对 ``type == 'silence'`` 的 ``[t, t1]`` 构造平滑余弦淡出至 ``-60dB`` 的静音包络。"""
    env = np.ones(n_samples, dtype=np.float32)
    floor_lin = float(10.0 ** (float(drop_db) / 20.0))  # -60 dB -> 0.001
    for win in silence_windows:
        t0 = max(0.0, float(win["t"]))
        t1 = min(n_samples / sr, float(win["t1"]))
        if t1 <= t0:
            continue
        i0 = int(round(t0 * sr))
        i1 = int(round(t1 * sr))
        win_len = t1 - t0
        fade_out_n = max(16, int(round(min(0.08, win_len * 0.22) * sr)))
        fade_in_n = max(16, int(round(min(0.12, win_len * 0.28) * sr)))

        w_env = np.ones(n_samples, dtype=np.float32)
        # 在 t0 之前平滑落至 -60dB，保证整个 [t0, t1] 区间处于纯净呼吸静音
        fo_start = max(0, i0 - fade_out_n)
        fo_len = i0 - fo_start
        if fo_len > 1:
            ramp = 0.5 * (1.0 + np.cos(np.pi * np.linspace(0.0, 1.0, fo_len, dtype=np.float32)))
            w_env[fo_start:i0] = floor_lin + (1.0 - floor_lin) * ramp
        w_env[i0:i1] = floor_lin
        # 在 t1 之后平滑淡回 0dB
        fi_end = min(n_samples, i1 + fade_in_n)
        fi_len = fi_end - i1
        if fi_len > 1:
            ramp = 0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fi_len, dtype=np.float32)))
            w_env[i1:fi_end] = floor_lin + (1.0 - floor_lin) * ramp
        env = np.minimum(env, w_env)
    return env


def synthesize_soundscape(
    events: Union[str, Path, Sequence[Dict[str, Any]], Dict[str, Any], None],
    material_id: str,
    duration_sec: float,
    out_dir: Union[str, Path],
    sr: int = SR,
    voice_duration_sec: Optional[float] = None,
    enable_music: bool = True,
    j_cut_sec: float = 0.18,
    seed: int = 11,
) -> Dict[str, Any]:
    """消费 ``window.EV``，分轨合成 48kHz 立体声 ambience / foley / music / soundscape_mix 并落盘清单。"""
    ev_list, wrapper = _load_events_payload(events)
    meta_comp = (wrapper.get("meta") or {}).get("compositorId") if isinstance(wrapper, dict) else None
    mat_id = normalize_material_id(material_id or meta_comp)
    recipe = MATERIAL_SOUND_RECIPES[mat_id]

    wrapper_dur = float(wrapper.get("dur") or 0.0) if isinstance(wrapper, dict) else 0.0
    total_dur = max(float(duration_sec or 0.0), wrapper_dur, float(voice_duration_sec or 0.0), 0.5)
    n_samples = int(round(total_dur * sr))
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # 1) 分离静音窗口与发声事件
    silence_windows: List[Dict[str, Any]] = []
    sound_events: List[Dict[str, Any]] = []
    for ev in ev_list:
        ev_type = str(ev.get("type", "default")).strip().lower()
        t0 = float(ev.get("t", 0.0))
        if ev_type == "silence":
            t1 = float(ev.get("t1", t0 + float(ev.get("duration", 0.0))))
            t0_c = max(0.0, min(total_dur, t0))
            t1_c = max(0.0, min(total_dur, t1))
            if t1_c > t0_c:
                silence_windows.append({
                    "t": round(t0_c, 4),
                    "t1": round(t1_c, 4),
                    "reason": str(ev.get("reason", "breath")),
                    "drop_db": -60.0,
                })
        else:
            sound_events.append(ev)
    sound_events.sort(key=lambda item: float(item.get("t", 0.0)))

    # 2) 合成 ambience 与 music 分轨，并应用真实 -60dB Silence Drop
    ambience = synthesize_ambience(mat_id, total_dur, seed=seed + 101, sr=sr)
    if enable_music:
        music = compose_musical_cue(mat_id, total_dur, events=ev_list, seed=seed, sr=sr)
    else:
        music = np.zeros((n_samples, 2), dtype=np.float32)

    if len(ambience) != n_samples:
        tmp = np.zeros((n_samples, 2), dtype=np.float32)
        c = min(n_samples, len(ambience))
        tmp[:c] = ambience[:c]
        ambience = tmp
    if len(music) != n_samples:
        tmp = np.zeros((n_samples, 2), dtype=np.float32)
        c = min(n_samples, len(music))
        tmp[:c] = music[:c]
        music = tmp

    if silence_windows:
        sil_env = _build_silence_envelope(n_samples, silence_windows, sr=sr, drop_db=-60.0)
        ambience = (ambience * sil_env[:, None]).astype(np.float32)
        music = (music * sil_env[:, None]).astype(np.float32)

    # 3) 按事件时间戳 0ms 精准贴入物质拟音（转场支持 J-cut 声先入画且波峰精准落于切点）
    foley_buf = np.zeros((n_samples, 2), dtype=np.float64)
    events_placed: List[Dict[str, Any]] = []
    for idx, ev in enumerate(sound_events):
        ev_t = float(ev.get("t", 0.0))
        if ev_t < 0.0 or ev_t >= total_dur:
            continue
        ev_type = str(ev.get("type", "default")).strip().lower()
        ev_mat = normalize_material_id(ev.get("material"), default=mat_id)
        cue_req = str(ev.get("cue") or ev_type)
        cue_name = _resolve_cue_name(ev_mat, cue_req)
        intensity = float(ev.get("intensity", 1.0))
        pan = float(np.clip(float(ev.get("pan", 0.0)), -1.0, 1.0))

        is_transition = (ev_type in _TRANSITION_EVENT_TYPES) or bool(ev.get("j_cut") is True)
        if is_transition and j_cut_sec > 0.0 and ev.get("j_cut") is not False:
            actual_t = max(0.0, ev_t - float(j_cut_sec))
            applied_jcut = ev_t - actual_t
            peak_anchor = applied_jcut if applied_jcut >= 0.015 else 0.008
        else:
            actual_t = max(0.0, ev_t)
            applied_jcut = 0.0
            peak_anchor = 0.008

        cue_mono = render_foley_cue(
            ev_mat,
            cue_name,
            intensity=intensity,
            seed=seed + 7 + idx * 31,
            stereo=False,
            peak_at_sec=peak_anchor,
        )
        S.add(foley_buf, cue_mono, actual_t, gain=0.78, pan=pan)

        local_peak_s = float(np.argmax(np.abs(cue_mono))) / sr if cue_mono.size else 0.0
        events_placed.append({
            "t": round(ev_t, 4),
            "actual_t": round(actual_t, 4),
            "j_cut_sec": round(applied_jcut, 4),
            "peak_t_sec": round(actual_t + local_peak_s, 4),
            "type": ev_type,
            "material": ev_mat,
            "cue": cue_name,
            "intensity": round(intensity, 3),
            "pan": round(pan, 3),
        })

    foley = foley_buf.astype(np.float32)
    foley_pk = float(np.max(np.abs(foley))) if foley.size else 0.0
    if foley_pk > 0.92:
        foley *= np.float32(0.92 / foley_pk)

    # 4) 合成全音景预混并轻柔防削波
    mix = (ambience.astype(np.float64) + foley.astype(np.float64) + music.astype(np.float64))
    mix_pk = float(np.max(np.abs(mix))) if mix.size else 0.0
    if mix_pk > 0.94:
        mix[:, 0] = S.limit(mix[:, 0], ceil=0.92)
        mix[:, 1] = S.limit(mix[:, 1], ceil=0.92)
    mix_f32 = np.clip(mix, -0.96, 0.96).astype(np.float32)

    ambience_wav = out_path / "ambience.wav"
    foley_wav = out_path / "foley.wav"
    music_wav = out_path / "music.wav"
    mix_wav = out_path / "soundscape_mix.wav"
    manifest_path = out_path / "soundscape_manifest.json"

    write_wav_48k_stereo(ambience_wav, ambience, sr)
    write_wav_48k_stereo(foley_wav, foley, sr)
    write_wav_48k_stereo(music_wav, music, sr)
    write_wav_48k_stereo(mix_wav, mix_f32, sr)

    tier2_status = detect_tier2_sampler(used_instruments=[])
    manifest: Dict[str, Any] = {
        "schema_version": "1.0",
        "material_id": mat_id,
        "sound_family": recipe["sound_family"],
        "duration_sec": round(total_dur, 4),
        "sr": int(sr),
        "enable_music": bool(enable_music),
        "j_cut_sec": float(j_cut_sec),
        "has_numba": bool(HAS_NUMBA),
        "instruments": list(recipe["instruments"].values()) if enable_music else [],
        "events_placed": events_placed,
        "silence_windows": silence_windows,
        "files": {
            "ambience": str(ambience_wav),
            "foley": str(foley_wav),
            "music": str(music_wav),
            "soundscape_mix": str(mix_wav),
            "manifest": str(manifest_path),
        },
        "tier2_sampler": tier2_status,
        "credits": list(tier2_status["credits"]),
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# 5. 真峰安全母带精修（-14.0 ± 1.5 LUFS, TP <= -0.5 dBTP, 绝不二次重编 AAC）
# ---------------------------------------------------------------------------

def _measure_loudnorm_pass1(
    ffmpeg: str,
    src_wav: Path,
    target_lufs: float,
    ln_tp: float,
    pre_filter: str = "",
) -> Optional[Dict[str, str]]:
    af = f"{pre_filter}loudnorm=I={target_lufs:.2f}:TP={ln_tp:.2f}:LRA=11:print_format=json"
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-i", str(src_wav), "-af", af, "-f", "null", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    txt = res.stderr or ""
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", txt, flags=re.S)
    if not matches:
        return None
    try:
        data = json.loads(matches[-1])
    except json.JSONDecodeError:
        return None
    req = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    for k in req:
        val = str(data.get(k, "")).strip().lower()
        if not val or "inf" in val or "nan" in val:
            return None
    return {k: str(data[k]).strip() for k in req}


def _compute_voice_ducking(voice: np.ndarray, sr: int = SR, duck_db: float = -9.0) -> np.ndarray:
    """计算平滑人声闪避包络（有人声段温和压低配乐/底噪，停顿处自然回升）。"""
    n = len(voice)
    if n == 0:
        return np.ones(0, dtype=np.float32)
    mono = 0.5 * (np.abs(voice[:, 0]) + np.abs(voice[:, 1]))
    win = max(64, int(0.05 * sr))
    step = max(32, win // 2)
    n_blk = max(1, (n + step - 1) // step)
    pad = max(0, (n_blk - 1) * step + win - n)
    padded = np.pad(mono, (0, pad), mode="constant")
    rms_vals = np.empty(n_blk, dtype=np.float32)
    for i in range(n_blk):
        seg = padded[i * step:i * step + win]
        rms_vals[i] = float(np.sqrt(np.mean(seg * seg) + 1e-12))
    thr = max(0.015, float(np.percentile(rms_vals, 85)) * 0.22)
    duck_lin = float(10.0 ** (float(duck_db) / 20.0))
    raw_g = np.where(rms_vals > thr, duck_lin, 1.0).astype(np.float32)
    # 平滑 attack/release 防抽吸
    sm = np.empty_like(raw_g)
    cur = 1.0
    a_att = 0.35
    a_rel = 0.12
    for i, g in enumerate(raw_g):
        alpha = a_att if g < cur else a_rel
        cur = cur + alpha * (float(g) - cur)
        sm[i] = cur
    centers = (np.arange(n_blk, dtype=np.float64) * step) + 0.5 * win
    return np.interp(np.arange(n, dtype=np.float64), centers, sm).astype(np.float32)


def _pad_to_len(arr: Optional[np.ndarray], target_len: int) -> np.ndarray:
    out = np.zeros((target_len, 2), dtype=np.float32)
    if arr is None or len(arr) == 0:
        return out
    c = min(target_len, len(arr))
    out[:c] = arr[:c]
    return out


def master_audio_true_peak_safe(
    out_wav: Union[str, Path],
    out_m4a: Optional[Union[str, Path]] = None,
    voice_wav: Optional[Union[str, Path]] = None,
    music_wav: Optional[Union[str, Path]] = None,
    foley_wav: Optional[Union[str, Path]] = None,
    ambience_wav: Optional[Union[str, Path]] = None,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    max_dbtp: float = DEFAULT_MAX_DBTP,
    lufs_tolerance: float = DEFAULT_LUFS_TOLERANCE,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """
    混合有人声/无人声四分轨并执行真峰安全母带精修（-14.0 ± 1.5 LUFS，真峰 <= -0.5 dBTP）。

    关键红线：
    - 始终从原始未压缩混合 WAV 出发经两遍 ``loudnorm`` + 192kHz 过采样 ``alimiter`` 压制；
    - 实测 ``ebur128=peak=true``，若 WAV 或编码后的 M4A 真峰超过 ``max_dbtp``（或响度越界），
      调低 ``alimiter`` ceiling（及必要增益微调）从原始未压缩混合 WAV 重新压制与单次编码 AAC
      （最多重压 ``max_retries=2`` 轮），绝不二次重编有损 AAC！
    """
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法执行母带响度与真峰精修。")

    stems: Dict[str, Optional[np.ndarray]] = {}
    for key, path in (
        ("voice", voice_wav),
        ("music", music_wav),
        ("foley", foley_wav),
        ("ambience", ambience_wav),
    ):
        if path is not None:
            p = Path(path)
            if not p.is_file():
                raise FileNotFoundError(f"音频分轨不存在 ({key}): {p}")
            arr, _ = read_wav_as_48k_stereo(p, target_sr=SR)
            stems[key] = arr
        else:
            stems[key] = None

    lengths = [len(a) for a in stems.values() if a is not None and len(a) > 0]
    if not lengths:
        raise ValueError("至少需要提供 voice_wav / music_wav / foley_wav / ambience_wav 之一。")
    n_samples = max(lengths)

    voice = _pad_to_len(stems["voice"], n_samples) if stems["voice"] is not None else None
    music = _pad_to_len(stems["music"], n_samples)
    foley = _pad_to_len(stems["foley"], n_samples)
    ambience = _pad_to_len(stems["ambience"], n_samples)

    if voice is not None:
        # 有人声模式：人声清晰主导，配乐与底噪随语音包络平滑闪避
        v_pk = float(np.max(np.abs(voice)))
        if v_pk > 0.90:
            voice = voice * np.float32(0.88 / v_pk)
        duck_music = _compute_voice_ducking(voice, sr=SR, duck_db=-9.5)
        duck_amb = _compute_voice_ducking(voice, sr=SR, duck_db=-6.0)
        raw_mix = (
            voice.astype(np.float64) * 1.0
            + music.astype(np.float64) * (0.42 * duck_music[:, None])
            + foley.astype(np.float64) * 0.58
            + ambience.astype(np.float64) * (0.55 * duck_amb[:, None])
        )
    else:
        # 无人声纯音景模式：保留完整物理乐器与物质拟音动态层次
        raw_mix = (
            music.astype(np.float64) * 1.0
            + foley.astype(np.float64) * 0.95
            + ambience.astype(np.float64) * 0.85
        )

    raw_pk = float(np.max(np.abs(raw_mix))) if raw_mix.size else 0.0
    if raw_pk > 0.90:
        raw_mix *= (0.88 / raw_pk)

    out_wav_p = Path(out_wav)
    out_wav_p.parent.mkdir(parents=True, exist_ok=True)
    out_m4a_p = Path(out_m4a) if out_m4a is not None else None
    if out_m4a_p is not None:
        out_m4a_p.parent.mkdir(parents=True, exist_ok=True)

    ln_tp = min(float(max_dbtp) - 0.8, -1.3)
    ceil_db = min(float(max_dbtp) - 1.1, -1.6)
    max_total_attempts = 1 + max(0, int(max_retries))

    with tempfile.TemporaryDirectory(prefix="opuscar_master_") as td:
        raw_wav = Path(td) / "uncompressed_premix.wav"
        write_wav_48k_stereo(raw_wav, raw_mix.astype(np.float32), SR)

        # 第一遍响度测量（若严重过载 > 0 LUFS 先预降增益）
        pre_filter = ""
        ln_meas = _measure_loudnorm_pass1(ffmpeg, raw_wav, target_lufs, ln_tp, pre_filter="")
        if ln_meas is not None and float(ln_meas["input_i"]) > 0.0:
            drop_g = float(ln_meas["input_i"]) - float(target_lufs)
            pre_filter = f"volume=-{drop_g:.2f}dB,"
            ln_meas = _measure_loudnorm_pass1(ffmpeg, raw_wav, target_lufs, ln_tp, pre_filter=pre_filter)

        is_silent = ln_meas is None
        post_gain_db = 0.0
        attempts = 0
        passed = False
        wav_metrics: Dict[str, float] = {}
        m4a_metrics: Optional[Dict[str, float]] = None

        for attempt_idx in range(1, max_total_attempts + 1):
            attempts = attempt_idx
            ceil_lin = float(np.clip(10.0 ** (ceil_db / 20.0), 0.0625, 0.999))

            if is_silent:
                af_chain = "anull"
            else:
                assert ln_meas is not None
                extra_vol = f",volume={post_gain_db:.2f}dB" if abs(post_gain_db) >= 0.05 else ""
                # 若是过载重压测试或已触发增益校准，先做线性 loudnorm + 微调，再经 192kHz 过采样真峰限幅
                af_chain = (
                    f"{pre_filter}"
                    f"loudnorm=I={target_lufs:.2f}:TP={ln_tp:.2f}:LRA=11:"
                    f"measured_I={ln_meas['input_i']}:measured_TP={ln_meas['input_tp']}:"
                    f"measured_LRA={ln_meas['input_lra']}:measured_thresh={ln_meas['input_thresh']}:"
                    f"offset={ln_meas['target_offset']}:linear=true"
                    f"{extra_vol},"
                    f"aresample=192000,"
                    f"lowpass=f=18000,"
                    f"alimiter=limit={ceil_lin:.4f}:attack=2:release=80:level=disabled:latency=true,"
                    f"aresample=48000"
                )

            tmp_wav = Path(td) / f"master_try_{attempt_idx}.wav"
            run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(raw_wav),
                "-af", af_chain,
                "-ar", str(SR), "-ac", "2", "-c:a", "pcm_s16le",
                str(tmp_wav),
            ])
            os.replace(tmp_wav, out_wav_p)
            wav_metrics = measure_lufs_ebur128(out_wav_p)

            if out_m4a_p is not None:
                # 始终从刚产出的无损 PCM WAV 单次编码 AAC，绝不二次重编有损 AAC
                tmp_m4a = Path(td) / f"master_try_{attempt_idx}.m4a"
                run_cmd([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(out_wav_p),
                    "-c:a", "aac", "-b:a", "256k", "-ar", str(SR), "-ac", "2",
                    "-movflags", "+faststart",
                    str(tmp_m4a),
                ])
                os.replace(tmp_m4a, out_m4a_p)
                m4a_metrics = measure_lufs_ebur128(out_m4a_p)
            else:
                m4a_metrics = None

            worst_tp = float(wav_metrics["true_peak_dbtp"])
            eff_lufs = float(wav_metrics["integrated_lufs"])
            if m4a_metrics is not None:
                worst_tp = max(worst_tp, float(m4a_metrics["true_peak_dbtp"]))
                eff_lufs = float(m4a_metrics["integrated_lufs"])

            tp_ok = worst_tp <= float(max_dbtp)
            lufs_ok = is_silent or (abs(eff_lufs - float(target_lufs)) <= float(lufs_tolerance))
            if tp_ok and lufs_ok:
                passed = True
                break

            if attempt_idx < max_total_attempts:
                if not tp_ok:
                    overshoot = worst_tp - float(max_dbtp)
                    ceil_db = max(-9.0, ceil_db - max(0.9, overshoot + 0.6))
                if not lufs_ok and not is_silent:
                    err = float(target_lufs) - eff_lufs
                    # 如果真峰超标且同时偏响，优先由限幅与负增益共同压回；偏轻则温和补回
                    post_gain_db = float(np.clip(post_gain_db + err * 0.9, -12.0, 10.0))

    final_metrics = m4a_metrics if m4a_metrics is not None else wav_metrics
    worst_tp_final = float(wav_metrics["true_peak_dbtp"])
    if m4a_metrics is not None:
        worst_tp_final = max(worst_tp_final, float(m4a_metrics["true_peak_dbtp"]))

    return {
        "lufs": round(float(final_metrics.get("integrated_lufs", -99.0)), 2),
        "true_peak_dbtp": round(worst_tp_final, 2),
        "lra_lu": round(float(final_metrics.get("lra_lu", 0.0)), 2),
        "target_lufs": float(target_lufs),
        "max_dbtp": float(max_dbtp),
        "limiter_ceiling_db": round(float(ceil_db), 2),
        "passed": bool(passed),
        "attempts": int(attempts),
        "out_wav": str(out_wav_p),
        "out_m4a": str(out_m4a_p) if out_m4a_p is not None else None,
        "wav_metrics": wav_metrics,
        "m4a_metrics": m4a_metrics,
    }


# ---------------------------------------------------------------------------
# 6. Tier 2 采样乐器库检测与署名钩子
# ---------------------------------------------------------------------------

def get_tier2_sampler_credits(used_instruments: Optional[Sequence[str]] = None) -> List[str]:
    """按实际使用的 Tier 2 采样乐器生成去重后的 CC-BY 署名列表。"""
    credits: List[str] = []
    seen = set()
    for inst in (used_instruments or []):
        key = str(inst).strip().lower()
        rule = TIER2_SAMPLER_CREDIT_RULES.get(key)
        if rule and rule["credit"] not in seen:
            seen.add(rule["credit"])
            credits.append(rule["credit"])
    return credits


def detect_tier2_sampler(
    instruments_dir: Optional[Union[str, Path]] = None,
    used_instruments: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """检测本机是否安装了可选 Tier 2 采样乐器库（~1.4GB），无库时 100% 离线回落至 pluck.py + sfx.py。"""
    candidates: List[Path] = []
    if instruments_dir is not None:
        candidates.append(Path(instruments_dir).expanduser())
    else:
        env_dir = os.environ.get("SVS_SAMPLER_DIR", "").strip()
        if env_dir:
            candidates.append(Path(env_dir).expanduser())
        candidates.append(Path.home() / ".short-video-studio" / "models" / "instruments")
        byol_home = os.environ.get("LEMO_OPUSCAR_HOME", "").strip()
        byol_root = Path(byol_home).expanduser() if byol_home else (Path.home() / "lemo-opuscar")
        candidates.append(byol_root / "core" / "audio" / "instruments")

    known_libs = ("vsco2ce", "vcsl", "freepats", "karoryfer", "salamander")
    found_dir: Optional[Path] = None
    libs_found: List[str] = []
    has_index = False

    for cand in candidates:
        if not cand.is_dir():
            continue
        idx_p = cand / "index.json"
        present_libs = [lib for lib in known_libs if (cand / lib).is_dir()]
        if idx_p.is_file() or present_libs:
            found_dir = cand
            libs_found = present_libs
            has_index = idx_p.is_file()
            break

    has_sf = importlib.util.find_spec("soundfile") is not None
    has_soxr = importlib.util.find_spec("soxr") is not None
    available = bool(found_dir is not None and has_sf and has_soxr)
    credits = get_tier2_sampler_credits(used_instruments) if available else []

    return {
        "available": available,
        "tier": "tier2_sampler" if available else "tier1_physical_offline",
        "instruments_dir": str(found_dir) if found_dir is not None else None,
        "has_index": has_index,
        "libraries_found": libs_found,
        "deps": {
            "soundfile": has_sf,
            "soxr": has_soxr,
            "numba": bool(HAS_NUMBA),
        },
        "credits": credits,
        "fallback_engine": "opuscar_audio (pluck.py + sfx.py)",
        "install_hint": "check_and_setup.py --install-sampler",
    }


# ---------------------------------------------------------------------------
# 7. CLI 入口
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="物理建模乐器与物质拟音引擎（Opuscar 6 大物理材质离线音频合成与母带精修）"
    )
    p.add_argument("--events", type=str, default=None, help="window.EV 事件 JSON 路径")
    p.add_argument("--material", type=str, default="ink_wash_paper", help="材质 ID 或历史预设别名")
    p.add_argument("--dur", type=float, default=10.0, help="目标时长（秒）")
    p.add_argument("--out-dir", type=str, default=None, help="分轨与母带输出目录")
    p.add_argument("--voice", type=str, default=None, help="可选人声分轨路径（有人声自动闪避配乐）")
    p.add_argument("--no-music", action="store_true", help="禁用物理乐器配乐层，仅输出拟音与底噪")
    p.add_argument("--j-cut", type=float, default=0.18, help="转场拟音 J-cut 提前秒数（默认 0.18）")
    p.add_argument("--seed", type=int, default=11, help="确定性随机种子")
    p.add_argument("--master", action="store_true", help="同步执行真峰安全母带精修（-14 LUFS / <= -0.5 dBTP）")
    p.add_argument("--out-wav", type=str, default=None, help="母带或单条拟音输出 WAV 路径")
    p.add_argument("--out-m4a", type=str, default=None, help="可选母带输出 AAC M4A 路径")
    p.add_argument("--foley", type=str, default=None, help="仅渲染单条物质拟音原语名并退出")
    p.add_argument("--intensity", type=float, default=1.0, help="单条拟音强度（0.05..1.5）")
    p.add_argument("--status", action="store_true", help="输出 Tier 1 / Tier 2 物理音频环境状态")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.status:
        payload = {
            "materials": list(CANONICAL_MATERIALS),
            "pluck_presets": list(P.PRESETS.keys()),
            "has_numba": bool(HAS_NUMBA),
            "loudness_standard": {
                "target_lufs": DEFAULT_TARGET_LUFS,
                "tolerance_lu": DEFAULT_LUFS_TOLERANCE,
                "max_dbtp": DEFAULT_MAX_DBTP,
            },
            "tier2_sampler": detect_tier2_sampler(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.foley:
        out_w = Path(args.out_wav) if args.out_wav else (
            Path(args.out_dir) / f"{normalize_material_id(args.material)}_{args.foley}.wav"
            if args.out_dir else None
        )
        arr = render_foley_cue(
            args.material,
            args.foley,
            out_wav=out_w,
            intensity=args.intensity,
            seed=args.seed,
        )
        res = {
            "material": normalize_material_id(args.material),
            "cue": _resolve_cue_name(args.material, args.foley),
            "samples": int(len(arr)),
            "duration_sec": round(len(arr) / SR, 4),
            "out_wav": str(out_w) if out_w else None,
        }
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.out_dir:
        raise SystemExit("缺少必填参数 --out-dir（或使用 --status / --foley）。")

    out_dir = Path(args.out_dir)
    manifest = synthesize_soundscape(
        events=args.events,
        material_id=args.material,
        duration_sec=args.dur,
        out_dir=out_dir,
        enable_music=not args.no_music,
        j_cut_sec=args.j_cut,
        seed=args.seed,
    )

    result: Dict[str, Any] = {"soundscape": manifest}
    if args.master or args.out_wav or args.out_m4a or args.voice:
        master_wav = Path(args.out_wav) if args.out_wav else (out_dir / "master.wav")
        master_m4a = Path(args.out_m4a) if args.out_m4a else None
        master_res = master_audio_true_peak_safe(
            out_wav=master_wav,
            out_m4a=master_m4a,
            voice_wav=args.voice,
            music_wav=manifest["files"]["music"] if not args.no_music else None,
            foley_wav=manifest["files"]["foley"],
            ambience_wav=manifest["files"]["ambience"],
        )
        result["master"] = master_res

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"[physical_audio] 材质={manifest['material_id']} | 时长={manifest['duration_sec']}s | "
            f"拟音事件={len(manifest['events_placed'])} | 静音留白={len(manifest['silence_windows'])} -> {out_dir}"
        )
        if "master" in result:
            m = result["master"]
            print(
                f"[physical_audio] 母带完成: {m['lufs']:.2f} LUFS | 真峰 {m['true_peak_dbtp']:.2f} dBTP | "
                f"passed={m['passed']} (attempts={m['attempts']}) -> {m['out_wav']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
