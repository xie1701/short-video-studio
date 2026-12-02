#!/usr/bin/env python3
"""
实时爆款原片拆解器（纯物理 + 结构拆解，100% 离线、零重型 ML、内置 Clean-Room 防抄袭门禁）。

核心职责
────────
输入 1–5 条本赛道近 30 天低粉高爆原片（加可选评论文件与目标新脚本），输出结构化
`benchmark_teardown.json` 与人读总结 `benchmark_teardown.md`：
1. **物理镜头切分**：全片镜数、中位/P10/P90 镜长、前 3 秒切镜次数与节奏弧线；
2. **音频节奏与声学留白**：能量包络、静音/呼吸气口分布、音乐/伴奏起落时机推测；
3. **前 3 秒三轨结构诊断**：调用 `vision_backend.run_ocr()` 读取前 3 秒画面大字，并与可选
   口播文本比对，判定属于「三轨错位互补」还是「图文复读」；
4. **每 5 秒信息增量节点分布**与**多片聚合参照包络**（`reference_envelope`）；
5. **Clean-Room 防抄袭门禁**：
   - 严禁把原片逐字台词写入输出 JSON/Markdown（仅导出抽象结构骨架与节奏统计）；
   - `check_clean_room_originality()` 执行字符/词元双粒度 n-gram（默认 5-gram）查重，
     若目标新脚本与原片字幕 5-gram 重合率 `>= 0.15`，直接标红 `clean_room_passed: False` 阻止洗稿。

用法
────
  python3 scripts/benchmark_teardown.py --videos a.mp4 b.mp4 --output-dir ./teardown
  python3 scripts/benchmark_teardown.py --videos a.mp4 b.mp4 --comments-file comments.txt \\
      --target-script my_script.txt --output-dir ./teardown
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    MEDIA_EXTS,
    ffprobe_media,
    find_bin,
    maybe_reexec_in_venv,
    media_duration_sec,
    read_json,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()


MAX_BENCHMARK_VIDEOS = 5
DEFAULT_CLEAN_ROOM_NGRAM = 5
DEFAULT_CLEAN_ROOM_MAX_OVERLAP = 0.15

_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[a-z0-9]+", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:[%％倍万亿元块天年次个平分钟秒小时]|元|折|成)?")

_COMMENT_DIMENSION_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "价格与成本": ("多少钱", "价格", "贵", "便宜", "成本", "收费", "隐形", "溢价", "报价", "划算"),
    "真假与品质": ("真假", "靠谱", "预制", "冻肉", "拼接", "添加剂", "新鲜", "原厂", "实测", "翻车", "坑", "踩雷"),
    "方法与实操": ("怎么", "教程", "步骤", "零基础", "怎么选", "怎么做", "平替", "避坑", "推荐"),
    "到店与售后": ("地址", "在哪", "怎么买", "售后", "质保", "保修", "退", "包退", "预约"),
}


def _normalize_clean_text(text: str) -> str:
    """去除所有空白与标点并小写化，用于字符级 n-gram 与重合率对比。"""
    return _PUNCT_SPACE_RE.sub("", str(text or "").lower())


def _tokenize_mixed(text: str) -> List[str]:
    """中英文混合词元化：中文按单字、英文/数字按完整词元。"""
    return _TOKEN_RE.findall(str(text or "").lower())


def _extract_char_ngrams(text: str, n: int) -> List[str]:
    clean = _normalize_clean_text(text)
    if len(clean) < n:
        return [clean] if clean else []
    return [clean[i : i + n] for i in range(len(clean) - n + 1)]


def _extract_word_ngrams(text: str, n: int) -> List[Tuple[str, ...]]:
    toks = _tokenize_mixed(text)
    if len(toks) < n:
        return [tuple(toks)] if toks else []
    return [tuple(toks[i : i + n]) for i in range(len(toks) - n + 1)]


def _longest_common_substring_len(a: str, b: str) -> int:
    if not a or not b:
        return 0
    # 限制长度防超长文本 O(N*M) 退化，同时对前 3 秒短句完全精确
    s1, s2 = a[:200], b[:200]
    prev = [0] * (len(s2) + 1)
    best = 0
    for ch1 in s1:
        cur = [0] * (len(s2) + 1)
        for j, ch2 in enumerate(s2, start=1):
            if ch1 == ch2:
                val = prev[j - 1] + 1
                cur[j] = val
                if val > best:
                    best = val
        prev = cur
    return best


def _extract_text_from_script_input(script_input: Union[str, Path, Sequence[str], Dict[str, Any], None]) -> str:
    """把脚本字符串、行列表、字典或路径统一展开为纯文本（仅在内存用于查重）。"""
    if script_input is None:
        return ""
    if isinstance(script_input, Path):
        if not script_input.is_file():
            return ""
        if script_input.suffix.lower() == ".json":
            try:
                return _extract_text_from_script_input(read_json(script_input))
            except Exception:
                return script_input.read_text(encoding="utf-8", errors="replace")
        return script_input.read_text(encoding="utf-8", errors="replace")
    if isinstance(script_input, str):
        s = script_input.strip()
        if not s:
            return ""
        if "\n" not in s and len(s) < 260 and Path(s).is_file():
            return _extract_text_from_script_input(Path(s))
        return s
    if isinstance(script_input, dict):
        parts: List[str] = []
        for k in ("sentences", "segments", "lines"):
            items = script_input.get(k)
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        txt = str(it.get("text") or it.get("show") or it.get("spoken") or "").strip()
                        if txt:
                            parts.append(txt)
                    elif isinstance(it, str) and it.strip():
                        parts.append(it.strip())
                if parts:
                    return "\n".join(parts)
        for k in ("script", "full_text", "text", "body"):
            v = script_input.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    if isinstance(script_input, (list, tuple)):
        parts = []
        for item in script_input:
            if isinstance(item, dict):
                txt = str(item.get("text") or item.get("show") or "").strip()
                if txt:
                    parts.append(txt)
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts)
    return ""


def _parse_srt_entries(srt_text: str) -> List[Dict[str, Any]]:
    """解析 SRT 字幕为带起止秒数的条目列表（仅在内存用于三轨诊断与查重）。"""
    entries: List[Dict[str, Any]] = []
    time_re = re.compile(
        r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
    )

    def _to_sec(h: str, m: str, s: str, ms: str) -> float:
        ms_pad = ms.ljust(3, "0")[:3]
        return int(h) * 3600.0 + int(m) * 60.0 + int(s) + int(ms_pad) / 1000.0

    blocks = re.split(r"\r?\n\s*\r?\n", srt_text.strip())
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        t_idx = next((i for i, ln in enumerate(lines) if time_re.search(ln)), -1)
        if t_idx < 0:
            continue
        m = time_re.search(lines[t_idx])
        if not m:
            continue
        st = _to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        en = _to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        txt = " ".join(lines[t_idx + 1 :]).strip()
        if txt:
            entries.append({"start_sec": st, "end_sec": en, "text": txt})
    return entries


def _load_video_transcript_memory_only(
    video_path: Path,
    transcript_override: Any = None,
) -> Tuple[str, str]:
    """仅在内存加载原片字幕（返回 `(full_text, opening_3s_text)`），严禁原样落盘到输出模板。"""
    if transcript_override is not None:
        if isinstance(transcript_override, dict):
            full_t = str(transcript_override.get("full_text") or "").strip()
            open_t = str(transcript_override.get("opening_text") or "").strip()
            sents = transcript_override.get("sentences") or transcript_override.get("segments")
            if isinstance(sents, list):
                if not full_t:
                    full_t = " ".join(str(s.get("text") or "").strip() for s in sents if isinstance(s, dict) and s.get("text"))
                if not open_t:
                    open_t = " ".join(
                        str(s.get("text") or "").strip()
                        for s in sents
                        if isinstance(s, dict) and float(s.get("start_sec", 0.0)) < 3.5 and s.get("text")
                    )
            if not full_t and open_t:
                full_t = open_t
            if not open_t and full_t:
                open_t = full_t[:36]
            return full_t, open_t
        if isinstance(transcript_override, str):
            ft = transcript_override.strip()
            return ft, ft[:36]

    # 查找同目录同名外挂字幕（.srt / .json / .txt）
    for ext in (".srt", ".json", ".txt"):
        sidecar = video_path.with_suffix(ext)
        if not sidecar.is_file():
            continue
        try:
            if ext == ".srt":
                ents = _parse_srt_entries(sidecar.read_text(encoding="utf-8", errors="replace"))
                if ents:
                    full_t = " ".join(e["text"] for e in ents)
                    open_t = " ".join(e["text"] for e in ents if float(e["start_sec"]) < 3.5) or ents[0]["text"]
                    return full_t, open_t
            elif ext == ".json":
                doc = read_json(sidecar)
                return _load_video_transcript_memory_only(video_path, transcript_override=doc)
            else:
                txt = sidecar.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    first_line = next((ln.strip() for ln in txt.splitlines() if ln.strip()), txt[:36])
                    return txt, first_line[:48]
        except Exception:
            continue
    return "", ""


def _decode_video_luma_frames(
    video_path: Path,
    *,
    duration_sec: float,
    sample_fps: float = 4.0,
    ffmpeg_bin: Optional[str] = None,
) -> Tuple[List[Any], float]:
    """用 FFmpeg 轻量解码视频灰度帧流（零重依赖，控制最大内存上限）。"""
    import numpy as np

    ffmpeg = ffmpeg_bin or find_bin("ffmpeg")
    if not ffmpeg or not video_path.is_file() or duration_sec <= 0.05:
        return [], sample_fps

    eff_fps = max(1.0, float(sample_fps))
    if duration_sec > 90.0:
        eff_fps = max(2.0, min(eff_fps, 360.0 / duration_sec))
    w_s, h_s = 96, 170
    frame_bytes = w_s * h_s * 3
    max_frames = max(24, int(math.ceil(min(duration_sec, 180.0) * eff_fps)) + 4)

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-t", f"{min(duration_sec, 180.0):.3f}",
        "-vf", f"fps={eff_fps:.3f},scale={w_s}:{h_s}",
        "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    grays: List[np.ndarray] = []
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return [], eff_fps
    assert proc.stdout is not None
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
    return grays, eff_fps


def _detect_cuts_scenedetect(video_path: Path, duration_sec: float) -> Optional[List[float]]:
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
            if 0.20 <= t_sec <= max(0.25, duration_sec - 0.20):
                cuts.append(round(t_sec, 3))
        return sorted(set(cuts))
    except Exception:
        return None


def analyze_video_cuts(
    video_path: Optional[Union[str, Path]] = None,
    *,
    duration_sec: Optional[float] = None,
    sample_fps: float = 4.0,
    min_shot_sec: float = 0.30,
    cut_threshold: float = 0.20,
    precomputed_frames: Optional[Sequence[Any]] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """物理镜头切分：全片镜数、中位/P10/P90 镜长、前 3 秒切镜次数与四段节奏弧线。"""
    import numpy as np

    vp = Path(video_path) if video_path is not None else None
    fps_eff = max(1.0, float(sample_fps))
    dur = float(duration_sec) if (duration_sec is not None and float(duration_sec) > 0.0) else 0.0
    grays: List[np.ndarray] = []
    backend = "numpy"
    sd_cuts: Optional[List[float]] = None

    if precomputed_frames is not None:
        for fr in precomputed_frames:
            arr = np.asarray(fr, dtype=np.float32)
            if arr.ndim == 3 and arr.shape[2] >= 3:
                grays.append(0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2])
            elif arr.ndim == 2:
                grays.append(arr)
        if dur <= 0.0 and grays:
            dur = len(grays) / fps_eff
    elif vp is not None and vp.is_file():
        if dur <= 0.0:
            try:
                dur = media_duration_sec(ffprobe_media(vp) or {})
            except Exception:
                dur = 0.0
        if dur > 0.2:
            sd_cuts = _detect_cuts_scenedetect(vp, dur)
            if sd_cuts is not None:
                backend = "scenedetect"
        if sd_cuts is None and dur > 0.1:
            grays, fps_eff = _decode_video_luma_frames(vp, duration_sec=dur, sample_fps=fps_eff, ffmpeg_bin=ffmpeg_bin)

    if dur <= 0.0 and grays:
        dur = len(grays) / fps_eff
    dur = round(max(0.0, dur), 3)

    cut_times: List[float] = []
    if sd_cuts is not None:
        cut_times = list(sd_cuts)
    elif len(grays) >= 3:
        n = len(grays)
        h_g, w_g = grays[0].shape[:2]
        bh, bw = max(1, h_g // 3), max(1, w_g // 3)

        def _g3(g_arr: np.ndarray) -> np.ndarray:
            vals = []
            for r in range(3):
                r0, r1 = r * bh, (h_g if r == 2 else min(h_g, (r + 1) * bh))
                for c in range(3):
                    c0, c1 = c * bw, (w_g if c == 2 else min(w_g, (c + 1) * bw))
                    vals.append(float(np.mean(g_arr[r0:r1, c0:c1])))
            return np.asarray(vals, dtype=np.float32)

        def _h16(g_arr: np.ndarray) -> np.ndarray:
            h_v, _ = np.histogram(g_arr, bins=16, range=(0.0, 256.0))
            return h_v.astype(np.float32) / max(1.0, float(np.sum(h_v)))

        mads = np.zeros(n, dtype=np.float64)
        gdiffs = np.zeros(n, dtype=np.float64)
        hdiffs = np.zeros(n, dtype=np.float64)
        pg = _g3(grays[0])
        ph = _h16(grays[0])
        for i in range(1, n):
            mads[i] = float(np.mean(np.abs(grays[i] - grays[i - 1]))) / 255.0
            cg = _g3(grays[i])
            gdiffs[i] = float(np.mean(np.abs(cg - pg))) / 255.0
            pg = cg
            ch = _h16(grays[i])
            hdiffs[i] = float(0.5 * np.sum(np.abs(ch - ph)))
            ph = ch

        scores = 0.50 * mads + 0.30 * gdiffs + 0.20 * hdiffs
        nz = mads[1:]
        med_m = float(np.median(nz)) if nz.size else 0.0
        mad_dev = float(np.median(np.abs(nz - med_m))) if nz.size else 0.0
        thr = max(float(cut_threshold), med_m + 4.0 * max(mad_dev, 0.015))

        cands: List[Tuple[float, float]] = []
        for i in range(1, n):
            if (mads[i] >= thr and (gdiffs[i] >= 0.13 or hdiffs[i] >= 0.26)) or (
                scores[i] >= max(float(cut_threshold) + 0.05, 0.26) and mads[i] >= 0.16
            ):
                t_c = round(i / fps_eff, 3)
                if min_shot_sec <= t_c <= max(min_shot_sec, dur - min_shot_sec):
                    cands.append((t_c, float(scores[i])))

        merged: List[Tuple[float, float]] = []
        for t_c, sc in cands:
            if merged and (t_c - merged[-1][0]) < min_shot_sec:
                if sc > merged[-1][1]:
                    merged[-1] = (t_c, sc)
            else:
                merged.append((t_c, sc))
        cut_times = [round(t_c, 3) for t_c, _ in merged]

    bounds = [0.0] + [t for t in sorted(cut_times) if 0.0 < t < dur] + ([dur] if dur > 0.0 else [])
    shot_durs = [round(max(0.0, b - a), 3) for a, b in zip(bounds, bounds[1:]) if (b - a) > 1e-4]
    if not shot_durs and dur > 0.0:
        shot_durs = [dur]

    if shot_durs:
        arr_d = np.asarray(shot_durs, dtype=np.float64)
        p10 = round(float(np.percentile(arr_d, 10)), 3)
        p50 = round(float(np.percentile(arr_d, 50)), 3)
        p90 = round(float(np.percentile(arr_d, 90)), 3)
        mean_d = round(float(np.mean(arr_d)), 3)
        min_d = round(float(np.min(arr_d)), 3)
        max_d = round(float(np.max(arr_d)), 3)
        fast_ratio = round(sum(1 for d in shot_durs if d < 1.5) / float(len(shot_durs)), 4)
    else:
        p10 = p50 = p90 = mean_d = min_d = max_d = fast_ratio = 0.0

    first_3s_cuts = [t for t in cut_times if 0.0 < t <= 3.0]
    first_3s_cut_count = len(first_3s_cuts)

    # 四段节奏弧线（0-25% / 25-50% / 50-75% / 75-100%）
    quarter_names = ("opening_q1", "setup_q2", "development_q3", "closing_q4")
    pacing_arc: List[Dict[str, Any]] = []
    if dur > 0.0:
        q_len = dur / 4.0
        for qi, qname in enumerate(quarter_names):
            q0 = qi * q_len
            q1 = dur if qi == 3 else (qi + 1) * q_len
            q_cuts = sum(1 for t in cut_times if q0 < t <= q1)
            cpm = round(q_cuts / max(q_len / 60.0, 1e-4), 1)
            pacing_arc.append({
                "phase": qname,
                "start_sec": round(q0, 2),
                "end_sec": round(q1, 2),
                "cuts": q_cuts,
                "cuts_per_min": cpm,
            })

    if len(shot_durs) <= 1:
        arc_shape = "single_take"
    elif pacing_arc and pacing_arc[0]["cuts_per_min"] >= max(20.0, pacing_arc[1]["cuts_per_min"] * 1.35 + 4.0):
        arc_shape = "front_loaded_hook"
    elif pacing_arc and pacing_arc[3]["cuts_per_min"] > pacing_arc[0]["cuts_per_min"] * 1.35 + 4.0:
        arc_shape = "accelerating"
    elif p50 <= 1.8:
        arc_shape = "steady_fast"
    else:
        arc_shape = "steady_calm"

    return {
        "backend": backend,
        "duration_sec": dur,
        "shot_count": len(shot_durs),
        "cut_count": len(cut_times),
        "cut_timestamps_sec": cut_times,
        "shot_durations_sec": shot_durs,
        "median_shot_sec": p50,
        "p10_shot_sec": p10,
        "p90_shot_sec": p90,
        "mean_shot_sec": mean_d,
        "min_shot_sec": min_d,
        "max_shot_sec": max_d,
        "fast_cut_ratio": fast_ratio,
        "first_3s_cut_count": first_3s_cut_count,
        "first_3s_shot_count": first_3s_cut_count + 1 if dur > 0 else 0,
        "pacing_arc": pacing_arc,
        "arc_shape": arc_shape,
    }


def analyze_audio_rhythm(
    video_path: Optional[Union[str, Path]] = None,
    *,
    sr: int = 16000,
    precomputed_audio: Optional[Any] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """纯 NumPy/FFmpeg 音频节奏拆解：能量包络、静音/呼吸气口分布、音乐/伴奏起落时机推测。"""
    import numpy as np

    empty = {
        "has_audio": False,
        "duration_sec": 0.0,
        "mean_rms_db": -120.0,
        "peak_rms_db": -120.0,
        "dynamic_range_db": 0.0,
        "silence_ratio": 1.0,
        "opening_dead_air_sec": 0.0,
        "breath_pause_count": 0,
        "breath_pause_median_sec": 0.0,
        "whitespace_gap_count": 0,
        "whitespace_ratio": 0.0,
        "whitespace_gaps": [],
        "pauses_per_minute": 0.0,
        "energy_envelope_1s": [],
        "bgm_profile": {
            "has_bgm_bed": False,
            "bgm_entry_sec": None,
            "bgm_drop_events": [],
            "bgm_entry_pattern": "no_bgm_bed",
        },
    }

    mono: Optional[np.ndarray] = None
    if precomputed_audio is not None:
        arr = np.asarray(precomputed_audio, dtype=np.float32)
        mono = arr.mean(axis=1) if arr.ndim == 2 else arr.reshape(-1)
    elif video_path is not None and Path(video_path).is_file():
        ffmpeg = ffmpeg_bin or find_bin("ffmpeg")
        if ffmpeg:
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(video_path),
                "-t", "180.0",
                "-vn", "-ac", "1", "-ar", str(int(sr)),
                "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
            ]
            try:
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=False)
                raw = res.stdout or b""
                aligned = (len(raw) // 2) * 2
                if res.returncode == 0 and aligned >= 320:
                    mono = np.frombuffer(raw[:aligned], dtype=np.int16).astype(np.float32) / 32768.0
            except Exception:
                mono = None

    if mono is None or mono.size < max(320, int(0.1 * sr)):
        return empty

    mono = mono.astype(np.float64)
    mono = mono - float(np.mean(mono))
    dur = round(len(mono) / float(sr), 3)
    overall_rms = float(np.sqrt(np.mean(mono * mono) + 1e-12))
    if overall_rms < 1e-5:
        return {**empty, "duration_sec": dur}

    hop20 = max(1, int(round(0.020 * sr)))
    n_h = len(mono) // hop20
    if n_h < 4:
        return {**empty, "has_audio": True, "duration_sec": dur}

    blocks = mono[: n_h * hop20].reshape(n_h, hop20)
    f_rms = np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)
    f_db = 20.0 * np.log10(np.maximum(f_rms, 1e-6))

    mean_rms_db = round(20.0 * math.log10(max(overall_rms, 1e-6)), 2)
    peak_rms_db = round(float(np.max(f_db)), 2)
    p10_db = float(np.percentile(f_db, 10))
    p95_db = float(np.percentile(f_db, 95))
    dyn_range = round(max(0.0, p95_db - p10_db), 2)

    # 自适应静音/气口门限：相对于活跃段 P75 电平下探 18 dB（夹在 -48dB..-26dB）
    active_cand = f_db[f_db > -55.0]
    p75_act = float(np.percentile(active_cand, 75)) if active_cand.size >= 4 else -24.0
    sil_thr_db = max(-48.0, min(-26.0, p75_act - 18.0))
    is_sil = f_db < sil_thr_db
    silence_ratio = round(float(np.mean(is_sil)), 4)

    # 连续静音区间拆为：呼吸气口 [0.12s, 0.60s) 与 声学留白 [>=0.60s]
    raw_gaps: List[Tuple[float, float]] = []
    in_g = False
    g_start = 0
    for idx_f, flag in enumerate(is_sil):
        if flag and not in_g:
            in_g, g_start = True, idx_f
        elif not flag and in_g:
            in_g = False
            raw_gaps.append((g_start * 0.020, idx_f * 0.020))
    if in_g:
        raw_gaps.append((g_start * 0.020, n_h * 0.020))

    opening_dead_air = 0.0
    if raw_gaps and raw_gaps[0][0] <= 0.04:
        opening_dead_air = round(raw_gaps[0][1] - raw_gaps[0][0], 3)

    breath_durs: List[float] = []
    whitespace_gaps: List[Dict[str, float]] = []
    for s0, e0 in raw_gaps:
        g_dur = e0 - s0
        if 0.12 <= g_dur < 0.60:
            breath_durs.append(g_dur)
        elif g_dur >= 0.60:
            whitespace_gaps.append({
                "start_sec": round(s0, 3),
                "end_sec": round(e0, 3),
                "duration_sec": round(g_dur, 3),
            })

    total_ws_sec = sum(g["duration_sec"] for g in whitespace_gaps)
    whitespace_ratio = round(total_ws_sec / max(dur, 0.1), 4)
    breath_med = round(float(np.median(breath_durs)), 3) if breath_durs else 0.0
    total_pauses = len(breath_durs) + len(whitespace_gaps)
    pauses_per_min = round(total_pauses / max(dur / 60.0, 1e-4), 1)

    # 1s 粒度抽象能量包络 + 0.5s 谷值底噪追踪（用于推测 BGM 起入与撤乐骤降）
    frames_per_half = 25  # 25 * 20ms = 0.5s
    n_half = max(1, n_h // frames_per_half)
    half_floors: List[float] = []
    half_means: List[float] = []
    for hi in range(n_half):
        seg_db = f_db[hi * frames_per_half : (hi + 1) * frames_per_half]
        if seg_db.size == 0:
            continue
        # 20% 分位反映连续铺底（BGM）电平，避开人声音节瞬态峰
        half_floors.append(float(np.percentile(seg_db, 20)))
        half_means.append(float(np.mean(seg_db)))

    energy_env_1s: List[Dict[str, float]] = []
    frames_per_sec = 50
    n_sec_bins = max(1, min(120, int(math.ceil(n_h / float(frames_per_sec)))))
    for si in range(n_sec_bins):
        seg_db = f_db[si * frames_per_sec : min(n_h, (si + 1) * frames_per_sec)]
        if seg_db.size == 0:
            continue
        energy_env_1s.append({
            "sec": float(si),
            "rms_db": round(float(np.mean(seg_db)), 2),
            "peak_db": round(float(np.max(seg_db)), 2),
            "floor_db": round(float(np.percentile(seg_db, 20)), 2),
        })

    # 伴奏/BGM 起落时机推测：比较 0.5s 谷值序列
    bgm_bed_thresh_db = -38.0
    has_bgm_bed = any(fl >= bgm_bed_thresh_db for fl in half_floors)
    bgm_entry_sec: Optional[float] = None
    bgm_drop_events: List[Dict[str, float]] = []

    if has_bgm_bed and half_floors:
        if half_floors[0] >= bgm_bed_thresh_db:
            bgm_entry_sec = 0.0
        else:
            for hi in range(1, len(half_floors)):
                if half_floors[hi] >= bgm_bed_thresh_db and (half_floors[hi] - half_floors[hi - 1]) >= 6.0:
                    bgm_entry_sec = round(hi * 0.5, 2)
                    break
            if bgm_entry_sec is None:
                first_hi = next((i for i, fl in enumerate(half_floors) if fl >= bgm_bed_thresh_db), 0)
                bgm_entry_sec = round(first_hi * 0.5, 2)

        # 检测撤乐/抽真空骤降（谷值突降 >= 8 dB 后再抬升或持续）
        hi = 1
        while hi < len(half_floors):
            prev_fl = half_floors[hi - 1]
            cur_fl = half_floors[hi]
            if prev_fl >= bgm_bed_thresh_db and (prev_fl - cur_fl) >= 8.0:
                d_start = hi * 0.5
                j = hi + 1
                min_fl = cur_fl
                while j < len(half_floors) and half_floors[j] < prev_fl - 5.0:
                    min_fl = min(min_fl, half_floors[j])
                    j += 1
                d_end = j * 0.5
                bgm_drop_events.append({
                    "start_sec": round(d_start, 2),
                    "end_sec": round(min(dur, d_end), 2),
                    "drop_db": round(prev_fl - min_fl, 2),
                })
                hi = j + 1
                continue
            hi += 1

    if not has_bgm_bed:
        bgm_pattern = "no_bgm_bed"
    elif bgm_entry_sec is not None and bgm_entry_sec <= 0.6:
        bgm_pattern = "immediate"
    else:
        bgm_pattern = "delayed_after_hook"

    return {
        "has_audio": True,
        "duration_sec": dur,
        "mean_rms_db": mean_rms_db,
        "peak_rms_db": peak_rms_db,
        "dynamic_range_db": dyn_range,
        "silence_ratio": silence_ratio,
        "opening_dead_air_sec": opening_dead_air,
        "breath_pause_count": len(breath_durs),
        "breath_pause_median_sec": breath_med,
        "whitespace_gap_count": len(whitespace_gaps),
        "whitespace_ratio": whitespace_ratio,
        "whitespace_gaps": whitespace_gaps[:12],
        "pauses_per_minute": pauses_per_min,
        "energy_envelope_1s": energy_env_1s,
        "bgm_profile": {
            "has_bgm_bed": has_bgm_bed,
            "bgm_entry_sec": bgm_entry_sec,
            "bgm_drop_events": bgm_drop_events[:8],
            "bgm_entry_pattern": bgm_pattern,
        },
    }


def diagnose_opening_three_track(
    video_path: Optional[Union[str, Path]] = None,
    *,
    duration_sec: float = 0.0,
    opening_spoken_text: str = "",
    first_3s_visual_cuts: int = 0,
    precomputed_ocr_texts: Optional[Sequence[str]] = None,
    skip_ocr: bool = False,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """前 3 秒三轨结构诊断：通过 `vision_backend.run_ocr()` 读前 3 秒画面大字并与口播对照。

    判定该爆款前 3 秒属于：
    - `three_track_complementary`（三轨错位互补）：画面大字与口播形成信息差，而非机械复读；
    - `text_speech_duplication`（图文复读）：画面大字高度重复口播第一句；
    - `visual_only_no_title_card`（纯画面无开场大字）；
    - `ocr_present_no_transcript`（检出开场大字，缺口播文本）。

    Clean-Room 保护：不将原片逐字台词写入返回字典，只输出抽象结构指标与重合度分值。
    """
    ocr_texts: List[str] = []
    ocr_backend = "skipped"
    ocr_available = False

    if precomputed_ocr_texts is not None:
        ocr_texts = [str(t).strip() for t in precomputed_ocr_texts if str(t).strip()]
        ocr_backend = "precomputed"
        ocr_available = True
    elif not skip_ocr and video_path is not None and Path(video_path).is_file():
        vp = Path(video_path)
        ffmpeg = ffmpeg_bin or find_bin("ffmpeg")
        if ffmpeg:
            eff_d = float(duration_sec) if duration_sec > 0.0 else 3.0
            sample_ts = sorted({
                round(min(max(0.05, eff_d - 0.08), t), 2)
                for t in (0.35, 1.35, 2.35)
                if t <= max(0.4, eff_d)
            })
            if not sample_ts:
                sample_ts = [0.1]
            with tempfile.TemporaryDirectory(prefix="svs_bt_ocr_") as td:
                td_p = Path(td)
                seen: set = set()
                for idx_t, ts in enumerate(sample_ts):
                    fp = td_p / f"open_{idx_t:02d}.jpg"
                    try:
                        subprocess.run(
                            [
                                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                                "-ss", f"{ts:.3f}", "-i", str(vp),
                                "-frames:v", "1", "-q:v", "3", str(fp),
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=20,
                            check=False,
                        )
                    except Exception:
                        continue
                    if not fp.is_file():
                        continue
                    try:
                        import vision_backend as vb

                        res_ocr = vb.run_ocr(fp)
                    except Exception:
                        res_ocr = {"ok": False, "backend": "unavailable", "texts": []}
                    if isinstance(res_ocr, dict):
                        ocr_backend = str(res_ocr.get("backend") or ocr_backend)
                        if res_ocr.get("ok"):
                            ocr_available = True
                            for tb in res_ocr.get("texts") or []:
                                txt = str((tb or {}).get("text") or "").strip()
                                if len(_normalize_clean_text(txt)) >= 2 and txt not in seen:
                                    seen.add(txt)
                                    ocr_texts.append(txt)

    ocr_joined = " ".join(ocr_texts).strip()
    ocr_clean = _normalize_clean_text(ocr_joined)
    spoken_clean = _normalize_clean_text(opening_spoken_text)

    has_opening_text = len(ocr_clean) >= 2
    has_number = bool(_NUMBER_RE.search(ocr_joined))
    spoken_avail = len(spoken_clean) >= 2

    overlap_score = 0.0
    lcs_ratio = 0.0
    bigram_jaccard = 0.0

    if has_opening_text and spoken_avail:
        g_ocr = set(_extract_char_ngrams(ocr_clean, 2))
        g_spk = set(_extract_char_ngrams(spoken_clean, 2))
        union_n = len(g_ocr | g_spk)
        bigram_jaccard = (len(g_ocr & g_spk) / float(union_n)) if union_n > 0 else 0.0

        lcs_len = _longest_common_substring_len(ocr_clean, spoken_clean)
        min_len = max(1, min(len(ocr_clean), len(spoken_clean)))
        lcs_ratio = lcs_len / float(min_len)

        c_ocr = Counter(ocr_clean)
        c_spk = Counter(spoken_clean)
        char_contain = sum((c_ocr & c_spk).values()) / float(min_len)
        overlap_score = max(bigram_jaccard, 0.70 * lcs_ratio + 0.30 * char_contain)

    if not has_opening_text:
        pattern = "visual_only_no_title_card"
        label_cn = "纯画面无开场大字"
    elif not spoken_avail:
        pattern = "ocr_present_no_transcript"
        label_cn = "含开场大字（缺口播文本待核对）"
    elif overlap_score >= 0.55 or lcs_ratio >= 0.65:
        pattern = "text_speech_duplication"
        label_cn = "图文复读"
    else:
        pattern = "three_track_complementary"
        label_cn = "三轨错位互补"

    return {
        "pattern": pattern,
        "label_cn": label_cn,
        "is_complementary": pattern == "three_track_complementary",
        "is_duplication": pattern == "text_speech_duplication",
        "has_opening_text": has_opening_text,
        "opening_text_box_count": len(ocr_texts),
        "opening_text_char_count": len(ocr_clean),
        "opening_text_has_number": has_number,
        "ocr_available": ocr_available,
        "ocr_backend": ocr_backend,
        "spoken_text_available": spoken_avail,
        "overlap_score": round(overlap_score, 4),
        "bigram_jaccard": round(bigram_jaccard, 4),
        "lcs_ratio": round(lcs_ratio, 4),
        "first_3s_visual_cuts": int(first_3s_visual_cuts),
    }


def analyze_info_increment_nodes(
    duration_sec: float,
    cuts_info: Dict[str, Any],
    audio_info: Dict[str, Any],
    three_track_info: Optional[Dict[str, Any]] = None,
    *,
    window_sec: float = 5.0,
) -> Dict[str, Any]:
    """每 5 秒信息增量节点分布分析：定位高信息密度窗口与平淡掉留存风险窗口。"""
    import numpy as np

    dur = max(0.0, float(duration_sec or 0.0))
    step = max(2.0, float(window_sec))
    if dur <= 0.1:
        return {
            "window_sec": step,
            "window_count": 0,
            "active_window_count": 0,
            "coverage_ratio": 0.0,
            "avg_events_per_5s": 0.0,
            "flat_windows": [],
            "windows": [],
        }

    cuts = [float(t) for t in (cuts_info.get("cut_timestamps_sec") or [])]
    env_1s = list(audio_info.get("energy_envelope_1s") or [])
    ws_gaps = list(audio_info.get("whitespace_gaps") or [])
    bgm_prof = audio_info.get("bgm_profile") or {}
    bgm_drops = list(bgm_prof.get("bgm_drop_events") or [])
    bgm_entry = bgm_prof.get("bgm_entry_sec")

    rms_vals = [float(x.get("rms_db", -60.0)) for x in env_1s if isinstance(x, dict)]
    med_rms = float(np.median(rms_vals)) if rms_vals else -30.0

    n_win = max(1, int(math.ceil(dur / step)))
    windows: List[Dict[str, Any]] = []
    flat_windows: List[str] = []

    for wi in range(n_win):
        w0 = round(wi * step, 2)
        w1 = round(min(dur, (wi + 1) * step), 2)
        v_cuts = sum(1 for t in cuts if w0 < t <= w1)
        a_peaks = sum(
            1
            for x in env_1s
            if isinstance(x, dict)
            and w0 <= float(x.get("sec", -1.0)) < w1
            and float(x.get("peak_db", -120.0)) >= med_rms + 4.0
        )
        bgm_events = sum(1 for d in bgm_drops if w0 <= float(d.get("start_sec", -1.0)) < w1)
        if bgm_entry is not None and w0 < float(bgm_entry) <= w1:
            bgm_events += 1
        pauses_here = sum(1 for g in ws_gaps if w0 <= float(g.get("start_sec", -1.0)) < w1)
        open_txt = 1 if (wi == 0 and bool((three_track_info or {}).get("has_opening_text"))) else 0

        total_ev = v_cuts + min(2, a_peaks) + bgm_events + pauses_here + open_txt
        if total_ev >= 3:
            density = "dense"
        elif total_ev >= 1:
            density = "active"
        else:
            density = "flat_risk"
            flat_windows.append(f"{w0:.0f}-{w1:.0f}s")

        windows.append({
            "window_index": wi + 1,
            "start_sec": w0,
            "end_sec": w1,
            "visual_cuts": v_cuts,
            "audio_peaks": a_peaks,
            "bgm_events": bgm_events,
            "pause_resets": pauses_here,
            "opening_text_node": bool(open_txt),
            "increment_events": total_ev,
            "has_info_increment": total_ev >= 1,
            "density_label": density,
        })

    active_cnt = sum(1 for w in windows if w["has_info_increment"])
    avg_ev = round(sum(w["increment_events"] for w in windows) / float(len(windows)), 2)
    return {
        "window_sec": step,
        "window_count": len(windows),
        "active_window_count": active_cnt,
        "coverage_ratio": round(active_cnt / float(len(windows)), 4),
        "avg_events_per_5s": avg_ev,
        "flat_windows": flat_windows,
        "windows": windows,
    }


def check_clean_room_originality(
    target_script: Union[str, Path, Sequence[str], Dict[str, Any], None],
    reference_texts: Sequence[Union[str, Path]],
    *,
    ngram_n: int = DEFAULT_CLEAN_ROOM_NGRAM,
    max_overlap_ratio: float = DEFAULT_CLEAN_ROOM_MAX_OVERLAP,
) -> Dict[str, Any]:
    """Clean-Room 防抄袭门禁：字符级与词元级 n-gram（默认 5-gram）查重，重合率 >= 0.15 直接标红阻断。"""
    n_gram = max(2, int(ngram_n))
    thr = float(max_overlap_ratio)

    target_txt = _extract_text_from_script_input(target_script)
    refs_clean_raw = [_extract_text_from_script_input(r) for r in (reference_texts or [])]
    refs_nonempty = [r for r in refs_clean_raw if _normalize_clean_text(r)]

    if not _normalize_clean_text(target_txt):
        return {
            "checked": False,
            "clean_room_passed": True,
            "status": "NOT_CHECKED",
            "ngram_n": n_gram,
            "threshold": thr,
            "max_overlap_ratio": 0.0,
            "char_ngram_overlap_ratio": 0.0,
            "word_ngram_overlap_ratio": 0.0,
            "combined_overlap_ratio": 0.0,
            "matched_ngram_count": 0,
            "total_target_ngrams": 0,
            "per_reference": [],
            "blocked_reason": "",
        }

    if not refs_nonempty:
        return {
            "checked": True,
            "clean_room_passed": True,
            "status": "PASS",
            "ngram_n": n_gram,
            "threshold": thr,
            "max_overlap_ratio": 0.0,
            "char_ngram_overlap_ratio": 0.0,
            "word_ngram_overlap_ratio": 0.0,
            "combined_overlap_ratio": 0.0,
            "matched_ngram_count": 0,
            "total_target_ngrams": len(_extract_char_ngrams(target_txt, n_gram)),
            "per_reference": [],
            "blocked_reason": "",
        }

    t_char_grams = _extract_char_ngrams(target_txt, n_gram)
    t_word_grams = _extract_word_ngrams(target_txt, n_gram)
    t_char_cnt = Counter(t_char_grams)
    t_word_cnt = Counter(t_word_grams)
    t_char_total = max(1, len(t_char_grams))
    t_word_total = max(1, len(t_word_grams))

    all_ref_char_set: set = set()
    all_ref_word_set: set = set()
    per_ref: List[Dict[str, Any]] = []
    max_char_ratio = 0.0
    max_word_ratio = 0.0
    max_matched_cnt = 0

    for idx_r, r_txt in enumerate(refs_nonempty):
        r_char_grams = _extract_char_ngrams(r_txt, n_gram)
        r_word_grams = _extract_word_ngrams(r_txt, n_gram)
        all_ref_char_set.update(r_char_grams)
        all_ref_word_set.update(r_word_grams)

        r_char_cnt = Counter(r_char_grams)
        r_word_cnt = Counter(r_word_grams)

        char_match = sum((t_char_cnt & r_char_cnt).values())
        word_match = sum((t_word_cnt & r_word_cnt).values())
        char_ratio = char_match / float(t_char_total)
        word_ratio = word_match / float(t_word_total)
        ref_max = max(char_ratio, word_ratio)

        if char_ratio > max_char_ratio:
            max_char_ratio = char_ratio
        if word_ratio > max_word_ratio:
            max_word_ratio = word_ratio
        if max(char_match, word_match) > max_matched_cnt:
            max_matched_cnt = max(char_match, word_match)

        per_ref.append({
            "ref_index": idx_r + 1,
            "char_overlap_ratio": round(char_ratio, 4),
            "word_overlap_ratio": round(word_ratio, 4),
            "overlap_ratio": round(ref_max, 4),
            "matched_count": int(max(char_match, word_match)),
        })

    # 跨多片并集查重：防止从多条爆款拼接洗稿绕过单片门禁
    comb_char_match = sum(1 for g in t_char_grams if g in all_ref_char_set)
    comb_word_match = sum(1 for g in t_word_grams if g in all_ref_word_set)
    combined_ratio = max(comb_char_match / float(t_char_total), comb_word_match / float(t_word_total))

    overall_max = max(max_char_ratio, max_word_ratio, combined_ratio)
    passed = bool(overall_max < thr)
    blocked_reason = (
        ""
        if passed
        else f"目标脚本与对标原片 {n_gram}-gram 重合率为 {overall_max:.1%}（阈值 < {thr:.0%}），已触发 Clean-Room 防抄袭拦截"
    )

    return {
        "checked": True,
        "clean_room_passed": passed,
        "status": "PASS" if passed else "FAIL",
        "ngram_n": n_gram,
        "threshold": thr,
        "max_overlap_ratio": round(overall_max, 4),
        "char_ngram_overlap_ratio": round(max_char_ratio, 4),
        "word_ngram_overlap_ratio": round(max_word_ratio, 4),
        "combined_overlap_ratio": round(combined_ratio, 4),
        "matched_ngram_count": int(max(max_matched_cnt, comb_char_match, comb_word_match)),
        "total_target_ngrams": int(len(t_char_grams)),
        "per_reference": per_ref,
        "blocked_reason": blocked_reason,
    }


def _analyze_comments_abstract(comments_files: Sequence[Path]) -> Dict[str, Any]:
    """仅提取评论区抽象痛点维度与追问比例，绝不夹带用户隐私标识。"""
    utterances: List[str] = []
    try:
        from raw_intel_ingest import read_source_utterances

        rows = read_source_utterances(list(comments_files))
        utterances = [str(r.get("quote") or "").strip() for r in rows if r.get("role") != "support" and str(r.get("quote") or "").strip()]
    except Exception:
        for fp in comments_files:
            if fp.is_file():
                for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    if len(s) >= 3 and not s.startswith("#"):
                        utterances.append(s)

    if not utterances:
        return {"comment_count": 0, "question_ratio": 0.0, "dimension_counts": {}, "top_focus_dimensions": []}

    dim_counts: Counter = Counter()
    q_cnt = 0
    for u in utterances:
        if any(q in u for q in ("?", "？", "吗", "怎么", "多少", "哪", "是不是", "能不能", "会不会")):
            q_cnt += 1
        for dim, kws in _COMMENT_DIMENSION_KEYWORDS.items():
            if any(k in u for k in kws):
                dim_counts[dim] += 1

    top_dims = [
        {"dimension": dim, "count": int(cnt), "share": round(cnt / float(len(utterances)), 3)}
        for dim, cnt in dim_counts.most_common(4)
    ]
    return {
        "comment_count": len(utterances),
        "question_ratio": round(q_cnt / float(len(utterances)), 4),
        "dimension_counts": {k: int(v) for k, v in dim_counts.items()},
        "top_focus_dimensions": top_dims,
    }


def teardown_single_video(
    video_path: Union[str, Path],
    *,
    sample_index: int = 1,
    sample_fps: float = 4.0,
    transcript_override: Any = None,
    precomputed_frames: Optional[Sequence[Any]] = None,
    precomputed_audio: Optional[Any] = None,
    precomputed_ocr_texts: Optional[Sequence[str]] = None,
    skip_ocr: bool = False,
    ffmpeg_bin: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """对单条爆款原片执行纯物理+结构拆解。

    返回 `(abstract_teardown_dict, reference_transcript_for_memory_only)`：
    - `abstract_teardown_dict` 严格遵循 Clean-Room，仅含抽象结构骨架与物理节奏统计，不含原片逐字台词；
    - `reference_transcript_for_memory_only` 仅留在内存供 `check_clean_room_originality` 查重使用。
    """
    vp = Path(video_path)
    dur = 0.0
    if precomputed_frames is not None:
        dur = len(precomputed_frames) / max(1.0, float(sample_fps))
    elif vp.is_file():
        try:
            dur = media_duration_sec(ffprobe_media(vp) or {})
        except Exception:
            dur = 0.0

    cuts = analyze_video_cuts(
        vp if precomputed_frames is None else None,
        duration_sec=dur if dur > 0 else None,
        sample_fps=sample_fps,
        precomputed_frames=precomputed_frames,
        ffmpeg_bin=ffmpeg_bin,
    )
    eff_dur = float(cuts.get("duration_sec") or dur)

    audio = analyze_audio_rhythm(
        vp if precomputed_audio is None else None,
        precomputed_audio=precomputed_audio,
        ffmpeg_bin=ffmpeg_bin,
    )
    if eff_dur <= 0.0 and float(audio.get("duration_sec") or 0.0) > 0.0:
        eff_dur = float(audio["duration_sec"])

    full_transcript, opening_spoken = _load_video_transcript_memory_only(vp, transcript_override=transcript_override)

    three_track = diagnose_opening_three_track(
        vp if precomputed_ocr_texts is None else None,
        duration_sec=eff_dur,
        opening_spoken_text=opening_spoken,
        first_3s_visual_cuts=int(cuts.get("first_3s_cut_count") or 0),
        precomputed_ocr_texts=precomputed_ocr_texts,
        skip_ocr=skip_ocr,
        ffmpeg_bin=ffmpeg_bin,
    )

    info_5s = analyze_info_increment_nodes(eff_dur, cuts, audio, three_track)

    teardown = {
        "sample_id": f"ref_{sample_index:02d}",
        "label": f"对标样本 #{sample_index}",
        "duration_sec": round(eff_dur, 3),
        "cuts": cuts,
        "audio_rhythm": audio,
        "opening_three_track": three_track,
        "info_increment_5s": info_5s,
    }
    return teardown, full_transcript


def build_reference_envelope(
    video_teardowns: Sequence[Dict[str, Any]],
    *,
    comment_insights: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """将 1–5 条爆款原片的物理拆解聚合为可执行的抽象参照包络（`reference_envelope`）。"""
    import numpy as np

    items = [v for v in (video_teardowns or []) if isinstance(v, dict)]
    if not items:
        return {
            "sample_count": 0,
            "duration_band_sec": {"min": 0.0, "median": 0.0, "max": 0.0},
            "first_3s_cuts": {"min": 0, "median": 0, "max": 0, "recommended_range": [1, 2]},
            "shot_duration_band_sec": {"p10_median": 0.8, "p50_median": 1.8, "p90_median": 3.5, "recommended_range": [0.8, 3.5], "fast_cut_ratio_median": 0.0},
            "acoustic_whitespace": {
                "silence_ratio_range": [0.05, 0.25],
                "breath_pause_median_sec": 0.22,
                "whitespace_gap_count_median": 1,
                "bgm_entry_pattern": "immediate",
                "suggestion_cn": "句间保持自然呼吸停顿，关键反转前可留 0.3–0.6 秒声学留白",
            },
            "opening_three_track": {
                "complementary_count": 0,
                "duplication_count": 0,
                "visual_only_count": 0,
                "dominant_pattern": "three_track_complementary",
                "recommendation_cn": "开场前 3 秒建议用画面大字给结果或数字锚点，与口播错位互补",
            },
            "info_increment_5s": {"avg_events_per_5s": 0.0, "coverage_ratio_median": 0.0, "flat_window_total": 0},
        }

    durs = [float(v.get("duration_sec") or 0.0) for v in items]
    f3_cuts = [int((v.get("cuts") or {}).get("first_3s_cut_count") or 0) for v in items]
    p10s = [float((v.get("cuts") or {}).get("p10_shot_sec") or 0.0) for v in items]
    p50s = [float((v.get("cuts") or {}).get("median_shot_sec") or 0.0) for v in items]
    p90s = [float((v.get("cuts") or {}).get("p90_shot_sec") or 0.0) for v in items]
    fast_rs = [float((v.get("cuts") or {}).get("fast_cut_ratio") or 0.0) for v in items]

    sil_rs = [float((v.get("audio_rhythm") or {}).get("silence_ratio") or 0.0) for v in items]
    breath_meds = [
        float((v.get("audio_rhythm") or {}).get("breath_pause_median_sec") or 0.0)
        for v in items
        if float((v.get("audio_rhythm") or {}).get("breath_pause_median_sec") or 0.0) > 0.0
    ]
    ws_cnts = [int((v.get("audio_rhythm") or {}).get("whitespace_gap_count") or 0) for v in items]
    bgm_pats = [
        str(((v.get("audio_rhythm") or {}).get("bgm_profile") or {}).get("bgm_entry_pattern") or "no_bgm_bed")
        for v in items
    ]
    dom_bgm = Counter(bgm_pats).most_common(1)[0][0] if bgm_pats else "no_bgm_bed"

    tt_pats = [str((v.get("opening_three_track") or {}).get("pattern") or "") for v in items]
    comp_cnt = sum(1 for p in tt_pats if p == "three_track_complementary")
    dup_cnt = sum(1 for p in tt_pats if p == "text_speech_duplication")
    vis_cnt = sum(1 for p in tt_pats if p == "visual_only_no_title_card")
    dom_tt = Counter(tt_pats).most_common(1)[0][0] if tt_pats else "three_track_complementary"

    cov_rs = [float((v.get("info_increment_5s") or {}).get("coverage_ratio") or 0.0) for v in items]
    ev_5s = [float((v.get("info_increment_5s") or {}).get("avg_events_per_5s") or 0.0) for v in items]
    flat_tot = sum(len((v.get("info_increment_5s") or {}).get("flat_windows") or []) for v in items)

    f3_lo = int(min(f3_cuts))
    f3_hi = max(f3_lo, int(max(f3_cuts)))
    f3_med = int(round(float(np.median(f3_cuts))))
    rec_f3 = [max(1, f3_lo), max(max(1, f3_lo), f3_hi)] if f3_hi > 0 else [0, 1]

    p10_med = round(float(np.median(p10s)), 2)
    p50_med = round(float(np.median(p50s)), 2)
    p90_med = round(float(np.median(p90s)), 2)
    shot_lo = round(max(0.5, p10_med), 2)
    shot_hi = round(max(shot_lo + 0.5, p90_med), 2)

    breath_rec = round(float(np.median(breath_meds)), 2) if breath_meds else 0.22
    ws_med = int(round(float(np.median(ws_cnts))))
    bgm_cn = {
        "immediate": "开场直接铺入轻配乐建立氛围，关键转折处可短促压低或撤乐制造反差",
        "delayed_after_hook": "前 3 秒先留干净人声抓注意力，抛出悬念后再进配乐推情绪",
        "no_bgm_bed": "以干净人声与现场动作声为主，不强行铺满背景音乐",
    }.get(dom_bgm, "按情绪起伏控制配乐轻重")

    if dup_cnt > comp_cnt:
        tt_rec = "样本中存在较多开场大字照抄口播的复读做法，新片建议改用「三轨错位互补」：大字放数字或反常识结果，口播讲冲突原因"
    elif comp_cnt > 0:
        tt_rec = "多数对标样本前 3 秒采用了「三轨错位互补」，新片保持大字给结果锚点、画面给动作/物证、口播讲反转原因"
    else:
        tt_rec = "开场前 3 秒建议确保画面动作变化与口播直入主题，必要时叠加 6–10 字核心结果大字形成信息差"

    env: Dict[str, Any] = {
        "sample_count": len(items),
        "duration_band_sec": {
            "min": round(min(durs), 2),
            "median": round(float(np.median(durs)), 2),
            "max": round(max(durs), 2),
        },
        "first_3s_cuts": {
            "min": f3_lo,
            "median": f3_med,
            "max": f3_hi,
            "recommended_range": rec_f3,
        },
        "shot_duration_band_sec": {
            "p10_median": p10_med,
            "p50_median": p50_med,
            "p90_median": p90_med,
            "recommended_range": [shot_lo, shot_hi],
            "fast_cut_ratio_median": round(float(np.median(fast_rs)), 4),
        },
        "acoustic_whitespace": {
            "silence_ratio_range": [round(min(sil_rs), 3), round(max(sil_rs), 3)],
            "breath_pause_median_sec": breath_rec,
            "whitespace_gap_count_median": ws_med,
            "bgm_entry_pattern": dom_bgm,
            "suggestion_cn": f"句间气口约 {breath_rec:.2f} 秒、全片保留约 {ws_med} 处呼吸留白；{bgm_cn}",
        },
        "opening_three_track": {
            "complementary_count": comp_cnt,
            "duplication_count": dup_cnt,
            "visual_only_count": vis_cnt,
            "dominant_pattern": dom_tt,
            "recommendation_cn": tt_rec,
        },
        "info_increment_5s": {
            "avg_events_per_5s": round(float(np.mean(ev_5s)), 2),
            "coverage_ratio_median": round(float(np.median(cov_rs)), 4),
            "flat_window_total": int(flat_tot),
        },
    }
    if comment_insights and comment_insights.get("comment_count", 0) > 0:
        env["comment_focus_signals"] = comment_insights
    return env


def _verify_no_verbatim_leak(payload_text: str, reference_texts: Sequence[str], min_span: int = 12) -> bool:
    """自检最终落盘的 JSON/MD 中不包含任何对标原片的连续逐字台词（>= min_span 字）。"""
    out_clean = _normalize_clean_text(payload_text)
    if not out_clean:
        return True
    for ref in reference_texts:
        r_clean = _normalize_clean_text(ref)
        if len(r_clean) < min_span:
            continue
        # 抽样滑动窗口校验无原片整句泄漏
        step = max(1, min_span // 2)
        for i in range(0, len(r_clean) - min_span + 1, step):
            chunk = r_clean[i : i + min_span]
            if chunk in out_clean:
                return False
    return True


def render_teardown_markdown(report: Dict[str, Any]) -> str:
    """生成面向创作者的大白话人读总结 `benchmark_teardown.md`（零原片逐字台词、零内部黑话）。"""
    env = report.get("reference_envelope") or {}
    videos = list(report.get("videos") or [])
    cr = report.get("clean_room") or {}

    f3 = env.get("first_3s_cuts") or {}
    f3_rng = f3.get("recommended_range") or [1, 2]
    sb = env.get("shot_duration_band_sec") or {}
    sb_rng = sb.get("recommended_range") or [0.8, 3.5]
    aw = env.get("acoustic_whitespace") or {}
    tt = env.get("opening_three_track") or {}
    i5 = env.get("info_increment_5s") or {}
    dur_b = env.get("duration_band_sec") or {}

    cr_status = str(cr.get("status") or "NOT_CHECKED")
    if cr_status == "FAIL":
        cr_line = (
            f"❌ **未通过原创门禁（已拦截）**：新脚本与对标原片连续 `{int(cr.get('ngram_n') or 5)}` 字片段重合率达 "
            f"`{float(cr.get('max_overlap_ratio') or 0.0):.1%}`（须低于 `{float(cr.get('threshold') or 0.15):.0%}`），"
            "请改用原创表达重写"
        )
    elif cr_status == "PASS":
        cr_line = f"✅ **原创度门禁通过**：新脚本与对标原片最大 5 字片段重合率 `{float(cr.get('max_overlap_ratio') or 0.0):.1%}`（严控低于 `15%`）"
    else:
        cr_line = "✅ **仅导出抽象节奏骨架**（未带入任何原片逐字台词；传入新脚本后可自动执行防撞稿查重）"

    arc_cn_map = {
        "front_loaded_hook": "前密后稳（开场快切抓人）",
        "accelerating": "逐步提速",
        "steady_fast": "全程快节奏",
        "steady_calm": "平缓叙事",
        "single_take": "单镜一镜到底",
    }

    lines = [
        "# 赛道爆款原片结构拆解报告",
        "",
        f"- **拆解样本数**：{env.get('sample_count', len(videos))} 条（时长范围 `{dur_b.get('min', 0)}s – {dur_b.get('max', 0)}s`，中位 `{dur_b.get('median', 0)}s`）",
        f"- **防洗稿门禁**：{cr_line}",
        "",
        "## 1. 聚合创作参照区间（直接用于新片编排）",
        "",
        f"- **前 3 秒镜头切换建议**：`{f3_rng[0]} – {f3_rng[1]}` 次（样本中位 `{f3.get('median', 0)}` 次）",
        f"- **单镜头时长建议带宽**：`{sb_rng[0]}s – {sb_rng[1]}s`（样本中位 `{sb.get('p50_median', 0)}s`，短镜占比 `{float(sb.get('fast_cut_ratio_median', 0.0)):.0%}`）",
        f"- **声音停顿与留白建议**：{aw.get('suggestion_cn', '保持自然呼吸停顿')}",
        f"- **开场前 3 秒画字声配合**：{tt.get('recommendation_cn', '画面大字与口播错位互补')}",
        f"- **每 5 秒信息推进节奏**：平均每 5 秒约 `{i5.get('avg_events_per_5s', 0)}` 次画面或声音变化，有效覆盖率中位 `{float(i5.get('coverage_ratio_median', 0.0)):.0%}`",
        "",
        "## 2. 逐片物理节奏与结构骨架",
        "",
        "| 样本 | 时长 | 总镜数 | 中位镜长 | 短/长镜带 | 前 3 秒切镜 | 节奏形态 | 前 3 秒配合诊断 | 5 秒推进覆盖率 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- | :---: |",
    ]

    for v in videos:
        c = v.get("cuts") or {}
        ot = v.get("opening_three_track") or {}
        n5 = v.get("info_increment_5s") or {}
        arc_label = arc_cn_map.get(str(c.get("arc_shape") or ""), "常规节奏")
        lines.append(
            f"| {v.get('label', v.get('sample_id', '-'))} | {v.get('duration_sec', 0):.1f}s | "
            f"{c.get('shot_count', 0)} 镜 | {c.get('median_shot_sec', 0):.2f}s | "
            f"{c.get('p10_shot_sec', 0):.2f}s – {c.get('p90_shot_sec', 0):.2f}s | "
            f"{c.get('first_3s_cut_count', 0)} 次 | {arc_label} | "
            f"{ot.get('label_cn', '-')} | {float(n5.get('coverage_ratio', 0.0)):.0%} |"
        )

    c_sig = env.get("comment_focus_signals")
    if isinstance(c_sig, dict) and c_sig.get("comment_count", 0) > 0:
        lines.extend([
            "",
            "## 3. 评论区观众关注重点",
            "",
            f"- 共统计有效评论 `{c_sig['comment_count']}` 条，其中提问类占比 `{float(c_sig.get('question_ratio', 0.0)):.0%}`。",
        ])
        for dim in c_sig.get("top_focus_dimensions") or []:
            lines.append(f"- **{dim['dimension']}**：提及 `{dim['count']}` 次（占 `{float(dim['share']):.0%}`）")

    lines.extend([
        "",
        "> 说明：本报告仅输出抽象镜头节奏、声音留白与结构诊断，严禁且不会抄录任何原片逐字台词。",
        "",
    ])
    return "\n".join(lines)


def _expand_video_inputs(raw_inputs: Sequence[Union[str, Path]]) -> List[Path]:
    found: List[Path] = []
    seen: set = set()
    for item in raw_inputs:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            p = Path(part).expanduser()
            if p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.suffix.lower() in MEDIA_EXTS:
                        rp = str(child.resolve())
                        if rp not in seen:
                            seen.add(rp)
                            found.append(child)
            elif p.is_file():
                rp = str(p.resolve())
                if rp not in seen:
                    seen.add(rp)
                    found.append(p)
    return found


def run_benchmark_teardown(
    video_paths: Sequence[Union[str, Path]],
    *,
    output_dir: Optional[Union[str, Path]] = None,
    comments_files: Optional[Sequence[Union[str, Path]]] = None,
    target_script: Union[str, Path, Sequence[str], Dict[str, Any], None] = None,
    transcripts_map: Optional[Dict[str, Any]] = None,
    sample_fps: float = 4.0,
    max_ngram_overlap: float = DEFAULT_CLEAN_ROOM_MAX_OVERLAP,
    skip_ocr: bool = False,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """执行 1–5 条爆款原片拆解、多片聚合包络与 Clean-Room 防抄袭门禁，并落盘 JSON + MD。"""
    resolved_videos = _expand_video_inputs(video_paths)
    if not resolved_videos:
        raise ValueError("未找到可用的对标视频文件（请传入 1–5 条视频路径或包含视频的目录）")

    capped = len(resolved_videos) > MAX_BENCHMARK_VIDEOS
    active_videos = resolved_videos[:MAX_BENCHMARK_VIDEOS]
    t_map = transcripts_map or {}

    teardowns: List[Dict[str, Any]] = []
    ref_transcripts_mem: List[str] = []

    for idx, vp in enumerate(active_videos, start=1):
        ov = t_map.get(vp.name) or t_map.get(vp.stem) or t_map.get(str(vp)) or t_map.get(f"ref_{idx:02d}")
        td_item, ref_txt = teardown_single_video(
            vp,
            sample_index=idx,
            sample_fps=sample_fps,
            transcript_override=ov,
            skip_ocr=skip_ocr,
            ffmpeg_bin=ffmpeg_bin,
        )
        teardowns.append(td_item)
        if ref_txt:
            ref_transcripts_mem.append(ref_txt)

    c_paths = [Path(p).expanduser() for p in (comments_files or []) if str(p).strip()]
    comment_insights = _analyze_comments_abstract(c_paths) if c_paths else None
    envelope = build_reference_envelope(teardowns, comment_insights=comment_insights)

    clean_room = check_clean_room_originality(
        target_script,
        ref_transcripts_mem,
        ngram_n=DEFAULT_CLEAN_ROOM_NGRAM,
        max_overlap_ratio=max_ngram_overlap,
    )

    report: Dict[str, Any] = {
        "step": "benchmark_teardown",
        "schema_version": "1.0",
        "sample_count": len(teardowns),
        "capped_to_max_5": capped,
        "videos": teardowns,
        "reference_envelope": envelope,
        "clean_room": clean_room,
        "clean_room_policy": {
            "verbatim_lines_exported": False,
            "ngram_n": DEFAULT_CLEAN_ROOM_NGRAM,
            "max_overlap_ratio": max_ngram_overlap,
            "verbatim_leak_check_passed": True,
        },
    }

    md_text = render_teardown_markdown(report)
    json_preview = json.dumps(report, ensure_ascii=False)
    no_leak = _verify_no_verbatim_leak(json_preview + "\n" + md_text, ref_transcripts_mem)
    report["clean_room_policy"]["verbatim_leak_check_passed"] = no_leak

    if output_dir is not None:
        out_p = Path(output_dir).expanduser()
        out_p.mkdir(parents=True, exist_ok=True)
        json_p = out_p / "benchmark_teardown.json"
        md_p = out_p / "benchmark_teardown.md"
        write_json(json_p, report)
        md_p.write_text(md_text, encoding="utf-8")
        report["output_json"] = str(json_p.resolve())
        report["output_md"] = str(md_p.resolve())

    return report


def _load_transcripts_json(path_str: str) -> Dict[str, Any]:
    if not path_str:
        return {}
    p = Path(path_str).expanduser()
    if not p.is_file():
        return {}
    doc = read_json(p)
    if isinstance(doc, dict):
        return doc
    if isinstance(doc, list):
        return {f"ref_{i + 1:02d}": item for i, item in enumerate(doc)}
    return {}


def main() -> None:
    ap = argparse.ArgumentParser(description="实时爆款原片物理与结构拆解器（内置 Clean-Room 防洗稿门禁）")
    ap.add_argument("--videos", nargs="+", required=True, help="1–5 条对标爆款原片路径（或包含视频的目录）")
    ap.add_argument("--comments-file", nargs="*", default=[], help="可选：评论区文本/CSV/JSON 文件（仅提炼抽象关注维度）")
    ap.add_argument("--target-script", default="", help="可选：待校验原创度的新脚本文件（txt/md/json）")
    ap.add_argument("--transcripts-json", default="", help="可选：原片字幕映射 JSON（仅内存用于三轨诊断与防洗稿查重）")
    ap.add_argument("--output-dir", required=True, help="输出目录（写入 benchmark_teardown.json 与 benchmark_teardown.md）")
    ap.add_argument("--sample-fps", type=float, default=4.0, help="物理切镜采样帧率（默认 4.0）")
    ap.add_argument("--max-ngram-overlap", type=float, default=DEFAULT_CLEAN_ROOM_MAX_OVERLAP, help="Clean-Room 5-gram 最大允许重合率（默认 0.15）")
    ap.add_argument("--skip-ocr", action="store_true", help="跳过前 3 秒画面文字识别")
    args = ap.parse_args()

    t_map = _load_transcripts_json(args.transcripts_json)
    target_p = Path(args.target_script).expanduser() if args.target_script else None

    rep = run_benchmark_teardown(
        args.videos,
        output_dir=Path(args.output_dir),
        comments_files=args.comments_file,
        target_script=target_p,
        transcripts_map=t_map,
        sample_fps=args.sample_fps,
        max_ngram_overlap=args.max_ngram_overlap,
        skip_ocr=args.skip_ocr,
    )
    print(f"[benchmark-teardown] 已拆解 {rep['sample_count']} 条原片 -> {rep.get('output_json')}")
    print(f"[benchmark-teardown] 人读总结 -> {rep.get('output_md')}")
    cr = rep.get("clean_room") or {}
    if cr.get("checked"):
        print(
            f"[benchmark-teardown] Clean-Room 原创度门禁：{cr['status']} "
            f"(5-gram 重合率={float(cr.get('max_overlap_ratio') or 0.0):.1%}, 门限<{float(cr.get('threshold') or 0.15):.0%})"
        )
        if not cr.get("clean_room_passed"):
            print(f"[benchmark-teardown] [BLOCKED] {cr.get('blocked_reason')}", file=sys.stderr)
            raise SystemExit(2)


if __name__ == "__main__":
    main()
