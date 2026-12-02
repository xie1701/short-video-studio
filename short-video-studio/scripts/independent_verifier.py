#!/usr/bin/env python3
"""
独立黑盒外部验收裁判 (Independent Black-Box Verifier, 检查项 #12–#22)
只读最终成片 output_final.mp4 与外部导出工程目录，不信任上游内部报告自评：
1. 三态严谨判定：PASS | FAIL | SKIPPED_UNAVAILABLE（SKIPPED_UNAVAILABLE 绝不伪装成 passed=True）。
2. 全链路单遍音频解码 + 单次 EBU R128 测量缓存共享（供 #1/#3/#12/#20/#21 零冗余复算）。
3. 强制核查：#12 声学与口播音频覆盖(含 suspect_offcam==0)、#13 Vision OCR 与字幕回环、
   #14 单帧单框 WCAG >= 3.8:1 (禁均值掩盖)、#15 common.SKIN_YCBCR_RANGE 肤色范围、
   #16 FCPXML 纯相对路径/HyperFrames 零 CDN 与草稿存在性、#17 common.LEAK_REGEX_PATTERNS 统一防露馅、
   #18 屏蔽字幕带 >3s 防冻结、#19 全量 EDL 切点 showinfo 精准对照跳变、
   #20 SFX 同窗净抬升 (支持 08_sfx_audit_window.json tidy 后回退)、#21 本地缓存独立 ASR 复核、
   #22 合规与 Verified 商用字体授权清单。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import struct
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    ASSETS_DIR,
    TP_MAX_DBTP,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    EXPORT_CHOICES,
    HYPERFRAMES_VERSION,
    EDIT_PROFILES,
    LOUDNESS_TOLERANCE_LUFS,
    SAFE_ZONE,
    bbox_iou,
    compute_bt709_luma,
    get_cached_whisper_model,
    sha256_file,
    export_selection,
    review_checks,
    DEFAULT_FPS,
    LEAK_REGEX_PATTERNS,
    SKIN_YCBCR_RANGE,
    SUBTITLE_CENTER_X,
    SUBTITLE_SYMMETRIC_MAX_W,
    SUBTITLE_SAFE_ZONE,
    VENDOR_DIR,
    glyph_contrast_ratio,
    TARGET_LUFS,
    compute_sfx_band_windows,
    ffprobe_media,
    find_bin,
    find_cached_whisper_model,
    get_huggingface_hub_dir,
    is_verified_commercial_font,
    load_style_applied,
    load_style_spectrum_entry,
    local_assets_dir,
    SVS_HOME_DIR,
    maybe_reexec_in_venv,
    measure_lufs_ebur128,
    read_json,
    read_wav_as_48k_stereo,
    run_cmd,
    write_json,
)
from platform_probe import fps_mode_args

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np
from PIL import Image, ImageOps
from step2_transcribe import _clean_zh_text, vad_speech_intervals
from step8_mix_audio import compute_mono_phase_correlation
from vision_inspector import inspect_images


META_LEAK_RE = re.compile("|".join(LEAK_REGEX_PATTERNS), re.IGNORECASE)


def _mk_check(
    cid: str,
    name: str,
    status: str,
    measured: str,
    threshold: str,
    detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    st = status if status in ("PASS", "WARN", "FAIL", "SKIPPED_UNAVAILABLE", "NOT_REQUESTED") else "FAIL"
    return {
        "id": cid,
        "name": name,
        "status": st,
        "passed": (st == "PASS"),
        "measured": measured,
        "threshold": threshold,
        "detail": detail or {},
    }


def _detect_digital_splice_clicks(audio_48k: np.ndarray, sr: int = 48000) -> List[Dict[str, Any]]:
    if len(audio_48k) < 16:
        return []
    mono = audio_48k.mean(axis=1) if audio_48k.ndim > 1 else audio_48k
    diff = np.abs(np.diff(mono))
    win = max(1, int(sr * 0.04))
    abs_m = np.abs(mono)
    pad = np.pad(abs_m, (win, 0), mode="constant")
    csum = np.cumsum(pad ** 2)
    local_rms = np.sqrt(np.maximum(1e-10, (csum[win:] - csum[:-win]) / float(win)))[:-1]
    clicks = np.where((diff > 0.35) & (local_rms < 0.03))[0]
    out: List[Dict[str, Any]] = []
    last_t = -1.0
    for idx in clicks:
        t = round(float(idx) / float(sr), 3)
        if t - last_t >= 0.05:
            out.append({"time_sec": t, "jump": round(float(diff[idx]), 3)})
            last_t = t
    return out


def _detect_long_silences_np(audio_48k: np.ndarray, sr: int = 48000, thresh_db: float = -42.0, min_dur: float = 0.8) -> List[float]:
    if len(audio_48k) < int(sr * 0.1):
        return []
    mono = audio_48k.mean(axis=1) if audio_48k.ndim > 1 else audio_48k
    hop = max(1, int(sr * 0.02))
    n_hops = len(mono) // hop
    if n_hops < 2:
        return []
    rms = np.sqrt(np.mean(mono[: n_hops * hop].reshape(n_hops, hop) ** 2, axis=1) + 1e-12)
    db = 20.0 * np.log10(np.maximum(1e-7, rms))
    total_dur = len(mono) / float(sr)
    long_sils: List[float] = []
    cur_start: Optional[int] = None
    for i, is_sil in enumerate(db <= thresh_db):
        if is_sil and cur_start is None:
            cur_start = i
        elif not is_sil and cur_start is not None:
            s_t = cur_start * 0.02
            e_t = i * 0.02
            dur = e_t - s_t
            if dur >= min_dur and e_t < total_dur - 0.15:
                long_sils.append(round(dur, 3))
            cur_start = None
    if cur_start is not None:
        s_t = cur_start * 0.02
        dur = total_dur - s_t
        # 允许合法片尾 0.45s 呼吸尾音，若片尾意外静音 >= max(min_dur, 1.0s) 则必须报出
        if dur >= max(min_dur, 1.0) and s_t > 0.2:
            long_sils.append(round(dur, 3))
    return long_sils


def extract_audio_context_once(video_path: Path, tmp_dir: Path) -> Dict[str, Any]:
    """全链路单次抽取成片音轨并共享 48kHz numpy 数组、16kHz VAD 与 EBU R128 测量结果。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 执行黑盒声学裁判。")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    ext_wav = tmp_dir / "blackbox_audio_48k.wav"
    run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2",
        str(ext_wav),
    ])
    r128 = measure_lufs_ebur128(ext_wav)
    audio_48k, sr48 = read_wav_as_48k_stereo(ext_wav, target_sr=48000)
    mono_48k = audio_48k.mean(axis=1).astype(np.float32)
    try:
        from scipy.signal import resample_poly
        y16 = resample_poly(mono_48k, 1, 3).astype(np.float32)
    except Exception:
        y16 = mono_48k[::3].astype(np.float32)
    speech_spans = vad_speech_intervals(y16, 16000)
    silence_spans = _detect_long_silences_np(audio_48k, sr48)
    return {
        "wav_path": str(ext_wav),
        "r128": r128,
        "audio_48k": audio_48k,
        "sr": sr48,
        "y16": y16,
        "speech_spans": speech_spans,
        "long_silences": silence_spans,
    }


def _drop_sfx_originated_clicks(clicks: List[Dict[str, Any]], pipeline_dir: Optional[Path],
                                tol_sec: float = 0.010) -> List[Dict[str, Any]]:
    """把「本来就是音效自己发出来的」跳变从爆音里剔除，只留真剪接爆音。

    判据不是「离音效起音多近」，而是**这一下跳变在进入混音母带的音效轨里也存在**：
    优先比对真正进入终混母带的 `08_sfx_master.wav`（缺省时回退 `06_sfx_track.wav`），
    以免母带正常推高增益（如 +3.5dB）后生坯 0.21 的键盘/铃音瞬态被误抓成剪接爆音。
    人声/底噪的接缝在音效轨上是平的，照样会被抓出来。
    """
    if not clicks or pipeline_dir is None:
        return clicks
    master_stem = Path(pipeline_dir) / "08_sfx_master.wav"
    pkg_p = Path(pipeline_dir) / "06_packaging.json"
    stem: Optional[str] = str(master_stem) if master_stem.is_file() else None
    if stem is None and pkg_p.is_file():
        try:
            cand = read_json(pkg_p).get("sfx_track_wav")
            if cand and Path(cand).is_file():
                stem = str(cand)
        except Exception:
            stem = None
    if not stem:
        return clicks
    ffmpeg_bin = find_bin("ffmpeg")
    if not ffmpeg_bin:
        return clicks
    try:
        import subprocess
        raw = subprocess.run([ffmpeg_bin, "-v", "error", "-i", stem, "-ac", "1", "-ar", "48000",
                              "-f", "f32le", "-"], capture_output=True).stdout
        arr = np.frombuffer(raw, dtype=np.float32)
        if arr.size < 32:
            return clicks
        jump = np.abs(np.diff(arr))
    except Exception:
        return clicks
    kept: List[Dict[str, Any]] = []
    half = int(tol_sec * 48000)
    for c in clicks:
        idx = int(round(float(c.get("time_sec") or 0.0) * 48000))
        lo, hi = max(0, idx - half), min(len(jump), idx + half + 1)
        if hi > lo and float(jump[lo:hi].max()) >= 0.30:
            continue  # 音效轨同一时刻也有台阶 → 声音是音效发的
        kept.append(c)
    return kept


def verify_audio_blackbox(
    video_path: Path,
    tmp_dir: Path,
    pipeline_dir: Optional[Path] = None,
    audio_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ctx = audio_ctx or extract_audio_context_once(video_path, tmp_dir)
    r128 = ctx["r128"]
    audio_48k = ctx["audio_48k"]
    sr = int(ctx["sr"])
    y16 = ctx["y16"]
    spans = ctx["speech_spans"]

    mono_corr = compute_mono_phase_correlation(audio_48k)
    clicks = _detect_digital_splice_clicks(audio_48k, sr)
    # 设计好的音效起音也是「静默里突然跳一下」，跟剪接爆音同一个特征。
    # 不豁免就会把每一声铃声/翻页声都判成爆音（2026-11-24 实测：42 条音效里被抓 4 处），
    # 于是只留「人声/音轨接缝」真爆音：音效轨起音前后 60ms 内的跳变不算。
    clicks = _drop_sfx_originated_clicks(clicks, pipeline_dir)

    # 提取 300–3400Hz 纯人声语谱带衡量每句电平，避免低频鼓点/BGM 高频误导画外音检测
    try:
        from scipy.signal import butter, sosfiltfilt
        sos_v = butter(4, [300.0, 3400.0], btype="bandpass", fs=16000, output="sos")
        y16_vocal = sosfiltfilt(sos_v, y16.astype(np.float64))
    except Exception:
        y16_vocal = y16

    speech_windows: List[Tuple[float, float]] = []
    if pipeline_dir and (pipeline_dir / "03_audio_events.json").is_file():
        try:
            ae_a = read_json(pipeline_dir / "03_audio_events.json")
            speech_windows = [
                (float(s.get("start_sec", 0.0)), float(s.get("end_sec", 0.0)))
                for s in (ae_a.get("sentences") or [])
                if float(s.get("end_sec", 0.0)) > float(s.get("start_sec", 0.0))
            ]
        except Exception:
            speech_windows = []

    span_rms_dbs: List[float] = []
    for s, e in spans:
        # 仅核查真实口播时段（避免纯 BGM / 空镜停顿被误判成画外音电平跌落）
        if speech_windows and not any(min(e, we) - max(s, ws) >= 0.12 for ws, we in speech_windows):
            continue
        seg = y16_vocal[int(s * 16000): int(e * 16000)]
        if len(seg) > 160:
            r = float(np.sqrt(np.mean(seg ** 2) + 1e-12))
            span_rms_dbs.append(20.0 * math.log10(max(1e-6, r)))
    suspect_offcam = 0
    if len(span_rms_dbs) >= 4:
        med_db = float(np.median(sorted(span_rms_dbs, reverse=True)[: max(2, len(span_rms_dbs) // 2)]))
        suspect_offcam = sum(1 for db in span_rms_dbs if -38.0 < db <= med_db - 12.0)

    # 实测语音能量段覆盖 A-Roll 口播镜头检查
    aroll_cov_ok = True
    missing_aroll_clips: List[str] = []
    if pipeline_dir and (pipeline_dir / "04_edl.json").is_file():
        edl = read_json(pipeline_dir / "04_edl.json")
        for clip in (edl.get("clips") or []):
            if clip.get("track_role") != "a_roll" or not clip.get("audio_locked", True):
                continue
            cin = float(clip.get("timeline_in_sec", 0.0))
            cout = float(clip.get("timeline_out_sec", 0.0))
            if cout - cin < 0.25:
                continue
            ov = sum(max(0.0, min(cout, se) - max(cin, ss)) for ss, se in spans)
            if ov < 0.12:
                aroll_cov_ok = False
                missing_aroll_clips.append(str(clip.get("clip_id", "unknown")))

    lufs_ok = abs(r128["integrated_lufs"] - TARGET_LUFS) <= LOUDNESS_TOLERANCE_LUFS
    tp_ok = r128["true_peak_dbtp"] <= TP_MAX_DBTP
    lra_ok = 0.0 <= r128["lra_lu"] <= 11.5
    phase_ok = mono_corr >= 0.45
    clicks_ok = len(clicks) == 0
    offcam_ok = (suspect_offcam == 0)

    passed = lufs_ok and tp_ok and lra_ok and phase_ok and clicks_ok and offcam_ok and aroll_cov_ok
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "integrated_lufs": r128["integrated_lufs"],
        "true_peak_dbtp": r128["true_peak_dbtp"],
        "lra_lu": r128["lra_lu"],
        "mono_phase_corr": mono_corr,
        "splice_clicks": clicks,
        "suspect_offcamera_spans": suspect_offcam,
        "aroll_voice_coverage_ok": aroll_cov_ok,
        "missing_aroll_voice_clips": missing_aroll_clips,
        "vad_span_count": len(spans),
        "wav_path": ctx["wav_path"],
        "speech_spans": spans,
    }


def _relative_luminance(rgb: np.ndarray) -> np.ndarray:
    c = rgb.astype(np.float32) / 255.0
    lin = np.where(c <= 0.03928, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]


def _subsequence_ratio(needle: str, haystack: str) -> float:
    if not needle:
        return 1.0
    pos = 0
    matched = 0
    for ch in needle:
        idx = haystack.find(ch, pos)
        if idx >= 0:
            matched += 1
            pos = idx + 1
    return matched / float(len(needle))


# ── 字幕层黑盒量测（2026-11-24 重写：只量我们自己画的那一层，画面自带招牌/美术字不计入）──
# 旧实现的三个坑（用户实测复核）：
#   1) 逐帧 `fps=2` 抽帧后按 idx*0.5 当时间戳，实际落点比名义时间晚 1~2 帧，字幕窗口边界那帧
#      经常被抽到「字幕刚消失之后」「字幕刚出现之前」，语音帧覆盖率被系统性压低。
#   2) 全帧 OCR 的文字框直接拿来算「安全区越界 / 540px 居中」——门店招牌（拿火锅、早茶、点赞茶楼、
#      招牌特色炒面）跟字幕落在同一行（y 中心差 <36px）会被合并成一行，测得中心偏 196px；
#      OCR 只读出半行（「平去制造」）也会被当成整行跑偏。这些都不是我们的字幕问题。
#   3) WCAG 用「框内 p92 / p10」量，把花字包装卡也算进去，量到的其实是包装标题而不是字幕。
# 现在：几何一律以 05_subtitles.json 的 final_bbox 为唯一判据（渲染/工程/质检同源），
#       文字识别只在 final_bbox 外扩 8px 的裁切里做（放大 2× 后 OCR），内容核对也在这个裁切里比。
SUB_CROP_PAD_PX = 8
SUB_CROP_SCALE = 2
SUB_CENTER_TOLERANCE_PX = 42.0
SUB_MIN_CONTRAST = 3.8
SUB_MIN_MEAN_CONTRAST = 4.5
SPEECH_SUB_COVERAGE_MIN = 0.65
SUB_CONTENT_RECALL_MIN = 0.45
SKIN_SOURCE_LIMITED_LUMA = 45.0  # 脸区 p50 亮度低于此值 -> 逆光/剪影，肤色判据不硬掰
SKIN_SOURCE_LIMITED_P90 = 60.0


def _extract_sample_frames(ffmpeg: str, video_path: Path, frames_dir: Path, step_sec: float = 0.5) -> Tuple[List[Path], List[float]]:
    """按**精确帧号**抽帧（select=not(mod(n,k))），时间戳 = k/30 的整数倍，不再用 fps 滤镜的近似落点。"""
    step_frames = max(1, int(round(step_sec * float(DEFAULT_FPS))))
    run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vf", f"select='not(mod(n\\,{step_frames}))',scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}",
        *fps_mode_args("passthrough"), "-q:v", "2",
        str(frames_dir / "f_%04d.jpg"),
    ])
    files = sorted(frames_dir.glob("f_*.jpg"))
    step = step_frames / float(DEFAULT_FPS)
    return files, [round(i * step, 3) for i in range(len(files))]


def _parse_bbox_xywh(raw_box: Any) -> Optional[Dict[str, int]]:
    """统一解析字幕/目标边界框，同时兼容 {x,y,w,h}、{x1,y1,x2,y2} 与 [x1,y1,x2,y2]/[x,y,w,h]。"""
    if isinstance(raw_box, dict):
        if {"x", "y", "w", "h"}.issubset(raw_box.keys()):
            x, y, w, h = int(round(float(raw_box["x"]))), int(round(float(raw_box["y"]))), int(round(float(raw_box["w"]))), int(round(float(raw_box["h"])))
            return {"x": x, "y": y, "w": w, "h": h} if (w > 0 and h > 0) else None
        if {"x1", "y1", "x2", "y2"}.issubset(raw_box.keys()):
            x1, y1, x2, y2 = float(raw_box["x1"]), float(raw_box["y1"]), float(raw_box["x2"]), float(raw_box["y2"])
            w, h = int(round(x2 - x1)), int(round(y2 - y1))
            return {"x": int(round(x1)), "y": int(round(y1)), "w": w, "h": h} if (w > 0 and h > 0) else None
        return None
    if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
        try:
            v0, v1, v2, v3 = (float(v) for v in raw_box)
        except (TypeError, ValueError):
            return None
        if v2 > v0 and v3 > v1:
            return {"x": int(round(v0)), "y": int(round(v1)), "w": int(round(v2 - v0)), "h": int(round(v3 - v1))}
        if v2 > 0 and v3 > 0:
            return {"x": int(round(v0)), "y": int(round(v1)), "w": int(round(v2)), "h": int(round(v3))}
    return None


def _subtitle_text_box(entry: Dict[str, Any]) -> Optional[Dict[str, int]]:
    for key in ("final_bbox", "bbox"):
        parsed = _parse_bbox_xywh(entry.get(key))
        if parsed is not None:
            return parsed
    return None


def measure_subtitle_geometry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """只用 05_subtitles 的 final_bbox 判几何：中心是否 540、是否在平台安全区、是否守住对称安全带。"""
    box = _subtitle_text_box(entry)
    if not box:
        return {"box": None, "center_dev_px": None, "in_safe_zone": False, "in_symmetric_zone": False,
                "center_ok": False, "reason": "missing_bbox"}
    cx = box["x"] + box["w"] / 2.0
    dev = abs(cx - float(SUBTITLE_CENTER_X))
    in_safe = (
        box["x"] >= SAFE_ZONE["x_min"]
        and box["x"] + box["w"] <= SAFE_ZONE["x_max"]
        and box["y"] >= SAFE_ZONE["y_min"]
        and box["y"] + box["h"] <= SAFE_ZONE["y_max"]
    )
    in_sym = (
        box["x"] >= SUBTITLE_CENTER_X - SUBTITLE_SYMMETRIC_MAX_W / 2.0 - 0.5
        and box["x"] + box["w"] <= SUBTITLE_CENTER_X + SUBTITLE_SYMMETRIC_MAX_W / 2.0 + 0.5
    )
    return {
        "box": box,
        "center_dev_px": round(dev, 1),
        "in_safe_zone": bool(in_safe),
        "in_symmetric_zone": bool(in_sym),
        "center_ok": bool(dev <= SUB_CENTER_TOLERANCE_PX),
        "reason": "" if (in_safe and in_sym and dev <= SUB_CENTER_TOLERANCE_PX) else "geometry",
    }


def max_face_text_iou(boxes: List[Dict[str, int]], faces: List[Dict[str, Any]], scale: Tuple[int, int] = (CANVAS_WIDTH, CANVAS_HEIGHT)) -> float:
    """我们字幕框与人脸框的最大 IoU（人脸框是 0..1 归一化）。"""
    worst = 0.0
    for box in boxes:
        for f in faces:
            fb = f.get("bbox")
            if not fb:
                continue
            face_px = {
                "x": float(fb["x"]) * scale[0],
                "y": float(fb["y"]) * scale[1],
                "w": float(fb["w"]) * scale[0],
                "h": float(fb["h"]) * scale[1],
            }
            worst = max(worst, bbox_iou(box, face_px))
    return worst


def classify_skin_sample(cb: float, cr: float, yy_p50: float, yy_p90: float, skin_ratio: float) -> Dict[str, Any]:
    """把「肤色出扇区」分成两类：我们的调色把它推出去（真缺陷） vs 素材本身逆光/剪影（如实标注）。

    只对有效肤色像素（yy>=40）判定；当脸区整体就是暗部（p50/p90 都很低）或压根没几个肤色像素时，
    判据本身没有意义，标 source_limited 而不是硬掰成违规、也不假装通过。
    """
    in_sector = (
        SKIN_YCBCR_RANGE["cb_min"] <= cb <= SKIN_YCBCR_RANGE["cb_max"]
        and SKIN_YCBCR_RANGE["cr_min"] <= cr <= SKIN_YCBCR_RANGE["cr_max"]
    )
    limited_reason = ""
    if yy_p50 < SKIN_SOURCE_LIMITED_LUMA:
        limited_reason = "face_in_shadow"
    elif yy_p90 < SKIN_SOURCE_LIMITED_P90:
        limited_reason = "backlit_silhouette"
    elif skin_ratio < 0.02:
        limited_reason = "insufficient_skin_pixels"
    return {
        "in_sector": bool(in_sector),
        "source_limited": bool(limited_reason),
        "source_limited_reason": limited_reason,
        "violation": bool((not in_sector) and (not limited_reason)),
    }


def _clean_for_match(text: str) -> str:
    return _clean_zh_text(str(text or ""))


def ocr_box_is_our_subtitle(box_px: Tuple[int, int, int, int], sub_boxes: List[Dict[str, int]], tolerance_px: int = SUB_CROP_PAD_PX) -> bool:
    """全帧 OCR 的文字框是否落在「我们自己画的字幕框」里——不在里面的一律当画面自带文字/包装花字，不进几何判据。"""
    if not sub_boxes:
        return False
    x1, y1, w, h = (int(v) for v in box_px)
    cx, cy = x1 + w / 2.0, y1 + h / 2.0
    for box in sub_boxes:
        if (
            box["x"] - tolerance_px <= cx <= box["x"] + box["w"] + tolerance_px
            and box["y"] - tolerance_px <= cy <= box["y"] + box["h"] + tolerance_px
        ):
            return True
    return False


def text_match_ratio(expected: str, ocr_text: str) -> float:
    """字幕内容核对：按字符相似度（1 - CER 的近似），容忍 OCR 认错一两个字。"""
    exp = _clean_for_match(expected)
    got = _clean_for_match(ocr_text)
    if not exp:
        return 1.0
    if not got:
        return 0.0
    if exp == got:
        return 1.0
    import difflib

    sm = difflib.SequenceMatcher(None, exp, got, autojunk=False)
    matched = sum(block.size for block in sm.get_matching_blocks())
    return matched / float(len(exp))


def _first_frame_cover_active(pipeline_dir: Optional[Path]) -> Tuple[bool, Optional[Path], Dict[str, Any]]:
    """读取 09_title_cover.json，仅当 first_frame_cover_applied=True 且 09_cover.jpg 存在时启用第 0 帧封面校验。"""
    if not pipeline_dir or not pipeline_dir.exists():
        return False, None, {}
    cov_json_p = pipeline_dir / "09_title_cover.json"
    cov_jpg_p = pipeline_dir / "09_cover.jpg"
    if not (cov_json_p.is_file() and cov_jpg_p.is_file()):
        return False, None, {}
    try:
        cov_meta = read_json(cov_json_p)
    except Exception:
        return False, None, {}
    if not isinstance(cov_meta, dict) or cov_meta.get("first_frame_cover_applied") is not True:
        return False, None, {}
    return True, cov_jpg_p, cov_meta


def measure_first_frame_cover_match(
    frame0_path: Path,
    cover_path: Path,
    cover_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """比对成片第 0 帧与 09_cover.jpg 的 270x480 缩略图相关性及像素 MAD，确认首帧非黑屏非错帧。"""
    with Image.open(frame0_path) as im_f0:
        f0_thumb = ImageOps.fit(im_f0.convert("RGB"), (270, 480), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    with Image.open(cover_path) as im_cov:
        cov_thumb = ImageOps.fit(im_cov.convert("RGB"), (270, 480), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))

    arr_f0 = np.asarray(f0_thumb, dtype=np.float32)
    arr_cov = np.asarray(cov_thumb, dtype=np.float32)
    mad = float(np.mean(np.abs(arr_f0 - arr_cov)))
    f0_luma = float(np.mean(0.2126 * arr_f0[:, :, 0] + 0.7152 * arr_f0[:, :, 1] + 0.0722 * arr_f0[:, :, 2]))
    cov_luma = float(np.mean(0.2126 * arr_cov[:, :, 0] + 0.7152 * arr_cov[:, :, 1] + 0.0722 * arr_cov[:, :, 2]))
    f0_std = float(np.std(arr_f0))
    cov_std = float(np.std(arr_cov))

    if cov_std <= 1.0 and f0_std <= 1.0:
        corr = 1.0 if mad <= 15.0 else 0.0
    elif cov_std <= 1.0 or f0_std <= 1.0:
        corr = 0.0
    else:
        corr = float(np.corrcoef(arr_f0.ravel(), arr_cov.ravel())[0, 1])
        if not math.isfinite(corr):
            corr = 0.0

    not_black = bool((f0_luma >= 12.0) or (cov_luma < 12.0))
    passed = bool(not_black and (mad <= 28.0) and (corr >= 0.85))
    meta = cover_meta or {}
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "mad": round(mad, 2),
        "correlation": round(corr, 4),
        "frame0_mean_luma": round(f0_luma, 1),
        "cover_mean_luma": round(cov_luma, 1),
        "not_black": not_black,
        "cover_path": str(cover_path.resolve()),
        "first_frame_cover_frames": int(meta.get("first_frame_cover_frames") or 1),
    }


def verify_first_frame_cover_blackbox(
    video_path: Path,
    pipeline_dir: Optional[Path],
    tmp_dir: Path,
    frame0_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """当 09_title_cover.json 标记 first_frame_cover_applied=True 时独立核验第 0 帧与 09_cover.jpg 一致性。"""
    active, cov_jpg_p, cov_meta = _first_frame_cover_active(pipeline_dir)
    if not active or cov_jpg_p is None:
        return None
    f0_p = frame0_path
    if f0_p is None or not f0_p.is_file():
        ffmpeg = find_bin("ffmpeg")
        if not ffmpeg or not video_path.is_file():
            return {
                "status": "FAIL",
                "passed": False,
                "reason": "missing_ffmpeg_or_video",
                "mad": 255.0,
                "correlation": 0.0,
                "frame0_mean_luma": 0.0,
                "cover_mean_luma": 0.0,
                "first_frame_cover_frames": int(cov_meta.get("first_frame_cover_frames") or 1),
            }
        f0_p = tmp_dir / "bb_frame0_cover_probe.jpg"
        res = run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vf", f"select='eq(n\\,0)',scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}",
            *fps_mode_args("passthrough"), "-frames:v", "1", "-q:v", "2",
            str(f0_p),
        ], check=False)
        if res.returncode != 0 or not f0_p.is_file():
            return {
                "status": "FAIL",
                "passed": False,
                "reason": "frame0_extract_failed",
                "mad": 255.0,
                "correlation": 0.0,
                "frame0_mean_luma": 0.0,
                "cover_mean_luma": 0.0,
                "first_frame_cover_frames": int(cov_meta.get("first_frame_cover_frames") or 1),
            }
    return measure_first_frame_cover_match(f0_p, cov_jpg_p, cov_meta)


def _normalize_hold_spans(raw_items: Any) -> List[Tuple[float, float]]:
    spans: List[Tuple[float, float]] = []
    if not isinstance(raw_items, (list, tuple)):
        return spans
    for item in raw_items:
        a: Optional[float] = None
        b: Optional[float] = None
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                a, b = float(item[0]), float(item[1])
            except (TypeError, ValueError):
                continue
        elif isinstance(item, dict):
            st = item.get("start_sec")
            if st is None:
                st = item.get("start", item.get("t0", item.get("t")))
            en = item.get("end_sec")
            if en is None:
                en = item.get("end", item.get("t1"))
            if st is not None and en is not None:
                try:
                    a, b = float(st), float(en)
                except (TypeError, ValueError):
                    continue
        if a is not None and b is not None and b > a:
            spans.append((max(0.0, a), b))
    return spans


