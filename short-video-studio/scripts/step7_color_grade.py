#!/usr/bin/env python3
"""
[Step 7: 真色彩管理与逐镜调色 + 跨镜白平衡对齐 + 局部肤色高斯软遮罩保护 + 跨平台人脸采样]
1. 按 EDL 实际切片区间 [source_in_sec, source_out_sec] 中点测光（含 YLOW/YHIGH 动态范围统计）。
2. 跨平台人脸采样优先走 vision_backend.py（macOS 走 Apple Vision，非 macOS 自动走 MediaPipe/YuNet），
   结合 BT.709 肤色像素掩膜测定真实肤色 Cb/Cr。
3. 调色基于「逐风格三段关系」（assets/style_spectrum/color_effects.json，读库不改库）：
   - replica 模式保留严格保守边界；
   - editorial 模式启用 3-way 统计白平衡与亮度对齐（灰世界 + 亮部锚定 + Reinhard 亮度/方差 + 放宽至 ±0.08
     的安全色温限幅 + 防过曝软限幅），并用纯 NumPy CIE Lab ΔE2000 评估并落盘跨镜色差前后对比。
4. 局部肤色高斯软遮罩二级保护：围绕 123° 肤色扇区构建平滑高斯权重，烘焙进 3D 风格 LUT，
   只锁住肤色不偏青/不蜡黄/不发暗，非肤色背景保留 100% 风格饱和度与对比度，
   优先取代“遇到肤色偏离就全局把整片 LUT 强度压到 0.45 导致发灰”的妥协。
5. 源里存在的视觉特效按包装证据逐套开关（color_effects.json）。
输出：pipeline/07_color_plan.json (+ pipeline/07_blended_lut.cube)
"""

from __future__ import annotations

import argparse
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    COLOR_EFFECT_KEYS,
    SKIN_YCBCR_RANGE,
    ffmpeg_has_filter,
    find_bin,
    load_color_effects,
    load_style_applied,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    parse_manifest_faces,
    read_json,
    resolve_lut_path,
    run_cmd,
    validate_color_effects,
    write_cube_lut,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np


# ── 逐风格调色配置（库外 color_effects.json）：三段曲线 + 三段分色 + 饱和度 + 特效 ──
# 库内 style_spectrum_library.json 只读：本文件只消费它的 color_and_lut / packaging_techniques 实测值。
_PLACEHOLDER_SHADOW_RGB = (32.0, 34.0, 38.0)
_PLACEHOLDER_HIGHLIGHT_RGB = (225.0, 224.0, 220.0)
SKIN_GUARD_MARGIN = 4.0
_SAT_NEUTRAL_PCT = 20.0
_COLOR_EFFECTS_DOC: Optional[Dict[str, Any]] = None
_STYLE_COLOR_CACHE: Dict[str, Dict[str, Any]] = {}


def _clampf(value: Any, lo: float, hi: float, default: float = 0.0) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _f4(value: float) -> str:
    """滤镜参数格式化：四位小数、抹掉 -0.0。"""
    v = round(float(value), 4)
    if abs(v) < 1e-9:
        v = 0.0
    return f"{v:.4f}"


# ── 真色彩管理核心常量：跨镜白平衡（editorial 3-way）+ CIE Lab ΔE2000 + 123° 局部肤色保护 ──
EDITORIAL_WB_BALANCE_CAP = 0.08
EDITORIAL_WB_ZONE_CAP = 0.045
EDITORIAL_BRIGHTNESS_CAP = 0.08
SKIN_TONE_LINE_ANGLE_DEG = 123.0
SKIN_TONE_HUE_SIGMA_DEG = 18.0
SKIN_SECONDARY_PROTECTION_STEPS: Tuple[float, ...] = (0.60, 0.80, 0.95)


