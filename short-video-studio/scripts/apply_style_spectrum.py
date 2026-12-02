#!/usr/bin/env python3
"""
「风格谱 (Style Spectrum)」运行时应用与 HyperFrames 样板导出器
1. resolve_style_runtime_config(style_id): 供 run_pipeline.py 等脚本读取风格对应的模板、LUT、J-cut 与节奏配置。
2. --apply-pipeline: 将 style_spectrum_applied.json 落盘至流水线目录，绝不污染全局 assets/luts/。
3. --export-hyperframes: 导出无 STYLE-XX 徽标泄漏、零外部 CDN 的 HyperFrames 风格样板 HTML。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    ASSETS_DIR,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    detect_browser_renderer,
    find_bin,
    find_commercial_font,
    fit_text_line,
    get_cached_font,
    hex_to_rgba,
    load_subtitle_templates,
    maybe_reexec_in_venv,
    normalize_display_glyphs,
    read_json,
    resolve_lut_path,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

STYLE_DIR = ASSETS_DIR / "style_spectrum"
LIB_PATH = STYLE_DIR / "style_spectrum_library.json"


def load_library() -> Dict[str, Any]:
    if not LIB_PATH.is_file():
        raise FileNotFoundError(f"风格谱主库不存在: {LIB_PATH}")
    return read_json(LIB_PATH)


def get_style_entry(lib: Dict[str, Any], style_id: str) -> Dict[str, Any]:
    for s in lib.get("styles", []):
        if s.get("style_id") == style_id:
            return s
    raise KeyError(f"未找到风格 ID: {style_id}")


def resolve_style_runtime_config(style_id: str) -> Dict[str, Any]:
    """返回指定风格的完整运行时配置（供 run_pipeline.py / Step 4 / Step 7 共享）。"""
    lib = load_library()
    entry = get_style_entry(lib, style_id)
    color = entry.get("color_and_lut") or {}
    beat = entry.get("beat_alignment") or {}
    meta = entry.get("meta") or {}
    lut_file = color.get("lut_file") or f"{style_id}.cube"
    lut_path = resolve_lut_path(lut_file, style_id=style_id)
    j_cut_rec = beat.get("recommended_j_cut_frames")
    j_cut = int(j_cut_rec) if j_cut_rec is not None else 3
    return {
        "style_id": style_id,
        "style_name_cn": entry.get("style_name_cn", style_id),
        "archetype_id": entry.get("archetype_id", "arch_01"),
        "recommended_track": entry.get("recommended_track", "store"),
        "subtitle_template": style_id,
        "lut_file": lut_file,
        "lut_path": str(lut_path) if lut_path.exists() else "",
        "j_cut_frames": j_cut,
        "target_fps": int(round(float(meta.get("fps") or DEFAULT_FPS))),
        "beat_bpm": float(beat.get("estimated_bpm") or 110.0),
        "opening_structure": entry.get("opening_structure") or {},
        "title_cover_layout": entry.get("title_cover_layout") or {},
        "transition_and_packaging": entry.get("transition_and_packaging") or {},
        "packaging_techniques": entry.get("packaging_techniques") or {},
        "pip_composition_spec": entry.get("pip_composition_spec") or {},
        "giant_text_spec": entry.get("giant_text_spec") or {},
        "audio_and_sfx": entry.get("audio_and_sfx") or {},
        "shot_distribution": entry.get("shot_distribution") or {},
        "beat_alignment": beat,
        "commercial_safe_font": entry.get("commercial_safe_font") or "AlimamaShuHeiTi-Bold.otf",
        "source_jianying_font": entry.get("source_jianying_font") or "",
        "plain_cn_pitch": entry.get("plain_cn_pitch") or "",
        "whitebox_source": entry.get("whitebox_source") or {},
    }


def list_styles(lib: Dict[str, Any]) -> None:
    print(f"{'ID':<10} {'名称':<26} {'轨道':<8} {'中位镜长':<9} {'BPM':<7} {'字幕模板'}")
    print("-" * 76)
    def _num(v: Any, fmt: str) -> str:
        """v4 里有些推演值被作废置空（如 estimated_bpm），显示为 —，绝不假装有值。"""
        try:
            return format(float(v), fmt) if v is not None else "—"
        except (TypeError, ValueError):
            return "—"

    for s in lib.get("styles", []):
        sid = s["style_id"]
        name = str(s.get("style_name_cn", ""))[:24]
        track = s.get("recommended_track", "creator")
        med = s.get("shot_distribution", {}).get("median_sec")
        bpm = s.get("beat_alignment", {}).get("estimated_bpm")
        print(f"{sid:<10} {name:<26} {track:<8} {_num(med, '.2f'):<9} {_num(bpm, '.1f'):<7} {sid}")


STYLE_MENU_ROLES: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {
    "store": [
        ("门店默认", ("style_01",)),
        ("信任/避坑", ("style_07", "style_20", "style_04")),
        ("不露脸/工艺", ("style_21", "style_23", "style_24")),
        ("对比带看", ("style_17", "style_18", "style_13")),
    ],
    "creator": [
        ("日常干货", ("style_11",)),
        ("证据/案例", ("style_09", "style_19", "style_22")),
        ("书摘/拆解", ("style_16", "style_03", "style_15")),
        ("人物/观点", ("style_05", "style_10", "style_02")),
    ],
}

# 不露脸点单专属角色表：确保全程不用真人出镜也能拍出高匹配度成品
STYLE_MENU_ROLES_NO_AROLL: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {
    "store": [
        ("工艺/特写快切", ("style_21",)),
        ("慢调空镜故事", ("style_23",)),
        ("对比带看", ("style_17",)),
        ("宽幕留白画框", ("style_13",)),
    ],
    "creator": [
        ("纯空镜踩点", ("style_24",)),
        ("案例画面轮播", ("style_22",)),
        ("书摘金句拆解", ("style_16",)),
        ("相框手写金句", ("style_06",)),
    ],
}

# 明确包含真人圆窗头像/聚光人像窗口的款式，严禁混入「无需真人出镜」点单
_FACE_WINDOW_STYLE_IDS = frozenset({"style_09", "style_14"})

# 创作沟通单 tone（2×2 审美象限）→ 各轨道最契合款优先序
TONE_LABELS_CN: Dict[str, str] = {
    "casual_chat": "接地气聊天",
    "sharp_insight": "干货犀利拆解",
    "warm_story": "温柔慢叙事",
    "high_energy": "高能快节奏",
}

TONE_STYLE_PREFERENCES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "casual_chat": {
        "store": ("style_01", "style_17", "style_21", "style_07", "style_13"),
        "creator": ("style_11", "style_22", "style_06", "style_15", "style_16"),
    },
    "sharp_insight": {
        "store": ("style_07", "style_17", "style_21", "style_01", "style_13"),
        "creator": ("style_16", "style_09", "style_22", "style_05", "style_11", "style_24"),
    },
    "warm_story": {
        "store": ("style_23", "style_20", "style_13", "style_04", "style_01"),
        "creator": ("style_06", "style_16", "style_11", "style_22", "style_24"),
    },
    "high_energy": {
        "store": ("style_21", "style_18", "style_17", "style_01"),
        "creator": ("style_24", "style_02", "style_05", "style_22", "style_16"),
    },
}


def _load_brief_obj(brief: Optional[Union[Dict[str, Any], Path, str]]) -> Optional[Dict[str, Any]]:
    """容错读取 00_creative_brief.json（支持已解析字典或文件路径）。"""
    if brief is None:
        return None
    if isinstance(brief, dict):
        return brief
    p = Path(str(brief))
    if not p.is_file():
        return None
    try:
        data = read_json(p)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _menu_metric(entry: Dict[str, Any], key: str) -> float:
    value = (entry.get("shot_distribution") or {}).get(key)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _menu_distance(candidate: Dict[str, Any], selected: List[Dict[str, Any]]) -> float:
    """与已选款式拉开差异：特写占比、中位镜长、画中画形态各占一份。"""
    if not selected:
        return 0.0
    score = []
    for chosen in selected:
        ratio_gap = abs(_menu_metric(candidate, "broll_coverage_ratio") - _menu_metric(chosen, "broll_coverage_ratio")) / 0.5
        length_gap = abs(_menu_metric(candidate, "median_sec") - _menu_metric(chosen, "median_sec")) / 3.0
        pip_gap = 0.0 if (candidate.get("pip_composition_spec") or {}).get("mode") == (chosen.get("pip_composition_spec") or {}).get("mode") else 1.5
        score.append(ratio_gap + length_gap + pip_gap)
    return min(score)


def _is_faceless_eligible(entry: Dict[str, Any]) -> bool:
    sid = str(entry.get("style_id") or "")
    if sid in _FACE_WINDOW_STYLE_IDS:
        return False
    return str(entry.get("requires_aroll") or "optional") != "required"


def build_style_menu(
    lib: Dict[str, Any],
    track: str,
    has_aroll: bool = True,
    limit: int = 4,
    brief: Optional[Union[Dict[str, Any], Path, str]] = None,
) -> List[Dict[str, Any]]:
    """按人群、出镜条件、款式职责与可选创作沟通单现算点单菜单，杜绝文档手写编号漂移。"""
    pool = [s for s in (lib.get("styles") or []) if str(s.get("recommended_track") or "") == track]
    if not has_aroll:
        pool = [s for s in pool if _is_faceless_eligible(s)]
    by_id = {s["style_id"]: s for s in pool}
    selected: List[Dict[str, Any]] = []
    selected_ids: set[str] = set()
    role_table = STYLE_MENU_ROLES if has_aroll else STYLE_MENU_ROLES_NO_AROLL
    for _, candidates in role_table.get(track, []):
        for sid in candidates:
            if len(selected) >= limit:
                break
            if sid in by_id and sid not in selected_ids:
                selected.append(by_id[sid])
                selected_ids.add(sid)
                break
    while len(selected) < limit:
        rest = [s for s in pool if s["style_id"] not in selected_ids]
        if not rest:
            break
        pick = max(rest, key=lambda s: (_menu_distance(s, selected), -int(s.get("index") or 99)))
        selected.append(pick)
        selected_ids.add(pick["style_id"])

    # 按创作沟通单 tone 把最契合的一款智能置顶到选 A
    brief_doc = _load_brief_obj(brief)
    tone = str((brief_doc or {}).get("tone") or "").strip().lower()
    if tone and tone in TONE_STYLE_PREFERENCES:
        pref_ids = TONE_STYLE_PREFERENCES[tone].get(track, ())
        best_sid = next((sid for sid in pref_ids if sid in by_id), None)
        if best_sid is not None:
            best_entry = by_id[best_sid]
            selected = [best_entry] + [s for s in selected if s["style_id"] != best_sid]
            selected = selected[:limit]
    return selected


def _plain_rhythm_summary(entry: Dict[str, Any]) -> str:
    """把镜头节奏与画面配比翻译成零技术黑话的大白话说明。"""
    sd = entry.get("shot_distribution") or {}
    med_raw = sd.get("median_sec")
    ratio_raw = sd.get("broll_coverage_ratio")
    req_aroll = str(entry.get("requires_aroll") or "optional")

    try:
        med = float(med_raw) if med_raw is not None else 1.8
    except (TypeError, ValueError):
        med = 1.8
    try:
        ratio = float(ratio_raw) if ratio_raw is not None else 0.4
    except (TypeError, ValueError):
        ratio = 0.4

    if med <= 1.30:
        pace_cn = "画面切换明快紧凑，看着提神不拖沓"
    elif med <= 2.30:
        pace_cn = "画面节奏利落顺畅，听着舒服不晃眼"
    else:
        pace_cn = "镜头从容舒缓，画面留有呼吸感"

    if req_aroll == "none" or ratio >= 0.72:
        visual_cn = "主打实拍细节与过程画面，不用本人出镜"
    elif ratio >= 0.45:
        visual_cn = "说话画面与实拍特写自然交替，越看越耐看"
    elif ratio >= 0.25:
        visual_cn = "以本人自然讲述为主，关键处穿插实拍画面"
    else:
        visual_cn = "稳稳聚焦主讲人表达，画面清爽不杂乱"
    return f"{pace_cn}；{visual_cn}"


def _clean_plain_style_title(entry: Dict[str, Any]) -> str:
    """去掉面向小白卡片上不需要的内部编号与括号标记，保持清爽大白话名称。"""
    raw = str(entry.get("style_name_cn") or "精选画面样式").strip()
    raw = re.sub(r"\[?style[_-]?\d+\]?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[（(](?:默认|博主默认)[）)]", "", raw)
    raw = re.sub(r"\d+%\s*", "", raw)
    return raw.strip(" ·-") or "精选画面样式"


def _plain_style_tags(entry: Dict[str, Any]) -> List[str]:
    """为视觉对比卡提炼 2~3 个一眼看懂的大白话特点标签（零黑话）。"""
    tags: List[str] = []
    req = str(entry.get("requires_aroll") or "optional")
    if req == "none":
        tags.append("全程不用露脸")
    elif req == "optional":
        tags.append("可不露脸")
    else:
        tags.append("真人出镜")

    sd = entry.get("shot_distribution") or {}
    try:
        med = float(sd.get("median_sec") or 1.8)
    except (TypeError, ValueError):
        med = 1.8
    if med <= 1.30:
        tags.append("节奏明快")
    elif med >= 2.50:
        tags.append("舒缓耐看")
    else:
        tags.append("节奏利落")

    sub = entry.get("subtitle_spec") or {}
    bg_hex = str(sub.get("bg_box_color") or "#00000000").strip()
    bg_rgba = hex_to_rgba(bg_hex, (0, 0, 0, 0))
    if bg_rgba[3] > 20:
        tags.append("带底框字幕")
    else:
        tags.append("通透无底框字")
    return tags[:3]


def print_style_menu(
    lib: Dict[str, Any],
    track: str,
    has_aroll: bool = True,
    brief: Optional[Union[Dict[str, Any], Path, str]] = None,
) -> List[Dict[str, Any]]:
    track_cn = "实体店" if track == "store" else "个人博主"
    aroll_cn = "有真人出镜素材" if has_aroll else "无需真人出镜"
    brief_doc = _load_brief_obj(brief)
    tone = str((brief_doc or {}).get("tone") or "").strip().lower()
    tone_cn = TONE_LABELS_CN.get(tone, "")
    menu = build_style_menu(lib, track, has_aroll=has_aroll, brief=brief_doc)
    head_extra = f" · 已按「{tone_cn}」把最搭的放在选 A" if tone_cn else ""
    print(f"[风格点单] {track_cn} · {aroll_cn} · 只给最对口的 {len(menu)} 款，别甩全表{head_extra}")
    for i, entry in enumerate(menu):
        sid = entry["style_id"]
        opt_letter = chr(65 + i)
        if i == 0 and tone_cn:
            label = f"选 {opt_letter}（最搭你刚才说的感觉）"
        else:
            label = f"选 {opt_letter}"
        print(f"\n**{label} · {entry.get('style_name_cn', sid)}（{sid}）**")
        print(f"  大白话：{entry.get('plain_cn_pitch') or entry.get('style_name_cn', sid)}")
        print(f"  节奏感：{_plain_rhythm_summary(entry)}")
    return menu


def _wrap_cn_text(draw: Any, text: str, font: Any, max_width: int, max_lines: int = 3) -> List[str]:
    """按像素宽度精准换行中文大白话，超行时末行优雅加省略号，绝不溢出卡片边界。"""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return []
    lines: List[str] = []
    cur = ""
    for ch in clean:
        cand = cur + ch
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and len(lines) == max_lines:
        last = lines[-1]
        while len(last) > 2 and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        lines[-1] = last.rstrip("，。；、 ") + "…"
    return lines[:max_lines]


def _draw_vertical_gradient(
    img: Any,
    box: Tuple[int, int, int, int],
    top_rgb: Tuple[int, int, int],
    bot_rgb: Tuple[int, int, int],
) -> None:
    """在指定矩形区域绘制平滑竖向双色渐变。"""
    from PIL import ImageDraw

    x0, y0, x1, y1 = box
    h = max(1, y1 - y0)
    d = ImageDraw.Draw(img)
    for dy in range(h):
        t = dy / float(max(1, h - 1))
        r = int(round(top_rgb[0] * (1.0 - t) + bot_rgb[0] * t))
        g = int(round(top_rgb[1] * (1.0 - t) + bot_rgb[1] * t))
        b = int(round(top_rgb[2] * (1.0 - t) + bot_rgb[2] * t))
        d.line([(x0, y0 + dy), (x1, y0 + dy)], fill=(r, g, b))


def _mix_rgb(c1: Tuple[int, int, int], c2: Tuple[int, int, int], ratio: float) -> Tuple[int, int, int]:
    t = max(0.0, min(1.0, float(ratio)))
    return (
        int(round(c1[0] * (1.0 - t) + c2[0] * t)),
        int(round(c1[1] * (1.0 - t) + c2[1] * t)),
        int(round(c1[2] * (1.0 - t) + c2[2] * t)),
    )


def _draw_phone_style_mockup(
    canvas: Any,
    box: Tuple[int, int, int, int],
    entry: Dict[str, Any],
    tpl: Dict[str, Any],
    ui_font_path: Optional[str],
) -> None:
    """在 2×2 卡片内绘制单个风格的 9:16 模拟手机预览：真实色板 + 真实构图形态 + 真实字幕 Design Tokens。"""
    from PIL import Image, ImageDraw

    x0, y0, x1, y1 = box
    pw, ph = max(60, x1 - x0), max(100, y1 - y0)
    sid = str(entry.get("style_id") or "")
    color = entry.get("color_and_lut") or {}
    sub = entry.get("subtitle_spec") or {}
    pack = entry.get("packaging_techniques") or {}
    bp = entry.get("visual_blueprint") or {}
    giant = entry.get("giant_text_spec") or {}
    palette = [hex_to_rgba(c, (28, 34, 46, 255))[:3] for c in (color.get("top5_palette_hex") or [])]
    c_bg = palette[0] if palette else (24, 30, 42)
    c_mid = palette[1] if len(palette) > 1 else _mix_rgb(c_bg, (80, 96, 120), 0.35)
    c_hi = palette[2] if len(palette) > 2 else _mix_rgb(c_bg, (220, 210, 190), 0.35)

    # 识别真实构图类型
    is_dark_stage = sid in ("style_06", "style_09", "style_13", "style_14", "style_16")
    is_split_feather = sid == "style_16"
    is_polaroid = sid in ("style_06", "style_13") or bool(pack.get("black_polaroid_frame"))
    is_circle_spotlight = sid == "style_14"
    is_doc_panel = sid == "style_09"
    is_dual_compare = sid == "style_17"
    is_top_banner = (sid == "style_22" or bool(pack.get("persistent_top_bar") or bp.get("persistent_top_bar"))) and not is_polaroid
    is_cutout_hero = sid in ("style_05", "style_07", "style_19") or bool(pack.get("white_paper_outline"))

    phone = Image.new("RGBA", (pw, ph), (16, 19, 26, 255))
    if is_dark_stage:
        _draw_vertical_gradient(phone, (0, 0, pw, ph), (12, 14, 18), (6, 7, 10))
    else:
        top_c = _mix_rgb(c_bg, (255, 255, 255), 0.16)
        bot_c = _mix_rgb(c_mid, (12, 14, 20), 0.38)
        _draw_vertical_gradient(phone, (0, 0, pw, ph), top_c, bot_c)

    draw = ImageDraw.Draw(phone, "RGBA")

    # 依据该风格的真实构图形态绘制画面骨架
    if is_circle_spotlight:
        cx, cy, r = pw // 2, int(ph * 0.33), int(pw * 0.27)
        draw.ellipse((cx - r - 6, cy - r - 6, cx + r + 6, cy + r + 6), fill=(255, 215, 110, 55))
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*c_hi, 255), outline=(255, 220, 120, 230), width=3)
        # 人物剪影
        draw.ellipse((cx - r // 3, cy - r // 2, cx + r // 3, cy + r // 6), fill=(36, 40, 52, 235))
        draw.pieslice((cx - int(r * 0.72), cy + r // 8, cx + int(r * 0.72), cy + int(r * 1.2)), 180, 360, fill=(36, 40, 52, 235))
    elif is_doc_panel:
        # 顶部双格金线证据窗 + 左下圆头像
        pad = 12
        box_w = (pw - pad * 3) // 2
        box_h = int(ph * 0.24)
        for bx in (pad, pad * 2 + box_w):
            draw.rounded_rectangle((bx, 24, bx + box_w, 24 + box_h), radius=6, fill=(32, 38, 48, 255), outline=(212, 175, 55, 220), width=2)
            draw.line([(bx + 10, 24 + box_h - 22), (bx + box_w - 14, 24 + box_h - 22)], fill=(195, 205, 220, 180), width=3)
        av_r = int(pw * 0.14)
        ax, ay = 16 + av_r, int(ph * 0.50)
        draw.ellipse((ax - av_r, ay - av_r, ax + av_r, ay + av_r), fill=(*c_hi, 255), outline=(245, 224, 150, 240), width=3)
        draw.line([(ax + av_r + 10, ay - 10), (pw - 14, ay - 10)], fill=(245, 245, 244, 230), width=5)
        draw.line([(ax + av_r + 10, ay + 6), (pw - 32, ay + 6)], fill=(212, 175, 55, 220), width=4)
    elif is_split_feather:
        # 上实景画面 + 柔和羽化过渡入下纯黑书摘区
        split_y = int(ph * 0.42)
        _draw_vertical_gradient(phone, (0, 0, pw, split_y), _mix_rgb(c_hi, (255, 245, 225), 0.2), c_bg)
        for fy in range(max(0, split_y - 34), split_y + 12):
            alpha = int(255 * ((fy - (split_y - 34)) / 46.0))
            draw.line([(0, fy), (pw, fy)], fill=(8, 9, 12, max(0, min(255, alpha))))
        draw.rectangle((0, split_y + 12, pw, ph), fill=(8, 9, 12, 255))
        # 居中书摘金句装饰条
        q_font = get_cached_font(ui_font_path, 22)
        draw.text((pw // 2, int(ph * 0.52)), "核心金句", font=q_font, fill=(255, 220, 120, 245), anchor="mm")
        draw.line([(pw // 2 - 36, int(ph * 0.58)), (pw // 2 + 36, int(ph * 0.58))], fill=(255, 210, 95, 200), width=2)
    elif is_polaroid:
        # 黑底留白 + 居中相框/上画框
        fx0, fy0, fx1, fy1 = 16, int(ph * 0.17), pw - 16, int(ph * 0.55)
        _draw_vertical_gradient(phone, (fx0, fy0, fx1, fy1), _mix_rgb(c_hi, (240, 235, 225), 0.25), c_mid)
        draw.rounded_rectangle((fx0, fy0, fx1, fy1), radius=10, outline=(245, 245, 245, 220), width=3)
        if sid == "style_06":
            top_f = get_cached_font(find_commercial_font(["MaShanZheng-Regular.ttf"], verified_only=True), 19)
            draw.text((pw // 2, int(ph * 0.09)), "慢下来看细节", font=top_f, fill=(250, 250, 250, 240), anchor="mm")
    elif is_dual_compare:
        # 上下双格暖金对比框
        pad = 12
        mid_y = int(ph * 0.48)
        _draw_vertical_gradient(phone, (pad, 18, pw - pad, mid_y - 5), _mix_rgb(c_hi, (255, 220, 150), 0.3), c_bg)
        _draw_vertical_gradient(phone, (pad, mid_y + 5, pw - pad, int(ph * 0.88)), c_mid, _mix_rgb(c_bg, (10, 10, 12), 0.3))
        draw.rectangle((pad, 18, pw - pad, mid_y - 5), outline=(235, 190, 90, 230), width=2)
        draw.rectangle((pad, mid_y + 5, pw - pad, int(ph * 0.88)), outline=(235, 190, 90, 230), width=2)
    else:
        # 全屏实拍/展厅/特写景深层次构图
        draw.rounded_rectangle((14, int(ph * 0.16), pw - 14, int(ph * 0.56)), radius=12, fill=(*c_hi, 72), outline=(255, 255, 255, 55), width=1)
        draw.ellipse((int(pw * 0.58), int(ph * 0.18), int(pw * 0.90), int(ph * 0.35)), fill=(255, 245, 220, 42))
        if is_cutout_hero:
            # 人物抠像压背景大字（style_05 / style_07 / style_19）
            bg_big_f = get_cached_font(ui_font_path, 34)
            draw.text((pw // 2, int(ph * 0.28)), "干货", font=bg_big_f, fill=(255, 224, 96, 225), anchor="mm")
            hx, hy = pw // 2, int(ph * 0.40)
            out_c = (255, 255, 255, 245) if sid == "style_07" else (255, 225, 130, 190)
            draw.ellipse((hx - 22, hy - 50, hx + 22, hy - 6), fill=(44, 52, 68, 255), outline=out_c, width=3)
            draw.rounded_rectangle((hx - 42, hy - 4, hx + 42, hy + 54), radius=22, fill=(44, 52, 68, 255), outline=out_c, width=3)
        elif str(entry.get("requires_aroll") or "optional") == "required":
            # 主讲人柔和主体轮廓
            hx, hy = pw // 2, int(ph * 0.44)
            draw.ellipse((hx - 20, hy - 48, hx + 20, hy - 8), fill=(255, 255, 255, 58))
            draw.rounded_rectangle((hx - 40, hy - 4, hx + 40, hy + 56), radius=20, fill=(255, 255, 255, 48))
        else:
            # 纯实拍特写/空镜取景框角标
            b_col = (255, 255, 255, 165)
            for cx_b, cy_b, sx, sy in (
                (26, int(ph * 0.22), 1, 1),
                (pw - 26, int(ph * 0.22), -1, 1),
                (26, int(ph * 0.50), 1, -1),
                (pw - 26, int(ph * 0.50), -1, -1),
            ):
                draw.line([(cx_b, cy_b), (cx_b + sx * 14, cy_b)], fill=b_col, width=2)
                draw.line([(cx_b, cy_b), (cx_b, cy_b + sy * 14)], fill=b_col, width=2)

    # 顶部常驻主题横幅（如 style_22）
    if is_top_banner:
        draw.rectangle((0, 0, pw, 36), fill=(18, 24, 38, 235))
        draw.line([(0, 36), (pw, 36)], fill=(250, 204, 21, 230), width=2)
        bar_f = get_cached_font(ui_font_path, 14)
        draw.text((pw // 2, 18), "真实案例一步看清", font=bar_f, fill=(255, 255, 255, 245), anchor="mm")
    elif (int(pack.get("giant_impact_count") or 0) > 0 or sid in ("style_01", "style_24")) and not is_dual_compare and not is_polaroid:
        # 开场醒目大字示范（如 style_01 综艺斜标 / style_24 炸裂金句）
        g_fg = hex_to_rgba(str(giant.get("fg_hex") or "#FFE066"), (255, 224, 102, 255))
        g_acc = hex_to_rgba(str(giant.get("accent_hex") or "#FF3B30"), (255, 59, 48, 255))
        g_f = get_cached_font(ui_font_path, 22)
        draw.rounded_rectangle((18, 26, pw - 18, 60), radius=8, fill=(g_acc[0], g_acc[1], g_acc[2], 215))
        draw.text((pw // 2, 43), "一眼抓住重点", font=g_f, fill=g_fg, anchor="mm")

    # ── 真实字幕 Design Tokens 预览层（严格读取 templates.json 真实字色/高亮色/底框/描边/阴影）──
    font_cands = list(tpl.get("font_candidates") or sub.get("font_candidates") or [])
    if entry.get("commercial_safe_font"):
        font_cands.insert(0, str(entry["commercial_safe_font"]))
    sub_font_path = find_commercial_font(font_cands, verified_only=True) or ui_font_path

    raw_fs = float(tpl.get("font_size") or sub.get("font_size_1080p_px") or 60)
    sub_px = max(14, min(24, int(round(raw_fs * (pw / float(CANVAS_WIDTH)) * 1.45))))
    kw_scale = max(1.0, min(1.22, float(tpl.get("keyword_scale") or sub.get("keyword_scale") or 1.12)))
    kw_px = max(sub_px, min(26, int(round(sub_px * kw_scale))))

    pri_rgba = hex_to_rgba(str(tpl.get("primary_color") or sub.get("primary_color") or "#FFFFFF"), (255, 255, 255, 255))
    kw_rgba = hex_to_rgba(str(tpl.get("keyword_color") or sub.get("keyword_color") or "#FFE28A"), (255, 226, 138, 255))
    stroke_w = int(tpl.get("stroke_width") if tpl.get("stroke_width") is not None else (sub.get("stroke_width") or 0))
    stroke_rgba = hex_to_rgba(str(tpl.get("stroke_color") or sub.get("stroke_color") or "#000000"), (0, 0, 0, 255))
    bg_rgba = hex_to_rgba(str(tpl.get("bg_box_color") or sub.get("bg_box_color") or "#00000000"), (0, 0, 0, 0))
    bg_radius = int(max(0, min(14, round(float(tpl.get("bg_radius") or sub.get("bg_radius") or 0) * 0.45))))
    has_shadow = bool(tpl.get("shadow") if tpl.get("shadow") is not None else sub.get("shadow", True))
    shadow_rgba = hex_to_rgba(str(tpl.get("shadow_color") or sub.get("shadow_color") or "#000000C8"), (0, 0, 0, 200))

    safe_y = float(tpl.get("safe_y_center") or sub.get("safe_y_px_1080x1920") or 1340)
    sub_y = int(round(ph * max(0.64, min(0.84, safe_y / float(CANVAS_HEIGHT)))))

    part_a = normalize_display_glyphs("真实画面")
    part_b = normalize_display_glyphs("一眼看懂")
    f_pri = get_cached_font(sub_font_path, sub_px)
    f_kw = get_cached_font(sub_font_path, kw_px)
    w_a = draw.textlength(part_a, font=f_pri)
    w_b = draw.textlength(part_b, font=f_kw)
    total_w = w_a + w_b + 3
    if total_w > pw - 20:
        shrink = (pw - 20) / max(1.0, total_w)
        f_pri = get_cached_font(sub_font_path, max(12, int(sub_px * shrink)))
        f_kw = get_cached_font(sub_font_path, max(12, int(kw_px * shrink)))
        w_a = draw.textlength(part_a, font=f_pri)
        w_b = draw.textlength(part_b, font=f_kw)
        total_w = w_a + w_b + 3

    sx = (pw - total_w) / 2.0
    if bg_rgba[3] > 16:
        pad_x, pad_y = 10, 6
        box_h = max(sub_px, kw_px) + pad_y * 2
        draw.rounded_rectangle(
            (sx - pad_x, sub_y - box_h / 2.0, sx + total_w + pad_x, sub_y + box_h / 2.0),
            radius=bg_radius,
            fill=bg_rgba,
        )

    eff_sw = max(0, min(2, int(round(stroke_w * 0.45)))) if stroke_w > 0 else 0
    if has_shadow:
        draw.text((sx + 2, sub_y + 2), part_a, font=f_pri, fill=shadow_rgba, anchor="lm")
        draw.text((sx + w_a + 5, sub_y + 2), part_b, font=f_kw, fill=shadow_rgba, anchor="lm")
    draw.text(
        (sx, sub_y),
        part_a,
        font=f_pri,
        fill=pri_rgba,
        anchor="lm",
        stroke_width=eff_sw,
        stroke_fill=stroke_rgba if eff_sw > 0 else None,
    )
    draw.text(
        (sx + w_a + 3, sub_y),
        part_b,
        font=f_kw,
        fill=kw_rgba,
        anchor="lm",
        stroke_width=eff_sw,
        stroke_fill=stroke_rgba if eff_sw > 0 else None,
    )

    # 模拟手机外框圆角裁切贴回主画布
    mask = Image.new("L", (pw, ph), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=18, fill=255)
    canvas.paste(phone.convert("RGB"), (x0, y0), mask)
    cdraw = ImageDraw.Draw(canvas)
    cdraw.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=18, outline=(95, 108, 132), width=2)


def render_style_menu_card(
    lib: Dict[str, Any],
    track: str,
    out_path: Path,
    has_aroll: bool = True,
    brief: Optional[Union[Dict[str, Any], Path, str]] = None,
    limit: int = 4,
) -> Dict[str, Any]:
    """用纯 Pillow 绘制 1080×1440 的 2×2「看图选风格」高清对比卡（零外部依赖、零豆腐块、100% 大白话）。"""
    from PIL import Image, ImageDraw

    brief_doc = _load_brief_obj(brief)
    tone = str((brief_doc or {}).get("tone") or "").strip().lower()
    tone_cn = TONE_LABELS_CN.get(tone, "")
    menu = build_style_menu(lib, track, has_aroll=has_aroll, limit=max(1, min(4, int(limit))), brief=brief_doc)
    templates = load_subtitle_templates()

    ui_font_path = find_commercial_font(
        ["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "SourceHanSerifCN-Bold.otf"],
        verified_only=True,
    )
    W, H = 1080, 1440
    img = Image.new("RGB", (W, H), (15, 18, 26))
    draw = ImageDraw.Draw(img)

    track_cn = "实体店" if track == "store" else "个人博主"
    aroll_cn = "有真人出镜" if has_aroll else "全程不用露脸"
    title_text = f"看图选一个顺眼的画面样式 · {track_cn}（{aroll_cn}）"
    if tone_cn:
        sub_text = f"已把最搭「{tone_cn}」感觉的样式置顶在 A 位 · 直接回复 A / B / C / D 即可定下"
    else:
        sub_text = "看图挑最顺眼的一款 · 直接回复 A / B / C / D 即可，后面随时还能免费换"

    rendered_texts: List[str] = [title_text, sub_text]

    # 顶部标题区
    draw.rectangle((0, 0, W, 136), fill=(21, 26, 38))
    draw.line([(0, 136), (W, 136)], fill=(48, 58, 80), width=2)
    f_title, title_fit = fit_text_line(draw, title_text, ui_font_path, max_width=W - 64, max_size=38, min_size=24)
    f_sub, sub_fit = fit_text_line(draw, sub_text, ui_font_path, max_width=W - 64, max_size=22, min_size=15)
    draw.text((32, 34), title_fit, font=f_title, fill=(248, 250, 252))
    draw.text((32, 88), sub_fit, font=f_sub, fill=(176, 190, 212))

    # 2×2 网格布局
    margin_x, margin_y = 28, 160
    gap_x, gap_y = 24, 24
    cell_w = (W - margin_x * 2 - gap_x) // 2
    cell_h = (H - margin_y - 36 - gap_y) // 2

    badge_colors = [
        (245, 197, 66),   # A：暖金
        (96, 165, 250),   # B：清蓝
        (52, 211, 153),   # C：青绿
        (244, 114, 182),  # D：柔粉
    ]

    styles_meta: List[Dict[str, Any]] = []
    for idx, entry in enumerate(menu[:4]):
        row, col = divmod(idx, 2)
        cx0 = margin_x + col * (cell_w + gap_x)
        cy0 = margin_y + row * (cell_h + gap_y)
        cx1 = cx0 + cell_w
        cy1 = cy0 + cell_h
        opt_letter = chr(65 + idx)
        sid = str(entry.get("style_id") or "")
        is_brief_top = bool(idx == 0 and tone_cn)

        border_col = (245, 197, 66) if is_brief_top else (52, 62, 84)
        border_w = 3 if is_brief_top else 2
        draw.rounded_rectangle((cx0, cy0, cx1, cy1), radius=22, fill=(25, 31, 44), outline=border_col, width=border_w)

        # 顶部 A/B/C/D 角标 + 推荐胶囊
        b_col = badge_colors[idx % len(badge_colors)]
        bx0, by0 = cx0 + 18, cy0 + 16
        draw.rounded_rectangle((bx0, by0, bx0 + 54, by0 + 42), radius=12, fill=b_col)
        f_badge = get_cached_font(ui_font_path, 28)
        draw.text((bx0 + 27, by0 + 21), opt_letter, font=f_badge, fill=(18, 22, 30), anchor="mm")

        if is_brief_top:
            rec_txt = "最搭你刚才说的感觉"
            rendered_texts.append(rec_txt)
            f_rec = get_cached_font(ui_font_path, 17)
            rw = int(draw.textlength(rec_txt, font=f_rec)) + 24
            draw.rounded_rectangle((bx0 + 66, by0 + 5, bx0 + 66 + rw, by0 + 37), radius=16, fill=(245, 197, 66))
            draw.text((bx0 + 66 + rw // 2, by0 + 21), rec_txt, font=f_rec, fill=(22, 24, 30), anchor="mm")
        else:
            sub_opt = f"方案 {opt_letter}"
            rendered_texts.append(sub_opt)
            f_rec = get_cached_font(ui_font_path, 18)
            draw.text((bx0 + 68, by0 + 21), sub_opt, font=f_rec, fill=(160, 175, 198), anchor="lm")

        # 左侧 9:16 模拟手机预览框（204×360）+ 右侧特点标签与色板胶囊
        phone_w, phone_h = 204, 360
        px0 = cx0 + 18
        py0 = cy0 + 70
        tpl = templates.get(sid) or {}
        _draw_phone_style_mockup(img, (px0, py0, px0 + phone_w, py0 + phone_h), entry, tpl, ui_font_path)

        # 右侧信息栏（风格特点标签 + 主色调小圆点 + 简明节奏）
        rx0 = px0 + phone_w + 18
        rx1 = cx1 - 18
        rw_avail = max(80, rx1 - rx0)
        ry = py0 + 6

        tags = _plain_style_tags(entry)
        f_tag = get_cached_font(ui_font_path, 17)
        for tg in tags:
            rendered_texts.append(tg)
            tw = min(rw_avail, int(draw.textlength(tg, font=f_tag)) + 22)
            draw.rounded_rectangle((rx0, ry, rx0 + tw, ry + 32), radius=10, fill=(38, 48, 68), outline=(72, 88, 118), width=1)
            draw.text((rx0 + 11, ry + 16), tg, font=f_tag, fill=(226, 234, 246), anchor="lm")
            ry += 42

        # 展示风格核心色板 + 重点词颜色圆点
        ry += 6
        pal_label = "画面与字幕配色"
        rendered_texts.append(pal_label)
        f_small = get_cached_font(ui_font_path, 16)
        draw.text((rx0, ry), pal_label, font=f_small, fill=(148, 163, 184))
        ry += 26
        swatch_hexes = list((entry.get("color_and_lut") or {}).get("top5_palette_hex") or [])[:3]
        kw_hex = str(tpl.get("keyword_color") or (entry.get("subtitle_spec") or {}).get("keyword_color") or "#FFE28A")
        swatch_hexes.append(kw_hex)
        for si, sh in enumerate(swatch_hexes[:4]):
            rgb = hex_to_rgba(sh, (180, 180, 180, 255))[:3]
            sx_c = rx0 + si * 34
            draw.ellipse((sx_c, ry, sx_c + 24, ry + 24), fill=rgb, outline=(220, 226, 236), width=1)
        ry += 40

        # 右侧大白话节奏提示（2~3行）
        rhythm_text = _plain_rhythm_summary(entry)
        rendered_texts.append(rhythm_text)
        f_rhy = get_cached_font(ui_font_path, 16)
        for ln in _wrap_cn_text(draw, rhythm_text, f_rhy, rw_avail, max_lines=4):
            draw.text((rx0, ry), ln, font=f_rhy, fill=(188, 200, 218))
            ry += 24

        # 卡片底部：大白话风格名称 + 适用场景简介
        clean_name = _clean_plain_style_title(entry)
        pitch = str(entry.get("plain_cn_pitch") or clean_name).strip()
        rendered_texts.extend([clean_name, pitch])

        ny = py0 + phone_h + 18
        f_name, name_fit = fit_text_line(draw, clean_name, ui_font_path, max_width=cell_w - 36, max_size=23, min_size=16)
        draw.text((cx0 + 18, ny), name_fit, font=f_name, fill=(248, 250, 252))
        ny += 34
        f_pitch = get_cached_font(ui_font_path, 17)
        for ln in _wrap_cn_text(draw, pitch, f_pitch, cell_w - 36, max_lines=3):
            draw.text((cx0 + 18, ny), ln, font=f_pitch, fill=(178, 192, 212))
            ny += 24

        styles_meta.append({
            "option": opt_letter,
            "style_id": sid,
            "name_cn": clean_name,
            "recommended_by_brief": is_brief_top,
            "tags": tags,
        })

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="JPEG", quality=92, optimize=True)
    print(f"[apply-style] 2×2 看图选风格对比卡已生成 ({W}x{H}, {len(styles_meta)} 款) -> {out_path}")
    return {
        "ok": True,
        "output_jpg": str(out_path),
        "width": W,
        "height": H,
        "track": track,
        "has_aroll": has_aroll,
        "brief_tone": tone or None,
        "styles": styles_meta,
        "rendered_texts": rendered_texts,
    }


# 6 套仓内物理材质的 100% 大白话卡片文案（零黑话、零第三方落款，让新手 10 秒看图盲选）
_OPUSCAR_MATERIAL_CARD_COPY: Dict[str, Dict[str, Any]] = {
    "ink_wash_paper": {
        "title_cn": "宣纸水墨",
        "tags": ["暖纸留白", "手工逐格感", "古琴原声"],
        "fit_for": "适合：国风文化、手艺故事、茶饮非遗、慢节奏观点",
        "feel_cn": "温润宣纸底配湿墨晕染与朱砂落印，留白高级耐看",
        "sound_cn": "声音氛围：安静书房底声配古琴轻拨，落墨翻纸留呼吸",
        "sample_topic": "留白藏着高级感",
        "palette": [(244, 238, 224), (36, 33, 30), (190, 52, 42)],
    },
    "risograph_print": {
        "title_cn": "孔版印刷",
        "tags": ["复古套印", "明快弹跳", "轻快吉他"],
        "fit_for": "适合：独立品牌、探店种草、生活趣味、轻快科普",
        "feel_cn": "暖米纸纹配蓝粉油墨错版套印，明快又有设计感",
        "sound_cn": "声音氛围：轻快木吉他配拇指琴点缀，印刷滚筒利落切拍",
        "sample_topic": "好店藏在细节里",
        "palette": [(248, 242, 228), (34, 98, 186), (235, 86, 118)],
    },
    "blueprint_draft": {
        "title_cn": "工程蓝图",
        "tags": ["深蓝精密", "顺滑推镜", "清透八音盒"],
        "fit_for": "适合：原理解构、产品拆解、步骤图解、科技硬核",
        "feel_cn": "深蓝晒图网格配清爽白线与暖金标注，逻辑一眼看清",
        "sound_cn": "声音氛围：清透八音盒配沉稳低音，直尺绘图微响贴拍",
        "sample_topic": "三步看透底层结构",
        "palette": [(15, 42, 84), (232, 244, 255), (245, 184, 72)],
    },
    "archive_lighttable": {
        "title_cn": "档案看片台",
        "tags": ["纪实灯箱", "稳健叙事", "低音提琴"],
        "fit_for": "适合：商业复盘、案例调查、品牌故事、数据真相",
        "feel_cn": "暖白灯箱配胶片投影与红笔圈注，纪实可信度拉满",
        "sound_cn": "声音氛围：低音提琴轻拨配竖琴点题，幻灯片推进自然顺滑",
        "sample_topic": "复盘背后的真实账",
        "palette": [(240, 236, 226), (38, 42, 48), (212, 58, 52)],
    },
    "watercolor_journal": {
        "title_cn": "水彩手账",
        "tags": ["绘本晕染", "温柔呼吸", "尼龙吉他"],
        "fit_for": "适合：旅行美食、生活日记、成长故事、温柔治愈",
        "feel_cn": "冷压水彩纸配清透水痕与细笔手绘，亲切放松好读",
        "sound_cn": "声音氛围：温润尼龙吉他配竖琴轻弹，画笔蘸水与翻页轻响",
        "sample_topic": "把日常过成手账",
        "palette": [(248, 244, 236), (76, 134, 168), (218, 128, 96)],
    },
    "crt_phosphor": {
        "title_cn": "复古荧光屏",
        "tags": ["暗夜微光", "电子律动", "清脆拨弦"],
        "fit_for": "适合：数码新品、游戏怀旧、先锋科技、强冲击观点",
        "feel_cn": "暗夜荧光屏配扫描微光与暖琥珀亮点，辨识度十足",
        "sound_cn": "声音氛围：清脆拨弦配脉冲轻响，暗夜沉浸感一秒到位",
        "sample_topic": "一眼看穿关键信号",
        "palette": [(12, 18, 22), (72, 236, 152), (248, 186, 74)],
    },
}


def _wrap_cn_text_clean(draw: Any, text: str, font: Any, max_width: int, max_lines: int = 3) -> List[str]:
    """中文换行且避免标点孤零零落在行首。"""
    lines = _wrap_cn_text(draw, text, font, max_width, max_lines=max_lines)
    punct = set("，。、；：！？）】》")
    for idx in range(1, len(lines)):
        if lines[idx] and lines[idx][0] in punct:
            ch = lines[idx][0]
            if draw.textlength(lines[idx - 1] + ch, font=font) <= max_width + 6:
                lines[idx - 1] = lines[idx - 1] + ch
                lines[idx] = lines[idx][1:].lstrip()
    return [ln for ln in lines if ln]


def _resolve_opuscar_menu_items(
    topic: str = "",
    brief_doc: Optional[Dict[str, Any]] = None,
    styles: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
    limit: int = 4,
) -> Tuple[List[Dict[str, Any]], str, str]:
    """解析 2×2 物理材质对比卡的 4 款推荐材质，确保差异化（兼顾浅纸感与深底质感）且不重样。"""
    from opuscar_bridge import COMPOSITOR_PROFILES, recommend_styles, resolve_style_contract

    eff_topic = str(topic or "").strip()
    if not eff_topic and isinstance(brief_doc, dict):
        eff_topic = str(brief_doc.get("topic") or brief_doc.get("offer") or "").strip()
    tone_raw = str((brief_doc or {}).get("tone") or "").strip().lower()
    tone_cn = TONE_LABELS_CN.get(tone_raw, tone_raw)

    resolved: List[Dict[str, Any]] = []
    if styles:
        seen_slugs: set[str] = set()
        for item in styles:
            if len(resolved) >= limit:
                break
            if isinstance(item, str):
                c = resolve_style_contract(item)
                slug = str(c["slug"])
                if slug in seen_slugs:
                    continue
                seen_slugs.add(slug)
                resolved.append(c)
            elif isinstance(item, dict):
                raw_slug = str(item.get("slug") or item.get("builtin_compositor") or item.get("compositor_id") or "").strip()
                if not raw_slug:
                    continue
                try:
                    c = resolve_style_contract(raw_slug)
                except KeyError:
                    comp_id = str(item.get("builtin_compositor") or "ink_wash_paper")
                    prof = COMPOSITOR_PROFILES.get(comp_id, COMPOSITOR_PROFILES["ink_wash_paper"])
                    c = {
                        "slug": raw_slug,
                        "cn": str(item.get("cn") or prof["label_cn"]),
                        "en": str(item.get("en") or raw_slug),
                        "builtin_compositor": comp_id,
                        "compositor_label_cn": str(prof["label_cn"]),
                        "surface_tone": str(item.get("surface_tone") or prof["surface_tone"]),
                        "cadence_fps": int(prof["cadence_fps"]),
                        "sound_family": str(prof["sound_family"]),
                    }
                if c["slug"] in seen_slugs:
                    continue
                seen_slugs.add(c["slug"])
                resolved.append(c)

    if len(resolved) < limit:
        recs = recommend_styles(topic=eff_topic, tone=tone_cn, limit=max(limit, 6))
        used_slugs = {str(x.get("slug") or "") for x in resolved}
        used_comps = {str(x.get("builtin_compositor") or "") for x in resolved}
        for r in recs:
            if len(resolved) >= limit:
                break
            comp = str(r.get("builtin_compositor") or "")
            if r["slug"] not in used_slugs and comp not in used_comps:
                resolved.append(r)
                used_slugs.add(r["slug"])
                used_comps.add(comp)
        for r in recs:
            if len(resolved) >= limit:
                break
            if r["slug"] not in used_slugs:
                resolved.append(r)
                used_slugs.add(r["slug"])
        # 自动选款时确保 4 格同时涵盖浅纸/暖底与深底质感，让新手一眼看出反差
        if not styles and len(resolved) >= 4:
            has_dark = any(str(x.get("surface_tone") or "") == "dark" for x in resolved[:4])
            has_light = any(str(x.get("surface_tone") or "") != "dark" for x in resolved[:4])
            if not has_dark:
                dark_cand = next(
                    (r for r in recs if str(r.get("surface_tone") or "") == "dark" and r["slug"] not in used_slugs),
                    None,
                )
                if dark_cand is not None:
                    resolved[3] = dark_cand
            elif not has_light:
                light_cand = next(
                    (r for r in recs if str(r.get("surface_tone") or "") != "dark" and r["slug"] not in used_slugs),
                    None,
                )
                if light_cand is not None:
                    resolved[3] = light_cand

    return resolved[:limit], eff_topic, tone_cn


def _render_opuscar_tiles_via_chrome(
    items: Sequence[Dict[str, Any]],
    topic: str,
    tile_size: str = "540x960",
) -> Optional[List[Any]]:
    """通过单次 Headless Chrome batch 渲染 4 款真实 WebGL2 物理材质代表帧（4 格差异化构图原型）。"""
    from PIL import Image

    br = detect_browser_renderer()
    ffmpeg = find_bin("ffmpeg")
    if not br.get("available") or not ffmpeg:
        return None
    capture_mjs = Path(__file__).resolve().parent / "capture_html_video.mjs"
    stage_src = ASSETS_DIR / "canvas_runtime" / "opuscar_stage.html"
    runtime_src = ASSETS_DIR / "opuscar_runtime"
    if not capture_mjs.is_file() or not stage_src.is_file() or not runtime_src.is_dir():
        return None

    from director_treatment import build_treatment
    from knowledge_animator import inject_stage_commercial_fonts
    from text_utils import semantic_trim

    parts = str(tile_size).lower().split("x")
    vw, vh = int(parts[0]), int(parts[1])
    ratio_str = "16x9" if vw > vh else ("1x1" if vw == vh else "9x16")
    archetype_cycle = ("hero_metaphor", "comparison_split", "data_reveal", "seal_payoff")

    with tempfile.TemporaryDirectory(prefix="svs_opuscar_menu_") as td:
        td_p = Path(td)
        stage_dir = td_p / "stage"
        stage_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stage_src, stage_dir / "opuscar_stage.html")
        shutil.copytree(runtime_src, td_p / "opuscar_runtime", dirs_exist_ok=True)

        extra_chars: List[str] = [topic or "", "道印图档记讯数核心拆解留白呼吸对照结论重点"]
        batch_tasks: List[Dict[str, Any]] = []
        mp4_paths: List[Path] = []

        for idx, item in enumerate(items):
            comp_id = str(item.get("builtin_compositor") or "ink_wash_paper")
            copy_meta = _OPUSCAR_MATERIAL_CARD_COPY.get(comp_id, _OPUSCAR_MATERIAL_CARD_COPY["ink_wash_paper"])
            mat_title = str(copy_meta["title_cn"])
            sample_topic = (
                semantic_trim(topic, max_chars=7, min_chars=2, fallback=str(copy_meta["sample_topic"]))
                if topic
                else str(copy_meta["sample_topic"])
            )
            arch = archetype_cycle[idx % len(archetype_cycle)]

            # 每镜给足 4.0s（总 12.0s），保证主标题完整呈现 4-6 字不截断，且 4 格视觉原型各不相同
            seg_mid: Dict[str, Any] = {
                "text": mat_title if idx % 2 == 1 else sample_topic,
                "subline": str(copy_meta["feel_cn"])[:16],
                "visual_archetype": arch,
                "elements": (
                    ["常见直觉", "真实关键"] if arch == "comparison_split"
                    else (["3倍", "效率提升", "核心规律"] if arch == "data_reveal" else [mat_title, "留白聚焦"])
                ),
            }
            tr = build_treatment(
                topic=sample_topic,
                script_segments=[
                    {"text": sample_topic, "visual_archetype": "hero_metaphor", "elements": [mat_title, "主视觉"]},
                    seg_mid,
                    {"text": mat_title, "visual_archetype": "seal_payoff", "elements": [mat_title]},
                ],
                style_slug=str(item.get("slug") or comp_id),
                duration_sec=12.0,
            )
            # 按不同格位挑选最富视觉表现力的幕时间点（开场意象 / 正反对比 / 数字展开 / 落印收尾）
            shot_pick_idx = 0 if arch == "hero_metaphor" else (2 if arch == "seal_payoff" else 1)
            sh_ref = tr["shots"][min(shot_pick_idx, len(tr["shots"]) - 1)]
            pick_t = round((float(sh_ref["t_start"]) + float(sh_ref["t_end"])) * 0.54, 2)

            spec_name = f"tr_{idx}.json"
            write_json(stage_dir / spec_name, tr)
            extra_chars.append(str(tr.get("title") or ""))
            for sh in tr.get("shots") or []:
                extra_chars.append(str(sh.get("headline") or ""))
                extra_chars.append(str(sh.get("subline") or ""))
                for el in sh.get("elements") or []:
                    extra_chars.append(str(el))

            mp4_i = td_p / f"tile_{idx}.mp4"
            mp4_paths.append(mp4_i)
            batch_tasks.append({
                "projectDir": str(td_p),
                "page": "stage/opuscar_stage.html",
                "fps": 30,
                "size": f"{vw}x{vh}",
                "dur": float(tr.get("duration_sec") or 12.0),
                "from": pick_t,
                "frames": 1,
                "query": f"spec={spec_name}&style={comp_id}&ratio={ratio_str}&subs=0",
                "out": str(mp4_i),
                "workers": 1,
            })

        inject_stage_commercial_fonts(
            stage_dir,
            extra_text="".join(extra_chars),
            html_files=("opuscar_stage.html",),
        )
        batch_json = td_p / "menu_batch.json"
        write_json(batch_json, {"tasks": batch_tasks})

        cap_env = dict(os.environ)
        cap_env["FFMPEG_BIN"] = ffmpeg
        res = subprocess.run(
            [str(br["node_bin"]), str(capture_mjs), "--batch-json", str(batch_json)],
            capture_output=True,
            text=True,
            timeout=150,
            env=cap_env,
            check=False,
        )
        if res.returncode != 0:
            return None

        imgs: List[Any] = []
        for idx, mp4_i in enumerate(mp4_paths):
            if not mp4_i.is_file() or mp4_i.stat().st_size < 1024:
                return None
            png_i = td_p / f"tile_{idx}.png"
            r_ext = subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp4_i), "-frames:v", "1", str(png_i)],
                capture_output=True,
                check=False,
            )
            if r_ext.returncode != 0 or not png_i.is_file():
                return None
            with Image.open(png_i) as im:
                imgs.append(im.convert("RGB"))
        return imgs


def _draw_opuscar_pillow_tile(
    comp_id: str,
    width: int,
    height: int,
    headline: str,
    ui_font_path: Optional[str],
) -> Any:
    """无浏览器环境时的优雅降级：绘制 6 套物理材质专属高质感 Pillow 样卡（绝不报错、零黑话）。"""
    from PIL import Image, ImageDraw

    copy_meta = _OPUSCAR_MATERIAL_CARD_COPY.get(comp_id, _OPUSCAR_MATERIAL_CARD_COPY["ink_wash_paper"])
    pal = copy_meta["palette"]
    c_bg, c_fg, c_acc = pal[0], pal[1], pal[2]

    tile = Image.new("RGB", (width, height), c_bg)
    top_c = _mix_rgb(c_bg, (255, 255, 255), 0.08)
    bot_c = _mix_rgb(c_bg, c_fg, 0.12)
    _draw_vertical_gradient(tile, (0, 0, width, height), top_c, bot_c)
    draw = ImageDraw.Draw(tile, "RGBA")

    if comp_id == "blueprint_draft":
        for gx in range(0, width, 24):
            draw.line([(gx, 0), (gx, height)], fill=(120, 178, 240, 42), width=1)
        for gy in range(0, height, 24):
            draw.line([(0, gy), (width, gy)], fill=(120, 178, 240, 42), width=1)
        draw.rectangle((18, 24, width - 18, height - 24), outline=(*c_fg, 165), width=2)
        draw.ellipse((width // 2 - 58, int(height * 0.42), width // 2 + 58, int(height * 0.42) + 116), outline=(*c_acc, 220), width=3)
        draw.line([(28, int(height * 0.56)), (width - 28, int(height * 0.56))], fill=(*c_acc, 190), width=2)
    elif comp_id == "crt_phosphor":
        for gy in range(0, height, 6):
            draw.line([(0, gy), (width, gy)], fill=(0, 0, 0, 80), width=2)
        draw.rounded_rectangle((16, 22, width - 16, height - 22), radius=18, outline=(*c_fg, 150), width=2)
        pts = [(26 + i * 16, int(height * 0.56 + ((i % 4) - 1.5) * 26)) for i in range(max(4, (width - 52) // 16))]
        draw.line(pts, fill=(*c_fg, 225), width=3)
        draw.line([(26, int(height * 0.72)), (width - 26, int(height * 0.72))], fill=(*c_acc, 210), width=2)
    elif comp_id == "risograph_print":
        draw.ellipse((width // 2 - 64, int(height * 0.36), width // 2 + 44, int(height * 0.36) + 108), fill=(*c_fg, 125))
        draw.ellipse((width // 2 - 36, int(height * 0.40), width // 2 + 72, int(height * 0.40) + 108), fill=(*c_acc, 130))
        draw.rectangle((24, int(height * 0.70), width - 24, int(height * 0.70) + 12), fill=(242, 196, 54, 210))
    elif comp_id == "archive_lighttable":
        draw.rounded_rectangle((22, int(height * 0.34), width - 22, int(height * 0.68)), radius=8, fill=(255, 253, 248, 245), outline=(140, 136, 128, 220), width=2)
        draw.rectangle((36, int(height * 0.39), width - 36, int(height * 0.57)), fill=(72, 78, 88, 220))
        draw.ellipse((width - 82, int(height * 0.50), width - 26, int(height * 0.50) + 46), outline=(*c_acc, 235), width=3)
    elif comp_id == "watercolor_journal":
        draw.ellipse((24, int(height * 0.34), width - 40, int(height * 0.58)), fill=(*c_fg, 68))
        draw.ellipse((54, int(height * 0.46), width - 18, int(height * 0.68)), fill=(*c_acc, 72))
        draw.line([(28, int(height * 0.74)), (width - 28, int(height * 0.74))], fill=(92, 74, 58, 180), width=2)
    else:  # ink_wash_paper
        draw.ellipse((20, int(height * 0.36), width - 24, int(height * 0.62)), fill=(48, 44, 40, 52))
        draw.ellipse((46, int(height * 0.42), width - 48, int(height * 0.58)), fill=(32, 30, 28, 72))
        draw.rounded_rectangle((width - 62, int(height * 0.66), width - 24, int(height * 0.66) + 38), radius=4, fill=(*c_acc, 235))

    serif_p = find_commercial_font(["SourceHanSerifCN-Heavy.otf", "SourceHanSerifCN-Bold.otf"], verified_only=True) or ui_font_path
    use_font = serif_p if comp_id in ("ink_wash_paper", "watercolor_journal", "archive_lighttable") else ui_font_path
    f_hl, fit_hl = fit_text_line(draw, headline[:8] or str(copy_meta["title_cn"]), use_font, max_width=width - 32, max_size=26, min_size=15)
    draw.text((width // 2, int(height * 0.22)), fit_hl, font=f_hl, fill=(*c_fg, 245), anchor="mm")
    return tile


def render_opuscar_material_menu_card(
    out_path: Union[str, Path],
    topic: str = "",
    brief: Optional[Union[Dict[str, Any], Path, str]] = None,
    styles: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
    *,
    use_browser: bool = True,
) -> Dict[str, Any]:
    """生成高清 2×2 物理材质选风对比卡（优先真实 Headless Chrome WebGL2 渲染，无浏览器自动降级 Pillow 质感样卡）。"""
    from PIL import Image, ImageDraw

    brief_doc = _load_brief_obj(brief)
    picked, eff_topic, tone_cn = _resolve_opuscar_menu_items(topic=topic, brief_doc=brief_doc, styles=styles, limit=4)

    ui_font_path = find_commercial_font(
        ["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "SourceHanSerifCN-Bold.otf"],
        verified_only=True,
    )

    real_tiles: Optional[List[Any]] = None
    render_backend = "pillow_fallback"
    if use_browser:
        try:
            real_tiles = _render_opuscar_tiles_via_chrome(picked, topic=eff_topic, tile_size="540x960")
            if real_tiles and len(real_tiles) == len(picked):
                render_backend = "webgl2_chrome"
        except Exception as exc:
            print(f"[apply-style] [WARN] 无头浏览器实渲材质样卡降级为 Pillow 质感卡：{exc}")
            real_tiles = None

    W, H = 1080, 1440
    img = Image.new("RGB", (W, H), (16, 20, 28))
    draw = ImageDraw.Draw(img)

    title_text = "看图选一种顺眼的画面材质 · 10 秒挑定画风"
    if eff_topic:
        sub_text = f"已围绕「{eff_topic[:18]}」挑出 4 款差异质感 · 直接回复 A / B / C / D 即可定下"
    elif tone_cn:
        sub_text = f"已按「{tone_cn}」把最搭的材质放在 A 位 · 直接回复 A / B / C / D 即可定下"
    else:
        sub_text = "4 款截然不同的真实材质与配乐氛围 · 直接回复 A / B / C / D 即可，随时可换"

    rendered_texts: List[str] = [title_text, sub_text]

    # 顶部标题区
    draw.rectangle((0, 0, W, 136), fill=(22, 27, 38))
    draw.line([(0, 136), (W, 136)], fill=(52, 64, 88), width=2)
    f_title, title_fit = fit_text_line(draw, title_text, ui_font_path, max_width=W - 64, max_size=36, min_size=24)
    f_sub, sub_fit = fit_text_line(draw, sub_text, ui_font_path, max_width=W - 64, max_size=21, min_size=14)
    draw.text((32, 34), title_fit, font=f_title, fill=(248, 250, 252))
    draw.text((32, 88), sub_fit, font=f_sub, fill=(178, 194, 216))

    margin_x, margin_y = 28, 160
    gap_x, gap_y = 24, 24
    cell_w = (W - margin_x * 2 - gap_x) // 2
    cell_h = (H - margin_y - 36 - gap_y) // 2

    badge_colors = [
        (245, 197, 66),   # A：暖金
        (96, 165, 250),   # B：清蓝
        (52, 211, 153),   # C：青绿
        (244, 114, 182),  # D：柔粉
    ]

    styles_meta: List[Dict[str, Any]] = []
    for idx, entry in enumerate(picked[:4]):
        row, col = divmod(idx, 2)
        cx0 = margin_x + col * (cell_w + gap_x)
        cy0 = margin_y + row * (cell_h + gap_y)
        cx1 = cx0 + cell_w
        cy1 = cy0 + cell_h
        opt_letter = chr(65 + idx)
        comp_id = str(entry.get("builtin_compositor") or "ink_wash_paper")
        copy_meta = _OPUSCAR_MATERIAL_CARD_COPY.get(comp_id, _OPUSCAR_MATERIAL_CARD_COPY["ink_wash_paper"])
        is_top = idx == 0

        border_col = (245, 197, 66) if is_top else (54, 66, 90)
        draw.rounded_rectangle((cx0, cy0, cx1, cy1), radius=22, fill=(25, 31, 44), outline=border_col, width=3 if is_top else 2)

        # 顶部 A/B/C/D 徽章
        b_col = badge_colors[idx % len(badge_colors)]
        bx0, by0 = cx0 + 18, cy0 + 16
        draw.rounded_rectangle((bx0, by0, bx0 + 54, by0 + 42), radius=12, fill=b_col)
        f_badge = get_cached_font(ui_font_path, 28)
        draw.text((bx0 + 27, by0 + 21), opt_letter, font=f_badge, fill=(18, 22, 30), anchor="mm")

        if is_top:
            rec_txt = "最搭你这次主题"
            rendered_texts.append(rec_txt)
            f_rec = get_cached_font(ui_font_path, 17)
            rw = int(draw.textlength(rec_txt, font=f_rec)) + 24
            draw.rounded_rectangle((bx0 + 66, by0 + 5, bx0 + 66 + rw, by0 + 37), radius=16, fill=(245, 197, 66))
            draw.text((bx0 + 66 + rw // 2, by0 + 21), rec_txt, font=f_rec, fill=(22, 24, 30), anchor="mm")
        else:
            opt_lbl = f"方案 {opt_letter}"
            rendered_texts.append(opt_lbl)
            f_rec = get_cached_font(ui_font_path, 18)
            draw.text((bx0 + 68, by0 + 21), opt_lbl, font=f_rec, fill=(162, 178, 200), anchor="lm")

        # 左侧 9:16 实渲物理材质样帧（226×402）
        pw, ph = 226, 402
        px0, py0 = cx0 + 18, cy0 + 68
        if real_tiles is not None and idx < len(real_tiles):
            tile_img = real_tiles[idx].resize((pw, ph), Image.Resampling.LANCZOS)
        else:
            tile_img = _draw_opuscar_pillow_tile(
                comp_id,
                pw,
                ph,
                headline=eff_topic[:8] if eff_topic else str(copy_meta["sample_topic"]),
                ui_font_path=ui_font_path,
            )

        mask = Image.new("L", (pw, ph), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, pw - 1, ph - 1), radius=16, fill=255)
        img.paste(tile_img.convert("RGB"), (px0, py0), mask)
        draw.rounded_rectangle((px0, py0, px0 + pw - 1, py0 + ph - 1), radius=16, outline=(102, 118, 144), width=2)

        # 右侧大白话特点与体感说明
        rx0 = px0 + pw + 16
        rx1 = cx1 - 18
        rw_avail = max(80, rx1 - rx0)
        ry = py0 + 4

        mat_title = str(copy_meta["title_cn"])
        rendered_texts.append(mat_title)
        f_mname, mname_fit = fit_text_line(draw, mat_title, ui_font_path, max_width=rw_avail, max_size=26, min_size=18)
        draw.text((rx0, ry), mname_fit, font=f_mname, fill=(250, 251, 253))
        ry += 40

        f_tag = get_cached_font(ui_font_path, 16)
        for tg in copy_meta["tags"]:
            rendered_texts.append(tg)
            tw = min(rw_avail, int(draw.textlength(tg, font=f_tag)) + 20)
            draw.rounded_rectangle((rx0, ry, rx0 + tw, ry + 30), radius=10, fill=(38, 48, 68), outline=(74, 92, 122), width=1)
            draw.text((rx0 + 10, ry + 15), tg, font=f_tag, fill=(228, 236, 248), anchor="lm")
            ry += 38

        ry += 8
        feel_txt = str(copy_meta["feel_cn"])
        rendered_texts.append(feel_txt)
        f_feel = get_cached_font(ui_font_path, 16)
        for ln in _wrap_cn_text_clean(draw, feel_txt, f_feel, rw_avail, max_lines=5):
            draw.text((rx0, ry), ln, font=f_feel, fill=(196, 210, 228))
            ry += 26

        # 卡片底部：适合什么内容 + 声音氛围（填满空间且大白话清晰可读）
        fit_txt = str(copy_meta["fit_for"])
        sound_txt = str(copy_meta.get("sound_cn") or "")
        rendered_texts.extend([fit_txt, sound_txt])
        ny = py0 + ph + 16
        f_fit = get_cached_font(ui_font_path, 18)
        for ln in _wrap_cn_text_clean(draw, fit_txt, f_fit, cell_w - 36, max_lines=2):
            draw.text((cx0 + 18, ny), ln, font=f_fit, fill=(242, 246, 252))
            ny += 28
        if sound_txt and ny < cy1 - 22:
            ny += 4
            f_snd = get_cached_font(ui_font_path, 15)
            for ln in _wrap_cn_text_clean(draw, sound_txt, f_snd, cell_w - 36, max_lines=2):
                draw.text((cx0 + 18, ny), ln, font=f_snd, fill=(154, 172, 196))
                ny += 22

        styles_meta.append({
            "option": opt_letter,
            "slug": str(entry.get("slug") or comp_id),
            "compositor_id": comp_id,
            "title_cn": mat_title,
            "tags": list(copy_meta["tags"]),
            "fit_for": fit_txt,
            "feel_cn": feel_txt,
            "recommended_top": is_top,
        })

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_p, format="JPEG", quality=92, optimize=True)
    print(
        f"[apply-style] 2×2 物理材质对比卡已生成 ({W}x{H}, {len(styles_meta)} 款, {render_backend}) -> {out_p}"
    )
    return {
        "ok": True,
        "output_jpg": str(out_p),
        "width": W,
        "height": H,
        "render_backend": render_backend,
        "topic": eff_topic,
        "brief_tone": tone_cn or None,
        "styles": styles_meta,
        "rendered_texts": rendered_texts,
    }


def search_opuscar_catalog(
    query: str,
    *,
    limit: int = 10,
    my_styles_override: Optional[Union[str, Path]] = None,
    byol_home_override: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """检索全部 99 款美学契约离线索引及本机 ~/lemo-my-styles/ 自建风格。"""
    from opuscar_bridge import COMPOSITOR_PROFILES, detect_byol_library, search_styles

    byol = detect_byol_library(
        home_override=byol_home_override,
        my_styles_override=my_styles_override,
    )
    hits = search_styles(
        query,
        limit=limit,
        include_my_styles=True,
        my_styles_override=my_styles_override,
    )
    enriched: List[Dict[str, Any]] = []
    for item in hits:
        comp_id = str(item.get("builtin_compositor") or "archive_lighttable")
        prof = COMPOSITOR_PROFILES.get(comp_id, COMPOSITOR_PROFILES["archive_lighttable"])
        enriched.append({
            **item,
            "compositor_label_cn": str(prof["label_cn"]),
            "cadence_fps": int(prof["cadence_fps"]),
        })
    return {
        "query": str(query),
        "count": len(enriched),
        "byol": byol,
        "styles": enriched,
    }


def bg_slab_hex(bp: Dict[str, Any]) -> str:
    """把蓝图里的 rgba 底条色换成色相相近的实色，供样本 CSS 用。"""
    raw = str(bp.get("bg_slab") or "")
    m = raw.replace(" ", "").lower()
    if m.startswith("rgba(") and m.endswith(")"):
        parts = m[5:-1].split(",")
        if len(parts) >= 3:
            def h(x: str) -> int:
                try:
                    return max(0, min(255, int(round(float(x)))))
                except Exception:
                    return 0
            return "#%02X%02X%02X" % (h(parts[0]), h(parts[1]), h(parts[2]))
    if raw.startswith("#"):
        return raw
    return "rgba(20,24,28,0.86)"


def quote_font_family(sub: Dict[str, Any]) -> str:
    fam = str(sub.get("font_family") or "sans-serif")
    return f"'{fam}', 'PingFang SC', sans-serif"


def _sub_lines(max_chars: int, count: int = 3) -> List[str]:
    """按该风格实测字数上限切样板字幕行：只用中性示范文案，不带任何源片原文。"""
    n = max(6, min(int(max_chars or 14), 48))
    seeds = [
        "这一套样板只演示字幕排版节奏",
        "字号描边底框按源实测逐套校准",
        "插入画面与花字位置照原版走",
        "示范文案不承载任何真实内容",
    ]
    return [seeds[i % len(seeds)][:n] for i in range(count)]


def export_hyperframes_html(
    lib: Dict[str, Any],
    style_id: str,
    out_html: Path,
    duration_sec: float = 15.0,
    title: Optional[str] = None,
) -> Path:
    """按单套风格的真实实测参数生成 HyperFrames 样板（非通用标题+一行字幕）。

    样板元素全部由风格库派生：巨字 hook、顶栏、画中画占位、字幕底框与字数上限、
    描边/阴影、配色与调色近似，逐套不同；不写任何 STYLE-XX 徽标，不引外部 CDN。
    """
    entry = get_style_entry(lib, style_id)
    sub = entry.get("subtitle_spec") or {}
    color = entry.get("color_and_lut") or {}
    pack = entry.get("packaging_techniques") or {}
    bp = entry.get("visual_blueprint") or {}
    giant = entry.get("giant_text_spec") or {}
    pip = entry.get("pip_composition_spec") or {}
    palette = color.get("top5_palette_hex") or ["#111827", "#38BDF8", "#FFFFFF", "#FACC15", "#E5E7EB"]
    bg_hex = palette[0] if palette else "#111827"
    accent_hex = palette[1] if len(palette) > 1 else "#FACC15"
    third_hex = palette[2] if len(palette) > 2 else "#FFFFFF"

    dur = max(2.0, float(duration_sec))
    if out_html.suffix.lower() != ".html":
        out_html = out_html / "index.html"
    out_html.parent.mkdir(parents=True, exist_ok=True)
    safe_title = html.escape(str(title or entry.get("style_name_cn") or "核心视觉样板"))

    y_px = min(1560, max(900, int(sub.get("safe_y_px_1080x1920") or 1340)))
    font_sz = max(36, int(sub.get("font_size_1080p_px") or 58))
    pri_col = str(sub.get("primary_color") or "#FFFFFF")
    kw_col = str(sub.get("keyword_color") or accent_hex)
    stroke_col = str(sub.get("stroke_color") or "#0D1117")
    stroke_w = int(sub.get("stroke_width") or 0)
    stroke_css = "0px" if stroke_w <= 0 else f"{max(1, min(20, round(stroke_w * 2.0)))}px {stroke_col}"
    shadow = bool(sub.get("shadow"))
    shadow_off = sub.get("shadow_offset") or [2, 3]
    shadow_css = (
        f"text-shadow:{shadow_off[0] * 3}px {shadow_off[1] * 3}px 6px {sub.get('shadow_color') or '#000000C8'};"
        if shadow else "text-shadow:none;"
    )
    max_chars = int(sub.get("max_chars_per_line") or 14)
    bg_alpha = float(sub.get("bg_box_alpha") or 0.0)
    bg_ratio = float(sub.get("bg_ratio_measured") or 0.0)
    bg_color = str(sub.get("bg_box_color") or bg_slab_hex(bp))
    bg_radius = float(sub.get("bg_radius") or 0.0)
    bg_shape = str(sub.get("bg_shape") or "square")
    pad_y = 12 if bg_ratio > 0 else 0
    pad_x = 26 if bg_ratio > 0 else 0
    box_css = (
        f"background:{bg_color}; border-radius:{'999px' if bg_shape == 'capsule' else f'{max(0.0, bg_radius) * 3:.0f}px'};"
        f" padding:{pad_y}px {pad_x}px; display:inline-block;"
        if bg_ratio > 0.01 or bg_alpha > 0.01 else "background:transparent; padding:0;"
    )

    giant_fs = int(giant.get("font_size_px") or 128)
    giant_fg = str(giant.get("fg_hex") or third_hex)
    giant_accent = str(giant.get("accent_hex") or accent_hex)
    giant_stroke_w = int(giant.get("stroke_width") or 0)
    giant_stroke = "none" if giant_stroke_w <= 0 else f"{max(1, min(26, round(giant_stroke_w * 2.0)))}px {giant.get('stroke_hex') or '#000000'}"
    giant_tag = str(giant.get("tag_label") or "")
    giant_on = (int(pack.get("giant_impact_count") or 0) > 0) or (entry.get("display_text_spec") or {}).get("count")
    topbar_on = bool(pack.get("persistent_top_bar") or bp.get("persistent_top_bar"))
    quote_on = bool(pack.get("quote_citation_card"))
    pip_mode = str(pip.get("mode") or pack.get("pip_mode") or "none")
    pip_on = pip_mode not in ("none", "", "None")
    tilt = float(bp.get("tilt_deg") or 0)
    anim_mode = str(bp.get("anim_mode") or "none")
    entry_anim = str(bp.get("entry_anim") or "none")
    css_filter = str(color.get("css_filter_approx") or "")

    hook_sec = min(3.4, max(1.2, dur * 0.24))
    tail_sec = min(2.6, max(1.0, dur * 0.18))
    body_start = hook_sec
    body_end = max(body_start + 1.0, dur - tail_sec)
    lines = _sub_lines(max_chars, 3)
    step = (body_end - body_start) / 3.0

    caption_divs = []
    for i, text in enumerate(lines):
        st = body_start + step * i
        body_html = html.escape(text)
        if len(text) >= 4:
            cut = max(1, len(text) // 2)
            body_html = f'{html.escape(text[:cut])}<span class="kw">{html.escape(text[cut:])}</span>'
        caption_divs.append(
            f'    <div id="sample-caption-{i + 1}" class="clip cap" data-start="{st:.4f}" '
            f'data-duration="{step:.4f}" data-track-index="3"><span class="cap-box">{body_html}</span></div>'
        )

    pip_css = ""
    pip_div = ""
    if pip_on:
        pr = 999 if "circle" in pip_mode else 28
        pw, ph = (420, 420) if "circle" in pip_mode else (380, 500)
        right, top = (60, 180)
        pip_css = (
            f"    .pip {{ position:absolute; right:{right}px; top:{top}px; width:{pw}px; height:{ph}px;"
            f" border-radius:{pr}px; background:{bp.get('bg_slab') or bg_hex}; border:{6}px solid {accent_hex};"
            f" box-shadow:0 18px 48px rgba(0,0,0,.55); overflow:hidden; }}"
        )
        pip_div = (
            f'    <div id="sample-pip" class="clip pip" data-start="0" data-duration="{dur:.4f}" '
            f'data-track-index="2" data-pip-mode="{html.escape(pip_mode)}"></div>'
        )

    topbar_div = ""
    if topbar_on:
        topbar_div = (
            f'    <div id="sample-topbar" class="clip topbar" data-start="0" data-duration="{dur:.4f}" '
            f'data-track-index="1"></div>'
        )

    giant_div = ""
    if giant_on:
        tag_html = f'<span class="g-tag">{html.escape(giant_tag)}</span>' if giant_tag else ""
        giant_div = (
            f'    <div id="sample-giant" class="clip giant" data-start="0" data-duration="{hook_sec:.4f}" '
            f'data-track-index="1" data-anim="{html.escape(entry_anim)}">'
            f'<span class="g-main">{safe_title.split("·")[0].strip() or safe_title}</span>{tag_html}</div>'
        )

    tail_div = ""
    if quote_on or giant_on:
        tail_div = (
            f'    <div id="sample-endcard" class="clip endcard" data-start="{body_end:.4f}" '
            f'data-duration="{max(0.6, dur - body_end):.4f}" data-track-index="1">'
            f'<span class="e-bar"></span><span>{safe_title}</span></div>'
        )

    html_doc = "\n".join([
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '  <meta charset="utf-8" />',
        f"  <title>{safe_title}</title>",
        "  <style>",
        f"    html, body {{ margin:0; padding:0; width:{CANVAS_WIDTH}px; height:{CANVAS_HEIGHT}px; overflow:hidden; background:{bg_hex}; }}",
        f"    #main {{ position:relative; width:{CANVAS_WIDTH}px; height:{CANVAS_HEIGHT}px; font-family:{quote_font_family(sub)}; filter:{css_filter or 'none'}; }}",
        *([f"    .topbar {{ position:absolute; left:0; right:0; top:0; height:96px; background:{bg_slab_hex(bp)}; border-bottom:6px solid {accent_hex}; }}"] if topbar_on else []),
        f"    .giant {{ position:absolute; left:64px; right:64px; top:190px; transform:rotate({tilt}deg); line-height:1.08; }}",
        f"    .g-main {{ display:block; font-size:{giant_fs}px; font-weight:900; color:{giant_fg}; -webkit-text-stroke:{giant_stroke}; paint-order:stroke fill; }}",
        f"    .g-tag {{ display:inline-block; margin-top:22px; padding:8px 22px; font-size:44px; font-weight:800; color:#FFFFFF; background:{giant_accent}; border-radius:8px; }}",
        pip_css,
        f"    .cap {{ position:absolute; left:0; right:0; top:{y_px}px; text-align:center; }}",
        f"    .cap-box {{ {box_css} font-size:{font_sz}px; font-weight:800; color:{pri_col}; -webkit-text-stroke:{stroke_css}; paint-order:stroke fill; {shadow_css} max-width:{int(sub.get('symmetry_max_width_px') or 640)}px; }}",
        f"    .kw {{ color:{kw_col}; }}",
        f"    .endcard {{ position:absolute; left:80px; right:80px; bottom:220px; color:{pri_col}; font-size:{max(40, font_sz - 6)}px; font-weight:800; {shadow_css} }}",
        f"    .e-bar {{ display:block; width:132px; height:12px; border-radius:6px; background:{accent_hex}; margin-bottom:20px; }}",
        "  </style>",
        "</head>",
        "<body>",
        f'<div id="main" data-composition-id="main" data-no-timeline data-start="0" data-duration="{dur:.4f}" data-fps="{DEFAULT_FPS}" data-width="{CANVAS_WIDTH}" data-height="{CANVAS_HEIGHT}" data-anim-mode="{html.escape(anim_mode)}" data-bg-shape="{html.escape(bg_shape)}" data-max-chars="{max_chars}">',
        topbar_div,
        giant_div,
        pip_div,
        *caption_divs,
        tail_div,
        "</div>",
        "</body>",
        "</html>",
    ])
    html_doc = "\n".join([d for d in html_doc.split("\n") if d.strip()]) + "\n"
    out_html.write_text(html_doc, encoding="utf-8")
    if out_html.name == "index.html":
        config = out_html.parent / "hyperframes.json"
        if not config.exists():
            write_json(config, {"media": {"autoProxy": True}})
        from export_hyperframes import attach_hyperframes_launchers

        attach_hyperframes_launchers(out_html.parent)
    print(f"[apply-style] HyperFrames 样板 HTML 已导出 -> {out_html}")
    return out_html


def apply_to_pipeline(lib: Dict[str, Any], style_id: str, pipeline_dir: Path) -> Path:
    """将风格参数写入 pipeline_dir/style_spectrum_applied.json，绝不修改全局 assets/。"""
    entry = get_style_entry(lib, style_id)
    rt = resolve_style_runtime_config(style_id)
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    out = pipeline_dir / "style_spectrum_applied.json"
    write_json(out, {
        "style_id": style_id,
        "style_name_cn": entry.get("style_name_cn"),
        "archetype_id": entry.get("archetype_id"),
        "recommended_track": rt["recommended_track"],
        "subtitle_template": rt["subtitle_template"],
        "lut_file": rt["lut_file"],
        "lut_path": rt["lut_path"],
        "j_cut_frames": rt["j_cut_frames"],
        "target_fps": rt["target_fps"],
        "beat_bpm": rt["beat_bpm"],
        "color_and_lut": entry.get("color_and_lut"),
        "subtitle_spec": entry.get("subtitle_spec"),
        "transition_and_packaging": entry.get("transition_and_packaging"),
        "opening_structure": entry.get("opening_structure"),
        "title_cover_layout": rt["title_cover_layout"],
        "subtitle_symmetry_lock": entry.get("subtitle_symmetry_lock"),
        "broll_overlay_ratio_target": entry.get("broll_overlay_ratio_target"),
        "broll_ambient_sound_policy": entry.get("broll_ambient_sound_policy"),
        "dual_bgm_structure": entry.get("dual_bgm_structure"),
        "multi_zone_flower_spec": entry.get("multi_zone_flower_spec"),
        "packaging_techniques": entry.get("packaging_techniques"),
        "pip_composition_spec": entry.get("pip_composition_spec"),
        "visual_blueprint": entry.get("visual_blueprint"),
        "requires_aroll": entry.get("requires_aroll", "optional"),
        "allow_explainer_pip": entry.get("allow_explainer_pip", False),
        "giant_text_spec": entry.get("giant_text_spec"),
        "audio_and_sfx": entry.get("audio_and_sfx"),
        "shot_distribution": entry.get("shot_distribution"),
        "beat_alignment": entry.get("beat_alignment"),
        "commercial_safe_font": entry.get("commercial_safe_font"),
        "source_jianying_font": entry.get("source_jianying_font"),
        "plain_cn_pitch": entry.get("plain_cn_pitch"),
        "whitebox_source": entry.get("whitebox_source"),
    })
    print(f"[apply-style] 已应用 {style_id} ({entry.get('style_name_cn')}) -> {out}")
    return out


def filter_styles_by_aroll(lib: Dict[str, Any], has_aroll: bool) -> List[Dict[str, Any]]:
    """按有无出镜口播素材智能筛出适配模板（实测 #15：无出镜时主推无需口播的全空镜/图文/画框模板）。"""
    styles = list(lib.get("styles") or [])
    if has_aroll:
        return styles
    return [s for s in styles if _is_faceless_eligible(s)]


