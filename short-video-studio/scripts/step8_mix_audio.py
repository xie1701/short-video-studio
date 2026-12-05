#!/usr/bin/env python3
"""
[Step 8: 广播级人声母带链 + dB域双频段闪避 + 三端同源分轨 + 一次校准 EBU R128 混音]
1. 从 01_manifest 未剪静音原声测真实静音谷值（TTS 跳过降噪），杜绝紧凑干声误触发 afftdn 水声。
2. dB 对数域平滑 + 相对人声门限的 4 阶 Butterworth (250–4000Hz) 双频段闪避；缺 scipy 时如实记 False。
3. 一次校准增益始终基于未限幅原混源 pre_mix 重算，彻底杜绝多代串联限幅与 TP 空转。
4. 同步产出 08_voice_master.wav、08_bgm_ducked.wav (供剪映/HyperFrames 同源听感) 及轻量 08_sfx_audit_window.json (供 tidy 后 #20 二次质检)。
输出：08_mixed_master.wav, 08_stem_nosfx.wav, 08_voice_master.wav, 08_bgm_ducked.wav, 08_mix_metrics.json, 08_sfx_audit_window.json
"""

from __future__ import annotations

import argparse
import importlib.util
import math
import sys
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    TARGET_LUFS,
    TP_MAX_DBTP,
    compute_sfx_band_windows,
    find_bin,
    load_style_applied,
    maybe_reexec_in_venv,
    measure_lufs_ebur128,
    read_json,
    run_cmd,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np
from neural_speech_enhance import (
    DEFAULT_WET_DRY,
    analyze_speech_degradation,
    enhance_speech_wav,
)
from step3_lock_audio import SR, _load_creative_mode, load_stereo_wav_np, save_stereo_wav_np


LIMITER_LIMIT = 0.65  # 母带/分轨统一峰值上限（-3.74 dBFS）：留足余量抑制过采样真峰与 AAC MDCT 重建过冲
# AAC 封装代真峰抬升实测 1.0~1.1dB（2026-11-24：wav -1.6dBTP → 成片 -0.6dBTP），母带按扣掉余量的目标卡
AAC_TP_HEADROOM_DB = 1.2
_MASTER_TP_TARGET = TP_MAX_DBTP  # 真正的封口在 render 封装那次（AAC 首编时挂 alimiter），母带这里只按交付目标卡


def suppress_offmic_edge_bleed(
    voice_arr: np.ndarray,
    audio_events: Dict[str, Any],
    sr: int = SR,
) -> tuple:
    """
    抑制句首/句尾及短停顿间隙中的低响度画外杂声（如导演/摄影师轻声提示「走」「好」等）。
    判据：独立语音岛时长 <= 0.32s、峰值比本句/邻句主讲中位低 >= 10 dB、且与强主讲区被 >=40ms 谷底隔开。
    使用 15ms 余弦平滑斜坡衰减 42dB，零咔哒爆音且不伤及正常主讲。
    """
    if voice_arr.size == 0 or not isinstance(audio_events, dict):
        return voice_arr, []
    sentences = [s for s in (audio_events.get("sentences") or []) if isinstance(s, dict)]
    if not sentences:
        return voice_arr, []

    arr = voice_arr.astype(np.float32, copy=True)
    mono = arr.mean(axis=1)
    n_samples = len(mono)
    hop = max(1, int(0.010 * sr))
    win = max(hop, int(0.025 * sr))
    sq = np.convolve(mono * mono, np.ones(win, dtype=np.float32) / float(win), mode="same")
    n_frames = n_samples // hop
    if n_frames < 8:
        return arr, []
    frame_db = (10.0 * np.log10(np.maximum(sq[: n_frames * hop].reshape(n_frames, hop).mean(axis=1), 1e-12))).astype(np.float64)

    # 每句的主讲正文参考电平
    sent_refs: List[tuple] = []
    for s in sentences:
        st = max(0.0, float(s.get("start_sec") or 0.0))
        en = max(st, float(s.get("end_sec") or st))
        f0 = max(0, int(round(st / 0.010)))
        f1 = min(n_frames, int(round(en / 0.010)))
        if f1 - f0 < 10:
            sent_refs.append((st, en, -99.0))
            continue
        seg = frame_db[f0:f1]
        act = seg[seg > -38.0]
        ref_db = float(np.median(act)) if len(act) >= 5 else -99.0
        sent_refs.append((st, en, ref_db))

    suppress_spans: List[tuple] = []
    hits: List[Dict[str, Any]] = []

    def _scan_window_islands(w0_sec: float, w1_sec: float, ref_db: float, ctx_start_f: int, ctx_end_f: int, kind: str) -> None:
        if ref_db <= -38.0:
            return
        i0 = max(0, int(round(w0_sec / 0.010)))
        i1 = min(n_frames, int(round(w1_sec / 0.010)))
        if i1 - i0 < 2:
            return
        active_thresh = max(-47.0, ref_db - 24.0)
        valley_thresh = min(-41.0, ref_db - 17.0)
        main_thresh = ref_db - 6.5

        idx = i0
        while idx < i1:
            if frame_db[idx] <= active_thresh:
                idx += 1
                continue
            j = idx
            while j < i1 and frame_db[j] > active_thresh:
                j += 1
            dur_s = (j - idx) * 0.010
            peak_db = float(np.max(frame_db[idx:j]))
            # 确认不是主讲自身轻起手连音：若紧邻两侧存在强主讲帧，则之间必须有 >= 40ms 静音谷底隔离
            if dur_s <= 0.34 and (-46.5 < peak_db <= ref_db - 10.0):
                isolated = True
                # 检查右侧向主讲的连接处是否有 >= 4 帧(40ms)低谷
                right_main = next((k for k in range(j, min(ctx_end_f, j + 35)) if frame_db[k] >= main_thresh), None)
                if right_main is not None:
                    gap_val = frame_db[j:right_main]
                    if len(gap_val) < 4 or int(np.count_nonzero(gap_val <= valley_thresh)) < 4:
                        isolated = False
                # 检查左侧向主讲的连接处是否有 >= 4 帧低谷
                left_main = next((k for k in range(idx - 1, max(ctx_start_f - 1, idx - 36), -1) if frame_db[k] >= main_thresh), None)
                if left_main is not None:
                    gap_val = frame_db[left_main + 1:idx]
                    if len(gap_val) < 4 or int(np.count_nonzero(gap_val <= valley_thresh)) < 4:
                        isolated = False
                if isolated:
                    s_t = round(idx * 0.010, 3)
                    e_t = round(j * 0.010, 3)
                    suppress_spans.append((s_t, e_t))
                    hits.append({
                        "start_sec": s_t,
                        "end_sec": e_t,
                        "peak_db": round(peak_db, 1),
                        "ref_speech_db": round(ref_db, 1),
                        "drop_below_speech_db": round(ref_db - peak_db, 1),
                        "kind": kind,
                    })
            idx = j

    for idx_s, (st, en, ref_db) in enumerate(sent_refs):
        if ref_db <= -38.0:
            continue
        f_ctx0 = max(0, int(round((st - 0.12) / 0.010)))
        f_ctx1 = min(n_frames, int(round((en + 0.12) / 0.010)))
        # 1) 句首与句尾边缘 0.42s 内的孤立轻声画外杂音
        _scan_window_islands(max(0.0, st - 0.08), min(en, st + 0.42), ref_db, f_ctx0, f_ctx1, "sentence_head_bleed")
        _scan_window_islands(max(st, en - 0.42), en + 0.08, ref_db, f_ctx0, f_ctx1, "sentence_tail_bleed")
        # 2) 相邻句间短停顿空隙内的孤立画外词
        if idx_s > 0:
            prev_st, prev_en, prev_ref = sent_refs[idx_s - 1]
            gap = st - prev_en
            if 0.05 <= gap <= 0.70:
                use_ref = max(ref_db, prev_ref)
                _scan_window_islands(
                    prev_en - 0.03,
                    st + 0.03,
                    use_ref,
                    max(0, int(round(prev_st / 0.010))),
                    f_ctx1,
                    "inter_sentence_bleed",
                )

    # 去重合并时间窗并平滑压低 -42 dB（零硬截断爆音）
    merged: List[List[float]] = []
    for s0, e0 in sorted(suppress_spans):
        if merged and s0 <= merged[-1][1] + 0.03:
            merged[-1][1] = max(merged[-1][1], e0)
        else:
            merged.append([s0, e0])

    fade_n = max(1, int(0.015 * sr))
    floor_gain = 0.008  # -42 dB
    for s0, e0 in merged:
        a = max(0, int(round((s0 - 0.025) * sr)))
        b = min(n_samples, int(round((e0 + 0.025) * sr)))
        if b - a < fade_n * 2 + 4:
            continue
        env_g = np.full(b - a, floor_gain, dtype=np.float32)
        t_fade = np.linspace(0.0, math.pi, fade_n, dtype=np.float32)
        fade_down = floor_gain + (1.0 - floor_gain) * 0.5 * (1.0 + np.cos(t_fade))
        fade_up = floor_gain + (1.0 - floor_gain) * 0.5 * (1.0 - np.cos(t_fade))
        env_g[:fade_n] = fade_down
        env_g[-fade_n:] = fade_up
        arr[a:b] *= env_g[:, None]

    # 去重 hits
    uniq_hits: List[Dict[str, Any]] = []
    seen_t: set = set()
    for h in sorted(hits, key=lambda x: x["start_sec"]):
        k = round(h["start_sec"], 2)
        if any(abs(k - sk) <= 0.05 for sk in seen_t):
            continue
        seen_t.add(k)
        uniq_hits.append(h)
    return arr, uniq_hits


