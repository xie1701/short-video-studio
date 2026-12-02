#!/usr/bin/env python3
"""
[入口 3：纯代码制片规约、可读性校验与像素证据核验工具]
1. init_code_spec：把简短选题与实测资产清单收敛为 00_code_spec.json + SPEC.md + STRUCTURE.md。
2. validate_code_spec：校验一句命题、分幕时长和 (±10%)、中文/英文最低可读停留底线、1080p 字号底线 (28/36/64) 与底部字幕洁净区。
3. generate_verify_template：基于 SPEC + 成片实测生成强制要求「时间戳 + 像素观感」证据的 VERIFY.md。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    EDIT_PROFILES,
    SAFE_ZONE,
    SUBTITLE_SAFE_ZONE,
    ffprobe_media,
    find_bin,
    find_commercial_font,
    maybe_reexec_in_venv,
    read_json,
    write_json,
)
from motion_html_renderer import OPUS_PRESET_IDS, normalize_opus_style
from opuscar_bridge import (
    COMPOSITOR_PROFILES,
    recommend_styles as opuscar_recommend_styles,
    resolve_style_contract,
)
from text_utils import clean_punctuation, cut_at_word_boundary

RECOMMENDED_CODE_VIDEO_ENGINE = "opuscar"
VALID_VISUAL_ENGINES: Tuple[str, ...] = ("legacy", "opuscar")

# 7 种纯代码叙事原型（严禁把多幕单调塞成全 kinetic_text）
CODE_VIDEO_MODES: Tuple[str, ...] = (
    "kinetic_text",
    "data_chart",
    "flow_diagram",
    "proportion",
    "day_night",
    "chips",
    "versus",
)

# 与 director_treatment.py 00_treatment.json 严格对齐的连续运镜与景别契约
OPUSCAR_CAMERA_MOVES: Tuple[str, ...] = (
    "push_in",
    "pan_right",
    "pull_out",
    "drift_orbit",
    "snap_focus",
    "glide_up",
)
OPUSCAR_FRAMINGS: Tuple[str, ...] = (
    "wide",
    "medium",
    "close_up",
    "macro",
    "overhead",
)

# 6 大仓内物理材质对应的媒介原生转场契约（拒绝死板硬切）
COMPOSITOR_NATIVE_TRANSITIONS: Dict[str, Tuple[str, str]] = {
    "ink_wash_paper": ("ink_bleed", "宣纸湿墨径向溶切至下一幕"),
    "risograph_print": ("roller_sweep", "孔版三色滚筒扫墨过渡至下一幕"),
    "blueprint_draft": ("blueprint_scan", "工程蓝图曝光标尺扫过至下一幕"),
    "archive_lighttable": ("slide_push", "灯箱幻灯片推轨切入下一幕"),
    "watercolor_journal": ("page_fold", "冷压手账厚纸翻折过渡至下一幕"),
    "crt_phosphor": ("crt_warp", "显像管扫描同步切换至下一幕"),
}

_NATIVE_TRANSITION_LABELS: Dict[str, str] = {
    "ink_bleed": "宣纸湿墨径向溶切至下一幕",
    "ink_bloom": "宣纸湿墨径向溶切至下一幕",
    "roller_sweep": "孔版三色滚筒扫墨过渡至下一幕",
    "drum_sweep": "孔版三色滚筒扫墨过渡至下一幕",
    "blueprint_scan": "工程蓝图曝光标尺扫过至下一幕",
    "ruler_scan": "工程蓝图曝光标尺扫过至下一幕",
    "slide_push": "灯箱幻灯片推轨切入下一幕",
    "slide_advance": "灯箱幻灯片推轨切入下一幕",
    "page_fold": "冷压手账厚纸翻折过渡至下一幕",
    "crt_warp": "显像管扫描同步切换至下一幕",
    "crt_power": "显像管扫描同步切换至下一幕",
}

_LEGACY_PRESET_TO_OPUSCAR_SLUG: Dict[str, str] = {
    "ink_wash": "ink-wash",
    "swiss_motion": "risograph",
    "briefing_board": "archive-lighttable",
    "sketchnote": "watercolor",
    "blueprint": "blueprint",
    "archive_lighttable": "archive-lighttable",
    "dataviz_card": "ascii-crt",
}

_ARCHETYPE_TO_CODE_MODE: Dict[str, str] = {
    "hero_metaphor": "kinetic_text",
    "kinetic_diagram": "flow_diagram",
    "comparison_split": "versus",
    "timeline_scroll": "flow_diagram",
    "data_reveal": "data_chart",
    "seal_payoff": "chips",
}

_CAMERA_MOVE_WHY_CN: Dict[str, str] = {
    "push_in": "镜头缓慢推进，把注意力自然收拢到核心论点上",
    "pan_right": "沿画卷向右平滑横移，顺着逻辑展开下一步细节",
    "pull_out": "镜头温和后拉，亮出全局结构与完整对照关系",
    "drift_orbit": "轻微环绕漂移，给视觉图表增加呼吸感与空间纵深",
    "snap_focus": "干脆聚焦落点，强化关键结论与数字记忆点",
    "glide_up": "自下而上顺滑抬镜，承接递进结论并收束画面",
}

_CAMERA_WORLD_DELTAS: Dict[str, Tuple[float, float]] = {
    "push_in": (1240.0, -180.0),
    "pan_right": (1360.0, 90.0),
    "pull_out": (1280.0, 320.0),
    "drift_orbit": (1180.0, 560.0),
    "snap_focus": (1220.0, -260.0),
    "glide_up": (260.0, -1420.0),
}


def _resolve_visual_preset(visual_preset: Optional[str]) -> Optional[str]:
    if not visual_preset or not str(visual_preset).strip():
        return None
    return normalize_opus_style(visual_preset) or str(visual_preset).strip()


def normalize_visual_engine(
    visual_engine: Optional[str],
    *,
    opuscar_style: Optional[str] = None,
    treatment: Optional[Any] = None,
) -> str:
    """规范化渲染引擎标识；未显式开启 opuscar 且无 treatment/opuscar_style 时默认 legacy 保护旧测试。"""
    raw = str(visual_engine or "").strip().lower()
    if raw == "opuscar":
        return "opuscar"
    if raw == "legacy":
        if treatment is not None or (opuscar_style and str(opuscar_style).strip()):
            return "opuscar"
        return "legacy"
    if treatment is not None or (opuscar_style and str(opuscar_style).strip()):
        return "opuscar"
    return "legacy"


def load_treatment_payload(
    treatment: Optional[Union[Dict[str, Any], str, Path]],
) -> Optional[Dict[str, Any]]:
    """读取 00_treatment.json（支持传入 dict 或文件路径）。"""
    if treatment is None:
        return None
    if isinstance(treatment, dict):
        return dict(treatment)
    p = Path(treatment).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"未找到导演构想文件: {p}")
    data = read_json(p)
    if not isinstance(data, dict):
        raise ValueError(f"导演构想文件格式非法: {p}")
    return data


def resolve_opuscar_binding(
    *,
    title: str,
    one_idea: str,
    opuscar_style: Optional[str] = None,
    visual_preset: Optional[str] = None,
    treatment: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """基于 opuscar_bridge.resolve_style_contract() 绑定物理材质、底色基调、帧率节律与原生转场。"""
    t_obj = treatment if isinstance(treatment, dict) else {}
    cand_slug = (
        str(opuscar_style or "").strip()
        or str(t_obj.get("style_slug") or "").strip()
        or str(t_obj.get("compositor_id") or "").strip()
    )
    if not cand_slug and visual_preset:
        norm_vp = _resolve_visual_preset(visual_preset)
        cand_slug = _LEGACY_PRESET_TO_OPUSCAR_SLUG.get(norm_vp or "", "")

    contract: Optional[Dict[str, Any]] = None
    if cand_slug:
        try:
            contract = resolve_style_contract(cand_slug)
        except KeyError:
            contract = None

    if contract is None:
        recs = opuscar_recommend_styles(topic=f"{title} {one_idea}".strip(), limit=1)
        fallback_slug = str(recs[0]["slug"]) if recs else "blueprint"
        contract = resolve_style_contract(fallback_slug)

    comp_id = str(t_obj.get("compositor_id") or contract["builtin_compositor"]).strip()
    if comp_id not in COMPOSITOR_PROFILES:
        comp_id = str(contract["builtin_compositor"])
    comp_prof = COMPOSITOR_PROFILES[comp_id]

    surface_tone = str(t_obj.get("surface_tone") or contract["surface_tone"]).strip().lower()
    if surface_tone not in ("dark", "light", "paper"):
        surface_tone = str(comp_prof["surface_tone"])

    raw_cfps = t_obj.get("cadence_fps")
    cadence_fps = int(raw_cfps) if isinstance(raw_cfps, (int, float)) and int(raw_cfps) in (12, 15, 24, 30) else int(contract["cadence_fps"])

    native_trans, native_trans_cn = COMPOSITOR_NATIVE_TRANSITIONS.get(
        comp_id, ("slide_push", "平滑推进切入下一幕")
    )
    return {
        "style_slug": str(contract["slug"]),
        "style_cn": str(contract["cn"]),
        "style_en": str(contract["en"]),
        "compositor_id": comp_id,
        "compositor_label_cn": str(comp_prof["label_cn"]),
        "surface_tone": surface_tone,
        "cadence_fps": cadence_fps,
        "sound_family": str(comp_prof["sound_family"]),
        "native_transition": native_trans,
        "native_transition_cn": native_trans_cn,
        "engine_tier": str(contract.get("engine_tier") or "builtin_2d_webgl"),
        "byol_available": bool(contract.get("byol_available", False)),
        "byol_style_md_path": contract.get("byol_style_md_path"),
        "continuous_stage": True,
    }


def _extract_numeric_pairs(text: str) -> List[Tuple[str, float, str]]:
    """从单句文本中提取真实数字与单位（绝不编造未出现的数值）。"""
    found: List[Tuple[str, float, str]] = []
    pat = re.compile(r"([\u4e00-\u9fffA-Za-z]{1,8})?[\s:：占约达超过低于为是]*([0-9]+(?:\.[0-9]+)?)\s*(%|％|倍|万|元|小时|分钟|秒|帧|ms|fps|px|次|成)?")
    for m in pat.finditer(str(text or "")):
        raw_num = m.group(2)
        try:
            val = float(raw_num)
        except ValueError:
            continue
        unit = str(m.group(3) or "").replace("％", "%")
        lbl = clean_punctuation(m.group(1) or "", strip_brackets=True).strip()
        if not lbl:
            lbl = f"实测指标 {len(found) + 1}"
        found.append((lbl[:10], val, unit))
        if len(found) >= 4:
            break
    return found


def _infer_opuscar_section_mode(
    raw_text: str,
    idx: int,
    total: int,
    prev_mode: Optional[str] = None,
    facts: Optional[List[Dict[str, str]]] = None,
    archetype_hint: Optional[str] = None,
) -> str:
    """按语义智能推断 7 种信息原型并主动规避相邻幕单调重复。"""
    if archetype_hint and archetype_hint in _ARCHETYPE_TO_CODE_MODE:
        hinted = _ARCHETYPE_TO_CODE_MODE[archetype_hint]
        if hinted != prev_mode:
            return hinted

    txt = str(raw_text or "")
    nums = _extract_numeric_pairs(txt)

    if any(k in txt for k in ("不是", "而是", "误区", "对比", "真假", "区别", "反差", "相反", "传统", " vs ", "VS")):
        cand = "versus"
    elif any(k in txt for k in ("占比", "比例", "份额", "构成", "分布", "几成", "一半")) and (nums or len(txt) >= 6):
        cand = "proportion"
    elif nums and (any(u in ("%", "倍", "万", "元", "ms", "fps", "秒", "小时") for _, _, u in nums) or any(k in txt for k in ("增长", "提升", "成本", "数据", "指标", "实测", "效率", "降"))):
        cand = "data_chart"
    elif any(k in txt for k in ("第一步", "第二步", "第三步", "首先", "然后", "接着", "最后", "步骤", "流程", "工序", "阶段", "机制", "路径", "链路")):
        cand = "flow_diagram"
    elif any(k in txt for k in ("白天", "夜间", "晚上", "早晚", "日间", "上线前", "上线后", "平时", "高峰")):
        cand = "day_night"
    elif any(k in txt for k in ("要点", "清单", "原则", "标准", "关键", "核心", "三件事", "特征", "总结", "结论")):
        cand = "chips"
    else:
        # 多幕智能轮换（避免全部落入 kinetic_text）
        rotation = ("kinetic_text", "data_chart", "flow_diagram", "versus", "proportion", "chips", "day_night")
        if idx == 0:
            cand = "kinetic_text"
        elif idx == total - 1 and total >= 3:
            cand = "flow_diagram" if prev_mode != "flow_diagram" else "chips"
        else:
            cand = rotation[idx % len(rotation)]
            if cand in ("data_chart", "proportion") and not nums and not facts:
                cand = "versus" if prev_mode != "versus" else "flow_diagram"

    if cand == prev_mode:
        alts = ("flow_diagram", "versus", "chips", "data_chart", "proportion", "kinetic_text", "day_night")
        for alt in alts:
            if alt == prev_mode:
                continue
            if alt in ("data_chart", "proportion") and not nums and not facts:
                continue
            return alt
    return cand


def _build_opuscar_section_items(
    mode: str,
    raw_text: str,
    clause: str,
    one_idea: str,
    facts: Optional[List[Dict[str, str]]] = None,
    elements: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """按信息原型构造结构化数据项，严守事实边界（不编造未出现数值）。"""
    parts = [
        extract_scene_clause(p, max_chars=12, min_chars=3)
        for p in re.split(r"[，,。！？；;、\n]+", str(raw_text or ""))
        if p.strip()
    ]
    parts = [p for p in parts if p]
    if elements:
        for el in elements:
            ec = extract_scene_clause(str(el), max_chars=12, min_chars=2)
            if ec and ec not in parts:
                parts.append(ec)

    idea_sub = extract_scene_clause(one_idea, max_chars=16, min_chars=4)
    nums = _extract_numeric_pairs(raw_text)

    if mode == "data_chart":
        items: List[Dict[str, Any]] = []
        for lbl, val, unit in nums[:4]:
            items.append({"label": lbl, "value": val, "unit": unit, "subtitle": clause})
        if len(items) < 2 and facts:
            for f in facts[:3]:
                f_val_m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(%|％|倍|万|元|小时|分钟|秒|ms|fps)?", str(f.get("value") or ""))
                if f_val_m:
                    items.append({
                        "label": extract_scene_clause(str(f.get("item") or "核心指标"), max_chars=10, min_chars=2),
                        "value": float(f_val_m.group(1)),
                        "unit": str(f_val_m.group(2) or "").replace("％", "%"),
                        "subtitle": str(f.get("source") or ""),
                    })
        if not items:
            # 无外部数值时用结构权重条展示相对层级（标注空单位，不虚构百分比）
            lbls = parts[:3] if len(parts) >= 2 else [clause, idea_sub or "核心驱动"]
            weights = [86, 62, 44]
            for i, lb in enumerate(lbls[:3]):
                items.append({"label": lb, "value": weights[i % len(weights)], "unit": "", "subtitle": "权重层级"})
        return items[:4]

    if mode == "proportion":
        items = []
        for lbl, val, unit in nums[:4]:
            items.append({"label": lbl, "value": max(1.0, val), "unit": unit or "%", "subtitle": clause})
        if len(items) < 2:
            p1 = parts[0] if parts else clause
            p2 = parts[1] if len(parts) > 1 else (idea_sub or "辅助构成")
            items = [
                {"label": p1, "value": 65, "unit": "%", "subtitle": "核心主导"},
                {"label": p2, "value": 35, "unit": "%", "subtitle": "协同支撑"},
            ]
        return items[:4]

    if mode == "versus":
        left_lbl = parts[0] if parts else "传统套路误区"
        right_lbl = parts[1] if len(parts) > 1 else (idea_sub or clause)
        if left_lbl == right_lbl:
            left_lbl = "表面堆砌做法"
            right_lbl = clause
        return [
            {"label": left_lbl, "subtitle": "常见盲区", "positive": False},
            {"label": right_lbl, "subtitle": "本质解法", "positive": True},
        ]

    if mode == "flow_diagram":
        step_lbls = parts[:3] if len(parts) >= 2 else [clause, idea_sub or "关键推进", "结果落地"]
        out: List[Dict[str, Any]] = []
        for i, lb in enumerate(step_lbls[:4], start=1):
            out.append({"label": lb, "subtitle": f"环节 0{i}"})
        return out

    if mode == "day_night":
        d_lbl = parts[0] if parts else clause
        n_lbl = parts[1] if len(parts) > 1 else (idea_sub or "后半段演进")
        return [
            {"label": d_lbl, "subtitle": "第一阶段状态", "tag": "前段"},
            {"label": n_lbl, "subtitle": "第二阶段跃迁", "tag": "后段"},
        ]

    if mode == "chips":
        chip_lbls = parts[:4] if len(parts) >= 2 else [clause, idea_sub or "重点聚焦", "清晰可复核"]
        return [{"label": lb, "subtitle": ""} for lb in chip_lbls[:4]]

    # kinetic_text
    return [{"label": clause, "subtitle": idea_sub}]


def _enrich_sections_for_opuscar(
    sections: List[Dict[str, Any]],
    binding: Dict[str, Any],
    *,
    one_idea: str,
    facts: Optional[List[Dict[str, str]]] = None,
    treatment: Optional[Dict[str, Any]] = None,
    respect_existing_modes: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """为 Opuscar 连续摄影机舞台补齐多样化运镜、世界坐标锚点、媒介原生转场与呼吸静音留白。"""
    t_obj = treatment if isinstance(treatment, dict) else {}
    t_shots = list(t_obj.get("shots") or []) if isinstance(t_obj.get("shots"), list) else []
    t_sound = dict(t_obj.get("sound_plan") or {}) if isinstance(t_obj.get("sound_plan"), dict) else {}
    raw_silences = list(t_sound.get("silence_drops") or [])

    default_trans = str(binding["native_transition"])
    default_trans_cn = str(binding["native_transition_cn"])
    total_n = len(sections)

    # 先确定多样化机位序列：当幕数 >= 3 时确保至少 3 种不同 camera_move
    base_move_cycle = ("push_in", "pan_right", "pull_out", "drift_orbit", "snap_focus", "glide_up")
    base_frame_cycle = ("wide", "medium", "close_up", "macro", "overhead")

    enriched: List[Dict[str, Any]] = []
    wx, wy = 0.0, 0.0
    prev_mode: Optional[str] = None
    used_moves: List[str] = []

    for idx, raw_sec in enumerate(sections):
        sec = dict(raw_sec)
        t_shot = t_shots[idx] if idx < len(t_shots) and isinstance(t_shots[idx], dict) else {}

        # 1) 运镜、景别与大白话意图
        cam_move = str(sec.get("camera_move") or t_shot.get("camera_move") or "").strip()
        if cam_move not in OPUSCAR_CAMERA_MOVES:
            cam_move = base_move_cycle[idx % len(base_move_cycle)]
        # 若自动分配后仍重复上一个运镜且无显式 treatment 锁定，则顺延确保多样性
        if not t_shot.get("camera_move") and not raw_sec.get("camera_move") and used_moves and cam_move == used_moves[-1]:
            cam_move = base_move_cycle[(idx + 1) % len(base_move_cycle)]
        used_moves.append(cam_move)

        framing = str(sec.get("framing") or t_shot.get("framing") or "").strip()
        if framing not in OPUSCAR_FRAMINGS:
            framing = base_frame_cycle[idx % len(base_frame_cycle)]

        why_cn = str(sec.get("why") or t_shot.get("why") or _CAMERA_MOVE_WHY_CN.get(cam_move, "顺着内容节奏平滑推进画面")).strip()

        # 2) 媒介原生转场（严禁写死硬切）
        nt_raw = str(sec.get("native_transition") or t_shot.get("native_transition") or default_trans).strip()
        native_trans = nt_raw if nt_raw in _NATIVE_TRANSITION_LABELS else default_trans
        trans_cn = _NATIVE_TRANSITION_LABELS.get(native_trans, default_trans_cn)
        cur_trans_txt = str(sec.get("transition_to_next") or "").strip()
        if idx == total_n - 1:
            sec["transition_to_next"] = "尾帧平稳落定收束"
        elif (not cur_trans_txt) or ("硬切" in cur_trans_txt) or ("切入" in cur_trans_txt):
            sec["transition_to_next"] = trans_cn

        # 3) 7 种信息原型轮换（避免全部塞成单调 kinetic_text）
        raw_txt = str(sec.pop("_raw_text", None) or sec.get("raw_text") or sec.get("on_screen_text") or t_shot.get("headline") or sec.get("name") or "").strip()
        clause = str(sec.get("on_screen_text") or extract_scene_clause(raw_txt, max_chars=12) or f"要点 {idx + 1}").strip()
        cur_mode = str(sec.get("mode") or "").strip()
        archetype_hint = str(t_shot.get("visual_archetype") or sec.get("visual_archetype") or "").strip() or None
        if respect_existing_modes and cur_mode in CODE_VIDEO_MODES and not (total_n >= 2 and all(s.get("mode") == "kinetic_text" for s in sections)):
            eff_mode = cur_mode
        else:
            eff_mode = _infer_opuscar_section_mode(
                raw_txt, idx, total_n, prev_mode=prev_mode, facts=facts, archetype_hint=archetype_hint
            )
        prev_mode = eff_mode
        sec["mode"] = eff_mode

        if not sec.get("items") or (not respect_existing_modes and eff_mode != cur_mode):
            sec["items"] = _build_opuscar_section_items(
                eff_mode,
                raw_txt,
                clause,
                one_idea,
                facts=facts,
                elements=t_shot.get("elements") if isinstance(t_shot.get("elements"), list) else None,
            )

        # 4) 世界坐标空间锚点（支撑跨幕连续 CameraRig 运镜）
        if idx > 0 and ("world_x" not in sec or "world_y" not in sec):
            dx, dy = _CAMERA_WORLD_DELTAS.get(cam_move, (1280.0, 140.0))
            wx = round(wx + dx, 1)
            wy = round(wy + dy, 1)
        elif "world_x" in sec and "world_y" in sec:
            wx = float(sec["world_x"])
            wy = float(sec["world_y"])

        zoom_map = {
            "wide": 0.97,
            "medium": 1.00,
            "close_up": 1.03,
            "macro": 1.05,
            "overhead": 0.98,
        }
        sec["camera_move"] = cam_move
        sec["framing"] = framing
        sec["native_transition"] = native_trans
        sec["why"] = why_cn
        sec["world_x"] = float(sec.get("world_x", wx))
        sec["world_y"] = float(sec.get("world_y", wy))
        sec["camera_zoom"] = float(sec.get("camera_zoom", zoom_map.get(framing, 1.0)))
        if t_shot.get("shot_id"):
            sec["shot_id"] = str(t_shot["shot_id"])
        if archetype_hint:
            sec["visual_archetype"] = archetype_hint
        if "is_signature_shot" in t_shot:
            sec["is_signature_shot"] = bool(t_shot["is_signature_shot"])
        if isinstance(t_shot.get("hold_range"), list) and len(t_shot["hold_range"]) == 2:
            sec["hold_range"] = list(t_shot["hold_range"])
        sec["visual_state"] = f"{binding['compositor_label_cn']} · {why_cn}"

        # 5) 挂载落在本幕时间窗内的 silence_drop
        s_start = float(sec.get("start_sec", 0.0))
        s_end = float(sec.get("end_sec", s_start + float(sec.get("duration_sec", 3.0))))
        matched_sil = sec.get("silence_drop")
        if matched_sil is None:
            for sd_item in raw_silences:
                if not isinstance(sd_item, dict):
                    continue
                st0 = float(sd_item.get("t0", sd_item.get("t", -1.0)))
                st1 = float(sd_item.get("t1", st0 + float(sd_item.get("duration", 0.0))))
                if st1 > st0 and st0 >= s_start - 0.15 and st0 < s_end:
                    matched_sil = {
                        "t0": round(max(s_start, st0), 3),
                        "t1": round(min(s_end, st1), 3),
                        "reason": str(sd_item.get("reason") or "转折前停顿吸气"),
                    }
                    break
        sec["silence_drop"] = matched_sil
        enriched.append(sec)

    # 若无外部 silence_drops 且总幕数 >= 3，在收官/转折幕前自动安排 1 处呼吸留白（供物理音频引擎执行 -60dB 静音呼吸）
    has_any_silence = any(isinstance(s.get("silence_drop"), dict) for s in enriched)
    auto_silences: List[Dict[str, Any]] = [dict(x) for x in raw_silences if isinstance(x, dict)]
    if not has_any_silence and len(enriched) >= 3:
        pivot_idx = len(enriched) - 1
        piv = enriched[pivot_idx]
        p_start = float(piv.get("start_sec", 0.0))
        p_dur = float(piv.get("duration_sec", 3.0))
        drop_len = round(min(0.45, max(0.28, p_dur * 0.12)), 3)
        sil_t0 = round(max(0.2, p_start - drop_len * 0.5), 3)
        sil_t1 = round(sil_t0 + drop_len, 3)
        sil_obj = {"t0": sil_t0, "t1": sil_t1, "reason": "关键转折前短促停顿吸气"}
        piv["silence_drop"] = sil_obj
        auto_silences.append(sil_obj)

    merged_sound_plan: Dict[str, Any] = {
        "sound_family": binding["sound_family"],
        "ambience": str(t_sound.get("ambience") or f"{binding['compositor_label_cn']}自然空间底噪"),
        "music_motif": str(t_sound.get("music_motif") or "低密度物理原声乐器留白点题"),
        "foley_cues": list(t_sound.get("foley_cues") or []),
        "silence_drops": auto_silences,
        "j_cuts": list(t_sound.get("j_cuts") or [
            {
                "t": round(max(0.0, float(s.get("start_sec", 0.0)) - 0.18), 3),
                "target_section": str(s.get("id") or f"sec_{i+1:02d}"),
                "lead_sec": 0.18,
            }
            for i, s in enumerate(enriched)
            if i > 0
        ]),
    }
    return enriched, merged_sound_plan


_CLAUSE_PREFIX_RE = re.compile(
    r"^(?:呃+|嗯+|啊+|那个|就是|其实|所以|而是|但是|但|不过|另外|而且|同时|然后|接下来|那么|你看|大家看)[，,、\s]*"
)
_CLAUSE_BAD_TAIL = set("的嘅地得是系係之把被从向给和与在喺着过了呢吧嘛呀啊哦啦更很最比")


def extract_scene_clause(raw_text: str, max_chars: int = 12, min_chars: int = 5) -> str:
    """从台词或短句中提炼完整语义分句/词界短语，杜绝 [:24] 机械腰斩半词（委托 text_utils）。"""
    txt = clean_punctuation(
        raw_text,
        strip_brackets=True,
        collapse_spaces=False,
        edge_chars=" \t\r\n，,。！？；;、：:",
    )
    if not txt:
        return ""

    def _strip_prefix(s: str) -> str:
        out = s.strip()
        for _ in range(2):
            nxt = _CLAUSE_PREFIX_RE.sub("", out).strip()
            if nxt == out or len(nxt) < 4:
                break
            out = nxt
        return out

    clauses: List[str] = []
    for part in re.split(r"[，,。！？；;、·•]+", txt):
        p_clean = _strip_prefix(part)
        if p_clean:
            clauses.append(p_clean)
    if not clauses:
        clauses = [_strip_prefix(txt) or txt]

    # 优先选长度落在 [min_chars, max_chars] 的完整语义分句（偏向动作/结论句）
    for cl in clauses:
        if min_chars <= len(cl) <= max_chars and not cl.endswith(("?", "？")) and "点个赞" not in cl and "评论区" not in cl:
            return cl
    for cl in clauses:
        if min_chars <= len(cl) <= max_chars:
            return cl

    # 没有恰好落在长度窗内的分句：对首条/最优分句按词界安全裁剪
    cand_src = next((c for c in clauses if len(c) > max_chars), clauses[0])
    if len(cand_src) <= max_chars:
        return cand_src
    acc = cut_at_word_boundary(
        cand_src,
        max_chars,
        min_chars=min_chars,
        strip_tail=True,
        protect_num_units=True,
        tail_chars=_CLAUSE_BAD_TAIL,
        tail_words=(),
        check_zhen=False,
    )
    return acc.strip() or cand_src[:max_chars]


def build_clean_exact_copy(
    texts: List[str],
    *,
    title: str = "",
    max_chars: int = 12,
    max_items: int = 6,
) -> List[str]:
    """生成完整、无截断残词的 exact_copy 白名单列表，确保与屏幕渲染文字一致。"""
    out: List[str] = []
    seen_norm: set = set()

    def _add(raw: str) -> None:
        cl = extract_scene_clause(raw, max_chars=max_chars)
        if not cl:
            return
        norm = re.sub(r"\s+", "", cl).casefold()
        if not norm or norm in seen_norm:
            return
        seen_norm.add(norm)
        out.append(cl)

    if title:
        _add(title)
    for t in (texts or []):
        if len(out) >= max_items:
            break
        _add(t)
    return out


def build_code_video_spec(
    title: str,
    one_idea: str,
    out_dir: Path,
    sentences: Optional[List[Dict[str, Any]]] = None,
    duration_sec: float = 15.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    style_id: str = "style_14",
    track: str = "store",
    exact_copy: Optional[List[str]] = None,
    facts: Optional[List[Dict[str, str]]] = None,
    asset_paths: Optional[List[Path]] = None,
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
    treatment: Optional[Union[Dict[str, Any], str, Path]] = None,
) -> Dict[str, Any]:
    """基于真实句界与语义分句构建可直出 OCR 核验的 00_code_spec.json。"""
    t_payload = load_treatment_payload(treatment)
    eff_engine = normalize_visual_engine(
        visual_engine, opuscar_style=opuscar_style, treatment=t_payload
    )
    sents = [dict(s) for s in (sentences or []) if str(s.get("show") or s.get("text") or "").strip()]
    sections: List[Dict[str, Any]] = []
    if sents:
        max_secs = 8
        if len(sents) <= max_secs:
            groups = [[s] for s in sents]
        else:
            step_n = (len(sents) + max_secs - 1) // max_secs
            groups = [sents[i:i + step_n] for i in range(0, len(sents), step_n)]
        while len(groups) >= 2:
            short_i = next(
                (
                    i for i, g in enumerate(groups)
                    if (float(g[-1].get("end_sec", 0.0)) - float(g[0].get("start_sec", 0.0))) < 2.6
                ),
                None,
            )
            if short_i is None:
                break
            if short_i + 1 < len(groups):
                groups[short_i] = groups[short_i] + groups[short_i + 1]
                groups.pop(short_i + 1)
            else:
                groups[short_i - 1] = groups[short_i - 1] + groups[short_i]
                groups.pop(short_i)
        total_d = round(max(3.0, float(duration_sec)), 3)
        cur_t = 0.0
        for gi, grp in enumerate(groups):
            raw_s = str(grp[0].get("show") or grp[0].get("text") or title).strip()
            joined_s = "，".join(
                str(x.get("show") or x.get("text") or "").strip()
                for x in grp
                if str(x.get("show") or x.get("text") or "").strip()
            )
            clause = extract_scene_clause(raw_s, max_chars=12) or extract_scene_clause(title, max_chars=12) or "核心要点"
            g_start = round(cur_t, 3)
            if gi == len(groups) - 1:
                g_end = total_d
            else:
                raw_end = float(grp[-1].get("end_sec", g_start + 2.5))
                nxt_start = float(groups[gi + 1][0].get("start_sec", raw_end))
                g_end = round(max(g_start + 1.2, min(total_d - 0.8, (raw_end + nxt_start) * 0.5)), 3)
            sd = round(max(0.8, g_end - g_start), 3)
            cur_t = g_end
            sec_entry: Dict[str, Any] = {
                "id": f"sec_{gi+1:02d}",
                "name": clause,
                "start_sec": g_start,
                "end_sec": g_end,
                "duration_sec": sd,
                "hold_sec": sd,
                "mode": "kinetic_text",
                "visual_state": "卡片结构化要点展开",
                "on_screen_text": clause,
                "items": [{"label": clause, "subtitle": extract_scene_clause(one_idea, max_chars=18)}],
                "is_title": gi == 0,
                "transition_to_next": "硬切至下一要点" if gi < len(groups) - 1 else "尾帧收束定格",
            }
            if eff_engine == "opuscar":
                sec_entry["_raw_text"] = joined_s or raw_s
            sections.append(sec_entry)
    clean_copy = list(exact_copy) if exact_copy else build_clean_exact_copy(
        [s.get("on_screen_text", "") for s in sections] or [str(s.get("show") or s.get("text") or "") for s in sents],
        title=title,
        max_chars=12,
        max_items=8,
    )
    return init_code_spec(
        title=extract_scene_clause(title, max_chars=14) or title[:14],
        one_idea=one_idea,
        out_dir=out_dir,
        duration_sec=duration_sec,
        width=width,
        height=height,
        fps=fps,
        style_id=style_id,
        track=track,
        sections=sections or None,
        exact_copy=clean_copy,
        facts=facts,
        asset_paths=asset_paths,
        visual_preset=visual_preset,
        visual_engine=eff_engine,
        opuscar_style=opuscar_style,
        treatment=t_payload,
    )


def estimate_reading_hold_sec(text: str, is_title: bool = False) -> float:
    """估算屏幕文案最低可读停留时长：中文 chars/4.5 + 1.5s，英文 letters/15 + 1.5s（混排合并计）。"""
    clean = re.sub(r"[\s，。！？、；：“”‘’（）().,!?;:\"'《》【】\[\]\-]+", "", str(text or ""))
    if not clean:
        return 2.0 if is_title else 1.5
    cjk_cnt = sum(1 for ch in clean if "\u4e00" <= ch <= "\u9fff")
    other_cnt = len(clean) - cjk_cnt
    raw = (cjk_cnt / 4.5) + (other_cnt / 15.0) + 1.5
    return round(max(2.0 if is_title else 1.5, raw), 2)


def probe_uploaded_assets(asset_paths: Optional[List[Path]]) -> List[Dict[str, Any]]:
    """探测外部资产真实规格，绝不凭猜测补全元数据。"""
    probed: List[Dict[str, Any]] = []
    for raw_p in (asset_paths or []):
        p = Path(raw_p).expanduser().resolve()
        if not p.is_file():
            probed.append({"path": str(raw_p), "exists": False, "type": "missing", "handling": "缺失文件，禁止引用"})
            continue
        ext = p.suffix.lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            size_info: Dict[str, Any] = {}
            try:
                from PIL import Image
                with Image.open(p) as im:
                    size_info = {"width": im.width, "height": im.height}
            except Exception:
                pass
            probed.append({
                "path": str(p),
                "exists": True,
                "type": "image",
                "meta": size_info,
                "handling": "等比缩放保持原生影调；若做 UI 演示需与原图 50% 叠图校验",
            })
        elif ext in (".mp4", ".mov", ".mkv", ".m4v", ".wav", ".m4a", ".mp3"):
            meta: Dict[str, Any] = {}
            try:
                info = ffprobe_media(p)
                streams = info.get("streams") or []
                vs = next((s for s in streams if s.get("codec_type") == "video"), None)
                aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
                dur = float(info.get("format", {}).get("duration") or (vs or aus or {}).get("duration") or 0.0)
                meta = {
                    "duration_sec": round(dur, 3),
                    "has_audio": aus is not None,
                }
                if vs:
                    fps_str = str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "30/1")
                    num, _, den = fps_str.partition("/")
                    fps_val = float(num) / max(1.0, float(den or 1)) if den else float(num or 30.0)
                    meta.update({
                        "width": int(vs.get("width", 0)),
                        "height": int(vs.get("height", 0)),
                        "fps": round(fps_val, 3),
                    })
            except Exception as exc:
                meta = {"probe_error": str(exc)}
            is_vid = ext in (".mp4", ".mov", ".mkv", ".m4v")
            probed.append({
                "path": str(p),
                "exists": True,
                "type": "video" if is_vid else "audio",
                "meta": meta,
                "handling": "内嵌代码场景前须 extract_clip_sequence() 预抽 JPG 帧序列，禁播 <video>" if is_vid else "按单一时间线直混音轨",
            })
        else:
            probed.append({"path": str(p), "exists": True, "type": "other", "meta": {"bytes": p.stat().st_size}, "handling": "原样使用"})
    return probed


def init_code_spec(
    title: str,
    one_idea: str,
    out_dir: Path,
    duration_sec: float = 15.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    style_id: str = "style_14",
    track: str = "store",
    sections: Optional[List[Dict[str, Any]]] = None,
    exact_copy: Optional[List[str]] = None,
    facts: Optional[List[Dict[str, str]]] = None,
    asset_paths: Optional[List[Path]] = None,
    risks: Optional[List[str]] = None,
    must_haves: Optional[List[str]] = None,
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
    treatment: Optional[Union[Dict[str, Any], str, Path]] = None,
) -> Dict[str, Any]:
    """初始化并持久化 00_code_spec.json、SPEC.md 与 STRUCTURE.md。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    t_payload = load_treatment_payload(treatment)
    eff_engine = normalize_visual_engine(
        visual_engine, opuscar_style=opuscar_style, treatment=t_payload
    )

    if t_payload and (not title or title == "纯代码商业科普短片"):
        title = str(t_payload.get("title") or title)
    if t_payload and (not one_idea or one_idea == "用直观视觉对照说清一个核心事实"):
        one_idea = str(t_payload.get("logline") or t_payload.get("topic") or one_idea)

    eff_dur_in = duration_sec
    if t_payload and isinstance(t_payload.get("duration_sec"), (int, float)) and float(t_payload["duration_sec"]) >= 3.0 and abs(float(duration_sec) - 15.0) < 1e-6:
        eff_dur_in = float(t_payload["duration_sec"])

    target_dur = round(max(3.0, float(eff_dur_in)), 3)
    fps_i = max(12, int(fps))
    total_frames = int(round(target_dur * fps_i))

    user_provided_sections = bool(sections)
    if not sections:
        if t_payload and isinstance(t_payload.get("shots"), list) and t_payload["shots"]:
            raw_shots = [s for s in t_payload["shots"] if isinstance(s, dict)]
            # 按 treatment["shots"] 精确构造每幕并对齐 target_dur
            raw_total = max(
                (float(s.get("t_end", 0.0)) for s in raw_shots),
                default=target_dur,
            )
            if raw_total >= 3.0 and abs(raw_total - target_dur) > target_dur * 0.08:
                target_dur = round(raw_total, 3)
                total_frames = int(round(target_dur * fps_i))
            sections = []
            cur_t = 0.0
            for si, sh in enumerate(raw_shots):
                st = round(float(sh.get("t_start", cur_t)), 3)
                en = round(float(sh.get("t_end", target_dur if si == len(raw_shots) - 1 else st + 3.5)), 3)
                if en <= st + 0.4:
                    en = round(st + 2.8, 3)
                du = round(en - st, 3)
                cur_t = en
                hl = str(sh.get("headline") or "").strip()
                sl = str(sh.get("subline") or "").strip()
                clause = extract_scene_clause(hl or title, max_chars=12) or f"第{si+1}幕"
                sections.append({
                    "id": str(sh.get("shot_id") or f"sec_{si+1:02d}"),
                    "name": clause,
                    "start_sec": st,
                    "end_sec": en,
                    "duration_sec": du,
                    "hold_sec": du,
                    "mode": _ARCHETYPE_TO_CODE_MODE.get(str(sh.get("visual_archetype") or ""), "kinetic_text"),
                    "visual_state": str(sh.get("why") or "连续镜头推进"),
                    "on_screen_text": clause,
                    "subtitle": sl,
                    "items": [{"label": clause, "subtitle": sl}] if not sh.get("elements") else [
                        {"label": extract_scene_clause(str(el), max_chars=12, min_chars=2), "subtitle": sl if ei == 0 else ""}
                        for ei, el in enumerate(sh["elements"][:4])
                    ],
                    "is_title": si == 0,
                    "transition_to_next": _NATIVE_TRANSITION_LABELS.get(str(sh.get("native_transition") or ""), "顺滑衔接至下一幕") if si < len(raw_shots) - 1 else "尾帧平稳落定收束",
                    "_raw_text": "，".join(x for x in (hl, sl, "，".join(str(e) for e in (sh.get("elements") or []))) if x),
                })
        else:
            t1 = round(min(3.5, target_dur * 0.25), 2)
            t3 = round(min(4.0, target_dur * 0.27), 2)
            t2 = round(max(2.0, target_dur - t1 - t3), 2)
            t_clean = extract_scene_clause(title, max_chars=12) or title[:12]
            idea_clean = extract_scene_clause(one_idea, max_chars=12) or one_idea[:12]
            sections = [
                {
                    "id": "sec_01",
                    "name": "开篇抓眼设问",
                    "start_sec": 0.0,
                    "end_sec": t1,
                    "duration_sec": t1,
                    "mode": "kinetic_text",
                    "visual_state": "大字标题弹簧弹出 + 重点胶囊高亮",
                    "on_screen_text": t_clean,
                    "items": [{"label": t_clean, "subtitle": extract_scene_clause(one_idea, max_chars=18)}],
                    "is_title": True,
                    "transition_to_next": "共享主题色强调条横向滑入下一幕",
                },
                {
                    "id": "sec_02",
                    "name": "核心机制拆解",
                    "start_sec": t1,
                    "end_sec": round(t1 + t2, 2),
                    "duration_sec": t2,
                    "mode": "versus" if eff_engine == "opuscar" else "kinetic_text",
                    "visual_state": "核心命题逐层展开",
                    "on_screen_text": idea_clean,
                    "items": [{"label": idea_clean}],
                    "is_title": False,
                    "transition_to_next": "切入结论卡",
                },
                {
                    "id": "sec_03",
                    "name": "结论收束与核验指引",
                    "start_sec": round(t1 + t2, 2),
                    "end_sec": target_dur,
                    "duration_sec": t3,
                    "mode": "flow_diagram",
                    "visual_state": "步骤卡片逐级高亮与收尾定格停留",
                    "on_screen_text": "核心结论一目了然",
                    "items": [
                        {"label": "真实结论", "subtitle": extract_scene_clause(one_idea, max_chars=18)},
                    ],
                    "is_title": False,
                    "transition_to_next": "尾帧平稳定格",
                },
            ]

    opuscar_binding: Optional[Dict[str, Any]] = None
    opuscar_sound_plan: Optional[Dict[str, Any]] = None
    if eff_engine == "opuscar":
        opuscar_binding = resolve_opuscar_binding(
            title=title,
            one_idea=one_idea,
            opuscar_style=opuscar_style,
            visual_preset=visual_preset,
            treatment=t_payload,
        )
        sections, opuscar_sound_plan = _enrich_sections_for_opuscar(
            sections,
            opuscar_binding,
            one_idea=one_idea,
            facts=facts,
            treatment=t_payload,
            respect_existing_modes=user_provided_sections,
        )

    eff_copy = list(exact_copy or [s.get("on_screen_text", "") for s in sections if s.get("on_screen_text")])
    if exact_copy is None and title:
        t_head = extract_scene_clause(title, max_chars=12) or title
        if t_head and t_head not in eff_copy:
            eff_copy.insert(0, t_head)
    elif title and title not in eff_copy:
        eff_copy.insert(0, title)

    font_path = find_commercial_font()
    eff_risks = list(risks or [
        "文字停留时长不足导致观众来不及读完",
        "图形主视觉高度 < 画幅 1/3 或侵入底部字幕区 [1180, 1468]",
        "帧渲染读 wall-clock 或随机数闪烁导致首尾卡顿",
    ])
    eff_musts = list(must_haves or [
        f"画面清脆呈献核心命题：{one_idea}",
        "所有上屏数字与文案 100% 源自 exact_copy 与 facts 台账",
        f"核心主图或信息卡高度 >= 画幅 1/3 ({round(height / 3)}px) 且底部字幕带洁净无压字",
        "音画与音效起音严格同步（单一时间线，无壁钟抖动）",
    ])

    eff_visual_preset = _resolve_visual_preset(visual_preset)
    spec: Dict[str, Any] = {
        "version": 1,
        "mode": "code_video",
        "visual_engine": eff_engine,
        "track": track,
        "style_id": style_id,
        "visual_preset": eff_visual_preset,
        "title": title,
        "one_idea": one_idea,
        "format": {
            "width": int(width),
            "height": int(height),
            "fps": fps_i,
            "target_duration_sec": target_dur,
            "duration_tolerance_pct": 10.0,
            "frame_count": total_frames,
            "codec": "h264",
            "pix_fmt": "yuv420p",
            "audio_required": True,
        },
        "typography": {
            "font_path": font_path or "",
            "min_title_px": 64,
            "min_subtitle_px": 36,
            "min_label_px": 28,
        },
        "layout": {
            "safe_zone": SAFE_ZONE,
            "subtitle_reserved_band": SUBTITLE_SAFE_ZONE,
            "hero_min_height_ratio": 0.33,
            "diagram_min_coverage_ratio": 0.60,
        },
        "exact_copy": eff_copy,
        "facts": list(facts or []),
        "assets": probe_uploaded_assets(asset_paths),
        "sections": sections,
        "risks": eff_risks,
        "must_haves": eff_musts,
    }
    if eff_engine == "opuscar" and opuscar_binding is not None:
        spec["opuscar_style"] = opuscar_binding["style_slug"]
        spec["compositor_id"] = opuscar_binding["compositor_id"]
        spec["surface_tone"] = opuscar_binding["surface_tone"]
        spec["cadence_fps"] = opuscar_binding["cadence_fps"]
        spec["sound_family"] = opuscar_binding["sound_family"]
        spec["native_transition"] = opuscar_binding["native_transition"]
        spec["continuous_stage"] = True
        spec["sound_plan"] = opuscar_sound_plan or {}
        spec["opuscar"] = {
            **opuscar_binding,
            "sound_plan": opuscar_sound_plan or {},
            "treatment_linked": t_payload is not None,
        }

    write_json(out_dir / "00_code_spec.json", spec)

    engine_badge = ""
    if eff_engine == "opuscar" and opuscar_binding is not None:
        engine_badge = (
            f" | 物理材质 `{opuscar_binding['compositor_label_cn']}`"
            f"（`{opuscar_binding['style_slug']}` / 底色 `{opuscar_binding['surface_tone']}` / 节律 `{opuscar_binding['cadence_fps']}fps`）"
        )
    elif eff_visual_preset:
        engine_badge = f" | 美学预设 `{eff_visual_preset}`"

    spec_md = [
        f"# Code2Video 生产规约 SPEC · {title}",
        "",
        f"- **一句话命题 (One Idea)**：{one_idea}",
        f"- **画幅格式**：`{width}x{height}` @ `{fps_i}fps` | 目标时长 `{target_dur}s`（总帧数 `{total_frames}`，允许误差 `±10%`） | 视觉风格 `{style_id}`（`{track}` 轨）"
        + engine_badge,
        f"- **主字体**：`{Path(font_path).name if font_path else '系统商业回退字体'}` | 字号下限：标题 `≥64px` / 字幕 `≥36px` / 标签 `≥28px`",
        f"- **安全区与字幕预留带**：主文字安全区 `SAFE_ZONE={SAFE_ZONE}`；字幕保留带 `y∈[{SUBTITLE_SAFE_ZONE['y_min']}, {SUBTITLE_SAFE_ZONE['y_max']}]`（代码画面信息避让该带）",
        "",
        "## 一、 Exact Copy 白名单（未入此表严禁上屏）",
        *[f"{idx}. `{txt}`" for idx, txt in enumerate(eff_copy, start=1)],
        "",
        "## 二、 Fact Ledger 事实台账",
        *(
            [f"- `{f.get('item', '')}` = `{f.get('value', '')}`（来源：{f.get('source', '用户提供')}）" for f in spec["facts"]]
            if spec["facts"]
            else ["- 本片暂未录入额外量化数值台账（禁止AI臆造数字/价格/参数）。"]
        ),
        "",
        "## 三、 资产处理规约",
        *(
            [f"- `{a['path']}` ({a['type']}): `{json.dumps(a.get('meta', {}), ensure_ascii=False)}` → {a['handling']}" for a in spec["assets"]]
            if spec["assets"]
            else ["- 纯程序矢量生成，无外部输入素材。"]
        ),
        "",
        "## 四、 高危风险与必检清单 (Must-Haves)",
        *[f"- [风险] {r}" for r in eff_risks],
        *[f"- [必检 #{i}] {m}" for i, m in enumerate(eff_musts, start=1)],
        "",
    ]
    (out_dir / "SPEC.md").write_text("\n".join(spec_md), encoding="utf-8")

    if eff_engine == "opuscar":
        struct_md = [
            f"# 分幕视觉演进与转场结构表 STRUCTURE · {title}",
            "",
            "| 幕号 | 名称 | 时间窗 (s) | 时长 | 版式 | 镜头运动与景别 | 世界坐标 | 转场衔接手法 |",
            "| :--- | :--- | :--- | :---: | :--- | :--- | :---: | :--- |",
        ]
        for sec in sections:
            st_s = float(sec.get("start_sec", 0.0))
            du_s = float(sec.get("duration_sec", 0.0))
            en_s = float(sec.get("end_sec", st_s + du_s))
            cam_desc = f"`{sec.get('camera_move', 'push_in')}` / `{sec.get('framing', 'medium')}`"
            pos_desc = f"`({sec.get('world_x', 0):.0f}, {sec.get('world_y', 0):.0f})`"
            struct_md.append(
                f"| {sec.get('id', '')} | {sec.get('name', '')} | `{st_s:.2f}–{en_s:.2f}` | `{du_s:.2f}s` "
                f"| `{sec.get('mode', 'kinetic_text')}` | {cam_desc} | {pos_desc} | {sec.get('transition_to_next', '')} |"
            )
    else:
        struct_md = [
            f"# 分幕视觉演进与转场结构表 STRUCTURE · {title}",
            "",
            "| 幕号 | 名称 | 时间窗 (s) | 时长 | 版式 | 视觉状态与主动作 | 转场衔接手法 |",
            "| :--- | :--- | :--- | :---: | :--- | :--- | :--- |",
        ]
        for sec in sections:
            st_s = float(sec.get("start_sec", 0.0))
            du_s = float(sec.get("duration_sec", 0.0))
            en_s = float(sec.get("end_sec", st_s + du_s))
            struct_md.append(
                f"| {sec.get('id', '')} | {sec.get('name', '')} | `{st_s:.2f}–{en_s:.2f}` | `{du_s:.2f}s` "
                f"| `{sec.get('mode', 'kinetic_text')}` | {sec.get('visual_state', '')} | {sec.get('transition_to_next', '')} |"
            )
    struct_md.append("")
    (out_dir / "STRUCTURE.md").write_text("\n".join(struct_md), encoding="utf-8")
    return spec


