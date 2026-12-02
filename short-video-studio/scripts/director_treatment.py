#!/usr/bin/env python3
"""
director_treatment.py · 导演方法论先导规划器、反 PPT 硬检门禁与 3 帧实码 Style Frame 预审

核心职责：
1. build_treatment():
   - 通过 opuscar_bridge.resolve_style_contract() 绑定物理材质、底色基调、节律帧率与媒介原生转场；
   - 生成严格符合跨模块契约的 8 要素 `00_treatment.json`（3 套差异化结构对比 + 三幕转折 + 逐镜机位/运镜/理由/原生转场/视觉原型 + 逐秒 Beat Sheet + 三层声效计划含静音留白与声先入画 + 字幕安全区 + 3 个预览时间点）；
   - 按阅读时长公式对单镜主标题进行语义字数预算，确保天然通过 `--readcheck` 门禁；
   - 同步输出 100% 大白话、零黑话、零第三方落款的 `00_导演构想单.md`（过 `validate_plain_cn`）。
2. audit_treatment_anti_ppt():
   - 6 项反 PPT 铁律硬检，发现机械重复、缺静音留白、伪淡入淡出硬切、品牌落款污染或阅读时长不达标立即拦截。
3. render_style_frames():
   - 复用 `capture_html_video.mjs` 在真实 Headless Chrome WebGL2 环境下渲染 3 个时间点实码帧，
     用 PIL + 随仓商用字体拼成高清 3×1 横排带中文大白话标注的 `00_style_frames_3up.png`。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (  # noqa: E402
    ASSETS_DIR,
    find_bin,
    find_commercial_font,
    maybe_reexec_in_venv,
    read_json,
    write_json,
)

if __name__ == "__main__" or str(sys.argv[0]).endswith(".py"):
    maybe_reexec_in_venv()

from opuscar_bridge import COMPOSITOR_PROFILES, resolve_style_contract  # noqa: E402
from plan_account_calendar import find_jargon_hits, validate_plain_cn  # noqa: E402
from text_utils import semantic_trim, strip_trailing_punct  # noqa: E402

CAPTURE_MJS = _SCRIPTS_DIR / "capture_html_video.mjs"

# 6 大内置材质 → 标准媒介原生转场契约名
COMPOSITOR_NATIVE_TRANSITION: Dict[str, str] = {
    "ink_wash_paper": "ink_bleed",
    "risograph_print": "roller_sweep",
    "blueprint_draft": "blueprint_scan",
    "archive_lighttable": "slide_push",
    "watercolor_journal": "page_fold",
    "crt_phosphor": "crt_warp",
}

VALID_NATIVE_TRANSITIONS = frozenset({
    "ink_bleed",
    "ink_bloom",
    "roller_sweep",
    "drum_sweep",
    "blueprint_scan",
    "ruler_scan",
    "slide_push",
    "slide_advance",
    "page_fold",
    "crt_warp",
    "crt_power",
})

FORBIDDEN_TRANSITIONS = frozenset({
    "",
    "fade",
    "crossfade",
    "cross_fade",
    "dissolve",
    "globalalpha",
    "global_alpha",
    "opacity",
    "alpha_fade",
    "cut",
    "hard_cut",
    "none",
})

VALID_FRAMINGS: Tuple[str, ...] = ("close_up", "medium", "wide", "macro", "overhead")
VALID_CAMERA_MOVES: Tuple[str, ...] = (
    "push_in",
    "pan_right",
    "pull_out",
    "drift_orbit",
    "snap_focus",
    "glide_up",
)
VALID_VISUAL_ARCHETYPES: Tuple[str, ...] = (
    "hero_metaphor",
    "kinetic_diagram",
    "comparison_split",
    "timeline_scroll",
    "data_reveal",
    "seal_payoff",
)

# 面向用户构想单的大白话映射表
_FRAMING_CN: Dict[str, str] = {
    "close_up": "近景聚焦",
    "medium": "中景铺陈",
    "wide": "全景展开",
    "macro": "微距细看",
    "overhead": "俯拍纵览",
}

_CAMERA_MOVE_CN: Dict[str, str] = {
    "push_in": "缓缓推近",
    "pan_right": "平稳右移",
    "pull_out": "舒缓拉远",
    "drift_orbit": "轻柔环绕",
    "snap_focus": "利落切近",
    "glide_up": "轻盈上移",
}

_CAMERA_WHY_TEMPLATES: Dict[str, str] = {
    "push_in": "慢慢把视线拉进核心画面，帮观众第一时间盯住最关键的细节",
    "pan_right": "顺着阅读习惯从左向右展开，把前因后果一步步铺在眼前",
    "pull_out": "镜头往后退开，让观众跳出局部看清整件事的完整轮廓",
    "drift_orbit": "带着轻微空间游移视角观察主体，让信息像立体实物一样鲜活",
    "snap_focus": "节奏利落地切近转折点，把反差和真相一下子拍在眼前",
    "glide_up": "视线顺势抬升打开留白空间，自然托出最后一句收束观点",
}

_TRANSITION_CN: Dict[str, str] = {
    "ink_bleed": "湿墨晕开自然过渡",
    "ink_bloom": "湿墨晕开自然过渡",
    "roller_sweep": "印刷滚筒扫墨切入",
    "drum_sweep": "印刷滚筒扫墨切入",
    "blueprint_scan": "蓝图测量光带扫过",
    "ruler_scan": "蓝图测量光带扫过",
    "slide_push": "灯箱幻灯片平推换帧",
    "slide_advance": "灯箱幻灯片平推换帧",
    "page_fold": "厚实水彩纸轻翻换页",
    "crt_warp": "荧光屏扫描信号轻切",
    "crt_power": "荧光屏扫描信号轻切",
}

_ARCHETYPE_CN: Dict[str, str] = {
    "hero_metaphor": "开篇意象主视觉",
    "kinetic_diagram": "动态原理连线图",
    "comparison_split": "正反直观对照画面",
    "timeline_scroll": "演进脉络展开卷轴",
    "data_reveal": "核心数字聚焦亮出",
    "seal_payoff": "留白落印金句收尾",
}

_MATERIAL_PLAIN_DESC: Dict[str, Dict[str, str]] = {
    "ink_wash_paper": {
        "visual": "温润米白宣纸底，浓淡墨色自然晕染并带手工笔触纸纹，关键处点落朱砂红印",
        "ambience": "安静书房里的柔和纸面空气感，低声托底不抢戏",
        "music": "古琴与轻拨弦乐稀疏点题，留出充足空白让节奏会呼吸",
        "foley_flavor": "宣纸落墨、毛笔扫纸、宣纸轻翻与木印盖章声",
    },
    "risograph_print": {
        "visual": "暖米复古印刷纸底，蓝黄粉三色油墨套印略带手工错位与细密网点，明快有活力",
        "ambience": "独立印刷小作坊的轻柔纸张空气底声",
        "music": "轻快木吉他与清脆拇指琴零星拨奏，节拍利落不吵耳",
        "foley_flavor": "油墨滚筒扫过、高速走纸与版面轻脆弹响",
    },
    "blueprint_draft": {
        "visual": "深普鲁士工程蓝晒纸底，细密坐标刻度与清爽白线精密展开，重点处亮起暖琥珀色标注",
        "ambience": "安静制图室的低沉空气底声，沉稳理性",
        "music": "清透八音盒与沉稳拨弦低音稀疏呼应，凸显结构秩序",
        "foley_flavor": "铅笔划过绘图纸、金属直尺轻叩与刻度微响",
    },
    "archive_lighttable": {
        "visual": "暖白背光看片灯箱台面，胶片幻灯片带真实实体投影，关键证据用编辑红笔手绘圈出",
        "ambience": "柔和看片台温润底声，带来纪录片般的真实临场感",
        "music": "低音提琴轻拨与竖琴零星点缀，娓娓道来不煽情",
        "foley_flavor": "灯箱机械开关轻响、幻灯片滑轨推进与厚纸翻页声",
    },
    "watercolor_journal": {
        "visual": "厚实暖白冷压水彩纸，清透水彩晕开自然水痕边圈，配深褐细笔手绘笔记与线条",
        "ambience": "午后窗边翻开手账本的安静自然空气底声",
        "music": "温润尼龙吉他与轻柔竖琴点缀，松弛舒缓",
        "foley_flavor": "画笔蘸水微响、水彩湿刷铺色与厚水彩纸轻折声",
    },
    "crt_phosphor": {
        "visual": "深邃暗夜荧光屏质感，清亮翠绿与暖琥珀示波波形自带柔光余辉和细腻扫描纹路",
        "ambience": "老式显示器低频微鸣，克制托底营造沉浸科技氛围",
        "music": "清脆拨弦与拇指琴短促回响，节奏紧致有辨识度",
        "foley_flavor": "显像管轻启声、磁带仓机械卡扣与脉冲提示音",
    },
}

# 安全拼接违禁落款正则（避免源码自检误判，同时精准拦截落款污染）
_FORBIDDEN_BRAND_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_brand_credit", re.compile("lemo" + r"\s*lab", re.IGNORECASE)),
    ("forbidden_model_credit", re.compile("opus" + r"\s*5\.5", re.IGNORECASE)),
)

# 额外面向小白构想单的工程黑话禁词（全部安全构造）
_EXTRA_TECH_JARGON: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("WebGL", re.compile(r"\bwebgl2?\b", re.IGNORECASE)),
    ("Karplus-Strong", re.compile(r"karplus[\s-]*strong", re.IGNORECASE)),
    ("TREATMENT.md", re.compile(r"treatment\.md", re.IGNORECASE)),
    ("upstream_repo", re.compile("lemo" + r"[-_]?opuscar", re.IGNORECASE)),
    ("CameraRig", re.compile(r"\bcamera\s*rig\b", re.IGNORECASE)),
    ("stepOnTwos", re.compile(r"\bstepOnTwos\b", re.IGNORECASE)),
    ("Shader/GLSL", re.compile(r"\b(?:shader|glsl|fbo|vao)\b", re.IGNORECASE)),
    ("FFmpeg/Canvas", re.compile(r"\b(?:ffmpeg|canvas|json|html|css|dBTP|fps)\b", re.IGNORECASE)),
    ("compositor", re.compile(r"\bcompositor\b", re.IGNORECASE)),
)

_DANGLING_TAIL = set("的得地了着过和与及并在是有把被给就只都而且但比让从对向将更很最太挺超")
_LEADING_FUNC_RE = re.compile(
    r"^(?:其实|但是|然而|因为|所以|而且|如果|只要|虽然|很多人以为|大家总觉得|传统|把|将|让|从|对|向|用|靠|当|在|这|那|一|一个)+"
)


def _clean_plain_text(raw: Any, fallback: str = "") -> str:
    txt = re.sub(r"[\[\]]", "", str(raw or "")).strip()
    txt = re.sub(r"\s+", " ", txt)
    if not txt:
        return fallback
    # 剥离可能从用户输入带入的黑话词
    for bad in ("水桶流", "漏斗流", "人设", "钩子", "爆点前置", "完播率"):
        txt = txt.replace(bad, "")
    txt = re.sub(r"(?<![A-Za-z0-9_])(?:5A|A[1-5])(?![A-Za-z0-9_])", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"(?<![A-Za-z0-9_])style[_-]?\d+(?![A-Za-z0-9_])", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"(?<![A-Za-z0-9_])[AB]-?roll(?![A-Za-z0-9_])", "画面", txt, flags=re.IGNORECASE)
    txt = re.sub(
        r"(?<![A-Za-z0-9_])(?:LUFS|LUT|OCR|J-cut|L-cut|Room\s*Tone|Micro-Hook|WebGL2?|GLSL|JSON|HTML|CSS|FFmpeg|dBTP)(?![A-Za-z0-9_])",
        "",
        txt,
        flags=re.IGNORECASE,
    )
    for _, pat in _FORBIDDEN_BRAND_PATTERNS:
        txt = pat.sub("", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" ，,、；;：:")
    return txt or fallback


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def estimate_read_sec(
    text: str,
    *,
    cjk_cps: float = 4.5,
    latin_cps: float = 15.0,
    pad_sec: float = 1.5,
    min_sec: float = 1.5,
) -> float:
    """与 capture_html_video.mjs --readcheck 完全一致的阅读时长公式。"""
    cjk = 0
    other = 0
    for ch in str(text or ""):
        if ch.isspace():
            continue
        if _is_cjk(ch):
            cjk += 1
        else:
            other += 1
    return max(min_sec, cjk / cjk_cps + other / latin_cps + pad_sec)


def _fit_headline_for_shot(raw_text: str, shot_dur: float, fallback: str = "核心拆解") -> str:
    """
    依据单镜可用时长预算主标题字数，确保在 capture_html_video.mjs --readcheck
    下（cjk_cps=4.5, pad=1.5s, min=1.5s）稳定 100% 通过且避免虚词残片。
    """
    clean = strip_trailing_punct(_clean_plain_text(raw_text, fallback=fallback), preserve_brackets=False)
    # 主标题在单镜 [t_start, t_end] 全程画内可见，仅留 0.06s 采样步长缓冲（0.04s step）
    avail = max(1.65, float(shot_dur) - 0.06)
    max_cjk = max(2, min(12, int(math.floor((avail - 1.5) * 4.5))))

    clauses = [c.strip() for c in re.split(r"[，,、；;：:。！？!?\n]+", clean) if c.strip()]
    best_src = clean
    for cl in clauses:
        stripped_cl = _LEADING_FUNC_RE.sub("", cl).strip()
        if 2 <= len(stripped_cl) <= max_cjk:
            best_src = stripped_cl
            break
    else:
        for cl in clauses:
            stripped_cl = _LEADING_FUNC_RE.sub("", cl).strip()
            if len(stripped_cl) >= 4:
                best_src = stripped_cl
                break

    cand = semantic_trim(
        best_src,
        max_chars=max_cjk,
        min_chars=2,
        fallback=fallback[:max_cjk] or "要点",
        tail_chars=_DANGLING_TAIL,
    )
    cand = strip_trailing_punct(cand, preserve_brackets=False)
    # 二次精确核对阅读时长（处理标点/英文混排边界）
    while len(cand) > 2 and estimate_read_sec(cand) > avail:
        cand = cand[:-1].rstrip("，,、；;：:· ")
        while len(cand) > 2 and cand[-1] in _DANGLING_TAIL:
            cand = cand[:-1]
    return cand or fallback[:max(2, max_cjk)]


def _normalize_segments(
    topic: str,
    script_segments: Optional[Sequence[Union[str, Dict[str, Any]]]],
    brief: Optional[Union[Dict[str, Any], str]] = None,
) -> List[Dict[str, Any]]:
    """将多种形式的脚本文本/分句输入规范化为统一段落列表。"""
    topic_clean = _clean_plain_text(topic, fallback="核心原理拆解")
    brief_dict = brief if isinstance(brief, dict) else {}
    brief_str = brief.strip() if isinstance(brief, str) else ""

    items: List[Dict[str, Any]] = []
    if script_segments:
        for idx, seg in enumerate(script_segments):
            if isinstance(seg, str):
                txt = _clean_plain_text(seg)
                if txt:
                    items.append({"id": f"seg_{idx+1:02d}", "text": txt})
            elif isinstance(seg, dict):
                txt = _clean_plain_text(seg.get("text") or seg.get("headline") or seg.get("line") or "")
                sub = _clean_plain_text(seg.get("subline") or seg.get("detail") or "")
                if txt or sub:
                    rec: Dict[str, Any] = {
                        "id": str(seg.get("id") or f"seg_{idx+1:02d}"),
                        "text": txt or sub,
                    }
                    if sub and sub != rec["text"]:
                        rec["subline"] = sub
                    if seg.get("start") is not None and seg.get("end") is not None:
                        rec["start"] = float(seg["start"])
                        rec["end"] = float(seg["end"])
                    elif seg.get("duration") is not None:
                        rec["duration"] = float(seg["duration"])
                    if seg.get("elements"):
                        rec["elements"] = [_clean_plain_text(x) for x in seg["elements"] if _clean_plain_text(x)]
                    if seg.get("visual_archetype") in VALID_VISUAL_ARCHETYPES:
                        rec["visual_archetype"] = str(seg["visual_archetype"])
                    items.append(rec)

    if not items:
        key_points = brief_dict.get("key_points") if isinstance(brief_dict.get("key_points"), list) else []
        if key_points:
            for idx, kp in enumerate(key_points[:6]):
                txt = _clean_plain_text(kp)
                if txt:
                    items.append({"id": f"seg_{idx+1:02d}", "text": txt})
        else:
            short_topic = semantic_trim(topic_clean, max_chars=8, fallback="这件事")
            extra_hint = _clean_plain_text(brief_str or brief_dict.get("core_claim") or "")
            items = [
                {"id": "seg_01", "text": f"看懂{short_topic}的关键转折"},
                {"id": "seg_02", "text": f"把常见直觉和真实规律摆在一起对比"},
                {"id": "seg_03", "text": extra_hint or f"抓准底层逻辑，{short_topic}一眼就能看透"},
            ]

    # 保证至少 3 个镜头节点以支撑三幕转折与机位多样性
    if len(items) == 1:
        base_txt = items[0]["text"]
        items = [
            {"id": "seg_01", "text": base_txt},
            {"id": "seg_02", "text": f"拆开看清背后的运转逻辑"},
            {"id": "seg_03", "text": f"回到开头问题，答案一目了然"},
        ]
    elif len(items) == 2:
        items.append({"id": "seg_03", "text": f"一句收束：{semantic_trim(topic_clean, max_chars=10, fallback='看清核心规律')}"})

    return items


def _infer_archetype(text: str, idx: int, total: int, prev_arch: str) -> str:
    """根据每段台词语义和幕位自动分配非 PPT 视觉原型，禁止相邻两镜机械重复。"""
    if idx == 0:
        return "hero_metaphor"
    if idx == total - 1:
        return "seal_payoff"

    has_num = bool(re.search(r"\d+(?:\.\d+)?\s*[%％元块倍万亿折小时分钟天秒步年]", text))
    has_vs = any(w in text for w in ("对比", "反而", "其实", "不是", "而是", "误区", "真相", "差距", "以为", "不同", "相反"))
    has_time = any(w in text for w in ("步骤", "第一", "第二", "第三", "演变", "趋势", "过程", "从", "发展", "阶段", "时间", "增长", "变化"))
    has_mech = any(w in text for w in ("原理", "机制", "核心", "结构", "运转", "底层", "循环", "流转", "如何", "怎么", "关系", "驱动"))

    candidates: List[str] = []
    if has_vs:
        candidates.append("comparison_split")
    if has_num:
        candidates.append("data_reveal")
    if has_time:
        candidates.append("timeline_scroll")
    if has_mech:
        candidates.append("kinetic_diagram")

    pool = candidates + ["kinetic_diagram", "comparison_split", "data_reveal", "timeline_scroll"]
    for c in pool:
        if c != prev_arch:
            return c
    return "kinetic_diagram"


def _extract_shot_elements(text: str, archetype: str, topic: str) -> List[str]:
    """提取画面中的简洁关键短语元素（用于舞台图示节点，零假数字编造）。"""
    parts = [
        _clean_plain_text(p)
        for p in re.split(r"[，,、；;：:。！？!?\n]+", text)
        if _clean_plain_text(p)
    ]
    nums = re.findall(r"\d+(?:\.\d+)?\s*(?:%|％|元|块|倍|万|亿|折|分钟|小时|天|秒|步|年)?", text)
    elems: List[str] = []
    for n in nums[:2]:
        n_clean = n.strip()
        if n_clean and n_clean not in elems:
            elems.append(n_clean)
    for p in parts:
        trimmed = semantic_trim(p, max_chars=7, min_chars=2, tail_chars=_DANGLING_TAIL)
        if trimmed and trimmed not in elems:
            elems.append(trimmed)
        if len(elems) >= 3:
            break
    if not elems:
        elems = [semantic_trim(topic, max_chars=6, fallback="核心主题")]
    if archetype == "comparison_split" and len(elems) < 2:
        elems.append("常见直觉")
        elems.append("真实关键")
    elif archetype in ("kinetic_diagram", "timeline_scroll") and len(elems) < 2:
        elems.append("关键节点")
    return elems[:3]


def _choose_candidate_structures(
    topic: str,
    segments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """生成 3 套差异化候选叙事结构，并根据内容信号择优给出大白话理由。"""
    blob = " ".join(str(s.get("text") or "") for s in segments)
    short_topic = semantic_trim(topic, max_chars=10, fallback="这个主题")

    score_a = 2.0 + sum(1.5 for w in ("其实", "真相", "反常识", "误区", "原来", "为什么", "本质") if w in blob)
    score_b = 1.5 + sum(1.5 for w in ("对比", "日常", "常见", "不是", "而是", "便宜", "划算", "差距", "选择") if w in blob)
    score_c = 1.2 + sum(1.5 for w in ("第一", "第二", "步骤", "演进", "历史", "趋势", "阶段", "流程", "变化", "过程") if w in blob)

    if score_b > score_a and score_b >= score_c:
        best = "B"
    elif score_c > score_a and score_c > score_b:
        best = "C"
    else:
        best = "A"

    return [
        {
            "id": "A",
            "name": "反常识破题 + 层层剥开",
            "hook": f"开场三秒直接点破「{short_topic}」最容易看错的地方，先抓住好奇心",
            "rationale": (
                "最贴合当前内容：先亮出意外结论留住人，中段用直观图示拆透原理，结尾一句收住，节奏干净有力。"
                if best == "A"
                else "开场冲击力强，但当前内容更侧重横向对照或步骤展开，直抛反问反而容易略过铺垫。"
            ),
            "selected": best == "A",
        },
        {
            "id": "B",
            "name": "身边日常切入 + 正反对照",
            "hook": f"从大家最熟悉的日常画面切入，把常见误解和「{short_topic}」的真相并排摆开",
            "rationale": (
                "最贴合当前内容：材料里本身有明显的正反对照与取舍，用左右分屏对照能让人一秒看出门道。"
                if best == "B"
                else "亲切接地气，但对比信息相对温和，用来带起前几秒的悬念张力稍弱于选中方案。"
            ),
            "selected": best == "B",
        },
        {
            "id": "C",
            "name": "脉络推进 + 拐点揭晓",
            "hook": f"沿着「{short_topic}」一步步演变的脉络顺势推进，在转折点停顿一拍亮出关键答案",
            "rationale": (
                "最贴合当前内容：步骤和阶段感非常清晰，沿着时间轴往前推镜头，观众跟着走一遍就能记住。"
                if best == "C"
                else "条理最稳妥，适合长篇科普，在短视频里前段铺垫略慢，不如选中方案抓人。"
            ),
            "selected": best == "C",
        },
    ]


def _allocate_shot_windows(
    segments: List[Dict[str, Any]],
    duration_sec: Optional[float],
) -> Tuple[List[Dict[str, Any]], float]:
    """为段落分配精确起止时间；短片压缩镜数保证每镜时长充足（>= 2.2s 满足阅读门禁）。"""
    segs = [dict(s) for s in segments]

    # 如果调用方明确给定了每段 start/end 且合法，优先尊重
    all_timed = all(
        s.get("start") is not None and s.get("end") is not None and float(s["end"]) > float(s["start"]) + 0.2
        for s in segs
    )
    if all_timed and duration_sec is None:
        total = max(float(segs[-1]["end"]), 4.5)
        out = []
        cursor = 0.0
        for i, s in enumerate(segs):
            st = round(cursor if i == 0 else max(cursor, float(s["start"])), 3)
            en = round(max(st + 1.8, float(s["end"])), 3)
            out.append({**s, "t_start": st, "t_end": en})
            cursor = en
        return out, round(max(total, cursor), 3)

    # 计算合理目标时长
    if duration_sec is not None and float(duration_sec) > 0:
        eff_dur = max(5.4, float(duration_sec))
    else:
        # 按文本阅读量估算（默认 12~32s）
        est = sum(max(2.6, estimate_read_sec(s["text"]) + 0.6) for s in segs)
        eff_dur = round(max(7.5, min(45.0, est)), 2)

    # 短片控制镜数，确保每镜 >= 2.2s（保证 3-5 字主标题 100% 过 --readcheck）
    max_shots = max(3, int(math.floor(eff_dur / 2.25)))
    if len(segs) > max_shots:
        # 均匀合并多余段落而非粗暴丢弃
        merged: List[Dict[str, Any]] = []
        for slot in range(max_shots):
            i0 = int(round(slot * len(segs) / max_shots))
            i1 = int(round((slot + 1) * len(segs) / max_shots))
            chunk = segs[i0:max(i0 + 1, i1)]
            joined = "，".join(c["text"] for c in chunk if c.get("text"))
            merged.append({
                "id": chunk[0].get("id") or f"seg_{slot+1:02d}",
                "text": joined,
                "subline": chunk[0].get("subline") or (chunk[-1]["text"] if len(chunk) > 1 else ""),
                "elements": chunk[0].get("elements"),
                "visual_archetype": chunk[0].get("visual_archetype"),
            })
        segs = merged

    # 按字数权重分配时长，但保证每镜至少 min_shot_dur
    n = len(segs)
    min_shot = min(2.2, eff_dur / max(1, n))
    weights = [max(4.0, float(len(re.sub(r"\s+", "", s["text"])))) for s in segs]
    # 首镜与末镜稍加权重确保定调与落印稳重
    weights[0] *= 1.12
    weights[-1] *= 1.05
    w_sum = sum(weights) or 1.0
    extra_pool = max(0.0, eff_dur - min_shot * n)

    out_timed: List[Dict[str, Any]] = []
    cur = 0.0
    for idx, s in enumerate(segs):
        if idx == n - 1:
            en = round(eff_dur, 3)
        else:
            d_i = min_shot + extra_pool * (weights[idx] / w_sum)
            en = round(cur + d_i, 3)
        out_timed.append({**s, "t_start": round(cur, 3), "t_end": en})
        cur = en
    return out_timed, round(eff_dur, 3)


def render_treatment_markdown(treatment: Dict[str, Any]) -> str:
    """将 00_treatment.json 编译为 100% 大白话、零工程黑话、零第三方落款的《00_导演构想单.md》。"""
    title = _clean_plain_text(treatment.get("title"), fallback="知识讲解短片")
    topic = _clean_plain_text(treatment.get("topic"), fallback=title)
    logline = _clean_plain_text(treatment.get("logline"), fallback=f"用生动画面把「{topic}」讲清楚。")
    comp_id = str(treatment.get("compositor_id") or "ink_wash_paper")
    mat_prof = COMPOSITOR_PROFILES.get(comp_id, COMPOSITOR_PROFILES["ink_wash_paper"])
    mat_desc = _MATERIAL_PLAIN_DESC.get(comp_id, _MATERIAL_PLAIN_DESC["ink_wash_paper"])
    dur = float(treatment.get("duration_sec") or 12.0)
    cadence_fps = int(treatment.get("cadence_fps") or 12)
    cadence_cn = "手工逐格感节奏（每秒十二拍轻柔呼吸，镜头推拉依然顺滑）" if cadence_fps <= 15 else "电影级丝滑流畅节奏"

    lines: List[str] = [
        f"# 《{title}》导演构想单",
        "",
        f"> 一句话看懂这支片子：{logline}",
        "",
        "## 一、画面气质与声音氛围",
        f"- **主题方向**：{topic}",
        f"- **视觉风格**：{mat_prof['label_cn']} —— {mat_desc['visual']}",
        f"- **动态质感**：{cadence_cn}",
        f"- **预计片长**：约 {dur:.1f} 秒（共 {len(treatment.get('shots') or [])} 幕连续镜头，不用幻灯片翻页，全程一镜顺滑推进）",
        f"- **声音搭配**：{mat_desc['ambience']}；配乐采用{mat_desc['music']}；关键动作配有{mat_desc['foley_flavor']}。",
        "",
        "## 二、三种讲法对比，以及为什么选这套",
    ]

    for cand in treatment.get("candidate_structures") or []:
        mark = "【已选用】" if cand.get("selected") else "【备选对比】"
        cname = _clean_plain_text(cand.get("name"), fallback="叙事方案")
        chook = _clean_plain_text(cand.get("hook"), fallback="开篇点题")
        crat = _clean_plain_text(cand.get("rationale"), fallback="节奏匹配当前内容")
        lines.append(f"- **{mark} 方案 {cand.get('id', '')} · {cname}**")
        lines.append(f"  - 怎么开场：{chook}")
        lines.append(f"  - 取舍原因：{crat}")

    acts = treatment.get("three_acts") or {}
    lines.extend([
        "",
        "## 三、三段起承转合",
        f"1. **开场定调（前几秒抓人）**：{_clean_plain_text(acts.get('act1_hook'), fallback='先亮出最意外的画面和核心问题')}",
        f"2. **中段拆解（讲清关键转折）**：{_clean_plain_text(acts.get('act2_turn'), fallback='把底层因果和正反对比摊开讲透')}",
        f"3. **结尾落印（一句带走结论）**：{_clean_plain_text(acts.get('act3_payoff'), fallback='留白收束并印下核心一句话')}",
        "",
        "## 四、每一幕画面怎么动",
    ])

    for idx, sh in enumerate(treatment.get("shots") or [], 1):
        t0 = float(sh.get("t_start", 0.0))
        t1 = float(sh.get("t_end", t0 + 2.5))
        fr_cn = _FRAMING_CN.get(str(sh.get("framing")), "中景铺陈")
        mv_cn = _CAMERA_MOVE_CN.get(str(sh.get("camera_move")), "缓缓推近")
        tr_cn = _TRANSITION_CN.get(str(sh.get("native_transition")), "自然材质过渡")
        ar_cn = _ARCHETYPE_CN.get(str(sh.get("visual_archetype")), "主题图示画面")
        why_cn = _clean_plain_text(sh.get("why"), fallback="自然引导观众看清重点")
        hl_cn = _clean_plain_text(sh.get("headline"), fallback=f"第 {idx} 幕重点")
        sub_cn = _clean_plain_text(sh.get("subline"), fallback="")
        sig_tag = "（本片招牌高潮镜头）" if sh.get("is_signature_shot") else ""
        lines.append(f"### 第 {idx} 幕（{t0:.1f} 秒 – {t1:.1f} 秒）{sig_tag}")
        lines.append(f"- **画面主字**：{hl_cn}" + (f"（辅助说明：{sub_cn}）" if sub_cn and sub_cn != hl_cn else ""))
        lines.append(f"- **构图形式**：{ar_cn} · {fr_cn}")
        lines.append(f"- **镜头怎么走**：{mv_cn} —— {why_cn}")
        lines.append(f"- **如何进入下一幕**：{tr_cn}")
        lines.append("")

    sp = treatment.get("sound_plan") or {}
    silences = sp.get("silence_drops") or []
    jcuts = sp.get("j_cuts") or []
    lines.extend([
        "## 五、声音、留白与提前带入节奏",
        f"- **环境底声**：{_clean_plain_text(sp.get('ambience'), fallback=mat_desc['ambience'])}",
        f"- **轻配乐点缀**：{_clean_plain_text(sp.get('music_motif'), fallback=mat_desc['music'])}",
        f"- **关键动作动静**：共安排 {len(sp.get('foley_cues') or [])} 处轻巧贴合画面的材质声响（落墨、翻纸、推片等，不吵不腻）。",
    ])
    if silences:
        sil_parts = [
            f"{float(s.get('t0', 0.0)):.1f} 秒至 {float(s.get('t1', 0.0)):.1f} 秒（{_clean_plain_text(s.get('reason'), fallback='反转前安静吸气')}）"
            for s in silences
        ]
        lines.append(f"- **刻意留出的安静呼吸**：{'；'.join(sil_parts)} —— 先静半拍，后面重点更有分量。")
    if jcuts:
        lines.append(
            f"- **声音抢先一步过渡**：全片 {len(jcuts)} 处切幕均让下一幕的材质声提前约 0.2 秒轻响，画面衔接像呼吸一样顺滑。"
        )

    sf_times = treatment.get("style_frame_times") or []
    if len(sf_times) >= 3:
        lines.extend([
            "",
            "## 六、成片渲染前先看的三张定调预览图",
            f"1. **开场定调图**（第 {float(sf_times[0]):.1f} 秒）：确认第一眼底色、字体气质与开场情绪。",
            f"2. **招牌高潮图**（第 {float(sf_times[1]):.1f} 秒）：确认整支片子最有记忆点的主视觉画面。",
            f"3. **核心信息收束图**（第 {float(sf_times[2]):.1f} 秒）：确认信息排版清晰度与落印收尾质感。",
        ])

    md = "\n".join(lines).strip() + "\n"
    # 强门禁：保证面向用户构想单 100% 通过大白话与零黑话审计
    validate_plain_cn(md, context="导演构想单")
    extra_hits = find_extra_tech_jargon(md)
    if extra_hits:
        raise ValueError(f"导演构想单检测到工程术语泄漏：{', '.join(extra_hits)}")
    return md


def find_extra_tech_jargon(text: str) -> List[str]:
    """检测面向用户的构想单是否泄漏底层工程黑话或违禁落款。"""
    s = str(text or "")
    hits: List[str] = []
    for label, pat in _EXTRA_TECH_JARGON:
        if pat.search(s):
            hits.append(label)
    for label, pat in _FORBIDDEN_BRAND_PATTERNS:
        if pat.search(s):
            hits.append(label)
    return hits


def build_treatment(
    topic: str,
    script_segments: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
    style_slug: str = "ink-wash",
    duration_sec: Optional[float] = None,
    brief: Optional[Union[Dict[str, Any], str]] = None,
    out_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    构建导演先导构想（8 要素 00_treatment.json + 100% 大白话 00_导演构想单.md）。
    """
    contract = resolve_style_contract(style_slug)
    resolved_slug = str(contract["slug"])
    comp_id = str(contract["builtin_compositor"])
    surface_tone = str(contract["surface_tone"])
    cadence_fps = int(contract["cadence_fps"])
    native_trans = COMPOSITOR_NATIVE_TRANSITION.get(comp_id, "ink_bleed")
    mat_desc = _MATERIAL_PLAIN_DESC.get(comp_id, _MATERIAL_PLAIN_DESC["ink_wash_paper"])

    brief_dict = brief if isinstance(brief, dict) else {}
    topic_clean = _clean_plain_text(topic, fallback="知识原理拆解")
    title_raw = brief_dict.get("title") or topic_clean
    title_clean = _clean_plain_text(title_raw, fallback=topic_clean)
    title_clean = semantic_trim(title_clean, max_chars=18, fallback=topic_clean[:18])

    segments = _normalize_segments(topic_clean, script_segments, brief=brief)
    timed_segs, total_dur = _allocate_shot_windows(segments, duration_sec)
    n_shots = len(timed_segs)

    candidates = _choose_candidate_structures(topic_clean, timed_segs)
    selected_cand = next((c for c in candidates if c.get("selected")), candidates[0])

    # 选择招牌镜头：优先中段高潮（第 2 幕或中位数幕），至少 1 镜
    sig_idx = 1 if n_shots >= 3 else 0
    if n_shots >= 5:
        sig_idx = n_shots // 2

    # 景别与机位动词多样化编排（严禁相邻重复，且确保 3+ 种机位动词）
    framing_cycle = ("wide", "close_up", "medium", "macro", "overhead")
    move_cycle = ("push_in", "pan_right", "snap_focus", "pull_out", "drift_orbit", "glide_up")

    shots: List[Dict[str, Any]] = []
    prev_arch = ""
    for idx, seg in enumerate(timed_segs):
        t0 = float(seg["t_start"])
        t1 = float(seg["t_end"])
        shot_dur = max(0.5, t1 - t0)

        if idx == 0:
            framing = "wide"
            cam_move = "push_in"
        elif idx == sig_idx:
            framing = "close_up"
            cam_move = "snap_focus" if n_shots >= 4 else "pan_right"
        elif idx == n_shots - 1:
            framing = "medium"
            cam_move = "pull_out" if (idx % 2 == 0) else "glide_up"
        else:
            framing = framing_cycle[(idx + 1) % len(framing_cycle)]
            cam_move = move_cycle[(idx + 1) % len(move_cycle)]
            if shots and cam_move == shots[-1]["camera_move"]:
                cam_move = move_cycle[(idx + 2) % len(move_cycle)]

        arch = seg.get("visual_archetype") or _infer_archetype(seg["text"], idx, n_shots, prev_arch)
        if arch == prev_arch and idx not in (0, n_shots - 1):
            arch = next((a for a in ("kinetic_diagram", "comparison_split", "data_reveal", "timeline_scroll") if a != prev_arch), arch)
        prev_arch = arch

        headline = _fit_headline_for_shot(seg["text"], shot_dur, fallback=semantic_trim(title_clean, 4, fallback="核心要点"))
        raw_sub = _clean_plain_text(seg.get("subline") or seg["text"])
        subline = semantic_trim(raw_sub, max_chars=16, fallback=headline)
        if subline == headline and len(raw_sub) > len(headline):
            subline = semantic_trim(raw_sub, max_chars=18, fallback="")
        elements = seg.get("elements") or _extract_shot_elements(seg["text"], arch, topic_clean)

        # hold_range 仅在较长静赏镜头末段短暂保留，短片保持持续微动置 [0.0, 0.0]
        hold_range = [0.0, 0.0]
        if shot_dur >= 4.2 and idx == n_shots - 1:
            hold_range = [round(t1 - 0.8, 3), round(t1 - 0.15, 3)]

        shots.append({
            "shot_id": f"S{idx+1:02d}",
            "t_start": round(t0, 3),
            "t_end": round(t1, 3),
            "framing": framing,
            "camera_move": cam_move,
            "why": _CAMERA_WHY_TEMPLATES.get(cam_move, "用平滑运镜自然引出核心画面"),
            "native_transition": native_trans,
            "visual_archetype": arch,
            "headline": headline,
            "subline": subline,
            "elements": elements,
            "is_signature_shot": idx == sig_idx,
            "hold_range": hold_range,
        })

    # 三幕转折摘要
    act1_txt = shots[0]["subline"] or shots[0]["headline"]
    act2_txt = shots[sig_idx]["subline"] or shots[sig_idx]["headline"]
    act3_txt = shots[-1]["subline"] or shots[-1]["headline"]
    three_acts = {
        "act1_hook": f"开篇即入主题：{act1_txt}",
        "act2_turn": f"中段关键反转：{act2_txt}",
        "act3_payoff": f"结尾一句落印：{act3_txt}",
    }
    logline = f"用「{COMPOSITOR_PROFILES[comp_id]['label_cn']}」连续运镜讲透「{title_clean}」：{selected_cand['hook']}。"

    # 逐秒 Beat Sheet（前 3 秒必有核心事件）
    beat_sheet: List[Dict[str, Any]] = []
    for idx, sh in enumerate(shots):
        t0 = float(sh["t_start"])
        t1 = float(sh["t_end"])
        beat_t = round(t0 + (0.2 if idx == 0 else 0.15), 3)
        beat_sheet.append({
            "t": beat_t,
            "beat": f"{sh['shot_id']} 入画：{sh['headline']}",
            "intensity": 0.92 if sh["is_signature_shot"] else (0.85 if idx == 0 else 0.72),
        })
        mid_t = round(t0 + (t1 - t0) * 0.55, 3)
        if mid_t < t1 - 0.35:
            beat_sheet.append({
                "t": mid_t,
                "beat": f"{sh['shot_id']} 展开：{_ARCHETYPE_CN.get(sh['visual_archetype'], '图示展开')}",
                "intensity": 0.88 if sh["is_signature_shot"] else 0.68,
            })
    beat_sheet.sort(key=lambda b: float(b["t"]))

    # 三层声效计划：foley_cues + silence_drops (>=1) + j_cuts
    foley_cues: List[Dict[str, Any]] = []
    j_cuts: List[Dict[str, Any]] = []
    for idx, sh in enumerate(shots):
        t0 = float(sh["t_start"])
        t1 = float(sh["t_end"])
        if idx == 0:
            foley_cues.append({
                "t": round(min(0.25, t1 * 0.15), 3),
                "type": "impact",
                "desc": "开场落笔定调瞬态声",
            })
            foley_cues.append({
                "t": round(min(t0 + 1.1, t1 - 0.3), 3),
                "type": "reveal",
                "desc": "主标题展开微声",
            })
        else:
            lead = 0.18
            jt = round(max(0.15, t0 - lead), 3)
            j_cuts.append({
                "t": jt,
                "target_shot": sh["shot_id"],
                "lead_sec": lead,
            })
            foley_cues.append({
                "t": round(t0, 3),
                "type": "transition",
                "desc": f"{_TRANSITION_CN.get(native_trans, '材质换幕')}过渡声",
            })
            cue_kind = "seal" if (idx == n_shots - 1 or sh["visual_archetype"] == "seal_payoff") else ("stamp" if sh["is_signature_shot"] else "reveal")
            foley_cues.append({
                "t": round(min(t0 + 0.55, t1 - 0.3), 3),
                "type": cue_kind,
                "desc": "落印收束重音" if cue_kind == "seal" else "重点画面亮相声",
            })

    # 真实静音呼吸停顿（Silence Drops）：放在招牌镜/收束镜切入前的极短停顿吸气
    silence_drops: List[Dict[str, Any]] = []
    sig_shot = shots[sig_idx]
    sig_t0 = float(sig_shot["t_start"])
    drop_len = 0.38 if total_dur < 10.0 else (0.58 if total_dur < 18.0 else 0.78)
    s0 = round(max(0.85, sig_t0 - drop_len - 0.12), 3)
    s1 = round(min(total_dur - 0.5, s0 + drop_len), 3)
    if s1 <= s0 + 0.22:
        s0 = round(total_dur * 0.42, 3)
        s1 = round(min(total_dur - 0.4, s0 + 0.35), 3)
    silence_drops.append({
        "t0": s0,
        "t1": s1,
        "reason": "反转高潮前停顿吸气",
    })
    if total_dur >= 16.0 and n_shots >= 4:
        last_t0 = float(shots[-1]["t_start"])
        s2_0 = round(max(s1 + 1.5, last_t0 - 0.65), 3)
        s2_1 = round(min(total_dur - 0.4, s2_0 + 0.55), 3)
        if s2_1 > s2_0 + 0.25:
            silence_drops.append({
                "t0": s2_0,
                "t1": s2_1,
                "reason": "结尾金句落印前留白定神",
            })

    sound_plan = {
        "ambience": mat_desc["ambience"],
        "foley_cues": foley_cues,
        "music_motif": mat_desc["music"],
        "silence_drops": silence_drops,
        "j_cuts": j_cuts,
    }

    # 3 个 Style Frame 预览时间点（开场定调 / 招牌高潮 / 信息排版与落印）
    def _shot_mid(sh_obj: Dict[str, Any], ratio_pos: float = 0.52) -> float:
        a = float(sh_obj["t_start"])
        b = float(sh_obj["t_end"])
        return round(max(0.18, min(total_dur - 0.18, a + (b - a) * ratio_pos)), 2)

    t_open = _shot_mid(shots[0], 0.48)
    t_sig = _shot_mid(shots[sig_idx], 0.55)
    t_end = _shot_mid(shots[-1], 0.58)
    # 确保严格递增
    if t_sig <= t_open + 0.25:
        t_sig = round(min(total_dur - 0.4, t_open + max(0.6, total_dur * 0.3)), 2)
    if t_end <= t_sig + 0.25:
        t_end = round(min(total_dur - 0.15, t_sig + max(0.6, total_dur * 0.28)), 2)
    style_frame_times = [t_open, t_sig, t_end]

    treatment: Dict[str, Any] = {
        "schema_version": "1.0",
        "title": title_clean,
        "topic": topic_clean,
        "logline": logline,
        "style_slug": resolved_slug,
        "compositor_id": comp_id,
        "surface_tone": surface_tone,
        "cadence_fps": cadence_fps,
        "duration_sec": round(total_dur, 3),
        "candidate_structures": candidates,
        "three_acts": three_acts,
        "shots": shots,
        "beat_sheet": beat_sheet,
        "sound_plan": sound_plan,
        "subtitle_style": {"mode": "native_integrated", "safe_y_max": 1160},
        "style_frame_times": style_frame_times,
    }

    if out_dir is not None:
        od = Path(out_dir).resolve()
        od.mkdir(parents=True, exist_ok=True)
        write_json(od / "00_treatment.json", treatment)
        md_text = render_treatment_markdown(treatment)
        (od / "00_导演构想单.md").write_text(md_text, encoding="utf-8")

    return treatment