def _normalize_bgm_ref_level(
    bgm_arr: np.ndarray,
    target_rms_db: float = -14.5,
    floor_trigger_db: float = -16.0,
    ceiling_trigger_db: float = -12.5,
) -> tuple:
    """将偏安静的 BGM 抬升至参考电平，并将过响 BGM（>-12.5dB）压回 -14.5dB 保护人声可懂度。"""
    if bgm_arr.size == 0:
        return bgm_arr, 0.0
    nz = np.abs(bgm_arr) > 0.002
    if int(np.count_nonzero(nz)) < 400:
        return bgm_arr, 0.0
    act_rms = float(np.sqrt(np.mean(bgm_arr[nz].astype(np.float64) ** 2)))
    act_rms_db = 20.0 * math.log10(max(1e-6, act_rms))
    if act_rms_db <= -42.0 or (floor_trigger_db <= act_rms_db <= ceiling_trigger_db):
        return bgm_arr, 0.0
    if act_rms_db > ceiling_trigger_db:
        gain_db = max(-18.0, target_rms_db - act_rms_db)
        if abs(gain_db) < 0.25:
            return bgm_arr, 0.0
        attenuated = (bgm_arr.astype(np.float32) * float(10.0 ** (gain_db / 20.0))).astype(np.float32)
        return attenuated, round(gain_db, 2)
    gain_db = min(14.0, max(0.0, target_rms_db - act_rms_db))
    if gain_db < 0.25:
        return bgm_arr, 0.0
    boosted = bgm_arr.astype(np.float32) * float(10.0 ** (gain_db / 20.0))
    ceil_lin, knee = 0.891, 0.65  # -1.0 dBFS 软饱和峰限幅，防止瞬态鼓点削波
    abs_x = np.abs(boosted)
    over = abs_x > knee
    if np.any(over):
        span = max(1e-5, ceil_lin - knee)
        soft = np.sign(boosted) * (knee + span * np.tanh((abs_x - knee) / span))
        normed = np.where(over, soft, boosted).astype(np.float32)
    else:
        normed = boosted.astype(np.float32)
    return normed, round(gain_db, 2)


def _estimate_raw_noise_floor_db(pipeline_dir: Path, fallback_voice: np.ndarray) -> float:
    """
    优先从 01_manifest 原始长音轨测未裁切环境谷值底噪（p8），防止在已去静音的 03_locked_voice 上测到轻声词尾。
    """
    man_p = pipeline_dir / "01_manifest.json"
    sample_arr = fallback_voice
    if man_p.exists():
        try:
            man = read_json(man_p)
            ar_wav = next((it.get("normalized_wav") for it in man.get("items", []) if it.get("role") == "a_roll" and it.get("normalized_wav")), None)
            if ar_wav and Path(ar_wav).is_file():
                sample_arr, _ = load_stereo_wav_np(Path(ar_wav))
        except Exception:
            pass

    hop = int(0.02 * SR)
    usable_len = (len(sample_arr) // hop) * hop
    if usable_len < hop:
        return -70.0
    n_hops = usable_len // hop
    mono = sample_arr[:usable_len].mean(axis=1).reshape(n_hops, hop)
    rms = np.sqrt(np.mean(mono ** 2, axis=1) + 1e-12)
    nonzero = rms[rms > 2e-6]
    if len(nonzero) == 0:
        return -70.0
    p8 = float(np.percentile(nonzero, 8))
    return 20.0 * math.log10(max(1e-6, p8))


def split_bgm_dual_band(bgm_arr: np.ndarray, sr: int = SR) -> tuple[np.ndarray, np.ndarray, bool]:
    """零相位拆分 BGM 为中频冲突带 (250Hz-4kHz) 与外围低/高频带，并如实返回是否生效。"""
    if len(bgm_arr) <= 128 or importlib.util.find_spec("scipy") is None:
        return bgm_arr.copy(), np.zeros_like(bgm_arr), False
    try:
        from scipy.signal import butter, sosfiltfilt
        sos = butter(4, [250.0, 4000.0], btype="bandpass", fs=sr, output="sos")
        bgm_mid = sosfiltfilt(sos, bgm_arr, axis=0).astype(np.float32)
        bgm_outer = (bgm_arr - bgm_mid).astype(np.float32)
        return bgm_mid, bgm_outer, True
    except Exception:
        return bgm_arr.copy(), np.zeros_like(bgm_arr), False


def compute_mono_phase_correlation(audio: np.ndarray) -> float:
    if len(audio) < 10:
        return 1.0
    l_ch = audio[:, 0].astype(np.float64)
    r_ch = audio[:, 1].astype(np.float64)
    denom = float(np.linalg.norm(l_ch) * np.linalg.norm(r_ch))
    if denom < 1e-10:
        return 1.0
    return round(float(np.dot(l_ch, r_ch) / denom), 4)


def apply_music_cues_envelope(
    bgm: np.ndarray, music_cues: List[Dict[str, Any]], sr: int = SR, *, return_metrics: bool = False,
) -> np.ndarray | tuple[np.ndarray, Dict[str, Any]]:
    """Apply sample-accurate raised-cosine ramps (supporting asymmetric fade_in_ms/fade_out_ms) around each cue window."""
    length = len(bgm)
    attenuation = np.zeros(length, dtype=np.float32)
    swell = np.zeros(length, dtype=np.float32)
    applied = []
    for cue in music_cues:
        if not isinstance(cue, dict):
            continue
        kind = cue.get("type")
        if kind not in ("delay_entry", "silence_drop", "section_swell"):
            continue
        default_depth = {"delay_entry": -36.0, "silence_drop": -26.0, "section_swell": 2.5}[kind]
        default_fade = 120.0 if kind == "delay_entry" else 65.0
        has_asym = ("fade_in_ms" in cue) or ("fade_out_ms" in cue)
        try:
            start, end = float(cue["start_sec"]), float(cue["end_sec"])
            depth = float(cue.get("depth_db", default_depth))
            fade_ms = float(cue.get("fade_ms", default_fade))
            fade_in_ms = float(cue.get("fade_in_ms", fade_ms))
            fade_out_ms = float(cue.get("fade_out_ms", fade_ms))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (start, end, depth, fade_ms, fade_in_ms, fade_out_ms)):
            continue
        if kind == "silence_drop":
            # 放宽深度上界至 -12dB 以支持 editorial 反转 -14~-18dB 抽真空骤降，同时兼容旧 -18~-60dB 深度
            depth = max(-60.0, min(-12.0, depth))
            if has_asym:
                fade_in_ms = max(40.0, min(120.0, fade_in_ms))
                fade_out_ms = max(50.0, min(220.0, fade_out_ms))
                fade_ms = fade_in_ms
            else:
                fade_ms = max(50.0, min(80.0, fade_ms))
                fade_in_ms = fade_ms
                fade_out_ms = fade_ms
        elif kind == "delay_entry":
            depth = max(-60.0, min(-36.0, depth))
            fade_in_ms = max(50.0, min(300.0, fade_in_ms))
            fade_out_ms = max(50.0, min(300.0, fade_out_ms))
            fade_ms = fade_in_ms
        else:
            depth = max(2.0, min(3.0, depth))
            fade_in_ms = max(120.0, min(450.0, fade_in_ms))
            fade_out_ms = max(120.0, min(450.0, fade_out_ms))
            fade_ms = fade_in_ms

        if not 0 <= start < end or start >= length / sr:
            continue
        start_index = round(start * sr)
        end_index = round(min(end, length / sr) * sr)
        if end_index <= start_index:
            continue
        fade_in_n = max(1, round(fade_in_ms * sr / 1000.0))
        fade_out_n = max(1, round(fade_out_ms * sr / 1000.0))
        window_start, window_end = max(0, start_index - fade_in_n), min(length, end_index + fade_out_n)
        if not np.any(np.abs(bgm[window_start:window_end]) > 1e-6):
            continue
        samples = np.arange(window_start, window_end, dtype=np.int64)
        phase = np.ones(len(samples), dtype=np.float64)
        left_mask = samples < start_index
        if np.any(left_mask):
            phase[left_mask] = 1.0 - np.clip((start_index - samples[left_mask]) / float(fade_in_n), 0.0, 1.0)
        right_mask = samples > end_index
        if np.any(right_mask):
            phase[right_mask] = 1.0 - np.clip((samples[right_mask] - end_index) / float(fade_out_n), 0.0, 1.0)
        delta = ((0.5 - 0.5 * np.cos(np.pi * phase)) * depth).astype(np.float32)
        curve = attenuation if depth < 0.0 else swell
        combine = np.minimum if depth < 0.0 else np.maximum
        combine(curve[window_start:window_end], delta, out=curve[window_start:window_end])
        entry: Dict[str, Any] = {
            "type": kind,
            "start_sec": start_index / sr,
            "end_sec": end_index / sr,
            "depth_db": depth,
            "fade_ms": fade_ms,
            "fade_in_ms": fade_in_ms,
            "fade_out_ms": fade_out_ms,
        }
        if cue.get("source"):
            entry["source"] = str(cue["source"])
        applied.append(entry)

    # Attenuation smoothly overrides any swell beneath it, preserving the full drop in the plateau.
    gain_db = attenuation + swell * np.maximum(0.0, 1.0 + attenuation / 18.0)
    gain = np.power(10.0, gain_db / 20.0)
    if bgm.ndim > 1:
        gain = gain.reshape((length,) + (1,) * (bgm.ndim - 1))
    out = bgm * gain
    if return_metrics:
        return out, {
            "applied_count": len(applied),
            "min_gain_db": round(min(0.0, float(np.min(gain_db))) if length else 0.0, 2),
            "applied_cues": applied,
        }
    return out


