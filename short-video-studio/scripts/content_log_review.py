#!/usr/bin/env python3
"""Journal platform snapshots, review comparable cohorts and propose tested parameters."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import plain_cn_clip_purpose, read_json, resolve_workspace_paths, write_json
from content_experiment import (
    _infer_bayesian_mode,
    activate_candidate,
    evaluate_bayesian_rate_arms,
    evaluate_bayesian_uplift_arms,
    evaluate_plan,
    recommend_next_arm,
    refresh_candidates,
    register_plan,
    snapshot_key,
    validate_snapshot,
)

DEMO_RECORDS = [
    {
        "video_id": "v_001", "date": "2026-11-08", "track": "store", "platform": "douyin",
        "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 42,
        "published_at": "2026-11-08T10:00:00+08:00", "captured_at": "2026-11-10T10:00:00+08:00",
        "title": "价格越高的菜利润越低", "style_id": "style_01",
        "metrics": {
            "retention_3s": {"numerator": 11840, "denominator": 18500},
            "completion_rate": {"numerator": 6290, "denominator": 18500},
            "inquiry_rate": {"numerator": 24, "denominator": 18500},
        },
    },
    {
        "video_id": "v_002", "date": "2026-11-09", "track": "store", "platform": "douyin",
        "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 44,
        "published_at": "2026-11-09T10:00:00+08:00", "captured_at": "2026-11-11T10:00:00+08:00",
        "title": "八年老店老板的底线", "style_id": "style_01",
        "metrics": {
            "retention_3s": {"numerator": 5336, "denominator": 9200},
            "completion_rate": {"numerator": 2852, "denominator": 9200},
            "inquiry_rate": {"numerator": 31, "denominator": 9200},
        },
    },
    {
        "video_id": "v_003", "date": "2026-11-11", "track": "store", "platform": "douyin",
        "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 38,
        "published_at": "2026-11-11T10:00:00+08:00", "captured_at": "2026-11-13T10:00:00+08:00",
        "title": "门店日常工作实拍", "style_id": "style_06", "drop_off_sec": 4.2,
        "metrics": {
            "retention_3s": {"numerator": 1209, "denominator": 3100},
            "completion_rate": {"numerator": 496, "denominator": 3100},
            "inquiry_rate": {"numerator": 3, "denominator": 3100},
        },
    },
    {
        "video_id": "v_004", "date": "2026-11-13", "track": "store", "platform": "douyin",
        "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 41,
        "published_at": "2026-11-13T10:00:00+08:00", "captured_at": "2026-11-15T10:00:00+08:00",
        "title": "高于20块才敢用的鲜羊排真相", "style_id": "style_01",
        "metrics": {
            "retention_3s": {"numerator": 16974, "denominator": 24600},
            "completion_rate": {"numerator": 9348, "denominator": 24600},
            "inquiry_rate": {"numerator": 29, "denominator": 24600},
        },
    },
]

CREATOR_DEMO_RECORDS = [
    {
        "video_id": "c_001", "date": "2026-11-08", "track": "creator", "platform": "douyin",
        "traffic_source": "feed", "observation_hours": 48, "duration_sec": 36,
        "published_at": "2026-11-08T10:00:00+08:00", "captured_at": "2026-11-10T10:00:00+08:00",
        "title": "普通人拍短视频最容易踩的三个坑", "style_id": "style_11",
        "metrics": {
            "retention_3s": {"numerator": 14200, "denominator": 22000},
            "completion_rate": {"numerator": 7920, "denominator": 22000},
            "follow_rate": {"numerator": 310, "denominator": 22000},
        },
    },
    {
        "video_id": "c_002", "date": "2026-11-09", "track": "creator", "platform": "douyin",
        "traffic_source": "feed", "observation_hours": 48, "duration_sec": 42,
        "published_at": "2026-11-09T10:00:00+08:00", "captured_at": "2026-11-11T10:00:00+08:00",
        "title": "把脚本改短一半后完播率怎么变", "style_id": "style_11",
        "metrics": {
            "retention_3s": {"numerator": 19500, "denominator": 28000},
            "completion_rate": {"numerator": 11200, "denominator": 28000},
            "follow_rate": {"numerator": 485, "denominator": 28000},
        },
    },
    {
        "video_id": "c_003", "date": "2026-11-11", "track": "creator", "platform": "douyin",
        "traffic_source": "feed", "observation_hours": 48, "duration_sec": 34,
        "published_at": "2026-11-11T10:00:00+08:00", "captured_at": "2026-11-13T10:00:00+08:00",
        "title": "设备升级前后画面对比实测", "style_id": "style_11", "drop_off_sec": 3.5,
        "metrics": {
            "retention_3s": {"numerator": 3100, "denominator": 7800},
            "completion_rate": {"numerator": 1250, "denominator": 7800},
            "follow_rate": {"numerator": 42, "denominator": 7800},
        },
    },
    {
        "video_id": "c_004", "date": "2026-11-13", "track": "creator", "platform": "douyin",
        "traffic_source": "feed", "observation_hours": 48, "duration_sec": 40,
        "published_at": "2026-11-13T10:00:00+08:00", "captured_at": "2026-11-15T10:00:00+08:00",
        "title": "一条口播如何用细节画面撑住后半段", "style_id": "style_11",
        "metrics": {
            "retention_3s": {"numerator": 22400, "denominator": 31500},
            "completion_rate": {"numerator": 12600, "denominator": 31500},
            "follow_rate": {"numerator": 560, "denominator": 31500},
        },
    },
]

METRIC_NAMES = {
    "retention_3s": "3 秒仍在看",
    "retention_5s": "5 秒仍在看",
    "completion_rate": "看完整条",
    "avg_watch_ratio": "平均看到整条比例",
    "organic_pool_tier": "自然推荐流量档位",
    "high_intent_per_1k": "每千次观看高意向人数",
    "inquiry_rate": "有效咨询",
    "store_visit_rate": "到店核销",
    "follow_rate": "新增关注",
}

RELATIVE_UPLIFT_METRICS = (
    "retention_3s",
    "retention_5s",
    "avg_watch_ratio",
    "organic_pool_tier",
    "high_intent_per_1k",
)

_RATIO_UPLIFT_METRICS = {"retention_3s", "retention_5s", "avg_watch_ratio"}

_SHOT_ROLE_CN = {
    "a_roll": "真人出镜说话",
    "b_roll": "实拍细节特写",
    "code_broll": "动态图表与文字卡片",
}

_PACKAGING_KIND_CN = {
    "center_burst_title": "居中醒目大字",
    "flower_text": "重点提示字",
    "stamp_tag": "印章要点标签",
    "quote_citation_card": "引语证明卡片",
    "indicator_sticker": "指引贴纸",
    "end_card_cta": "片尾行动引导卡",
    "persistent_top_bar": "顶部常驻主题条",
    "hero_white": "主视觉白色大字",
    "hero_lime": "主视觉高亮大字",
    "red_pill": "红底强调条",
    "red_slam": "红色冲击重点字",
    "bridge_bar": "过渡提示条",
    "danmaku_line": "弹幕式补充短句",
    "inline_rich": "双色重点短句",
}

PLATFORM_NAMES = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "shipinhao": "视频号",
    "bilibili": "B站",
    "kuaishou": "快手",
}

TRAFFIC_SOURCE_NAMES = {
    "local_feed": "同城推荐",
    "feed": "推荐页自然流",
    "organic": "自然推荐",
    "search": "主动搜索",
    "profile": "主页回看",
    "paid": "付费推广",
}


def load_records(jsonl_path: Path) -> List[Dict[str, Any]]:
    if not jsonl_path.is_file():
        return []
    indexed: dict[tuple[Any, ...], dict[str, Any]] = {}
    with jsonl_path.open(encoding="utf-8") as handle:
        for index, line in enumerate(handle):
            if not line.strip():
                continue
            row = json.loads(line)
            key = snapshot_key(row) or ("legacy-row", index)
            indexed[key] = row
    return list(indexed.values())


def append_record(log_dir: Path, record: Dict[str, Any]) -> Path:
    validate_snapshot(record)
    log_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = log_dir / "records.jsonl"
    key = snapshot_key(record)
    if key is not None:
        prior = next((row for row in load_records(jsonl_path) if snapshot_key(row) == key), None)
        if prior is not None:
            if prior.get("track", "store") != record.get("track", "store"):
                raise ValueError("同一平台视频快照已归属另一轨道")
            if record == prior or ("date" not in record and record == {k: v for k, v in prior.items() if k != "date"}):
                return jsonl_path
    row = {"date": datetime.now().date().isoformat(), **record}
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    return jsonl_path


def _edl_bounds(edl: Dict[str, Any]) -> tuple[float, float]:
    clips = edl.get("clips") or []
    total_dur = float(edl.get("total_duration_sec") or 0.0)
    min_in = min((float(c.get("timeline_in_sec") or 0.0) for c in clips), default=0.0)
    max_out = max((float(c.get("timeline_out_sec") or 0.0) for c in clips), default=0.0)
    upper = max(total_dur, max_out)
    return min_in, upper


def diagnose_edl_drop_off(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """根据后台留存曲线最大断崖秒数 drop_off_sec 反查当时 04_edl.json 对应的镜头与台词。"""
    drop_t = record.get("drop_off_sec")
    edl_p = record.get("edl_path")
    if drop_t is None or not edl_p:
        return None
    p = Path(str(edl_p))
    if not p.is_file():
        return None
    try:
        edl = json.loads(p.read_text(encoding="utf-8"))
        t = float(drop_t)
        if not math.isfinite(t):
            return None
        clips = edl.get("clips", [])
        if not clips:
            return None
        min_in, upper = _edl_bounds(edl)
        # 越界时间点（< 0 或 > 成片总时长）严禁通过最近邻误归首镜/末镜，明确返回空归因
        if t < 0.0 or t < min_in - 1e-6 or (upper > 0.0 and t > upper + 1e-6):
            return None
        hit = next((c for c in clips if float(c["timeline_in_sec"]) <= t <= float(c["timeline_out_sec"])), None)
        if not hit:
            # 仅允许极小的浮点边界容差（<=0.05s），绝不跨段瞎猜
            near = min(
                clips,
                key=lambda c: min(abs(float(c["timeline_in_sec"]) - t), abs(float(c["timeline_out_sec"]) - t)),
            )
            dist = min(abs(float(near["timeline_in_sec"]) - t), abs(float(near["timeline_out_sec"]) - t))
            if dist <= 0.05:
                hit = near
        if not hit:
            return None
        role = hit.get("track_role")
        return {
            "video_id": str(record.get("video_id") or ""),
            "title": record.get("title", "未命名"),
            "drop_off_sec": round(t, 2),
            "clip_id": hit.get("clip_id"),
            "track_role": role,
            "clip_span": f"{hit.get('timeline_in_sec', 0):.2f}s–{hit.get('timeline_out_sec', 0):.2f}s",
            "duration_sec": hit.get("duration_sec"),
            "sentence_text": hit.get("sentence_text", ""),
            "purpose": plain_cn_clip_purpose(hit.get("purpose", ""), role),
        }
    except Exception:
        return None


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _load_optional_json(source: Any) -> Optional[Dict[str, Any]]:
    if source is None:
        return None
    if isinstance(source, dict):
        return source
    if isinstance(source, (str, Path)):
        p = Path(str(source))
        if p.is_file():
            try:
                data = read_json(p)
                return data if isinstance(data, dict) else None
            except Exception:
                return None
    return None


def _parse_retention_series(retention_series: Any) -> Tuple[List[Tuple[float, float]], str]:
    """解析逐秒留存数组或字典列表，并自动将 0–1 小数归一化为 0–100 百分数。"""
    raw_seq = retention_series
    if isinstance(raw_seq, dict):
        for key in ("series", "points", "retention_curve", "curve", "data"):
            if isinstance(raw_seq.get(key), list):
                raw_seq = raw_seq[key]
                break
    if not isinstance(raw_seq, (list, tuple)):
        raise ValueError("retention_series 须为数值列表或含 sec/retention_pct 的字典列表")

    raw_pts: List[Tuple[float, float]] = []
    for idx, item in enumerate(raw_seq):
        if isinstance(item, dict):
            t_raw = None
            for tk in ("sec", "t", "time_sec", "second"):
                if tk in item:
                    t_raw = _finite_float(item.get(tk))
                    break
            t_val = float(idx) if t_raw is None else t_raw
            v_val = None
            for vk in ("retention_pct", "retention", "value", "pct", "rate"):
                if vk in item:
                    v_val = _finite_float(item.get(vk))
                    break
            if v_val is None or t_val < 0.0:
                continue
            raw_pts.append((t_val, v_val))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            t_val = _finite_float(item[0])
            v_val = _finite_float(item[1])
            if t_val is None or v_val is None or t_val < 0.0:
                continue
            raw_pts.append((t_val, v_val))
        else:
            v_val = _finite_float(item)
            if v_val is None:
                continue
            raw_pts.append((float(idx), v_val))

    if not raw_pts:
        return [], "percent_0_100"

    # 按时间升序整理并对同秒重复点保留最新值
    dedup: Dict[float, float] = {}
    for t_val, v_val in sorted(raw_pts, key=lambda x: x[0]):
        dedup[round(t_val, 4)] = max(0.0, v_val)
    ordered = sorted(dedup.items(), key=lambda x: x[0])
    vals = [v for _, v in ordered]
    max_v = max(vals)
    min_v = min(vals)
    if min_v >= 0.0 and max_v <= 1.5 and any(v > 0.0 for v in vals):
        scale = "ratio_0_1"
        norm_pts = [(t, round(v * 100.0, 4)) for t, v in ordered]
    else:
        scale = "percent_0_100"
        norm_pts = [(t, round(v, 4)) for t, v in ordered]
    return norm_pts, scale


def _lookup_edl_clip(
    edl: Optional[Dict[str, Any]],
    t_sec: float,
    prev_sec: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not edl:
        return None
    clips = edl.get("clips") or []
    if not clips:
        return None
    min_in, upper = _edl_bounds(edl)
    if t_sec < 0.0 or t_sec < min_in - 1e-6 or (upper > 0.0 and t_sec > upper + 1e-6):
        return None

    hit = next(
        (
            c for c in clips
            if float(c.get("timeline_in_sec") or 0.0) <= t_sec <= float(c.get("timeline_out_sec") or 0.0)
        ),
        None,
    )
    if hit is None and prev_sec is not None:
        lo = min(prev_sec, t_sec)
        hi = max(prev_sec, t_sec)
        best_ov = 0.0
        for c in clips:
            c_in = float(c.get("timeline_in_sec") or 0.0)
            c_out = float(c.get("timeline_out_sec") or 0.0)
            ov = min(hi, c_out) - max(lo, c_in)
            if ov > best_ov:
                best_ov = ov
                hit = c
    if hit is None:
        near = min(
            clips,
            key=lambda c: min(
                abs(float(c.get("timeline_in_sec") or 0.0) - t_sec),
                abs(float(c.get("timeline_out_sec") or 0.0) - t_sec),
            ),
        )
        dist = min(
            abs(float(near.get("timeline_in_sec") or 0.0) - t_sec),
            abs(float(near.get("timeline_out_sec") or 0.0) - t_sec),
        )
        if dist <= 0.05:
            hit = near
    if hit is None:
        return None

    t_in = float(hit.get("timeline_in_sec") or 0.0)
    t_out = float(hit.get("timeline_out_sec") or 0.0)
    dur_raw = _finite_float(hit.get("duration_sec"))
    dur = dur_raw if dur_raw is not None else max(0.0, t_out - t_in)
    role = str(hit.get("track_role") or "")
    shot_type = str(hit.get("shot_type") or hit.get("shot_scale") or role or "unknown")
    return {
        "clip_id": hit.get("clip_id"),
        "shot_type": shot_type,
        "track_role": role,
        "shot_type_cn": _SHOT_ROLE_CN.get(role, "实拍画面"),
        "duration": round(dur, 3),
        "duration_sec": round(dur, 3),
        "timeline_in_sec": round(t_in, 3),
        "timeline_out_sec": round(t_out, 3),
        "clip_span": f"{t_in:.2f}s–{t_out:.2f}s",
        "sentence_text": str(hit.get("sentence_text") or ""),
        "purpose_cn": plain_cn_clip_purpose(hit.get("purpose", ""), role),
    }


def _lookup_audio_event(
    audio_events: Optional[Dict[str, Any]],
    t_sec: float,
) -> Optional[Dict[str, Any]]:
    if not audio_events:
        return None
    sentences = [
        s for s in (audio_events.get("sentences") or [])
        if isinstance(s, dict) and s.get("start_sec") is not None and s.get("end_sec") is not None
    ]
    sentences.sort(key=lambda s: (float(s["start_sec"]), float(s["end_sec"])))
    events = [e for e in (audio_events.get("events") or []) if isinstance(e, dict)]

    matched_sent: Optional[Dict[str, Any]] = None
    in_pause = False
    pause_sec = 0.0
    pause_reason = ""
    prev_sent: Optional[Dict[str, Any]] = None
    next_sent: Optional[Dict[str, Any]] = None

    for idx, sent in enumerate(sentences):
        s_in = float(sent["start_sec"])
        s_out = float(sent["end_sec"])
        if s_in - 0.02 <= t_sec <= s_out + 0.02:
            matched_sent = sent
            p_after = _finite_float(sent.get("pause_after_sec")) or 0.0
            if p_after > 0.0 and (s_out - t_sec) <= 0.35:
                pause_sec = max(pause_sec, p_after)
                pause_reason = str(sent.get("pause_reason") or "")
            break
        if s_out < t_sec:
            prev_sent = sent
            if idx + 1 < len(sentences):
                nxt = sentences[idx + 1]
                if t_sec < float(nxt["start_sec"]):
                    next_sent = nxt
                    gap = float(nxt["start_sec"]) - s_out
                    in_pause = True
                    pause_sec = max(gap, _finite_float(sent.get("pause_after_sec")) or 0.0)
                    pause_reason = str(sent.get("pause_reason") or "句间气口停顿")
                    break

    nearby_events: List[Dict[str, Any]] = []
    for ev in events:
        et = _finite_float(ev.get("time_sec"))
        if et is None:
            continue
        if abs(et - t_sec) <= 0.6:
            ev_type = str(ev.get("type") or "")
            nearby_events.append({
                "type": ev_type,
                "time_sec": round(et, 3),
                "description": str(ev.get("description") or ev.get("detail") or ""),
            })
            if ev_type in ("pause_start", "pause_end"):
                bh = _finite_float(ev.get("beat_hold_sec")) or 0.0
                if bh > pause_sec:
                    pause_sec = bh

    if matched_sent is None and not in_pause and not nearby_events:
        return None

    if matched_sent is not None:
        text = str(matched_sent.get("text") or "")
        sent_id = matched_sent.get("id")
        span = [round(float(matched_sent["start_sec"]), 3), round(float(matched_sent["end_sec"]), 3)]
    elif prev_sent is not None:
        text = str(prev_sent.get("text") or "")
        sent_id = prev_sent.get("id")
        span = [round(float(prev_sent["start_sec"]), 3), round(float(prev_sent["end_sec"]), 3)]
    else:
        text = ""
        sent_id = None
        span = None

    return {
        "sentence_id": sent_id,
        "text": text,
        "span_sec": span,
        "in_pause": in_pause,
        "pause_sec": round(pause_sec, 3),
        "pause_reason": pause_reason,
        "next_sentence_text": str(next_sent.get("text") or "") if next_sent else "",
        "nearby_events": nearby_events,
    }


def _lookup_packaging_items(
    packaging: Optional[Dict[str, Any]],
    t_sec: float,
    fps: int = 30,
) -> List[Dict[str, Any]]:
    if not packaging:
        return []
    eff_fps = max(1, int(_finite_float(packaging.get("fps")) or fps or 30))
    hits: List[Dict[str, Any]] = []

    for ve in packaging.get("visual_elements") or []:
        if not isinstance(ve, dict):
            continue
        s_sec = _finite_float(ve.get("start_sec"))
        e_sec = _finite_float(ve.get("end_sec"))
        if s_sec is None and ve.get("start_frame") is not None:
            s_sec = float(ve["start_frame"]) / float(eff_fps)
        if e_sec is None and ve.get("end_frame") is not None:
            e_sec = float(ve["end_frame"]) / float(eff_fps)
        if s_sec is None or e_sec is None:
            continue
        if s_sec - 0.25 <= t_sec <= e_sec + 0.25:
            kind = str(ve.get("kind") or "")
            anim = str(ve.get("anim_primitive") or ve.get("jianying_anim_name") or ve.get("out_anim") or "")
            hits.append({
                "id": ve.get("id"),
                "kind": kind,
                "kind_cn": _PACKAGING_KIND_CN.get(kind, "画面提示字"),
                "text": str(ve.get("text_or_asset") or ve.get("text") or ""),
                "anim": anim,
                "span_sec": [round(s_sec, 3), round(e_sec, 3)],
            })

    ks = packaging.get("kinetic_stage")
    if isinstance(ks, dict):
        for item in ks.get("items") or []:
            if not isinstance(item, dict):
                continue
            s_sec = _finite_float(item.get("start_sec"))
            e_sec = _finite_float(item.get("end_sec"))
            if s_sec is None or e_sec is None:
                continue
            if s_sec - 0.25 <= t_sec <= e_sec + 0.25:
                var = str(item.get("variant") or "flower_text")
                hits.append({
                    "id": item.get("id"),
                    "kind": var,
                    "kind_cn": _PACKAGING_KIND_CN.get(var, "动态重点字"),
                    "text": str(item.get("text_or_asset") or item.get("text") or ""),
                    "anim": str(item.get("anim") or item.get("motion") or "动态排版"),
                    "span_sec": [round(s_sec, 3), round(e_sec, 3)],
                })
    return hits


def _build_cliff_suggestion_cn(
    sec: float,
    drop_pct: float,
    clip: Optional[Dict[str, Any]],
    audio: Optional[Dict[str, Any]],
    packaging_hits: List[Dict[str, Any]],
) -> str:
    """将断崖流失信号转译为通俗大白话整改建议（零专业黑话）。"""
    reasons: List[str] = []
    actions: List[str] = []

    if sec <= 3.5:
        reasons.append(f"开场第 {sec:.1f} 秒单秒流失了 {drop_pct:.1f} 个百分点")
        actions.append("建议把最抓眼的结果画面或最直观的核心数字直接放到前 2 秒亮出来")
    else:
        reasons.append(f"第 {sec:.1f} 秒出现明显流失（单秒掉 {drop_pct:.1f} 个百分点）")

    if audio and (audio.get("in_pause") or float(audio.get("pause_sec") or 0.0) >= 0.45):
        p_s = float(audio.get("pause_sec") or 0.0)
        reasons.append(f"此处说话空档达到 {p_s:.2f} 秒，节奏有点断气")
        actions.append("把这一处句间空白再剪紧一点")

    if clip:
        dur = float(clip.get("duration_sec") or 0.0)
        role = str(clip.get("track_role") or "")
        role_cn = str(clip.get("shot_type_cn") or "当前画面")
        if dur >= 3.8 and not packaging_hits:
            reasons.append(f"同一个{role_cn}持续了 {dur:.1f} 秒且缺少视觉变化")
            if role == "a_roll":
                actions.append("这段话中间插一个实拍细节特写，或者加一句大字提炼重点")
            else:
                actions.append("把这段镜头切短到 2 秒左右并换个更近的景别")
        elif role == "a_roll" and sec <= 3.5:
            actions.append("开场别只让真人干讲，尽早切入实拍证据画面")

    if packaging_hits:
        texts = [p["text"] for p in packaging_hits if p.get("text")]
        if texts:
            reasons.append(f"当时屏幕正弹出「{texts[0][:12]}」等提示字")
            actions.append("核对一下画面文字是不是字太多看不过来，或和正在讲的话没对上")

    if audio and audio.get("text"):
        snippet = str(audio["text"])[:18]
        reasons.append(f"当时正讲到「{snippet}」")

    if not actions:
        actions.append("建议精简这一句铺垫废话，直接切到下一段更有信息量的实拍画面")

    return "，".join(reasons) + "；" + "，".join(dict.fromkeys(actions)) + "。"


def _build_rewatch_suggestion_cn(
    sec: float,
    rebound_pct: float,
    clip: Optional[Dict[str, Any]],
    audio: Optional[Dict[str, Any]],
    packaging_hits: List[Dict[str, Any]],
) -> str:
    """将复播回升峰转译为通俗大白话复盘亮点（零专业黑话）。"""
    parts: List[str] = [f"第 {sec:.1f} 秒留存反向回升了 {rebound_pct:.1f} 个百分点，说明很多观众拖回去反复看这一段"]
    if clip:
        parts.append(f"对应画面是{clip.get('shot_type_cn', '实拍画面')}（{clip.get('clip_span', '')}）")
    if packaging_hits:
        texts = [p["text"] for p in packaging_hits if p.get("text")]
        if texts:
            parts.append(f"屏幕上的「{texts[0][:12]}」信息很吸睛，下次可以稍微多留半秒方便观众看清")
    if audio and audio.get("text"):
        parts.append(f"配合台词「{str(audio['text'])[:18]}」非常抓人，建议保留这类表达方式继续复用")
    else:
        parts.append("建议记下这一段的画面构图和节奏，后面选题继续沿用")
    return "；".join(parts) + "。"


def diagnose_retention_curve(
    retention_series: Any,
    edl: Optional[Any] = None,
    audio_events: Optional[Any] = None,
    packaging: Optional[Any] = None,
    top_k: int = 3,
) -> Dict[str, Any]:
    """
    对逐秒留存曲线计算一阶导数（含轻度抗噪），自动识别 Top-K 断崖流失拐点与复播回升峰，
    并精确反查至 04_edl.json 镜头、03_audio_events.json 台词停顿与 06_packaging.json 花字动效。
    """
    pts, input_scale = _parse_retention_series(retention_series)
    k_limit = max(1, int(top_k))
    edl_doc = _load_optional_json(edl)
    ae_doc = _load_optional_json(audio_events)
    pkg_doc = _load_optional_json(packaging)
    fps = int(
        _finite_float((pkg_doc or {}).get("fps"))
        or _finite_float((edl_doc or {}).get("fps"))
        or _finite_float((ae_doc or {}).get("fps"))
        or 30
    )

    if len(pts) < 2:
        return {
            "input_scale": input_scale,
            "point_count": len(pts),
            "duration_sec": round(pts[-1][0], 2) if pts else 0.0,
            "start_retention_pct": round(pts[0][1], 2) if pts else None,
            "end_retention_pct": round(pts[-1][1], 2) if pts else None,
            "derivatives": [],
            "drop_threshold_pct_per_sec": 4.0,
            "cliffs": [],
            "rewatch_peaks": [],
            "summary_cn": "留存数据点少于 2 个，暂时无法分析拐点。",
            "suggestions_cn": [],
        }

    raw_derivs: List[float] = []
    segs: List[Tuple[float, float, float, float, float]] = []
    for idx in range(1, len(pts)):
        t_prev, r_prev = pts[idx - 1]
        t_cur, r_cur = pts[idx]
        dt = max(1e-6, t_cur - t_prev)
        slope = (r_cur - r_prev) / dt
        raw_derivs.append(slope)
        segs.append((t_prev, t_cur, r_prev, r_cur, slope))

    n_seg = len(raw_derivs)
    smooth_derivs: List[float] = []
    for i in range(n_seg):
        if n_seg == 1:
            sm = raw_derivs[0]
        elif i == 0:
            sm = 0.75 * raw_derivs[0] + 0.25 * raw_derivs[1]
        elif i == n_seg - 1:
            sm = 0.25 * raw_derivs[-2] + 0.75 * raw_derivs[-1]
        else:
            sm = 0.20 * raw_derivs[i - 1] + 0.60 * raw_derivs[i] + 0.20 * raw_derivs[i + 1]
        smooth_derivs.append(sm)

    derivatives = [
        {
            "from_sec": round(segs[i][0], 3),
            "sec": round(segs[i][1], 3),
            "retention_pct": round(segs[i][3], 3),
            "dr_dt": round(raw_derivs[i], 4),
            "dr_dt_smooth": round(smooth_derivs[i], 4),
        }
        for i in range(n_seg)
    ]

    neg_drops = [-d for d in raw_derivs if d < 0.0]
    med_drop = float(median(neg_drops)) if neg_drops else 0.0
    mad_drop = float(median([abs(x - med_drop) for x in neg_drops])) if neg_drops else 0.0
    drop_threshold = max(4.0, med_drop + max(2.5, 1.5 * mad_drop))

    # 1. 提取 Top-K 断崖流失拐点（抗毛刺反弹 + 2s NMS）
    cliff_candidates: List[int] = []
    for i in range(n_seg):
        drop_rate = -raw_derivs[i]
        if drop_rate < 4.0:
            continue
        is_significant = (drop_rate >= drop_threshold) or (drop_rate >= 10.0 and drop_rate >= med_drop * 1.4)
        if not is_significant:
            continue
        # 剔除下一秒立刻大幅反弹的单点采集毛刺
        if i + 1 < n_seg and raw_derivs[i + 1] > 0.0 and raw_derivs[i + 1] >= 0.70 * drop_rate:
            continue
        cliff_candidates.append(i)

    cliff_candidates.sort(key=lambda idx: (-raw_derivs[idx], -smooth_derivs[idx]), reverse=True)
    chosen_cliff_idxs: List[int] = []
    for idx in cliff_candidates:
        sec_i = segs[idx][1]
        if any(abs(sec_i - segs[c][1]) < 2.0 for c in chosen_cliff_idxs):
            continue
        chosen_cliff_idxs.append(idx)
        if len(chosen_cliff_idxs) >= k_limit:
            break

    cliffs: List[Dict[str, Any]] = []
    for rank, idx in enumerate(chosen_cliff_idxs, start=1):
        t_prev, t_cur, r_prev, r_cur, slope = segs[idx]
        # 合并紧邻连续大幅坠落区间的累计跌幅
        left_i = idx
        while left_i > 0 and (-raw_derivs[left_i - 1]) >= 4.0 and (t_cur - segs[left_i - 1][0]) <= 3.0:
            left_i -= 1
        right_i = idx
        while right_i + 1 < n_seg and (-raw_derivs[right_i + 1]) >= 4.0 and (segs[right_i + 1][1] - t_prev) <= 3.0:
            right_i += 1
        cum_drop = max(0.0, segs[left_i][2] - segs[right_i][3])
        drop_pct = max(0.0, r_prev - r_cur)

        clip_info = _lookup_edl_clip(edl_doc, t_cur, prev_sec=t_prev)
        audio_info = _lookup_audio_event(ae_doc, t_cur)
        pkg_hits = _lookup_packaging_items(pkg_doc, t_cur, fps=fps)
        suggestion = _build_cliff_suggestion_cn(t_cur, drop_pct, clip_info, audio_info, pkg_hits)

        cliffs.append({
            "rank": rank,
            "sec": round(t_cur, 2),
            "from_sec": round(t_prev, 2),
            "drop_span_sec": [round(segs[left_i][0], 2), round(segs[right_i][1], 2)],
            "retention_before_pct": round(r_prev, 2),
            "retention_after_pct": round(r_cur, 2),
            "drop_pct": round(drop_pct, 2),
            "cumulative_drop_pct": round(cum_drop, 2),
            "dr_dt": round(slope, 3),
            "dr_dt_smooth": round(smooth_derivs[idx], 3),
            "clip": clip_info,
            "audio": audio_info,
            "packaging": pkg_hits,
            "suggestion_cn": suggestion,
        })

    # 2. 提取复播回升峰（连续正斜率区间合并 + 显著性过滤 + 2s NMS）
    rebound_runs: List[Tuple[int, int]] = []
    i = 0
    while i < n_seg:
        if raw_derivs[i] > 0.0:
            start_i = i
            while i + 1 < n_seg and raw_derivs[i + 1] > 0.0:
                i += 1
            rebound_runs.append((start_i, i))
        i += 1

    peak_candidates: List[Dict[str, Any]] = []
    for start_i, end_i in rebound_runs:
        t_start = segs[start_i][0]
        r_start = segs[start_i][2]
        t_peak = segs[end_i][1]
        r_peak = segs[end_i][3]
        rebound_pct = r_peak - r_start
        best_slope_i = max(range(start_i, end_i + 1), key=lambda k: raw_derivs[k])
        max_slope = raw_derivs[best_slope_i]
        max_smooth = max(smooth_derivs[k] for k in range(start_i, end_i + 1))
        if rebound_pct < 1.5:
            continue
        if not (max_slope >= 1.5 or rebound_pct >= 2.0):
            continue
        if not (max_smooth >= 0.5 or max_slope >= 2.5):
            continue
        peak_candidates.append({
            "start_sec": t_start,
            "sec": t_peak,
            "max_slope_sec": segs[best_slope_i][1],
            "retention_before_pct": r_start,
            "retention_peak_pct": r_peak,
            "rebound_pct": rebound_pct,
            "dr_dt": max_slope,
            "dr_dt_smooth": max_smooth,
        })

    peak_candidates.sort(key=lambda item: (item["rebound_pct"], item["dr_dt"]), reverse=True)
    chosen_peaks: List[Dict[str, Any]] = []
    for cand in peak_candidates:
        if any(abs(cand["sec"] - p["sec"]) < 2.0 for p in chosen_peaks):
            continue
        chosen_peaks.append(cand)
        if len(chosen_peaks) >= k_limit:
            break

    rewatch_peaks: List[Dict[str, Any]] = []
    for rank, cand in enumerate(chosen_peaks, start=1):
        t_peak = cand["sec"]
        clip_info = _lookup_edl_clip(edl_doc, t_peak, prev_sec=cand["start_sec"])
        audio_info = _lookup_audio_event(ae_doc, t_peak)
        pkg_hits = _lookup_packaging_items(pkg_doc, t_peak, fps=fps)
        suggestion = _build_rewatch_suggestion_cn(t_peak, cand["rebound_pct"], clip_info, audio_info, pkg_hits)
        rewatch_peaks.append({
            "rank": rank,
            "sec": round(t_peak, 2),
            "start_sec": round(cand["start_sec"], 2),
            "max_slope_sec": round(cand["max_slope_sec"], 2),
            "retention_before_pct": round(cand["retention_before_pct"], 2),
            "retention_peak_pct": round(cand["retention_peak_pct"], 2),
            "rebound_pct": round(cand["rebound_pct"], 2),
            "dr_dt": round(cand["dr_dt"], 3),
            "dr_dt_smooth": round(cand["dr_dt_smooth"], 3),
            "clip": clip_info,
            "audio": audio_info,
            "packaging": pkg_hits,
            "suggestion_cn": suggestion,
        })

    suggestions_cn = [c["suggestion_cn"] for c in cliffs] + [p["suggestion_cn"] for p in rewatch_peaks]
    if cliffs and rewatch_peaks:
        cliff_secs = "、".join(f"第 {c['sec']:.1f} 秒" for c in cliffs)
        peak_secs = "、".join(f"第 {p['sec']:.1f} 秒" for p in rewatch_peaks)
        summary_cn = f"整条视频共抓出 {len(cliffs)} 处明显流失拐点（{cliff_secs}）与 {len(rewatch_peaks)} 处反复回看亮点（{peak_secs}）。"
    elif cliffs:
        cliff_secs = "、".join(f"第 {c['sec']:.1f} 秒" for c in cliffs)
        summary_cn = f"整条视频共抓出 {len(cliffs)} 处明显流失拐点（{cliff_secs}），建议优先修整这些画面和台词。"
    elif rewatch_peaks:
        peak_secs = "、".join(f"第 {p['sec']:.1f} 秒" for p in rewatch_peaks)
        summary_cn = f"整条视频留存走势平稳、无明显断崖，且在 {peak_secs} 出现了观众反复回看的亮点。"
    else:
        summary_cn = "整条视频留存曲线衰减平滑，未检出明显异常断崖或复播波峰。"

    return {
        "input_scale": input_scale,
        "point_count": len(pts),
        "duration_sec": round(pts[-1][0], 2),
        "start_retention_pct": round(pts[0][1], 2),
        "end_retention_pct": round(pts[-1][1], 2),
        "derivatives": derivatives,
        "drop_threshold_pct_per_sec": round(drop_threshold, 3),
        "cliffs": cliffs,
        "rewatch_peaks": rewatch_peaks,
        "summary_cn": summary_cn,
        "suggestions_cn": suggestions_cn,
    }


def _parse_pool_tier(value: Any) -> Optional[float]:
    """解析自然流流量池档位（支持 500/3000/10000+、'3k'、'1万+' 等写法）。"""
    num = _finite_float(value)
    if num is not None and num >= 0.0:
        return num
    if not isinstance(value, str):
        return None
    s = value.strip().lower().replace(",", "").replace(" ", "")
    if not s:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(万|w|k|千)?", s)
    if not m:
        return None
    base = float(m.group(1))
    unit = m.group(2) or ""
    if unit in ("万", "w"):
        base *= 10000.0
    elif unit in ("k", "千"):
        base *= 1000.0
    return base if math.isfinite(base) else None


def classify_organic_pool_tier(views: float) -> int:
    """将自然流播放量映射至常见阶梯流量池（500 / 3000 / 10000 / 50000 / 100000）。"""
    v = float(views or 0.0)
    if v >= 100000:
        return 100000
    if v >= 50000:
        return 50000
    if v >= 10000:
        return 10000
    if v >= 3000:
        return 3000
    if v >= 500:
        return 500
    return 200


def _extract_uplift_metric_value(record: Dict[str, Any], metric_name: str) -> Optional[float]:
    """从扁平指标字典或完整快照记录中提取指定 Relative Uplift 核心指标值并统一标度。"""
    if not isinstance(record, dict):
        return None
    metrics_map = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}

    def _from_ratio_node(node: Any) -> Optional[float]:
        if isinstance(node, dict) and "numerator" in node and "denominator" in node:
            num = _finite_float(node.get("numerator"))
            den = _finite_float(node.get("denominator"))
            if num is not None and den is not None and den > 0.0:
                return num / den
            return None
        return _finite_float(node)

    if metric_name in ("retention_3s", "retention_5s"):
        val = _from_ratio_node(record.get(metric_name))
        if val is None and metric_name in metrics_map:
            val = _from_ratio_node(metrics_map.get(metric_name))
        if val is None:
            return None
        if 1.0 < val <= 100.0:
            val = val / 100.0
        return val if val >= 0.0 else None

    if metric_name == "avg_watch_ratio":
        val = _from_ratio_node(record.get("avg_watch_ratio"))
        if val is None and "avg_watch_ratio" in metrics_map:
            val = _from_ratio_node(metrics_map.get("avg_watch_ratio"))
        if val is None:
            avg_sec = _finite_float(record.get("avg_watch_sec") or record.get("avg_play_sec"))
            dur_sec = _finite_float(record.get("duration_sec"))
            if avg_sec is not None and dur_sec is not None and dur_sec > 0.0:
                val = avg_sec / dur_sec
        if val is None:
            return None
        if 3.0 < val <= 200.0:
            val = val / 100.0
        return val if val >= 0.0 else None

    if metric_name == "organic_pool_tier":
        val = _parse_pool_tier(record.get("organic_pool_tier"))
        if val is None and "organic_pool_tier" in metrics_map:
            val = _parse_pool_tier(metrics_map.get("organic_pool_tier"))
        if val is None and record.get("organic_views") is not None:
            ov = _finite_float(record.get("organic_views"))
            if ov is not None and ov >= 0.0:
                val = float(classify_organic_pool_tier(ov))
        return val

    if metric_name == "high_intent_per_1k":
        val = _finite_float(record.get("high_intent_per_1k"))
        if val is None and "high_intent_per_1k" in metrics_map:
            val = _finite_float(metrics_map.get("high_intent_per_1k"))
        if val is None:
            # 兼容既有 inquiry_rate / store_visit_rate 分子分母快照，折算为每千次播放高意向人数
            num_sum = 0.0
            den_ref: Optional[float] = None
            for k in ("inquiry_rate", "store_visit_rate"):
                node = metrics_map.get(k)
                if isinstance(node, dict) and "numerator" in node and "denominator" in node:
                    n_v = _finite_float(node.get("numerator"))
                    d_v = _finite_float(node.get("denominator"))
                    if n_v is not None and d_v is not None and d_v > 0.0:
                        num_sum += n_v
                        den_ref = d_v if den_ref is None else max(den_ref, d_v)
            if den_ref is not None and den_ref > 0.0:
                val = (num_sum / den_ref) * 1000.0
        return val if (val is not None and val >= 0.0) else None

    # 其他额外数值型自定义指标兜底
    val = _from_ratio_node(record.get(metric_name))
    if val is None and metric_name in metrics_map:
        val = _from_ratio_node(metrics_map.get(metric_name))
    return val


def _record_sort_timestamp(row: Dict[str, Any]) -> Tuple[int, str]:
    for key in ("published_at", "captured_at", "date"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        try:
            if len(raw) >= 10:
                date.fromisoformat(raw[:10])
                return (1, raw)
        except ValueError:
            continue
    return (0, "")


def compute_relative_uplift(
    current_metrics: Dict[str, Any],
    history_records: List[Dict[str, Any]],
    window: int = 10,
) -> Dict[str, Any]:
    """
    以同账号近 window=10 条历史视频的滚动中位数为基线，计算 5 大核心指标的 Relative Uplift：
    retention_3s / retention_5s / avg_watch_ratio / organic_pool_tier / high_intent_per_1k。

    历史样本不足 3 条时诚实标记 baseline_status="insufficient_history" 且不输出虚报涨跌幅。
    """
    if not isinstance(current_metrics, dict):
        raise ValueError("current_metrics 须为字典")
    eff_window = max(1, int(window))
    min_history = 3

    cur_vid = str(current_metrics.get("video_id") or "").strip()
    cur_plat = str(current_metrics.get("platform") or "").strip().casefold()
    cur_acc = str(current_metrics.get("account") or "").strip()
    cur_track = str(current_metrics.get("track") or "").strip()

    filtered: List[Tuple[int, Dict[str, Any]]] = []
    for idx, row in enumerate(history_records or []):
        if not isinstance(row, dict):
            continue
        if row is current_metrics:
            continue
        r_vid = str(row.get("video_id") or "").strip()
        r_plat = str(row.get("platform") or "").strip().casefold()
        if cur_vid and r_vid and r_vid == cur_vid and (not cur_plat or not r_plat or r_plat == cur_plat):
            continue
        if cur_acc and row.get("account") and str(row.get("account")).strip() != cur_acc:
            continue
        if cur_track and row.get("track") and str(row.get("track")).strip() != cur_track:
            continue
        filtered.append((idx, row))

    # 对同视频多观测窗口（24h/48h）去重保留最大观测窗，防止同条视频重复稀释中位数
    dedup_vid: Dict[Tuple[str, str], Tuple[Tuple[float, str, int], Dict[str, Any]]] = {}
    no_vid_rows: List[Tuple[int, Dict[str, Any]]] = []
    for idx, row in filtered:
        vid = str(row.get("video_id") or "").strip()
        if not vid:
            no_vid_rows.append((idx, row))
            continue
        key = (str(row.get("platform") or "").strip().casefold(), vid)
        obs_h = _finite_float(row.get("observation_hours")) or 0.0
        cap_s = str(row.get("captured_at") or row.get("date") or "")
        rank = (obs_h, cap_s, idx)
        prev = dedup_vid.get(key)
        if prev is None or rank > prev[0]:
            dedup_vid[key] = (rank, row)

    combined: List[Tuple[int, Dict[str, Any]]] = list(no_vid_rows) + [
        (pair[0][2], pair[1]) for pair in dedup_vid.values()
    ]
    has_any_ts = any(_record_sort_timestamp(row)[0] == 1 for _, row in combined)
    if has_any_ts:
        combined.sort(key=lambda item: (_record_sort_timestamp(item[1])[0], _record_sort_timestamp(item[1])[1], item[0]))
    else:
        combined.sort(key=lambda item: item[0])

    window_rows = [row for _, row in combined[-eff_window:]]
    history_used = len(window_rows)

    metric_results: Dict[str, Dict[str, Any]] = {}
    ready_uplifts: List[float] = []
    any_insufficient = False

    for m_name in RELATIVE_UPLIFT_METRICS:
        cur_val = _extract_uplift_metric_value(current_metrics, m_name)
        if cur_val is None:
            continue
        hist_vals: List[float] = []
        for h_row in window_rows:
            hv = _extract_uplift_metric_value(h_row, m_name)
            if hv is not None:
                hist_vals.append(hv)
        sample_n = len(hist_vals)
        if sample_n < min_history:
            any_insufficient = True
            metric_results[m_name] = {
                "label_cn": METRIC_NAMES.get(m_name, m_name),
                "current": round(cur_val, 6),
                "baseline_median": None,
                "history_count": sample_n,
                "relative_uplift_pct": None,
                "baseline_status": "insufficient_history",
            }
            continue

        med_val = float(median(hist_vals))
        if med_val <= 0.0:
            metric_results[m_name] = {
                "label_cn": METRIC_NAMES.get(m_name, m_name),
                "current": round(cur_val, 6),
                "baseline_median": round(med_val, 6),
                "history_count": sample_n,
                "relative_uplift_pct": None,
                "baseline_status": "zero_baseline",
            }
            continue

        uplift_pct = ((cur_val - med_val) / med_val) * 100.0
        ready_uplifts.append(uplift_pct)
        metric_results[m_name] = {
            "label_cn": METRIC_NAMES.get(m_name, m_name),
            "current": round(cur_val, 6),
            "baseline_median": round(med_val, 6),
            "history_count": sample_n,
            "relative_uplift_pct": round(uplift_pct, 2),
            "baseline_status": "ready",
        }

    if history_used < min_history or (metric_results and not ready_uplifts and any_insufficient):
        overall_status = "insufficient_history"
    elif not metric_results:
        overall_status = "no_comparable_metrics"
    elif any_insufficient:
        overall_status = "partial"
    else:
        overall_status = "ready"

    composite = round(sum(ready_uplifts) / len(ready_uplifts), 2) if ready_uplifts else None

    if overall_status == "insufficient_history":
        if history_used < min_history:
            summary_cn = f"同账号可对比历史视频仅 {history_used} 条（少于 {min_history} 条），暂不计算相对涨跌幅，继续积累后再对比。"
        else:
            summary_cn = f"当前指标在同账号历史中有效对照不足 {min_history} 条，暂不计算相对涨跌幅，继续积累后再对比。"
    elif overall_status == "no_comparable_metrics":
        summary_cn = "当前记录暂未包含可对比的核心观看或转化指标。"
    else:
        highlights = [
            f"{info['label_cn']} {info['relative_uplift_pct']:+.1f}%"
            for info in metric_results.values()
            if info.get("relative_uplift_pct") is not None
        ]
        summary_cn = f"对比本账号近 {history_used} 条视频的中位水平：" + "、".join(highlights) + "。"

    return {
        "window": eff_window,
        "min_history_required": min_history,
        "history_count_used": history_used,
        "baseline_status": overall_status,
        "composite_relative_uplift_pct": composite,
        "metrics": metric_results,
        "summary_cn": summary_cn,
    }


def _active_profile(log_dir: Path, track: str) -> Path:
    path = log_dir / f"account_profile_{track}.json"
    if path.is_file():
        return path
    legacy = log_dir / "account_profile.json"
    existing = read_json(legacy) if legacy.is_file() else {}
    if existing and existing.get("track", "store") == track:
        write_json(path, existing)
    else:
        write_json(path, {"track": track, "sample_sufficient": False, "active_candidate": None})
    return path


def generate_weekly_review(log_dir: Path, out_md: Optional[Path] = None, track: Optional[str] = None) -> Dict[str, Any]:
    all_records = load_records(log_dir / "records.jsonl")
    if not all_records:
        raise ValueError("暂无发布记录。")
    if track is None:
        track = Counter(row.get("track", "store") for row in all_records).most_common(1)[0][0]
    records = [row for row in all_records if row.get("track", "store") == track]
    if not records:
        raise ValueError(f"当前轨道 {track} 暂无发布记录。")
    out_md = out_md or log_dir / f"weekly_review_{track}.md"

    def captured_date(row: Dict[str, Any]) -> date:
        value = str(row.get("captured_at") or row.get("date") or "")
        if not value:
            return date.min
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return date.min

    dated = [row for row in records if captured_date(row) != date.min]
    last_day = max((captured_date(row) for row in dated), default=date.today())
    first_day = last_day - timedelta(days=6)
    recent_raw = [row for row in records if first_day <= captured_date(row) <= last_day]

    # 同视频多观测窗口（如 24h + 48h）按最新/最大观测窗去重聚合，避免同一条视频被重复计数或重复输出掉点诊断
    dedup_map: Dict[tuple[str, str], tuple[tuple[float, str, int], Dict[str, Any]]] = {}
    recent: List[Dict[str, Any]] = []
    for idx_r, row in enumerate(recent_raw):
        vid = str(row.get("video_id") or "").strip()
        if not vid:
            recent.append(row)
            continue
        plat_k = str(row.get("platform") or "").strip().casefold()
        dedup_k = (plat_k, vid)
        try:
            obs_h = float(row.get("observation_hours") or 0.0)
        except (TypeError, ValueError):
            obs_h = 0.0
        cap_s = str(row.get("captured_at") or row.get("date") or "")
        rank = (obs_h, cap_s, idx_r)
        prev = dedup_map.get(dedup_k)
        if prev is None or rank > prev[0]:
            dedup_map[dedup_k] = (rank, row)
    recent.extend(pair[1] for pair in sorted(dedup_map.values(), key=lambda x: x[0][2]))

    cohorts: dict[tuple[str, float, str, int], dict[str, list[int]]] = {}
    cohort_video_ids: dict[tuple[str, float, str, int], set[str]] = {}
    for row in recent:
        if not row.get("metrics"):
            continue
        sk = snapshot_key(row)
        if not sk or len(sk) != 3 or sk[0] == "legacy" or row.get("duration_sec") is None or not row.get("traffic_source"):
            continue
        platform, video_id, hours = sk
        band = int(float(row["duration_sec"]) // 15) * 15
        group = (platform, hours, str(row["traffic_source"]), band)
        totals = cohorts.setdefault(group, {})
        cohort_video_ids.setdefault(group, set()).add(video_id)
        for name, values in row["metrics"].items():
            if not isinstance(values, dict) or "numerator" not in values or "denominator" not in values:
                continue
            count = totals.setdefault(name, [0, 0])
            count[0] += values["numerator"]
            count[1] += values["denominator"]

    active_path = _active_profile(log_dir, track)
    profile = read_json(active_path)
    candidates = refresh_candidates(log_dir, records, track)
    diagnoses: List[Dict[str, Any]] = []
    out_of_bounds_drops: List[str] = []
    seen_diag_keys: set[tuple[str, str]] = set()
    curve_diagnoses: List[Dict[str, Any]] = []
    for row in recent:
        item = diagnose_edl_drop_off(row)
        if item is not None:
            dk = (str(row.get("platform") or "").strip().casefold(), str(row.get("video_id") or row.get("title") or ""))
            if dk not in seen_diag_keys:
                seen_diag_keys.add(dk)
                diagnoses.append(item)
        elif row.get("drop_off_sec") is not None and row.get("edl_path"):
            ep = Path(str(row["edl_path"]))
            if ep.is_file():
                try:
                    edl_obj = json.loads(ep.read_text(encoding="utf-8"))
                    _, upper_b = _edl_bounds(edl_obj)
                    t_d = float(row["drop_off_sec"])
                    if not math.isfinite(t_d) or t_d < 0.0 or (upper_b > 0.0 and t_d > upper_b + 1e-6):
                        out_of_bounds_drops.append(
                            f"《{row.get('title', '未命名')}》记录的滑走时间点 {t_d:.2f} 秒超出成片总时长（{upper_b:.2f} 秒），已跳过未瞎猜镜头"
                        )
                except Exception:
                    pass

        raw_curve = row.get("retention_curve") if row.get("retention_curve") is not None else row.get("retention_series")
        if raw_curve is not None:
            edl_p = Path(str(row["edl_path"])) if row.get("edl_path") else None
            ae_p = Path(str(row["audio_events_path"])) if row.get("audio_events_path") else (
                edl_p.parent / "03_audio_events.json" if edl_p is not None else None
            )
            pkg_p = Path(str(row["packaging_path"])) if row.get("packaging_path") else (
                edl_p.parent / "06_packaging.json" if edl_p is not None else None
            )
            try:
                c_diag = diagnose_retention_curve(
                    raw_curve,
                    edl=edl_p,
                    audio_events=ae_p,
                    packaging=pkg_p,
                    top_k=3,
                )
                curve_diagnoses.append({
                    "video_id": str(row.get("video_id") or ""),
                    "title": str(row.get("title") or "未命名"),
                    **c_diag,
                })
            except Exception:
                pass

    # 为本期每条视频计算相对同轨道前序历史近 10 条中位数的 Relative Uplift
    indexed_records = list(enumerate(records))
    indexed_records.sort(key=lambda item: (_record_sort_timestamp(item[1])[0], _record_sort_timestamp(item[1])[1], item[0]))
    ordered_records = [row for _, row in indexed_records]
    relative_uplifts: List[Dict[str, Any]] = []
    for row in recent:
        row_ts = _record_sort_timestamp(row)
        row_vid = str(row.get("video_id") or "").strip()
        prior_rows: List[Dict[str, Any]] = []
        for cand in ordered_records:
            if cand is row:
                break
            c_vid = str(cand.get("video_id") or "").strip()
            if row_vid and c_vid and c_vid == row_vid:
                continue
            c_ts = _record_sort_timestamp(cand)
            if row_ts[0] == 1 and c_ts[0] == 1 and c_ts[1] > row_ts[1]:
                continue
            prior_rows.append(cand)
        uplift = compute_relative_uplift(row, prior_rows, window=10)
        if uplift["metrics"]:
            relative_uplifts.append({
                "video_id": row_vid,
                "title": str(row.get("title") or "未命名"),
                **uplift,
            })

    lines = [
        f"# {'门店' if track == 'store' else '博主'}运营周复盘",
        "",
        f"统计日期：{first_day.isoformat()} 至 {last_day.isoformat()}，共整理 {len(recent)} 条已发布视频的后台数据。",
        "",
        "## 按相同发布条件分组的表现",
        "",
    ]
    if not cohorts:
        lines.append("本期还缺少带完整观看与转化人数的数据记录，历史手填记录已为你保留查阅。")
    for (platform, hours, traffic, band), metrics in sorted(cohorts.items()):
        units = len(cohort_video_ids[(platform, hours, traffic, band)])
        plat_zh = PLATFORM_NAMES.get(str(platform).casefold(), str(platform))
        traf_zh = TRAFFIC_SOURCE_NAMES.get(str(traffic).casefold(), str(traffic))
        lines.append(f"- {plat_zh} · 发布后 {hours:g} 小时 · {traf_zh} · 片长 {band}–{band + 15} 秒 · 共 {units} 条")
        for name, (numerator, denominator) in sorted(metrics.items()):
            label = METRIC_NAMES.get(name, name)
            if denominator > 0:
                lines.append(f"  - {label}：{numerator}/{denominator}（{numerator / denominator:.2%}）")
            else:
                lines.append(f"  - {label}：{numerator}/{denominator}（分母为 0，暂不计算比例）")
    if relative_uplifts:
        lines.extend(["", "## 对比自己近 10 条历史中位表现", ""])
        ready_items = [u for u in relative_uplifts if u.get("baseline_status") in ("ready", "partial")]
        if not ready_items:
            lines.append("- 同账号历史可对比视频还不足 3 条，暂不计算相对涨跌幅，避免拿一两条波动误报暴涨。")
        else:
            for item in ready_items:
                ready_ms = [m for m in item["metrics"].values() if m.get("relative_uplift_pct") is not None]
                parts = [f"{m['label_cn']} {m['relative_uplift_pct']:+.1f}%" for m in ready_ms]
                if parts:
                    eff_n = max(int(m.get("history_count") or 0) for m in ready_ms)
                    lines.append(
                        f"- 《{item['title']}》（对照近 {eff_n} 条有效历史中位基线）：{' · '.join(parts)}"
                    )
    tagged_rows = [row for row in recent if str(row.get("attribution_code") or "").strip()]
    if tagged_rows:
        lines.extend(["", "## 已关联出片归因码的视频", ""])
        for row in tagged_rows:
            plat_zh = PLATFORM_NAMES.get(str(row.get("platform") or "").casefold(), str(row.get("platform") or ""))
            lines.append(
                f"- `{row['attribution_code']}` · 《{row.get('title', '未命名')}》"
                + (f"（{plat_zh}）" if plat_zh else "")
            )
    if diagnoses or out_of_bounds_drops:
        lines.extend(["", "## 观众滑走最集中的画面时间点（建议下次优先改这里）", ""])
        role_labels = {
            "a_roll": "真人出镜说话",
            "code_broll": "代码动效/图解卡画面",
            "b_roll": "特写/补拍画面",
        }
        for item in diagnoses:
            role_zh = role_labels.get(str(item.get("track_role") or ""), "特写/补拍画面")
            purpose_cn = plain_cn_clip_purpose(item.get("purpose"), item.get("track_role")) or "展示画面"
            lines.append(
                f"- 《{item['title']}》第 {item['drop_off_sec']:.1f} 秒滑走最多"
                f"（对应镜头 {item['clip_span']}，{role_zh}·{purpose_cn}，当时正在讲：「{item['sentence_text']}」）"
            )
        for alert_s in out_of_bounds_drops:
            lines.append(f"- {alert_s}")
    if curve_diagnoses:
        lines.extend(["", "## 逐秒观看留存拐点诊断（哪里划走最多、哪里反复回看）", ""])
        for c_item in curve_diagnoses:
            lines.append(f"- 《{c_item['title']}》：{c_item['summary_cn']}")
            for cliff in c_item.get("cliffs") or []:
                lines.append(f"  - 流失拐点 #{cliff['rank']}（第 {cliff['sec']:.1f} 秒，单秒掉 {cliff['drop_pct']:.1f} 个百分点）：{cliff['suggestion_cn']}")
            for peak in c_item.get("rewatch_peaks") or []:
                lines.append(f"  - 回看亮点 #{peak['rank']}（第 {peak['sec']:.1f} 秒，回升 {peak['rebound_pct']:.1f} 个百分点）：{peak['suggestion_cn']}")
    lines.extend([
        "",
        "## 对比测试与下次沿用设置",
        "",
        "> 提醒：单条视频的涨跌受当天话题和推荐池波动影响很大，只有凑够多条同条件视频、效果稳稳高出一截时，系统才会建议把它变成你的固定做法。",
        "",
    ])
    active_ver = profile.get("active_candidate")
    lines.append(f"- 当前沿用的剪辑习惯：{'已按实测胜出方案自动记住（编号 ' + str(active_ver)[:8] + '）' if active_ver else '沿用默认设置'}")
    if not candidates:
        lines.append("- 目前还没有正在跑的对比测试。")
    statuses = {"CANDIDATE": "效果稳稳高出一截，可以放心采纳", "INCONCLUSIVE": "目前差距还不明显，建议再观察", "INSUFFICIENT": "对比的视频条数还不够，继续积累"}
    for candidate in candidates:
        counts = candidate["units"]
        short_cid = str(candidate["candidate_id"])[:8]
        line = (f"- 测试项「{candidate['plan']['id']}」 · {statuses[candidate['status']]} · "
                f"旧做法 {counts['control']} 条 vs 新做法 {counts['variant']} 条（方案号 {short_cid}）")
        if "effect" in candidate:
            low, high = candidate["interval_95"]
            line += f" · 平均变化 {candidate['effect']:+.2%}（波动范围 {low:+.2%} ~ {high:+.2%}）"
        if candidate["plan"]["design"] == "matched":
            line += " · 同题配对对比"
        lines.append(line)
    lines.append("")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines), encoding="utf-8")
    print(f"[content_log] 复盘 {out_md} · 当前配置 {active_path}")
    return {
        "track": track, "record_count": len(records), "weekly_record_count": len(recent),
        "account_profile_json": str(active_path.resolve()), "weekly_review_md": str(out_md.resolve()),
        "drop_diagnoses": diagnoses, "curve_diagnoses": curve_diagnoses,
        "relative_uplifts": relative_uplifts, "candidates": candidates,
        "attribution_codes": [str(r["attribution_code"]) for r in tagged_rows],
    }


def _load_json_or_inline(raw: str) -> Any:
    text = str(raw or "").strip()
    if text.startswith(("{", "[")):
        return json.loads(text)
    return read_json(Path(text))


def main() -> None:
    parser = argparse.ArgumentParser(description="content-log 微观留存诊断与账号参数基因库复盘")
    parser.add_argument("--log-dir", help="content-log 存储目录（未传时可配 --account 自动隔离）")
    parser.add_argument("--account", help="账号标识，自动定位该账号专属 content-log/")
    parser.add_argument("--track", choices=["store", "creator"], help="按赛道轨道隔离计算基线与账号参数档案")
    parser.add_argument("--workspace-root", help="可选：自定义专属工作区根目录")
    parser.add_argument("--edl", type=Path, help="可选：配合 --diagnose-curve 传入 04_edl.json")
    parser.add_argument("--audio-events", type=Path, help="可选：配合 --diagnose-curve 传入 03_audio_events.json")
    parser.add_argument("--packaging", type=Path, help="可选：配合 --diagnose-curve 传入 06_packaging.json")
    parser.add_argument("--top-k", type=int, default=3, help="可选：留存曲线诊断提取 Top-K 拐点数（默认 3）")
    parser.add_argument("--window", type=int, default=10, help="可选：滚动中位数窗口大小（默认 10）")
    parser.add_argument("--model", choices=["auto", "rate", "uplift"], default="auto", help="可选：贝叶斯评估模型类型")
    parser.add_argument("--prior-strength", type=float, default=None, help="可选：经验贝叶斯共享先验强度")
    parser.add_argument("--seed", type=int, default=42, help="可选：Thompson Sampling 随机种子（默认 42）")
    parser.add_argument("--slots", type=int, default=3, help="可选：每周发片推荐槽位数（默认 3）")
    input_group = parser.add_mutually_exclusive_group()
    input_group.add_argument("--add-json", help="追加一条发布后台数据 JSON 字符串或文件")
    input_group.add_argument("--register-plan", type=Path, help="在发布前登记对照规则")
    input_group.add_argument("--replay-plan", type=Path, help="用历史数据回放，不生成可启用版本")
    input_group.add_argument("--activate-candidate", help="复核后启用达到门槛的版本")
    input_group.add_argument("--diagnose-curve", help="对逐秒留存曲线 JSON 字符串或文件执行多拐点反查诊断")
    input_group.add_argument("--relative-uplift", help="针对当前视频指标 JSON 相对同账号近 N 条中位数计算 Relative Uplift")
    input_group.add_argument("--bayesian-eval", help="对各创意实验臂 JSON 运行分层共轭贝叶斯评估")
    input_group.add_argument("--recommend-next", help="按 Thompson Sampling 推荐下一轮待测臂与本周 3 条排期")
    input_group.add_argument("--demo", action="store_true", help="在独立目录内生成示例数据与复盘")
    args = parser.parse_args()

    if args.diagnose_curve:
        curve_raw = _load_json_or_inline(args.diagnose_curve)
        result = diagnose_retention_curve(
            curve_raw,
            edl=args.edl,
            audio_events=args.audio_events,
            packaging=args.packaging,
            top_k=args.top_k,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.bayesian_eval:
        payload = _load_json_or_inline(args.bayesian_eval)
        model_req = args.model
        if isinstance(payload, dict) and "arms" in payload and isinstance(payload["arms"], (dict, list)):
            arms_data = payload["arms"]
            if model_req == "auto" and payload.get("model") in ("rate", "uplift"):
                model_req = str(payload["model"])
        else:
            arms_data = payload
        eff_mode = _infer_bayesian_mode(arms_data) if model_req == "auto" else model_req
        if eff_mode == "rate":
            res = evaluate_bayesian_rate_arms(
                arms_data,
                prior_strength=6.0 if args.prior_strength is None else args.prior_strength,
                seed=args.seed,
            )
        else:
            res = evaluate_bayesian_uplift_arms(
                arms_data,
                prior_strength=3.0 if args.prior_strength is None else args.prior_strength,
                seed=args.seed,
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.recommend_next:
        payload = _load_json_or_inline(args.recommend_next)
        res = recommend_next_arm(
            payload,
            mode=args.model,
            seed=args.seed,
            prior_strength=args.prior_strength,
            slots=args.slots,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.log_dir:
        log_dir = Path(args.log_dir)
    else:
        ws = resolve_workspace_paths(
            account=args.account or "default",
            workspace_root=Path(args.workspace_root) if args.workspace_root else None,
        )
        log_dir = ws["content_log_dir"]

    if args.relative_uplift:
        cur_metrics = _load_json_or_inline(args.relative_uplift)
        if args.track and "track" not in cur_metrics:
            cur_metrics["track"] = args.track
        all_hist = load_records(log_dir / "records.jsonl")
        if args.track:
            all_hist = [r for r in all_hist if r.get("track", "store") == args.track]
        result = compute_relative_uplift(cur_metrics, all_hist, window=args.window)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.register_plan:
        print(register_plan(log_dir, read_json(args.register_plan)))
        return
    if args.replay_plan:
        result = evaluate_plan(read_json(args.replay_plan), load_records(log_dir / "records.jsonl"), None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.activate_candidate:
        print(activate_candidate(log_dir, load_records(log_dir / "records.jsonl"), args.activate_candidate))
        return
    if args.demo:
        demo_track = args.track or "store"
        demo_root = log_dir.parent / "review-demos"
        demo_root.mkdir(parents=True, exist_ok=True)
        log_dir = Path(tempfile.mkdtemp(prefix=f"{demo_track}-", dir=demo_root))
        demo_rows = CREATOR_DEMO_RECORDS if demo_track == "creator" else DEMO_RECORDS
        for r in demo_rows:
            append_record(log_dir, dict(r))
        generate_weekly_review(log_dir, track=demo_track)
        return
    elif args.add_json:
        if args.add_json.lstrip().startswith("{"):
            rec = json.loads(args.add_json)
        else:
            rec = read_json(Path(args.add_json))
        if args.track:
            if rec.get("track", args.track) != args.track:
                parser.error("数据中的 track 与 --track 不一致。")
            rec["track"] = args.track
        append_record(log_dir, rec)

    generate_weekly_review(log_dir, track=args.track)


if __name__ == "__main__":
    main()
