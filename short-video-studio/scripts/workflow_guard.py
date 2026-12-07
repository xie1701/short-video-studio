#!/usr/bin/env python3
"""
[协作闸门、风格复刻洁净室与完工自动清理守卫]
四合一高内聚模块，严守 KISS 不碎拆：
1. record-stop / audit-stops : 3 必停点打扰审计账本 (stop1_script / stop2_blind_audio / stop3_final，预算=3)
2. lock / verify / approve-final : 方案指纹哈希锁 (approval_lock.json) + 双态人工签字 (MACHINE_PASS_PENDING_HUMAN -> APPROVED)
3. replication-diff : 风格复刻洁净室 (DCT pHash <= 6 禁画面复用 + 12字OCR禁文案照搬) + 7 维客观偏差 + 乱序 A/B/C 盲测页
4. tidy : 完工后一键同步成品至 out/ 并彻底清理全部无用过程临时文件（确保自包含导出工程零断链）
"""

from __future__ import annotations

import argparse
import hashlib
import html
import inspect
import json
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    ASSETS_DIR,
    DEFAULT_FPS,
    LEAK_REGEX_PATTERNS,
    SCENE_CUT_THRESHOLD,
    SUBTITLE_DEFAULT_Y_CENTER,
    compute_bt709_luma,
    default_style_id,
    estimate_task_eta,
    ffprobe_media,
    find_bin,
    find_commercial_font,
    load_style_applied,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    parse_fps,
    read_json,
    run_cmd,
    sha256_file,
    sync_deliverable_or_tree_file,
    write_json,
)
from platform_probe import fps_mode_args

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from step2_transcribe import _clean_zh_text
from step3_lock_audio import detect_bgm_beats
from vision_inspector import inspect_images

INTERACTION_MODES: Tuple[str, ...] = ("guided", "balanced", "autopilot")
DEFAULT_INTERACTION_MODE = "balanced"
INTERACTION_MODE_LABELS_CN: Dict[str, str] = {
    "guided": "引导共创（随时多轮细磨，关键预期逐项对齐）",
    "balanced": "均衡省心（关键里程碑确认，最多 3 次打扰）",
    "autopilot": "全自动直出（极简打扰，最多 1 次确认直接出片）",
}

DIALOGUE_STAGES: Tuple[str, ...] = (
    "briefing",
    "topic_pick",
    "scripting",
    "audio_check",
    "styling",
    "storyboard",
    "hook_sample",
    "final_review",
    "approved",
)
DIALOGUE_STAGE_LABELS_CN: Dict[str, str] = {
    "briefing": "对齐创作目标单",
    "topic_pick": "三选一敲定本集选题",
    "scripting": "打磨口播文案与拍法",
    "audio_check": "试听声音与节奏",
    "styling": "挑选顺眼的画面风格",
    "storyboard": "核对分镜故事板",
    "hook_sample": "先看开头 6 秒真效果试样",
    "final_review": "核对高清成片与封面",
    "approved": "全部确认收工可发布",
}

LEGACY_STOP_TYPES: Tuple[str, ...] = ("stop1_script", "stop2_blind_audio", "stop3_final")
STOP_TYPES: Tuple[str, ...] = (
    "stop0_brief",
    "stop1_script",
    "stop1b_storyboard",
    "stop2_blind_audio",
    "stop2_audio_or_shot",
    "stop2b_hook_sample",
    "stop3_final",
)
GUIDED_ALIGNMENT_STOP_TYPES: Tuple[str, ...] = (
    "stop0_brief",
    "stop1_script",
    "stop1b_storyboard",
    "stop2b_hook_sample",
)
STOP_TYPE_LABELS_CN: Dict[str, str] = {
    "stop0_brief": "创作目标沟通",
    "stop1_script": "文案与方向确认",
    "stop1b_storyboard": "分镜故事板确认",
    "stop2_blind_audio": "声音与节奏试听",
    "stop2_audio_or_shot": "声音与镜头确认",
    "stop2b_hook_sample": "开头真效果试样确认",
    "stop3_final": "成片与封面终审",
}
USER_TYPES = (
    "store_from_zero",
    "creator_talking",
    "footage_organizer",
    "faceless_visual",
    "post_review",
)
BUDGET = 3
AUTOPILOT_BUDGET = 1
LOCK_FILENAME = "approval_lock.json"
MULTIMODAL_AUDIT_FILENAME = "10_multimodal_audit.json"
MULTIMODAL_AUDIT_PREVIEW_FILENAME = "10_audit_preview.mp4"
MULTIMODAL_REDLINE_KEYS: Tuple[str, ...] = (
    "same_scene_consistency",
    "lip_sync_authenticity",
    "text_visual_emotion_match",
    "frame_cleanliness",
    "pacing_matches_theme",
)
MULTIMODAL_REDLINE_LABELS: Dict[str, str] = {
    "same_scene_consistency": "同场一致性",
    "lip_sync_authenticity": "真假口型检查",
    "text_visual_emotion_match": "文图与情绪匹配",
    "frame_cleanliness": "画面干净度",
    "pacing_matches_theme": "节奏匹配主题",
}

TEMP_SUBDIRS = (
    "_render_final",
    "_render_preview",
    "01_normalized",
    "01_code_scenes",
    "02_tts_segments",
    "__pycache__",
)

TEMP_PROCESS_FILES = (
    "02_tts_voice.wav",
    "08_voice_denoised.wav",
    "08_voice_enhanced.wav",
    "08_premix_raw.wav",
    "08_premix_nosfx_raw.wav",
    "08_mixed_master_adj.wav",
    "output_preview.mp4",
)

DEEP_CLEAN_SUBDIRS = ("04_generated_broll",)
DEEP_CLEAN_FILES = (
    "03_locked_voice.wav",
    "03_locked_bgm.wav",
    "06_sfx_track.wav",
    "08_stem_nosfx.wav",
    "08_voice_master.wav",
    "08_bgm_ducked.wav",
    "08_sfx_master.wav",
    "08_mixed_master.wav",
)
SEALED_EXTRA_FILES = (
    "output_final.mp4",
    "10_audit_preview.mp4",
    "03_blind_audio.m4a",
    "09_host_face_ref.png",
    "09_hook_sample.mp4",
    "09_hook_v1.mp4",
    "09_hook_v2.mp4",
    "09_hook_v3.mp4",
)

DELIVERABLE_SYNC_FILES = (
    "output_final.mp4",
    "09_cover.jpg",
    "09_cover_3x4.jpg",
    "09_ui_safe_preview.jpg",
    "09_cover_360px_feed.jpg",
    "09_cover_land_4k.png",
    "09_cover_port_4k.png",
    "09_cover_v1.jpg",
    "09_cover_v2.jpg",
    "09_cover_v3.jpg",
    "09_hook_v1.mp4",
    "09_hook_v2.mp4",
    "09_hook_v3.mp4",
    "09_hook_sample.mp4",
    "09_hook_sample.json",
    "09_host_face_ref.png",
    "09_gbro_cover_prompt.md",
    "09_gbro_cover_handoff.json",
    "09_title_cover.md",
    "09_title_cover.json",
    "09_publish_copy_pack.md",
    "09_publish_copy_pack.json",
    "09_publish_ops.md",
    "09_hook_variants.json",
    "05_subtitles.srt",
    "05_subtitle_check.txt",
    "03_blind_audio.m4a",
    "00_creative_brief.json",
    "00_创作沟通单.md",
    "00_episode_options.json",
    "00_选题三选一.md",
    "00_inventory.md",
    "00_contact_sheet.jpg",
    "00_confirm_plan.md",
    "00_account_positioning.md",
    "00_account_positioning.json",
    "00_content_calendar_4w.md",
    "00_content_calendar_4w.json",
    "shot_card.md",
    "shot_card.json",
    "00_script_lint.md",
    "00_口播纯享稿.txt",
    "00_拍摄执行方案.md",
    "00_compliance_report.md",
    "00_compliance_report.json",
    "asset_license_manifest.json",
    "04_edl.json",
    "04_storyboard_sheet.jpg",
    "04_storyboard.md",
    "04_source_review.json",
    "08_locked_audio_receipt.json",
    "render_profile.json",
    "10_qa_report.md",
    "10_qa_report.json",
    "10_animation_audit.json",
    "10_blind_review_pack.md",
    "10_action_strips.jpg",
    "10_audit_preview.mp4",
    "10_multimodal_audit.md",
    "10_multimodal_audit.json",
    "10_code_verify_evidence.json",
    "00_code_spec.json",
    "SPEC.md",
    "STRUCTURE.md",
    "VERIFY.md",
    "decisions_made.md",
    "11_delivery_summary.md",
    "00_progress_card.json",
    "00_进度看板.md",
    "review_player.html",
)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _resolve_interaction_mode(raw_mode: Any) -> str:
    mode = str(raw_mode or DEFAULT_INTERACTION_MODE).strip().lower()
    return mode if mode in INTERACTION_MODES else DEFAULT_INTERACTION_MODE


def _load_lock_state(pipeline_dir: Path) -> Dict[str, Any]:
    p = pipeline_dir / LOCK_FILENAME
    if p.is_file():
        try:
            loaded = read_json(p)
            if isinstance(loaded, dict):
                loaded.setdefault("interaction_mode", DEFAULT_INTERACTION_MODE)
                loaded.setdefault("dialogue_stage", None)
                loaded.setdefault("discussions", [])
                return loaded
        except Exception:
            pass
    return {
        "version": 2,
        "created_at": _now_iso(),
        "interaction_mode": DEFAULT_INTERACTION_MODE,
        "dialogue_stage": None,
        "discussions": [],
        "interruptions": [],
        "plan_confirmed": False,
        "plan_confirmed_at": None,
        "plan_confirm_note": "",
        "plan_sha256": None,
        "locked_at": None,
        "human_approved": False,
        "approved_at": None,
        "approval_note": "",
    }


def set_interaction_mode(pipeline_dir: Path, mode: str) -> Dict[str, Any]:
    """设置项目协作节奏模式（guided / balanced / autopilot）并落盘 approval_lock.json。"""
    clean = str(mode or "").strip().lower()
    if clean not in INTERACTION_MODES:
        raise ValueError(f"interaction_mode 必须为 {INTERACTION_MODES} 之一，收到：{mode!r}")
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    st = _load_lock_state(pipeline_dir)
    st["interaction_mode"] = clean
    st["interaction_mode_updated_at"] = _now_iso()
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def set_dialogue_stage(pipeline_dir: Path, stage: str, note: str = "") -> Dict[str, Any]:
    """推进或设置 9 级细粒度共创阶段，并落盘 approval_lock.json。"""
    clean = str(stage or "").strip().lower()
    if clean not in DIALOGUE_STAGES:
        raise ValueError(f"dialogue_stage 必须为 {DIALOGUE_STAGES} 之一，收到：{stage!r}")
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    st = _load_lock_state(pipeline_dir)
    st["dialogue_stage"] = clean
    st["dialogue_stage_updated_at"] = _now_iso()
    if note and str(note).strip():
        st["dialogue_stage_note"] = str(note).strip()
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def record_discussion(
    pipeline_dir: Path,
    stage: str,
    summary: str = "",
    *,
    speaker: str = "user",
    decision: str = "",
) -> Dict[str, Any]:
    """记录同阶段自由多轮探讨轨迹（只记入 discussions，不消耗 interruptions 打断预算，零惩罚）。"""
    clean_stage = str(stage or "").strip().lower()
    if clean_stage not in DIALOGUE_STAGES:
        raise ValueError(f"stage 必须为 {DIALOGUE_STAGES} 之一，收到：{stage!r}")
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    st = _load_lock_state(pipeline_dir)
    st.setdefault("discussions", []).append({
        "stage": clean_stage,
        "speaker": str(speaker or "user").strip() or "user",
        "summary": str(summary or "").strip(),
        "decision": str(decision or "").strip(),
        "at": _now_iso(),
    })
    st["dialogue_stage"] = clean_stage
    st["dialogue_stage_updated_at"] = _now_iso()
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def confirm_plan(pipeline_dir: Path, note: str = "用户已确认文案与剪辑方案") -> Dict[str, Any]:
    """正式记录用户对文案、风格与剪辑方案的确认（严格先确认方案再开剪的硬门禁凭证）。"""
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    st = _load_lock_state(pipeline_dir)
    st["plan_confirmed"] = True
    st["plan_confirmed_at"] = _now_iso()
    st["plan_confirm_note"] = str(note or "用户已确认文案与剪辑方案").strip()
    if st.get("dialogue_stage") in (None, "briefing", "topic_pick"):
        st["dialogue_stage"] = "scripting"
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def is_plan_confirmed(pipeline_dir: Path) -> bool:
    st = _load_lock_state(pipeline_dir)
    return bool(st.get("plan_confirmed"))


def exclude_shot_window(
    pipeline_dir: Path,
    filename: str,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    reason: str = "人工标废",
) -> Dict[str, Any]:
    """将用户口头否决的整条素材或具体时间窗持久化写入 00_inventory.json / 00_shot_log.json / 01_manifest.json，确保绝不复活进片。"""
    target_name = Path(str(filename)).name.strip()
    target_stem = Path(target_name).stem.strip()
    if not target_name:
        raise ValueError("filename 不能为空")
    is_full_clip = (start_sec is None or end_sec is None or float(end_sec) <= float(start_sec))
    win_obj = None if is_full_clip else {
        "start_sec": round(max(0.0, float(start_sec)), 3),
        "end_sec": round(max(0.0, float(end_sec)), 3),
        "reason": str(reason or "人工标废"),
    }

    def _matches(item: Dict[str, Any]) -> bool:
        cands = [
            str(item.get("filename") or ""),
            Path(str(item.get("path") or "")).name,
            Path(str(item.get("source_path") or "")).name,
            Path(str(item.get("normalized_mp4") or "")).name,
        ]
        for c in cands:
            if not c:
                continue
            if c == target_name or Path(c).stem == target_stem:
                return True
        return False

    updated_files: List[str] = []
    matched_count = 0

    for fname, list_key in (
        ("00_inventory.json", "clips"),
        ("00_shot_log.json", "shots"),
        ("01_manifest.json", "items"),
    ):
        fp = pipeline_dir / fname
        if not fp.is_file():
            continue
        data = read_json(fp)
        rows = data.get(list_key)
        if not isinstance(rows, list):
            rows = data.get("items") or data.get("clips") or []
        changed = False
        for row in rows:
            if not isinstance(row, dict) or not _matches(row):
                continue
            matched_count += 1
            changed = True
            if is_full_clip:
                row["usable"] = False
                row["video_grade"] = "ng"
                row["exclude_reason"] = str(reason or "人工标废")
            else:
                wins = list(row.get("excluded_windows") or [])
                if win_obj not in wins:
                    wins.append(win_obj)
                row["excluded_windows"] = wins
        if changed:
            write_json(fp, data)
            updated_files.append(fname)

    # 同步独立留存一份排除清单，即便先于 step1 标废也能在后续步骤继承
    ex_p = pipeline_dir / "00_excluded_shots.json"
    ex_data = read_json(ex_p) if ex_p.is_file() else {"rules": []}
    rules = list(ex_data.get("rules") or [])
    rule = {
        "filename": target_name,
        "full_clip": is_full_clip,
        "window": win_obj,
        "reason": str(reason or "人工标废"),
        "at": _now_iso(),
    }
    rules.append(rule)
    ex_data["rules"] = rules
    write_json(ex_p, ex_data)

    return {
        "filename": target_name,
        "full_clip": is_full_clip,
        "window": win_obj,
        "matched_entries": matched_count,
        "updated_files": updated_files,
        "saved_rule_file": str(ex_p),
    }


