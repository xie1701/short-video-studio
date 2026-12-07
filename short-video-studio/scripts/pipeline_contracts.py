#!/usr/bin/env python3
"""
[流水线阶段契约与类型校验器 · pipeline_contracts.py]

替代 `pipeline-schemas.md` 与 `element-causality-schema.md` 中可机械化的结构说明，
以 TypedDict + 确定性校验器强制约束 00~10 关键中间产物与元素因果表结构完整性。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypedDict


class DerivedConstraintsDoc(TypedDict, total=False):
    no_flower_text: bool
    no_sfx: bool
    calm_pacing: bool
    max_duration_sec: int
    prefer_broll_boost: bool


class DurationAndFaceDoc(TypedDict):
    target_duration_band: str
    face_mode: str


class PlatformAndRefDoc(TypedDict):
    platform: str
    reference_vibe: str


class CreativeBriefDoc(TypedDict, total=False):
    version: int
    step: str
    updated_at: str
    track: str
    industry: str
    topic: str
    offer: str
    goal: str
    audience: str
    tone: str
    duration_and_face: DurationAndFaceDoc
    platform_and_ref: PlatformAndRefDoc
    taboos: List[str]
    derived_constraints: DerivedConstraintsDoc
    account_prefs_applied: bool


class InventoryDoc(TypedDict, total=False):
    items: List[Dict[str, Any]]
    source_dir: str
    total_clips: int


class SentenceEventDoc(TypedDict, total=False):
    id: str
    text: str
    start_sec: float
    end_sec: float
    start_frame: int
    end_frame: int
    keywords: List[str]
    words: List[Dict[str, Any]]


class AudioEventsDoc(TypedDict, total=False):
    fps: int
    sample_rate: int
    locked_duration_sec: float
    locked_duration_frames: int
    bgm: Dict[str, Any]
    sentences: List[SentenceEventDoc]
    events: List[Dict[str, Any]]
    cut_events: List[Dict[str, Any]]


class DirectorPlanDoc(TypedDict, total=False):
    step: str
    style_id: str
    theme_profile: Optional[str]
    acts: List[Dict[str, Any]]
    gbro_cover_spec: Dict[str, Any]
    cover_copy: Dict[str, Any]


class EdlClipDoc(TypedDict, total=False):
    clip_id: str
    track_role: str
    role: str
    media_path: str
    source_in_sec: float
    source_out_sec: float
    timeline_in_sec: float
    timeline_out_sec: float
    timeline_in_frame: int
    timeline_out_frame: int
    j_cut_lead_frames: int


class EdlDoc(TypedDict, total=False):
    fps: int
    style_id: str
    total_duration_sec: float
    total_frames: int
    clips: List[EdlClipDoc]
    window_audit: Dict[str, Any]


class SubtitlesDoc(TypedDict, total=False):
    fps: int
    style_id: str
    events: List[Dict[str, Any]]
    segments: List[Dict[str, Any]]


class PackagingDoc(TypedDict, total=False):
    style_id: str
    sfx_mode: str
    sfx_events: List[Dict[str, Any]]
    sfx_cues: List[Dict[str, Any]]
    visual_elements: List[Dict[str, Any]]
    creative_brief_applied: Optional[Dict[str, Any]]


class QaCheckItemDoc(TypedDict, total=False):
    id: str
    name: str
    status: str
    value: Any
    threshold: Any


class QaReportDoc(TypedDict, total=False):
    all_passed: bool
    checks: List[QaCheckItemDoc]
    blackbox_checks: Dict[str, Any]


class ElementCausalityEntry(TypedDict, total=False):
    present: bool
    absent_reason: Optional[str]
    why_appears: Optional[Dict[str, Any]]
    value_drivers: Optional[List[Dict[str, Any]]]
    scope: Optional[Dict[str, Any]]
    affects: Optional[List[Dict[str, Any]]]
    limits: Optional[List[Dict[str, Any]]]
    coupling: Optional[List[Dict[str, Any]]]


STAGE_FILE_MAP: Dict[str, str] = {
    "00_inventory": "00_inventory.json",
    "00_creative_brief": "00_creative_brief.json",
    "03_audio_events": "03_audio_events.json",
    "03b_director_plan": "03b_director_plan.json",
    "04_edl": "04_edl.json",
    "05_subtitles": "05_subtitles.json",
    "06_packaging": "06_packaging.json",
    "10_qa_report": "10_qa_report.json",
}

AUDIO_EVENT_TYPES: Tuple[str, ...] = (
    "sentence_start",
    "sentence_end",
    "keyword_accent",
    "stress",
    "pause_start",
    "pause_end",
    "bgm_downbeat",
    "bgm_section",
    "sfx_cue",
    "beat",
    "downbeat",
    "cut",
)

EXPECTED_STYLE_IDS: Tuple[str, ...] = tuple(f"style_{i:02d}" for i in range(1, 25))
CAUSALITY_ELEMENT_REQUIRED_KEYS: Tuple[str, ...] = (
    "present",
    "absent_reason",
    "why_appears",
    "value_drivers",
    "scope",
    "affects",
    "limits",
    "coupling",
)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def validate_stage_artifact(stage: str, payload: Any) -> List[str]:
    """校验流水线单个 JSON 阶段产物的结构与核心不变量，返回错误列表（空列表即合格）。"""
    errors: List[str] = []
    if not isinstance(payload, dict):
        return [f"{stage}: 顶层必须是 JSON object (dict)"]

    norm_stage = stage.removesuffix(".json")
    if norm_stage == "00_inventory":
        if not isinstance(payload.get("items"), list):
            errors.append("00_inventory: 缺少 list 类型字段 items")

    elif norm_stage == "00_creative_brief":
        for key in ("goal", "tone", "duration_and_face", "platform_and_ref", "derived_constraints"):
            if key not in payload:
                errors.append(f"00_creative_brief: 缺少必填字段 {key}")
        dc = payload.get("derived_constraints")
        if dc is not None and not isinstance(dc, dict):
            errors.append("00_creative_brief: derived_constraints 必须是 dict")
        elif isinstance(dc, dict):
            for bkey in ("no_flower_text", "no_sfx", "calm_pacing", "prefer_broll_boost"):
                if bkey in dc and not isinstance(dc[bkey], bool):
                    errors.append(f"00_creative_brief: derived_constraints.{bkey} 必须是 bool")
            if "max_duration_sec" in dc and not _is_number(dc["max_duration_sec"]):
                errors.append("00_creative_brief: derived_constraints.max_duration_sec 必须是数值")

    elif norm_stage == "03_audio_events":
        dur = payload.get("locked_duration_sec")
        if not _is_number(dur) or float(dur) <= 0.0:
            errors.append("03_audio_events: locked_duration_sec 必须 > 0")
        sentences = payload.get("sentences")
        if not isinstance(sentences, list):
            errors.append("03_audio_events: 缺少 list 类型字段 sentences")
        else:
            prev_start = -1e-6
            for idx, sent in enumerate(sentences):
                if not isinstance(sent, dict):
                    errors.append(f"03_audio_events: sentences[{idx}] 必须是 dict")
                    continue
                st, en = sent.get("start_sec"), sent.get("end_sec")
                if not (_is_number(st) and _is_number(en)):
                    errors.append(f"03_audio_events: sentences[{idx}] 缺少数值型 start_sec/end_sec")
                    continue
                if float(st) < 0 or float(en) < float(st):
                    errors.append(f"03_audio_events: sentences[{idx}] 时间区间非法 ({st}..{en})")
                if float(st) + 1e-4 < prev_start:
                    errors.append(f"03_audio_events: sentences[{idx}] 起始时间倒退 ({st} < {prev_start})")
                prev_start = float(st)

    elif norm_stage == "03b_director_plan":
        if not isinstance(payload.get("acts"), list):
            errors.append("03b_director_plan: 缺少 list 类型字段 acts")

    elif norm_stage == "04_edl":
        fps = payload.get("fps")
        if not _is_number(fps) or int(fps) <= 0:
            errors.append("04_edl: fps 必须 > 0")
        clips = payload.get("clips")
        if not isinstance(clips, list) or not clips:
            errors.append("04_edl: clips 必须是非空 list")
        else:
            for idx, clip in enumerate(clips):
                if not isinstance(clip, dict):
                    errors.append(f"04_edl: clips[{idx}] 必须是 dict")
                    continue
                t_in = clip.get("timeline_in_frame")
                t_out = clip.get("timeline_out_frame")
                if t_in is not None and t_out is not None:
                    if not (isinstance(t_in, int) and isinstance(t_out, int)) or t_out <= t_in:
                        errors.append(f"04_edl: clips[{idx}] 帧范围非法 ({t_in}..{t_out})")
                s_in = clip.get("source_in_sec")
                s_out = clip.get("source_out_sec")
                if _is_number(s_in) and _is_number(s_out) and float(s_out) < float(s_in):
                    errors.append(f"04_edl: clips[{idx}] 源时间区间倒置 ({s_in}..{s_out})")

    elif norm_stage == "05_subtitles":
        if not isinstance(payload.get("events"), list) and not isinstance(payload.get("segments"), list):
            errors.append("05_subtitles: 必须包含 list 类型字段 events 或 segments")

    elif norm_stage == "06_packaging":
        if not isinstance(payload.get("visual_elements"), list):
            errors.append("06_packaging: 缺少 list 类型字段 visual_elements")
        if not isinstance(payload.get("sfx_events"), list) and not isinstance(payload.get("sfx_cues"), list):
            errors.append("06_packaging: 必须包含 list 类型字段 sfx_events 或 sfx_cues")

    elif norm_stage == "10_qa_report":
        checks = payload.get("checks")
        if not isinstance(checks, list):
            errors.append("10_qa_report: 缺少 list 类型字段 checks")
        else:
            valid_states = {"PASS", "FAIL", "SKIPPED_UNAVAILABLE", "WARN"}
            for idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    errors.append(f"10_qa_report: checks[{idx}] 必须是 dict")
                    continue
                st = str(chk.get("status") or "").upper()
                if st not in valid_states:
                    errors.append(f"10_qa_report: checks[{idx}] 状态非法 {st!r}")
    else:
        errors.append(f"未知阶段名称: {stage!r}")

    return errors


def validate_element_causality_doc(doc: Any) -> List[str]:
    """校验元素因果真值 JSON（style_element_causality.json）的 24 套风格与单元素必填结构。"""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return ["element_causality: 顶层必须是 JSON object"]
    styles = doc.get("styles")
    if not isinstance(styles, dict):
        return ["element_causality: 缺少 dict 类型字段 styles"]
    for sid in EXPECTED_STYLE_IDS:
        node = styles.get(sid)
        if not isinstance(node, dict):
            errors.append(f"element_causality: 缺少风格 {sid}")
            continue
        elems = node.get("elements")
        if not isinstance(elems, dict) or not elems:
            errors.append(f"element_causality: {sid} 缺少非空 elements")
            continue
        for ekey, eval_obj in elems.items():
            if not isinstance(eval_obj, dict):
                errors.append(f"element_causality: {sid}.{ekey} 必须是 dict")
                continue
            for req in CAUSALITY_ELEMENT_REQUIRED_KEYS:
                if req not in eval_obj:
                    errors.append(f"element_causality: {sid}.{ekey} 缺少必填字段 {req}")
            if eval_obj.get("present") is False and not eval_obj.get("absent_reason"):
                errors.append(f"element_causality: {sid}.{ekey} present=False 时必须填写 absent_reason")
    return errors


def validate_pipeline_dir(pipeline_dir: Path) -> Dict[str, List[str]]:
    """扫描 pipeline 目录中存在的标准阶段产物并逐一运行契约校验。"""
    pdir = Path(pipeline_dir)
    report: Dict[str, List[str]] = {}
    for stage, fname in STAGE_FILE_MAP.items():
        fpath = pdir / fname
        if not fpath.is_file():
            continue
        try:
            payload = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception as exc:
            report[stage] = [f"{fname}: JSON 解析失败 ({exc})"]
            continue
        errs = validate_stage_artifact(stage, payload)
        if errs:
            report[stage] = errs
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="校验流水线阶段产物或元素因果规则表结构契约")
    parser.add_argument("--pipeline-dir", help="待校验的 pipeline 目录路径")
    parser.add_argument("--check-causality", action="store_true", help="校验仓内 style_element_causality.json")
    args = parser.parse_args()

    exit_code = 0
    if args.check_causality:
        causality_path = (
            Path(__file__).resolve().parent.parent
            / "assets"
            / "style_spectrum"
            / "style_element_causality.json"
        )
        doc = json.loads(causality_path.read_text(encoding="utf-8"))
        errs = validate_element_causality_doc(doc)
        if errs:
            for e in errs[:20]:
                print(f"[FAIL] {e}", file=sys.stderr)
            exit_code = 1
        else:
            print(f"[contracts] PASS: {causality_path.name} ({len(doc.get('styles') or {})} styles)")

    if args.pipeline_dir:
        rep = validate_pipeline_dir(Path(args.pipeline_dir))
        if rep:
            for st, errs in rep.items():
                for e in errs:
                    print(f"[FAIL] {st}: {e}", file=sys.stderr)
            exit_code = 1
        else:
            print(f"[contracts] PASS: {args.pipeline_dir}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