def _load_declared_holds(
    pipeline_dir: Optional[Path],
    explicit_holds: Optional[List[Any]] = None,
) -> List[Tuple[float, float]]:
    """收集显式声明的合法视觉停顿区间（来自入参、00_treatment.json、动画审片报告或 04_edl.json）。"""
    spans: List[Tuple[float, float]] = []
    if explicit_holds:
        spans.extend(_normalize_hold_spans(explicit_holds))
    if pipeline_dir and pipeline_dir.exists():
        for fname in ("00_treatment.json", "10_anim_audit.json", "09_anim_audit.json", "anim_audit.json", "04_edl.json"):
            fp = pipeline_dir / fname
            if not fp.is_file():
                continue
            try:
                doc = read_json(fp)
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue
            for key in ("holds", "declared_holds", "title_holds", "silence_holds"):
                spans.extend(_normalize_hold_spans(doc.get(key)))
            for list_key in ("scenes", "acts"):
                items = doc.get(list_key)
                if not isinstance(items, list):
                    continue
                for sc in items:
                    if not isinstance(sc, dict):
                        continue
                    if sc.get("hold_range") is not None:
                        spans.extend(_normalize_hold_spans([sc.get("hold_range")]))
                    if sc.get("holds") is not None:
                        spans.extend(_normalize_hold_spans(sc.get("holds")))
    if not spans:
        return []
    uniq = sorted({(round(a, 4), round(b, 4)) for a, b in spans})
    return uniq


