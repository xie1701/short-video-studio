#!/usr/bin/env python3
"""
[创作目标沟通单与账号常驻偏好模块 (00_creative_brief.json / 00_创作沟通单.md)]
面向零基础创作者的 6 锚点前置对齐工具：
1. goal              : 核心目的（store_leads / creator_growth / direct_sales / trust_edu）
2. audience          : 一句话受众画像
3. tone              : 语气与 2×2 审美象限（casual_chat / sharp_insight / warm_story / high_energy）
4. duration_and_face : 目标时长档（15-30s / 35-60s / 60-90s）与露脸方式（aroll_primary / mixed_broll / faceless）
5. platform_and_ref  : 主发平台（douyin / shipinhao / xiaohongshu / bilibili）+ 可选对标感觉说明
6. taboos            : 绝对雷区列表 -> 自动派生结构化约束 derived_constraints 供下游风格/剪辑/包装消费

支持账号级常驻偏好沉淀（account_creative_prefs.json），跨项目自动回填，免重复盘问。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import read_json, write_json

BRIEF_JSON_FILENAME = "00_creative_brief.json"
BRIEF_MD_FILENAME = "00_创作沟通单.md"
ACCOUNT_PREFS_FILENAME = "account_creative_prefs.json"

GOALS: Tuple[str, ...] = ("store_leads", "creator_growth", "direct_sales", "trust_edu")
TONES: Tuple[str, ...] = ("casual_chat", "sharp_insight", "warm_story", "high_energy")
DURATION_BANDS: Tuple[str, ...] = ("15-30s", "35-60s", "60-90s")
FACE_MODES: Tuple[str, ...] = ("aroll_primary", "mixed_broll", "faceless")
PLATFORMS: Tuple[str, ...] = ("douyin", "shipinhao", "xiaohongshu", "bilibili")

GOAL_LABELS_CN: Dict[str, str] = {
    "store_leads": "同城引流到店 / 吸引问询",
    "creator_growth": "个人涨粉与内容留存",
    "direct_sales": "卖货带单 / 促成交",
    "trust_edu": "科普干货 / 建立信任",
}

TONE_LABELS_CN: Dict[str, str] = {
    "casual_chat": "接地气聊天（像熟人面对面唠家常）",
    "sharp_insight": "干货犀利拆解（直奔重点、逻辑透彻）",
    "warm_story": "温柔慢叙事（娓娓道来、注重真实情绪）",
    "high_energy": "高能快节奏（信息密集、爽脆利落）",
}

TONE_QUADRANTS_CN: Dict[str, str] = {
    "casual_chat": "亲切平实 × 自然舒缓",
    "sharp_insight": "犀利干练 × 强重点",
    "warm_story": "温润细腻 × 舒缓耐看",
    "high_energy": "明快热烈 × 强节奏",
}

DURATION_BAND_LABELS_CN: Dict[str, str] = {
    "15-30s": "15～30 秒（短平快直击重点）",
    "35-60s": "35～60 秒（讲透一件事的标准长度）",
    "60-90s": "60～90 秒（深度拆解或完整故事）",
}

DURATION_BAND_MAX_SEC: Dict[str, int] = {
    "15-30s": 30,
    "35-60s": 60,
    "60-90s": 90,
}

FACE_MODE_LABELS_CN: Dict[str, str] = {
    "aroll_primary": "真人出镜为主（穿插少量实拍特写）",
    "mixed_broll": "真人出镜 + 实拍特写穿插搭配",
    "faceless": "全程不露脸（纯实拍特写或动态图解）",
}

PLATFORM_LABELS_CN: Dict[str, str] = {
    "douyin": "抖音",
    "shipinhao": "微信视频号",
    "xiaohongshu": "小红书",
    "bilibili": "B站",
}

_NO_FLOWER_PATTERNS: Tuple[str, ...] = (
    "不要花字",
    "别加花字",
    "不加花字",
    "别用花字",
    "禁用花字",
    "禁花字",
    "无花字",
    "去掉花字",
    "别放花字",
    "不要弹花字",
    "不要大字",
    "别加醒目大字",
    "不要贴纸",
)

_CALM_PACING_PATTERNS: Tuple[str, ...] = (
    "别快切",
    "不要快切",
    "不快切",
    "禁止快切",
    "不要乱切",
    "别乱切",
    "别闪来闪去",
    "不要乱闪",
    "慢一点",
    "稳一点",
    "舒缓一点",
    "别太快",
    "节奏放慢",
    "不要太急",
)

_BROLL_BOOST_PATTERNS: Tuple[str, ...] = (
    "不露脸",
    "不想露脸",
    "少露脸",
    "别总拍脸",
    "少拍脸",
    "多拍实物",
    "多给特写",
    "多放特写",
    "多切空镜",
    "多看细节",
    "以实物为主",
    "多展示产品",
)

_NO_SFX_PATTERNS: Tuple[str, ...] = (
    "不要音效",
    "别加音效",
    "不加音效",
    "去掉音效",
    "关掉音效",
    "关闭音效",
    "禁用音效",
    "禁止音效",
    "无音效",
    "零音效",
    "清净无音效",
    "禁音效",
    "不要提示音",
    "别加提示音",
    "不加提示音",
    "去掉提示音",
    "无提示音",
    "不要叮咚",
    "别配音效",
)

_MAX_DURATION_RE = re.compile(
    r"(?:不超过|别超过|别超|不要超过|最多|控制在|限制在|以内不超|小于|短于)\s*(\d{1,3})\s*(?:秒|s|S)"
    r"|(\d{1,3})\s*(?:秒|s|S)\s*(?:以内|之内|以下|封顶)"
)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _validate_plain_cn_safe(text: str, context: str = "00_创作沟通单.md") -> None:
    """强校验面向用户的沟通单不含内部黑话；延迟导入 plan_account_calendar 避免循环依赖。"""
    from plan_account_calendar import validate_plain_cn

    validate_plain_cn(text, context=context)


def normalize_taboos(raw_taboos: Any) -> List[str]:
    """将字符串或列表形式的雷区清洗为去重后的自然中文短语列表。"""
    if not raw_taboos:
        return []
    tokens: List[str] = []
    if isinstance(raw_taboos, str):
        parts = re.split(r"[、,，;；\n|/]+", raw_taboos)
        tokens.extend(parts)
    elif isinstance(raw_taboos, Iterable):
        for item in raw_taboos:
            if item is None:
                continue
            parts = re.split(r"[、,，;；\n|/]+", str(item))
            tokens.extend(parts)
    out: List[str] = []
    seen = set()
    for t in tokens:
        clean = re.sub(r"\s+", " ", str(t or "")).strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def infer_track_from_goal(goal: str, explicit_track: Optional[str] = None) -> str:
    if explicit_track in ("store", "creator"):
        return str(explicit_track)
    if goal in ("store_leads", "direct_sales"):
        return "store"
    return "creator"


def derive_constraints(
    *,
    tone: str = "casual_chat",
    target_duration_band: str = "35-60s",
    face_mode: str = "mixed_broll",
    taboos: Optional[List[str]] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """从 6 锚点与自然语言雷区自动派生结构化制作约束，供 apply_style_spectrum / step4 / step6 消费。"""
    taboo_list = normalize_taboos(taboos)
    joined = " ".join(taboo_list)
    ovr = overrides if isinstance(overrides, dict) else {}

    no_flower_text = (
        bool(ovr["no_flower_text"])
        if isinstance(ovr.get("no_flower_text"), bool)
        else any(pat in joined for pat in _NO_FLOWER_PATTERNS)
    )
    no_sfx = (
        bool(ovr["no_sfx"])
        if isinstance(ovr.get("no_sfx"), bool)
        else any(pat in joined for pat in _NO_SFX_PATTERNS)
    )
    calm_pacing = (
        bool(ovr["calm_pacing"])
        if isinstance(ovr.get("calm_pacing"), bool)
        else ((tone == "warm_story") or any(pat in joined for pat in _CALM_PACING_PATTERNS))
    )

    band_max = int(DURATION_BAND_MAX_SEC.get(target_duration_band, 60))
    explicit_caps: List[int] = []
    for item in taboo_list:
        for m in _MAX_DURATION_RE.finditer(item):
            num_s = m.group(1) or m.group(2)
            if num_s:
                val = int(num_s)
                if 5 <= val <= 300:
                    explicit_caps.append(val)
    max_duration_sec = min([band_max, *explicit_caps]) if explicit_caps else band_max

    prefer_broll_boost = (
        bool(ovr["prefer_broll_boost"])
        if isinstance(ovr.get("prefer_broll_boost"), bool)
        else ((face_mode == "faceless") or any(pat in joined for pat in _BROLL_BOOST_PATTERNS))
    )

    return {
        "no_flower_text": bool(no_flower_text),
        "no_sfx": bool(no_sfx),
        "calm_pacing": bool(calm_pacing),
        "max_duration_sec": int(max_duration_sec),
        "prefer_broll_boost": bool(prefer_broll_boost),
    }


def _coerce_enum(value: Any, allowed: Tuple[str, ...], default: str, field_name: str, strict: bool = False) -> str:
    clean = str(value or "").strip().lower()
    if not clean:
        return default
    if clean in allowed:
        return clean
    if strict:
        raise ValueError(f"{field_name} 必须为 {allowed} 之一，收到：{value!r}")
    return default


def normalize_creative_brief(
    raw: Optional[Dict[str, Any]] = None,
    *,
    strict: bool = False,
) -> Dict[str, Any]:
    """规范化 6 锚点创作沟通单数据结构并自动重算 derived_constraints。"""
    src = dict(raw or {})

    goal = _coerce_enum(src.get("goal"), GOALS, "store_leads", "goal", strict=strict)
    audience = re.sub(r"\s+", " ", str(src.get("audience") or "")).strip()
    if not audience:
        audience = (
            "周边 3–5 公里图省心、怕踩坑的同城顾客"
            if goal in ("store_leads", "direct_sales")
            else "喜欢看真实对比、想少走弯路的同频观众"
        )
    tone = _coerce_enum(src.get("tone"), TONES, "casual_chat", "tone", strict=strict)

    df_raw = src.get("duration_and_face") if isinstance(src.get("duration_and_face"), dict) else {}
    target_duration_band = _coerce_enum(
        df_raw.get("target_duration_band") or src.get("target_duration_band"),
        DURATION_BANDS,
        "35-60s",
        "target_duration_band",
        strict=strict,
    )
    face_mode = _coerce_enum(
        df_raw.get("face_mode") or src.get("face_mode"),
        FACE_MODES,
        "mixed_broll",
        "face_mode",
        strict=strict,
    )

    pr_raw = src.get("platform_and_ref") if isinstance(src.get("platform_and_ref"), dict) else {}
    platform = _coerce_enum(
        pr_raw.get("platform") or src.get("platform"),
        PLATFORMS,
        "douyin",
        "platform",
        strict=strict,
    )
    reference_vibe = re.sub(
        r"\s+",
        " ",
        str(pr_raw.get("reference_vibe") or src.get("reference_vibe") or ""),
    ).strip()

    taboos = normalize_taboos(src.get("taboos"))
    raw_dc = src.get("derived_constraints") if isinstance(src.get("derived_constraints"), dict) else None
    derived = derive_constraints(
        tone=tone,
        target_duration_band=target_duration_band,
        face_mode=face_mode,
        taboos=taboos,
        overrides=raw_dc,
    )

    explicit_track = str(src.get("track") or "").strip().lower()
    track = infer_track_from_goal(goal, explicit_track if explicit_track in ("store", "creator") else None)
    topic = re.sub(r"\s+", " ", str(src.get("topic") or "")).strip()
    offer = re.sub(r"\s+", " ", str(src.get("offer") or "")).strip()
    industry = str(src.get("industry") or "general").strip() or "general"

    return {
        "version": 1,
        "step": "00_creative_brief",
        "updated_at": str(src.get("updated_at") or _now_iso()),
        "track": track,
        "industry": industry,
        "topic": topic,
        "offer": offer,
        "goal": goal,
        "audience": audience,
        "tone": tone,
        "duration_and_face": {
            "target_duration_band": target_duration_band,
            "face_mode": face_mode,
        },
        "platform_and_ref": {
            "platform": platform,
            "reference_vibe": reference_vibe,
        },
        "taboos": taboos,
        "derived_constraints": derived,
        "account_prefs_applied": bool(src.get("account_prefs_applied", False)),
    }


def render_creative_brief_md(brief: Dict[str, Any]) -> str:
    """将 6 锚点创作沟通单渲染为 100% 大白话人读版 Markdown，严格通过 validate_plain_cn 校验。"""
    b = normalize_creative_brief(brief, strict=False)
    df = b["duration_and_face"]
    pr = b["platform_and_ref"]
    dc = b["derived_constraints"]

    goal_cn = GOAL_LABELS_CN[b["goal"]]
    tone_cn = TONE_LABELS_CN[b["tone"]]
    quad_cn = TONE_QUADRANTS_CN[b["tone"]]
    dur_cn = DURATION_BAND_LABELS_CN[df["target_duration_band"]]
    face_cn = FACE_MODE_LABELS_CN[df["face_mode"]]
    plat_cn = PLATFORM_LABELS_CN[pr["platform"]]
    ref_vibe = pr["reference_vibe"] or "未指定特定参考感觉，按上面语气自然呈现"
    taboos_cn = "、".join(b["taboos"]) if b["taboos"] else "暂无特别避讳（按自然清爽原则制作）"

    constraint_notes: List[str] = []
    if dc["no_flower_text"]:
        constraint_notes.append("画面不叠花字和多余弹字，保持干净克制")
    if dc.get("no_sfx"):
        constraint_notes.append("全程不加提示音和转场小音效，只保留干净人声与背景音乐")
    if dc["calm_pacing"]:
        constraint_notes.append("镜头停留更稳、不乱快切，让观众舒服看完")
    constraint_notes.append(f"成片总时长建议控制在 {dc['max_duration_sec']} 秒以内")
    if dc["prefer_broll_boost"]:
        constraint_notes.append("提高实物特写与空镜画面比例，减少单调怼脸")

    lines = [
        "# 创作目标沟通单（开剪前先对齐这 6 件事）",
        "",
        "> 这份沟通单用来确保咱们对片子的目标、语气和雷区完全同频，后续选题、挑画面、配字都会照这个来。",
        "",
        "## 一、 6 项核心预期",
        f"1. **这条视频最想达成的目的**：{goal_cn}",
        f"2. **主要拍给谁看**：{b['audience']}",
        f"3. **说话语气与画面调性**：{tone_cn}（整体感觉：{quad_cn}）",
        f"4. **期望时长与出镜方式**：{dur_cn}；{face_cn}",
        f"5. **主要发布平台与想要的感觉**：{plat_cn}；参考感觉：{ref_vibe}",
        f"6. **绝对不能踩的雷区**：{taboos_cn}",
        "",
    ]
    if b.get("topic") or b.get("offer"):
        lines.append("## 二、 本次聚焦话题与主打内容")
        if b.get("topic"):
            lines.append(f"- **本集想聊的事**：{b['topic']}")
        if b.get("offer"):
            lines.append(f"- **主打产品或核心分享**：{b['offer']}")
        lines.append("")
        next_sec = "三"
    else:
        next_sec = "二"

    lines.extend([
        f"## {next_sec}、 已自动记入制作红线（执行时自动避开）",
        *[f"- {note}" for note in constraint_notes],
        "",
        "> 如果上面任何一项和你想的不一样，随时直接说想改哪一条，改顺了再往下走。",
        "",
    ])
    md_text = "\n".join(lines)
    _validate_plain_cn_safe(md_text, context=BRIEF_MD_FILENAME)
    return md_text


def save_creative_brief(
    pipeline_dir: Path,
    brief: Dict[str, Any],
    *,
    account_dir: Optional[Path] = None,
    sync_account_prefs: bool = False,
    strict: bool = False,
) -> Dict[str, Any]:
    """落盘 00_creative_brief.json 与大白话版 00_创作沟通单.md（可选同步写入账号常驻偏好）。"""
    pdir = Path(pipeline_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    norm = normalize_creative_brief(brief, strict=strict)
    norm["updated_at"] = _now_iso()

    md_text = render_creative_brief_md(norm)
    json_path = pdir / BRIEF_JSON_FILENAME
    md_path = pdir / BRIEF_MD_FILENAME
    write_json(json_path, norm)
    md_path.write_text(md_text, encoding="utf-8")

    prefs_path: Optional[Path] = None
    if sync_account_prefs and account_dir is not None:
        prefs_path = save_account_prefs(Path(account_dir), norm)

    return {
        "brief": norm,
        "brief_json": str(json_path),
        "brief_md": str(md_path),
        "account_prefs_json": str(prefs_path) if prefs_path else None,
    }


def load_creative_brief(pipeline_dir: Path) -> Optional[Dict[str, Any]]:
    """安全读取项目目录下的 00_creative_brief.json（不存在或损坏返回 None）。"""
    p = Path(pipeline_dir) / BRIEF_JSON_FILENAME
    if not p.is_file():
        return None
    try:
        raw = read_json(p)
        if isinstance(raw, dict):
            return normalize_creative_brief(raw, strict=False)
    except Exception:
        pass
    return None


def save_account_prefs(account_dir: Path, brief: Dict[str, Any]) -> Path:
    """将创作者常驻偏好沉淀至账号目录 account_creative_prefs.json，跨项目免重复盘问。"""
    adir = Path(account_dir)
    adir.mkdir(parents=True, exist_ok=True)
    norm = normalize_creative_brief(brief, strict=False)
    prefs_payload: Dict[str, Any] = {
        "version": 1,
        "updated_at": _now_iso(),
        "track": norm["track"],
        "industry": norm["industry"],
        "offer": norm["offer"],
        "goal": norm["goal"],
        "audience": norm["audience"],
        "tone": norm["tone"],
        "duration_and_face": dict(norm["duration_and_face"]),
        "platform_and_ref": dict(norm["platform_and_ref"]),
        "taboos": list(norm["taboos"]),
        "derived_constraints": dict(norm["derived_constraints"]),
    }
    out_p = adir / ACCOUNT_PREFS_FILENAME
    write_json(out_p, prefs_payload)
    return out_p


def load_account_prefs(account_dir: Path) -> Dict[str, Any]:
    """读取账号级常驻偏好 account_creative_prefs.json（不存在或损坏返回空字典）。"""
    p = Path(account_dir) / ACCOUNT_PREFS_FILENAME
    if not p.is_file():
        return {}
    try:
        data = read_json(p)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def prefill_brief(
    account_dir: Path,
    overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """从账号常驻偏好自动回填新项目创作沟通单，并合并本次显式覆盖项。"""
    prefs = load_account_prefs(Path(account_dir))
    merged: Dict[str, Any] = dict(prefs)
    has_prefs = bool(prefs)

    ov = dict(overrides or {})
    for key, val in ov.items():
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        if isinstance(val, list) and not val:
            continue
        if key in ("duration_and_face", "platform_and_ref") and isinstance(val, dict):
            base_sub = dict(merged.get(key) or {})
            for sk, sv in val.items():
                if sv is not None and (not isinstance(sv, str) or sv.strip()):
                    base_sub[sk] = sv
            merged[key] = base_sub
        else:
            merged[key] = val

    merged["account_prefs_applied"] = has_prefs
    return normalize_creative_brief(merged, strict=False)


def _brief_dict_from_cli_args(args: argparse.Namespace) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    if getattr(args, "goal", ""):
        payload["goal"] = args.goal
    if getattr(args, "audience", ""):
        payload["audience"] = args.audience
    if getattr(args, "tone", ""):
        payload["tone"] = args.tone
    df: Dict[str, Any] = {}
    if getattr(args, "duration_band", ""):
        df["target_duration_band"] = args.duration_band
    if getattr(args, "face_mode", ""):
        df["face_mode"] = args.face_mode
    if df:
        payload["duration_and_face"] = df
    pr: Dict[str, Any] = {}
    if getattr(args, "platform", ""):
        pr["platform"] = args.platform
    if getattr(args, "ref_vibe", ""):
        pr["reference_vibe"] = args.ref_vibe
    if pr:
        payload["platform_and_ref"] = pr
    raw_taboos = list(getattr(args, "taboo", None) or [])
    if raw_taboos:
        payload["taboos"] = normalize_taboos(raw_taboos)
    if getattr(args, "track", ""):
        payload["track"] = args.track
    if getattr(args, "industry", ""):
        payload["industry"] = args.industry
    if getattr(args, "topic", ""):
        payload["topic"] = args.topic
    if getattr(args, "offer", ""):
        payload["offer"] = args.offer
    return payload


def _add_brief_fields_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--goal", choices=GOALS, default="", help="核心目的")
    parser.add_argument("--audience", default="", help="一句话受众画像")
    parser.add_argument("--tone", choices=TONES, default="", help="语气与审美象限")
    parser.add_argument("--duration-band", choices=DURATION_BANDS, default="", help="目标时长档")
    parser.add_argument("--face-mode", choices=FACE_MODES, default="", help="出镜方式")
    parser.add_argument("--platform", choices=PLATFORMS, default="", help="主发平台")
    parser.add_argument("--ref-vibe", default="", help="可选：对标感觉说明")
    parser.add_argument("--taboo", action="append", default=[], help="绝对雷区（可重复传参或用顿号分隔）")
    parser.add_argument("--track", choices=("store", "creator"), default="", help="可选：显式指定门店或个人账号方向")
    parser.add_argument("--industry", default="", help="可选：行业标识")
    parser.add_argument("--topic", default="", help="可选：本集聚焦话题")
    parser.add_argument("--offer", default="", help="可选：主打产品或分享主题")


def main() -> None:
    parser = argparse.ArgumentParser(description="6 锚点创作目标沟通单与账号常驻偏好管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_save = sub.add_parser("save", help="保存 00_creative_brief.json 与大白话版 00_创作沟通单.md")
    p_save.add_argument("--pipeline-dir", required=True, type=Path, help="项目 pipeline 目录")
    p_save.add_argument("--account-dir", type=Path, default=None, help="可选：账号根目录（用于回填或同步常驻偏好）")
    p_save.add_argument("--save-account-prefs", action="store_true", help="将本次常驻锚点沉淀到账号偏好文件")
    p_save.add_argument("--from-account-prefs", action="store_true", help="先加载账号常驻偏好再叠加本次命令行参数")
    p_save.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    _add_brief_fields_args(p_save)

    p_show = sub.add_parser("show", help="查看当前项目的创作沟通单")
    p_show.add_argument("--pipeline-dir", required=True, type=Path, help="项目 pipeline 目录")
    p_show.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_pre = sub.add_parser("prefill", help="从账号常驻偏好自动回填创作沟通单")
    p_pre.add_argument("--account-dir", required=True, type=Path, help="账号根目录")
    p_pre.add_argument("--pipeline-dir", type=Path, default=None, help="可选：若提供则直接落盘至该项目 pipeline 目录")
    p_pre.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    _add_brief_fields_args(p_pre)

    args = parser.parse_args()
    if args.cmd == "save":
        ov = _brief_dict_from_cli_args(args)
        if args.from_account_prefs and args.account_dir is not None:
            brief_data = prefill_brief(args.account_dir, overrides=ov)
        else:
            existing = load_creative_brief(args.pipeline_dir) or {}
            merged = dict(existing)
            for k, v in ov.items():
                if k in ("duration_and_face", "platform_and_ref") and isinstance(v, dict):
                    sub_d = dict(merged.get(k) or {})
                    sub_d.update(v)
                    merged[k] = sub_d
                else:
                    merged[k] = v
            brief_data = merged
        res = save_creative_brief(
            args.pipeline_dir,
            brief_data,
            account_dir=args.account_dir,
            sync_account_prefs=bool(args.save_account_prefs),
            strict=False,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"[creative_brief] 已落盘沟通单 -> {res['brief_md']}")
            if res["account_prefs_json"]:
                print(f"[creative_brief] 已同步账号常驻偏好 -> {res['account_prefs_json']}")
    elif args.cmd == "show":
        brief = load_creative_brief(args.pipeline_dir)
        if brief is None:
            print(f"[creative_brief] 未找到 {args.pipeline_dir / BRIEF_JSON_FILENAME}", file=sys.stderr)
            raise SystemExit(1)
        if args.json:
            print(json.dumps(brief, ensure_ascii=False, indent=2))
        else:
            print(render_creative_brief_md(brief))
    elif args.cmd == "prefill":
        ov = _brief_dict_from_cli_args(args)
        filled = prefill_brief(args.account_dir, overrides=ov)
        if args.pipeline_dir is not None:
            res = save_creative_brief(args.pipeline_dir, filled, strict=False)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"[creative_brief] 已从账号偏好回填并写入 -> {res['brief_md']}")
        else:
            if args.json:
                print(json.dumps(filled, ensure_ascii=False, indent=2))
            else:
                print(render_creative_brief_md(filled))


if __name__ == "__main__":
    main()
