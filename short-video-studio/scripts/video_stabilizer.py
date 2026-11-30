#!/usr/bin/env python3
"""
[温和 B-roll 平移轨迹稳像引擎]

面向手持空镜（b_roll）切片的按需稳像：
1. 先按运动曲线（或现场抽帧测算）判断区间是否已丝滑（mean_acc < 0.65 且 max_acc < 1.8），丝滑直接跳过零重编码；
2. 需要稳像时在目标裁切视场内以 30fps 2D FFT 相位相关追踪帧间平移，累加为平滑轨迹并线性去趋势后经
   `scipy.ndimage.gaussian_filter1d(sigma=10)` 滤除高频手持抖动（保留有意推拉/匀速运镜）；
3. 补偿偏移严格钳位在 ±max_crop_ratio（默认 4.5%，配合 ~1.095x 居中放大底布），数学保证零黑边、无果冻畸变；
4. 通过 ffmpeg sendcmd + exact crop 输出 1080x1920 30fps BT.709 中间片段并支持指纹缓存复用。
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.ndimage import gaussian_filter1d

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    BT709_FFMPEG_ARGS,
    BT709_VF_SUFFIX,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    IMAGE_EXTS,
    compute_bt709_luma,
    compute_crop_transform,
    fast_media_fingerprint,
    ffprobe_media,
    find_bin,
    media_duration_sec,
    parse_video_stream_geometry,
    read_json,
    run_cmd,
    write_json,
)
from inventory_media import compute_motion_profile, estimate_phase_shift

SMOOTH_MEAN_ACC_MAX = 0.65
SMOOTH_MAX_ACC_MAX = 1.8
STAB_GAUSSIAN_SIGMA = 10.0
TRACK_WIDTH = 270
TRACK_HEIGHT = 480


def _segment_motion_stats(
    src_mp4: Path,
    src_in: float,
    dur_sec: float,
    motion_profile: Optional[Dict[str, Any]],
) -> Tuple[float, float]:
    """从已有运动曲线切片或现场采样获取切片区间的 (mean_acc, max_acc)。"""
    if isinstance(motion_profile, dict):
        acc_list = motion_profile.get("acc")
        fps = float(motion_profile.get("fps") or 0.0)
        if isinstance(acc_list, list) and fps > 0.0 and len(acc_list) >= 2:
            i0 = max(1, int(math.floor(src_in * fps)))
            i1 = min(len(acc_list), int(math.ceil((src_in + dur_sec) * fps)) + 1)
            # 当切片起点 > 0 时跳过跨左边界过渡帧，起点为 0 时从第 2 帧二阶加速度起算（与 compute_motion_profile 一致）
            if src_in <= 1e-3:
                inner_0 = 2 if i1 > 2 else 1
            else:
                inner_0 = i0 + 2 if (i1 - i0) >= 5 else (i0 + 1 if (i1 - i0) >= 3 else i0)
            seg_acc = [float(x) for x in acc_list[inner_0:i1]]
            if len(seg_acc) >= 3:
                return float(np.mean(seg_acc)), float(np.max(seg_acc))

    seg_prof = compute_motion_profile(
        str(src_mp4),
        sample_fps=6.0,
        max_scan_sec=max(0.5, dur_sec),
        start_sec=max(0.0, src_in),
    )
    return float(seg_prof.get("mean_acc") or 0.0), float(seg_prof.get("max_acc") or 0.0)


def _smooth_trajectory_1d(pos: np.ndarray, sigma: float = STAB_GAUSSIAN_SIGMA) -> np.ndarray:
    """线性去趋势后做高斯低通滤波：保留匀速摇移运镜，只剥离高频手持抖动。"""
    n = len(pos)
    if n <= 3:
        return pos.copy()
    t_norm = np.linspace(0.0, 1.0, n, dtype=np.float64)
    slope, intercept = np.polyfit(t_norm, pos, 1)
    trend = slope * t_norm + intercept
    residual = pos - trend
    smoothed_res = gaussian_filter1d(residual, sigma=sigma, mode="nearest")
    return trend + smoothed_res


def _soft_clamp_offsets(vals: np.ndarray, limit: float) -> np.ndarray:
    """在 ±0.85*limit 内精确 1:1 补偿，超出后平缓饱和至 ±limit，避免硬截断顿挫且零黑边。"""
    if limit <= 0.0:
        return np.zeros_like(vals)
    knee = 0.85 * limit
    headroom = max(1e-6, limit - knee)
    abs_v = np.abs(vals)
    over = abs_v > knee
    out = vals.copy()
    if np.any(over):
        out[over] = np.sign(vals[over]) * (
            knee + headroom * np.tanh((abs_v[over] - knee) / headroom)
        )
    return np.clip(out, -limit, limit)


def _track_frame_displacements(
    ffmpeg: str,
    src_mp4: Path,
    src_in: float,
    dur_sec: float,
    sw: int,
    sh: int,
    fps: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """在 9:16 目标视场 (270x480) 内逐帧相位相关追踪内容累积位移 (px, py)。"""
    tx_t = compute_crop_transform(sw, sh, TRACK_WIDTH, TRACK_HEIGHT, 0.5, 0.5)
    vf_track = (
        f"fps={fps},setpts=PTS-STARTPTS,"
        f"scale={tx_t['scaled_w']}:{tx_t['scaled_h']}:flags=area,"
        f"crop={TRACK_WIDTH}:{TRACK_HEIGHT}:{tx_t['crop_x']}:{tx_t['crop_y']}"
    )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-ss", f"{src_in:.4f}",
        "-t", f"{dur_sec:.4f}",
        "-i", str(src_mp4),
        "-vf", vf_track,
        "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None

    frame_bytes = TRACK_WIDTH * TRACK_HEIGHT * 3
    hanning_win = np.outer(np.hanning(TRACK_HEIGHT), np.hanning(TRACK_WIDTH)).astype(np.float32)
    step_dx: List[float] = [0.0]
    step_dy: List[float] = [0.0]
    prev_gray: Optional[np.ndarray] = None
    prev_std = 0.0
    prev_mean = 0.0
    max_step_px = TRACK_WIDTH * 0.10
    try:
        while True:
            raw = proc.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            arr = np.frombuffer(raw, dtype=np.uint8).reshape((TRACK_HEIGHT, TRACK_WIDTH, 3))
            gray = compute_bt709_luma(arr.astype(np.float32))
            cur_std = float(np.std(gray))
            cur_mean = float(np.mean(gray))
            if prev_gray is not None:
                dx, dy, skip = estimate_phase_shift(prev_gray, gray, win=hanning_win)
                min_std = min(prev_std, cur_std)
                min_mean = min(prev_mean, cur_mean)
                tex_conf = min(1.0, max(0.0, (min_std - 2.5) / 10.0))
                luma_conf = min(1.0, max(0.0, (min_mean - 14.0) / 20.0))
                conf = tex_conf * luma_conf
                if skip or conf <= 0.05:
                    step_dx.append(0.0)
                    step_dy.append(0.0)
                else:
                    # estimate_phase_shift 返回摄像头反向/负内容位移：物体右移 +s 时 dx = -s，故内容增量 = -dx
                    cx = -float(dx) * conf
                    cy = -float(dy) * conf
                    mag = math.hypot(cx, cy)
                    if mag > max_step_px:
                        scale = max_step_px / mag
                        cx *= scale
                        cy *= scale
                    step_dx.append(cx)
                    step_dy.append(cy)
            prev_gray = gray
            prev_std = cur_std
            prev_mean = cur_mean
    finally:
        proc.stdout.close()
        proc.wait()

    return np.cumsum(np.asarray(step_dx, dtype=np.float64)), np.cumsum(np.asarray(step_dy, dtype=np.float64))


def _escape_ffmpeg_filter_path(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def stabilize_broll_segment(
    src_mp4: Path,
    src_in: float,
    dur_sec: float,
    out_mp4: Path,
    motion_profile: Optional[Dict[str, Any]] = None,
    max_crop_ratio: float = 0.045,
) -> Dict[str, Any]:
    """对存在手持抖动的 B-roll 切片执行温和轨迹稳像并输出 1080x1920 30fps BT.709 中间段。

    Args:
        src_mp4: 输入素材视频路径（通常为 Step 1 规整后的 MP4）。
        src_in: 切片起始时间（秒）。
        dur_sec: 切片持续时长（秒）。
        out_mp4: 稳像后输出 MP4 路径（支持指纹缓存复用）。
        motion_profile: 可选预计算运动曲线字典，用于免解码快速判定是否需要稳像。
        max_crop_ratio: 单侧最大裁切补偿比例（默认 0.045，即 ±4.5%，对应 ~1.095x 底布）。

    Returns:
        {"stabilized": bool, "out_path": str, "before_acc": float, "after_acc": float, "reason": str}
    """
    src_path = Path(src_mp4)
    out_path = Path(out_mp4)
    src_in_f = max(0.0, float(src_in))
    dur_f = float(dur_sec)
    crop_ratio = max(0.0, min(0.15, float(max_crop_ratio)))

    if not src_path.is_file() or src_path.suffix.lower() in IMAGE_EXTS or dur_f <= 0.15:
        return {
            "stabilized": False,
            "out_path": str(src_path) if src_path.is_file() else "",
            "before_acc": 0.0,
            "after_acc": 0.0,
            "reason": "invalid_or_static_source",
        }

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": 0.0,
            "after_acc": 0.0,
            "reason": "ffmpeg_missing",
        }

    cache_key = fast_media_fingerprint(
        src_path,
        salt=f"stab_v1|{src_in_f:.4f}|{dur_f:.4f}|{crop_ratio:.5f}",
    )
    meta_path = out_path.parent / f".{out_path.name}.stab_meta.json"
    if out_path.is_file() and out_path.stat().st_size > 0 and meta_path.is_file():
        try:
            cached = read_json(meta_path)
            if isinstance(cached, dict) and cached.get("cache_key") == cache_key:
                return {
                    "stabilized": bool(cached.get("stabilized", True)),
                    "out_path": str(out_path),
                    "before_acc": float(cached.get("before_acc") or 0.0),
                    "after_acc": float(cached.get("after_acc") or 0.0),
                    "reason": "cached_reuse",
                }
        except Exception:
            pass

    before_mean_acc, before_max_acc = _segment_motion_stats(src_path, src_in_f, dur_f, motion_profile)
    if before_mean_acc < SMOOTH_MEAN_ACC_MAX and before_max_acc < SMOOTH_MAX_ACC_MAX:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "already_smooth",
        }
    if crop_ratio < 0.005:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "crop_budget_disabled",
        }

    try:
        probe = ffprobe_media(src_path)
    except Exception:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "ffprobe_failed",
        }
    v_stream = next((s for s in (probe.get("streams") or []) if s.get("codec_type") == "video"), None)
    if not v_stream:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "no_video_stream",
        }
    src_dur = media_duration_sec(probe)
    actual_dur = min(dur_f, max(0.0, src_dur - src_in_f)) if src_dur > 0 else dur_f
    if actual_dur < 0.2:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "segment_too_short",
        }

    geom = parse_video_stream_geometry(v_stream)
    sw = max(1, int(geom.get("display_width") or CANVAS_WIDTH))
    sh = max(1, int(geom.get("display_height") or CANVAS_HEIGHT))

    pos_x, pos_y = _track_frame_displacements(ffmpeg, src_path, src_in_f, actual_dur, sw, sh, DEFAULT_FPS)
    n_frames = len(pos_x)
    if n_frames < 4:
        return {
            "stabilized": False,
            "out_path": str(src_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(before_mean_acc, 4),
            "reason": "too_few_frames",
        }

    smooth_x = _smooth_trajectory_1d(pos_x, sigma=STAB_GAUSSIAN_SIGMA)
    smooth_y = _smooth_trajectory_1d(pos_y, sigma=STAB_GAUSSIAN_SIGMA)
    ox_track = pos_x - smooth_x
    oy_track = pos_y - smooth_y

    zoom = 1.0 + 2.0 * crop_ratio + 0.005
    zoom_w = int(math.ceil((CANVAS_WIDTH * zoom) / 2.0)) * 2
    zoom_h = int(math.ceil((CANVAS_HEIGHT * zoom) / 2.0)) * 2
    tx_z = compute_crop_transform(sw, sh, zoom_w, zoom_h, 0.5, 0.5)

    ox_zoom = ox_track * (float(zoom_w) / float(TRACK_WIDTH))
    oy_zoom = oy_track * (float(zoom_h) / float(TRACK_HEIGHT))
    max_shift_x = min(crop_ratio * CANVAS_WIDTH, (zoom_w - CANVAS_WIDTH) * 0.5)
    max_shift_y = min(crop_ratio * CANVAS_HEIGHT, (zoom_h - CANVAS_HEIGHT) * 0.5)
    ox_clamped = _soft_clamp_offsets(ox_zoom, max_shift_x)
    oy_clamped = _soft_clamp_offsets(oy_zoom, max_shift_y)

    base_x = (zoom_w - CANVAS_WIDTH) * 0.5
    base_y = (zoom_h - CANVAS_HEIGHT) * 0.5
    crop_x = np.clip(np.round(base_x + ox_clamped), 0, zoom_w - CANVAS_WIDTH).astype(int)
    crop_y = np.clip(np.round(base_y + oy_clamped), 0, zoom_h - CANVAS_HEIGHT).astype(int)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    uid = uuid.uuid4().hex[:8]
    tmp_out = out_path.parent / f".tmp_{uid}_{out_path.name}"
    sendcmd_path = out_path.parent / f".tmp_{uid}_{out_path.stem}.cmds.txt"

    cmd_lines: List[str] = []
    prev_pair: Optional[Tuple[int, int]] = None
    for idx in range(n_frames):
        cx_i = int(crop_x[idx])
        cy_i = int(crop_y[idx])
        if prev_pair != (cx_i, cy_i):
            t_cmd = 0.0 if idx == 0 else (idx - 0.4) / float(DEFAULT_FPS)
            cmd_lines.append(f"{t_cmd:.6f} crop@stab x {cx_i};")
            cmd_lines.append(f"{t_cmd:.6f} crop@stab y {cy_i};")
            prev_pair = (cx_i, cy_i)

    try:
        sendcmd_path.write_text("\n".join(cmd_lines) + "\n", encoding="utf-8")
        cmd_esc = _escape_ffmpeg_filter_path(sendcmd_path)
        vf_parts = [
            f"fps={DEFAULT_FPS}",
            "setpts=PTS-STARTPTS",
            f"scale={tx_z['scaled_w']}:{tx_z['scaled_h']}:flags=lanczos",
        ]
        if tx_z["scaled_w"] != zoom_w or tx_z["scaled_h"] != zoom_h:
            vf_parts.append(f"crop={zoom_w}:{zoom_h}:{tx_z['crop_x']}:{tx_z['crop_y']}")
        vf_parts.extend([
            "format=yuv444p",
            f"sendcmd=f='{cmd_esc}'",
            f"crop@stab={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{int(crop_x[0])}:{int(crop_y[0])}:exact=1",
            *BT709_VF_SUFFIX,
        ])
        ff_cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{src_in_f:.4f}",
            "-t", f"{actual_dur:.4f}",
            "-i", str(src_path),
            "-an",
            "-vf", ",".join(vf_parts),
            "-frames:v", str(n_frames),
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "15",
            *BT709_FFMPEG_ARGS,
            str(tmp_out),
        ]
        res = run_cmd(ff_cmd, check=False)
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            return {
                "stabilized": False,
                "out_path": str(src_path),
                "before_acc": round(before_mean_acc, 4),
                "after_acc": round(before_mean_acc, 4),
                "reason": f"ffmpeg_failed:{(res.stderr or '')[-200:]}",
            }

        after_prof = compute_motion_profile(str(tmp_out), sample_fps=6.0, max_scan_sec=actual_dur + 1.0)
        after_acc = float(after_prof.get("mean_acc") or 0.0)
        after_max = float(after_prof.get("max_acc") or 0.0)
        if after_acc >= before_mean_acc and after_max >= before_max_acc and after_acc >= SMOOTH_MEAN_ACC_MAX:
            return {
                "stabilized": False,
                "out_path": str(src_path),
                "before_acc": round(before_mean_acc, 4),
                "after_acc": round(after_acc, 4),
                "reason": "no_improvement",
            }

        os.replace(tmp_out, out_path)
        write_json(meta_path, {
            "cache_key": cache_key,
            "stabilized": True,
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(after_acc, 4),
        })
        return {
            "stabilized": True,
            "out_path": str(out_path),
            "before_acc": round(before_mean_acc, 4),
            "after_acc": round(after_acc, 4),
            "reason": "stabilized",
        }
    finally:
        sendcmd_path.unlink(missing_ok=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