def audit_treatment_anti_ppt(
    treatment: Dict[str, Any],
    readcheck_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    6 项反 PPT 硬检门禁：
      1. opening_3s_event: 首 3 秒必有核心视觉/节奏事件；
      2. camera_move_diversity: 机位动词多样性 >= 3 种（短片 < 10s 允许 >= 2 种）；
      3. signature_and_native_transition: 存在招牌镜头且禁纯 fade/globalAlpha 溶切；
      4. silence_drop_breathing: 至少 1 处真实静音呼吸停顿（silence_drops）；
      5. zero_brand_pollution: 零违禁品牌/模型落款污染；
      6. readcheck_gate: 若提供 readcheck_report，必须 passed == True 且 0 项失败。
    """
    checks: List[Dict[str, Any]] = []
    issues: List[str] = []

    dur = float(treatment.get("duration_sec") or 0.0)
    shots = list(treatment.get("shots") or [])
    beats = list(treatment.get("beat_sheet") or [])
    sound_plan = treatment.get("sound_plan") if isinstance(treatment.get("sound_plan"), dict) else {}
    foleys = list(sound_plan.get("foley_cues") or [])

    # 1) 前 3 秒有视觉事件
    early_shot = any(
        float(sh.get("t_start", 99.0)) <= 0.8
        and bool(str(sh.get("headline") or "").strip())
        and str(sh.get("visual_archetype") or "") in VALID_VISUAL_ARCHETYPES
        for sh in shots
    )
    early_beat = any(0.0 <= float(b.get("t", 99.0)) <= 3.0 for b in beats) or any(
        0.0 <= float(f.get("t", 99.0)) <= 3.0 for f in foleys
    )
    c1_ok = bool(early_shot and early_beat)
    checks.append({
        "id": "opening_3s_event",
        "passed": c1_ok,
        "detail": "前 3 秒具备开篇核心视觉画面与节奏事件" if c1_ok else "缺少前 3 秒核心视觉事件或开场节奏落点",
    })
    if not c1_ok:
        issues.append("首 3 秒缺少明确视觉核心事件（违反前 3 秒抓人铁律）")

    # 2) 机位动词多样性
    req_moves = 2 if dur < 10.0 else 3
    moves = [str(sh.get("camera_move") or "").strip() for sh in shots if str(sh.get("camera_move") or "").strip()]
    distinct_moves = sorted(set(moves))
    c2_ok = len(distinct_moves) >= req_moves
    checks.append({
        "id": "camera_move_diversity",
        "passed": c2_ok,
        "required": req_moves,
        "measured": len(distinct_moves),
        "moves": distinct_moves,
        "detail": f"机位动词 {len(distinct_moves)} 种（要求 >= {req_moves}）",
    })
    if not c2_ok:
        issues.append(f"机位运动过于单调：仅 {len(distinct_moves)} 种（{distinct_moves}），要求至少 {req_moves} 种")

    # 3) 招牌镜头 + 禁 fade/globalAlpha 硬切
    has_sig = any(bool(sh.get("is_signature_shot")) for sh in shots)
    bad_trans: List[str] = []
    for sh in shots:
        tr = str(sh.get("native_transition") or "").strip().lower()
        if (tr in FORBIDDEN_TRANSITIONS) or ("fade" in tr) or ("alpha" in tr) or (tr not in VALID_NATIVE_TRANSITIONS):
            bad_trans.append(f"{sh.get('shot_id', '?')}:{tr or 'empty'}")
    c3_ok = bool(has_sig and not bad_trans and len(shots) > 0)
    checks.append({
        "id": "signature_and_native_transition",
        "passed": c3_ok,
        "has_signature_shot": has_sig,
        "invalid_transitions": bad_trans,
        "detail": "含招牌高潮镜头且全片采用媒介原生转场" if c3_ok else f"招牌镜头={has_sig}，非法/溶切转场={bad_trans}",
    })
    if not has_sig:
        issues.append("缺少招牌高潮镜头（is_signature_shot=True）")
    if bad_trans:
        issues.append(f"检测到禁止的淡入淡出或非法转场：{', '.join(bad_trans)}")

    # 4) 真实静音呼吸停顿
    silences = list(sound_plan.get("silence_drops") or [])
    valid_silences = [
        s for s in silences
        if isinstance(s, dict) and (float(s.get("t1", 0.0)) - float(s.get("t0", 0.0))) >= 0.18
    ]
    c4_ok = len(valid_silences) >= 1
    checks.append({
        "id": "silence_drop_breathing",
        "passed": c4_ok,
        "count": len(valid_silences),
        "detail": f"含 {len(valid_silences)} 处静音呼吸留白" if c4_ok else "缺少 silence_drops 静音留白（声音满铺无呼吸）",
    })
    if not c4_ok:
        issues.append("缺少真实静音呼吸区间（sound_plan.silence_drops 至少 1 处）")

    # 5) 零品牌/模型落款污染
    blob = json.dumps(treatment, ensure_ascii=False)
    brand_hits: List[str] = []
    for lbl, pat in _FORBIDDEN_BRAND_PATTERNS:
        if pat.search(blob):
            brand_hits.append(lbl)
    c5_ok = len(brand_hits) == 0
    checks.append({
        "id": "zero_brand_pollution",
        "passed": c5_ok,
        "hits": brand_hits,
        "detail": "零第三方品牌/模型落款污染" if c5_ok else f"检测到违禁落款：{brand_hits}",
    })
    if not c5_ok:
        issues.append(f"检测到违禁第三方品牌或模型落款：{', '.join(brand_hits)}")

    # 6) 可选 readcheck 门禁
    if readcheck_report is not None:
        rc_failures = list(readcheck_report.get("failures") or [])
        c6_ok = bool(readcheck_report.get("passed") is True and len(rc_failures) == 0)
        checks.append({
            "id": "readcheck_gate",
            "passed": c6_ok,
            "status": str(readcheck_report.get("status") or ("PASS" if c6_ok else "FAIL")),
            "failed_count": len(rc_failures),
            "detail": "阅读时长与画面边界全通过" if c6_ok else f"阅读门禁未通过（{len(rc_failures)} 处超时或出界）",
        })
        if not c6_ok:
            issues.append(f"阅读时长门禁未通过（status={readcheck_report.get('status')}, failures={len(rc_failures)}）")
    else:
        c6_ok = True
        checks.append({
            "id": "readcheck_gate",
            "passed": True,
            "status": "SKIPPED_NOT_PROVIDED",
            "detail": "未传入 readcheck_report（渲染后将联动实测校验）",
        })

    passed = all(c["passed"] for c in checks)
    return {
        "passed": passed,
        "checks": checks,
        "issues": issues,
    }


def _resolve_stage_serve_root(project_dir: Path, page: str) -> Tuple[Path, str, Path]:
    """
    智能解析 HTTP 静态服务根目录与相对 page 路径，确保 `../opuscar_runtime/`
    在 capture_html_video.mjs 沙箱静服下 100% 命中零 404。
    返回: (serve_root, rel_page_posix, html_abs_path)
    """
    proj = Path(project_dir).resolve()
    rel = str(page or "opuscar_stage.html").lstrip("/")

    direct = proj / rel
    if direct.is_file():
        # 若 HTML 直接位于某子目录（如 stage/ 或 canvas_runtime/），且兄弟目录有 opuscar_runtime/
        if "/" not in rel and (proj.parent / "opuscar_runtime").is_dir():
            return proj.parent, f"{proj.name}/{rel}", direct
        return proj, rel, direct

    stage_cand = proj / "stage" / rel
    if stage_cand.is_file():
        return proj, f"stage/{rel}", stage_cand

    canvas_cand = proj / "canvas_runtime" / rel
    if canvas_cand.is_file():
        return proj, f"canvas_runtime/{rel}", canvas_cand

    raise FileNotFoundError(f"未在 {proj} 下找到舞台页面 {page!r}")


def _load_pil_font(size: int, bold: bool = True):
    from PIL import ImageFont

    preferred = (
        ["AlimamaShuHeiTi-Bold.otf", "SourceHanSerifCN-Heavy.otf", "SourceHanSerifCN-Bold.otf"]
        if bold
        else ["SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"]
    )
    font_path = find_commercial_font(preferred, verified_only=True)
    if font_path and Path(font_path).is_file():
        try:
            return ImageFont.truetype(font_path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def render_style_frames(
    project_dir: Union[str, Path],
    treatment: Dict[str, Any],
    out_png: Union[str, Path],
    page: str = "opuscar_stage.html",
    size: str = "1080x1920",
) -> Dict[str, Any]:
    """
    3 张实码 Style Frame 预审：
    直接调用真实 Headless Chrome（复用 capture_html_video.mjs）在 treatment.style_frame_times
    3 个时间点渲染真实 WebGL2 帧，并用 PIL 拼成高清 3×1 横排带中文大白话标注的预览图。
    """
    from PIL import Image, ImageDraw

    node = find_bin("node") or "node"
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 提取 Style Frame 预览帧。")
    if not CAPTURE_MJS.is_file():
        raise FileNotFoundError(f"缺少渲染桥脚本: {CAPTURE_MJS}")

    serve_root, rel_page, html_abs = _resolve_stage_serve_root(Path(project_dir), page)
    out_p = Path(out_png).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    dur = max(1.0, float(treatment.get("duration_sec") or 8.0))
    raw_times = list(treatment.get("style_frame_times") or [])
    if len(raw_times) < 3:
        raw_times = [round(dur * 0.16, 2), round(dur * 0.50, 2), round(dur * 0.84, 2)]
    frame_times = [round(max(0.1, min(dur - 0.1, float(t))), 3) for t in raw_times[:3]]

    parts_sz = str(size).lower().split("x")
    vw, vh = int(parts_sz[0]), int(parts_sz[1])
    ratio_str = "16x9" if vw > vh else ("1x1" if vw == vh else "9x16")
    comp_id = str(treatment.get("compositor_id") or "ink_wash_paper")

    # 确保同目录下有最新 00_treatment.json 供舞台读取
    spec_name = "00_treatment.json"
    spec_in_stage = html_abs.parent / spec_name
    spec_created_temp = False
    if not spec_in_stage.is_file():
        write_json(spec_in_stage, treatment)
        spec_created_temp = True

    query_str = f"spec={spec_name}&style={comp_id}&ratio={ratio_str}&subs=1"

    try:
        with tempfile.TemporaryDirectory(prefix="svs_styleframes_") as td:
            td_p = Path(td)
            batch_tasks: List[Dict[str, Any]] = []
            mp4_paths: List[Path] = []
            for idx, ft in enumerate(frame_times):
                mp4_i = td_p / f"sf_{idx+1:02d}.mp4"
                mp4_paths.append(mp4_i)
                batch_tasks.append({
                    "projectDir": str(serve_root),
                    "page": rel_page,
                    "fps": 30,
                    "size": f"{vw}x{vh}",
                    "dur": dur,
                    "from": ft,
                    "frames": 1,
                    "query": query_str,
                    "out": str(mp4_i),
                    "workers": 1,
                })

            batch_json = td_p / "style_frames_batch.json"
            write_json(batch_json, {"tasks": batch_tasks})

            res = subprocess.run(
                [node, str(CAPTURE_MJS), "--batch-json", str(batch_json)],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"Style Frame 真实 WebGL2 渲染失败 (exit={res.returncode}):\n"
                    f"STDOUT: {res.stdout[-500:]}\nSTDERR: {res.stderr[-500:]}"
                )

            frame_imgs: List[Image.Image] = []
            for idx, mp4_i in enumerate(mp4_paths):
                png_i = td_p / f"sf_{idx+1:02d}.png"
                subprocess.run(
                    [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(mp4_i), "-frames:v", "1", str(png_i),
                    ],
                    check=True,
                )
                with Image.open(png_i) as im:
                    frame_imgs.append(im.convert("RGB"))

        # 拼成高清 3×1 横排带中文大白话标注的预审看板
        is_portrait = vh >= vw
        tile_w = 540 if is_portrait else 640
        tile_h = int(round(tile_w * vh / max(1, vw)))
        pad_x = 36
        gap_x = 28
        header_h = 112
        footer_h = 118
        canvas_w = pad_x * 2 + tile_w * 3 + gap_x * 2
        canvas_h = header_h + tile_h + footer_h

        surface_tone = str(treatment.get("surface_tone") or "paper")
        if surface_tone == "dark":
            bg_col = (14, 18, 28)
            card_border = (56, 76, 108)
            title_col = (240, 246, 255)
            sub_col = (158, 178, 206)
            badge_bg = (34, 52, 82)
            badge_fg = (255, 200, 108)
        else:
            bg_col = (245, 241, 232)
            card_border = (196, 186, 170)
            title_col = (28, 25, 22)
            sub_col = (94, 86, 76)
            badge_bg = (40, 36, 32)
            badge_fg = (246, 240, 228)

        board = Image.new("RGB", (canvas_w, canvas_h), bg_col)
        draw = ImageDraw.Draw(board)

        f_title = _load_pil_font(34, bold=True)
        f_meta = _load_pil_font(20, bold=False)
        f_badge = _load_pil_font(22, bold=True)
        f_cap = _load_pil_font(22, bold=True)
        f_sub = _load_pil_font(18, bold=False)

        mat_label = COMPOSITOR_PROFILES.get(comp_id, {}).get("label_cn", "物理材质")
        clean_title = _clean_plain_text(treatment.get("title"), fallback="知识讲解短片")
        draw.text((pad_x, 22), f"《{clean_title}》三帧定调预审", fill=title_col, font=f_title)
        draw.text(
            (pad_x, 68),
            f"画风质感：{mat_label}   ·   预计时长：{dur:.1f} 秒   ·   全片实码渲染直出",
            fill=sub_col,
            font=f_meta,
        )

        role_labels = ("① 开场定调", "② 招牌高潮", "③ 核心收束")
        shots = list(treatment.get("shots") or [])

        def _shot_at(ts: float) -> Dict[str, Any]:
            for s in shots:
                if float(s.get("t_start", 0.0)) - 1e-3 <= ts <= float(s.get("t_end", 0.0)) + 1e-3:
                    return s
            return shots[0] if shots else {}

        for idx, (im_f, ft) in enumerate(zip(frame_imgs, frame_times)):
            x0 = pad_x + idx * (tile_w + gap_x)
            y0 = header_h
            resized = im_f.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
            # 细微阴影边框
            draw.rectangle([x0 - 2, y0 - 2, x0 + tile_w + 2, y0 + tile_h + 2], outline=card_border, width=2)
            board.paste(resized, (x0, y0))

            sh = _shot_at(ft)
            mv_cn = _CAMERA_MOVE_CN.get(str(sh.get("camera_move") or ""), "平滑运镜")
            hl_cn = _clean_plain_text(sh.get("headline"), fallback=role_labels[idx])
            tr_cn = _TRANSITION_CN.get(str(sh.get("native_transition") or ""), "自然过渡")

            # 左上角小阶段标签
            tag_txt = f" {role_labels[idx]} · {ft:.1f}s "
            tb = draw.textbbox((0, 0), tag_txt, font=f_badge)
            tw_b = (tb[2] - tb[0]) + 18
            th_b = (tb[3] - tb[1]) + 14
            draw.rectangle([x0 + 12, y0 + 12, x0 + 12 + tw_b, y0 + 12 + th_b], fill=badge_bg)
            draw.text((x0 + 21, y0 + 17), tag_txt, fill=badge_fg, font=f_badge)

            # 图下中文大白话说明
            cap_y = y0 + tile_h + 18
            draw.text((x0 + 4, cap_y), f"{role_labels[idx]}：{hl_cn}", fill=title_col, font=f_cap)
            draw.text((x0 + 4, cap_y + 38), f"运镜：{mv_cn}  |  换幕：{tr_cn}", fill=sub_col, font=f_sub)

        board.save(out_p, format="PNG")
    finally:
        if spec_created_temp and spec_in_stage.is_file():
            spec_in_stage.unlink(missing_ok=True)

    return {
        "ok": True,
        "out_png": str(out_p),
        "frame_times": frame_times,
        "width": canvas_w,
        "height": canvas_h,
        "compositor_id": comp_id,
    }


def _load_segments_arg(segments_json: Optional[str], script_text: Optional[str]) -> Optional[List[Any]]:
    if segments_json:
        p = Path(segments_json)
        raw = read_json(p)
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            return list(raw.get("segments") or raw.get("lines") or [])
    if script_text:
        return [ln.strip() for ln in re.split(r"[\n。！？!?]+", script_text) if ln.strip()]
    return None


def build_argument_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="导演方法论先导规划器、反 PPT 硬检与 3 帧实码预览")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="生成 8 要素 00_treatment.json 与大白话 00_导演构想单.md")
    p_build.add_argument("--topic", required=True, help="视频核心主题")
    p_build.add_argument("--segments-json", default=None, help="脚本分句 JSON 文件路径")
    p_build.add_argument("--script-text", default=None, help="直接传入纯文本脚本")
    p_build.add_argument("--style", default="ink-wash", help="风格 slug 或内置材质 ID（默认 ink-wash）")
    p_build.add_argument("--duration", type=float, default=None, help="目标片长（秒）")
    p_build.add_argument("--brief-json", default=None, help="可选创意简报 JSON 文件路径")
    p_build.add_argument("--out-dir", required=True, help="输出目录（落盘 00_treatment.json 与 00_导演构想单.md）")

    p_audit = sub.add_parser("audit", help="对 00_treatment.json 执行 6 项反 PPT 硬检")
    p_audit.add_argument("--treatment", required=True, help="00_treatment.json 路径")
    p_audit.add_argument("--readcheck-json", default=None, help="可选 readcheck.json 报告路径")
    p_audit.add_argument("--out-json", default=None, help="可选输出审计 JSON 路径")

    p_sf = sub.add_parser("style-frames", help="用真实 WebGL2 渲染 3 帧定调预览拼图 00_style_frames_3up.png")
    p_sf.add_argument("--project-dir", required=True, help="动画舞台工程目录")
    p_sf.add_argument("--treatment", required=True, help="00_treatment.json 路径")
    p_sf.add_argument("--out-png", required=True, help="输出 3×1 拼图 PNG 路径")
    p_sf.add_argument("--page", default="opuscar_stage.html", help="舞台 HTML 文件名")
    p_sf.add_argument("--size", default="1080x1920", help="渲染画幅尺寸，如 1080x1920 或 1920x1080")

    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    if args.cmd == "build":
        segs = _load_segments_arg(args.segments_json, args.script_text)
        brief = read_json(Path(args.brief_json)) if args.brief_json else None
        res = build_treatment(
            topic=args.topic,
            script_segments=segs,
            style_slug=args.style,
            duration_sec=args.duration,
            brief=brief,
            out_dir=Path(args.out_dir),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "audit":
        tr = read_json(Path(args.treatment))
        rc = read_json(Path(args.readcheck_json)) if args.readcheck_json else None
        res = audit_treatment_anti_ppt(tr, readcheck_report=rc)
        if args.out_json:
            write_json(Path(args.out_json), res)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 1

    if args.cmd == "style-frames":
        tr = read_json(Path(args.treatment))
        res = render_style_frames(
            project_dir=Path(args.project_dir),
            treatment=tr,
            out_png=Path(args.out_png),
            page=args.page,
            size=args.size,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