def apply_full_visual_refresh(
    lib: Dict[str, Any],
    style_id: str,
    pipeline_dir: Path,
    keep_edl: bool = True,
    no_flower_text: bool = False,
) -> Dict[str, Any]:
    """
    一键切换视觉风格并真正刷完下游文件（根治实测 #6 只写 JSON 不联动 + #7 换风格不丢人工 EDL/花字）：
    保留 03_audio_events 与（keep_edl=True 时的）04_edl.json 选镜，刷新 step5/step6/step7/step9。
    """
    apply_to_pipeline(lib, style_id, pipeline_dir)
    rt = resolve_style_runtime_config(style_id)
    track = str(rt.get("recommended_track") or "store")
    edl_p = pipeline_dir / "04_edl.json"
    if edl_p.is_file():
        edl = read_json(edl_p)
        edl["style_id"] = style_id
        if keep_edl:
            entry = get_style_entry(lib, style_id)
            pip_spec = entry.get("pip_composition_spec") or {"mode": "none"}
            pip_mode = str(pip_spec.get("mode") or "none")
            edl["pip_mode"] = pip_mode
            for c in edl.get("clips") or []:
                if pip_mode in ("", "none"):
                    c.pop("pip_layout", None)
                elif pip_spec.get("single_source"):
                    c["pip_layout"] = {**pip_spec, "mode": pip_mode, "single_source": True}
        write_json(edl_p, edl)
    refreshed: List[str] = ["style_spectrum_applied.json"]
    if (pipeline_dir / "03_audio_events.json").is_file() and edl_p.is_file():
        from step5_subtitles import run_step5
        from step6_packaging import run_step6
        from step7_color_grade import run_step7
        from step9_title_cover import run_step9

        run_step5(pipeline_dir, track=track, template_id=rt["subtitle_template"])
        refreshed.append("05_subtitles.json")
        run_step6(pipeline_dir, style_id=style_id, no_flower_text=no_flower_text, keep_manual_texts=keep_edl)
        refreshed.append("06_packaging.json")
        run_step7(pipeline_dir, track=track, lut_name=rt["lut_file"], style_id=style_id)
        refreshed.append("07_color_plan.json")
        if (pipeline_dir / "01_manifest.json").is_file():
            run_step9(pipeline_dir, track=track, style_id=style_id)
            refreshed.append("09_title_cover.json")
    print(f"[apply-style] 全视觉层联动刷新完成 ({style_id}, keep_edl={keep_edl}) -> {refreshed}")
    return {"style_id": style_id, "keep_edl": keep_edl, "refreshed": refreshed}