def _vision_coverage(pipeline_dir: Path) -> tuple:
    """确认单里那句「画面依据」的真话：配镜用的是看过内容的画面，还是暂按文件名归类的。"""
    for sub in (pipeline_dir / "vision", pipeline_dir):
        if (sub / "00_vision_labels.json").is_file():
            try:
                lab = read_json(sub / "00_vision_labels.json")
                n_lab = len(lab.get("clips") or []) if isinstance(lab, dict) else len(lab or [])
            except Exception:
                n_lab = 0
            return "agent", f"✅ 已由大模型逐帧看过 {n_lab} 段素材，画面是照内容选的"
        if (sub / "00_vision_tasks.json").is_file():
            return "pending_agent", (
                "⚠️ 画面样图已拆好，但**大模型还没判**（画面还没人工逐帧看一遍）："
                "目前暂按文件名与素材说明归类，可能配错，建议先看清画面内容后再正式开剪"
            )
    return "none", "⚠️ 没做过画面识别：镜头是按时长/顺序排的，不保证和台词对得上"


def write_confirm_plan_doc(
    pipeline_dir: Path,
    style_id: str = "style_01",
    eta_summary: Optional[Dict[str, Any]] = None,
    media_gaps: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """生成面向小白的大白话【开剪前文案与方案确认单】(00_confirm_plan.md)，先让用户拍板再动手剪片。"""
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    mf = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").is_file() else {}
    tr = read_json(pipeline_dir / "02_transcript.json") if (pipeline_dir / "02_transcript.json").is_file() else {}
    inv = read_json(pipeline_dir / "00_inventory.json") if (pipeline_dir / "00_inventory.json").is_file() else {}
    _ri_p = pipeline_dir / "00_raw_intel.json"
    _ri_doc = read_json(_ri_p) if _ri_p.is_file() else None
    _track = str((_ri_doc or {}).get("track") or "store")
    style_label = _safe_style_label(style_id, _track)

    items = mf.get("items") or inv.get("clips") or []
    aroll_items = [x for x in items if x.get("role") == "a_roll" and x.get("video_grade", "usable") != "ng" and x.get("usable", True) is not False]
    broll_items = [x for x in items if x.get("role") != "a_roll" and x.get("video_grade", "usable") != "ng" and x.get("usable", True) is not False]
    ng_items = [x for x in items if x.get("video_grade") == "ng" or x.get("usable") is False]

    # 优先用 Agent 整理过的成稿（02c_script_final.json）：ASR 逐字稿里塞满了口癖、重拍版本、
    # 现场口令，直接列给用户看等于让他替我收拾残局（实测 2026-11-24：73 句里只有 20 出头能用）。
    final_p = pipeline_dir / "02c_script_final.json"
    final_doc = read_json(final_p) if final_p.is_file() else {}
    polished_lines = final_doc.get("lines") or []
    raw_segs = tr.get("kept_segments") or tr.get("segments") or []
    # 确认单要列的是「真正要上屏的句子」。曾经直接把全部 segments 列出来，
    # 结果 NG 重拍的 4 个版本、画外导演声全被当成「计划保留的文案」摊给用户看（实测 2026-11-24）。
    raw_segs = [
        s for s in raw_segs
        if s.get("keep") is not False and not str(s.get("drop_reason") or "").strip()
    ]
    est_dur = sum(max(0.2, float(s.get("end_sec", 0.0)) - float(s.get("start_sec", 0.0))) for s in raw_segs)
    if not eta_summary:
        # 估时按「要剪进成片的长度」算，不是按原始素材跨度（后者把静音和重拍也算进去，会虚高 3 倍）
        et = float(final_doc.get("total_dur") or 0.0) if polished_lines else est_dur
        eta_summary = estimate_task_eta("full_edit", duration_sec=max(15.0, et), clip_count=max(1, len(items)))

    lines = [
        "# 开剪前文案与剪辑方案确认单",
        "",
        "> 还没正式动剪刀！请花 30 秒核对下面的**说话文案、镜头排查结果与成片风格**，确认没问题后回复「**同意开剪**」即可自动出片。",
        "",
        "## 1. 素材盘点概况",
        f"- **真人出镜口播素材**：{len(aroll_items)} 段",
        f"- **实拍空镜/特写素材**：{len(broll_items)} 段",
        f"- **已拦截/标记作废镜头**：{len(ng_items)} 段（不会进入成片）",
        f"- **本次默认采用画面风格**：{style_label}（可随时要求更换其他款式）",
        f"- **预计开剪后耗时**：**{eta_summary.get('eta_cn', '约 1～2 分钟')}**（{eta_summary.get('note', '含声音修顺、配画面、字幕与导出')}）",
        (f"- **文案口径**：已按「去口癖、合并半句、不改事实」帮你整理过，共 **{len(polished_lines)} 句**"
         f"（原始逐字稿 {len(tr.get('segments') or [])} 句），说满 **{final_doc.get('total_dur', 0):.0f} 秒**"
         if polished_lines else ""),
        "",
        "## 2. 计划保留的说话文案（逐句核对）",
    ]
    if polished_lines:
        for idx, ln in enumerate(polished_lines, start=1):
            txt = str(ln.get("text") or "").strip()
            if not txt:
                continue
            dur = float(ln.get("dur") or 0.0)
            note = str(ln.get("note") or "").strip()
            mark = "　⚠️ 待核" if note else ""
            lines.append(f"{idx}. {txt}　`{dur:.1f}s`{mark}")
    elif raw_segs:
        for idx, seg in enumerate(raw_segs, start=1):
            txt = str(seg.get("text") or "").strip()
            if txt:
                lines.append(f"{idx}. {txt}")
    else:
        lines.append("（尚未识别到口播台词，将按你确认的配音文案或纯画面节奏制作。）")

    lines.append("")
    lines.append("## 3. 镜头与台词匹配排查")
    # 画面依据：配镜到底是不是真看过画面？没判定就得写在脸上，不能祽过去。
    _vstate, vision_note = _vision_coverage(pipeline_dir)
    lines.append(f"- **画面依据**：{vision_note}")
    if media_gaps:
        for g in media_gaps:
            lines.append(f"- ⚠️ **可能缺对应画面**：{g.get('suggestion') or g.get('matched_cue')}")
    else:
        lines.append("- ✅ 台词提到的重点对象在素材池中基本有对应画面，可以直接开剪。")

    # 听不准的地方单独列出来让用户核，而不是藏在正文里让他自己发现
    notes = [n for n in (final_doc.get("notes") or []) if str(n.get("note") or "").strip()]
    next_sec = 4
    if notes:
        lines.append("")
        lines.append(f"## {next_sec}. 需要你核一下的地方（听不准/我按上下文删了）")
        for n in notes:
            lines.append(f"- 「{n.get('text')}」：{n.get('note')}")
        next_sec += 1

    # 口播/新拍主张证据红线提醒（接 raw_intel_ingest.lint_script，大白话提醒发前核验）
    lint_items: List[Dict[str, Any]] = []
    if polished_lines:
        for ln in polished_lines:
            t_ln = str(ln.get("text") or "").strip()
            if t_ln:
                rec_ln: Dict[str, Any] = {"text": t_ln, "say": t_ln}
                if ln.get("dur") is not None:
                    rec_ln["dur"] = ln.get("dur")
                lint_items.append(rec_ln)
    else:
        for seg in raw_segs:
            t_seg = str(seg.get("text") or "").strip()
            if t_seg:
                rec_seg: Dict[str, Any] = {"text": t_seg, "say": t_seg}
                if seg.get("start_sec") is not None:
                    rec_seg["start_sec"] = seg.get("start_sec")
                if seg.get("end_sec") is not None:
                    rec_seg["end_sec"] = seg.get("end_sec")
                lint_items.append(rec_seg)
    lint_issues: List[Dict[str, Any]] = []
    if lint_items:
        try:
            from raw_intel_ingest import lint_script as _lint_script
            _lint_res = _lint_script(lint_items, raw_intel=_ri_doc)
            lint_issues = list(_lint_res.get("issues") or [])
        except Exception:
            lint_issues = []
    _priority_codes = {"exaggerated_claim": 0, "ai_cliche": 1, "platform_residue": 2, "weak_opening": 3, "dangling_pronoun": 4}
    lint_issues.sort(key=lambda x: (_priority_codes.get(str(x.get("code") or ""), 9), int(x.get("line") or 0)))
    if lint_issues:
        lines.append("")
        lines.append(f"## {next_sec}. 证据与表达红线提醒（发前核一下，避免踩审稿坑）")
        for iss in lint_issues[:5]:
            ln_no = iss.get("line") or "?"
            txt_s = str(iss.get("text") or "")[:24]
            msg_s = str(iss.get("message") or "")
            lines.append(f"- ⚠️ 第 {ln_no} 句「{txt_s}」：{msg_s}")
        next_sec += 1

    # 一手实证与开头兑现自检 + 节奏与时长止损建议（有 00_raw_intel.json 或检出干瘪/注水/空话风险时展示）
    inv_for_pacing = inv if inv.get("clips") else (mf if mf.get("items") else None)
    from raw_intel_ingest import render_confirm_plan_intel_sections as _render_intel_sections
    extra_intel_lines, next_sec, _ = _render_intel_sections(
        start_sec_no=next_sec,
        raw_intel=_ri_doc,
        script_items=lint_items,
        inventory=inv_for_pacing,
        track=_track,
    )
    if extra_intel_lines:
        try:
            from plan_account_calendar import validate_plain_cn as _validate_plain_cn
        except ImportError:
            _validate_plain_cn = None
        if _validate_plain_cn is not None:
            _validate_plain_cn("\n".join(extra_intel_lines), "00_confirm_plan.md 一手实证与时长止损小节")
        lines.extend(extra_intel_lines)

    lines.extend([
        "",
        f"## {next_sec}. 下一步只需要回复一个选项",
        "- **回 A**：文案和方案都没问题，直接按这个开剪出片",
        "- **回 B**：有哪一句想删掉/改字，或者某段镜头（如第几秒）不要放进去，直接告诉我",
        "- **回 C**：想先换一套画面风格，或者补几段特写素材再剪",
        "",
    ])
    out_p = pipeline_dir / "00_confirm_plan.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    return out_p


def compute_plan_digest(pipeline_dir: Path) -> str:
    """对已定版的 03~08（及纯代码模式下的 00_code_spec.json）全核心流水线决策工件计算组合 SHA-256 指纹。"""
    h = hashlib.sha256()
    if (pipeline_dir / "00_code_spec.json").is_file():
        h.update(b"00_code_spec.json")
        h.update((pipeline_dir / "00_code_spec.json").read_bytes())
    for name in (
        "03_audio_events.json",
        "04_edl.json",
        "05_subtitles.json",
        "06_packaging.json",
        "07_color_plan.json",
        "08_mix_metrics.json",
        "04_source_review.json",
        "asset_license_manifest.json",
    ):
        p = pipeline_dir / name
        h.update(name.encode("utf-8"))
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def package_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != ".DS_Store":
            digest.update(path.relative_to(directory).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()


def record_stop(pipeline_dir: Path, stop_type: str, summary: str = "", rehearsal: bool = False) -> Dict[str, Any]:
    if stop_type not in STOP_TYPES:
        raise ValueError(f"stop_type 必须为 {STOP_TYPES} 之一")
    st = _load_lock_state(pipeline_dir)
    st.setdefault("interruptions", []).append({
        "type": stop_type,
        "summary": summary,
        "at": _now_iso(),
        "rehearsal": bool(rehearsal),
        "source": "human_interaction",
    })
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def record_stop_once(pipeline_dir: Path, stop_type: str, summary: str = "", rehearsal: bool = False) -> Dict[str, Any]:
    """幂等记录打断停点：同 stop_type 同模式已存在时刷新摘要与时间而不重复入列（防返工触发 duplicate_stops）。"""
    if stop_type not in STOP_TYPES:
        raise ValueError(f"stop_type 必须为 {STOP_TYPES} 之一")
    st = _load_lock_state(pipeline_dir)
    items = st.setdefault("interruptions", [])
    is_reh = bool(rehearsal)
    for item in items:
        if (
            item.get("source") == "human_interaction"
            and item.get("type") == stop_type
            and bool(item.get("rehearsal")) == is_reh
        ):
            if summary:
                item["summary"] = summary
            item["at"] = _now_iso()
            write_json(pipeline_dir / LOCK_FILENAME, st)
            return st
    items.append({
        "type": stop_type,
        "summary": summary,
        "at": _now_iso(),
        "rehearsal": is_reh,
        "source": "human_interaction",
    })
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def record_milestone(pipeline_dir: Path, step: str, summary: str) -> None:
    path = pipeline_dir / "pipeline_progress.json"
    progress = read_json(path) if path.is_file() else {}
    progress[step] = {"status": summary, "at": _now_iso()}
    write_json(path, progress)


def audit_stops(pipeline_dir: Path, require_all: bool = False) -> Dict[str, Any]:
    """模式感知协作审计：
    - balanced（默认，100% 护航既有 1,003+ 测试）：<= 3 次且同停点不重复；
    - guided（引导共创）：不限讨论轮次与总互动次数，改为审计关键预期对齐门禁是否完成；
    - autopilot（全自动直出）：允许 0~1 次精简停点且不重复。
    """
    pdir = Path(pipeline_dir)
    st = _load_lock_state(pdir)
    mode = _resolve_interaction_mode(st.get("interaction_mode"))
    items = [item for item in st.get("interruptions", [])
             if item.get("source") == "human_interaction" and not item.get("rehearsal")]
    types = [i.get("type") for i in items]
    discussions = list(st.get("discussions") or [])
    dialogue_stage = st.get("dialogue_stage")

    has_brief = (pdir / "00_creative_brief.json").is_file()
    plan_confirmed = bool(st.get("plan_confirmed"))
    has_alignment_stop = any(t in GUIDED_ALIGNMENT_STOP_TYPES for t in types)
    has_discussion = len(discussions) > 0
    alignment_signals: List[str] = []
    if has_brief:
        alignment_signals.append("creative_brief")
    if plan_confirmed:
        alignment_signals.append("plan_confirmed")
    if has_alignment_stop:
        alignment_signals.append("alignment_stop")
    if has_discussion:
        alignment_signals.append("discussion_trace")
    alignment_passed = len(alignment_signals) > 0

    if mode == "guided":
        over = False
        dup = False
        missing = [] if alignment_passed else ["stop0_brief"]
        passed = alignment_passed
        budget_out: Optional[int] = None
        summary_cn = (
            f"引导共创模式已完成预期对齐（自由探讨 {len(discussions)} 轮，里程碑确认 {len(items)} 次，不限打磨次数）"
            if passed
            else "引导共创模式尚未完成创作目标沟通或方向确认，请先对齐创作沟通单或确认文案方向"
        )
    elif mode == "autopilot":
        budget_out = AUTOPILOT_BUDGET
        over = len(items) > AUTOPILOT_BUDGET
        dup = len(types) != len(set(types))
        missing = []
        passed = (not over) and (not dup)
        summary_cn = (
            f"全自动直出模式打扰控制在 {len(items)}/{AUTOPILOT_BUDGET} 次"
            if passed
            else f"全自动直出模式超出极简打扰上限（{len(items)}/{AUTOPILOT_BUDGET} 次）"
        )
    else:
        budget_out = BUDGET
        over = len(items) > BUDGET
        dup = len(types) != len(set(types))
        if require_all:
            norm_types = set(types)
            if "stop2_audio_or_shot" in norm_types:
                norm_types.add("stop2_blind_audio")
            missing = [t for t in LEGACY_STOP_TYPES if t not in norm_types]
        else:
            missing = []
        passed = (not over) and (not dup) and (not missing)
        summary_cn = (
            f"均衡模式已用 {len(items)}/{BUDGET} 次确认"
            if passed
            else f"均衡模式打扰审计未通过（已用 {len(items)}/{BUDGET} 次）"
        )

    return {
        "passed": passed,
        "interaction_mode": mode,
        "dialogue_stage": dialogue_stage,
        "count": len(items),
        "budget": budget_out,
        "types": types,
        "over_budget": over,
        "duplicate_stops": dup,
        "missing_stops": missing,
        "discussion_count": len(discussions),
        "alignment_passed": alignment_passed,
        "alignment_signals": alignment_signals,
        "summary_cn": summary_cn,
    }


def lock_plan(pipeline_dir: Path, note: str = "用户拍板锁定方案") -> Dict[str, Any]:
    st = _load_lock_state(pipeline_dir)
    digest = compute_plan_digest(pipeline_dir)
    edl = read_json(pipeline_dir / "04_edl.json") if (pipeline_dir / "04_edl.json").is_file() else {}
    final_mp4 = pipeline_dir / "output_final.mp4"
    st["plan_sha256"] = digest
    st["output_final_sha256"] = sha256_file(final_mp4) if final_mp4.is_file() else None
    st["locked_at"] = _now_iso()
    st["clip_count"] = int(edl.get("clip_count", 0))
    st["duration_sec"] = float(edl.get("total_duration_sec", 0.0))
    st["lock_note"] = note
    st["human_approved"] = False
    st["approved_at"] = None
    write_json(pipeline_dir / LOCK_FILENAME, st)
    return st


def verify_lock(pipeline_dir: Path) -> Tuple[int, str, Dict[str, Any]]:
    st = _load_lock_state(pipeline_dir)
    saved = st.get("plan_sha256")
    if not saved:
        return 2, "尚未执行方案指纹锁（未落 approval_lock.json）", st
    cur = compute_plan_digest(pipeline_dir)
    if cur != saved:
        return 1, f"方案在拍板锁定后已被改动：锁={saved[:12]} != 当前={cur[:12]}，请重新预览并拍板", st
    saved_mp4_sha = st.get("output_final_sha256")
    final_mp4 = pipeline_dir / "output_final.mp4"
    if saved_mp4_sha and final_mp4.is_file():
        cur_mp4_sha = sha256_file(final_mp4)
        if cur_mp4_sha != saved_mp4_sha:
            return 1, f"成片 output_final.mp4 在锁版后被替换/篡改（{cur_mp4_sha[:12]} != {saved_mp4_sha[:12]}）", st
    return 0, f"方案锁有效 (sha={cur[:12]}, 锁定于 {st.get('locked_at')})", st


def _normalize_multimodal_redlines(raw_redlines: Any) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """校验并规范化 5 条多模态审片红线：每项必须含 passed(bool)、note(str)、evidence_timestamps(list)。"""
    errors: List[str] = []
    mapped: Dict[str, Any] = {}
    if isinstance(raw_redlines, dict):
        mapped = dict(raw_redlines)
    elif isinstance(raw_redlines, list):
        for idx, item in enumerate(raw_redlines):
            if not isinstance(item, dict):
                errors.append(f"redlines[{idx}] 必须为对象")
                continue
            key = str(item.get("key") or item.get("id") or "").strip()
            if not key and idx < len(MULTIMODAL_REDLINE_KEYS):
                key = MULTIMODAL_REDLINE_KEYS[idx]
            if key:
                mapped[key] = item
    else:
        return {}, ["redlines 必须为包含 5 条红线的 JSON 对象"]

    normalized: Dict[str, Dict[str, Any]] = {}
    for key in MULTIMODAL_REDLINE_KEYS:
        lbl = MULTIMODAL_REDLINE_LABELS.get(key, key)
        if key not in mapped:
            errors.append(f"缺少红线项：{lbl}[{key}]")
            continue
        entry = mapped[key]
        if not isinstance(entry, dict):
            errors.append(f"红线项 {lbl}[{key}] 必须为对象")
            continue
        passed_val = entry.get("passed")
        if type(passed_val) is not bool:
            errors.append(f"红线项 {lbl}[{key}] 的 passed 必须为布尔值")
            continue
        note_val = entry.get("note")
        if not isinstance(note_val, str):
            errors.append(f"红线项 {lbl}[{key}] 的 note 必须为字符串")
            continue
        ts_val = entry.get("evidence_timestamps")
        if not isinstance(ts_val, list):
            errors.append(f"红线项 {lbl}[{key}] 的 evidence_timestamps 必须为列表")
            continue
        normalized[key] = {
            "passed": passed_val,
            "note": note_val.strip(),
            "evidence_timestamps": list(ts_val),
        }
    return normalized, errors


def record_multimodal_audit(
    pipeline_dir: Path,
    *,
    auditor: str,
    redlines: Any,
    preview_mp4: Optional[str] = None,
    output_final_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """落盘结构化整片音画审片回执 10_multimodal_audit.json（绑定成片 SHA-256 与 5 条红线）。"""
    pipeline_dir = Path(pipeline_dir)
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    auditor_clean = str(auditor or "").strip()
    if not auditor_clean:
        raise ValueError("auditor 不能为空，请填写审片模型或审片人标识。")

    final_mp4 = pipeline_dir / "output_final.mp4"
    if output_final_sha256 and str(output_final_sha256).strip():
        final_sha = str(output_final_sha256).strip()
    else:
        if not final_mp4.is_file():
            raise FileNotFoundError(f"缺少 {final_mp4.name}，无法绑定审片指纹。")
        final_sha = sha256_file(final_mp4)

    preview_name = str(preview_mp4 or MULTIMODAL_AUDIT_PREVIEW_FILENAME).strip() or MULTIMODAL_AUDIT_PREVIEW_FILENAME
    preview_path = Path(preview_name)
    preview_cand = preview_path if preview_path.is_absolute() else (pipeline_dir / preview_path)
    preview_sha = sha256_file(preview_cand) if preview_cand.is_file() else None

    normalized, errors = _normalize_multimodal_redlines(redlines)
    if errors:
        raise ValueError("多模态审片 5 条红线校验失败：" + "；".join(errors))

    all_passed = all(normalized[k]["passed"] is True for k in MULTIMODAL_REDLINE_KEYS)
    payload: Dict[str, Any] = {
        "version": 1,
        "audited_at": _now_iso(),
        "output_final_sha256": final_sha,
        "preview_mp4": preview_name,
        "preview_mp4_sha256": preview_sha,
        "auditor": auditor_clean,
        "all_passed": all_passed,
        "redlines": normalized,
    }
    write_json(pipeline_dir / MULTIMODAL_AUDIT_FILENAME, payload)
    return payload


def validate_multimodal_audit(
    pipeline_dir: Path,
    expected_final_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """核验 10_multimodal_audit.json 存在性、output_final_sha256 一致性与 5 条红线全绿。"""
    pipeline_dir = Path(pipeline_dir)
    audit_p = pipeline_dir / MULTIMODAL_AUDIT_FILENAME
    if not audit_p.is_file():
        return {
            "passed": False,
            "errors": [
                f"缺少结构化整片审片回执 {MULTIMODAL_AUDIT_FILENAME}，"
                "请先完整观看 10_audit_preview.mp4 并运行 workflow_guard.py record-audit"
            ],
            "audit": None,
            "path": str(audit_p),
        }
    try:
        audit = read_json(audit_p)
    except Exception as exc:
        return {
            "passed": False,
            "errors": [f"{MULTIMODAL_AUDIT_FILENAME} 读取或解析失败：{exc}"],
            "audit": None,
            "path": str(audit_p),
        }
    if not isinstance(audit, dict):
        return {
            "passed": False,
            "errors": [f"{MULTIMODAL_AUDIT_FILENAME} 内容必须是 JSON 对象"],
            "audit": None,
            "path": str(audit_p),
        }

    errors: List[str] = []
    recorded_sha = str(audit.get("output_final_sha256") or "").strip()
    if not recorded_sha:
        errors.append(f"{MULTIMODAL_AUDIT_FILENAME} 缺少 output_final_sha256")
    else:
        expected_sha = str(expected_final_sha256 or "").strip()
        if not expected_sha and (pipeline_dir / "output_final.mp4").is_file():
            expected_sha = sha256_file(pipeline_dir / "output_final.mp4")
        if expected_sha and recorded_sha != expected_sha:
            errors.append(
                f"审片回执成片指纹不匹配（audit={recorded_sha[:12]} != final={expected_sha[:12]}），"
                "成片已变化，请重新完整看片并 record-audit"
            )

    if not str(audit.get("preview_mp4") or "").strip():
        errors.append(f"{MULTIMODAL_AUDIT_FILENAME} 缺少 preview_mp4")
    if not str(audit.get("auditor") or "").strip():
        errors.append(f"{MULTIMODAL_AUDIT_FILENAME} 缺少 auditor")

    normalized, redline_errors = _normalize_multimodal_redlines(audit.get("redlines"))
    errors.extend(redline_errors)
    if not redline_errors:
        for key in MULTIMODAL_REDLINE_KEYS:
            item = normalized[key]
            if item["passed"] is not True:
                lbl = MULTIMODAL_REDLINE_LABELS.get(key, key)
                note_s = f"（{item['note']}）" if item.get("note") else ""
                errors.append(f"红线未通过：{lbl}[{key}]{note_s}")

    if audit.get("all_passed") is False and not any("红线未通过" in e for e in errors):
        errors.append(f"{MULTIMODAL_AUDIT_FILENAME} 标记 all_passed=False")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "audit": audit,
        "path": str(audit_p),
    }


def _parse_cli_redline_entry(raw: str) -> Tuple[str, Dict[str, Any]]:
    """解析 CLI 单条红线参数：key=pass|note|00:00,00:12（支持 pass/fail/true/false）。"""
    text = str(raw or "").strip()
    if "=" not in text:
        raise ValueError(f"--redline 格式错误（需 key=pass|note|t1,t2）：{raw}")
    key, rhs = text.split("=", 1)
    key = key.strip()
    if key not in MULTIMODAL_REDLINE_KEYS:
        raise ValueError(f"未知红线键 {key!r}，可选：{', '.join(MULTIMODAL_REDLINE_KEYS)}")
    parts = rhs.split("|", 2)
    status_raw = parts[0].strip().lower()
    if status_raw in ("pass", "passed", "true", "yes", "1"):
        passed = True
    elif status_raw in ("fail", "failed", "false", "no", "0"):
        passed = False
    else:
        raise ValueError(f"红线 {key} 状态必须为 pass/fail/true/false，收到：{parts[0]!r}")
    note = parts[1].strip() if len(parts) >= 2 else ""
    ts_list = [t.strip() for t in parts[2].split(",") if t.strip()] if len(parts) >= 3 else []
    return key, {"passed": passed, "note": note, "evidence_timestamps": ts_list}


def _load_cli_redlines(redlines_json: str, redline_entries: List[str]) -> Dict[str, Dict[str, Any]]:
    """汇总 --redlines-json（文件路径或内联 JSON）与 --redline 命令行逐条覆盖。"""
    merged: Dict[str, Any] = {}
    raw_src = str(redlines_json or "").strip()
    if raw_src:
        if raw_src.startswith("{") or raw_src.startswith("["):
            parsed = json.loads(raw_src)
        else:
            cand_path = Path(raw_src)
            if not cand_path.is_file():
                raise FileNotFoundError(f"找不到 --redlines-json 文件：{cand_path}")
            parsed = read_json(cand_path)
        if isinstance(parsed, dict) and isinstance(parsed.get("redlines"), (dict, list)):
            parsed = parsed["redlines"]
        if isinstance(parsed, dict):
            merged.update(parsed)
        elif isinstance(parsed, list):
            for idx, item in enumerate(parsed):
                if not isinstance(item, dict):
                    raise ValueError(f"--redlines-json 第 {idx} 项必须为对象")
                key = str(item.get("key") or item.get("id") or "").strip()
                if not key and idx < len(MULTIMODAL_REDLINE_KEYS):
                    key = MULTIMODAL_REDLINE_KEYS[idx]
                if not key:
                    raise ValueError(f"--redlines-json 第 {idx} 项缺少 key/id")
                merged[key] = item
        else:
            raise ValueError("--redlines-json 必须指向 JSON 对象或包含 redlines 的文件")
    for entry in redline_entries or []:
        k, v = _parse_cli_redline_entry(entry)
        merged[k] = v
    return merged


def approve_final(
    pipeline_dir: Path,
    note: str = "",
    reviewed_checks: tuple[str, ...] = (),
    out_dir: Optional[Path] = None,
    require_multimodal_audit: Optional[bool] = None,
) -> Dict[str, Any]:
    qa_p = pipeline_dir / "10_qa_report.json"
    if not qa_p.is_file():
        raise FileNotFoundError("未找到 10_qa_report.json，请先运行自动+黑盒质检。")
    qa = read_json(qa_p)
    if not qa.get("all_passed", qa.get("machine_passed")):
        raise RuntimeError("必检项尚未通过，禁止人工终审签字。")
    required = set(qa.get("required_manual_checks", []))
    if not required <= set(reviewed_checks) or (required and not note.strip()):
        raise RuntimeError(f"请完成并记录人工审查后签字：{', '.join(sorted(required))}")

    final_mp4 = pipeline_dir / "output_final.mp4"
    if not final_mp4.is_file():
        raise FileNotFoundError("缺少 output_final.mp4，无法签字。")

    st = _load_lock_state(pipeline_dir)
    cur_digest = compute_plan_digest(pipeline_dir)
    cur_mp4_sha = sha256_file(final_mp4)
    if qa.get("plan_sha256") != cur_digest or qa.get("output_final_sha256") != cur_mp4_sha:
        raise RuntimeError("质检报告与当前方案或成片指纹不匹配，请重新质检再签字。")
    for target, expected in qa.get("required_package_hashes", {}).items():
        package = pipeline_dir / f"{target}_draft"
        if not package.is_dir() or package_digest(package) != expected:
            raise RuntimeError(f"{target} 工程与质检版本不一致，请重新质检再签字。")
    from source_review import source_review_status
    provenance_path = pipeline_dir / "04_source_review.json"
    if provenance_path.is_file() and source_review_status(read_json(provenance_path)) == "FAIL":
        raise RuntimeError("主张来源已缺失或变更，请更新来源并重新质检。")
    if (pipeline_dir / "asset_license_manifest.json").is_file():
        from independent_verifier import verify_compliance_and_license_blackbox
        if not verify_compliance_and_license_blackbox(pipeline_dir)["passed"]:
            raise RuntimeError("授权原件或实际资产已变更，请重新质检。")
    if st.get("plan_sha256") and st["plan_sha256"] != cur_digest:
        raise RuntimeError(f"当前 EDL/字幕/包装/音色方案已被修改 (sha={cur_digest[:12]} != 锁={st['plan_sha256'][:12]})，请先重新渲染并质检。")
    if st.get("output_final_sha256") and st["output_final_sha256"] != cur_mp4_sha:
        raise RuntimeError("output_final.mp4 与锁定指纹不一致，禁止人工签字。")

    audit_preview_p = pipeline_dir / MULTIMODAL_AUDIT_PREVIEW_FILENAME
    need_multimodal_audit = (
        bool(require_multimodal_audit)
        if require_multimodal_audit is not None
        else audit_preview_p.is_file()
    )
    audit_report: Optional[Dict[str, Any]] = None
    if need_multimodal_audit:
        audit_res = validate_multimodal_audit(pipeline_dir, expected_final_sha256=cur_mp4_sha)
        if not audit_res["passed"]:
            raise RuntimeError(
                "多模态整片审片硬门禁未通过，禁止终审签字：" + "；".join(audit_res["errors"])
            )
        audit_report = audit_res["audit"]

    if not st.get("plan_sha256"):
        st["plan_sha256"] = cur_digest
        st["locked_at"] = _now_iso()
    st["output_final_sha256"] = cur_mp4_sha

    st["human_approved"] = True
    st["approved_at"] = _now_iso()
    st["approval_note"] = note
    st["dialogue_stage"] = "approved"
    st["reviewed_checks"] = sorted(set(reviewed_checks))
    st["export_mode"] = qa.get("export_mode", "auto")
    st["required_package_hashes"] = qa.get("required_package_hashes", {})
    if audit_report is not None:
        st["multimodal_audit_passed"] = True
        st["multimodal_auditor"] = audit_report.get("auditor")
    write_json(pipeline_dir / LOCK_FILENAME, st)

    qa["approval_status"] = "APPROVED"
    qa["pending_manual_checks"] = []
    if qa.get("deliverables", {}).get("mp4", {}).get("status") == "PENDING_REVIEW":
        qa["deliverables"]["mp4"]["status"] = "PASS"
    if "jianying_import" in reviewed_checks and "jianying" in qa.get("deliverables", {}):
        qa["deliverables"]["jianying"]["host_import"] = "USER_VERIFIED"
    qa["human_approved_at"] = st["approved_at"]
    qa["human_approval_note"] = note
    write_json(qa_p, qa)

    md_p = pipeline_dir / "10_qa_report.md"
    if md_p.is_file():
        txt = md_p.read_text(encoding="utf-8")
        for state in ("MACHINE_PASS_PENDING_HUMAN", "REVIEW_REQUIRED"):
            txt = txt.replace(f"🟡 **待人工终审确认 ({state})**", "✅ **全部自动检查与人工终审已通过**")
        txt = txt.replace("MACHINE_PASS_PENDING_HUMAN", "已通过全部检查")
        txt = txt.replace("REVIEW_REQUIRED", "已人工复核")
        for pend_banner in (
            "🟡 **全部必检通过，待人工终审确认 (APPROVED)**",
            "🟡 **全部必检通过，待人工终审确认**",
            "🟡 **全部机检通过，待人工三项终审签字 (APPROVED)**",
            "🟡 **全部机检通过，待人工三项终审签字**",
            "🟡 **自动检查已过，待您最后看一眼确认**",
            "✅ **机检与人工终审全部通过 (APPROVED)**",
            "✅ **机检与人工终审完成 (APPROVED)**",
        ):
            txt = txt.replace(pend_banner, "✅ **全部自动检查与人工终审已通过**")
        md_p.write_text(txt, encoding="utf-8")

    # 同步刷新大白话实时进度看板为「已全部完成，随时可发布」
    if (pipeline_dir / "00_progress_card.json").is_file() or (pipeline_dir / "04_edl.json").is_file():
        render_progress_card(pipeline_dir, write_files=True)

    # 同步最新审批结果至 out/ 目录，并在 tidy 已先执行时同步刷新归档清单哈希
    target_out = out_dir or (pipeline_dir.parent / "out")
    archived_mp4 = target_out / final_mp4.name
    if archived_mp4.is_file() and sha256_file(archived_mp4) == cur_mp4_sha:
        shutil.copy2(qa_p, target_out / "10_qa_report.json")
        if md_p.is_file():
            shutil.copy2(md_p, target_out / "10_qa_report.md")
        updated_out_docs: List[str] = []
        audit_json_src = pipeline_dir / MULTIMODAL_AUDIT_FILENAME
        if audit_json_src.is_file():
            shutil.copy2(audit_json_src, target_out / MULTIMODAL_AUDIT_FILENAME)
            updated_out_docs.append(MULTIMODAL_AUDIT_FILENAME)
        for prog_fn in ("00_progress_card.json", "00_进度看板.md"):
            prog_src = pipeline_dir / prog_fn
            if prog_src.is_file():
                shutil.copy2(prog_src, target_out / prog_fn)
                updated_out_docs.append(prog_fn)
        pending_phrases = (
            "待人工终审确认",
            "自动检查全过，等你确认一眼",
            "自动检查全过，等你核对人工项",
            "自动检查全部通过，等你确认一眼即可发布",
            "自动检查通过，请核对人工复查项后确认",
        )
        for doc_name in ("11_delivery_summary.md", "decisions_made.md"):
            for doc_p in (pipeline_dir / doc_name, target_out / doc_name):
                if doc_p.is_file():
                    dtxt = doc_p.read_text(encoding="utf-8")
                    for phrase in pending_phrases:
                        dtxt = dtxt.replace(phrase, "已通过全部检查并人工确认")
                    dtxt = re.sub(r"\bMACHINE_PASS_PENDING_HUMAN\b", "已通过全部检查", dtxt)
                    dtxt = re.sub(r"\bREVIEW_REQUIRED\b", "已人工复核", dtxt)
                    dtxt = re.sub(r"\bAPPROVED\b", "已通过全部检查并人工确认", dtxt)
                    doc_p.write_text(dtxt, encoding="utf-8")
                    if doc_p.parent == target_out:
                        updated_out_docs.append(doc_name)
        receipt_p = target_out / "archive_receipt.json"
        if receipt_p.is_file():
            receipt = read_json(receipt_p)
            files_map = receipt.setdefault("files", {})
            for doc_name in updated_out_docs:
                out_doc_p = target_out / doc_name
                if out_doc_p.is_file() and (doc_name in files_map or doc_name == MULTIMODAL_AUDIT_FILENAME):
                    files_map[doc_name] = sha256_file(out_doc_p)
            write_json(receipt_p, receipt)
    return st


def verify_archive(out_dir: Path) -> dict[str, Any]:
    receipt = read_json(out_dir / "archive_receipt.json")
    missing, changed = [], []
    for name, expected in receipt["files"].items():
        path = out_dir / name
        if not path.is_file():
            missing.append(name)
        elif sha256_file(path) != expected:
            changed.append(name)
    qa_file = out_dir / "10_qa_report.json"
    if qa_file.is_file():
        qa = read_json(qa_file)
        if (qa.get("output_final_sha256") != receipt["files"].get("output_final.mp4")
                or qa.get("plan_sha256") != receipt["plan_sha256"]):
            changed.append(qa_file.name)
    return {"passed": "output_final.mp4" in receipt["files"] and not missing and not changed,
            "missing": missing, "changed": changed, "files": len(receipt["files"])}


# ------------------------------------------------------------------
# 风格复刻洁净室 + 7 维客观偏差 + 乱序盲测页
# ------------------------------------------------------------------

def _frame_phash_64(gray_32: np.ndarray) -> int:
    try:
        from scipy.fft import dctn
        dct = dctn(gray_32.astype(np.float32), norm="ortho")
    except Exception:
        # 纯 numpy 1D DCT 分离回退
        n = 32
        k = np.arange(n)[:, None]
        x = np.arange(n)[None, :]
        c = np.cos(np.pi * (2 * x + 1) * k / (2 * n))
        c[0, :] *= 1.0 / math.sqrt(n)
        c[1:, :] *= math.sqrt(2.0 / n)
        dct = c @ gray_32.astype(np.float32) @ c.T
    ac_coeffs = dct[:8, :8].ravel()[1:]
    med = float(np.median(ac_coeffs))
    bits = 0
    for b in (dct[:8, :8].ravel() > med):
        bits = (bits << 1) | int(bool(b))
    return bits


def _hamming_dist(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _rgb_to_lab_mean(rgb: np.ndarray) -> Tuple[float, float, float]:
    arr = rgb.astype(np.float32) / 255.0
    lin = np.where(arr <= 0.04045, arr / 12.92, ((arr + 0.055) / 1.055) ** 2.4)
    r, g, b = lin[:, 0], lin[:, 1], lin[:, 2]
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 1.00000
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883
    eps = 0.008856
    fx = np.where(x > eps, np.cbrt(x), 7.787 * x + 16 / 116)
    fy = np.where(y > eps, np.cbrt(y), 7.787 * y + 16 / 116)
    fz = np.where(z > eps, np.cbrt(z), 7.787 * z + 16 / 116)
    L = float(np.mean(116 * fy - 16))
    a = float(np.mean(500 * (fx - fy)))
    bv = float(np.mean(200 * (fy - fz)))
    return L, a, bv


def _analyze_video_profile(video_path: Path, tmp_dir: Path, tag: str) -> Dict[str, Any]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 执行风格复刻对比分析。")

    frames_dir = tmp_dir / f"frames_{tag}"
    frames_dir.mkdir(parents=True, exist_ok=True)
    run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vf", "fps=1,scale=540:960:force_original_aspect_ratio=increase,crop=540:960",
        "-q:v", "3", str(frames_dir / "f_%04d.jpg"),
    ])
    frame_files = sorted(frames_dir.glob("f_*.jpg"))

    phashes: List[int] = []
    lumas: List[float] = []
    sats: List[float] = []
    text_labs: List[Tuple[float, float, float]] = []
    vis_map = inspect_images(frame_files)
    ocr_ys: List[float] = []
    ocr_stream: List[str] = []

    for fp in frame_files:
        with Image.open(fp) as im:
            g32 = np.asarray(im.convert("L").resize((32, 32), Image.Resampling.BILINEAR))
            rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
            hsv = np.asarray(im.convert("HSV"), dtype=np.float32)
        phashes.append(_frame_phash_64(g32))
        luma = compute_bt709_luma(rgb)
        lumas.append(float(np.mean(luma)))
        sats.append(float(np.mean(hsv[:, :, 1])))

        vr = vis_map.get(str(fp), {})
        for t in vr.get("texts") or []:
            txt = _clean_zh_text(str(t.get("text", "")))
            if txt:
                ocr_stream.append(txt)
            ty = float(t.get("y", 0.0))
            if ty >= 0.48:
                ocr_ys.append(ty * 1920.0)
                x0 = max(0, int(float(t["x"]) * 540))
                x1 = min(540, max(x0 + 4, int((float(t["x"]) + float(t["w"])) * 540)))
                y0 = max(0, int(float(t["y"]) * 960))
                y1 = min(960, max(y0 + 4, int((float(t["y"]) + float(t["h"])) * 960)))
                roi_arr = rgb[y0:y1, x0:x1]
                roi = roi_arr.reshape(-1, 3)
                if len(roi) > 8 and roi_arr.shape[0] >= 3 and roi_arr.shape[1] >= 3:
                    roi_l_2d = compute_bt709_luma(roi_arr)
                    border_l = np.concatenate([roi_l_2d[0, :], roi_l_2d[-1, :], roi_l_2d[:, 0], roi_l_2d[:, -1]])
                    bg_l = float(np.mean(border_l))
                    roi_l = roi_l_2d.ravel()
                    # 根据边缘背景明暗自适应采样：亮底采深色字（25%低分位），暗底采亮色字（75%高分位）
                    if bg_l >= 135.0:
                        fg_px = roi[roi_l <= np.percentile(roi_l, 25)]
                    else:
                        fg_px = roi[roi_l >= np.percentile(roi_l, 75)]
                    if len(fg_px) > 0:
                        text_labs.append(_rgb_to_lab_mean(fg_px))

    # 切镜检测计算中位镜长 & 前 3 秒切镜数
    sc_res = run_cmd([
        ffmpeg, "-hide_banner", "-i", str(video_path),
        "-vf", f"select='gt(scene,{SCENE_CUT_THRESHOLD})',showinfo", "-f", "null", "-",
    ], check=False)
    cut_times = sorted(set(float(m) for m in re.findall(r"pts_time:([0-9.]+)", sc_res.stderr)))
    probe = ffprobe_media(video_path)
    dur = float(probe.get("format", {}).get("duration") or max(1.0, len(frame_files)))
    all_bounds = [0.0] + [t for t in cut_times if 0.25 < t < dur - 0.25] + [dur]
    shot_durs = [b - a for a, b in zip(all_bounds, all_bounds[1:]) if b - a >= 0.2]
    med_shot = round(statistics.median(shot_durs) if shot_durs else dur, 2)
    cuts_3s = sum(1 for t in cut_times if 0.1 <= t <= 3.1)

    wav_p = tmp_dir / f"{tag}.wav"
    run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path), "-vn", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2",
        str(wav_p),
    ], check=False)
    bpm = 120.0
    if wav_p.is_file() and wav_p.stat().st_size > 2048:
        bpm = float(detect_bgm_beats(wav_p).get("bpm", 120.0))

    avg_lab = (
        tuple(round(sum(x[k] for x in text_labs) / len(text_labs), 1) for k in range(3))
        if text_labs else (95.0, 0.0, 0.0)
    )
    return {
        "video": str(video_path.resolve()),
        "duration_sec": round(dur, 2),
        "phashes": phashes,
        "ocr_joined": "".join(ocr_stream),
        "median_shot_sec": med_shot,
        "first_3s_cuts": cuts_3s,
        "sub_y_px": round(statistics.median(ocr_ys), 1) if ocr_ys else float(SUBTITLE_DEFAULT_Y_CENTER),
        "mean_luma": round(statistics.mean(lumas), 1) if lumas else 128.0,
        "mean_sat": round(statistics.mean(sats), 1) if sats else 64.0,
        "bpm": round(bpm, 1),
        "sub_lab": avg_lab,
    }