def _planned_music_cues(
    pipeline_dir: Path, style_id: Optional[str], packaging: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """全 24 套风格统一读取 kinetic_stage 或 03b_director_plan.json 的 music_cues（解除 style_02 硬锁）。"""
    effective_style = str(style_id or packaging.get("style_id") or "").strip() or None
    stage = packaging.get("kinetic_stage") or {}
    if isinstance(stage, dict) and isinstance(stage.get("music_cues"), list) and (
        stage.get("director_source") or len(stage["music_cues"]) > 0
    ):
        return list(stage["music_cues"])

    try:
        plan = read_json(pipeline_dir / "03b_director_plan.json")
    except (OSError, ValueError):
        return []
    if not isinstance(plan, dict):
        return []
    plan_style = str(plan.get("style_id") or "").strip() or None
    if plan_style and effective_style and plan_style != effective_style:
        return []
    cues = plan.get("music_cues")
    return list(cues) if isinstance(cues, list) else []


def _derive_editorial_twist_music_cues(
    audio_events: Dict[str, Any],
    existing_cues: List[Dict[str, Any]],
    total_dur: float,
) -> List[Dict[str, Any]]:
    """
    editorial 模式下，自动读取 03_audio_events.json 中携带 music_silence_drop_hint
    或 beat_hold_sec >= 0.35 的反转事件，合成反转前短促 BGM 抽真空骤降
    （-16dB，60ms 平滑下潜与 120ms 平滑抬回）。
    """
    if not isinstance(audio_events, dict) or total_dur <= 0.5:
        return []

    existing_drop_starts: List[float] = []
    for c in existing_cues or []:
        if isinstance(c, dict) and c.get("type") == "silence_drop":
            try:
                existing_drop_starts.append(float(c["start_sec"]))
            except (KeyError, TypeError, ValueError):
                pass

    candidates: List[tuple[float, float]] = []
    for ev in audio_events.get("events") or []:
        if not isinstance(ev, dict):
            continue
        hint = bool(ev.get("music_silence_drop_hint"))
        hold = float(ev.get("beat_hold_sec") or 0.0)
        if not (hint or hold >= 0.35):
            continue
        ev_type = str(ev.get("type") or "")
        t_ev = float(ev.get("time_sec") or 0.0)
        eff_hold = min(0.55, max(0.28, hold if hold > 0.0 else 0.40))
        if ev_type == "pause_start":
            s_t = max(0.0, t_ev)
            e_t = min(total_dur, s_t + eff_hold)
        elif ev_type == "sentence_start":
            if ev.get("beat_hold_start_sec") is not None:
                s_t = max(0.0, float(ev["beat_hold_start_sec"]))
                e_t = min(total_dur, float(ev.get("beat_hold_end_sec") or t_ev))
            else:
                e_t = min(total_dur, t_ev)
                s_t = max(0.0, e_t - eff_hold)
        else:
            s_t = max(0.0, t_ev)
            e_t = min(total_dur, s_t + eff_hold)
        if e_t - s_t >= 0.16:
            candidates.append((s_t, e_t))

    for sent in audio_events.get("sentences") or []:
        if not isinstance(sent, dict):
            continue
        hint = bool(sent.get("music_silence_drop_hint"))
        hold = float(sent.get("beat_hold_sec") or 0.0)
        if not (hint or hold >= 0.35):
            continue
        s_t = max(0.0, float(sent.get("end_sec") or 0.0))
        eff_hold = min(0.55, max(0.28, hold if hold > 0.0 else float(sent.get("pause_after_sec") or 0.40)))
        e_t = min(total_dur, s_t + eff_hold)
        if e_t - s_t >= 0.16:
            candidates.append((s_t, e_t))

    derived: List[Dict[str, Any]] = []
    seen_starts = list(existing_drop_starts)
    for s_t, e_t in sorted(candidates, key=lambda x: x[0]):
        if any(abs(s_t - prev) < 0.80 for prev in seen_starts):
            continue
        seen_starts.append(s_t)
        derived.append({
            "type": "silence_drop",
            "start_sec": round(s_t, 4),
            "end_sec": round(e_t, 4),
            "depth_db": -16.0,
            "fade_in_ms": 60.0,
            "fade_out_ms": 120.0,
            "fade_ms": 60.0,
            "source": "editorial_twist_beat_hold",
        })
    return derived


def assess_nat_sound_quality(arr: np.ndarray, sr: int = SR) -> Dict[str, Any]:
    """
    B-roll 现场动作声质量过滤：
    剔除纯直流/准直流偏移、严重削波失真、<120Hz 极低频轰鸣占主导脏环境声，
    以及携带明显人声说话/闲聊音节调制特征的现场声（防止 B-roll 对话压住主讲人声）。
    """
    a = np.asarray(arr, dtype=np.float32)
    if a.size == 0 or len(a) < 64:
        return {
            "usable": False,
            "reasons": ["too_short"],
            "dc_offset": 0.0,
            "clip_ratio": 0.0,
            "low_rumble_ratio": 0.0,
            "speech_band_ratio": 0.0,
            "speech_mod_ratio": 0.0,
            "ac_rms": 0.0,
        }
    mono = a.mean(axis=1).astype(np.float64) if a.ndim == 2 else a.reshape(-1).astype(np.float64)
    dc_mean = float(np.mean(mono))
    dc_offset = abs(dc_mean)
    ac = mono - dc_mean
    ac_rms = float(np.sqrt(np.mean(ac * ac) + 1e-12))
    total_pow = float(np.mean(mono * mono) + 1e-12)
    dc_energy_ratio = (dc_offset * dc_offset) / total_pow

    clip_ratio = float(np.mean(np.abs(a) >= 0.980))

    # 仅取最多前 4 秒进行加窗 FFT 频谱占比评估，兼顾精度与速度
    seg = ac[: min(len(ac), int(4 * sr))]
    n_fft = len(seg)
    speech_band_ratio = 0.0
    speech_mod_ratio = 0.0
    env_dyn_db = 0.0
    if n_fft >= 128 and ac_rms >= 1e-5:
        win = np.hanning(n_fft)
        spec = np.fft.rfft(seg * win)
        mag2 = spec.real * spec.real + spec.imag * spec.imag
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))
        valid_mask = freqs >= 5.0
        total_spec_pow = float(np.sum(mag2[valid_mask])) + 1e-12
        low_mask = (freqs >= 5.0) & (freqs < 120.0)
        low_rumble_ratio = float(np.sum(mag2[low_mask])) / total_spec_pow
        speech_mask = (freqs >= 300.0) & (freqs <= 3400.0)
        speech_band_ratio = float(np.sum(mag2[speech_mask])) / total_spec_pow

        # 20ms 短时包络的 2–8Hz 音节调制检测：区分真实人声说话（高低起伏音节）与恒定/平滑物理动作声
        hop = max(1, int(round(0.02 * sr)))
        n_frames = len(seg) // hop
        if n_frames >= 20:
            frames = seg[: n_frames * hop].reshape(n_frames, hop)
            f_rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
            f_db = 20.0 * np.log10(np.maximum(f_rms, 1e-6))
            env_dyn_db = float(np.percentile(f_db, 95) - np.percentile(f_db, 20))
            env_ac = f_rms - float(np.mean(f_rms))
            env_pow = float(np.sum(env_ac * env_ac))
            if env_pow > 1e-12:
                m_spec = np.abs(np.fft.rfft(env_ac * np.hanning(n_frames))) ** 2
                m_freqs = np.fft.rfftfreq(n_frames, d=float(hop) / float(sr))
                m_tot = float(np.sum(m_spec[m_freqs >= 0.5])) + 1e-12
                m_syll = float(np.sum(m_spec[(m_freqs >= 2.0) & (m_freqs <= 8.0)]))
                speech_mod_ratio = m_syll / m_tot
    else:
        low_rumble_ratio = 0.0

    reasons: List[str] = []
    if dc_offset > 0.12 or ac_rms < 1e-4 or dc_energy_ratio > 0.45:
        reasons.append("dc_dominant")
    if clip_ratio > 0.015:
        reasons.append("clipping_distortion")
    if low_rumble_ratio > 0.82:
        reasons.append("low_freq_rumble_dominant")
    # 语音频带高度集中 + 明显 2–8Hz 音节包络起伏 + 动态起伏 >= 10dB -> 典型人声闲聊/背景对话
    if speech_band_ratio >= 0.65 and speech_mod_ratio >= 0.30 and env_dyn_db >= 10.0:
        reasons.append("speech_chatter_detected")

    return {
        "usable": len(reasons) == 0,
        "reasons": reasons,
        "dc_offset": round(dc_offset, 4),
        "clip_ratio": round(clip_ratio, 4),
        "low_rumble_ratio": round(low_rumble_ratio, 4),
        "speech_band_ratio": round(speech_band_ratio, 4),
        "speech_mod_ratio": round(speech_mod_ratio, 4),
        "ac_rms": round(ac_rms, 5),
    }


