#!/usr/bin/env python3
"""
[知识讲解动画引擎：工程初始化 / 单源时间轴编译 / 运动静态化审片包 / 像素死区与亮度指纹体检]
支持两种声音策略：
1. 无配音模式（字幕即旁白）：按 base + 字数/cps 自动编排句间节奏，前 5 秒大字金句抓人 + 发光片名卡 + 底部单行无句末标点字幕。
2. 配音同步模式：直接读取 pipeline/03_audio_events.json 锁定音轨的逐句真实时间戳，与画面共享同一条时间线。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (
    ASSETS_DIR,
    TARGET_LUFS,
    detect_browser_renderer,
    ffprobe_media,
    find_bin,
    find_commercial_font,
    maybe_reexec_in_venv,
    measure_lufs_ebur128,
    parse_fps,
    read_json,
    read_wav_as_48k_stereo,
    write_json,
    write_wav_48k_stereo,
)

if __name__ == "__main__" or str(sys.argv[0]).endswith(".py"):
    maybe_reexec_in_venv()

from subset_fonts import collect_project_chars, subset_font_file
from synth_motion_sfx import mix_sfx_cues
from text_utils import (
    NUM_UNIT_TOKEN_RE as _NUM_UNIT_TOKEN_RE,
    TRAILING_PUNCT_RE as _TRAILING_PUNCT_RE,
    ZHEN_PROTECT_PREV as _ZHEN_PROTECT_PREV,
    semantic_trim as _tu_semantic_trim,
    split_balanced_lines as _tu_split_balanced_lines,
    strip_dangling_tail as _tu_strip_dangling_tail,
    strip_trailing_punct as _tu_strip_trailing_punct,
    tokenize_zh as _tu_tokenize_zh,
)

import numpy as np

CANVAS_RUNTIME_DIR = ASSETS_DIR / "canvas_runtime"
_DANGLING_TAIL_CHARS = set("的得地了着过和与及并在是有把被给就只都而且但比让从对向将更很最太挺超")
_DANGLING_TAIL_WORDS = (
    "真的", "非常", "十分", "比较", "更加", "特别", "相当", "极其",
    "已经", "正在", "能够", "可以", "关于", "对于", "通过",
    "由于", "因为", "所以", "而且", "但是", "如果", "只要",
    "虽然", "为什么",
)
_SELF_REVIEW_SECTION_RE = re.compile(
    r"(?ms)^##\s*(?:自评|自我评分|打分|修改记录|审片记录|复盘打分)[^\n]*\n.*?(?=^##\s|\Z)"
)


def _strip_dangling_tail(text: str, min_len: int = 2) -> str:
    """剥离行尾残余虚字、介词与程度副词（委托公共 text_utils 模块）。"""
    return _tu_strip_dangling_tail(
        text,
        min_len=min_len,
        tail_chars=_DANGLING_TAIL_CHARS,
        tail_words=_DANGLING_TAIL_WORDS,
        check_dangling_numeral=False,
        check_zhen=True,
    )


def _tokenize_zh_with_num_units(text: str) -> List[str]:
    """中文分词并整体保护'3步/3倍/78%'等数字+量词组合不被拆散（委托 text_utils）。"""
    return _tu_tokenize_zh(text, protect_num_units=True, hmm=True)


def _semantic_trim(text: str, max_chars: int = 12, fallback: str = "") -> str:
    """按语义边界裁剪中文短句，避免 [:10]/[-8:] 硬切出残词与结尾虚字/副词/介词（委托 text_utils）。"""
    return _tu_semantic_trim(
        text,
        max_chars=max_chars,
        min_chars=2,
        fallback=fallback,
        clause_joiner="，",
        clause_split_re=r"[，,、；;：:！？!?\n]+",
        tail_chars=_DANGLING_TAIL_CHARS,
        tail_words=_DANGLING_TAIL_WORDS,
        check_dangling_numeral=False,
        check_zhen=True,
    )


def _split_hero_lines(text: str, line_max: int = 8, max_chars: Optional[int] = None) -> List[str]:
    """将封面主标题按词界拆分为 1-2 行均衡短句（委托 text_utils）。"""
    lim = int(max_chars) if max_chars is not None else int(line_max)
    return _tu_split_balanced_lines(
        text,
        max_chars=lim,
        fallback_line="核心拆解",
        min_chars=2,
        extra_tolerance=2,
        tail_chars=_DANGLING_TAIL_CHARS,
        tail_words=_DANGLING_TAIL_WORDS,
        check_dangling_numeral=False,
    )


def _extract_price_items_from_text(raw_txt: str) -> List[Dict[str, Any]]:
    """仅从台词原文提取真实出现的规格与价格数字，绝不凭空编造价目。"""
    matches = re.findall(
        r"([\u4e00-\u9fffA-Za-z]{1,6})\s*(?:只要|只需|卖|定价|售价|为|是|约|仅)?\s*(\d+(?:\.\d+)?)\s*(元|块|块钱)",
        raw_txt,
    )
    items: List[Dict[str, Any]] = []
    if len(matches) >= 2:
        vals = [float(m[1]) for m in matches[:3]]
        max_v = max(vals)
        min_v = min(vals)
        for lbl, val_s, unit in matches[:3]:
            lbl_clean = re.sub(r"^(?:只要|只需|卖|但是|其实|而|把)", "", lbl).strip() or "选项"
            v_num = float(val_s)
            is_hi = (v_num == max_v and max_v > min_v)
            diff = round(v_num - min_v, 1)
            tag = f"仅差 ¥{diff:g}" if (is_hi and diff > 0) else "参照项"
            items.append({"name": lbl_clean, "price": f"¥{v_num:g}", "tag": tag, "highlight": is_hi})
    return items


def strip_trailing_subtitle_punct(text: str) -> str:
    """剥离句末冗余标点，但保留成对闭合引号/书名号及关键词高亮方括号 []（委托 text_utils）。"""
    return _tu_strip_trailing_punct(text, preserve_brackets=True)


def estimate_single_line_width_px(text: str, font_size: int) -> float:
    plain = re.sub(r"[\[\]]", "", str(text or ""))
    w = 0.0
    for ch in plain:
        eaw = unicodedata.east_asian_width(ch)
        w += font_size * (1.0 if eaw in ("W", "F") else 0.58) + font_size * 0.04
    return w


def build_content_scenes_from_lines(
    compiled_payload: Dict[str, Any],
    storyboard_scenes: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    内容驱动分幕编译器（彻底取代无关蓝色星球占位）：
    根据每幕具体台词中的数字、价格、百分比、对比词、流程词、菜单/界面词或趋势词，
    编译专属的 8 类数据可视化场景（big_stat / bar_compare / split_versus / flow_mechanism /
    proportion_ring / timeline_curve / mockup_card / quote_poster），避免连续两幕重复组件。
    若调用方传入定制 storyboard_scenes，则原样采用并自动补齐起止时间。
    """
    total_sec = float(compiled_payload.get("total_sec") or 12.0)
    lines = list(compiled_payload.get("lines") or [])
    if storyboard_scenes:
        out_custom: List[Dict[str, Any]] = []
        n_c = len(storyboard_scenes)
        for i, sc in enumerate(storyboard_scenes):
            st = float(sc.get("start", round(total_sec * i / max(1, n_c), 3)))
            en = float(sc.get("end", round(total_sec * (i + 1) / max(1, n_c), 3)))
            out_custom.append({**sc, "id": str(sc.get("id") or f"sc_{i+1:02d}"), "start": st, "end": en})
        return out_custom

    if not lines:
        return [{
            "id": "sc_01",
            "visual_type": "quote_poster",
            "title": str(compiled_payload.get("title") or "知识拆解"),
            "start": 0.0,
            "end": total_sec,
            "data": {"headline": str(compiled_payload.get("title") or "知识拆解"), "subline": str(compiled_payload.get("question") or "")},
        }]

    scenes: List[Dict[str, Any]] = []
    last_vtype = ""
    title_str = str(compiled_payload.get("title") or "知识拆解")
    question_str = str(compiled_payload.get("question") or "")

    for idx, ln in enumerate(lines):
        st = float(ln.get("start", 0.0))
        en = float(lines[idx + 1]["start"]) if idx + 1 < len(lines) else total_sec
        if en <= st + 0.15:
            en = max(st + 1.0, float(ln.get("end", st + 1.5)))
        raw_txt = re.sub(r"[\[\]]", "", str(ln.get("text") or "")).strip()

        if ln.get("card"):
            sub_lbl = str(compiled_payload.get("subtitle_en") or question_str or title_str)
            sub_lbl = _semantic_trim(sub_lbl, 18, fallback=title_str)
            scenes.append({
                "id": str(ln.get("id") or f"sc_{idx+1:02d}"),
                "visual_type": "quote_poster",
                "title": raw_txt or title_str,
                "start": round(st, 3),
                "end": round(en, 3),
                "data": {"headline": raw_txt or title_str, "subline": question_str, "en": sub_lbl},
            })
            last_vtype = "quote_poster"
            continue

        # 提取句中的全部数字+单位（用于真实数值对比/占比/巨型数字卡）
        num_unit_pat = r"(\d+(?:\.\d+)?)\s*(%|％|元|块|块钱|倍|万|亿|折|分钟|小时|天|秒|条|遍|次|步|张|年|月|日|周|组|款|家|个|项|ml|毫升|克|g|斤)?"
        num_matches = [m for m in re.finditer(num_unit_pat, raw_txt) if m.group(1)]
        nums = [(m.group(1), m.group(2) or "") for m in num_matches]

        price_items = _extract_price_items_from_text(raw_txt)
        has_menu = bool(price_items) or any(w in raw_txt for w in ("大杯", "中杯", "小杯", "菜单", "定价", "售价", "套餐", "买单", "货架", "规格", "价目"))
        has_pct = any(u in ("%", "％") for _, u in nums) or any(w in raw_txt for w in ("占比", "毛利", "利润率", "比例", "占"))
        has_vs = any(w in raw_txt for w in ("对比", "反而", "其实", "真相", "以为", "不是", "而是", "差距", "便宜", "划算", "不同"))
        has_flow = any(w in raw_txt for w in ("第一", "第二", "第三", "步骤", "先", "再", "最后", "机制", "原理", "本质", "流程", "因为", "所以"))
        has_trend = any(w in raw_txt for w in ("增长", "翻倍", "飙升", "暴涨", "下降", "趋势", "越来越", "长期", "曲线", "复利"))

        vtype = "flow_mechanism"
        data: Dict[str, Any] = {}

        def _extract_num_pair_labels() -> Tuple[str, str]:
            clauses_n = [c.strip() for c in re.split(r"[，,；;：:。！？]+", raw_txt) if c.strip()]
            out_lbls: List[str] = []
            prev_end = 0
            for mi, mm in enumerate(num_matches[:2]):
                seg_before = raw_txt[prev_end:mm.start()].strip("，,；;：:、 ")
                seg_after = raw_txt[mm.end():(num_matches[mi + 1].start() if mi == 0 and len(num_matches) > 1 else len(raw_txt))].strip("，,；;：:、 ")
                prev_end = mm.end()
                cand_l = ""
                m_b = re.search(r"([\u4e00-\u9fffA-Za-z]{2,8})$", re.sub(r"(?:只有|大约|超过|不到|约|达|占|为|了|前|第)$", "", seg_before))
                if m_b:
                    cand_l = m_b.group(1)
                elif seg_after:
                    m_a = re.search(r"^([\u4e00-\u9fffA-Za-z]{2,8})", seg_after)
                    if m_a:
                        cand_l = m_a.group(1)
                if not cand_l and mi < len(clauses_n):
                    cand_l = re.sub(r"\d+(?:\.\d+)?\s*[%％元块钱倍万亿折分钟小时天秒条遍次步张年月日周组款家个项]*", "", clauses_n[mi]).strip("，,、 ")
                lbl_c = _semantic_trim(cand_l, 8)
                if lbl_c and lbl_c not in out_lbls:
                    out_lbls.append(lbl_c)
            if len(out_lbls) < 2 and len(clauses_n) >= 2:
                for cl in clauses_n:
                    cand_c = _semantic_trim(re.sub(r"\d+(?:\.\d+)?", "", cl).strip("，,、 "), 8)
                    if cand_c and cand_c not in out_lbls:
                        out_lbls.append(cand_c)
                    if len(out_lbls) >= 2:
                        break
            l_a = out_lbls[0] if len(out_lbls) >= 1 else _semantic_trim(raw_txt, 8, fallback=title_str)
            l_b = out_lbls[1] if len(out_lbls) >= 2 else _semantic_trim(question_str or title_str, 8, fallback="对照数据")
            if l_b == l_a:
                l_b = f"对比·{l_b}"[:8]
            return l_a, l_b

        def _parse_versus_sides() -> Tuple[str, str, str, str]:
            m_neg = re.search(
                r"^(.*?)?(?:而不是|不是)(.+?)(?:[，,；;]+(?:而是|反而是|其实是|是)(.+)|(?:而是)(.+))$",
                raw_txt,
            )
            if m_neg:
                pfx = str(m_neg.group(1) or "").strip("，,、 ")
                neg = str(m_neg.group(2) or "").strip("，,、 ")
                pos = str(m_neg.group(3) or m_neg.group(4) or "").strip("，,、 ")
                if neg and pos:
                    l_t = _semantic_trim(f"误区：{neg}" if len(neg) <= 6 else neg, 12, fallback="表层做法")
                    r_t = _semantic_trim(pos, 12, fallback="核心关键")
                    l_d = _semantic_trim(f"{pfx}不是{neg}".strip() if pfx else f"单看{neg}往往流于表面", 18)
                    r_d = _semantic_trim(f"{pfx}重在{pos}".strip() if (pfx and pfx not in pos and len(pfx) <= 6) else "真正决定效果的关键", 18)
                    if l_d == l_t:
                        l_d = "容易只盯表象的误区"
                    if r_d == r_t:
                        r_d = _semantic_trim(question_str or title_str, 18, fallback="核心发力点")
                        if r_d == r_t:
                            r_d = "真正拉开差距的关键"
                    return l_t, l_d, r_t, r_d
            vs_clauses = [c.strip() for c in re.split(r"[，,；;：:]+", raw_txt) if c.strip() and len(c.strip()) >= 2]
            if len(vs_clauses) < 2:
                vs_clauses = [
                    p.strip()
                    for p in re.split(r"(?:反而|相比|但是|却)", raw_txt)
                    if p.strip() and len(p.strip()) >= 2
                ]
            l_raw = vs_clauses[0] if vs_clauses else raw_txt
            r_raw = vs_clauses[1] if len(vs_clauses) > 1 else (question_str or title_str or "核心结论")
            l_t = _semantic_trim(l_raw, 12, fallback="常见直觉")
            r_t = _semantic_trim(r_raw, 12, fallback="核心判断")
            l_d = _semantic_trim(l_raw, 18)
            r_d = _semantic_trim(r_raw, 18)
            if not l_d or l_d == l_t:
                l_d = "表层现象与直觉误区"
            if not r_d or r_d == r_t:
                r_d = _semantic_trim(question_str or title_str, 18, fallback="底层真实逻辑")
                if r_d == r_t:
                    r_d = "底层真实逻辑"
            return l_t, l_d, r_t, r_d

        distinct_bar_nums = (
            len(nums) >= 2
            and abs(float(nums[0][0]) - float(nums[1][0])) > 1e-6
            and not (nums[0][1] and nums[1][1] and nums[0][1] != nums[1][1])
        )

        if has_menu and price_items and last_vtype != "mockup_card":
            vtype = "mockup_card"
            data = {
                "header": _semantic_trim(title_str, 14, fallback="结构清单"),
                "items": price_items,
            }
        elif has_menu and last_vtype != "mockup_card":
            clauses_m = [ _semantic_trim(c, 12) for c in re.split(r"[，,；;：:]+", raw_txt) if c.strip() ]
            if len(clauses_m) >= 2:
                vtype = "mockup_card"
                data = {
                    "header": _semantic_trim(title_str, 14, fallback="核心对照"),
                    "items": [
                        {"name": clauses_m[0], "price": str(nums[0][0]) + str(nums[0][1]) if nums else "参照", "tag": "前置对照"},
                        {"name": clauses_m[1], "price": str(nums[1][0]) + str(nums[1][1]) if len(nums) > 1 else "关键项", "tag": _semantic_trim(raw_txt, 14), "highlight": True},
                    ],
                }
            else:
                vtype = "big_stat" if nums else "quote_poster"
                if nums:
                    v0, u0 = nums[0]
                    data = {"kicker": "关键数字", "numeric_value": float(v0), "unit": u0 or "", "value_text": f"{v0}{u0}", "caption": _semantic_trim(raw_txt, 18)}
                else:
                    data = {"headline": _semantic_trim(raw_txt, 16, fallback=title_str), "subline": question_str, "en": _semantic_trim(title_str, 16)}
        elif distinct_bar_nums and last_vtype != "bar_compare":
            vtype = "bar_compare"
            v1, u1 = float(nums[0][0]), nums[0][1] or ""
            v2, u2 = float(nums[1][0]), nums[1][1] or u1
            l1, l2 = _extract_num_pair_labels()
            data = {
                "kicker": "数值对比",
                "bars": [
                    {"label": l1, "value": max(1.0, v1), "display": f"{v1:g}{u1}", "highlight": False},
                    {"label": l2, "value": max(1.0, v2), "display": f"{v2:g}{u2}", "highlight": True},
                ],
                "delta_note": f"差值 {abs(v2 - v1):g}{u2 or u1}" if abs(v2 - v1) > 0 else _semantic_trim(raw_txt, 14),
            }
        elif has_pct and last_vtype != "proportion_ring":
            vtype = "proportion_ring"
            pct_val = next((float(v) for v, u in nums if u in ("%", "％")), None)
            if pct_val is not None:
                pct_val = max(5.0, min(95.0, pct_val))
                pct_ctx = re.findall(r"([\u4e00-\u9fffA-Za-z]{2,8})\s*(?:占|达|为|约|了)?\s*\d+(?:\.\d+)?\s*[%％]", raw_txt)
                p_lbl = _semantic_trim(pct_ctx[0], 10) if pct_ctx else _semantic_trim(raw_txt, 10, fallback="核心占比")
                data = {
                    "kicker": "占比结构",
                    "percent": round(pct_val, 1),
                    "primary_label": p_lbl,
                    "secondary_label": "其余部分",
                }
            else:
                vtype = "split_versus"
                l_t, l_d, r_t, r_d = _parse_versus_sides()
                data = {
                    "left": {"tag": "重点 A", "title": l_t, "desc": l_d},
                    "right": {"tag": "重点 B", "title": r_t, "desc": r_d},
                }
        elif has_vs and last_vtype != "split_versus":
            vtype = "split_versus"
            l_t, l_d, r_t, r_d = _parse_versus_sides()
            data = {
                "left": {"tag": "常见直觉", "title": l_t, "desc": l_d},
                "right": {"tag": "真实逻辑", "title": r_t, "desc": r_d},
            }
        elif nums and last_vtype != "big_stat":
            vtype = "big_stat"
            v0, u0 = nums[0]
            data = {
                "kicker": "关键数字",
                "numeric_value": float(v0),
                "unit": u0 or "",
                "value_text": f"{v0}{u0}",
                "caption": _semantic_trim(raw_txt, 18),
            }
        elif has_trend and last_vtype != "timeline_curve":
            vtype = "timeline_curve"
            segs_t = [_semantic_trim(p, 6) for p in re.split(r"[，,、；;]+", raw_txt) if p.strip()]
            labels_t = [
                segs_t[0] if len(segs_t) > 0 else "起步",
                segs_t[1] if len(segs_t) > 1 else "推进",
                segs_t[2] if len(segs_t) > 2 else "拐点",
                segs_t[3] if len(segs_t) > 3 else "放大",
            ]
            data = {
                "kicker": _semantic_trim(raw_txt, 14, fallback="变化趋势"),
                "points": [
                    {"label": labels_t[0], "y": 0.22},
                    {"label": labels_t[1], "y": 0.44},
                    {"label": labels_t[2], "y": 0.76},
                    {"label": labels_t[3], "y": 0.92},
                ],
            }
        elif has_flow or last_vtype in ("big_stat", "mockup_card", "split_versus"):
            vtype = "flow_mechanism"
            segs = [_semantic_trim(p, 10) for p in re.split(r"[，,、；;]+", raw_txt) if p.strip()]
            steps_list = []
            for s_idx, seg_txt in enumerate(segs[:3], start=1):
                steps_list.append({"num": f"{s_idx:02d}", "title": seg_txt, "desc": f"第 {s_idx} 步要点"})
            if len(steps_list) < 2:
                main_pt = _semantic_trim(raw_txt, 12, fallback=title_str)
                q_pt = _semantic_trim(question_str or title_str, 12, fallback="核心结论")
                steps_list = [
                    {"num": "01", "title": main_pt, "desc": "现状与现象"},
                    {"num": "02", "title": q_pt, "desc": "核心拆解"},
                ]
            data = {
                "kicker": "步骤拆解",
                "steps": steps_list,
            }
        else:
            vtype = "quote_poster" if last_vtype != "quote_poster" else "flow_mechanism"
            if vtype == "quote_poster":
                data = {
                    "headline": _semantic_trim(raw_txt, 16, fallback=title_str),
                    "subline": _semantic_trim(question_str or raw_txt, 22),
                    "en": _semantic_trim(title_str, 16),
                }
            else:
                segs = [_semantic_trim(p, 10) for p in re.split(r"[，,、；;]+", raw_txt) if p.strip()]
                steps_list = [{"num": f"{k+1:02d}", "title": seg, "desc": "关键节点"} for k, seg in enumerate(segs[:3])]
                if not steps_list:
                    steps_list = [{"num": "01", "title": _semantic_trim(raw_txt, 12, fallback=title_str), "desc": "核心内容"}]
                data = {"kicker": "核心拆解", "steps": steps_list}

        scenes.append({
            "id": str(ln.get("id") or f"sc_{idx+1:02d}"),
            "visual_type": vtype,
            "title": _semantic_trim(raw_txt, 14, fallback=title_str),
            "start": round(st, 3),
            "end": round(en, 3),
            "data": data,
        })
        last_vtype = vtype

    return scenes