def generate_blind_review_page(
    ref_mp4: Optional[Any] = None,
    out_mp4: Optional[Any] = None,
    out_dir: Optional[Any] = None,
    contrast_mp4: Optional[Any] = None,
    *,
    candidates: Optional[List[Dict[str, Any]]] = None,
    title: str = "同素材双盲品质对战",
    topic_hint: str = "",
    reference_facts: Optional[List[str]] = None,
    concrete_proof_keywords: Optional[List[str]] = None,
    seed: Optional[int] = None,
    media_mode: str = "auto",
    write_legacy_aliases: bool = True,
) -> Dict[str, Any]:
    """
    生成同素材匿名乱序 ABX 双盲品质对战页（默认委派至 blind_abx_elo.build_blind_abx_package）。
    完全向后兼容旧式调用：
    - generate_blind_review_page(ref_mp4, out_mp4, out_dir, contrast_mp4=...)
    - generate_blind_review_page(candidates, out_dir, ...)
    - generate_blind_review_page(out_dir=..., candidates=[...], ...)
    """
    from blind_abx_elo import build_blind_abx_package

    eff_candidates = candidates
    eff_out_dir = out_dir

    # 兼容位置参数 (candidates, out_dir)
    if isinstance(ref_mp4, (list, tuple)) and eff_candidates is None:
        eff_candidates = list(ref_mp4)
        if eff_out_dir is None and out_mp4 is not None:
            eff_out_dir = out_mp4
        ref_mp4 = None
        out_mp4 = None

    if eff_out_dir is None:
        raise ValueError("generate_blind_review_page 缺少 out_dir 参数。")
    target_dir = Path(eff_out_dir)

    if eff_candidates is None:
        if ref_mp4 is None or out_mp4 is None:
            raise ValueError("必须提供 candidates 列表，或同时提供 ref_mp4 与 out_mp4。")
        ref_p = Path(ref_mp4)
        out_p = Path(out_mp4)
        eff_candidates = [
            {
                "arm_id": "reference_style",
                "role": "human_anchor",
                "display_name": "参考风格原片 (Reference)",
                "video_path": str(ref_p),
            },
            {
                "arm_id": "candidate_ours",
                "role": "candidate",
                "display_name": "我方复刻成片 (Ours)",
                "video_path": str(out_p),
            },
        ]
        if contrast_mp4 is not None and Path(contrast_mp4).is_file():
            eff_candidates.append({
                "arm_id": "contrast_baseline",
                "role": "baseline",
                "display_name": "异风格对照组 (Contrast)",
                "video_path": str(Path(contrast_mp4)),
            })

    pkg = build_blind_abx_package(
        eff_candidates,
        target_dir,
        seed=seed,
        title=title,
        topic_hint=topic_hint,
        reference_facts=reference_facts,
        concrete_proof_keywords=concrete_proof_keywords,
        media_mode=media_mode,
    )

    if write_legacy_aliases:
        legacy_html_path = target_dir / "replication_blind_test.html"
        legacy_html_path.write_text(
            Path(pkg["html_path"]).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        answer_mapping: Dict[str, Dict[str, str]] = {}
        for slot_char, info in (pkg["blind_key"].get("slots") or {}).items():
            answer_mapping[slot_char] = {
                "role": str(info.get("display_name") or info.get("role") or ""),
                "arm_id": str(info.get("arm_id") or ""),
                "filename": str(info.get("source_filename") or ""),
            }
        legacy_key_path = target_dir / "blind_test_answer_key.json"
        write_json(legacy_key_path, {
            "created_at": pkg["blind_key"].get("created_at") or _now_iso(),
            "arena_id": pkg["arena_id"],
            "mapping": answer_mapping,
        })
        pkg["legacy_html_path"] = str(legacy_html_path)
        pkg["legacy_key_path"] = str(legacy_key_path)

    return pkg


def run_replication_diff(
    ref_mp4: Path,
    out_mp4: Path,
    out_dir: Path,
    contrast_mp4: Optional[Path] = None,
) -> Dict[str, Any]:
    """执行风格复刻洁净室防抄袭门禁 (pHash/OCR) + 7 维客观复刻偏差 + 乱序盲测页。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="svs_repdiff_") as td:
        td_p = Path(td)
        ref = _analyze_video_profile(ref_mp4, td_p, "ref")
        out = _analyze_video_profile(out_mp4, td_p, "out")

    # 1. Clean-Room 洁净室防抄袭门禁
    min_hamming = 64
    for ph_r in ref["phashes"]:
        for ph_o in out["phashes"]:
            d = _hamming_dist(ph_r, ph_o)
            if d < min_hamming:
                min_hamming = d

    ref_s = ref["ocr_joined"]
    out_s = out["ocr_joined"]
    ocr_12_hits: List[str] = []
    if len(ref_s) >= 12 and len(out_s) >= 12:
        for i in range(0, len(ref_s) - 11):
            win = ref_s[i : i + 12]
            if win in out_s:
                ocr_12_hits.append(win)
                break

    phash_block = bool(ref["phashes"] and out["phashes"] and min_hamming <= 6)
    ocr_block = len(ocr_12_hits) > 0
    clean_room_block = phash_block or ocr_block

    # 2. 7 维客观复刻偏差表（JSON 保持兼容字段，Markdown 报告用大白话表达）
    de = math.sqrt(sum((a - b) ** 2 for a, b in zip(ref["sub_lab"], out["sub_lab"])))
    dims = [
        {"dim": "中位镜长 (s)", "display_dim": "单个画面平均停留秒数", "ref": ref["median_shot_sec"], "out": out["median_shot_sec"],
         "ok": abs(out["median_shot_sec"] - ref["median_shot_sec"]) <= max(0.5, ref["median_shot_sec"] * 0.20), "tol": "±20%"},
        {"dim": "前 3s 切镜次数", "display_dim": "前 3 秒换画面次数", "ref": ref["first_3s_cuts"], "out": out["first_3s_cuts"],
         "ok": abs(out["first_3s_cuts"] - ref["first_3s_cuts"]) <= 1, "tol": "±1 次"},
        {"dim": "字幕重心 Y (px)", "display_dim": "字幕上下高度位置", "ref": ref["sub_y_px"], "out": out["sub_y_px"],
         "ok": abs(out["sub_y_px"] - ref["sub_y_px"]) <= 40.0, "tol": "±40 像素"},
        {"dim": "音频节奏 BPM", "display_dim": "背景音乐节拍速度", "ref": ref["bpm"], "out": out["bpm"],
         "ok": abs(out["bpm"] - ref["bpm"]) <= max(8.0, ref["bpm"] * 0.10), "tol": "±10%"},
        {"dim": "画面平均亮度", "display_dim": "画面整体明暗度", "ref": ref["mean_luma"], "out": out["mean_luma"],
         "ok": abs(out["mean_luma"] - ref["mean_luma"]) <= 18.0, "tol": "±18"},
        {"dim": "画面饱和度均值", "display_dim": "画面色彩鲜艳度", "ref": ref["mean_sat"], "out": out["mean_sat"],
         "ok": abs(out["mean_sat"] - ref["mean_sat"]) <= 24.0, "tol": "±24"},
        {"dim": "字幕字色 ΔE", "display_dim": "字幕颜色接近度", "ref": "参考字幕主色", "out": f"色差={de:.1f}",
         "ok": de <= 15.0, "tol": "偏差 ≤ 15"},
    ]

    report = {
        "step": "replication_diff",
        "clean_room_passed": not clean_room_block,
        "clean_room_block": clean_room_block,
        "min_phash_hamming": min_hamming,
        "phash_block": phash_block,
        "ocr_12char_overlap_hits": ocr_12_hits,
        "ocr_block": ocr_block,
        "dimensions_matched": sum(1 for d in dims if d["ok"]),
        "dimensions_total": len(dims),
        "dimensions": dims,
    }
    write_json(out_dir / "replication_diff.json", report)

    md_lines = [
        "# 风格参考防抄袭与 7 项视觉节奏对照报告",
        "",
        f"- **原创防抄袭检查**：{'❌ 未通过（存在画面雷同或连续 12 字台词重合风险）' if clean_room_block else '✅ 通过（原创画面与文案）'}（最小画面差异值=`{min_hamming}`，连续 12 字重合处=`{len(ocr_12_hits)}`处）",
        f"- **风格接近度**：7 项关键指标里有 {report['dimensions_matched']}/{report['dimensions_total']} 项落在合理接近范围内",
        "",
        "| 对比项目 | 参考原片 | 我方成片 | 允许误差范围 | 是否达标 |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]
    for d in dims:
        md_lines.append(f"| {d['display_dim']} | {d['ref']} | {d['out']} | {d['tol']} | {'✅' if d['ok'] else '⚠️'} |")
    (out_dir / "replication_diff.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # 3. 同素材匿名乱序 ABX 双盲对战页（委派至 blind_abx_elo，并兼容写出 replication_blind_test.html / blind_test_answer_key.json）
    blind_pkg = generate_blind_review_page(
        ref_mp4,
        out_mp4,
        out_dir,
        contrast_mp4=contrast_mp4,
        title="风格复刻与同素材双盲品质对战",
        write_legacy_aliases=True,
    )
    report["blind_abx"] = {
        "arena_id": blind_pkg["arena_id"],
        "html_filename": Path(blind_pkg["html_path"]).name,
        "key_filename": Path(blind_pkg["key_path"]).name,
        "legacy_html_filename": "replication_blind_test.html",
        "legacy_key_filename": "blind_test_answer_key.json",
    }
    return report


def generate_action_strips(
    video_path: Path,
    edl_path: Optional[Path],
    out_jpg: Path,
) -> Optional[Path]:
    """生成动态帧带拼图（10_action_strips.jpg）：0–3s 每 0.20s 抽帧 + 至多 4 个关键切点 ±0.30s 验证动作跳变。"""
    if not video_path.is_file():
        return None
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return None

    try:
        info = ffprobe_media(video_path)
        streams = info.get("streams") or []
        vs = next((s for s in streams if s.get("codec_type") == "video"), None)
        dur = float(info.get("format", {}).get("duration") or (vs or {}).get("duration") or 0.0)
    except Exception:
        return None
    if dur <= 0.05:
        return None

    max_t = max(0.02, dur - 0.05)
    sample_map: Dict[float, str] = {}

    open_end = min(3.0, max_t)
    cur_t = 0.0
    while cur_t <= open_end + 1e-4:
        k = round(min(max_t, cur_t), 2)
        sample_map.setdefault(k, "OPEN")
        cur_t += 0.20

    if edl_path and edl_path.is_file():
        try:
            edl = read_json(edl_path)
            cand_cuts = [float(c.get("timeline_in_sec", 0.0)) for c in (edl.get("clips") or [])[1:]]
            selected_cuts: List[float] = []
            for tc in cand_cuts:
                if tc < 3.1 or tc > max_t - 0.1:
                    continue
                if all(abs(tc - prev_tc) >= 1.0 for prev_tc in selected_cuts):
                    selected_cuts.append(tc)
                if len(selected_cuts) >= 4:
                    break
            for tc in selected_cuts:
                for off in (-0.30, -0.15, 0.0, 0.15, 0.30):
                    t_samp = round(max(0.0, min(max_t, tc + off)), 2)
                    sample_map.setdefault(t_samp, "CUT")
        except Exception:
            pass

    samples = sorted(sample_map.items(), key=lambda x: x[0])[:40]
    if not samples:
        return None

    # 计算实际帧率以支持单遍 FFmpeg select='eq(n,...)' 极速抽帧（40 进程 -> 1 进程）
    r_str = str((vs or {}).get("avg_frame_rate") or (vs or {}).get("r_frame_rate") or f"{DEFAULT_FPS}/1")
    fps_val = max(1.0, float(parse_fps(r_str) or DEFAULT_FPS))

    max_frame_idx = max(0, int(dur * fps_val) - 1)
    dedup_targets: List[Tuple[int, float, str]] = []
    seen_fn: Set[int] = set()
    for t_val, tag in samples:
        fn = min(max_frame_idx, max(0, int(round(t_val * fps_val))))
        if fn in seen_fn:
            continue
        seen_fn.add(fn)
        dedup_targets.append((fn, t_val, tag))

    def _grab_one(item: Tuple[int, float, str], tmp_dir: Path) -> Optional[Tuple[int, float, str, Path]]:
        idx_i, t_val, tag = item
        dst = tmp_dir / f"fb_{idx_i:03d}.jpg"
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{t_val:.3f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=240:-2",
                "-q:v", "4",
                str(dst),
            ],
            capture_output=True,
        )
        if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
            return (idx_i, t_val, tag, dst)
        return None

    with tempfile.TemporaryDirectory(prefix="svs_strips_") as td:
        td_path = Path(td)
        frames: List[Tuple[int, float, str, Path]] = []
        if dedup_targets:
            select_expr = "+".join(f"eq(n,{fn})" for fn, _, _ in dedup_targets)
            max_end_t = min(dur + 0.1, dedup_targets[-1][1] + 0.35)
            single_proc = subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(video_path),
                    "-t", f"{max_end_t:.3f}",
                    "-vf", f"select='{select_expr}',scale=240:-2",
                    *fps_mode_args("passthrough"),
                    "-q:v", "4",
                    str(td_path / "strip_%03d.jpg"),
                ],
                capture_output=True,
            )
            extracted = sorted(td_path.glob("strip_*.jpg"))
            if single_proc.returncode == 0 and len(extracted) == len(dedup_targets):
                for idx_i, ((_, t_val, tag), fp) in enumerate(zip(dedup_targets, extracted)):
                    frames.append((idx_i, t_val, tag, fp))
            else:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    raw_res = list(pool.map(
                        lambda it: _grab_one((it[0], it[1][1], it[1][2]), td_path),
                        enumerate(dedup_targets),
                    ))
                frames = [r for r in raw_res if r is not None]
        if not frames:
            return None

        frames.sort(key=lambda x: x[0])
        with Image.open(frames[0][3]) as im0:
            fw, fh = im0.size

        hdr_h = 28
        pad = 6
        cols = min(8, max(1, len(frames)))
        rows = math.ceil(len(frames) / cols)
        tile_w = fw + pad * 2
        tile_h = fh + hdr_h + pad * 2
        sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (12, 16, 26))
        draw = ImageDraw.Draw(sheet)

        font_p = find_commercial_font()
        try:
            font_badge = ImageFont.truetype(font_p, 16) if font_p else ImageFont.load_default()
        except Exception:
            font_badge = ImageFont.load_default()

        for slot_idx, (_, t_val, tag, fpath) in enumerate(frames):
            r = slot_idx // cols
            c = slot_idx % cols
            x0 = c * tile_w + pad
            y0 = r * tile_h + pad
            badge_bg = (30, 41, 59) if tag == "OPEN" else (69, 26, 3)
            draw.rectangle([x0, y0, x0 + fw, y0 + hdr_h], fill=badge_bg)
            draw.text((x0 + 8, y0 + 5), f"{tag} {t_val:.2f}s", fill=(250, 204, 21), font=font_badge)
            with Image.open(fpath) as tile_im:
                sheet.paste(tile_im.convert("RGB"), (x0, y0 + hdr_h))

        out_jpg.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(out_jpg, format="JPEG", quality=88)
        return out_jpg


def generate_multimodal_audit_preview(
    video_path: Path,
    out_mp4: Path,
) -> Optional[Path]:
    """压出一份轻量化音画同步审片版（360x640/640x360、10fps、64k 单声道），供完整看片审片。"""
    if not video_path.is_file():
        return None
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return None
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        "scale='if(gt(iw,ih),640,360)':'if(gt(iw,ih),360,640)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=10"
    )
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-map", "0:v:0",
        "-map", "0:a?",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-ac", "1",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    res = run_cmd(cmd, check=False, capture=True)
    if res.returncode == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0:
        return out_mp4
    return None


def write_multimodal_audit_checklist(
    pipeline_dir: Path,
    preview_mp4: Optional[Path] = None,
) -> Path:
    """生成大白话整片看片自检清单（交付前须逐秒看完音画同步审片版并过 5 条红线）。"""
    out_md = pipeline_dir / "10_multimodal_audit.md"
    has_preview = bool(preview_mp4 and preview_mp4.is_file())
    preview_line = (
        f"- **音画审片轻量版**：`out/{preview_mp4.name}`（约 {preview_mp4.stat().st_size / 1024.0 / 1024.0:.2f} MB）"
        if has_preview
        else "- **音画审片轻量版**：待生成（可直接看 `out/output_final.mp4`）"
    )
    lines = [
        "# 成片整片音画审片清单",
        "",
        preview_line,
        "- **审片原则**：交付给老板前，必须打开上面的音画审片版从第 0 秒完整看到结尾，禁止只看拼图或抽帧放行。",
        "",
        "## 必过五条红线（有一条不达标就重剪）",
        "",
        "- [ ] **1. 同场一致性**：整条片子是否严格来自同一地点、同一主题？有没有错切进别的门店、住宅客厅、卧室、景区或无关样板？",
        "- [ ] **2. 真假口型检查**：凡是画外配音叠加空镜或实拍的段落，画面里有没有出现人物闭不住嘴、静音对着镜头说话的穿帮镜头？",
        "- [ ] **3. 文图与情绪匹配**：此时说话的内容和情绪（比如严肃踩坑、工艺讲解、轻松探店），跟画面里人物表情与事件是不是严丝合缝？",
        "- [ ] **4. 画面干净度**：有没有横屏原片被竖着硬裁导致文字或物件缺半边？有没有原片自带字幕与新字幕重叠打架？片尾收尾卡片是否完整无省略号截断？",
        "- [ ] **5. 节奏匹配主题**：镜头停留时长和切换快慢是不是贴合这条片子的气氛（探店/故事不乱快切，音效不刺耳喧宾夺主）？",
        "",
    ]
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


# ------------------------------------------------------------------
# 完工同步成品 & 安全清理无用过程文件 (tidy)
# ------------------------------------------------------------------

def _collect_protected_paths(pipeline_dir: Path) -> Set[Path]:
    """扫描已导出工程中的实际文件引用，绝不删除仍在被引用的路径。"""
    protected: Set[Path] = set()
    jy_dir = pipeline_dir / "jianying_draft"
    if jy_dir.is_dir():
        for xp in jy_dir.glob("*.fcpxml"):
            try:
                root = ET.parse(xp).getroot()
                for mr in root.iter("media-rep"):
                    src = mr.attrib.get("src", "")
                    if src.startswith("file://"):
                        protected.add(Path(urllib.parse.unquote(urllib.parse.urlparse(src).path)).resolve())
                    elif src:
                        protected.add((xp.parent / urllib.parse.unquote(src)).resolve())
            except Exception:
                pass
    hf_dir = pipeline_dir / "hyperframes_draft"
    if hf_dir.is_dir():
        hf = hf_dir / "index.html"
        if hf.is_file():
            txt = hf.read_text(encoding="utf-8", errors="ignore")
            for rel in re.findall(r'(?:data-src|src)=["\']([^"\']+)["\']', txt):
                if rel.startswith(("http://", "https://", "data:")):
                    continue
                protected.add((hf_dir / rel).resolve())
    jy_native_dir = pipeline_dir / "jianying_native"
    if jy_native_dir.is_dir():
        for dc_p in jy_native_dir.rglob("draft_content.json"):
            try:
                dc_doc = read_json(dc_p)
                mats = dc_doc.get("materials") if isinstance(dc_doc, dict) else {}
                if not isinstance(mats, dict):
                    continue
                draft_root = dc_p.parent
                for bucket in mats.values():
                    if not isinstance(bucket, list):
                        continue
                    for entry in bucket:
                        if not isinstance(entry, dict):
                            continue
                        raw_p = str(entry.get("path") or "").strip()
                        if not raw_p:
                            continue
                        if raw_p.startswith("##_draftpath_placeholder_##"):
                            rel_p = raw_p.replace("##_draftpath_placeholder_##", "").lstrip("/\\")
                            protected.add((draft_root / rel_p).resolve())
                        else:
                            cand_p = Path(raw_p)
                            protected.add(cand_p.resolve() if cand_p.is_absolute() else (draft_root / raw_p).resolve())
            except Exception:
                pass
    return protected


def _dir_size(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def tidy_workspace(
    pipeline_dir: Path,
    out_dir: Optional[Path] = None,
    keep_temp: bool = False,
    deep_clean: bool = False,
) -> Dict[str, Any]:
    """
    1. 将全部最终交付物同步归档至 <project_dir>/out/
    2. 除非 --keep-temp，清理大体积过程临时帧/冗余中间音轨（默认保留锁轨音频与代码补镜以支撑 tidy 后二次精修；deep_clean 才彻底清库）
    """
    target_out = out_dir or (pipeline_dir.parent / "out")
    target_out.mkdir(parents=True, exist_ok=True)
    synced: List[str] = []
    for fname in DELIVERABLE_SYNC_FILES:
        src = pipeline_dir / fname
        if src.is_file():
            sync_deliverable_or_tree_file(src, target_out / fname)
            synced.append(fname)
    rp_src = pipeline_dir / "review_pack"
    if rp_src.is_dir():
        rp_dst = target_out / "review_pack"
        if rp_dst.exists():
            shutil.rmtree(rp_dst, ignore_errors=True)
        shutil.copytree(rp_src, rp_dst, copy_function=sync_deliverable_or_tree_file)
        synced.append("review_pack/")
    write_json(target_out / "archive_receipt.json", {
        "plan_sha256": compute_plan_digest(pipeline_dir),
        "files": {name: sha256_file(target_out / name) for name in synced
                  if not name.endswith("/") and name not in ("10_qa_report.json", "10_qa_report.md") and (target_out / name).is_file()},
    })

    if keep_temp:
        rep = {
            "step": "tidy_workspace",
            "skipped_keep_temp": True,
            "removed_count": 0,
            "freed_bytes": 0,
            "freed_mb": 0.0,
            "synced_out_files": synced,
            "removed_paths": [],
        }
        write_json(pipeline_dir / "tidy_report.json", rep)
        return rep

    protected = _collect_protected_paths(pipeline_dir)
    # 若 04_edl.json 仍存在，默认保护其引用的 code_broll 与锁轨文件，支持 post-tidy 的 reedit-visuals / render-locked
    if not deep_clean:
        edl_p = pipeline_dir / "04_edl.json"
        if edl_p.is_file():
            try:
                edl = read_json(edl_p)
                for c in (edl.get("clips") or []):
                    mp = str(c.get("media_path") or "")
                    if mp and "04_generated_broll" in mp and Path(mp).exists():
                        protected.add(Path(mp).resolve())
            except Exception:
                pass

    target_subdirs = TEMP_SUBDIRS + (DEEP_CLEAN_SUBDIRS if deep_clean else ())
    target_files = list(TEMP_PROCESS_FILES) + (list(DEEP_CLEAN_FILES) if deep_clean else [])
    if deep_clean and (target_out / "output_final.mp4").is_file() and target_out.resolve() != pipeline_dir.resolve():
        for extra_name in SEALED_EXTRA_FILES:
            if (target_out / extra_name).is_file() and extra_name not in target_files:
                target_files.append(extra_name)
        for cref in sorted(pipeline_dir.glob("09_content_ref_*.png")):
            if cref.name not in target_files:
                target_files.append(cref.name)

    removed_paths: List[str] = []
    freed_bytes = 0

    for dname in target_subdirs:
        dp = pipeline_dir / dname
        if not dp.is_dir():
            continue
        dp_res = dp.resolve()
        has_prot = any(dp_res == pr or dp_res in pr.parents for pr in protected)
        if has_prot:
            continue
        freed_bytes += _dir_size(dp)
        shutil.rmtree(dp, ignore_errors=True)
        removed_paths.append(dname + "/")

    for fname in target_files:
        fp = pipeline_dir / fname
        if not fp.is_file():
            continue
        if fp.resolve() in protected:
            continue
        freed_bytes += fp.stat().st_size
        fp.unlink(missing_ok=True)
        removed_paths.append(fname)

    # 清理 _bb_tmp* 等临时检测残留目录
    for tmp_cand in pipeline_dir.glob("_bb_tmp*"):
        if tmp_cand.is_dir():
            freed_bytes += _dir_size(tmp_cand)
            shutil.rmtree(tmp_cand, ignore_errors=True)
            removed_paths.append(tmp_cand.name + "/")

    freed_mb = round(freed_bytes / (1024.0 * 1024.0), 2)
    rep = {
        "step": "tidy_workspace",
        "skipped_keep_temp": False,
        "removed_count": len(removed_paths),
        "freed_bytes": freed_bytes,
        "freed_mb": freed_mb,
        "synced_out_files": synced,
        "removed_paths": removed_paths,
    }
    write_json(pipeline_dir / "tidy_report.json", rep)
    write_json(target_out / "tidy_report.json", rep)
    print(f"[tidy] 完工清理完成：删除 {len(removed_paths)} 项过程文件/目录，释放 {freed_mb:.2f} MB；交付物已归档至 {target_out}")
    return rep


def _safe_style_label(style_id: str, track: str) -> str:
    entry = load_style_spectrum_entry(style_id) if style_id else None
    name = str((entry or {}).get("style_name_cn") or "").strip()
    if name and not any(re.search(p, name, re.IGNORECASE) for p in LEAK_REGEX_PATTERNS):
        return name
    return "门店实在实景款" if track == "store" else "个人清亮口播款"


_PROGRESS_JARGON_RE = re.compile(
    r"水桶流|漏斗流|痛点|人设|钩子|完播率|A-?roll|B-?roll|LUFS|LUT|OCR|Micro-Hook|EDL|FCPXML|WCAG|ASR|VAD|口述稿|提词器|风格谱|流派模板",
    re.IGNORECASE,
)


def _dynamic_style_examples(track: str, face_mode: str = "mixed_broll", limit: int = 3) -> List[str]:
    """按当前轨道与出镜方式动态从样式库抽取干净的大白话候选样式名（杜绝硬编码固定三款）。"""
    out: List[str] = []
    lib_p = ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json"
    default_sid = default_style_id(track)
    if lib_p.is_file():
        try:
            lib = read_json(lib_p)
            styles = list(lib.get("styles") or [])
            # 优先匹配轨道、排除默认款以便做备选示例；不露脸时排除强制出镜与圆窗头像款
            for s in styles:
                sid = str(s.get("style_id") or "")
                if not sid or sid == default_sid:
                    continue
                if str(s.get("recommended_track") or "") != track:
                    continue
                if face_mode == "faceless":
                    if str(s.get("requires_aroll") or "optional") == "required":
                        continue
                    pip_mode = str((s.get("pip_composition_spec") or {}).get("mode") or "")
                    if "circle" in pip_mode or "avatar" in pip_mode or "spotlight" in pip_mode:
                        continue
                name = str(s.get("style_name_cn") or "").strip()
                if not name:
                    continue
                if any(re.search(p, name, re.IGNORECASE) for p in LEAK_REGEX_PATTERNS):
                    continue
                if _PROGRESS_JARGON_RE.search(name):
                    continue
                if name not in out:
                    out.append(name)
                if len(out) >= limit:
                    break
        except Exception:
            pass
    if out:
        return out
    if face_mode == "faceless":
        return ["全屏特写快切款", "居中图解卡款", "清爽字幕讲解款"][:limit]
    if track == "creator":
        return ["清爽口播讲解款", "重点大字干货款", "安静叙事分享款"][:limit]
    return ["门店实拍讲解款", "明亮大字吸睛款", "质感探店分享款"][:limit]


def _load_optional_creative_brief(pipeline_dir: Path) -> Optional[Dict[str, Any]]:
    bp = pipeline_dir / "00_creative_brief.json"
    if not bp.is_file():
        return None
    try:
        from creative_brief import load_creative_brief
        return load_creative_brief(pipeline_dir)
    except Exception:
        try:
            raw = read_json(bp)
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None


def _audit_style_lock_with_applied_mode(
    audit_fn: Callable[..., Dict[str, Any]],
    pipeline_dir: Path,
) -> Dict[str, Any]:
    """从 style_spectrum_applied.json 读取 creative_mode，并通过签名探测安全透传给 style_lock。"""
    creative_mode: Optional[str] = None
    applied_p = Path(pipeline_dir) / "style_spectrum_applied.json"
    if applied_p.is_file():
        try:
            applied_doc = read_json(applied_p)
            raw_cm = str((applied_doc or {}).get("creative_mode") or "").strip().lower()
            if raw_cm in ("editorial", "replica"):
                creative_mode = raw_cm
        except Exception:
            creative_mode = None
    if creative_mode is not None:
        try:
            sig = inspect.signature(audit_fn)
            params = sig.parameters
            accepts_kw = (
                "creative_mode" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        except (TypeError, ValueError):
            accepts_kw = False
        if accepts_kw:
            return audit_fn(pipeline_dir, creative_mode=creative_mode)
    return audit_fn(pipeline_dir)


def render_progress_card(
    pipeline_dir: Path,
    user_type: Optional[str] = None,
    track: Optional[str] = None,
    write_files: bool = True,
) -> Dict[str, Any]:
    """根据当前项目目录真实落盘进度、创作沟通单与 9 级共创阶段，生成面向零基础用户的【四要素掌控感进度卡】（100% 大白话、零专业黑话）。"""
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    prev_card_p = pipeline_dir / "00_progress_card.json"
    prev_card = read_json(prev_card_p) if prev_card_p.is_file() else {}

    edl_p = pipeline_dir / "04_edl.json"
    edl = read_json(edl_p) if edl_p.is_file() else {}
    ae_p = pipeline_dir / "03_audio_events.json"
    ae = read_json(ae_p) if ae_p.is_file() else {}
    mf_p = pipeline_dir / "01_manifest.json"
    mf = read_json(mf_p) if mf_p.is_file() else {}
    inv_p = pipeline_dir / "00_inventory.json"
    inv = read_json(inv_p) if inv_p.is_file() else {}
    qa_p = pipeline_dir / "10_qa_report.json"
    qa = read_json(qa_p) if qa_p.is_file() else {}
    anim_aud_p = pipeline_dir / "10_animation_audit.json"
    anim_aud = read_json(anim_aud_p) if anim_aud_p.is_file() else {}
    lock_st = _load_lock_state(pipeline_dir)
    brief_doc = _load_optional_creative_brief(pipeline_dir)

    interaction_mode = _resolve_interaction_mode(lock_st.get("interaction_mode"))
    raw_stage = str(lock_st.get("dialogue_stage") or "").strip().lower()
    explicit_stage = raw_stage if raw_stage in DIALOGUE_STAGES else None
    discussions = list(lock_st.get("discussions") or [])

    brief_track = str((brief_doc or {}).get("track") or "").strip().lower()
    brief_face_mode = str(((brief_doc or {}).get("duration_and_face") or {}).get("face_mode") or "mixed_broll").strip().lower()
    edl_style_entry = load_style_spectrum_entry(str(edl.get("style_id") or "")) if edl.get("style_id") else None
    edl_track = str((edl_style_entry or {}).get("recommended_track") or "").strip().lower()

    eff_track = str(
        track
        or (brief_track if brief_track in ("store", "creator") else "")
        or (edl_track if edl_track in ("store", "creator") else "")
        or prev_card.get("track")
        or "creator"
    )
    if eff_track not in ("store", "creator"):
        eff_track = "store"

    default_sid = default_style_id(eff_track)
    default_style_name = _safe_style_label(default_sid, eff_track)
    style_examples = _dynamic_style_examples(eff_track, face_mode=brief_face_mode, limit=3)
    style_examples_cn = " / ".join(style_examples)

    if user_type and user_type in USER_TYPES:
        u_type = user_type
    elif prev_card.get("user_type") in USER_TYPES:
        u_type = str(prev_card["user_type"])
    elif (
        anim_aud_p.is_file()
        or (pipeline_dir / "00_code_spec.json").is_file()
        or float(edl.get("broll_ratio_target") or 0.0) >= 0.85
        or brief_face_mode == "faceless"
    ):
        u_type = "faceless_visual"
    elif inv_p.is_file() and not (pipeline_dir / "shot_card.md").is_file() and not (pipeline_dir.parent / "shot_card.md").is_file():
        u_type = "footage_organizer"
    else:
        u_type = "store_from_zero" if eff_track == "store" else "creator_talking"

    user_type_names = {
        "store_from_zero": "实体店从零拍",
        "creator_talking": "个人博主口播提质感",
        "footage_organizer": "手机存货一键挑剪",
        "faceless_visual": "社恐不露脸 / 纯图解动画",
        "post_review": "发片后复盘调优",
    }
    routes = {
        "store_from_zero": [
            "定话题写说话词",
            "照手机清单开拍",
            "听声音定节奏",
            "看粗剪画面",
            "拿成品与封面",
        ],
        "creator_talking": [
            "定台词或收素材",
            "听声音定节奏",
            "选画面样式看粗剪",
            "拿成品与封面",
        ],
        "footage_organizer": [
            "自动筛废片排顺序",
            "听声音看粗剪",
            "拿成品与封面",
        ],
        "faceless_visual": [
            "定台词与配音",
            "配全屏特写或动态图表",
            "看粗剪确认",
            "拿成品与封面",
        ],
        "post_review": [
            "看数据找卡点",
            "存下改进配方",
        ],
    }
    steps_list = routes[u_type]
    total_steps = len(steps_list)

    has_brief = brief_doc is not None
    has_episode_options = (pipeline_dir / "00_episode_options.json").is_file()
    has_script = any((pipeline_dir / fn).is_file() for fn in ("00_raw_intel.json", "00_script_lint.md", "00_code_spec.json"))
    has_shot_card = (pipeline_dir / "shot_card.md").is_file() or (pipeline_dir.parent / "shot_card.md").is_file()
    has_media = mf_p.is_file() or inv_p.is_file()
    has_audio = ae_p.is_file() or (pipeline_dir / "03_blind_audio.m4a").is_file()
    has_storyboard = (pipeline_dir / "04_storyboard_sheet.jpg").is_file()
    has_preview_mp4 = (pipeline_dir / "output_preview.mp4").is_file()
    has_hook_sample = (pipeline_dir / "09_hook_sample.mp4").is_file()
    has_preview = edl_p.is_file() or has_preview_mp4 or has_hook_sample
    has_final = (pipeline_dir / "output_final.mp4").is_file() or (pipeline_dir.parent / "out" / "output_final.mp4").is_file()
    is_approved = bool(lock_st.get("human_approved"))

    # 推断当前 9 级细粒度共创阶段（显式 dialogue_stage 优先，但已被更靠后物理产物推进时自动同步）
    inferred_stage = "briefing"
    if has_final and is_approved:
        inferred_stage = "approved"
    elif has_final:
        inferred_stage = "final_review"
    elif has_hook_sample:
        inferred_stage = "hook_sample"
    elif has_storyboard or has_preview:
        inferred_stage = "storyboard"
    elif has_audio:
        inferred_stage = "audio_check"
    elif has_shot_card or has_script or has_media:
        inferred_stage = "scripting"
    elif has_episode_options:
        inferred_stage = "topic_pick"
    elif has_brief:
        inferred_stage = "topic_pick"

    if explicit_stage is not None:
        eff_dialogue_stage = (
            inferred_stage
            if DIALOGUE_STAGES.index(inferred_stage) > DIALOGUE_STAGES.index(explicit_stage)
            else explicit_stage
        )
    else:
        eff_dialogue_stage = inferred_stage

    media_items = mf.get("items") or inv.get("clips") or inv.get("items") or []
    usable_cnt = sum(
        1 for it in media_items
        if it.get("video_grade", "usable") != "ng" and it.get("usable", True) is not False
    )
    has_confirm_plan = (pipeline_dir / "00_confirm_plan.md").is_file()
    plan_confirmed = bool(lock_st.get("plan_confirmed"))
    next_stage_eta = estimate_task_eta(
        "render_final" if has_preview else ("full_edit" if has_media else "inventory"),
        duration_sec=max(15.0, float(edl.get("total_duration_sec") or ae.get("locked_duration_sec") or 30.0)),
        clip_count=max(1, len(media_items)),
    )
    dur_sec = float(
        edl.get("total_duration_sec")
        or ae.get("locked_duration_sec")
        or anim_aud.get("duration_sec")
        or 0.0
    )
    clip_cnt = len(edl.get("clips") or [])
    is_anim_mode = bool(anim_aud)
    has_jy_draft = (pipeline_dir / "jianying_draft").is_dir() or (pipeline_dir.parent / "out" / "jianying_draft").is_dir()
    has_4k_covers = (pipeline_dir / "09_cover_land_4k.png").is_file() or (pipeline_dir / "09_cover_port_4k.png").is_file()
    has_copy_pack = (pipeline_dir / "09_publish_copy_pack.md").is_file()
    aspect_label = (
        "横屏"
        if is_anim_mode and int(anim_aud.get("width", 1920)) > int(anim_aud.get("height", 1080))
        else "竖屏"
    )
    gaps = edl.get("deictic_gaps") or []

    missing_items: List[str] = []
    if gaps:
        cue_name = str(gaps[0].get("matched_cue") or "对应特写")
        missing_items.append(f"台词提到了「{cue_name}」，可回 A 让我自动画一张对比图卡补上，或回 B 补拍一段 3 秒特写")

    if u_type == "post_review":
        if is_approved or has_final:
            cur_step = 2
            ai_status = "已经对照你的画面节奏找出了观众划走的位置，并把改进配方存进了你的账号偏好。"
            user_action = "看看这份复盘建议合不合心意："
            choices = [
                "回 A：说得很准，下一条直接按这个新节奏做",
                "回 B：我还想补充几个后台看到的评论或私信情况",
                "回 C：直接开始策划下一条新视频",
            ]
            remaining = "改进配方已存好，随时可以直接开启下一条视频。"
        else:
            cur_step = 1
            ai_status = "正在等你发来视频发布两天后的后台表现数字。"
            user_action = "把后台看到的播放量、前几秒留下的人数比例、看完的比例和点赞评论数发给我："
            choices = [
                "回 A：直接打字发这几个数字",
                "回 B：把后台数据页面截图发给我",
                "回 C：还没发满两天，先帮我剪一条新片子",
            ]
            remaining = "拿到数字后 → 帮你用大白话找出卡点并存下改进配方。"
            missing_items.append("需要提供发布后的播放、留存、点赞或私信数字")
    elif has_final and is_approved:
        cur_step = total_steps
        seg_desc = f"，共 {clip_cnt} 个画面段落" if clip_cnt > 0 else ""
        pack_parts = ["封面图"]
        if has_copy_pack:
            pack_parts.append("分平台发布文案")
        if has_jy_draft:
            pack_parts.append("可编辑草稿包")
        ai_status = f"成片（全长 {dur_sec:.1f} 秒{seg_desc}）、{'与'.join(pack_parts)}已全部打包归档，原素材完好未动。"
        user_action = "全部工序已圆满完工！你可以直接拿去发布，或者告诉我还想做什么："
        choices = [
            "回 A：直接去发片，两天后拿数据回来找你复盘",
            "回 B：用同一套样式再做下一条新视频",
            "回 C：帮我把封面标题再多备选两个不同说法",
        ]
        remaining = "全部完成（0 项待办，随时可发片）。"
    elif has_final:
        cur_step = total_steps
        qa_pass = bool(qa.get("all_passed", False)) if qa else False
        deliverable_bits = [f"{dur_sec:.1f} 秒高清{aspect_label}成片"]
        if has_4k_covers:
            deliverable_bits.append("横竖双比例超清封面")
        else:
            deliverable_bits.append("主页大图封面")
        if has_copy_pack:
            deliverable_bits.append("分平台发布文案")
        if has_jy_draft:
            deliverable_bits.append("剪映草稿包")
        qa_tail = (
            "并完成了声音、画面与字幕自动检查（全部通过）。"
            if qa_pass
            else ("并附上了自动体检提醒，建议先看一眼红色提醒项。" if qa else "请先打开成片核对画面与声音。")
        )
        ai_status = f"已经为你合成好{'、'.join(deliverable_bits)}，" + qa_tail
        user_action = "请最后看一眼成品视频和封面，直接回个字母就能收工："
        choices = [
            "回 A：看过了很满意，确认收工拿片",
            "回 B：声音不动，我想换一套小窗口或超大字画面样式",
            "回 C：想改一两句文字或换个封面标题",
        ]
        remaining = "只差你最后点头确认一眼，确认后立即归档收工。"
    elif has_preview:
        cur_step = max(2, total_steps - 1)
        if has_hook_sample:
            ai_status = (
                f"已经按你的说话节奏排好了 {clip_cnt} 个画面段落（全长 {dur_sec:.1f} 秒），"
                "并产出了开头 6 秒真效果微试样（含真实调色、小窗特效与正式字幕，所见即所得）。"
            )
            user_action = "先看一眼开头 6 秒真效果微试样，满意再跑全片高清成片："
            choices = [
                "回 A：这版 6 秒真效果很对味，直接按同效果导出全片高清成片和封面",
                f"回 B：声音不动，换另一款画面样式试试（例如：{style_examples_cn}）",
                "回 C：微调开头画面或改一两句台词，再看一次微试样",
            ]
        else:
            preview_transparency = (
                "当前预览为快速看节奏版（暂未叠调色和小窗特效），"
                "想看最终真实画面可先出一版 6 秒真效果微试样。"
            )
            sb_note = "已附图文分镜故事板方便逐格核对，" if has_storyboard else ""
            ai_status = (
                f"已经按你的说话节奏排好了 {clip_cnt} 个画面段落（全长 {dur_sec:.1f} 秒），"
                f"{sb_note}配好了居中字幕与画面节奏预览。{preview_transparency}"
            )
            user_action = "先看一眼画面切换节奏，回个字母告诉我怎么往下走："
            choices = [
                "回 A：节奏满意，先出一版 6 秒真效果微试样验真（或直接出正式高清成片和封面）",
                f"回 B：声音不动，帮我换另一款画面样式（例如：{style_examples_cn}）",
                "回 C：把开头前 3 秒换个更抓人的画面，或先按故事板调换某一格镜头",
            ]
        remaining = "确认画面与真实效果微试样后 → 正式导出高清成品视频、主页封面与剪映草稿包。"
    elif has_audio:
        cur_step = 3 if u_type == "store_from_zero" else 2
        ai_status = f"已经把你说话里的停顿、冷场修顺，并配好了背景音乐（声音全长 {dur_sec:.1f} 秒，原视频完好未动）。"
        user_action = "先花几十秒听一下这份修好的声音小样，回个字母就行："
        choices = [
            f"回 A：声音和语速听着很顺，继续按「{default_style_name}」配画面与字幕",
            "回 B：有句话想删掉或改一下说法（告诉我哪一句）",
            "回 C：背景音乐换一首更轻松或更有节奏感的，或先看图挑一款画面风格",
        ]
        remaining = "确认声音后 → 看图挑顺眼的画面样式与分镜 → 先看 6 秒真效果微试样 → 导出成品视频与封面。"
    elif has_media:
        cur_step = 1 if u_type == "footage_organizer" else 2
        if has_confirm_plan and not plan_confirmed:
            ai_status = (
                f"已经翻看完文件夹里的 {len(media_items)} 段素材，挑出 {usable_cnt} 段清晰可用镜头，"
                "并整理好了【开剪前文案与剪辑方案确认单】（还没正式动剪刀，原文件完好未动）。"
            )
            user_action = f"请先核对一眼说话文案和镜头排查结果，点头后再正式开剪（预计耗时 {next_stage_eta['eta_cn']}）："
            choices = [
                "回 A：文案和方案没问题，立刻按这个开剪出片",
                "回 B：想删改某句文案，或把某段废镜头/某几秒排除掉",
                f"回 C：想先换一款画面风格（当前默认「{default_style_name}」），或再补拍几段特写素材",
            ]
            remaining = f"等你确认方案 → 修顺声音并排好画面（预计 {next_stage_eta['eta_cn']}）→ 导出成品视频与封面。"
        else:
            ai_status = f"已经帮你翻看完文件夹里的 {len(media_items)} 段素材，挑出了 {usable_cnt} 段清晰稳定的可用好镜头（原文件一根头发没动）。"
            user_action = f"素材已经挑好，接下来怎么推进最合你心意（后续成片预计耗时 {next_stage_eta['eta_cn']}）："
            choices = [
                "回 A：先给我看文案和剪辑方案确认单，我点头再开剪",
                f"回 B：我先选一款喜欢的画面样式（当前默认「{default_style_name}」，也可换其他款式）",
                "回 C：我还想再往文件夹里补几段刚拍的特写",
            ]
            remaining = f"确认文案与方案 → 修顺声音并排好画面（预计 {next_stage_eta['eta_cn']}）→ 导出高清成品视频与封面。"
    elif has_shot_card or has_script:
        cur_step = 2 if (u_type == "store_from_zero" and has_shot_card) else 1
        ai_status = "已经为你整理好接地气的说话台词" + ("与手机拍摄清单（标明了每段拍几秒、怎么拿手机）。" if has_shot_card else "，并避开了容易被平台限流的夸大词。")
        user_action = "看看这份台词" + ("和拍摄单" if has_shot_card else "") + "顺不顺口，回个字母即可："
        choices = [
            "回 A：台词很顺口，我拍好后把视频文件夹发给你（或直接用现有素材开剪）",
            "回 B：有几句不太像我平时说话的口气，帮我改得更口语一点",
            "回 C：我不想自己出镜拍了，直接帮我做成全程不露脸的图解/特写短片",
        ]
        remaining = "收到素材或配音后 → 修顺声音 → 排好画面与微试样 → 导出成品视频与封面。"
        missing_items.append("等待放入拍好的视频文件夹，或确认改走不露脸图解路线")
    elif has_episode_options or (has_brief and eff_dialogue_stage == "topic_pick"):
        cur_step = 1
        ai_status = (
            "已经根据你的创作沟通单整理好 3 个不同角度的具体选题，先挑中 1 条再专心写这一集的口播词与拍摄清单。"
            if has_episode_options
            else "已经记录好你的创作目标沟通单，马上按你的受众与语气给你挑 3 个差异化选题。"
        )
        user_action = "选一个最顺手、最想先拍的选题方向，回个字母就行："
        choices = [
            "回 A：先拍第 A 个具体事件选题，帮我出这一集的自然口播稿和拍摄卡",
            "回 B：选第 B 或第 C 个选题（直接告诉我字母）",
            "回 C：这三个都还不够贴近我店里/手头的真实情况，我补充一件事再换 3 个",
        ]
        remaining = "敲定本集选题 → 出单集自然口播与拍摄卡 → 拍好素材或配音开剪 → 拿成品与封面。"
    else:
        cur_step = 1
        ai_status = f"已为你开启「{user_type_names[u_type]}」专属工作区，正在等你告诉我这次想拍的话题或素材位置。"
        user_action = "只需要随口告诉我下面任意一样，咱们就能立刻开干："
        choices = [
            "回 A：先花 30 秒对齐创作目标（拍给谁看、什么语气、有没有雷区），再出 3 个具体选题",
            "回 B：直接把拍好的视频文件夹路径发给我（我先帮你挑好镜头）",
            "回 C：我不想露脸，把几句文字或数据发给我（我直接帮你画动态图表短片）",
        ]
        remaining = "沿着专属步骤走完 → 拿到成品视频、3:4 主页封面与可微调草稿包。"
        missing_items.append("需要一句话话题描述，或已拍好的视频文件夹位置")

    cur_step = max(1, min(total_steps, cur_step))
    step_name = steps_list[cur_step - 1]
    filled = "■" * cur_step
    empty = "□" * max(0, total_steps - cur_step)
    prog_bar = f"[{filled}{empty}]"

    # 若已填写创作沟通单，在进度卡展示一行大白话目标摘要，确保全程围绕预期执行
    brief_line = ""
    if brief_doc:
        try:
            from creative_brief import (
                FACE_MODE_LABELS_CN,
                GOAL_LABELS_CN,
                TONE_LABELS_CN,
            )
            g_cn = GOAL_LABELS_CN.get(str(brief_doc.get("goal") or ""), "")
            t_cn = TONE_LABELS_CN.get(str(brief_doc.get("tone") or ""), "").split("（")[0]
            f_cn = FACE_MODE_LABELS_CN.get(brief_face_mode, "").split("（")[0]
            bits = [x for x in (g_cn, t_cn, f_cn) if x]
            if bits:
                brief_line = f"🎯 **本次创作方向**：{' · '.join(bits)}"
        except Exception:
            brief_line = ""

    # 画面样式必须 100% 按用户选的那套执行：把状态放进每轮必读的进度卡里，不能绕过去
    style_line = ""
    try:
        _sid_applied = load_style_applied(pipeline_dir)
        if _sid_applied:
            from style_lock import audit_pipeline as _audit_style_lock
            _sl = _audit_style_lock_with_applied_mode(_audit_style_lock, pipeline_dir)
            _style_label = _safe_style_label(_sid_applied, eff_track)
            if _sl.get("ok"):
                _waived = _sl.get("waived") or []
                style_line = (
                    f"🎨 **画面样式**：`{_style_label}` 完全按你选的这套执行"
                    + (f"（你同意过的偏离：{', '.join(_waived)}）" if _waived else "，一个字都没改")
                )
            else:
                _names = "、".join(d["cn"] for d in (_sl.get("deviations") or [])[:3])
                style_line = (
                    f"🎨 **画面样式**：`{_style_label}` 有 {len(_sl.get('deviations') or [])} 处不是这套标准里的值"
                    f"（{_names}），我没经你同意不该这么改 → 先说要不要改回去"
                )
    except Exception:
        style_line = ""

    choices_md = "\n".join(f"   - **{c.split('：')[0]}**：{c.split('：', 1)[1]}" if "：" in c else f"   - {c}" for c in choices)
    missing_suffix = f"（温馨提示：{missing_items[0]}）" if missing_items else ""
    stage_cn = DIALOGUE_STAGE_LABELS_CN.get(eff_dialogue_stage, step_name)
    md_card = "\n".join([
        "---",
        f"📍 **当前进度**：第 {cur_step} 步 / 共 {total_steps} 步（{step_name}）  `{prog_bar}`",
        *([brief_line] if brief_line else []),
        f"🤖 **我刚做了 / 正在做**：{ai_status}",
        f"👉 **现在轮到你**：{user_action}",
        choices_md,
        *([style_line] if style_line else []),
        f"⏳ **离能发还差**：{remaining}{missing_suffix}",
        "---",
    ])

    card = {
        "updated_at": _now_iso(),
        "user_type": u_type,
        "user_type_cn": user_type_names[u_type],
        "track": eff_track,
        "interaction_mode": interaction_mode,
        "interaction_mode_cn": INTERACTION_MODE_LABELS_CN.get(interaction_mode, interaction_mode),
        "dialogue_stage": eff_dialogue_stage,
        "dialogue_stage_cn": stage_cn,
        "discussion_count": len(discussions),
        "has_creative_brief": has_brief,
        "has_hook_sample": has_hook_sample,
        "default_style_label_cn": default_style_name,
        "current_step": cur_step,
        "total_steps": total_steps,
        "step_name_cn": step_name,
        "progress_bar": prog_bar,
        "steps_route_cn": steps_list,
        "ai_status_cn": ai_status,
        "user_action_cn": user_action,
        "quick_choices": choices,
        "remaining_cn": remaining,
        "missing_items_cn": missing_items,
        "plan_confirmed": plan_confirmed,
        "brief_line_cn": brief_line,
        "style_line_cn": style_line,
        "estimated_next_eta_cn": next_stage_eta["eta_cn"],
        "human_approved": is_approved,
        "markdown_card": md_card,
    }
    if write_files:
        write_json(pipeline_dir / "00_progress_card.json", card)
        (pipeline_dir / "00_进度看板.md").write_text(
            f"# 短视频制作实时进度看板（{user_type_names[u_type]}）\n\n{md_card}\n",
            encoding="utf-8",
        )
    return card


def main() -> None:
    parser = argparse.ArgumentParser(description="协作闸门锁、复刻洁净室与完工自动清理守卫")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rs = sub.add_parser("record-stop")
    p_rs.add_argument("--pipeline-dir", required=True)
    p_rs.add_argument("--type", required=True, choices=STOP_TYPES)
    p_rs.add_argument("--summary", default="")
    p_rs.add_argument("--rehearsal", action="store_true")
    p_rs.add_argument("--once", action="store_true", help="幂等写入：同停点存在时仅更新摘要而不重复入列")

    p_sm = sub.add_parser("set-mode", help="设置协作节奏模式（guided / balanced / autopilot）")
    p_sm.add_argument("--pipeline-dir", required=True, type=Path)
    p_sm.add_argument("--mode", required=True, choices=INTERACTION_MODES)

    p_ss = sub.add_parser("set-stage", help="更新 9 级细粒度共创阶段")
    p_ss.add_argument("--pipeline-dir", required=True, type=Path)
    p_ss.add_argument("--stage", required=True, choices=DIALOGUE_STAGES)
    p_ss.add_argument("--note", default="")

    p_disc = sub.add_parser("record-discussion", help="记录同阶段多轮讨论轨迹（零打断惩罚）")
    p_disc.add_argument("--pipeline-dir", required=True, type=Path)
    p_disc.add_argument("--stage", required=True, choices=DIALOGUE_STAGES)
    p_disc.add_argument("--summary", default="")
    p_disc.add_argument("--speaker", default="user")
    p_disc.add_argument("--decision", default="")

    p_as = sub.add_parser("audit-stops")
    p_as.add_argument("--pipeline-dir", required=True)
    p_as.add_argument("--require-all", action="store_true")

    p_lk = sub.add_parser("lock")
    p_lk.add_argument("--pipeline-dir", required=True)
    p_lk.add_argument("--note", default="方案拍板锁定")

    p_vf = sub.add_parser("verify")
    p_vf.add_argument("--pipeline-dir", required=True)

    p_ap = sub.add_parser("approve-final")
    p_ap.add_argument("--pipeline-dir", required=True)
    p_ap.add_argument("--out-dir", help="可选：自定义归档 out 目录路径")
    p_ap.add_argument("--note", default="", help="记录实际复核结果。剪映导入请写明版本和检查到的轨道")
    p_ap.add_argument("--reviewed", action="append", default=[], help="已完成的人工检查 ID，可重复传参")
    p_ap.add_argument(
        "--require-multimodal-audit",
        action="store_true",
        help="强制校验 10_multimodal_audit.json（即使目录无 10_audit_preview.mp4 也要求通过 5 条红线）",
    )

    p_ra = sub.add_parser("record-audit", help="记录整片多模态音画审片 5 红线结构化回执 (10_multimodal_audit.json)")
    p_ra.add_argument("--pipeline-dir", required=True, type=Path)
    p_ra.add_argument("--auditor", required=True, help="审片模型或人工审片人标识")
    p_ra.add_argument("--preview-mp4", default=MULTIMODAL_AUDIT_PREVIEW_FILENAME, help="审片轻量视频文件名或路径")
    p_ra.add_argument("--redlines-json", default="", help="5 条红线 JSON 文件路径或内联 JSON 字符串")
    p_ra.add_argument(
        "--redline",
        action="append",
        default=[],
        help="逐条录入红线，格式 key=pass|note|00:00,00:12（可重复传参）",
    )
    p_ra.add_argument("--output-final-sha256", default="", help="可选：显式指定 output_final.mp4 的 SHA-256")

    p_rd = sub.add_parser("replication-diff")
    p_rd.add_argument("--reference", required=True)
    p_rd.add_argument("--output", required=True)
    p_rd.add_argument("--contrast")
    p_rd.add_argument("--out-dir", required=True)

    p_abx_b = sub.add_parser("blind-abx-build", help="生成同素材匿名乱序 ABX 双盲品质对战包与独立 blind_key.json")
    p_abx_b.add_argument("--out-dir", required=True, type=Path)
    p_abx_b.add_argument("--arm", action="append", default=[], help="参赛视频项 arm_id:role:video_path（可重复）")
    p_abx_b.add_argument("--candidates-json", default="", help="可选：候选视频清单 JSON 路径")
    p_abx_b.add_argument("--seed", type=int, default=None)
    p_abx_b.add_argument("--title", default="同素材双盲品质对战")
    p_abx_b.add_argument("--topic-hint", default="")
    p_abx_b.add_argument("--fact", action="append", default=[])
    p_abx_b.add_argument("--proof-kw", action="append", default=[])
    p_abx_b.add_argument("--media-mode", choices=("auto", "copy", "none"), default="auto")
    p_abx_b.add_argument("--no-legacy-aliases", action="store_true")

    p_abx_s = sub.add_parser("blind-abx-score", help="回收匿名盲测投票并执行 Bradley-Terry / Elo 统计裁判")
    p_abx_s.add_argument("--blind-key", required=True, type=Path)
    p_abx_s.add_argument("--votes", required=True, action="append")
    p_abx_s.add_argument("--out-dir", type=Path, default=None)
    p_abx_s.add_argument("--fact", action="append", default=None)
    p_abx_s.add_argument("--proof-kw", action="append", default=None)
    p_abx_s.add_argument("--candidate-arm", default=None)
    p_abx_s.add_argument("--baseline-arm", default=None)
    p_abx_s.add_argument("--human-anchor-arm", default=None)
    p_abx_s.add_argument("--fail-on-gate", action="store_true")

    p_td = sub.add_parser("tidy")
    p_td.add_argument("--pipeline-dir", required=True)
    p_td.add_argument("--out-dir")
    p_td.add_argument("--keep-temp", action="store_true")
    p_td.add_argument("--deep-clean", action="store_true")
    p_arch = sub.add_parser("verify-out")
    p_arch.add_argument("--out-dir", required=True, type=Path)

    p_st = sub.add_parser("status")
    p_st.add_argument("--pipeline-dir", required=True, type=Path)
    p_st.add_argument("--user-type", choices=USER_TYPES, help="可选：显式指定 5 类用户路线")
    p_st.add_argument("--track", choices=("store", "creator"), help="可选：门店或个人账号方向")

    p_cp = sub.add_parser("confirm-plan", help="确认开剪前文案与剪辑方案（解锁正式剪辑门禁）")
    p_cp.add_argument("--pipeline-dir", required=True, type=Path)
    p_cp.add_argument("--note", default="用户已确认文案与剪辑方案")

    p_ex = sub.add_parser("exclude-shot", help="将用户否决的整条素材或时间窗持久化标废")
    p_ex.add_argument("--pipeline-dir", required=True, type=Path)
    p_ex.add_argument("--filename", required=True, help="素材文件名（如 clip_02.mp4）")
    p_ex.add_argument("--start-sec", type=float, default=None, help="可选：标废起始秒")
    p_ex.add_argument("--end-sec", type=float, default=None, help="可选：标废结束秒")
    p_ex.add_argument("--reason", default="人工标废")

    p_sr = sub.add_parser("storage-report", help="体检工作区真实物理占盘、共享缓存与可回收项目")
    p_sr.add_argument("--workspace-root", type=Path, default=None, help="可选：工作区根目录（默认 ~/.short-video-studio/workspaces）")
    p_sr.add_argument("--seal-days", type=float, default=7.0, help="活跃项目保留天数（默认 7 天）")
    p_sr.add_argument("--max-cache-gb", type=float, default=15.0, help="共享缓存物理上限 GB（默认 15 GB）")
    p_sr.add_argument("--json", action="store_true", help="输出结构化 JSON")

    p_gc = sub.add_parser("gc", help="执行工作区无损安全瘦身（去重硬链接 + 封存老项目 + 超限共享缓存清理）")
    p_gc.add_argument("--workspace-root", type=Path, default=None, help="可选：工作区根目录（默认 ~/.short-video-studio/workspaces）")
    p_gc.add_argument("--seal-days", type=float, default=7.0, help="活跃项目保留天数（默认 7 天）")
    p_gc.add_argument("--max-cache-gb", type=float, default=15.0, help="共享缓存物理上限 GB（默认 15 GB）")
    p_gc.add_argument("--dry-run", action="store_true", help="仅预估释放空间，不实际删改文件")
    p_gc.add_argument("--no-dedup", action="store_true", help="跳过同卷重复媒体硬链接合并")
    p_gc.add_argument("--json", action="store_true", help="输出结构化 JSON")

    args = parser.parse_args()
    if args.cmd == "record-stop":
        fn = record_stop_once if args.once else record_stop
        st = fn(Path(args.pipeline_dir), args.type, args.summary, args.rehearsal)
        mode_cur = _resolve_interaction_mode(st.get("interaction_mode"))
        bud_lbl = "不限" if mode_cur == "guided" else str(AUTOPILOT_BUDGET if mode_cur == "autopilot" else BUDGET)
        print(f"[workflow] 已记录停点 {args.type} (mode={mode_cur}, {len(st['interruptions'])}/{bud_lbl})")
    elif args.cmd == "set-mode":
        st = set_interaction_mode(args.pipeline_dir, args.mode)
        print(f"[workflow] 已切换协作模式 -> {st['interaction_mode']} ({INTERACTION_MODE_LABELS_CN[st['interaction_mode']]})")
    elif args.cmd == "set-stage":
        st = set_dialogue_stage(args.pipeline_dir, args.stage, note=args.note)
        print(f"[workflow] 当前阶段 -> {st['dialogue_stage']} ({DIALOGUE_STAGE_LABELS_CN[st['dialogue_stage']]})")
    elif args.cmd == "record-discussion":
        st = record_discussion(
            args.pipeline_dir,
            args.stage,
            summary=args.summary,
            speaker=args.speaker,
            decision=args.decision,
        )
        print(f"[workflow] 已记录阶段讨论 stage={args.stage} (累计 {len(st['discussions'])} 轮，零打断惩罚)")
    elif args.cmd == "audit-stops":
        res = audit_stops(Path(args.pipeline_dir), require_all=args.require_all)
        bud_txt = "不限" if res["budget"] is None else str(res["budget"])
        print(
            f"[workflow] 协作审计(mode={res['interaction_mode']}): "
            f"{res['count']}/{bud_txt} {res['types']} discussions={res['discussion_count']} passed={res['passed']}"
        )
        if not res["passed"]:
            raise SystemExit(1)
    elif args.cmd == "lock":
        st = lock_plan(Path(args.pipeline_dir), note=args.note)
        print(f"[workflow] 方案已上锁 sha={st['plan_sha256'][:12]} ({st['clip_count']}镜, {st['duration_sec']}s)")
    elif args.cmd == "verify":
        code, msg, _ = verify_lock(Path(args.pipeline_dir))
        print(("[PASS] " if code == 0 else "[BLOCK] ") + msg)
        raise SystemExit(code)
    elif args.cmd == "approve-final":
        st = approve_final(
            Path(args.pipeline_dir),
            note=args.note,
            reviewed_checks=tuple(args.reviewed),
            out_dir=Path(args.out_dir) if args.out_dir else None,
            require_multimodal_audit=True if args.require_multimodal_audit else None,
        )
        print(f"[workflow] 人工终审签字完成 -> APPROVED (at={st['approved_at']})")
    elif args.cmd == "record-audit":
        redlines = _load_cli_redlines(args.redlines_json, list(args.redline or []))
        rec = record_multimodal_audit(
            args.pipeline_dir,
            auditor=args.auditor,
            redlines=redlines,
            preview_mp4=args.preview_mp4,
            output_final_sha256=args.output_final_sha256 or None,
        )
        status_tag = "PASS" if rec["all_passed"] else "FAIL"
        print(
            f"[workflow] 多模态审片回执已落盘 [{status_tag}] -> {args.pipeline_dir / MULTIMODAL_AUDIT_FILENAME} "
            f"(sha={rec['output_final_sha256'][:12]}, auditor={rec['auditor']})"
        )
        if not rec["all_passed"]:
            raise SystemExit(2)
    elif args.cmd == "verify-out":
        result = verify_archive(args.out_dir)
        print(result)
        raise SystemExit(0 if result["passed"] else 2)
    elif args.cmd == "replication-diff":
        rep = run_replication_diff(
            Path(args.reference),
            Path(args.output),
            Path(args.out_dir),
            contrast_mp4=Path(args.contrast) if args.contrast else None,
        )
        print(
            f"[replication] 洁净室={'PASS' if rep['clean_room_passed'] else 'BLOCK'}, "
            f"min_phash={rep['min_phash_hamming']}, ocr12={len(rep['ocr_12char_overlap_hits'])}, "
            f"匹配维度={rep['dimensions_matched']}/{rep['dimensions_total']}"
        )
        if rep["clean_room_block"]:
            raise SystemExit(2)
    elif args.cmd == "blind-abx-build":
        from blind_abx_elo import load_candidates_for_cli
        cands = load_candidates_for_cli(args.arm, args.candidates_json or None)
        pkg = generate_blind_review_page(
            out_dir=args.out_dir,
            candidates=cands,
            title=args.title,
            topic_hint=args.topic_hint,
            reference_facts=args.fact,
            concrete_proof_keywords=args.proof_kw,
            seed=args.seed,
            media_mode=args.media_mode,
            write_legacy_aliases=not args.no_legacy_aliases,
        )
        print(
            f"[workflow] 双盲对战包已生成 arena={pkg['arena_id']} "
            f"({pkg['clip_count']} 条样片 / {pkg['pair_count']} 场对决) -> {pkg['html_path']}"
        )
    elif args.cmd == "blind-abx-score":
        from blind_abx_elo import _load_vote_objects, evaluate_blind_abx_votes
        all_votes: List[Dict[str, Any]] = []
        for vp in args.votes:
            all_votes.extend(_load_vote_objects(vp))
        target_out = args.out_dir if args.out_dir is not None else args.blind_key.parent
        rep = evaluate_blind_abx_votes(
            all_votes,
            args.blind_key,
            output_dir=target_out,
            reference_facts=args.fact,
            concrete_proof_keywords=args.proof_kw,
            candidate_arm=args.candidate_arm,
            baseline_arm=args.baseline_arm,
            human_anchor_arm=args.human_anchor_arm,
        )
        g = rep["gates"]
        print(
            f"[workflow] 双盲裁判完成 votes={rep['vote_count']} "
            f"gates={'PASS' if g['all_passed'] else 'FAIL'}"
        )
        if args.fail_on_gate and not g["all_passed"]:
            raise SystemExit(2)
    elif args.cmd == "tidy":
        tidy_workspace(
            Path(args.pipeline_dir),
            out_dir=Path(args.out_dir) if args.out_dir else None,
            keep_temp=args.keep_temp,
            deep_clean=args.deep_clean,
        )
    elif args.cmd == "status":
        card = render_progress_card(args.pipeline_dir, user_type=args.user_type, track=args.track, write_files=True)
        print(card["markdown_card"])
    elif args.cmd == "confirm-plan":
        st = confirm_plan(args.pipeline_dir, note=args.note)
        print(f"[workflow] 文案与剪辑方案已正式确认 (at={st['plan_confirmed_at']}, note={st['plan_confirm_note']})")
    elif args.cmd == "exclude-shot":
        res = exclude_shot_window(
            args.pipeline_dir,
            filename=args.filename,
            start_sec=args.start_sec,
            end_sec=args.end_sec,
            reason=args.reason,
        )
        scope = "整条标废" if res["full_clip"] else f"{res['window']['start_sec']}s–{res['window']['end_sec']}s"
        print(f"[workflow] 已持久化标废 {res['filename']} ({scope})，更新文件: {res['updated_files']}")
    elif args.cmd == "storage-report":
        from storage_gc import inspect_workspace_storage, render_storage_report_cn  # noqa: E402
        rep = inspect_workspace_storage(
            args.workspace_root,
            seal_inactive_days=args.seal_days,
            max_shared_cache_gb=args.max_cache_gb,
        )
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(render_storage_report_cn(rep))
    elif args.cmd == "gc":
        from storage_gc import gc_workspace, render_storage_report_cn  # noqa: E402
        rep = gc_workspace(
            args.workspace_root,
            seal_inactive_days=args.seal_days,
            max_shared_cache_gb=args.max_cache_gb,
            deduplicate=not args.no_dedup,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(render_storage_report_cn(rep))


if __name__ == "__main__":
    main()