def compute_broll_ambient_bridge(
    clip: Dict[str, Any],
    total_dur: float,
    src_total_dur: Optional[float] = None,
    *,
    j_lead_sec: float = 0.22,
    l_tail_sec: float = 0.28,
) -> Optional[Dict[str, float]]:
    """
    计算 B-roll 现场动作声的跨镜头 J/L-cut 声桥延展窗口（0.20–0.30s）：
    仅在源素材真实余量与时间线 [0, total_dur] 边界内安全延展，绝不越界。
    """
    t0 = max(0.0, float(clip.get("timeline_in_sec", 0.0)))
    t1 = min(float(total_dur), float(clip.get("timeline_out_sec", t0)))
    base_dur = t1 - t0
    src_in = max(0.0, float(clip.get("source_in_sec", 0.0)))
    src_out_raw = float(clip.get("source_out_sec") or 0.0)
    if src_out_raw > src_in:
        base_dur = min(base_dur, src_out_raw - src_in)
    if src_total_dur is not None and src_total_dur > src_in:
        base_dur = min(base_dur, float(src_total_dur) - src_in)
    if base_dur < 0.25:
        return None

    eff_tl_out = min(float(total_dur), t0 + base_dur)
    eff_src_out = src_in + (eff_tl_out - t0)

    req_j = max(0.20, min(0.25, float(j_lead_sec)))
    req_l = max(0.25, min(0.30, float(l_tail_sec)))

    j_bridge = min(req_j, src_in, t0)
    src_tail_avail = max(0.0, float(src_total_dur) - eff_src_out) if (src_total_dur is not None and src_total_dur > eff_src_out) else 0.0
    tl_tail_avail = max(0.0, float(total_dur) - eff_tl_out)
    l_bridge = min(req_l, src_tail_avail, tl_tail_avail)

    ext_tl_in = max(0.0, t0 - j_bridge)
    ext_tl_out = min(float(total_dur), eff_tl_out + l_bridge)
    ext_src_in = max(0.0, src_in - j_bridge)
    ext_src_out = eff_src_out + l_bridge
    if src_total_dur is not None and src_total_dur > 0:
        ext_src_out = min(float(src_total_dur), ext_src_out)
    ext_dur = min(ext_tl_out - ext_tl_in, ext_src_out - ext_src_in)
    if ext_dur < 0.25:
        return None
    return {
        "orig_tl_in": round(t0, 4),
        "orig_tl_out": round(eff_tl_out, 4),
        "ext_tl_in": round(ext_tl_in, 4),
        "ext_tl_out": round(ext_tl_in + ext_dur, 4),
        "ext_src_in": round(ext_src_in, 4),
        "ext_src_out": round(ext_src_in + ext_dur, 4),
        "ext_dur": round(ext_dur, 4),
        "j_bridge_sec": round(j_bridge, 4),
        "l_bridge_sec": round(l_bridge, 4),
    }


def _probe_wav_duration_sec(path: Path) -> Optional[float]:
    if path.suffix.lower() != ".wav" or not path.is_file():
        return None
    try:
        with wave.open(str(path), "rb") as wf:
            fr = wf.getframerate()
            nf = wf.getnframes()
            if fr > 0 and nf > 0:
                return float(nf) / float(fr)
    except Exception:
        return None
    return None


def _bandpass_nat_sound(arr: np.ndarray, sr: int = SR) -> np.ndarray:
    """对通过质检的现场动作声去除直流偏置并做 150Hz–7500Hz 温和带通以防与人声低频/齿音冲突。"""
    out = arr.astype(np.float32, copy=True)
    if out.ndim == 2:
        out -= np.mean(out, axis=0, keepdims=True).astype(np.float32)
    else:
        out -= float(np.mean(out))
    if len(out) <= 128 or importlib.util.find_spec("scipy") is None:
        return out
    try:
        from scipy.signal import butter, sosfiltfilt
        hi_hz = min(7500.0, float(sr) * 0.46)
        sos = butter(3, [150.0, hi_hz], btype="bandpass", fs=float(sr), output="sos")
        return sosfiltfilt(sos, out.astype(np.float64), axis=0).astype(np.float32)
    except Exception:
        return out


def _resolve_mix_profile(mix_profile: Optional[str], packaging: Dict[str, Any]) -> str:
    raw = str(mix_profile or "auto").strip().lower()
    if raw == "editorial":
        return "editorial"
    if raw == "legacy":
        return "legacy"
    return "editorial" if str(packaging.get("sfx_mode") or "").strip().lower() == "editorial" else "legacy"