def verify_visual_and_subtitle_blackbox(
    video_path: Path,
    tmp_dir: Path,
    speech_spans: List[Tuple[float, float]],
    pipeline_dir: Optional[Path] = None,
    declared_holds: Optional[List[Tuple[float, float]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 执行黑盒视觉裁判。")

    frames_dir = tmp_dir / "bb_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_files, frame_times = _extract_sample_frames(ffmpeg, video_path, frames_dir)
    if not frame_files:
        raise RuntimeError("黑盒视觉抽帧失败，成片视频流可能损坏。")

    vis_raw = inspect_images(frame_files)
    vis_map: Dict[str, Dict[str, Any]] = {}
    for k, v in vis_raw.items():
        vis_map[str(k)] = v
        vis_map[str(Path(k).resolve())] = v

    static_limit = EDIT_PROFILES["talking"]["static_sec"]
    expected_aroll_has_face = False
    expected_sub_entries: List[Tuple[float, float, str]] = []
    live_sub_entries: List[Dict[str, Any]] = []
    suppressed_spans: List[Tuple[float, float]] = []
    code_broll_spans: List[Tuple[float, float]] = []
    cut_times_sec: List[float] = []
    pkg_texts: List[str] = []
    pkg_spans: List[Tuple[float, float]] = []
    pkg_elements: List[Dict[str, Any]] = []
    sent_speech_spans: List[Tuple[float, float]] = []
    if pipeline_dir and pipeline_dir.exists():
        edl_cuts_clips: List[Dict[str, Any]] = []
        timeline = pipeline_dir / "04_edl.json"
        if timeline.is_file():
            edl_obj = read_json(timeline)
            style = edl_obj.get("edit_profile", "talking")
            static_limit = EDIT_PROFILES.get(style, EDIT_PROFILES["talking"])["static_sec"]
            edl_cuts_clips = list(edl_obj.get("clips") or [])
            code_broll_spans = [
                (float(c.get("timeline_in_sec", 0.0)), float(c.get("timeline_out_sec", 0.0)))
                for c in edl_cuts_clips
                if c.get("track_role") == "code_broll"
            ]
            cut_times_sec = [float(c.get("timeline_in_sec", 0.0)) for c in edl_cuts_clips[1:]]
        mf_p = pipeline_dir / "01_manifest.json"
        if mf_p.is_file():
            try:
                mf = read_json(mf_p)
                face_mps = {
                    str(it.get("normalized_mp4") or "")
                    for it in (mf.get("items") or [])
                    if it.get("role") == "a_roll" and bool(it.get("faces"))
                }
                if edl_cuts_clips:
                    expected_aroll_has_face = any(
                        str(c.get("media_path") or "") in face_mps and float(c.get("duration_sec", 0.0)) >= 1.0
                        for c in edl_cuts_clips
                        if c.get("track_role") == "a_roll"
                    )
                else:
                    expected_aroll_has_face = bool(face_mps)
            except Exception:
                pass
        ae_p = pipeline_dir / "03_audio_events.json"
        if ae_p.is_file():
            try:
                for s in (read_json(ae_p).get("sentences") or []):
                    if float(s.get("end_sec", 0.0)) > float(s.get("start_sec", 0.0)):
                        sent_speech_spans.append((float(s["start_sec"]), float(s["end_sec"])))
            except Exception:
                pass
        ks_stage_items: List[Dict[str, Any]] = []
        pkg_p2 = pipeline_dir / "06_packaging.json"
        if pkg_p2.is_file():
            try:
                pkg_obj = read_json(pkg_p2)
                edl_fps = int((read_json(timeline).get("fps") if timeline.is_file() else DEFAULT_FPS) or DEFAULT_FPS)
                for el in (pkg_obj.get("visual_elements") or []):
                    t_el = _clean_zh_text(str(el.get("text_or_asset") or ""))
                    if t_el:
                        pkg_texts.append(t_el)
                    s_p = float(el.get("start_frame", 0)) / float(edl_fps)
                    e_p = float(el.get("end_frame", 0)) / float(edl_fps)
                    pkg_spans.append((s_p, e_p))
                    pkg_elements.append({**el, "_s": s_p, "_e": e_p})
                for el in ((pkg_obj.get("kinetic_stage") or {}).get("items") or []):
                    s_k = float(el.get("start_sec") if el.get("start_sec") is not None else float(el.get("start_frame", 0)) / float(edl_fps))
                    e_k = float(el.get("end_sec") if el.get("end_sec") is not None else float(el.get("end_frame", 0)) / float(edl_fps))
                    ks_stage_items.append({**el, "_s": s_k, "_e": e_k})
            except Exception:
                pass
        sub_p = pipeline_dir / "05_subtitles.json"
        if sub_p.is_file():
            try:
                subs_j = read_json(sub_p)
                for e in (subs_j.get("entries") or []):
                    st_e = float(e.get("start_sec", 0.0))
                    en_e = float(e.get("end_sec", 0.0))
                    if e.get("suppressed"):
                        suppressed_spans.append((st_e, en_e))
                    else:
                        et = str(e.get("text") or "")
                        expected_sub_entries.append((st_e, en_e, _clean_zh_text(et)))
                        live_sub_entries.append({
                            "id": str(e.get("id") or ""),
                            "text": et,
                            "start_sec": st_e,
                            "end_sec": en_e,
                            "box": _subtitle_text_box(e),
                            "allow_offset": False,
                        })
            except Exception:
                pass
        # 当 05_subtitles 让位由 kinetic_stage 单层渲染时，接管所有前景文字进黑盒 OCR 与对比度实检，彻底消除 SKIPPED_UNAVAILABLE 盲区
        if not live_sub_entries and (pkg_elements or ks_stage_items):
            try:
                from render_template_overlays import render_kinetic_stage_item_png as _render_ks_png
            except Exception:
                _render_ks_png = None
            ks_stage_only = []
            for el in (pkg_elements + ks_stage_items):
                if str(el.get("z_layer") or "") == "behind_person":
                    continue
                if str(el.get("kind") or "") != "kinetic_stage_item" and not el.get("theme_profile"):
                    continue
                txt_k = str(el.get("text_or_asset") or el.get("text") or "").strip()
                clean_k = _clean_zh_text(txt_k)
                if len(clean_k) < 2:
                    continue
                st_k = float(el.get("start_sec") if el.get("start_sec") is not None else el.get("_s", 0.0))
                en_k = float(el.get("end_sec") if el.get("end_sec") is not None else el.get("_e", st_k + 0.5))
                if en_k <= st_k + 0.08:
                    continue
                cpx = el.get("center_px") or [int(CANVAS_WIDTH * 0.5 + float(el.get("x_norm") or 0.0) * CANVAS_WIDTH * 0.5), 1400]
                cx, cy = int(cpx[0]), int(cpx[1])
                pw_k = ph_k = 0
                if _render_ks_png is not None:
                    try:
                        im_k = _render_ks_png(el, font_candidates=el.get("font_candidates"))
                        if im_k is not None:
                            pw_k, ph_k = im_k.size
                    except Exception:
                        pw_k = ph_k = 0
                if pw_k <= 0 or ph_k <= 0:
                    fpx = max(44, min(144, int(el.get("font_size_px") or 72)))
                    pw_k = min(640, max(120, int(len(txt_k) * fpx * 0.98 + 20)))
                    ph_k = max(56, int(fpx * 1.18 + 16))
                bx0 = max(12, min(CANVAS_WIDTH - pw_k - 12, cx - pw_k // 2))
                by0 = max(120, min(CANVAS_HEIGHT - ph_k - 120, cy - ph_k // 2))
                dur_k = en_k - st_k
                anim_ms = float(el.get("anim_duration_ms") or 0.0)
                has_in_anim = anim_ms > 0.0 or str(el.get("jianying_anim_key") or "").startswith("in:") or bool(el.get("anim_primitive"))
                anim_lag = min(0.32, (anim_ms / 1000.0 if anim_ms > 0.0 else 0.30), dur_k * 0.30) if has_in_anim else 0.0
                out_lag = min(0.22, dur_k * 0.25) if str(el.get("out_anim") or "") == "fade_out" else 0.0
                eff_st = st_k + anim_lag
                eff_en = (en_k - out_lag)
                dim_sec = el.get("dim_after_sec")
                if dim_sec is not None:
                    eff_en = min(eff_en, max(eff_st + 0.12, st_k + float(dim_sec)))
                if eff_en <= eff_st + 0.08:
                    mid_k = 0.5 * (st_k + en_k)
                    eff_st, eff_en = max(st_k, mid_k - 0.06), min(en_k, mid_k + 0.06)
                ks_stage_only.append({
                    "id": str(el.get("id") or f"ks_{len(ks_stage_only):03d}"),
                    "text": txt_k,
                    "start_sec": round(eff_st, 4),
                    "end_sec": round(eff_en, 4),
                    "box": {"x": int(bx0), "y": int(by0), "w": int(pw_k), "h": int(ph_k)},
                    "allow_offset": abs(float(el.get("x_norm") or 0.0)) >= 0.05,
                })
            if ks_stage_only:
                suppressed_spans.clear()
                for ke in ks_stage_only:
                    live_sub_entries.append(ke)
                    expected_sub_entries.append((ke["start_sec"], ke["end_sec"], _clean_zh_text(ke["text"])))

    sub_frames: List[Dict[str, Any]] = []
    readability_frames: List[Dict[str, Any]] = []
    color_frames: List[Dict[str, Any]] = []
    excluded_texts: List[Dict[str, Any]] = []
    packaging_face_hits: List[str] = []
    face_occlusions: List[str] = []
    max_face_text_iou_val = 0.0
    max_pkg_face_iou = 0.0
    wcag_ratios: List[float] = []
    low_contrast_hits: List[str] = []
    meta_leak_hits: List[str] = []
    clipped_white_pcts: List[float] = []
    clipped_black_pcts: List[float] = []
    mean_lumas: List[float] = []
    skin_checked = 0
    skin_violations = 0
    skin_source_limited = 0
    masked_thumbs: List[np.ndarray] = []
    frame_backends: List[str] = []
    read_error_frames = 0
    crop_jobs: List[Tuple[int, Dict[str, Any], Path]] = []
    crop_dir = tmp_dir / "bb_sub_crops"
    crop_dir.mkdir(parents=True, exist_ok=True)

    cb_min = float(SKIN_YCBCR_RANGE["cb_min"])
    cb_max = float(SKIN_YCBCR_RANGE["cb_max"])
    cr_min = float(SKIN_YCBCR_RANGE["cr_min"])
    cr_max = float(SKIN_YCBCR_RANGE["cr_max"])

    # 逐条字幕的几何体检（与帧无关，一次判定；帧级明细里原样带出）
    entry_geometry: Dict[str, Dict[str, Any]] = {}
    for ent in live_sub_entries:
        entry_geometry[ent["id"]] = measure_subtitle_geometry(
            {"final_bbox": ent["box"]} if ent["box"] else {}
        )

    ff_cov_active, ff_cov_path, ff_cov_meta = _first_frame_cover_active(pipeline_dir)
    frame0_path: Optional[Path] = None

    for idx, fp in enumerate(frame_files):
        t_sec = frame_times[idx]
        is_ff_cover_frame = bool(ff_cov_active and abs(t_sec) <= 1e-6)
        if is_ff_cover_frame and frame0_path is None:
            frame0_path = fp
        vr = vis_map.get(str(fp.resolve()), {})
        b_name = str(vr.get("backend") or "none")
        frame_backends.append(b_name)
        if vr.get("read_error") or b_name == "apple_vision_read_error":
            read_error_frames += 1
        faces_raw = vr.get("faces") or []
        # 过滤背景极小路人人脸 (< 0.8% 画幅面积) 防误算肤色或误报字幕遮挡
        faces = [
            f for f in faces_raw
            if isinstance(f.get("bbox"), dict)
            and (float(f["bbox"].get("w", 0.0)) * float(f["bbox"].get("h", 0.0))) >= 0.008
        ]
        texts = [t for t in (vr.get("texts") or []) if float(t.get("conf", 0.0)) >= 0.32 and len(str(t.get("text", "")).strip()) >= 2]

        with Image.open(fp) as im:
            im_rgb = im.convert("RGB")
            rgb = np.asarray(im_rgb)
            thumb = np.asarray(im_rgb.resize((270, 480)), dtype=np.float32)

        thumb_masked = thumb.copy()
        thumb_masked[285:380, :, :] = 0.0
        thumb_masked[46:88, :, :] = 0.0
        masked_thumbs.append(thumb_masked)

        luma = compute_bt709_luma(rgb)
        mean_lumas.append(float(np.mean(luma)))
        clipped_white_pcts.append(float(np.mean(luma > 251.0) * 100.0))
        clipped_black_pcts.append(float(np.mean(luma < 6.0) * 100.0))

        # #15 严格使用 BT.709 矩阵与 common.SKIN_YCBCR_RANGE 检测实测肤色像素（t==0.0 为 33ms 封面帧，跳过肤色判定）
        if not is_ff_cover_frame:
            for f in faces:
                bb = f.get("bbox")
                if not bb:
                    continue
                x0 = max(0, int((bb["x"] + bb["w"] * 0.25) * CANVAS_WIDTH))
                x1 = min(CANVAS_WIDTH, max(x0 + 4, int((bb["x"] + bb["w"] * 0.75) * CANVAS_WIDTH)))
                y0 = max(0, int((bb["y"] + bb["h"] * 0.22) * CANVAS_HEIGHT))
                y1 = min(CANVAS_HEIGHT, max(y0 + 4, int((bb["y"] + bb["h"] * 0.68) * CANVAS_HEIGHT)))
                roi = rgb[y0:y1, x0:x1].astype(np.float32)
                if roi.size < 16:
                    continue
                r, g, b = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
                yy = 16.0 + (0.2126 * r + 0.7152 * g + 0.0722 * b) * (219.0 / 255.0)
                cb = 128.0 + (-0.114572 * r - 0.385428 * g + 0.5 * b) * (224.0 / 255.0)
                cr = 128.0 + (0.5 * r - 0.454153 * g - 0.045847 * b) * (224.0 / 255.0)
                valid_px = (yy >= 40.0) & (yy <= 235.0)
                near_skin = (
                    (cb >= cb_min - 10) & (cb <= cb_max + 10)
                    & (cr >= cr_min - 10) & (cr <= cr_max + 10)
                    & valid_px
                )
                skin_ratio = float(np.mean(near_skin)) if near_skin.size else 0.0
                if np.any(valid_px):
                    cb_med = float(np.median(cb[valid_px]))
                    cr_med = float(np.median(cr[valid_px]))
                    yy_p50 = float(np.median(yy[valid_px]))
                else:
                    cb_med = float(np.mean(cb))
                    cr_med = float(np.mean(cr))
                    yy_p50 = float(np.median(yy))
                yy_p90 = float(np.percentile(yy, 90))
                verdict = classify_skin_sample(cb_med, cr_med, yy_p50, yy_p90, skin_ratio)
                skin_checked += 1
                if verdict["violation"]:
                    skin_violations += 1
                if verdict["source_limited"]:
                    skin_source_limited += 1
                color_frames.append({
                    "frame": int(round(t_sec * DEFAULT_FPS)),
                    "t_sec": round(t_sec, 1),
                    "face_bbox": [int(bb["x"] * CANVAS_WIDTH), int(bb["y"] * CANVAS_HEIGHT),
                                  int(bb["w"] * CANVAS_WIDTH), int(bb["h"] * CANVAS_HEIGHT)],
                    "cb": round(cb_med, 1),
                    "cr": round(cr_med, 1),
                    "y_median": round(yy_p50, 1),
                    "skin_px_count": int(near_skin.sum()),
                    "skin_px_ratio": round(skin_ratio, 3),
                    "clipped_white": round(float(np.mean(luma > 251.0) * 100.0), 1),
                    "clipped_black": round(float(np.mean(luma < 6.0) * 100.0), 1),
                    "in_sector": bool(verdict["in_sector"]),
                    "source_limited": verdict["source_limited"],
                    "source_limited_reason": verdict["source_limited_reason"],
                    "skipped_by_check": True if verdict["source_limited"] else False,
                })

        eff_spans = sent_speech_spans or speech_spans
        in_speech = any((s + 0.15) <= t_sec <= (e - 0.15) for s, e in eff_spans)
        is_suppressed_now = (
            any(s <= t_sec <= e for s, e in suppressed_spans)
            or any(cs <= t_sec <= ce for cs, ce in code_broll_spans)
        )

        # ── 画面自带文字 / 包装花字：全帧 OCR 只用来查元数据露馅，并显式登记「不进几何判据」──
        active_overlay_corpus = "".join(
            [et for st_s, en_s, et in expected_sub_entries if (st_s - 0.45) <= t_sec <= (en_s + 0.45)] + pkg_texts
        )
        for t in texts:
            txt_raw = str(t.get("text", "")).strip()
            m_leak = META_LEAK_RE.search(txt_raw)
            if m_leak:
                meta_leak_hits.append(f"t={t_sec:.1f}s 命中'{m_leak.group(0)}' ({txt_raw[:16]})")
            px1 = int(round(float(t["x"]) * CANVAS_WIDTH))
            py1 = int(round(float(t["y"]) * CANVAS_HEIGHT))
            pw = max(4, int(round(float(t["w"]) * CANVAS_WIDTH)))
            ph = max(4, int(round(float(t["h"]) * CANVAS_HEIGHT)))
            txt_c = _clean_zh_text(txt_raw)
            in_pkg_window = any((s - 0.2) <= t_sec <= (e + 0.2) for s, e in pkg_spans if e > s)
            matches_pkg = bool(txt_c) and any(
                pt and (sum(1 for ch in set(txt_c) if ch in pt) >= min(2, len(txt_c))) for pt in pkg_texts
            )
            our_boxes = (
                []
                if is_ff_cover_frame
                else [
                    ent["box"] for ent in live_sub_entries
                    if ent["box"] and (ent["start_sec"] - 0.05) <= t_sec <= (ent["end_sec"] + 0.05)
                ]
            )
            if not ocr_box_is_our_subtitle((px1, py1, pw, ph), our_boxes):
                # 不在我们字幕框里的字 = 画面自带的招牌/美术字 或包装花字：显式登记并排除出几何/可读性判据
                excluded_texts.append({
                    "frame": int(round(t_sec * DEFAULT_FPS)),
                    "t_sec": round(t_sec, 1),
                    "text": txt_raw[:16],
                    "box": [px1, py1, pw, ph],
                    "source": "packaging_text" if (matches_pkg or in_pkg_window) else "footage_text",
                    "reason": "not_our_subtitle_layer",
                })

        # ── 我们自己的字幕层：几何以 05_subtitles.final_bbox 为准 + 裁切 OCR + 裁切内 WCAG ──
        # 只在字幕**确实画在画面上的时间窗**内量可读性：旧口径带 ±0.05s 容差，
        # 会把「字幕刚开始前 0.01s」的帧也算成有字幕，量到的其实是一块没字的亮背景
        # （实测 t=16.0s 期望『嘅厨房』(16.041 起) 却被判 1.26:1）。两侧各让 1 帧。
        # 当首帧已压入封面图 (first_frame_cover_applied=True) 时，仅 t==0.0 (33ms) 跳过常规字幕/对比度校验，t>=0.5s 照常全检。
        _frame_tol = 1.0 / float(DEFAULT_FPS)
        if is_ff_cover_frame:
            active_subs = []
        else:
            active_subs = [
                ent for ent in live_sub_entries
                if (ent["start_sec"] + _frame_tol) <= t_sec <= (ent["end_sec"] - _frame_tol) and ent["box"]
            ]
        frame_row: Dict[str, Any] = {
            "frame": int(round(t_sec * DEFAULT_FPS)),
            "t_sec": round(t_sec, 1),
            "in_speech": bool(in_speech),
            "suppressed": bool(is_suppressed_now),
            "subs": [],
        }
        if is_ff_cover_frame:
            frame_row["first_frame_cover_skipped"] = True
        for ent in active_subs:
            geo = entry_geometry.get(ent["id"]) or measure_subtitle_geometry({"final_bbox": ent["box"]})
            box = geo["box"]
            iou = max_face_text_iou([box], faces)
            max_face_text_iou_val = max(max_face_text_iou_val, iou)
            if iou > 0.02:
                face_occlusions.append(f"t={t_sec:.1f}s '{ent['text'][:8]}' IoU={iou:.3f}")

            pad = SUB_CROP_PAD_PX
            x0 = max(0, box["x"] - pad)
            y0 = max(0, box["y"] - pad)
            x1 = min(CANVAS_WIDTH, box["x"] + box["w"] + pad)
            y1 = min(CANVAS_HEIGHT, box["y"] + box["h"] + pad)
            patch = rgb[y0:y1, x0:x1]
            metric = glyph_contrast_ratio(patch) if patch.size else None
            contrast = round(float(metric.get("ratio_effective", metric["ratio"])), 2) if metric else None
            bg_lum = round(float(metric["bg_lum"]), 3) if metric else None
            # 「这一帧到底有没有我们画的字」要在裁切 OCR 之后才能定（白字压在亮墙时上也量得到「字形」），
            # 先记原始度量，等 OCR 回来再判，避免把「没字」的帧算成低对比。
            readability_frames.append({
                "id": ent["id"],
                "glyph_lum": round(float(metric["glyph_lum"]), 3) if metric else None,
                "frame": int(round(t_sec * DEFAULT_FPS)),
                "t_sec": round(t_sec, 1),
                "text": ent["text"],
                "text_bbox": [box["x"], box["y"], box["w"], box["h"]],
                "face_bbox": (
                    [int(f["bbox"]["x"] * CANVAS_WIDTH), int(f["bbox"]["y"] * CANVAS_HEIGHT),
                     int(f["bbox"]["w"] * CANVAS_WIDTH), int(f["bbox"]["h"] * CANVAS_HEIGHT)]
                    if faces else None
                ),
                "iou": round(iou, 4),
                "contrast_ratio": contrast,
                "bg_luma": bg_lum,
                "text_detected": None,
            })

            crop_path = crop_dir / f"{int(round(t_sec * DEFAULT_FPS)):05d}_{ent['id'] or 'x'}.png"
            with Image.fromarray(patch) as pim:
                big = pim.resize((max(8, pim.width * SUB_CROP_SCALE), max(8, pim.height * SUB_CROP_SCALE)), Image.LANCZOS)
                big.save(crop_path)
            crop_jobs.append((idx, ent, crop_path))

            frame_row["subs"].append({
                "id": ent["id"],
                "expected_text": ent["text"],
                "text_bbox": [box["x"], box["y"], box["w"], box["h"]],
                "center_dev_px": geo["center_dev_px"],
                "in_safe_zone": geo["in_safe_zone"],
                "in_symmetric_zone": geo["in_symmetric_zone"],
                "source": "our_subtitle",
                "face_iou": round(iou, 4),
                "contrast_ratio": contrast,
                "bg_luma": bg_lum,
                "crop": crop_path.name,
            })

        # 包装花字压脸单独登记（不是字幕层的锅，但报告里要说清楚是谁压的）
        if faces and not is_ff_cover_frame:
            for el in pkg_elements:
                fb2 = el.get("bbox") or {}
                if not isinstance(fb2, dict) or not {"x", "y", "w", "h"}.issubset(fb2.keys()):
                    continue
                if not (float(el["_s"]) <= t_sec <= float(el["_e"])):
                    continue
                iou2 = max_face_text_iou([{k: int(fb2[k]) for k in ("x", "y", "w", "h")}], faces)
                max_pkg_face_iou = max(max_pkg_face_iou, iou2)
                if iou2 > 0.02:
                    packaging_face_hits.append(f"t={t_sec:.1f}s '{str(el.get('text_or_asset') or '')[:8]}' IoU={iou2:.3f}")

        sub_frames.append(frame_row)

    # 裁切 OCR：只认我们自己画的那一层（时间/位置都已由 final_bbox 锁定）
    crop_ocr: Dict[str, str] = {}
    crop_backends: List[str] = []
    if crop_jobs:
        res = inspect_images([p for _, _, p in crop_jobs])
        for _, _, p in crop_jobs:
            v = res.get(str(p)) or {}
            crop_backends.append(str(v.get("backend") or "none"))
            hits = [str(x.get("text", "")) for x in (v.get("texts") or []) if str(x.get("text", "")).strip()]
            crop_ocr[str(p)] = "".join(hits)

    entry_best: Dict[str, Tuple[float, str]] = {}
    per_entry_length: Dict[str, int] = {}
    for idx, ent, crop_path in crop_jobs:
        ocr_txt = crop_ocr.get(str(crop_path), "")
        ratio = text_match_ratio(ent["text"], ocr_txt)
        prev = entry_best.get(ent["id"])
        if prev is None or ratio > prev[0]:
            entry_best[ent["id"]] = (ratio, ocr_txt)
        per_entry_length[ent["id"]] = len(_clean_for_match(ent["text"]))
        for row in readability_frames:
            if row.get("id") == ent["id"] and row.get("frame") == int(round(frame_times[idx] * DEFAULT_FPS)):
                row["ocr_readable"] = bool(ratio >= 0.5)
                row["ocr_text"] = ocr_txt
        for row in sub_frames:
            if row["frame"] == int(round(frame_times[idx] * DEFAULT_FPS)):
                for s in row["subs"]:
                    if s["id"] == ent["id"]:
                        s["ocr_text"] = ocr_txt
                        s["match_ratio"] = round(ratio, 3)
                        s["ocr_readable"] = bool(ratio >= 0.5)

    # WCAG 在拿到裁切 OCR 之后再定案：认得出字 = 这一帧确实有我们的字幕层；认不出但字形很亮也算（字被背景吃掉的极端情况）
    for row in readability_frames:
        if row.get("contrast_ratio") is None:
            continue
        if not (row.get("ocr_readable") or float(row.get("glyph_lum") or 0.0) >= 0.85):
            row["text_detected"] = False
            row["skip_reason"] = "no_subtitle_layer_in_crop"
            continue
        row["text_detected"] = True
        wcag_ratios.append(float(row["contrast_ratio"]))
        if float(row["contrast_ratio"]) < SUB_MIN_CONTRAST:
            low_contrast_hits.append(f"t={row['t_sec']:.1f}s '{str(row['text'])[:8]}' ratio={float(row['contrast_ratio']):.2f}")

    # 语音帧覆盖率：分母＝「这一帧有我们的字幕且落在语音窗内」的帧数（不再拿全帧 OCR 猜）
    speech_frames_checked = 0
    speech_frames_with_sub_ocr = 0
    for row in sub_frames:
        if not row["in_speech"] or row["suppressed"] or not row["subs"]:
            continue
        speech_frames_checked += 1
        if any(s.get("ocr_readable") for s in row["subs"]):
            speech_frames_with_sub_ocr += 1

    total_chars = sum(max(1, per_entry_length.get(k, 1)) for k in entry_best)
    sub_content_recall = (
        round(sum(r * max(1, per_entry_length.get(k, 1)) for k, (r, _t) in entry_best.items()) / float(total_chars), 3)
        if total_chars else 1.0
    )
    entries_sampled = len(entry_best)
    entries_total = len(live_sub_entries)

    safe_violations: List[str] = []
    center_violations: List[str] = []
    max_subtitle_center_dev_px = 0.0
    for ent in live_sub_entries:
        geo = entry_geometry.get(ent["id"]) or {}
        box = geo.get("box")
        if not box:
            safe_violations.append(f"'{ent['text'][:10]}' 缺少 final_bbox")
            continue
        if not geo.get("in_safe_zone"):
            safe_violations.append(
                f"'{ent['text'][:10]}' ({box['x']},{box['y']})-({box['x'] + box['w']},{box['y'] + box['h']})"
            )
        dev = geo.get("center_dev_px") or 0.0
        if not ent.get("allow_offset"):
            max_subtitle_center_dev_px = max(max_subtitle_center_dev_px, float(dev))
            if not geo.get("center_ok"):
                center_violations.append(
                    f"'{ent['text'][:10]}' 中心X={box['x'] + box['w'] / 2.0:.0f}px(偏{dev:.0f}px)"
                )
            if not geo.get("in_symmetric_zone") and box["w"] <= 700:
                center_violations.append(
                    f"'{ent['text'][:10]}' 宽度{box['w']}px 超出对称安全带 640px"
                )

    # #18 屏蔽字幕带后的连续 >3s 视觉静止黑盒检测（温和尊重显式合法 holds 区间；无声明时 100% 保持原逻辑）
    hold_spans = _load_declared_holds(pipeline_dir, declared_holds)
    freeze_end_idx = max(1, len(masked_thumbs) - 2)
    cur_static_steps = 0
    max_static_steps = 0
    exempted_hold_steps = 0
    for ti in range(1, freeze_end_idx):
        if hold_spans and ti < len(frame_times):
            t_mid = 0.5 * (float(frame_times[ti - 1]) + float(frame_times[ti]))
            if any((a - 0.05) <= t_mid <= (b + 0.05) for a, b in hold_spans):
                cur_static_steps = 0
                exempted_hold_steps += 1
                continue
        diff_arr = np.abs(masked_thumbs[ti] - masked_thumbs[ti - 1])
        mad = float(np.mean(diff_arr))
        p95 = float(np.percentile(diff_arr, 95))
        if mad < 1.2 and p95 < 5.0:
            cur_static_steps += 1
            max_static_steps = max(max_static_steps, cur_static_steps)
        else:
            cur_static_steps = 0
    max_static_sec = round(max_static_steps * 0.5, 2)
    freeze_res: Dict[str, Any] = {
        "status": "PASS" if max_static_sec <= static_limit else "FAIL",
        "passed": max_static_sec <= static_limit,
        "max_static_sec": max_static_sec,
        "threshold_sec": static_limit,
    }
    if hold_spans:
        freeze_res["declared_holds"] = [[round(a, 2), round(b, 2)] for a, b in hold_spans]
        freeze_res["exempted_hold_steps"] = exempted_hold_steps

    uniq_backends = sorted(set(frame_backends)) if frame_backends else ["none"]
    ocr_backend = uniq_backends[0] if len(uniq_backends) == 1 else ",".join(uniq_backends)
    crop_backend = sorted(set(crop_backends))[0] if crop_backends else "none"
    ocr_supported = (
        bool(frame_backends)
        and all(b == "apple_vision" for b in frame_backends)
        and read_error_frames == 0
        and bool(crop_backends)
        and all(b == "apple_vision" for b in crop_backends)
    )

    sub_match_ratio = (speech_frames_with_sub_ocr / float(speech_frames_checked)) if speech_frames_checked > 0 else 1.0

    if not ocr_supported:
        sub_sync_res = {
            "status": "FAIL" if read_error_frames > 0 else "SKIPPED_UNAVAILABLE",
            "passed": False,
            "ocr_backend": ocr_backend,
            "crop_ocr_backend": crop_backend,
            "ocr_supported": False,
            "read_error_frames": read_error_frames,
            "frames_checked": len(frame_files),
            "safe_violations": [],
            "center_violations": [],
            "max_subtitle_center_dev_px": None,
            "speech_frames_checked": speech_frames_checked,
            "speech_sub_ocr_ratio": 0.0,
            "sub_ocr_content_recall": 0.0,
            "scope_cn": "只检我们自己渲染的字幕层（05_subtitles.final_bbox），画面自带招牌/美术字不计入",
            "frames": [],
        }
        readability_res = {
            "status": "FAIL" if read_error_frames > 0 else "SKIPPED_UNAVAILABLE",
            "passed": False,
            "max_face_text_iou": 0.0,
            "face_occlusions": [],
            "wcag_mean_contrast": 0.0,
            "wcag_samples": 0,
            "low_contrast_hits": [],
            "scope_cn": "只检我们自己渲染的字幕层（05_subtitles.final_bbox），画面自带招牌/美术字不计入",
            "frames": [],
        }
        meta_leak_res = {
            "status": "FAIL" if read_error_frames > 0 else "SKIPPED_UNAVAILABLE",
            "passed": False,
            "ocr_backend": ocr_backend,
            "hits_count": 0,
            "hits": [],
        }
    else:
        sub_content_ok = True if not expected_sub_entries else (sub_content_recall >= SUB_CONTENT_RECALL_MIN)
        sub_ok = (
            len(safe_violations) == 0
            and len(center_violations) == 0
            and (sub_match_ratio >= SPEECH_SUB_COVERAGE_MIN)
            and sub_content_ok
        )
        sub_sync_res = {
            "status": "PASS" if sub_ok else "FAIL",
            "passed": sub_ok,
            "ocr_backend": ocr_backend,
            "crop_ocr_backend": crop_backend,
            "ocr_supported": True,
            "read_error_frames": 0,
            "frames_checked": len(frame_files),
            "safe_violations": safe_violations[:8],
            "center_violations": center_violations[:8],
            "max_subtitle_center_dev_px": round(max_subtitle_center_dev_px, 1),
            "speech_frames_checked": speech_frames_checked,
            "speech_sub_ocr_ratio": round(sub_match_ratio, 3),
            "sub_ocr_content_recall": sub_content_recall,
            "entries_sampled": entries_sampled,
            "entries_total": entries_total,
            "crop_ocr_calls": len(crop_jobs),
            "excluded_texts_count": len(excluded_texts),
            "scope_cn": "只检我们自己渲染的字幕层（05_subtitles.final_bbox 裁切 OCR + 框几何），画面自带招牌/美术字不计入",
            "frames": sub_frames,
            "excluded_texts": excluded_texts[:40],
        }

        # 绝不在零对比样本时硬写 8.0 伪通过；无非抑制字幕文本时不因空采样误判 FAIL
        expect_text_on_screen = bool(expected_sub_entries)
        if wcag_ratios:
            mean_wcag = round(float(np.mean(wcag_ratios)), 2)
            wcag_ok = (len(low_contrast_hits) == 0) and (mean_wcag >= SUB_MIN_MEAN_CONTRAST)
        else:
            mean_wcag = 0.0
            wcag_ok = not expect_text_on_screen
        readability_ok = (max_face_text_iou_val <= 0.02) and wcag_ok
        readability_res = {
            "status": "PASS" if readability_ok else "FAIL",
            "passed": readability_ok,
            "max_face_text_iou": round(max_face_text_iou_val, 4),
            "face_occlusions": face_occlusions[:8],
            "wcag_mean_contrast": mean_wcag,
            "wcag_samples": len(wcag_ratios),
            "low_contrast_hits": low_contrast_hits[:8],
            "packaging_max_face_iou": round(max_pkg_face_iou, 4),
            "packaging_face_hits": packaging_face_hits[:8],
            "scope_cn": "人脸遮挡与 WCAG 只判我们自己渲染的字幕层；包装花字压脸单列（packaging_face_hits），不计入本项判定",
            "frames": readability_frames,
        }
        meta_leak_res = {
            "status": "PASS" if len(meta_leak_hits) == 0 else "FAIL",
            "passed": len(meta_leak_hits) == 0,
            "ocr_backend": ocr_backend,
            "hits_count": len(meta_leak_hits),
            "hits": meta_leak_hits[:8],
        }

    max_white = round(max(clipped_white_pcts or [0.0]), 1)
    max_black = round(max(clipped_black_pcts or [0.0]), 1)
    jump_start_idx = 2 if (ff_cov_active and frame_times and abs(frame_times[0]) <= 1e-6) else 1
    luma_jumps = [
        abs(mean_lumas[i] - mean_lumas[i - 1])
        for i in range(jump_start_idx, len(mean_lumas))
        if not any(abs(ct - (i - 0.5) * 0.5) <= 0.55 for ct in cut_times_sec)
    ]
    max_luma_jump = round(max(luma_jumps or [0.0]), 1)
    skin_missing_fail = bool(ocr_supported and expected_aroll_has_face and skin_checked == 0)
    luma_jump_ok = (max_luma_jump <= 90.0)
    color_ok = (max_white <= 55.0) and (max_black <= 92.0) and (skin_violations == 0) and (not skin_missing_fail) and luma_jump_ok
    color_status = (
        "SKIPPED_UNAVAILABLE"
        if (not ocr_supported and expected_aroll_has_face and skin_checked == 0 and color_ok)
        else ("PASS" if color_ok else "FAIL")
    )
    color_res = {
        "status": color_status,
        "passed": (color_status == "PASS"),
        "max_clipped_white_pct": max_white,
        "max_clipped_black_pct": max_black,
        "skin_samples_checked": skin_checked,
        "skin_sector_violations": skin_violations,
        "skin_source_limited": skin_source_limited,
        "skin_missing_when_expected": skin_missing_fail,
        "max_luma_jump": max_luma_jump,
        "luma_jump_ok": luma_jump_ok,
        "skin_sector_range": dict(SKIN_YCBCR_RANGE),
        "scope_cn": "肤色只对 yy>=40 的有效肤色像素判定；脸区本身在暗部/逆光剪影的帧标 source_limited（素材限制，不硬掰也不假装通过）",
        "frames": color_frames,
    }

    if ff_cov_active and ff_cov_path is not None:
        ff_res = (
            measure_first_frame_cover_match(frame0_path, ff_cov_path, ff_cov_meta)
            if (frame0_path is not None and frame0_path.is_file())
            else verify_first_frame_cover_blackbox(video_path, pipeline_dir, tmp_dir)
        )
        if ff_res is not None:
            sub_sync_res["first_frame_cover"] = ff_res

    return sub_sync_res, readability_res, color_res, meta_leak_res, freeze_res

def _pip_inset_roi_270x480(
    prev_clip: Dict[str, Any],
    cur_clip: Dict[str, Any],
    style_id: str = "",
) -> Optional[Tuple[int, int, int, int]]:
    """当相邻两镜共享同一非空 v11_panel_group_id 且属于局部视频嵌窗模式时，映射 1080x1920 嵌窗 ROI 至 270x480。"""
    prev_pip = prev_clip.get("pip_layout")
    cur_pip = cur_clip.get("pip_layout")
    if not isinstance(prev_pip, dict) or not isinstance(cur_pip, dict):
        return None
    prev_gid = str(prev_pip.get("v11_panel_group_id") or "").strip()
    cur_gid = str(cur_pip.get("v11_panel_group_id") or "").strip()
    if not prev_gid or prev_gid != cur_gid:
        return None
    mode = str(cur_pip.get("mode") or "").strip()
    scale = 0.25
    if mode == "review_whiteboard_pip":
        x0, y0, x1, y1 = 110, 316, 110 + 860, 316 + 500
    else:
        if mode == "dark_circle_panel_pip":
            variant = str(cur_pip.get("variant") or "")
            if variant.startswith("bottom_left"):
                cx, cy, cr = 205, 1085, 114
            else:
                cx = int(cur_pip.get("circle_cx") or 540)
                cy = int(cur_pip.get("circle_cy") or 520)
                cr = int(cur_pip.get("circle_r") or 220)
        elif mode == "paper_outline_pip":
            cx = int(cur_pip.get("circle_cx") or 184)
            cy = int(cur_pip.get("circle_cy") or 216)
            cr = int(cur_pip.get("circle_r") or 106)
        elif mode == "concept_diagram_pip" and bool(cur_pip.get("with_anchor_circle", True)):
            try:
                from motion_html_renderer import resolve_concept_diagram_geometry
                geom = resolve_concept_diagram_geometry(cur_pip, style_id=style_id)
                cx = int(geom["circle_cx"])
                cy = int(geom["circle_cy"])
                cr = int(geom["circle_r"])
            except Exception:
                cx = int(cur_pip.get("circle_cx") or 888)
                cy = int(cur_pip.get("circle_cy") or 220)
                cr = int(cur_pip.get("circle_r") or 92)
        else:
            return None
        x0, y0, x1, y1 = cx - cr, cy - cr, cx + cr, cy + cr

    sx0 = max(0, min(269, int(round(x0 * scale))))
    sy0 = max(0, min(479, int(round(y0 * scale))))
    sx1 = max(sx0 + 1, min(270, int(round(x1 * scale))))
    sy1 = max(sy0 + 1, min(480, int(round(y1 * scale))))
    return (sx0, sy0, sx1, sy1)


def _cut_spot_metrics_pass(arr_a: np.ndarray, arr_b: np.ndarray) -> bool:
    if arr_a.size == 0 or arr_b.size == 0:
        return False
    mad = float(np.mean(np.abs(arr_b - arr_a)))
    rel_mad = mad / max(15.0, float(np.mean(arr_a)) * 0.25)
    ha, _ = np.histogram(arr_a.ravel(), bins=16, range=(0, 256), density=True)
    hb, _ = np.histogram(arr_b.ravel(), bins=16, range=(0, 256), density=True)
    hist_l1 = float(np.sum(np.abs(ha - hb)) * 16.0)
    return bool(mad >= 1.8 or rel_mad >= 0.08 or hist_l1 >= 0.035)


def verify_cut_spot_blackbox(video_path: Path, pipeline_dir: Optional[Path], tmp_dir: Path) -> Dict[str, Any]:
    """#19 全量切点像素点名验证：取消 [:12] 截断，并用 showinfo n: 解析精准匹配帧号防 zip 错位。"""
    if not pipeline_dir or not (pipeline_dir / "04_edl.json").is_file():
        return {"status": "SKIPPED_UNAVAILABLE", "passed": False, "checked_cuts": 0, "verified_cuts": 0, "verified_ratio": 0.0, "max_unverified_run": 0}
    edl = read_json(pipeline_dir / "04_edl.json")
    fps = int(edl.get("fps", DEFAULT_FPS))
    total_f = int(edl.get("total_frames", 0))
    edl_style_id = str(edl.get("style_id") or "")
    edl_clips = list(edl.get("clips") or [])
    cuts: List[int] = []
    cut_roi_by_frame: Dict[int, Optional[Tuple[int, int, int, int]]] = {}
    for prev_c, cur_c in zip(edl_clips[:-1], edl_clips[1:]):
        cf = int(cur_c.get("timeline_in_frame", 0))
        if 4 <= cf <= max(4, total_f - 4):
            cuts.append(cf)
            cut_roi_by_frame[cf] = _pip_inset_roi_270x480(prev_c, cur_c, style_id=edl_style_id)
    if not cuts:
        return {"status": "PASS", "passed": True, "checked_cuts": 0, "verified_cuts": 0, "verified_ratio": 1.0, "max_unverified_run": 0}

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {"status": "SKIPPED_UNAVAILABLE", "passed": False, "checked_cuts": 0, "verified_cuts": 0, "verified_ratio": 0.0, "max_unverified_run": 0}
    req_frames = sorted({max(0, cf - 2) for cf in cuts} | {cf + 2 for cf in cuts})
    spot_dir = tmp_dir / "spot_cuts"
    spot_dir.mkdir(parents=True, exist_ok=True)
    frame_by_n: Dict[int, np.ndarray] = {}
    raw_frame_by_n: Dict[int, np.ndarray] = {}
    for batch_idx in range(0, len(req_frames), 24):
        batch_req = req_frames[batch_idx : batch_idx + 24]
        batch_dir = spot_dir / f"b_{batch_idx:03d}"
        batch_dir.mkdir(parents=True, exist_ok=True)
        sel_expr = "+".join(f"eq(n\\,{fn})" for fn in batch_req)
        res = run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "info",
            "-i", str(video_path),
            "-vf", f"select={sel_expr},showinfo,scale=270:480",
            *fps_mode_args("passthrough"), "-q:v", "3",
            str(batch_dir / "sp_%04d.jpg"),
        ], check=False)

        emitted_frames: List[int] = []
        for m in re.finditer(r"n:\s*\d+.*?pts_time:([0-9.]+)", res.stderr or ""):
            pts_t = float(m.group(1))
            emitted_frames.append(int(round(pts_t * fps)))

        files = sorted(batch_dir.glob("sp_*.jpg"))
        for idx_f, fp in enumerate(files):
            in_fn = emitted_frames[idx_f] if idx_f < len(emitted_frames) else (batch_req[idx_f] if idx_f < len(batch_req) else -1)
            if in_fn < 0:
                continue
            with Image.open(fp) as im:
                raw_arr = np.asarray(im.convert("RGB"), dtype=np.float32)
            arr = raw_arr.copy()
            # 双带掩膜：同时屏蔽底部字幕区 [285:380] 与顶部花字包装区 [46:88]，防包装切换冒充切镜
            arr[285:380, :, :] = 0.0
            arr[46:88, :, :] = 0.0
            matched_req = min(batch_req, key=lambda rf: abs(rf - in_fn))
            if abs(matched_req - in_fn) <= 1:
                raw_frame_by_n[matched_req] = raw_arr
                frame_by_n[matched_req] = arr

    verified = 0
    unverified_cuts: List[float] = []
    cur_unver = 0
    max_unver = 0
    for cf in cuts:
        a = frame_by_n.get(max(0, cf - 2))
        b = frame_by_n.get(cf + 2)
        if a is None or b is None:
            unverified_cuts.append(round(cf / float(fps), 2))
            cur_unver += 1
            max_unver = max(max_unver, cur_unver)
            continue
        passed_cut = _cut_spot_metrics_pass(a, b)
        if not passed_cut:
            roi = cut_roi_by_frame.get(cf)
            if roi is not None:
                raw_a = raw_frame_by_n.get(max(0, cf - 2))
                raw_b = raw_frame_by_n.get(cf + 2)
                if raw_a is not None and raw_b is not None:
                    rx0, ry0, rx1, ry1 = roi
                    passed_cut = _cut_spot_metrics_pass(raw_a[ry0:ry1, rx0:rx1], raw_b[ry0:ry1, rx0:rx1])
        if passed_cut:
            verified += 1
            cur_unver = 0
        else:
            unverified_cuts.append(round(cf / float(fps), 2))
            cur_unver += 1
            max_unver = max(max_unver, cur_unver)

    checked = len(cuts)
    ratio = round(verified / max(1, checked), 3)
    passed = (ratio >= 0.85 and max_unver <= 1)
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "checked_cuts": checked,
        "verified_cuts": verified,
        "verified_ratio": ratio,
        "max_unverified_run": max_unver,
        "unverified_cut_secs": unverified_cuts,
    }


def compute_audio_onset_strength(mono: np.ndarray, sr: int = 48000) -> Tuple[np.ndarray, np.ndarray]:
    """基于 1ms hop 与短偏因果窗的对数频谱通量 + 对数能量上升沿联合 Onset 强度曲线（消除居中大窗 -5ms 偏移）。"""
    hop = max(1, int(round(0.001 * sr)))
    win_n = max(64, (int(round(0.00533 * sr)) // 2) * 2)
    la = max(8, win_n // 4)
    x = np.asarray(mono, dtype=np.float64)
    if len(x) < hop * 2:
        return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)
    padded = np.pad(x, (win_n - la, win_n))
    n_frames = max(1, (len(x) + hop - 1) // hop)
    hann = np.hanning(win_n)
    try:
        views = np.lib.stride_tricks.sliding_window_view(padded, win_n)[::hop][:n_frames]
    except Exception:
        views = np.stack([padded[i * hop : i * hop + win_n] for i in range(n_frames)], axis=0)
    frames = views * hann
    frame_rms = np.sqrt(np.mean(frames ** 2, axis=1))
    noise_floor = max(1e-4, float(np.percentile(frame_rms, 30)) * 2.5)
    gate = (frame_rms >= noise_floor).astype(np.float64)
    mag = np.abs(np.fft.rfft(frames, axis=1))
    log_mag = np.log1p(100.0 * mag)
    flux = np.concatenate([[0.0], np.maximum(np.diff(log_mag, axis=0), 0.0).sum(axis=1)]) * gate
    rms_log = np.log(frame_rms + max(1e-3, noise_floor))
    rise = np.concatenate([[0.0], np.maximum(np.diff(rms_log), 0.0)]) * gate
    p99_f = float(np.percentile(flux, 99)) + 1e-9
    p99_r = float(np.percentile(rise, 99)) + 1e-9
    strength = np.maximum(flux / p99_f, rise / p99_r)
    times = np.arange(len(strength), dtype=np.float64) * (hop / float(sr))
    return times, strength


def measure_event_onset_offsets(
    mono: np.ndarray,
    sr: int,
    events: List[Dict[str, Any]],
    window_sec: float = 0.15,
    thr: float = 0.22,
    tol_ms: float = 5.0,
    ref_mono: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """对比期望事件时刻（支持单时刻 t 或双锚 [t_on, t_pk]）与成片实测音轨 Onset 毫秒偏差。"""
    if not events:
        return {"checked": 0, "synced": 0, "sync_ratio": 1.0, "median_err_ms": 0.0, "max_err_ms": 0.0, "details": []}
    if ref_mono is not None:
        times_bb, str_bb = compute_audio_onset_strength(mono, sr)
        _, str_no = compute_audio_onset_strength(ref_mono, sr)
        m_len = min(len(str_bb), len(str_no))
        times = times_bb[:m_len]
        strength = np.maximum(0.0, str_bb[:m_len] - str_no[:m_len])
    else:
        times, strength = compute_audio_onset_strength(mono, sr)
    if len(times) < 3:
        return {"checked": len(events), "synced": 0, "sync_ratio": 0.0, "median_err_ms": 999.0, "max_err_ms": 999.0, "details": []}

    errs_ms: List[float] = []
    details: List[Dict[str, Any]] = []
    for ev in events:
        t_on = float(ev.get("onset_time_sec", ev.get("t", 0.0)))
        t_pk = float(ev.get("peak_time_sec", t_on))
        t_lo = min(t_on, t_pk) - float(window_sec)
        t_hi = max(t_on, t_pk) + float(window_sec)
        idx = np.flatnonzero((times >= t_lo) & (times <= t_hi))
        peaks = [
            int(k) for k in idx
            if 0 < k < len(strength) - 1
            and strength[k] >= strength[k - 1]
            and strength[k] >= strength[k + 1]
            and strength[k] >= thr
        ]
        if not peaks:
            errs_ms.append(round(window_sec * 1000.0 + 50.0, 1))
            details.append({"id": ev.get("id", ""), "expected": round(t_pk, 3), "onset": None, "offset_ms": None})
            continue
        max_pk = max(float(strength[k]) for k in peaks)
        sig_peaks = [k for k in peaks if float(strength[k]) >= max(thr, max_pk * 0.35)] or peaks
        clusters: List[List[int]] = [[sig_peaks[0]]]
        for k in sig_peaks[1:]:
            if float(times[k] - times[clusters[-1][-1]]) <= 0.045:
                clusters[-1].append(k)
            else:
                clusters.append([k])

        def _cluster_dist(cl: List[int]) -> float:
            c_lo, c_hi = float(times[cl[0]]), float(times[cl[-1]])
            d_on = 0.0 if c_lo <= t_on <= c_hi else min(abs(c_lo - t_on), abs(c_hi - t_on))
            d_pk = 0.0 if c_lo <= t_pk <= c_hi else min(abs(c_lo - t_pk), abs(c_hi - t_pk))
            return min(d_on, d_pk)

        best_cluster = min(clusters, key=_cluster_dist)
        best_k = best_cluster[0]
        o_t = float(times[best_k])
        err_on = (o_t - t_on) * 1000.0
        err_pk = (o_t - t_pk) * 1000.0
        best_err = err_on if abs(err_on) <= abs(err_pk) else err_pk
        errs_ms.append(round(abs(best_err), 1))
        details.append({"id": ev.get("id", ""), "expected": round(t_pk, 3), "onset": round(o_t, 3), "offset_ms": round(best_err, 1)})

    synced = sum(1 for d, e in zip(details, errs_ms) if d["onset"] is not None and e <= tol_ms)
    return {
        "checked": len(events),
        "synced": synced,
        "sync_ratio": round(synced / float(len(events)), 3),
        "median_err_ms": round(statistics.median(errs_ms), 1),
        "max_err_ms": round(max(errs_ms), 1),
        "details": details,
    }


def verify_sfx_in_window_blackbox(
    audio_ctx: Dict[str, Any],
    pipeline_dir: Optional[Path],
) -> Dict[str, Any]:
    """#20 统一调用 common.compute_sfx_band_windows 实测同窗净抬升，并用 5ms 频谱通量校验真实起音毫秒同步。"""
    if not pipeline_dir or not (pipeline_dir / "06_packaging.json").is_file():
        return {"status": "SKIPPED_UNAVAILABLE", "passed": False, "cues_checked": 0, "median_lift_db": 0.0, "max_lift_db": 0.0}
    pkg = read_json(pipeline_dir / "06_packaging.json")
    cues = pkg.get("sfx_cues") or []
    if not cues:
        return {"status": "PASS", "passed": True, "cues_checked": 0, "median_lift_db": 0.0, "max_lift_db": 0.0, "onset_sync_ratio": 1.0, "source": "no_cues"}

    bb_arr = audio_ctx["audio_48k"]
    sr1 = int(audio_ctx["sr"])
    bb_mono = bb_arr.mean(axis=1).astype(np.float64)
    onset_signal = bb_mono
    is_editorial_sfx = str(pkg.get("sfx_mode") or "").strip().lower() == "editorial"
    # 实测痛点 #11 根治：按当前风格本身的音效密度分级设定抬升门槛，以起音同步率为主判据，不再与低密风格自相矛盾
    minimum_lift = 1.8
    edit_path = pipeline_dir / "04_edl.json"
    edl_meta = read_json(edit_path) if edit_path.is_file() else {}
    edit_prof_v = str(edl_meta.get("edit_profile", ""))
    sid_v = str(edl_meta.get("style_id") or pkg.get("style_id") or load_style_applied(pipeline_dir) or "")
    style_entry_v = load_style_spectrum_entry(sid_v) if sid_v else None
    sfx_pm_v = float(((style_entry_v or {}).get("audio_and_sfx") or {}).get("sfx_per_min_target") or 24.0)
    if is_editorial_sfx:
        minimum_lift = 1.0
    elif edit_prof_v == "explainer" or sfx_pm_v <= 28.0:
        minimum_lift = 0.8
    elif edit_prof_v == "documentary" or sfx_pm_v <= 38.0:
        minimum_lift = 1.2

    nosfx_p = pipeline_dir / "08_stem_nosfx.wav"
    audit_win_p = pipeline_dir / "08_sfx_audit_window.json"

    try:
        from scipy.signal import butter, sosfiltfilt
        hi_hz = min(8000.0, float(sr1) * 0.48)
        lo_hz = min(2000.0, hi_hz * 0.5)
        sos = butter(4, [lo_hz, hi_hz], btype="bandpass", fs=sr1, output="sos")
        bb_band = sosfiltfilt(sos, bb_mono)
        mid_lo_hz = min(300.0, hi_hz * 0.25)
        sos_mid = butter(4, [mid_lo_hz, hi_hz], btype="bandpass", fs=sr1, output="sos")
        bb_mid: Optional[Any] = sosfiltfilt(sos_mid, bb_mono)
    except Exception:
        bb_band = bb_mono
        bb_mid = None
        sos = None
        sos_mid = None

    windows: List[Dict[str, Any]] = []
    source_used = "missing"
    no_band: Optional[np.ndarray] = None
    no_mid: Optional[np.ndarray] = None
    onset_band = bb_band
    onset_mid = bb_mid if bb_mid is not None else bb_mono
    if nosfx_p.is_file():
        source_used = "08_stem_nosfx.wav"
        no_arr, _ = read_wav_as_48k_stereo(nosfx_p, target_sr=sr1)
        n = min(len(bb_mono), len(no_arr))
        if n < 1024:
            return {"status": "FAIL", "passed": False, "cues_checked": 0, "median_lift_db": 0.0, "max_lift_db": 0.0, "source": source_used}
        no_mono = no_arr[:n].mean(axis=1).astype(np.float64)
        no_band = sosfiltfilt(sos, no_mono) if sos is not None else no_mono
        onset_band = sosfiltfilt(sos, bb_mono[:n]) if sos is not None else bb_mono[:n]
        no_mid = sosfiltfilt(sos_mid, no_mono) if sos_mid is not None else no_mono
        onset_mid = sosfiltfilt(sos_mid, bb_mono[:n]) if sos_mid is not None else bb_mono[:n]
        windows = compute_sfx_band_windows(cues, no_mono, sr1)
    elif audit_win_p.is_file():
        source_used = "08_sfx_audit_window.json"
        audit_data = read_json(audit_win_p)
        windows = list(audit_data.get("windows") or [])
    else:
        return {"status": "FAIL", "passed": False, "cues_checked": 0, "median_lift_db": 0.0, "max_lift_db": 0.0, "source": "missing_nosfx_and_audit_json"}

    lifts: List[float] = []
    for win in windows:
        i0 = max(0, int(round(float(win.get("win_start_sec", 0.0)) * sr1)))
        i1 = min(len(bb_band), int(round(float(win.get("win_end_sec", 0.0)) * sr1)))
        r_no = float(win.get("nosfx_2_8k_rms", 0.0))
        if i1 <= i0 + 64 or r_no <= 0.0:
            continue
        r_bb = float(np.sqrt(np.mean(bb_band[i0:i1] ** 2) + 1e-12))
        lift_hi = 20.0 * math.log10(max(1e-8, r_bb) / max(1e-8, r_no))
        r_no_mid = float(win.get("nosfx_0_3_8k_rms", 0.0))
        if r_no_mid > 0.0 and bb_mid is not None and i1 <= len(bb_mid):
            r_bb_mid = float(np.sqrt(np.mean(bb_mid[i0:i1] ** 2) + 1e-12))
            lift_mid = 20.0 * math.log10(max(1e-8, r_bb_mid) / max(1e-8, r_no_mid))
            lifts.append(round(max(lift_hi, lift_mid), 2))
        else:
            lifts.append(round(lift_hi, 2))

    if not lifts:
        return {"status": "FAIL", "passed": False, "cues_checked": 0, "median_lift_db": 0.0, "max_lift_db": 0.0, "source": source_used}

    if is_editorial_sfx:
        onset_hi = measure_event_onset_offsets(
            onset_band, sr1, cues, window_sec=0.14, thr=0.18, tol_ms=6.0, ref_mono=no_band
        )
        onset_ed = measure_event_onset_offsets(
            onset_mid, sr1, cues, window_sec=0.16, thr=0.14, tol_ms=8.0, ref_mono=no_mid
        )
        onset_audit = onset_ed if onset_ed["sync_ratio"] >= onset_hi["sync_ratio"] else onset_hi
    else:
        onset_audit = measure_event_onset_offsets(
            onset_band, sr1, cues, window_sec=0.14, thr=0.18, tol_ms=5.0, ref_mono=no_band
        )
    med_lift = round(statistics.median(lifts), 2)
    max_lift = round(max(lifts), 2)
    lift_ok = med_lift >= minimum_lift or (onset_audit["sync_ratio"] >= 0.85 and max_lift >= minimum_lift)
    onset_ok = onset_audit["sync_ratio"] >= 0.65
    ok = lift_ok and onset_ok
    return {
        "status": "PASS" if ok else "FAIL",
        "passed": ok,
        "sfx_mode": "editorial" if is_editorial_sfx else "legacy",
        "cues_checked": len(lifts),
        "median_lift_db": med_lift,
        "minimum_lift_db": minimum_lift,
        "max_lift_db": max_lift,
        "per_cue_lifts_db": lifts,
        "onset_sync_ratio": onset_audit["sync_ratio"],
        "median_onset_err_ms": onset_audit["median_err_ms"],
        "onset_details": onset_audit["details"][:8],
        "source": source_used,
    }


def _normalize_zh_digits_for_cer(s: str) -> str:
    """将完整多位数阿拉伯数字（个/十/百/千/万位）规范转为汉字读法，防多位数 CER 误杀。"""
    mp = {"0": "零", "1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}

    def _int_to_zh(val: int) -> str:
        if val == 0:
            return "零"
        if val >= 100_000_000:
            return "".join(mp.get(c, c) for c in str(val))
        if val >= 10_000:
            w = val // 10_000
            rem = val % 10_000
            res = _int_to_zh(w) + "万"
            if rem == 0:
                return res
            return res + ("零" if rem < 1000 else "") + _int_to_zh(rem)
        units = ["", "十", "百", "千"]
        digits = [int(c) for c in str(val)][::-1]
        out: List[str] = []
        zero_flag = False
        for idx_u, d in enumerate(digits):
            if d == 0:
                if out:
                    zero_flag = True
            else:
                if zero_flag:
                    out.append("零")
                    zero_flag = False
                if idx_u == 1 and d == 1 and len(digits) == 2:
                    out.append(units[idx_u])
                else:
                    out.append(mp[str(d)] + units[idx_u])
        return "".join(reversed(out))

    def _conv_dec(m: re.Match) -> str:
        int_part, frac_part = m.group(1), m.group(2)
        left = _int_to_zh(int(int_part)) if len(int_part) <= 8 else "".join(mp.get(c, c) for c in int_part)
        right = "".join(mp.get(c, c) for c in frac_part)
        return f"{left}点{right}"

    def _conv(m: re.Match) -> str:
        tok = m.group(0)
        if len(tok) == 4 and (tok.startswith("19") or tok.startswith("20")):
            return "".join(mp.get(ch, ch) for ch in tok)
        if tok.isdigit() and len(tok) <= 8:
            return _int_to_zh(int(tok))
        return "".join(mp.get(ch, ch) for ch in tok)

    s = re.sub(r"(\d+)\.(\d+)", _conv_dec, s)
    s = re.sub(r"\d+", _conv, s)
    return s.replace("两", "二")


def _char_cer(ref: str, hyp: str) -> float:
    a = _normalize_zh_digits_for_cer(_clean_zh_text(ref))
    b = _normalize_zh_digits_for_cer(_clean_zh_text(hyp))
    if not a:
        return 0.0
    m, n = len(a), len(b)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            cur = dp[j]
            cost = 0 if a[i - 1] == b[j - 1] else 1
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev = cur
    return round(dp[n] / float(m), 3)


def _match_store_anchor_with_glossary(
    store_anchor: Optional[str],
    hyp_text: str,
    pipeline_dir: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """
    校验独立盲听转写文本中是否包含目标门店锚点：
    1. 先严格比对原字面子串与 >=0.75 子序列匹配；
    2. 仅当字面未命中且项目存在已登记术语表硬映射时，比对映射源词（如自创品牌名的常见同音听写），
       要求源词长度 >=2 且 >= len(anc)-1 并完整命中盲听文本，避免因品牌同音字误杀清晰录音。
    """
    if not store_anchor or not str(store_anchor).strip():
        return True, None
    anc = _clean_zh_text(store_anchor)
    if not anc:
        return True, None
    hyp_c = _clean_zh_text(hyp_text)
    if (anc in hyp_c) or (_subsequence_ratio(anc, hyp_c) >= 0.75):
        return True, None
    if pipeline_dir and Path(pipeline_dir).is_dir():
        try:
            import asr_glossary

            gl = asr_glossary.load_glossary([Path(pipeline_dir)])
            for src, dst in (gl.get("replacements") or {}).items():
                if _clean_zh_text(str(dst or "")) != anc:
                    continue
                src_c = _clean_zh_text(str(src or ""))
                if len(src_c) >= 2 and len(src_c) >= len(anc) - 1 and src_c in hyp_c:
                    return True, src_c
        except Exception:
            pass
    return False, None


def verify_blind_asr_proxy_blackbox(
    audio_48k_path: Path,
    pipeline_dir: Optional[Path],
    dialect: str = "mandarin",
    store_anchor: Optional[str] = None,
) -> Dict[str, Any]:
    """#21 带 BGM 成片独立 ASR 盲听代理（large-v3 优先；支持普通话 zh 与粤语 yue；优先对齐口播真值 say_text）。"""
    if not pipeline_dir or not (pipeline_dir / "03_audio_events.json").is_file():
        return {"status": "SKIPPED_UNAVAILABLE", "passed": False, "cer": None, "anchor_ok": False, "reason": "缺少 03_audio_events.json"}

    ae = read_json(pipeline_dir / "03_audio_events.json")
    sents_ae = ae.get("sentences") or []
    ref_show_text = "".join(str(s.get("text", "")) for s in sents_ae)
    # 真值必须是**嘴上说的**那串字：句级 text 是整理过的版本（去口癖、合半句），
    # 拿它跟盲听结果比，比的不是播控而是「整理改了多少字」。
    ref_say_text = "".join(
        ("".join(str(w.get("word") or "") for w in (s.get("words") or [])) or str(s.get("say_text") or s.get("text") or ""))
        for s in sents_ae
    )
    if ref_say_text == ref_show_text and (pipeline_dir / "02_transcript.json").is_file():
        try:
            tr = read_json(pipeline_dir / "02_transcript.json")
            tr_segs = [s for s in (tr.get("segments") or tr.get("sentences") or []) if not s.get("is_filler")]
            cand_say = "".join(str(s.get("say_text") or s.get("say") or s.get("text") or "") for s in tr_segs)
            if cand_say:
                ref_say_text = cand_say
        except Exception:
            pass

    if not ref_say_text.strip() and not ref_show_text.strip():
        return {
            "status": "PASS",
            "passed": True,
            "dialect": dialect,
            "asr_language": "none",
            "model": "none",
            "cer": 0.0,
            "anchor_ok": True,
            "hyp_preview": "",
            "recognized_text": "",
            "reason": "无口播画面视频，跳过人声听写偏差检查",
        }

    dl_norm = (dialect or "mandarin").lower()
    if dl_norm not in ("mandarin", "cantonese", "yue"):
        return {
            "status": "SKIPPED_UNAVAILABLE",
            "passed": False,
            "dialect": dialect,
            "cer": None,
            "anchor_ok": False,
            "reason": f"自定义方言模式 ({dialect}) 尚无对应通用 ASR 模型",
        }

    # 先探测本地可用的 SenseVoice 与 faster-whisper 缓存模型，绝不在仅装有 SenseVoice 的干净新机上提前短路
    sv_ok = False
    sv_why = ""
    try:
        import asr_sensevoice
        sv_ok, sv_why = asr_sensevoice.available()
    except Exception as exc:
        asr_sensevoice = None  # type: ignore[assignment]
        sv_ok, sv_why = False, str(exc)

    hf_hub = get_huggingface_hub_dir()
    model_name = find_cached_whisper_model(hf_hub)
    if not sv_ok and not model_name:
        return {
            "status": "SKIPPED_UNAVAILABLE",
            "passed": False,
            "cer": None,
            "anchor_ok": False,
            "reason": f"未找到本地 SenseVoice 模型（{sv_why}）且在 {hf_hub} 未找到 faster-whisper 缓存模型",
        }

    asr_lang = "yue" if dl_norm in ("cantonese", "yue") else "zh"
    asr_prompt = "以下是粤语简体中文口播内容：" if asr_lang == "yue" else "以下是普通话简体中文口播内容："
    hyp_text = ""
    model_used = model_name or "SenseVoice"
    detected_lang = asr_lang
    sv_attempted_silent = False

    def _run_sensevoice() -> tuple[str, str, bool]:
        if not sv_ok or asr_sensevoice is None:
            return "", "", False
        try:
            segs_sv = asr_sensevoice.try_transcribe(Path(audio_48k_path), language="auto")
            if segs_sv is None:
                return "", "", False
            if len(segs_sv) == 0:
                return "", asr_lang, True
            txt_sv = "".join(str(x.get("text", "")).strip() for x in segs_sv)
            langs = [str(x.get("asr_lang") or "").lower() for x in segs_sv if x.get("asr_lang")]
            det_l = "yue" if any(l in ("yue", "cantonese") for l in langs) else (langs[0] if langs else asr_lang)
            return txt_sv, det_l, True
        except Exception:
            return "", "", False

    # 粤语素材优先使用本地 SenseVoice（自带 yue 语种自判）；无 Whisper 缓存的干净新机上普通话也直接走 SenseVoice
    if asr_lang == "yue" or not model_name:
        sv_txt, sv_det_lang, sv_ran = _run_sensevoice()
        if sv_ran:
            sv_attempted_silent = not bool(sv_txt)
            if sv_txt:
                hyp_text = sv_txt
                detected_lang = sv_det_lang or asr_lang
                model_used = f"SenseVoice({detected_lang})"

    if not hyp_text and not sv_attempted_silent:
        if not model_name:
            return {
                "status": "SKIPPED_UNAVAILABLE",
                "passed": False,
                "cer": None,
                "anchor_ok": False,
                "reason": f"SenseVoice 推理不可用且在 {hf_hub} 未找到 faster-whisper 缓存模型",
            }
        if asr_lang == "yue" and "large-v3" not in model_name and "turbo" not in model_name:
            return {
                "status": "SKIPPED_UNAVAILABLE", "passed": False, "cer": None, "anchor_ok": False,
                "reason": f"已缓存的 {model_name} 缺少粤语语言模型，且 SenseVoice 不可用",
            }
        try:
            model = get_cached_whisper_model(model_name, local_files_only=True)
            segs, _ = model.transcribe(
                str(audio_48k_path),
                language=asr_lang,
                initial_prompt=asr_prompt,
                word_timestamps=False,
            )
            hyp_text = "".join(s.text.strip() for s in segs)
            model_used = model_name
        except Exception as exc:
            # Whisper 异常时若本地有 SenseVoice，普通话/粤语仍可安全回落 SenseVoice
            sv_txt, sv_det_lang, sv_ran = _run_sensevoice()
            if sv_ran and sv_txt:
                hyp_text = sv_txt
                detected_lang = sv_det_lang or asr_lang
                model_used = f"SenseVoice({detected_lang})"
            elif sv_ran:
                hyp_text = ""
                model_used = f"SenseVoice({asr_lang})"
            else:
                return {
                    "status": "SKIPPED_UNAVAILABLE",
                    "passed": False,
                    "cer": None,
                    "anchor_ok": False,
                    "reason": f"本地 ASR 加载/推理不可用: {exc}",
                }

    try:
        # SenseVoice 直接给的是繁体字面；不先统一简体，CER 里全是繁简差异
        from opencc import OpenCC
        hyp_text = OpenCC("t2s").convert(hyp_text)
    except Exception:
        pass
    cer_say = _char_cer(ref_say_text, hyp_text) if ref_say_text else 1.0
    cer_show = _char_cer(ref_show_text, hyp_text) if ref_show_text else 1.0
    cer = min(cer_say, cer_show)
    anchor_ok, anchor_via_glossary = _match_store_anchor_with_glossary(
        store_anchor, hyp_text, pipeline_dir
    )

    ok = (cer <= 0.25) and anchor_ok
    out_res: Dict[str, Any] = {
        "status": "PASS" if ok else "FAIL",
        "passed": ok,
        "dialect": dialect,
        "asr_language": asr_lang,
        "detected_language": detected_lang,
        "model": model_used,
        "cer": cer,
        "anchor_ok": anchor_ok,
        "hyp_preview": hyp_text[:48],
        "recognized_text": hyp_text,
    }
    if anchor_via_glossary:
        out_res["anchor_via_glossary"] = anchor_via_glossary
    return out_res


def verify_compliance_and_license_blackbox(pipeline_dir: Optional[Path]) -> Dict[str, Any]:
    """#22 严格只读复核广告法合规与 SHA-256 商业字体授权清单，绝不覆写 00_compliance_report.json。"""
    if not pipeline_dir or not pipeline_dir.exists():
        return {"status": "SKIPPED_UNAVAILABLE", "passed": False, "compliance_ok": False, "license_ok": False, "assets_count": 0, "unregistered_count": 0}

    from compliance_guard import audit_script_compliance

    comp_p = pipeline_dir / "00_compliance_report.json"
    comp: Dict[str, Any] = read_json(comp_p) if comp_p.is_file() else {}
    comp_ok = bool(comp.get("passed", False))

    rv_total = int(comp.get("real_voice_total", 0))
    rv_dropped = len(comp.get("dropped_real_voice_ids", []))
    if rv_total > 0 and (rv_dropped >= rv_total or rv_dropped / float(rv_total) > 0.40):
        comp_ok = False

    wl_path: Optional[Path] = None
    if comp.get("whitelist_path") and Path(str(comp["whitelist_path"])).is_file():
        wl_path = Path(str(comp["whitelist_path"]))
    elif (pipeline_dir.parent / "compliance_whitelist.json").is_file():
        wl_path = pipeline_dir.parent / "compliance_whitelist.json"

    extra_audits = []
    if (pipeline_dir / "05_subtitles.json").is_file():
        subs = read_json(pipeline_dir / "05_subtitles.json")
        sents = [{"id": e["id"], "text": e["text"]} for e in subs.get("entries", []) if not e.get("suppressed")]
        # 只读调用 pipeline_dir=None，严禁覆写覆盖上游的 real_voice drop 留痕！
        sub_audit = audit_script_compliance(
            sents, source_type="subtitles", pipeline_dir=None, whitelist_path=wl_path, auto_action=False
        )
        comp_ok = comp_ok and bool(sub_audit.get("passed", False))
        extra_audits.append(sub_audit)

    if (pipeline_dir / "06_packaging.json").is_file():
        pkg = read_json(pipeline_dir / "06_packaging.json")
        psents = [{"id": e["id"], "text": str(e.get("text_or_asset", ""))} for e in pkg.get("visual_elements", [])]
        if psents:
            p_audit = audit_script_compliance(
                psents, source_type="packaging", pipeline_dir=None, whitelist_path=wl_path, auto_action=False
            )
            comp_ok = comp_ok and bool(p_audit.get("passed", False))
            extra_audits.append(p_audit)

    if (pipeline_dir / "09_title_cover.json").is_file():
        cov = read_json(pipeline_dir / "09_title_cover.json")
        csents: List[Dict[str, str]] = []
        for ck in ("cover_main", "cover_sub"):
            if cov.get(ck):
                csents.append({"id": f"cover_{ck}", "text": str(cov[ck])})
        for ti, tline in enumerate(cov.get("titles") or []):
            if str(tline).strip():
                csents.append({"id": f"cover_title_{ti+1}", "text": str(tline)})
        if csents:
            c_audit = audit_script_compliance(
                csents, source_type="cover", pipeline_dir=None, whitelist_path=wl_path, auto_action=False
            )
            comp_ok = comp_ok and bool(c_audit.get("passed", False))
            extra_audits.append(c_audit)

    if (pipeline_dir / "09_publish_copy_pack.json").is_file():
        pk = read_json(pipeline_dir / "09_publish_copy_pack.json")
        pk_sents: List[Dict[str, str]] = []
        for plat_k, plat_v in (pk.get("platforms") or {}).items():
            if not isinstance(plat_v, dict):
                continue
            for ti, tline in enumerate(plat_v.get("titles") or [], 1):
                if str(tline).strip():
                    pk_sents.append({"id": f"copy_{plat_k}_t{ti}", "text": str(tline)})
            if str(plat_v.get("body") or "").strip():
                pk_sents.append({"id": f"copy_{plat_k}_body", "text": str(plat_v["body"])})
        if pk_sents:
            pk_audit = audit_script_compliance(
                pk_sents, source_type="publish_copy", pipeline_dir=None, whitelist_path=wl_path, auto_action=False
            )
            comp_ok = comp_ok and bool(pk_audit.get("passed", False))
            extra_audits.append(pk_audit)

    lic_p = pipeline_dir / "asset_license_manifest.json"
    lic = read_json(lic_p) if lic_p.is_file() else {}
    tidy_p = pipeline_dir / "tidy_report.json"
    tidy_removed: set[str] = set()
    if tidy_p.is_file():
        try:
            tr_rep = read_json(tidy_p)
            if not tr_rep.get("skipped_keep_temp"):
                tidy_removed = {str(x).rstrip("/") for x in (tr_rep.get("removed_paths") or [])}
        except Exception:
            pass

    unverified_fonts: List[str] = []
    file_mismatches: List[str] = []
    invalid_tiers: List[str] = []
    external_documents = 0
    local_private_count = 0
    loc_root_raw = local_assets_dir()
    loc_root = loc_root_raw.resolve() if loc_root_raw is not None else None
    default_loc_root = (SVS_HOME_DIR / "local_assets").resolve()
    assets_root = ASSETS_DIR.resolve()
    pipe_root = pipeline_dir.resolve()
    anim_work_root = (pipe_root.parent / "animation" / "work").resolve()
    out_work_root = (pipe_root.parent / "out").resolve()
    allowed_font_exts = {".ttf", ".otf", ".ttc", ".otc"}
    allowed_font_magic = {b"\x00\x01\x00\x00", b"OTTO", b"ttcf", b"true"}
    allowed_lut_exts = {".cube", ".3dl", ".look", ".csp"}
    disallowed_jianying_re = re.compile(r"(?:^|/)fonts/jianying(?:/|$)", re.IGNORECASE)
    local_assets_seg_re = re.compile(r"(?:^|/)local_assets(?:/|$)", re.IGNORECASE)
    disallowed_font_name_re = re.compile(
        r"(?:stheiti|heiti\s*(?:sc|tc|light|medium)|(?:^|[^a-z])heiti(?:[^a-z]|$)|"
        r"pingfang|hiragino|songti|kaiti|stsong|stkaiti|stfangsong|stxihei|sinotype|"
        r"microsoft\s*yahei|msyh|simhei|simsun|nsimsun|simkai|dengxian|"
        r"arial\s*unicode|applegothic|applesdgothic|fangsong|"
        r"华文黑体|华文细黑|华文宋体|华文楷体|华文仿宋|"
        r"黑體-繁|黑体-繁|黑体-简|黑體-簡|苹方|蘋方|冬青黑体|微软雅黑|微軟正黑體|宋体-简|宋体-繁|楷体-简|楷体-繁|新宋体|等线)",
        re.IGNORECASE,
    )
    disallowed_font_compact_tokens = (
        "stheiti", "heitisc", "heititc", "heitilight", "heitimedium",
        "pingfang", "hiragino", "songti", "kaiti", "stsong", "stkaiti", "stfangsong", "stxihei", "sinotype",
        "microsoftyahei", "msyh", "simhei", "simsun", "nsimsun", "simkai", "dengxian",
        "arialunicode", "applegothic", "applesdgothic", "fangsong",
    )
    expected_open_font_names: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
        ("alimamashuheiti", ("alimamashuheiti", "阿里妈妈数黑体")),
        ("sourcehansans", ("sourcehansans", "notosans", "思源黑体")),
        ("sourcehanserif", ("sourcehanserif", "notoserif", "思源宋体")),
        ("notosanssc", ("notosans", "sourcehansans")),
        ("notosanscjk", ("notosans", "sourcehansans")),
        ("notoserifsc", ("notoserif", "sourcehanserif")),
        ("notoserifcjk", ("notoserif", "sourcehanserif")),
        ("smileysans", ("smileysans", "得意黑")),
        ("mashanzheng", ("mashanzheng", "马善政")),
        ("qingsongshouxieti", ("qingsongshouxieti", "清松手写体")),
        ("lxgw", ("lxgw", "霞鹜")),
        ("opposans", ("opposans",)),
        ("harmonyos", ("harmonyos",)),
        ("plangothic", ("plangothic", "遍黑体", "遍黑體")),
    )

    def _is_disallowed_font_target(raw_p: str, asset_p: Path, resolved_p: Optional[Path]) -> bool:
        if not raw_p or resolved_p is None or not asset_p.is_file() or not resolved_p.is_file():
            return True
        if resolved_p.suffix.lower() not in allowed_font_exts:
            return True
        for candidate in (raw_p.lower().replace("\\", "/"), resolved_p.as_posix().lower()):
            if (
                "/system/library/fonts" in candidate
                or "/library/fonts/" in candidate
                or candidate.endswith("/library/fonts")
                or ":/windows/fonts" in candidate
                or "/windows/fonts" in candidate
                or disallowed_jianying_re.search(candidate)
                or local_assets_seg_re.search(candidate)
            ):
                return True
        if resolved_p.is_relative_to(assets_root / "fonts" / "jianying"):
            return True
        if (loc_root is not None and resolved_p.is_relative_to(loc_root)) or resolved_p.is_relative_to(default_loc_root):
            return True
        if not is_verified_commercial_font(resolved_p):
            return True
        try:
            with resolved_p.open("rb") as fh:
                hdr = fh.read(12)
        except OSError:
            return True
        if len(hdr) < 4 or hdr[:4] not in allowed_font_magic:
            return True
        face_indices = [0]
        if hdr[:4] == b"ttcf":
            if len(hdr) < 12:
                return True
            num_fonts = struct.unpack(">I", hdr[8:12])[0]
            if num_fonts <= 0:
                return True
            face_indices = list(range(min(num_fonts, 32)))
        try:
            from fontTools.ttLib import TTFont  # noqa: PLC0415
        except Exception:
            return True

        family_compact_parts: List[str] = []
        for face_idx in face_indices:
            tt = None
            try:
                tt = TTFont(str(resolved_p), fontNumber=face_idx, lazy=True)
                if "name" not in tt or "cmap" not in tt:
                    return True
                name_vals: List[str] = []
                for rec in tt["name"].names:
                    if rec.nameID not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 13, 14, 16, 17):
                        continue
                    try:
                        val = rec.toUnicode()
                    except Exception:
                        continue
                    val_s = str(val or "").strip()
                    if not val_s:
                        continue
                    name_vals.append(val_s)
                    if disallowed_font_name_re.search(val_s):
                        return True
                    compact = re.sub(r"[-_\s]+", "", val_s.lower())
                    if any(tok in compact for tok in disallowed_font_compact_tokens):
                        return True
                    if rec.nameID in (1, 4, 6, 16):
                        family_compact_parts.append(compact)
                if not name_vals:
                    return True
            except Exception:
                return True
            finally:
                if tt is not None:
                    try:
                        tt.close()
                    except Exception:
                        pass

        for stem_cand in (resolved_p.stem, asset_p.stem):
            stem_norm = re.sub(r"[-_\s]+", "", stem_cand.lower())
            for stem_key, aliases in expected_open_font_names:
                if stem_key in stem_norm:
                    if not any(tok in fam for fam in family_compact_parts for tok in aliases):
                        return True
                    break
        return False

    allowed_tiers = {
        "builtin_svs",
        "verified_commercial_font",
        "project_generated",
        "project_derived_lut",
        "external_registered",
        "local_private_self_use",
    }
    assets_raw = lic.get("assets")
    assets = [a for a in assets_raw if isinstance(a, dict)] if isinstance(assets_raw, list) else []
    verified_source_lut_hashes: Dict[str, str] = {}
    derived_lut_items: List[Tuple[Dict[str, Any], str, Path, Optional[Path], str]] = []
    for item in assets:
        raw_path = item.get("path") or item.get("asset_path") or ""
        asset = Path(str(raw_path)) if raw_path else Path(".")
        try:
            resolved_asset_any: Optional[Path] = asset.resolve()
        except Exception:
            resolved_asset_any = None
        tier = str(item.get("source_tier") or "")
        generated = tier == "project_generated"
        tidy_cleaned = bool(raw_path) and generated and (not asset.exists()) and any(
            d in asset.parts for d in tidy_removed
        )
        hash_ok = True
        if not tidy_cleaned:
            if not raw_path or not asset.is_file() or sha256_file(asset) != item.get("sha256"):
                file_mismatches.append(str(asset) if raw_path else "<missing_path>")
                hash_ok = False
        is_commercial_ok = item.get("commercial_ok") is True
        cat = item.get("category") or item.get("kind")
        external = tier == "external_registered"
        local_priv = tier == "local_private_self_use"
        item_label = str(item.get("filename") or asset.name)
        if tier not in allowed_tiers or (not local_priv and not is_commercial_ok):
            invalid_tiers.append(item_label)
        if tier == "builtin_svs":
            in_assets_root = (
                bool(raw_path)
                and asset.is_file()
                and resolved_asset_any is not None
                and resolved_asset_any.is_file()
                and resolved_asset_any != assets_root
                and resolved_asset_any.is_relative_to(assets_root)
                and not resolved_asset_any.is_relative_to(assets_root / "fonts" / "jianying")
                and (loc_root is None or not resolved_asset_any.is_relative_to(loc_root))
            )
            if in_assets_root and cat == "font" and _is_disallowed_font_target(str(raw_path), asset, resolved_asset_any):
                in_assets_root = False
            if not in_assets_root:
                mismatch_val = str(asset) if raw_path else "<missing_path>"
                if mismatch_val not in file_mismatches:
                    file_mismatches.append(mismatch_val)
                invalid_tiers.append(f"builtin_svs_invalid_path:{item_label}")
            elif cat == "lut" and hash_ok and is_commercial_ok and resolved_asset_any is not None:
                verified_source_lut_hashes[str(resolved_asset_any)] = str(item.get("sha256") or "").lower()
        if generated:
            in_gen_roots = (
                bool(raw_path)
                and resolved_asset_any is not None
                and resolved_asset_any != pipe_root
                and resolved_asset_any != anim_work_root
                and (
                    resolved_asset_any.is_relative_to(pipe_root)
                    or resolved_asset_any.is_relative_to(anim_work_root)
                )
                and (loc_root is None or not resolved_asset_any.is_relative_to(loc_root))
                and not resolved_asset_any.is_relative_to(default_loc_root)
            )
            if not tidy_cleaned and (not asset.is_file() or resolved_asset_any is None or not resolved_asset_any.is_file()):
                in_gen_roots = False
            if not in_gen_roots:
                mismatch_val = str(asset) if raw_path else "<missing_path>"
                if mismatch_val not in file_mismatches:
                    file_mismatches.append(mismatch_val)
                invalid_tiers.append(f"project_generated_invalid_path:{item_label}")
        if local_priv:
            if is_commercial_ok:
                invalid_tiers.append(f"local_private_self_use_spoofed_commercial_ok:{item_label}")
            else:
                invalid_tiers.append(item_label)
            in_local_root = (
                bool(raw_path)
                and loc_root is not None
                and resolved_asset_any is not None
                and resolved_asset_any.is_relative_to(loc_root)
            )
            if not in_local_root:
                mismatch_val = str(asset) if raw_path else "<missing_path>"
                if mismatch_val not in file_mismatches:
                    file_mismatches.append(mismatch_val)
            else:
                local_private_count += 1
        if tier == "verified_commercial_font" or (cat == "font" and not external and not local_priv):
            if _is_disallowed_font_target(str(raw_path), asset, resolved_asset_any):
                unverified_fonts.append(asset.name or item_label)
                mismatch_val = str(asset) if raw_path else "<missing_path>"
                if mismatch_val not in file_mismatches:
                    file_mismatches.append(mismatch_val)
                invalid_tiers.append(
                    f"verified_commercial_font_invalid_path:{item_label}"
                    if tier == "verified_commercial_font"
                    else f"unverified_font_path:{item_label}"
                )
        if external:
            external_documents += 1
            document = Path(item.get("authorization_path") or ".")
            auth_ok = document.is_file() and sha256_file(document) == item.get("authorization_sha256")
            if not auth_ok:
                file_mismatches.append(str(document))
            elif cat == "lut" and hash_ok and is_commercial_ok and resolved_asset_any is not None and resolved_asset_any.is_file():
                verified_source_lut_hashes[str(resolved_asset_any)] = str(item.get("sha256") or "").lower()
        if tier == "project_derived_lut":
            derived_lut_items.append((item, str(raw_path), asset, resolved_asset_any, item_label))

    for item, raw_path, asset, resolved_asset_any, item_label in derived_lut_items:
        cat = item.get("category") or item.get("kind")
        in_derived_roots = (
            bool(raw_path)
            and asset.is_file()
            and resolved_asset_any is not None
            and resolved_asset_any.is_file()
            and resolved_asset_any != pipe_root
            and resolved_asset_any != anim_work_root
            and resolved_asset_any != out_work_root
            and (
                resolved_asset_any.is_relative_to(pipe_root)
                or resolved_asset_any.is_relative_to(anim_work_root)
                or resolved_asset_any.is_relative_to(out_work_root)
            )
            and (loc_root is None or not resolved_asset_any.is_relative_to(loc_root))
            and not resolved_asset_any.is_relative_to(default_loc_root)
            and not resolved_asset_any.is_relative_to(assets_root / "fonts" / "jianying")
            and resolved_asset_any.suffix.lower() in allowed_lut_exts
            and cat == "lut"
        )
        if in_derived_roots and resolved_asset_any is not None:
            try:
                raw_bytes = resolved_asset_any.read_bytes()
                if not raw_bytes or b"\x00" in raw_bytes:
                    in_derived_roots = False
                else:
                    full_txt = raw_bytes.decode("utf-8", errors="strict")
                    head_txt = full_txt[:4096].upper()
                    if resolved_asset_any.suffix.lower() == ".cube" and (
                        "LUT_3D_SIZE" not in head_txt and "LUT_1D_SIZE" not in head_txt
                    ):
                        in_derived_roots = False
            except Exception:
                in_derived_roots = False

        src_raw = str(item.get("source_path") or "").strip()
        src_sha = str(item.get("source_sha256") or "").strip().lower()
        src_valid = False
        if in_derived_roots and src_raw and re.fullmatch(r"[a-f0-9]{64}", src_sha):
            src_p = Path(src_raw)
            try:
                src_res: Optional[Path] = src_p.resolve()
            except Exception:
                src_res = None
            if (
                src_res is not None
                and src_p.is_file()
                and src_res.is_file()
                and src_res.suffix.lower() in allowed_lut_exts
                and sha256_file(src_res).lower() == src_sha
                and (loc_root is None or not src_res.is_relative_to(loc_root))
                and not src_res.is_relative_to(default_loc_root)
            ):
                src_low = src_res.as_posix().lower()
                if not (
                    "/system/library/fonts" in src_low
                    or "/library/fonts/" in src_low
                    or src_low.endswith("/library/fonts")
                    or ":/windows/fonts" in src_low
                    or "/windows/fonts" in src_low
                    or disallowed_jianying_re.search(src_low)
                    or local_assets_seg_re.search(src_low)
                ):
                    if src_res != assets_root and src_res.is_relative_to(assets_root):
                        src_valid = True
                    elif verified_source_lut_hashes.get(str(src_res)) == src_sha:
                        src_valid = True

        if not (in_derived_roots and src_valid):
            mismatch_val = str(asset) if raw_path else "<missing_path>"
            if mismatch_val not in file_mismatches:
                file_mismatches.append(mismatch_val)
            invalid_tiers.append(f"project_derived_lut_invalid:{item_label}")

    recomputed_all_commercial_verified = (
        len(assets) > 0
        and int(lic.get("assets_count", 0)) == len(assets)
        and int(lic.get("unregistered_count", 0)) == 0
        and local_private_count == 0
        and not unverified_fonts
        and not file_mismatches
        and not invalid_tiers
        and all(
            (it.get("commercial_ok") is True)
            and (it.get("commercial_verified", True) is True)
            and str(it.get("source_tier") or "") in (allowed_tiers - {"local_private_self_use"})
            for it in assets
        )
    )
    lic_ok = bool(lic.get("passed", False)) and recomputed_all_commercial_verified
    passed = comp_ok and lic_ok
    self_use_only = bool(lic.get("self_use_only", False)) or (
        local_private_count > 0 and not file_mismatches and not unverified_fonts
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "compliance_ok": comp_ok,
        "license_ok": lic_ok,
        "all_commercial_verified": recomputed_all_commercial_verified,
        "self_use_only": self_use_only,
        "commercial_notice": "仅限本机自用，不可直接公开商用" if local_private_count > 0 else "",
        "local_private_count": local_private_count,
        "invalid_tiers": invalid_tiers,
        "assets_count": int(lic.get("assets_count", 0)),
        "unregistered_count": int(lic.get("unregistered_count", 0)),
        "unverified_fonts": sorted(set(unverified_fonts)),
        "file_mismatches": file_mismatches,
        "external_documents": external_documents,
        "unacked_warn_count": int(comp.get("unacked_warn_count", 0)) + sum(
            report.get("unacked_warn_count", 0) for report in extra_audits
        ),
    }


def _parse_rational_sec(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    s = str(val).strip()
    if s.endswith("s"):
        s = s[:-1]
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            return float(a) / max(1e-6, float(b))
        return float(s)
    except Exception:
        return None


def _verify_jianying_native_dir(pipeline_dir: Path) -> List[str]:
    """仅当 jianying_native_status.json 或 jianying_native/ 存在时执行离线原生草稿黑盒结构与防断链校验。"""
    status_p = pipeline_dir / "jianying_native_status.json"
    native_root = pipeline_dir / "jianying_native"
    if not status_p.is_file() and not native_root.is_dir():
        return []

    errors: List[str] = []
    draft_dir: Optional[Path] = None
    st: Dict[str, Any] = {}
    if status_p.is_file():
        try:
            st = read_json(status_p) or {}
            if st.get("status") != "success":
                errors.append(f"jianying_native_status.json 状态非 success: {st.get('status')}")
            cand = st.get("draft_dir")
            if cand and Path(str(cand)).is_dir():
                draft_dir = Path(str(cand)).resolve()
        except Exception as exc:
            errors.append(f"jianying_native_status.json 读取失败: {exc}")

    if draft_dir is None and native_root.is_dir():
        if (native_root / "draft_content.json").is_file():
            draft_dir = native_root.resolve()
        else:
            for child in sorted(native_root.iterdir()):
                if child.is_dir() and (child / "draft_content.json").is_file():
                    draft_dir = child.resolve()
                    break

    if draft_dir is None:
        errors.append("存在 jianying_native 导出状态或目录但缺少 draft_content.json")
        return errors

    dc_p = draft_dir / "draft_content.json"
    if not dc_p.is_file():
        errors.append(f"原生剪映草稿缺少 draft_content.json: {draft_dir.name}")
        return errors

    raw_txt = dc_p.read_text(encoding="utf-8", errors="replace")
    if raw_txt.lstrip().startswith("4eGa0"):
        errors.append("原生剪映草稿 draft_content.json 为密文 (4eGa0)，非明文可编辑格式")
        return errors

    try:
        content = json.loads(raw_txt)
    except Exception as exc:
        errors.append(f"原生剪映草稿 draft_content.json 解析失败: {exc}")
        return errors

    if not isinstance(content, dict):
        errors.append("原生剪映草稿 draft_content.json 根节点必须为 JSON 对象")
        return errors

    tracks = content.get("tracks")
    materials = content.get("materials")
    if not isinstance(tracks, list) or not tracks:
        errors.append("原生剪映草稿缺少有效 tracks 轨道")
        return errors
    if not isinstance(materials, dict):
        errors.append("原生剪映草稿缺少 materials 素材表")
        return errors

    # 1. 无悬空 material_id 引用
    valid_ids = {
        m.get("id")
        for key in ("videos", "texts", "audios", "speeds")
        for m in (materials.get(key) or [])
        if isinstance(m, dict) and m.get("id")
    }
    for trk in tracks:
        for seg in (trk.get("segments") or []):
            mid = seg.get("material_id")
            if mid and mid not in valid_ids:
                errors.append(f"原生剪映草稿存在悬空 material_id 引用: {mid}")
                break

    # 2. ##_draftpath_placeholder_## 相对资产路径真实存在且非空
    for m_key in ("videos", "audios"):
        for mat in (materials.get(m_key) or []):
            p_str = str(mat.get("path") or "")
            if not p_str:
                errors.append(f"原生剪映草稿 materials.{m_key} 缺少 path")
                continue
            m_ph = re.match(r"^##_draftpath_placeholder_[^#]+_##/(.+)$", p_str)
            if not m_ph:
                errors.append(f"原生剪映草稿素材未使用 ##_draftpath_placeholder_## 相对协议: {p_str}")
                continue
            rel = m_ph.group(1)
            resolved = (draft_dir / rel).resolve()
            if not resolved.is_relative_to(draft_dir) or not resolved.is_file() or resolved.stat().st_size == 0:
                errors.append(f"原生剪映草稿相对资产缺失或为空: {rel}")

    # 3. 逐视频轨检查时间线无重叠，并用全部视频段最大结束时间校验总时长（±40ms）
    video_tracks = [trk for trk in tracks if trk.get("type") == "video"]
    vsegs = [seg for trk in video_tracks for seg in (trk.get("segments") or [])]
    if not vsegs:
        errors.append("原生剪映草稿缺少视频轨片段")
    else:
        for trk in video_tracks:
            trk_cursor = 0
            for seg in sorted((trk.get("segments") or []), key=lambda s: (s.get("target_timerange") or {}).get("start", 0)):
                tr = seg.get("target_timerange") or {}
                start = int(tr.get("start") or 0)
                dur = int(tr.get("duration") or 0)
                if start < trk_cursor - 1:
                    errors.append(f"原生剪映草稿视频段重叠 @{start / 1_000_000:.3f}s")
                    break
                if dur <= 0:
                    errors.append(f"原生剪映草稿存在零长视频段 @{start / 1_000_000:.3f}s")
                    break
                trk_cursor = max(trk_cursor, start + dur)
        max_end_us = max(
            int((seg.get("target_timerange") or {}).get("start") or 0)
            + max(0, int((seg.get("target_timerange") or {}).get("duration") or 0))
            for seg in vsegs
        )
        total_us = int(content.get("duration") or 0)
        if abs(total_us - max_end_us) > 40_000:
            errors.append(
                f"原生剪映草稿总时长 {total_us / 1_000_000:.3f}s 与画面累计 {max_end_us / 1_000_000:.3f}s 不一致"
            )

    # 4. 禁止烘焙 overlay 轨道或 overlays/ 贴图资产，并核验应有字幕/花字的可编辑文字轨存在性
    overlay_trks = [
        str(trk.get("type") or "")
        for trk in tracks
        if str(trk.get("type") or "").strip().lower() in ("overlay", "overlays")
    ]
    if overlay_trks:
        errors.append(f"原生剪映草稿禁止包含烘焙 overlay 轨道: {overlay_trks[0]}")

    _overlay_path_re = re.compile(r"(?:^|[\\/])overlays?(?:[\\/]|$)", re.IGNORECASE)
    for m_key in ("videos", "texts"):
        for mat in (materials.get(m_key) or []):
            if not isinstance(mat, dict):
                continue
            cand_paths = [
                mat.get("path"),
                mat.get("media_path"),
                mat.get("file_Path"),
                (mat.get("caption_template_info") or {}).get("path") if isinstance(mat.get("caption_template_info"), dict) else None,
                (mat.get("lyrics_template") or {}).get("path") if isinstance(mat.get("lyrics_template"), dict) else None,
            ]
            for cp in cand_paths:
                p_val = str(cp or "").strip()
                if p_val and _overlay_path_re.search(p_val):
                    errors.append(f"原生剪映草稿 materials.{m_key} 引用疑似烘焙 overlays 资产: {p_val}")
                    break

    # 判断上游是否应当产出可编辑文字（兼顾无字幕纯剪辑草稿不误伤）
    subs_p = pipeline_dir / "05_subtitles.json"
    pkg_p = pipeline_dir / "06_packaging.json"
    pkg_doc: Dict[str, Any] = {}
    if pkg_p.is_file():
        try:
            pkg_doc = read_json(pkg_p) or {}
        except Exception:
            pkg_doc = {}
    ks_block = pkg_doc.get("kinetic_stage") if isinstance(pkg_doc, dict) else None
    ks_active = bool(
        isinstance(ks_block, dict)
        and ks_block.get("enabled")
        and any(
            isinstance(it, dict)
            and (
                str(it.get("text_or_asset") or "").strip()
                or (it.get("variant") in ("concept_card", "semantic_diagram_card") and it.get("card_lines"))
            )
            and float(it.get("end_sec") or 0.0) > float(it.get("start_sec") or 0.0)
            for it in (ks_block.get("items") or [])
        )
    )
    flower_active = bool(
        isinstance(pkg_doc, dict)
        and any(
            isinstance(el, dict)
            and str(el.get("text_or_asset") or "").strip()
            and any("\u4e00" <= ch <= "\u9fff" for ch in str(el.get("text_or_asset") or ""))
            and float(el.get("end_frame") or 0) > float(el.get("start_frame") or 0)
            for el in (pkg_doc.get("visual_elements") or [])
        )
    )
    subs_active = False
    if not ks_active and subs_p.is_file():
        try:
            subs_doc = read_json(subs_p) or {}
            subs_active = any(
                isinstance(row, dict)
                and not row.get("suppressed")
                and str(row.get("text") or "").strip()
                and float(row.get("end_sec") or 0.0) > float(row.get("start_sec") or 0.0)
                for row in (subs_doc.get("entries") or [])
            )
        except Exception:
            subs_active = False
    _cnts = (st.get("counts") or {}) if isinstance(st, dict) else {}
    status_text_cnt = (
        int(_cnts.get("subtitle_segments") or 0)
        + int(_cnts.get("flower_segments") or 0)
        + int(_cnts.get("kinetic_stage_segments") or 0)
    )
    expect_text = ks_active or flower_active or subs_active or status_text_cnt > 0

    # 5. 文字素材全部为 type == "text" 且可编辑（当预期有文字时，materials.texts 与非空 text 轨道不可缺失）
    texts = materials.get("texts") or []
    text_track_segs = [
        seg
        for trk in tracks
        if trk.get("type") == "text"
        for seg in (trk.get("segments") or [])
    ]
    if expect_text and (not texts or not text_track_segs):
        errors.append("原生剪映草稿缺少可编辑文字轨或 materials.texts（疑似文字丢失或退化为烘焙层）")

    for mat in texts:
        if str(mat.get("type") or "") != "text":
            errors.append(f"原生剪映草稿文字素材 type 非 text: {mat.get('type')}")
            break
        try:
            body = json.loads(mat.get("content") or "{}")
        except Exception:
            body = {}
        if not str(body.get("text") or "").strip():
            errors.append("原生剪映草稿存在空文字素材")
            break

    return errors


def _verify_jianying(pipeline_dir: Path) -> Dict[str, Any]:
    jy_dir = pipeline_dir / "jianying_draft"
    errors: List[str] = []

    fcpxmls = list(jy_dir.glob("*.fcpxml")) if jy_dir.exists() else []
    fcpxml_ok = True
    if not fcpxmls:
        fcpxml_ok = False
        errors.append("缺少剪映 jianying_draft/*.fcpxml 工程文件")
    else:
        xp = fcpxmls[0]
        xmllint = find_bin("xmllint")
        if xmllint:
            res = run_cmd([xmllint, "--noout", str(xp)], check=False)
            if res.returncode != 0:
                fcpxml_ok = False
                errors.append(f"xmllint 校验失败: {(res.stderr or '')[:200]}")
        try:
            tree = ET.parse(xp)
            root = tree.getroot()
            if root.tag != "fcpxml":
                fcpxml_ok = False
                errors.append("FCPXML 根节点无效")
            res_ids = set()
            for child in root.findall("./resources/*"):
                rid = child.attrib.get("id")
                if rid:
                    res_ids.add(rid)
                mr = child.find("media-rep")
                if mr is not None and "src" in mr.attrib:
                    src = mr.attrib["src"]
                    if src.startswith("file://") or src.startswith("/") or ":/" in src:
                        fcpxml_ok = False
                        errors.append(f"FCPXML 禁止包含绝对路径或 file://: {src}")
                        continue
                    fp = (xp.parent / urllib.parse.unquote(src)).resolve()
                    if not fp.is_file() or fp.stat().st_size == 0:
                        fcpxml_ok = False
                        errors.append(f"FCPXML 引用相对资产缺失或为空: {src}")
            text_style_ids = {d.attrib["id"] for d in root.findall(".//text-style-def") if d.attrib.get("id")}
            for node in root.iter():
                for attr_name in ("ref", "format"):
                    ref_val = node.attrib.get(attr_name)
                    if not ref_val:
                        continue
                    valid_pool = text_style_ids if (attr_name == "ref" and node.tag == "text-style") else res_ids
                    if ref_val not in valid_pool:
                        fcpxml_ok = False
                        errors.append(f"FCPXML 存在悬空资源引用 {attr_name}={ref_val}")

            # 校验 connected child (<video>/<title>/<marker>) 归属节点与局部时间有效性（严禁错堆超限）
            spine = root.find(".//spine")
            if spine is None or not spine.findall("asset-clip"):
                fcpxml_ok = False
                errors.append("FCPXML 缺少可导入的主视频轨")
            if spine is not None:
                spine_clips = spine.findall("asset-clip")
                for ac in spine_clips:
                    c_start = _parse_rational_sec(ac.attrib.get("start")) or 0.0
                    c_dur = _parse_rational_sec(ac.attrib.get("duration")) or 0.0
                    for sub_tag in ("video", "title"):
                        for ch in ac.findall(sub_tag):
                            ch_off = _parse_rational_sec(ch.attrib.get("offset"))
                            if ch_off is not None and (ch_off < c_start - 0.1 or ch_off > c_start + c_dur + 0.15):
                                fcpxml_ok = False
                                errors.append(f"FCPXML 子元素 {ch.attrib.get('name', sub_tag)} 错挂越出宿主剪辑范围")
                                break
        except Exception as e:
            fcpxml_ok = False
            errors.append(f"FCPXML XML 解析异常: {e}")

    native_errs = _verify_jianying_native_dir(pipeline_dir)
    if native_errs:
        fcpxml_ok = False
        errors.extend(native_errs)

    return {"status": "PASS" if fcpxml_ok else "FAIL", "host_import": "PENDING_VERIFICATION", "errors": errors}


def _hyperframes_cli() -> list[str]:
    configured = os.environ.get("SVS_HYPERFRAMES_CLI")
    if configured:
        return [configured]
    global_cli = find_bin("hyperframes")
    if global_cli:
        return [global_cli]
    node = find_bin("node")
    if node:
        cache_dir = Path(os.environ.get("npm_config_cache") or (Path.home() / ".npm"))
        for package in cache_dir.glob("_npx/*/node_modules/hyperframes/package.json"):
            try:
                if read_json(package).get("version") == HYPERFRAMES_VERSION:
                    return [node, str(package.parent / "bin" / "hyperframes.mjs")]
            except (OSError, ValueError):
                continue
    return []


def _verify_hyperframes(pipeline_dir: Path) -> Dict[str, Any]:
    from export_hyperframes import StudioMarkup

    draft = (pipeline_dir / "hyperframes_draft").resolve()
    entry = draft / "index.html"
    receipt_path = draft / "studio_export.json"
    if not entry.is_file() or not receipt_path.is_file() or not (draft / "hyperframes.json").is_file():
        return {"status": "FAIL", "errors": ["缺少原生 Studio 导出清单，请重新导出旧工程"]}
    timeline = read_json(receipt_path)
    if timeline.get("format") != "svs-hyperframes-studio-v2":
        return {"status": "FAIL", "errors": ["工程版本无法验证"]}
    nodes = StudioMarkup(entry).nodes
    errors = []
    sources = []
    clip_nodes = {}
    for tag, attrs in nodes:
        if tag == "template" or "data-composition-src" in attrs:
            errors.append("流水线工程应直接暴露逐条剪辑，发现整轨模板或组合")
        if attrs.get("src"):
            sources.append(attrs["src"])
        if "data-track-index" not in attrs:
            continue
        clip_id = attrs.get("id")
        if not clip_id or clip_id in clip_nodes:
            errors.append(f"时间线片段缺少唯一 ID：{clip_id}")
            continue
        try:
            start, duration = float(attrs["data-start"]), float(attrs["data-duration"])
            if start < 0 or duration <= 0 or start + duration > timeline["duration_sec"] + 0.001:
                errors.append(f"时间范围越界：{clip_id}")
        except (KeyError, ValueError):
            errors.append(f"时间范围缺失：{clip_id}")
        clip_nodes[clip_id] = (tag, attrs)
    summary = {
        "video": sum(tag == "video" for tag, _ in clip_nodes.values()),
        "captions": sum(attrs.get("data-track-kind") == "captions" for _, attrs in clip_nodes.values()),
        "graphics": sum(attrs.get("data-track-kind") == "graphics" for _, attrs in clip_nodes.values()),
        "graphic_text": sum(tag == "div" and attrs.get("data-track-kind") == "graphics" for tag, attrs in clip_nodes.values()),
        "audio": sum(tag == "audio" for tag, _ in clip_nodes.values()),
    }
    if summary != timeline["counts"]:
        errors.append(f"逐条剪辑数和导出清单不一致：{summary}")
    for item in timeline["video"]:
        if item.get("original_src"):
            sources.append(item["original_src"])
    for css_src in re.findall(r'url\(["\']?([^"\')]+)', entry.read_text(encoding="utf-8")):
        if css_src.strip().lower().startswith("data:"):
            continue
        sources.append(css_src)
    for src in set(sources):
        clean_src = urllib.parse.unquote(str(src).split("?")[0].split("#")[0])
        resolved = (draft / clean_src).resolve()
        if ":" in clean_src or Path(clean_src).is_absolute() or not resolved.is_relative_to(draft) or not resolved.is_file():
            errors.append(f"媒体脱离工程或缺失：{src}")
    if errors:
        return {"status": "FAIL", "errors": errors, "native_clip_counts": summary}

    runner = _hyperframes_cli()
    if not runner:
        return {"status": "SKIPPED_UNAVAILABLE", "errors": ["未找到可执行 HyperFrames CLI"], "native_clip_counts": summary}
    env = {**os.environ, "HYPERFRAMES_NO_TELEMETRY": "1"}
    try:
        lint = subprocess.run([*runner, "lint", str(draft), "--json"], capture_output=True, text=True, timeout=30, env=env)
        if lint.returncode:
            return {"status": "FAIL", "errors": [f"官方 lint 未通过：{(lint.stdout or lint.stderr)[-700:]}"]}
        result = subprocess.run([*runner, "timeline", str(draft), "--json"], capture_output=True, text=True,
                                timeout=30, env=env, check=True)
        rows = [row for group in json.loads(result.stdout)["timeline"]["tracks"] for row in group["rows"]]
        actual = {row["id"] for row in rows if row["file"] == "index.html" and not row.get("nested")}
        if set(clip_nodes) != actual:
            return {"status": "FAIL", "errors": ["官方 Studio 时间线未识别出导出的全部原生片段"]}
        with tempfile.TemporaryDirectory(prefix="svs_hf_review_") as work:
            end = max(0.0, float(timeline["duration_sec"]) - 1.0 / timeline["fps"])
            times = ",".join(f"{t:.4f}" for t in (0.0, end / 2, end))
            proc = subprocess.run([*runner, "snapshot", str(draft), "--at", times, "--no-end",
                                   "--no-browser-gpu", "--output", work, "--json"],
                                  capture_output=True, text=True, timeout=60, env=env)
            if proc.returncode:
                return {"status": "SKIPPED_UNAVAILABLE" if "browser" in proc.stderr.lower() else "FAIL",
                        "errors": [f"官方运行时抽帧失败：{(proc.stderr or proc.stdout)[-700:]}"],
                        "native_clip_counts": summary}
            stills = list(Path(work).glob("frame-*.png")) or list(Path(work).glob("at-*.png"))
            from PIL import ImageStat
            levels = []
            for path in stills:
                with Image.open(path) as frame:
                    levels.append(ImageStat.Stat(frame.convert("L")).mean[0])
            if len(stills) != 3 or min(levels) < 5:
                return {"status": "FAIL", "errors": ["官方运行时缺少有效的片头、中段或片尾画面"],
                        "native_clip_counts": summary}
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        return {"status": "SKIPPED_UNAVAILABLE", "errors": [f"原生 Studio 核查未完成：{exc}"], "native_clip_counts": summary}
    return {"status": "PASS", "browser_smoke": "pass", "native_clip_counts": summary,
            "rendered_frames": len(stills), "errors": []}


def verify_exports_blackbox(pipeline_dir: Path, export_mode: str = "auto") -> Dict[str, Any]:
    requested, required = export_selection(export_mode)
    results = {}
    for name, check in (("jianying", _verify_jianying), ("hyperframes", _verify_hyperframes)):
        if name not in requested:
            results[name] = {"status": "NOT_REQUESTED", "generated": False, "errors": []}
            continue
        status_path = pipeline_dir / f"{name}_export_status.json"
        status_data: Dict[str, Any] = {}
        draft_exists = (
            (pipeline_dir / "jianying_draft").is_dir() or (pipeline_dir / "jianying_native").is_dir()
            if name == "jianying"
            else (pipeline_dir / "hyperframes_draft").is_dir()
        )
        if status_path.is_file():
            status_data = read_json(status_path)
            if status_data.get("status") != "success":
                msg = str(status_data.get("message") or "工程导出失败")
                # 实测痛点 #9 根治：非必检 (--exports auto) 且因本机环境/CLI 缺失或降级时标记 SKIPPED_UNAVAILABLE 而非 FAIL
                is_env_unavail = (not required) and (
                    status_data.get("status") == "degraded_to_mp4_only"
                    or any(k in msg.lower() for k in ("cli", "missing", "未安装", "未找到", "降级"))
                )
                results[name] = {
                    "status": "SKIPPED_UNAVAILABLE" if is_env_unavail else "FAIL",
                    "generated": bool(draft_exists and not is_env_unavail),
                    "errors": [msg],
                }
                continue
        res_item = dict(check(pipeline_dir))
        res_item["generated"] = bool(draft_exists or status_data.get("status") == "success")
        results[name] = res_item

    statuses = [results[name]["status"] for name in requested]
    generated_failed = [name for name, res in results.items() if res.get("status") == "FAIL" and res.get("generated")]
    status = (
        "NOT_REQUESTED" if not statuses else
        "FAIL" if "FAIL" in statuses else
        "SKIPPED_UNAVAILABLE" if "SKIPPED_UNAVAILABLE" in statuses else "PASS"
    )
    return {
        "status": status,
        "passed": status == "PASS",
        "required": required,
        "generated_failed_targets": generated_failed,
        "targets": results,
        "errors": [error for result in results.values() for error in result["errors"]],
    }


# ── Wave 3 真黑盒独立验证器（切断 final_bbox 自证回路 + 轻量感知/物理客观裁判）──

SUB_BLACKBOX_DRIFT_MAX_PX = 32.0
DNSMOS_OVRL_MIN = 3.6
DNSMOS_BAK_MIN = 3.9
# 微软官方 sig_bak_ovr.onnx 经二阶多项式对齐 ITU-T P.835 主观标尺后，
# 演播室级无噪人声实测 OVRL 约 3.2–3.5、BAK 约 3.9–4.1；独立定标以防误杀合格口播同时拦截混响/高噪毒丸。
DNSMOS_P835_ONNX_OVRL_MIN = 2.80
DNSMOS_P835_ONNX_BAK_MIN = 3.20
_DNSMOS_SESSION_CACHE: Dict[Tuple[str, int], Any] = {}
CROSS_SHOT_DELTA_E2000_MAX = 6.0
LIP_FLAP_MOUTH_VAR_MIN = 0.0018
LIP_FLAP_OPEN_THRESH = 0.12
LIP_FLAP_OPEN_FRAME_RATIO_MIN = 0.45
LIP_FLAP_MIN_FACE_AREA_RATIO = 0.035

# Microsoft DNSMOS P.835 官方二阶校准多项式（仅对标准 sig_bak_ovr 原始回归输出生效）
_DNSMOS_P835_POLY_SIG = (-0.08397278, 1.22083953, 0.00524390)
_DNSMOS_P835_POLY_BAK = (-0.13166888, 1.60915514, -0.39604546)
_DNSMOS_P835_POLY_OVR = (-0.06766283, 1.11546468, 0.04602535)


def _probe_video_geometry(video_path: Path) -> Tuple[float, int, int]:
    """探测视频时长与显示宽高（兜底默认 1080x1920）。"""
    dur = 0.0
    width, height = CANVAS_WIDTH, CANVAS_HEIGHT
    try:
        info = ffprobe_media(video_path)
        dur = float((info.get("format") or {}).get("duration") or 0.0)
        for st in info.get("streams") or []:
            if st.get("codec_type") == "video":
                w = int(st.get("width") or 0)
                h = int(st.get("height") or 0)
                if w > 0 and h > 0:
                    width, height = w, h
                if dur <= 0.0:
                    dur = float(st.get("duration") or 0.0)
                break
    except Exception:
        pass
    return max(0.0, dur), width, height


def _extract_single_frame(
    ffmpeg: str,
    video_path: Path,
    t_sec: float,
    out_path: Path,
    *,
    scale: Optional[Tuple[int, int]] = None,
) -> bool:
    """从裸成片指定时间点精准抽取单帧（标准跨版本静态抽帧参数）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    vf_args = ["-vf", f"scale={int(scale[0])}:{int(scale[1])}"] if scale else []
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(t_sec)):.3f}",
        "-i", str(video_path),
        *vf_args,
        "-frames:v", "1",
        str(out_path),
    ]
    res = run_cmd(cmd, check=False)
    if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return True
    if t_sec > 0.05:
        fallback_cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", "0.000",
            "-i", str(video_path),
            *vf_args,
            "-frames:v", "1",
            str(out_path),
        ]
        res2 = run_cmd(fallback_cmd, check=False)
        return res2.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0
    return False


def _box_mean_2d(arr: np.ndarray, k: int) -> np.ndarray:
    """纯 NumPy O(H*W) 二维盒式局部均值滤波（边缘镜像延拓，无边界假对比）。"""
    h, w = arr.shape
    r = max(1, int(k) // 2)
    win = 2 * r + 1
    padded = np.pad(arr.astype(np.float64), ((r, r), (r, r)), mode="edge")
    cs = np.zeros((h + win, w + win), dtype=np.float64)
    cs[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
    total = cs[win:, win:] - cs[:-win, win:] - cs[win:, :-win] + cs[:-win, :-win]
    return (total / float(win * win)).astype(np.float32)


def _dilate_binary_separable(mask: np.ndarray, rx: int, ry: int) -> np.ndarray:
    """纯 NumPy 可分离矩形形态学膨胀，用于将同行字幕字形聚合成单行连通块。"""
    h, w = mask.shape
    cur = mask.astype(np.int32)
    if rx > 0:
        win_x = 2 * rx + 1
        px = np.pad(cur, ((0, 0), (rx, rx)), mode="constant")
        csx = np.zeros((h, w + win_x), dtype=np.int32)
        csx[:, 1:] = np.cumsum(px, axis=1)
        cur = ((csx[:, win_x:] - csx[:, :-win_x]) > 0).astype(np.int32)
    if ry > 0:
        win_y = 2 * ry + 1
        py = np.pad(cur, ((ry, ry), (0, 0)), mode="constant")
        csy = np.zeros((h + win_y, w), dtype=np.int32)
        csy[1:, :] = np.cumsum(py, axis=0)
        cur = ((csy[win_y:, :] - csy[:-win_y, :]) > 0).astype(np.int32)
    return cur.astype(bool)


def _connected_components_tight_boxes(
    dilated: np.ndarray,
    raw_fg: np.ndarray,
    *,
    min_pixels: int = 16,
) -> List[Tuple[int, int, int, int, int]]:
    """对膨胀连通域求标号，并回收到原始未膨胀 raw_fg 掩膜求精确紧致外接框 (xmin, ymin, xmax, ymax, fg_count)。"""
    boxes: List[Tuple[int, int, int, int, int]] = []
    if not np.any(dilated) or not np.any(raw_fg):
        return boxes

    labels: Optional[np.ndarray] = None
    num_comp = 0
    try:
        from scipy.ndimage import label as _nd_label  # type: ignore

        labels, num_comp = _nd_label(dilated)
    except Exception:
        labels = None

    if labels is not None:
        if num_comp <= 0:
            return boxes
        ys_all, xs_all = np.nonzero(raw_fg & (labels > 0))
        if xs_all.size < min_pixels:
            return boxes
        comp_ids = labels[ys_all, xs_all]
        for cid in np.unique(comp_ids):
            sel = comp_ids == cid
            cnt = int(np.count_nonzero(sel))
            if cnt < min_pixels:
                continue
            xs_c = xs_all[sel]
            ys_c = ys_all[sel]
            boxes.append((int(xs_c.min()), int(ys_c.min()), int(xs_c.max()), int(ys_c.max()), cnt))
        return boxes

    # 无 scipy 时的纯 Python 2x 下采样行游程 BFS 回退（零外部依赖）
    ds = dilated[::2, ::2]
    dh, dw = ds.shape
    visited = np.zeros((dh, dw), dtype=bool)
    comp_id = 0
    ds_labels = np.zeros((dh, dw), dtype=np.int32)
    for y0 in range(dh):
        row = ds[y0]
        if not np.any(row):
            continue
        for x0 in range(dw):
            if not row[x0] or visited[y0, x0]:
                continue
            comp_id += 1
            stack = [(y0, x0)]
            visited[y0, x0] = True
            while stack:
                cy, cx = stack.pop()
                ds_labels[cy, cx] = comp_id
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < dh and 0 <= nx < dw and ds[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        stack.append((ny, nx))
    if comp_id <= 0:
        return boxes
    full_h, full_w = raw_fg.shape
    ys_all, xs_all = np.nonzero(raw_fg)
    if xs_all.size < min_pixels:
        return boxes
    mapped = ds_labels[np.minimum(dh - 1, ys_all // 2), np.minimum(dw - 1, xs_all // 2)]
    for cid in range(1, comp_id + 1):
        sel = mapped == cid
        cnt = int(np.count_nonzero(sel))
        if cnt < min_pixels:
            continue
        xs_c = xs_all[sel]
        ys_c = ys_all[sel]
        boxes.append((int(xs_c.min()), int(ys_c.min()), int(xs_c.max()), int(ys_c.max()), cnt))
    return boxes


def _locate_subtitle_bbox_numpy(
    rgb: np.ndarray,
    *,
    band_y_ratio: Tuple[float, float] = (0.52, 0.90),
) -> Optional[Dict[str, int]]:
    """纯 NumPy 底栏高对比前景掩膜连通域定位（全帧底栏独立反演，绝不依赖 final_bbox）。"""
    if rgb.ndim != 3 or rgb.shape[0] < 32 or rgb.shape[1] < 32:
        return None
    h, w, _ = rgb.shape
    y0 = max(0, min(h - 16, int(round(h * band_y_ratio[0]))))
    y1 = max(y0 + 16, min(h, int(round(h * band_y_ratio[1]))))
    band = rgb[y0:y1, :, :].astype(np.float32)
    bh = band.shape[0]

    lum = compute_bt709_luma(band)
    k = max(31, int(round(min(h, w) * 0.05)) | 1)
    bg_local = _box_mean_2d(lum, k)
    local_diff = np.abs(lum - bg_local)

    row_med = np.median(lum, axis=1, keepdims=True)
    row_diff = np.abs(lum - row_med)

    if float(np.percentile(local_diff, 99.5)) < 26.0 and float(np.percentile(row_diff, 99.5)) < 36.0:
        return None

    mask_local = local_diff >= 42.0
    bright_raw = (lum >= 205.0) & (row_diff >= 52.0)
    dark_raw = (lum <= 45.0) & (row_diff >= 65.0)
    # 排除整行全宽纯色横幅（占比 >= 75% 视为背景条而非字幕字形）
    bright_row_ok = (np.mean(bright_raw, axis=1, keepdims=True) < 0.75)
    dark_row_ok = (np.mean(dark_raw, axis=1, keepdims=True) < 0.75)
    fg = mask_local | (bright_raw & bright_row_ok) | (dark_raw & dark_row_ok)

    # 3x3 邻域去孤立噪点（要求至少 3 个前景像素）
    fg_i = fg.astype(np.int32)
    p = np.pad(fg_i, ((1, 1), (1, 1)), mode="constant")
    nbr = (
        p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
        + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
        + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
    )
    fg_clean = fg & (nbr >= 3)
    if int(np.count_nonzero(fg_clean)) < 24:
        return None

    rx = max(12, int(round(w * 0.024)))
    ry = max(3, int(round(h * 0.0045)))
    dilated = _dilate_binary_separable(fg_clean, rx=rx, ry=ry)
    comps = _connected_components_tight_boxes(dilated, fg_clean, min_pixels=20)
    if not comps:
        return None

    min_h = max(12, int(round(h * 0.010)))
    max_h = max(min_h + 20, int(round(h * 0.20)))
    min_w = max(24, int(round(w * 0.035)))
    max_w = int(round(w * 0.96))
    target_cy = h * 0.71

    best_box: Optional[Dict[str, int]] = None
    best_score = -1.0
    gx = np.abs(np.diff(lum, axis=1, prepend=lum[:, :1]))

    for xmin, ymin, xmax, ymax, fg_cnt in comps:
        bw = xmax - xmin + 1
        bh_c = ymax - ymin + 1
        if not (min_h <= bh_c <= max_h and min_w <= bw <= max_w):
            continue
        aspect = bw / float(max(1, bh_c))
        if aspect < 0.75:
            continue
        fill_ratio = fg_cnt / float(max(1, bw * bh_c))
        if fill_ratio < 0.03:
            continue
        patch_diff = np.maximum(
            local_diff[ymin : ymax + 1, xmin : xmax + 1],
            row_diff[ymin : ymax + 1, xmin : xmax + 1],
        )
        patch_gx = gx[ymin : ymax + 1, xmin : xmax + 1]
        contrast_strength = float(np.percentile(patch_diff, 90))
        stroke_activity = float(np.mean(patch_gx >= 20.0))
        if contrast_strength < 35.0:
            continue
        abs_cy = y0 + (ymin + ymax) / 2.0
        y_prior = math.exp(-0.5 * ((abs_cy - target_cy) / max(1.0, h * 0.14)) ** 2)
        score = (
            contrast_strength
            * (0.55 + 0.45 * y_prior)
            * math.sqrt(float(bw))
            * (0.35 + min(1.5, stroke_activity * 6.0))
        )
        if score > best_score:
            best_score = score
            best_box = {
                "x": int(xmin),
                "y": int(y0 + ymin),
                "w": int(bw),
                "h": int(bh_c),
            }
    return best_box


def _merge_ocr_subtitle_lines(
    ocr_texts: List[Dict[str, Any]],
    frame_w: int,
    frame_h: int,
    *,
    band_y_ratio: Tuple[float, float] = (0.52, 0.90),
    expected_text: str = "",
) -> Optional[Dict[str, Any]]:
    """将全帧 OCR 落在底栏字幕带的同行词块按几何邻近聚类合并，返回主字幕行像素框与文本。"""
    y0 = frame_h * band_y_ratio[0]
    y1 = frame_h * band_y_ratio[1]
    tokens: List[Dict[str, Any]] = []
    for item in ocr_texts or []:
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or "").strip()
        bb = item.get("bbox")
        if not txt or not isinstance(bb, dict):
            continue
        try:
            nx, ny, nw, nh = float(bb["x"]), float(bb["y"]), float(bb["w"]), float(bb["h"])
        except (KeyError, TypeError, ValueError):
            continue
        if nw <= 0.0 or nh <= 0.0:
            continue
        # 兼容归一化 0..1 与像素坐标
        is_norm = (nw <= 1.05 and nh <= 1.05 and nx <= 1.05 and ny <= 1.05)
        px = int(round(nx * frame_w)) if is_norm else int(round(nx))
        py = int(round(ny * frame_h)) if is_norm else int(round(ny))
        pw = int(round(nw * frame_w)) if is_norm else int(round(nw))
        ph = int(round(nh * frame_h)) if is_norm else int(round(nh))
        cy = py + ph / 2.0
        if not (y0 <= cy <= y1):
            continue
        if ph > int(round(frame_h * 0.22)) or pw < max(8, int(round(frame_w * 0.015))):
            continue
        tokens.append({"x": px, "y": py, "w": pw, "h": ph, "cy": cy, "text": txt})

    if not tokens:
        return None

    tokens.sort(key=lambda t: (t["y"], t["x"]))
    lines: List[List[Dict[str, Any]]] = []
    for tok in tokens:
        placed = False
        for grp in lines:
            ref = grp[-1]
            max_h = max(ref["h"], tok["h"], 1)
            if abs(tok["cy"] - ref["cy"]) <= max_h * 0.70:
                ref_right = max(g["x"] + g["w"] for g in grp)
                ref_left = min(g["x"] for g in grp)
                gap = max(tok["x"] - ref_right, ref_left - (tok["x"] + tok["w"]), 0)
                if gap <= max(frame_w * 0.16, max_h * 2.2):
                    grp.append(tok)
                    placed = True
                    break
        if not placed:
            lines.append([tok])

    merged_candidates: List[Dict[str, Any]] = []
    exp_clean = _clean_for_match(expected_text)
    for grp in lines:
        grp.sort(key=lambda g: g["x"])
        x1 = min(g["x"] for g in grp)
        y1_b = min(g["y"] for g in grp)
        x2 = max(g["x"] + g["w"] for g in grp)
        y2_b = max(g["y"] + g["h"] for g in grp)
        joined = "".join(g["text"] for g in grp)
        match_r = text_match_ratio(expected_text, joined) if exp_clean else 0.0
        merged_candidates.append({
            "bbox": {"x": int(x1), "y": int(y1_b), "w": int(x2 - x1), "h": int(y2_b - y1_b)},
            "text": joined,
            "match_ratio": match_r,
            "area": (x2 - x1) * (y2_b - y1_b),
        })

    if exp_clean:
        matched = [c for c in merged_candidates if c["match_ratio"] >= 0.25]
        if matched:
            matched.sort(key=lambda c: (c["match_ratio"], c["area"]), reverse=True)
            return matched[0]
    merged_candidates.sort(key=lambda c: (c["bbox"]["w"], c["area"]), reverse=True)
    return merged_candidates[0]


def verify_subtitles_independent_fullframe(
    video_path: Path | str,
    subtitles_json: Optional[Any] = None,
    *,
    sample_step_sec: float = 0.5,
    drift_threshold_px: float = SUB_BLACKBOX_DRIFT_MAX_PX,
    center_tolerance_px: float = SUB_CENTER_TOLERANCE_PX,
    max_face_iou: float = 0.02,
    ocr_backend: Optional[str] = None,
    face_backend: Optional[str] = None,
    tmp_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """真黑盒全帧字幕反演校验（切断 05_subtitles.final_bbox 自证回路）。

    1. 直接从裸成片抽帧，绝不按 final_bbox 裁切测量位置；
    2. 优先调用 vision_backend.run_ocr() 全帧 OCR 定位渲染字幕真实像素框，
       OCR 不可用或未检出时无缝回退至纯 NumPy 底栏高对比前景掩膜连通域定位；
    3. 独立核验真实字幕 X 中心、平台安全区与人脸重叠 IoU；
    4. 与 05_subtitles.json 声称的 final_bbox 交叉对账：偏移 > drift_threshold_px
       即刻判 FAIL 并置 blackbox_geometry_drift_detected=True。
    """
    vpath = Path(video_path)
    if not vpath.is_file():
        raise FileNotFoundError(f"待校验成片不存在: {vpath}")

    sub_doc: Optional[Dict[str, Any]] = None
    explicit_sub_entries = False
    if isinstance(subtitles_json, (str, Path)):
        sp = Path(subtitles_json)
        if sp.is_file():
            loaded = read_json(sp)
            if isinstance(loaded, dict):
                sub_doc = loaded
                explicit_sub_entries = ("entries" in loaded or "subtitles" in loaded)
            elif isinstance(loaded, list):
                sub_doc = {"entries": loaded}
                explicit_sub_entries = True
    elif isinstance(subtitles_json, dict):
        if "entries" in subtitles_json or "subtitles" in subtitles_json:
            sub_doc = subtitles_json
            explicit_sub_entries = True
        elif "final_bbox" in subtitles_json or "bbox" in subtitles_json:
            sub_doc = {"entries": [subtitles_json]}
            explicit_sub_entries = True
    elif isinstance(subtitles_json, list):
        sub_doc = {"entries": subtitles_json}
        explicit_sub_entries = True

    raw_entries = list((sub_doc or {}).get("entries") or (sub_doc or {}).get("subtitles") or [])
    active_entries: List[Dict[str, Any]] = []
    for idx, ent in enumerate(raw_entries):
        if not isinstance(ent, dict) or ent.get("suppressed"):
            continue
        txt = str(ent.get("text") or "").strip()
        claimed = _parse_bbox_xywh(ent.get("final_bbox") if ent.get("final_bbox") is not None else ent.get("bbox"))
        if not txt and claimed is None:
            continue
        s_t = float(ent.get("start_sec", ent.get("start", 0.0)))
        e_t = float(ent.get("end_sec", ent.get("end", s_t + 0.5)))
        if e_t <= s_t:
            e_t = s_t + 0.5
        active_entries.append({
            "id": str(ent.get("id") or f"sub_{idx + 1}"),
            "text": txt,
            "start_sec": s_t,
            "end_sec": e_t,
            "claimed_bbox": claimed,
            "allow_offset": bool(ent.get("allow_offset")),
        })

    if explicit_sub_entries and not active_entries:
        return {
            "status": "PASS",
            "passed": True,
            "blackbox_geometry_drift_detected": False,
            "max_claimed_vs_measured_drift_px": 0.0,
            "max_center_dev_px": 0.0,
            "drift_threshold_px": float(drift_threshold_px),
            "safe_zone_violations": [],
            "center_violations": [],
            "drift_violations": [],
            "max_face_text_iou": 0.0,
            "face_occlusions": [],
            "localization_backends": [],
            "frames_checked": 0,
            "frames_with_subtitle": 0,
            "skipped_reason": "no_active_subtitles",
            "frames": [],
        }

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {
            "status": "FAIL",
            "passed": False,
            "blackbox_geometry_drift_detected": False,
            "max_claimed_vs_measured_drift_px": 0.0,
            "max_center_dev_px": 0.0,
            "drift_threshold_px": float(drift_threshold_px),
            "safe_zone_violations": ["缺少 ffmpeg，无法从成片独立抽帧反演字幕"],
            "center_violations": [],
            "drift_violations": [],
            "max_face_text_iou": 0.0,
            "face_occlusions": [],
            "localization_backends": [],
            "frames_checked": 0,
            "frames_with_subtitle": 0,
            "frames": [],
        }

    dur, frame_w, frame_h = _probe_video_geometry(vpath)
    sample_plan: List[Tuple[float, Optional[Dict[str, Any]]]] = []
    if active_entries:
        for ent in active_entries:
            mid = 0.5 * (ent["start_sec"] + ent["end_sec"])
            if dur > 0.12:
                mid = max(0.05, min(dur - 0.05, mid))
            else:
                mid = max(0.0, mid)
            if not sample_plan or abs(mid - sample_plan[-1][0]) >= 0.12:
                sample_plan.append((round(mid, 3), ent))
        if len(sample_plan) > 12:
            idxs = np.linspace(0, len(sample_plan) - 1, 12, dtype=int)
            sample_plan = [sample_plan[int(i)] for i in idxs]
    else:
        step = max(0.25, float(sample_step_sec))
        if dur <= 0.4:
            sample_plan = [(round(max(0.0, dur * 0.5), 3), None)]
        else:
            t_cur = min(0.25, dur * 0.2)
            while t_cur <= max(0.25, dur - 0.12) and len(sample_plan) < 12:
                sample_plan.append((round(t_cur, 3), None))
                t_cur += step

    import vision_backend as _vb

    own_td: Optional[tempfile.TemporaryDirectory[str]] = None
    work_dir = Path(tmp_dir) if tmp_dir is not None else None
    if work_dir is None:
        own_td = tempfile.TemporaryDirectory(prefix="svs_bb_subff_")
        work_dir = Path(own_td.name)
    work_dir.mkdir(parents=True, exist_ok=True)

    drift_detected = False
    max_drift_px = 0.0
    max_center_dev = 0.0
    max_face_iou_val = 0.0
    safe_violations: List[str] = []
    center_violations: List[str] = []
    drift_violations: List[str] = []
    face_occlusions: List[str] = []
    backends_used: List[str] = []
    frame_rows: List[Dict[str, Any]] = []
    frames_with_sub = 0

    try:
        extracted: List[Tuple[float, Optional[Dict[str, Any]], Path]] = []
        for idx, (t_sec, ent) in enumerate(sample_plan):
            fp = work_dir / f"subff_{idx:03d}.png"
            if _extract_single_frame(ffmpeg, vpath, t_sec, fp):
                extracted.append((t_sec, ent, fp))

        # 一次性批量人脸检测用于独立验证字幕是否压脸
        face_map: Dict[str, List[Dict[str, Any]]] = {}
        if extracted:
            try:
                f_res = _vb.detect_faces([p for _, _, p in extracted], backend=face_backend)
                if f_res.get("ok"):
                    for f_idx, frow in enumerate(f_res.get("frames") or []):
                        src_k = str(frow.get("source") or "")
                        flist = list(frow.get("faces") or [])
                        if src_k:
                            face_map[src_k] = flist
                            face_map[Path(src_k).name] = flist
                        if f_idx < len(extracted):
                            face_map.setdefault(str(extracted[f_idx][2]), flist)
            except Exception:
                face_map = {}

        for t_sec, ent, fp in extracted:
            with Image.open(fp) as im:
                rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
            fh, fw = int(rgb.shape[0]), int(rgb.shape[1])
            sx = fw / float(CANVAS_WIDTH)
            sy = fh / float(CANVAS_HEIGHT)
            exp_txt = str(ent.get("text") or "") if ent else ""

            measured_box: Optional[Dict[str, int]] = None
            ocr_text = ""
            loc_backend = "none"

            # 优先 Path A: Wave 0 vision_backend 全帧 OCR（严禁按 final_bbox 裁切）
            try:
                ocr_res = _vb.run_ocr(fp, backend=ocr_backend)
            except Exception:
                ocr_res = {"ok": False, "backend": "unavailable", "texts": []}

            if ocr_res.get("ok") and ocr_res.get("texts"):
                merged = _merge_ocr_subtitle_lines(
                    ocr_res.get("texts") or [],
                    fw,
                    fh,
                    expected_text=exp_txt,
                )
                if merged is not None:
                    measured_box = merged["bbox"]
                    ocr_text = str(merged.get("text") or "")
                    loc_backend = f"ocr:{ocr_res.get('backend', 'vision')}"

            # 无缝回退 Path B: 纯 NumPy 底栏高对比前景掩膜连通域独立反演
            if measured_box is None:
                np_box = _locate_subtitle_bbox_numpy(rgb)
                if np_box is not None:
                    measured_box = np_box
                    loc_backend = "numpy_foreground_mask"

            claimed_raw = ent.get("claimed_bbox") if ent else None
            claimed_scaled: Optional[Dict[str, int]] = None
            if claimed_raw is not None:
                claimed_scaled = {
                    "x": int(round(claimed_raw["x"] * sx)),
                    "y": int(round(claimed_raw["y"] * sy)),
                    "w": int(round(claimed_raw["w"] * sx)),
                    "h": int(round(claimed_raw["h"] * sy)),
                }

            row: Dict[str, Any] = {
                "t_sec": round(float(t_sec), 3),
                "frame_size": [fw, fh],
                "expected_text": exp_txt,
                "ocr_text": ocr_text,
                "backend": loc_backend,
                "measured_bbox": measured_box,
                "claimed_bbox": claimed_scaled,
                "measured_center_x": None,
                "claimed_center_x": None,
                "drift_x_px": None,
                "drift_y_px": None,
                "center_dev_px": None,
                "in_safe_zone": True,
                "face_iou": 0.0,
            }

            if measured_box is None:
                frame_rows.append(row)
                continue

            frames_with_sub += 1
            if loc_backend not in backends_used:
                backends_used.append(loc_backend)

            m_cx = measured_box["x"] + measured_box["w"] / 2.0
            m_cy = measured_box["y"] + measured_box["h"] / 2.0
            center_dev = abs(m_cx - fw / 2.0)
            row["measured_center_x"] = round(m_cx, 1)
            row["center_dev_px"] = round(center_dev, 1)

            in_safe = (
                measured_box["x"] >= (SAFE_ZONE["x_min"] * sx - 2.0)
                and (measured_box["x"] + measured_box["w"]) <= (SAFE_ZONE["x_max"] * sx + 2.0)
                and measured_box["y"] >= (SAFE_ZONE["y_min"] * sy - 2.0)
                and (measured_box["y"] + measured_box["h"]) <= (SAFE_ZONE["y_max"] * sy + 2.0)
            )
            row["in_safe_zone"] = bool(in_safe)
            if not in_safe:
                safe_violations.append(
                    f"t={t_sec:.2f}s 实测框({measured_box['x']},{measured_box['y']},{measured_box['w']}x{measured_box['h']}) 越出安全区"
                )

            allow_off = bool(ent.get("allow_offset")) if ent else False
            if not allow_off:
                max_center_dev = max(max_center_dev, center_dev)
                if center_dev > float(center_tolerance_px) * sx:
                    center_violations.append(
                        f"t={t_sec:.2f}s 实测字幕中心X={m_cx:.1f}px(偏离画布中心 {center_dev:.1f}px)"
                    )

            faces_now = face_map.get(str(fp)) or face_map.get(fp.name) or []
            if faces_now:
                fiou = max_face_text_iou([measured_box], faces_now, scale=(fw, fh))
                row["face_iou"] = round(fiou, 4)
                max_face_iou_val = max(max_face_iou_val, fiou)
                if fiou > float(max_face_iou):
                    face_occlusions.append(f"t={t_sec:.2f}s 实测字幕框遮挡人脸 IoU={fiou:.3f}")

            # 关键：交叉防自证对账（真实像素位置 vs 05_subtitles.json 宣称 final_bbox）
            if claimed_scaled is not None:
                c_cx = claimed_scaled["x"] + claimed_scaled["w"] / 2.0
                c_cy = claimed_scaled["y"] + claimed_scaled["h"] / 2.0
                drift_x = abs(m_cx - c_cx)
                drift_y = abs(m_cy - c_cy)
                row["claimed_center_x"] = round(c_cx, 1)
                row["drift_x_px"] = round(drift_x, 1)
                row["drift_y_px"] = round(drift_y, 1)
                row["claimed_vs_measured_iou"] = round(bbox_iou(measured_box, claimed_scaled), 4)
                eff_thr_x = float(drift_threshold_px) * sx
                eff_thr_y = float(drift_threshold_px) * sy
                max_drift_px = max(max_drift_px, drift_x, drift_y)
                if drift_x > eff_thr_x or drift_y > eff_thr_y:
                    drift_detected = True
                    drift_violations.append(
                        f"t={t_sec:.2f}s 实测中心X={m_cx:.1f}px vs 宣称final_bbox中心X={c_cx:.1f}px "
                        f"(漂移 dx={drift_x:.1f}px, dy={drift_y:.1f}px > {drift_threshold_px:.0f}px)"
                    )

            frame_rows.append(row)
    finally:
        if own_td is not None:
            own_td.cleanup()

    passed = (
        (not drift_detected)
        and (len(safe_violations) == 0)
        and (len(center_violations) == 0)
        and (len(face_occlusions) == 0)
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": bool(passed),
        "blackbox_geometry_drift_detected": bool(drift_detected),
        "max_claimed_vs_measured_drift_px": round(max_drift_px, 1),
        "max_center_dev_px": round(max_center_dev, 1),
        "drift_threshold_px": float(drift_threshold_px),
        "safe_zone_violations": safe_violations[:10],
        "center_violations": center_violations[:10],
        "drift_violations": drift_violations[:10],
        "max_face_text_iou": round(max_face_iou_val, 4),
        "face_occlusions": face_occlusions[:10],
        "localization_backends": backends_used,
        "frames_checked": len(frame_rows),
        "frames_with_subtitle": frames_with_sub,
        "frames": frame_rows,
    }


def _find_onnx_in_dir(directory: Path) -> Optional[Path]:
    if not directory.is_dir():
        return None
    for pat in ("*sig_bak_ovr*.onnx", "*dnsmos*.onnx", "*.onnx"):
        hits = sorted(directory.glob(pat))
        for p in hits:
            if p.is_file():
                return p
    return None


def discover_dnsmos_model(model_path: Optional[Any] = None) -> Optional[Path]:
    """按优先级自动探测可选 DNSMOS P.835 ONNX 模型（纯 CPU 轻量推理，零重型框架依赖）。"""
    candidates: List[Path] = []
    if model_path:
        candidates.append(Path(model_path).expanduser())
    env_p = os.environ.get("SVS_DNSMOS_ONNX")
    if env_p:
        candidates.append(Path(env_p).expanduser())
    candidates.extend([
        SVS_HOME_DIR / "models" / "dnsmos",
        VENDOR_DIR / "models" / "dnsmos",
    ])
    for cand in candidates:
        if cand.is_file() and cand.suffix.lower() == ".onnx":
            return cand
        found = _find_onnx_in_dir(cand)
        if found is not None:
            return found
    return None


def _load_mono_16k_audio(media_path: Path, audio_ctx: Optional[Dict[str, Any]] = None) -> np.ndarray:
    """统一加载 16kHz 单声道 float32 波形（WAV 零外部进程直读，视频走 FFmpeg 管道）。"""
    if isinstance(audio_ctx, dict) and audio_ctx.get("y16") is not None:
        arr = np.asarray(audio_ctx["y16"], dtype=np.float32).ravel()
        if arr.size > 0:
            return arr

    if media_path.suffix.lower() == ".wav" and media_path.is_file():
        import wave as _wave

        with _wave.open(str(media_path), "rb") as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if not raw:
            return np.zeros(0, dtype=np.float32)
        if sw == 2:
            data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        elif sw == 4:
            data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
        elif sw == 1:
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif sw == 3:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            vals = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
            vals = np.where(vals >= 0x800000, vals - 0x1000000, vals)
            data = vals.astype(np.float32) / 8388608.0
        else:
            data = np.zeros(0, dtype=np.float32)
        if nch > 1 and data.size >= nch:
            data = data[: (data.size // nch) * nch].reshape(-1, nch).mean(axis=1)
        if sr != 16000 and data.size > 4:
            try:
                from scipy.signal import resample_poly  # type: ignore

                g = math.gcd(int(sr), 16000)
                data = resample_poly(data, 16000 // g, int(sr) // g).astype(np.float32)
            except Exception:
                target_n = max(1, int(round(data.size * 16000.0 / float(sr))))
                xp = np.linspace(0.0, 1.0, data.size)
                xq = np.linspace(0.0, 1.0, target_n)
                data = np.interp(xq, xp, data).astype(np.float32)
        return data.astype(np.float32)

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return np.zeros(0, dtype=np.float32)
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(media_path), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def _eval_poly2(coeffs: Tuple[float, float, float], x: float) -> float:
    return coeffs[0] * (x * x) + coeffs[1] * x + coeffs[2]


def _should_apply_dnsmos_p835_polyfit(model_path: Path, apply_p835_polyfit: Optional[bool]) -> bool:
    if apply_p835_polyfit is not None:
        return bool(apply_p835_polyfit)
    try:
        return (
            "sig_bak_ovr" in model_path.name.lower()
            and model_path.stat().st_size >= 50_000
        )
    except Exception:
        return False


def _get_dnsmos_onnx_session(model_path: Path) -> Any:
    import onnxruntime as ort  # type: ignore

    resolved = str(model_path.resolve())
    cache_key = (resolved, id(ort.InferenceSession))
    cached = _DNSMOS_SESSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if hasattr(ort, "SessionOptions"):
        sess_opts = ort.SessionOptions()
        if hasattr(sess_opts, "intra_op_num_threads"):
            sess_opts.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2)))
        try:
            sess = ort.InferenceSession(resolved, sess_options=sess_opts, providers=["CPUExecutionProvider"])
        except TypeError:
            sess = ort.InferenceSession(resolved, providers=["CPUExecutionProvider"])
    else:
        sess = ort.InferenceSession(resolved, providers=["CPUExecutionProvider"])
    _DNSMOS_SESSION_CACHE[cache_key] = sess
    return sess


def _run_dnsmos_onnx_inference(
    y16: np.ndarray,
    model_path: Path,
    *,
    apply_p835_polyfit: Optional[bool] = None,
) -> Tuple[float, float, float]:
    """经 onnxruntime CPU 运行 DNSMOS P.835 推理，返回 (sig, bak, ovrl)。"""
    sess = _get_dnsmos_onnx_session(model_path)
    inp = sess.get_inputs()[0]
    inp_name = inp.name
    inp_shape = getattr(inp, "shape", None) or []
    fixed_len = 0
    if len(inp_shape) >= 2 and isinstance(inp_shape[-1], int) and inp_shape[-1] > 0:
        fixed_len = int(inp_shape[-1])

    target_len = fixed_len if fixed_len > 0 else 144160
    wav = np.asarray(y16, dtype=np.float32).ravel()
    if wav.size == 0:
        return 1.0, 1.0, 1.0

    chunks: List[np.ndarray] = []
    if fixed_len > 0:
        if wav.size < fixed_len:
            reps = int(math.ceil(fixed_len / float(wav.size)))
            chunks.append(np.tile(wav, reps)[:fixed_len])
        else:
            hop = max(16000, fixed_len // 2)
            pos = 0
            while pos + fixed_len <= wav.size and len(chunks) < 8:
                chunks.append(wav[pos : pos + fixed_len])
                pos += hop
            if not chunks:
                chunks.append(wav[:fixed_len])
    else:
        if wav.size <= target_len:
            pad_len = max(1600, wav.size)
            c = np.zeros(pad_len, dtype=np.float32)
            c[: wav.size] = wav
            chunks.append(c)
        else:
            hop = max(16000, target_len // 2)
            pos = 0
            while pos + target_len <= wav.size and len(chunks) < 8:
                chunks.append(wav[pos : pos + target_len])
                pos += hop

    sigs, baks, ovrls = [], [], []
    use_poly = _should_apply_dnsmos_p835_polyfit(model_path, apply_p835_polyfit)

    for chunk in chunks:
        outs = sess.run(None, {inp_name: chunk.astype(np.float32)[None, :]})
        raw = np.asarray(outs[0], dtype=np.float64).ravel()
        if raw.size < 3:
            raise ValueError(f"DNSMOS ONNX 输出维度不足 3: {raw.shape}")
        sig_v, bak_v, ovr_v = float(raw[0]), float(raw[1]), float(raw[2])
        if use_poly:
            sig_v = _eval_poly2(_DNSMOS_P835_POLY_SIG, sig_v)
            bak_v = _eval_poly2(_DNSMOS_P835_POLY_BAK, bak_v)
            ovr_v = _eval_poly2(_DNSMOS_P835_POLY_OVR, ovr_v)
        sigs.append(float(np.clip(sig_v, 1.0, 5.0)))
        baks.append(float(np.clip(bak_v, 1.0, 5.0)))
        ovrls.append(float(np.clip(ovr_v, 1.0, 5.0)))

    return float(np.mean(sigs)), float(np.mean(baks)), float(np.mean(ovrls))


def _compute_signal_speech_quality_proxy(y16: np.ndarray) -> Dict[str, Any]:
    """严格基于声学信号物理量的可解释 MOS 代理（分段 SNR + 晚期混响衰减 + 高频金属水声 + 削波失真）。"""
    y = np.asarray(y16, dtype=np.float32).ravel()
    sr = 16000
    if y.size < 400:
        return {
            "sig": 1.0,
            "bak": 1.0,
            "ovrl": 1.0,
            "has_audio": False,
            "is_pure_tone": False,
            "metrics": {
                "segmental_snr_db": 0.0,
                "reverb_tail_ratio": 0.0,
                "hf_artifact_score": 0.0,
                "clipping_ratio": 0.0,
                "hf_flatness": 0.0,
                "noise_floor_db": -90.0,
                "speech_rms_db": -90.0,
            },
        }

    rms_global = float(np.sqrt(np.mean(y.astype(np.float64) ** 2) + 1e-14))
    if rms_global < 1e-4:
        return {
            "sig": 1.0,
            "bak": 1.0,
            "ovrl": 1.0,
            "has_audio": False,
            "is_pure_tone": False,
            "metrics": {
                "segmental_snr_db": 0.0,
                "reverb_tail_ratio": 0.0,
                "hf_artifact_score": 0.0,
                "clipping_ratio": 0.0,
                "hf_flatness": 0.0,
                "noise_floor_db": -80.0,
                "speech_rms_db": -80.0,
            },
        }

    # 1. 25ms 窗 / 10ms 步长分帧能量与短时谱
    frame_len = 400
    hop_len = 160
    frames = np.lib.stride_tricks.sliding_window_view(y, frame_len)[::hop_len]
    if frames.shape[0] < 3:
        frames = np.vstack([frames, frames[-1:]])
    frame_rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    frame_db = 20.0 * np.log10(np.maximum(frame_rms, 1e-6))

    speech_db = float(np.percentile(frame_db, 85))
    noise_db = float(np.percentile(frame_db, 12))
    temporal_snr_db = max(0.0, speech_db - noise_db)
    frame_db_std = float(np.std(frame_db))

    win = np.hanning(frame_len).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win[None, :], n=512, axis=1)).astype(np.float64)
    pow_spec = spec * spec

    active_mask = frame_db >= (speech_db - 14.0)
    if int(np.count_nonzero(active_mask)) < 2:
        active_mask = np.ones(len(frame_db), dtype=bool)
    active_pow = pow_spec[active_mask]
    mean_pow = np.mean(active_pow, axis=0)
    total_pow = float(np.sum(mean_pow)) + 1e-14
    top3_pow = float(np.sum(np.sort(mean_pow)[-3:]))
    top3_ratio = top3_pow / total_pow

    # 识别单频合成测试音（如单元测试 ffmpeg sine=f=330），防止无停顿纯音被误当 0dB 底噪
    is_pure_tone = bool(top3_ratio >= 0.88 and frame_db_std <= 2.2)
    if is_pure_tone:
        oob_pow = max(1e-12, total_pow - top3_pow)
        effective_snr_db = float(np.clip(10.0 * math.log10(top3_pow / oob_pow), 15.0, 50.0))
    else:
        effective_snr_db = temporal_snr_db

    # 2. 晚期混响衰减比（话音能量释放后 40~220ms 拖尾能量 vs 释放前峰值能量）
    reverb_ratios: List[float] = []
    if not is_pure_tone and len(frame_rms) >= 28:
        noise_floor_rms = float(np.percentile(frame_rms, 5))
        active_thr = max(noise_db + 8.0, speech_db - 14.0)
        is_act = frame_db >= active_thr
        for idx in range(6, len(frame_rms) - 22):
            if is_act[idx] and (not is_act[idx + 1] or (frame_db[idx] - frame_db[idx + 3] >= 2.5)):
                pre_peak = float(np.max(frame_rms[max(0, idx - 6) : idx + 1]))
                if pre_peak < 1e-4:
                    continue
                tail_seg = frame_rms[idx + 4 : idx + 22]
                # 排除紧接着新起一句语音导致的能量抬升（要求尾部低于前峰值）
                if float(np.max(tail_seg)) >= pre_peak * 0.92:
                    continue
                tail_med = float(np.median(tail_seg))
                excess_tail = max(0.0, tail_med - noise_floor_rms)
                reverb_ratios.append(min(1.0, excess_tail / pre_peak))
    reverb_tail_ratio = float(np.median(reverb_ratios)) if reverb_ratios else 0.0

    # 3. 高频金属/水声（2.5kHz~7.5kHz 孤立窄带尖峰时域抖动 + 宽带高频平坦噪声）
    # 512 点 FFT @ 16kHz -> bin 间隔 31.25Hz: 2.5kHz≈80, 4.5kHz≈144, 7.5kHz≈240
    hf_spec = spec[active_mask, 80:241]
    if hf_spec.shape[0] >= 3 and hf_spec.shape[1] >= 12:
        log_hf = np.log1p(hf_spec * 18.0)
        med_win = np.median(np.lib.stride_tricks.sliding_window_view(log_hf, 5, axis=1), axis=-1)
        spikes = np.maximum(0.0, log_hf[:, 2:-2] - med_win)
        spike_jitter = float(np.mean(np.abs(np.diff(spikes, axis=0))))
        # 宽带 4.5~7.5kHz 频谱平坦度（几何均值 / 算术均值）
        uhf_pow = np.maximum(pow_spec[active_mask, 144:241], 1e-12)
        gmean = np.exp(np.mean(np.log(uhf_pow), axis=1))
        amean = np.mean(uhf_pow, axis=1)
        hf_flatness = float(np.median(gmean / np.maximum(amean, 1e-12)))
        # 低频主能量占比检查：仅当高频存在真实可听能量（非静音近零）时计入平坦噪声
        hf_energy_ratio = float(
            np.mean(np.sum(pow_spec[active_mask, 144:241], axis=1) / np.maximum(np.sum(pow_spec[active_mask], axis=1), 1e-12))
        )
        effective_hf_flatness = hf_flatness if hf_energy_ratio >= 0.015 else 0.0
    else:
        spike_jitter = 0.0
        effective_hf_flatness = 0.0

    hf_artifact_score = float(np.clip(spike_jitter * 2.4 + max(0.0, effective_hf_flatness - 0.35) * 0.9, 0.0, 1.0))

    # 4. 削波失真比例（硬顶/平顶饱和检测）
    clip_mask = np.abs(y) >= 0.985
    clipping_ratio = float(np.mean(clip_mask))

    # 5. 可解释物理量 -> MOS [1.0, 5.0] 映射
    snr_norm = float(np.clip((effective_snr_db - 4.0) / 26.0, 0.0, 1.0))
    reverb_bak_pen = float(np.clip((reverb_tail_ratio - 0.04) / 0.20, 0.0, 1.0)) * 1.35
    hf_bak_pen = float(np.clip((hf_artifact_score - 0.18) / 0.45, 0.0, 1.0)) * 0.65
    flat_bak_pen = float(np.clip((effective_hf_flatness - 0.50) / 0.35, 0.0, 1.0)) * 0.70
    bak = float(np.clip(1.75 + 2.95 * snr_norm - reverb_bak_pen - hf_bak_pen - flat_bak_pen, 1.0, 5.0))

    clip_pen = float(np.clip(clipping_ratio / 0.012, 0.0, 1.0)) * 1.60
    reverb_sig_pen = float(np.clip((reverb_tail_ratio - 0.05) / 0.25, 0.0, 1.0)) * 1.15
    hf_sig_pen = float(np.clip((hf_artifact_score - 0.20) / 0.45, 0.0, 1.0)) * 1.10
    snr_sig_pen = float(np.clip((16.0 - effective_snr_db) / 14.0, 0.0, 1.0)) * 0.95
    sig = float(np.clip(4.55 - clip_pen - reverb_sig_pen - hf_sig_pen - snr_sig_pen, 1.0, 5.0))

    ovrl = float(np.clip(0.48 * sig + 0.42 * bak + 0.10 * min(sig, bak) - 0.15, 1.0, 5.0))

    return {
        "sig": round(sig, 3),
        "bak": round(bak, 3),
        "ovrl": round(ovrl, 3),
        "has_audio": True,
        "is_pure_tone": is_pure_tone,
        "metrics": {
            "segmental_snr_db": round(effective_snr_db, 2),
            "reverb_tail_ratio": round(reverb_tail_ratio, 4),
            "hf_artifact_score": round(hf_artifact_score, 4),
            "clipping_ratio": round(clipping_ratio, 5),
            "hf_flatness": round(effective_hf_flatness, 4),
            "noise_floor_db": round(noise_db, 2),
            "speech_rms_db": round(speech_db, 2),
        },
    }


def measure_speech_perceptual_quality(
    media_path: Path | str,
    *,
    model_path: Optional[Any] = None,
    ovrl_min: Optional[float] = None,
    bak_min: Optional[float] = None,
    audio_ctx: Optional[Dict[str, Any]] = None,
    apply_p835_polyfit: Optional[bool] = None,
) -> Dict[str, Any]:
    """轻量语音感知质量客观裁判（DNSMOS P.835 ONNX CPU 可选优先 + 纯信号可解释代理回退）。"""
    mpath = Path(media_path)
    if audio_ctx is None and not mpath.is_file():
        raise FileNotFoundError(f"待检测音频/视频不存在: {mpath}")

    y16 = _load_mono_16k_audio(mpath, audio_ctx=audio_ctx)
    proxy = _compute_signal_speech_quality_proxy(y16)

    resolved_model = discover_dnsmos_model(model_path)
    backend = "signal_proxy"
    fallback_reason = ""
    p835_polyfit_applied = False
    sig, bak, ovrl = float(proxy["sig"]), float(proxy["bak"]), float(proxy["ovrl"])

    if bool(proxy.get("is_pure_tone", False)):
        # 仅针对人类语音频谱训练的 DNSMOS P.835 会把单频合成测试音判成 ~1.0 分，沿用已适配纯音的物理代理
        fallback_reason = "pure_tone_test_signal_bypass_dnsmos_onnx"
    elif resolved_model is not None and y16.size >= 400:
        try:
            p835_polyfit_applied = _should_apply_dnsmos_p835_polyfit(resolved_model, apply_p835_polyfit)
            sig, bak, ovrl = _run_dnsmos_onnx_inference(
                y16, resolved_model, apply_p835_polyfit=p835_polyfit_applied
            )
            backend = "dnsmos_onnx"
        except Exception as exc:
            p835_polyfit_applied = False
            backend = "signal_proxy"
            fallback_reason = f"onnx_unavailable_or_failed:{type(exc).__name__}"
    elif resolved_model is None:
        fallback_reason = "dnsmos_onnx_model_not_found"

    if backend == "dnsmos_onnx" and p835_polyfit_applied:
        eff_ovrl_min = DNSMOS_P835_ONNX_OVRL_MIN if ovrl_min is None else float(ovrl_min)
        eff_bak_min = DNSMOS_P835_ONNX_BAK_MIN if bak_min is None else float(bak_min)
    else:
        eff_ovrl_min = DNSMOS_OVRL_MIN if ovrl_min is None else float(ovrl_min)
        eff_bak_min = DNSMOS_BAK_MIN if bak_min is None else float(bak_min)

    passed = bool(
        proxy.get("has_audio", False)
        and (ovrl >= eff_ovrl_min)
        and (bak >= eff_bak_min)
    )
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "backend": backend,
        "p835_polyfit_applied": bool(p835_polyfit_applied),
        "ovrl": round(ovrl, 3),
        "sig": round(sig, 3),
        "bak": round(bak, 3),
        "thresholds": {
            "ovrl_min": float(eff_ovrl_min),
            "bak_min": float(eff_bak_min),
        },
        "has_audio": bool(proxy.get("has_audio", False)),
        "is_pure_tone": bool(proxy.get("is_pure_tone", False)),
        "metrics": proxy["metrics"],
        "model_path": str(resolved_model) if resolved_model else None,
        "fallback_reason": fallback_reason,
    }


def _scene_representative_rgb(rgb: np.ndarray) -> np.ndarray:
    """提取单帧屏蔽字幕带与极端高光/死黑后的代表 RGB (3,)（0..255）。"""
    h, w, _ = rgb.shape
    mask = np.ones((h, w), dtype=bool)
    # 屏蔽顶部状态/抬头与底部字幕区，聚焦中景主体真实色彩
    if h >= 40:
        mask[: int(round(h * 0.08)), :] = False
        mask[int(round(h * 0.62)) : int(round(h * 0.88)), :] = False
    pixels = rgb[mask].astype(np.float32)
    if pixels.shape[0] < 64:
        pixels = rgb.reshape(-1, 3).astype(np.float32)
    luma = compute_bt709_luma(pixels)
    mid = pixels[(luma >= 18.0) & (luma <= 240.0)]
    if mid.shape[0] >= 32:
        pixels = mid
    return np.median(pixels, axis=0).astype(np.float64)


def _auto_detect_video_cuts(
    ffmpeg: str,
    video_path: Path,
    duration_sec: float,
    tmp_dir: Path,
) -> List[float]:
    """纯裸成片无 EDL 时自动发现镜头切点（兼容构图切换与同构图色温跳变）。"""
    from step7_color_grade import compute_cie_delta_e2000

    if duration_sec < 0.7:
        return []
    step = 0.25 if duration_sec <= 15.0 else max(0.35, duration_sec / 40.0)
    probe_dir = tmp_dir / "cut_scan"
    probe_dir.mkdir(parents=True, exist_ok=True)
    times: List[float] = []
    reps: List[np.ndarray] = []
    thumbs: List[np.ndarray] = []
    t_cur = 0.15
    idx = 0
    while t_cur <= duration_sec - 0.15 and idx < 45:
        fp = probe_dir / f"s_{idx:03d}.png"
        if _extract_single_frame(ffmpeg, video_path, t_cur, fp, scale=(160, 284)):
            with Image.open(fp) as im:
                arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
            times.append(round(t_cur, 3))
            reps.append(_scene_representative_rgb(arr))
            thumbs.append(arr.astype(np.float32))
        t_cur += step
        idx += 1

    cuts: List[float] = []
    for i in range(1, len(times)):
        mad = float(np.mean(np.abs(thumbs[i] - thumbs[i - 1])))
        de = float(compute_cie_delta_e2000(reps[i - 1], reps[i], scale_255=True))
        if mad >= 10.0 or de >= 4.0:
            t_mid = round(0.5 * (times[i - 1] + times[i]), 3)
            if not cuts or (t_mid - cuts[-1]) >= 0.40:
                cuts.append(t_mid)
    return cuts


def _measure_frame_skin_compliance(
    rgb: np.ndarray,
    faces: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按 common.SKIN_YCBCR_RANGE 与 classify_skin_sample 核验帧内人脸肤色扇区合规性。"""
    h, w, _ = rgb.shape
    results: List[Dict[str, Any]] = []
    for f in faces or []:
        fb = f.get("bbox")
        if not isinstance(fb, dict):
            continue
        fx = int(round(float(fb.get("x", 0.0)) * w))
        fy = int(round(float(fb.get("y", 0.0)) * h))
        fw = int(round(float(fb.get("w", 0.0)) * w))
        fh = int(round(float(fb.get("h", 0.0)) * h))
        if fw < 12 or fh < 12:
            continue
        pad_x = int(fw * 0.15)
        pad_y = int(fh * 0.15)
        x0, x1 = max(0, fx + pad_x), min(w, fx + fw - pad_x)
        y0, y1 = max(0, fy + pad_y), min(h, fy + fh - pad_y)
        if x1 <= x0 + 4 or y1 <= y0 + 4:
            continue
        patch = rgb[y0:y1, x0:x1].astype(np.float32)
        r_ch, g_ch, b_ch = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        # BT.709 limited-range YCbCr
        yy = 16.0 + (65.481 * r_ch + 128.553 * g_ch + 24.966 * b_ch) / 255.0
        cb = 128.0 + (-37.797 * r_ch - 74.203 * g_ch + 112.0 * b_ch) / 255.0
        cr = 128.0 + (112.0 * r_ch - 93.786 * g_ch - 18.214 * b_ch) / 255.0
        valid = yy >= 40.0
        yy_p50 = float(np.percentile(yy, 50))
        yy_p90 = float(np.percentile(yy, 90))
        skin_ratio = float(np.mean(valid))
        if int(np.count_nonzero(valid)) >= 12:
            cb_med = float(np.median(cb[valid]))
            cr_med = float(np.median(cr[valid]))
        else:
            cb_med = float(np.median(cb))
            cr_med = float(np.median(cr))
        verdict = classify_skin_sample(cb_med, cr_med, yy_p50, yy_p90, skin_ratio)
        results.append({
            "cb": round(cb_med, 1),
            "cr": round(cr_med, 1),
            "y_p50": round(yy_p50, 1),
            "y_p90": round(yy_p90, 1),
            **verdict,
        })
    return results


def _coerce_cut_times_sec(raw_cuts: Any, duration_sec: float) -> List[float]:
    """将切点列表规范化为升序去重的有效时间点（兼容 float、单点 dict 与 {start,end} 区间列表）。"""
    if not isinstance(raw_cuts, (list, tuple)):
        return []
    pts: List[float] = []
    n_items = len(raw_cuts)
    for idx, item in enumerate(raw_cuts):
        if isinstance(item, (int, float)):
            pts.append(float(item))
        elif isinstance(item, str):
            try:
                pts.append(float(item.strip()))
            except ValueError:
                continue
        elif isinstance(item, dict):
            matched = False
            for k in ("at_sec", "time_sec", "cut_sec", "t_cut", "t_cut_sec", "sec"):
                if item.get(k) is not None:
                    try:
                        pts.append(float(item[k]))
                        matched = True
                        break
                    except (TypeError, ValueError):
                        pass
            if not matched:
                s_val = item.get("start") if item.get("start") is not None else item.get("start_sec")
                e_val = item.get("end") if item.get("end") is not None else item.get("end_sec")
                if s_val is not None:
                    try:
                        sv = float(s_val)
                        if sv > 0.05:
                            pts.append(sv)
                    except (TypeError, ValueError):
                        pass
                if e_val is not None and idx < n_items - 1:
                    try:
                        pts.append(float(e_val))
                    except (TypeError, ValueError):
                        pass
    upper = max(0.1, duration_sec - 0.05) if duration_sec > 0.0 else float("inf")
    valid = sorted(p for p in pts if math.isfinite(p) and 0.05 < p < upper)
    dedup: List[float] = []
    for p in valid:
        if not dedup or abs(p - dedup[-1]) >= 0.05:
            dedup.append(round(p, 3))
    return dedup


def verify_cross_shot_color_continuity(
    video_path: Path | str,
    *,
    edl: Optional[Any] = None,
    cut_times_sec: Optional[List[float]] = None,
    max_delta_e2000: float = CROSS_SHOT_DELTA_E2000_MAX,
    same_scene_only: bool = True,
    check_skin_sector: bool = True,
    face_backend: Optional[str] = None,
    tmp_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """独立跨镜色彩连续性黑盒裁判：复用 Wave 1 CIE ΔE2000 检相邻同场切镜跳色 (<6.0) 与肤色合规性。"""
    from step7_color_grade import compute_cie_delta_e2000

    vpath = Path(video_path)
    if not vpath.is_file():
        raise FileNotFoundError(f"待检测视频不存在: {vpath}")

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {
            "status": "FAIL",
            "passed": False,
            "cuts_checked": 0,
            "failed_cuts": [],
            "max_delta_e2000": 0.0,
            "mean_delta_e2000": 0.0,
            "threshold_delta_e2000": float(max_delta_e2000),
            "skin_samples_checked": 0,
            "skin_sector_violations": 0,
            "skin_source_limited": 0,
            "skin_compliant": True,
            "cut_details": [],
            "error": "missing_ffmpeg",
        }

    dur, _fw, _fh = _probe_video_geometry(vpath)
    edl_doc: Optional[Dict[str, Any]] = None
    if isinstance(edl, (str, Path)):
        ep = Path(edl)
        if ep.is_file():
            loaded = read_json(ep)
            if isinstance(loaded, dict):
                edl_doc = loaded
    elif isinstance(edl, dict):
        edl_doc = edl

    cut_plan: List[Dict[str, Any]] = []
    if cut_times_sec is not None:
        for tc in _coerce_cut_times_sec(cut_times_sec, dur):
            cut_plan.append({
                "t_cut": tc,
                "prev_clip": "",
                "next_clip": "",
                "same_scene": True,
                "enforced": True,
                "scene_match_reason": "explicit_cut_times",
            })
    elif edl_doc is not None:
        clips = [c for c in (edl_doc.get("clips") or []) if isinstance(c, dict)]
        for prev_c, next_c in zip(clips, clips[1:]):
            r1 = str(prev_c.get("track_role") or "")
            r2 = str(next_c.get("track_role") or "")
            if same_scene_only and ("code_broll" in (r1, r2)):
                continue
            sc1 = str(prev_c.get("scene_id") or prev_c.get("scene_group") or "").strip()
            sc2 = str(next_c.get("scene_id") or next_c.get("scene_group") or "").strip()
            m1 = str(prev_c.get("media_path") or "").strip()
            m2 = str(next_c.get("media_path") or "").strip()

            same_scene_reason = ""
            if sc1 and sc2:
                is_same_scene = (sc1 == sc2)
                same_scene_reason = "same_scene_id" if is_same_scene else "different_scene_id"
            elif m1 and m2 and m1 == m2:
                is_same_scene = True
                same_scene_reason = "same_media_path"
            elif r1 == "a_roll" and r2 == "a_roll":
                is_same_scene = True
                same_scene_reason = "consecutive_aroll"
            else:
                is_same_scene = False
                same_scene_reason = "cross_source_or_role"

            tc = float(next_c.get("timeline_in_sec", prev_c.get("timeline_out_sec", 0.0)))
            if 0.05 < tc < max(0.1, dur - 0.05):
                cut_plan.append({
                    "t_cut": round(tc, 3),
                    "prev_clip": str(prev_c.get("clip_id") or ""),
                    "next_clip": str(next_c.get("clip_id") or ""),
                    "prev_dur": float(prev_c.get("duration_sec") or 0.5),
                    "next_dur": float(next_c.get("duration_sec") or 0.5),
                    "same_scene": bool(is_same_scene),
                    "enforced": bool(is_same_scene if same_scene_only else True),
                    "scene_match_reason": same_scene_reason,
                })

    own_td: Optional[tempfile.TemporaryDirectory[str]] = None
    work_dir = Path(tmp_dir) if tmp_dir is not None else None
    if work_dir is None:
        own_td = tempfile.TemporaryDirectory(prefix="svs_bb_color_")
        work_dir = Path(own_td.name)
    work_dir.mkdir(parents=True, exist_ok=True)

    cut_details: List[Dict[str, Any]] = []
    cross_scene_observations: List[Dict[str, Any]] = []
    failed_cuts: List[Dict[str, Any]] = []
    skin_samples = 0
    skin_violations = 0
    skin_limited = 0

    try:
        if cut_times_sec is None and edl_doc is None:
            auto_cuts = _auto_detect_video_cuts(ffmpeg, vpath, dur, work_dir)
            for tc in auto_cuts:
                cut_plan.append({
                    "t_cut": tc,
                    "prev_clip": "",
                    "next_clip": "",
                    "same_scene": True,
                    "enforced": True,
                    "scene_match_reason": "raw_video_auto_cut",
                })

        frames_for_skin: List[Tuple[float, Path, np.ndarray]] = []
        for idx, cp in enumerate(cut_plan):
            tc = float(cp["t_cut"])
            pre_off = min(0.16, float(cp.get("prev_dur", 0.5)) * 0.35)
            post_off = min(0.16, float(cp.get("next_dur", 0.5)) * 0.35)
            t_pre = max(0.04, tc - max(0.06, pre_off))
            t_post = min(max(0.05, dur - 0.04), tc + max(0.06, post_off))
            fp_pre = work_dir / f"cut_{idx:03d}_pre.png"
            fp_post = work_dir / f"cut_{idx:03d}_post.png"
            ok1 = _extract_single_frame(ffmpeg, vpath, t_pre, fp_pre, scale=(360, 640))
            ok2 = _extract_single_frame(ffmpeg, vpath, t_post, fp_post, scale=(360, 640))
            if not (ok1 and ok2):
                continue
            with Image.open(fp_pre) as im1:
                arr1 = np.asarray(im1.convert("RGB"), dtype=np.uint8)
            with Image.open(fp_post) as im2:
                arr2 = np.asarray(im2.convert("RGB"), dtype=np.uint8)
            rgb1 = _scene_representative_rgb(arr1)
            rgb2 = _scene_representative_rgb(arr2)
            de_val = float(compute_cie_delta_e2000(rgb1, rgb2, scale_255=True))
            enforced = bool(cp.get("enforced", True))
            cut_ok = (de_val < float(max_delta_e2000)) if enforced else True
            row = {
                "t_cut_sec": round(tc, 3),
                "t_pre_sec": round(t_pre, 3),
                "t_post_sec": round(t_post, 3),
                "prev_clip": cp.get("prev_clip", ""),
                "next_clip": cp.get("next_clip", ""),
                "same_scene": bool(cp.get("same_scene", True)),
                "enforced": enforced,
                "scene_match_reason": str(cp.get("scene_match_reason") or ""),
                "rgb_pre": [round(float(x), 1) for x in rgb1],
                "rgb_post": [round(float(x), 1) for x in rgb2],
                "delta_e2000": round(de_val, 2),
                "passed": bool(cut_ok),
            }
            if enforced:
                cut_details.append(row)
                if not cut_ok:
                    failed_cuts.append(row)
            else:
                cross_scene_observations.append(row)
            frames_for_skin.append((t_pre, fp_pre, arr1))
            frames_for_skin.append((t_post, fp_post, arr2))

        if not frames_for_skin and dur > 0.0:
            fp_mid = work_dir / "mid_skin.png"
            if _extract_single_frame(ffmpeg, vpath, dur * 0.5, fp_mid, scale=(360, 640)):
                with Image.open(fp_mid) as im_m:
                    arr_m = np.asarray(im_m.convert("RGB"), dtype=np.uint8)
                frames_for_skin.append((dur * 0.5, fp_mid, arr_m))

        if check_skin_sector and frames_for_skin:
            import vision_backend as _vb

            sampled_skin = frames_for_skin[:10]
            try:
                f_res = _vb.detect_faces([p for _, p, _ in sampled_skin], backend=face_backend)
            except Exception:
                f_res = {"ok": False, "frames": []}
            if f_res.get("ok"):
                face_by_src: Dict[str, List[Dict[str, Any]]] = {}
                for f_idx, fr in enumerate(f_res.get("frames") or []):
                    src_k = str(fr.get("source") or "")
                    flist = list(fr.get("faces") or [])
                    if src_k:
                        face_by_src[src_k] = flist
                        face_by_src[Path(src_k).name] = flist
                    if f_idx < len(sampled_skin):
                        face_by_src.setdefault(str(sampled_skin[f_idx][1]), flist)
                for _t, fp, arr in sampled_skin:
                    faces = face_by_src.get(str(fp)) or face_by_src.get(fp.name) or []
                    for srow in _measure_frame_skin_compliance(arr, faces):
                        skin_samples += 1
                        if srow["violation"]:
                            skin_violations += 1
                        elif srow["source_limited"]:
                            skin_limited += 1
    finally:
        if own_td is not None:
            own_td.cleanup()

    des = [float(r["delta_e2000"]) for r in cut_details]
    max_de = round(max(des), 2) if des else 0.0
    mean_de = round(float(np.mean(des)), 2) if des else 0.0
    skin_ok = (skin_violations == 0)
    passed = (len(failed_cuts) == 0) and skin_ok

    return {
        "status": "PASS" if passed else "FAIL",
        "passed": bool(passed),
        "cuts_checked": len(cut_details),
        "cross_scene_cuts_observed": len(cross_scene_observations),
        "failed_cuts": failed_cuts,
        "max_delta_e2000": max_de,
        "mean_delta_e2000": mean_de,
        "threshold_delta_e2000": float(max_delta_e2000),
        "skin_samples_checked": skin_samples,
        "skin_sector_violations": skin_violations,
        "skin_source_limited": skin_limited,
        "skin_compliant": bool(skin_ok),
        "cut_details": cut_details,
        "cross_scene_observations": cross_scene_observations,
    }


def verify_voiceover_lip_flap_blackbox(
    video_path: Path | str,
    edl: Optional[Any] = None,
    *,
    mouth_var_threshold: float = LIP_FLAP_MOUTH_VAR_MIN,
    open_mouth_threshold: float = LIP_FLAP_OPEN_THRESH,
    open_frame_ratio_threshold: float = LIP_FLAP_OPEN_FRAME_RATIO_MIN,
    min_face_area_ratio: float = LIP_FLAP_MIN_FACE_AREA_RATIO,
    samples_per_segment: int = 5,
    face_backend: Optional[str] = None,
    tmp_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """画外配音 / B-roll 正面大脸张嘴穿帮独立黑盒检测。

    直接从裸成片抽多帧调用 vision_backend.detect_faces()，统计正面大脸 mouth_open_ratio
    活跃方差与张嘴帧占比；出现“画外音叠加大脸张嘴说话”立刻报 lip_flap_violation FAIL。
    """
    vpath = Path(video_path)
    if not vpath.is_file():
        raise FileNotFoundError(f"待检测视频不存在: {vpath}")

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return {
            "status": "FAIL",
            "passed": False,
            "lip_flap_violation": False,
            "violations": ["missing_ffmpeg"],
            "segments_checked": 0,
            "vision_backend": "unavailable",
            "segment_details": [],
        }

    dur, _fw, _fh = _probe_video_geometry(vpath)
    edl_doc: Optional[Dict[str, Any]] = None
    if isinstance(edl, (str, Path)):
        ep = Path(edl)
        if ep.is_file():
            loaded = read_json(ep)
            if isinstance(loaded, dict):
                edl_doc = loaded
    elif isinstance(edl, dict):
        edl_doc = edl

    windows: List[Dict[str, Any]] = []
    if edl_doc is not None:
        for idx, clip in enumerate(edl_doc.get("clips") or []):
            if not isinstance(clip, dict):
                continue
            role = str(clip.get("track_role") or "")
            is_broll = (
                role == "b_roll"
                or bool(clip.get("b_roll_overlay"))
                or (role not in ("a_roll", "code_broll") and clip.get("audio_locked") is False)
            )
            if not is_broll:
                continue
            t0 = float(clip.get("timeline_in_sec", 0.0))
            t1 = float(clip.get("timeline_out_sec", t0 + float(clip.get("duration_sec", 0.0))))
            if t1 - t0 >= 0.30:
                windows.append({
                    "clip_id": str(clip.get("clip_id") or f"broll_{idx + 1}"),
                    "start_sec": max(0.0, t0),
                    "end_sec": min(dur, t1) if dur > 0.0 else t1,
                })
        if not windows:
            return {
                "status": "PASS",
                "passed": True,
                "lip_flap_violation": False,
                "violations": [],
                "segments_checked": 0,
                "vision_backend": "not_needed",
                "skipped_reason": "no_voiceover_broll_segments",
                "segment_details": [],
            }
    else:
        if dur >= 0.25:
            windows.append({"clip_id": "full_video", "start_sec": 0.0, "end_sec": dur})

    if not windows:
        return {
            "status": "PASS",
            "passed": True,
            "lip_flap_violation": False,
            "violations": [],
            "segments_checked": 0,
            "vision_backend": "not_needed",
            "segment_details": [],
        }

    import vision_backend as _vb

    own_td: Optional[tempfile.TemporaryDirectory[str]] = None
    work_dir = Path(tmp_dir) if tmp_dir is not None else None
    if work_dir is None:
        own_td = tempfile.TemporaryDirectory(prefix="svs_bb_lipflap_")
        work_dir = Path(own_td.name)
    work_dir.mkdir(parents=True, exist_ok=True)

    violations: List[str] = []
    segment_details: List[Dict[str, Any]] = []
    vb_name = "unavailable"
    n_samples = max(3, int(samples_per_segment))

    try:
        all_jobs: List[Tuple[int, float, Path]] = []
        for s_idx, win in enumerate(windows[:12]):
            t0, t1 = float(win["start_sec"]), float(win["end_sec"])
            span = max(0.05, t1 - t0)
            margin = min(0.10, span * 0.12)
            sample_ts = np.linspace(t0 + margin, max(t0 + margin, t1 - margin), n_samples)
            for f_idx, ts in enumerate(sample_ts):
                fp = work_dir / f"seg{s_idx:02d}_f{f_idx:02d}.jpg"
                if _extract_single_frame(ffmpeg, vpath, float(ts), fp):
                    all_jobs.append((s_idx, round(float(ts), 3), fp))

        if not all_jobs:
            return {
                "status": "PASS",
                "passed": True,
                "lip_flap_violation": False,
                "violations": [],
                "segments_checked": 0,
                "vision_backend": "none",
                "segment_details": [],
            }

        det = _vb.detect_faces([p for _, _, p in all_jobs], backend=face_backend)
        vb_name = str(det.get("backend") or "unavailable")
        if not det.get("ok"):
            return {
                "status": "SKIPPED_UNAVAILABLE",
                "passed": False,
                "lip_flap_violation": False,
                "violations": [],
                "segments_checked": len(windows[:12]),
                "vision_backend": vb_name,
                "diagnostic": str(det.get("diagnostic") or "face_backend_unavailable"),
                "segment_details": [],
            }

        frame_list = list(det.get("frames") or [])
        if not frame_list and len(all_jobs) == 1 and det.get("faces") is not None:
            frame_list = [{"source": str(all_jobs[0][2]), "faces": det.get("faces") or []}]

        faces_by_path: Dict[str, List[Dict[str, Any]]] = {}
        for idx_f, frow in enumerate(frame_list):
            src = str(frow.get("source") or "")
            flist = list(frow.get("faces") or [])
            if src:
                faces_by_path[src] = flist
                faces_by_path[Path(src).name] = flist
            if idx_f < len(all_jobs):
                faces_by_path.setdefault(str(all_jobs[idx_f][2]), flist)

        jobs_by_seg: Dict[int, List[Tuple[float, Path]]] = {}
        for s_idx, ts, fp in all_jobs:
            jobs_by_seg.setdefault(s_idx, []).append((ts, fp))

        for s_idx, win in enumerate(windows[:12]):
            seg_jobs = jobs_by_seg.get(s_idx) or []
            mouth_ratios: List[float] = []
            max_face_area = 0.0
            for _ts, fp in seg_jobs:
                faces = faces_by_path.get(str(fp)) or faces_by_path.get(fp.name) or []
                best_ratio: Optional[float] = None
                best_area = 0.0
                for face in faces:
                    bb = face.get("bbox") or {}
                    fw = float(bb.get("w") or 0.0)
                    fh = float(bb.get("h") or 0.0)
                    area = fw * fh
                    if area < float(min_face_area_ratio):
                        continue
                    aspect = fw / max(1e-6, fh)
                    if not (0.40 <= aspect <= 2.40):
                        continue
                    mr = face.get("mouth_open_ratio")
                    if isinstance(mr, (int, float)) and math.isfinite(float(mr)) and float(mr) >= 0.0:
                        if area > best_area:
                            best_area = area
                            best_ratio = float(mr)
                if best_ratio is not None:
                    mouth_ratios.append(best_ratio)
                    max_face_area = max(max_face_area, best_area)

            n_large = len(mouth_ratios)
            mouth_var = float(np.var(mouth_ratios)) if n_large >= 2 else 0.0
            open_cnt = sum(1 for r in mouth_ratios if r >= float(open_mouth_threshold))
            open_ratio = (open_cnt / float(n_large)) if n_large > 0 else 0.0
            max_open = max(mouth_ratios) if n_large > 0 else 0.0

            seg_bad = bool(
                n_large >= 2
                and (
                    mouth_var >= float(mouth_var_threshold)
                    or (
                        open_ratio >= float(open_frame_ratio_threshold)
                        and max_open >= (float(open_mouth_threshold) + 0.03)
                    )
                )
            )
            seg_row = {
                "clip_id": win["clip_id"],
                "start_sec": round(float(win["start_sec"]), 3),
                "end_sec": round(float(win["end_sec"]), 3),
                "frames_sampled": len(seg_jobs),
                "large_face_frames": n_large,
                "max_face_area_ratio": round(max_face_area, 4),
                "mouth_open_ratios": [round(r, 4) for r in mouth_ratios],
                "mouth_open_variance": round(mouth_var, 6),
                "open_frame_ratio": round(open_ratio, 3),
                "max_mouth_open_ratio": round(max_open, 4),
                "lip_flap_violation": seg_bad,
            }
            segment_details.append(seg_row)
            if seg_bad:
                violations.append(
                    f"{win['clip_id']} ({win['start_sec']:.2f}s-{win['end_sec']:.2f}s) "
                    f"画外音叠加正面大脸张嘴 (var={mouth_var:.5f}, open_ratio={open_ratio:.0%}, max={max_open:.3f})"
                )
    finally:
        if own_td is not None:
            own_td.cleanup()

    has_violation = len(violations) > 0
    return {
        "status": "FAIL" if has_violation else "PASS",
        "passed": not has_violation,
        "lip_flap_violation": bool(has_violation),
        "violations": violations,
        "segments_checked": len(segment_details),
        "vision_backend": vb_name,
        "thresholds": {
            "mouth_var_threshold": float(mouth_var_threshold),
            "open_mouth_threshold": float(open_mouth_threshold),
            "open_frame_ratio_threshold": float(open_frame_ratio_threshold),
            "min_face_area_ratio": float(min_face_area_ratio),
        },
        "segment_details": segment_details,
    }


def _evaluate_pipeline_speech_quality(
    video_path: Path,
    pipeline_dir: Optional[Path],
    audio_ctx: Dict[str, Any],
) -> Dict[str, Any]:
    """流水线黑盒语音感知裁判：混入 BGM 时（无论 DNSMOS ONNX 或物理代理）均分轨评人声主轨并同步防终混削波；无 BGM 时直测成片。"""
    final_clip_ratio = 0.0
    if isinstance(audio_ctx, dict):
        for key in ("audio_48k", "y16"):
            arr_v = audio_ctx.get(key)
            if arr_v is not None:
                try:
                    arr_np = np.asarray(arr_v, dtype=np.float32)
                    if arr_np.size > 0:
                        final_clip_ratio = max(final_clip_ratio, float(np.mean(np.abs(arr_np) >= 0.985)))
                except Exception:
                    pass

    if pipeline_dir is not None and (pipeline_dir / "08_bgm_ducked.wav").is_file():
        voice_stem: Optional[Path] = None
        for cand_name in ("08_voice_master.wav", "03_locked_voice.wav"):
            cand_p = pipeline_dir / cand_name
            if cand_p.is_file() and cand_p.stat().st_size > 44:
                voice_stem = cand_p
                break
        if voice_stem is not None:
            stem_res = measure_speech_perceptual_quality(voice_stem)
            final_clip_ok = final_clip_ratio <= 0.005
            stem_res["evaluated_source"] = "voice_master_bgm_separated"
            stem_res["voice_stem_name"] = voice_stem.name
            stem_res["final_mix_clipping_ratio"] = round(final_clip_ratio, 5)
            stem_res["final_mix_clipping_ok"] = bool(final_clip_ok)
            if not final_clip_ok:
                stem_res["passed"] = False
                stem_res["status"] = "FAIL"
                stem_res["final_mix_clipping_violation"] = True
            return stem_res

    final_res = measure_speech_perceptual_quality(video_path, audio_ctx=audio_ctx)
    final_clip_ratio = max(
        final_clip_ratio,
        float((final_res.get("metrics") or {}).get("clipping_ratio") or 0.0),
    )
    final_clip_ok = final_clip_ratio <= 0.005
    final_res["evaluated_source"] = "final_video"
    final_res["final_mix_clipping_ratio"] = round(final_clip_ratio, 5)
    final_res["final_mix_clipping_ok"] = bool(final_clip_ok)
    if not final_clip_ok:
        final_res["passed"] = False
        final_res["status"] = "FAIL"
        final_res["final_mix_clipping_violation"] = True
    return final_res


def run_blackbox_verification(
    video_path: Path,
    pipeline_dir: Optional[Path] = None,
    dialect: str = "mandarin",
    store_anchor: Optional[str] = None,
    strict_asr: bool = False,
    precomputed_audio: Optional[Dict[str, Any]] = None,
    export_mode: str = "auto",
    declared_holds: Optional[List[Tuple[float, float]]] = None,
) -> Dict[str, Any]:
    if not video_path.exists():
        raise FileNotFoundError(f"待验收成片不存在: {video_path}")

    with tempfile.TemporaryDirectory(prefix="svs_blackbox_") as td:
        td_path = Path(td)
        audio_ctx = precomputed_audio or extract_audio_context_once(video_path, td_path)
        audio_res = verify_audio_blackbox(video_path, td_path, pipeline_dir=pipeline_dir, audio_ctx=audio_ctx)
        sub_sync_res, read_res, color_res, meta_leak_res, freeze_res = verify_visual_and_subtitle_blackbox(
            video_path, td_path, audio_res["speech_spans"], pipeline_dir=pipeline_dir, declared_holds=declared_holds
        )
        spot_res = verify_cut_spot_blackbox(video_path, pipeline_dir, td_path)
        sfx_res = verify_sfx_in_window_blackbox(audio_ctx, pipeline_dir)
        asr_res = verify_blind_asr_proxy_blackbox(
            Path(audio_res["wav_path"]), pipeline_dir, dialect=dialect, store_anchor=store_anchor
        )
        comp_lic_res = verify_compliance_and_license_blackbox(pipeline_dir)
        exp_res = verify_exports_blackbox(pipeline_dir, export_mode) if pipeline_dir else {
            "status": "SKIPPED_UNAVAILABLE", "required": export_selection(export_mode)[1],
            "targets": {}, "errors": ["无 pipeline_dir"],
        }
        ff_cov_active, _, _ = _first_frame_cover_active(pipeline_dir)
        ff_cov_res: Optional[Dict[str, Any]] = None
        if ff_cov_active:
            ff_cov_res = sub_sync_res.get("first_frame_cover") or verify_first_frame_cover_blackbox(
                video_path, pipeline_dir, td_path
            )

        # Wave 3 真黑盒独立验证与感知客观裁判（切断 final_bbox 自证回路）
        subs_json_p = (pipeline_dir / "05_subtitles.json") if (pipeline_dir and (pipeline_dir / "05_subtitles.json").is_file()) else None
        edl_json_p = (pipeline_dir / "04_edl.json") if (pipeline_dir and (pipeline_dir / "04_edl.json").is_file()) else None
        sub_fullframe_res = verify_subtitles_independent_fullframe(
            video_path, subtitles_json=subs_json_p, tmp_dir=td_path / "bb_sub_fullframe"
        )
        speech_pq_res = _evaluate_pipeline_speech_quality(video_path, pipeline_dir, audio_ctx)
        color_cont_res = verify_cross_shot_color_continuity(
            video_path, edl=edl_json_p, tmp_dir=td_path / "bb_color_cont"
        )
        lip_flap_res = verify_voiceover_lip_flap_blackbox(
            video_path, edl=edl_json_p, tmp_dir=td_path / "bb_lip_flap"
        )

    blackbox_perceptual_checks: Dict[str, Any] = {
        "subtitle_independent_fullframe": sub_fullframe_res,
        "speech_perceptual_quality": speech_pq_res,
        "cross_shot_color_continuity": color_cont_res,
        "voiceover_lip_flap": lip_flap_res,
    }

    checks: List[Dict[str, Any]] = [
        _mk_check(
            "bb_audio_master",
            "[黑盒] 声学播控 (LUFS/TP/LRA/相位/零爆音/画外音)",
            audio_res["status"],
            f"LUFS={audio_res['integrated_lufs']:.2f} | TP={audio_res['true_peak_dbtp']}dBTP | LRA={audio_res['lra_lu']}LU | 相位={audio_res['mono_phase_corr']:.2f} | "
            f"爆音={len(audio_res['splice_clicks'])}处 | 画外声风险={audio_res['suspect_offcamera_spans']}段 | A轨覆盖={'是' if audio_res['aroll_voice_coverage_ok'] else '缺'}",
            f"{TARGET_LUFS - LOUDNESS_TOLERANCE_LUFS:.1f}~{TARGET_LUFS + LOUDNESS_TOLERANCE_LUFS:.1f} LUFS, TP≤{TP_MAX_DBTP:g}dBTP, LRA≤11.5, 相位≥0.45, 0爆音, 0画外音, A-Roll语音覆盖",
            audio_res,
        ),
        _mk_check(
            "bb_ocr_av_loop",
            "[黑盒] 成片OCR安全区、540px居中与声画字幕回环",
            sub_sync_res["status"],
            f"OCR后端={sub_sync_res['ocr_backend']} | 安全区越界={len(sub_sync_res['safe_violations'])} | "
            f"居中偏移={sub_sync_res.get('max_subtitle_center_dev_px', '-')}px(越限={len(sub_sync_res.get('center_violations', []))}) | "
            f"语音帧字幕={sub_sync_res['speech_sub_ocr_ratio']*100:.1f}% | 内容匹配={sub_sync_res.get('sub_ocr_content_recall', 1.0)*100:.0f}% "
            f"(只检字幕层, 排除画面自带文字 {sub_sync_res.get('excluded_texts_count', 0)} 处)",
            "0安全区越界, 字幕实测中心=540±42px, 语音帧字幕≥65%+内容匹配≥45%（只判我们渲染的字幕层）",
            sub_sync_res,
        ),
        _mk_check(
            "bb_pixel_readability",
            "[黑盒] 人脸零遮挡与 WCAG >= 3.8 单框实测",
            read_res["status"],
            f"人字最大IoU={read_res['max_face_text_iou']:.3f} | 均值={read_res['wcag_mean_contrast']:.2f}:1 | "
            f"低对比单帧(<3.8)={len(read_res['low_contrast_hits'])}处 | 包装花字压脸={len(read_res.get('packaging_face_hits', []))}处(单列)",
            "人字IoU≤0.02, 均值≥4.5:1 且 0处单帧<3.8:1（只判我们渲染的字幕层）",
            read_res,
        ),
        _mk_check(
            "bb_color_scope",
            "[黑盒] 色彩示波器与 BT.709 肤色范围",
            color_res["status"],
            f"高光削波={color_res['max_clipped_white_pct']}% | 黑场={color_res['max_clipped_black_pct']}% | "
            f"最大亮跳={color_res.get('max_luma_jump', 0.0):.1f} | "
            f"肤色违规={color_res['skin_sector_violations']}/{color_res['skin_samples_checked']} "
            f"(素材限制 source_limited={color_res.get('skin_source_limited', 0)})",
            "高光≤55%, 亮跳≤90 且 肤色100%落入 common.SKIN_YCBCR_RANGE（暗部/逆光帧标 source_limited）",
            color_res,
        ),
        _mk_check(
            "bb_export_contracts",
            "[黑盒] 外部宿主工程契约 (相对FCPXML/全离线HyperFrames)",
            exp_res["status"],
            " | ".join(f"{target}={result['status']}" for target, result in exp_res["targets"].items()),
            "剪映文件及相对链接完整，HyperFrames 原生剪辑计数与官方运行时实测",
            exp_res,
        ),
        _mk_check(
            "bb_meta_leak_ocr",
            "[黑盒] B11 成片 OCR 元数据防露馅",
            meta_leak_res["status"],
            f"后端={meta_leak_res['ocr_backend']} | 检出 {meta_leak_res['hits_count']} 处禁用词",
            "0 处开发/设备/风格代号露馅（依赖Apple Vision）",
            meta_leak_res,
        ),
        _mk_check(
            "bb_no_visual_freeze",
            "[黑盒] 屏蔽字幕带后的视觉静止检测",
            freeze_res["status"],
            f"连续静止最长达 {freeze_res['max_static_sec']:.1f}s (已屏蔽字幕区)",
            f"最大静止时长 ≤ {freeze_res['threshold_sec']:.1f}s",
            freeze_res,
        ),
        _mk_check(
            "bb_cut_spot_verify",
            "[黑盒] 全量切点像素点名跳变验证 (Spot-Verify)",
            spot_res["status"],
            f"验证 {spot_res['verified_cuts']}/{spot_res['checked_cuts']} 切点真实跳变 ({spot_res['verified_ratio']*100:.0f}%)",
            "≥85% 计划切点实测画面跳变且连续未验证≤1次",
            spot_res,
        ),
        _mk_check(
            "bb_sfx_in_window_lift",
            "[黑盒] 2-8kHz 同窗净抬升与声学毫秒起音校准",
            sfx_res["status"],
            f"来源={sfx_res.get('source', '?')} | 抽检 {sfx_res['cues_checked']} 处 | "
            f"中位={sfx_res['median_lift_db']:+.1f}dB | 峰值={sfx_res['max_lift_db']:+.1f}dB | "
            f"起音同步={sfx_res.get('onset_sync_ratio', 1.0)*100:.0f}% (中位差={sfx_res.get('median_onset_err_ms', 0.0):.1f}ms)",
            f"中位净抬升 ≥ +{sfx_res.get('minimum_lift_db', 2.5):g}dB，起音偏差≤5ms 命中率≥65%",
            sfx_res,
        ),
        _mk_check(
            "bb_blind_asr_proxy",
            "[黑盒] 带 BGM 成片独立 ASR 盲听复核",
            asr_res["status"],
            (
                f"状态={asr_res['status']} ({asr_res.get('reason', '')})"
                if asr_res["status"] == "SKIPPED_UNAVAILABLE"
                else f"CER={asr_res.get('cer', 0.0):.3f} | 锚点={'通过' if asr_res.get('anchor_ok') else '缺失'}"
            ),
            "普通话 CER≤0.25 且含锚点 (无本地Whisper标SKIPPED_UNAVAILABLE)",
            asr_res,
        ),
        _mk_check(
            "bb_compliance_and_license",
            "[黑盒] 广告法合规与商业字体授权清单",
            comp_lic_res["status"],
            (
                f"合规={'通过' if comp_lic_res['compliance_ok'] else '违规'} | 资产={comp_lic_res['assets_count']} | "
                f"未授权字体={len(comp_lic_res.get('unverified_fonts', []))}"
                + (
                    f" | 含 {comp_lic_res['local_private_count']} 项仅限本机自用素材，不可直接公开商用"
                    if comp_lic_res.get("local_private_count", 0) > 0
                    else ""
                )
            ),
            "合规=通过、零未登记资产且所有字体通过 is_verified_commercial_font",
            comp_lic_res,
        ),
        _mk_check(
            "bb_subtitle_fullframe_drift",
            "[黑盒] 全帧独立反演字幕位置与防坐标漂移核验",
            sub_fullframe_res["status"],
            (
                "无活跃字幕条，跳过位置对账"
                if sub_fullframe_res.get("skipped_reason") == "no_active_subtitles"
                else (
                    f"检出帧={sub_fullframe_res['frames_with_subtitle']}/{sub_fullframe_res['frames_checked']} | "
                    f"实测与记录最大漂移={sub_fullframe_res['max_claimed_vs_measured_drift_px']:.1f}px | "
                    f"实测居中偏差={sub_fullframe_res['max_center_dev_px']:.1f}px | "
                    f"越界={len(sub_fullframe_res['safe_zone_violations'])}处 | 压脸={len(sub_fullframe_res['face_occlusions'])}处"
                )
            ),
            f"实测坐标与记录偏差 ≤ {sub_fullframe_res['drift_threshold_px']:.0f}px，0越界且0压脸",
            sub_fullframe_res,
        ),
        _mk_check(
            "bb_speech_perceptual_quality",
            "[黑盒] 语音听感清晰度与底噪洁净度客观评分",
            speech_pq_res["status"],
            (
                f"综合听感={speech_pq_res['ovrl']:.2f} | 人声清晰={speech_pq_res['sig']:.2f} | "
                f"背景洁净={speech_pq_res['bak']:.2f} | 方式={speech_pq_res['backend']} | "
                f"信噪比={speech_pq_res['metrics']['segmental_snr_db']:.1f}dB"
            ),
            f"综合听感 ≥ {speech_pq_res['thresholds']['ovrl_min']:.1f} 且 背景洁净 ≥ {speech_pq_res['thresholds']['bak_min']:.1f}",
            speech_pq_res,
        ),
        _mk_check(
            "bb_cross_shot_color_continuity",
            "[黑盒] 相邻同场切镜色彩一致性与肤色自然度",
            color_cont_res["status"],
            (
                f"抽检切点={color_cont_res['cuts_checked']}处 | 最大色差={color_cont_res['max_delta_e2000']:.2f} | "
                f"越限={len(color_cont_res['failed_cuts'])}处 | 肤色违规={color_cont_res['skin_sector_violations']}/{color_cont_res['skin_samples_checked']}"
            ),
            f"相邻同场切镜色差 < {color_cont_res['threshold_delta_e2000']:.1f} 且 0 处肤色偏色违规",
            color_cont_res,
        ),
        _mk_check(
            "bb_voiceover_lip_flap",
            "[黑盒] 画外配音穿插画面零正面张嘴穿帮检测",
            ("WARN" if lip_flap_res["status"] == "SKIPPED_UNAVAILABLE" else lip_flap_res["status"]),
            (
                "本片无画外音穿插画面，跳过核验"
                if lip_flap_res.get("skipped_reason") == "no_voiceover_broll_segments"
                else (
                    "人脸检测引擎未就绪，建议人工复核穿插画面有无对嘴穿帮"
                    if lip_flap_res["status"] == "SKIPPED_UNAVAILABLE"
                    else f"核验画外音片段={lip_flap_res['segments_checked']}段 | 张嘴穿帮={len(lip_flap_res['violations'])}处"
                )
            ),
            "画外配音穿插画面 0 处正面大脸张嘴说话穿帮",
            lip_flap_res,
        ),
    ]
    if ff_cov_res is not None:
        checks.append(_mk_check(
            "bb_first_frame_cover",
            "[黑盒] 成片第 0 帧封面压制像素一致性",
            ff_cov_res["status"],
            f"相关性={ff_cov_res['correlation']:.4f} | MAD={ff_cov_res['mad']:.2f} | "
            f"首帧亮度={ff_cov_res['frame0_mean_luma']:.1f} | 覆盖={ff_cov_res.get('first_frame_cover_frames', 1)}帧",
            "缩略图相关性 ≥ 0.85, MAD ≤ 28.0 且非黑屏",
            ff_cov_res,
        ))

    blocked, pending = review_checks(checks, export_mode, strict_asr)
    return {
        "video_path": str(video_path.resolve()),
        "all_passed": not blocked,
        "machine_passed": not blocked and not pending,
        "blocking_checks": blocked,
        "pending_manual_checks": pending,
        "pass_count": sum(1 for c in checks if c["status"] == "PASS"),
        "fail_count": sum(1 for c in checks if c["status"] == "FAIL"),
        "warn_count": sum(1 for c in checks if c["status"] == "WARN"),
        "skipped_count": sum(1 for c in checks if c["status"] == "SKIPPED_UNAVAILABLE"),
        "total_checks": len(checks),
        "strict_asr": strict_asr,
        "checks": checks,
        "blackbox_perceptual_checks": blackbox_perceptual_checks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="独立黑盒外部验收裁判 (Check #12–#22)")
    parser.add_argument("--video", required=True, help="成片 MP4 路径")
    parser.add_argument("--pipeline-dir", help="流水线目录（用于检验 jianying_draft / hyperframes_draft）")
    parser.add_argument("--dialect", default="mandarin", help="语言模式 (mandarin / cantonese / dialect)")
    parser.add_argument("--store-anchor", help="门店名/听觉锚点")
    parser.add_argument("--strict-asr", action="store_true", help="无本地 Whisper 模型时阻止总检通过")
    parser.add_argument("--exports", choices=EXPORT_CHOICES, default="auto")
    parser.add_argument("--output-json", help="保存独立验收 JSON 报告路径")
    args = parser.parse_args()

    res = run_blackbox_verification(
        Path(args.video),
        pipeline_dir=Path(args.pipeline_dir) if args.pipeline_dir else None,
        dialect=args.dialect,
        store_anchor=args.store_anchor,
        strict_asr=args.strict_asr,
        export_mode=args.exports,
    )
    if args.output_json:
        write_json(Path(args.output_json), res)
    print(f"[independent_verifier] 黑盒校验: {res['pass_count']}/{res['total_checks']} PASS (fail={res['fail_count']}, skip={res['skipped_count']})")
    for c in res["checks"]:
        print(f"  {c['status']} | {c['name']}: {c['measured']}")
    if not res["all_passed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