def compile_animation_timeline(
    lines_cfg: Dict[str, Any],
    out_timing_js: Optional[Path] = None,
    audio_events_path: Optional[Path] = None,
    ratio: str = "16x9",
    storyboard_scenes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """将 lines.json（或绑定 03_audio_events.json）编译为确定性 timing.js 并执行前 5 秒金句与单行宽校验。"""
    start_t = float(lines_cfg.get("start", 0.30))
    tail_sec = float(lines_cfg.get("tail", 2.5))
    cps = max(2.5, float(lines_cfg.get("cps", 6.0)))
    base_hold = max(0.4, float(lines_cfg.get("base", 0.9)))
    gap_sec = max(0.26, float(lines_cfg.get("gap", 0.30)))
    font_mode = str(lines_cfg.get("font_mode") or lines_cfg.get("font") or "sans")
    raw_lines = list(lines_cfg.get("lines") or [])

    audio_map: List[Dict[str, Any]] = []
    ae_total_dur = 0.0
    if audio_events_path and Path(audio_events_path).is_file():
        ae = read_json(Path(audio_events_path))
        audio_map = list(ae.get("sentences") or [])
        ae_total_dur = float(ae.get("total_duration_sec") or ae.get("locked_duration_sec") or 0.0)

    canvas_w = 1920 if ratio == "16x9" else 1080
    compiled: List[Dict[str, Any]] = []
    warnings: List[str] = []
    cursor = start_t
    spoken_idx = 0

    for idx, item in enumerate(raw_lines):
        raw_txt = str(item.get("text") or "").strip()
        is_card = bool(item.get("card"))
        is_hook = bool(item.get("hook"))
        clean_txt = raw_txt if is_card else strip_trailing_subtitle_punct(raw_txt)
        if not is_card and clean_txt != raw_txt:
            warnings.append(f"句 {item.get('id', idx+1)} 已自动去除句末标点: {raw_txt!r} -> {clean_txt!r}")

        plain_len = len(re.sub(r"[\[\]\s]", "", clean_txt))
        if not is_card and spoken_idx < len(audio_map):
            st = round(float(audio_map[spoken_idx]["start_sec"]), 3)
            en = round(float(audio_map[spoken_idx]["end_sec"]), 3)
            if en <= st + 0.1:
                en = round(st + max(0.8, base_hold + plain_len / cps), 3)
            cursor = en + gap_sec
            spoken_idx += 1
        elif is_card and audio_map:
            # 配音同步模式下将片名卡置于静默间隙或句前/尾，绝不与口播人声正面撞车
            prev_en = float(audio_map[spoken_idx - 1]["end_sec"]) if spoken_idx > 0 and spoken_idx - 1 < len(audio_map) else 0.0
            next_st = float(audio_map[spoken_idx]["start_sec"]) if spoken_idx < len(audio_map) else (ae_total_dur or prev_en + 2.5)
            gap_avail = next_st - prev_en
            if gap_avail >= 0.85:
                st = round(prev_en + 0.05, 3)
                en = round(min(next_st - 0.05, st + float(item.get("hold") or 3.0)), 3)
            elif spoken_idx == 0 and next_st >= 0.6:
                st = 0.0
                en = round(next_st, 3)
            else:
                # 连续口播无长空隙时跳过独立长静音片名卡，避免遮挡同期声内容场景
                continue
            cursor = max(cursor, en + 0.05)
        else:
            at_val = item.get("at")
            if at_val is not None:
                cursor = max(cursor, float(at_val))
            if item.get("hold") is not None:
                hold = float(item["hold"])
            elif is_card:
                hold = 3.2
            elif is_hook:
                hold = round(min(2.0, 0.55 + plain_len / 8.0), 3)
            else:
                hold = round(base_hold + plain_len / cps, 3)
            st = round(cursor, 3)
            en = round(st + max(0.8, hold), 3)
            cursor = en + gap_sec + float(item.get("pause", 0.0))

        # 单行像素宽预警
        if not is_card:
            px_size = (76 if ratio == "9x16" else 98) if is_hook else (44 if ratio == "9x16" else 52)
            max_lim = canvas_w * (0.84 if ratio == "9x16" else 0.86)
            est_w = estimate_single_line_width_px(clean_txt, px_size)
            if est_w > max_lim:
                warnings.append(
                    f"单行过长预警 [{item.get('id', idx+1)}]: 约 {est_w:.0f}px > {max_lim:.0f}px，建议拆成两句 ({clean_txt})"
                )

        compiled.append({
            "id": str(item.get("id") or f"l{idx+1:02d}"),
            "text": clean_txt,
            "plain_len": plain_len,
            "start": st,
            "end": en,
            "hook": is_hook,
            "card": is_card,
            "scene": bool(item.get("scene") or is_card or item.get("at") is not None),
            "font": str(item.get("font") or font_mode),
        })

    # 前 5 秒金句硬校验
    hooks = [ln for ln in compiled if ln["hook"]]
    hook_within_5s = True
    if not hooks:
        hook_within_5s = False
        warnings.append("缺少开篇金句 (hook: true)：前 5 秒应先用大字抛反常识结论或悬念")
    else:
        first_s = hooks[0]["start"]
        last_finish = hooks[-1]["start"] + hooks[-1]["plain_len"] / 18.0 + 0.5
        if first_s > 1.0 or last_finish > 5.0:
            hook_within_5s = False
            warnings.append(
                f"开篇金句节奏偏慢：首句 {first_s:.2f}s、末句出完约 {last_finish:.2f}s（目标 <= 5.0s）"
            )

    last_line_end = compiled[-1]["end"] if compiled else 4.0
    if audio_map:
        total_sec = round(max(last_line_end + min(tail_sec, 0.8), ae_total_dur), 3)
    else:
        total_sec = round(last_line_end + tail_sec, 3)

    title_clean = str(lines_cfg.get("title") or "知识讲解动画")
    question_clean = str(lines_cfg.get("question") or "")
    sub_label = str(lines_cfg.get("subtitle_en") or "").strip()
    if not sub_label or sub_label.upper() in ("VISUAL EXPLAINER", "KNOWLEDGE EXPLAINER"):
        sub_label = _semantic_trim(question_clean or title_clean, 16, fallback="核心图解")

    payload = {
        "title": title_clean,
        "subtitle_en": sub_label,
        "question": question_clean,
        "font_mode": font_mode,
        "ratio": ratio,
        "voice_mode": "voice_synced" if audio_map else "subtitle_narration",
        "palette": lines_cfg.get("palette") or {
            "bg": "#161E32",
            "ink": "#f1f5f9",
            "sub": "#94a3b8",
            "accent": "#5ce1e6",
            "accent2": "#f59e0b",
            "alert": "#fb7185",
        },
        "total_sec": total_sec,
        "lines": compiled,
        "hook_within_5s": hook_within_5s,
        "warnings": warnings,
    }
    content_scenes = build_content_scenes_from_lines(payload, storyboard_scenes=storyboard_scenes)
    payload["content_scenes"] = content_scenes

    if out_timing_js is not None:
        out_timing_js.parent.mkdir(parents=True, exist_ok=True)
        js_body = (
            "window.SVS_TIMING = "
            + json.dumps(payload, ensure_ascii=False, indent=2)
            + ";\n"
            + "window.SVS_SCENES = "
            + json.dumps(content_scenes, ensure_ascii=False, indent=2)
            + ";\n"
            + "window.SVS_LINE_MAP = Object.fromEntries((window.SVS_TIMING.lines || []).map((l) => [l.id, l]));\n"
        )
        out_timing_js.write_text(js_body, encoding="utf-8")
    return payload


def inject_stage_commercial_fonts(
    stage_dir: Path,
    extra_text: str = "",
    html_files: Tuple[str, ...] = ("anim_starter.html", "cover_4k.html"),
) -> Dict[str, Any]:
    """将随仓开源商用字体（阿里妈妈数黑体 -> SVSSans、思源宋体 Heavy -> SVSSerif）子集化并注入 HTML @font-face。"""
    sd = Path(stage_dir).resolve()
    fonts_dir = sd / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    chars = collect_project_chars([sd, sd.parent / "work"], extra_text=extra_text)

    sans_src = find_commercial_font(["AlimamaShuHeiTi-Bold.otf"], verified_only=True)
    serif_src = find_commercial_font(["SourceHanSerifCN-Heavy.otf", "SourceHanSerifCN-Bold.otf"], verified_only=True)
    css_rules: List[str] = []
    injected: List[Dict[str, Any]] = []

    for fam, src_s in (("SVSSans", sans_src), ("SVSSerif", serif_src)):
        if not src_s:
            continue
        src_p = Path(src_s)
        ext = src_p.suffix.lower() or ".otf"
        dst_p = fonts_dir / f"{src_p.stem}{ext}"
        res = subset_font_file(src_p, dst_p, chars)
        fmt = "opentype" if ext == ".otf" else ("truetype" if ext == ".ttf" else "woff2")
        css_rules.append(
            f"@font-face {{ font-family: '{fam}'; src: url('fonts/{dst_p.name}') format('{fmt}'); "
            f"font-weight: 100 900; font-style: normal; font-display: block; }}"
        )
        injected.append({"family": fam, "file": str(dst_p), "status": res.get("status")})

    css_block = "\n    ".join(css_rules)
    if css_block:
        for hf in html_files:
            hp = sd / hf
            if not hp.is_file():
                continue
            raw = hp.read_text(encoding="utf-8")
            if "/* @fonts */" in raw:
                hp.write_text(raw.replace("/* @fonts */", css_block), encoding="utf-8")
    return {"fonts_dir": str(fonts_dir), "injected": injected, "char_count": len(set(chars))}


def mix_animation_audio(
    video_in: Path,
    video_out: Path,
    compiled_timing: Dict[str, Any],
    work_dir: Path,
    bgm_path: Optional[Path] = None,
    voice_wav: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    为知识讲解动画合成真实音轨并无损封装进成片 MP4：
    - 按 timing.js 的金句 / 片名卡 / 场景切换事件通过 synth_motion_sfx.py 对齐生成 15 种拟音；
    - 叠加 CC0 真录 BGM（有配音时自动压低背景乐）；
    - 经 FFmpeg 响度控制统一至 -14.0 LUFS / TP <= -1.5 dBTP，彻底消灭无声成片。
    """
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 封装动画音轨。")
    wd = Path(work_dir).resolve()
    wd.mkdir(parents=True, exist_ok=True)

    meta = ffprobe_media(video_in)
    vid_dur_sec = max(1.0, float(meta.get("format", {}).get("duration") or compiled_timing.get("total_sec") or 8.0))
    sr = 48000

    has_voice = bool(voice_wav and Path(voice_wav).is_file())
    v_raw = np.zeros((0, 2), dtype=np.float32)
    voice_dur_sec = 0.0
    if has_voice and voice_wav is not None:
        v_raw, _ = read_wav_as_48k_stereo(Path(voice_wav), target_sr=sr)
        voice_dur_sec = len(v_raw) / float(sr)

    dur_sec = max(
        vid_dur_sec,
        float(compiled_timing.get("total_sec") or 0.0),
        (voice_dur_sec + 0.15) if has_voice else 0.0,
    )
    n_samples = max(sr, int(round(dur_sec * sr)))

    # 1) 根据时间线节点生成峰值对齐动效拟音
    cues: List[Dict[str, Any]] = []
    for idx, ln in enumerate(compiled_timing.get("lines") or []):
        st = float(ln.get("start", 0.0))
        if ln.get("card"):
            cues.append({"t": max(0.05, st - 0.12), "sfx": "riser", "gain": 0.45, "align": "end"})
            cues.append({"t": st, "sfx": "impact", "gain": 0.72, "align": "peak"})
            cues.append({"t": st + 0.12, "sfx": "chime", "gain": 0.42})
        elif ln.get("hook"):
            cues.append({"t": st, "sfx": "whoosh_in" if idx == 0 else "pop", "gain": 0.58})
        elif ln.get("scene"):
            cues.append({"t": st, "sfx": "swish", "gain": 0.48})
        else:
            cues.append({"t": st, "sfx": "tick", "gain": 0.28})
    sfx_wav_p = wd / "anim_sfx_track.wav"
    sfx_arr = mix_sfx_cues(cues, total_duration_sec=dur_sec, out_wav=sfx_wav_p)
    if len(sfx_arr) < n_samples:
        sfx_arr = np.pad(sfx_arr, ((0, n_samples - len(sfx_arr)), (0, 0)))
    sfx_arr = sfx_arr[:n_samples]

    # 2) 加载 CC0 BGM 并无缝循环至全片等长
    eff_bgm = Path(bgm_path) if bgm_path and Path(bgm_path).is_file() else (ASSETS_DIR / "sound_vibe" / "bgm" / "style_11_bgm.m4a")
    if not eff_bgm.is_file():
        cands = sorted((ASSETS_DIR / "sound_vibe" / "bgm").glob("*.m4a"))
        eff_bgm = cands[0] if cands else eff_bgm
    bgm_arr = np.zeros((n_samples, 2), dtype=np.float32)
    used_bgm_file: Optional[str] = None
    if eff_bgm.is_file():
        b_raw, _ = read_wav_as_48k_stereo(eff_bgm, target_sr=sr)
        if len(b_raw) > 1000:
            rep = int(math.ceil(n_samples / float(len(b_raw)))) + 1
            bgm_arr = np.tile(b_raw, (rep, 1))[:n_samples].astype(np.float32)
            used_bgm_file = str(eff_bgm.resolve())

    # 3) 完整保留配音轨（绝不截断），并基于人声短时包络计算动态 BGM 闪避 (ducking)
    voice_arr = np.zeros((n_samples, 2), dtype=np.float32)
    ducking_applied = False
    bgm_gain_active_mean = 0.56
    bgm_gain_idle_mean = 0.56
    if has_voice and len(v_raw) > 0:
        copy_n = min(n_samples, len(v_raw))
        voice_arr[:copy_n] = v_raw[:copy_n]

        # 按 20ms 帧计算人声 RMS 包络并做非对称平滑（快速压低 60ms，柔和回升 320ms）
        hop = max(1, int(0.02 * sr))
        v_mono = np.mean(np.abs(voice_arr), axis=1)
        n_frames = int(math.ceil(n_samples / float(hop)))
        padded = np.pad(v_mono, (0, n_frames * hop - n_samples))
        frame_rms = np.sqrt(np.mean(padded.reshape(n_frames, hop) ** 2, axis=1))
        nz = frame_rms[frame_rms > 1e-4]
        ref_level = float(np.percentile(nz, 65)) if len(nz) > 0 else 0.02
        thresh = max(0.008, ref_level * 0.28)
        target_active = np.clip((frame_rms - thresh * 0.5) / max(1e-4, thresh), 0.0, 1.0).astype(np.float32)
        env_frames = np.zeros(n_frames, dtype=np.float32)
        cur = 0.0
        alpha_att = 1.0 - math.exp(-0.02 / 0.06)
        alpha_rel = 1.0 - math.exp(-0.02 / 0.32)
        for fi in range(n_frames):
            tv = float(target_active[fi])
            cur += (alpha_att if tv > cur else alpha_rel) * (tv - cur)
            env_frames[fi] = cur
        duck_env = np.repeat(env_frames, hop)[:n_samples].astype(np.float32)
        bgm_gain_curve = (0.42 - 0.28 * duck_env)[:, None]  # 人声时 ~0.14，停顿时回升至 0.42
        sfx_gain_curve = (0.48 - 0.14 * duck_env)[:, None]
        voice_stem_arr = voice_arr.copy()
        bgm_ducked_arr = (bgm_arr * bgm_gain_curve).astype(np.float32)
        sfx_stem_arr = (sfx_arr * sfx_gain_curve).astype(np.float32)
        mix = voice_stem_arr + bgm_ducked_arr + sfx_stem_arr
        ducking_applied = True
        active_mask = env_frames > 0.5
        idle_mask = env_frames < 0.2
        bgm_gain_active_mean = round(float(np.mean(0.42 - 0.28 * env_frames[active_mask])) if np.any(active_mask) else 0.14, 3)
        bgm_gain_idle_mean = round(float(np.mean(0.42 - 0.28 * env_frames[idle_mask])) if np.any(idle_mask) else 0.42, 3)
    else:
        voice_stem_arr = np.zeros((n_samples, 2), dtype=np.float32)
        bgm_ducked_arr = (bgm_arr * 0.56).astype(np.float32)
        sfx_stem_arr = (sfx_arr * 0.58).astype(np.float32)
        mix = bgm_ducked_arr + sfx_stem_arr

    # 首尾 0.25s 平滑淡入淡出防爆音
    fn = min(n_samples // 6, int(0.25 * sr))
    if fn > 4:
        ramp = np.linspace(0.0, 1.0, fn, dtype=np.float32)[:, None]
        mix[:fn] *= ramp
        mix[-fn:] *= ramp[::-1]
        for stem_a in (voice_stem_arr, bgm_ducked_arr, sfx_stem_arr):
            stem_a[:fn] *= ramp
            stem_a[-fn:] *= ramp[::-1]

    raw_mix_wav = wd / "anim_mix_raw.wav"
    master_wav = wd / "anim_master.wav"
    voice_master_wav = wd / "anim_voice_master.wav"
    bgm_ducked_wav = wd / "anim_bgm_ducked.wav"
    sfx_master_wav = wd / "anim_sfx_master.wav"
    write_wav_48k_stereo(raw_mix_wav, mix, sr=sr, clip_limit=0.98)

    # 4) EBU R128 响度归一化 + 真峰值限幅 (TP <= -1.5 dBTP)
    r128_pre = measure_lufs_ebur128(raw_mix_wav, raise_on_error=False)
    gain_db = 0.0
    if r128_pre.get("valid") and r128_pre["integrated_lufs"] > -70.0:
        gain_db = max(-14.0, min(18.0, float(TARGET_LUFS) - float(r128_pre["integrated_lufs"])))
    stem_scale = float(10.0 ** (gain_db / 20.0))
    write_wav_48k_stereo(voice_master_wav, voice_stem_arr * stem_scale, sr=sr, clip_limit=0.98)
    write_wav_48k_stereo(bgm_ducked_wav, bgm_ducked_arr * stem_scale, sr=sr, clip_limit=0.98)
    write_wav_48k_stereo(sfx_master_wav, sfx_stem_arr * stem_scale, sr=sr, clip_limit=0.98)
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(raw_mix_wav),
            "-af", f"volume={gain_db:.2f}dB,alimiter=limit=0.794:attack=2:release=45:level=disabled:latency=true",
            "-acodec", "pcm_s16le", "-ar", str(sr), "-ac", "2",
            str(master_wav),
        ],
        check=True,
    )
    r128_post = measure_lufs_ebur128(master_wav, raise_on_error=False)

    # 5) 将规范化音轨无损合入 MP4（若人声长于原画面，定格尾帧顺延而非截断人声）
    tmp_mux = wd / "anim_muxed_tmp.mp4"
    pad_sec = max(0.0, dur_sec - vid_dur_sec)
    if pad_sec > 0.04:
        mux_cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_in),
            "-i", str(master_wav),
            "-filter_complex", f"[0:v:0]tpad=stop_mode=clone:stop_duration={pad_sec:.3f}[vpad]",
            "-map", "[vpad]", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", str(sr), "-ac", "2",
            "-movflags", "+faststart",
            str(tmp_mux),
        ]
    else:
        mux_cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_in),
            "-i", str(master_wav),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", str(sr), "-ac", "2",
            "-shortest", "-movflags", "+faststart",
            str(tmp_mux),
        ]
    subprocess.run(mux_cmd, check=True)
    video_out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tmp_mux), str(video_out))
    return {
        "has_audio": True,
        "voice_mode": "voice_synced" if has_voice else "bgm_and_motion_sfx",
        "voice_duration_sec": round(voice_dur_sec, 3),
        "video_padded_sec": round(pad_sec, 3),
        "total_duration_sec": round(dur_sec, 3),
        "ducking_applied": ducking_applied,
        "bgm_gain_active_mean": bgm_gain_active_mean,
        "bgm_gain_idle_mean": bgm_gain_idle_mean,
        "bgm_file": used_bgm_file,
        "sfx_wav": str(sfx_wav_p.resolve()),
        "master_wav": str(master_wav.resolve()),
        "voice_master_wav": str(voice_master_wav.resolve()),
        "bgm_ducked_wav": str(bgm_ducked_wav.resolve()),
        "sfx_master_wav": str(sfx_master_wav.resolve()),
        "sfx_cue_count": len(cues),
        "integrated_lufs": r128_post.get("integrated_lufs"),
        "true_peak_dbtp": r128_post.get("true_peak_dbtp"),
    }


def init_animation_project(
    project_dir: Path,
    title: str,
    one_idea: str,
    ratio: str = "16x9",
    font_mode: str = "sans",
    lines_override: Optional[List[Dict[str, Any]]] = None,
    palette: Optional[Dict[str, str]] = None,
    audio_events_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """初始化独立知识动画工程目录（舞台运行时 + 商用字体注入 + 双比例 4K 封面模板 + 初始字幕稿与时间轴）。"""
    proj = Path(project_dir).resolve()
    stage_dir = proj / "stage"
    work_dir = proj / "work"
    out_dir = proj / "out"
    for d in (stage_dir, work_dir, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    for fname in ("stage_clock.js", "visual_kit.js", "anim_starter.html", "cover_4k.html"):
        src = CANVAS_RUNTIME_DIR / fname
        if src.is_file():
            shutil.copy2(src, stage_dir / fname)
    custom_js = stage_dir / "custom_scenes.js"
    if not custom_js.is_file():
        custom_js.write_text(
            "// 可选：按具体知识内容注册定制 Canvas 场景渲染器，键名为 scene.id 或 visual_type\n"
            "window.SVS_CUSTOM_RENDERERS = window.SVS_CUSTOM_RENDERERS || {};\n",
            encoding="utf-8",
        )

    title_short = _semantic_trim(title, 12) or title
    idea_short = _semantic_trim(one_idea, 14) or one_idea
    lines_list = lines_override or [
        {"id": "h1", "text": f"{title_short}背后有个[反常识真相]", "hook": True},
        {"id": "h2", "text": idea_short, "hook": True, "pause": 0.15},
        {"id": "title_card", "text": title, "card": True, "hold": 3.0},
        {"id": "s1", "text": "先看最直观的[关键对比]", "scene": True},
        {"id": "s2", "text": "拆开底层逻辑后，因果一目了然", "scene": False},
        {"id": "s3", "text": "对照开头问题再看，[结论已经很清晰]", "scene": True},
    ]

    lines_cfg: Dict[str, Any] = {
        "title": title,
        "subtitle_en": _semantic_trim(one_idea, 16) or "核心原理拆解",
        "question": one_idea,
        "font_mode": font_mode,
        "start": 0.3,
        "tail": 2.2,
        "cps": 6.0,
        "base": 0.9,
        "gap": 0.3,
        "palette": palette or {
            "bg": "#161E32",
            "ink": "#f1f5f9",
            "sub": "#94a3b8",
            "accent": "#5ce1e6",
            "accent2": "#f59e0b",
            "alert": "#fb7185",
        },
        "lines": lines_list,
    }
    lines_json_p = work_dir / "lines.json"
    write_json(lines_json_p, lines_cfg)
    compiled = compile_animation_timeline(
        lines_cfg,
        out_timing_js=stage_dir / "timing.js",
        audio_events_path=audio_events_path,
        ratio=ratio,
    )

    # 写入封面数据文件供 cover_4k.html 读取（按语义完整分拆主视觉词，不机械截词）
    raw_hero = str(lines_list[0].get("text") or title)
    brackets = re.findall(r"\[([^\]]+)\]", raw_hero)
    hero_src = brackets[0] if brackets and len(re.sub(r"\s+", "", brackets[0])) >= 4 else re.sub(r"[\[\]]", "", raw_hero)
    hero_lines = _split_hero_lines(hero_src, max_chars=8)
    scene_types = [str(sc.get("visual_type") or "") for sc in (compiled.get("content_scenes") or [])]
    if any(t in ("comparison_bars", "mockup_card") for t in scene_types):
        visual_theme = "comparison"
    elif "trend_chart" in scene_types:
        visual_theme = "trend"
    elif any(t in ("gauge_meter", "scorecard") for t in scene_types):
        visual_theme = "gauge"
    else:
        visual_theme = "structure"
    cover_data = {
        "kicker": re.sub(r"[\[\]]", "", _semantic_trim(one_idea, 14)),
        "hero_lines": hero_lines,
        "title": re.sub(r"[\[\]]", "", _semantic_trim(title, 16)),
        "font_mode": font_mode,
        "visual_theme": visual_theme,
        "palette": lines_cfg["palette"],
    }
    (stage_dir / "cover_data.js").write_text(
        "window.SVS_COVER_DATA = " + json.dumps(cover_data, ensure_ascii=False, indent=2) + ";\n",
        encoding="utf-8",
    )

    # 注入随仓开源商用字体（SVSSans / SVSSerif），包含分幕图表全部文字防止子集化缺字
    scenes_blob = json.dumps(compiled.get("content_scenes") or [], ensure_ascii=False)
    font_info = inject_stage_commercial_fonts(
        stage_dir,
        extra_text=f"{title}{one_idea}{''.join(str(x.get('text') or '') for x in lines_list)}{scenes_blob}",
    )

    brief_md = work_dir / "storyboard.md"
    if not brief_md.exists():
        brief_md.write_text(
            f"# 《{title}》动画分镜与核验记录\n\n"
            f"- **核心命题**：{one_idea}\n"
            f"- **画幅**：`{ratio}` | **字体气质**：`{font_mode}` | **预计时长**：`{compiled['total_sec']}s`\n\n"
            "## 分句时间表\n"
            + "\n".join(
                f"- `{ln['id']}` [{ln['start']:.2f}s - {ln['end']:.2f}s] "
                f"{'[片名卡]' if ln['card'] else ('[金句]' if ln['hook'] else '')} {ln['text']}"
                for ln in compiled["lines"]
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "project_dir": str(proj),
        "stage_dir": str(stage_dir),
        "lines_json": str(lines_json_p),
        "timing_js": str(stage_dir / "timing.js"),
        "cover_html": str(stage_dir / "cover_4k.html"),
        "total_sec": compiled["total_sec"],
        "hook_within_5s": compiled["hook_within_5s"],
        "warnings": compiled["warnings"],
        "compiled_timing": compiled,
        "fonts": font_info,
    }


def _decode_gray_frames(video_path: Path, width: int = 192) -> Tuple[np.ndarray, float, float, int, int]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 执行成片像素体检。")
    info = ffprobe_media(video_path)
    vs = next(s for s in info.get("streams", []) if s.get("codec_type") == "video")
    fps = parse_fps(str(vs.get("r_frame_rate") or "30/1")) or 30.0
    vw, vh = int(vs["width"]), int(vs["height"])
    dur = float(info.get("format", {}).get("duration") or vs.get("duration") or 0.0)
    sh = max(12, int(round(vh * width / max(1, vw) / 2.0) * 2))
    raw = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", str(video_path),
            "-vf", f"scale={width}:{sh},format=gray", "-f", "rawvideo", "-",
        ],
        capture_output=True, check=True,
    ).stdout
    arr = np.frombuffer(raw, dtype=np.uint8)
    n_frames = len(arr) // (width * sh)
    frames = arr[: n_frames * width * sh].reshape(n_frames, sh, width).astype(np.float32)
    return frames, fps, dur, vw, vh


def _resolve_surface_tone(surface_tone: Optional[str], dark_style: bool) -> str:
    if surface_tone is not None:
        tone = str(surface_tone).strip().lower()
        if tone in ("dark", "light", "paper"):
            return tone
    return "dark" if dark_style else "light"


def _detect_single_frame_spikes(
    g: np.ndarray,
    diff_full: np.ndarray,
    t_axis: np.ndarray,
    fps: float,
    cut_ranges: List[Tuple[float, float]],
    cadence_fps: Optional[float] = None,
) -> List[Dict[str, float]]:
    def _in_range(x: float, rs: List[Tuple[float, float]], pad: float = 0.0) -> bool:
        return any((a - pad) <= x <= (b + pad) for a, b in rs)

    use_cadence = cadence_fps is not None and float(cadence_fps) > 0.0 and float(cadence_fps) < fps * 0.75
    diff_cadence: Optional[np.ndarray] = None
    t_cadence: Optional[np.ndarray] = None
    if use_cadence:
        cfps = float(cadence_fps)
        n_steps = max(2, int(math.floor((len(g) - 1) * cfps / max(1e-3, fps))) + 1)
        cadence_idx = sorted({min(len(g) - 1, int(round(j * fps / cfps))) for j in range(n_steps)})
        if len(cadence_idx) >= 3:
            gc = g[cadence_idx]
            diff_cadence = np.abs(np.diff(gc, axis=0)).mean(axis=(1, 2))
            t_cadence = np.array(
                [(cadence_idx[m] + cadence_idx[m + 1]) * 0.5 / max(1e-3, fps) for m in range(len(diff_cadence))],
                dtype=np.float32,
            )

    spikes: List[Dict[str, float]] = []
    for k in range(2, len(diff_full) - 2):
        nb = float(np.median(np.r_[diff_full[k - 2 : k], diff_full[k + 1 : k + 3]]))
        if diff_cadence is not None and t_cadence is not None and len(diff_cadence) >= 3:
            tk = float(t_axis[k])
            m = int(np.argmin(np.abs(t_cadence - tk)))
            left = diff_cadence[max(0, m - 5) : max(0, m - 1)]
            right = diff_cadence[min(len(diff_cadence), m + 2) : min(len(diff_cadence), m + 6)]
            cand = np.r_[left, right]
            if len(cand) < 2:
                cand = np.r_[diff_cadence[max(0, m - 4) : m], diff_cadence[m + 1 : min(len(diff_cadence), m + 5)]]
            if len(cand) > 0:
                nb = max(nb, float(np.median(cand)))
        if float(diff_full[k]) > 6.0 and float(diff_full[k]) > 3.0 * max(nb, 0.8):
            if not _in_range(float(t_axis[k]), cut_ranges, pad=1.5 / fps):
                spikes.append({"t_sec": round(float(t_axis[k]), 3), "delta": round(float(diff_full[k]), 2), "neighbor": round(nb, 2)})
    return spikes


def _detect_flash_frames(frame_means: np.ndarray, fps: float, surface_tone: str) -> List[float]:
    flashes: List[float] = []
    if surface_tone == "dark":
        for k in range(1, len(frame_means) - 1):
            if (frame_means[k] < 6.0 or frame_means[k] > 249.0) and abs(frame_means[k] - frame_means[k - 1]) > 40.0:
                flashes.append(round(k / fps, 3))
    else:
        for k in range(1, len(frame_means) - 1):
            black_flash = frame_means[k] < 6.0 and abs(frame_means[k] - frame_means[k - 1]) > 40.0
            white_spike = (
                (frame_means[k] - frame_means[k - 1]) > 55.0
                and (frame_means[k] - frame_means[k + 1]) > 55.0
            )
            if black_flash or white_spike:
                flashes.append(round(k / fps, 3))
    return flashes


def _evaluate_luminance_fingerprint(g: np.ndarray, fps: float, surface_tone: str) -> Dict[str, Any]:
    stride2 = max(1, int(round(fps * 2.0)))
    gl = g[::stride2][:, : max(1, int(0.85 * g.shape[1]))]
    flat = gl.reshape(len(gl), -1)
    p05 = round(float(np.median(np.percentile(flat, 5, axis=1))), 1)
    p95 = round(float(np.median(np.percentile(flat, 95, axis=1))), 1)
    p99 = round(float(np.median(np.percentile(flat, 99, axis=1))), 1)
    luma_std = round(float(np.median(flat.std(axis=1))), 2)
    contrast_span = round(float(p95 - p05), 1)
    bright_pct = round(float(np.median((gl > 110).mean(axis=(1, 2)))) * 100.0, 2)
    luma_mean = round(float(np.median(gl.mean(axis=(1, 2)))), 1)
    near_black_ratio = round(float(((gl < 18).mean(axis=(1, 2)) > 0.85).mean()), 3)

    luma_ok = True
    luma_notes: List[str] = []
    if near_black_ratio > 0.25:
        luma_ok = False
        luma_notes.append(f"近黑帧占比 {near_black_ratio:.1%} 过高（>25%）")
    if surface_tone == "dark":
        if p99 < 130.0:
            luma_ok = False
            luma_notes.append(f"亮部峰值 p99={p99} 偏暗（目标 >=130），建议增强主体高光/亮核")
        if bright_pct < 1.0:
            luma_notes.append(f"高亮像素占比 {bright_pct}% 偏少（推荐 1.5–2.4%）")
        elif bright_pct > 4.5:
            luma_ok = False
            luma_notes.append(f"高亮像素占比 {bright_pct}% 偏亮（>4.5% 易过曝）")
        if luma_mean > 32.0:
            luma_notes.append(f"整体均值 {luma_mean} 偏亮（暗底推荐 17–24）")
    else:
        if p05 > 248.0 and luma_std < 4.0:
            luma_ok = False
            luma_notes.append(f"亮底疑似全白死屏/过曝（p05={p05} > 248 且 std={luma_std} < 4.0）")
        if contrast_span < 28.0:
            luma_ok = False
            luma_notes.append(f"亮底内容墨迹对比度不足（p95-p05={contrast_span} < 28.0）")

    return {
        "surface_tone": surface_tone,
        "p05": p05,
        "p95": p95,
        "p99": p99,
        "contrast_span": contrast_span,
        "luma_std": luma_std,
        "bright_pixel_pct": bright_pct,
        "mean_luma": luma_mean,
        "near_black_frame_ratio": near_black_ratio,
        "ok": luma_ok,
        "notes": luma_notes,
    }


def audit_animation_video(
    video_path: Path,
    dead_sec: float = 2.5,
    holds: Optional[List[Tuple[float, float]]] = None,
    cut_ranges: Optional[List[Tuple[float, float]]] = None,
    dark_style: bool = True,
    surface_tone: Optional[str] = None,
    cadence_fps: Optional[float] = None,
    readcheck_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    动画成片硬伤与视觉秩序体检：
    1. 6x6 分区 15fps 活跃度与死区检测（精准适配暗底/亮纸动画）；
    2. 单帧跳变（支持 12fps 拍二 cadence_fps 防误杀）与黑白闪帧检测；
    3. 按 surface_tone（dark / light / paper）分流亮度指纹校验（去底部 15% 字幕带）；
    4. 可选集成 readcheck_report 阅读时长硬门禁。
    """
    vp = Path(video_path).resolve()
    g, fps, dur, vw, vh = _decode_gray_frames(vp, width=192)
    if len(g) < 3:
        return {"video": str(vp), "error": "too_few_frames", "passed": False}

    eff_surface_tone = _resolve_surface_tone(surface_tone, dark_style)
    diff_full = np.abs(np.diff(g, axis=0)).mean(axis=(1, 2))
    t_axis = (np.arange(len(diff_full)) + 1) / fps
    holds = holds or []
    cut_ranges = cut_ranges or []

    def _in_range(x: float, rs: List[Tuple[float, float]], pad: float = 0.0) -> bool:
        return any((a - pad) <= x <= (b + pad) for a, b in rs)

    # 1) 6x6 分区 15fps 活跃度与死区
    step = max(1, int(round(fps / 15.0)))
    gs = g[::step]
    sfps = fps / step
    hh = (gs.shape[1] // 6) * 6
    ww = (gs.shape[2] // 6) * 6
    if len(gs) >= 2 and hh >= 6 and ww >= 6:
        zone_diff = np.abs(np.diff(gs[:, :hh, :ww], axis=0)).reshape(
            len(gs) - 1, 6, hh // 6, 6, ww // 6
        ).mean(axis=(2, 4))
        act = zone_diff.max(axis=(1, 2))
    else:
        act = diff_full
    ts = (np.arange(len(act)) + 1) / max(1e-3, sfps)

    still = act < 0.6
    for idx_k, x in enumerate(ts):
        if _in_range(float(x), holds):
            still[idx_k] = False
    dead_zones: List[Tuple[float, float]] = []
    i = 0
    while i < len(still):
        if still[i]:
            j = i
            while j < len(still) and still[j]:
                j += 1
            if (j - i) / sfps >= dead_sec:
                dead_zones.append((round(float(ts[i] - 1.0 / sfps), 2), round(float(ts[j - 1]), 2)))
            i = j
        else:
            i += 1

    # 2) 单帧跳变（兼容拍二 cadence_fps）与黑白闪帧
    spikes = _detect_single_frame_spikes(g, diff_full, t_axis, fps, cut_ranges, cadence_fps=cadence_fps)
    frame_means = g.mean(axis=(1, 2))
    flashes = _detect_flash_frames(frame_means, fps, eff_surface_tone)

    # 3) 按 surface_tone 分流亮度指纹（每 2 秒采样、去底部 15% 字幕带）
    luma_fp = _evaluate_luminance_fingerprint(g, fps, eff_surface_tone)
    luma_ok = bool(luma_fp["ok"])

    # 4) 可选阅读时长硬门禁合并
    readcheck_ok = True
    readcheck_summary: Optional[Dict[str, Any]] = None
    if isinstance(readcheck_report, dict):
        rc_failures = list(readcheck_report.get("failures") or [])
        rc_passed = bool(readcheck_report.get("passed", False)) and len(rc_failures) == 0
        rc_status = str(readcheck_report.get("status") or ("PASS" if rc_passed else "FAIL"))
        readcheck_ok = rc_passed
        readcheck_summary = {
            "status": rc_status,
            "passed": rc_passed,
            "failed_count": len(rc_failures),
            "failures": rc_failures[:20],
        }

    spikes_ok = len(spikes) == 0
    moving_ratio = round(float((act > 1.5).mean()), 3)
    sec_bins = [
        float(act[int(k * sfps) : int((k + 1) * sfps)].mean())
        for k in range(int(len(act) / max(1e-3, sfps)))
    ]
    mx_bin = max(sec_bins) if sec_bins else 1.0
    sparkline = "".join(" ▁▂▃▄▅▆▇█"[min(8, int(8 * v / max(1e-4, mx_bin) + 0.5))] for v in sec_bins)

    res: Dict[str, Any] = {
        "video": str(vp),
        "width": vw,
        "height": vh,
        "fps": round(fps, 3),
        "duration_sec": round(dur, 3),
        "surface_tone": eff_surface_tone,
        "cadence_fps": float(cadence_fps) if cadence_fps is not None else None,
        "dead_zones": dead_zones,
        "single_frame_spikes": spikes[:12],
        "single_frame_spike_count": len(spikes),
        "flash_frames": flashes[:10],
        "moving_ratio": moving_ratio,
        "activity_sparkline": sparkline,
        "luminance_fingerprint": luma_fp,
        "readcheck": readcheck_summary,
        "passed": (len(dead_zones) == 0 and len(flashes) == 0 and spikes_ok and luma_ok and readcheck_ok),
    }
    return res


def build_review_pack(
    video_path: Path,
    out_dir: Path,
    timing_js: Optional[Path] = None,
    storyboard_md: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    生成将“运动静态化”的双盲独立审片包：
    1. 01_contact_2s.png：每 2 秒一格全片节奏联系表
    2. 02_keyframes.png：场景中点关键帧拼图
    3. transitions/：每个场景切点前后 0.6s、每 0.1s 一格横条带（查残影与硬跳）
    4. motion/：每个场景中段 1.0s、每 0.1s 一格横条带（查缓动重量与死画面）
    5. blind_review_guide.md：剥离自评/打分段落后的独立审片指令
    """
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 生成审片包。")

    vp = Path(video_path).resolve()
    od = Path(out_dir).resolve()
    tr_dir = od / "transitions"
    mo_dir = od / "motion"
    for d in (od, tr_dir, mo_dir):
        d.mkdir(parents=True, exist_ok=True)

    info = ffprobe_media(vp)
    vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    dur = max(1.0, float(info.get("format", {}).get("duration") or vs.get("duration") or 1.0))
    lines: List[Dict[str, Any]] = []
    if timing_js and Path(timing_js).is_file():
        txt = Path(timing_js).read_text(encoding="utf-8")
        m = re.search(r"window\.SVS_TIMING\s*=\s*(\{.*?\});", txt, re.S)
        if m:
            lines = list(json.loads(m.group(1)).get("lines") or [])

    # 1) 每 2 秒联系表
    rows = max(1, int(math.ceil(max(1.0, dur) / 2.0 / 6.0)))
    contact_p = od / "01_contact_2s.png"
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-i", str(vp),
            "-vf", f"fps=0.5,scale=320:-2,tile=6x{rows}:padding=4:color=0x111111",
            "-frames:v", "1", str(contact_p),
        ],
        check=False,
    )

    # 2) 确定场景边界与中点，并产出 02_keyframes.png 场景中点关键帧拼图
    cuts = [float(l["start"]) for l in lines if (l.get("scene") or l.get("card")) and float(l["start"]) > 0.6]
    if not cuts and dur > 4.0:
        cuts = [round(dur * k / 3.0, 2) for k in (1, 2)]
    seg_bounds = [0.0] + [c for c in cuts if 0.6 < c < dur - 0.6] + [dur]

    keyframes_p = od / "02_keyframes.png"
    mid_points = [round((seg_bounds[i] + seg_bounds[i + 1]) * 0.5, 3) for i in range(len(seg_bounds) - 1)]
    if mid_points:
        from PIL import Image
        kf_imgs: List[Image.Image] = []
        for k_i, mt in enumerate(mid_points[:9]):
            tmp_kf = od / f"_tmp_kf_{k_i:02d}.png"
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-ss", f"{mt:.3f}", "-i", str(vp), "-vf", "scale=480:-2", "-frames:v", "1", str(tmp_kf)],
                check=False,
            )
            if tmp_kf.is_file():
                try:
                    with Image.open(tmp_kf) as im_k:
                        kf_imgs.append(im_k.convert("RGB"))
                except Exception:
                    pass
                tmp_kf.unlink(missing_ok=True)
        if kf_imgs:
            tw, th = kf_imgs[0].size
            cols = min(3, len(kf_imgs))
            r_cnt = int(math.ceil(len(kf_imgs) / float(cols)))
            grid = Image.new("RGB", (cols * tw + (cols + 1) * 6, r_cnt * th + (r_cnt + 1) * 6), (17, 17, 17))
            for k_i, im_k in enumerate(kf_imgs):
                rr, cc = divmod(k_i, cols)
                grid.paste(im_k.resize((tw, th)), (6 + cc * (tw + 6), 6 + rr * (th + 6)))
            grid.save(keyframes_p)

    def _make_strip(t0: float, t1: float, step: float, dest: Path, w: int = 240) -> bool:
        span = max(0.2, t1 - t0)
        n_tiles = max(2, min(14, int(round(span / step))))
        r = subprocess.run(
            [
                ffmpeg, "-y", "-v", "error",
                "-ss", f"{max(0.0, t0):.3f}", "-t", f"{span:.3f}", "-i", str(vp),
                "-vf", f"fps={1.0 / step:.4f},scale={w}:-2,tile={n_tiles}x1:padding=2:color=0x222222",
                "-frames:v", "1", str(dest),
            ],
            check=False,
        )
        return r.returncode == 0 and dest.is_file()

    transition_files: List[str] = []
    for idx, ct in enumerate(cuts[:10], start=1):
        out_t = tr_dir / f"trans_{idx:02d}_{ct:.2f}s.png"
        if _make_strip(max(0.0, ct - 0.5), min(dur, ct + 0.5), 0.1, out_t):
            transition_files.append(str(out_t))

    motion_files: List[str] = []
    for idx in range(len(seg_bounds) - 1):
        mid = (seg_bounds[idx] + seg_bounds[idx + 1]) * 0.5
        out_m = mo_dir / f"motion_{idx+1:02d}_{mid:.2f}s.png"
        if _make_strip(max(0.0, mid - 0.45), min(dur, mid + 0.45), 0.1, out_m):
            motion_files.append(str(out_m))

    # 3) 脱敏分镜说明（剥离自评/打分段落防盲审污染）
    scrubbed_story = ""
    if storyboard_md and Path(storyboard_md).is_file():
        raw_story = Path(storyboard_md).read_text(encoding="utf-8")
        scrubbed_story = _SELF_REVIEW_SECTION_RE.sub("", raw_story).strip()
        (od / "storyboard_blind.md").write_text(scrubbed_story + "\n", encoding="utf-8")

    guide_p = od / "blind_review_guide.md"
    guide_p.write_text(
        "# 独立盲审检查指南\n\n"
        f"- **全片节奏联系表**：`01_contact_2s.png`\n"
        f"- **场景中点关键帧拼图**：`02_keyframes.png`\n"
        f"- **转场条带（每格 0.1s）**：共 {len(transition_files)} 条，位于 `transitions/`\n"
        f"- **运动条带（每格 0.1s）**：共 {len(motion_files)} 条，位于 `motion/`\n\n"
        "## 必查 6 项硬指标\n"
        "1. 开篇 5 秒内大字金句是否出完、静音状态下前 3 秒主视觉是否一眼看懂；\n"
        "2. 每帧是否只留 1 个主角 + ≤2 处小标注，没有信息堆砌；\n"
        "3. `transitions/` 中是否有双层叠影残影或突兀闪帧；\n"
        "4. `motion/` 中 10 格是否持续有重量感运动，而非死画面；\n"
        "5. 字幕是否始终单行、居中、无多余句末标点且不压主体；\n"
        "6. 联系表连续 3 格是否雷同（雷同则需切景别或插特写）。\n",
        encoding="utf-8",
    )

    return {
        "out_dir": str(od),
        "contact_sheet": str(contact_p) if contact_p.is_file() else None,
        "keyframes_sheet": str(keyframes_p) if keyframes_p.is_file() else None,
        "transition_strips": transition_files,
        "motion_strips": motion_files,
        "guide_md": str(guide_p),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="零实拍知识讲解动画引擎 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化知识动画工程")
    p_init.add_argument("--project-dir", required=True)
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--one-idea", required=True)
    p_init.add_argument("--ratio", choices=["16x9", "9x16", "1x1", "3x4"], default="16x9")
    p_init.add_argument("--font-mode", choices=["sans", "serif"], default="sans")

    p_tl = sub.add_parser("timeline", help="编译 lines.json 为 timing.js")
    p_tl.add_argument("--lines-json", required=True)
    p_tl.add_argument("--out-js", required=True)
    p_tl.add_argument("--audio-events", help="可选：绑定 03_audio_events.json 进入配音同步模式")
    p_tl.add_argument("--ratio", choices=["16x9", "9x16", "1x1", "3x4"], default="16x9")

    p_aud = sub.add_parser("audit", help="对成片 MP4 执行 6x6 死区与亮度指纹体检")
    p_aud.add_argument("--video", required=True)
    p_aud.add_argument("--dead-sec", type=float, default=2.5)
    p_aud.add_argument("--out-json")

    p_rp = sub.add_parser("review-pack", help="生成 0.1s 转场/运动条带双盲审片包")
    p_rp.add_argument("--video", required=True)
    p_rp.add_argument("--out-dir", required=True)
    p_rp.add_argument("--timing-js")
    p_rp.add_argument("--storyboard-md")

    args = ap.parse_args()
    if args.cmd == "init":
        res = init_animation_project(
            Path(args.project_dir), args.title, args.one_idea, ratio=args.ratio, font_mode=args.font_mode
        )
    elif args.cmd == "timeline":
        res = compile_animation_timeline(
            read_json(Path(args.lines_json)),
            out_timing_js=Path(args.out_js),
            audio_events_path=Path(args.audio_events) if args.audio_events else None,
            ratio=args.ratio,
        )
    elif args.cmd == "audit":
        res = audit_animation_video(Path(args.video), dead_sec=args.dead_sec)
        if args.out_json:
            write_json(Path(args.out_json), res)
    elif args.cmd == "review-pack":
        res = build_review_pack(
            Path(args.video),
            Path(args.out_dir),
            timing_js=Path(args.timing_js) if args.timing_js else None,
            storyboard_md=Path(args.storyboard_md) if args.storyboard_md else None,
        )
    else:
        raise SystemExit(2)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
