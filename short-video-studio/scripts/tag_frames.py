#!/usr/bin/env python3
"""
子时间段结构化视觉标引器：物理切镜 + 动作峰值定位 + 人脸唇动/现场声客观标引 + 大模型语义标引。

设计原则
────────
1. **语义理解必须走大模型**（宿主 Agent 或 `SVS_VLM_ENDPOINT`），绝不引入本地 CLIP / SigLIP / PyTorch
   分类器冒充多模态理解。
2. **物理客观信号纯轻量离线提取**（FFmpeg + NumPy + `vision_backend` + 可选 `scenedetect`）：
   - `segment_clip_subsegments()`：按物理切镜与时长上限把单条长素材切分为精确时间区间 `[start_sec, end_sec]`，
     并在每个子段定位动作势能峰值帧 `peak_sec`；
   - `analyze_subsegment_faces()`：调用 `vision_backend.detect_faces()` 采样每个子段的关键帧，计算
     `has_face`、`face_max_ratio`、`mouth_open_ratio`、`mouth_open_var`、`talking_face_detected`；
   - `analyze_subsegment_nat_sound()`：分析子段原始现场声能量、频带分布、周期性与信噪比，标注
     `has_usable_nat_sound`（区分清脆动作环境声 vs 静音/底噪轰鸣/干扰人声）。
3. **100% 向后兼容**：保留既有 CLI 参数、`--engine agent|vlm|local`、`--apply` 以及 `00_visual_index.json`
   所有顶层字段，并同步落盘结构化 `subsegments` 供下游 `step4` / `step8` 消费。

用法
────
  python3 scripts/tag_frames.py --input-dir <素材目录> --out <工作目录>
  python3 scripts/tag_frames.py --input-dir <素材目录> --out <工作目录> --engine vlm
  python3 scripts/tag_frames.py --apply --out <工作目录>
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    ALL_MEDIA_EXTS,
    IMAGE_EXTS,
    ensure_image_decodable,
    ffprobe_media,
    find_bin,
    http_request_bytes,
    maybe_reexec_in_venv,
    media_duration_sec,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()


VISUAL_INDEX_NAME = "00_visual_index.json"


def _collect(root: Path, exclude_dirs: tuple = ()) -> List[Path]:
    """收视频/图片。exclude_dirs 用来跳过长口播目录——口播段是 A-roll，不用「配镜」。"""
    out: List[Path] = []
    ex = tuple(str(x).strip() for x in exclude_dirs if str(x).strip())
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in ALL_MEDIA_EXTS:
            continue
        if ex:
            parts = p.relative_to(root).parts[:-1]
            if any(name and name in parts for name in ex):
                continue
        out.append(p)
    return out


def _frame_times(dur: float, n: int) -> List[float]:
    if dur <= 0:
        return [0.0]
    n = max(1, min(int(n), 24))
    return [round(min(dur - 0.05, max(0.0, dur * (i + 0.5) / n)), 3) for i in range(n)]


def _extract_frame_at(ffmpeg: str, src: Path, ts: float, dst: Path) -> Optional[Path]:
    """抽取单帧 JPG，带末尾临界时间回退保护，避免接近 EOF 时输出空帧。"""
    if src.suffix.lower() in IMAGE_EXTS:
        dec = ensure_image_decodable(src, cache_dir=dst.parent / "decoded")
        return dec if dec else None
    t_safe = max(0.0, float(ts))
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{t_safe:.3f}", "-i", str(src),
        "-frames:v", "1", "-q:v", "3", str(dst),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    except Exception:
        return None
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    if t_safe > 0.05:
        t_retry = max(0.0, t_safe - 0.18)
        cmd_retry = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-ss", f"{t_retry:.3f}",
            "-frames:v", "1", "-q:v", "3", str(dst),
        ]
        try:
            subprocess.run(cmd_retry, capture_output=True, timeout=120, check=False)
        except Exception:
            return None
        if dst.is_file() and dst.stat().st_size > 0:
            return dst
    return None


def _extract_frames(ffmpeg: str, src: Path, dur: float, n: int, td: Path) -> List[Path]:
    if src.suffix.lower() in IMAGE_EXTS:
        dec = ensure_image_decodable(src, cache_dir=td / "decoded")
        return [dec] if dec else []
    outs: List[Path] = []
    for k, ts in enumerate(_frame_times(dur, n)):
        dst = td / f"{src.stem[:40]}_{k:02d}.jpg"
        got = _extract_frame_at(ffmpeg, src, ts, dst)
        if got is not None:
            outs.append(got)
    return outs


def _detect_scene_cuts_scenedetect(video_path: Path, duration_sec: float) -> Optional[List[float]]:
    """可选使用 scenedetect 执行物理切镜检测；未安装或异常时返回 None，无缝回落纯 NumPy。"""
    try:
        from scenedetect import ContentDetector, SceneManager, open_video  # type: ignore
    except Exception:
        return None
    try:
        video = open_video(str(video_path))
        sm = SceneManager()
        sm.add_detector(ContentDetector(threshold=27.0))
        sm.detect_scenes(video=video)
        scenes = sm.get_scene_list()
        cuts: List[float] = []
        for s_start, _s_end in scenes[1:]:
            t_sec = float(s_start.get_seconds())
            if 0.15 < t_sec < max(0.2, duration_sec - 0.15):
                cuts.append(round(t_sec, 3))
        return sorted(set(cuts))
    except Exception:
        return None


def _frame_to_luma_array(frame: Any) -> Optional[Any]:
    import numpy as np

    if frame is None:
        return None
    if isinstance(frame, (str, Path)):
        p = Path(frame)
        if not p.is_file():
            return None
        try:
            from PIL import Image

            with Image.open(p) as im:
                arr = np.asarray(im.convert("RGB"), dtype=np.float32)
        except Exception:
            return None
    elif hasattr(frame, "convert") and hasattr(frame, "size"):
        arr = np.asarray(frame.convert("RGB"), dtype=np.float32)
    else:
        arr = np.asarray(frame, dtype=np.float32)

    if arr.ndim == 3 and arr.shape[2] >= 3:
        return 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    if arr.ndim == 2:
        return arr
    return None


def _grid3x3_means(gray: Any) -> Any:
    import numpy as np

    h, w = gray.shape[:2]
    bh = max(1, h // 3)
    bw = max(1, w // 3)
    vals: List[float] = []
    for r in range(3):
        r0 = r * bh
        r1 = h if r == 2 else min(h, (r + 1) * bh)
        for c in range(3):
            c0 = c * bw
            c1 = w if c == 2 else min(w, (c + 1) * bw)
            vals.append(float(np.mean(gray[r0:r1, c0:c1])))
    return np.asarray(vals, dtype=np.float32)


def _luma_hist16(gray: Any) -> Any:
    import numpy as np

    hist, _ = np.histogram(gray, bins=16, range=(0.0, 256.0))
    total = float(np.sum(hist))
    return hist.astype(np.float32) / max(1.0, total)


def _saliency_centroid(gray: Any, xs_grid: Any, ys_grid: Any) -> Tuple[float, float]:
    import numpy as np

    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.5, 0.5
    gx = np.abs(gray[:, 2:] - gray[:, :-2])
    gy = np.abs(gray[2:, :] - gray[:-2, :])
    mag = gx[1:-1, :] + gy[:, 1:-1]
    tot = float(np.sum(mag))
    if tot <= 1e-3:
        return 0.5, 0.5
    cx = float(np.sum(mag * xs_grid[None, 1:-1]) / tot)
    cy = float(np.sum(mag * ys_grid[1:-1, None]) / tot)
    return round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4)


def segment_clip_subsegments(
    video_path: Optional[Union[str, Path]] = None,
    *,
    duration_sec: Optional[float] = None,
    clip_index: int = 1,
    sample_fps: float = 4.0,
    min_subseg_sec: float = 1.2,
    max_subseg_sec: float = 6.0,
    scene_cut_threshold: float = 0.22,
    precomputed_frames: Optional[Sequence[Any]] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """物理切镜与动态子段切分，并在每段定位动作峰值帧 `peak_sec`。

    - 优先尝试可选 `scenedetect` 物理切镜，默认无缝采用纯 FFmpeg + NumPy 帧差/3x3 空间块/直方图跳变检测；
    - 过长单镜（`> max_subseg_sec`）按运动低谷或等长细分为可检索子段；
    - 支持传入 `precomputed_frames` 进行离线确定性计算与单测。
    """
    import numpy as np

    vp = Path(video_path) if video_path is not None else None
    if vp is not None and vp.suffix.lower() in IMAGE_EXTS:
        return {
            "backend": "image",
            "duration_sec": 0.0,
            "scene_cuts_sec": [],
            "subsegments": [
                {
                    "seg_id": f"clip{clip_index:02d}-seg01",
                    "start_sec": 0.0,
                    "end_sec": 0.0,
                    "duration_sec": 0.0,
                    "peak_sec": 0.0,
                    "peak_motion_energy": 0.0,
                    "split_reason": "still_image",
                }
            ],
        }

    fps_eff = max(1.0, float(sample_fps))
    min_seg = max(0.4, float(min_subseg_sec))
    max_seg = max(min_seg + 0.5, float(max_subseg_sec))
    dur = float(duration_sec) if (duration_sec is not None and float(duration_sec) > 0.0) else 0.0

    grays: List[np.ndarray] = []
    backend_tag = "numpy"
    scenedetect_cuts: Optional[List[float]] = None

    if precomputed_frames is not None:
        for fr in precomputed_frames:
            g = _frame_to_luma_array(fr)
            if g is not None:
                grays.append(g)
        if dur <= 0.0 and grays:
            dur = len(grays) / fps_eff
    else:
        if vp is not None and vp.is_file():
            if dur <= 0.0:
                try:
                    dur = media_duration_sec(ffprobe_media(vp) or {})
                except Exception:
                    dur = 0.0
            if dur > 0.2:
                scenedetect_cuts = _detect_scene_cuts_scenedetect(vp, dur)
                if scenedetect_cuts is not None:
                    backend_tag = "scenedetect+numpy"
            ffmpeg = ffmpeg_bin or find_bin("ffmpeg")
            if ffmpeg and dur > 0.1:
                # 超长素材自动限帧率防止无界内存占用
                if dur > 90.0:
                    fps_eff = max(1.5, min(fps_eff, 360.0 / dur))
                w_s, h_s = 96, 170
                frame_bytes = w_s * h_s * 3
                max_frames = max(24, int(math.ceil(min(dur, 180.0) * fps_eff)) + 4)
                cmd = [
                    ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-i", str(vp),
                    "-t", f"{min(dur, 180.0):.3f}",
                    "-vf", f"fps={fps_eff:.3f},scale={w_s}:{h_s}",
                    "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ]
                try:
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                except OSError:
                    proc = None
                if proc is not None and proc.stdout is not None:
                    try:
                        while len(grays) < max_frames:
                            raw = proc.stdout.read(frame_bytes)
                            if len(raw) < frame_bytes:
                                break
                            rgb = np.frombuffer(raw, dtype=np.uint8).reshape((h_s, w_s, 3)).astype(np.float32)
                            grays.append(0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2])
                    finally:
                        proc.stdout.close()
                        proc.wait()

    if dur <= 0.0 and grays:
        dur = len(grays) / fps_eff

    # 帧数过少或无法解码：按总时长安全输出单段或多段
    if len(grays) < 3:
        eff_d = round(max(0.0, dur), 3)
        sub_list: List[Dict[str, Any]] = []
        if eff_d <= max_seg or eff_d <= 0.0:
            sub_list.append({
                "seg_id": f"clip{clip_index:02d}-seg01",
                "start_sec": 0.0,
                "end_sec": eff_d,
                "duration_sec": eff_d,
                "peak_sec": round(eff_d * 0.5, 3),
                "peak_motion_energy": 0.0,
                "split_reason": "single_shot",
            })
        else:
            n_parts = max(2, int(math.ceil(eff_d / max_seg)))
            step = eff_d / float(n_parts)
            for k in range(n_parts):
                s0 = round(k * step, 3)
                s1 = round(eff_d if k == n_parts - 1 else (k + 1) * step, 3)
                sub_list.append({
                    "seg_id": f"clip{clip_index:02d}-seg{k + 1:02d}",
                    "start_sec": s0,
                    "end_sec": s1,
                    "duration_sec": round(max(0.0, s1 - s0), 3),
                    "peak_sec": round((s0 + s1) * 0.5, 3),
                    "peak_motion_energy": 0.0,
                    "split_reason": "duration_subsplit",
                })
        return {
            "backend": "fallback" if not grays else backend_tag,
            "duration_sec": eff_d,
            "scene_cuts_sec": [],
            "subsegments": sub_list,
        }

    n = len(grays)
    h_g, w_g = grays[0].shape[:2]
    xs_grid = (np.arange(w_g, dtype=np.float32) + 0.5) / float(max(1, w_g))
    ys_grid = (np.arange(h_g, dtype=np.float32) + 0.5) / float(max(1, h_g))

    mads = np.zeros(n, dtype=np.float64)
    grid_diffs = np.zeros(n, dtype=np.float64)
    hist_diffs = np.zeros(n, dtype=np.float64)
    centroid_vels = np.zeros(n, dtype=np.float64)

    prev_grid = _grid3x3_means(grays[0])
    prev_hist = _luma_hist16(grays[0])
    prev_cent = _saliency_centroid(grays[0], xs_grid, ys_grid)

    for i in range(1, n):
        diff_map = np.abs(grays[i] - grays[i - 1]) / 255.0
        mads[i] = float(np.mean(diff_map))
        cur_grid = _grid3x3_means(grays[i])
        grid_diffs[i] = float(np.mean(np.abs(cur_grid - prev_grid))) / 255.0
        prev_grid = cur_grid
        cur_hist = _luma_hist16(grays[i])
        hist_diffs[i] = float(0.5 * np.sum(np.abs(cur_hist - prev_hist)))
        prev_hist = cur_hist

        diff_sum = float(np.sum(diff_map))
        if diff_sum > max(1.0, 0.008 * h_g * w_g):
            cx = float(np.sum(diff_map * xs_grid[None, :]) / diff_sum)
            cy = float(np.sum(diff_map * ys_grid[:, None]) / diff_sum)
            cur_cent = (round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4))
        else:
            cur_cent = _saliency_centroid(grays[i], xs_grid, ys_grid)
        centroid_vels[i] = math.hypot(cur_cent[0] - prev_cent[0], cur_cent[1] - prev_cent[1])
        prev_cent = cur_cent

    # 1) 物理切镜边界提取（scenedetect 优先，默认纯 NumPy 多特征自适应门限）
    jump_scores = 0.50 * mads + 0.30 * grid_diffs + 0.20 * hist_diffs
    if scenedetect_cuts is not None:
        raw_cuts = list(scenedetect_cuts)
    else:
        nz = mads[1:]
        med_m = float(np.median(nz)) if nz.size else 0.0
        mad_dev = float(np.median(np.abs(nz - med_m))) if nz.size else 0.0
        cut_thr = max(float(scene_cut_threshold), med_m + 4.5 * max(mad_dev, 0.015))
        cand_cuts: List[Tuple[float, float]] = []
        for i in range(1, n):
            is_cut = (
                (mads[i] >= cut_thr and (grid_diffs[i] >= 0.14 or hist_diffs[i] >= 0.28))
                or (jump_scores[i] >= max(float(scene_cut_threshold) + 0.04, 0.28) and mads[i] >= 0.18)
            )
            if is_cut:
                t_c = round(i / fps_eff, 3)
                if 0.25 <= t_c <= max(0.3, dur - 0.25):
                    cand_cuts.append((t_c, float(jump_scores[i])))
        # 邻近切点非极大值抑制
        merged_cuts: List[Tuple[float, float]] = []
        min_gap = max(0.35, min_seg * 0.55)
        for t_c, sc in cand_cuts:
            if merged_cuts and (t_c - merged_cuts[-1][0]) < min_gap:
                if sc > merged_cuts[-1][1]:
                    merged_cuts[-1] = (t_c, sc)
            else:
                merged_cuts.append((t_c, sc))
        raw_cuts = [t_c for t_c, _ in merged_cuts]

    # 过滤掉紧贴首尾的碎切点，保证物理镜头区间干净
    scene_cuts: List[float] = []
    for t_c in sorted(raw_cuts):
        prev_t = scene_cuts[-1] if scene_cuts else 0.0
        if (t_c - prev_t) >= min_seg * 0.65 and (dur - t_c) >= min_seg * 0.50:
            scene_cuts.append(round(t_c, 3))

    cut_indices = {int(round(t_c * fps_eff)) for t_c in scene_cuts}
    motion_energy = mads + 0.35 * centroid_vels
    for ci in cut_indices:
        if 0 <= ci < n:
            motion_energy[ci] = 0.0
        if 0 <= ci + 1 < n and mads[ci + 1] > 0.25:
            motion_energy[ci + 1] = 0.0

    # 2) 构建物理单镜 -> 对超长单镜做动态细分
    raw_spans: List[Tuple[float, float, str]] = []
    bounds = [0.0] + scene_cuts + [round(dur, 3)]
    for b0, b1 in zip(bounds, bounds[1:]):
        span_len = b1 - b0
        if span_len <= 1e-4:
            continue
        if span_len <= max_seg + 0.35:
            reason = "scene_cut" if scene_cuts else "single_shot"
            raw_spans.append((b0, b1, reason))
        else:
            n_parts = max(2, int(math.ceil(span_len / max_seg)))
            step = span_len / float(n_parts)
            sub_bounds = [b0]
            for k in range(1, n_parts):
                target_t = b0 + k * step
                # 在目标切点 ±0.5s 范围内寻找运动能量低谷，避免劈断正在进行的动作峰值
                lo_i = max(int(math.ceil((sub_bounds[-1] + min_seg) * fps_eff)), int(round((target_t - 0.5) * fps_eff)))
                hi_i = min(int(math.floor((b1 - min_seg) * fps_eff)), int(round((target_t + 0.5) * fps_eff)))
                if 0 < lo_i <= hi_i < n:
                    best_i = lo_i + int(np.argmin(motion_energy[lo_i : hi_i + 1]))
                    sub_bounds.append(round(best_i / fps_eff, 3))
                else:
                    sub_bounds.append(round(target_t, 3))
            sub_bounds.append(b1)
            for s0, s1 in zip(sub_bounds, sub_bounds[1:]):
                if s1 - s0 > 0.05:
                    raw_spans.append((s0, s1, "duration_subsplit"))

    if not raw_spans:
        raw_spans = [(0.0, round(dur, 3), "single_shot")]

    # 3) 在每个子段内部定位动作峰值帧 peak_sec（避开段首硬切帧，相邻子段帧区间互不重叠）
    subsegments: List[Dict[str, Any]] = []
    n_spans = len(raw_spans)
    for idx_s, (s0, s1, reason) in enumerate(raw_spans, start=1):
        is_last = idx_s == n_spans
        i0 = max(0, min(n - 1, int(math.ceil(s0 * fps_eff))))
        i1_raw = n if is_last else int(math.ceil(s1 * fps_eff))
        i1 = max(i0 + 1, min(n, i1_raw))
        # 跳过子段边界 1 帧（切镜跳变帧），在段内取最大动作势能帧
        inner_lo = min(i1 - 1, i0 + 1)
        inner_hi = max(inner_lo + 1, i1)
        seg_e = motion_energy[inner_lo:inner_hi]
        if seg_e.size > 0 and float(np.max(seg_e)) >= 0.008:
            k_best = inner_lo + int(np.argmax(seg_e))
            pk_sec = max(s0, min(s1, k_best / fps_eff))
            pk_energy = float(motion_energy[k_best])
        else:
            pk_sec = (s0 + s1) * 0.5
            pk_energy = float(np.max(seg_e)) if seg_e.size > 0 else 0.0
        subsegments.append({
            "seg_id": f"clip{clip_index:02d}-seg{idx_s:02d}",
            "start_sec": round(s0, 3),
            "end_sec": round(s1, 3),
            "duration_sec": round(max(0.0, s1 - s0), 3),
            "peak_sec": round(pk_sec, 3),
            "peak_motion_energy": round(pk_energy, 4),
            "split_reason": reason,
        })

    return {
        "backend": backend_tag,
        "duration_sec": round(dur, 3),
        "scene_cuts_sec": scene_cuts,
        "subsegments": subsegments,
    }


def analyze_subsegment_faces(
    frame_inputs: Sequence[Any],
    *,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    """调用 Wave 0 `vision_backend.detect_faces()` 对子段关键帧采样，计算人脸占比、唇动方差与张嘴判定。"""
    import numpy as np

    default_out = {
        "has_face": False,
        "face_max_ratio": 0.0,
        "face_area_ratio": 0.0,
        "mouth_open_ratio": 0.0,
        "mouth_open_var": 0.0,
        "mouth_active_frame_ratio": 0.0,
        "talking_face_detected": False,
        "frames_sampled": 0,
        "vision_backend": "unavailable",
        "face_detection_ok": False,
    }
    valid_inputs = [f for f in (frame_inputs or []) if f is not None]
    if not valid_inputs:
        return default_out

    try:
        import vision_backend as vb

        det = vb.detect_faces(valid_inputs, backend=backend)
    except Exception:
        return {**default_out, "frames_sampled": len(valid_inputs)}

    if not isinstance(det, dict) or not det.get("ok"):
        return {
            **default_out,
            "frames_sampled": len(valid_inputs),
            "vision_backend": str((det or {}).get("backend") or "unavailable") if isinstance(det, dict) else "unavailable",
        }

    vb_frames = list(det.get("frames") or [])
    all_areas: List[float] = []
    large_areas: List[float] = []
    all_mars: List[float] = []
    large_mars: List[float] = []

    for fr_rec in vb_frames:
        faces = fr_rec.get("faces") if isinstance(fr_rec, dict) else None
        if not faces:
            continue
        best_f = max(
            (f for f in faces if isinstance(f, dict)),
            key=lambda f: float((f.get("bbox") or {}).get("w") or 0.0) * float((f.get("bbox") or {}).get("h") or 0.0),
            default=None,
        )
        if best_f is None:
            continue
        bb = best_f.get("bbox") or {}
        fw = max(0.0, float(bb.get("w") or 0.0))
        fh = max(0.0, float(bb.get("h") or 0.0))
        area = fw * fh
        if area <= 0.0:
            continue
        all_areas.append(area)
        mar = best_f.get("mouth_open_ratio")
        if mar is not None:
            all_mars.append(float(mar))
        # 正面显著人脸门槛与 step4_build_edl.detect_talking_broll_face 严格同源
        if (fw >= 0.12 and fh >= 0.16) or area >= 0.025:
            large_areas.append(area)
            if mar is not None:
                large_mars.append(float(mar))

    has_face = bool(all_areas)
    face_max_ratio = round(max(all_areas), 4) if all_areas else 0.0
    face_area_ratio = round(float(np.mean(large_areas or all_areas)), 4) if all_areas else 0.0

    use_mars = large_mars if large_mars else all_mars
    mouth_open_ratio = round(float(np.mean(use_mars)), 4) if use_mars else 0.0
    mouth_open_var = round(float(np.var(large_mars)), 6) if len(large_mars) >= 2 else (
        round(float(np.var(all_mars)), 6) if len(all_mars) >= 2 else 0.0
    )
    large_mean = float(np.mean(large_mars)) if large_mars else 0.0
    large_max = float(np.max(large_mars)) if large_mars else 0.0
    active_ratio = (
        sum(1 for v in large_mars if v >= 0.12) / float(len(large_mars))
        if large_mars
        else 0.0
    )

    talking_face_detected = bool(
        (len(large_mars) >= 2 and mouth_open_var >= 0.0020 and active_ratio >= 0.40)
        or (len(large_mars) >= 2 and active_ratio >= 0.60 and large_mean >= 0.15)
        or (len(large_mars) >= 2 and large_max >= 0.28 and mouth_open_var >= 0.0012)
        or (len(large_mars) == 1 and large_max >= 0.32 and face_max_ratio >= 0.05)
    )

    return {
        "has_face": has_face,
        "face_max_ratio": face_max_ratio,
        "face_area_ratio": face_area_ratio,
        "mouth_open_ratio": mouth_open_ratio,
        "mouth_open_var": mouth_open_var,
        "mouth_active_frame_ratio": round(active_ratio, 4),
        "talking_face_detected": talking_face_detected,
        "frames_sampled": len(valid_inputs),
        "vision_backend": str(det.get("backend") or "unknown"),
        "face_detection_ok": True,
    }


def _estimate_voicing_ratio(ac: Any, sr: int, ac_rms: float) -> float:
    """用纯 NumPy 短时归一化自相关估算人声基频周期性（85–320Hz）帧占比，用于区分干扰人声与动作环境声。"""
    import numpy as np

    win_n = max(128, int(round(0.030 * sr)))
    if len(ac) < win_n:
        return 0.0
    lag_lo = max(2, int(sr / 320.0))
    lag_hi = min(win_n // 2, int(sr / 85.0))
    if lag_hi <= lag_lo:
        return 0.0

    max_frames = 40
    total_starts = max(1, len(ac) - win_n)
    step = max(win_n // 2, total_starts // max_frames)
    starts = list(range(0, len(ac) - win_n + 1, step))[:max_frames]

    active_cnt = 0
    voiced_cnt = 0
    n_fft = 1 << int(math.ceil(math.log2(win_n * 2)))
    amp_floor = max(0.002, ac_rms * 0.35)

    for st in starts:
        seg = ac[st : st + win_n]
        seg = seg - float(np.mean(seg))
        rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        if rms < amp_floor:
            continue
        active_cnt += 1
        spec = np.fft.rfft(seg, n=n_fft)
        acf = np.fft.irfft(spec.real * spec.real + spec.imag * spec.imag, n=n_fft)[:win_n]
        r0 = float(acf[0])
        if r0 <= 1e-12:
            continue
        peak_norm = float(np.max(acf[lag_lo:lag_hi])) / r0
        if peak_norm >= 0.55:
            voiced_cnt += 1

    if active_cnt == 0:
        return 0.0
    return round(voiced_cnt / float(active_cnt), 4)


def analyze_nat_sound_signal(mono_or_stereo: Any, sr: int = 16000) -> Dict[str, Any]:
    """对原始现场声波形执行能量、频带、信噪比与周期性分类，区分清脆动作声 vs 静音/底噪轰鸣/干扰人声。"""
    import numpy as np

    arr = np.asarray(mono_or_stereo, dtype=np.float64)
    if arr.ndim == 2:
        mono = arr.mean(axis=1)
    else:
        mono = arr.reshape(-1)

    if mono.size < max(256, int(0.08 * sr)):
        return {
            "has_usable_nat_sound": False,
            "sound_class": "no_audio",
            "reason": "too_short",
            "metrics": {
                "rms_db": -120.0,
                "snr_db": 0.0,
                "crest_factor_db": 0.0,
                "low_rumble_ratio": 0.0,
                "speech_core_ratio": 0.0,
                "high_action_ratio": 0.0,
                "voicing_ratio": 0.0,
                "clip_ratio": 0.0,
            },
        }

    dc_mean = float(np.mean(mono))
    dc_offset = abs(dc_mean)
    ac = mono - dc_mean
    ac_rms = float(np.sqrt(np.mean(ac * ac) + 1e-12))
    rms_db = 20.0 * math.log10(max(ac_rms, 1e-6))
    peak = float(np.max(np.abs(ac)))
    clip_ratio = float(np.mean(np.abs(mono) >= 0.985))
    crest_factor_db = 20.0 * math.log10(max(peak, 1e-6) / max(ac_rms, 1e-6))

    hop = max(1, int(round(0.020 * sr)))
    n_hops = len(ac) // hop
    if n_hops >= 2:
        blocks = ac[: n_hops * hop].reshape(n_hops, hop)
        f_rms = np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)
        f_db = 20.0 * np.log10(np.maximum(f_rms, 1e-6))
        p15_db = float(np.percentile(f_db, 15))
        p95_db = float(np.percentile(f_db, 95))
        snr_db = max(0.0, p95_db - p15_db)
    else:
        snr_db = 0.0

    # 取最多前 6s 加窗 RFFT 估算频带能量分布
    seg = ac[: min(len(ac), int(6 * sr))]
    n_fft = len(seg)
    win = np.hanning(n_fft)
    spec = np.fft.rfft(seg * win)
    mag2 = spec.real * spec.real + spec.imag * spec.imag
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))
    valid_mask = freqs >= 5.0
    total_spec_e = float(np.sum(mag2[valid_mask])) + 1e-12
    low_rumble_ratio = float(np.sum(mag2[(freqs >= 5.0) & (freqs < 120.0)])) / total_spec_e
    speech_core_ratio = float(np.sum(mag2[(freqs >= 250.0) & (freqs <= 2500.0)])) / total_spec_e
    hi_top = min(7500.0, float(sr) * 0.48)
    high_action_ratio = float(np.sum(mag2[(freqs >= 2000.0) & (freqs <= hi_top)])) / total_spec_e
    voicing_ratio = _estimate_voicing_ratio(ac, sr, ac_rms)

    metrics = {
        "rms_db": round(rms_db, 2),
        "snr_db": round(snr_db, 2),
        "crest_factor_db": round(crest_factor_db, 2),
        "low_rumble_ratio": round(low_rumble_ratio, 4),
        "speech_core_ratio": round(speech_core_ratio, 4),
        "high_action_ratio": round(high_action_ratio, 4),
        "voicing_ratio": round(voicing_ratio, 4),
        "clip_ratio": round(clip_ratio, 4),
    }

    if dc_offset > 0.12 or ac_rms < 0.003:
        return {"has_usable_nat_sound": False, "sound_class": "silent_or_weak", "reason": "silent_or_dc", "metrics": metrics}
    if clip_ratio > 0.02:
        return {"has_usable_nat_sound": False, "sound_class": "clipping_distortion", "reason": "clipping", "metrics": metrics}
    if low_rumble_ratio > 0.60:
        return {"has_usable_nat_sound": False, "sound_class": "low_freq_rumble", "reason": "low_freq_rumble", "metrics": metrics}
    if speech_core_ratio >= 0.60 and voicing_ratio >= 0.45 and high_action_ratio < 0.28:
        return {"has_usable_nat_sound": False, "sound_class": "speech_interference", "reason": "speech_interference", "metrics": metrics}
    if snr_db < 3.5 and high_action_ratio < 0.22 and crest_factor_db < 7.5:
        return {"has_usable_nat_sound": False, "sound_class": "steady_noise_floor", "reason": "steady_noise_floor", "metrics": metrics}

    is_crisp_action = bool(
        (high_action_ratio >= 0.15 and voicing_ratio < 0.45)
        or (snr_db >= 5.5 and crest_factor_db >= 7.5 and low_rumble_ratio <= 0.55)
    )
    if is_crisp_action:
        return {"has_usable_nat_sound": True, "sound_class": "crisp_action_nat_sound", "reason": "usable_action_sound", "metrics": metrics}
    return {"has_usable_nat_sound": False, "sound_class": "unusable_ambient", "reason": "low_action_clarity", "metrics": metrics}


def analyze_subsegment_nat_sound(
    video_path: Optional[Union[str, Path]],
    start_sec: float,
    end_sec: float,
    *,
    ffmpeg_bin: Optional[str] = None,
    sr: int = 16000,
    precomputed_audio: Optional[Any] = None,
) -> Dict[str, Any]:
    """提取视频子段 `[start_sec, end_sec]` 的原始现场声并判定 `has_usable_nat_sound`。"""
    import numpy as np

    if precomputed_audio is not None:
        return analyze_nat_sound_signal(precomputed_audio, sr=sr)

    vp = Path(video_path) if video_path is not None else None
    span = max(0.0, float(end_sec) - float(start_sec))
    if vp is None or not vp.is_file() or vp.suffix.lower() in IMAGE_EXTS or span < 0.08:
        return analyze_nat_sound_signal(np.zeros(0, dtype=np.float32), sr=sr)

    ffmpeg = ffmpeg_bin or find_bin("ffmpeg")
    if not ffmpeg:
        return analyze_nat_sound_signal(np.zeros(0, dtype=np.float32), sr=sr)

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start_sec)):.3f}",
        "-i", str(vp),
        "-t", f"{min(span, 12.0):.3f}",
        "-vn", "-ac", "1", "-ar", str(int(sr)),
        "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False)
    except Exception:
        return analyze_nat_sound_signal(np.zeros(0, dtype=np.float32), sr=sr)

    raw = res.stdout or b""
    aligned_n = (len(raw) // 2) * 2
    if res.returncode != 0 or aligned_n < 128:
        return analyze_nat_sound_signal(np.zeros(0, dtype=np.float32), sr=sr)
    pcm = np.frombuffer(raw[:aligned_n], dtype=np.int16).astype(np.float32) / 32768.0
    return analyze_nat_sound_signal(pcm, sr=sr)


def _vlm_config() -> Dict[str, str]:
    return {
        "endpoint": str(os.environ.get("SVS_VLM_ENDPOINT") or "").strip(),
        "model": str(os.environ.get("SVS_VLM_MODEL") or "qwen2.5vl:7b").strip(),
        "key": str(os.environ.get("SVS_VLM_API_KEY") or "").strip(),
    }


def _vlm_describe(cfg: Dict[str, str], images: List[Path], hint: str) -> Optional[str]:
    """用 OpenAI 兼容的 /chat/completions 让视觉模型说一句画面内容（本地 Ollama 也是这个协议）。"""
    if not cfg.get("endpoint") or not images:
        return None
    content: List[Dict[str, Any]] = [{
        "type": "text",
        "text": (
            "用一句不超过 25 字的中文，说清这几帧画面里有什么（人/物/场景/动作），"
            "只描述看得见的，不要猜。素材文件名：" + hint
        ),
    }]
    for p in images[:3]:
        try:
            b64 = base64.b64encode(Path(p).read_bytes()).decode("ascii")
        except Exception:
            continue
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    body = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 80,
    }).encode("utf-8")
    url = cfg["endpoint"].rstrip("/") + "/chat/completions"
    req_headers: Dict[str, str] = {"Content-Type": "application/json"}
    if cfg.get("key"):
        req_headers["Authorization"] = f"Bearer {cfg['key']}"
    try:
        raw_bytes = http_request_bytes(url, data=body, headers=req_headers, method="POST", timeout=90)
        doc = json.loads(raw_bytes.decode("utf-8"))
        msg = (doc.get("choices") or [{}])[0].get("message") or {}
        txt = str(msg.get("content") or "").strip()
        return re.sub(r"\s+", "", txt)[:60] or None
    except Exception as exc:
        print(f"[tag-frames] [WARN] VLM 调用失败（{type(exc).__name__}）：{exc}")
        return None


def _vlm_describe_subsegment(
    cfg: Dict[str, str],
    images: List[Path],
    *,
    seg_id: str,
    hint: str,
) -> Optional[Dict[str, Any]]:
    """调用远程/本地 VLM 输出单子段结构化 JSON（subject / action / scene_type / description / tags）。"""
    if not cfg.get("endpoint") or not images:
        return None
    prompt = (
        f"请只描述看得见的画面，不要猜测。返回严格 JSON 对象（不要 markdown 代码块），包含字段："
        f'subject(核心主体)、action(正在发生的动作)、scene_type(closeup/medium/wide/detail/process 之一)、'
        f'description(不超过28字中文画面描述)、tags(2-5个中文关键词列表)。子段编号：{seg_id}，素材：{hint}'
    )
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for p in images[:2]:
        try:
            b64 = base64.b64encode(Path(p).read_bytes()).decode("ascii")
        except Exception:
            continue
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    if len(content) <= 1:
        return None
    body = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 180,
    }).encode("utf-8")
    url = cfg["endpoint"].rstrip("/") + "/chat/completions"
    req_headers_sub: Dict[str, str] = {"Content-Type": "application/json"}
    if cfg.get("key"):
        req_headers_sub["Authorization"] = f"Bearer {cfg['key']}"
    try:
        raw_bytes = http_request_bytes(url, data=body, headers=req_headers_sub, method="POST", timeout=90)
        doc = json.loads(raw_bytes.decode("utf-8"))
        msg = (doc.get("choices") or [{}])[0].get("message") or {}
        raw_txt = str(msg.get("content") or "").strip()
    except Exception as exc:
        print(f"[tag-frames] [WARN] VLM 子段调用失败（{seg_id}: {type(exc).__name__}）：{exc}")
        return None

    m_json = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
    if m_json:
        try:
            parsed = json.loads(m_json.group(0))
            if isinstance(parsed, dict):
                return {
                    "seg_id": seg_id,
                    "subject": str(parsed.get("subject") or "").strip()[:30],
                    "action": str(parsed.get("action") or "").strip()[:30],
                    "scene_type": str(parsed.get("scene_type") or "").strip()[:24],
                    "description": str(parsed.get("description") or parsed.get("summary") or "").strip()[:80],
                    "tags": [str(t).strip() for t in (parsed.get("tags") or []) if str(t).strip()][:8],
                }
        except Exception:
            pass
    clean_txt = re.sub(r"\s+", " ", raw_txt).strip()[:80]
    if not clean_txt:
        return None
    return {
        "seg_id": seg_id,
        "subject": "",
        "action": "",
        "scene_type": "",
        "description": clean_txt,
        "tags": [],
    }


def _label_font(size: int = 22):
    """格子角标字体：找得到就用系统字体，找不到退默认（角标看不清但不会崩）。"""
    try:
        from PIL import ImageFont

        for p in (
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ):
            if Path(p).is_file():
                return ImageFont.truetype(p, size)
        return ImageFont.load_default()
    except Exception:
        return None


def build_grids(
    results: List[Dict[str, Any]],
    out_dir: Path,
    cell_w: int = 220,
    cols: int = 6,
    max_cells: int = 48,
) -> List[Dict[str, Any]]:
    """把抽出来的帧拼成带编号的拼版图。

    优先按子段清晰编号（如 `clip01-seg02`）标格，同时兼容仅有传统 `frame_paths` 的输入（`000-0`）。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return []

    cells: List[Dict[str, Any]] = []
    for ci, r in enumerate(results):
        subsegs = r.get("subsegments") or []
        used_sub = False
        for seg in subsegs:
            if not isinstance(seg, dict):
                continue
            fp_raw = str(seg.get("frame_path") or "").strip()
            p = Path(fp_raw) if fp_raw else None
            if p is not None and p.is_file():
                used_sub = True
                cells.append({
                    "label": str(seg.get("seg_id") or f"clip{ci + 1:02d}-seg01"),
                    "seg_id": str(seg.get("seg_id") or ""),
                    "path": str(p),
                    "file": str(r.get("file") or ""),
                    "t": float(seg.get("peak_sec", seg.get("start_sec", 0.0))),
                    "start_sec": float(seg.get("start_sec", 0.0)),
                    "end_sec": float(seg.get("end_sec", 0.0)),
                    "peak_sec": float(seg.get("peak_sec", 0.0)),
                })
        if not used_sub:
            for fi, fd in enumerate(r.get("frame_paths") or []):
                p = Path(str(fd.get("path") or ""))
                if p.is_file():
                    lbl = str(fd.get("seg_id") or fd.get("label") or f"{ci:03d}-{fi}")
                    cells.append({
                        "label": lbl,
                        "seg_id": str(fd.get("seg_id") or ""),
                        "path": str(p),
                        "file": str(r.get("file") or ""),
                        "t": fd.get("t", 0.0),
                    })
    if not cells:
        return []

    font = _label_font(18)
    bar_h = 26
    grids_dir = out_dir / "grids"
    grids_dir.mkdir(parents=True, exist_ok=True)
    manif: List[Dict[str, Any]] = []
    for gi in range(0, len(cells), max_cells):
        chunk = cells[gi : gi + max_cells]
        thumbs = []
        for c in chunk:
            try:
                im = Image.open(c["path"]).convert("RGB")
            except Exception:
                continue
            h = max(1, int(round(im.height * (cell_w / float(im.width)))))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            thumbs.append((c, im.resize((cell_w, h), resample)))
        if not thumbs:
            continue
        rows = (len(thumbs) + cols - 1) // cols
        cell_h = max(t[1].height for t in thumbs) + bar_h
        sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (18, 18, 18))
        draw = ImageDraw.Draw(sheet)
        for k, (c, im) in enumerate(thumbs):
            cx = (k % cols) * cell_w
            cy = (k // cols) * cell_h
            sheet.paste(im, (cx, cy + bar_h))
            draw.rectangle([cx, cy, cx + cell_w - 1, cy + bar_h - 1], fill=(0, 0, 0))
            draw.text((cx + 6, cy + 4), c["label"], fill=(255, 235, 60), font=font)
        gp = grids_dir / f"grid_{len(manif) + 1:02d}.jpg"
        sheet.save(gp, quality=88)
        manif.append({"path": str(gp), "cells": [c for c, _ in thumbs]})

    if manif:
        write_json(grids_dir / "grid_map.json", {"grids": manif, "total_cells": len(cells)})
    return manif


def _aggregate_clip_physical_meta(subsegments: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从子段物理客观元数据汇总 clip 级顶层字段，直接供 step4 与 step8 消费。"""
    import numpy as np

    if not subsegments:
        return {
            "has_face": False,
            "face_max_ratio": 0.0,
            "face_area_ratio": 0.0,
            "mouth_open_ratio": 0.0,
            "mouth_open_ratio_mean": 0.0,
            "mouth_open_var": 0.0,
            "talking_face_detected": False,
            "has_usable_nat_sound": False,
            "best_peak_sec": 0.0,
        }

    face_ratios = [float(s.get("face_max_ratio") or 0.0) for s in subsegments]
    face_area_vals = [float(s.get("face_area_ratio", s.get("face_max_ratio") or 0.0)) for s in subsegments if s.get("has_face")]
    mar_vals = [float(s.get("mouth_open_ratio") or 0.0) for s in subsegments if s.get("has_face")]
    var_vals = [float(s.get("mouth_open_var") or 0.0) for s in subsegments]
    best_seg = max(subsegments, key=lambda s: float(s.get("peak_motion_energy") or 0.0))
    mar_mean = round(float(np.mean(mar_vals)), 4) if mar_vals else 0.0

    return {
        "has_face": any(bool(s.get("has_face")) for s in subsegments),
        "face_max_ratio": round(max(face_ratios), 4) if face_ratios else 0.0,
        "face_area_ratio": round(float(np.mean(face_area_vals)), 4) if face_area_vals else 0.0,
        "mouth_open_ratio": mar_mean,
        "mouth_open_ratio_mean": mar_mean,
        "mouth_open_var": round(max(var_vals), 6) if var_vals else 0.0,
        "talking_face_detected": any(bool(s.get("talking_face_detected")) for s in subsegments),
        "has_usable_nat_sound": any(bool(s.get("has_usable_nat_sound")) for s in subsegments),
        "best_peak_sec": round(float(best_seg.get("peak_sec") or 0.0), 3),
    }


def build_subsegment_tasks(clips: List[Dict[str, Any]]) -> Dict[str, Any]:
    """构建升级版大模型视觉标引任务包（100% 保留原有 `clips[].frames` 并新增子段 `subsegments` 结构）。"""
    import vision_agent as VA

    tasks: List[Dict[str, Any]] = []
    for idx, c in enumerate(clips, start=1):
        frames = []
        for f in c.get("frame_paths") or []:
            if isinstance(f, dict):
                row_f: Dict[str, Any] = {
                    "path": str(f.get("path") or ""),
                    "t": round(float(f.get("t") or 0.0), 2),
                }
                if f.get("seg_id"):
                    row_f["seg_id"] = str(f["seg_id"])
                frames.append(row_f)
            else:
                frames.append({"path": str(f), "t": 0.0})

        sub_tasks: List[Dict[str, Any]] = []
        for seg in c.get("subsegments") or []:
            if not isinstance(seg, dict):
                continue
            sub_tasks.append({
                "seg_id": str(seg.get("seg_id") or ""),
                "start_sec": round(float(seg.get("start_sec") or 0.0), 3),
                "end_sec": round(float(seg.get("end_sec") or 0.0), 3),
                "peak_sec": round(float(seg.get("peak_sec") or 0.0), 3),
                "frame_path": str(seg.get("frame_path") or ""),
                "has_face": bool(seg.get("has_face", False)),
                "talking_face_detected": bool(seg.get("talking_face_detected", False)),
                "has_usable_nat_sound": bool(seg.get("has_usable_nat_sound", False)),
                "ask": "按帧编号填写该子段结构化描述：subject(主体)、action(动作)、scene_type(景别/场景类型)、description(一句话画面事实)、tags(关键词)。只写看得见的，不要猜。",
            })

        tasks.append({
            "clip_id": str(c.get("clip_id") or f"clip{idx:02d}"),
            "file": str(c.get("file") or ""),
            "path": str(c.get("path") or ""),
            "duration_sec": round(float(c.get("duration_sec") or 0.0), 2),
            "frames": frames,
            "subsegments": sub_tasks,
            "ask": (
                "这段画面在拍什么？请优先按 subsegments 的 seg_id（如 clip01-seg01）逐段填写 "
                "subject / action / scene_type / description / tags，并给整条素材一句 summary；"
                "画面里的门头/价目/包装上的字一并抄下来，不要编看不清的东西。"
            ),
        })

    return {
        "step": "vision_tasks",
        "schema_version": "2.0",
        "engine": "agent",
        "how_to_fill": (
            f"把每段或拼版图交给大模型（或 Agent 的视觉能力）看，结论写进 {VA.LABELS_NAME}："
            '{"clips":[{"file","summary","tags","evidence","subsegments":[{"seg_id","subject","action","scene_type","description","tags"}]}]}，'
            "然后运行 tag_frames.py --apply --out <同一目录>"
        ),
        "clips": tasks,
    }


def write_subsegment_tasks(out_dir: Path, clips: List[Dict[str, Any]]) -> Path:
    import vision_agent as VA

    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / VA.TASKS_NAME
    p.write_text(json.dumps(build_subsegment_tasks(clips), ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def _normalize_labels_payload(labels: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """解析 00_vision_labels.json：同时兼容旧版 clip 级格式、新版嵌套 subsegments 与平铺 seg_id 映射。"""
    by_file: Dict[str, Dict[str, Any]] = {}
    by_seg_id: Dict[str, Dict[str, Any]] = {}

    def _clean_sub(raw: Dict[str, Any], fallback_id: str = "") -> Dict[str, Any]:
        sid = str(raw.get("seg_id") or fallback_id or "").strip()
        desc = str(raw.get("description") or raw.get("summary") or "").strip()
        subj = str(raw.get("subject") or "").strip()
        act = str(raw.get("action") or "").strip()
        stype = str(raw.get("scene_type") or raw.get("shot_type") or "").strip()
        tags = [str(t).strip() for t in (raw.get("tags") or raw.get("semantic_tags") or []) if str(t).strip()]
        if not desc and (subj or act):
            desc = "，".join(x for x in (subj, act) if x)
        return {
            "seg_id": sid,
            "subject": subj,
            "action": act,
            "scene_type": stype,
            "description": desc,
            "tags": tags,
        }

    # 支持顶层直接给 subsegments / segments 列表或字典
    top_subs = labels.get("subsegments") or labels.get("segments")
    if isinstance(top_subs, dict):
        for sid_k, raw_v in top_subs.items():
            if isinstance(raw_v, dict):
                norm = _clean_sub(raw_v, fallback_id=str(sid_k))
                if norm["seg_id"]:
                    by_seg_id[norm["seg_id"]] = norm
            elif isinstance(raw_v, str) and raw_v.strip():
                by_seg_id[str(sid_k)] = _clean_sub({"description": raw_v.strip()}, fallback_id=str(sid_k))
    elif isinstance(top_subs, list):
        for raw_v in top_subs:
            if isinstance(raw_v, dict):
                norm = _clean_sub(raw_v)
                if norm["seg_id"]:
                    by_seg_id[norm["seg_id"]] = norm

    raw_clips = labels.get("clips") or []
    clip_iter: List[Dict[str, Any]] = []
    if isinstance(raw_clips, dict):
        for fn_k, raw_v in raw_clips.items():
            if isinstance(raw_v, dict):
                clip_iter.append({"file": str(fn_k), **raw_v})
    elif isinstance(raw_clips, list):
        clip_iter = [c for c in raw_clips if isinstance(c, dict)]

    for c in clip_iter:
        name = str(c.get("file") or c.get("filename") or "").strip()
        sub_map: Dict[str, Dict[str, Any]] = {}
        c_subs = c.get("subsegments") or c.get("segments") or []
        if isinstance(c_subs, dict):
            for sid_k, raw_v in c_subs.items():
                if isinstance(raw_v, dict):
                    norm = _clean_sub(raw_v, fallback_id=str(sid_k))
                    if norm["seg_id"]:
                        sub_map[norm["seg_id"]] = norm
                        by_seg_id[norm["seg_id"]] = norm
        elif isinstance(c_subs, list):
            for raw_v in c_subs:
                if isinstance(raw_v, dict):
                    norm = _clean_sub(raw_v)
                    if norm["seg_id"]:
                        sub_map[norm["seg_id"]] = norm
                        by_seg_id[norm["seg_id"]] = norm
        if name:
            by_file[name] = {
                "summary": str(c.get("summary") or c.get("description") or "").strip(),
                "tags": [str(t).strip() for t in (c.get("tags") or c.get("semantic_tags") or []) if str(t).strip()],
                "evidence": [str(e).strip() for e in (c.get("evidence") or []) if str(e).strip()],
                "subsegments": sub_map,
            }

    return by_file, by_seg_id


def _clean_subsegment_for_visual_index(seg: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "seg_id": str(seg.get("seg_id") or ""),
        "start_sec": round(float(seg.get("start_sec") or 0.0), 3),
        "end_sec": round(float(seg.get("end_sec") or 0.0), 3),
        "peak_sec": round(float(seg.get("peak_sec") or 0.0), 3),
        "description": str(seg.get("description") or "").strip(),
        "subject": str(seg.get("subject") or "").strip(),
        "action": str(seg.get("action") or "").strip(),
        "scene_type": str(seg.get("scene_type") or "").strip(),
        "has_face": bool(seg.get("has_face", False)),
        "face_max_ratio": round(float(seg.get("face_max_ratio") or 0.0), 4),
        "mouth_open_ratio": round(float(seg.get("mouth_open_ratio") or 0.0), 4),
        "mouth_open_var": round(float(seg.get("mouth_open_var") or 0.0), 6),
        "talking_face_detected": bool(seg.get("talking_face_detected", False)),
        "has_usable_nat_sound": bool(seg.get("has_usable_nat_sound", False)),
    }
    if seg.get("tags"):
        out["tags"] = [str(t).strip() for t in seg["tags"] if str(t).strip()][:8]
    if seg.get("nat_sound_class"):
        out["nat_sound_class"] = str(seg["nat_sound_class"])
    return out


def write_structured_visual_index(
    out_dir: Path,
    dest: Optional[Path] = None,
    *,
    engine_tag: str = "agent",
) -> Optional[Path]:
    """将合并后的 `00_frame_semantics.json` 写出为完整向后兼容的 `00_visual_index.json`（含 `subsegments` 与物理字段）。"""
    import vision_agent as VA

    sem_p = out_dir / VA.SEMANTICS_NAME
    if not sem_p.is_file():
        return None
    try:
        sem = json.loads(sem_p.read_text(encoding="utf-8"))
    except Exception:
        return None

    allowed_engines = {"agent", "vlm"}
    clips_out: List[Dict[str, Any]] = []
    for c in sem.get("clips") or []:
        if not isinstance(c, dict):
            continue
        c_eng = str(c.get("vision_engine") or "")
        if c_eng not in allowed_engines:
            continue
        tags = [str(t).strip() for t in (c.get("scene_tags_zh") or []) if str(t).strip()]
        summary = str(c.get("vlm_description") or "").strip()
        raw_subs = [s for s in (c.get("subsegments") or []) if isinstance(s, dict)]
        clean_subs = [_clean_subsegment_for_visual_index(s) for s in raw_subs]
        if not summary:
            sub_descs = [s["description"] for s in clean_subs if s.get("description")]
            if sub_descs:
                summary = "；".join(dict.fromkeys(sub_descs))[:160]
        if not tags and not summary and not any(s.get("description") for s in clean_subs):
            continue

        phys = _aggregate_clip_physical_meta(raw_subs) if raw_subs else {
            "has_face": bool(c.get("has_face", False)),
            "face_max_ratio": round(float(c.get("face_max_ratio") or 0.0), 4),
            "face_area_ratio": round(float(c.get("face_area_ratio", c.get("face_max_ratio") or 0.0)), 4),
            "mouth_open_ratio": round(float(c.get("mouth_open_ratio") or 0.0), 4),
            "mouth_open_ratio_mean": round(float(c.get("mouth_open_ratio_mean", c.get("mouth_open_ratio") or 0.0)), 4),
            "mouth_open_var": round(float(c.get("mouth_open_var") or 0.0), 6),
            "talking_face_detected": bool(c.get("talking_face_detected", False)),
            "has_usable_nat_sound": bool(c.get("has_usable_nat_sound", False)),
            "best_peak_sec": round(float(c.get("best_peak_sec") or 0.0), 3),
        }

        source_lbl = "vlm_frames" if c_eng == "vlm" else "agent_frames"
        entry: Dict[str, Any] = {
            "filename": str(c.get("file") or ""),
            "semantic_tags": tags[:10],
            "tags": tags[:10],
            "description": summary,
            "visual_indexed": True,
            "source": source_lbl,
            "has_face": phys["has_face"],
            "face_max_ratio": phys["face_max_ratio"],
            "face_area_ratio": phys["face_area_ratio"],
            "mouth_open_ratio": phys["mouth_open_ratio"],
            "mouth_open_ratio_mean": phys["mouth_open_ratio_mean"],
            "mouth_open_var": phys["mouth_open_var"],
            "talking_face_detected": phys["talking_face_detected"],
            "has_usable_nat_sound": phys["has_usable_nat_sound"],
            "best_peak_sec": phys["best_peak_sec"],
            "subsegments": clean_subs,
        }
        if c.get("duration_sec") is not None:
            entry["duration_sec"] = round(float(c.get("duration_sec") or 0.0), 2)
        if c.get("frames"):
            entry["frames_seen"] = int(c.get("frames") or 0)
        if c.get("agent_evidence"):
            entry["evidence"] = list(c["agent_evidence"])[:6]
        clips_out.append(entry)

    if not clips_out:
        return None

    out_doc = {
        "step": "visual_index",
        "schema_version": "2.0",
        "engine": str(sem.get("engine") or engine_tag),
        "clips": clips_out,
    }
    dst = dest or (out_dir / VISUAL_INDEX_NAME)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(out_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return dst


def apply_vision_labels(
    out_dir: Path,
    labels: Optional[Dict[str, Any]] = None,
    *,
    engine_tag: str = "agent",
) -> Dict[str, Any]:
    """把大模型（Agent / VLM）判定并入 `00_frame_semantics.json`、《素材说明》与结构化 `00_visual_index.json`。"""
    import vision_agent as VA

    labels_doc = labels if labels is not None else VA.load_labels(out_dir)
    by_file, by_seg_id = _normalize_labels_payload(labels_doc or {})
    sem_p = out_dir / VA.SEMANTICS_NAME
    sem: Dict[str, Any] = {}
    if sem_p.is_file():
        try:
            sem = json.loads(sem_p.read_text(encoding="utf-8"))
        except Exception:
            sem = {}

    clips = list(sem.get("clips") or [])
    hit = 0
    subsegments_judged = 0
    missing: List[str] = []

    for c in clips:
        name = str(c.get("file") or "")
        lab = by_file.get(name)
        c_sub_map = dict((lab or {}).get("subsegments") or {})
        raw_subs = [s for s in (c.get("subsegments") or []) if isinstance(s, dict)]

        seg_hits_here = 0
        agg_descs: List[str] = []
        agg_tags: List[str] = []

        for seg in raw_subs:
            sid = str(seg.get("seg_id") or "")
            slab = c_sub_map.get(sid) or by_seg_id.get(sid)
            if slab:
                seg_hits_here += 1
                subsegments_judged += 1
                if slab.get("subject"):
                    seg["subject"] = slab["subject"]
                if slab.get("action"):
                    seg["action"] = slab["action"]
                if slab.get("scene_type"):
                    seg["scene_type"] = slab["scene_type"]
                if slab.get("description"):
                    seg["description"] = slab["description"]
                if slab.get("tags"):
                    seg["tags"] = list(slab["tags"])
                if seg.get("description"):
                    agg_descs.append(str(seg["description"]))
                for t in seg.get("tags") or []:
                    if t not in agg_tags:
                        agg_tags.append(t)
                for tok in (seg.get("subject"), seg.get("action")):
                    if tok and len(str(tok)) <= 10 and str(tok) not in agg_tags:
                        agg_tags.append(str(tok))

        # 若仅有老格式顶层 summary 而无逐子段标签，也向后兼容回填到未描述的子段
        top_summary = str((lab or {}).get("summary") or "").strip()
        top_tags = list((lab or {}).get("tags") or [])
        top_ev = list((lab or {}).get("evidence") or [])
        if not lab and seg_hits_here == 0:
            c["vision_engine"] = "pending_agent"
            missing.append(name)
            continue

        if not top_summary and agg_descs:
            top_summary = "；".join(dict.fromkeys(agg_descs))[:160]
        if top_summary and seg_hits_here == 0 and raw_subs:
            for seg in raw_subs:
                if not str(seg.get("description") or "").strip():
                    seg["description"] = top_summary

        merged_tags: List[str] = []
        for t in top_tags + agg_tags:
            ts = str(t).strip()
            if ts and ts not in merged_tags:
                merged_tags.append(ts)

        hit += 1
        c["vision_engine"] = engine_tag
        c["vlm_description"] = top_summary
        if merged_tags:
            c["scene_tags_zh"] = merged_tags[:12]
            try:
                from vision_scene_labels import tag_groups

                c["scene_tag_groups"] = tag_groups(merged_tags[:12])
            except Exception:
                pass
        if top_ev:
            c["agent_evidence"] = top_ev
        elif seg_hits_here > 0:
            c["agent_evidence"] = [
                f"{s.get('seg_id')}: {s.get('description')}"
                for s in raw_subs
                if s.get("description")
            ][:6]
        if raw_subs:
            c["subsegments"] = raw_subs
            c.update(_aggregate_clip_physical_meta(raw_subs))
        c["suggested_note"] = (
            "、".join([top_summary] + merged_tags[:3])[:80]
            if top_summary
            else ("、".join(merged_tags[:5])[:80] if merged_tags else "")
        )

    sem["engine"] = engine_tag
    sem["schema_version"] = "2.0"
    sem["clips"] = clips
    sem["agent_judged"] = hit
    sem["subsegments_judged"] = subsegments_judged
    out_dir.mkdir(parents=True, exist_ok=True)
    sem_p.write_text(json.dumps(sem, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = ["# 一行一条：文件名 + 一句画面内容（大模型判定结果，改两个字就准了）"]
    for c in clips:
        name = str(c.get("file") or "")
        note = str(c.get("suggested_note") or "")
        lines.append(f"{name} {note}".rstrip() if note else f"{name}  （待 Agent 判定）")
    (out_dir / VA.NOTES_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")

    vi = write_structured_visual_index(out_dir, engine_tag=engine_tag)
    return {
        "clips": hit,
        "total": len(clips),
        "subsegments_judged": subsegments_judged,
        "missing": missing,
        "visual_index": str(vi) if vi else "",
    }


def _process_single_clip(
    idx: int,
    src: Path,
    *,
    ffmpeg: str,
    frames_root: Path,
    frames_per_clip: int,
    sample_fps: float = 4.0,
    min_subseg_sec: float = 1.2,
    max_subseg_sec: float = 6.0,
    skip_physical_meta: bool = False,
) -> Dict[str, Any]:
    """对单条素材执行物理子段切分、动作峰值抽帧、人脸唇动采样与现场声质量评估。"""
    import vision_agent as VA

    clip_num = idx + 1
    clip_id = f"clip{clip_num:02d}"
    probe = ffprobe_media(src) or {}
    dur = media_duration_sec(probe)
    keep = frames_root / f"{idx:03d}_{VA.slug_of(src.name)}"
    keep.mkdir(parents=True, exist_ok=True)

    is_image = src.suffix.lower() in IMAGE_EXTS
    seg_res = segment_clip_subsegments(
        src,
        duration_sec=dur if not is_image else 0.0,
        clip_index=clip_num,
        sample_fps=sample_fps,
        min_subseg_sec=min_subseg_sec,
        max_subseg_sec=max_subseg_sec,
        ffmpeg_bin=ffmpeg,
    )
    raw_subs = list(seg_res.get("subsegments") or [])

    frame_paths: List[Dict[str, Any]] = []
    enriched_subs: List[Dict[str, Any]] = []

    for seg in raw_subs:
        sid = str(seg.get("seg_id") or f"{clip_id}-seg01")
        s0 = float(seg.get("start_sec") or 0.0)
        s1 = float(seg.get("end_sec") or s0)
        pk = float(seg.get("peak_sec") or ((s0 + s1) * 0.5))

        peak_dst = keep / f"{sid}_peak.jpg"
        peak_p = _extract_frame_at(ffmpeg, src, pk, peak_dst)
        if peak_p is not None:
            frame_paths.append({
                "path": str(peak_p),
                "t": round(pk, 2),
                "seg_id": sid,
                "label": sid,
            })

        sample_frame_paths: List[Path] = []
        if peak_p is not None:
            sample_frame_paths.append(peak_p)

        if not skip_physical_meta and not is_image and (s1 - s0) >= 0.4:
            # 子段内补抽首/尾侧帧用于唇动方差计算（每段 2-3 帧，临时使用后清理以免污染目录）
            span_s = s1 - s0
            extra_ts = [round(s0 + span_s * 0.20, 3), round(s0 + span_s * 0.80, 3)]
            with tempfile.TemporaryDirectory(prefix="svs_tf_face_") as ftd:
                ftd_p = Path(ftd)
                face_frames: List[Path] = []
                for ek, ets in enumerate(extra_ts):
                    ep = _extract_frame_at(ffmpeg, src, ets, ftd_p / f"{sid}_s{ek}.jpg")
                    if ep is not None:
                        face_frames.append(ep)
                if peak_p is not None:
                    face_frames.insert(1 if len(face_frames) >= 2 else len(face_frames), peak_p)
                face_meta = analyze_subsegment_faces(face_frames)
        elif not skip_physical_meta and sample_frame_paths:
            face_meta = analyze_subsegment_faces(sample_frame_paths)
        else:
            face_meta = {
                "has_face": False,
                "face_max_ratio": 0.0,
                "face_area_ratio": 0.0,
                "mouth_open_ratio": 0.0,
                "mouth_open_var": 0.0,
                "mouth_active_frame_ratio": 0.0,
                "talking_face_detected": False,
                "vision_backend": "skipped",
            }

        if not skip_physical_meta and not is_image:
            nat_meta = analyze_subsegment_nat_sound(src, s0, s1, ffmpeg_bin=ffmpeg)
        else:
            nat_meta = {"has_usable_nat_sound": False, "sound_class": "no_audio", "metrics": {}}

        enriched_subs.append({
            **seg,
            "frame_path": str(peak_p) if peak_p is not None else "",
            "description": "",
            "subject": "",
            "action": "",
            "scene_type": "",
            "tags": [],
            "has_face": bool(face_meta.get("has_face", False)),
            "face_max_ratio": float(face_meta.get("face_max_ratio") or 0.0),
            "face_area_ratio": float(face_meta.get("face_area_ratio") or 0.0),
            "mouth_open_ratio": float(face_meta.get("mouth_open_ratio") or 0.0),
            "mouth_open_var": float(face_meta.get("mouth_open_var") or 0.0),
            "talking_face_detected": bool(face_meta.get("talking_face_detected", False)),
            "has_usable_nat_sound": bool(nat_meta.get("has_usable_nat_sound", False)),
            "nat_sound_class": str(nat_meta.get("sound_class") or "no_audio"),
            "nat_sound_metrics": dict(nat_meta.get("metrics") or {}),
        })

    # 若子段峰值帧不足（例如短片只有 1 段但请求了多帧且需要传统帧预览），按需兜底抽帧
    if not frame_paths:
        fallback_frames = _extract_frames(ffmpeg, src, dur, max(1, frames_per_clip), keep)
        if not fallback_frames:
            return {
                "clip_id": clip_id,
                "file": src.name,
                "path": str(src),
                "duration_sec": round(dur, 2),
                "frames": 0,
                "subsegments": enriched_subs,
                "error": "抽帧失败",
            }
        n_fb = len(fallback_frames)
        for k, fp in enumerate(fallback_frames):
            frame_paths.append({
                "path": str(fp),
                "t": round(dur * (k + 0.5) / n_fb, 2) if dur > 0 else 0.0,
                "seg_id": f"{clip_id}-seg01",
                "label": f"{clip_id}-seg01",
            })
        if enriched_subs and not enriched_subs[0].get("frame_path"):
            enriched_subs[0]["frame_path"] = str(fallback_frames[0])

    phys_agg = _aggregate_clip_physical_meta(enriched_subs)
    base: Dict[str, Any] = {
        "clip_id": clip_id,
        "file": src.name,
        "path": str(src),
        "duration_sec": round(dur, 2),
        "frames": len(frame_paths),
        "frame_paths": frame_paths,
        "frames_dir": str(keep),
        "segmentation_backend": seg_res.get("backend", "numpy"),
        "scene_cuts_sec": list(seg_res.get("scene_cuts_sec") or []),
        "subsegments": enriched_subs,
        **phys_agg,
    }
    if not is_image and dur <= 0:
        base["error"] = "duration_unknown"
    return base


def main() -> None:
    ap = argparse.ArgumentParser(description="子时间段物理切镜 + 抽密帧 + 交大模型结构化标引（默认不本地猜）")
    ap.add_argument("--input-dir", help="素材目录")
    ap.add_argument("--out", required=True, help="输出目录（建议放在 _SVS工作区/ 或项目目录下）")
    ap.add_argument(
        "--engine",
        choices=["agent", "vlm", "local"],
        default="agent",
        help="agent（默认）=抽帧后交宿主大模型/Agent 判定；vlm=直连 SVS_VLM_ENDPOINT 结构化标引；local=本地分类兜底（需 --i-accept-local）",
    )
    ap.add_argument(
        "--i-accept-local",
        action="store_true",
        help="明确同意用本地分类兜底（结果会打降级标记，且不知道画面在讲什么）",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="把 00_vision_labels.json 里大模型的判定并进结果、《素材说明》与 00_visual_index.json",
    )
    ap.add_argument("--labels", default="", help="判定文件路径（默认 <out>/00_vision_labels.json）")
    ap.add_argument("--frames-per-clip", type=int, default=6, help="兜底每段抽几帧（默认 6，长的建议 10–12）")
    ap.add_argument("--workers", type=int, default=0, help="并发线程数（默认按机器负载自适应）")
    ap.add_argument("--vlm", action="store_true", help="local 模式下额外用 VLM 描述（需 SVS_VLM_ENDPOINT）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 段（试跑用）")
    ap.add_argument(
        "--no-grids",
        action="store_true",
        help="不拼判定拼版图（默认会拼：每格左上角为子段编号如 clip01-seg02）",
    )
    ap.add_argument("--cell-width", type=int, default=220, help="拼版图每格宽度（像素）")
    ap.add_argument(
        "--exclude-dirs",
        default="",
        help="跳过这些目录（逗号分隔，如 口播,音频）：口播是 A-roll，不需要画面配镜判定",
    )
    ap.add_argument("--sample-fps", type=float, default=4.0, help="物理切镜与动作峰值采样帧率（默认 4.0）")
    ap.add_argument("--min-subseg-sec", type=float, default=1.2, help="子段最短时长（秒，默认 1.2）")
    ap.add_argument("--max-subseg-sec", type=float, default=6.0, help="单镜超长细分上限（秒，默认 6.0）")
    ap.add_argument("--skip-physical-meta", action="store_true", help="跳过人脸唇动与现场声分析（仅做切镜抽帧）")
    args = ap.parse_args()

    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    import vision_agent as VA

    if args.apply:
        labels_doc = VA.load_labels(out_dir, Path(args.labels) if args.labels else None) or None
        rep = apply_vision_labels(out_dir, labels_doc, engine_tag="agent")
        print(
            f"[tag-frames] 大模型判定已并入：{rep['clips']}/{rep['total']} 段"
            + (f"（含 {rep['subsegments_judged']} 个子时间段）" if rep.get("subsegments_judged") else "")
        )
        if rep.get("visual_index"):
            print(f"[tag-frames] 配镜用的画面索引 -> {rep['visual_index']}")
        else:
            print("[tag-frames] 警告：没有任何一段拿到大模型判定，配镜将按「无画面依据」处理")
        if rep["missing"]:
            print(
                f"[tag-frames] 还有 {len(rep['missing'])} 段没判定（配镜时会被当成没依据）："
                + "、".join(rep["missing"][:5]) + ("…" if len(rep["missing"]) > 5 else "")
            )
        print(f"[tag-frames] 结果 -> {out_dir / VA.SEMANTICS_NAME}")
        print(f"[tag-frames] 说明草稿 -> {out_dir / VA.NOTES_NAME}")
        return

    if args.engine == "local" and not args.i_accept_local:
        print(VA.LOCAL_VISION_REFUSAL, file=sys.stderr)
        raise SystemExit(3)
    if not args.input_dir:
        ap.error("--input-dir 必填（--apply 模式除外）")

    src_dir = Path(args.input_dir).expanduser()
    exclude = tuple(x for x in str(args.exclude_dirs or "").replace("，", ",").split(",") if x.strip())
    files = _collect(src_dir, exclude_dirs=exclude)
    if args.limit:
        files = files[: args.limit]
    if not files:
        raise SystemExit(f"没找到素材：{src_dir}")
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise SystemExit("没找到 ffmpeg")

    if args.engine == "vlm":
        vlm_cfg = _vlm_config()
        if not vlm_cfg.get("endpoint"):
            print(
                "[tag-frames] vlm: not_configured — 请先配置环境变量 SVS_VLM_ENDPOINT（及可选 SVS_VLM_MODEL / SVS_VLM_API_KEY），"
                "或改用默认 --engine agent 交宿主大模型标引（严禁退回本地分类器冒充）。",
                file=sys.stderr,
            )
            raise SystemExit(4)

    workers = args.workers or _adaptive_workers(len(files))
    print(
        f"[tag-frames] {len(files)} 段素材 · 子时间段切镜+动作峰值标引 · "
        f"并发 {workers} · 引擎 {args.engine}"
    )

    frames_root = out_dir / "frames"

    def work(item: Tuple[int, Path]) -> Dict[str, Any]:
        idx, src = item
        return _process_single_clip(
            idx,
            src,
            ffmpeg=ffmpeg,
            frames_root=frames_root,
            frames_per_clip=args.frames_per_clip,
            sample_fps=args.sample_fps,
            min_subseg_sec=args.min_subseg_sec,
            max_subseg_sec=args.max_subseg_sec,
            skip_physical_meta=args.skip_physical_meta,
        )

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i, r in enumerate(ex.map(work, list(enumerate(files))), start=1):
            results.append(r)
            if i % 20 == 0 or i == len(files):
                print(f"[tag-frames] 子段分析与抽帧 {i}/{len(files)}")

    if args.engine == "agent":
        tasks_p = write_subsegment_tasks(out_dir, results)
        write_json(out_dir / VA.SEMANTICS_NAME, {
            "step": "frame_semantics",
            "schema_version": "2.0",
            "engine": "agent_pending",
            "input_dir": str(src_dir.resolve()),
            "frames_per_clip": args.frames_per_clip,
            "clips": [{k: v for k, v in r.items() if k != "frame_paths"} for r in results],
        })
        notes = ["# 一行一条：文件名 + 一句画面内容（等大模型判定后自动填，别手改也行）"]
        notes += [f"{r['file']}  （待 Agent 判定）" for r in results]
        (out_dir / VA.NOTES_NAME).write_text("\n".join(notes) + "\n", encoding="utf-8")
        total_subs = sum(len(r.get("subsegments") or []) for r in results)
        print(f"[tag-frames] 已切分 {total_subs} 个子段，抽取 {sum(int(r.get('frames') or 0) for r in results)} 帧 -> {frames_root}")
        if not args.no_grids:
            manif = build_grids(results, out_dir, cell_w=args.cell_width)
            if manif:
                print(
                    f"[tag-frames] 判定拼版 -> {len(manif)} 张（{out_dir / 'grids'}），"
                    "每格左上角为子段编号（如 clip01-seg02），逐张交给大模型看即可"
                )
        print(f"[tag-frames] 任务包 -> {tasks_p}")
        print(
            "[tag-frames] 下一步：把子段帧交给 Agent/大模型判，把结论写进 "
            f"{out_dir / VA.LABELS_NAME}，然后跑 --apply --out {out_dir}"
        )
        print("[tag-frames] 在你判定之前，配镜会明确标成『没有画面依据』，不会偷偷用文件名瞎配")
        return

    if args.engine == "vlm":
        vlm_cfg = _vlm_config()
        write_subsegment_tasks(out_dir, results)
        write_json(out_dir / VA.SEMANTICS_NAME, {
            "step": "frame_semantics",
            "schema_version": "2.0",
            "engine": "vlm_pending",
            "input_dir": str(src_dir.resolve()),
            "frames_per_clip": args.frames_per_clip,
            "clips": [{k: v for k, v in r.items() if k != "frame_paths"} for r in results],
        })
        if not args.no_grids:
            build_grids(results, out_dir, cell_w=args.cell_width)

        vlm_clips_labels: List[Dict[str, Any]] = []
        for r in results:
            seg_labels: List[Dict[str, Any]] = []
            for seg in r.get("subsegments") or []:
                fp_s = str(seg.get("frame_path") or "")
                if not fp_s or not Path(fp_s).is_file():
                    continue
                sid = str(seg.get("seg_id") or "")
                hint = f"{r['file']} [{sid} {seg.get('start_sec', 0.0):.1f}-{seg.get('end_sec', 0.0):.1f}s]"
                res_v = _vlm_describe_subsegment(vlm_cfg, [Path(fp_s)], seg_id=sid, hint=hint)
                if res_v:
                    seg_labels.append(res_v)
            if seg_labels:
                vlm_clips_labels.append({
                    "file": r["file"],
                    "summary": "；".join(dict.fromkeys(x["description"] for x in seg_labels if x.get("description")))[:160],
                    "tags": list(dict.fromkeys(t for x in seg_labels for t in (x.get("tags") or [])))[:10],
                    "subsegments": seg_labels,
                })
        labels_payload = {"engine": "vlm", "model": vlm_cfg["model"], "clips": vlm_clips_labels}
        write_json(out_dir / VA.LABELS_NAME, labels_payload)
        rep = apply_vision_labels(out_dir, labels_payload, engine_tag="vlm")
        print(
            f"[tag-frames] VLM 结构化标引完成：{rep['clips']}/{rep['total']} 段（{rep['subsegments_judged']} 个子段）"
        )
        if rep.get("visual_index"):
            print(f"[tag-frames] 配镜用的画面索引 -> {rep['visual_index']}")
        return

    # 本地兜底：用户明确同意过，结果打降级标记
    from vision_inspector import inspect_images
    from vision_scene_labels import labels_to_tags, tag_groups

    for r in results:
        frames = [Path(x["path"]) for x in (r.get("frame_paths") or [])]
        try:
            vis = inspect_images(frames) if frames else {}
        except Exception as exc:
            vis, r["note"] = {}, f"视觉识别不可用：{type(exc).__name__}"
        labels: List[Dict[str, Any]] = []
        ocr: List[str] = []
        for f in frames:
            v = vis.get(str(f)) or {}
            labels.extend(v.get("labels") or [])
            for t in v.get("texts") or []:
                s = str((t or {}).get("text") or "").strip()
                if s and s not in ocr:
                    ocr.append(s)
        tags, evidence = labels_to_tags(labels)
        desc = None
        if args.vlm:
            cfg = _vlm_config()
            desc = _vlm_describe(cfg, frames, r["file"])
            if desc is None and not cfg.get("endpoint"):
                r["note"] = (str(r.get("note") or "") + " vlm: not_configured").strip()
        r.update({
            "vision_engine": "user_accepted_local_fallback",
            "scene_tags_zh": tags,
            "scene_tag_groups": tag_groups(tags),
            "label_evidence": evidence[:10],
            "ocr_texts": ocr[:8],
            "vlm_description": desc,
            "suggested_note": "、".join([x for x in ([desc] if desc else []) + tags[:4] + ocr[:3] if x])[:60],
        })

    write_json(out_dir / VA.SEMANTICS_NAME, {
        "step": "frame_semantics",
        "schema_version": "2.0",
        "engine": "local_fallback",
        "engine_ack": "user_accepted_local_fallback",
        "warning": "本地分类只给物件级标签，不知道画面在讲什么；这不是大模型理解结果。",
        "input_dir": str(src_dir.resolve()),
        "clips": [{k: v for k, v in r.items() if k != "frame_paths"} for r in results],
    })
    lines = ["# 一行一条：文件名 + 一句画面内容（本地兜底标签，只作临时参考）"]
    for r in results:
        lines.append(f"{r['file']} {r.get('suggested_note') or ''}".rstrip())
    (out_dir / VA.NOTES_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("[tag-frames] 已按你的要求走本地兜底（结果打了降级标记）")
    print(f"[tag-frames] 结果 -> {out_dir / VA.SEMANTICS_NAME}")


def _adaptive_workers(n_items: int) -> int:
    """并发数按机器现状算，别把用户正在用的程序一起拖垮。"""
    try:
        from common import adaptive_workers
        return adaptive_workers(n_items, cap=8)
    except Exception:
        return max(1, min(4, os.cpu_count() or 2))


if __name__ == "__main__":
    main()