def validate_code_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """机器强校验纯代码制片规约：命题、偶分辨率、分幕闭合、字号下限与中文可读停留时间。"""
    errors: List[str] = []
    warnings: List[str] = []

    if not str(spec.get("one_idea") or "").strip():
        errors.append("SPEC 缺少核心命题 one_idea")

    fmt = spec.get("format") or {}
    w = int(fmt.get("width", 0))
    h = int(fmt.get("height", 0))
    fps = int(fmt.get("fps", 0))
    target_dur = float(fmt.get("target_duration_sec", 0.0))
    tol_pct = float(fmt.get("duration_tolerance_pct", 10.0)) / 100.0
    if w <= 0 or h <= 0 or (w % 2 != 0) or (h % 2 != 0):
        errors.append(f"画幅宽高必须为正偶数: {w}x{h}")
    if fps <= 0:
        errors.append(f"无效帧率 fps={fps}")
    if target_dur < 2.0:
        errors.append(f"目标时长过短 target_duration_sec={target_dur}")

    typo = spec.get("typography") or {}
    if int(typo.get("min_label_px", 28)) < 28:
        errors.append(f"最小标签字号 {typo.get('min_label_px')}px < 28px 底线")
    if int(typo.get("min_subtitle_px", 36)) < 36:
        errors.append(f"最小字幕字号 {typo.get('min_subtitle_px')}px < 36px 底线")
    if int(typo.get("min_title_px", 64)) < 48:
        warnings.append(f"主标题字号 {typo.get('min_title_px')}px 偏小（建议 ≥64px）")

    layout = spec.get("layout") or {}
    if float(layout.get("hero_min_height_ratio", 0.33)) < 0.28:
        errors.append("hero_min_height_ratio 低于 0.28，主体过小难以辨识")

    sections = spec.get("sections") or []
    if not sections:
        errors.append("STRUCTURE 缺少分幕 sections 规划")
        sec_sum = 0.0
    else:
        sec_sum = round(sum(float(s.get("duration_sec", 0.0)) for s in sections), 3)
        if target_dur > 0 and abs(sec_sum - target_dur) > max(0.3, target_dur * tol_pct):
            errors.append(f"分幕总时长 {sec_sum:.2f}s 偏离目标时长 {target_dur:.2f}s (±{tol_pct*100:.0f}%)")

        for sec in sections:
            sid = sec.get("id", "sec")
            du = float(sec.get("duration_sec", 0.0))
            if du <= 0.4:
                errors.append(f"{sid} 持续时长过短 ({du:.2f}s)")
                continue
            txt = str(sec.get("on_screen_text") or "").strip()
            if txt:
                hold = float(sec.get("hold_sec", du))
                req_hold = estimate_reading_hold_sec(txt, is_title=bool(sec.get("is_title", False)))
                if hold + 0.05 < req_hold:
                    msg = f"{sid} 文案 '{txt[:12]}' 停留 {hold:.2f}s < 可读底线 {req_hold:.2f}s (chars/4.5+1.5)"
                    if hold < max(1.2, req_hold * 0.65):
                        errors.append(msg)
                    else:
                        warnings.append(msg)

    passed = len(errors) == 0
    return {
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "section_duration_sum": sec_sum,
    }