def main() -> None:
    parser = argparse.ArgumentParser(description="应用「风格谱」至流水线、生成 2×2 物理材质对比卡或导出 HyperFrames 样板")
    parser.add_argument("--list", action="store_true", help="列出全部风格谱")
    parser.add_argument("--menu", choices=["store", "creator"], help="按人群与出镜条件现算 4 款大白话点单菜单")
    parser.add_argument("--menu-card", help="输出纯 Pillow 2×2「看图选风格」高清对比卡 JPEG 路径")
    parser.add_argument("--opuscar-menu-card", help="输出 2×2 真渲染物理材质选风对比卡 JPEG 路径（无浏览器自动优雅降级）")
    parser.add_argument("--topic", default="", help="搭配 --opuscar-menu-card 传入视频话题关键词以智能推荐 4 款材质")
    parser.add_argument("--opuscar-search", default=None, metavar="QUERY", help="检索全部 99 款美学契约离线索引及本机自建风格")
    parser.add_argument("--my-styles", default=None, help="可选覆盖本机自建风格目录（默认 ~/lemo-my-styles）")
    parser.add_argument("--limit", type=int, default=10, help="搭配 --opuscar-search 返回条数上限（默认 10）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="搭配 --opuscar-search / --opuscar-menu-card 输出 JSON")
    parser.add_argument("--brief", help="可选：00_creative_brief.json 路径，按语气把最契合款置顶为选 A")
    parser.add_argument("--has-aroll", choices=["auto", "yes", "no"], default="auto", help="按有无出镜素材过滤推荐模板")
    parser.add_argument("--style-id", help="风格 ID（如 style_01）")
    parser.add_argument("--apply-pipeline", help="目标流水线目录")
    parser.add_argument("--apply-full", action="store_true", help="写入风格并立即联动刷新 step5/6/7/9 使换装真正生效")
    parser.add_argument("--keep-edl", action="store_true", help="与 --apply-full 搭配：保留已有 EDL 选镜与花字文案，只换视觉样式")
    parser.add_argument("--no-flower-text", action="store_true", help="与 --apply-full 搭配：关闭自动花字")
    parser.add_argument("--export-hyperframes", help="导出 HyperFrames HTML 目录或文件路径")
    parser.add_argument("--duration", type=float, default=15.0, help="样板时长（秒）")
    parser.add_argument("--title", default=None, help="样板标题（默认取该风格的 style_name_cn）")
    parser.add_argument("--print-config", action="store_true", help="打印运行时 JSON 配置")
    args = parser.parse_args()

    brief_doc = _load_brief_obj(args.brief)
    if args.opuscar_search is not None:
        res_s = search_opuscar_catalog(
            args.opuscar_search,
            limit=max(1, int(args.limit)),
            my_styles_override=args.my_styles,
        )
        if args.as_json:
            print(json.dumps(res_s, ensure_ascii=False, indent=2))
        else:
            byol = res_s["byol"]
            print(
                f"[物理材质检索] 关键词「{args.opuscar_search}」共命中 {res_s['count']} 款美学契约"
                f"（本地自建风格 {byol['my_styles_count']} 款 · 外部 BYOL {'已连接' if byol['available'] else '未安装，自动走仓内 6 套物理材质直出'}）"
            )
            for idx, item in enumerate(res_s["styles"], 1):
                src_cn = "本地自建" if item.get("source") == "my_styles" else f"索引 #{item.get('num', '-')}"
                print(
                    f"  {idx}. {item.get('cn')} ({item.get('slug')}) [{src_cn}] "
                    f"-> 内置材质：{item.get('compositor_label_cn')} ({item.get('builtin_compositor')})"
                )
        return

    if args.opuscar_menu_card:
        res_m = render_opuscar_material_menu_card(
            Path(args.opuscar_menu_card),
            topic=args.topic,
            brief=brief_doc,
        )
        if args.as_json:
            print(json.dumps(res_m, ensure_ascii=False, indent=2))
        else:
            for item in res_m["styles"]:
                tag_str = " · ".join(item["tags"])
                print(f"  选 {item['option']} · {item['title_cn']} ({item['slug']}) [{tag_str}] — {item['fit_for']}")
        return

    lib = load_library()
    brief_face_mode = str(((brief_doc or {}).get("duration_and_face") or {}).get("face_mode") or "").strip().lower()
    if args.has_aroll == "no":
        eff_has_aroll = False
    elif args.has_aroll == "yes":
        eff_has_aroll = True
    else:
        eff_has_aroll = brief_face_mode != "faceless"

    if args.menu or args.menu_card:
        eff_track = args.menu
        if not eff_track:
            brief_track = str((brief_doc or {}).get("track") or "").strip().lower()
            if brief_track in ("store", "creator"):
                eff_track = brief_track
            else:
                goal = str((brief_doc or {}).get("goal") or "").strip().lower()
                eff_track = "creator" if goal in ("creator_growth", "trust_edu") else "store"
        if args.menu:
            print_style_menu(lib, eff_track, has_aroll=eff_has_aroll, brief=brief_doc)
        if args.menu_card:
            render_style_menu_card(lib, eff_track, Path(args.menu_card), has_aroll=eff_has_aroll, brief=brief_doc)
        return
    if args.list:
        if not eff_has_aroll:
            filtered = {**lib, "styles": filter_styles_by_aroll(lib, has_aroll=False)}
            print(f"[apply-style] 无出镜素材模式：为你筛出 {len(filtered['styles'])} 套纯空镜/画框适配风格")
            list_styles(filtered)
        else:
            list_styles(lib)
        return
    if not args.style_id:
        parser.error("请指定 --style-id 或使用 --list")

    if args.print_config:
        print(json.dumps(resolve_style_runtime_config(args.style_id), ensure_ascii=False, indent=2))
    if args.apply_pipeline:
        if args.apply_full:
            apply_full_visual_refresh(
                lib, args.style_id, Path(args.apply_pipeline),
                keep_edl=args.keep_edl, no_flower_text=args.no_flower_text,
            )
        else:
            apply_to_pipeline(lib, args.style_id, Path(args.apply_pipeline))
    if args.export_hyperframes:
        export_hyperframes_html(
            lib, args.style_id, Path(args.export_hyperframes),
            duration_sec=args.duration, title=args.title,
        )


if __name__ == "__main__":
    main()