def _resolve_creative_mode(pipeline_dir: Optional[Path], creative_mode: Optional[str] = None) -> str:
    """解析创作模式：显式入参 > style_spectrum_applied.json > 默认 replica（保老单测向后兼容）。"""
    if creative_mode:
        val = str(creative_mode).strip().lower()
        if val in ("editorial", "replica"):
            return val
    if pipeline_dir is not None:
        applied_path = Path(pipeline_dir) / "style_spectrum_applied.json"
        if applied_path.is_file():
            try:
                doc = read_json(applied_path)
                val = str(doc.get("creative_mode") or "").strip().lower()
                if val in ("editorial", "replica"):
                    return val
            except Exception:
                pass
    return "replica"


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    if edge1 <= edge0:
        return (x >= edge1).astype(np.float64)
    t = np.clip((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _rgb_01_to_ycbcr(rgb_01: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """BT.709 TV-range RGB[0,1] -> (Y[16..235], Cb[16..240], Cr[16..240])，与肤色掩膜同口径。"""
    arr = np.asarray(rgb_01, dtype=np.float64)
    r = arr[..., 0]
    g = arr[..., 1]
    b = arr[..., 2]
    y = 16.0 + (0.2126 * r + 0.7152 * g + 0.0722 * b) * 219.0
    cb = 128.0 + (-0.1145721061 * r - 0.3854278939 * g + 0.5 * b) * 224.0
    cr = 128.0 + (0.5 * r - 0.4541529083 * g - 0.0458470917 * b) * 224.0
    return y, cb, cr


def _ycbcr_to_rgb_01(y: Any, cb: Any, cr: Any) -> np.ndarray:
    """BT.709 TV-range (Y, Cb, Cr) -> RGB[0,1]（精确逆矩阵）。"""
    yn = (np.asarray(y, dtype=np.float64) - 16.0) / 219.0
    cbn = (np.asarray(cb, dtype=np.float64) - 128.0) / 224.0
    crn = (np.asarray(cr, dtype=np.float64) - 128.0) / 224.0
    r = yn + 1.5748 * crn
    g = yn - 0.1873242729 * cbn - 0.4681242729 * crn
    b = yn + 1.8556 * cbn
    return np.clip(np.stack([r, g, b], axis=-1), 0.0, 1.0)


def _normalize_rgb_01(rgb: Any, scale_255: Optional[bool] = None) -> np.ndarray:
    arr = np.asarray(rgb)
    if arr.shape[-1] != 3:
        raise ValueError(f"期望末维为 3 的 RGB 数组，实际 shape={arr.shape}")
    if scale_255 is None:
        is_int = np.issubdtype(arr.dtype, np.integer)
        use_255 = bool(is_int or (arr.size > 0 and float(np.nanmax(arr)) > 1.001))
    else:
        use_255 = bool(scale_255)
    out = arr.astype(np.float64)
    if use_255:
        out = out / 255.0
    return np.clip(out, 0.0, 1.0)


def rgb_to_lab(rgb: Any, *, scale_255: Optional[bool] = None) -> np.ndarray:
    """纯 NumPy sRGB/Rec.709 -> CIE Lab (D65)，支持 (3,)、(N,3)、(H,W,3)。"""
    srgb = _normalize_rgb_01(rgb, scale_255=scale_255)
    lin = np.where(
        srgb <= 0.04045,
        srgb / 12.92,
        np.power(np.maximum(srgb + 0.055, 0.0) / 1.055, 2.4),
    )
    r, g, b = lin[..., 0], lin[..., 1], lin[..., 2]
    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    y = (0.2126729 * r + 0.7151522 * g + 0.0721750 * b) / 1.00000
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883

    eps = 216.0 / 24389.0
    kappa = 24389.0 / 27.0

    def _f(t: np.ndarray) -> np.ndarray:
        return np.where(t > eps, np.cbrt(np.maximum(t, 0.0)), (kappa * t + 16.0) / 116.0)

    fx, fy, fz = _f(x), _f(y), _f(z)
    L = 116.0 * fy - 16.0
    a = 500.0 * (fx - fy)
    b_ch = 200.0 * (fy - fz)
    return np.stack([L, a, b_ch], axis=-1)


def compute_lab_delta_e2000(
    lab1: Any,
    lab2: Any,
    *,
    k_l: float = 1.0,
    k_c: float = 1.0,
    k_h: float = 1.0,
    per_pixel: bool = False,
) -> Any:
    """精确实现 Sharma, Wu & Dalal (2005) CIEDE2000 色差公式（纯 NumPy）。"""
    l1_arr = np.asarray(lab1, dtype=np.float64)
    l2_arr = np.asarray(lab2, dtype=np.float64)
    L1, a1, b1 = l1_arr[..., 0], l1_arr[..., 1], l1_arr[..., 2]
    L2, a2, b2 = l2_arr[..., 0], l2_arr[..., 1], l2_arr[..., 2]

    c1 = np.hypot(a1, b1)
    c2 = np.hypot(a2, b2)
    c_bar = 0.5 * (c1 + c2)
    c_bar7 = np.power(c_bar, 7.0)
    pow25_7 = 25.0 ** 7
    g_fac = 0.5 * (1.0 - np.sqrt(c_bar7 / (c_bar7 + pow25_7)))

    a1p = (1.0 + g_fac) * a1
    a2p = (1.0 + g_fac) * a2
    c1p = np.hypot(a1p, b1)
    c2p = np.hypot(a2p, b2)

    h1p = np.where((a1p == 0.0) & (b1 == 0.0), 0.0, np.degrees(np.arctan2(b1, a1p)) % 360.0)
    h2p = np.where((a2p == 0.0) & (b2 == 0.0), 0.0, np.degrees(np.arctan2(b2, a2p)) % 360.0)

    d_lp = L2 - L1
    d_cp = c2p - c1p

    c_prod = c1p * c2p
    dh_raw = h2p - h1p
    d_hp_deg = np.where(
        c_prod == 0.0,
        0.0,
        np.where(
            np.abs(dh_raw) <= 180.0,
            dh_raw,
            np.where(dh_raw > 180.0, dh_raw - 360.0, dh_raw + 360.0),
        ),
    )
    d_Hp = 2.0 * np.sqrt(np.maximum(c_prod, 0.0)) * np.sin(np.radians(0.5 * d_hp_deg))

    lp_bar = 0.5 * (L1 + L2)
    cp_bar = 0.5 * (c1p + c2p)
    h_sum = h1p + h2p
    hp_bar = np.where(
        c_prod == 0.0,
        h_sum,
        np.where(
            np.abs(h1p - h2p) <= 180.0,
            0.5 * h_sum,
            np.where(h_sum < 360.0, 0.5 * (h_sum + 360.0), 0.5 * (h_sum - 360.0)),
        ),
    )

    t_val = (
        1.0
        - 0.17 * np.cos(np.radians(hp_bar - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * hp_bar))
        + 0.32 * np.cos(np.radians(3.0 * hp_bar + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * hp_bar - 63.0))
    )
    d_theta = 30.0 * np.exp(-np.square((hp_bar - 275.0) / 25.0))
    cp_bar7 = np.power(cp_bar, 7.0)
    r_c = 2.0 * np.sqrt(cp_bar7 / (cp_bar7 + pow25_7))
    lp_m50_sq = np.square(lp_bar - 50.0)
    s_l = 1.0 + (0.015 * lp_m50_sq) / np.sqrt(20.0 + lp_m50_sq)
    s_c = 1.0 + 0.045 * cp_bar
    s_h = 1.0 + 0.015 * cp_bar * t_val
    r_t = -np.sin(np.radians(2.0 * d_theta)) * r_c

    term_l = d_lp / (float(k_l) * s_l)
    term_c = d_cp / (float(k_c) * s_c)
    term_h = d_Hp / (float(k_h) * s_h)
    de = np.sqrt(np.maximum(0.0, term_l * term_l + term_c * term_c + term_h * term_h + r_t * term_c * term_h))
    if per_pixel:
        return de
    return float(np.mean(de))


def compute_cie_delta_e2000(
    rgb1: Any,
    rgb2: Any,
    *,
    scale_255: Optional[bool] = None,
    per_pixel: bool = False,
) -> Any:
    """计算两组 RGB 颜色或图像的 CIE Lab ΔE2000 色差（自动兼容 0..1 与 0..255）。"""
    a1 = np.asarray(rgb1)
    a2 = np.asarray(rgb2)
    if scale_255 is None:
        use_255 = bool(
            np.issubdtype(a1.dtype, np.integer)
            or np.issubdtype(a2.dtype, np.integer)
            or (a1.size > 0 and float(np.nanmax(a1)) > 1.001)
            or (a2.size > 0 and float(np.nanmax(a2)) > 1.001)
        )
    else:
        use_255 = bool(scale_255)
    lab1 = rgb_to_lab(a1, scale_255=use_255)
    lab2 = rgb_to_lab(a2, scale_255=use_255)
    return compute_lab_delta_e2000(lab1, lab2, per_pixel=per_pixel)


def compute_skin_gaussian_mask(
    rgb_01: np.ndarray,
    *,
    center_angle_deg: float = SKIN_TONE_LINE_ANGLE_DEG,
    hue_sigma_deg: float = SKIN_TONE_HUE_SIGMA_DEG,
) -> np.ndarray:
    """围绕 BT.709 123° 肤色 I-line 构建平滑高斯软遮罩（排除中性灰、高饱和红、蓝青绿背景与死黑/过曝）。"""
    y, cb, cr = _rgb_01_to_ycbcr(rgb_01)
    dcb = cb - 128.0
    dcr = cr - 128.0
    chroma = np.hypot(dcb, dcr)
    angle_deg = np.degrees(np.arctan2(dcr, dcb)) % 360.0
    ang_diff = ((angle_deg - float(center_angle_deg) + 180.0) % 360.0) - 180.0
    sigma = max(4.0, float(hue_sigma_deg))

    w_hue = np.exp(-0.5 * np.square(ang_diff / sigma))
    w_chroma = _smoothstep(5.0, 12.0, chroma) * (1.0 - _smoothstep(46.0, 68.0, chroma))
    w_luma = _smoothstep(34.0, 60.0, y) * (1.0 - _smoothstep(220.0, 240.0, y))
    return np.clip(w_hue * w_chroma * w_luma, 0.0, 1.0)


def apply_local_skin_secondary_protection(
    frame_rgb: np.ndarray,
    graded_rgb: np.ndarray,
    *,
    protection_strength: float = 0.75,
    center_angle_deg: float = SKIN_TONE_LINE_ANGLE_DEG,
    hue_sigma_deg: float = SKIN_TONE_HUE_SIGMA_DEG,
    luma_protect: float = 0.70,
    target_skin_range: Optional[Dict[str, float]] = None,
    face_bbox: Optional[Dict[str, float]] = None,
    return_diagnostics: bool = False,
) -> Any:
    """局部肤色高斯软遮罩二级保护（纯 NumPy，兼容 (H,W,3) 帧与 (N,3) 3D LUT 晶格）。

    在 123° 肤色扇区平滑拉回健康肤色色度并防止发暗，同时对非肤色背景像素严格保留 100% 风格饱和度与对比度。
    """
    src_arr = np.asarray(frame_rgb)
    grd_arr = np.asarray(graded_rgb)
    if src_arr.shape != grd_arr.shape or src_arr.shape[-1] != 3:
        raise ValueError(f"frame_rgb 与 graded_rgb 形状须一致且末维为 3：{src_arr.shape} vs {grd_arr.shape}")

    is_uint8 = (src_arr.dtype == np.uint8) or (grd_arr.dtype == np.uint8)
    use_255 = bool(
        is_uint8
        or np.issubdtype(src_arr.dtype, np.integer)
        or np.issubdtype(grd_arr.dtype, np.integer)
        or (src_arr.size > 0 and float(np.nanmax(src_arr)) > 1.001)
        or (grd_arr.size > 0 and float(np.nanmax(grd_arr)) > 1.001)
    )
    src_01 = _normalize_rgb_01(src_arr, scale_255=use_255)
    grd_01 = _normalize_rgb_01(grd_arr, scale_255=use_255)

    strength = _clampf(protection_strength, 0.0, 1.0, 0.75)
    if strength <= 1e-6:
        diag = {
            "protection_strength": 0.0,
            "affected_ratio": 0.0,
            "max_skin_shift_saved": 0.0,
            "max_non_skin_delta": 0.0,
        }
        return (grd_arr.copy(), diag) if return_diagnostics else grd_arr.copy()

    mask = compute_skin_gaussian_mask(
        src_01,
        center_angle_deg=center_angle_deg,
        hue_sigma_deg=hue_sigma_deg,
    )

    if face_bbox is not None and src_01.ndim == 3:
        h_im, w_im = src_01.shape[0], src_01.shape[1]
        fx = float(face_bbox.get("x", 0.0))
        fy = float(face_bbox.get("y", 0.0))
        fw = float(face_bbox.get("w", 1.0))
        fh = float(face_bbox.get("h", 1.0))
        if max(fx, fy, fw, fh) > 1.01:
            fx, fy, fw, fh = fx / float(w_im), fy / float(h_im), fw / float(w_im), fh / float(h_im)
        cx = fx + 0.5 * fw
        cy = fy + 0.5 * fh
        rx = max(0.08, 0.85 * fw)
        ry = max(0.08, 0.85 * fh)
        yy, xx = np.mgrid[0:h_im, 0:w_im]
        nx = (xx / max(1.0, float(w_im)) - cx) / rx
        ny = (yy / max(1.0, float(h_im)) - cy) / ry
        spatial = 0.45 + 0.55 * np.exp(-0.5 * (nx * nx + ny * ny))
        mask = mask * spatial

    rng = target_skin_range if isinstance(target_skin_range, dict) else SKIN_YCBCR_RANGE
    cb_min = float(rng.get("cb_min", 80.0))
    cb_max = float(rng.get("cb_max", 128.0))
    cr_min = float(rng.get("cr_min", 132.0))
    cr_max = float(rng.get("cr_max", 174.0))

    ys, cbs, crs = _rgb_01_to_ycbcr(src_01)
    yg, cbg, crg = _rgb_01_to_ycbcr(grd_01)

    cb_ref = np.clip(cbs, cb_min + 4.0, cb_max - 4.0)
    cr_ref = np.clip(crs, cr_min + 4.0, cr_max - 4.0)

    w_base = strength * mask
    cb_p = cbg * (1.0 - w_base) + cb_ref * w_base
    cr_p = crg * (1.0 - w_base) + cr_ref * w_base

    # 极端偏青/蜡黄 LUT 的自适应扇区护栏：仅对仍越界的肤色像素平滑加强拉回，绝不伤及非肤色
    excess = np.maximum.reduce([
        np.zeros_like(cb_p),
        cb_min - cb_p,
        cb_p - cb_max,
        cr_min - cr_p,
        cr_p - cr_max,
    ])
    guard_scale = min(1.0, strength / 0.5)
    w_boost = guard_scale * mask * np.clip(excess / 10.0, 0.0, 1.0) * (1.0 - w_base)
    w_eff = np.clip(w_base + w_boost, 0.0, 1.0)

    cb_out = cbg * (1.0 - w_eff) + cb_ref * w_eff
    cr_out = crg * (1.0 - w_eff) + cr_ref * w_eff

    # 防发暗保护：只托起被风格 LUT 压暗的肤色亮度，不压制正常提亮
    lp_eff = _clampf(luma_protect, 0.0, 1.0, 0.70) * guard_scale
    y_drop = np.maximum(0.0, ys - yg)
    y_out = yg + (lp_eff * mask) * y_drop

    rebuilt = _ycbcr_to_rgb_01(y_out, cb_out, cr_out)
    # 非肤色区域（mask == 0）严格恒等保留原 graded_01，零色空间往返误差
    blend_gate = np.clip(mask * 8.0, 0.0, 1.0)[..., None]
    out_01 = np.clip(grd_01 * (1.0 - blend_gate) + rebuilt * blend_gate, 0.0, 1.0)

    if is_uint8:
        out_arr = np.clip(np.rint(out_01 * 255.0), 0, 255).astype(np.uint8)
    elif use_255:
        out_arr = (out_01 * 255.0).astype(grd_arr.dtype)
    else:
        out_arr = out_01.astype(np.float32 if grd_arr.dtype == np.float32 else np.float64)

    if not return_diagnostics:
        return out_arr

    skin_sel = mask >= 0.35
    non_skin_sel = mask <= 0.02
    diff_rgb = np.abs(out_01 - grd_01)
    diag = {
        "protection_strength": round(float(strength), 3),
        "center_angle_deg": float(center_angle_deg),
        "hue_sigma_deg": float(hue_sigma_deg),
        "affected_ratio": round(float(np.mean(mask >= 0.15)), 4),
        "max_skin_shift_saved": round(float(np.max(diff_rgb[skin_sel])) if np.any(skin_sel) else 0.0, 4),
        "max_non_skin_delta": round(float(np.max(diff_rgb[non_skin_sel])) if np.any(non_skin_sel) else 0.0, 6),
    }
    return out_arr, diag


def _load_color_effects_doc() -> Dict[str, Any]:
    global _COLOR_EFFECTS_DOC
    if _COLOR_EFFECTS_DOC is None:
        doc = load_color_effects()
        issues = validate_color_effects(doc)
        if issues:
            print("[WARN] color_effects.json 校验异常：" + "；".join(issues[:6]), file=sys.stderr)
        _COLOR_EFFECTS_DOC = doc
    return _COLOR_EFFECTS_DOC


def _is_placeholder_triplets(cl: Dict[str, Any]) -> bool:
    """库内 shadow/midtone/highlight 是否为回退占位值（32/34/38 + 灰度中调 + 225/224/220）。"""
    sh = cl.get("shadow_rgb") or []
    md = cl.get("midtone_rgb") or []
    hl = cl.get("highlight_rgb") or []
    if len(sh) != 3 or len(md) != 3 or len(hl) != 3:
        return True
    return (
        all(abs(float(sh[i]) - _PLACEHOLDER_SHADOW_RGB[i]) < 1e-6 for i in range(3))
        and max(md) - min(md) < 1e-6
        and all(abs(float(hl[i]) - _PLACEHOLDER_HIGHLIGHT_RGB[i]) < 1e-6 for i in range(3))
    )


def _tint_from_rgb(triplet: List[Any], cap: float = 0.03) -> List[float]:
    """把实测三段 RGB 去亮度后转成纯色倾向，并按最大分量归一到 cap，防止单一风格调色过冲。"""
    vals = [_clampf(v, 0.0, 255.0) for v in (triplet or [0, 0, 0])][:3]
    if len(vals) != 3:
        return [0.0, 0.0, 0.0]
    mean = sum(vals) / 3.0
    if mean <= 1e-6:
        return [0.0, 0.0, 0.0]
    raw = [v / mean - 1.0 for v in vals]
    peak = max(abs(x) for x in raw)
    if peak <= 1e-6:
        return [0.0, 0.0, 0.0]
    factor = cap / peak
    return [round(_clampf(x * factor, -0.04, 0.04), 4) for x in raw]


def _derive_style_color(style_id: str) -> Dict[str, Any]:
    """color_effects.json 缺少该风格时的应变路径：从库内实测值现推同一套参数（公式与配置生成一致）。"""
    entry = load_style_spectrum_entry(style_id) or {}
    cl = entry.get("color_and_lut") or {}
    hsl = int((entry.get("packaging_techniques") or {}).get("hsl_materials") or 0)
    y = _clampf(cl.get("y_mean_255"), 0.0, 255.0, 128.0)
    sat = _clampf(cl.get("sat_mean_pct"), 0.0, 100.0, _SAT_NEUTRAL_PCT)
    warm = _clampf(cl.get("warmth_index"), -100.0, 100.0, 0.0)
    p05 = _clampf(cl.get("y_p05_255"), 0.0, 255.0, max(0.0, y - 45.0))
    p50 = _clampf(cl.get("y_p50_255"), 0.0, 255.0, y)
    p95 = _clampf(cl.get("y_p95_255"), 0.0, 255.0, min(255.0, y + 55.0))

    lut_strength = round(_clampf(0.50 + 0.0045 * sat + 0.0008 * abs(warm) - 0.0025 * hsl, 0.45, 0.76), 2)
    sat_scale = round(_clampf(1.0 + (sat - _SAT_NEUTRAL_PCT) / 220.0, 0.88, 1.14), 3)
    contrast = round(_clampf(cl.get("contrast_gain"), 1.0, 1.16, 1.06), 3)
    extreme = _clampf(abs(y - 128.0) / 128.0, 0.0, 1.0)
    curve_w = round(_clampf(0.42 + 0.10 * min(hsl / 32.0, 1.0) + 0.18 * extreme, 0.42, 0.78), 2)
    anchors = []
    for x, measured in ((0.05, p05), (0.5, p50), (0.95, p95)):
        target = measured / 255.0
        anchors.append({"input": x, "output": round(_clampf(x + curve_w * (target - x), 0.0, 1.0), 4), "measured": measured})

    w = _clampf(warm / 90.0, -1.0, 1.0)
    if not _is_placeholder_triplets(cl):
        sh_t = _tint_from_rgb(cl.get("shadow_rgb"))
        md_t = _tint_from_rgb(cl.get("midtone_rgb"))
        hi_t = _tint_from_rgb(cl.get("highlight_rgb"))
    else:
        sh_meas = [_clampf(v, -1.0, 1.0) for v in (cl.get("shadow_tint_rgb") or [0, 0, 0])][:3]
        hi_meas = [_clampf(v, -1.0, 1.0) for v in (cl.get("highlight_tint_rgb") or [0, 0, 0])][:3]
        sh_t = [round(_clampf(v * 1.6, -0.04, 0.04), 4) for v in sh_meas] if max(abs(v) for v in sh_meas) > 1e-6 else [
            round(_clampf(w * 0.010, -0.04, 0.04), 4), 0.0, round(_clampf(-w * 0.010, -0.04, 0.04), 4)]
        hi_t = [round(_clampf(v * 1.6, -0.04, 0.04), 4) for v in hi_meas] if max(abs(v) for v in hi_meas) > 1e-6 else [
            round(_clampf(w * 0.009, -0.04, 0.04), 4), 0.0, round(_clampf(-w * 0.007, -0.04, 0.04), 4)]
        md_t = [round(_clampf(w * 0.013, -0.04, 0.04), 4), 0.0, round(_clampf(-w * 0.013, -0.04, 0.04), 4)]

    return {
        "style_name_cn": entry.get("style_name_cn") or style_id,
        "lut_strength": lut_strength,
        "saturation_scale": sat_scale,
        "contrast": contrast,
        "warmth": round(w, 3),
        "tone_curve": {"curve_weight": curve_w, "anchors": anchors},
        "zone_tint": {"shadow": sh_t, "midtone": md_t, "highlight": hi_t},
        "effects": {k: False for k in COLOR_EFFECT_KEYS},
        "basis_cn": "库内实测现推：y {:.1f}/sat {:.1f}%/warmth {:+.1f}/HSL {} 处".format(y, sat, warm, hsl),
    }


def _resolve_style_color(style_id: Optional[str]) -> Dict[str, Any]:
    """取该风格的三段曲线、饱和度、白平衡与特效开关（优先库外配置，缺条目时按库内实测现推）。"""
    if not style_id:
        return {}
    if style_id in _STYLE_COLOR_CACHE:
        return _STYLE_COLOR_CACHE[style_id]
    node = (_load_color_effects_doc().get("styles") or {}).get(style_id)
    if not isinstance(node, dict):
        print(f"[WARN] color_effects.json 缺少 {style_id}，按库内实测现推参数", file=sys.stderr)
        node = _derive_style_color(style_id)
    _STYLE_COLOR_CACHE[style_id] = node
    return node


_LUMA_PCT_CACHE: Dict[Tuple[str, float, float], Optional[Tuple[float, float, float]]] = {}


def probe_luma_percentiles(path_str: str, start_sec: float = 0.0,
                           dur_sec: float = 0.0, pre_vf: str = "") -> Optional[Tuple[float, float, float]]:
    """量这一段素材的亮度 p05/p50/p95（0–1）。

    pre_vf 非空时先把该镜的前置链（eq + 三段分色）套上再量，得到「进曲线之前」的真实分位，
    曲线再用它做输入锚点，才能把本片真正推到目标分位（而不是只推一半）。
    """
    key = (str(path_str), round(float(start_sec), 2), round(float(dur_sec), 2), pre_vf)
    if key in _LUMA_PCT_CACHE:
        return _LUMA_PCT_CACHE[key]
    src = Path(str(path_str))
    ff = find_bin("ffmpeg")
    if not src.is_file() or not ff:
        _LUMA_PCT_CACHE[key] = None
        return None
    ss = max(0.0, float(start_sec))
    cmd = [str(ff), "-v", "error"]
    if ss > 0:
        cmd += ["-ss", f"{ss:.3f}"]
    if float(dur_sec) > 0:
        cmd += ["-t", f"{max(0.2, float(dur_sec)):.3f}"]
    chain = (pre_vf + "," if pre_vf else "") + "fps=2,scale=64:114"
    cmd += ["-i", str(src), "-vf", chain, "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    frame_bytes = 64 * 114 * 3
    chunk_target = frame_bytes * 16
    luma_chunks: List[np.ndarray] = []
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        carry = bytearray()
        while True:
            piece = proc.stdout.read(chunk_target)
            if not piece:
                break
            carry.extend(piece)
            usable = (len(carry) // frame_bytes) * frame_bytes
            if usable >= frame_bytes:
                n_c = usable // frame_bytes
                arr = (
                    np.frombuffer(memoryview(carry)[:usable], dtype=np.uint8)
                    .reshape(n_c, 114, 64, 3)
                    .astype(np.float32)
                    / 255.0
                )
                luma_c = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]).ravel()
                luma_chunks.append(luma_c)
                del arr
                del carry[:usable]
        proc.stdout.close()
        proc.wait()
    except Exception:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait()
            except Exception:
                pass
        _LUMA_PCT_CACHE[key] = None
        return None
    if not luma_chunks:
        _LUMA_PCT_CACHE[key] = None
        return None
    luma = luma_chunks[0] if len(luma_chunks) == 1 else np.concatenate(luma_chunks)
    p05, p50, p95 = (float(v) for v in np.percentile(luma, [5, 50, 95]))
    out = (_clampf(p05, 0.0, 1.0), _clampf(p50, 0.0, 1.0), _clampf(p95, 0.0, 1.0))
    _LUMA_PCT_CACHE[key] = out
    return out


_UNIFIED_CURVE_BOUNDS: Tuple[Tuple[float, float, float], ...] = (
    # (input_x, min_delta, max_delta)：全片共用一条平滑胶片曲线，避免暗部死拉起雾或高光过曝
    (0.05, -0.015, 0.020),
    (0.50, -0.015, 0.025),
    (0.95, -0.025, 0.015),
)


def _unified_tone_curve_targets(
    style_color: Dict[str, Any],
) -> Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
    """为整部成片生成一条固定且斜率安全的全局胶片曲线（不按单个切片强拉直方图）。"""
    tc = style_color.get("tone_curve") or {}
    anchors = tc.get("anchors") or []
    if len(anchors) != 3:
        return None
    weight = _clampf(float(tc.get("curve_weight") or 0.45), 0.15, 0.85)
    in_pts: List[float] = []
    out_pts: List[float] = []
    for i, a in enumerate(anchors):
        x, d_min, d_max = _UNIFIED_CURVE_BOUNDS[i]
        raw_out = float(a.get("output", x))
        blended = x + weight * (raw_out - x)
        delta = _clampf(blended - x, d_min, d_max)
        in_pts.append(x)
        out_pts.append(round(_clampf(x + delta, 0.005, 0.995), 4))
    return (in_pts[0], in_pts[1], in_pts[2]), (out_pts[0], out_pts[1], out_pts[2])


def _tone_curve_filter(style_color: Dict[str, Any],
                       src_pct: Optional[Tuple[float, float, float]] = None,
                       targets: Optional[Tuple[float, float, float]] = None,
                       black_lift: float = 0.0) -> Optional[str]:
    """暗部/中间调/高光三段锚点 → ffmpeg curves（单调插值，不产生反转过冲）。

    src_pct 与 targets 同时给出时将输入分位映射到对应输出锚点；缺省时采用固定安全胶片曲线，
    避免把暗景/亮景各自拉伸到互不兼容的畸变形态。
    """
    anchors = (style_color.get("tone_curve") or {}).get("anchors") or []
    if len(anchors) != 3 or not ffmpeg_has_filter("curves"):
        return None
    fallback = (0.05, 0.50, 0.95)
    weight = _clampf(float((style_color.get("tone_curve") or {}).get("curve_weight") or 0.0), 0.15, 1.0)
    lift = _clampf(float(black_lift), 0.0, 0.12)
    pts: List[Tuple[float, float]] = [(0.0, lift)]
    for i, a in enumerate(anchors):
        measured = (targets[i] * 255.0) if targets is not None else a.get("measured")
        if src_pct is not None and measured is not None:
            inx = _clampf(float(src_pct[i]), 0.005, 0.995)
            outy = _clampf(float(measured) / 255.0, lift, 1.0)
            pts.append((inx, outy))
            continue
        # 没有显式分位传入时按统一安全包络计算全片固定曲线
        inx, d_min, d_max = _UNIFIED_CURVE_BOUNDS[i] if i < 3 else (fallback[i], -0.02, 0.02)
        raw = float(a.get("output", inx))
        delta = _clampf(weight * (raw - inx), d_min, d_max)
        outy = _clampf(inx + delta, lift, 1.0)
        pts.append((inx, outy))
    pts.append((1.0, 1.0))
    # 输入必须严格递增（贴合素材实际分布时三点可能挤在一起）
    for i in range(1, len(pts)):
        if pts[i][0] <= pts[i - 1][0]:
            pts[i] = (min(0.995, pts[i - 1][0] + 0.004), pts[i][1])
    out_mono: List[Tuple[float, float]] = [pts[0]]
    for x, y in pts[1:]:
        out_mono.append((x, max(y, out_mono[-1][1])))
    return "curves=all='{}':interp=pchip".format(" ".join(f"{_f4(x)}/{_f4(y)}" for x, y in out_mono))


def _sanitize_zone_tint(tint: Optional[Dict[str, Any]]) -> Dict[str, List[float]]:
    """把参考视频采样色偏按比例收敛进中性安全包络：保色相微调、滤除绿墙/红肤色污染。"""
    src = tint if isinstance(tint, dict) else {}

    def _norm_zone(name: str, cap: float) -> List[float]:
        vals = [float(v) for v in (src.get(name) or [0.0, 0.0, 0.0])][:3]
        if len(vals) != 3:
            return [0.0, 0.0, 0.0]
        if max(abs(v) for v in vals) > 1.0:
            lum = 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
            vals = [max(-0.35, min(0.35, (v - lum) / 255.0 * 1.6)) for v in vals]
        peak = max(abs(v) for v in vals)
        if peak > cap > 1e-6:
            scale = cap / peak
            vals = [v * scale for v in vals]
        # 严防高绿差/严重缺蓝造成的绿黄滤镜或重橙红染色，保持极轻自然微偏
        vals[1] = _clampf(vals[1], -0.008, 0.005)
        vals[2] = _clampf(vals[2], -0.015, 0.015)
        vals[0] = _clampf(vals[0], -0.015, 0.015)
        return [round(v, 4) for v in vals]

    return {
        "shadow": _norm_zone("shadow", 0.015),
        "midtone": _norm_zone("midtone", 0.012),
        "highlight": _norm_zone("highlight", 0.015),
    }


def _zone_balance_filter(style_color: Dict[str, Any], corr: Dict[str, Any]) -> Optional[str]:
    """三段分色：暗部/中间调/高光各自的克制 R/G/B 微偏，Hero 白平衡偏移叠在三区上。

    replica 模式严格维持 ±0.04 安全包络；editorial 跨镜强白平衡模式下中调安全放宽至 ±0.092
    （容纳风格微偏 ±0.012 与 3200K/6000K 跨镜残差 ±0.08），同时继续严防绿偏。
    """
    if not ffmpeg_has_filter("colorbalance"):
        return None
    sanitized = _sanitize_zone_tint(style_color.get("zone_tint"))
    sh = list(sanitized["shadow"])
    md = list(sanitized["midtone"])
    hi = list(sanitized["highlight"])

    rm = float(corr.get("rm", 0.0))
    gm = float(corr.get("gm", 0.0))
    bm = float(corr.get("bm", 0.0))
    rs = float(corr.get("rs", 0.0))
    gs = float(corr.get("gs", 0.0))
    bs = float(corr.get("bs", 0.0))
    rh = float(corr.get("rh", 0.0))
    gh = float(corr.get("gh", 0.0))
    bh = float(corr.get("bh", 0.0))

    wide_wb = (
        str(corr.get("creative_mode") or "").lower() == "editorial"
        or abs(rm) > 0.0185
        or abs(bm) > 0.0185
        or any(abs(v) > 1e-6 for v in (rs, gs, bs, gm, rh, gh, bh))
    )
    mid_cap = 0.092 if wide_wb else 0.04
    zone_cap = 0.06 if wide_wb else 0.04

    sh[0] = _clampf(sh[0] + rs, -zone_cap, zone_cap)
    sh[1] = _clampf(sh[1] + gs, -0.02, 0.015)
    sh[2] = _clampf(sh[2] + bs, -zone_cap, zone_cap)

    md[0] = _clampf(md[0] + rm, -mid_cap, mid_cap)
    if abs(gm) > 1e-6:
        md[1] = _clampf(md[1] + gm, -0.025, 0.018)
    md[2] = _clampf(md[2] + bm, -mid_cap, mid_cap)

    hi[0] = _clampf(hi[0] + rh, -zone_cap, zone_cap)
    hi[1] = _clampf(hi[1] + gh, -0.02, 0.015)
    hi[2] = _clampf(hi[2] + bh, -zone_cap, zone_cap)
    return (
        f"colorbalance=rs={_f4(sh[0])}:gs={_f4(sh[1])}:bs={_f4(sh[2])}"
        f":rm={_f4(md[0])}:gm={_f4(md[1])}:bm={_f4(md[2])}"
        f":rh={_f4(hi[0])}:gh={_f4(hi[1])}:bh={_f4(hi[2])}"
    )


def _film_frame_boxes(spec: Dict[str, Any]) -> List[str]:
    """怀旧相框：四边压边，拍立得底边更宽（源 black_polaroid_frame 的宽底白/黑框特征）。"""
    base = min(CANVAS_WIDTH, CANVAS_HEIGHT)
    bp = max(2, int(round(base * _clampf(spec.get("border_frac"), 0.005, 0.08, 0.02))))
    color = str(spec.get("color") or "0x0A0A0A")
    frame_style = str(spec.get("style") or "")
    bottom = max(bp, int(round(bp * 1.7))) if frame_style == "black_polaroid" else bp
    boxes = [
        f"drawbox=x=0:y=0:w=iw:h={bp}:color={color}@1:t=fill",
        f"drawbox=x=0:y=ih-{bottom}:w=iw:h={bottom}:color={color}@1:t=fill",
        f"drawbox=x=0:y=0:w={bp}:h=ih:color={color}@1:t=fill",
        f"drawbox=x=iw-{bp}:y=0:w={bp}:h=ih:color={color}@1:t=fill",
    ]
    if frame_style == "white_paper":
        inset = bp + 3
        boxes.append(f"drawbox=x={inset}:y={inset}:w=iw-{2 * inset}:h=ih-{2 * inset}:color=0x000000@0.30:t=2")
    return boxes


def _irregular_frame_boxes(spec: Dict[str, Any]) -> List[str]:
    """不规则黑框：四边不等宽，再用两条错位窄边打散完美直线，近似源里手工贴的底框。"""
    edges = spec.get("edges") or {}
    color = str(spec.get("color") or "0x141618")
    top = max(1, int(edges.get("top", 14)))
    bottom = max(1, int(edges.get("bottom", 12)))
    left = max(1, int(edges.get("left", 10)))
    right = max(1, int(edges.get("right", 18)))
    return [
        f"drawbox=x=0:y=0:w=iw:h={top}:color={color}@1:t=fill",
        f"drawbox=x=0:y=ih-{bottom}:w=iw:h={bottom}:color={color}@1:t=fill",
        f"drawbox=x=0:y=0:w={left}:h=ih:color={color}@1:t=fill",
        f"drawbox=x=iw-{right}:y=0:w={right}:h=ih:color={color}@1:t=fill",
        f"drawbox=x=0:y=0:w=iw/3:h={top + 7}:color={color}@1:t=fill",
        f"drawbox=x=iw*2/3:y=ih-{bottom + 5}:w=iw/3:h={bottom + 5}:color={color}@1:t=fill",
    ]


def _window_hit(spec: Dict[str, Any], clip_window: Optional[Tuple[float, float]]) -> bool:
    """特效只在该时间窗内生效：与分镜时间轴的交叠不足较短一方 40% 就算没命中。"""
    win = spec.get("window")
    if not isinstance(win, dict) or clip_window is None:
        return True
    try:
        ws = float(win.get("start") or 0.0)
        wd = float(win.get("duration") or 0.0)
    except (TypeError, ValueError):
        return True
    if wd <= 0.0:
        return True
    we = ws + wd
    cs, ce = float(clip_window[0]), float(clip_window[1])
    overlap = min(ce, we) - max(cs, ws)
    if overlap <= 0.0:
        return False
    return overlap >= 0.4 * min(ce - cs, wd)


def _window_enable_expr(spec: Dict[str, Any], clip_window: Optional[Tuple[float, float]]) -> Optional[str]:
    """把特效全局时间窗裁剪成当前分镜的相对 t 区间，保证短促冲击特效不会糊满整镜。"""
    win = spec.get("window")
    if not isinstance(win, dict) or clip_window is None:
        return None
    try:
        ws = float(win.get("start") or 0.0)
        wd = float(win.get("duration") or 0.0)
    except (TypeError, ValueError):
        return None
    if wd <= 0.0:
        return None
    cs, ce = float(clip_window[0]), float(clip_window[1])
    if ce <= cs:
        return None
    ov_s = max(cs, ws)
    ov_e = min(ce, ws + wd)
    if ov_e <= ov_s:
        return None
    rel_s = max(0.0, ov_s - cs)
    rel_e = min(ce - cs, ov_e - cs)
    if (rel_e - rel_s) >= (ce - cs) - 0.04:
        return None
    return f"between(t,{rel_s:.3f},{rel_e:.3f})"


def _spotlight_geq(spec: Dict[str, Any]) -> str:
    """真圆形聚光：径向遮罩直接乘在 YUV 三个平面上（内圈全亮、羽化过渡、外圈压暗）。

    以前用 vignette 顶替，只能整圈渐变、做不出「中间一个亮圈」；geq 是逐像素径向函数，
    内半径内系数恒为 1、羽化带内线性过渡，等价于剪映「聚光灯」的蒙版半径 + 羽化。
    半径与圆心用 W/H 的相对量写，换分辨率也成立。
    """
    angle = _clampf(spec.get("angle"), 0.2, 1.2, 0.63)
    fx = _clampf(float(spec.get("x") or CANVAS_WIDTH // 2) / CANVAS_WIDTH, 0.0, 1.0)
    fy = _clampf(float(spec.get("y") or CANVAS_HEIGHT // 2) / CANVAS_HEIGHT, 0.0, 1.0)
    inner = _clampf(spec.get("inner_frac"), 0.10, 0.85, 0.34)
    feather = _clampf(spec.get("feather_frac"), 0.25, 1.20, 0.62)
    keep = _clampf(1.0 - 0.55 * angle, 0.22, 0.85)
    cx, cy = f"{fx:.4f}*W", f"{fy:.4f}*H"
    r_in = f"({inner:.3f}*min(W,H))"
    r_end = f"({feather:.3f}*0.5*hypot(W,H))"
    dist = f"hypot(X-{cx},Y-{cy})"
    m = f"({keep:.4f}+{1.0 - keep:.4f}*clip(({r_end}-{dist})/({r_end}-{r_in}),0,1))"
    return (f"geq=lum='lum(X,Y)*{m}':"
            f"cb='128+(cb(X,Y)-128)*{m}':"
            f"cr='128+(cr(X,Y)-128)*{m}'")


def _effect_filters(style_color: Dict[str, Any], is_broll: bool = False,
                    clip_window: Optional[Tuple[float, float]] = None) -> List[str]:
    """按风格特效开关生成滤镜：只做源草稿 effect 轨里真有的特效（color_effects.effects）。

    clip_window 给该分镜在成片时间轴上的 (起点, 终点)，特效只在源里的时间窗内生效。
    """
    eff = style_color.get("effects") or {}

    def spec(key: str) -> Optional[Dict[str, Any]]:
        val = eff.get(key)
        return val if isinstance(val, dict) and _window_hit(val, clip_window) else None

    out: List[str] = []

    # 轻微颤抖放最前：先抖画面再画框/压暗，画框保持不动，像手持机身在固定框内晃
    shake = spec("shake")
    if shake and ffmpeg_has_filter("crop"):
        ax = max(1, int(round(_clampf(shake.get("amp_x"), 1, 8, 2))))
        ay = max(1, int(round(_clampf(shake.get("amp_y"), 1, 8, 2))))
        speed = _clampf(shake.get("speed"), 0.2, 4.0, 1.0)
        out.append(
            f"crop=w=iw-{2 * ax}:h=ih-{2 * ay}"
            f":x='{ax}+{ax}*sin(n*{_f4(speed)})':y='{ay}+{ay}*cos(n*{_f4(speed * 0.8)})'"
        )
        out.append(f"scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:flags=bicubic")

    spot = spec("spotlight")
    if spot and ffmpeg_has_filter("geq"):
        out.append(_spotlight_geq(spot))

    vig = spec("vignette")
    if vig and ffmpeg_has_filter("vignette"):
        angle = _clampf(vig.get("angle"), 0.2, 1.5, 0.9)
        x0 = int(_clampf(vig.get("x"), 0, CANVAS_WIDTH, CANVAS_WIDTH // 2))
        y0 = int(_clampf(vig.get("y"), 0, CANVAS_HEIGHT, CANVAS_HEIGHT // 2))
        out.append(f"vignette=angle={_f4(angle)}:x0={x0}:y0={y0}")

    # 剪映「模糊」是整画面特效（effect 轨挂一个 effects_adjust_blur 参数），需严格限制在 window 相对帧窗内；
    # 短时 (<0.30s) 切点过渡模糊收紧上限并降 steps=1，避免 ffmpeg 静态高斯糊死人物五官（实测 sigma=8.0 会把脸糊成马赛克）。
    blur = spec("blur")
    if blur and ffmpeg_has_filter("gblur"):
        win_dur = float(((blur.get("window") or {}).get("duration") or 0.0) if isinstance(blur.get("window"), dict) else 0.0)
        sigma_cap = 3.5 if 0.0 < win_dur <= 0.30 else 16.0
        steps_v = 1 if 0.0 < win_dur <= 0.30 else 2
        sigma = _clampf(blur.get("sigma"), 0.3, sigma_cap, 3.0)
        blur_en = _window_enable_expr(blur, clip_window)
        if blur_en:
            out.append(f"gblur=sigma={_f4(sigma)}:steps={steps_v}:enable='{blur_en}'")
        else:
            out.append(f"gblur=sigma={_f4(sigma)}:steps={steps_v}")

    grain = spec("grain")
    if grain and ffmpeg_has_filter("noise"):
        strength = int(round(_clampf(grain.get("strength"), 1, 20, 5)))
        flags = str(grain.get("flags") or "t+u")
        out.append(f"noise=alls={strength}:allf={flags}")

    frame = spec("film_frame")
    if frame and ffmpeg_has_filter("drawbox"):
        out.extend(_film_frame_boxes(frame))
    irregular = spec("irregular_black_frame")
    if irregular and ffmpeg_has_filter("drawbox"):
        out.extend(_irregular_frame_boxes(irregular))

    return out


def _effects_enabled(style_color: Dict[str, Any]) -> List[str]:
    eff = style_color.get("effects") or {}
    return [k for k in COLOR_EFFECT_KEYS if isinstance(eff.get(k), dict)]


def _applied_effects(style_color: Dict[str, Any], is_broll: bool = False,
                     clip_window: Optional[Tuple[float, float]] = None) -> List[str]:
    """本镜真实会执行的特效（与 _effect_filters 完全同一套判定），方便回查每个分镜到底开了什么。"""
    eff = style_color.get("effects") or {}
    names: List[str] = []
    for key in ("shake", "spotlight", "vignette", "blur", "grain", "film_frame", "irregular_black_frame"):
        val = eff.get(key)
        if not isinstance(val, dict) or not _window_hit(val, clip_window):
            continue
        names.append(str(val.get("source_effect") or key))
    return names


def _escape_lut_filter_path(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/").replace("'", "\\'").replace(":", "\\:")


def probe_clip_color_stats(
    media_path: Path,
    start_sec: float = 0.0,
    dur_sec: float = 3.0,
) -> Dict[str, float]:
    """针对 EDL 实际切片区间 [start_sec, start_sec + dur_sec] 的中点窗口抽样测光（含 YLOW/YHIGH 动态范围）。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or not media_path.exists():
        return {"yavg": 125.0, "uavg": 128.0, "vavg": 128.0, "ylow": 40.0, "yhigh": 210.0, "ystd": 66.33}
    c_dur = max(0.3, float(dur_sec))
    win_dur = min(4.0, c_dur)
    win_start = max(0.0, float(start_sec) + max(0.0, (c_dur - win_dur) * 0.5))
    cmd = [
        ffmpeg, "-v", "info",
        "-ss", f"{win_start:.3f}", "-t", f"{win_dur:.3f}",
        "-i", str(media_path),
        "-vf", "select='not(mod(n,12))',scale=in_color_matrix=bt709:out_color_matrix=bt709,format=yuv420p,signalstats,metadata=print",
        "-an", "-f", "null", "-",
    ]
    res = run_cmd(cmd, check=False)

    def avg_val(key: str, default: float = 128.0) -> float:
        vals = [float(m) for m in re.findall(rf"lavfi\.signalstats\.{key}=([0-9.]+)", res.stderr or "")]
        return round(sum(vals) / len(vals), 2) if vals else default

    yavg = avg_val("YAVG", 125.0)
    uavg = avg_val("UAVG", 128.0)
    vavg = avg_val("VAVG", 128.0)
    ylow = avg_val("YLOW", max(16.0, yavg - 60.0))
    yhigh = avg_val("YHIGH", min(235.0, yavg + 65.0))
    # signalstats YLOW/YHIGH 对应 10%/90% 分位，正态近似 span ≈ 2.563 * sigma
    ystd = round(max(1.0, (yhigh - ylow) / 2.563), 2)
    return {
        "yavg": yavg,
        "uavg": uavg,
        "vavg": vavg,
        "ylow": ylow,
        "yhigh": yhigh,
        "ystd": ystd,
    }


def _compute_masked_skin_ycbcr_from_rgb(
    arr_rgb: np.ndarray,
    face_bbox: Dict[str, float],
) -> Optional[Dict[str, float]]:
    """使用 BT.709 矩阵 + 皮肤色度粗掩膜提取人脸真实肤色画素（剔除眼镜/眉毛/胡须/背景）。"""
    h_s, w_s, _ = arr_rgb.shape
    fx, fy, fw, fh = float(face_bbox["x"]), float(face_bbox["y"]), float(face_bbox["w"]), float(face_bbox["h"])
    if max(fx, fy, fw, fh) > 1.01:
        fx, fy, fw, fh = fx / 1080.0, fy / 1920.0, fw / 1080.0, fh / 1920.0
    x0 = max(0, int((fx + fw * 0.25) * w_s))
    x1 = min(w_s, max(x0 + 4, int((fx + fw * 0.75) * w_s)))
    y0 = max(0, int((fy + fh * 0.22) * h_s))
    y1 = min(h_s, max(y0 + 4, int((fy + fh * 0.68) * h_s)))
    roi = arr_rgb[y0:y1, x0:x1].astype(np.float32)
    if roi.size < 12:
        return None

    r, g, b = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
    # BT.709 矩阵系数转换
    y_val = 16.0 + (0.2126 * r + 0.7152 * g + 0.0722 * b) * (219.0 / 255.0)
    cb = 128.0 + (-0.114572 * r - 0.385428 * g + 0.5 * b) * (224.0 / 255.0)
    cr = 128.0 + (0.5 * r - 0.454153 * g - 0.045847 * b) * (224.0 / 255.0)

    # 掩膜只用来「去掉背景/衣服/头发」，不能顺手把要检测的值裁掉：
    # 旧掩膜写着 cr <= 178，而 BT.709 健康扇区的上限是 174 —— 于是「肤色已经跑到 178」这件事
    # 在掩膜这一步就被夹回 167，守门永远看不见（2026-11-24 实测：同一帧窄掩膜 cr=167.6、
    # 宽掩膜 cr=178.1，成片实测 180）。掩膜范围一律放宽到扇区之外，判定仍用 SKIN_YCBCR_RANGE。
    skin_mask = (cb >= 55.0) & (cb <= 155.0) & (cr >= 105.0) & (cr <= 245.0) & (y_val >= 35.0) & (y_val <= 235.0)
    if int(np.sum(skin_mask)) >= 8:
        return {
            "skin_y": round(float(np.median(y_val[skin_mask])), 1),
            "skin_cb": round(float(np.median(cb[skin_mask])), 1),
            "skin_cr": round(float(np.median(cr[skin_mask])), 1),
            "mask_ratio": round(float(np.mean(skin_mask)), 3),
        }
    return {
        "skin_y": round(float(np.median(y_val)), 1),
        "skin_cb": round(float(np.median(cb)), 1),
        "skin_cr": round(float(np.median(cr)), 1),
        "mask_ratio": 0.0,
    }


def probe_face_skin_ycbcr(
    media_path: Path,
    face_bbox: Dict[str, float],
    at_sec: float = 0.2,
    extra_vf: Optional[str] = None,
) -> Optional[Dict[str, float]]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or not media_path.exists():
        return None
    w_s, h_s = 270, 480
    scale_bt709 = f"scale={w_s}:{h_s}:in_color_matrix=bt709:out_color_matrix=bt709,format=rgb24"
    vf_arg = f"{extra_vf},{scale_bt709}" if extra_vf else scale_bt709
    res = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, at_sec):.2f}", "-i", str(media_path),
            "-frames:v", "1", "-vf", vf_arg,
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if len(res.stdout) < w_s * h_s * 3:
        return None
    arr = np.frombuffer(res.stdout[: w_s * h_s * 3], dtype=np.uint8).reshape((h_s, w_s, 3))
    return _compute_masked_skin_ycbcr_from_rgb(arr, face_bbox)


def _has_active_wb_gains(corr: Dict[str, Any]) -> bool:
    gains = corr.get("wb_gains")
    if not isinstance(gains, (list, tuple)) or len(gains) != 3:
        return False
    try:
        return max(abs(float(g) - 1.0) for g in gains) > 0.005
    except (TypeError, ValueError):
        return False


def _wb_gains_filter(corr: Dict[str, Any]) -> Optional[str]:
    if not _has_active_wb_gains(corr) or not ffmpeg_has_filter("colorchannelmixer"):
        return None
    gr, gg, gb = (float(v) for v in corr["wb_gains"][:3])
    return f"colorchannelmixer=rr={_f4(gr)}:gg={_f4(gg)}:bb={_f4(gb)}"


def apply_shot_correction_rgb(rgb: Any, corr: Dict[str, Any], *, scale_255: Optional[bool] = None) -> np.ndarray:
    """纯 NumPy 前向预测：按 FFmpeg `eq -> colorchannelmixer -> colorbalance` 顺序映射 RGB[0,1]。"""
    rgb_01 = _normalize_rgb_01(rgb, scale_255=scale_255)
    b_val = float(corr.get("brightness", 0.0))
    c_val = float(corr.get("contrast", 1.0))
    s_val = float(corr.get("saturation", 1.0))

    # 1. eq（在 BT.709 YCbCr 平面执行亮度/对比度/饱和度）
    y, cb, cr = _rgb_01_to_ycbcr(rgb_01)
    yn = (y - 16.0) / 219.0
    yn2 = np.clip((yn - 0.5) * c_val + 0.5 + b_val, 0.0, 1.0)
    y2 = 16.0 + 219.0 * yn2
    cb2 = np.clip(128.0 + (cb - 128.0) * s_val, 16.0, 240.0)
    cr2 = np.clip(128.0 + (cr - 128.0) * s_val, 16.0, 240.0)
    out = _ycbcr_to_rgb_01(y2, cb2, cr2)

    # 2. colorchannelmixer（Von Kries 乘性白平衡）
    if _has_active_wb_gains(corr):
        gains = np.array([float(v) for v in corr["wb_gains"][:3]], dtype=np.float64)
        out = np.clip(out * gains, 0.0, 1.0)

    # 3. colorbalance（FFmpeg vf_colorbalance.c 精确三区权重）
    sh = (float(corr.get("rs", 0.0)), float(corr.get("gs", 0.0)), float(corr.get("bs", 0.0)))
    md = (float(corr.get("rm", 0.0)), float(corr.get("gm", 0.0)), float(corr.get("bm", 0.0)))
    hi = (float(corr.get("rh", 0.0)), float(corr.get("gh", 0.0)), float(corr.get("bh", 0.0)))
    if any(abs(v) > 1e-6 for v in sh + md + hi):
        chans: List[np.ndarray] = []
        for idx in range(3):
            v = out[..., idx]
            w_s = np.clip((0.333 - v) / 0.25 + 0.5, 0.0, 1.0) * 0.7
            w_m = np.clip((v - 0.333) / 0.25 + 0.5, 0.0, 1.0) * np.clip((0.667 - v) / 0.25 + 0.5, 0.0, 1.0) * 0.7
            w_h = np.clip((v - 0.667) / 0.25 + 0.5, 0.0, 1.0) * 0.7
            chans.append(np.clip(v + sh[idx] * w_s + md[idx] * w_m + hi[idx] * w_h, 0.0, 1.0))
        out = np.stack(chans, axis=-1)
    return out


def compute_hero_and_shot_correction(
    stats: Dict[str, float],
    hero_stats: Dict[str, float],
    is_hero: bool,
    skin_ycbcr: Optional[Dict[str, float]],
    style_id: Optional[str] = None,
    creative_mode: str = "replica",
) -> Dict[str, Any]:
    """基于 Hero 锚定计算跨镜白平衡与曝光对齐参数，并用 CIE Lab ΔE2000 评估前后色差。

    - replica 模式：维持保守安全钳位（brightness ±0.028, rm/bm ±0.018），100% 兼容既有单测；
    - editorial 模式：采用 3-way 统计白平衡/亮度对齐（灰世界 + 亮部锚定 + Reinhard 均值/方差 +
      防过曝软限幅 Von Kries 增益 + 放宽至 ±0.08 的三区 colorbalance 残差闭合），强力拉平 3200K↔6000K 跳色。
    """
    style_color = _resolve_style_color(style_id)
    mode = str(creative_mode or "replica").strip().lower()
    if mode not in ("editorial", "replica"):
        mode = "replica"

    y, u, v = float(stats["yavg"]), float(stats["uavg"]), float(stats["vavg"])
    hy, hu, hv = float(hero_stats["yavg"]), float(hero_stats["uavg"]), float(hero_stats["vavg"])

    skin_bm, skin_rm = 0.0, 0.0
    if skin_ycbcr:
        cb, cr = float(skin_ycbcr["skin_cb"]), float(skin_ycbcr["skin_cr"])
        if cb > SKIN_YCBCR_RANGE["cb_max"] - 6.0:
            skin_bm = -(cb - 118.0) / 480.0
        elif cb < SKIN_YCBCR_RANGE["cb_min"] + 6.0:
            skin_bm = (100.0 - cb) / 480.0
        if cr < SKIN_YCBCR_RANGE["cr_min"] + 6.0:
            skin_rm = (142.0 - cr) / 480.0
        elif cr > SKIN_YCBCR_RANGE["cr_max"] - 6.0:
            skin_rm = -(cr - 160.0) / 480.0

    # .cube LUT 已自带部分风格对比，eq 仅留轻量微调防止与 LUT+曲线双倍叠爆
    raw_contrast = _clampf(style_color.get("contrast"), 1.0, 1.16, 1.04)
    mild_contrast = round(1.0 + 0.40 * (raw_contrast - 1.0), 3)
    raw_sat = _clampf(style_color.get("saturation_scale"), 0.85, 1.15, 1.0)
    mild_sat = round(_clampf(raw_sat, 0.94, 1.06), 3)

    src_rgb = _ycbcr_to_rgb_01(y, u, v)
    hero_rgb = _ycbcr_to_rgb_01(hy, hu, hv)
    de_before = 0.0 if is_hero else round(float(compute_cie_delta_e2000(src_rgb, hero_rgb, scale_255=False)), 2)

    wb_gains = [1.0, 1.0, 1.0]
    rs_shift = gs_shift = bs_shift = 0.0
    gm_shift = 0.0
    rh_shift = gh_shift = bh_shift = 0.0

    if mode != "editorial":
        if is_hero:
            y_corr = 0.0
            if y < 80.0:
                y_corr = (88.0 - y) / 600.0
            elif y > 180.0:
                y_corr = (172.0 - y) / 600.0
            brightness = round(max(-0.025, min(0.025, y_corr)), 3)
            bm_shift = round(max(-0.015, min(0.015, skin_bm)), 3)
            rm_shift = round(max(-0.015, min(0.015, skin_rm)), 3)
        else:
            y_diff = hy - y
            u_diff = hu - u
            v_diff = hv - v
            brightness = round(max(-0.028, min(0.028, (y_diff * 0.25) / 500.0)), 3)
            bm_base = (u_diff * 0.20) / 480.0
            rm_base = (v_diff * 0.20) / 480.0
            if skin_ycbcr and float(skin_ycbcr.get("skin_y", 0.0)) >= 52.0:
                bm_base = bm_base * 0.65 + skin_bm * 0.35
                rm_base = rm_base * 0.65 + skin_rm * 0.35
            bm_shift = round(max(-0.018, min(0.018, bm_base)), 3)
            rm_shift = round(max(-0.018, min(0.018, rm_base)), 3)

        corr: Dict[str, Any] = {
            "brightness": brightness,
            "contrast": mild_contrast,
            "saturation": mild_sat,
            "rm": rm_shift,
            "bm": bm_shift,
            "wb_gains": wb_gains,
            "creative_mode": "replica",
            "delta_e2000_before": de_before,
        }
        rgb_after = apply_shot_correction_rgb(src_rgb, corr, scale_255=False)
        corr["delta_e2000_after"] = 0.0 if is_hero else round(
            float(compute_cie_delta_e2000(rgb_after, hero_rgb, scale_255=False)), 2
        )
        return corr

    # ── editorial 模式：3-way 统计白平衡/亮度对齐（灰世界 + 亮部锚定 + Reinhard 均值/方差）──
    if is_hero:
        y_corr = 0.0
        if y < 78.0:
            y_corr = (88.0 - y) / 480.0
        elif y > 184.0:
            y_corr = (174.0 - y) / 480.0
        brightness = round(_clampf(y_corr, -0.035, 0.035), 3)
        bm_shift = round(_clampf(skin_bm, -0.025, 0.025), 3)
        rm_shift = round(_clampf(skin_rm, -0.025, 0.025), 3)
        return {
            "brightness": brightness,
            "contrast": mild_contrast,
            "saturation": mild_sat,
            "rs": 0.0,
            "gs": 0.0,
            "bs": 0.0,
            "rm": rm_shift,
            "gm": 0.0,
            "bm": bm_shift,
            "rh": 0.0,
            "gh": 0.0,
            "bh": 0.0,
            "wb_gains": [1.0, 1.0, 1.0],
            "creative_mode": "editorial",
            "delta_e2000_before": 0.0,
            "delta_e2000_after": 0.0,
        }

    # 1. Reinhard 方差对比度对齐 + 软限幅均值亮度对齐（含高光裕度防过曝）
    src_ystd = float(stats.get("ystd") or 0.0)
    hero_ystd = float(hero_stats.get("ystd") or 0.0)
    if src_ystd > 6.0 and hero_ystd > 6.0:
        std_ratio = _clampf((hero_ystd / src_ystd) ** 0.30, 0.93, 1.10)
        contrast_ed = round(_clampf(mild_contrast * std_ratio, 0.92, 1.18), 3)
    else:
        contrast_ed = mild_contrast

    y_n = (y - 16.0) / 219.0
    hy_n = (hy - 16.0) / 219.0
    y_after_c = (y_n - 0.5) * contrast_ed + 0.5
    raw_b = (hy_n - y_after_c) * 0.90
    yhigh = float(stats.get("yhigh", min(230.0, y + 65.0)))
    if raw_b > 0.0 and yhigh > 215.0:
        hl_guard = _clampf((238.0 - yhigh) / 23.0, 0.20, 1.0)
        raw_b *= hl_guard
    brightness = round(EDITORIAL_BRIGHTNESS_CAP * math.tanh(raw_b / EDITORIAL_BRIGHTNESS_CAP), 3)

    # 2. 灰世界 + 亮部锚定：求解带逐通道防过曝软限幅的 Von Kries 乘性白平衡增益
    rgb_eq = apply_shot_correction_rgb(
        src_rgb,
        {"brightness": brightness, "contrast": contrast_ed, "saturation": mild_sat},
        scale_255=False,
    )
    eq_lum = max(0.06, float(0.2126 * rgb_eq[0] + 0.7152 * rgb_eq[1] + 0.0722 * rgb_eq[2]))
    hero_lum = max(0.06, float(0.2126 * hero_rgb[0] + 0.7152 * hero_rgb[1] + 0.0722 * hero_rgb[2]))
    eq_chrom = np.maximum(rgb_eq, 0.04) / eq_lum
    hero_chrom = np.maximum(hero_rgb, 0.04) / hero_lum
    ratio = np.clip(hero_chrom / np.maximum(eq_chrom, 0.06), 0.35, 3.0)

    # 可选亮部锚点融合（存在高光参考 RGB 时以 70% 灰世界 + 30% 亮部锚定加权）
    src_hl = stats.get("highlight_rgb")
    hero_hl = hero_stats.get("highlight_rgb")
    if isinstance(src_hl, (list, tuple)) and len(src_hl) == 3 and isinstance(hero_hl, (list, tuple)) and len(hero_hl) == 3:
        s_hl = _normalize_rgb_01(src_hl)
        h_hl = _normalize_rgb_01(hero_hl)
        s_hl_lum = max(0.08, float(0.2126 * s_hl[0] + 0.7152 * s_hl[1] + 0.0722 * s_hl[2]))
        h_hl_lum = max(0.08, float(0.2126 * h_hl[0] + 0.7152 * h_hl[1] + 0.0722 * h_hl[2]))
        hl_ratio = np.clip((np.maximum(h_hl, 0.04) / h_hl_lum) / np.maximum(np.maximum(s_hl, 0.04) / s_hl_lum, 0.06), 0.45, 2.5)
        ratio = 0.70 * ratio + 0.30 * hl_ratio

    # 乘性白平衡承担约 72% 色温校正，保持纯黑不泛色；逐通道根据高光峰值软限幅防过曝
    g_raw = np.power(ratio, 0.72)
    peak_factor = max(1.0, yhigh / max(y, 30.0))
    g_hi_bounds = []
    for ch in range(3):
        ch_peak = min(0.98, max(0.15, float(rgb_eq[ch]) * peak_factor))
        g_hi_bounds.append(min(1.65, max(1.12, 0.96 / max(ch_peak, 0.25))))
    g_clamped = np.array([_clampf(float(g_raw[ch]), 0.64, g_hi_bounds[ch]) for ch in range(3)], dtype=np.float64)
    # 亮度守恒归一化，确保白平衡不破坏步骤 1 已对齐的亮度
    lum_after_g = float(0.2126 * rgb_eq[0] * g_clamped[0] + 0.7152 * rgb_eq[1] * g_clamped[1] + 0.0722 * rgb_eq[2] * g_clamped[2])
    lum_norm = _clampf(eq_lum / max(lum_after_g, 1e-4), 0.86, 1.14)
    wb_gains = [round(_clampf(float(g_clamped[ch] * lum_norm), 0.64, g_hi_bounds[ch]), 4) for ch in range(3)]

    # 3. 3-way colorbalance 残差闭合（中调放宽至 ±0.08，阴影/高光按 3-way 联动，零过矫）
    rgb_mid = apply_shot_correction_rgb(
        src_rgb,
        {"brightness": brightness, "contrast": contrast_ed, "saturation": mild_sat, "wb_gains": wb_gains},
        scale_255=False,
    )
    target_rgb = np.clip(hero_chrom * eq_lum, 0.0, 1.0)
    dr = float(target_rgb[0] - rgb_mid[0])
    dg = float(target_rgb[1] - rgb_mid[1])
    db = float(target_rgb[2] - rgb_mid[2])

    rm_raw = dr / 0.70
    bm_raw = db / 0.70
    if skin_ycbcr and float(skin_ycbcr.get("skin_y", 0.0)) >= MIN_GUARD_SKIN_Y:
        rm_raw = rm_raw * 0.85 + skin_rm * 0.15
        bm_raw = bm_raw * 0.85 + skin_bm * 0.15

    rm_shift = round(_clampf(rm_raw, -EDITORIAL_WB_BALANCE_CAP, EDITORIAL_WB_BALANCE_CAP), 3)
    bm_shift = round(_clampf(bm_raw, -EDITORIAL_WB_BALANCE_CAP, EDITORIAL_WB_BALANCE_CAP), 3)
    gm_shift = round(_clampf((dg / 0.70) * 0.45, -0.020, 0.015), 3)

    rs_shift = round(_clampf(rm_shift * 0.45, -EDITORIAL_WB_ZONE_CAP, EDITORIAL_WB_ZONE_CAP), 3)
    bs_shift = round(_clampf(bm_shift * 0.45, -EDITORIAL_WB_ZONE_CAP, EDITORIAL_WB_ZONE_CAP), 3)
    hl_pos_damp = 0.5 if yhigh > 218.0 else 1.0
    rh_raw = rm_shift * 0.55 * (hl_pos_damp if rm_shift > 0.0 else 1.0)
    bh_raw = bm_shift * 0.55 * (hl_pos_damp if bm_shift > 0.0 else 1.0)
    rh_shift = round(_clampf(rh_raw, -EDITORIAL_WB_ZONE_CAP, EDITORIAL_WB_ZONE_CAP), 3)
    bh_shift = round(_clampf(bh_raw, -EDITORIAL_WB_ZONE_CAP, EDITORIAL_WB_ZONE_CAP), 3)

    corr_ed: Dict[str, Any] = {
        "brightness": brightness,
        "contrast": contrast_ed,
        "saturation": mild_sat,
        "rs": rs_shift,
        "gs": 0.0,
        "bs": bs_shift,
        "rm": rm_shift,
        "gm": gm_shift,
        "bm": bm_shift,
        "rh": rh_shift,
        "gh": 0.0,
        "bh": bh_shift,
        "wb_gains": wb_gains,
        "creative_mode": "editorial",
        "delta_e2000_before": de_before,
    }
    rgb_final = apply_shot_correction_rgb(src_rgb, corr_ed, scale_255=False)
    corr_ed["delta_e2000_after"] = round(
        float(compute_cie_delta_e2000(rgb_final, hero_rgb, scale_255=False)), 2
    )
    return corr_ed


# 闭环降强度的下限（相对 1.0）：低于这个值画面影调已经明显偏离风格真值
LUT_STRENGTH_FLOOR = 0.45


def _lut_backoff_candidates(configured_strength: float) -> List[float]:
    """全局 LUT 回测退避阶梯：不低于 LUT_STRENGTH_FLOOR 且不低于风格真值的 70%（与 element_rules 同口径）。"""
    eff = round(max(0.0, min(1.0, float(configured_strength))), 2)
    if eff <= 0.01:
        return [eff]
    truth_floor = math.ceil(eff * 0.70 * 100.0 - 1e-6) / 100.0
    eff_floor = round(min(eff, max(LUT_STRENGTH_FLOOR, truth_floor)), 2)
    raw = [eff, min(eff, max(0.55, eff_floor)), eff_floor]
    out: List[float] = []
    for cs in raw:
        cs_r = round(float(cs), 2)
        if cs_r <= eff + 1e-6 and cs_r not in out:
            out.append(cs_r)
    return out or [eff]


def _read_cube_lut(lut_path: Path) -> Optional[Tuple[int, np.ndarray]]:
    """读取标准 Adobe 3D .cube LUT 文件，返回 (size, (size**3, 3) float32)。"""
    if not lut_path.is_file():
        return None
    lines = lut_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    size = 33
    triplets: List[List[float]] = []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("LUT_3D_SIZE"):
            size = int(s.split()[1])
            continue
        if s.startswith(("TITLE", "DOMAIN_MIN", "DOMAIN_MAX")):
            continue
        parts = s.split()
        if len(parts) == 3:
            try:
                triplets.append([float(parts[0]), float(parts[1]), float(parts[2])])
            except ValueError:
                continue
    if len(triplets) != size ** 3:
        return None
    return size, np.array(triplets, dtype=np.float32)


def _cube_identity_grid(size: int) -> np.ndarray:
    grid = np.linspace(0.0, 1.0, size, dtype=np.float32)
    bb, gg, rr = np.meshgrid(grid, grid, grid, indexing="ij")
    return np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)


def build_blended_cube_lut(lut_path: Path, strength: float, out_path: Path) -> tuple[Path, float]:
    """将源 3D .cube LUT 与恒等映射线性混合；通过 common.write_cube_lut 写出并如实返回有效强度。"""
    strength = max(0.0, min(1.0, float(strength)))
    if strength >= 0.99 or not lut_path.exists():
        return lut_path, 1.0 if lut_path.exists() else 0.0

    parsed = _read_cube_lut(lut_path)
    if parsed is None:
        return lut_path, 1.0
    size, lut_arr = parsed
    identity = _cube_identity_grid(size)
    blended = np.clip(identity * (1.0 - strength) + lut_arr * strength, 0.0, 1.0)
    title = f"Blended_{lut_path.stem}_{int(round(strength * 100))}pct"
    write_cube_lut(out_path, blended, size, title)
    return out_path, strength


def build_skin_protected_cube_lut(
    lut_path: Path,
    strength: float,
    out_path: Path,
    *,
    skin_protection: float = 0.75,
    center_angle_deg: float = SKIN_TONE_LINE_ANGLE_DEG,
    hue_sigma_deg: float = SKIN_TONE_HUE_SIGMA_DEG,
    luma_protect: float = 0.70,
) -> Tuple[Path, float, Dict[str, Any]]:
    """构建带 123° 肤色扇区高斯软遮罩二级保护的 3D 融合风格 LUT。

    非肤色晶格点保留 100% 满额风格 LUT 强度，仅对 123° 肤色扇区晶格点平滑施以防偏青/防蜡黄/防发暗保护。
    """
    strength = max(0.0, min(1.0, float(strength)))
    skin_prot = _clampf(skin_protection, 0.0, 1.0, 0.75)
    if not lut_path.exists():
        return lut_path, 0.0, {"enabled": False, "reason": "lut_missing"}

    parsed = _read_cube_lut(lut_path)
    if parsed is None:
        return lut_path, 1.0, {"enabled": False, "reason": "lut_parse_failed"}

    size, lut_arr = parsed
    identity = _cube_identity_grid(size)
    graded = np.clip(identity * (1.0 - strength) + lut_arr * strength, 0.0, 1.0)
    if skin_prot <= 1e-4:
        title = f"Blended_{lut_path.stem}_{int(round(strength * 100))}pct"
        write_cube_lut(out_path, graded, size, title)
        return out_path, strength, {
            "enabled": False,
            "protection_strength": 0.0,
            "affected_lattice_ratio": 0.0,
            "max_skin_shift_saved": 0.0,
            "max_non_skin_delta": 0.0,
        }

    protected, diag = apply_local_skin_secondary_protection(
        identity,
        graded,
        protection_strength=skin_prot,
        center_angle_deg=center_angle_deg,
        hue_sigma_deg=hue_sigma_deg,
        luma_protect=luma_protect,
        return_diagnostics=True,
    )
    title = f"SkinProtected_{lut_path.stem}_{int(round(strength * 100))}pct_sp{int(round(skin_prot * 100))}"
    write_cube_lut(out_path, protected.astype(np.float32), size, title)
    meta = {
        "enabled": True,
        "method": "local_gaussian_123deg_lut_bake",
        "center_angle_deg": float(center_angle_deg),
        "hue_sigma_deg": float(hue_sigma_deg),
        "protection_strength": round(float(skin_prot), 3),
        "affected_lattice_ratio": diag["affected_ratio"],
        "max_skin_shift_saved": diag["max_skin_shift_saved"],
        "max_non_skin_delta": diag["max_non_skin_delta"],
    }
    return out_path, strength, meta


def _build_vf_for_corr(
    corr: Dict[str, Any],
    lut_path: Optional[Path],
    lut_strength: float = 1.0,
    style_color: Optional[Dict[str, Any]] = None,
    is_broll: bool = False,
    src_pct: Optional[Tuple[float, float, float]] = None,
    targets: Optional[Tuple[float, float, float]] = None,
    black_lift: float = 0.0,
    include_effects: bool = True,
    clip_window: Optional[Tuple[float, float]] = None,
) -> str:
    """拼单分镜调色链：亮度/对比/饱和 → 乘性白平衡 → 三段分色 → 三段曲线 → 片源 → 特效 → BT.709 收口。

    include_effects=False 时不含特效栈：闭环校准要在「特效之前」对齐分位，否则暗角/聚光会把
    输出分布整体压下去，校准就永远追不上目标（源片实测分位本来就取自未加特效的画面）。
    """
    style_color = style_color if style_color is not None else {}
    parts: List[str] = [
        f"eq=brightness={corr['brightness']}:contrast={corr['contrast']}:saturation={corr['saturation']}"
    ]
    wb_filter = _wb_gains_filter(corr)
    if wb_filter:
        parts.append(wb_filter)
    balance = _zone_balance_filter(style_color, corr)
    if balance:
        parts.append(balance)
    tone = _tone_curve_filter(style_color, src_pct, targets, black_lift=black_lift)
    if tone:
        parts.append(tone)

    if float(lut_strength) > 0.01 and lut_path is not None and Path(lut_path).is_file():
        lut_escaped = _escape_lut_filter_path(Path(lut_path))
        parts.append("scale=in_color_matrix=bt709:out_color_matrix=bt709,format=rgb24")
        parts.append(f"lut3d='{lut_escaped}'")

    if include_effects:
        parts.extend(_effect_filters(style_color, is_broll=is_broll, clip_window=clip_window))
    parts.append("scale=in_color_matrix=bt709:out_color_matrix=bt709,format=yuv420p")
    return ",".join(parts)


def _probe_with_vf(path_str: str, vf: str, start_sec: float, dur_sec: float) -> Optional[Tuple[float, float, float]]:
    """把整条链套到一小段素材上量输出分位（闭环校准用，代价很小：fps=2 + 64×114）。"""
    ff = find_bin("ffmpeg")
    src = Path(str(path_str))
    if not src.is_file() or not ff:
        return None
    cmd = [str(ff), "-v", "error"]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    if dur_sec > 0:
        cmd += ["-t", f"{max(0.2, dur_sec):.3f}"]
    cmd += ["-i", str(src), "-vf", f"{vf},fps=2,scale=64:114",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    try:
        raw = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False).stdout
    except Exception:
        return None
    frame_bytes = 64 * 114 * 3
    n = len(raw) // frame_bytes
    if n <= 0:
        return None
    arr = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, 114, 64, 3).astype(np.float32) / 255.0
    luma = 0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]
    return tuple(float(v) for v in np.percentile(luma, [5, 50, 95]))


def calibrate_clip_curve(
    mp: str,
    c_in: float,
    c_dur: float,
    corr: Dict[str, Any],
    style_color: Dict[str, Any],
    blended_lut: Optional[Path],
    eff_strength: float,
    is_broll: bool,
    clip_window: Optional[Tuple[float, float]] = None,
    max_iter: int = 5,
    tol: float = 0.018,
) -> Tuple[str, Optional[List[float]], Optional[List[float]]]:
    """闭环校准：先量前置链后分位，再反复「出片→量输出→回推目标」，直到输出分位贴住源片实测分位。

    返回 (最终 vf, 校准后目标(0–255), 最终残差(0–255))。校准失败（素材无亮度分布）时退回单轮。
    """
    pre_chain = f"eq=brightness={corr['brightness']}:contrast={corr['contrast']}:saturation={corr['saturation']}"
    pre_wb = _wb_gains_filter(corr)
    if pre_wb:
        pre_chain = f"{pre_chain},{pre_wb}"
    pre_balance = _zone_balance_filter(style_color, corr)
    if pre_balance:
        pre_chain = f"{pre_chain},{pre_balance}"
    src_pct = probe_luma_percentiles(mp, c_in, c_dur, pre_vf=pre_chain)
    anchors = (style_color.get("tone_curve") or {}).get("anchors") or []
    base_targets = tuple(float(a.get("measured") or 0.0) / 255.0 for a in anchors) if len(anchors) == 3 else None

    def probe_vf(adj_targets, lift):
        # 校准只看「特效之前」的分布：源片实测分位取自未加暗角/聚光的画面
        return _build_vf_for_corr(corr, blended_lut, lut_strength=eff_strength, style_color=style_color,
                                  is_broll=is_broll, src_pct=src_pct, targets=adj_targets,
                                  black_lift=lift, include_effects=False)

    vf = _build_vf_for_corr(corr, blended_lut, lut_strength=eff_strength, style_color=style_color,
                            is_broll=is_broll, src_pct=src_pct, clip_window=clip_window)
    if src_pct is None or base_targets is None:
        return vf, None, None

    def _clamp_safe_adj(cand: List[float], cur_lift: float) -> List[float]:
        # 防止单镜直方图强拉导致暗部塌缩/太阳化（例如 0.005→0.627 抹平暗中调）
        bounded = [
            _clampf(cand[i], max(cur_lift, float(src_pct[i]) - 0.14), min(0.995, float(src_pct[i]) + 0.14))
            for i in range(3)
        ]
        # 保持最低对比斜率 (>= 0.45x 原区间跨度)，禁止任一明暗段被压成水平直线
        for i in range(2):
            min_gap = 0.45 * max(0.02, float(src_pct[i + 1]) - float(src_pct[i]))
            if bounded[i + 1] < bounded[i] + min_gap:
                bounded[i + 1] = min(0.995, bounded[i] + min_gap)
        return bounded

    adj = _clamp_safe_adj(list(base_targets), 0.0)
    lift = 0.0
    last_got: Optional[Tuple[float, float, float]] = None
    for _ in range(max_iter):
        got = _probe_with_vf(mp, probe_vf(tuple(adj), lift), c_in, c_dur)
        if got is None:
            break
        last_got = got
        err = [base_targets[i] - got[i] for i in range(3)]
        if max(abs(e) for e in err) <= tol:
            break
        prev_adj = list(adj)
        adj = _clamp_safe_adj([adj[i] + err[i] for i in range(3)], lift)
        # 黑位最多微抬 0.08，避免黑场变死灰起雾
        if err[0] > tol and prev_adj[0] >= float(src_pct[0]) + 0.135:
            lift = _clampf(lift + err[0] * 0.25, 0.0, 0.08)
    if last_got is None:
        return vf, None, None
    residual = [round((last_got[i] - base_targets[i]) * 255.0, 1) for i in range(3)]
    vf = _build_vf_for_corr(corr, blended_lut, lut_strength=eff_strength, style_color=style_color,
                            is_broll=is_broll, src_pct=src_pct, targets=tuple(adj),
                            black_lift=lift, clip_window=clip_window)
    return vf, [round(v * 255.0, 1) for v in adj], residual


def _retune_eq_saturation(vf: str, sat: float) -> str:
    """只改 eq 里的饱和度，其余链原样保留（饱和度不改变亮度，曲线标定结果依旧成立）。"""
    return re.sub(
        r"(eq=brightness=[-0-9.]+:contrast=[-0-9.]+:saturation=)[-0-9.]+",
        lambda m: f"{m.group(1)}{float(sat):.3f}",
        vf,
        count=1,
    )


def _skin_in_sector(skin: Optional[Dict[str, float]], margin: float = 0.0) -> bool:
    if not skin:
        return False
    return (
        SKIN_YCBCR_RANGE["cb_min"] + margin <= float(skin["skin_cb"]) <= SKIN_YCBCR_RANGE["cb_max"] - margin
        and SKIN_YCBCR_RANGE["cr_min"] + margin <= float(skin["skin_cr"]) <= SKIN_YCBCR_RANGE["cr_max"] - margin
    )


def _guard_probe_times(c_in: float, c_dur: float) -> List[float]:
    """肤色守门采样点：>=2.0s 长镜头采 5 点覆盖中段位移与峰值，短镜头采 3 点。"""
    d = max(0.1, float(c_dur))
    fracs = (0.15, 0.32, 0.50, 0.68, 0.85) if d >= 2.0 else (0.25, 0.50, 0.75)
    return [round(float(c_in) + frac * d, 2) for frac in fracs]


MIN_GUARD_FACE_AREA = 0.008
MIN_GUARD_SKIN_Y = 52.0
MIN_GUARD_MASK_RATIO = 0.25
MIN_SHOT_SAT_SCALE = 0.88


def _face_area_frac(bb: Optional[Dict[str, Any]]) -> float:
    if not isinstance(bb, dict):
        return 0.0
    try:
        fx = float(bb.get("x", 0.0))
        fy = float(bb.get("y", 0.0))
        fw = float(bb.get("w", 0.0))
        fh = float(bb.get("h", 0.0))
    except (TypeError, ValueError):
        return 0.0
    if max(abs(fx), abs(fy), abs(fw), abs(fh)) > 1.01:
        fw, fh = fw / float(CANVAS_WIDTH), fh / float(CANVAS_HEIGHT)
    return max(0.0, fw) * max(0.0, fh)


def _prominent_guard_faces(faces: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """过滤远景小路人人脸 (<0.8% 画幅面积，与 independent_verifier 同口径)，避免无人机/人群误降饱和。"""
    return [f for f in faces if _face_area_frac(f) >= MIN_GUARD_FACE_AREA]


def _lit_skin_samples(series: List[Tuple[float, Dict[str, float]]]) -> List[Tuple[float, Dict[str, float]]]:
    """只保留亮度与有效肤色占比充足的正面样本，剔除暗影/背影误检。"""
    return [
        (t, s) for t, s in series
        if float(s.get("skin_y") or 0.0) >= MIN_GUARD_SKIN_Y
        and float(s.get("mask_ratio") or 0.0) >= MIN_GUARD_MASK_RATIO
    ]


def _normalize_face_bbox(
    bb: Dict[str, Any],
    frame_w: Optional[float] = None,
    frame_h: Optional[float] = None,
) -> Optional[Dict[str, float]]:
    try:
        fx = float(bb["x"])
        fy = float(bb["y"])
        fw = float(bb["w"])
        fh = float(bb["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if fw <= 0.0 or fh <= 0.0:
        return None
    if max(abs(fx), abs(fy), abs(fw), abs(fh)) > 1.01:
        dw = float(frame_w) if frame_w and float(frame_w) > 0.0 else float(CANVAS_WIDTH)
        dh = float(frame_h) if frame_h and float(frame_h) > 0.0 else float(CANVAS_HEIGHT)
        fx, fy, fw, fh = fx / dw, fy / dh, fw / dw, fh / dh
    return {"x": fx, "y": fy, "w": fw, "h": fh}


def _detect_faces_via_backend(image_paths: List[Path]) -> Tuple[Dict[str, List[Dict[str, Any]]], str]:
    """跨平台人脸检测分发：优先通过 vision_backend（macOS Apple Vision / 非 macOS MediaPipe·YuNet ONNX）。"""
    if not image_paths:
        return {}, "none"

    # 1. 首选 Wave 0 统一跨平台 vision_backend
    try:
        import vision_backend  # type: ignore

        vb_res = vision_backend.detect_faces([str(p) for p in image_paths])
        if isinstance(vb_res, dict) and vb_res.get("ok"):
            backend_name = str(vb_res.get("backend") or "vision_backend")
            frames = vb_res.get("frames")
            if not isinstance(frames, list) or not frames:
                if len(image_paths) == 1 and isinstance(vb_res.get("faces"), list):
                    frames = [{"source": str(image_paths[0]), "faces": vb_res["faces"]}]
                else:
                    frames = []

            by_key: Dict[str, List[Dict[str, Any]]] = {}
            by_idx: Dict[int, List[Dict[str, Any]]] = {}
            for idx, fr in enumerate(frames):
                if not isinstance(fr, dict):
                    continue
                fw = fr.get("width")
                fh = fr.get("height")
                norm_faces: List[Dict[str, Any]] = []
                for f in fr.get("faces") or []:
                    if not isinstance(f, dict):
                        continue
                    bb = _normalize_face_bbox(f.get("bbox") or f, fw, fh)
                    if bb is not None:
                        norm_faces.append({"bbox": bb})
                by_idx[idx] = norm_faces
                src = str(fr.get("source") or "")
                if src:
                    by_key[src] = norm_faces
                    try:
                        by_key[str(Path(src).resolve())] = norm_faces
                    except Exception:
                        pass
                    by_key[Path(src).name] = norm_faces

            mapped: Dict[str, List[Dict[str, Any]]] = {}
            for idx, p in enumerate(image_paths):
                sp = str(p)
                try:
                    rp = str(p.resolve())
                except Exception:
                    rp = sp
                if sp in by_key:
                    mapped[sp] = by_key[sp]
                elif rp in by_key:
                    mapped[sp] = by_key[rp]
                elif p.name in by_key:
                    mapped[sp] = by_key[p.name]
                elif len(frames) == len(image_paths) and idx in by_idx:
                    mapped[sp] = by_idx[idx]
                else:
                    mapped[sp] = []
            return mapped, backend_name
    except Exception:
        pass

    # 2. 兼容兜底：仅当 vision_backend 不可用时尝试旧 vision_inspector（macOS）
    try:
        from vision_inspector import ensure_vision_inspector_bin, inspect_images

        if ensure_vision_inspector_bin() is None:
            return {}, "none"
        inspected = inspect_images(image_paths)
        mapped = {}
        for p in image_paths:
            item = inspected.get(str(p)) or {}
            norm_faces = []
            for f in item.get("faces") or []:
                if not isinstance(f, dict):
                    continue
                bb = _normalize_face_bbox(f.get("bbox") or f)
                if bb is not None:
                    norm_faces.append({"bbox": bb})
            mapped[str(p)] = norm_faces
        return mapped, "apple_vision_legacy"
    except Exception:
        return {}, "none"


def _detect_clip_dynamic_faces(
    clips: List[Dict[str, Any]],
    manifest_by_mp4: Dict[str, Dict[str, Any]],
) -> Dict[str, List[Tuple[float, Dict[str, float]]]]:
    """对 A-roll 或含大面积显著人脸素材按实际切片时间点批量探测跨平台动态人脸框。"""
    import tempfile

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {}

    out: Dict[str, List[Tuple[float, Dict[str, float]]]] = {}
    # 同一条源素材只对其最长代表镜抽动态人脸，避免对同一 A-roll 的 38 个切段串行抽 150+ 帧拖慢 35 秒
    rep_clips_by_mp: Dict[str, Dict[str, Any]] = {}
    clips_by_mp: Dict[str, List[str]] = {}
    for clip in clips:
        clip_id = str(clip.get("clip_id") or "")
        mp = str(clip.get("media_path") or "")
        if not clip_id or not mp:
            continue
        mp_item = manifest_by_mp4.get(mp) or {}
        is_code = (str(clip.get("track_role") or "") == "code_broll") or bool(mp_item.get("source_is_code_scene"))
        if is_code:
            continue
        has_manifest_face = bool(_prominent_guard_faces(parse_manifest_faces(mp_item)))
        if str(clip.get("track_role") or "") != "a_roll" and not has_manifest_face:
            continue
        if not Path(mp).is_file():
            continue
        clips_by_mp.setdefault(mp, []).append(clip_id)
        prev_r = rep_clips_by_mp.get(mp)
        if prev_r is None or float(clip.get("duration_sec", 0.0)) > float(prev_r.get("duration_sec", 0.0)):
            rep_clips_by_mp[mp] = clip

    if not rep_clips_by_mp:
        return {}

    from concurrent.futures import ThreadPoolExecutor

    with tempfile.TemporaryDirectory(prefix="svs_step7_faces_") as td:
        td_path = Path(td)
        extract_jobs: List[Tuple[Path, Path, str, str, float]] = []
        for mp, clip in rep_clips_by_mp.items():
            clip_id = str(clip.get("clip_id") or "")
            c_in = float(clip.get("source_in_sec", 0.0))
            c_dur = float(clip.get("duration_sec", 2.0))
            sample_ts = _guard_probe_times(c_in, c_dur)
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", clip_id)
            for idx, at_sec in enumerate(sample_ts):
                jpg = td_path / f"{safe_id}_{idx}_{len(extract_jobs)}.jpg"
                extract_jobs.append((Path(mp), jpg, mp, clip_id, float(at_sec)))

        def _extract_one(job: Tuple[Path, Path, str, str, float]) -> Optional[Tuple[Path, str, str, float]]:
            mp_p, jpg_p, mp_s, cid_s, at_s = job
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-ss", f"{max(0.0, at_s):.2f}", "-i", str(mp_p),
                    "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "4", "-y", str(jpg_p),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if jpg_p.is_file() and jpg_p.stat().st_size > 0:
                return (jpg_p, mp_s, cid_s, at_s)
            return None

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(extract_jobs)))) as pool:
            done_items = [r for r in pool.map(_extract_one, extract_jobs) if r is not None]

        if not done_items:
            return {}
        inspected_by_path, _backend_used = _detect_faces_via_backend([p for p, _, _, _ in done_items])
        if not inspected_by_path:
            return {}

        mp_faces: Dict[str, List[Tuple[float, Dict[str, float]]]] = {}
        for jpg, mp_s, clip_id, at_sec in done_items:
            faces = inspected_by_path.get(str(jpg)) or []
            best_bb: Optional[Dict[str, float]] = None
            best_area = -1.0
            for f in faces:
                bb = f.get("bbox")
                if not isinstance(bb, dict):
                    continue
                area = max(0.0, float(bb["w"])) * max(0.0, float(bb["h"]))
                if float(bb["w"]) > 0.0 and float(bb["h"]) > 0.0 and area >= MIN_GUARD_FACE_AREA and area > best_area:
                    best_area = area
                    best_bb = {"x": float(bb["x"]), "y": float(bb["y"]), "w": float(bb["w"]), "h": float(bb["h"])}
            if best_bb is not None:
                mp_faces.setdefault(mp_s, []).append((at_sec, best_bb))
        for mp_s, f_series in mp_faces.items():
            for cid_s in clips_by_mp.get(mp_s, []):
                out[cid_s] = f_series
    return out


def _probe_skin_series(
    media_path: Path,
    face_bbox: Optional[Dict[str, float]],
    times: List[float],
    vf: str,
    face_by_time: Optional[List[Tuple[float, Dict[str, float]]]] = None,
) -> List[Tuple[float, Dict[str, float]]]:
    out: List[Tuple[float, Dict[str, float]]] = []
    for at in times:
        fb = (
            min(face_by_time, key=lambda item: abs(item[0] - float(at)))[1]
            if face_by_time
            else face_bbox
        )
        if not fb:
            continue
        s = probe_face_skin_ycbcr(media_path, fb, at_sec=at, extra_vf=vf)
        if s:
            out.append((float(at), s))
    return out


def _skin_excess(skin: Dict[str, float], margin: float = 0.0) -> float:
    """出扇区的「超限量」（0 = 健康），用于挑最差样本。"""
    cb, cr = float(skin["skin_cb"]), float(skin["skin_cr"])
    cb_lo = SKIN_YCBCR_RANGE["cb_min"] + margin
    cb_hi = SKIN_YCBCR_RANGE["cb_max"] - margin
    cr_lo = SKIN_YCBCR_RANGE["cr_min"] + margin
    cr_hi = SKIN_YCBCR_RANGE["cr_max"] - margin
    return max(0.0, cb_lo - cb, cb - cb_hi, cr_lo - cr, cr - cr_hi)


def _all_in_sector(series: List[Tuple[float, Dict[str, float]]], margin: float = 0.0) -> bool:
    return bool(series) and all(_skin_in_sector(s, margin=margin) for _t, s in series)


def _worst_skin(series: List[Tuple[float, Dict[str, float]]]) -> Dict[str, Any]:
    if not series:
        return {}
    t_w, s_w = max(series, key=lambda ts: _skin_excess(ts[1]))
    return {
        "t": round(float(t_w), 2),
        "cb": s_w["skin_cb"],
        "cr": s_w["skin_cr"],
        "y": s_w["skin_y"],
        "mask_ratio": s_w.get("mask_ratio"),
        "excess": round(_skin_excess(s_w), 1),
    }


def run_step7(
    pipeline_dir: Path,
    track: str = "store",
    lut_name: Optional[str] = None,
    style_id: Optional[str] = None,
    lut_strength: Optional[float] = None,
    creative_mode: Optional[str] = None,
) -> Dict[str, Any]:
    edl = read_json(pipeline_dir / "04_edl.json")
    manifest = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").exists() else {"items": []}
    resolved_creative_mode = _resolve_creative_mode(pipeline_dir, creative_mode)

    if not style_id:
        style_id = edl.get("style_id") or load_style_applied(pipeline_dir)
    if not lut_name:
        lut_name = f"{style_id}.cube" if style_id else ("warm_store.cube" if track == "store" else "clean_creator.cube")
    lut_path = resolve_lut_path(lut_name, style_id=style_id)

    style_entry = load_style_spectrum_entry(style_id) if style_id else None
    style_color = _resolve_style_color(style_id)
    configured_strength = float(style_color.get("lut_strength") or 0.0)
    if lut_strength is None:
        if configured_strength > 0.0:
            lut_strength = max(0.0, min(1.0, configured_strength))
        else:
            cfg_str = (style_entry or {}).get("color_and_lut", {}).get("lut_strength")
            if cfg_str is not None:
                lut_strength = max(0.0, min(1.0, float(cfg_str)))
            else:
                lut_strength = 0.60

    blended_out_path = pipeline_dir / "07_blended_lut.cube"
    blended_lut, eff_strength = build_blended_cube_lut(lut_path, lut_strength, blended_out_path)
    last_written_cfg: Tuple[float, float] = (round(eff_strength, 3), 0.0)

    manifest_by_mp4 = {it.get("normalized_mp4"): it for it in manifest.get("items", [])}
    clip_stats_cache: Dict[str, Dict[str, float]] = {}
    clip_skin_cache: Dict[str, Optional[Dict[str, float]]] = {}

    def _get_clip_stats(mp_s: str, s_in: float, s_dur: float) -> Dict[str, float]:
        ck = f"{mp_s}@{s_in:.2f}@{s_dur:.2f}"
        if ck not in clip_stats_cache:
            clip_stats_cache[ck] = probe_clip_color_stats(Path(mp_s), s_in, s_dur)
        return clip_stats_cache[ck]

    def _get_clip_skin(mp_s: str, fb_dict: Dict[str, float], at_s: float) -> Optional[Dict[str, float]]:
        sk = f"{mp_s}@{at_s:.2f}@{float(fb_dict.get('x', 0.0)):.2f},{float(fb_dict.get('y', 0.0)):.2f}"
        if sk not in clip_skin_cache:
            clip_skin_cache[sk] = probe_face_skin_ycbcr(Path(mp_s), fb_dict, at_sec=at_s)
        return clip_skin_cache[sk]

    hero_clip = next((c for c in edl["clips"] if c["track_role"] == "a_roll"), None)
    if not hero_clip:
        hero_clip = next(
            (
                c for c in edl["clips"]
                if c["track_role"] != "code_broll"
                and not (manifest_by_mp4.get(c.get("media_path")) or {}).get("source_is_code_scene")
            ),
            None,
        )

    hero_mp = hero_clip["media_path"] if hero_clip else ""
    hero_in = float(hero_clip.get("source_in_sec", 0.0)) if hero_clip else 0.0
    hero_dur = float(hero_clip.get("duration_sec", 2.0)) if hero_clip else 2.0
    hero_stats = _get_clip_stats(hero_mp, hero_in, hero_dur) if hero_mp else {"yavg": 125.0, "uavg": 128.0, "vavg": 128.0}

    unified_curve = _unified_tone_curve_targets(style_color)
    unified_in = unified_curve[0] if unified_curve else None
    unified_out = unified_curve[1] if unified_curve else None
    unified_out_255 = [round(v * 255.0, 1) for v in unified_out] if unified_out else None

    skin_ycbcr: Optional[Dict[str, float]] = None
    hero_face_bbox: Optional[Dict[str, float]] = None
    hero_at_sec = round(hero_in + min(1.5, hero_dur * 0.5), 2)
    if hero_mp and hero_mp in manifest_by_mp4:
        faces_px = _prominent_guard_faces(parse_manifest_faces(manifest_by_mp4[hero_mp]))
        if faces_px:
            hero_face_bbox = faces_px[0]
            skin_ycbcr = _get_clip_skin(hero_mp, hero_face_bbox, hero_at_sec)

    # 收集含显著清晰人脸（>=0.8%画幅面积 & 亮度>=52）的抽样检验点，先做「全片统一 Look 安全锁」
    face_verify_targets: List[Tuple[Path, Dict[str, float], float, Dict[str, float], bool]] = []
    if hero_mp and hero_face_bbox and skin_ycbcr and float(skin_ycbcr.get("skin_y") or 0.0) >= MIN_GUARD_SKIN_Y:
        face_verify_targets.append((Path(hero_mp), hero_face_bbox, hero_at_sec, hero_stats, True))
    seen_verify_mps = {hero_mp}
    for c_tmp in edl["clips"]:
        mp_t = str(c_tmp.get("media_path") or "")
        if not mp_t or mp_t in seen_verify_mps or mp_t not in manifest_by_mp4:
            continue
        f_list = _prominent_guard_faces(parse_manifest_faces(manifest_by_mp4[mp_t]))
        if not f_list:
            continue
        c_in_t = float(c_tmp.get("source_in_sec", 0.0))
        c_dur_t = float(c_tmp.get("duration_sec", 2.0))
        at_t = round(c_in_t + min(1.5, c_dur_t * 0.5), 2)
        sk_t = _get_clip_skin(mp_t, f_list[0], at_t)
        if not sk_t or float(sk_t.get("skin_y") or 0.0) < MIN_GUARD_SKIN_Y:
            continue
        seen_verify_mps.add(mp_t)
        st_t = _get_clip_stats(mp_t, c_in_t, c_dur_t)
        face_verify_targets.append((Path(mp_t), f_list[0], at_t, st_t, False))
        if len(face_verify_targets) >= 4:
            break

    # 全片统一 Look 安全锁（局部肤色 123° 高斯软遮罩保护优先，避免全局降 LUT 强度导致整片发灰）：
    # 1. 先测满额配置强度的标准混合 LUT；
    # 2. 若肤色出界，优先保持满额 LUT 强度不变，烘焙 123° 肤色扇区高斯软遮罩保护 LUT（0.60 -> 0.80 -> 0.95）；
    # 3. 仅当极端异常素材在最高局部肤色保护后仍越界时，才温和走全局 LUT 退避阶梯兜底。
    skin_post_grade: Optional[Dict[str, float]] = None
    global_sat_scale = 1.0
    initial_eff_strength = float(eff_strength)
    skin_protection_meta: Dict[str, Any] = {
        "enabled": False,
        "method": "local_gaussian_123deg_lut_bake",
        "center_angle_deg": SKIN_TONE_LINE_ANGLE_DEG,
        "hue_sigma_deg": SKIN_TONE_HUE_SIGMA_DEG,
        "protection_strength": 0.0,
        "preserved_full_lut_strength": True,
    }

    def _eval_face_targets(
        cand_lut: Path,
        cand_eff: float,
        gs_try: float,
    ) -> Tuple[bool, float, Optional[Dict[str, float]]]:
        worst_ex = 0.0
        hero_pg_try: Optional[Dict[str, float]] = None
        all_in_sector = True
        for vp, v_fb, v_at, v_st, v_is_hero in face_verify_targets:
            v_skin = skin_ycbcr if v_is_hero else _get_clip_skin(str(vp), v_fb, v_at)
            v_corr = compute_hero_and_shot_correction(
                v_st,
                hero_stats,
                v_is_hero,
                v_skin,
                style_id=style_id,
                creative_mode=resolved_creative_mode,
            )
            v_corr["saturation"] = round(float(v_corr["saturation"]) * gs_try, 3)
            test_vf = _build_vf_for_corr(
                v_corr, cand_lut, lut_strength=cand_eff, style_color=style_color,
                is_broll=False, src_pct=unified_in, targets=unified_out,
            )
            pg = probe_face_skin_ycbcr(vp, v_fb, at_sec=v_at, extra_vf=test_vf)
            if v_is_hero:
                hero_pg_try = pg
            if pg and float(pg.get("skin_y") or 0.0) >= MIN_GUARD_SKIN_Y:
                ex = _skin_excess(pg, margin=0.0)
                worst_ex = max(worst_ex, ex)
                if not _skin_in_sector(pg, margin=0.0):
                    all_in_sector = False
        return all_in_sector, worst_ex, hero_pg_try

    if face_verify_targets and eff_strength > 0.01:
        best_global: Tuple[float, float, float, float, Dict[str, Any], Path, Optional[Dict[str, float]]] = (
            1e9, eff_strength, 1.0, 0.0, dict(skin_protection_meta), blended_lut, None
        )
        solved_global = False

        # 阶段 A：满额标准混合 LUT 直测
        ok_a, ex_a, hero_pg_a = _eval_face_targets(blended_lut, eff_strength, 1.0)
        best_global = (ex_a, eff_strength, 1.0, 0.0, dict(skin_protection_meta), blended_lut, hero_pg_a)
        if ok_a:
            skin_post_grade = hero_pg_a
            solved_global = True

        # 阶段 B：保持满额风格 LUT 强度不变，优先启用 123° 局部肤色高斯保护烘焙
        if not solved_global:
            for sp_try in SKIN_SECONDARY_PROTECTION_STEPS:
                cand_lut, cand_eff, cand_meta = build_skin_protected_cube_lut(
                    lut_path, eff_strength, blended_out_path, skin_protection=sp_try,
                )
                last_written_cfg = (round(cand_eff, 3), round(sp_try, 3))
                ok_b, ex_b, hero_pg_b = _eval_face_targets(cand_lut, cand_eff, 1.0)
                cand_meta["preserved_full_lut_strength"] = True
                if ex_b < best_global[0]:
                    best_global = (ex_b, cand_eff, 1.0, sp_try, cand_meta, cand_lut, hero_pg_b)
                if ok_b:
                    blended_lut, eff_strength, global_sat_scale, skin_post_grade = (
                        cand_lut, cand_eff, 1.0, hero_pg_b
                    )
                    skin_protection_meta = cand_meta
                    solved_global = True
                    break

        # 阶段 C：仅当极端异常素材在局部肤色保护 0.95 后仍越界时，温和走退避阶梯兜底（保留局部肤色保护）
        if not solved_global:
            cand_strengths = _lut_backoff_candidates(eff_strength)
            min_cand = min(cand_strengths) if cand_strengths else LUT_STRENGTH_FLOOR
            sp_fallback = SKIN_SECONDARY_PROTECTION_STEPS[-1]
            for cand_str in cand_strengths:
                if abs(cand_str - eff_strength) < 1e-6:
                    # 满额 + sp_fallback 已在阶段 B 测过 gs_try=1.0；若已是最低档再测轻微饱和步进
                    if cand_str > min_cand + 1e-6:
                        continue
                    sat_steps: Tuple[float, ...] = (0.96, 0.92, 0.88)
                    cand_lut, cand_eff, cand_meta = build_skin_protected_cube_lut(
                        lut_path, cand_str, blended_out_path, skin_protection=sp_fallback,
                    )
                else:
                    cand_lut, cand_eff, cand_meta = build_skin_protected_cube_lut(
                        lut_path, cand_str, blended_out_path, skin_protection=sp_fallback,
                    )
                    sat_steps = (1.0,) if cand_str > min_cand + 1e-6 else (1.0, 0.96, 0.92, 0.88)
                last_written_cfg = (round(cand_eff, 3), round(sp_fallback, 3))
                cand_meta["preserved_full_lut_strength"] = bool(abs(cand_eff - initial_eff_strength) < 1e-6)
                for gs_try in sat_steps:
                    ok_c, ex_c, hero_pg_c = _eval_face_targets(cand_lut, cand_eff, gs_try)
                    if ex_c < best_global[0]:
                        best_global = (ex_c, cand_eff, gs_try, sp_fallback, cand_meta, cand_lut, hero_pg_c)
                    if ok_c:
                        blended_lut, eff_strength, global_sat_scale, skin_post_grade = (
                            cand_lut, cand_eff, gs_try, hero_pg_c
                        )
                        skin_protection_meta = cand_meta
                        solved_global = True
                        break
                if solved_global:
                    break

        if not solved_global and best_global[6] is not None:
            _, best_eff, best_gs, best_sp, best_meta, best_lut, best_hero_pg = best_global
            blended_lut, eff_strength, global_sat_scale, skin_post_grade = (
                best_lut, best_eff, best_gs, best_hero_pg
            )
            skin_protection_meta = best_meta
            target_cfg = (round(best_eff, 3), round(best_sp, 3))
            if target_cfg != last_written_cfg or best_lut != blended_out_path:
                if best_sp > 1e-4:
                    blended_lut, eff_strength, skin_protection_meta = build_skin_protected_cube_lut(
                        lut_path, best_eff, blended_out_path, skin_protection=best_sp,
                    )
                    skin_protection_meta["preserved_full_lut_strength"] = bool(
                        abs(eff_strength - initial_eff_strength) < 1e-6
                    )
                else:
                    blended_lut, eff_strength = build_blended_cube_lut(lut_path, best_eff, blended_out_path)

    # 按源素材（media_path）汇总代表性画面统计：每条源素材最多等距抽 4 段并并发测光，兼顾精度与速度
    clips_by_media: Dict[str, List[Dict[str, Any]]] = {}
    for clip in edl["clips"]:
        mp = str(clip.get("media_path") or "")
        if not mp:
            continue
        is_code = (clip["track_role"] == "code_broll") or bool((manifest_by_mp4.get(mp) or {}).get("source_is_code_scene"))
        if is_code:
            continue
        clips_by_media.setdefault(mp, []).append(clip)

    stat_jobs: List[Tuple[str, float, float]] = []
    for mp_k, c_list in clips_by_media.items():
        if len(c_list) <= 4:
            picked = c_list
        else:
            step_f = (len(c_list) - 1) / 3.0
            picked = [c_list[int(round(k * step_f))] for k in range(4)]
        for cp_s in picked:
            stat_jobs.append((mp_k, float(cp_s.get("source_in_sec", 0.0)), float(cp_s.get("duration_sec", 2.0))))

    media_stats_samples: Dict[str, List[Dict[str, float]]] = {}
    if stat_jobs:
        from concurrent.futures import ThreadPoolExecutor
        def _probe_st(job: Tuple[str, float, float]) -> Tuple[str, Dict[str, float]]:
            return job[0], probe_clip_color_stats(Path(job[0]), job[1], job[2])
        with ThreadPoolExecutor(max_workers=min(4, len(stat_jobs))) as pool:
            for mp_k, st_r in pool.map(_probe_st, stat_jobs):
                media_stats_samples.setdefault(mp_k, []).append(st_r)

    media_anchor_stats: Dict[str, Dict[str, float]] = {}
    for mp_k, st_list in media_stats_samples.items():
        agg: Dict[str, float] = {
            ch: round(float(np.median([s[ch] for s in st_list])), 2)
            for ch in ("yavg", "uavg", "vavg")
        }
        for opt_ch in ("ylow", "yhigh", "ystd"):
            if all(opt_ch in s and s[opt_ch] is not None for s in st_list):
                agg[opt_ch] = round(float(np.median([s[opt_ch] for s in st_list])), 2)
        media_anchor_stats[mp_k] = agg

    dynamic_faces_by_clip = _detect_clip_dynamic_faces(edl["clips"], manifest_by_mp4)
    # 先在素材级别确定是否需要极轻度额外护色因子（>= 0.88，绝不切 tint/curve），同源素材全程共用同一档
    # 每条源素材选取有效切片中最长的一段作代表性肤色采样，避免短切片段偶然抖动影响整条素材
    rep_clip_by_mp: Dict[str, Dict[str, Any]] = {}
    for clip in edl["clips"]:
        mp = str(clip.get("media_path") or "")
        if not mp:
            continue
        is_code = (clip["track_role"] == "code_broll") or bool((manifest_by_mp4.get(mp) or {}).get("source_is_code_scene"))
        if is_code:
            continue
        prev = rep_clip_by_mp.get(mp)
        if prev is None or float(clip.get("duration_sec", 0.0)) > float(prev.get("duration_sec", 0.0)):
            rep_clip_by_mp[mp] = clip

    media_shot_sat_scale: Dict[str, float] = {}
    media_guard_reports: Dict[str, Dict[str, Any]] = {}
    for mp, clip in rep_clip_by_mp.items():
        clip_id_str = str(clip.get("clip_id") or "")
        dyn_faces = dynamic_faces_by_clip.get(clip_id_str) or []
        guard_faces = _prominent_guard_faces(parse_manifest_faces(manifest_by_mp4[mp])) if mp in manifest_by_mp4 else []
        if not (dyn_faces or guard_faces):
            continue
        fallback_face = dyn_faces[0][1] if dyn_faces else guard_faces[0]
        c_in = float(clip.get("source_in_sec", 0.0))
        c_dur = float(clip.get("duration_sec", 2.0))
        is_hero = (mp == hero_mp)
        st = media_anchor_stats[mp]
        shot_skin = skin_ycbcr if is_hero else _get_clip_skin(mp, fallback_face, round(c_in + min(1.5, c_dur * 0.5), 2))
        corr_try = compute_hero_and_shot_correction(
            st,
            hero_stats,
            is_hero,
            shot_skin,
            style_id=style_id,
            creative_mode=resolved_creative_mode,
        )
        corr_try["saturation"] = round(float(corr_try["saturation"]) * global_sat_scale, 3)
        base_vf = _build_vf_for_corr(
            corr_try, blended_lut, lut_strength=eff_strength, style_color=style_color,
            is_broll=False, src_pct=unified_in, targets=unified_out,
        )
        g_times = _guard_probe_times(c_in, c_dur)
        g_raw = _probe_skin_series(Path(mp), fallback_face, g_times, "null", face_by_time=dyn_faces or None)
        g_pre = _probe_skin_series(Path(mp), fallback_face, g_times, base_vf, face_by_time=dyn_faces or None)
        lit_pre = _lit_skin_samples(g_pre)
        if not lit_pre:
            media_shot_sat_scale[mp] = 1.0
            continue
        raw_lit = _lit_skin_samples(g_raw)
        raw_ex = max((_skin_excess(s, margin=0.0) for _, s in raw_lit), default=0.0)
        pre_ex = max((_skin_excess(s, margin=SKIN_GUARD_MARGIN) for _, s in lit_pre), default=0.0)
        # 只在调色后确实出现高浓度肤色外推时才温和回拉饱和度，且严守 MIN_SHOT_SAT_SCALE (0.88) 底线
        has_high_chroma_push = any(
            float(s["skin_cr"]) > SKIN_YCBCR_RANGE["cr_max"] - SKIN_GUARD_MARGIN
            or float(s["skin_cb"]) > SKIN_YCBCR_RANGE["cb_max"] - SKIN_GUARD_MARGIN
            for _, s in lit_pre
        )
        best_s_sc, chosen_series = 1.0, lit_pre
        if pre_ex > 0.0 and has_high_chroma_push and pre_ex >= raw_ex:
            best_ex = pre_ex
            for g_scale in (0.96, 0.92, MIN_SHOT_SAT_SCALE):
                g_sat = round(float(corr_try["saturation"]) * g_scale, 3)
                g_vf = _retune_eq_saturation(base_vf, g_sat)
                g_post = _lit_skin_samples(_probe_skin_series(Path(mp), fallback_face, g_times, g_vf, face_by_time=dyn_faces or None))
                if not g_post:
                    continue
                ex = max((_skin_excess(s, margin=SKIN_GUARD_MARGIN) for _, s in g_post), default=0.0)
                if ex < best_ex:
                    best_ex, best_s_sc, chosen_series = ex, g_scale, g_post
                if _all_in_sector(g_post, margin=SKIN_GUARD_MARGIN):
                    best_s_sc, chosen_series = g_scale, g_post
                    break
        media_shot_sat_scale[mp] = best_s_sc
        media_guard_reports[mp] = {
            "probe_sec": g_times,
            "pre_worst": _worst_skin(lit_pre),
            "post_worst": _worst_skin(chosen_series),
            "samples": [
                {"t": t, "cb": s["skin_cb"], "cr": s["skin_cr"], "y": s["skin_y"], "mask_ratio": s["mask_ratio"]}
                for t, s in chosen_series
            ],
            "saturation_scale": best_s_sc,
            "global_sat_scale": global_sat_scale,
            "tint_scale": 1.0,
            "curve_damp": 1.0,
            "applied": bool(best_s_sc < 1.0 or global_sat_scale < 1.0 or skin_protection_meta.get("enabled")),
            "in_sector_after": _all_in_sector(chosen_series),
            "guard_face_source": "dynamic_vision" if dyn_faces else "manifest_static",
        }

    clip_plans: List[Dict[str, Any]] = []
    non_hero_de_before: List[float] = []
    non_hero_de_after: List[float] = []

    for clip in edl["clips"]:
        mp = clip["media_path"]
        is_code = (clip["track_role"] == "code_broll") or bool((manifest_by_mp4.get(mp) or {}).get("source_is_code_scene"))
        if is_code:
            clip_plans.append({
                "clip_id": clip["clip_id"],
                "track_role": clip["track_role"],
                "apply_color_grade": False,
                "reason": "代码生成UI图表保留原色",
                "vf_filter": None,
            })
            continue

        c_in = float(clip.get("source_in_sec", 0.0))
        c_dur = float(clip.get("duration_sec", 2.0))
        stats = media_anchor_stats.get(mp) or _get_clip_stats(mp, c_in, c_dur)
        is_hero = (mp == hero_mp and abs(c_in - hero_in) < 0.5)

        clip_id_str = str(clip.get("clip_id") or "")
        dyn_faces = dynamic_faces_by_clip.get(clip_id_str) or []
        shot_skin: Optional[Dict[str, float]] = skin_ycbcr if is_hero else None
        if not is_hero:
            clip_faces = _prominent_guard_faces(parse_manifest_faces(manifest_by_mp4[mp])) if mp in manifest_by_mp4 else []
            primary_face = dyn_faces[0][1] if dyn_faces else (clip_faces[0] if clip_faces else None)
            if primary_face is not None:
                c_at = round(c_in + min(1.5, c_dur * 0.5), 2)
                shot_skin = _get_clip_skin(mp, primary_face, c_at)

        corr = compute_hero_and_shot_correction(
            stats,
            hero_stats=hero_stats,
            is_hero=is_hero,
            skin_ycbcr=shot_skin,
            style_id=style_id,
            creative_mode=resolved_creative_mode,
        )
        shot_sat_scale = float(media_shot_sat_scale.get(mp, 1.0))
        corr["saturation"] = round(float(corr["saturation"]) * global_sat_scale * shot_sat_scale, 3)

        de_b = float(corr.get("delta_e2000_before", 0.0))
        de_a = float(corr.get("delta_e2000_after", 0.0))
        if not is_hero:
            non_hero_de_before.append(de_b)
            non_hero_de_after.append(de_a)

        is_broll = str(clip.get("track_role") or "") == "b_roll"
        clip_win = (float(clip.get("timeline_in_sec") or 0.0),
                    float(clip.get("timeline_in_sec") or 0.0) + c_dur)
        vf_str = _build_vf_for_corr(
            corr, blended_lut, lut_strength=eff_strength, style_color=style_color,
            is_broll=is_broll, src_pct=unified_in, targets=unified_out,
            clip_window=clip_win,
        )
        skin_guard_item = media_guard_reports.get(mp)
        skin_guard = dict(skin_guard_item, saturation_applied=corr["saturation"]) if skin_guard_item else None
        cal_targets = unified_out_255
        cal_residual = [0.0, 0.0, 0.0] if unified_out_255 else None
        clip_plans.append({
            "clip_id": clip["clip_id"],
            "track_role": clip["track_role"],
            "is_hero_ref": is_hero,
            "apply_color_grade": True,
            "measured_stats": stats,
            "base_correction": corr,
            "delta_e2000_before": de_b,
            "delta_e2000_after": de_a,
            "grade_strength": {
                "lut": round(float(eff_strength), 2),
                "contrast": corr["contrast"],
                "saturation": corr["saturation"],
            },
            "skin_guard": skin_guard,
            "tone_curve_weight": float((style_color.get("tone_curve") or {}).get("curve_weight") or 0.0),
            "curve_calibration": {
                "targets_255": cal_targets,
                "residual_255": cal_residual,
                "converged": bool(cal_residual and max(abs(v) for v in cal_residual) <= 6.0),
                "method": "全片统一安全胶片曲线（斜率/偏置安全包络，禁止单镜直方图强拉太阳化）",
            } if cal_targets else None,
            "effects_applied": _applied_effects(style_color, is_broll, clip_win),
            "lut_file": str(blended_lut.resolve()) if eff_strength > 0.01 else None,
            "vf_filter": vf_str,
        })

    graded_cnt = sum(1 for c in clip_plans if c["apply_color_grade"])
    mean_de_before = round(float(np.mean(non_hero_de_before)), 2) if non_hero_de_before else 0.0
    mean_de_after = round(float(np.mean(non_hero_de_after)), 2) if non_hero_de_after else 0.0
    max_de_before = round(float(max(non_hero_de_before)), 2) if non_hero_de_before else 0.0
    max_de_after = round(float(max(non_hero_de_after)), 2) if non_hero_de_after else 0.0

    plan = {
        "step": "07_color_grade",
        "creative_mode": resolved_creative_mode,
        "style_id": style_id,
        "lut_name": lut_path.name,
        "source_lut_path": str(lut_path.resolve()),
        "lut_strength": round(eff_strength, 2),
        "lut_strength_configured": round(float(lut_strength), 2),
        "global_sat_scale": round(global_sat_scale, 3),
        "lut_path": str(blended_lut.resolve()),
        "hero_media": hero_mp,
        "hero_stats": hero_stats,
        "skin_tone_measured": skin_ycbcr,
        "skin_tone_post_grade": skin_post_grade,
        "skin_secondary_protection": skin_protection_meta,
        "cross_shot_color_match": {
            "creative_mode": resolved_creative_mode,
            "graded_shot_count": graded_cnt,
            "non_hero_shot_count": len(non_hero_de_before),
            "mean_delta_e2000_before": mean_de_before,
            "mean_delta_e2000_after": mean_de_after,
            "max_delta_e2000_before": max_de_before,
            "max_delta_e2000_after": max_de_after,
            "delta_e2000_improved": bool(non_hero_de_before and mean_de_after <= mean_de_before + 1e-6),
        },
        "color_effects": {
            "config": "assets/style_spectrum/color_effects.json",
            "saturation_scale": style_color.get("saturation_scale"),
            "contrast": style_color.get("contrast"),
            "warmth": style_color.get("warmth"),
            "tone_curve": style_color.get("tone_curve"),
            "zone_tint": style_color.get("zone_tint"),
            "sanitized_zone_tint": _sanitize_zone_tint(style_color.get("zone_tint")),
            "effects_enabled": _effects_enabled(style_color),
            "effects_evidence_cn": (style_color.get("effects") or {}).get("evidence_cn"),
            "basis_cn": style_color.get("basis_cn"),
        },
        "clip_plans": clip_plans,
    }
    write_json(pipeline_dir / "07_color_plan.json", plan)
    effects_cn = "、".join(_effects_enabled(style_color)) or "无"
    skin_prot_tag = (
        f"+ 123°局部肤色保护({skin_protection_meta['protection_strength']:.0%}) "
        if skin_protection_meta.get("enabled")
        else ""
    )
    print(
        f"[step7] 肤色保护调色方案生成完成（{resolved_creative_mode}）：{graded_cnt} 个实拍镜头（Hero锚定 + 强度{eff_strength:.0%}混合 `{lut_path.name}` "
        f"{skin_prot_tag}+ 跨镜ΔE2000 {mean_de_before:.1f}->{mean_de_after:.1f} + 特效：{effects_cn}）-> 07_color_plan.json"
    )
    return plan


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 7: 逐镜三段曲线校色 + 跨镜白平衡 + 局部肤色保护 + 跨平台人脸采样")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--style-id", help="绑定风格谱 ID")
    parser.add_argument("--lut", help="LUT 文件名")
    parser.add_argument("--lut-strength", type=float, default=None, help="手动覆盖片源强度 0.0~1.0（默认取 color_effects.json 的逐套值）")
    parser.add_argument("--creative-mode", choices=["replica", "editorial"], default=None, help="创作模式（默认自动读取 style_spectrum_applied.json）")
    args = parser.parse_args()
    run_step7(
        Path(args.pipeline_dir),
        track=args.track,
        lut_name=args.lut,
        style_id=args.style_id,
        lut_strength=args.lut_strength,
        creative_mode=args.creative_mode,
    )


if __name__ == "__main__":
    main()