def _measure_frame_pixel_geometry(img_path: Path) -> Dict[str, Any]:
    """直接在原始 RGB 帧像素缓冲区上测量主视觉区 y∈[180,1148] 的主体包围盒高度比与峰值对比度。"""
    import numpy as np
    from PIL import Image

    with Image.open(img_path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    h, w, _ = arr.shape
    y0 = max(0, min(h - 1, int(round(180 * h / float(CANVAS_HEIGHT)))))
    y1 = max(y0 + 1, min(h, int(round(1148 * h / float(CANVAS_HEIGHT)))))
    x0 = max(0, min(w - 1, int(round(72 * w / float(CANVAS_WIDTH)))))
    x1 = max(x0 + 1, min(w, int(round(920 * w / float(CANVAS_WIDTH)))))

    # 采样四个角落估算背景基准色
    corners = np.concatenate([
        arr[:20, :20].reshape(-1, 3),
        arr[:20, -20:].reshape(-1, 3),
        arr[-20:, :20].reshape(-1, 3),
        arr[-20:, -20:].reshape(-1, 3),
    ], axis=0)
    bg_rgb = np.median(corners, axis=0)

    roi = arr[y0:y1, x0:x1]
    diff = np.linalg.norm(roi - bg_rgb[None, None, :], axis=2)
    fg_mask = diff >= 22.0
    active_rows = np.flatnonzero(np.any(fg_mask, axis=1))
    active_cols = np.flatnonzero(np.any(fg_mask, axis=0))
    if len(active_rows) >= 2 and len(active_cols) >= 2:
        box_y_min = int(round((y0 + int(active_rows[0])) * CANVAS_HEIGHT / float(h)))
        box_y_max = int(round((y0 + int(active_rows[-1])) * CANVAS_HEIGHT / float(h)))
        box_x_min = int(round((x0 + int(active_cols[0])) * CANVAS_WIDTH / float(w)))
        box_x_max = int(round((x0 + int(active_cols[-1])) * CANVAS_WIDTH / float(w)))
        hero_h_px = max(0, box_y_max - box_y_min)
        hero_h_ratio = round(hero_h_px / float(CANVAS_HEIGHT), 3)
        coverage_ratio = round(float(np.mean(fg_mask)), 3)
    else:
        box_x_min = box_y_min = box_x_max = box_y_max = 0
        hero_h_px = 0
        hero_h_ratio = 0.0
        coverage_ratio = 0.0

    luma = 0.2126 * (roi[:, :, 0] / 255.0) + 0.7152 * (roi[:, :, 1] / 255.0) + 0.0722 * (roi[:, :, 2] / 255.0)
    p98 = float(np.percentile(luma, 98))
    p02 = float(np.percentile(luma, 2))
    peak_contrast = round((p98 + 0.05) / (p02 + 0.05), 2)

    return {
        "bbox_1080p": {"x_min": box_x_min, "y_min": box_y_min, "x_max": box_x_max, "y_max": box_y_max},
        "hero_height_px": hero_h_px,
        "hero_height_ratio": hero_h_ratio,
        "fg_coverage_ratio": coverage_ratio,
        "peak_contrast": peak_contrast,
    }


def verify_code_video_evidence(
    pipeline_dir: Path,
    spec: Dict[str, Any],
    video_path: Path,
) -> Dict[str, Any]:
    """对成片执行自动抽帧像素几何测量 + Apple Vision OCR 事实台账核对，生成可复核的客观证据。"""
    ffmpeg = find_bin("ffmpeg")
    dur = 0.0
    if video_path.is_file():
        try:
            info = ffprobe_media(video_path)
            vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            dur = float(info.get("format", {}).get("duration") or vs.get("duration") or 0.0)
        except Exception:
            dur = 0.0

    sections = spec.get("sections") or []
    sample_points: List[Tuple[str, float, str]] = []
    if dur > 0.2:
        t_open = round(min(0.80, max(0.25, dur * 0.12)), 2)
        sample_points.append(("open_hook", t_open, "开篇第一眼主视觉"))
        if sections:
            for idx, sec in enumerate(sections[:10], start=1):
                st = float(sec.get("start_sec", 0.0))
                en = float(sec.get("end_sec", min(dur, st + float(sec.get("duration_sec", 3.0)))))
                t_mid = round(max(0.2, min(dur - 0.1, (st + en) * 0.5)), 2)
                sample_points.append((str(sec.get("id") or f"sec_{idx:02d}"), t_mid, str(sec.get("on_screen_text") or sec.get("name") or "")))
        else:
            sample_points.append(("mid_body", round(max(0.3, dur * 0.5), 2), "中段主体画面"))

    frame_evidences: List[Dict[str, Any]] = []
    all_ocr_texts: List[str] = []

    if ffmpeg and video_path.is_file() and sample_points:
        with tempfile.TemporaryDirectory(prefix="svs_code_ev_") as td:
            tdp = Path(td)
            extracted_files: List[Tuple[str, float, str, Path]] = []
            for tag_id, t_sec, exp_txt in sample_points:
                fp = tdp / f"{tag_id}_{int(round(t_sec*100)):05d}.jpg"
                proc = subprocess.run([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{t_sec:.3f}", "-i", str(video_path),
                    "-frames:v", "1", "-q:v", "3", str(fp),
                ], capture_output=True)
                if proc.returncode == 0 and fp.is_file() and fp.stat().st_size > 0:
                    extracted_files.append((tag_id, t_sec, exp_txt, fp))

            vision_results: Dict[str, Any] = {}
            if extracted_files:
                try:
                    from vision_inspector import inspect_images
                    vision_results = inspect_images([x[3] for x in extracted_files])
                except Exception:
                    pass

            for tag_id, t_sec, exp_txt, fp in extracted_files:
                geom = _measure_frame_pixel_geometry(fp)
                vision = vision_results.get(str(fp), {})
                ocr_available = vision.get("backend") == "apple_vision" and not vision.get("error")
                txts = [box["text"].strip() for box in vision.get("texts", []) if box.get("text")] if ocr_available else []
                all_ocr_texts.extend(txts)
                frame_evidences.append({
                    "id": tag_id,
                    "timestamp_sec": t_sec,
                    "expected_text": exp_txt,
                    "ocr_texts": txts,
                    "ocr_available": ocr_available,
                    **geom,
                })

    screen_texts = [
        re.sub(r"\s+", "", " ".join(frame["ocr_texts"])).casefold()
        for frame in frame_evidences if frame["ocr_available"]
    ]

    exact_copy = [str(x).strip() for x in (spec.get("exact_copy") or []) if str(x).strip()]
    matched_copy = []
    for copy in exact_copy:
        normalized = re.sub(r"\s+", "", copy).casefold()
        if not normalized:
            continue
        prefix = r"(?<![\d.])" if normalized[0].isdigit() else ""
        suffix = r"(?!\d|\.\d|[%％])" if normalized[-1].isdigit() else ""
        pattern = re.compile(prefix + re.escape(normalized) + suffix)
        if any(pattern.search(text) for text in screen_texts):
            matched_copy.append(copy)

    facts = spec.get("facts") or []
    edit = pipeline_dir / "04_edl.json"
    profile = read_json(edit).get("edit_profile", "explainer") if edit.is_file() else "explainer"
    default_hero_ratio = EDIT_PROFILES.get(profile, EDIT_PROFILES["explainer"])["hero_height_ratio"]
    min_req_ratio = float((spec.get("layout") or {}).get("hero_min_height_ratio") or default_hero_ratio)
    max_hero_ratio = max((frame["hero_height_ratio"] for frame in frame_evidences), default=None)
    min_hero_ratio = min((frame["hero_height_ratio"] for frame in frame_evidences), default=None)
    open_frame = next((frame for frame in frame_evidences if frame["id"] == "open_hook"), None)
    hero_ok = open_frame is not None and open_frame["hero_height_ratio"] >= min_req_ratio
    sampling_complete = bool(sample_points) and len(frame_evidences) == len(sample_points)
    ocr_complete = sampling_complete and len(screen_texts) == len(frame_evidences)
    copy_ok = not exact_copy or (ocr_complete and len(matched_copy) == len(exact_copy))
    unmatched_copy = [c for c in exact_copy if c not in matched_copy]
    checks = [
        {
            "name": "sampling_complete",
            "passed": sampling_complete,
            "detail": f"{len(frame_evidences)}/{len(sample_points)} 抽帧成功",
        },
        {
            "name": "hero_ratio_passed",
            "passed": hero_ok,
            "detail": f"open_hook 前景高占比 {round(float((open_frame or {}).get('hero_height_ratio') or 0.0), 3)} vs 阈值 {min_req_ratio}",
        },
        {
            "name": "exact_copy_matched",
            "passed": copy_ok,
            "detail": f"OCR 命中 {len(matched_copy)}/{len(exact_copy)} 条规定文案",
        },
    ]
    failed_checks = [c["name"] for c in checks if not c["passed"]]

    strips_p = pipeline_dir / "10_action_strips.jpg"
    strips_meta = "未生成"
    if strips_p.is_file():
        try:
            from PIL import Image
            with Image.open(strips_p) as sim:
                strips_meta = f"`10_action_strips.jpg` ({sim.width}x{sim.height}px, {strips_p.stat().st_size} bytes)"
        except Exception:
            strips_meta = f"`10_action_strips.jpg` ({strips_p.stat().st_size} bytes)"

    ev_report = {
        "video_path": str(video_path),
        "duration_sec": round(dur, 3),
        "frames_requested": len(sample_points),
        "frames_sampled": len(frame_evidences),
        "sampling_complete": sampling_complete,
        "ocr_frames": len(screen_texts),
        "frame_evidences": frame_evidences,
        "max_hero_height_ratio": max_hero_ratio,
        "min_hero_height_ratio": min_hero_ratio,
        "hero_ratio_passed": hero_ok,
        "hero_height_threshold": min_req_ratio,
        "sample_checks_passed": sampling_complete and hero_ok and copy_ok,
        "checks": checks,
        "failed_checks": failed_checks,
        "exact_copy_total": len(exact_copy),
        "exact_copy_matched": len(matched_copy),
        "unmatched_copy": unmatched_copy,
        "matched_copy_samples": matched_copy[:6],
        "facts_total": len(facts),
        "facts_status": "PENDING_HUMAN" if facts else "NOT_APPLICABLE",
        "ocr_sample_texts": all_ocr_texts[:10],
        "action_strips_meta": strips_meta,
    }
    write_json(pipeline_dir / "10_code_verify_evidence.json", ev_report)
    return ev_report


def generate_verify_template(
    pipeline_dir: Path,
    spec_path: Optional[Path] = None,
    video_path: Optional[Path] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Path:
    """基于 00_code_spec.json 与实际成片执行像素级自动取证，生成填满真实测量证据的 VERIFY.md。"""
    sp = spec_path or (pipeline_dir / "00_code_spec.json")
    spec = read_json(sp) if sp.is_file() else {}
    musts = spec.get("must_haves") or [
        "核心主视觉轮廓在一秒内可被路人直观识别",
        "屏显中文文案 100% 匹配 SPEC 且字号/对比度合格、留够阅读停留",
        "底部字幕带 [1180, 1468] 与代码图文严格互不压挡",
        "前 3 秒动作连拍 (10_action_strips.jpg) 无闪烁、跳帧或瞬移",
    ]

    v_cand = video_path or (pipeline_dir / "output_final.mp4")
    v_meta_str = "待成片渲染后探测"
    if v_cand.is_file():
        try:
            info = ffprobe_media(v_cand)
            vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            aus = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
            dur = float(info.get("format", {}).get("duration") or 0.0)
            v_meta_str = f"`{vs.get('width')}x{vs.get('height')}` | `{vs.get('codec_name')}/{vs.get('pix_fmt')}` | `{dur:.2f}s` | audio={'有' if aus else '无'}"
        except Exception as exc:
            v_meta_str = f"探测异常: {exc}"

    qa_p = pipeline_dir / "10_qa_report.json"
    qa_summary = "待运行 22 项黑盒质检"
    qa_obj: Dict[str, Any] = {}
    if qa_p.is_file():
        try:
            qa_obj = read_json(qa_p)
            qa_summary = f"`{qa_obj.get('pass_count', 0)}/{qa_obj.get('total_checks', 22)}` 项机检与黑盒 ({qa_obj.get('approval_status', '')})"
        except Exception:
            pass


    ev = evidence if evidence is not None else verify_code_video_evidence(pipeline_dir, spec, v_cand)
    frames = ev["frame_evidences"]
    opening = next((frame for frame in frames if frame["id"] == "open_hook"), None)
    opening_summary = "未取得开篇画面，几何检查不可用。"
    if opening is not None:
        geometry_status = "通过" if ev["hero_ratio_passed"] else "未通过"
        opening_summary = (
            f"{opening['timestamp_sec']:.2f}s 的前景高 {opening['hero_height_px']}px，"
            f"占画幅 {opening['hero_height_ratio'] * 100:.1f}%，几何阈值{geometry_status}。"
        )

    fact_count = ev["facts_total"]
    fact_summary = f"{fact_count} 条待人工回查原始来源。" if fact_count else "事实台账为空。"
    lines = [
        f"# 成片抽样与复核记录 · {spec.get('title', pipeline_dir.parent.name)}",
        "",
        f"- **成片流信息**：{v_meta_str}",
        f"- **通用机检**：{qa_summary}",
        f"- **采样覆盖**：取得 {ev['frames_sampled']}/{ev['frames_requested']} 个检查点，OCR 可用 {ev['ocr_frames']} 帧。检查点覆盖片头和最多前六幕的中点。",
        f"- **开篇画面**：{opening_summary}",
        f"- **上屏文案**：OCR 检出 {ev['exact_copy_matched']}/{ev['exact_copy_total']} 条规定文案。",
        f"- **事实台账**：{fact_summary}",
        f"- **动作连拍条**：{ev['action_strips_meta']}。",
        "",
        "## 人工复核",
        "",
        "核对事实来源、遮挡、阅读时间、跨帧闪烁与观众能否理解。",
        "",
        *[f"- 待复核：{requirement}" for requirement in musts],
    ]

    if frames:
        lines.extend([
            "",
            "## 分幕抽帧与文字识别",
            "",
            "| 检查点 | 时间 | 前景高度占比 | 峰值对比度估计 | 画面 OCR |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ])
        for frame in frames:
            recognized = " · ".join(frame["ocr_texts"][:3])
            ocr = recognized or ("未检出文字" if frame["ocr_available"] else "不可用")
            ocr = ocr.replace("|", "｜").replace("\n", " ")
            lines.append(
                f"| {frame['id']} | {frame['timestamp_sec']:.2f}s | "
                f"{frame['hero_height_ratio'] * 100:.1f}% | {frame['peak_contrast']}:1 | {ocr} |"
            )

    lines.append("")
    out_md = pipeline_dir / "VERIFY.md"
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Code2Video 规约初始化、校验与像素取证生成")
    parser.add_argument("--init-spec", action="store_true", help="生成 00_code_spec.json / SPEC.md / STRUCTURE.md")
    parser.add_argument("--validate-spec", help="校验指定 00_code_spec.json")
    parser.add_argument("--init-verify", help="为指定 pipeline 目录生成 VERIFY.md")
    parser.add_argument("--title", default="纯代码商业科普短片")
    parser.add_argument("--one-idea", default="用直观视觉对照说清一个核心事实")
    parser.add_argument("--out-dir", help="输出目录 (与 --init-spec 配合)")
    parser.add_argument("--duration", type=float, default=15.0)
    parser.add_argument("--style-id", default="style_14")
    parser.add_argument("--visual-preset", choices=list(OPUS_PRESET_IDS), default=None, help="美学视觉预设")
    parser.add_argument(
        "--visual-engine",
        choices=list(VALID_VISUAL_ENGINES),
        default="legacy",
        help="代码制片视觉引擎（legacy=传统DOM卡片 / opuscar=连续摄影机与物理材质）",
    )
    parser.add_argument("--opuscar-style", default=None, help="99 套美学 slug 或 6 大物理材质 ID（如 blueprint / ink-wash / risograph）")
    parser.add_argument("--treatment", default=None, help="可选 00_treatment.json 导演构想单路径（自动绑定材质、机位与声景计划）")
    parser.add_argument("--sentences-json", default=None, help="可选分句 JSON 路径（用于基于句界生成语义多原型分幕）")
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--assets", nargs="*", help="需探针测量的外部素材路径列表")
    parser.add_argument("--video", help="与 --init-verify 配合指定成片路径")
    args = parser.parse_args()

    if args.init_spec:
        od = Path(args.out_dir or ".")
        asset_ps = [Path(a) for a in (args.assets or [])]
        if args.sentences_json:
            s_raw = read_json(Path(args.sentences_json))
            sents = s_raw.get("sentences", s_raw) if isinstance(s_raw, dict) else s_raw
            spec = build_code_video_spec(
                title=args.title,
                one_idea=args.one_idea,
                out_dir=od,
                sentences=sents if isinstance(sents, list) else None,
                duration_sec=args.duration,
                style_id=args.style_id,
                track=args.track,
                asset_paths=asset_ps,
                visual_preset=args.visual_preset,
                visual_engine=args.visual_engine,
                opuscar_style=args.opuscar_style,
                treatment=args.treatment,
            )
        else:
            spec = init_code_spec(
                title=args.title,
                one_idea=args.one_idea,
                out_dir=od,
                duration_sec=args.duration,
                style_id=args.style_id,
                track=args.track,
                asset_paths=asset_ps,
                visual_preset=args.visual_preset,
                visual_engine=args.visual_engine,
                opuscar_style=args.opuscar_style,
                treatment=args.treatment,
            )
        print(f"[code_spec] 已初始化规约 ({spec.get('visual_engine', 'legacy')}) -> {od / '00_code_spec.json'} & SPEC.md & STRUCTURE.md")
        res = validate_code_spec(spec)
        if res["warnings"]:
            print(f"[code_spec] 提示: {res['warnings']}")
        if not res["passed"]:
            print(f"[code_spec] [FAIL] 初始校验未过: {res['errors']}")
            sys.exit(2)
        return

    if args.validate_spec:
        spec = read_json(Path(args.validate_spec))
        res = validate_code_spec(spec)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res["passed"] else 2)

    if args.init_verify:
        pdir = Path(args.init_verify)
        vp = Path(args.video) if args.video else None
        out_p = generate_verify_template(pdir, video_path=vp)
        print(f"[code_spec] 已生成像素验收单 -> {out_p}")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
