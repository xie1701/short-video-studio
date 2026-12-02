#!/usr/bin/env python3
"""
标准 Camera CST (Color Space Transform) 3D .cube LUT 数学生成器与校验器。

全部 5 套标准相机 Log / HLG -> Rec.709 3D LUT 均基于公开国际标准与厂商白皮书
数学传递函数及 CIE 1931 色度原色矩阵纯数学生成（CC0-1.0 公共领域授权，零外部版权资产）：
1. apple_log_to_rec709.cube : Apple Log Profile (Sept 2023) + BT.2020 -> Rec.709
2. slog3_to_rec709.cube     : Sony S-Log3 + S-Gamut3.Cine -> Rec.709
3. dlog_m_to_rec709.cube    : DJI D-Log M (基于 DJI 公开对数传递族 + 柔和宽色域收敛) -> Rec.709
4. vlog_to_rec709.cube      : Panasonic V-Log + V-Gamut -> Rec.709
5. hlg_to_rec709.cube       : ITU-R BT.2100 HLG (Inverse OETF + System OOTF + BT.2020 + 柔和肩部) -> Rec.709

运行（默认在 short-video-studio/assets/luts/cst/ 写出 5 套 33^3 .cube + manifest.json 并执行自检）：
    python dev_tools/generate_camera_cst_luts.py
    python dev_tools/generate_camera_cst_luts.py --size 17 --out-dir /tmp/cst_preview
    python dev_tools/generate_camera_cst_luts.py --verify-only
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CST_DIR = REPO_ROOT / "short-video-studio" / "assets" / "luts" / "cst"

# ── CIE 1931 xy 原色坐标（白点均为 CIE D65: x=0.3127, y=0.3290）──
D65_XY: Tuple[float, float] = (0.3127, 0.3290)

GAMUT_PRIMARIES_XY: Dict[str, Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]] = {
    # ITU-R BT.709 / sRGB
    "rec709": ((0.6400, 0.3300), (0.3000, 0.6000), (0.1500, 0.0600)),
    # ITU-R BT.2020 (Apple Log / BT.2100 HLG)
    "bt2020": ((0.7080, 0.2920), (0.1700, 0.7970), (0.1310, 0.0460)),
    # Sony S-Gamut3.Cine (Sony Technical Summary for S-Gamut3.Cine/S-Log3)
    "sgamut3_cine": ((0.7660, 0.2750), (0.2250, 0.8000), (0.0890, -0.0870)),
    # DJI D-Gamut (DJI D-Log Whitepaper)
    "dgamut": ((0.7100, 0.3100), (0.2100, 0.8800), (0.0900, -0.0800)),
    # Panasonic V-Gamut (Panasonic VARICAM V-Log/V-Gamut Reference Manual)
    "vgamut": ((0.7300, 0.2800), (0.1650, 0.8400), (0.1000, -0.0300)),
}

# 5 套标准 Camera CST 配置元数据
CST_PROFILES: Dict[str, Dict[str, Any]] = {
    "apple_log": {
        "filename": "apple_log_to_rec709.cube",
        "title": "SVS_AppleLog_BT2020_to_Rec709",
        "input_transfer": "Apple Log Profile (Piecewise Quadratic/Log2, Sept 2023 Whitepaper)",
        "input_gamut": "ITU-R BT.2020 (D65)",
        "output_space": "ITU-R BT.709 (Rec.709 OETF, D65, Smooth Filmic Shoulder)",
        "reference_spec": "Apple Log Profile White Paper (September 2023)",
        "middle_gray_code": 0.4883,
        "black_code": 0.1505,
        "white_point_linear": 12.0,
        "shoulder_knee": 0.30,
        "aliases": ["apple_log", "applelog"],
    },
    "slog3": {
        "filename": "slog3_to_rec709.cube",
        "title": "SVS_SLog3_SGamut3Cine_to_Rec709",
        "input_transfer": "Sony S-Log3 (10-bit CV 95 black / CV 420 18% gray)",
        "input_gamut": "Sony S-Gamut3.Cine (D65)",
        "output_space": "ITU-R BT.709 (Rec.709 OETF, D65, Smooth Filmic Shoulder)",
        "reference_spec": "Sony Technical Summary for S-Gamut3.Cine/S-Log3 and S-Gamut3/S-Log3",
        "middle_gray_code": 0.4106,
        "black_code": 0.0929,
        "white_point_linear": 38.42,
        "shoulder_knee": 0.30,
        "aliases": ["slog3", "slog2", "slog", "s-log3"],
    },
    "dlog_m": {
        "filename": "dlog_m_to_rec709.cube",
        "title": "SVS_DLogM_to_Rec709",
        "input_transfer": "DJI D-Log M (Log10/Linear piecewise, 18% gray ~0.399)",
        "input_gamut": "DJI D-Log M Wide Gamut (50% D-Gamut / 50% Rec.709 D65 convergence)",
        "output_space": "ITU-R BT.709 (Rec.709 OETF, D65, Smooth Filmic Shoulder)",
        "reference_spec": "DJI D-Log / D-Gamut Color Space Specification (D-Log M Rec.709 adaptation)",
        "middle_gray_code": 0.3988,
        "black_code": 0.0929,
        "white_point_linear": 41.9,
        "shoulder_knee": 0.30,
        "aliases": ["dlog_m", "dlog-m", "d_log_m", "dlog"],
    },
    "vlog": {
        "filename": "vlog_to_rec709.cube",
        "title": "SVS_VLog_VGamut_to_Rec709",
        "input_transfer": "Panasonic V-Log (cut=0.181, 18% gray ~0.423)",
        "input_gamut": "Panasonic V-Gamut (D65)",
        "output_space": "ITU-R BT.709 (Rec.709 OETF, D65, Smooth Filmic Shoulder)",
        "reference_spec": "Panasonic VARICAM V-Log/V-Gamut Reference Manual Rev. 1.0",
        "middle_gray_code": 0.4233,
        "black_code": 0.1250,
        "white_point_linear": 46.08,
        "shoulder_knee": 0.30,
        "aliases": ["vlog", "v-log", "v_log"],
    },
    "hlg": {
        "filename": "hlg_to_rec709.cube",
        "title": "SVS_BT2100_HLG_to_Rec709",
        "input_transfer": "ITU-R BT.2100 HLG (Inverse OETF + System Gamma 1.2 OOTF + SDR Roll-off)",
        "input_gamut": "ITU-R BT.2020 (D65)",
        "output_space": "ITU-R BT.709 (Rec.709 OETF, D65, Smooth Highlight Roll-off)",
        "reference_spec": "ITU-R Recommendation BT.2100-2 (Hybrid Log-Gamma)",
        "middle_gray_code": 0.5000,
        "black_code": 0.0000,
        "white_point_linear": 3.60,
        "shoulder_knee": 0.32,
        "aliases": ["hlg", "arib-std-b67"],
    },
}


def _xy_to_XYZ_col(x: float, y: float) -> np.ndarray:
    return np.array([x / y, 1.0, (1.0 - x - y) / y], dtype=np.float64)


def rgb_to_xyz_matrix(
    primaries_xy: Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]],
    white_xy: Tuple[float, float] = D65_XY,
) -> np.ndarray:
    """由 CIE 1931 原色坐标与白点精确推导 3x3 RGB -> XYZ 矩阵。"""
    cols = [_xy_to_XYZ_col(px, py) for px, py in primaries_xy]
    m_prim = np.column_stack(cols)
    w_xyz = _xy_to_XYZ_col(white_xy[0], white_xy[1])
    scales = np.linalg.solve(m_prim, w_xyz)
    return m_prim * scales[np.newaxis, :]


def gamut_to_rec709_matrix(gamut_name: str) -> np.ndarray:
    """推导指定宽色域（同 D65 白点）到 Rec.709 的精确 3x3 转换矩阵（每行和精确等于 1.0）。"""
    m_src = rgb_to_xyz_matrix(GAMUT_PRIMARIES_XY[gamut_name], D65_XY)
    m_709 = rgb_to_xyz_matrix(GAMUT_PRIMARIES_XY["rec709"], D65_XY)
    mat = np.linalg.inv(m_709) @ m_src
    # 消除浮点尾差，保证 D65 白点 [1,1,1] 映射为精确 [1,1,1]
    row_sums = mat.sum(axis=1, keepdims=True)
    return mat / row_sums


# 预计算各标准色域 -> Rec.709 矩阵
MAT_BT2020_TO_709 = gamut_to_rec709_matrix("bt2020")
MAT_SGAMUT3CINE_TO_709 = gamut_to_rec709_matrix("sgamut3_cine")
MAT_DGAMUT_TO_709 = gamut_to_rec709_matrix("dgamut")
# DJI D-Log M 色域介于 Rec.709 与宽 D-Gamut 之间，半程收敛保持生动不过爆且严格保白点中性
MAT_DLOGM_TO_709 = 0.50 * MAT_DGAMUT_TO_709 + 0.50 * np.eye(3, dtype=np.float64)
MAT_VGAMUT_TO_709 = gamut_to_rec709_matrix("vgamut")


# ── 各相机公开白皮书逆传递函数（Encoded [0,1] -> Scene-Referred Linear）──

def apple_log_to_linear(code: np.ndarray) -> np.ndarray:
    """Apple Log Profile 逆传递函数（Apple Log Profile White Paper, Sept 2023）。"""
    x = np.asarray(code, dtype=np.float64)
    r0 = -0.05641088
    rt = 0.01
    c = 47.28711236
    beta = 0.00964052
    gamma = 0.08550479
    delta = 0.69336945
    pt = c * ((rt - r0) ** 2)  # ~0.20855259

    lin_low = np.sqrt(np.maximum(0.0, x) / c) + r0
    lin_high = np.power(2.0, (x - delta) / gamma) - beta
    return np.where(x >= pt, lin_high, lin_low)


def slog3_to_linear(code: np.ndarray) -> np.ndarray:
    """Sony S-Log3 逆传递函数（Sony Technical Summary for S-Log3）。"""
    x = np.asarray(code, dtype=np.float64)
    cv = x * 1023.0
    cut_cv = 171.2102946929
    lin_low = ((cv - 95.0) / (cut_cv - 95.0)) * 0.01125000
    lin_high = np.power(10.0, (cv - 420.0) / 261.5) * (0.18 + 0.01) - 0.01
    return np.where(cv >= cut_cv, lin_high, lin_low)


def dlog_m_to_linear(code: np.ndarray) -> np.ndarray:
    """DJI D-Log / D-Log M 逆传递函数（DJI D-Log Whitepaper 公开对数族）。"""
    x = np.asarray(code, dtype=np.float64)
    cut = 0.14
    lin_low = (x - 0.0929) / 6.025
    lin_high = (np.power(10.0, (x - 0.584555) / 0.256663) - 0.0108) / 0.9892
    return np.where(x > cut, lin_high, lin_low)


def vlog_to_linear(code: np.ndarray) -> np.ndarray:
    """Panasonic V-Log 逆传递函数（Panasonic VARICAM V-Log/V-Gamut Reference Manual）。"""
    x = np.asarray(code, dtype=np.float64)
    cut2 = 0.181
    lin_low = (x - 0.125) / 5.6
    lin_high = np.power(10.0, (x - 0.598206) / 0.241514) - 0.00873
    return np.where(x >= cut2, lin_high, lin_low)


def hlg_to_display_linear_bt2020(rgb_code: np.ndarray) -> np.ndarray:
    """ITU-R BT.2100 HLG Inverse OETF + System Gamma 1.2 OOTF -> SDR 相对线性光（BT.2020）。"""
    x = np.clip(np.asarray(rgb_code, dtype=np.float64), 0.0, 1.0)
    a = 0.17883277
    b = 1.0 - 4.0 * a
    c = 0.5 - a * math.log(4.0 * a)

    lin_low = (x * x) / 3.0
    lin_high = (np.exp((x - c) / a) + b) / 12.0
    scene_lin = np.where(x <= 0.5, lin_low, lin_high)

    # BT.2100 HLG OOTF (1000 nit reference gamma=1.2)
    # 沿用 BT.2020 亮度权重 Y_S = 0.2627R + 0.6780G + 0.0593B
    ys = 0.2627 * scene_lin[..., 0] + 0.6780 * scene_lin[..., 1] + 0.0593 * scene_lin[..., 2]
    gamma_ootf = 1.2
    gain = np.where(ys > 1e-12, np.power(np.maximum(ys, 1e-12), gamma_ootf - 1.0), 0.0)
    disp_lin = scene_lin * gain[..., np.newaxis]

    # 3.6x SDR 曝光锚定：使 HLG 50% (0.50) 中灰精准落回 ~18% 线性，高光交由柔和肩部 Roll-off
    return disp_lin * 3.60


# ── 色域安全软压缩 + 平滑肩部 Roll-off + BT.709 OETF ──

def _soft_gamut_compress_rec709(rgb_lin: np.ndarray) -> np.ndarray:
    """对广色域转 Rec.709 产生的轻微负分量做亮度保持色度收敛，避免硬裁切色块；中性灰恒等不变。"""
    y = 0.2126 * rgb_lin[..., 0] + 0.7152 * rgb_lin[..., 1] + 0.0722 * rgb_lin[..., 2]
    y_pos = np.maximum(y, 0.0)
    min_c = np.min(rgb_lin, axis=-1)
    need = (min_c < 0.0) & (y_pos > 1e-9)
    denom = np.maximum(y_pos - min_c, 1e-9)
    # 最小混合比例 t 使压缩后 min(rgb') == 0 且保持亮度 Y 不变
    t = np.where(need, np.clip((-min_c) / denom, 0.0, 1.0), 0.0)
    y_exp = y_pos[..., np.newaxis]
    compressed = rgb_lin * (1.0 - t[..., np.newaxis]) + y_exp * t[..., np.newaxis]
    return np.maximum(compressed, 0.0)


def _smooth_filmic_shoulder(
    rgb_lin: np.ndarray,
    knee: float = 0.30,
    white_point: float = 12.0,
    highlight_desat: float = 0.20,
) -> np.ndarray:
    """保持 18% 中灰精确线性 + 高光平滑肩部 Roll-off（严格单调、白点平滑收敛至 1.0）。"""
    x = np.maximum(np.asarray(rgb_lin, dtype=np.float64), 0.0)
    k = float(knee)
    s = 1.0 - k
    u_max = max(1.0, float(white_point) - k)
    wp_scale = 1.0 + (s / u_max)

    def _curve(val: np.ndarray) -> np.ndarray:
        u = np.maximum(val - k, 0.0)
        hi = k + s * (u * wp_scale) / (u + s)
        return np.where(val > k, np.minimum(hi, 1.0), val)

    # 先对高光做温和趋白去饱和（中性灰上 R=G=B=Y 恒等零偏移），再逐通道平滑肩部压缩
    y = 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]
    y_mapped = _curve(y)
    hi_t = np.clip((y_mapped - k) / max(1e-6, 1.0 - k), 0.0, 1.0)
    desat = float(highlight_desat) * (hi_t * hi_t)
    x_desat = x * (1.0 - desat[..., np.newaxis]) + y[..., np.newaxis] * desat[..., np.newaxis]
    return np.clip(_curve(x_desat), 0.0, 1.0)


def linear_to_bt709_oetf(rgb_lin: np.ndarray) -> np.ndarray:
    """ITU-R BT.709 标准光电传递函数（OETF）。"""
    x = np.clip(np.asarray(rgb_lin, dtype=np.float64), 0.0, 1.0)
    return np.where(x < 0.018, 4.5 * x, 1.099 * np.power(np.maximum(x, 0.018), 0.45) - 0.099)


def canonicalize_cst_profile(profile: str) -> str:
    """将各类相机 Log 别名规范化为 5 套标准键名之一；无法识别时抛 ValueError。"""
    key = str(profile or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in CST_PROFILES:
        return key
    for canon, cfg in CST_PROFILES.items():
        if key in [a.replace("-", "_") for a in cfg.get("aliases", [])]:
            return canon
    raise ValueError(f"不支持的 Camera CST profile: {profile!r}（支持：{', '.join(CST_PROFILES)}）")


def transform_rgb_array(profile: str, rgb_01: np.ndarray) -> np.ndarray:
    """对任意形状 (..., 3) 的 [0,1] 归一化 RGB 数组执行标准 Camera CST -> Rec.709 变换。"""
    canon = canonicalize_cst_profile(profile)
    cfg = CST_PROFILES[canon]
    arr = np.clip(np.asarray(rgb_01, dtype=np.float64), 0.0, 1.0)

    if canon == "apple_log":
        lin_src = np.maximum(apple_log_to_linear(arr), 0.0)
        lin_709 = np.einsum("...j,ij->...i", lin_src, MAT_BT2020_TO_709)
    elif canon == "slog3":
        lin_src = np.maximum(slog3_to_linear(arr), 0.0)
        lin_709 = np.einsum("...j,ij->...i", lin_src, MAT_SGAMUT3CINE_TO_709)
    elif canon == "dlog_m":
        lin_src = np.maximum(dlog_m_to_linear(arr), 0.0)
        lin_709 = np.einsum("...j,ij->...i", lin_src, MAT_DLOGM_TO_709)
    elif canon == "vlog":
        lin_src = np.maximum(vlog_to_linear(arr), 0.0)
        lin_709 = np.einsum("...j,ij->...i", lin_src, MAT_VGAMUT_TO_709)
    elif canon == "hlg":
        lin_src = np.maximum(hlg_to_display_linear_bt2020(arr), 0.0)
        lin_709 = np.einsum("...j,ij->...i", lin_src, MAT_BT2020_TO_709)
    else:  # pragma: no cover
        raise ValueError(f"未知 CST profile: {canon}")

    lin_709 = _soft_gamut_compress_rec709(lin_709)
    mapped = _smooth_filmic_shoulder(
        lin_709,
        knee=float(cfg["shoulder_knee"]),
        white_point=float(cfg["white_point_linear"]),
        highlight_desat=0.20,
    )
    out = linear_to_bt709_oetf(mapped)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def build_cst_lut_array(profile: str, size: int = 33) -> np.ndarray:
    """按 Adobe .cube 标准索引顺序（R 最快、G 次之、B 最慢）构建 (size^3, 3) float32 3D LUT。"""
    n = int(size)
    if n < 2 or n > 65:
        raise ValueError(f"LUT_3D_SIZE 必须在 [2, 65] 之间，收到 {n}")
    grid = np.linspace(0.0, 1.0, n, dtype=np.float64)
    bb, gg, rr = np.meshgrid(grid, grid, grid, indexing="ij")
    identity = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)
    return transform_rgb_array(profile, identity)


def write_cube_file(out_path: Path, lut_arr: np.ndarray, size: int, title: str, comments: Optional[List[str]] = None) -> Path:
    """写出标准 Adobe .cube 3D LUT 文件。"""
    arr = np.clip(np.asarray(lut_arr, dtype=np.float32).reshape(-1, 3), 0.0, 1.0)
    if arr.shape[0] != int(size) ** 3:
        raise ValueError(f"LUT 条目数 {arr.shape[0]} != {int(size)}^3")
    lines: List[str] = [
        f"# {c}" for c in (comments or [
            "Generated mathematically by dev_tools/generate_camera_cst_luts.py",
            "License: CC0-1.0 (Public Domain, zero third-party copyright assets)",
        ])
    ]
    lines.extend([
        f'TITLE "{title}"',
        f"LUT_3D_SIZE {int(size)}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ])
    lines.extend(f"{r:.6f} {g:.6f} {b:.6f}" for r, g, b in arr)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def parse_cube_file(cube_path: Path) -> Tuple[np.ndarray, int, str]:
    """解析 .cube 文件，返回 (lut_arr[N^3, 3], size, title)。"""
    size = 0
    title = ""
    rows: List[List[float]] = []
    for raw in cube_path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("TITLE"):
            title = s.split(None, 1)[1].strip().strip('"') if len(s.split(None, 1)) > 1 else ""
            continue
        if s.startswith("LUT_3D_SIZE"):
            size = int(s.split()[1])
            continue
        if s.startswith(("DOMAIN_MIN", "DOMAIN_MAX")):
            continue
        parts = s.split()
        if len(parts) == 3:
            rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
    arr = np.asarray(rows, dtype=np.float32)
    if size <= 0 or arr.shape != (size ** 3, 3):
        raise ValueError(f".cube 文件结构非法: {cube_path} (size={size}, rows={arr.shape})")
    return arr, size, title


def validate_cst_lut_array(profile: str, lut_arr: np.ndarray, size: int) -> Dict[str, Any]:
    """对生成或读取的 Camera CST 3D LUT 执行单调性、灰阶中性、黑/中灰/白点数学自检。"""
    canon = canonicalize_cst_profile(profile)
    cfg = CST_PROFILES[canon]
    arr = np.asarray(lut_arr, dtype=np.float64)
    n = int(size)
    issues: List[str] = []

    if arr.shape != (n ** 3, 3):
        return {"ok": False, "profile": canon, "issues": [f"shape mismatch: {arr.shape} != ({n**3}, 3)"]}
    if not np.all(np.isfinite(arr)):
        issues.append("包含 NaN 或 Inf")
    if float(arr.min()) < -1e-6 or float(arr.max()) > 1.0 + 1e-6:
        issues.append(f"值域越界: [{arr.min():.6f}, {arr.max():.6f}]")

    cube = arr.reshape((n, n, n, 3))  # axes: (b, g, r, ch)
    idx = np.arange(n)
    gray_diag = cube[idx, idx, idx, :]  # (n, 3)

    # 1. 灰阶对角线单调不减，且有效区间严格递增
    diffs = np.diff(gray_diag, axis=0)
    min_step = float(diffs.min())
    if min_step < -1e-5:
        issues.append(f"灰阶非单调: min_step={min_step:.6f}")
    pos_steps = int(np.sum(diffs.mean(axis=1) > 1e-4))
    if pos_steps < max(2, n // 2):
        issues.append(f"有效递增台阶不足: {pos_steps}/{n - 1}")

    # 2. 灰阶中性检验（R==G==B 零偏色）
    max_neutral_err = float(
        max(
            np.max(np.abs(gray_diag[:, 0] - gray_diag[:, 1])),
            np.max(np.abs(gray_diag[:, 1] - gray_diag[:, 2])),
            np.max(np.abs(gray_diag[:, 0] - gray_diag[:, 2])),
        )
    )
    if max_neutral_err > 1e-4:
        issues.append(f"灰阶偏色超限: max_channel_diff={max_neutral_err:.6f}")

    # 3. 黑点、18% 中灰锚点、白点检验
    black_out = float(gray_diag[0].mean())
    white_out = float(gray_diag[-1].mean())
    if black_out > 0.02:
        issues.append(f"黑点过高: {black_out:.4f}")
    if white_out < 0.98:
        issues.append(f"白点不足: {white_out:.4f}")

    mg_code = float(cfg["middle_gray_code"])
    mg_probe = transform_rgb_array(canon, np.array([[mg_code, mg_code, mg_code]], dtype=np.float64))[0]
    mg_out = float(mg_probe.mean())
    if not (0.35 <= mg_out <= 0.52):
        issues.append(f"18% 中灰映射异常: code={mg_code:.4f} -> {mg_out:.4f} (期望 0.35~0.52)")

    return {
        "ok": len(issues) == 0,
        "profile": canon,
        "size": n,
        "min_gray_step": round(min_step, 6),
        "positive_gray_steps": pos_steps,
        "max_neutral_chroma_err": round(max_neutral_err, 7),
        "black_out": round(black_out, 5),
        "middle_gray_in": round(mg_code, 4),
        "middle_gray_out": round(mg_out, 5),
        "white_out": round(white_out, 5),
        "issues": issues,
    }


def build_manifest_payload(
    size: int = 33,
    checks_by_profile: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """构建 short-video-studio/assets/luts/cst/manifest.json 标准清单。"""
    checks = checks_by_profile or {}
    profiles_out: Dict[str, Any] = {}
    for key, cfg in CST_PROFILES.items():
        node: Dict[str, Any] = {
            "filename": cfg["filename"],
            "title": cfg["title"],
            "input_transfer": cfg["input_transfer"],
            "input_gamut": cfg["input_gamut"],
            "output_space": cfg["output_space"],
            "reference_spec": cfg["reference_spec"],
            "middle_gray_code": cfg["middle_gray_code"],
            "black_code": cfg["black_code"],
            "white_point_linear": cfg["white_point_linear"],
            "shoulder_knee": cfg["shoulder_knee"],
            "aliases": list(cfg["aliases"]),
            "license": "CC0-1.0",
        }
        if key in checks:
            c = checks[key]
            node["verification"] = {
                "passed": bool(c.get("ok")),
                "size": int(c.get("size", size)),
                "middle_gray_out": c.get("middle_gray_out"),
                "white_out": c.get("white_out"),
                "max_neutral_chroma_err": c.get("max_neutral_chroma_err"),
            }
        profiles_out[key] = node

    return {
        "schema_version": "1.0",
        "license": "CC0-1.0",
        "license_declaration": (
            "本目录下全部 5 套 Camera CST .cube LUT 均由 dev_tools/generate_camera_cst_luts.py "
            "依据公开国际标准与厂商白皮书数学传递函数及 CIE 1931 色度矩阵自研数学生成，"
            "按 CC0-1.0 公共领域授权发布，不含任何第三方专有版权 LUT 资产。"
        ),
        "generator": "dev_tools/generate_camera_cst_luts.py",
        "default_lut_size": int(size),
        "validation_criteria": {
            "gray_diagonal_monotonic": "diff >= -1e-5 且有效递增台阶 >= size // 2",
            "neutral_axis_chroma_error_max": 0.0001,
            "black_point_max": 0.02,
            "middle_gray_rec709_range": [0.35, 0.52],
            "white_point_min": 0.98,
        },
        "profiles": profiles_out,
    }


def generate_cst_lut(
    profile: str,
    out_dir: Optional[Path] = None,
    size: int = 33,
    overwrite: bool = True,
) -> Dict[str, Any]:
    """生成并校验单套标准 Camera CST .cube 文件。"""
    canon = canonicalize_cst_profile(profile)
    cfg = CST_PROFILES[canon]
    target_dir = Path(out_dir) if out_dir is not None else DEFAULT_CST_DIR
    out_path = target_dir / cfg["filename"]

    if out_path.is_file() and out_path.stat().st_size > 0 and not overwrite:
        arr, got_size, _ = parse_cube_file(out_path)
        check = validate_cst_lut_array(canon, arr, got_size)
        return {"path": str(out_path), "generated": False, **check}

    arr = build_cst_lut_array(canon, size=size)
    check = validate_cst_lut_array(canon, arr, size=size)
    if not check["ok"]:
        raise RuntimeError(f"Camera CST LUT 自检未通过 ({canon}): {check['issues']}")

    comments = [
        f"Profile: {canon} -> Rec.709 (LUT_3D_SIZE {int(size)})",
        f"Transfer: {cfg['input_transfer']}",
        f"Gamut: {cfg['input_gamut']} -> {cfg['output_space']}",
        f"Reference: {cfg['reference_spec']}",
        "Generator: dev_tools/generate_camera_cst_luts.py (CC0-1.0 mathematical synthesis)",
    ]
    write_cube_file(out_path, arr, size=size, title=cfg["title"], comments=comments)
    return {"path": str(out_path), "generated": True, **check}


def ensure_cst_lut(
    profile: str,
    cst_dir: Optional[Path] = None,
    size: int = 33,
) -> Path:
    """若目标 .cube 已存在且有效则直读返回，否则按需数学生成后返回路径。"""
    canon = canonicalize_cst_profile(profile)
    target_dir = Path(cst_dir) if cst_dir is not None else DEFAULT_CST_DIR
    out_path = target_dir / CST_PROFILES[canon]["filename"]
    if out_path.is_file() and out_path.stat().st_size > 128:
        return out_path
    generate_cst_lut(canon, out_dir=target_dir, size=size, overwrite=False)
    return out_path


def generate_all_cst_luts(
    out_dir: Optional[Path] = None,
    size: int = 33,
    write_manifest: bool = True,
    overwrite: bool = True,
) -> Dict[str, Any]:
    """一键生成全部 5 套标准 Camera CST .cube 并校验落盘 manifest.json。"""
    target_dir = Path(out_dir) if out_dir is not None else DEFAULT_CST_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    results: Dict[str, Dict[str, Any]] = {}
    for canon in CST_PROFILES:
        results[canon] = generate_cst_lut(canon, out_dir=target_dir, size=size, overwrite=overwrite)
    manifest_path = target_dir / "manifest.json"
    if write_manifest:
        payload = build_manifest_payload(size=size, checks_by_profile=results)
        manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    all_ok = all(bool(r.get("ok")) for r in results.values())
    return {
        "ok": all_ok,
        "out_dir": str(target_dir),
        "size": int(size),
        "manifest_path": str(manifest_path) if write_manifest else None,
        "profiles": results,
    }


def verify_cst_dir(cst_dir: Optional[Path] = None) -> Dict[str, Any]:
    """校验指定目录下 5 套 .cube 文件及 manifest.json 的完整性与数学正确性。"""
    target_dir = Path(cst_dir) if cst_dir is not None else DEFAULT_CST_DIR
    results: Dict[str, Dict[str, Any]] = {}
    issues: List[str] = []
    for canon, cfg in CST_PROFILES.items():
        p = target_dir / cfg["filename"]
        if not p.is_file():
            results[canon] = {"ok": False, "profile": canon, "issues": [f"缺少文件: {p.name}"]}
            issues.append(f"{canon}: 缺少 {p.name}")
            continue
        try:
            arr, sz, _ = parse_cube_file(p)
            chk = validate_cst_lut_array(canon, arr, sz)
            results[canon] = chk
            if not chk["ok"]:
                issues.extend(f"{canon}: {msg}" for msg in chk["issues"])
        except Exception as exc:
            results[canon] = {"ok": False, "profile": canon, "issues": [str(exc)]}
            issues.append(f"{canon}: {exc}")
    manifest_p = target_dir / "manifest.json"
    if not manifest_p.is_file():
        issues.append("缺少 manifest.json")
    return {"ok": len(issues) == 0, "cst_dir": str(target_dir), "issues": issues, "profiles": results}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成并校验 5 套标准 Camera CST 3D .cube LUT（Apple Log / S-Log3 / D-Log M / V-Log / HLG -> Rec.709）"
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_CST_DIR, help="输出目录（默认 short-video-studio/assets/luts/cst）")
    parser.add_argument("--size", type=int, default=33, choices=[9, 17, 33], help="3D LUT 网格尺寸（默认 33，高光滑梯度）")
    parser.add_argument("--profile", default="all", help="生成单套（apple_log/slog3/dlog_m/vlog/hlg）或 all（默认）")
    parser.add_argument("--verify-only", action="store_true", help="仅校验现有 .cube 与 manifest.json，不写出文件")
    args = parser.parse_args(argv)

    if args.verify_only:
        rep = verify_cst_dir(args.out_dir)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] else 1

    if args.profile == "all":
        rep = generate_all_cst_luts(out_dir=args.out_dir, size=args.size, write_manifest=True)
    else:
        rep = generate_cst_lut(args.profile, out_dir=args.out_dir, size=args.size, overwrite=True)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