def _apply_editorial_bgm_fades(
    bgm: np.ndarray,
    sr: int = SR,
    fade_in_sec: float = 0.80,
    fade_out_sec: float = 1.50,
) -> tuple[np.ndarray, float, float]:
    """editorial 模式对 BGM 施加片头 0.8s 渐入 + 片尾 1.5s 余弦优雅渐弱。"""
    n = len(bgm)
    if n < 64:
        return bgm, 0.0, 0.0
    out = bgm.astype(np.float32, copy=True)
    n_in = min(int(round(fade_in_sec * sr)), max(2, n // 3))
    n_out = min(int(round(fade_out_sec * sr)), max(2, n // 2))
    if n_in > 1:
        t_in = np.linspace(0.0, math.pi, n_in, dtype=np.float32)
        ramp_in = 0.5 * (1.0 - np.cos(t_in))
        out[:n_in] *= ramp_in[:, None]
    if n_out > 1:
        t_out = np.linspace(0.0, math.pi, n_out, dtype=np.float32)
        ramp_out = 0.5 * (1.0 + np.cos(t_out))
        out[-n_out:] *= ramp_out[:, None]
    return out, round(n_in / float(sr), 3), round(n_out / float(sr), 3)


def run_step8(
    pipeline_dir: Path,
    target_lufs: float = TARGET_LUFS,
    bgm_base_gain_db: Optional[float] = None,
    duck_depth_db: Optional[float] = None,
    licenses_path: Optional[Path] = None,
    out_dir: Optional[Path] = None,
    mix_profile: Optional[str] = None,
) -> Dict[str, Any]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 执行广播级人声处理与混音。")

    pkg_p = pipeline_dir / "06_packaging.json"
    packaging = read_json(pkg_p) if pkg_p.is_file() else {}
    eff_mix_profile = _resolve_mix_profile(mix_profile, packaging)
    editorial_mix = eff_mix_profile == "editorial"
    creative_mode = _load_creative_mode(pipeline_dir)
    # editorial 模式默认目标 -14.5 ± 0.5 LUFS 且真峰 <= -1.0 dBTP
    eff_target_lufs = -14.5 if (editorial_mix and abs(float(target_lufs) - float(TARGET_LUFS)) < 1e-6) else float(target_lufs)
    eff_tp_target = min(-1.0, float(_MASTER_TP_TARGET)) if editorial_mix else float(_MASTER_TP_TARGET)
    eff_limiter_lim = 0.62 if editorial_mix else LIMITER_LIMIT
    voice_headroom_gain = 0.90 if editorial_mix else 0.95
    sfx_headroom_gain = 0.90 if editorial_mix else 0.95

    style_id = load_style_applied(pipeline_dir)
    vibe_prof = None
    if style_id:
        try:
            from vibe_sound import get_style_sound_profile
            vibe_prof = get_style_sound_profile(str(style_id))
        except Exception:
            vibe_prof = None
    if bgm_base_gain_db is None:
        bgm_base_gain_db = float(vibe_prof.get("bgm_base_db", -15.0)) if vibe_prof else -15.0
    if duck_depth_db is None:
        duck_depth_db = float(vibe_prof.get("duck_depth_db", -11.0)) if vibe_prof else -11.0

    tr_p = pipeline_dir / "02_transcript.json"
    is_tts = (read_json(tr_p).get("source_type") == "tts") if tr_p.exists() else False
    audio_events = read_json(pipeline_dir / "03_audio_events.json")
    voice_in = Path(audio_events["locked_voice_wav"])
    bgm_in = Path(audio_events["locked_bgm_wav"])
    sfx_in = pipeline_dir / "06_sfx_track.wav"

    raw_v_arr, _ = load_stereo_wav_np(voice_in)
    noise_floor_db = _estimate_raw_noise_floor_db(pipeline_dir, raw_v_arr)
    degrad = analyze_speech_degradation(raw_v_arr, SR)
    # 按输入人声活性电平动态确定压缩阈值，避免小声片段压缩不触发或大声过压
    act_samples = raw_v_arr[np.abs(raw_v_arr) > 0.005]
    if len(act_samples) > 100:
        act_rms_db = 20.0 * math.log10(max(1e-5, float(np.sqrt(np.mean(act_samples.astype(np.float64) ** 2)))))
        comp_thresh_db = round(max(-28.0, min(-12.0, act_rms_db - 2.0)), 1)
    else:
        comp_thresh_db = -18.0

    # 前置接入 neural_speech_enhance（ONNX DeepFilterNet3/GTCRN 或 STFT 维纳去噪+晚期去混响，默认 80% 干湿比）：
    # 彻底取代过去“噪底 > -28dB 直接跳过 afftdn”的妥协，同时避免对纯数字零静音合成/TTS 信号画蛇添足。
    trigger_reasons: List[str] = []
    is_cont_no_pause = bool(degrad.get("continuous_no_pause"))
    if not is_tts:
        if degrad["has_high_noise"] or (noise_floor_db > -28.0 and degrad["noise_floor_db"] > -60.0 and not is_cont_no_pause):
            trigger_reasons.append("high_noise_floor_gt_-28dB")
        if degrad["has_reverb"]:
            trigger_reasons.append("reverb_detected")
        if degrad["has_nonstationary_noise"]:
            trigger_reasons.append("nonstationary_noise")
        if (not trigger_reasons) and (degrad["needs_enhance"] or (-55.0 <= noise_floor_db <= -28.0 and degrad["noise_floor_db"] > -60.0 and not is_cont_no_pause)):
            trigger_reasons.append("moderate_noise_floor")

    use_denoise = bool((not is_tts) and trigger_reasons)
    voice_enhanced_wav = pipeline_dir / "08_voice_enhanced.wav"
    voice_for_ffmpeg = voice_in
    speech_enhance_diag: Dict[str, Any]
    if use_denoise:
        try:
            speech_enhance_diag = enhance_speech_wav(
                voice_in,
                voice_enhanced_wav,
                wet_dry=DEFAULT_WET_DRY,
                mode="auto",
                sr=SR,
            )
            speech_enhance_diag["trigger_reasons"] = trigger_reasons
            speech_enhance_diag["degradation"] = degrad
            if voice_enhanced_wav.is_file():
                voice_for_ffmpeg = voice_enhanced_wav
        except Exception as exc:
            use_denoise = False
            speech_enhance_diag = {
                "applied": False,
                "backend": "bypass",
                "wet_dry": DEFAULT_WET_DRY,
                "snr_before_db": degrad["estimated_snr_db"],
                "snr_after_db": degrad["estimated_snr_db"],
                "reverb_reduction_db": 0.0,
                "trigger_reasons": trigger_reasons,
                "degradation": degrad,
                "error": str(exc),
            }
    else:
        speech_enhance_diag = {
            "applied": False,
            "backend": "bypass",
            "wet_dry": DEFAULT_WET_DRY,
            "snr_before_db": degrad["estimated_snr_db"],
            "snr_after_db": degrad["estimated_snr_db"],
            "reverb_reduction_db": 0.0,
            "reason": "tts_source" if is_tts else "clean_digital_signal",
            "degradation": degrad,
        }

    vocal_chain = (
        "highpass=f=80,"
        "equalizer=f=240:t=q:w=1.2:g=-2.5,"
        "equalizer=f=3400:t=q:w=1.4:g=2.2,"
        "deesser=i=0.35:m=0.5:f=0.5:s=o,"
        f"acompressor=threshold={comp_thresh_db:.1f}dB:ratio=2.0:attack=8:release=140:makeup=1.5"
    )

    voice_clean_wav = pipeline_dir / "08_voice_denoised.wav"
    run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(voice_for_ffmpeg),
        "-af", vocal_chain,
        "-ar", str(SR), "-ac", "2", "-acodec", "pcm_s16le",
        str(voice_clean_wav),
    ])

    voice_arr, _ = load_stereo_wav_np(voice_clean_wav)
    offmic_bleed_hits: List[Dict[str, Any]] = []
    if not is_tts:
        voice_arr, offmic_bleed_hits = suppress_offmic_edge_bleed(voice_arr, audio_events, sr=SR)
        if offmic_bleed_hits:
            print(
                f"[step8] 画外低响度杂声净化：{len(offmic_bleed_hits)} 处 ("
                + ", ".join(f"{h['start_sec']:.2f}s[{h['peak_db']:.0f}dB]" for h in offmic_bleed_hits[:4])
                + ")"
            )
    bgm_arr, _ = load_stereo_wav_np(bgm_in)
    n_samples = len(voice_arr)

    if len(bgm_arr) < n_samples:
        bgm_arr = np.concatenate([bgm_arr, np.zeros((n_samples - len(bgm_arr), 2), dtype=np.float32)], axis=0)
    bgm_arr = bgm_arr[:n_samples]
    bgm_arr, bgm_ref_norm_gain_db = _normalize_bgm_ref_level(bgm_arr)

    if sfx_in.exists():
        sfx_arr, _ = load_stereo_wav_np(sfx_in)
        if len(sfx_arr) < n_samples:
            sfx_arr = np.concatenate([sfx_arr, np.zeros((n_samples - len(sfx_arr), 2), dtype=np.float32)], axis=0)
        sfx_arr = sfx_arr[:n_samples]
    else:
        sfx_arr = np.zeros_like(voice_arr)

    # 2. 自适应相对人声门限 + 前瞻包络 + dB 对数域平滑闪避
    mono_v = np.abs(voice_arr).mean(axis=1)
    win = int(0.025 * SR)
    env = np.convolve(mono_v, np.ones(win, dtype=np.float32) / win, mode="same")
    nz_env = env[env > 0.002]
    speech_ref = float(np.percentile(nz_env, 75)) if len(nz_env) > 20 else 0.05
    gate_low = max(0.002, speech_ref * 0.14)
    gate_span = max(0.006, speech_ref * 0.45)

    lookahead = int(0.035 * SR)
    shifted_env = np.concatenate([env[lookahead:], env[-lookahead:]]) if len(env) > lookahead else env
    raw_active = np.clip((shifted_env - gate_low) / gate_span, 0.0, 1.0).astype(np.float32)

    hop = max(1, int(0.010 * SR))
    n_hops = (len(raw_active) + hop - 1) // hop
    pad_len = n_hops * hop - len(raw_active)
    padded_act = np.concatenate([raw_active, np.zeros(pad_len, dtype=np.float32)]) if pad_len else raw_active
    hop_peaks = padded_act.reshape(n_hops, hop).max(axis=1)

    dt_hop = hop / float(SR)
    alpha_atk = 1.0 - float(np.exp(-dt_hop / 0.035))
    alpha_rel = 1.0 - float(np.exp(-dt_hop / 0.280))
    duck_ctrl = np.zeros(n_hops, dtype=np.float32)
    cur_d = 0.0
    for hi in range(n_hops):
        tgt = float(hop_peaks[hi])
        alpha = alpha_atk if tgt > cur_d else alpha_rel
        cur_d = cur_d + alpha * (tgt - cur_d)
        duck_ctrl[hi] = cur_d

    t_hops = (np.arange(n_hops, dtype=np.float32) + 0.5) * hop
    duck_factor = np.interp(np.arange(n_samples, dtype=np.float32), t_hops, duck_ctrl).astype(np.float32)

    total_dur_sec = n_samples / float(SR)
    music_cues = _planned_music_cues(pipeline_dir, style_id, packaging)
    if editorial_mix or creative_mode == "editorial":
        twist_cues = _derive_editorial_twist_music_cues(audio_events, music_cues, total_dur_sec)
        if twist_cues:
            music_cues = list(music_cues) + twist_cues
    bgm_mid, bgm_outer, dual_band_ok = split_bgm_dual_band(bgm_arr, SR)
    if editorial_mix:
        # editorial：250Hz–4kHz 中频温和减法避让，外围低高频少压以保温暖感
        mid_gain_db = bgm_base_gain_db + (duck_depth_db * 0.95) * duck_factor
        outer_gain_db = bgm_base_gain_db + (duck_depth_db * 0.18) * duck_factor
    else:
        mid_gain_db = bgm_base_gain_db + duck_depth_db * duck_factor
        outer_gain_db = bgm_base_gain_db + (duck_depth_db * 0.32) * duck_factor
    mid_lin = np.power(10.0, mid_gain_db / 20.0).astype(np.float32)
    outer_lin = np.power(10.0, outer_gain_db / 20.0).astype(np.float32)
    ducked_bgm = bgm_mid * mid_lin[:, None] + bgm_outer * outer_lin[:, None]
    if editorial_mix and compute_mono_phase_correlation(ducked_bgm) < 0.88:
        _mid = 0.5 * (ducked_bgm[:, 0] + ducked_bgm[:, 1])
        _side = 0.5 * (ducked_bgm[:, 0] - ducked_bgm[:, 1]) * 0.55
        ducked_bgm = np.column_stack([_mid + _side, _mid - _side]).astype(np.float32)
    music_cue_metrics = {"applied_count": 0, "min_gain_db": 0.0, "applied_cues": []}
    if music_cues:
        ducked_bgm, music_cue_metrics = apply_music_cues_envelope(ducked_bgm, music_cues, SR, return_metrics=True)

    act_mask = duck_factor > 0.35
    if np.any(act_mask):
        v_rms = float(np.sqrt(np.mean((voice_arr[act_mask] * voice_headroom_gain) ** 2) + 1e-12))
        b_rms = float(np.sqrt(np.mean(ducked_bgm[act_mask] ** 2) + 1e-12))
        voice_bgm_snr_db = round(20.0 * math.log10(max(1e-6, v_rms) / max(1e-6, b_rms)), 2)
        if editorial_mix and b_rms > 1e-5:
            # 将人声与背景音乐信噪比精准稳定在 13.0–14.5 dB 舒适区间（中心 13.75 dB）
            if voice_bgm_snr_db < 13.0 or voice_bgm_snr_db > 14.5:
                adj_db = max(-18.0, min(12.0, voice_bgm_snr_db - 13.75))
                cand_bgm = (ducked_bgm * float(10.0 ** (adj_db / 20.0))).astype(np.float32)
                cand_pk = float(np.max(np.abs(cand_bgm))) if len(cand_bgm) > 0 else 0.0
                if cand_pk > 0.45:
                    cand_bgm = (cand_bgm * (0.45 / cand_pk)).astype(np.float32)
                ducked_bgm = cand_bgm
                b_rms = float(np.sqrt(np.mean(ducked_bgm[act_mask] ** 2) + 1e-12))
                voice_bgm_snr_db = round(20.0 * math.log10(max(1e-6, v_rms) / max(1e-6, b_rms)), 2)
        elif (not editorial_mix) and voice_bgm_snr_db < 10.5:
            trim_db = 11.0 - voice_bgm_snr_db
            ducked_bgm = (ducked_bgm * float(10.0 ** (-trim_db / 20.0))).astype(np.float32)
            b_rms = float(np.sqrt(np.mean(ducked_bgm[act_mask] ** 2) + 1e-12))
            voice_bgm_snr_db = round(20.0 * math.log10(max(1e-6, v_rms) / max(1e-6, b_rms)), 2)
    else:
        voice_bgm_snr_db = 20.0

    bgm_fade_in_sec = 0.0
    bgm_fade_out_sec = 0.0
    if editorial_mix:
        ducked_bgm, bgm_fade_in_sec, bgm_fade_out_sec = _apply_editorial_bgm_fades(
            ducked_bgm, SR, fade_in_sec=0.80, fade_out_sec=1.50,
        )

    pre_mix_nosfx = voice_arr * voice_headroom_gain + ducked_bgm

    # B-roll 现场动作同期声轻混（支持 0.20–0.30s 跨镜头 J/L-cut 声桥延展 + 脏环境声质量过滤 + 独立 08_nat_sound.wav 分轨）
    broll_ambient_arr = np.zeros_like(voice_arr)
    broll_ambient_mixed_count = 0
    broll_ambient_bridges: List[Dict[str, Any]] = []
    broll_ambient_rejected: List[Dict[str, Any]] = []
    edl_p = pipeline_dir / "04_edl.json"
    man_p2 = pipeline_dir / "01_manifest.json"
    wav_by_mp4: Dict[str, str] = {}
    dur_by_mp4: Dict[str, float] = {}
    orig_name_by_mp4: Dict[str, str] = {}
    if man_p2.is_file():
        for mit in read_json(man_p2).get("items") or []:
            mp_k = str(mit.get("normalized_mp4") or "")
            w_cand = mit.get("normalized_wav") or (mit.get("source_path") if mit.get("has_audio") else None)
            if mp_k and w_cand:
                wav_by_mp4[mp_k] = str(w_cand)
            if mp_k and mit.get("duration_sec"):
                dur_by_mp4[mp_k] = float(mit["duration_sec"])
            if mp_k and mit.get("source_path"):
                orig_name_by_mp4[mp_k] = Path(str(mit["source_path"])).name
    vis_nat_forbidden: Dict[str, str] = {}
    for vp_cand in (pipeline_dir / "00_visual_index.json", pipeline_dir / "vision" / "00_visual_index.json"):
        if vp_cand.is_file():
            try:
                vdoc = read_json(vp_cand)
                entries = vdoc.get("clips") if isinstance(vdoc, dict) else (vdoc if isinstance(vdoc, list) else [])
                if isinstance(entries, dict):
                    entries = list(entries.values())
                for ve in entries or []:
                    if not isinstance(ve, dict):
                        continue
                    raw_fn = str(ve.get("filename") or ve.get("name") or ve.get("source_path") or ve.get("path") or "").strip()
                    fname = Path(raw_fn).name if raw_fn else ""
                    if not fname:
                        continue
                    if ve.get("talking_face_detected") is True:
                        vis_nat_forbidden[fname] = "talking_face_detected"
                    elif ve.get("has_usable_nat_sound") is False:
                        vis_nat_forbidden[fname] = "has_usable_nat_sound_false"
            except Exception:
                pass
            break
    if edl_p.is_file():
        try:
            import tempfile
            edl_clips = read_json(edl_p).get("clips") or []
            amb_clips = [c for c in edl_clips if c.get("keep_broll_ambient")]
            if amb_clips:
                with tempfile.TemporaryDirectory(prefix="svs_amb_") as amb_td:
                    for ai, ac in enumerate(amb_clips):
                        mp_path_str = str(ac.get("media_path") or "")
                        cand_names = [
                            Path(str(ac.get("source_filename") or "")).name if ac.get("source_filename") else "",
                            orig_name_by_mp4.get(mp_path_str, ""),
                            Path(mp_path_str).name if mp_path_str else "",
                        ]
                        vis_reason = next((vis_nat_forbidden[n] for n in cand_names if n and n in vis_nat_forbidden), None)
                        forbid_reason = (
                            "talking_face_detected" if ac.get("talking_face_detected") is True
                            else ("has_usable_nat_sound_false" if ac.get("has_usable_nat_sound") is False
                                  else vis_reason)
                        )
                        if forbid_reason:
                            broll_ambient_rejected.append({
                                "clip_id": str(ac.get("clip_id") or f"amb_{ai:02d}"),
                                "reasons": [forbid_reason],
                            })
                            continue
                        aud_src = str(ac.get("ambient_audio_path") or wav_by_mp4.get(mp_path_str) or "")
                        if not aud_src or not Path(aud_src).is_file():
                            continue
                        aud_src_p = Path(aud_src)
                        src_total_dur: Optional[float] = None
                        if mp_path_str and mp_path_str in dur_by_mp4:
                            src_total_dur = dur_by_mp4[mp_path_str]
                        elif ac.get("source_duration_sec"):
                            src_total_dur = float(ac["source_duration_sec"])
                        else:
                            src_total_dur = _probe_wav_duration_sec(aud_src_p)

                        bridge = compute_broll_ambient_bridge(
                            ac,
                            total_dur_sec,
                            src_total_dur=src_total_dur,
                            j_lead_sec=float(ac.get("j_bridge_sec", 0.22)),
                            l_tail_sec=float(ac.get("l_bridge_sec", 0.28)),
                        )
                        if bridge is None:
                            continue

                        ext_src_in = bridge["ext_src_in"]
                        ext_dur = bridge["ext_dur"]
                        if aud_src_p.suffix.lower() == ".wav":
                            full_amb, _ = load_stereo_wav_np(aud_src_p)
                            if src_total_dur is None and len(full_amb) > 0:
                                src_total_dur = len(full_amb) / float(SR)
                                bridge = compute_broll_ambient_bridge(
                                    ac,
                                    total_dur_sec,
                                    src_total_dur=src_total_dur,
                                    j_lead_sec=float(ac.get("j_bridge_sec", 0.22)),
                                    l_tail_sec=float(ac.get("l_bridge_sec", 0.28)),
                                )
                                if bridge is None:
                                    continue
                                ext_src_in = bridge["ext_src_in"]
                                ext_dur = bridge["ext_dur"]
                            rs0 = max(0, int(round(ext_src_in * SR)))
                            rs1 = min(len(full_amb), rs0 + int(round(ext_dur * SR)))
                            raw_amb = full_amb[rs0:rs1].copy()
                        else:
                            amb_raw_wav = Path(amb_td) / f"amb_raw_{ai:02d}.wav"
                            res_a = run_cmd([
                                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                                "-ss", f"{ext_src_in:.4f}", "-t", f"{ext_dur:.4f}",
                                "-i", aud_src,
                                "-vn",
                                "-ar", str(SR), "-ac", "2", "-acodec", "pcm_s16le",
                                str(amb_raw_wav),
                            ], check=False)
                            if res_a.returncode != 0 or not amb_raw_wav.is_file():
                                continue
                            raw_amb, _ = load_stereo_wav_np(amb_raw_wav)

                        if len(raw_amb) < 128 or float(np.max(np.abs(raw_amb))) < 1e-4:
                            continue

                        # 先在带通前对原始现场声进行质量过滤（剔除纯直流/削波失真/极低频轰鸣占主导脏环境声）
                        qual = assess_nat_sound_quality(raw_amb, sr=SR)
                        if not qual["usable"]:
                            broll_ambient_rejected.append({
                                "clip_id": str(ac.get("clip_id") or f"amb_{ai:02d}"),
                                "reasons": qual["reasons"],
                                "dc_offset": qual["dc_offset"],
                                "clip_ratio": qual["clip_ratio"],
                                "low_rumble_ratio": qual["low_rumble_ratio"],
                            })
                            continue

                        # 质检合格后再做去直流与 150Hz–7500Hz 带通塑形
                        if importlib.util.find_spec("scipy") is not None:
                            amb_arr = _bandpass_nat_sound(raw_amb, sr=SR)
                        else:
                            amb_in_wav = Path(amb_td) / f"amb_in_{ai:02d}.wav"
                            amb_bp_wav = Path(amb_td) / f"amb_bp_{ai:02d}.wav"
                            save_stereo_wav_np(amb_in_wav, raw_amb, SR)
                            res_bp = run_cmd([
                                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                                "-i", str(amb_in_wav),
                                "-af", "highpass=f=150,lowpass=f=7500",
                                "-ar", str(SR), "-ac", "2", "-acodec", "pcm_s16le",
                                str(amb_bp_wav),
                            ], check=False)
                            amb_arr = load_stereo_wav_np(amb_bp_wav)[0] if (res_bp.returncode == 0 and amb_bp_wav.is_file()) else _bandpass_nat_sound(raw_amb, sr=SR)

                        if len(amb_arr) < 128 or float(np.max(np.abs(amb_arr))) < 1e-4:
                            continue

                        s_i = max(0, int(round(bridge["ext_tl_in"] * SR)))
                        e_i = min(n_samples, s_i + len(amb_arr))
                        seg_len = e_i - s_i
                        if seg_len < 128:
                            continue
                        seg_amb = amb_arr[:seg_len].copy()
                        # 有人声时限制现场声比人声低至少 11dB 防掩蔽；无口播的纯特写动作间隙按参考人声/设定增益自然放出滋啦声
                        gain_db = min(-9.5, float(ac.get("ambient_gain_db", -10.0)))
                        v_seg_rms = float(np.sqrt(np.mean((voice_arr[s_i:e_i] * 0.95) ** 2) + 1e-10))
                        a_seg_rms = float(np.sqrt(np.mean(seg_amb ** 2) + 1e-10))
                        v_ref_rms = max(v_seg_rms, 0.08) if v_seg_rms < 0.015 else v_seg_rms
                        lin_g = min(10.0 ** (gain_db / 20.0), (v_ref_rms * 0.30) / max(1e-5, a_seg_rms))

                        # 跨镜头 J/L-cut 余弦声桥淡入淡出
                        fade_in_n = min(seg_len // 3, max(int(0.035 * SR), int(round(bridge["j_bridge_sec"] * SR))))
                        fade_out_n = min(seg_len // 3, max(int(0.035 * SR), int(round(bridge["l_bridge_sec"] * SR))))
                        if fade_in_n > 1:
                            t_in = np.linspace(0.0, math.pi, fade_in_n, dtype=np.float32)
                            seg_amb[:fade_in_n] *= (0.5 * (1.0 - np.cos(t_in)))[:, None]
                        if fade_out_n > 1:
                            t_out = np.linspace(0.0, math.pi, fade_out_n, dtype=np.float32)
                            seg_amb[-fade_out_n:] *= (0.5 * (1.0 + np.cos(t_out)))[:, None]

                        broll_ambient_arr[s_i:e_i] += seg_amb * lin_g
                        pre_mix_nosfx[s_i:e_i] += seg_amb * lin_g
                        broll_ambient_mixed_count += 1
                        broll_ambient_bridges.append({
                            "clip_id": str(ac.get("clip_id") or f"amb_{ai:02d}"),
                            "orig_tl_in": bridge["orig_tl_in"],
                            "orig_tl_out": bridge["orig_tl_out"],
                            "ext_tl_in": round(s_i / float(SR), 4),
                            "ext_tl_out": round(e_i / float(SR), 4),
                            "j_bridge_sec": bridge["j_bridge_sec"],
                            "l_bridge_sec": bridge["l_bridge_sec"],
                            "gain_db": round(20.0 * math.log10(max(1e-6, lin_g)), 2),
                        })
        except Exception:
            pass

    # 局部防掩蔽校准：legacy 保留既有 2–8kHz；editorial 禁 8x 与高频暴增，仅宽频 300Hz–8kHz 温和补足 (<=1.6x)
    cues_early = packaging.get("sfx_cues", [])
    sfx_max_lift_scale = 1.0
    if cues_early and float(np.max(np.abs(sfx_arr))) > 1e-6:
        try:
            from scipy import signal as sp_sig
            from common import SFX_AUDIT_POST_SEC, SFX_AUDIT_PRE_SEC

            if editorial_mix:
                sos_ed = sp_sig.butter(4, [300.0, min(8000.0, float(SR) * 0.48)], btype="bandpass", fs=float(SR), output="sos")
                nosfx_ed = sp_sig.sosfiltfilt(sos_ed, pre_mix_nosfx.mean(axis=1).astype(np.float64))
                sfx_ed = sp_sig.sosfiltfilt(sos_ed, (sfx_arr * sfx_headroom_gain).mean(axis=1).astype(np.float64))
                fade_n = int(0.025 * SR)
                for cue in cues_early:
                    pk_t = float(cue.get("peak_time_sec", cue.get("time_sec", 0.0)))
                    on_t = float(cue.get("onset_time_sec", max(0.0, pk_t - 0.04)))
                    ws_i = max(0, int(round((pk_t - SFX_AUDIT_PRE_SEC) * SR)))
                    we_i = min(n_samples, int(round((pk_t + SFX_AUDIT_POST_SEC) * SR)))
                    if we_i - ws_i < 64:
                        continue
                    bg_rms = float(np.sqrt(np.mean(nosfx_ed[ws_i:we_i] ** 2) + 1e-12))
                    cur_sfx_rms = float(np.sqrt(np.mean(sfx_ed[ws_i:we_i] ** 2) + 1e-12))
                    if cur_sfx_rms < 1e-5:
                        continue
                    comb_rms = float(np.sqrt(np.mean((nosfx_ed[ws_i:we_i] + sfx_ed[ws_i:we_i]) ** 2) + 1e-12))
                    cur_lift_db = 20.0 * math.log10(max(1e-8, comb_rms) / max(1e-8, bg_rms))
                    if cur_lift_db >= 1.8:
                        continue
                    # 目标净抬约 +2.1 dB，严格限制倍率 <= 2.4x，保持 300Hz–8kHz 宽频且不做高频刺耳提亮
                    target_sfx_rms = bg_rms * math.sqrt(max(0.0, (10.0 ** (2.1 / 10.0)) - 1.0))
                    need_scale = min(2.4, max(1.0, target_sfx_rms / cur_sfx_rms))
                    if need_scale <= 1.03:
                        continue
                    loc0 = max(0, int(round((on_t - 0.02) * SR)))
                    loc1 = min(n_samples, int(round((on_t + 0.45) * SR)))
                    if loc1 <= loc0 + 16:
                        continue
                    loc_seg = sfx_arr[loc0:loc1].astype(np.float64)
                    loc_adj = loc_seg * need_scale
                    nosfx_loc_pk = float(np.max(np.abs(pre_mix_nosfx[loc0:loc1])))
                    safe_ceil = min(0.60, max(0.38, 0.90 - nosfx_loc_pk))
                    adj_pk = float(np.max(np.abs(loc_adj)))
                    if adj_pk > safe_ceil:
                        loc_adj = np.tanh(loc_adj / max(1e-4, safe_ceil)) * safe_ceil
                    fn = min(fade_n, (loc1 - loc0) // 4)
                    if fn > 1:
                        blend = np.ones((loc1 - loc0, 1), dtype=np.float64)
                        blend[:fn, 0] = np.linspace(0.0, 1.0, fn)
                        blend[-fn:, 0] = np.linspace(1.0, 0.0, fn)
                        loc_adj = loc_seg * (1.0 - blend) + loc_adj * blend
                    sfx_arr[loc0:loc1] = loc_adj.astype(np.float32)
                    sfx_max_lift_scale = max(sfx_max_lift_scale, need_scale)
            else:
                sos_hf = sp_sig.butter(4, [2000.0, 8000.0], btype="bandpass", fs=float(SR), output="sos")
                nosfx_hf = sp_sig.sosfiltfilt(sos_hf, pre_mix_nosfx.mean(axis=1).astype(np.float64))
                sfx_hf = sp_sig.sosfiltfilt(sos_hf, (sfx_arr * 0.95).mean(axis=1).astype(np.float64))
                fade_n = int(0.020 * SR)
                for cue in cues_early:
                    pk_t = float(cue.get("peak_time_sec", cue.get("time_sec", 0.0)))
                    on_t = float(cue.get("onset_time_sec", max(0.0, pk_t - 0.04)))
                    ws_i = max(0, int(round((pk_t - SFX_AUDIT_PRE_SEC) * SR)))
                    we_i = min(n_samples, int(round((pk_t + SFX_AUDIT_POST_SEC) * SR)))
                    if we_i - ws_i < 64:
                        continue
                    bg_rms = float(np.sqrt(np.mean(nosfx_hf[ws_i:we_i] ** 2) + 1e-12))
                    cur_sfx_rms = float(np.sqrt(np.mean(sfx_hf[ws_i:we_i] ** 2) + 1e-12))
                    if cur_sfx_rms < 1e-5:
                        continue
                    # 若直接合成后的 2–8kHz 增量未显著高出人声掩蔽基底（预留 +4.2dB 压限余量），按平滑窗局部抬升
                    comb_rms = float(np.sqrt(np.mean((nosfx_hf[ws_i:we_i] + sfx_hf[ws_i:we_i]) ** 2) + 1e-12))
                    cur_lift_db = 20.0 * math.log10(max(1e-8, comb_rms) / max(1e-8, bg_rms))
                    if cur_lift_db >= 4.2:
                        continue
                    target_sfx_rms = bg_rms * (10.0 ** (4.4 / 20.0))
                    need_scale = min(3.2, max(1.0, target_sfx_rms / cur_sfx_rms))
                    if need_scale <= 1.05:
                        continue
                    loc0 = max(0, int(round((on_t - 0.02) * SR)))
                    loc1 = min(n_samples, int(round((on_t + 0.45) * SR)))
                    if loc1 <= loc0 + 16:
                        continue
                    loc_seg = sfx_arr[loc0:loc1].astype(np.float64)
                    nosfx_loc_pk = float(np.max(np.abs(pre_mix_nosfx[loc0:loc1])))
                    is_sparse_sfx = (len(cues_early) <= 3 and cur_lift_db < 3.0)
                    if is_sparse_sfx:
                        # 极稀疏低频敲锣等音效：先轻度衰减 240Hz 以下次低频腾出峰值余量，再加强 2–8kHz 泛音存在感
                        sos_hp_sp = sp_sig.butter(2, 240.0, btype="highpass", fs=float(SR), output="sos")
                        loc_base = np.column_stack([sp_sig.sosfiltfilt(sos_hp_sp, loc_seg[:, ch]) for ch in range(2)])
                        hf_boost = min(8.0, max(1.5, (need_scale - 1.0) * 2.2))
                        loc_hf = np.column_stack([sp_sig.sosfiltfilt(sos_hf, loc_base[:, ch]) for ch in range(2)])
                        loc_adj = loc_base * 0.85 + hf_boost * loc_hf
                        safe_ceil = min(0.76, max(0.56, 0.98 - nosfx_loc_pk))
                    else:
                        hf_boost = min(4.0, max(0.0, (need_scale - 1.0) * 1.25))
                        loc_hf = np.column_stack([sp_sig.sosfiltfilt(sos_hf, loc_seg[:, ch]) for ch in range(2)])
                        loc_adj = loc_seg * min(1.35, 1.0 + 0.25 * (need_scale - 1.0)) + hf_boost * loc_hf
                        safe_ceil = min(0.62, max(0.44, 0.98 - nosfx_loc_pk))
                    adj_pk = float(np.max(np.abs(loc_adj)))
                    if adj_pk > safe_ceil:
                        loc_adj = np.tanh(loc_adj / max(1e-4, safe_ceil)) * safe_ceil
                    fn = min(fade_n, (loc1 - loc0) // 4)
                    if fn > 1:
                        blend = np.ones((loc1 - loc0, 1), dtype=np.float64)
                        blend[:fn, 0] = np.linspace(0.0, 1.0, fn)
                        blend[-fn:, 0] = np.linspace(1.0, 0.0, fn)
                        loc_adj = loc_seg * (1.0 - blend) + loc_adj * blend
                    sfx_arr[loc0:loc1] = loc_adj.astype(np.float32)
                    sfx_max_lift_scale = max(sfx_max_lift_scale, need_scale)
        except Exception:
            pass

    pre_mix = pre_mix_nosfx + sfx_arr * sfx_headroom_gain
    pre_mix_wav = pipeline_dir / "08_premix_raw.wav"
    pre_mix_nosfx_wav = pipeline_dir / "08_premix_nosfx_raw.wav"
    save_stereo_wav_np(pre_mix_wav, pre_mix, SR)
    save_stereo_wav_np(pre_mix_nosfx_wav, pre_mix_nosfx, SR)

    # 3. 单源叠加迭代增益校准：保证最终磁盘 WAV 与 final_gain_db 100% 锁定一致
    master_wav = pipeline_dir / "08_mixed_master.wav"
    stem_nosfx_wav = pipeline_dir / "08_stem_nosfx.wav"
    init_metrics = measure_lufs_ebur128(pre_mix_wav)
    if init_metrics["integrated_lufs"] <= -65.0:
        cur_gain_db = 0.0
    else:
        cur_gain_db = max(-24.0, min(24.0, eff_target_lufs - init_metrics["integrated_lufs"]))

    def _render_master_pair(gain_db: float) -> Dict[str, float]:
        g_clamped = max(-24.0, min(24.0, gain_db))
        for wav_src, wav_dst in ((pre_mix_wav, master_wav), (pre_mix_nosfx_wav, stem_nosfx_wav)):
            run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(wav_src),
                "-af", f"volume={g_clamped:.2f}dB,aresample=192000,lowpass=f=18000,alimiter=limit={eff_limiter_lim:.3f}:attack=1.5:release=40:level=disabled:latency=true,aresample=48000",
                "-ar", str(SR), "-ac", "2", "-acodec", "pcm_s16le",
                str(wav_dst),
            ])
        return measure_lufs_ebur128(master_wav)

    metrics = _render_master_pair(cur_gain_db)
    if init_metrics["integrated_lufs"] > -65.0:
        max_cal_attempts = 2 if editorial_mix else 4
        tol_lufs = 0.45 if editorial_mix else 0.35
        for _attempt in range(max_cal_attempts):
            err = eff_target_lufs - metrics["integrated_lufs"]
            if abs(err) <= tol_lufs and metrics["true_peak_dbtp"] <= eff_tp_target:
                break
            if metrics["true_peak_dbtp"] > eff_tp_target:
                cur_gain_db -= max(0.3, metrics["true_peak_dbtp"] - eff_tp_target)
            else:
                cur_gain_db += err
            cur_gain_db = max(-24.0, min(24.0, cur_gain_db))
            metrics = _render_master_pair(cur_gain_db)

    # 同步导出严格正交四轨分离分轨 (人声母带 + 纯净已闪避 BGM + 独立 Nat Sound 现场声 + SFX)，
    # 供 OTIO/NLE 多轨零双计叠放；主母带 08_mixed_master.wav 仍经 pre_mix_nosfx 完整保留现场声。
    # 统一采用与母带 alimiter 一致的 eff_limiter_lim 峰值上限，保证四轨总线求和真峰值不越线。
    final_scale = 10.0 ** (cur_gain_db / 20.0)
    v_stem_raw = voice_arr * voice_headroom_gain * final_scale
    b_stem_raw = ducked_bgm * final_scale
    nat_stem_raw = broll_ambient_arr * final_scale
    s_stem_raw = sfx_arr * sfx_headroom_gain * final_scale
    bus_raw = v_stem_raw + b_stem_raw + nat_stem_raw + s_stem_raw
    if n_samples > 0:
        win_n = max(64, int(0.020 * SR))
        n_blocks = max(1, (n_samples + win_n - 1) // win_n)
        pad_n = n_blocks * win_n - n_samples
        abs_bus = np.max(np.abs(bus_raw), axis=1)
        if pad_n > 0:
            abs_bus = np.pad(abs_bus, (0, pad_n), mode="constant")
        blk_peaks = np.max(abs_bus.reshape(n_blocks, win_n), axis=1)
        blk_gains = np.minimum(1.0, eff_limiter_lim / np.maximum(1e-5, blk_peaks)).astype(np.float32)
        if n_blocks >= 3:
            # 前看后看平滑避免瞬态陡变
            blk_gains = np.minimum(blk_gains, np.roll(blk_gains, -1))
            blk_gains = np.convolve(np.pad(blk_gains, (1, 1), mode="edge"), np.array([0.25, 0.5, 0.25], dtype=np.float32), mode="valid")
        centers = (np.arange(n_blocks, dtype=np.float64) + 0.5) * win_n
        env_gain = np.interp(np.arange(n_samples, dtype=np.float64), centers, blk_gains).astype(np.float32)[:, None]
        post_peak = float(np.max(np.abs(bus_raw * env_gain)))
        hard_cap = min(1.0, 0.84 / max(1e-5, post_peak))
        stem_gain_curve = env_gain * hard_cap
        bus_safe_scale = float(np.mean(stem_gain_curve))
    else:
        stem_gain_curve = np.ones((0, 1), dtype=np.float32)
        bus_safe_scale = 1.0
    voice_master_path = pipeline_dir / "08_voice_master.wav"
    bgm_ducked_path = pipeline_dir / "08_bgm_ducked.wav"
    nat_sound_path = pipeline_dir / "08_nat_sound.wav"
    sfx_master_path = pipeline_dir / "08_sfx_master.wav"
    save_stereo_wav_np(voice_master_path, v_stem_raw * stem_gain_curve, SR)
    save_stereo_wav_np(bgm_ducked_path, b_stem_raw * stem_gain_curve, SR)
    save_stereo_wav_np(nat_sound_path, nat_stem_raw * stem_gain_curve, SR)
    save_stereo_wav_np(sfx_master_path, s_stem_raw * stem_gain_curve, SR)

    # 使用 common 唯一权威函数 compute_sfx_band_windows 持久化全量 SFX 基准，供 #20 复验
    cues = cues_early
    scaled_nosfx, _ = load_stereo_wav_np(stem_nosfx_wav)
    sfx_windows = compute_sfx_band_windows(cues, scaled_nosfx.mean(axis=1).astype(np.float64), SR)
    write_json(pipeline_dir / "08_sfx_audit_window.json", {
        "step": "08_sfx_audit_window",
        "master_gain_db": round(cur_gain_db, 2),
        "windows": sfx_windows,
    })

    pre_mix_nosfx_wav.unlink(missing_ok=True)
    pre_mix_wav.unlink(missing_ok=True)
    voice_clean_wav.unlink(missing_ok=True)
    voice_enhanced_wav.unlink(missing_ok=True)

    master_arr, _ = load_stereo_wav_np(master_wav)
    mono_phase_corr = compute_mono_phase_correlation(master_arr)

    out_metrics = {
        "step": "08_mix_audio",
        "mix_profile": eff_mix_profile,
        "creative_mode": creative_mode,
        "master_wav": str(master_wav.resolve()),
        "stem_nosfx_wav": str(stem_nosfx_wav.resolve()),
        "voice_master_wav": str(voice_master_path.resolve()),
        "bgm_ducked_wav": str(bgm_ducked_path.resolve()),
        "nat_sound_wav": str(nat_sound_path.resolve()),
        "nat_sound_has_signal": bool(broll_ambient_mixed_count > 0),
        "sfx_master_wav": str(sfx_master_path.resolve()),
        "target_lufs": eff_target_lufs,
        "master_gain_db": round(cur_gain_db, 2),
        "measured_lufs": metrics["integrated_lufs"],
        "lra_lu": metrics["lra_lu"],
        "true_peak_dbtp": metrics["true_peak_dbtp"],
        "voice_bgm_snr_db": voice_bgm_snr_db,
        "mono_phase_corr": mono_phase_corr,
        "noise_floor_db": round(noise_floor_db, 1),
        "vocal_comp_threshold_db": comp_thresh_db,
        "vocal_broadcast_chain": True,
        "dual_band_ducking": dual_band_ok,
        "voice_denoised": bool(use_denoise),
        "speech_enhance": speech_enhance_diag,
        "bgm_ducking_applied": True,
        "bgm_ref_norm_gain_db": bgm_ref_norm_gain_db,
        "bgm_fade_in_sec": bgm_fade_in_sec,
        "bgm_fade_out_sec": bgm_fade_out_sec,
        "sfx_max_lift_scale": round(sfx_max_lift_scale, 3),
        "music_cue_metrics": music_cue_metrics,
        "broll_ambient_mixed_count": broll_ambient_mixed_count,
        "broll_ambient_bridges": broll_ambient_bridges,
        "broll_ambient_rejected": broll_ambient_rejected,
        "offmic_bleed_suppressed_count": len(offmic_bleed_hits),
        "offmic_bleed_hits": offmic_bleed_hits,
        "stem_bus_safe_scale": round(bus_safe_scale, 4),
        "duration_sec": round(n_samples / float(SR), 4),
    }
    write_json(pipeline_dir / "08_mix_metrics.json", out_metrics)
    write_json(pipeline_dir / "08_mix_report.json", out_metrics)

    from compliance_guard import build_asset_license_manifest
    build_asset_license_manifest(pipeline_dir, out_dir=out_dir, licenses_path=licenses_path)

    print(
        f"[step8] 广播级混音完成({eff_mix_profile})：响度 {metrics['integrated_lufs']:.2f} LUFS | LRA {metrics['lra_lu']:.1f} LU | "
        f"SNR {voice_bgm_snr_db:.1f}dB | 单声道相位 {mono_phase_corr:.2f} -> 08_mixed_master.wav"
    )
    return out_metrics


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 8: 广播级人声母带、双频段闪避与 -14 LUFS 混音")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--target-lufs", type=float, default=TARGET_LUFS)
    parser.add_argument("--licenses-json", help="可选：外部商用授权登记 licenses.json")
    parser.add_argument("--out-dir", help="可选：同步写出授权清单的 out 目录")
    parser.add_argument("--mix-profile", choices=["auto", "legacy", "editorial"], default="auto", help="混音曲线模式：auto（随 sfx_mode）| legacy | editorial")
    args = parser.parse_args()
    run_step8(
        Path(args.pipeline_dir),
        target_lufs=args.target_lufs,
        licenses_path=Path(args.licenses_json) if args.licenses_json else None,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        mix_profile=args.mix_profile,
    )


if __name__ == "__main__":
    main()
