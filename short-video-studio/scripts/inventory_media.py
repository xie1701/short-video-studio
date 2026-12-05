#!/usr/bin/env python3
"""
[入口 2：带素材进来] 深度素材盘点、分镜日志 (00_shot_log) 与多模态视觉索引融合脚本
v5 增强：
1. 单遍 4fps 像素流同时测算 BT.709 YAVG、1%/99% 极值分位、等面积归一化拉普拉斯锐度与 2D FFT 二阶稳度；
   修复 skip=True 甩镜/硬切帧奖励成 best_in_sec 与 TV-range Y=16 导致 ng 死分支的 Bug。
2. 直接解析双声道原生 PCM（detect L/R 无线麦单边失效、0dBFS 削波率、动态范围 p95-p10），防止嘈杂空镜误判 A-roll。
3. 复用 common.detect_vfr_hdr 与 common.get_cached_font；支持多时间点抽帧跑 Vision 防止首帧漏脸/漏物体。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    ALL_MEDIA_EXTS,
    AUDIO_EXTS,
    DELIVERABLE_META_RE,
    IMAGE_EXTS,
    MEDIA_EXTS,
    ensure_image_decodable,
    WORK_DIR_NAME,
    compute_bt709_luma,
    detect_vfr_hdr,
    estimate_task_eta,
    fast_media_fingerprint,
    ffprobe_media,
    find_bin,
    find_commercial_font,
    get_cached_font,
    is_voiceover_audio_file,
    maybe_reexec_in_venv,
    pick_preferred_audio_stream,
    media_duration_sec,
    parse_video_stream_geometry,
    read_json,
    rescue_stereo_channels,
    run_cmd,
    write_json,
)

_AROLL_DIR_HINTS = ("口播", "主讲", "人声", "说话", "aroll", "a_roll", "talk", "host", "speech")
_BROLL_DIR_HINTS = ("素材", "空镜", "特写", "环境", "补拍", "画面", "产品", "broll", "b_roll", "sucai", "cutaway")


def _collect_media_files_recursive(input_dir: Path) -> List[Path]:
    """递归扫描多级子目录中的全部视频素材（忽略隐藏目录与系统目录，按规范路径去重）。"""
    seen: set[str] = set()
    found: List[Path] = []
    if not input_dir.exists():
        return found
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(input_dir).parts
        if any(part.startswith(".") or part in ("__pycache__", WORK_DIR_NAME) for part in rel_parts):
            continue
        if p.suffix.lower() not in ALL_MEDIA_EXTS:
            continue
        if p.suffix.lower() in {".heic", ".heif"}:
            # iPhone 默认存 HEIC，ffmpeg 读不了；转一张 jpg 影子文件再走后面的流程
            ensure_image_decodable(p, cache_dir=input_dir / WORK_DIR_NAME / "decoded_images")
        if "benchmark" in p.name.lower():
            continue
        key = str(p.resolve())
        if key not in seen:
            seen.add(key)
            found.append(p)
    return found


def _collect_voiceover_audio_files(
    input_dir: Path,
    voiceover_path: Optional[Path] = None,
) -> List[Path]:
    """扫描独立纯音频主配音文件（排除 BGM/SFX 文件夹与配乐关键字），支持显式追加。"""
    seen: set[str] = set()
    found: List[Path] = []
    if voiceover_path is not None and voiceover_path.is_file() and voiceover_path.suffix.lower() in AUDIO_EXTS:
        key = str(voiceover_path.resolve())
        seen.add(key)
        found.append(voiceover_path)
    if input_dir.exists():
        for p in sorted(input_dir.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(input_dir).parts
            if any(part.startswith(".") or part in ("__pycache__", WORK_DIR_NAME) for part in rel_parts):
                continue
            if "benchmark" in p.name.lower():
                continue
            if not is_voiceover_audio_file(p):
                continue
            key = str(p.resolve())
            if key not in seen:
                seen.add(key)
                found.append(p)
    return found


def _folder_role_hint(path: Path, root_dir: Optional[Path] = None) -> Optional[str]:
    """基于文件所在子目录名给出强角色先验（例如 口播/ vs 素材/空镜/）。"""
    parts: List[str] = []
    if root_dir is not None:
        try:
            parts = list(path.resolve().relative_to(root_dir.resolve()).parts[:-1])
        except Exception:
            parts = [path.parent.name]
    else:
        parts = [path.parent.name]
    joined = "/".join(parts).lower()
    if any(k in joined for k in _BROLL_DIR_HINTS):
        return "b_roll_candidate"
    if any(k in joined for k in _AROLL_DIR_HINTS):
        return "a_roll_candidate"
    return None

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np
from PIL import Image, ImageDraw, ImageOps
from vision_inspector import compute_laplacian_sharpness, inspect_images


_LOCAL_VISION_WARNED = False


def _local_vision_allowed() -> bool:
    """本地分类只在你明确说了 SVS_LOCAL_VISION=1 时才用于语义判断。"""
    global _LOCAL_VISION_WARNED
    if os.environ.get("SVS_LOCAL_VISION") == "1":
        return True
    if not _LOCAL_VISION_WARNED:
        _LOCAL_VISION_WARNED = True
        print("[inventory] 画面语义留给大模型判：这次盘点不写本地物件标签（scene_labels_source=pending_agent）。"
              "\n[inventory] 交大模型判：scripts/tag_frames.py --input-dir <素材目录> --out <工作目录> "
              "-> 把 00_vision_tasks.json 给 Agent，判定写 00_vision_labels.json 后 --apply。"
              "\n[inventory] 只想先跑一遍临时标签：设 SVS_LOCAL_VISION=1（结果会打降级标记）。")
    return False

TABOO_KEYWORD_MAP: Dict[str, Tuple[str, ...]] = {
    "raw_meat": ("生肉", "血水", "宰杀", "内脏", "冻肉", "解冻", "raw_meat", "rawmeat", "blood"),
    "kitchen_trash": ("垃圾", "泔水", "厨余", "脏乱", "油污", "苍蝇", "kitchen_trash", "trash", "dirty"),
    "construction_trash": ("废料", "拆迁", "瓦砾", "工地垃圾", "施工废料", "construction_trash", "debris"),
    "crew_leak": ("穿帮", "场记", "打板", "摄影师", "工作人员", "三脚架", "反光板", "补光灯", "crew_leak", "crew"),
}


def estimate_phase_shift(
    prev_gray: np.ndarray,
    cur_gray: np.ndarray,
    win: Optional[np.ndarray] = None,
) -> Tuple[float, float, bool]:
    """用 2D FFT 相位相关估算两帧全局像素位移 (dx, dy)；纹理缺失或甩镜/硬切时返回 skip=True。"""
    if float(np.std(prev_gray)) < 2.5 or float(np.std(cur_gray)) < 2.5:
        return 0.0, 0.0, True
    mad = float(np.mean(np.abs(cur_gray - prev_gray))) / 255.0
    if mad > 0.28:
        return 0.0, 0.0, True
    h, w = prev_gray.shape
    if win is None or win.shape != (h, w):
        win = np.outer(np.hanning(h), np.hanning(w)).astype(np.float32)
    a = (prev_gray - float(np.mean(prev_gray))) * win
    b = (cur_gray - float(np.mean(cur_gray))) * win
    fa = np.fft.fft2(a)
    fb = np.fft.fft2(b)
    r = fa * np.conj(fb)
    r /= np.maximum(np.abs(r), 1e-8)
    cc = np.fft.fftshift(np.abs(np.fft.ifft2(r)))
    py, px = np.unravel_index(int(np.argmax(cc)), cc.shape)
    sub_y, sub_x = 0.0, 0.0
    if 0 < py < h - 1:
        denom_y = float(cc[py - 1, px] - 2.0 * cc[py, px] + cc[py + 1, px])
        if abs(denom_y) > 1e-8:
            sub_y = max(-0.5, min(0.5, 0.5 * float(cc[py - 1, px] - cc[py + 1, px]) / denom_y))
    if 0 < px < w - 1:
        denom_x = float(cc[py, px - 1] - 2.0 * cc[py, px] + cc[py, px + 1])
        if abs(denom_x) > 1e-8:
            sub_x = max(-0.5, min(0.5, 0.5 * float(cc[py, px - 1] - cc[py, px + 1]) / denom_x))
    return float(px + sub_x - (w // 2)), float(py + sub_y - (h // 2)), False


def eval_smoothest_window(
    profile: Optional[Dict[str, Any]],
    lo: float,
    hi: float,
    need_sec: float,
) -> Optional[Tuple[float, float, float, float]]:
    """在 [lo, hi] 内滑动寻找长度为 need_sec 的最小抖动代价子窗口，返回 (best_start, mean_acc, max_acc, max_spd)。"""
    if not isinstance(profile, dict):
        return None
    raw_acc = profile.get("acc")
    if not isinstance(raw_acc, list) or len(raw_acc) < 2:
        return None
    fps = float(profile.get("fps") or 6.0)
    if fps <= 0.0:
        return None
    acc_arr = [float(x) for x in raw_acc]
    raw_spd = profile.get("spd")
    if isinstance(raw_spd, list):
        spd_arr = [float(x) for x in raw_spd] + [0.0] * max(0, len(acc_arr) - len(raw_spd))
    else:
        spd_arr = [0.0] * len(acc_arr)

    lo_f = max(0.0, float(lo))
    hi_f = float(hi)
    if hi_f - lo_f < 0.05:
        return None
    span = min(max(0.2, float(need_sec)), hi_f - lo_f)
    max_start = max(lo_f, hi_f - span)
    dt = 1.0 / fps

    candidates: List[float] = []
    n_steps = max(1, int(math.floor((max_start - lo_f) * fps + 1e-6)) + 1)
    for k in range(n_steps):
        ts = min(max_start, lo_f + k * dt)
        candidates.append(ts)
    if max_start - candidates[-1] > 1e-4:
        candidates.append(max_start)

    n_pts = len(acc_arr)
    best_tuple: Optional[Tuple[float, float, float, float, float]] = None
    for ts in candidates:
        te = min(hi_f, ts + span)
        i0 = max(0, min(n_pts - 1, int(round(ts * fps))))
        i1 = max(i0 + 1, min(n_pts, int(round(te * fps)) + 1))
        # 仅统计完全落在窗口 [ts, te] 内部的帧间运动，避免窗口左边界前的一帧抖动污染干净窗口起点
        spd_lo = i0 + 1 if (i1 - i0) >= 2 else i0
        acc_lo = i0 + 2 if (i1 - i0) >= 3 else (i0 + 1 if (i1 - i0) >= 2 else i0)
        w_acc = acc_arr[acc_lo:i1] or acc_arr[i0:i1]
        w_spd = spd_arr[spd_lo:i1] or spd_arr[i0:i1]
        w_mean_acc = sum(w_acc) / len(w_acc)
        w_max_acc = max(w_acc)
        w_max_spd = max(w_spd)
        spike_cnt = sum(1 for a in w_acc if a > 3.5) + sum(1 for s in w_spd if s > 15.0)
        spike_pen = (100.0 + spike_cnt * 10.0) if spike_cnt > 0 else 0.0
        cost = (
            spike_pen
            + w_mean_acc
            + 0.35 * w_max_acc
            + 0.15 * w_max_spd
            + 1e-4 * (ts - lo_f)
        )
        if best_tuple is None or cost < best_tuple[0]:
            best_tuple = (cost, ts, w_mean_acc, w_max_acc, w_max_spd)

    if best_tuple is None:
        return None
    _, best_ts, best_mean, best_max_acc, best_max_spd = best_tuple
    return round(best_ts, 4), round(best_mean, 4), round(best_max_acc, 4), round(best_max_spd, 4)


def compute_motion_profile(
    media_path: str,
    sample_fps: float = 6.0,
    max_scan_sec: float = 45.0,
    start_sec: float = 0.0,
) -> Dict[str, Any]:
    """扫描媒体平移速度与二阶加速度轨迹，兼容短片、静态图及纯色/过暗置信度加权防跳变。"""
    fps_eff = max(1.0, float(sample_fps))

    def _static_profile() -> Dict[str, Any]:
        return {
            "fps": round(fps_eff, 3),
            "acc": [0.0],
            "spd": [0.0],
            "mean_acc": 0.0,
            "p90_acc": 0.0,
            "max_acc": 0.0,
            "best_window_3s_sec": 0.0,
        }

    path = Path(media_path)
    if not path.is_file() or path.suffix.lower() in IMAGE_EXTS:
        return _static_profile()
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return _static_profile()
    try:
        meta = ffprobe_media(path)
    except Exception:
        return _static_profile()
    streams = meta.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        return _static_profile()
    dur = media_duration_sec(meta)
    if dur <= 0.05:
        return _static_profile()

    geom = parse_video_stream_geometry(v_stream)
    dw = max(1, int(geom.get("display_width") or 0))
    dh = max(1, int(geom.get("display_height") or 0))
    scale_s = math.sqrt((320.0 * 320.0) / float(dw * dh))
    w_s = max(120, int(round(dw * scale_s)) // 2 * 2)
    h_s = max(120, int(round(dh * scale_s)) // 2 * 2)
    frame_bytes = w_s * h_s * 3

    scan_start = max(0.0, float(start_sec))
    scan_dur = min(float(max_scan_sec), max(0.0, dur - scan_start))
    if scan_dur <= 0.05:
        return _static_profile()

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        *(["-ss", f"{scan_start:.4f}"] if scan_start > 0.0 else []),
        "-t", f"{scan_dur:.4f}",
        "-i", str(path),
        "-vf", f"fps={fps_eff},scale={w_s}:{h_s}",
        "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return _static_profile()
    assert proc.stdout is not None

    # (dx, dy, speed, is_whip_spike)
    raw_shifts: List[Tuple[float, float, float, bool]] = []
    prev_gray: Optional[np.ndarray] = None
    prev_std = 0.0
    prev_mean = 0.0
    hanning_win: Optional[np.ndarray] = None
    try:
        while True:
            raw = proc.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            arr = np.frombuffer(raw, dtype=np.uint8).reshape((h_s, w_s, 3))
            y_full = compute_bt709_luma(arr.astype(np.float32))
            cur_std = float(np.std(y_full))
            cur_mean = float(np.mean(y_full))
            if prev_gray is None:
                hanning_win = np.outer(np.hanning(h_s), np.hanning(w_s)).astype(np.float32)
                raw_shifts.append((0.0, 0.0, 0.0, False))
            else:
                dx, dy, skip = estimate_phase_shift(prev_gray, y_full, win=hanning_win)
                min_std = min(prev_std, cur_std)
                min_mean = min(prev_mean, cur_mean)
                mad = float(np.mean(np.abs(y_full - prev_gray))) / 255.0
                # 纯色/过暗帧做置信度加权防跳变，真甩镜/硬切 (mad > 0.28 且有纹理) 保留尖峰惩罚
                tex_conf = min(1.0, max(0.0, (min_std - 2.5) / 10.0))
                luma_conf = min(1.0, max(0.0, (min_mean - 14.0) / 20.0))
                conf = tex_conf * luma_conf
                if skip:
                    if mad > 0.28 and max(prev_std, cur_std) >= 2.5:
                        raw_shifts.append((0.0, 0.0, max(16.0, mad * 55.0), True))
                    else:
                        raw_shifts.append((0.0, 0.0, 0.0, False))
                else:
                    # 弱纹理/重复墙面在极低 MAD (<0.10) 下若 FFT 跳出 >18% 画幅，属周期混叠伪峰，抑制跳变
                    if math.hypot(dx, dy) > w_s * 0.18 and mad < 0.10:
                        conf *= 0.15
                    dx_w = float(dx) * conf
                    dy_w = float(dy) * conf
                    raw_shifts.append((dx_w, dy_w, math.hypot(dx_w, dy_w), False))
            prev_gray = y_full
            prev_std = cur_std
            prev_mean = cur_mean
    finally:
        proc.stdout.close()
        proc.wait()

    n_frames = len(raw_shifts)
    if n_frames < 2:
        return _static_profile()

    spd: List[float] = [round(s[2], 4) for s in raw_shifts]
    acc: List[float] = [0.0] * n_frames
    for i in range(2, n_frames):
        dx1, dy1, sp1, spk1 = raw_shifts[i]
        dx0, dy0, _sp0, spk0 = raw_shifts[i - 1]
        if spk1:
            acc[i] = round(max(15.0, sp1), 4)
        elif spk0:
            acc[i] = round(sp1, 4)
        else:
            acc[i] = round(math.hypot(dx1 - dx0, dy1 - dy0), 4)
    if raw_shifts[1][3]:
        acc[1] = round(max(15.0, raw_shifts[1][2]), 4)
    elif n_frames == 2:
        acc[1] = round(raw_shifts[1][2], 4)

    valid_acc = acc[2:] if n_frames > 2 else acc[1:]
    mean_acc = round(float(np.mean(valid_acc)), 4)
    p90_acc = round(float(np.percentile(valid_acc, 90)), 4)
    max_acc = round(float(np.max(valid_acc)), 4)

    scanned_sec = n_frames / fps_eff
    need_win = 3.0 if scanned_sec > 3.0 else max(0.5, scanned_sec * 0.6)
    tmp_prof = {"fps": round(fps_eff, 3), "acc": acc, "spd": spd}
    best_win = eval_smoothest_window(tmp_prof, 0.0, scanned_sec, need_win)
    best_3s = best_win[0] if best_win is not None else 0.0

    return {
        "fps": round(fps_eff, 3),
        "acc": acc,
        "spd": spd,
        "mean_acc": mean_acc,
        "p90_acc": p90_acc,
        "max_acc": max_acc,
        "best_window_3s_sec": round(float(best_3s), 3),
    }


def _analyze_audio_raw(
    ffmpeg: str,
    path: Path,
    has_audio: bool,
    duration: float,
    audio_map: Optional[str] = None,
) -> Dict[str, Any]:
    """直接解析原始双声道 16k PCM：检测静音占比、动态范围、0dBFS 削波率与无线麦单边失效。"""
    if not has_audio or duration <= 0.1:
        return {"silence_ratio": 1.0, "dyn_range_db": 0.0, "clipping_ratio": 0.0, "stereo_diag": "silent"}
    try:
        res = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-t", f"{min(duration, 45.0):.2f}", "-i", str(path),
                *(["-map", audio_map] if audio_map else []),
                "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "2", "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        aligned_n = (len(res.stdout) // 4) * 4
        if aligned_n < 4:
            return {"silence_ratio": 1.0, "dyn_range_db": 0.0, "clipping_ratio": 0.0, "stereo_diag": "silent"}
        pcm = np.frombuffer(res.stdout[:aligned_n], dtype=np.int16).astype(np.float32) / 32768.0
        if len(pcm) < 3200:
            return {"silence_ratio": 1.0, "dyn_range_db": 0.0, "clipping_ratio": 0.0, "stereo_diag": "silent"}
        arr = pcm.reshape(-1, 2)
        arr_fixed, st_diag = rescue_stereo_channels(arr, imbalance_db=8.0)
        mono = arr_fixed.mean(axis=1)
        clip_ratio = float(np.mean(np.abs(mono) >= 0.992))
        hop = 320  # 20ms @ 16k
        n_hops = len(mono) // hop
        if n_hops < 2:
            return {"silence_ratio": 1.0, "dyn_range_db": 0.0, "clipping_ratio": clip_ratio, "stereo_diag": st_diag}
        blocks = mono[: n_hops * hop].reshape(n_hops, hop)
        rms = np.sqrt(np.mean(blocks ** 2, axis=1) + 1e-12)
        db = 20.0 * np.log10(np.maximum(1e-6, rms))
        p10, p95 = float(np.percentile(db, 10)), float(np.percentile(db, 95))
        dyn_range = max(0.0, p95 - p10)
        sil_ratio = float(np.mean(db < -42.0))
        # 计算人声语音频带 (300–3400Hz) 能量占比，区分人声口播与宽频环境噪音/厨具环境声
        spec = np.abs(np.fft.rfft(blocks * np.hanning(hop).astype(np.float32), axis=1)) ** 2
        freqs = np.fft.rfftfreq(hop, 1.0 / 16000.0)
        v_mask = (freqs >= 300.0) & (freqs <= 3400.0)
        tot_e = float(np.sum(spec)) + 1e-10
        speech_band_ratio = float(np.sum(spec[:, v_mask]) / tot_e)
        return {
            "silence_ratio": round(sil_ratio, 2),
            "dyn_range_db": round(dyn_range, 1),
            "speech_band_ratio": round(speech_band_ratio, 3),
            "clipping_ratio": round(clip_ratio, 5),
            "stereo_diag": st_diag,
        }
    except Exception:
        return {"silence_ratio": 1.0, "dyn_range_db": 0.0, "speech_band_ratio": 0.0, "clipping_ratio": 0.0, "stereo_diag": "error"}


def analyze_video_quality(
    path: Path,
    duration: float,
    display_w: int,
    display_h: int,
    has_audio: bool = True,
    audio_map: Optional[str] = None,
) -> Dict[str, Any]:
    """单遍视频流 + 双声道 PCM 质检（BT.709 曝光分位、等面积锐度、FFT 稳度、最佳入点与双声道诊断）。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or duration <= 0.1:
        return {
            "exposure": "unknown",
            "avg_luma": None,
            "luma_p1": None,
            "luma_p99": None,
            "silence_ratio": 1.0,
            "dyn_range_db": 0.0,
            "clipping_ratio": 0.0,
            "stereo_diag": "silent",
            "sharpness_score": 0.0,
            "stability_score": 1.0,
            "motion_speed_px": 0.0,
            "accel_jitter_px": 0.0,
            "best_in_sec": 0.0,
            "issues": [],
        }

    issues: List[str] = []
    aud = _analyze_audio_raw(ffmpeg, path, has_audio, duration, audio_map=audio_map)
    sil_ratio = aud["silence_ratio"]
    if aud["stereo_diag"] not in ("ok", "silent", "error"):
        issues.append("检测到无线麦有一侧没录上声音，后期会自动用正常那一侧修复")
    elif aud["stereo_diag"] == "error":
        issues.append("音频读取异常，建议只用画面不取这条的原声")
    if aud["clipping_ratio"] > 0.005:
        issues.append(f"原声太大有破音（占比 {aud['clipping_ratio']*100:.2f}%）")
    if has_audio and sil_ratio > 0.6:
        issues.append(f"说话声音较少（安静占比 {int(sil_ratio*100)}%），适合当特写或环境补拍画面")

    # 等面积缩放 (等效 sqrt(W*H) ≈ 320)，彻底消除横屏与竖屏锐度双标
    dw = max(1, display_w)
    dh = max(1, display_h)
    target_px = 320.0 * 320.0
    scale_s = math.sqrt(target_px / float(dw * dh))
    w_s = max(120, int(round(dw * scale_s)) // 2 * 2)
    h_s = max(120, int(round(dh * scale_s)) // 2 * 2)
    frame_bytes = w_s * h_s * 3
    sample_fps = 4.0
    max_scan = min(duration, 30.0)
    proc = subprocess.Popen(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-t", f"{max_scan:.2f}", "-i", str(path),
            "-vf", f"fps={sample_fps},scale={w_s}:{h_s}",
            "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    sharps: List[float] = []
    lumas_tv: List[float] = []
    p1s: List[float] = []
    p99s: List[float] = []
    shifts: List[Tuple[float, float, bool]] = []
    prev_gray: Optional[np.ndarray] = None
    while True:
        raw = proc.stdout.read(frame_bytes)
        if len(raw) < frame_bytes:
            break
        arr = np.frombuffer(raw, dtype=np.uint8).reshape((h_s, w_s, 3))
        # 复用全仓唯一权威 BT.709 亮度公式 -> 全范围灰度 & TV-range Y (16..235)
        y_full = compute_bt709_luma(arr.astype(np.float32))
        y_tv = 16.0 + (219.0 / 255.0) * y_full
        lumas_tv.append(float(np.mean(y_tv)))
        if len(p1s) < 60:
            p1s.append(float(np.percentile(y_tv, 1)))
            p99s.append(float(np.percentile(y_tv, 99)))
        sharps.append(compute_laplacian_sharpness(y_full))
        if prev_gray is not None:
            if hanning_win is None or hanning_win.shape != y_full.shape:
                hanning_win = np.outer(np.hanning(y_full.shape[0]), np.hanning(y_full.shape[1])).astype(np.float32)
            shifts.append(estimate_phase_shift(prev_gray, y_full, win=hanning_win))
        else:
            hanning_win = None
            shifts.append((0.0, 0.0, True))
        prev_gray = y_full
    proc.wait()

    avg_luma = round(float(np.mean(lumas_tv)), 1) if lumas_tv else 128.0
    luma_p1 = round(float(np.mean(p1s)), 1) if p1s else 16.0
    luma_p99 = round(float(np.mean(p99s)), 1) if p99s else 230.0
    if avg_luma < 55:
        exposure = "underexposed"
        issues.append("画面整体偏暗，后期调色会自动提亮")
    elif avg_luma > 205 or (luma_p99 > 233 and avg_luma > 180):
        exposure = "overexposed"
        issues.append("画面亮部有点过曝发白，后期调色会自动压回细节")
    elif luma_p1 <= 20 and luma_p99 >= 230 and avg_luma < 90:
        exposure = "high_contrast_backlit"
        issues.append("画面逆光明暗反差大，后期会自动优先保亮人脸")
    else:
        exposure = "normal"

    speeds: List[float] = [0.0] * len(sharps)
    accels: List[float] = [0.0] * len(sharps)
    valid_speeds: List[float] = []
    valid_accels: List[float] = []
    valid_dxs: List[float] = []
    valid_dys: List[float] = []
    for i in range(1, len(shifts)):
        dx1, dy1, skip1 = shifts[i]
        dx0, dy0, skip0 = shifts[i - 1]
        if skip1:
            # 甩镜或硬切跳过帧惩罚高加速度，绝不伪装成 0.0 稳定帧奖励入点！
            accels[i] = 15.0
            continue
        sp = math.hypot(dx1, dy1)
        speeds[i] = sp
        valid_speeds.append(sp)
        valid_dxs.append(dx1)
        valid_dys.append(dy1)
        if not skip0 and i >= 2:
            acc = math.hypot(dx1 - dx0, dy1 - dy0)
            accels[i] = acc
            valid_accels.append(acc)

    camera_motion = "static"
    if valid_dxs:
        med_dx = float(np.median(valid_dxs))
        med_dy = float(np.median(valid_dys))
        if abs(med_dx) >= max(2.2, abs(med_dy) * 1.4):
            camera_motion = "pan_right" if med_dx < 0 else "pan_left"
        elif abs(med_dy) >= max(2.2, abs(med_dx) * 1.4):
            camera_motion = "tilt_down" if med_dy < 0 else "tilt_up"
    action_apex_sec = round(int(np.argmax(speeds)) / sample_fps, 2) if valid_speeds and max(speeds) >= 2.0 else 0.0

    sharpness_score = round(float(np.mean(sharps)), 1) if sharps else 0.0
    med_speed = round(float(np.median(valid_speeds)) if valid_speeds else 0.0, 2)
    med_accel = round(float(np.median(valid_accels)) if valid_accels else 0.0, 2)
    stability_score = round(max(0.0, min(1.0, 1.0 - (max(0.0, med_accel - 0.6) / 10.0))), 3)

    best_in_sec = 0.0
    if len(sharps) >= 6 and duration > 2.2:
        s_np = np.array(sharps, dtype=np.float32)
        a_np = np.array(accels, dtype=np.float32)
        s_norm = (s_np - np.min(s_np)) / max(1e-5, float(np.max(s_np) - np.min(s_np)))
        a_norm = a_np / max(2.0, float(np.max(a_np)))
        skip_idx = min(len(sharps) - 4, max(1, int(round(0.40 * sample_fps))))
        max_idx = max(skip_idx + 1, len(sharps) - 4)
        best_score = -1e9
        best_idx = skip_idx
        for idx in range(skip_idx, max_idx):
            win_sharp = float(np.mean(s_norm[idx : idx + 4]))
            win_acc = float(np.mean(a_norm[idx : idx + 4]))
            sc = win_sharp - 0.75 * win_acc
            if sc > best_score:
                best_score = sc
                best_idx = idx
        best_in_sec = round(best_idx / sample_fps, 2)

    if sharpness_score > 0 and sharpness_score < 22.0:
        issues.append("画面有点虚焦发糊，会优先选用更清楚的片段")
    if stability_score < 0.55:
        issues.append(f"手持晃动较明显，已自动避开晃动段从 {best_in_sec} 秒稳态起剪")

    return {
        "exposure": exposure,
        "avg_luma": avg_luma,
        "luma_p1": luma_p1,
        "camera_motion": camera_motion,
        "action_apex_sec": action_apex_sec,
        "luma_p99": luma_p99,
        "silence_ratio": sil_ratio,
        "dyn_range_db": aud["dyn_range_db"],
        "speech_band_ratio": aud.get("speech_band_ratio", 0.0),
        "clipping_ratio": aud["clipping_ratio"],
        "stereo_diag": aud["stereo_diag"],
        "sharpness_score": sharpness_score,
        "stability_score": stability_score,
        "motion_speed_px": med_speed,
        "accel_jitter_px": med_accel,
        "best_in_sec": best_in_sec,
        "issues": issues,
    }


def classify_clip(
    filename: str,
    a_stream: Optional[Dict[str, Any]],
    quality: Dict[str, Any],
    duration: float,
    v_idx_entry: Optional[Dict[str, Any]] = None,
    folder_hint: Optional[str] = None,
) -> str:
    low = filename.lower()
    if v_idx_entry and v_idx_entry.get("role") in ("a_roll_candidate", "b_roll_candidate"):
        return str(v_idx_entry["role"])
    if "broll" in low or "b_roll" in low or "sucai" in low or "空镜" in low or "素材" in low:
        return "b_roll_candidate"
    if "aroll" in low or "a_roll" in low or "talk" in low or "口播" in low:
        return "a_roll_candidate"
    if folder_hint in ("a_roll_candidate", "b_roll_candidate"):
        return folder_hint
    # 综合静音占比 + 语音动态范围 (>=10dB) + 语音频带能量比 (>=0.42)，大幅降低嘈杂空镜误判 A-roll 概率
    if (
        a_stream
        and quality["silence_ratio"] < 0.55
        and float(quality.get("dyn_range_db", 0.0)) >= 10.0
        and float(quality.get("speech_band_ratio", 0.5)) >= 0.42
        and duration >= 2.0
    ):
        return "a_roll_candidate"
    return "b_roll_candidate"


MEDIA_NOTE_FILES = (
    "素材说明.txt", "素材说明.md", "media_notes.txt", "media_notes.json",
    # 技能自己会生成/回收这两个名字：`_SVS工作区/素材说明_待填写.txt` 是骨架，
    # `素材说明_已填写.txt` 是填完的版本。以前这两个名字不在名单里，
    # 于是 Agent 判完画面写进草稿，盘点环节根本不认——判定回不了主链。
    "素材说明_待填写.txt", "素材说明_已填写.txt",
)

# 素材目录下允许放过程文件的一个子目录（与 common.WORK_DIR_NAME 一致）
NOTE_SUBDIRS = ("_SVS工作区",)

_NOTE_PLACEHOLDERS = ("（待 Agent 判定）", "(待 Agent 判定)", "待 Agent 判定")

_NOTE_LINE_RE = re.compile(
    r"^(.+?\.(?:mov|mp4|m4v|avi|mkv|jpg|jpeg|png|heic|heif|webp|mov))\s+(.+)$",
    re.IGNORECASE,
)

_NOTE_MEDIA_TOKEN_RE = re.compile(
    r"\.(?:mov|mp4|m4v|avi|mkv|jpg|jpeg|png|heic|heif|webp)\b", re.IGNORECASE
)


def _note_dirs(input_dir: Path) -> List[Path]:
    root = Path(input_dir)
    dirs = [root]
    for sub in NOTE_SUBDIRS:
        d = root / sub
        if d.is_dir():
            dirs.append(d)
    return dirs


def load_media_notes(input_dir: Path) -> Dict[str, str]:
    """读用户手写（或 Agent 判定后自动生成）的「素材说明」。

    一行一条 `文件名 一句描述`，也支持 JSON: {文件名: 描述}。
    这是唯一能给出"主题词"的离线信号——文件名是 IMG_4821.MOV 时，除了 OCR 就只剩它。

    2026-11-24 实测修三处：
    * 文件名带空格（手机导出常见 `2026-05-29 183554.mov 画面描述`）以前按空格切，
      永远匹配不到文件——改为「到第一个媒体后缀为止」的非贪心匹配；
    * 以前只读素材目录根，性能多一层 `_SVS工作区/`；
    * 骨架里的「（待 Agent 判定）」是占位符，不能当内容收进来。
    """
    notes: Dict[str, str] = {}
    for dir_path in _note_dirs(input_dir):
        for name in MEDIA_NOTE_FILES:
            f = dir_path / name
            if not f.is_file():
                continue
            try:
                raw = f.read_text(encoding="utf-8")
            except Exception:
                continue
            if f.suffix.lower() == ".json":
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if isinstance(data, dict):
                    for k, v in data.items():
                        key = str(k).strip()
                        val = str(v).strip() if not isinstance(v, dict) else str(v.get("note") or v.get("description") or "").strip()
                        if key and val:
                            notes.setdefault(key, val)
                continue
            for line in raw.splitlines():
                line = line.strip().lstrip("-*").strip()
                if not line or line.startswith("#"):
                    continue
                m = _NOTE_LINE_RE.match(line)
                if m:
                    fn, desc = m.group(1).strip(), m.group(2).strip()
                else:
                    parts = line.split(None, 1)
                    # 骨架里的空行是「文件名 + 空描述」（用户还没填）。
                    # 以前这种行会被当成「整条目录通用的说明」收进 *_all，
                    # 结果每个文件的描述都变成一串文件名拼接——比没说明更坑。
                    if len(parts) < 2 or _NOTE_MEDIA_TOKEN_RE.search(line):
                        continue
                    fn, desc = parts[0], parts[1].strip()
                if any(p in desc for p in _NOTE_PLACEHOLDERS) or not desc:
                    continue
                notes.setdefault(fn, desc)
    return notes


def _note_for(notes: Dict[str, str], filename: str, rel_path: str) -> str:
    if not notes:
        return ""
    for key in (filename, rel_path, Path(rel_path).as_posix()):
        if key in notes and notes[key]:
            return notes[key]
    stem = Path(filename).stem
    if stem in notes:
        return notes[stem]
    return str(notes.get("*_all") or "")


def _infer_semantic_tags(
    filename: str,
    vision_res: Dict[str, Any],
    avg_luma: Optional[float],
    v_idx_entry: Optional[Dict[str, Any]] = None,
) -> List[str]:
    tags: List[str] = []
    if v_idx_entry:
        for tg in v_idx_entry.get("semantic_tags", []) or []:
            if str(tg).strip():
                tags.append(str(tg).strip())
        if v_idx_entry.get("shot_type"):
            tags.append(str(v_idx_entry["shot_type"]).strip())
        if v_idx_entry.get("action"):
            tags.append(str(v_idx_entry["action"]).strip())

    stem = Path(filename).stem
    for tok in re.findall(r"[\u4e00-\u9fff]{2,6}|[a-zA-Z]{3,12}", stem):
        low = tok.lower()
        if low not in ("norm", "aroll", "broll", "roll", "clip", "vid", "img", "mov", "mp4"):
            tags.append(tok)
    if vision_res.get("faces"):
        tags.append("真人出镜")
    else:
        tags.append("空镜特写")
    for t in vision_res.get("texts", []):
        txt = str(t.get("text", "")).strip()
        if len(txt) >= 2:
            tags.append(txt[:10])
    if avg_luma is not None:
        if avg_luma < 85:
            tags.append("暗调质感")
        elif avg_luma > 165:
            tags.append("明亮环境")
    seen = set()
    uniq: List[str] = []
    for tg in tags:
        if tg and tg not in seen:
            seen.add(tg)
            uniq.append(tg)
    return uniq[:16]


def _infer_taboo_tags(
    filename: str,
    ocr_texts: List[str],
    v_idx_entry: Optional[Dict[str, Any]] = None,
) -> List[str]:
    tags: List[str] = []
    if v_idx_entry:
        tags.extend(str(x).strip() for x in (v_idx_entry.get("taboo_tags") or []) if str(x).strip())
    blob = (filename + " " + " ".join(ocr_texts)).lower()
    for tag, kws in TABOO_KEYWORD_MAP.items():
        if any(k.lower() in blob for k in kws) and tag not in tags:
            tags.append(tag)
    return tags


def _has_foreground_teleprompter(faces: List[Dict[str, Any]], per_frame_boxes: List[List[Dict[str, Any]]]) -> bool:
    """按单帧独立判定前景手持提词稿（消除多帧叠加误把背景招牌翻倍），并校验文字位置相对人脸尺度。"""
    if not faces or not per_frame_boxes:
        return False
    face_y_min = min(float((f.get("bbox") or {}).get("y", 0.25)) for f in faces)
    face_area = max(0.01, max(float((f.get("bbox") or {}).get("w", 0.1)) * float((f.get("bbox") or {}).get("h", 0.1)) for f in faces))
    for frame_boxes in per_frame_boxes:
        fg_boxes = [
            b for b in frame_boxes
            if max(0.22, face_y_min - 0.05) <= float(b.get("y", 0.0)) <= 0.88
            and 0.12 <= float(b.get("x", 0.0)) <= 0.85
            and len(str(b.get("text", "")).strip()) >= 3
        ]
        fg_chars = sum(len(str(b.get("text", "")).strip()) for b in fg_boxes)
        fg_area = sum(float(b.get("w", 0.0)) * float(b.get("h", 0.0)) for b in fg_boxes)
        if ((len(fg_boxes) >= 4 and fg_chars >= 28) or fg_chars >= 40) and fg_area >= max(0.025, face_area * 0.25):
            return True
    return False


def _assess_av_grades(
    filename: str,
    has_audio: bool,
    quality: Dict[str, Any],
    faces: List[Dict[str, Any]],
    per_frame_boxes: List[List[Dict[str, Any]]],
    role: str,
    v_idx_entry: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, List[str]]:
    """A2 声画分离双评级 (audio_grade × video_grade: usable | audio_only | ng)，修正 TV-range 黑帧判断。"""
    reasons: List[str] = []
    sil = float(quality.get("silence_ratio", 0.0))
    dyn = float(quality.get("dyn_range_db", 12.0))
    sharp = float(quality.get("sharpness_score", 0.0))
    luma = float(quality.get("avg_luma") or 128.0)
    luma_span = float(quality.get("luma_p99") or 200.0) - float(quality.get("luma_p1") or 20.0)

    if not has_audio or sil >= 0.85:
        audio_grade = "silent"
    elif sil >= 0.72 or (dyn > 0.0 and dyn < 6.5):
        audio_grade = "noisy"
    else:
        audio_grade = "usable"

    if v_idx_entry and v_idx_entry.get("video_grade") in ("usable", "audio_only", "ng"):
        vg = str(v_idx_entry["video_grade"])
        if v_idx_entry.get("grade_reason"):
            reasons.append(str(v_idx_entry["grade_reason"]))
        return audio_grade, vg, reasons

    fname_low = filename.lower()
    face_severed = any(
        float((f.get("bbox") or {}).get("y", 0.2)) < 0.01
        or float((f.get("bbox") or {}).get("y", 0.2)) + float((f.get("bbox") or {}).get("h", 0.2)) > 0.99
        for f in faces
    )

    is_dead_frame = (luma <= 22.0 and sharp < 10.0) or (luma_span <= 10.0 and sharp < 6.0)
    if is_dead_frame and audio_grade != "usable":
        video_grade = "ng"
        reasons.append("画面黑屏或纯色且没有可用人声，已自动跳过")
    elif "audio_only" in fname_low:
        video_grade = "audio_only"
        reasons.append("已标记只留原声、画面用特写镜头盖住")
    elif audio_grade == "usable" and role == "a_roll_candidate":
        bad = []
        if 0 < sharp < 16.0:
            bad.append("对焦太糊")
        if face_severed:
            bad.append("人像切头构图不全")
        if _has_foreground_teleprompter(faces, per_frame_boxes):
            bad.append("镜头前露出大面积提词稿")
        if (faces and luma < 32.0) or luma > 242.0:
            bad.append("光线太暗或严重发白")
        if bad:
            video_grade = "audio_only"
            reasons.append("声音能用但画面有问题（" + "、".join(bad) + "），自动留声换画面")
        else:
            video_grade = "usable"
    elif is_dead_frame:
        video_grade = "ng"
        reasons.append("画面黑屏或纯色废片，已自动跳过")
    else:
        video_grade = "usable"

    return audio_grade, video_grade, reasons


def _humanize_md_clip_name(
    name: str,
    *,
    clip: Optional[Dict[str, Any]] = None,
    index: Optional[int] = None,
) -> str:
    """将含相机编号/内部工程前缀（如 broll_/code_broll_/DJI_）的文件名转成面向用户的大白话标签，00_inventory.json 原路径不变。"""
    raw = str(name or "").strip()
    if not raw or not DELIVERABLE_META_RE.search(raw):
        return raw
    role = str((clip or {}).get("suggested_role") or "")
    prefix = "出镜镜头" if role == "a_roll_candidate" else "补拍画面"
    idx_tag = f"#{index}" if index is not None else ""
    zh_tags = [
        str(t).strip()
        for t in ((clip or {}).get("scene_tags_zh") or (clip or {}).get("semantic_tags") or [])
        if str(t).strip() and not DELIVERABLE_META_RE.search(str(t))
    ]
    if zh_tags:
        label = f"{prefix}{idx_tag}（{zh_tags[0][:8]}）"
    else:
        stem = Path(raw).stem
        cleaned = re.sub(
            r"(?i)^(?:code[_-]?b[_-]?roll|b[_-]?roll|a[_-]?roll|dji|img|mvi|dsc)[_-]*",
            "",
            stem,
        ).strip("_- ")
        if cleaned and not DELIVERABLE_META_RE.search(cleaned):
            label = f"{prefix}{idx_tag}（{cleaned[:14]}）"
        else:
            label = f"{prefix}{idx_tag}" if idx_tag else f"该{prefix}"
    if DELIVERABLE_META_RE.search(label):
        return f"第{index}条素材" if index is not None else "部分镜头"
    return label


def _extract_inventory_visual_profile(clips: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从盘点镜头中汇总真实观测到的主体、场景、光线、景别与动作特征。"""
    generic_tags = {
        "真人出镜", "空镜特写", "暗调质感", "明亮环境", "环境空镜", "人物出镜",
        "特写", "空镜", "中景", "全景", "实拍", "镜头", "片段", "视频",
    }
    usable = [c for c in clips if c.get("video_grade") != "ng" and c.get("media_type") != "audio_voiceover"]
    subjects: List[str] = []
    seen_subj: set[str] = set()
    ocr_samples: List[str] = []
    seen_ocr: set[str] = set()
    dark_cnt = bright_cnt = backlit_cnt = over_cnt = 0
    closeup_cnt = medium_cnt = wide_cnt = 0
    moving_cnt = action_apex_cnt = face_cnt = 0
    shaky_names: List[str] = []
    dark_names: List[str] = []
    blurry_names: List[str] = []

    def _add_subj(tok: str) -> None:
        s = str(tok or "").strip()
        if not s or len(s) < 2 or s in generic_tags or s in seen_subj:
            return
        if re.fullmatch(r"[A-Za-z0-9_.-]+", s):
            return
        seen_subj.add(s)
        subjects.append(s)

    for c in usable:
        desc = str(c.get("description") or "").strip()
        if desc:
            _add_subj(desc[:18])
        for t in (c.get("scene_tags_zh") or []):
            _add_subj(str(t))
        for t in (c.get("manual_tags") or []):
            _add_subj(str(t))
        for t in (c.get("semantic_tags") or []):
            _add_subj(str(t))
        for txt in (c.get("ocr_texts") or []):
            ts = str(txt or "").strip()
            if len(ts) >= 2 and ts not in seen_ocr and not re.fullmatch(r"[A-Za-z0-9_.-]+", ts):
                seen_ocr.add(ts)
                ocr_samples.append(ts[:16])

        q = c.get("quality") or {}
        exp = str(q.get("exposure") or "normal")
        luma = q.get("avg_luma")
        if exp == "underexposed" or (isinstance(luma, (int, float)) and luma < 85):
            dark_cnt += 1
            dark_names.append(str(c.get("filename") or ""))
        elif exp == "overexposed":
            over_cnt += 1
        elif exp == "high_contrast_backlit":
            backlit_cnt += 1
            dark_names.append(str(c.get("filename") or ""))
        elif isinstance(luma, (int, float)) and luma > 165:
            bright_cnt += 1

        shot = str(c.get("shot_size") or "medium")
        if shot == "closeup":
            closeup_cnt += 1
        elif shot == "wide":
            wide_cnt += 1
        else:
            medium_cnt += 1

        if str(c.get("camera_motion") or "static") != "static":
            moving_cnt += 1
        if float(c.get("action_apex_sec") or 0.0) > 0.0:
            action_apex_cnt += 1
        if c.get("faces"):
            face_cnt += 1
        if float(c.get("stability_score") or 1.0) < 0.55:
            shaky_names.append(str(c.get("filename") or ""))
        sharp = float(c.get("sharpness_score") or 0.0)
        if 0.0 < sharp < 22.0:
            blurry_names.append(str(c.get("filename") or ""))

    if backlit_cnt >= max(1, len(usable) // 2):
        lighting_style = "逆光高反差（适合情绪氛围或剪影开场，人物出镜需补正面光）"
        lighting_short = "逆光强对比"
    elif dark_cnt > bright_cnt and dark_cnt >= max(1, len(usable) // 2):
        lighting_style = "暗调质感（适合讲深夜备料、厚重工艺或硬核内幕）"
        lighting_short = "暗调质感"
    elif over_cnt >= max(1, len(usable) // 2):
        lighting_style = "高光偏亮（建议略压亮部，突出细节质感）"
        lighting_short = "偏亮高光"
    elif bright_cnt >= max(1, len(usable) // 2):
        lighting_style = "明亮通透（适合清清楚楚晒材质、比细节、讲干货）"
        lighting_short = "明亮通透"
    else:
        lighting_style = "光线自然均衡（实拍真实感强）"
        lighting_short = "自然光"

    return {
        "usable_count": len(usable),
        "subjects": subjects[:8],
        "ocr_samples": ocr_samples[:4],
        "lighting_style": lighting_style,
        "lighting_short": lighting_short,
        "shot_counts": {"closeup": closeup_cnt, "medium": medium_cnt, "wide": wide_cnt},
        "moving_count": moving_cnt,
        "action_apex_count": action_apex_cnt,
        "face_clip_count": face_cnt,
        "shaky_names": [x for x in shaky_names if x][:3],
        "dark_names": [x for x in dark_names if x][:3],
        "blurry_names": [x for x in blurry_names if x][:3],
    }


def recommend_angle(
    clips: List[Dict[str, Any]],
    track: str,
    raw_intel: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """结合盘点画面主体/场景/光线/景别/动作特征与一手原材 00_raw_intel.json，反推具体贴合的选题与拍摄建议。"""
    has_aroll = any(c["suggested_role"] == "a_roll_candidate" and c.get("video_grade") != "ng" for c in clips)
    total_dur = round(sum(c["duration_sec"] for c in clips), 2)
    broll_count = sum(1 for c in clips if c["suggested_role"] == "b_roll_candidate" and c.get("video_grade") != "ng")

    pain_kws = [str(k).strip() for k in ((raw_intel or {}).get("pain_keywords") or []) if str(k).strip()]
    questions = [str(q).strip() for q in ((raw_intel or {}).get("customer_questions") or []) if str(q).strip()]
    proof_cnt = len((raw_intel or {}).get("proof_assets", []))

    vp = _extract_inventory_visual_profile(clips)
    subjs = vp["subjects"]
    ocrs = vp["ocr_samples"]
    subj_str = "、".join(subjs[:3]) if subjs else ("实拍出镜现场" if has_aroll else "真实工作场景")
    lead_subj = subjs[0] if subjs else (pain_kws[0] if pain_kws else ("出镜现场" if has_aroll else "实景特写"))
    sc = vp["shot_counts"]
    has_action = vp["action_apex_count"] > 0 or vp["moving_count"] > 0
    action_phrase = "动态操作瞬间" if has_action else ("近距离特写" if sc["closeup"] > 0 else "现场实景画面")
    light_short = vp["lighting_short"]
    ocr_hint = f"（画面中还拍到了「{ocrs[0]}」等真实字样可作凭据）" if ocrs else ""

    if track == "store":
        if has_aroll:
            formula = (
                f"先用「{lead_subj}」{light_short}{action_phrase}留住同城路人 → "
                f"真人出镜结合「{subj_str}」讲透门道与真成本{ocr_hint} → "
                "结尾亮出老板做事底线和具体到店/咨询理由"
            )
            if questions:
                hook = f"开头一边切「{lead_subj}」{action_phrase}，一边直接回应客人最担心的事「{questions[0][:22]}」"
            elif pain_kws:
                hook = f"开头先给「{lead_subj}」真实近景，直接点破客人常踩的「{pain_kws[0][:12]}」误区"
            else:
                hook = f"前 3 秒把最抓眼的「{lead_subj}」{action_phrase}推到最前，配一句直击成本或选料的老板真话"
            a_level = "建信任（用实景与门道让人记住你靠谱）/ 促咨询进店"
            script_type = f"围绕「{lead_subj}」晒干活门道 / 算成本对比"
            viral_element = "真凭实据算细账 / 反常识内幕" if (proof_cnt > 0 or ocrs) else "过程拆解 / 真假细节对比"
        else:
            formula = (
                f"前 3 秒用「{lead_subj}」{light_short}{action_phrase}打头阵 → "
                f"依次串联「{subj_str}」细节画面配音讲清工艺与门道{ocr_hint} → "
                "结尾给出同城客人一看就懂的选择标准"
            )
            if questions:
                hook = f"第一眼放「{lead_subj}」{action_phrase}，画外音直接答「{questions[0][:22]}」"
            else:
                hook = f"第一眼直接切「{lead_subj}」{light_short}{action_phrase}，配一句让人意外的行业实话"
            a_level = "同城拉新（靠真实画面留住附近路人）"
            script_type = f"「{lead_subj}」无出镜实景解说 / 同城避坑"
            viral_element = "过程前后反差 / 行家选料门道"
    else:
        if has_aroll:
            formula = (
                f"前 3 秒从「{lead_subj}」切入点破大众误区 → "
                f"穿插「{subj_str}」真实画面讲清具体经历与关键细节{ocr_hint} → "
                "给出可照着做的判断标准，并留一个问题让评论区争起来"
            )
            if questions:
                hook = f"出镜直接拿大家追问最多的「{questions[0][:22]}」反着讲，同时穿插「{lead_subj}」画面"
            elif pain_kws:
                hook = f"开头用「别再……」句式打掉关于「{pain_kws[0][:12]}」的常见错觉，顺势带出「{lead_subj}」"
            else:
                hook = f"前 3 秒紧扣「{lead_subj}」抛一个反常识结论，靠「{light_short}」实拍增强现场说服力"
            a_level = "拉新涨粉（3 秒留住泛流量观众）/ 立住个人观点"
            script_type = f"围绕「{lead_subj}」聊真实踩坑与实操方法"
            viral_element = "反常识观点 / 过程前后对照"
        else:
            formula = (
                f"开头用「{lead_subj}」{action_phrase}抛一个狠数字或悬念 → "
                f"跟着节奏切换「{subj_str}」画面与重点拆解卡{ocr_hint} → "
                "结尾收成一句观众能转发收藏的干货口诀"
            )
            hook = f"第一帧先给「{lead_subj}」{light_short}{action_phrase}，直接抛出最关键的结果或代价数字"
            a_level = "泛流量拉新（纯画面强节奏抓停留与收藏）"
            script_type = f"「{lead_subj}」主题快节奏图解与实景拆解"
            viral_element = "代价对比 / 清单拆解"

    missing_alert: List[str] = []
    shooting_suggestions: List[str] = []
    if broll_count < 2:
        missing_alert.append(f"当前可穿插的细节特写和环境画面仅 {broll_count} 条，剪辑时会自动补入重点文字卡和图解画面，保证前 3 秒有变化")
    if sc["closeup"] == 0 and vp["usable_count"] > 0:
        shooting_suggestions.append(f"目前画面以中远景为主、缺少贴近拍「{lead_subj}」细节的特写镜头，下次补拍 2–3 条 3 秒以上的手部操作或成品近景会更抓人")
    if sc["wide"] == 0 and track == "store" and vp["usable_count"] > 0:
        shooting_suggestions.append("缺少交待店铺环境与真实门面的大景画面，顺手拍一条 3 秒环境扫镜能让本地客人更放心")
    if not has_aroll:
        missing_alert.append("缺少清晰真人说话素材，后续会自动走文案配音或引导补录一句开头口播")
    if vp["dark_names"]:
        dark_disp = ", ".join(_humanize_md_clip_name(n) for n in vp["dark_names"])
        shooting_suggestions.append(f"部分素材偏暗或逆光（{dark_disp}），后期会自动提亮保人脸；下次拍摄尽量让主角面向窗户或补一盏面光")
    if vp["shaky_names"]:
        shaky_disp = ", ".join(_humanize_md_clip_name(n) for n in vp["shaky_names"])
        shooting_suggestions.append(f"检测到个别镜头手持晃动偏大（{shaky_disp}），系统已自动避开晃动段起剪，下次可用双手稳住或垫高手机")
    if vp["blurry_names"]:
        blurry_disp = ", ".join(_humanize_md_clip_name(n) for n in vp["blurry_names"])
        shooting_suggestions.append(f"少数片段偏糊（{blurry_disp}），拍摄前擦下镜头并点一下屏幕对焦再开拍")
    if proof_cnt == 0 and track == "store" and not ocrs:
        missing_alert.append("还没拍到进货单、价目牌或前后对比等实拍凭据，补拍 1–2 张能明显提高私信和到店率")
    if not shooting_suggestions and vp["usable_count"] > 0:
        shooting_suggestions.append(
            f"现有素材光线与景别搭配较完整（{light_short}，含特写 {sc['closeup']} 条 / 中景 {sc['medium']} 条 / 全景 {sc['wide']} 条），可直接进入音画剪辑"
        )

    return {
        "track": track,
        "total_raw_duration_sec": total_dur,
        "has_usable_aroll": has_aroll,
        "observed_features": vp,
        "recommended_5a_level": a_level,
        "recommended_script_type": script_type,
        "recommended_viral_element": viral_element,
        "recommended_formula": formula,
        "recommended_hook": hook,
        "raw_pain_keywords_used": pain_kws[:6],
        "proof_assets_count": proof_cnt,
        "shooting_suggestions": shooting_suggestions,
        "gaps_and_remedy": missing_alert,
    }


def _build_contact_sheet(
    clips: List[Dict[str, Any]],
    frame_paths: Dict[int, Path],
    out_jpg: Path,
) -> Optional[Path]:
    """生成 4 列等比保持宽高比的素材接触表 00_contact_sheet.jpg，方便人/VLM 一眼审片。"""
    if not clips or not frame_paths:
        return None
    cols = min(4, max(1, len(clips)))
    rows = math.ceil(len(clips) / cols)
    tw, th = 270, 480
    hdr_h = 48
    cell_h = th + hdr_h
    pad = 12
    canvas = Image.new("RGB", (cols * (tw + pad) + pad, rows * (cell_h + pad) + pad), (18, 20, 26))
    draw = ImageDraw.Draw(canvas)
    f_path = find_commercial_font(verified_only=True)
    fnt = get_cached_font(f_path, 14)

    for idx, c in enumerate(clips):
        r, col = divmod(idx, cols)
        x0 = pad + col * (tw + pad)
        y0 = pad + r * (cell_h + pad)
        draw.rectangle([x0, y0, x0 + tw, y0 + cell_h], fill=(28, 32, 42), outline=(65, 74, 92), width=1)
        fp = frame_paths.get(idx)
        if fp and fp.is_file():
            try:
                with Image.open(fp) as im:
                    im_rgb = ImageOps.exif_transpose(im).convert("RGB")
                    thumb = ImageOps.pad(im_rgb, (tw, th), method=Image.Resampling.LANCZOS, color=(14, 16, 22))
                canvas.paste(thumb, (x0, y0 + hdr_h))
            except Exception:
                pass
        vg = c.get("video_grade", "usable")
        vg_cn = {"usable": "可用", "audio_only": "仅用声音", "ng": "建议跳过"}.get(vg, vg)
        tab = ",".join(c.get("taboo_tags") or [])
        line1 = f"#{idx+1} {c['filename'][:15]} ({c['duration_sec']:.1f}s)"
        line2 = f"清晰:{c['sharpness_score']:.0f} 稳:{c['stability_score']:.2f} {vg_cn}" + (f" [{tab}]" if tab else "")
        badge_col = (250, 204, 21) if vg == "audio_only" else ((248, 113, 113) if (vg == "ng" or tab) else (226, 232, 240))
        draw.text((x0 + 6, y0 + 4), line1, font=fnt, fill=(248, 250, 252))
        draw.text((x0 + 6, y0 + 24), line2, font=fnt, fill=badge_col)

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_jpg, quality=88)
    return out_jpg


def _load_visual_index_map(visual_index_path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    if not visual_index_path or not visual_index_path.exists():
        return {}
    raw = read_json(visual_index_path)
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):
        items = raw.get("clips") or raw.get("shots") or raw
        if isinstance(items, dict):
            for k, v in items.items():
                if isinstance(v, dict):
                    out[str(k)] = v
        elif isinstance(items, list):
            for v in items:
                if isinstance(v, dict) and v.get("filename"):
                    out[str(v["filename"])] = v
    elif isinstance(raw, list):
        for v in raw:
            if isinstance(v, dict) and v.get("filename"):
                out[str(v["filename"])] = v
    return out


def build_shot_log_dict(inv: Dict[str, Any]) -> Dict[str, Any]:
    """统一构造 00_shot_log.json 数据结构（消除 inventory_media 与 run_pipeline 重复代码）。"""
    return {
        "step": "00_shot_log",
        "input_dir": inv["input_dir"],
        "shots": [
            {
                "filename": c["filename"],
                "path": c["path"],
                "role": c["suggested_role"],
                "duration_sec": c["duration_sec"],
                "width": c["width"],
                "height": c["height"],
                "rotation_deg": c.get("rotation_deg", 0),
                "orientation": c.get("orientation", "portrait"),
                "best_in_sec": c["best_in_sec"],
                "sharpness_score": c["sharpness_score"],
                "stability_score": c["stability_score"],
                "motion_speed_px": c.get("motion_speed_px", 0.0),
                "accel_jitter_px": c.get("accel_jitter_px", 0.0),
                "camera_motion": c.get("camera_motion", "static"),
                "shot_size": c.get("shot_size", "medium"),
                "action_apex_sec": c.get("action_apex_sec", 0.0),
                "usable": c.get("usable", True),
                "excluded_windows": c.get("excluded_windows", []),
                "visual_indexed": c.get("visual_indexed", False),
                "audio_grade": c.get("audio_grade", "usable"),
                "video_grade": c.get("video_grade", "usable"),
                "taboo_tags": c.get("taboo_tags", []),
                "color_meta": c["color_meta"],
                "faces": c["faces"],
                "eye_anchor": c["eye_anchor"],
                "saliency_bbox": c["saliency_bbox"],
                "semantic_tags": c["semantic_tags"],
                "manual_tags": c["manual_tags"],
                "scene_group": c["scene_group"],
            }
            for c in inv["clips"]
        ],
    }


def inventory_directory(
    input_dir: Path,
    track: str,
    raw_intel: Optional[Dict[str, Any]] = None,
    contact_sheet_path: Optional[Path] = None,
    visual_index_path: Optional[Path] = None,
    shared_cache_dir: Optional[Path] = None,
    notes_out: Optional[Path] = None,
    voiceover_path: Optional[Path] = None,
) -> Dict[str, Any]:
    files = _collect_media_files_recursive(input_dir)
    audio_files = _collect_voiceover_audio_files(input_dir, voiceover_path=voiceover_path)
    has_voiceover_audio = bool(audio_files)
    inv_cache_dir = (shared_cache_dir / "inventory_cache") if shared_cache_dir else None
    if inv_cache_dir:
        inv_cache_dir.mkdir(parents=True, exist_ok=True)
    cached_hits = 0
    if inv_cache_dir and files:
        for f in files:
            try:
                if (inv_cache_dir / f"{fast_media_fingerprint(f, salt='inv_v3')}.json").is_file():
                    cached_hits += 1
            except Exception:
                pass
    if files or audio_files:
        eta = estimate_task_eta("inventory", clip_count=len(files) + len(audio_files), cached_count=cached_hits)
        vo_note = f" + {len(audio_files)} 条独立配音" if audio_files else ""
        print(f"[inventory] 发现 {len(files)} 段视频素材{vo_note}（缓存命中 {cached_hits} 段），预计耗时 {eta['label_cn']} ...")
    v_index = _load_visual_index_map(visual_index_path)
    clips: List[Dict[str, Any]] = []
    ffmpeg = find_bin("ffmpeg")

    with tempfile.TemporaryDirectory(prefix="svs_inv_vis_") as td:
        td_path = Path(td)
        rep_frames: List[Path] = []
        idx_to_frames: Dict[int, List[Path]] = {}
        idx_to_frame_boxes: Dict[int, List[List[Dict[str, Any]]]] = {}

        for f in files:
            meta = ffprobe_media(f)
            streams = meta.get("streams", [])
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_stream, a_map = pick_preferred_audio_stream(meta)
            if not v_stream:
                continue

            dur = float(meta.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
            geom = parse_video_stream_geometry(v_stream)
            dw, dh = geom["display_width"], geom["display_height"]
            vh = detect_vfr_hdr(meta)
            r_fps, avg_fps, is_vfr = vh["r_fps"], vh["avg_fps"], vh["is_vfr"]
            color_transfer = vh["color_transfer"] or "unknown"
            color_primaries = vh["color_primaries"] or "unknown"
            color_space = vh["color_space"] or "unknown"
            pix_fmt = vh["pix_fmt"] or "unknown"
            is_hdr = vh["was_hdr"]
            is_10bit = any(k in pix_fmt for k in ("10le", "10be", "p010"))

            v_idx_entry = v_index.get(f.name) or v_index.get(f.stem)
            inv_salt = "inv_v3" if (not a_map or a_map == "0:a:0") else f"inv_v3|{a_map}"
            fp_key = fast_media_fingerprint(f, salt=inv_salt) if inv_cache_dir else None
            cache_file = (inv_cache_dir / f"{fp_key}.json") if (inv_cache_dir and fp_key) else None
            if cache_file and cache_file.is_file():
                try:
                    quality = read_json(cache_file)
                except Exception:
                    quality = analyze_video_quality(f, dur, dw, dh, has_audio=(a_stream is not None), audio_map=a_map)
            else:
                quality = analyze_video_quality(f, dur, dw, dh, has_audio=(a_stream is not None), audio_map=a_map)
                if cache_file:
                    try:
                        write_json(cache_file, quality)
                    except Exception:
                        pass
            if v_idx_entry and isinstance(v_idx_entry.get("best_in_sec"), (int, float)):
                quality["best_in_sec"] = round(max(0.0, min(max(0.0, dur - 0.5), float(v_idx_entry["best_in_sec"]))), 2)

            issues = list(quality["issues"])
            if geom["rotation_deg"] != 0:
                issues.append(f"原片带旋转角度（{geom['rotation_deg']}°），会自动扶正")
            if is_hdr:
                issues.append("手机拍的高动态高光素材，剪辑前会自动还原自然色彩不发灰")
            if is_vfr:
                issues.append("手机原片帧率有波动，会自动统一成稳定 30 帧防止音画错位")
            if dw > dh:
                issues.append(f"横屏画面（{dw}x{dh}），会自动锁定主角居中裁成竖屏")
            if min(dw, dh) < 720 or max(dw, dh) < 1080:
                issues.append(f"清晰度偏低（{dw}x{dh}），建议少用或当辅助小画面")

            f_hint = _folder_role_hint(f, input_dir)
            explicit_aroll = bool(
                f_hint == "a_roll_candidate"
                or any(k in f.name.lower() for k in ("aroll", "a_roll", "talk", "口播"))
                or (v_idx_entry and v_idx_entry.get("role") == "a_roll_candidate")
            )
            if has_voiceover_audio and not explicit_aroll:
                role = "b_roll_candidate"
            else:
                role = classify_clip(f.name, a_stream, quality, dur, v_idx_entry=v_idx_entry, folder_hint=f_hint)
            tags_meta = meta.get("format", {}).get("tags", {}) or v_stream.get("tags", {}) or {}
            ctime = str(tags_meta.get("creation_time", ""))[:10]
            luma_band = "dark" if (quality.get("avg_luma") or 128) < 85 else ("bright" if (quality.get("avg_luma") or 128) > 165 else "mid")
            scene_group = f"shoot_{ctime or 'default'}_{geom['orientation']}_{luma_band}"
            rel_p = str(f.resolve().relative_to(input_dir.resolve())) if input_dir.resolve() in f.resolve().parents else f.name

            clip_idx = len(clips)
            clips.append({
                "filename": f.name,
                "rel_path": rel_p,
                "parent_dir": f.parent.name,
                "path": str(f.resolve()),
                "duration_sec": round(dur, 2),
                "width": dw,
                "height": dh,
                "coded_width": geom["coded_width"],
                "coded_height": geom["coded_height"],
                "rotation_deg": geom["rotation_deg"],
                "orientation": geom["orientation"],
                "r_fps": round(r_fps, 2),
                "avg_fps": round(avg_fps, 2),
                "is_vfr": is_vfr,
                "has_audio": a_stream is not None,
                "color_meta": {
                    "color_transfer": color_transfer,
                    "color_primaries": color_primaries,
                    "color_space": color_space,
                    "pix_fmt": pix_fmt,
                    "is_hdr": is_hdr,
                    "is_10bit": is_10bit,
                },
                "quality": quality,
                "best_in_sec": quality["best_in_sec"],
                "sharpness_score": quality["sharpness_score"],
                "stability_score": quality["stability_score"],
                "motion_speed_px": quality.get("motion_speed_px", 0.0),
                "accel_jitter_px": quality.get("accel_jitter_px", 0.0),
                "camera_motion": str((v_idx_entry or {}).get("camera_motion") or quality.get("camera_motion") or "static"),
                "shot_size": str((v_idx_entry or {}).get("shot_size") or "medium"),
                "action_apex_sec": float((v_idx_entry or {}).get("action_apex_sec") or quality.get("action_apex_sec") or 0.0),
                "issues": issues,
                "suggested_role": role,
                "usable": bool((v_idx_entry or {}).get("usable", dur >= 0.8)),
                "excluded_windows": list((v_idx_entry or {}).get("excluded_windows") or []),
                "audio_grade": "usable",
                "video_grade": "usable",
                "taboo_tags": [],
                "scene_group": scene_group,
                "faces": [],
                "eye_anchor": None,
                "saliency_bbox": None,
                "ocr_texts": [],
                "semantic_tags": [],
                "manual_tags": list((v_idx_entry or {}).get("manual_tags", [])),
                "description": str((v_idx_entry or {}).get("description") or ""),
                "visual_indexed": bool(v_idx_entry),
                "_v_idx_entry": v_idx_entry,
            })

            if ffmpeg and dur > 0.1:
                # 抽密帧：以前每段只抽 1–2 帧，画面里有什么基本靠猜，才会配错镜。
                # 现在按时长抽 2–6 帧（越长越密），全部过一遍本地视觉分类 + OCR。
                sample_ts = [quality["best_in_sec"]]
                n_extra = 1 if dur < 4.0 else (2 if dur < 8.0 else (3 if dur < 20.0 else 5))
                for k in range(1, n_extra + 1):
                    ts = round(min(dur - 0.3, max(0.2, dur * (k / (n_extra + 1)))), 2)
                    if all(abs(ts - t) >= 0.6 for t in sample_ts):
                        sample_ts.append(ts)
                for s_i, ts in enumerate(sample_ts):
                    rep_jpg = td_path / f"rep_{clip_idx:03d}_{s_i}.jpg"
                    run_cmd([
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{ts:.2f}", "-i", str(f),
                        "-frames:v", "1", "-q:v", "3", str(rep_jpg),
                    ], check=False)
                    if rep_jpg.exists():
                        rep_frames.append(rep_jpg)
                        idx_to_frames.setdefault(clip_idx, []).append(rep_jpg)

        vis_map = inspect_images(rep_frames)
        from vision_scene_labels import labels_to_tags, tag_groups
        for c_idx in range(len(clips)):
            f_list = idx_to_frames.get(c_idx, [])
            best_vr: Dict[str, Any] = {}
            frame_boxes_list: List[List[Dict[str, Any]]] = []
            seen_ocr_texts: List[str] = []
            for fp in f_list:
                vr = vis_map.get(str(fp), {})
                t_boxes = list(vr.get("texts", []) or [])
                frame_boxes_list.append(t_boxes)
                for tb in t_boxes:
                    txt_s = str(tb.get("text", "")).strip()
                    if txt_s and txt_s not in seen_ocr_texts:
                        seen_ocr_texts.append(txt_s)
                if not best_vr or (vr.get("faces") and not best_vr.get("faces")):
                    best_vr = vr
            faces = best_vr.get("faces", [])
            all_labels: List[Dict[str, Any]] = []
            for fp in f_list:
                for lb in (vis_map.get(str(fp), {}) or {}).get("labels") or []:
                    all_labels.append(lb)
            # 画面"讲什么"必须由大模型判（用户 2026-11-23 明确要求）。
            # 本地 ImageNet 标签只给物件级、置信度常 <0.3，拿它当语义依据就是假装有依据。
            # 2026-11-24 实测补上最前一级：Agent 逐帧看过的判定（visual index）。
            # 以前这里只认本地分类，Agent 判完的语义被当成 pending_agent 丢掉了。
            agent_tags = [str(t).strip() for t in ((clips[c_idx].get("_v_idx_entry") or {}).get("semantic_tags") or [])
                          if str(t).strip()]
            if agent_tags:
                clips[c_idx]["scene_tags_zh"] = agent_tags[:8]
                clips[c_idx]["scene_tag_groups"] = tag_groups(agent_tags[:8])
                clips[c_idx]["scene_labels_source"] = "agent"
            elif _local_vision_allowed():
                scene_tags, label_evidence = labels_to_tags(all_labels)
                clips[c_idx]["scene_tags_zh"] = scene_tags
                clips[c_idx]["scene_tag_groups"] = tag_groups(scene_tags)
                clips[c_idx]["scene_label_evidence"] = label_evidence[:6]
                clips[c_idx]["scene_labels_source"] = "local_fallback_accepted"
            else:
                clips[c_idx]["scene_tags_zh"] = []
                clips[c_idx]["scene_labels_source"] = "pending_agent"
            clips[c_idx]["faces"] = faces
            ve = clips[c_idx].get("_v_idx_entry")
            if not (ve and ve.get("shot_size")):
                if faces and isinstance(faces[0].get("bbox"), dict):
                    f_h = float(faces[0]["bbox"].get("h", 0.0))
                    clips[c_idx]["shot_size"] = "closeup" if f_h >= 0.24 else ("medium" if f_h >= 0.11 else "wide")
                else:
                    sal = best_vr.get("saliency")
                    s_area = float(sal.get("w", 0.0)) * float(sal.get("h", 0.0)) if isinstance(sal, dict) else 0.2
                    clips[c_idx]["shot_size"] = "closeup" if s_area >= 0.35 else ("medium" if s_area >= 0.12 else "wide")
            if faces:
                f0 = faces[0]
                clips[c_idx]["eye_anchor"] = {
                    "cx": round(float(f0.get("eye_cx", 0.5)), 4),
                    "cy": round(float(f0.get("eye_cy", 0.36)), 4),
                    "eye_open_ratio": round(float(f0.get("eye_open_ratio", 0.25)), 4),
                }
            clips[c_idx]["saliency_bbox"] = best_vr.get("saliency")
            idx_to_frame_boxes[c_idx] = frame_boxes_list
            clips[c_idx]["ocr_texts"] = seen_ocr_texts
            clips[c_idx]["semantic_tags"] = _infer_semantic_tags(
                clips[c_idx]["filename"], best_vr, clips[c_idx]["quality"].get("avg_luma"), v_idx_entry=ve
            )
            clips[c_idx]["taboo_tags"] = _infer_taboo_tags(clips[c_idx]["filename"], seen_ocr_texts, v_idx_entry=ve)

        primary_frames = {ci: fl[0] for ci, fl in idx_to_frames.items() if fl}
        for c_idx, c in enumerate(clips):
            ve = c.pop("_v_idx_entry", None)
            ag, vg, grade_reasons = _assess_av_grades(
                c["filename"],
                c["has_audio"],
                c["quality"],
                c["faces"],
                idx_to_frame_boxes.get(c_idx, []),
                c["suggested_role"],
                v_idx_entry=ve,
            )
            c["audio_grade"] = ag
            c["video_grade"] = vg
            c["issues"].extend(grade_reasons)
            if vg == "ng":
                c["usable"] = False

        notes = load_media_notes(input_dir)
        if notes:
            filled = 0
            for c in clips:
                note_s = _note_for(notes, str(c.get("filename") or ""), str(c.get("rel_path") or ""))
                if note_s:
                    c["description"] = note_s
                    if note_s not in c["manual_tags"]:
                        c["manual_tags"] = list(c["manual_tags"]) + [note_s]
                    filled += 1
            if filled:
                print(f"[inventory] 读到素材说明 {filled}/{len(clips)} 条（这是 B-roll 能与台词对上的一手依据）")

        if contact_sheet_path is not None:
            _build_contact_sheet(clips, primary_frames, contact_sheet_path)

    for af in audio_files:
        try:
            meta_a = ffprobe_media(af)
        except Exception:
            continue
        a_stream, _ = pick_preferred_audio_stream(meta_a)
        if not a_stream:
            continue
        dur_a = float(meta_a.get("format", {}).get("duration") or a_stream.get("duration") or 0.0)
        if dur_a < 0.5:
            continue
        rel_a = str(af.resolve().relative_to(input_dir.resolve())) if input_dir.resolve() in af.resolve().parents else af.name
        clips.append({
            "filename": af.name,
            "rel_path": rel_a,
            "parent_dir": af.parent.name,
            "path": str(af.resolve()),
            "media_type": "audio_voiceover",
            "duration_sec": round(dur_a, 2),
            "width": 0,
            "height": 0,
            "coded_width": 0,
            "coded_height": 0,
            "rotation_deg": 0,
            "orientation": "audio_only",
            "r_fps": 0.0,
            "avg_fps": 0.0,
            "is_vfr": False,
            "has_audio": True,
            "color_meta": {
                "color_transfer": "none",
                "color_primaries": "none",
                "color_space": "none",
                "pix_fmt": "none",
                "is_hdr": False,
                "is_10bit": False,
            },
            "quality": {
                "sharpness_score": 0.0,
                "stability_score": 1.0,
                "silence_ratio": 0.0,
                "dyn_range_db": 15.0,
                "best_in_sec": 0.0,
                "issues": [],
            },
            "best_in_sec": 0.0,
            "sharpness_score": 0.0,
            "stability_score": 1.0,
            "motion_speed_px": 0.0,
            "accel_jitter_px": 0.0,
            "camera_motion": "static",
            "shot_size": "audio_only",
            "action_apex_sec": 0.0,
            "issues": ["独立纯音频配音轨，将作为主声音直接驱动全片实拍画面"],
            "suggested_role": "a_roll_candidate",
            "usable": True,
            "excluded_windows": [],
            "audio_grade": "usable",
            "video_grade": "audio_only",
            "taboo_tags": [],
            "scene_group": "voiceover_audio",
            "faces": [],
            "eye_anchor": None,
            "saliency_bbox": None,
            "ocr_texts": [],
            "semantic_tags": ["配音旁白"],
            "scene_tags_zh": [],
            "scene_labels_source": "audio_only",
            "manual_tags": [],
            "description": "独立主配音音轨",
            "visual_indexed": False,
        })

    # B-roll 能不能跟台词对上，取决于素材侧有没有"主题词"（文件名/文件夹名/OCR/素材说明）。
    # 这里把没有主题词的素材列出来，并给一份可以直接填空的说明骨架，避免到剪辑时才发现对不上。
    from broll_semantics import concepts_of, describe_clip

    untagged: List[str] = []
    for c in clips:
        if c.get("suggested_role") != "b_roll_candidate":
            continue
        topic = [k for k in concepts_of(describe_clip(c)) if k not in ("环境空镜", "人物出镜")]
        if not topic:
            untagged.append(str(c.get("filename") or ""))
    # 骨架**不写在素材目录根上**（用户实测：Agent 把过程文件撒进他的素材目录）。
    # 素材目录下只允许出现一个顶层工作目录 WORK_DIR_NAME，骨架放它里面；
    # 想贴着素材放，用 --notes-out 自己指定（那是你自己知道在哪的路径）。
    skeleton_written = ""
    if untagged and not notes:
        skeleton = notes_out or (input_dir / WORK_DIR_NAME / "素材说明_待填写.txt")
        if not skeleton.is_file():
            lines = ["# 一行一条：文件名 + 一句画面内容（这句话会用来跟口播文案对齐，越具体越准）"]
            lines += [f"{name} " for name in untagged]
            try:
                skeleton.parent.mkdir(parents=True, exist_ok=True)
                skeleton.write_text("\n".join(lines) + "\n", encoding="utf-8")
                skeleton_written = str(skeleton)
            except Exception as exc:
                print(f"[inventory] [WARN] 素材说明骨架写不出来（{exc}），不影响盘点")
        else:
            skeleton_written = str(skeleton)

    recommendation = recommend_angle(clips, track, raw_intel=raw_intel)
    return {
        "input_dir": str(input_dir.resolve()),
        "clip_count": len(clips),
        "clips": clips,
        "untagged_broll": untagged,
        "notes_skeleton": skeleton_written,
        "media_notes_used": bool(notes),
        "contact_sheet": str(contact_sheet_path.resolve()) if contact_sheet_path and contact_sheet_path.exists() else None,
        "visual_index_used": bool(v_index),
        "recommendation": recommendation,
    }


def render_markdown_summary(data: Dict[str, Any]) -> str:
    rec = data["recommendation"]
    lines = [
        "# 素材盘点与选题思路建议（大白话版）",
        "",
        f"- **盘点素材总数**：{data['clip_count']} 条（累计原始时长 {rec['total_raw_duration_sec']} 秒）",
        f"- **适用方向**：{'帮实体店拉本地客人（同城获客）' if rec['track']=='store' else '帮个人账号涨粉引流'}",
        f"- **这条片子适合干嘛用**：{rec['recommended_5a_level']}",
        f"- **建议怎么拍的类型**：{rec.get('recommended_script_type', '晒干活过程 / 聊行业看法')}",
        f"- **建议靠什么吸引人**：{rec.get('recommended_viral_element', '算钱对比 / 前后反差')}",
        "- **需要你顺手补一句的素材**：" + (
            f"{len(data.get('untagged_broll') or [])} 条（文件名和画面都读不出内容，已生成填空骨架："
            f"{(WORK_DIR_NAME + '/' + Path(data['notes_skeleton']).name) if data.get('notes_skeleton') else '（写不出，见上面的警告）'}，一行填一句就行；"
            "不填的话剪辑时这些画面跟口播对不上，系统会照实标出来，不会瞎配）"
            if data.get("untagged_broll") else "无，素材侧都有可读的内容线索"
        ),
        f"- **整条串起来怎么讲**：{rec['recommended_formula']}",
        f"- **开头 3 秒抓人建议**：{rec['recommended_hook']}",
        "",
        "## 素材明细与画面体检表",
        "",
        "| 素材 | 尺寸/旋转 | 时长 | 色彩/帧率 | 最佳起剪点 | 清晰度/稳度 | 画面里有什么 | 建议当什么用 | 体检提示 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- | :--- |",
    ]
    for idx_c, c in enumerate(data["clips"], start=1):
        diag = "；".join(c["issues"]) if c["issues"] else "正常可用"
        is_vo = c.get("media_type") == "audio_voiceover"
        hdr_tag = "无" if is_vo else ("高动态(自动还原)" if c["color_meta"]["is_hdr"] else "标准")
        vfr_tag = "纯音频" if is_vo else ("变帧(需统一)" if c["is_vfr"] else "稳帧")
        tags_str = ",".join([*c["semantic_tags"][:4], *([c["description"]] if c.get("description") else [])]) or "-"
        face_str = "独立主配音" if is_vo else (f"{len(c['faces'])}人出镜" if c["faces"] else "无人物正脸")
        dim_str = "纯音频" if is_vo else (f"{c['width']}x{c['height']}" + (f"({c.get('rotation_deg',0)}°)" if c.get("rotation_deg") else ""))
        disp_name = _humanize_md_clip_name(c["filename"], clip=c, index=idx_c)
        role_zh = "主声音（独立配音）" if is_vo else ("真人出镜说话" if c["suggested_role"] == "a_roll_candidate" else "细节特写/环境补拍")
        lines.append(
            f"| `{disp_name}` | {dim_str} | {c['duration_sec']}s | {hdr_tag}/{vfr_tag} | "
            f"{c['best_in_sec']:.2f}s | {c['sharpness_score']:.0f}/{c['stability_score']:.2f} | "
            f"{face_str}({tags_str}) | "
            f"{role_zh} | {diag} |"
        )
    if rec.get("observed_features"):
        obs = rec["observed_features"]
        sc = obs.get("shot_counts") or {}
        subjs_s = "、".join(obs.get("subjects") or []) or "待补画面说明"
        lines.extend([
            "",
            "## 画面实测特征与拍摄建议",
            f"- **拍到的核心主体/场景**：{subjs_s}",
            f"- **整体光线与影调**：{obs.get('lighting_style', '自然光')}",
            f"- **景别与动作分布**：特写 {sc.get('closeup', 0)} 条 · 中景 {sc.get('medium', 0)} 条 · 全景 {sc.get('wide', 0)} 条 · 带运镜 {obs.get('moving_count', 0)} 条 · 带动作峰值 {obs.get('action_apex_count', 0)} 条",
        ])
        for sug in (rec.get("shooting_suggestions") or []):
            lines.append(f"- **拍摄建议**：{sug}")
    if rec["gaps_and_remedy"]:
        lines += ["", "## 素材缺口与自动补救建议"] + [f"- {g}" for g in rec["gaps_and_remedy"]]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="深度素材盘点、分镜日志与多模态视觉索引融合")
    parser.add_argument("--input-dir", required=True, help="原始素材文件夹路径")
    parser.add_argument("--output", required=True, help="输出 00_inventory.json 路径")
    parser.add_argument("--track", choices=["store", "creator"], default="store", help="门店轨或博主轨")
    parser.add_argument("--raw-intel", help="可选：00_raw_intel.json 路径")
    parser.add_argument("--visual-index", help="可选：00_visual_index.json 路径（多模态看图真实语义/禁忌标注）")
    parser.add_argument(
        "--notes-out",
        help=f"素材说明填空骨架写到哪里（默认写到素材目录下的 {WORK_DIR_NAME}/素材说明_待填写.txt；"
             "素材目录根上不落任何文件）",
    )
    args = parser.parse_args()

    out_json = Path(args.output)
    raw_intel = None
    intel_path = Path(args.raw_intel) if args.raw_intel else (out_json.parent / "00_raw_intel.json")
    if intel_path.exists():
        raw_intel = read_json(intel_path)

    vis_idx_path = Path(args.visual_index) if args.visual_index else (out_json.parent / "00_visual_index.json")
    notes_out = Path(args.notes_out) if getattr(args, "notes_out", None) else None
    contact_sheet = out_json.parent / "00_contact_sheet.jpg"
    inv = inventory_directory(
        Path(args.input_dir),
        args.track,
        raw_intel=raw_intel,
        contact_sheet_path=contact_sheet,
        visual_index_path=vis_idx_path if vis_idx_path.exists() else None,
        notes_out=notes_out,
    )
    write_json(out_json, inv)

    shot_log = build_shot_log_dict(inv)
    shot_log_path = out_json.parent / "00_shot_log.json"
    write_json(shot_log_path, shot_log)

    out_md = out_json.with_suffix(".md")
    out_md.write_text(render_markdown_summary(inv), encoding="utf-8")
    print(f"[inventory] 已盘点 {inv['clip_count']} 条素材 -> {out_json} & {shot_log_path}")


if __name__ == "__main__":
    main()
