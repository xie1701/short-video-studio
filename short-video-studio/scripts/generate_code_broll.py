#!/usr/bin/env python3
"""
[素材获取：风格谱同步代码叙事补镜引擎]
当实拍镜头不足时，通过 Pillow 矢量绘图 + FFmpeg rawvideo pipe:0 直推流 + 尾帧 bytes 复用，
高速输出 1080x1920 @ 30fps CFR (BT.709/TV) 的风格化叙事视频片段：
- kinetic_text / data_chart / flow_diagram / proportion / day_night / chips / versus
特性：
1. 自动加载风格谱色板与语域保护 (warm_food / craft_paper / dark_tech)。
2. 全部主副标题由 Pillow textbbox 动态缩字与限制宽度，100% 保证不冲出 SAFE_ZONE["x_max"]。
3. data_chart 按输入数值或 unit 字段按实标单位（拒绝把金额硬拼成 %）。
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    ASSETS_DIR,
    BT709_FFMPEG_ARGS,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    SAFE_ZONE,
    SCRIPTS_DIR,
    contrast_ratio,
    detect_browser_renderer,
    find_bin,
    find_commercial_font,
    fit_text_line,
    get_cached_font,
    hex_to_rgba,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    write_json,
)
from motion_html_renderer import OPUS_PRESET_IDS, OPUS_STYLES_SRC, normalize_opus_style
from opuscar_bridge import (
    COMPOSITOR_PROFILES as OPUSCAR_COMPOSITOR_PROFILES,
    recommend_styles as opuscar_recommend_styles,
    resolve_style_contract as opuscar_resolve_style_contract,
)
from physical_audio_engine import (
    master_audio_true_peak_safe,
    normalize_material_id as opuscar_normalize_material_id,
    synthesize_soundscape as opuscar_synthesize_soundscape,
)
from platform_probe import fps_mode_args

OPUSCAR_RUNTIME_DIR = ASSETS_DIR / "opuscar_runtime"
RECOMMENDED_VISUAL_ENGINE = "opuscar"
VALID_VISUAL_ENGINES = ("legacy", "opuscar")


OPUS_PRESET_PALETTES: Dict[str, Dict[str, Any]] = {
    "ink_wash": {
        "archetype_id": "opus_ink_wash",
        "visual_preset": "ink_wash",
        "bg_hex": "#F2ECDE",
        "card_bg_hex": "#FCF9F0",
        "grid_hex": "#E3DAC5",
        "title_hex": "#181816",
        "sub_hex": "#545047",
        "accent_hex": "#B02E22",
        "accent2_hex": "#2A2926",
        "badge_text_hex": "#FFFFFF",
        "border_hex": "#C8BEA8",
        "card_radius": "10px",
        "font_candidates": ["SourceHanSerifCN-Heavy.otf", "SourceHanSerifCN-Bold.otf"],
        "is_light": True,
    },
    "swiss_motion": {
        "archetype_id": "opus_swiss_motion",
        "visual_preset": "swiss_motion",
        "bg_hex": "#EAE9E5",
        "card_bg_hex": "#FFFFFF",
        "grid_hex": "#D5D4CF",
        "title_hex": "#111111",
        "sub_hex": "#52525B",
        "accent_hex": "#E30613",
        "accent2_hex": "#111111",
        "badge_text_hex": "#FFFFFF",
        "border_hex": "#111111",
        "card_radius": "2px",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf"],
        "is_light": True,
    },
    "briefing_board": {
        "archetype_id": "opus_briefing_board",
        "visual_preset": "briefing_board",
        "bg_hex": "#EEF1F4",
        "card_bg_hex": "#FFFFFF",
        "grid_hex": "#DCE3EC",
        "title_hex": "#1F242D",
        "sub_hex": "#4B5563",
        "accent_hex": "#1D4ED8",
        "accent2_hex": "#DC2626",
        "badge_text_hex": "#FFFFFF",
        "border_hex": "#B8C4D4",
        "card_radius": "14px",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf"],
        "is_light": True,
    },
    "sketchnote": {
        "archetype_id": "opus_sketchnote",
        "visual_preset": "sketchnote",
        "bg_hex": "#FBFAF6",
        "card_bg_hex": "#FFFFFF",
        "grid_hex": "#EAE4D7",
        "title_hex": "#1E1E22",
        "sub_hex": "#5B5852",
        "accent_hex": "#FFCD28",
        "accent2_hex": "#52525B",
        "badge_text_hex": "#1E1E22",
        "border_hex": "#1E1E22",
        "card_radius": "16px",
        "font_candidates": ["SmileySans-Oblique.ttf", "AlimamaShuHeiTi-Bold.otf"],
        "is_light": True,
    },
    "blueprint": {
        "archetype_id": "opus_blueprint",
        "visual_preset": "blueprint",
        "bg_hex": "#18336B",
        "card_bg_hex": "#1E3F80",
        "grid_hex": "#2D58A8",
        "title_hex": "#E7F0F9",
        "sub_hex": "#B8D0EA",
        "accent_hex": "#E7F0F9",
        "accent2_hex": "#E11D48",
        "badge_text_hex": "#13295A",
        "border_hex": "#6B95CE",
        "card_radius": "6px",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf"],
        "is_light": False,
    },
    "archive_lighttable": {
        "archetype_id": "opus_archive_lighttable",
        "visual_preset": "archive_lighttable",
        "bg_hex": "#F4F7FA",
        "card_bg_hex": "#FFFFFF",
        "grid_hex": "#DFE6EE",
        "title_hex": "#15171A",
        "sub_hex": "#4E5663",
        "accent_hex": "#FF5A1F",
        "accent2_hex": "#15171A",
        "badge_text_hex": "#FFFFFF",
        "border_hex": "#CBD5E1",
        "card_radius": "10px",
        "font_candidates": ["SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"],
        "is_light": True,
    },
    "dataviz_card": {
        "archetype_id": "opus_dataviz_card",
        "visual_preset": "dataviz_card",
        "bg_hex": "#FAF6EE",
        "card_bg_hex": "#FFFFFF",
        "grid_hex": "#EAE2D3",
        "title_hex": "#1C1917",
        "sub_hex": "#57534E",
        "accent_hex": "#2563EB",
        "accent2_hex": "#DC2626",
        "badge_text_hex": "#FFFFFF",
        "border_hex": "#D6CEC0",
        "card_radius": "14px",
        "font_candidates": ["SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"],
        "is_light": True,
    },
}


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def damped_spring(t: float, t0: float = 0.0, freq: float = 2.2, zeta: float = 0.58) -> float:
    """确定性闭式阻尼弹簧（纯时间函数，zeta<1 时带微过冲后自然收敛到 1.0）。"""
    x = float(t) - float(t0)
    if x <= 0.0:
        return 0.0
    if x > 2.5:
        return 1.0
    w = 2.0 * math.pi * float(freq)
    z = max(0.05, min(0.99, float(zeta)))
    wd = w * math.sqrt(max(1e-6, 1.0 - z * z))
    return 1.0 - math.exp(-z * w * x) * (math.cos(wd * x) + (z * w / wd) * math.sin(wd * x))


def stagger_progress(
    t: float,
    idx: int,
    base_t0: float = 0.12,
    step_sec: float = 0.10,
    freq: float = 2.2,
    zeta: float = 0.58,
) -> float:
    """多元素 2–5 帧交错阻尼弹簧进度。"""
    return damped_spring(t, t0=base_t0 + max(0, idx) * step_sec, freq=freq, zeta=zeta)


def check_chinese_read_hold(title: str, items: List[Dict[str, Any]], duration_sec: float) -> Dict[str, Any]:
    """校验视觉文字停顿时长是否满足中文 chars/4.5 + 1.5s 最低可读底线。"""
    chunks = [str(title or "")]
    for it in items[:4]:
        chunks.append(str(it.get("label") or ""))
    joined = "".join(chunks)
    cjk_n = sum(1 for c in joined if "\u4e00" <= c <= "\u9fff")
    other_n = sum(1 for c in joined if c.isalnum() and not ("\u4e00" <= c <= "\u9fff"))
    est_req = round(max(2.0, min(8.0, (cjk_n / 4.5) + (other_n / 15.0) + 1.2)), 2)
    ok = float(duration_sec) >= min(est_req, max(2.2, est_req * 0.72))
    return {"duration_sec": round(float(duration_sec), 2), "recommended_sec": est_req, "ok": ok}


def extract_clip_sequence(
    video_path: Path,
    out_dir: Path,
    start_sec: float = 0.0,
    duration_sec: float = 3.0,
    fps: int = DEFAULT_FPS,
    width: int = 720,
    height: int = 1280,
) -> List[Path]:
    """内嵌视频预抽 JPG 帧序列（禁在 HTML 无头抓帧时直接 seek <video>），确保毫秒精确逐帧绘制。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 预抽视频帧序列。")
    src = Path(video_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"视频资产不存在: {src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.jpg"):
        old.unlink(missing_ok=True)
    subprocess.run([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start_sec)):.4f}",
        "-t", f"{max(0.1, float(duration_sec)):.4f}",
        "-i", str(src),
        "-vf", f"fps={int(fps)},scale={int(width)}:{int(height)}:flags=lanczos",
        "-q:v", "3",
        str(out_dir / "%04d.jpg"),
    ], check=True)
    return sorted(out_dir.glob("*.jpg"))


def resolve_style_palette(
    style_id: Optional[str],
    track: str = "store",
    register: Optional[str] = None,
    prefer_dark: bool = False,
    visual_preset: Optional[str] = None,
) -> Dict[str, Any]:
    """根据视觉预设 / 视觉语域 (B6) / 风格谱 ID / 轨道返回专属排版色板与字体候选。"""
    norm_preset = normalize_opus_style(visual_preset)
    if norm_preset and norm_preset in OPUS_PRESET_PALETTES:
        return dict(OPUS_PRESET_PALETTES[norm_preset])
    if register == "warm_food" and not prefer_dark:
        return {
            "archetype_id": "register_warm_food",
            "bg_hex": "#FAF4E8",
            "card_bg_hex": "#FFFFFF",
            "grid_hex": "#EDE2CE",
            "title_hex": "#2B1E16",
            "sub_hex": "#6B4F3A",
            "accent_hex": "#C2571A",
            "badge_text_hex": "#FFFFFF",
            "border_hex": "#DFCBB2",
            "font_candidates": None,
            "is_light": True,
        }
    if register == "craft_paper" and not prefer_dark:
        return {
            "archetype_id": "register_craft_paper",
            "bg_hex": "#F4EFE6",
            "card_bg_hex": "#FAF7F2",
            "grid_hex": "#E6DEC8",
            "title_hex": "#1C1917",
            "sub_hex": "#57534E",
            "accent_hex": "#B91C1C",
            "badge_text_hex": "#FFFFFF",
            "border_hex": "#D6CFC2",
            "font_candidates": None,
            "is_light": True,
        }
    if register == "dark_tech":
        return {
            "archetype_id": "register_dark_tech",
            "bg_hex": "#0B0F17",
            "card_bg_hex": "#121926",
            "grid_hex": "#1A2333",
            "title_hex": "#F8FAFC",
            "sub_hex": "#94A3B8",
            "accent_hex": "#38BDF8",
            "badge_text_hex": "#0B0F17",
            "border_hex": "#25344D",
            "font_candidates": None,
            "is_light": False,
        }

    default_acc = "#FFD54F" if track == "store" else "#38BDF8"
    base = {
        "archetype_id": "default",
        "bg_hex": "#12151E",
        "card_bg_hex": "#1B2030",
        "grid_hex": "#1F2638",
        "title_hex": "#F8FAFC",
        "sub_hex": "#94A3B8",
        "accent_hex": default_acc,
        "badge_text_hex": "#0F172A",
        "border_hex": "#2D364D",
        "font_candidates": None,
        "is_light": False,
    }
    if not style_id:
        return base

    entry = load_style_spectrum_entry(style_id)
    if not entry:
        return base

    arch = str(entry.get("archetype_id", ""))
    sb = entry.get("subtitle_spec", {}) or {}
    cl = entry.get("color_and_lut", {}) or {}
    top5 = [str(x) for x in (cl.get("top5_palette_hex") or []) if isinstance(x, str) and x.strip()]
    kw_col = str(sb.get("keyword_color") or default_acc)
    f_cands = sb.get("font_candidates")

    def _luma_255(hex_c: str) -> float:
        r, g, b, _ = hex_to_rgba(hex_c, (24, 24, 28, 255))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    def _pick_badge_fg(acc_h: str) -> str:
        rgb = hex_to_rgba(acc_h, (255, 213, 79, 255))[:3]
        return "#FFFFFF" if contrast_ratio((255, 255, 255), rgb) >= contrast_ratio((15, 23, 42), rgb) else "#0F172A"

    # 数据驱动判定亮底/暗底：优先读色板测量均值 y_mean_255 或主背景亮度 (>= 165)，并结合流派兜底；
    # 若上游显式锁定深色模式 (prefer_dark=True)，禁止强插亮白/米白板破坏主题视觉一致性
    bg_y_meas = cl.get("bg_y_mean_255")
    if prefer_dark:
        is_light_style = False
    elif bg_y_meas is not None:
        is_light_style = float(bg_y_meas) >= 165.0
    elif top5:
        is_light_style = _luma_255(top5[0]) >= 165.0
    else:
        is_light_style = (arch == "arch_06_paper_stopmotion") or (style_id in ("style_05", "style_12", "style_18"))

    if not prefer_dark and (arch == "arch_06_paper_stopmotion" or style_id == "style_05"):
        acc_h = "#B91C1C" if contrast_ratio((185, 28, 28), (244, 239, 230)) >= 4.5 else "#DC2626"
        return {
            "archetype_id": arch,
            "bg_hex": "#F4EFE6",
            "card_bg_hex": "#FAF7F2",
            "grid_hex": "#E6DEC8",
            "title_hex": "#1C1917",
            "sub_hex": "#57534E",
            "accent_hex": acc_h,
            "badge_text_hex": _pick_badge_fg(acc_h),
            "border_hex": "#D6CFC2",
            "font_candidates": f_cands,
            "is_light": True,
        }
    if not prefer_dark and is_light_style:
        cand_acc = kw_col if contrast_ratio(hex_to_rgba(kw_col, 255)[:3], (246, 245, 240)) >= 3.2 else "#111827"
        return {
            "archetype_id": arch,
            "bg_hex": "#F6F5F0",
            "card_bg_hex": "#FFFFFF",
            "grid_hex": "#E7E5DF",
            "title_hex": "#111827",
            "sub_hex": "#4B5563",
            "accent_hex": cand_acc,
            "badge_text_hex": _pick_badge_fg(cand_acc),
            "border_hex": "#D1D5DB",
            "font_candidates": f_cands,
            "is_light": True,
        }
    if prefer_dark and (arch == "arch_06_paper_stopmotion" or style_id in ("style_05", "style_12", "style_18")):
        cand_acc = kw_col if contrast_ratio(hex_to_rgba(kw_col, 255)[:3], (11, 15, 23)) >= 4.5 else default_acc
        return {
            "archetype_id": arch or "dark_unified",
            "bg_hex": "#0E121B",
            "card_bg_hex": "#161C29",
            "grid_hex": "#1E2638",
            "title_hex": "#F8FAFC",
            "sub_hex": "#94A3B8",
            "accent_hex": cand_acc,
            "badge_text_hex": _pick_badge_fg(cand_acc),
            "border_hex": "#2A344B",
            "font_candidates": f_cands,
            "is_light": False,
        }
    if arch == "arch_05_cinema_slow_space":
        acc_h = kw_col if (kw_col.upper() != "#FFFFFF" and contrast_ratio(hex_to_rgba(kw_col, 255)[:3], (17, 17, 19)) >= 4.5) else "#E6C67A"
        return {
            "archetype_id": arch,
            "bg_hex": "#111113",
            "card_bg_hex": "#19191D",
            "grid_hex": "#222228",
            "title_hex": "#FAF4E4",
            "sub_hex": "#A8A29E",
            "accent_hex": acc_h,
            "badge_text_hex": _pick_badge_fg(acc_h),
            "border_hex": "#343028",
            "font_candidates": f_cands or ["SourceHanSerifCN-Bold.otf"],
            "is_light": False,
        }
    if arch == "arch_01_tech_ui_console":
        acc_h = "#38BDF8" if kw_col.upper() == "#FFFFFF" else kw_col
        if contrast_ratio(hex_to_rgba(acc_h, 255)[:3], (11, 15, 23)) < 4.0:
            acc_h = "#38BDF8"
        return {
            "archetype_id": arch,
            "bg_hex": "#0B0F17",
            "card_bg_hex": "#121926",
            "grid_hex": "#1A2333",
            "title_hex": "#F8FAFC",
            "sub_hex": "#94A3B8",
            "accent_hex": acc_h,
            "badge_text_hex": _pick_badge_fg(acc_h),
            "border_hex": "#25344D",
            "font_candidates": f_cands,
            "is_light": False,
        }
    bg_h = "#141210" if track == "store" else "#12151E"
    acc_h = kw_col if kw_col.upper() != "#FFFFFF" else default_acc
    if contrast_ratio(hex_to_rgba(acc_h, 255)[:3], hex_to_rgba(bg_h, 255)[:3]) < 4.0:
        acc_h = default_acc
    return {
        "archetype_id": arch,
        "bg_hex": bg_h,
        "card_bg_hex": "#1E1B18" if track == "store" else "#1B2030",
        "grid_hex": "#28231E" if track == "store" else "#1F2638",
        "title_hex": "#FAF8F5",
        "sub_hex": "#A8A29E",
        "accent_hex": acc_h,
        "badge_text_hex": _pick_badge_fg(acc_h),
        "border_hex": "#3A332C",
        "font_candidates": f_cands,
        "is_light": False,
    }


def _fit_single_line(draw: Any, text: str, font_path: Optional[str], start_size: int, max_width: int, min_size: int = 22) -> Tuple[Any, str]:
    """委托给 common.fit_text_line 与缓存字体加载，防止文本溢出 SAFE_ZONE 与每帧重复读字体。"""
    return fit_text_line(draw, str(text or ""), font_path, max_width=max_width, max_size=start_size, min_size=min_size)


def _format_chart_value(val: float, ratio_p: float, unit: str) -> str:
    cur = val * ratio_p
    if abs(val - round(val)) < 1e-4:
        num_str = str(int(round(cur)))
    else:
        num_str = f"{cur:.1f}"
    return f"{num_str}{unit}"


def _mix_hex(hex_a: str, hex_b: str, t: float) -> str:
    """线性混合两个 #RRGGBB 色值，用于生成与风格谱协调的层次渐变与高亮色。"""
    ra, ga, ba, _ = hex_to_rgba(hex_a, (24, 24, 28, 255))
    rb, gb, bb, _ = hex_to_rgba(hex_b, (255, 255, 255, 255))
    w = max(0.0, min(1.0, float(t)))
    r = int(round(ra + (rb - ra) * w))
    g = int(round(ga + (gb - ga) * w))
    b = int(round(ba + (bb - ba) * w))
    return f"#{r:02X}{g:02X}{b:02X}"


def render_broll_clip_pillow(
    output_mp4: Path,
    mode: str,
    title: str,
    items: List[Dict[str, Any]],
    duration_sec: float = 3.0,
    fps: int = DEFAULT_FPS,
    accent_hex: Optional[str] = None,
    bg_hex: Optional[str] = None,
    style_id: Optional[str] = None,
    track: str = "store",
    register: Optional[str] = None,
    anchor_delay_sec: float = 0.15,
    prefer_dark: bool = False,
    pip_corner: Optional[str] = None,
    visual_preset: Optional[str] = None,
) -> Path:
    """用 Pillow 绘制矢量缓动卡片，通过 rawvideo pipe:0 直推 FFmpeg 并复用背景图与尾帧 bytes，提速 10×。"""
    from PIL import Image, ImageDraw, ImageFont

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 编码补镜视频。")

    duration_sec = max(2.6, float(duration_sec))
    eff_prefer_dark = bool(prefer_dark) or bool(bg_hex and (0.2126 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[0] + 0.7152 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[1] + 0.0722 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[2]) < 120.0)
    pal = resolve_style_palette(
        style_id, track=track, register=register, prefer_dark=eff_prefer_dark, visual_preset=visual_preset
    )
    use_bg = bg_hex or pal["bg_hex"]
    use_accent = accent_hex or pal["accent_hex"]
    card_bg = pal["card_bg_hex"]
    grid_col = _mix_hex(use_bg, pal["title_hex"], 0.12) if pal.get("is_light") else pal["grid_hex"]
    title_col = pal["title_hex"]
    sub_col = pal["sub_hex"]
    border_col = _mix_hex(pal["border_hex"], use_accent, 0.25) if pal.get("is_light") else pal["border_hex"]
    badge_txt_col = pal["badge_text_hex"]
    pip_tr = str(pip_corner or "").lower() == "tr"

    font_path = find_commercial_font(pal.get("font_candidates"))
    f_badge = get_cached_font(font_path, 26) or ImageFont.load_default()
    f_num_big = get_cached_font(font_path, 52) or ImageFont.load_default()

    total_frames = max(int(round(2.6 * fps)), int(round(duration_sec * fps)))
    anchor_frames = max(4, int(round(anchor_delay_sec * fps)))
    max_anim_end_frame = min(total_frames - 1, anchor_frames + int(round(1.6 * fps)))
    hold_check = check_chinese_read_hold(title, items, duration_sec)
    if not hold_check["ok"]:
        print(f"[code_broll] [WARN] 图卡 '{title[:10]}' 停留 {hold_check['duration_sec']}s 略短（建议 ≥{hold_check['recommended_sec']}s）")
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    mode_tags = {
        "kinetic_text": "核心观点",
        "data_chart": "数据拆解",
        "flow_diagram": "标准流程",
        "proportion": "比例拆解",
        "day_night": "全天接力",
        "chips": "招牌清单",
        "versus": "真假对照",
    }

    safe_right = SAFE_ZONE["x_max"] - 24  # 856px 严格留边
    panel_left = 72 if pip_tr else 88
    max_title_w = safe_right - panel_left
    title_fit_w = min(max_title_w, 576) if pip_tr else max_title_w

    # 预渲染静态背景+全画幅网格+底部视觉摘要带，避免每帧重绘
    stage_bg = _mix_hex(use_bg, pal["border_hex"], 0.24) if pal.get("is_light") else use_bg
    base_bg = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), stage_bg)
    bg_draw = ImageDraw.Draw(base_bg)
    for gx in range(72, CANVAS_WIDTH, 110):
        bg_draw.line([(gx, 0), (gx, CANVAS_HEIGHT)], fill=grid_col, width=1)
    for gy in range(80, CANVAS_HEIGHT, 110):
        bg_draw.line([(0, gy), (CANVAS_WIDTH, gy)], fill=grid_col, width=1)
    # 柔和编辑框线，避开底部字幕带与右上角画中画圆窗（x>=690, y<=550）
    frame_tint = _mix_hex(use_bg, "#FFFFFF", 0.35) if pal.get("is_light") else _mix_hex(use_bg, "#FFFFFF", 0.03)
    if pip_tr:
        bg_draw.rounded_rectangle([52, 184, 668, 532], radius=24, fill=frame_tint, outline=border_col, width=2)
        bg_draw.rounded_rectangle([52, 560, safe_right + 18, 1188], radius=24, fill=frame_tint, outline=border_col, width=2)
    else:
        bg_draw.rounded_rectangle([56, 184, safe_right + 18, 1176], radius=24, fill=frame_tint, outline=border_col, width=2)
    # 底部视觉进度摘要带（避开 1180..1468 字幕带）
    summary_y = 1484
    bg_draw.rounded_rectangle([panel_left, summary_y, safe_right, summary_y + 72], radius=18, fill=card_bg, outline=border_col, width=2)
    bg_draw.rounded_rectangle([panel_left + 16, summary_y + 18, panel_left + 26, summary_y + 54], radius=5, fill=use_accent)
    sum_lbl = f"{mode_tags.get(mode, '重点提示')} · 共 {max(1, min(4, len(items)))} 项拆解"
    fs_sum, ts_sum = _fit_single_line(bg_draw, sum_lbl, font_path, 26, max_title_w - 80, min_size=20)
    bg_draw.text((panel_left + 44, summary_y + 36), ts_sum, fill=sub_col, font=fs_sum, anchor="lm")

    mode_tag = mode_tags.get(mode, "重点提示")
    bg_draw.rounded_rectangle([panel_left, 224, panel_left + 202, 276], radius=12, fill=use_accent)
    bg_draw.text((panel_left + 101, 250), mode_tag, fill=badge_txt_col, font=f_badge, anchor="mm")

    f_title, fit_title = _fit_single_line(bg_draw, title, font_path, 50 if pip_tr else 60, title_fit_w, min_size=32)

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-c:v", "libx264", *BT709_FFMPEG_ARGS, "-preset", "fast", "-crf", "17",
        "-r", str(fps), *fps_mode_args("cfr"),
        str(output_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None

    cached_tail_bytes: Optional[bytes] = None
    try:
        for fi in range(total_frames):
            if cached_tail_bytes is not None:
                proc.stdin.write(cached_tail_bytes)
                continue

            img = base_bg.copy()
            draw = ImageDraw.Draw(img)

            t_sec = fi / float(fps)
            tp = 0.35 + 0.65 * damped_spring(t_sec, t0=0.0, freq=2.4, zeta=0.62)
            tp_clamped = max(0.0, min(1.0, tp))
            ty = int(340 + (1.0 - tp) * 26)
            draw.text((panel_left, ty), fit_title, fill=title_col, font=f_title)
            draw.rectangle([panel_left, ty + 84, panel_left + int(min(title_fit_w, 500 if pip_tr else 620) * tp_clamped), ty + 90], fill=use_accent)

            if mode == "proportion":
                show_prop = items[:4]
                raw_vals = [max(1.0, float(it.get("value") or 1.0)) for it in show_prop]
                tot_v = max(1e-5, sum(raw_vals))
                pcts = [v * 100.0 / tot_v for v in raw_vals]
                p_bar = max(0.0, min(1.0, damped_spring(t_sec, t0=anchor_delay_sec, freq=2.0, zeta=0.65)))
                bar_y0 = 574 if pip_tr else 480
                bar_y1 = bar_y0 + (68 if len(show_prop) >= 4 else 82)
                bar_x0, bar_x1 = panel_left, safe_right
                draw.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1], radius=18, fill=card_bg, outline=border_col, width=2)
                seg_colors = ["#B45309", "#1D4ED8", "#047857", "#6D28D9"] if pal.get("is_light") else [use_accent, "#38BDF8", "#34D399", "#E879F9"]
                cur_x = bar_x0 + 8
                avail_w = max(24, int((bar_x1 - bar_x0 - 16) * max(0.08, p_bar)))
                n_seg = len(pcts)
                gap_w = 4
                usable_w = max(16, avail_w - gap_w * max(0, n_seg - 1))
                seg_ws = [max(12, int(usable_w * pct / 100.0)) for pct in pcts]
                overflow = sum(seg_ws) - usable_w
                if overflow > 0 and n_seg > 0:
                    total_sw = max(1, sum(seg_ws))
                    seg_ws = [max(8, int(sw - overflow * (sw / total_sw))) for sw in seg_ws]
                for si, seg_w in enumerate(seg_ws):
                    ex = min(bar_x1 - 8, cur_x + seg_w)
                    if ex > cur_x + 2:
                        draw.rounded_rectangle([cur_x, bar_y0 + 10, ex, bar_y1 - 10], radius=12, fill=seg_colors[si % len(seg_colors)])
                    cur_x = ex + gap_w

                p_card_h = 108 if (pip_tr and len(show_prop) >= 4) else (116 if len(show_prop) >= 4 else 148)
                p_step = 120 if (pip_tr and len(show_prop) >= 4) else (132 if len(show_prop) >= 4 else 172)
                p_start_y = bar_y1 + 18
                for idx, (it, pct) in enumerate(zip(show_prop, pcts)):
                    p_c = max(0.0, min(1.0, stagger_progress(t_sec, idx, base_t0=anchor_delay_sec, step_sec=0.12)))
                    if p_c <= 0.02:
                        continue
                    cy = p_start_y + idx * p_step
                    draw.rounded_rectangle([panel_left, cy, safe_right, cy + p_card_h], radius=16, fill=card_bg, outline=border_col, width=2)
                    draw.rounded_rectangle([panel_left + 16, cy + 20, panel_left + 30, cy + p_card_h - 20], radius=6, fill=seg_colors[idx % len(seg_colors)])
                    fl, tl = _fit_single_line(draw, str(it.get("label", "")), font_path, 34 if p_card_h < 130 else 38, safe_right - panel_left - 212)
                    draw.text((panel_left + 54, cy + (20 if p_card_h < 130 else 36)), tl, fill=title_col, font=fl)
                    if it.get("subtitle"):
                        fs, ts_txt = _fit_single_line(draw, str(it["subtitle"]), font_path, 25 if p_card_h < 130 else 28, safe_right - panel_left - 212)
                        draw.text((panel_left + 54, cy + (66 if p_card_h < 130 else 92)), ts_txt, fill=sub_col, font=fs)
                    draw.text((safe_right - 32, cy + p_card_h // 2), f"{int(round(pct * p_c))}%", fill=seg_colors[idx % len(seg_colors)], font=f_num_big, anchor="rm")

            elif mode == "day_night":
                dn_base = 574 if pip_tr else 490
                for idx, it in enumerate(items[:2]):
                    delay = anchor_frames + idx * 10
                    p_c = ease_out_cubic((fi - delay) / 10.0)
                    if p_c <= 0.02:
                        continue
                    cy = dn_base + idx * (300 if pip_tr else 320)
                    tag_bg = "#D97706" if idx == 0 else "#1E3A8A"
                    tag_lbl = str(it.get("tag") or ("昼 · 日间档" if idx == 0 else "夜 · 晚市档"))[:10]
                    draw.rounded_rectangle([panel_left, cy, safe_right, cy + 240], radius=22, fill=card_bg, outline=border_col, width=2)
                    draw.rounded_rectangle([panel_left + 28, cy + 26, panel_left + 222, cy + 74], radius=12, fill=tag_bg)
                    draw.text((panel_left + 125, cy + 50), tag_lbl, fill="#FFFFFF", font=f_badge, anchor="mm")
                    fl, tl = _fit_single_line(draw, str(it.get("label", "")), font_path, 38, safe_right - panel_left - 60)
                    draw.text((panel_left + 28, cy + 104), tl, fill=title_col, font=fl)
                    if it.get("subtitle"):
                        fs, ts_txt = _fit_single_line(draw, str(it["subtitle"]), font_path, 28, safe_right - panel_left - 60)
                        draw.text((panel_left + 28, cy + 166), ts_txt, fill=sub_col, font=fs)
                    if idx == 0 and len(items) >= 2:
                        draw.line([(472, cy + 248), (472, cy + 288 if pip_tr else cy + 308)], fill=use_accent, width=6)
                        tip_y = cy + (298 if pip_tr else 318)
                        draw.polygon([(454, tip_y - 24), (490, tip_y - 24), (472, tip_y)], fill=use_accent)

            elif mode == "chips":
                static_chip_text_w = safe_right - panel_left - 148
                ch_base = 574 if pip_tr else 500
                ch_h = 122 if (pip_tr and len(items[:4]) >= 4) else 136
                ch_step = 138 if (pip_tr and len(items[:4]) >= 4) else 170
                for idx, it in enumerate(items[:4]):
                    delay = anchor_frames + idx * 6
                    p_c = ease_out_cubic((fi - delay) / 8.0)
                    if p_c <= 0.02:
                        continue
                    cy = ch_base + idx * ch_step
                    ox = int((1.0 - p_c) * 48)
                    draw.rounded_rectangle([panel_left + ox, cy, safe_right, cy + ch_h], radius=min(68, ch_h // 2), fill=card_bg, outline=use_accent, width=3)
                    draw.ellipse([panel_left + 32 + ox, cy + ch_h // 2 - 30, panel_left + 92 + ox, cy + ch_h // 2 + 30], fill=use_accent)
                    f_chk, _ = _fit_single_line(draw, "✓", font_path, 38, 60)
                    draw.text((panel_left + 62 + ox, cy + ch_h // 2), "✓", fill=badge_txt_col, font=f_chk, anchor="mm")
                    fl, tl = _fit_single_line(draw, str(it.get("label", "")), font_path, 36 if ch_h < 134 else 38, static_chip_text_w)
                    draw.text((panel_left + 120 + ox, cy + ch_h // 2), tl, fill=title_col, font=fl, anchor="lm")

            elif mode == "versus":
                show_vs = items[:4]
                vs_base = 574 if pip_tr else 480
                vs_h = 134 if (pip_tr and len(show_vs) >= 4) else (142 if len(show_vs) >= 4 else 172)
                vs_step = 148 if (pip_tr and len(show_vs) >= 4) else (158 if len(show_vs) >= 4 else 200)
                for idx, it in enumerate(show_vs):
                    delay = anchor_frames + idx * 6
                    p_c = ease_out_cubic((fi - delay) / 9.0)
                    if p_c <= 0.02:
                        continue
                    cy = vs_base + idx * vs_step
                    is_good = bool(it.get("positive", idx % 2 == 1))
                    side_col = "#16A34A" if is_good else "#DC2626"
                    mark = "✓" if is_good else "✗"
                    draw.rounded_rectangle([panel_left, cy, safe_right, cy + vs_h], radius=18, fill=card_bg, outline=side_col, width=3)
                    draw.ellipse([panel_left + 28, cy + vs_h // 2 - 30, panel_left + 88, cy + vs_h // 2 + 30], fill=side_col)
                    f_mk, _ = _fit_single_line(draw, mark, font_path, 36, 60)
                    draw.text((panel_left + 58, cy + vs_h // 2), mark, fill="#FFFFFF", font=f_mk, anchor="mm")
                    fl, tl = _fit_single_line(draw, str(it.get("label", "")), font_path, 34 if vs_h < 155 else 38, safe_right - panel_left - 146)
                    draw.text((panel_left + 118, cy + (22 if vs_h < 155 else 40)), tl, fill=title_col, font=fl)
                    if it.get("subtitle"):
                        fs, ts_txt = _fit_single_line(draw, str(it["subtitle"]), font_path, 25 if vs_h < 155 else 28, safe_right - panel_left - 146)
                        draw.text((panel_left + 118, cy + (80 if vs_h < 155 else 104)), ts_txt, fill=sub_col, font=fs)

            else:
                show_items = items[:4]
                base_y = 574 if pip_tr else 480
                if len(show_items) >= 4:
                    card_h = 134 if pip_tr else 142
                    card_gap = 14 if pip_tr else 16
                else:
                    card_h = (168 if pip_tr else 196) if mode != "flow_diagram" else (164 if pip_tr else 188)
                    card_gap = 18 if pip_tr else 24
                max_val = max([float(it["value"]) for it in show_items if isinstance(it.get("value"), (int, float))] + [100.0])
                static_flow_w = (safe_right - 24) - (panel_left + 128)
                static_card_w = (safe_right - 28) - (panel_left + 44)
                static_bar_max = max(120, (safe_right - panel_left) - 230)
                compact_card = card_h <= 150
                for idx, item in enumerate(show_items):
                    p = stagger_progress(t_sec, idx, base_t0=(0.0 if idx == 0 else anchor_delay_sec * 0.5), step_sec=0.10, freq=2.3, zeta=0.58)
                    p_val = max(0.35, min(1.0, p))
                    cy = base_y + idx * (card_h + card_gap)
                    offset_x = max(-6, int((1.0 - p_val) * 32))
                    x1, x2 = panel_left + offset_x, safe_right
                    draw.rounded_rectangle([x1, cy, x2, cy + card_h], radius=18, fill=card_bg, outline=border_col, width=2)
                    draw.rounded_rectangle([x1 + 14, cy + 20, x1 + 22, cy + card_h - 20], radius=4, fill=use_accent)

                    raw_lbl = str(item.get("label", ""))
                    raw_sub = str(item.get("subtitle", ""))
                    val = item.get("value")

                    if mode == "flow_diagram":
                        cir_y = cy + (26 if compact_card else 32)
                        cir_d = 56 if compact_card else 62
                        draw.ellipse([x1 + 42, cir_y, x1 + 42 + cir_d, cir_y + cir_d], fill=use_accent)
                        f_idx, _ = _fit_single_line(draw, str(idx + 1), font_path, 32 if compact_card else 36, 54)
                        draw.text((x1 + 42 + cir_d // 2, cir_y + cir_d // 2), str(idx + 1), fill=badge_txt_col, font=f_idx, anchor="mm")
                        fl, tl = _fit_single_line(draw, raw_lbl, font_path, 34 if compact_card else 36, static_flow_w)
                        draw.text((x1 + 128, cy + (24 if compact_card else 38)), tl, fill=title_col, font=fl)
                        if raw_sub:
                            fs, ts_txt = _fit_single_line(draw, raw_sub, font_path, 25 if compact_card else 28, static_flow_w)
                            draw.text((x1 + 128, cy + (84 if compact_card else 104)), ts_txt, fill=sub_col, font=fs)
                        if idx < len(show_items) - 1:
                            draw.line([(x1 + 42 + cir_d // 2, cy + card_h), (x1 + 42 + cir_d // 2, cy + card_h + card_gap + 4)], fill=use_accent, width=4)
                    else:
                        fl, tl = _fit_single_line(draw, raw_lbl, font_path, 34 if compact_card else 38, static_card_w)
                        draw.text((x1 + 44, cy + (20 if compact_card else 28)), tl, fill=title_col, font=fl)
                        if mode == "data_chart" and isinstance(val, (int, float)):
                            unit = str(item.get("unit") if item.get("unit") is not None else ("%" if "%" in raw_lbl else ""))
                            ratio = max(0.05, min(1.0, float(val) / max(1e-5, max_val))) * p_val
                            bar_top = cy + (84 if compact_card else 108)
                            bar_bot = bar_top + (28 if compact_card else 34)
                            draw.rounded_rectangle([x1 + 44, bar_top, x1 + 44 + static_bar_max, bar_bot], radius=14, fill=grid_col)
                            draw.rounded_rectangle(
                                [x1 + 44, bar_top, x1 + 44 + max(24, int(static_bar_max * ratio)), bar_bot],
                                radius=14,
                                fill=use_accent,
                            )
                            val_txt = _format_chart_value(float(val), p_val, unit)
                            fv, tv = _fit_single_line(draw, val_txt, font_path, 34 if compact_card else 36, 150)
                            draw.text((x2 - 30, (bar_top + bar_bot) // 2), tv, fill=use_accent, font=fv, anchor="rm")
                        elif raw_sub:
                            fs, ts_txt = _fit_single_line(draw, raw_sub, font_path, 25 if compact_card else 28, static_card_w)
                            draw.text((x1 + 44, cy + (84 if compact_card else 108)), ts_txt, fill=sub_col, font=fs)

            raw_bytes = img.tobytes()
            proc.stdin.write(raw_bytes)
            if fi >= max_anim_end_frame and tp >= 0.999:
                cached_tail_bytes = raw_bytes

        proc.stdin.close()
        err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"代码补镜视频编码失败 ({rc}): {err[-600:]}")
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    return output_mp4


def _build_broll_html_page(
    mode: str,
    title: str,
    items: List[Dict[str, Any]],
    duration_sec: float,
    pal: Dict[str, Any],
    font_rel_url: Optional[str],
    anchor_delay_sec: float = 0.15,
    frame_seq_rels: Optional[List[str]] = None,
    fps: int = DEFAULT_FPS,
    pip_corner: Optional[str] = None,
    visual_preset: Optional[str] = None,
) -> str:
    eff_preset = normalize_opus_style(visual_preset or pal.get("visual_preset"))
    mode_tags = {
        "kinetic_text": "核心观点",
        "data_chart": "数据拆解",
        "flow_diagram": "标准流程",
        "proportion": "比例拆解",
        "day_night": "全天接力",
        "chips": "招牌清单",
        "versus": "真假对照",
    }
    mode_tag = mode_tags.get(mode, "重点提示")
    preset_badges = {
        "ink_wash": f"题跋 · {mode_tag}",
        "swiss_motion": f"SYS // {mode_tag}",
        "briefing_board": f"BRIEF · {mode_tag}",
        "sketchnote": f"NOTE · {mode_tag}",
        "blueprint": f"FIG.01 · {mode_tag}",
        "archive_lighttable": f"ARC · {mode_tag}",
        "dataviz_card": f"DATA · {mode_tag}",
    }
    badge_text = preset_badges.get(eff_preset or "", mode_tag)
    safe_right = SAFE_ZONE["x_max"] - 24
    pip_tr = str(pip_corner or "").lower() == "tr"
    panel_left = 72 if pip_tr else 88
    panel_w = safe_right - panel_left
    title_w = min(panel_w, 576) if pip_tr else panel_w
    cards_top = 576 if pip_tr else 446
    cards_h = 598 if pip_tr else (626 if eff_preset else 674)
    badge_top = 222 if pip_tr else 202
    title_top = 314 if pip_tr else 266
    summary_top = 1484 if pip_tr else (1092 if eff_preset else 1138)
    stage_frame_top = 560 if pip_tr else 186
    stage_frame_left = 52 if pip_tr else 64
    stage_frame_w = (panel_w + 40) if pip_tr else (panel_w + 48)
    stage_frame_h = 630 if pip_tr else (980 if eff_preset else 1004)
    header_frame_dom = '<div class="header-frame"></div>' if pip_tr else ""
    is_light = bool(pal.get("is_light"))
    card_radius = str(pal.get("card_radius") or "20px")
    accent2_hex = str(pal.get("accent2_hex") or pal["accent_hex"])

    items_json = json.dumps(items[:4], ensure_ascii=False)
    seq_json = json.dumps(list(frame_seq_rels or []), ensure_ascii=False)
    font_face_css = ""
    if font_rel_url:
        fmt = "opentype" if font_rel_url.lower().endswith(".otf") else "truetype"
        font_face_css = (
            "@font-face { font-family: 'SVSCodeFont'; "
            f"src: url('{html.escape(font_rel_url)}') format('{fmt}'); font-display: block; }}"
        )
    ff_name = "'SVSCodeFont', 'PingFang SC', sans-serif" if font_rel_url else "'PingFang SC', sans-serif"

    if is_light:
        stage_bg_css = (
            f"linear-gradient(162deg, {_mix_hex(pal['bg_hex'], pal['accent_hex'], 0.09)} 0%, "
            f"{pal['bg_hex']} 40%, {_mix_hex(pal['bg_hex'], pal['border_hex'], 0.42)} 100%)"
        )
        grid_line_col = _mix_hex(pal["bg_hex"], pal["title_hex"], 0.14)
        frame_bg_css = (
            f"linear-gradient(180deg, {_mix_hex(pal['bg_hex'], '#FFFFFF', 0.48)} 0%, "
            f"{_mix_hex(pal['bg_hex'], pal['border_hex'], 0.22)} 100%)"
        )
        card_bg_css = (
            f"linear-gradient(135deg, {pal['card_bg_hex']} 0%, "
            f"{_mix_hex(pal['card_bg_hex'], pal['accent_hex'], 0.08)} 100%)"
        )
        card_border_col = _mix_hex(pal["border_hex"], pal["accent_hex"], 0.36)
        card_shadow = "0 14px 32px rgba(15,23,42,0.12), 0 3px 10px rgba(15,23,42,0.06)"
        bar_track_bg = _mix_hex(pal["grid_hex"], pal["title_hex"], 0.10)
        kicker_bg = _mix_hex(pal["card_bg_hex"], pal["accent_hex"], 0.14)
        kicker_fg = pal["title_hex"]
        ar, ag, ab, _ = hex_to_rgba(pal["accent_hex"], (17, 24, 39, 255))
        orb_col = "#64748B22" if (0.2126 * ar + 0.7152 * ag + 0.0722 * ab) < 70 else f"{pal['accent_hex']}26"
    else:
        stage_bg_css = (
            f"radial-gradient(ellipse at 28% 22%, {_mix_hex(pal['bg_hex'], pal['accent_hex'], 0.10)} 0%, "
            f"{pal['bg_hex']} 62%, {_mix_hex(pal['bg_hex'], '#000000', 0.22)} 100%)"
        )
        grid_line_col = pal["grid_hex"]
        frame_bg_css = (
            f"linear-gradient(180deg, {_mix_hex(pal['bg_hex'], '#FFFFFF', 0.03)} 0%, "
            f"{_mix_hex(pal['bg_hex'], pal['accent_hex'], 0.04)} 100%)"
        )
        card_bg_css = (
            f"linear-gradient(135deg, {pal['card_bg_hex']} 0%, "
            f"{_mix_hex(pal['card_bg_hex'], pal['accent_hex'], 0.06)} 100%)"
        )
        card_border_col = pal["border_hex"]
        card_shadow = "0 14px 36px rgba(0,0,0,0.34)"
        bar_track_bg = pal["grid_hex"]
        kicker_bg = _mix_hex(pal["card_bg_hex"], pal["accent_hex"], 0.18)
        kicker_fg = pal["accent_hex"]
        orb_col = f"{pal['accent_hex']}30"

    if eff_preset == "swiss_motion":
        card_shadow = "6px 6px 0 rgba(17,17,17,0.14)"
    elif eff_preset == "sketchnote":
        card_shadow = "7px 8px 0 rgba(82,82,92,0.18)"
    elif eff_preset == "blueprint":
        card_shadow = "0 14px 36px rgba(6,16,40,0.42)"

    opus_bg_dom = (
        '<canvas id="opus-bg-canvas" width="1080" height="1920" '
        'style="position:absolute;inset:0;pointer-events:none;z-index:0;"></canvas>'
        if eff_preset
        else ""
    )
    opus_decor_dom = ""
    if eff_preset == "blueprint":
        opus_decor_dom = (
            f'<div style="position:absolute;right:56px;top:158px;padding:6px 14px;border:1.5px solid {pal["accent_hex"]};'
            f'color:{pal["accent_hex"]};font-size:18px;letter-spacing:2px;background:rgba(16,38,84,0.85);">'
            f'DRAWING // {html.escape(mode.upper())}</div>'
            f'<div style="position:absolute;right:56px;top:1148px;padding:4px 12px;border:2px solid #E11D48;'
            f'color:#FFE4E6;background:rgba(225,29,72,0.22);font-size:16px;font-weight:800;letter-spacing:2px;">APPROVED</div>'
        )
    elif eff_preset == "ink_wash":
        opus_decor_dom = (
            f'<div style="position:absolute;right:58px;top:198px;padding:8px 14px;border:2.5px solid #B02E22;'
            f'color:#B02E22;background:rgba(252,249,240,0.88);font-size:22px;font-weight:900;letter-spacing:3px;'
            f'transform:rotate(-2deg);border-radius:4px;">{html.escape(mode_tag[:2])}印</div>'
        )
    elif eff_preset == "archive_lighttable":
        opus_decor_dom = (
            f'<div style="position:absolute;right:58px;top:174px;padding:5px 14px;background:#15171A;color:#FFFFFF;'
            f'font-size:18px;letter-spacing:2px;border-left:4px solid #FF5A1F;border-radius:4px;">INDEX // {html.escape(mode.upper())}</div>'
        )

    header_frame_css = (
        f"""
    .header-frame {{
      position: absolute;
      left: 52px;
      top: 186px;
      width: 616px;
      height: 344px;
      border-radius: 26px;
      border: 2px solid {card_border_col};
      background: {frame_bg_css};
      box-shadow: {card_shadow};
      opacity: {0.92 if is_light else 0.85};
      pointer-events: none;
    }}"""
        if pip_tr
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <style>
    {font_face_css}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{
      width: {CANVAS_WIDTH}px;
      height: {CANVAS_HEIGHT}px;
      overflow: hidden;
      background: {pal['bg_hex']};
      font-family: {ff_name};
      color: {pal['title_hex']};
    }}
    .canvas-stage {{
      position: relative;
      width: {CANVAS_WIDTH}px;
      height: {CANVAS_HEIGHT}px;
      background: {stage_bg_css};
      overflow: hidden;
    }}
    .camera-rig {{
      position: absolute;
      inset: 0;
      transform-origin: 490px 660px;
      will-change: transform;
    }}
    .bg-grid {{
      position: absolute;
      inset: 0;
      background-image:
        linear-gradient(to right, {grid_line_col} 1.5px, transparent 1.5px),
        linear-gradient(to bottom, {grid_line_col} 1.5px, transparent 1.5px);
      background-size: 96px 96px;
      opacity: {0.0 if eff_preset else (0.88 if is_light else 0.76)};
    }}
    .ambient-highlight {{
      position: absolute;
      inset: 0;
      background:
        radial-gradient(circle at 26% 26%, {pal['accent_hex']}24 0%, transparent 54%),
        radial-gradient(circle at 78% 76%, {pal['accent_hex']}1C 0%, transparent 50%);
      opacity: {0.35 if eff_preset else 1.0};
      pointer-events: none;
    }}
    {header_frame_css}
    .stage-frame {{
      position: absolute;
      left: {stage_frame_left}px;
      top: {stage_frame_top}px;
      width: {stage_frame_w}px;
      height: {stage_frame_h}px;
      border-radius: 26px;
      border: 2px solid {card_border_col};
      background: {frame_bg_css};
      box-shadow: {card_shadow};
      opacity: {0.92 if is_light else 0.85};
      pointer-events: none;
    }}
    .glow-orb {{
      position: absolute;
      width: 540px;
      height: 540px;
      border-radius: 50%;
      background: radial-gradient(circle, {orb_col} 0%, transparent 70%);
      pointer-events: none;
    }}
    .mode-badge {{
      position: absolute;
      left: {panel_left}px;
      top: {badge_top}px;
      padding: {10 if pip_tr else 8}px {26 if pip_tr else 24}px;
      border-radius: 12px;
      background: {pal['accent_hex']};
      color: {pal['badge_text_hex']};
      font-size: {28 if pip_tr else 26}px;
      font-weight: 800;
      letter-spacing: 0.04em;
      box-shadow: 0 6px 18px {pal['accent_hex']}33;
    }}
    .title-wrap {{
      position: absolute;
      left: {panel_left}px;
      top: {title_top}px;
      width: {title_w}px;
    }}
    .main-title {{
      font-size: {50 if pip_tr else 52}px;
      line-height: 1.18;
      font-weight: 800;
      color: {pal['title_hex']};
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .title-bar {{
      margin-top: {14 if pip_tr else 10}px;
      max-width: 100%;
      height: 6px;
      border-radius: 4px;
      background: {pal['accent_hex']};
      transform-origin: left center;
    }}
    .title-meta {{
      margin-top: {14 if pip_tr else 10}px;
      display: inline-flex;
      align-items: center;
      gap: 10px;
      padding: {6 if pip_tr else 5}px 16px;
      border-radius: 999px;
      background: {kicker_bg};
      border: 1.5px solid {card_border_col};
      font-size: {22 if pip_tr else 21}px;
      font-weight: 700;
      color: {kicker_fg};
    }}
    .cards-area {{
      position: absolute;
      left: {panel_left}px;
      top: {cards_top}px;
      width: {panel_w}px;
      height: {cards_h}px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 14px;
      overflow: hidden;
    }}
    .pip-frame-box {{
      position: relative;
      flex: 0 0 212px;
      width: 100%;
      height: 212px;
      border-radius: 18px;
      border: 2px solid {pal['accent_hex']};
      overflow: hidden;
      background: #000;
      box-shadow: {card_shadow};
    }}
    .pip-frame-box img {{
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }}
    .flow-svg-rail {{
      position: absolute;
      left: 0;
      top: 0;
      width: 44px;
      height: {cards_h}px;
      pointer-events: none;
      z-index: 2;
    }}
    .card {{
      position: relative;
      flex: 1 1 0;
      min-height: 0;
      display: flex;
      flex-direction: column;
      justify-content: center;
      background: {card_bg_css};
      border: 2.5px solid {card_border_col};
      border-radius: {card_radius};
      padding: 16px 24px 16px 34px;
      margin-bottom: 0;
      box-shadow: {card_shadow};
      overflow: hidden;
    }}
    .cards-area.dense-4 .card {{
      padding: 12px 22px 12px 32px;
      border-radius: {card_radius};
    }}
    .card.flow-mode {{
      margin-left: 48px;
    }}
    .card.day-slot {{
      border-color: #F59E0B;
    }}
    .card.night-slot {{
      border-color: #38BDF8;
    }}
    .card-accent-strip {{
      position: absolute;
      left: 14px;
      top: 18px;
      bottom: 18px;
      width: 10px;
      border-radius: 5px;
      background: {pal['accent_hex']};
    }}
    .card-top-row {{
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
    }}
    .card.has-val .card-top-row {{
      padding-right: 136px;
    }}
    .card-kicker {{
      flex-shrink: 0;
      padding: 4px 12px;
      border-radius: 8px;
      background: {kicker_bg};
      color: {kicker_fg};
      font-size: 20px;
      font-weight: 800;
    }}
    .card-lbl {{
      font-size: 34px;
      font-weight: 700;
      color: {pal['title_hex']};
      line-height: 1.24;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .cards-area.dense-4 .card-lbl {{
      font-size: 30px;
    }}
    .card-sub {{
      margin-top: 8px;
      font-size: 26px;
      color: {pal['sub_hex']};
      line-height: 1.28;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .cards-area.dense-4 .card-sub {{
      margin-top: 5px;
      font-size: 23px;
    }}
    .bar-track {{
      margin-top: 12px;
      height: 24px;
      border-radius: 12px;
      background: {bar_track_bg};
      overflow: hidden;
      position: relative;
    }}
    .bar-benchmark {{
      position: absolute;
      top: 0;
      bottom: 0;
      left: 50%;
      width: 2px;
      background: {pal['sub_hex']};
      opacity: 0.45;
      z-index: 2;
    }}
    .bar-fill {{
      height: 100%;
      border-radius: 12px;
      background: linear-gradient(90deg, {pal['accent_hex']}, {pal['accent_hex']}CC);
    }}
    .val-readout {{
      position: absolute;
      right: 26px;
      top: 18px;
      font-size: 36px;
      font-weight: 800;
      color: {pal['accent_hex']};
    }}
    .prop-hero-row {{
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      gap: 22px;
      padding: 12px 18px;
      background: {card_bg_css};
      border: 2.5px solid {card_border_col};
      border-radius: 20px;
      box-shadow: {card_shadow};
    }}
    .donut-svg {{
      width: 118px;
      height: 118px;
      flex-shrink: 0;
    }}
    .prop-track {{
      flex: 1;
      display: flex;
      gap: 6px;
      padding: 8px;
      height: 62px;
      background: {pal['bg_hex']};
      border: 2px solid {card_border_col};
      border-radius: 16px;
    }}
    .prop-seg {{
      height: 100%;
      border-radius: 10px;
    }}
    .summary-band {{
      position: absolute;
      left: {panel_left}px;
      top: {summary_top}px;
      width: {panel_w}px;
      padding: {14 if pip_tr else 8}px 20px;
      border-radius: 16px;
      background: {card_bg_css};
      border: 2px solid {card_border_col};
      box-shadow: {card_shadow};
      display: flex;
      flex-direction: column;
      gap: {10 if pip_tr else 6}px;
    }}
    .summary-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: {22 if pip_tr else 19}px;
      font-weight: 700;
      color: {pal['title_hex']};
    }}
    .summary-pill {{
      padding: 3px 12px;
      border-radius: 999px;
      background: {pal['accent_hex']};
      color: {pal['badge_text_hex']};
      font-size: 18px;
      font-weight: 800;
    }}
    .motion-rail {{
      width: 100%;
      height: 8px;
      border-radius: 4px;
      background: {bar_track_bg};
      overflow: hidden;
    }}
    .motion-dot {{
      height: 100%;
      border-radius: 4px;
      background: {pal['accent_hex']};
    }}
    .footer-visual-band {{
      position: absolute;
      left: {panel_left}px;
      top: {1600 if pip_tr else 1488}px;
      width: {panel_w}px;
      height: 110px;
      border-radius: 20px;
      border: 1.5px solid {card_border_col};
      background: {frame_bg_css};
      opacity: {0.82 if is_light else 0.72};
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 28px;
      pointer-events: none;
    }}
    .footer-bars {{
      display: flex;
      align-items: flex-end;
      gap: 8px;
      height: 44px;
    }}
    .footer-bars span {{
      width: 10px;
      border-radius: 5px;
      background: {pal['accent_hex']};
      opacity: 0.72;
    }}
  </style>
</head>
<body>
  <div class="canvas-stage" id="stage">
    <div class="camera-rig" id="camera-rig">
      {opus_bg_dom}
      <div class="bg-grid" id="bg-grid"></div>
      <div class="ambient-highlight"></div>
      {header_frame_dom}
      <div class="stage-frame"></div>
      {opus_decor_dom}
      <div class="glow-orb" id="orb"></div>
      <div class="mode-badge" id="badge">{html.escape(badge_text)}</div>
      <div class="title-wrap" id="title-wrap">
        <div class="main-title" id="main-title">{html.escape(title)}</div>
        <div class="title-bar" id="title-bar"></div>
        <div class="title-meta" id="title-meta">{html.escape(badge_text)} · {min(4, max(1, len(items)))} 项重点</div>
      </div>
      <div class="cards-area" id="cards-area" style="z-index:2;"></div>
      <div class="summary-band" id="summary-band" style="z-index:2;">
        <div class="summary-row">
          <span id="summary-text">{html.escape(badge_text)} · {html.escape(title[:12])}</span>
          <span class="summary-pill" id="summary-count">{min(4, max(1, len(items)))} 要点</span>
        </div>
        <div class="motion-rail"><div class="motion-dot" id="motion-dot"></div></div>
      </div>
      <div class="footer-visual-band" aria-hidden="true" style="z-index:2;">
        <span style="font-size:22px;font-weight:700;color:{pal['sub_hex']};">{html.escape(mode_tag)} · 结构化要点拆解</span>
        <div class="footer-bars">
          <span style="height:20px;"></span>
          <span style="height:36px;"></span>
          <span style="height:28px;"></span>
          <span style="height:44px;"></span>
          <span style="height:30px;"></span>
        </div>
      </div>
    </div>
  </div>
  {'<script src="./opus_styles.js"></script>' if eff_preset else ''}
  <script>
    (function () {{
      var MODE = {json.dumps(mode)};
      var VISUAL_PRESET = {json.dumps(eff_preset)};
      var OPUS_STYLES = window.OpusStyles || null;
      var OPUS_BG_CANVAS = document.getElementById('opus-bg-canvas');
      var ITEMS = {items_json};
      var FRAME_SEQ = {seq_json};
      var FPS = {int(fps)};
      var DUR = {duration_sec:.4f};
      var ANCHOR_T = {anchor_delay_sec:.4f};
      var IS_PIP_TR = {json.dumps(pip_tr)};
      var TITLE_BAR_W = IS_PIP_TR ? 500 : 620;
      var ACCENT = {json.dumps(pal['accent_hex'])};
      var IS_LIGHT = {json.dumps(is_light)};
      var SEG_COLORS = IS_LIGHT
        ? ['#B45309', '#1D4ED8', '#047857', '#6D28D9']
        : [ACCENT, '#38BDF8', '#34D399', '#E879F9'];
      var TITLE_COL = {json.dumps(pal['title_hex'])};
      var CARD_BG = {json.dumps(pal['card_bg_hex'])};
      function _hexLum(h) {{
        var m = /^#?([0-9a-f]{{6}})$/i.exec(String(h || '').trim());
        if (!m) return null;
        var n = parseInt(m[1], 16);
        var vals = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map(function (c) {{
          var s = c / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        }});
        return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2];
      }}
      function _safeFg(fgHex, bgHex) {{
        var l1 = _hexLum(fgHex), l2 = _hexLum(bgHex);
        if (l1 === null || l2 === null) return TITLE_COL;
        var cr = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        return cr >= 4.8 ? fgHex : TITLE_COL;
      }}
      window.DUR = DUR;
      window.READY = false;

      function clamp(v, lo, hi) {{ return Math.max(lo, Math.min(hi, v)); }}
      function dampedSpring(t, t0, freq, zeta) {{
        var x = t - t0;
        if (x <= 0) return 0;
        if (x > 2.5) return 1;
        var w = 2 * Math.PI * (freq || 2.2);
        var z = clamp(zeta || 0.58, 0.05, 0.99);
        var wd = w * Math.sqrt(Math.max(1e-6, 1 - z * z));
        return 1 - Math.exp(-z * w * x) * (Math.cos(wd * x) + (z * w / wd) * Math.sin(wd * x));
      }}

      var cardsEl = document.getElementById('cards-area');
      var pipImgEl = null;
      if (FRAME_SEQ && FRAME_SEQ.length > 0) {{
        var pipBox = document.createElement('div');
        pipBox.className = 'pip-frame-box';
        pipImgEl = document.createElement('img');
        pipImgEl.src = FRAME_SEQ[0];
        pipBox.appendChild(pipImgEl);
        cardsEl.appendChild(pipBox);
      }}

      var propSegs = [];
      var donutCircle = null;
      var flowPath = null;
      var flowPathLen = 620;
      var cardNodes = [];
      var vals = ITEMS.map(function (it) {{ return typeof it.value === 'number' ? it.value : 0; }});
      var maxVal = Math.max.apply(null, vals.concat([100]));
      var totalVal = Math.max(1e-5, vals.reduce(function (a, b) {{ return a + Math.max(1, b); }}, 0));

      if (MODE === 'proportion' && ITEMS.length) {{
        var heroRow = document.createElement('div');
        heroRow.className = 'prop-hero-row';
        var svgNS = 'http://www.w3.org/2000/svg';
        var dSvg = document.createElementNS(svgNS, 'svg');
        dSvg.setAttribute('viewBox', '0 0 120 120');
        dSvg.setAttribute('class', 'donut-svg');
        var bgC = document.createElementNS(svgNS, 'circle');
        bgC.setAttribute('cx', '60'); bgC.setAttribute('cy', '60'); bgC.setAttribute('r', '44');
        bgC.setAttribute('fill', 'none'); bgC.setAttribute('stroke', '#334155'); bgC.setAttribute('stroke-width', '14');
        dSvg.appendChild(bgC);
        donutCircle = document.createElementNS(svgNS, 'circle');
        donutCircle.setAttribute('cx', '60'); donutCircle.setAttribute('cy', '60'); donutCircle.setAttribute('r', '44');
        donutCircle.setAttribute('fill', 'none'); donutCircle.setAttribute('stroke', SEG_COLORS[0]);
        donutCircle.setAttribute('stroke-width', '14'); donutCircle.setAttribute('stroke-linecap', 'round');
        donutCircle.setAttribute('transform', 'rotate(-90 60 60)');
        donutCircle.setAttribute('stroke-dasharray', '276.46');
        donutCircle.setAttribute('stroke-dashoffset', '276.46');
        dSvg.appendChild(donutCircle);
        heroRow.appendChild(dSvg);

        var pTrack = document.createElement('div');
        pTrack.className = 'prop-track';
        ITEMS.forEach(function (it, i) {{
          var s = document.createElement('div');
          s.className = 'prop-seg';
          s.style.background = SEG_COLORS[i % SEG_COLORS.length];
          pTrack.appendChild(s);
          propSegs.push({{ el: s, pct: (Math.max(1, it.value || 1) * 100) / totalVal }});
        }});
        heroRow.appendChild(pTrack);
        cardsEl.appendChild(heroRow);
      }}

      if (MODE === 'flow_diagram' && ITEMS.length > 1) {{
        var svgNS2 = 'http://www.w3.org/2000/svg';
        var fSvg = document.createElementNS(svgNS2, 'svg');
        fSvg.setAttribute('viewBox', '0 0 44 {cards_h}');
        fSvg.setAttribute('class', 'flow-svg-rail');
        flowPath = document.createElementNS(svgNS2, 'path');
        flowPath.setAttribute('d', 'M 22 42 C 36 210, 8 420, 22 {max(440, cards_h - 48)}');
        flowPath.setAttribute('fill', 'none');
        flowPath.setAttribute('stroke', ACCENT);
        flowPath.setAttribute('stroke-width', '5');
        flowPath.setAttribute('stroke-linecap', 'round');
        flowPath.setAttribute('stroke-dasharray', String(flowPathLen));
        flowPath.setAttribute('stroke-dashoffset', String(flowPathLen));
        fSvg.appendChild(flowPath);
        cardsEl.appendChild(fSvg);
      }}

      var maxItems = (FRAME_SEQ && FRAME_SEQ.length > 0) ? 3 : 4;
      var shownItems = ITEMS.slice(0, maxItems);
      if (shownItems.length >= 4 || (FRAME_SEQ && FRAME_SEQ.length > 0 && shownItems.length >= 3)) {{
        cardsEl.classList.add('dense-4');
      }}
      shownItems.forEach(function (it, idx) {{
        var c = document.createElement('div');
        var hasVal = ((MODE === 'data_chart' || MODE === 'proportion') && typeof it.value === 'number');
        c.className = 'card' + (MODE === 'flow_diagram' ? ' flow-mode' : '') + (hasVal ? ' has-val' : '');
        var strip = document.createElement('div');
        strip.className = 'card-accent-strip';
        if (MODE === 'proportion') strip.style.background = SEG_COLORS[idx % SEG_COLORS.length];
        if (MODE === 'versus') {{
          var good = (typeof it.positive === 'boolean') ? it.positive : (idx % 2 === 1);
          strip.style.background = good ? '#16A34A' : '#DC2626';
          c.style.borderColor = strip.style.background;
        }}
        if (MODE === 'day_night') {{
          var isDay = (idx % 2 === 0);
          c.className += isDay ? ' day-slot' : ' night-slot';
          strip.style.background = isDay ? '#F59E0B' : '#38BDF8';
        }}
        c.appendChild(strip);

        var topRow = document.createElement('div');
        topRow.className = 'card-top-row';
        var kicker = document.createElement('span');
        kicker.className = 'card-kicker';
        if (MODE === 'flow_diagram') kicker.textContent = '步骤 ' + (idx + 1);
        else if (MODE === 'versus') kicker.textContent = (typeof it.positive === 'boolean' ? it.positive : (idx % 2 === 1)) ? '✓ 正确' : '✗ 误区';
        else if (MODE === 'data_chart') kicker.textContent = '指标 0' + (idx + 1);
        else kicker.textContent = '要点 0' + (idx + 1);
        topRow.appendChild(kicker);

        var lbl = document.createElement('div');
        lbl.className = 'card-lbl';
        var prefix = '';
        if (MODE === 'chips') prefix = '✓ ';
        else if (MODE === 'day_night') prefix = (idx % 2 === 0) ? '☀ 白昼 · ' : '☾ 夜间 · ';
        lbl.textContent = prefix + String(it.label || '');
        topRow.appendChild(lbl);
        c.appendChild(topRow);

        var readoutEl = null, fillEl = null;
        if (MODE === 'data_chart' && typeof it.value === 'number') {{
          readoutEl = document.createElement('div');
          readoutEl.className = 'val-readout';
          readoutEl.style.color = _safeFg(ACCENT, CARD_BG);
          c.appendChild(readoutEl);
          var bt = document.createElement('div');
          bt.className = 'bar-track';
          var bm = document.createElement('div');
          bm.className = 'bar-benchmark';
          bt.appendChild(bm);
          fillEl = document.createElement('div');
          fillEl.className = 'bar-fill';
          bt.appendChild(fillEl);
          c.appendChild(bt);
        }} else if (MODE === 'proportion') {{
          readoutEl = document.createElement('div');
          readoutEl.className = 'val-readout';
          readoutEl.style.color = _safeFg(SEG_COLORS[idx % SEG_COLORS.length], CARD_BG);
          c.appendChild(readoutEl);
          if (it.subtitle) {{
            var sub1 = document.createElement('div');
            sub1.className = 'card-sub';
            sub1.textContent = String(it.subtitle);
            c.appendChild(sub1);
          }}
        }} else if (it.subtitle) {{
          var sub2 = document.createElement('div');
          sub2.className = 'card-sub';
          sub2.textContent = String(it.subtitle);
          c.appendChild(sub2);
        }}
        cardsEl.appendChild(c);
        cardNodes.push({{ el: c, item: it, readoutEl: readoutEl, fillEl: fillEl }});
      }});

      window.seek = function (t) {{
        var curT = clamp(Number(t) || 0, 0, DUR);
        if (OPUS_BG_CANVAS && OPUS_STYLES && VISUAL_PRESET) {{
          OPUS_STYLES.renderBackdropCanvas(OPUS_BG_CANVAS, VISUAL_PRESET, curT, {{ mode: MODE, pipCorner: IS_PIP_TR }});
        }}
        var camP = dampedSpring(curT, 0.0, 1.9, 0.68);
        var camScale = 1.0 + (1.0 - clamp(camP, 0, 1)) * 0.022 + Math.sin(curT * 0.85) * 0.006;
        var camY = (1.0 - clamp(camP, 0, 1)) * 14.0;
        document.getElementById('camera-rig').style.transform =
          'translateY(' + camY.toFixed(2) + 'px) scale(' + camScale.toFixed(4) + ')';

        if (pipImgEl && FRAME_SEQ.length > 0) {{
          var fIdx = clamp(Math.floor(curT * FPS), 0, FRAME_SEQ.length - 1);
          pipImgEl.src = FRAME_SEQ[fIdx];
        }}

        var orb = document.getElementById('orb');
        orb.style.left = (200 + Math.sin(curT * 1.4) * 140) + 'px';
        orb.style.top = (280 + Math.cos(curT * 1.1) * 110) + 'px';

        var bg = document.getElementById('bg-grid');
        bg.style.transform = 'translateY(' + (Math.sin(curT * 0.9) * 10).toFixed(2) + 'px)';

        var tp = 0.35 + 0.65 * dampedSpring(curT, 0.0, 2.4, 0.62);
        var tw = document.getElementById('title-wrap');
        tw.style.transform = 'translateY(' + ((1 - tp) * 26).toFixed(2) + 'px)';
        document.getElementById('title-bar').style.width = (clamp(tp, 0, 1) * TITLE_BAR_W).toFixed(1) + 'px';

        var barP = clamp(0.30 + 0.70 * dampedSpring(curT, 0.0, 2.0, 0.65), 0.30, 1);
        propSegs.forEach(function (ps) {{
          ps.el.style.width = Math.max(4, ps.pct * barP).toFixed(2) + '%';
        }});
        if (donutCircle && propSegs.length > 0) {{
          var leadRatio = clamp((propSegs[0].pct / 100.0) * barP, 0.05, 0.96);
          donutCircle.setAttribute('stroke-dashoffset', (276.46 * (1.0 - leadRatio)).toFixed(2));
        }}
        if (flowPath) {{
          var fpP = clamp(0.25 + 0.75 * dampedSpring(curT, 0.0, 1.6, 0.72), 0.25, 1);
          flowPath.setAttribute('stroke-dashoffset', (flowPathLen * (1.0 - fpP)).toFixed(2));
        }}

        cardNodes.forEach(function (cn, i) {{
          var p = (OPUS_STYLES && VISUAL_PRESET)
            ? OPUS_STYLES.staggerProgress(curT, i, (i === 0 ? 0.0 : ANCHOR_T * 0.45), 0.09, VISUAL_PRESET)
            : dampedSpring(curT, (i === 0 ? 0.0 : ANCHOR_T * 0.5 + (i - 1) * 0.09), 2.3, 0.58);
          var pc = clamp(0.32 + 0.68 * p, 0.32, 1);
          cn.el.style.opacity = '1';
          cn.el.style.transform = 'translateX(' + ((1 - p) * 28).toFixed(2) + 'px) scale(' + (0.975 + 0.025 * p).toFixed(4) + ')';
          if (cn.fillEl && typeof cn.item.value === 'number') {{
            var targetPct = clamp((cn.item.value / maxVal) * 100, 6, 100) * pc;
            cn.fillEl.style.width = targetPct.toFixed(2) + '%';
            var unit = (cn.item.unit !== undefined && cn.item.unit !== null) ? String(cn.item.unit) : (String(cn.item.label || '').indexOf('%') >= 0 ? '%' : '');
            var vNow = cn.item.value * pc;
            cn.readoutEl.textContent = (Math.abs(cn.item.value - Math.round(cn.item.value)) < 1e-4 ? Math.round(vNow) : vNow.toFixed(1)) + unit;
          }} else if (MODE === 'proportion' && cn.readoutEl) {{
            var pctVal = (Math.max(1, cn.item.value || 1) * 100) / totalVal;
            cn.readoutEl.textContent = Math.round(pctVal * pc) + '%';
          }}
        }});

        var prog = clamp(curT / Math.max(0.1, DUR), 0, 1);
        document.getElementById('motion-dot').style.width = (prog * 100).toFixed(2) + '%';
      }};

      var fontProm = (document.fonts && document.fonts.ready) ? document.fonts.ready : Promise.resolve();
      var imgProms = (FRAME_SEQ || []).map(function (u) {{
        return new Promise(function (resolve) {{
          var im = new Image();
          im.onload = im.onerror = resolve;
          im.src = u;
        }});
      }});
      Promise.all([fontProm].concat(imgProms)).then(function () {{
        window.seek(0);
        window.READY = true;
      }});
    }})();
  </script>
</body>
</html>
"""


def _prepare_html_scene_dir(
    tdp: Path,
    mode: str,
    title: str,
    items: List[Dict[str, Any]],
    duration_sec: float,
    pal: Dict[str, Any],
    font_path: Optional[str],
    anchor_delay_sec: float = 0.15,
    clip_asset: Optional[str] = None,
    fps: int = DEFAULT_FPS,
    pip_corner: Optional[str] = None,
    visual_preset: Optional[str] = None,
) -> None:
    tdp.mkdir(parents=True, exist_ok=True)
    if OPUS_STYLES_SRC.is_file():
        dst_opus = tdp / "opus_styles.js"
        if not dst_opus.is_file():
            shutil.copy2(OPUS_STYLES_SRC, dst_opus)
    font_rel: Optional[str] = None
    if font_path and Path(font_path).is_file():
        f_dir = tdp / "fonts"
        f_dir.mkdir(parents=True, exist_ok=True)
        dst_f = f_dir / Path(font_path).name
        if not dst_f.exists():
            shutil.copy2(font_path, dst_f)
        font_rel = f"fonts/{dst_f.name}"

    frame_seq_rels: List[str] = []
    seq_fps = fps
    if clip_asset and Path(clip_asset).is_file():
        ca_p = Path(clip_asset)
        f_seq_dir = tdp / "frames"
        f_seq_dir.mkdir(parents=True, exist_ok=True)
        if ca_p.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v"):
            seq_fps = min(15, fps)
            extracted = extract_clip_sequence(
                ca_p, f_seq_dir, start_sec=0.0, duration_sec=min(4.0, duration_sec), fps=seq_fps, width=640, height=360
            )
            frame_seq_rels = [f"frames/{p.name}" for p in extracted]
        elif ca_p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
            dst_img = f_seq_dir / f"0001{ca_p.suffix.lower()}"
            shutil.copy2(ca_p, dst_img)
            frame_seq_rels = [f"frames/{dst_img.name}"]

    eff_preset = normalize_opus_style(visual_preset or pal.get("visual_preset"))
    html_src = _build_broll_html_page(
        mode, title, items, duration_sec, pal, font_rel,
        anchor_delay_sec=anchor_delay_sec, frame_seq_rels=frame_seq_rels, fps=seq_fps,
        pip_corner=pip_corner,
        visual_preset=eff_preset,
    )
    (tdp / "index.html").write_text(html_src, encoding="utf-8")


def render_broll_clip_html(
    output_mp4: Path,
    mode: str,
    title: str,
    items: List[Dict[str, Any]],
    duration_sec: float = 3.0,
    fps: int = DEFAULT_FPS,
    accent_hex: Optional[str] = None,
    bg_hex: Optional[str] = None,
    style_id: Optional[str] = None,
    track: str = "store",
    register: Optional[str] = None,
    anchor_delay_sec: float = 0.15,
    clip_asset: Optional[str] = None,
    prefer_dark: bool = False,
    pip_corner: Optional[str] = None,
    visual_preset: Optional[str] = None,
) -> Path:
    """使用无头 Chrome + capture_html_video.mjs 渲染确定性 HTML/Canvas/SVG 弹簧动效补镜 MP4。"""
    br = detect_browser_renderer()
    if not br.get("available"):
        raise RuntimeError("HTML 浏览器渲染桥不可用（需 node + playwright-core + Chrome）")

    duration_sec = max(2.6, float(duration_sec))
    eff_preset = normalize_opus_style(visual_preset)
    eff_prefer_dark = bool(prefer_dark) or bool(bg_hex and (0.2126 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[0] + 0.7152 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[1] + 0.0722 * hex_to_rgba(bg_hex, (24, 24, 28, 255))[2]) < 120.0)
    pal = dict(resolve_style_palette(
        style_id, track=track, register=register, prefer_dark=eff_prefer_dark, visual_preset=eff_preset
    ))
    if bg_hex:
        pal["bg_hex"] = bg_hex
    if accent_hex:
        pal["accent_hex"] = accent_hex

    font_path = find_commercial_font(pal.get("font_candidates"))
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="svs_html_broll_") as td:
        tdp = Path(td)
        _prepare_html_scene_dir(
            tdp, mode, title, items, duration_sec, pal, font_path,
            anchor_delay_sec=anchor_delay_sec, clip_asset=clip_asset, fps=fps,
            pip_corner=pip_corner,
            visual_preset=eff_preset,
        )
        smoke_p = tdp / "smoke.json"
        cap_env = dict(os.environ)
        cap_env["FFMPEG_BIN"] = find_bin("ffmpeg")
        res = subprocess.run([
            str(br["node_bin"]),
            str(SCRIPTS_DIR / "capture_html_video.mjs"),
            str(tdp),
            "--page", "index.html",
            "--fps", str(int(fps)),
            "--dur", f"{duration_sec:.4f}",
            "--size", f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
            "--jpeg",
            "--out", str(output_mp4.resolve()),
            "--smoke-json", str(smoke_p),
        ], capture_output=True, text=True, env=cap_env)
        if res.returncode != 0 or not output_mp4.is_file() or output_mp4.stat().st_size < 4096:
            raise RuntimeError(f"HTML 动效渲染失败 ({res.returncode}): {(res.stderr or res.stdout)[-400:]}")
    return output_mp4


def _infer_workspace_visual_preset(output_mp4: Path) -> Optional[str]:
    """当未显式传 visual_preset 时，尝试从同工作区 00_code_spec.json 继承预设（含 Step4 自动补图）。"""
    try:
        base_dir = output_mp4.resolve().parent
        for cand_dir in (base_dir, base_dir.parent):
            spec_p = cand_dir / "00_code_spec.json"
            if spec_p.is_file():
                doc = json.loads(spec_p.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    vp = normalize_opus_style(doc.get("visual_preset"))
                    if vp:
                        return vp
    except Exception:
        return None
    return None


# ===========================================================================
# 新一代 Opuscar 连续摄影机与 WebGL2 物理材质代码视觉引擎（--visual-engine opuscar）
# ===========================================================================

OPUSCAR_MATERIAL_THEMES: Dict[str, Dict[str, Any]] = {
    "ink_wash_paper": {
        "compositor_id": "ink_wash_paper",
        "surface_tone": "paper",
        "cadence_fps": 12,
        "native_transition": "ink_bloom",
        "font_candidates": ["SourceHanSerifCN-Heavy.otf", "SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"],
        "bg_hex": "#F2ECE0",
        "primary_hex": "#181614",
        "muted_hex": "#5E646B",
        "accent_hex": "#B8332A",
        "accent2_hex": "#2F6F5E",
        "good_hex": "#2F6F5E",
        "bad_hex": "#B8332A",
        "series_hex": ["#1F1D1B", "#4B5563", "#8F6B47", "#B8332A"],
    },
    "risograph_print": {
        "compositor_id": "risograph_print",
        "surface_tone": "paper",
        "cadence_fps": 12,
        "native_transition": "drum_sweep",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf", "SourceHanSerifCN-Bold.otf"],
        "bg_hex": "#F6F1E6",
        "primary_hex": "#182235",
        "muted_hex": "#3C4C66",
        "accent_hex": "#0078BF",
        "accent2_hex": "#FF48B0",
        "good_hex": "#0078BF",
        "bad_hex": "#FF48B0",
        "series_hex": ["#0078BF", "#FF48B0", "#008E68", "#E67E00"],
    },
    "blueprint_draft": {
        "compositor_id": "blueprint_draft",
        "surface_tone": "dark",
        "cadence_fps": 30,
        "native_transition": "ruler_scan",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf"],
        "bg_hex": "#0D2647",
        "primary_hex": "#E3F6FF",
        "muted_hex": "#9CC4E8",
        "accent_hex": "#FFB84D",
        "accent2_hex": "#5EEAD4",
        "good_hex": "#5EEAD4",
        "bad_hex": "#FF6B6B",
        "series_hex": ["#DFF6FF", "#FFB84D", "#5EEAD4", "#93C5FD"],
    },
    "archive_lighttable": {
        "compositor_id": "archive_lighttable",
        "surface_tone": "light",
        "cadence_fps": 30,
        "native_transition": "slide_advance",
        "font_candidates": ["SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"],
        "bg_hex": "#F3EFE6",
        "primary_hex": "#1B1D20",
        "muted_hex": "#525866",
        "accent_hex": "#C84B31",
        "accent2_hex": "#1D4ED8",
        "good_hex": "#15803D",
        "bad_hex": "#C84B31",
        "series_hex": ["#1B1D20", "#C84B31", "#1D4ED8", "#B45309"],
    },
    "watercolor_journal": {
        "compositor_id": "watercolor_journal",
        "surface_tone": "paper",
        "cadence_fps": 12,
        "native_transition": "page_fold",
        "font_candidates": ["SmileySans-Oblique.ttf", "SourceHanSerifCN-Bold.otf", "AlimamaShuHeiTi-Bold.otf"],
        "bg_hex": "#F7F3E8",
        "primary_hex": "#262320",
        "muted_hex": "#5B554D",
        "accent_hex": "#326496",
        "accent2_hex": "#C9853B",
        "good_hex": "#4D7C66",
        "bad_hex": "#B8555E",
        "series_hex": ["#326496", "#4D7C66", "#C9853B", "#B8555E"],
    },
    "crt_phosphor": {
        "compositor_id": "crt_phosphor",
        "surface_tone": "dark",
        "cadence_fps": 30,
        "native_transition": "tape_track",
        "font_candidates": ["AlimamaShuHeiTi-Bold.otf"],
        "bg_hex": "#0B0E14",
        "primary_hex": "#E2FFF0",
        "muted_hex": "#8AC9B0",
        "accent_hex": "#5EF2A8",
        "accent2_hex": "#FFAE42",
        "good_hex": "#5EF2A8",
        "bad_hex": "#FF5C93",
        "series_hex": ["#5EF2A8", "#55D6FF", "#FFAE42", "#FF5C93"],
    },
}

_OPUSCAR_TRANS_MAP: Dict[str, str] = {
    "ink_bleed": "ink_bloom",
    "ink_bloom": "ink_bloom",
    "roller_sweep": "drum_sweep",
    "drum_sweep": "drum_sweep",
    "blueprint_scan": "ruler_scan",
    "ruler_scan": "ruler_scan",
    "slide_push": "slide_advance",
    "slide_advance": "slide_advance",
    "page_fold": "page_fold",
    "crt_warp": "tape_track",
    "crt_power": "crt_power",
    "tape_track": "tape_track",
}

_OPUSCAR_CAM_DELTAS: Dict[str, Tuple[float, float]] = {
    "push_in": (1240.0, -180.0),
    "pan_right": (1360.0, 90.0),
    "pull_out": (1280.0, 320.0),
    "drift_orbit": (1180.0, 560.0),
    "snap_focus": (1220.0, -260.0),
    "glide_up": (260.0, -1420.0),
}


def resolve_opuscar_material_config(
    *,
    opuscar_style: Optional[str] = None,
    compositor_id: Optional[str] = None,
    visual_preset: Optional[str] = None,
    topic_hint: str = "",
) -> Dict[str, Any]:
    """通过 opuscar_bridge.resolve_style_contract 统一解析 6 套物理材质合成器参数。"""
    cand = str(opuscar_style or "").strip() or str(compositor_id or "").strip()
    if not cand and visual_preset:
        cand = opuscar_normalize_material_id(visual_preset)

    contract: Optional[Dict[str, Any]] = None
    if cand:
        try:
            contract = opuscar_resolve_style_contract(cand)
        except KeyError:
            mat = opuscar_normalize_material_id(cand)
            contract = opuscar_resolve_style_contract(mat)
    else:
        recs = opuscar_recommend_styles(topic=topic_hint, limit=1)
        slug = str(recs[0]["slug"]) if recs else "blueprint"
        contract = opuscar_resolve_style_contract(slug)

    eff_cid = str(compositor_id or contract["builtin_compositor"]).strip()
    if eff_cid not in OPUSCAR_MATERIAL_THEMES:
        eff_cid = str(contract["builtin_compositor"])
    if eff_cid not in OPUSCAR_MATERIAL_THEMES:
        eff_cid = "blueprint_draft"

    theme = dict(OPUSCAR_MATERIAL_THEMES[eff_cid])
    theme.update({
        "style_slug": str(contract["slug"]),
        "style_cn": str(contract["cn"]),
        "compositor_id": eff_cid,
        "compositor_label_cn": str(OPUSCAR_COMPOSITOR_PROFILES[eff_cid]["label_cn"]),
        "surface_tone": str(contract.get("surface_tone") or theme["surface_tone"]),
        "cadence_fps": int(contract.get("cadence_fps") or theme["cadence_fps"]),
        "sound_family": str(contract.get("sound_family") or eff_cid),
    })
    return theme


def _normalize_opuscar_sections(
    sections: List[Dict[str, Any]],
    mat_cfg: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """规范化多幕列表的时间轴、世界坐标锚点、运镜类型与最小阅读时长。"""
    moves = ("push_in", "pan_right", "pull_out", "drift_orbit", "snap_focus", "glide_up")
    framings = ("wide", "medium", "close_up", "macro", "overhead")
    default_trans = str(mat_cfg.get("native_transition") or "slide_advance")

    out: List[Dict[str, Any]] = []
    cur_t = 0.0
    wx, wy = 0.0, 0.0
    for idx, raw in enumerate(sections):
        sc = dict(raw)
        sid = str(sc.get("id") or f"sec_{idx + 1:02d}")
        mode = str(sc.get("mode") or "kinetic_text")
        title = str(sc.get("on_screen_text") or sc.get("title") or sc.get("name") or f"要点 {idx + 1}").strip()
        fallback_sub = str(sc.get("subtitle") or sc.get("caption") or "").strip()
        items = [dict(it) for it in (sc.get("items") or [{"label": title, "subtitle": fallback_sub}]) if isinstance(it, dict)]
        if not items:
            items = [{"label": title, "subtitle": fallback_sub}]

        dur = float(sc.get("duration_sec") or 0.0)
        if dur <= 0.4:
            st_raw = float(sc.get("start_sec", cur_t))
            en_raw = float(sc.get("end_sec", st_raw + 3.6))
            dur = max(2.6, en_raw - st_raw)
        dur = round(max(2.6, dur), 3)

        st = round(cur_t, 3)
        en = round(cur_t + dur, 3)
        cur_t = en

        cam_move = str(sc.get("camera_move") or moves[idx % len(moves)]).strip()
        if cam_move not in _OPUSCAR_CAM_DELTAS:
            cam_move = moves[idx % len(moves)]
        framing = str(sc.get("framing") or framings[idx % len(framings)]).strip()

        if idx > 0 and ("world_x" not in sc or "world_y" not in sc):
            dx, dy = _OPUSCAR_CAM_DELTAS.get(cam_move, (1280.0, 140.0))
            wx = round(wx + dx, 1)
            wy = round(wy + dy, 1)
        elif "world_x" in sc and "world_y" in sc:
            wx = float(sc["world_x"])
            wy = float(sc["world_y"])

        raw_trans = str(sc.get("native_transition") or default_trans).strip()
        eff_trans = _OPUSCAR_TRANS_MAP.get(raw_trans, default_trans)

        out.append({
            "id": sid,
            "index": idx,
            "mode": mode,
            "title": title,
            "subtitle": fallback_sub,
            "items": items[:4],
            "start_sec": st,
            "end_sec": en,
            "duration_sec": dur,
            "camera_move": cam_move,
            "framing": framing,
            "camera_zoom": float(sc.get("camera_zoom") or 1.0),
            "native_transition": eff_trans,
            "world_x": float(sc.get("world_x", wx)),
            "world_y": float(sc.get("world_y", wy)),
            "silence_drop": sc.get("silence_drop") if isinstance(sc.get("silence_drop"), dict) else None,
        })
    return out


def build_opuscar_scene_html(
    sections: List[Dict[str, Any]],
    mat_cfg: Dict[str, Any],
    *,
    font_rel_url: Optional[str] = None,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    continuous_stage: bool = True,
    sound_plan: Optional[Dict[str, Any]] = None,
) -> str:
    """生成加载真 Opuscar Runtime + WebGL2 物理材质合成器的连续摄影机代码视觉舞台 HTML。"""
    norm_sections = _normalize_opuscar_sections(sections, mat_cfg)
    total_dur = round(sum(float(s["duration_sec"]) for s in norm_sections), 3) if norm_sections else 3.0
    comp_id = str(mat_cfg["compositor_id"])
    surface_tone = str(mat_cfg["surface_tone"])
    cadence_fps = int(mat_cfg["cadence_fps"])

    font_face_css = ""
    if font_rel_url:
        fmt = "opentype" if font_rel_url.lower().endswith(".otf") else "truetype"
        font_face_css = (
            "@font-face { font-family: 'SVSOpusFont'; "
            f"src: url('{html.escape(font_rel_url)}') format('{fmt}'); font-weight: 100 900; font-display: block; }}"
        )
    ff_name = "'SVSOpusFont', 'PingFang SC', 'Hiragino Sans GB', sans-serif" if font_rel_url else "'PingFang SC', 'Hiragino Sans GB', sans-serif"

    stage_payload = {
        "width": int(width),
        "height": int(height),
        "fps": int(fps),
        "dur": total_dur,
        "continuousStage": bool(continuous_stage),
        "compositorId": comp_id,
        "surfaceTone": surface_tone,
        "cadenceFps": cadence_fps,
        "fontFamily": ff_name,
        "theme": {
            "bg": mat_cfg["bg_hex"],
            "primary": mat_cfg["primary_hex"],
            "muted": mat_cfg["muted_hex"],
            "accent": mat_cfg["accent_hex"],
            "accent2": mat_cfg["accent2_hex"],
            "good": mat_cfg["good_hex"],
            "bad": mat_cfg["bad_hex"],
            "series": list(mat_cfg["series_hex"]),
            "nativeTransition": mat_cfg["native_transition"],
        },
        "scenes": norm_sections,
        "soundPlan": sound_plan or {},
    }
    payload_json = json.dumps(stage_payload, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Opuscar Continuous Stage</title>
  <style>
    {font_face_css}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{
      width: {int(width)}px;
      height: {int(height)}px;
      overflow: hidden;
      background: {mat_cfg['bg_hex']};
      font-family: {ff_name};
    }}
    #opuscar-stage {{
      position: relative;
      width: {int(width)}px;
      height: {int(height)}px;
      overflow: hidden;
    }}
    #main-canvas {{
      position: absolute;
      left: 0;
      top: 0;
      width: {int(width)}px;
      height: {int(height)}px;
      display: block;
    }}
  </style>
  <script src="./opuscar_runtime/camera_rig.js"></script>
  <script src="./opuscar_runtime/cadence.js"></script>
  <script src="./opuscar_runtime/stage_contract.js"></script>
  <script src="./opuscar_runtime/compositors/registry.js"></script>
  <script src="./opuscar_runtime/compositors/{html.escape(comp_id)}.js"></script>
</head>
<body>
  <div id="opuscar-stage">
    <canvas id="main-canvas" width="{int(width)}" height="{int(height)}"></canvas>
  </div>
  <script>
  (function () {{
    "use strict";
    const CFG = {payload_json};
    const RT = window.OpuscarRuntime;
    const Cadence = RT.Cadence;
    const W = CFG.width;
    const H = CFG.height;
    const DUR = CFG.dur;
    const COMP_ID = CFG.compositorId;
    const THEME = CFG.theme;
    const SCENES = CFG.scenes;
    const FF = CFG.fontFamily;
    const SUB_SAFE_Y_MAX = 1160;
    const CLIP_SAFE_Y = 1170;

    const MODE_CN = {{
      kinetic_text: "核心命题",
      data_chart: "数据拆解",
      flow_diagram: "流程机制",
      proportion: "结构占比",
      day_night: "双阶演进",
      chips: "关键清单",
      versus: "核心对照",
    }};

    function clamp(v, lo, hi) {{ return Math.max(lo, Math.min(hi, v)); }}
    function lerp(a, b, u) {{ return a + (b - a) * u; }}
    function smoothstep(a, b, x) {{
      const u = clamp((x - a) / Math.max(1e-6, b - a), 0, 1);
      return u * u * (3 - 2 * u);
    }}

    // 1) 构建跨幕连续摄影机关键帧（保单调三次样条 + 幕内细腻推拉平移 + 幕间平滑跨世界推进）
    const TRANS_PRE = 0.16;
    const TRANS_POST = 0.26;
    const camKeys = [];

    function moveOffsets(move) {{
      switch (move) {{
        case "push_in":     return {{ dx0: -8,  dy0:  8, z0: 0.965, r0: -0.003, dx1:  8,  dy1: -8, z1: 1.038, r1:  0.002 }};
        case "pull_out":    return {{ dx0:  8,  dy0: -6, z0: 1.042, r0:  0.003, dx1: -8,  dy1:  6, z1: 0.968, r1: -0.002 }};
        case "pan_right":   return {{ dx0: -26, dy0:  6, z0: 0.995, r0: -0.002, dx1: 26,  dy1: -6, z1: 1.018, r1:  0.002 }};
        case "glide_up":    return {{ dx0: -6,  dy0: 24, z0: 0.995, r0:  0.002, dx1:  6,  dy1: -24, z1: 1.018, r1: -0.002 }};
        case "drift_orbit": return {{ dx0: -20, dy0: 14, z0: 0.985, r0: -0.007, dx1: 20,  dy1: -14, z1: 1.028, r1:  0.007 }};
        case "snap_focus":  return {{ dx0: 14,  dy0: 10, z0: 0.985, r0:  0.004, dx1: -6,  dy1: -8, z1: 1.040, r1: -0.002 }};
        default:            return {{ dx0: -12, dy0:  8, z0: 0.980, r0: -0.002, dx1: 12,  dy1: -8, z1: 1.025, r1:  0.002 }};
      }}
    }}

    for (let i = 0; i < SCENES.length; i++) {{
      const sc = SCENES[i];
      const wx = CFG.continuousStage ? Number(sc.world_x || 0) : 0;
      const wy = CFG.continuousStage ? Number(sc.world_y || 0) : 0;
      const baseZ = clamp(Number(sc.camera_zoom || 1.0), 0.96, 1.04);
      const off = moveOffsets(sc.camera_move);
      const tEnter = i === 0 ? sc.start_sec : Math.min(sc.end_sec - 0.6, sc.start_sec + TRANS_POST);
      const tExit = i === SCENES.length - 1 ? sc.end_sec : Math.max(tEnter + 0.4, sc.end_sec - TRANS_PRE);
      camKeys.push([tEnter, [wx + off.dx0, wy + off.dy0, clamp(baseZ * off.z0, 0.95, 1.045), off.r0]]);
      if (sc.camera_move === "snap_focus" && tExit - tEnter > 1.0) {{
        const tSnap = tEnter + 0.42;
        camKeys.push([tSnap, [wx + off.dx1 * 0.4, wy + off.dy1 * 0.4, clamp(baseZ * 1.025, 0.96, 1.045), 0.0]]);
      }}
      camKeys.push([tExit, [wx + off.dx1, wy + off.dy1, clamp(baseZ * off.z1, 0.95, 1.045), off.r1]]);
    }}
    if (camKeys.length < 2) {{
      camKeys.push([0, [0, 0, 0.98, 0]], [DUR, [12, -10, 1.03, 0.003]]);
    }}

    const camera = RT.createCameraRig({{
      width: W,
      height: H,
      keys: camKeys,
      breatheAmp: 0.0032,
      breatheFreq: 0.28,
      paperFactor: 0.55,
    }});

    // 2) 初始化物理材质 WebGL2 合成器与舞台契约
    const canvas = document.getElementById("main-canvas");
    const compOpts = {{
      width: W,
      height: H,
      cadenceFps: CFG.cadenceFps,
    }};
    if (COMP_ID === "blueprint_draft") {{
      // 精致克制工程底网，既凸显氰白主线稿层次又保证底部字幕安全带绝对洁净
      compOpts.gridColor = "#183963";
    }}
    const compositor = RT.Compositors.createCompositor(COMP_ID, canvas, compOpts);
    compositor.init();
    const layers = compositor.getLayers();

    const stageMetaScenes = SCENES.map(function (s) {{
      return {{ id: s.id, label: s.title, start: s.start_sec, end: s.end_sec }};
    }});
    const stage = RT.createStageContract({{
      dur: DUR,
      width: W,
      height: H,
      fps: CFG.fps,
      compositorId: COMP_ID,
      surfaceTone: CFG.surfaceTone,
      cadenceFps: CFG.cadenceFps,
      scenes: stageMetaScenes,
      ready: false,
    }});

    // 3) 确定性预注册 0ms 声画咬合事件表 window.EV（供 physical_audio_engine 直接合成）
    for (let i = 0; i < SCENES.length; i++) {{
      const sc = SCENES[i];
      if (i === 0) {{
        stage.emitEvent(0.06, "reveal", {{ id: sc.id + "_open", intensity: 0.92, pan: 0.0 }});
      }} else {{
        stage.emitEvent(sc.start_sec, "transition", {{
          id: sc.id + "_trans",
          j_cut: true,
          intensity: 1.0,
          pan: i % 2 === 0 ? -0.18 : 0.18,
        }});
      }}
      const items = sc.items || [];
      for (let k = 0; k < Math.min(4, items.length); k++) {{
        const tHit = sc.start_sec + 0.24 + k * 0.18;
        if (tHit < sc.end_sec - 0.25) {{
          const pan = items.length > 1 ? lerp(-0.36, 0.36, k / Math.max(1, items.length - 1)) : 0.0;
          stage.emitEvent(tHit, k === 0 ? "impact" : "accent", {{
            id: sc.id + "_item_" + k,
            intensity: k === 0 ? 0.88 : 0.68,
            pan: pan,
          }});
        }}
      }}
      if (i === SCENES.length - 1 && sc.duration_sec >= 1.5) {{
        stage.emitEvent(Math.min(DUR - 0.35, sc.start_sec + sc.duration_sec * 0.58), "stamp", {{
          id: sc.id + "_payoff",
          intensity: 0.95,
          pan: 0.08,
        }});
      }}
      if (sc.silence_drop && typeof sc.silence_drop.t0 === "number" && typeof sc.silence_drop.t1 === "number") {{
        stage.addSilence(sc.silence_drop.t0, sc.silence_drop.t1, sc.silence_drop.reason || "dramatic_hold");
      }}
    }}
    const spSilences = (CFG.soundPlan && Array.isArray(CFG.soundPlan.silence_drops)) ? CFG.soundPlan.silence_drops : [];
    for (let i = 0; i < spSilences.length; i++) {{
      const sd = spSilences[i];
      if (sd && typeof sd.t0 === "number" && typeof sd.t1 === "number") {{
        stage.addSilence(sd.t0, sd.t1, sd.reason || "breath");
      }}
    }}

    // 4) 物理材质图层路由器（按 6 套材质真实物理机制落墨/分色/发光）
    function getLayerCtxs() {{
      if (COMP_ID === "ink_wash_paper") {{
        return {{ base: layers.ctx.wet, ink: layers.ctx.dry, hi: layers.ctx.seal }};
      }}
      if (COMP_ID === "risograph_print") {{
        return {{ base: layers.ctx.plates, ink: layers.ctx.accent, hi: layers.ctx.plates }};
      }}
      if (COMP_ID === "blueprint_draft") {{
        return {{ base: layers.ctx.lines, ink: layers.ctx.lines, hi: layers.ctx.accent }};
      }}
      if (COMP_ID === "archive_lighttable") {{
        return {{ base: layers.ctx.slide, ink: layers.ctx.accent, hi: layers.ctx.accent }};
      }}
      if (COMP_ID === "watercolor_journal") {{
        return {{ base: layers.ctx.wash, ink: layers.ctx.ink, hi: layers.ctx.wash }};
      }}
      return {{ base: layers.ctx.scene, ink: layers.ctx.scene, hi: layers.ctx.glow }};
    }}

    // 孔版三原色分版编码：R=宝蓝版, G=明黄版, B=荧光粉版（减色叠印自动合成绿/橙/紫）
    const RISO_PLATES = [
      "rgba(232, 18, 0, 0.88)",    // 纯蓝版
      "rgba(0, 18, 232, 0.86)",    // 荧光粉版
      "rgba(206, 224, 0, 0.84)",   // 蓝+黄 -> 孔版翠绿
      "rgba(0, 228, 206, 0.86)",   // 黄+粉 -> 孔版亮橙
    ];
    const RISO_SOFT_PLATES = [
      "rgba(180, 0, 0, 0.28)",
      "rgba(0, 210, 0, 0.42)",
      "rgba(0, 0, 180, 0.26)",
      "rgba(140, 190, 0, 0.30)",
    ];

    function fontStr(px, weight) {{
      return (weight || 800) + " " + Math.round(px) + "px " + FF;
    }}

    function fitFont(ctx, text, maxW, maxPx, minPx, weight) {{
      const s = String(text || "");
      let sz = maxPx;
      while (sz > minPx) {{
        ctx.font = fontStr(sz, weight || 800);
        if (ctx.measureText(s).width <= maxW) break;
        sz -= 2;
      }}
      ctx.font = fontStr(sz, weight || 800);
      return sz;
    }}

    function wrapLines(ctx, text, maxW, maxLines) {{
      const chars = Array.from(String(text || ""));
      const lines = [];
      let cur = "";
      for (let i = 0; i < chars.length; i++) {{
        const next = cur + chars[i];
        if (ctx.measureText(next).width > maxW && cur.length > 0) {{
          lines.push(cur);
          cur = chars[i];
          if (lines.length >= maxLines - 1) {{
            let tail = cur + chars.slice(i + 1).join("");
            while (tail.length > 1 && ctx.measureText(tail).width > maxW) {{
              tail = tail.slice(0, -1);
            }}
            lines.push(tail);
            return lines;
          }}
        }} else {{
          cur = next;
        }}
      }}
      if (cur) lines.push(cur);
      return lines.length ? lines : [""];
    }}

    // 把局部世界坐标的文本包围盒投影为真实屏幕框并注册给 window.TEXTS(t)
    function registerWorldText(id, fullText, wx0, wy0, wx1, wy1, tCam, isPass) {{
      if (!String(fullText || "").trim()) return;
      const p0 = camera.w2s(wx0, wy0, tCam, 1.0);
      const p1 = camera.w2s(wx1, wy1, tCam, 1.0);
      const sx0 = Math.min(p0.sx, p1.sx);
      const sy0 = Math.min(p0.sy, p1.sy);
      const sx1 = Math.max(p0.sx, p1.sx);
      const sy1 = Math.max(p0.sy, p1.sy);
      // 仅注册当前真正处于画幅主体视口内的文本（避免已滑出画幅的相邻幕被误计）
      const cx = (sx0 + sx1) * 0.5;
      const cy = (sy0 + sy1) * 0.5;
      if (cx < -20 || cx > W + 20 || cy < -20 || cy > SUB_SAFE_Y_MAX + 20) return;
      stage.registerText(
        id,
        fullText,
        clamp(sx0, 0, W),
        clamp(sy0, 0, SUB_SAFE_Y_MAX),
        clamp(sx1, 0, W),
        clamp(sy1, 0, SUB_SAFE_Y_MAX),
        {{ pass: Boolean(isPass) }}
      );
    }}

    // 绘制手绘/工程有机矩形或线段
    function drawOrganicPoly(ctx, pts, boilIdx, amp, opts) {{
      const organic = (COMP_ID === "ink_wash_paper" || COMP_ID === "watercolor_journal" || COMP_ID === "risograph_print");
      if (organic && amp > 0.01) {{
        Cadence.wobblePath(ctx, pts, boilIdx, amp, opts);
      }} else {{
        ctx.beginPath();
        ctx.moveTo(pts[0][0], pts[0][1]);
        for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
        if (opts && opts.close) ctx.closePath();
        if (opts && opts.fill) ctx.fill();
        if (opts && opts.stroke) ctx.stroke();
      }}
    }}

    function rectPts(x, y, w, h) {{
      return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]];
    }}

    // 蓝图 45° 精密剖面斜线填充
    function drawBlueprintHatch(ctx, x, y, w, h, step, strokeStyle) {{
      if (w < 4 || h < 4) return;
      ctx.save();
      ctx.beginPath();
      ctx.rect(x, y, w, h);
      ctx.clip();
      ctx.strokeStyle = strokeStyle;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      for (let d = -h; d < w + h; d += step) {{
        ctx.moveTo(x + d, y + h);
        ctx.lineTo(x + d + h, y);
      }}
      ctx.stroke();
      ctx.restore();
    }}

    // 绘制媒介专属高阶底纹 / 远景深度视差结构（depth = 0.72）
    function drawParallaxDecor(sc, lt, tCam) {{
      const wx = CFG.continuousStage ? Number(sc.world_x || 0) : 0;
      const wy = CFG.continuousStage ? Number(sc.world_y || 0) : 0;
      const L = getLayerCtxs();
      const idxStr = String(sc.index + 1).padStart(2, "0");

      const ctx = L.base;
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, W, CLIP_SAFE_Y);
      ctx.clip();
      camera.applyCanvas(ctx, tCam, 0.72);

      // 巨型远景水印编号（仅位于右上侧，随摄影机形成真实视差）
      ctx.save();
      ctx.font = fontStr(240, 900);
      ctx.textAlign = "right";
      ctx.textBaseline = "top";
      if (COMP_ID === "blueprint_draft") {{
        ctx.strokeStyle = "rgba(223, 246, 255, 0.14)";
        ctx.lineWidth = 2.5;
        ctx.strokeText(idxStr, wx + 415, wy - 775);
        // 工程同心定位圆与斜向准线
        ctx.strokeStyle = "rgba(223, 246, 255, 0.13)";
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(wx + 240, wy - 480, 210, 0, Math.PI * 2);
        ctx.stroke();
        ctx.setLineDash([8, 10]);
        ctx.beginPath();
        ctx.arc(wx + 240, wy - 480, 155, 0, Math.PI * 2);
        ctx.stroke();
        ctx.setLineDash([]);
      }} else if (COMP_ID === "risograph_print") {{
        // 远景明黄半调巨圆 + 蓝版大编号
        ctx.fillStyle = "rgba(0, 225, 0, 0.34)";
        ctx.beginPath();
        ctx.arc(wx + 285, wy - 560, 165, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "rgba(185, 0, 0, 0.16)";
        ctx.fillText(idxStr, wx + 418, wy - 770);
      }} else if (COMP_ID === "ink_wash_paper") {{
        // 宣纸远景淡墨山脊晕染（湿墨层自动毛细扩散）
        ctx.fillStyle = "rgba(0, 0, 0, 0.13)";
        ctx.beginPath();
        ctx.moveTo(wx - 480, wy - 120);
        ctx.quadraticCurveTo(wx - 190, wy - 360, wx + 40, wy - 180);
        ctx.quadraticCurveTo(wx + 260, wy - 390, wx + 460, wy - 110);
        ctx.lineTo(wx + 460, wy + 120);
        ctx.lineTo(wx - 480, wy + 120);
        ctx.closePath();
        ctx.fill();
      }} else if (COMP_ID === "watercolor_journal") {{
        // 淡彩水彩铺底晕斑
        ctx.fillStyle = "rgba(50, 100, 150, 0.14)";
        ctx.beginPath();
        ctx.ellipse(wx + 240, wy - 580, 195, 130, -0.22, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "rgba(201, 133, 59, 0.13)";
        ctx.beginPath();
        ctx.ellipse(wx - 260, wy - 20, 180, 110, 0.18, 0, Math.PI * 2);
        ctx.fill();
      }} else if (COMP_ID === "archive_lighttable") {{
        // 胶片定位角标与微缩编号
        ctx.fillStyle = "rgba(27, 29, 32, 0.06)";
        ctx.fillText(idxStr, wx + 410, wy - 765);
        ctx.strokeStyle = "rgba(27, 29, 32, 0.12)";
        ctx.lineWidth = 2;
        ctx.strokeRect(wx - 455, wy - 775, 875, 920);
      }} else if (COMP_ID === "crt_phosphor") {{
        // 示波器正弦参考背景波
        ctx.strokeStyle = "rgba(94, 242, 168, 0.18)";
        ctx.lineWidth = 2;
        ctx.beginPath();
        for (let px = -460; px <= 420; px += 12) {{
          const py = wy - 240 + Math.sin(px * 0.018 + tCam * 2.2 + sc.index) * 58;
          if (px === -460) ctx.moveTo(wx + px, py);
          else ctx.lineTo(wx + px, py);
        }}
        ctx.stroke();
        ctx.strokeStyle = "rgba(85, 214, 255, 0.16)";
        ctx.strokeText(idxStr, wx + 415, wy - 770);
      }}
      ctx.restore();
      ctx.restore();
    }}

    // 5) 绘制单幕前景（depth = 1.0，7 大去 PPT 化信息视觉原型）
    function drawSceneForeground(sc, lt, tCam, isPrimary) {{
      const wx = CFG.continuousStage ? Number(sc.world_x || 0) : 0;
      const wy = CFG.continuousStage ? Number(sc.world_y || 0) : 0;
      const localT = Math.max(0, lt.tMotion - sc.start_sec);
      const smoothLocalT = Math.max(0, tCam - sc.start_sec);
      const boil = lt.boilIdx;
      const L = getLayerCtxs();
      const items = sc.items || [];
      const mode = sc.mode || "kinetic_text";

      // 坐标系基准：幕内内容严格落在 lx in [-445, +415] (w=860), ly in [-760, +135] (h=895)
      const X0 = wx - 445;
      const X1 = wx + 415;
      const BW = X1 - X0; // 860px
      const TOP_Y = wy - 755;

      // 统一开启所有物理层的安全区裁切（严守 y <= 1170，确保底部字幕带 y:1200..1440 100% 纯净！）
      const uniqCtxs = Array.from(new Set([L.base, L.ink, L.hi]));
      for (let c = 0; c < uniqCtxs.length; c++) {{
        uniqCtxs[c].save();
        uniqCtxs[c].beginPath();
        uniqCtxs[c].rect(0, 0, W, CLIP_SAFE_Y);
        uniqCtxs[c].clip();
        camera.applyCanvas(uniqCtxs[c], tCam, 1.0);
      }}

      try {{
        // ── A. 顶部编辑眉标 + 物理媒介装饰头 ─────────────────────────
        const idxLabel = String(sc.index + 1).padStart(2, "0") + " · " + (MODE_CN[mode] || "重点拆解");
        const headP = clamp(0.42 + 0.58 * Cadence.springSettle(smoothLocalT, 0.0, 8.2, 0.55), 0.42, 1.0);

        if (COMP_ID === "blueprint_draft") {{
          // 顶部精密工程图栏线 + 右侧坐标角标
          L.base.strokeStyle = "rgba(223, 246, 255, 0.55)";
          L.base.lineWidth = 2;
          L.base.beginPath();
          L.base.moveTo(X0, TOP_Y - 12);
          L.base.lineTo(X1, TOP_Y - 12);
          L.base.stroke();
          // 左端标尺角标
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(X0, TOP_Y - 18, 12, 12);
          L.hi.font = fontStr(24, 800);
          L.hi.textAlign = "left";
          L.hi.textBaseline = "middle";
          L.hi.fillText(idxLabel, X0 + 24, TOP_Y + 18);
          L.base.font = fontStr(20, 700);
          L.base.fillStyle = THEME.muted;
          L.base.textAlign = "right";
          L.base.fillText("X:" + Math.round(wx) + "  Y:" + Math.round(wy), X1, TOP_Y + 18);
        }} else if (COMP_ID === "risograph_print") {{
          // 左对齐双色套印竖标 + 右侧三原色套准圆点
          L.base.fillStyle = RISO_PLATES[0];
          L.base.fillRect(X0, TOP_Y + 2, 16, 34 * headP);
          L.base.fillStyle = "rgba(0, 232, 0, 0.85)";
          L.base.fillRect(X0 + 8, TOP_Y + 6, 12, 28 * headP);
          L.base.fillStyle = RISO_PLATES[1];
          L.base.beginPath();
          L.base.arc(X1 - 20, TOP_Y + 19, 12, 0, Math.PI * 2);
          L.base.fill();
          L.base.fillStyle = "rgba(0, 235, 0, 0.9)";
          L.base.beginPath();
          L.base.arc(X1 - 50, TOP_Y + 19, 12, 0, Math.PI * 2);
          L.base.fill();
          L.base.fillStyle = RISO_PLATES[0];
          L.base.beginPath();
          L.base.arc(X1 - 80, TOP_Y + 19, 12, 0, Math.PI * 2);
          L.base.fill();
          L.ink.fillStyle = "#182235";
          L.ink.font = fontStr(26, 900);
          L.ink.textAlign = "left";
          L.ink.textBaseline = "middle";
          L.ink.fillText(idxLabel, X0 + 34, TOP_Y + 19);
        }} else if (COMP_ID === "ink_wash_paper") {{
          // 朱砂小印章 + 干笔题头细线
          L.hi.fillStyle = THEME.accent;
          drawOrganicPoly(L.hi, rectPts(X0, TOP_Y, 44, 44), boil, 1.1, {{ close: true, fill: true, seed: 11 }});
          L.ink.fillStyle = "rgba(0, 0, 0, 0.85)";
          L.ink.font = fontStr(26, 800);
          L.ink.textAlign = "left";
          L.ink.textBaseline = "middle";
          L.ink.fillText(idxLabel, X0 + 58, TOP_Y + 22);
          L.base.strokeStyle = "rgba(0, 0, 0, 0.28)";
          L.base.lineWidth = 4;
          drawOrganicPoly(L.base, [[X0, TOP_Y + 54], [X0 + BW * headP, TOP_Y + 54]], boil, 1.6, {{ stroke: true, seed: 12 }});
        }} else if (COMP_ID === "archive_lighttable") {{
          // 胶片齿孔定位顶条 + 档案红标
          L.base.fillStyle = "#FFFFFF";
          L.base.fillRect(X0, TOP_Y - 4, 248, 44);
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(X0, TOP_Y - 4, 8, 44);
          L.ink.fillStyle = THEME.primary;
          L.ink.font = fontStr(24, 800);
          L.ink.textAlign = "left";
          L.ink.textBaseline = "middle";
          L.ink.fillText(idxLabel, X0 + 22, TOP_Y + 18);
        }} else if (COMP_ID === "watercolor_journal") {{
          // 水彩刷痕眉标 + 针管笔下划线
          L.base.fillStyle = "rgba(50, 100, 150, 0.32)";
          drawOrganicPoly(L.base, rectPts(X0 - 6, TOP_Y + 2, 232 * headP, 34), boil, 2.2, {{ close: true, fill: true, seed: 19 }});
          L.ink.fillStyle = THEME.primary;
          L.ink.font = fontStr(25, 800);
          L.ink.textAlign = "left";
          L.ink.textBaseline = "middle";
          L.ink.fillText(idxLabel, X0 + 10, TOP_Y + 19);
        }} else {{
          // CRT 信号通道眉标 + 发光脉冲指示点
          L.hi.fillStyle = THEME.accent;
          L.hi.beginPath();
          L.hi.arc(X0 + 10, TOP_Y + 18, 8, 0, Math.PI * 2);
          L.hi.fill();
          L.ink.fillStyle = THEME.accent;
          L.ink.font = fontStr(24, 800);
          L.ink.textAlign = "left";
          L.ink.textBaseline = "middle";
          L.ink.fillText(idxLabel, X0 + 30, TOP_Y + 18);
        }}

        // ── B. 宏大主标题 + 动态媒介基准线 ────────────────────────────
        const titleY = TOP_Y + 64;
        const titleSz = fitFont(L.ink, sc.title, BW - 16, 68, 42, 900);
        const titleLift = (1.0 - headP) * 16;
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
        L.ink.textAlign = "left";
        L.ink.textBaseline = "top";
        L.ink.fillText(sc.title, X0, titleY + titleLift);
        if (COMP_ID === "crt_phosphor") {{
          L.hi.font = fontStr(titleSz, 900);
          L.hi.fillStyle = "rgba(94, 242, 168, 0.34)";
          L.hi.textAlign = "left";
          L.hi.textBaseline = "top";
          L.hi.fillText(sc.title, X0, titleY + titleLift);
        }}
        const titleW = Math.min(BW, L.ink.measureText(sc.title).width + 12);
        if (isPrimary) {{
          registerWorldText(sc.id + "__title", sc.title, X0, titleY, X0 + titleW, titleY + titleSz * 1.15, tCam, false);
        }}

        // 标题下方媒介原生基线（彻底摒弃普通圆角短条）
        const ruleY = titleY + titleSz + 22;
        const ruleW = BW * clamp(0.35 + 0.65 * headP, 0.35, 1.0);
        if (COMP_ID === "blueprint_draft") {{
          L.base.strokeStyle = THEME.primary;
          L.base.lineWidth = 2.5;
          L.base.beginPath();
          L.base.moveTo(X0, ruleY);
          L.base.lineTo(X0 + ruleW, ruleY);
          L.base.moveTo(X0, ruleY + 8);
          L.base.lineTo(X0 + ruleW * 0.72, ruleY + 8);
          L.base.stroke();
          L.hi.fillStyle = THEME.accent;
          L.hi.beginPath();
          L.hi.moveTo(X0 + ruleW, ruleY);
          L.hi.lineTo(X0 + ruleW - 14, ruleY - 6);
          L.hi.lineTo(X0 + ruleW - 14, ruleY + 6);
          L.hi.closePath();
          L.hi.fill();
        }} else if (COMP_ID === "risograph_print") {{
          L.base.fillStyle = RISO_PLATES[0];
          L.base.fillRect(X0, ruleY - 2, ruleW, 10);
          L.base.fillStyle = "rgba(0, 232, 0, 0.85)";
          L.base.fillRect(X0 + 8, ruleY + 4, ruleW * 0.65, 8);
        }} else if (COMP_ID === "ink_wash_paper") {{
          L.base.fillStyle = "rgba(0, 0, 0, 0.68)";
          drawOrganicPoly(L.base, [[X0, ruleY - 3], [X0 + ruleW, ruleY + 1], [X0 + ruleW - 18, ruleY + 8], [X0, ruleY + 5]], boil, 1.8, {{ close: true, fill: true, seed: 21 }});
        }} else if (COMP_ID === "watercolor_journal") {{
          L.base.fillStyle = "rgba(201, 133, 59, 0.55)";
          drawOrganicPoly(L.base, rectPts(X0, ruleY - 3, ruleW * 0.82, 12), boil, 2.0, {{ close: true, fill: true, seed: 23 }});
          L.ink.strokeStyle = THEME.primary;
          L.ink.lineWidth = 2.2;
          drawOrganicPoly(L.ink, [[X0, ruleY + 6], [X0 + ruleW, ruleY + 6]], boil, 1.5, {{ stroke: true, seed: 24 }});
        }} else if (COMP_ID === "archive_lighttable") {{
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(X0, ruleY, ruleW * 0.36, 5);
          L.ink.fillStyle = "rgba(27,29,32,0.22)";
          L.ink.fillRect(X0 + ruleW * 0.36 + 10, ruleY + 2, ruleW * 0.62, 2);
        }} else {{
          L.hi.strokeStyle = THEME.accent;
          L.hi.lineWidth = 3;
          L.hi.beginPath();
          L.hi.moveTo(X0, ruleY);
          L.hi.lineTo(X0 + ruleW, ruleY);
          L.hi.stroke();
        }}

        // ── C. 主视觉图形叙事区（ly: ruleY+34 .. wy+130，绝不侵入字幕带！） ──
        const BODY_Y0 = ruleY + 38;
        const BODY_Y1 = wy + 132;
        const BODY_H = Math.max(420, BODY_Y1 - BODY_Y0);

        if (mode === "data_chart") {{
          drawDataChart(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else if (mode === "flow_diagram") {{
          drawFlowDiagram(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else if (mode === "versus") {{
          drawVersus(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else if (mode === "proportion") {{
          drawProportion(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else if (mode === "day_night") {{
          drawDayNight(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else if (mode === "chips") {{
          drawChips(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }} else {{
          drawKineticText(L, sc, items, X0, BODY_Y0, BW, BODY_H, smoothLocalT, boil, tCam, isPrimary);
        }}
      }} finally {{
        for (let c = 0; c < uniqCtxs.length; c++) {{
          uniqCtxs[c].restore();
        }}
      }}
    }}

    // ── 原型 1：data_chart（裸纸精密量尺与剖面柱状图，零 PPT 卡片套娃） ──
    function drawDataChart(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 4);
      const rawVals = shown.map(function (it, i) {{
        return (typeof it.value === "number" && Number.isFinite(it.value)) ? Math.max(1, it.value) : Math.max(25, 85 - i * 18);
      }});
      const maxVal = Math.max.apply(null, rawVals.concat([100]));
      const axisX = X0 + 14;
      const barAreaW = BW - 30;

      // 刻度标尺与纵贯参考虚线
      const rulerY = Y0 + 6;
      L.ink.save();
      L.ink.font = fontStr(20, 700);
      L.ink.textBaseline = "top";
      L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.45)" : THEME.muted;
      const ticks = [0, 0.25, 0.5, 0.75, 1.0];
      for (let ti = 0; ti < ticks.length; ti++) {{
        const tx = axisX + barAreaW * ticks[ti];
        L.base.save();
        L.base.strokeStyle = COMP_ID === "blueprint_draft"
          ? "rgba(223,246,255,0.22)"
          : (COMP_ID === "risograph_print" ? "rgba(180,0,0,0.22)" : (COMP_ID === "crt_phosphor" ? "rgba(94,242,168,0.20)" : "rgba(0,0,0,0.14)"));
        L.base.lineWidth = ticks[ti] === 0 ? 2.5 : 1.4;
        if (ticks[ti] > 0) L.base.setLineDash([6, 8]);
        L.base.beginPath();
        L.base.moveTo(tx, rulerY + 26);
        L.base.lineTo(tx, Y0 + BH - 12);
        L.base.stroke();
        L.base.restore();
        L.ink.textAlign = ti === 0 ? "left" : (ti === ticks.length - 1 ? "right" : "center");
        L.ink.fillText(Math.round(ticks[ti] * 100) + "%", tx, rulerY);
      }}
      L.ink.restore();

      const startY = rulerY + 52;
      const rowH = Math.min(202, Math.floor((BH - 60) / Math.max(1, shown.length)));
      const barH = shown.length >= 4 ? 42 : 54;

      for (let i = 0; i < shown.length; i++) {{
        const it = shown[i];
        const val = rawVals[i];
        const p = clamp(0.32 + 0.68 * Cadence.springSettle(localT, 0.04 + i * 0.09, 7.6, 0.52), 0.32, 1.0);
        const ry = startY + i * rowH;
        const lbl = String(it.label || ("指标 " + (i + 1)));
        const sub = String(it.subtitle || "");
        const unit = (it.unit !== undefined && it.unit !== null) ? String(it.unit) : (lbl.indexOf("%") >= 0 ? "%" : "");
        const numVal = val * p;
        const valText = (Math.abs(val - Math.round(val)) < 1e-4 ? Math.round(numVal) : numVal.toFixed(1)) + unit;
        const fillW = Math.max(36, barAreaW * clamp(val / maxVal, 0.08, 1.0) * p);

        // 标签文字（左侧）
        const lblSz = fitFont(L.ink, lbl, BW - 210, shown.length >= 4 ? 34 : 38, 26, 800);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.92)" : THEME.primary;
        L.ink.textAlign = "left";
        L.ink.textBaseline = "top";
        L.ink.fillText(lbl, axisX + 8, ry);
        const lblW = Math.min(BW - 200, L.ink.measureText(lbl).width + 8);
        if (isPrimary) {{
          registerWorldText(sc.id + "__item_" + i, lbl, axisX + 8, ry, axisX + 8 + lblW, ry + lblSz * 1.15, tCam, false);
        }}

        // 大号数值读数（右侧）
        const valCtx = (COMP_ID === "blueprint_draft" || COMP_ID === "ink_wash_paper" || COMP_ID === "archive_lighttable") ? L.hi : L.ink;
        const valSz = fitFont(valCtx, valText, 185, shown.length >= 4 ? 42 : 48, 30, 900);
        valCtx.fillStyle = COMP_ID === "risograph_print" ? "#182235" : (i === 0 ? THEME.accent : THEME.series[i % THEME.series.length]);
        valCtx.textAlign = "right";
        valCtx.textBaseline = "top";
        valCtx.fillText(valText, X0 + BW - 4, ry - 4);
        if (COMP_ID === "crt_phosphor") {{
          L.hi.font = fontStr(valSz, 900);
          L.hi.fillStyle = THEME.series[i % THEME.series.length];
          L.hi.textAlign = "right";
          L.hi.textBaseline = "top";
          L.hi.fillText(valText, X0 + BW - 4, ry - 4);
        }}

        // 物理材质数据柱（完全告别单调 div 圆角条）
        const by = ry + lblSz + 14;
        if (COMP_ID === "blueprint_draft") {{
          // 工程双线底轨 + 45° 剖面斜线填充 + 琥珀端头尺寸标
          L.base.strokeStyle = "rgba(223,246,255,0.30)";
          L.base.lineWidth = 1.5;
          L.base.strokeRect(axisX, by, barAreaW, barH);
          L.base.fillStyle = "rgba(223,246,255,0.14)";
          L.base.fillRect(axisX, by, fillW, barH);
          drawBlueprintHatch(L.base, axisX + 2, by + 2, fillW - 4, barH - 4, 13, "rgba(223,246,255,0.82)");
          L.base.strokeStyle = THEME.primary;
          L.base.lineWidth = 2.6;
          L.base.strokeRect(axisX, by, fillW, barH);
          // 端头琥珀准标
          L.hi.fillStyle = i === 0 ? THEME.accent : THEME.accent2;
          L.hi.fillRect(axisX + fillW - 6, by - 5, 6, barH + 10);
        }} else if (COMP_ID === "risograph_print") {{
          // 淡黄网点底轨 + 蓝/粉/绿/橙孔版三色分版错印粗柱
          L.base.fillStyle = "rgba(0, 190, 0, 0.22)";
          L.base.fillRect(axisX, by + 4, barAreaW, barH - 8);
          L.base.fillStyle = RISO_PLATES[i % RISO_PLATES.length];
          drawOrganicPoly(L.base, rectPts(axisX, by, fillW, barH), boil, 1.4, {{ close: true, fill: true, seed: 30 + i }});
          // 顶部错位第二版细边
          L.base.fillStyle = RISO_PLATES[(i + 1) % RISO_PLATES.length];
          L.base.fillRect(axisX + 6, by - 4, fillW * 0.28, 6);
        }} else if (COMP_ID === "ink_wash_paper") {{
          // 湿墨宽笔触扫出（自动毛细晕散 + 积墨边）+ 干笔基线 + 朱砂端印
          L.base.fillStyle = i === 0 ? "rgba(0,0,0,0.88)" : "rgba(0,0,0,0.56)";
          drawOrganicPoly(L.base, rectPts(axisX, by + 3, fillW, barH - 6), boil, 2.2, {{ close: true, fill: true, seed: 40 + i }});
          L.ink.strokeStyle = "rgba(0,0,0,0.35)";
          L.ink.lineWidth = 1.6;
          L.ink.beginPath();
          L.ink.moveTo(axisX, by + barH + 2);
          L.ink.lineTo(axisX + barAreaW, by + barH + 2);
          L.ink.stroke();
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(axisX + fillW + 6, by + 6, 8, barH - 12);
        }} else if (COMP_ID === "watercolor_journal") {{
          // 透明水彩宽色带（自动积水暗圈）+ 针管笔手绘框线
          L.base.fillStyle = THEME.series[i % THEME.series.length];
          drawOrganicPoly(L.base, rectPts(axisX, by, fillW, barH), boil, 2.6, {{ close: true, fill: true, seed: 50 + i }});
          L.ink.strokeStyle = THEME.primary;
          L.ink.lineWidth = 2.0;
          drawOrganicPoly(L.ink, rectPts(axisX + 2, by + 2, fillW - 4, barH - 4), boil, 1.8, {{ close: true, stroke: true, seed: 55 + i }});
        }} else if (COMP_ID === "archive_lighttable") {{
          // 胶片透光色条（带实体灯箱投影）+ 刻度刻槽
          L.base.fillStyle = "#FFFFFF";
          L.base.fillRect(axisX, by, barAreaW, barH);
          L.base.fillStyle = THEME.series[i % THEME.series.length];
          L.base.fillRect(axisX + 4, by + 4, Math.max(20, fillW - 8), barH - 8);
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(axisX + fillW - 4, by - 4, 4, barH + 8);
        }} else {{
          // CRT 分节 LED 荧光矩阵条 + 右端强辉光
          const segW = 22;
          const segGap = 6;
          const nSegs = Math.max(2, Math.floor(fillW / (segW + segGap)));
          const col = THEME.series[i % THEME.series.length];
          L.base.fillStyle = col;
          for (let s = 0; s < nSegs; s++) {{
            L.base.fillRect(axisX + s * (segW + segGap), by + 4, segW, barH - 8);
          }}
          L.hi.fillStyle = col;
          L.hi.fillRect(axisX + Math.max(0, nSegs - 2) * (segW + segGap), by + 2, segW * 2, barH - 4);
        }}

        if (sub && rowH >= 132) {{
          L.ink.save();
          fitFont(L.ink, sub, barAreaW - 12, 23, 19, 600);
          L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.58)" : THEME.muted;
          L.ink.textAlign = "left";
          L.ink.textBaseline = "top";
          L.ink.fillText(sub, axisX + 6, by + barH + 10);
          L.ink.restore();
        }}
      }}
    }}

    // ── 原型 2：flow_diagram（交错空间拓扑链路图，非竖排列表！） ──
    function drawFlowDiagram(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 4);
      const n = shown.length;
      // 交错空间锚点（S 形 / 对角拓扑，节点坐标在 X0..X0+BW 内部错落排布）
      const anchors = [];
      for (let i = 0; i < n; i++) {{
        const frac = n === 1 ? 0.45 : i / (n - 1);
        const cy = Y0 + 72 + frac * (BH - 148);
        const isRight = (i % 2 === 1);
        const cx = isRight ? (X0 + BW - 92) : (X0 + 88);
        anchors.push({{ cx: cx, cy: cy, isRight: isRight }});
      }}

      // 先画节点间动态生长的有机/工程连线与流动脉冲
      for (let i = 0; i < n - 1; i++) {{
        const a = anchors[i];
        const b = anchors[i + 1];
        const lp = clamp(0.25 + 0.75 * smoothstep(0.08 + i * 0.14, 0.55 + i * 0.14, localT), 0.25, 1.0);
        const mx = (a.cx + b.cx) * 0.5;
        const my = (a.cy + b.cy) * 0.5;

        const lineCtx = COMP_ID === "risograph_print" ? L.base : L.base;
        lineCtx.save();
        if (COMP_ID === "blueprint_draft") {{
          // 正交工程折线 + 45° 倒角
          lineCtx.strokeStyle = THEME.primary;
          lineCtx.lineWidth = 3.0;
          lineCtx.setLineDash([12, 7]);
          lineCtx.beginPath();
          lineCtx.moveTo(a.cx, a.cy + 48);
          lineCtx.lineTo(a.cx, my);
          lineCtx.lineTo(lerp(a.cx, b.cx, lp), my);
          if (lp > 0.85) lineCtx.lineTo(b.cx, lerp(my, b.cy - 48, (lp - 0.85) / 0.15));
          lineCtx.stroke();
          lineCtx.setLineDash([]);
          // 拐角脉冲点
          L.hi.fillStyle = THEME.accent;
          L.hi.beginPath();
          L.hi.arc(lerp(a.cx, b.cx, (localT * 0.8 + i * 0.3) % 1), my, 6, 0, Math.PI * 2);
          L.hi.fill();
        }} else {{
          const pts = [];
          const steps = 14;
          for (let s = 0; s <= steps; s++) {{
            const u = (s / steps) * lp;
            const px = (1 - u) * (1 - u) * a.cx + 2 * (1 - u) * u * mx + u * u * b.cx;
            const py = (1 - u) * (1 - u) * (a.cy + 46) + 2 * (1 - u) * u * (my + 18) + u * u * (b.cy - 46);
            pts.push([px, py]);
          }}
          lineCtx.strokeStyle = COMP_ID === "risograph_print" ? RISO_PLATES[i % 2] : (COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.62)" : THEME.accent);
          lineCtx.lineWidth = COMP_ID === "crt_phosphor" ? 3.5 : 4.5;
          drawOrganicPoly(lineCtx, pts, boil, 1.9, {{ stroke: true, seed: 70 + i }});
          if (COMP_ID === "crt_phosphor") {{
            const pu = (localT * 0.75 + i * 0.27) % 1;
            const gx = (1 - pu) * (1 - pu) * a.cx + 2 * (1 - pu) * pu * mx + pu * pu * b.cx;
            const gy = (1 - pu) * (1 - pu) * (a.cy + 46) + 2 * (1 - pu) * pu * (my + 18) + pu * pu * (b.cy - 46);
            L.hi.fillStyle = THEME.accent;
            L.hi.beginPath();
            L.hi.arc(gx, gy, 9, 0, Math.PI * 2);
            L.hi.fill();
          }}
        }}
        lineCtx.restore();
      }}

      // 再绘制空间几何节点与直接排布的大字文字
      for (let i = 0; i < n; i++) {{
        const it = shown[i];
        const a = anchors[i];
        const p = clamp(0.35 + 0.65 * Cadence.springSettle(localT, 0.04 + i * 0.10, 7.8, 0.50), 0.35, 1.0);
        const r = 42 * (0.85 + 0.15 * p);
        const ord = String(i + 1).padStart(2, "0");

        if (COMP_ID === "blueprint_draft") {{
          // 双圆靶心 + 十字准星
          L.base.strokeStyle = THEME.primary;
          L.base.lineWidth = 3;
          L.base.beginPath();
          L.base.arc(a.cx, a.cy, r, 0, Math.PI * 2);
          L.base.stroke();
          L.hi.strokeStyle = THEME.accent;
          L.hi.lineWidth = 2;
          L.hi.beginPath();
          L.hi.arc(a.cx, a.cy, r - 9, 0, Math.PI * 2);
          L.hi.stroke();
          L.hi.fillStyle = THEME.accent;
          L.hi.font = fontStr(30, 900);
          L.hi.textAlign = "center";
          L.hi.textBaseline = "middle";
          L.hi.fillText(ord, a.cx, a.cy);
        }} else if (COMP_ID === "risograph_print") {{
          // 孔版双色错位套印圆徽
          L.base.fillStyle = RISO_PLATES[i % RISO_PLATES.length];
          L.base.beginPath();
          L.base.arc(a.cx - 4, a.cy + 3, r, 0, Math.PI * 2);
          L.base.fill();
          L.base.fillStyle = "rgba(0, 232, 0, 0.78)";
          L.base.beginPath();
          L.base.arc(a.cx + 5, a.cy - 4, r * 0.78, 0, Math.PI * 2);
          L.base.fill();
          L.ink.fillStyle = "#182235";
          L.ink.font = fontStr(32, 900);
          L.ink.textAlign = "center";
          L.ink.textBaseline = "middle";
          L.ink.fillText(ord, a.cx, a.cy);
        }} else if (COMP_ID === "ink_wash_paper") {{
          // 朱砂圆印 + 干笔引线
          L.hi.fillStyle = THEME.accent;
          L.hi.beginPath();
          L.hi.arc(a.cx, a.cy, r, 0, Math.PI * 2);
          L.hi.fill();
          L.base.strokeStyle = "rgba(0,0,0,0.45)";
          L.base.lineWidth = 3;
          L.base.beginPath();
          L.base.arc(a.cx, a.cy, r + 9, 0, Math.PI * 2);
          L.base.stroke();
          L.ink.fillStyle = "rgba(0,0,0,0.92)";
          L.ink.font = fontStr(30, 900);
          L.ink.textAlign = "center";
          L.ink.textBaseline = "middle";
          L.ink.fillText(ord, a.cx, a.cy);
        }} else if (COMP_ID === "watercolor_journal") {{
          L.base.fillStyle = THEME.series[i % THEME.series.length];
          L.base.beginPath();
          L.base.arc(a.cx, a.cy, r + 4, 0, Math.PI * 2);
          L.base.fill();
          L.ink.strokeStyle = THEME.primary;
          L.ink.lineWidth = 2.6;
          L.ink.beginPath();
          L.ink.arc(a.cx, a.cy, r, 0, Math.PI * 2);
          L.ink.stroke();
          L.ink.fillStyle = THEME.primary;
          L.ink.font = fontStr(30, 900);
          L.ink.textAlign = "center";
          L.ink.textBaseline = "middle";
          L.ink.fillText(ord, a.cx, a.cy);
        }} else if (COMP_ID === "archive_lighttable") {{
          L.base.fillStyle = "#FFFFFF";
          L.base.fillRect(a.cx - r, a.cy - r, r * 2, r * 2);
          L.hi.strokeStyle = THEME.accent;
          L.hi.lineWidth = 3;
          L.hi.strokeRect(a.cx - r + 5, a.cy - r + 5, r * 2 - 10, r * 2 - 10);
          L.ink.fillStyle = THEME.primary;
          L.ink.font = fontStr(30, 900);
          L.ink.textAlign = "center";
          L.ink.textBaseline = "middle";
          L.ink.fillText(ord, a.cx, a.cy);
        }} else {{
          L.base.strokeStyle = THEME.accent;
          L.base.lineWidth = 3;
          L.base.strokeRect(a.cx - r, a.cy - r, r * 2, r * 2);
          L.hi.fillStyle = THEME.accent;
          L.hi.font = fontStr(30, 900);
          L.hi.textAlign = "center";
          L.hi.textBaseline = "middle";
          L.hi.fillText(ord, a.cx, a.cy);
        }}

        // 文本区位于节点对侧（左节点文字向右展开，右节点文字向左对齐，视觉极具韵律！）
        const lbl = String(it.label || ("步骤 " + (i + 1)));
        const sub = String(it.subtitle || "");
        const textMaxW = BW - 210;
        const tx = a.isRight ? (a.cx - r - 30) : (a.cx + r + 30);
        const align = a.isRight ? "right" : "left";

        // 水平引出标注线
        L.ink.save();
        L.ink.strokeStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.45)" : THEME.muted;
        L.ink.lineWidth = 2;
        L.ink.beginPath();
        L.ink.moveTo(a.isRight ? a.cx - r - 6 : a.cx + r + 6, a.cy + 10);
        L.ink.lineTo(a.isRight ? tx - 260 : tx + 260, a.cy + 10);
        L.ink.stroke();

        const lsz = fitFont(L.ink, lbl, textMaxW, 38, 26, 800);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
        L.ink.textAlign = align;
        L.ink.textBaseline = "bottom";
        L.ink.fillText(lbl, tx, a.cy + 2);
        const lw = Math.min(textMaxW, L.ink.measureText(lbl).width + 8);
        if (isPrimary) {{
          const bx0 = a.isRight ? (tx - lw) : tx;
          registerWorldText(sc.id + "__item_" + i, lbl, bx0, a.cy - lsz - 4, bx0 + lw, a.cy + 6, tCam, false);
        }}

        if (sub) {{
          fitFont(L.ink, sub, textMaxW, 25, 20, 600);
          L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.62)" : THEME.muted;
          L.ink.textAlign = align;
          L.ink.textBaseline = "top";
          L.ink.fillText(sub, tx, a.cy + 18);
        }}
        L.ink.restore();
      }}
    }}

    // ── 原型 3：versus（强烈双分屏高反差对照舞台，彻底消灭堆叠列表） ──
    function drawVersus(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 4);
      const midX = X0 + BW * 0.5;
      const gap = 42;
      const colW = (BW - gap) * 0.5;
      const pAxis = clamp(0.35 + 0.65 * Cadence.springSettle(localT, 0.02, 7.5, 0.55), 0.35, 1.0);

      // 将条目分入左栏（反面/误区）与右栏（正面/正解）
      const leftItems = [];
      const rightItems = [];
      for (let i = 0; i < shown.length; i++) {{
        const it = shown[i];
        const isGood = typeof it.positive === "boolean" ? it.positive : (i % 2 === 1);
        if (isGood) rightItems.push({{ item: it, idx: i }});
        else leftItems.push({{ item: it, idx: i }});
      }}
      if (!leftItems.length && rightItems.length > 1) leftItems.push(rightItems.shift());
      if (!rightItems.length && leftItems.length > 1) rightItems.push(leftItems.pop());

      const maxPerCol = Math.max(1, leftItems.length, rightItems.length);
      const unifiedSlotH = Math.min(430, Math.floor((BH - 96) / maxPerCol));
      const blockBottom = Y0 + 82 + maxPerCol * unifiedSlotH - 22;

      // 中央纵贯媒介分割轴 + VS 锚徽（与对照块高度精准对齐，绝不悬空多出半截）
      const axY0 = Y0 + 16;
      const axY1 = axY0 + (blockBottom - axY0) * pAxis;
      const midY = (Y0 + 82 + blockBottom) * 0.5;
      if (COMP_ID === "blueprint_draft") {{
        L.base.save();
        L.base.strokeStyle = "rgba(223,246,255,0.65)";
        L.base.lineWidth = 2.5;
        L.base.setLineDash([12, 8]);
        L.base.beginPath();
        L.base.moveTo(midX, axY0);
        L.base.lineTo(midX, axY1);
        L.base.stroke();
        L.base.restore();
      }} else {{
        L.ink.save();
        L.ink.strokeStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.45)" : THEME.muted;
        L.ink.lineWidth = 3;
        drawOrganicPoly(L.ink, [[midX, axY0], [midX, axY1]], boil, 1.6, {{ stroke: true, seed: 91 }});
        L.ink.restore();
      }}
      // 中央 VS 圆形徽章（确保文字始终绘制在圆徽所在顶层之上）
      const useTopBadge = (COMP_ID === "blueprint_draft" || COMP_ID === "ink_wash_paper" || COMP_ID === "crt_phosphor");
      const badgeCtx = useTopBadge ? L.hi : L.base;
      badgeCtx.save();
      badgeCtx.fillStyle = COMP_ID === "risograph_print" ? RISO_PLATES[1] : THEME.accent;
      badgeCtx.beginPath();
      badgeCtx.arc(midX, midY, 34, 0, Math.PI * 2);
      badgeCtx.fill();
      badgeCtx.restore();
      const vsTxtCtx = useTopBadge ? badgeCtx : L.ink;
      vsTxtCtx.save();
      vsTxtCtx.fillStyle = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor") ? "#0B1628" : (COMP_ID === "ink_wash_paper" ? "#F7F1E3" : "#182235");
      vsTxtCtx.font = fontStr(26, 900);
      vsTxtCtx.textAlign = "center";
      vsTxtCtx.textBaseline = "middle";
      vsTxtCtx.fillText("VS", midX, midY);
      vsTxtCtx.restore();

      function drawSide(list, isGood, sx0) {{
        const sideCol = isGood ? THEME.good : THEME.bad;
        const headTag = isGood ? "✓  正解" : "✗  误区";
        const pSide = clamp(0.38 + 0.62 * Cadence.springSettle(localT, isGood ? 0.12 : 0.04, 7.6, 0.54), 0.38, 1.0);
        const slotH = unifiedSlotH;

        // 顶部栏头标
        if (COMP_ID === "risograph_print") {{
          L.base.fillStyle = isGood ? RISO_PLATES[0] : RISO_PLATES[1];
          drawOrganicPoly(L.base, rectPts(sx0, Y0 + 10, colW * pSide, 46), boil, 1.5, {{ close: true, fill: true, seed: isGood ? 102 : 101 }});
        }} else if (COMP_ID === "blueprint_draft") {{
          L.hi.strokeStyle = sideCol;
          L.hi.lineWidth = 2.6;
          L.hi.strokeRect(sx0, Y0 + 10, colW * pSide, 46);
        }} else if (COMP_ID === "ink_wash_paper") {{
          L.hi.fillStyle = sideCol;
          drawOrganicPoly(L.hi, rectPts(sx0, Y0 + 10, 140 * pSide, 44), boil, 1.4, {{ close: true, fill: true, seed: isGood ? 104 : 103 }});
        }} else if (COMP_ID === "watercolor_journal") {{
          L.base.fillStyle = sideCol;
          drawOrganicPoly(L.base, rectPts(sx0, Y0 + 10, colW * 0.65 * pSide, 44), boil, 2.2, {{ close: true, fill: true, seed: isGood ? 106 : 105 }});
        }} else if (COMP_ID === "archive_lighttable") {{
          L.base.fillStyle = "#FFFFFF";
          L.base.fillRect(sx0, Y0 + 10, colW, 46);
          L.hi.fillStyle = sideCol;
          L.hi.fillRect(sx0, Y0 + 10, 10, 46);
        }} else {{
          L.hi.strokeStyle = sideCol;
          L.hi.lineWidth = 2.5;
          L.hi.strokeRect(sx0, Y0 + 10, colW * pSide, 46);
        }}

        const tagCtx = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor") ? L.hi : L.ink;
        tagCtx.save();
        tagCtx.fillStyle = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor") ? sideCol : (COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.92)" : THEME.primary);
        tagCtx.font = fontStr(28, 900);
        tagCtx.textAlign = "left";
        tagCtx.textBaseline = "middle";
        tagCtx.fillText(headTag, sx0 + (COMP_ID === "ink_wash_paper" ? 156 : 18), Y0 + 33);
        tagCtx.restore();

        for (let j = 0; j < list.length; j++) {{
          const entry = list[j];
          const it = entry.item;
          const sy = Y0 + 82 + j * slotH;
          const cardH = slotH - 22;

          // 仅在物理层画极克制的对照域底纹（正解侧饱和、误区侧虚线轮廓）
          if (COMP_ID === "blueprint_draft") {{
            L.base.save();
            L.base.strokeStyle = isGood ? THEME.primary : "rgba(223,246,255,0.42)";
            L.base.lineWidth = isGood ? 2.6 : 1.6;
            if (!isGood) L.base.setLineDash([7, 7]);
            L.base.strokeRect(sx0, sy, colW, cardH);
            L.base.restore();
            if (isGood) {{
              drawBlueprintHatch(L.base, sx0 + 4, sy + cardH - 24, colW - 8, 20, 14, "rgba(94,234,212,0.55)");
            }}
          }} else if (COMP_ID === "risograph_print") {{
            L.base.fillStyle = isGood ? "rgba(0, 224, 0, 0.30)" : "rgba(0, 0, 180, 0.14)";
            drawOrganicPoly(L.base, rectPts(sx0, sy, colW, cardH), boil, 1.8, {{ close: true, fill: true, seed: 120 + entry.idx }});
            if (isGood) {{
              L.base.fillStyle = RISO_PLATES[0];
              L.base.fillRect(sx0, sy + cardH - 12, colW, 12);
            }}
          }} else if (COMP_ID === "ink_wash_paper") {{
            L.base.fillStyle = isGood ? "rgba(0,0,0,0.16)" : "rgba(0,0,0,0.06)";
            drawOrganicPoly(L.base, rectPts(sx0, sy, colW, cardH), boil, 2.4, {{ close: true, fill: true, seed: 130 + entry.idx }});
            if (isGood) {{
              L.hi.strokeStyle = THEME.good;
              L.hi.lineWidth = 3;
              drawOrganicPoly(L.hi, rectPts(sx0 + 6, sy + 6, colW - 12, cardH - 12), boil, 1.5, {{ close: true, stroke: true, seed: 135 + entry.idx }});
            }}
          }} else if (COMP_ID === "watercolor_journal") {{
            L.base.fillStyle = isGood ? "rgba(77,124,102,0.32)" : "rgba(184,85,94,0.20)";
            drawOrganicPoly(L.base, rectPts(sx0, sy, colW, cardH), boil, 2.6, {{ close: true, fill: true, seed: 140 + entry.idx }});
            L.ink.strokeStyle = THEME.primary;
            L.ink.lineWidth = isGood ? 2.4 : 1.5;
            drawOrganicPoly(L.ink, rectPts(sx0 + 3, sy + 3, colW - 6, cardH - 6), boil, 1.7, {{ close: true, stroke: true, seed: 145 + entry.idx }});
          }} else if (COMP_ID === "archive_lighttable") {{
            L.base.fillStyle = isGood ? "#FFFFFF" : "#F6F3EC";
            L.base.fillRect(sx0, sy, colW, cardH);
            L.hi.fillStyle = sideCol;
            L.hi.fillRect(sx0, sy, colW, 6);
          }} else {{
            L.base.strokeStyle = sideCol;
            L.base.lineWidth = isGood ? 3 : 1.6;
            L.base.strokeRect(sx0, sy, colW, cardH);
            if (isGood) {{
              L.hi.strokeStyle = sideCol;
              L.hi.lineWidth = 2;
              L.hi.strokeRect(sx0 + 4, sy + 4, colW - 8, cardH - 8);
            }}
          }}

          const lbl = String(it.label || "");
          const sub = String(it.subtitle || "");
          const pad = 26;
          const topPad = cardH >= 300 ? 58 : 24;
          const lblSz = cardH >= 300 ? 40 : 34;
          const lineStep = cardH >= 300 ? 52 : 42;
          L.ink.save();
          L.ink.font = fontStr(lblSz, 800);
          const lblLines = wrapLines(L.ink, lbl, colW - pad * 2, 2);
          L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
          L.ink.textAlign = "left";
          L.ink.textBaseline = "top";
          for (let li = 0; li < lblLines.length; li++) {{
            L.ink.fillText(lblLines[li], sx0 + pad, sy + topPad + li * lineStep);
          }}
          if (isPrimary) {{
            registerWorldText(sc.id + "__item_" + entry.idx, lbl, sx0 + pad, sy + topPad - 2, sx0 + colW - pad, sy + topPad + lblLines.length * lineStep, tCam, false);
          }}
          if (sub) {{
            L.ink.font = fontStr(cardH >= 300 ? 28 : 24, 600);
            const subLines = wrapLines(L.ink, sub, colW - pad * 2, 3);
            L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.62)" : THEME.muted;
            const subY = sy + topPad + 20 + lblLines.length * lineStep;
            for (let si = 0; si < subLines.length; si++) {{
              L.ink.fillText(subLines[si], sx0 + pad, subY + si * 38);
            }}
          }}
          L.ink.restore();
        }}
      }}

      drawSide(leftItems, false, X0);
      drawSide(rightItems, true, midX + gap * 0.5);
    }}

    // ── 原型 4：proportion（巨型几何环形占比量角器 + 引线图例） ──
    function drawProportion(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 4);
      const vals = shown.map(function (it) {{ return Math.max(1, Number(it.value || 1)); }});
      const sumV = Math.max(1e-5, vals.reduce(function (a, b) {{ return a + b; }}, 0));
      const pSweep = clamp(0.30 + 0.70 * Cadence.springSettle(localT, 0.04, 6.8, 0.58), 0.30, 1.0);

      const cx = X0 + 215;
      const cy = Y0 + 215;
      const rad = 165;
      const ringW = 46;

      // 外圈量角器刻度（36 格）
      L.base.save();
      L.base.strokeStyle = COMP_ID === "blueprint_draft" ? "rgba(223,246,255,0.40)" : "rgba(0,0,0,0.22)";
      L.base.lineWidth = 2;
      for (let k = 0; k < 36; k++) {{
        const ang = (k / 36) * Math.PI * 2;
        const r0 = rad + 30;
        const r1 = rad + (k % 3 === 0 ? 44 : 36);
        L.base.beginPath();
        L.base.moveTo(cx + Math.cos(ang) * r0, cy + Math.sin(ang) * r0);
        L.base.lineTo(cx + Math.cos(ang) * r1, cy + Math.sin(ang) * r1);
        L.base.stroke();
      }}
      L.base.restore();

      // 分段几何环
      let curA = -Math.PI * 0.5;
      for (let i = 0; i < shown.length; i++) {{
        const frac = vals[i] / sumV;
        const span = frac * Math.PI * 2 * pSweep;
        const ctxSeg = (COMP_ID === "ink_wash_paper" && i === 0) ? L.hi : L.base;
        ctxSeg.save();
        ctxSeg.strokeStyle = COMP_ID === "risograph_print" ? RISO_PLATES[i % RISO_PLATES.length] : THEME.series[i % THEME.series.length];
        ctxSeg.lineWidth = ringW;
        ctxSeg.lineCap = "butt";
        ctxSeg.beginPath();
        ctxSeg.arc(cx, cy, rad, curA, curA + Math.max(0.06, span - 0.03));
        ctxSeg.stroke();
        ctxSeg.restore();
        curA += span;
      }}

      // 中心主占比大数字
      const leadPct = Math.round((vals[0] / sumV) * 100 * pSweep) + "%";
      const numCtx = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor") ? L.hi : L.ink;
      numCtx.save();
      numCtx.fillStyle = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor") ? THEME.accent : (COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary);
      numCtx.font = fontStr(66, 900);
      numCtx.textAlign = "center";
      numCtx.textBaseline = "middle";
      numCtx.fillText(leadPct, cx, cy - 6);
      numCtx.restore();

      // 右侧图例与数值列表
      const lx = X0 + 445;
      const lwMax = BW - 455;
      const stepY = Math.min(118, Math.floor(390 / Math.max(1, shown.length)));
      for (let i = 0; i < shown.length; i++) {{
        const it = shown[i];
        const pct = Math.round((vals[i] / sumV) * 100 * pSweep) + "%";
        const iy = Y0 + 42 + i * stepY;
        const swatchCtx = (COMP_ID === "ink_wash_paper" && i === 0) ? L.hi : L.base;
        swatchCtx.fillStyle = COMP_ID === "risograph_print" ? RISO_PLATES[i % RISO_PLATES.length] : THEME.series[i % THEME.series.length];
        swatchCtx.fillRect(lx, iy + 6, 22, 22);

        const lbl = String(it.label || ("项 " + (i + 1)));
        const lsz = fitFont(L.ink, lbl, lwMax - 110, 32, 24, 800);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.92)" : THEME.primary;
        L.ink.textAlign = "left";
        L.ink.textBaseline = "top";
        L.ink.fillText(lbl, lx + 34, iy);
        if (isPrimary) {{
          registerWorldText(sc.id + "__item_" + i, lbl, lx + 34, iy, lx + 34 + Math.min(lwMax - 110, L.ink.measureText(lbl).width + 6), iy + lsz * 1.15, tCam, false);
        }}

        L.ink.font = fontStr(32, 900);
        L.ink.textAlign = "right";
        L.ink.fillText(pct, X0 + BW - 4, iy);
        if (it.subtitle) {{
          fitFont(L.ink, String(it.subtitle), lwMax - 34, 22, 18, 600);
          L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.58)" : THEME.muted;
          L.ink.textAlign = "left";
          L.ink.fillText(String(it.subtitle), lx + 34, iy + lsz + 8);
        }}
      }}
    }}

    // ── 原型 5：day_night（日夜/双阶段弧轨接力构图） ──
    function drawDayNight(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 2);
      for (let i = 0; i < shown.length; i++) {{
        const it = shown[i];
        const isDay = i === 0;
        const sy = Y0 + 24 + i * 285;
        const p = clamp(0.38 + 0.62 * Cadence.springSettle(localT, 0.05 + i * 0.14, 7.2, 0.54), 0.38, 1.0);
        const cx = X0 + 96;
        const cy = sy + 96;

        // 太阳 / 弯月天象几何标识
        const iconCtx = (COMP_ID === "blueprint_draft" || COMP_ID === "crt_phosphor" || COMP_ID === "ink_wash_paper") ? L.hi : L.base;
        iconCtx.save();
        iconCtx.fillStyle = COMP_ID === "risograph_print" ? RISO_PLATES[isDay ? 3 : 0] : (isDay ? THEME.accent : THEME.accent2);
        iconCtx.beginPath();
        iconCtx.arc(cx, cy, 48 * p, 0, Math.PI * 2);
        iconCtx.fill();
        if (!isDay) {{
          iconCtx.globalCompositeOperation = "destination-out";
          iconCtx.beginPath();
          iconCtx.arc(cx + 22, cy - 14, 38 * p, 0, Math.PI * 2);
          iconCtx.fill();
        }}
        iconCtx.restore();

        const tx = X0 + 188;
        const tw = BW - 200;
        const tag = String(it.tag || (isDay ? "前段 · 昼" : "后段 · 夜"));
        L.ink.save();
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.60)" : THEME.muted;
        L.ink.font = fontStr(24, 800);
        L.ink.textAlign = "left";
        L.ink.textBaseline = "top";
        L.ink.fillText(tag, tx, sy + 28);

        const lbl = String(it.label || "");
        const lsz = fitFont(L.ink, lbl, tw, 40, 28, 900);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
        L.ink.fillText(lbl, tx, sy + 64);
        if (isPrimary) {{
          registerWorldText(sc.id + "__item_" + i, lbl, tx, sy + 64, tx + Math.min(tw, L.ink.measureText(lbl).width + 8), sy + 64 + lsz * 1.15, tCam, false);
        }}
        if (it.subtitle) {{
          fitFont(L.ink, String(it.subtitle), tw, 26, 20, 600);
          L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.62)" : THEME.muted;
          L.ink.fillText(String(it.subtitle), tx, sy + 76 + lsz);
        }}
        L.ink.restore();

        if (i === 0 && shown.length > 1) {{
          L.base.save();
          L.base.strokeStyle = COMP_ID === "risograph_print" ? RISO_PLATES[0] : THEME.accent;
          L.base.lineWidth = 3;
          drawOrganicPoly(L.base, [[cx, cy + 62], [cx, sy + 275]], boil, 1.5, {{ stroke: true, seed: 160 }});
          L.base.restore();
        }}
      }}
    }}

    // ── 原型 6：chips（2x2 错落铭牌 / 胶片索引 / 邮票网格） ──
    function drawChips(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const shown = items.slice(0, 4);
      const cols = shown.length <= 2 ? 1 : 2;
      const gapX = 28;
      const gapY = 28;
      const cellW = cols === 1 ? BW : (BW - gapX) * 0.5;
      const rows = Math.ceil(shown.length / cols);
      const cellH = Math.min(240, Math.floor((BH - 36 - gapY * (rows - 1)) / Math.max(1, rows)));

      for (let i = 0; i < shown.length; i++) {{
        const it = shown[i];
        const col = i % cols;
        const row = Math.floor(i / cols);
        const staggerY = (cols === 2 && col === 1) ? 18 : 0;
        const cx = X0 + col * (cellW + gapX);
        const cy = Y0 + 18 + row * (cellH + gapY) + staggerY;
        const p = clamp(0.36 + 0.64 * Cadence.springSettle(localT, 0.04 + i * 0.09, 7.8, 0.52), 0.36, 1.0);

        if (COMP_ID === "blueprint_draft") {{
          L.base.strokeStyle = THEME.primary;
          L.base.lineWidth = 2.4;
          L.base.strokeRect(cx, cy, cellW, cellH);
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(cx, cy, 36 * p, 6);
        }} else if (COMP_ID === "risograph_print") {{
          L.base.fillStyle = RISO_SOFT_PLATES[i % RISO_SOFT_PLATES.length];
          drawOrganicPoly(L.base, rectPts(cx, cy, cellW, cellH), boil, 1.8, {{ close: true, fill: true, seed: 180 + i }});
          L.base.fillStyle = RISO_PLATES[i % RISO_PLATES.length];
          L.base.fillRect(cx, cy, 12, cellH * p);
        }} else if (COMP_ID === "ink_wash_paper") {{
          L.base.fillStyle = "rgba(0,0,0,0.09)";
          drawOrganicPoly(L.base, rectPts(cx, cy, cellW, cellH), boil, 2.2, {{ close: true, fill: true, seed: 185 + i }});
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(cx + 18, cy + 20, 12, 34);
        }} else if (COMP_ID === "watercolor_journal") {{
          L.base.fillStyle = THEME.series[i % THEME.series.length];
          L.base.save();
          L.base.globalAlpha = 0.28;
          drawOrganicPoly(L.base, rectPts(cx, cy, cellW, cellH), boil, 2.5, {{ close: true, fill: true, seed: 190 + i }});
          L.base.restore();
          L.ink.strokeStyle = THEME.primary;
          L.ink.lineWidth = 2;
          drawOrganicPoly(L.ink, rectPts(cx + 3, cy + 3, cellW - 6, cellH - 6), boil, 1.6, {{ close: true, stroke: true, seed: 194 + i }});
        }} else if (COMP_ID === "archive_lighttable") {{
          L.base.fillStyle = "#FFFFFF";
          L.base.fillRect(cx, cy, cellW, cellH);
          L.hi.fillStyle = THEME.accent;
          L.hi.fillRect(cx, cy, cellW * 0.25, 6);
        }} else {{
          L.base.strokeStyle = THEME.series[i % THEME.series.length];
          L.base.lineWidth = 2.6;
          L.base.strokeRect(cx, cy, cellW, cellH);
        }}

        const lbl = String(it.label || ("要点 " + (i + 1)));
        const ord = String(i + 1).padStart(2, "0");
        L.ink.save();
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.52)" : THEME.muted;
        L.ink.font = fontStr(22, 800);
        L.ink.textAlign = "left";
        L.ink.textBaseline = "top";
        L.ink.fillText(ord, cx + 38, cy + 22);

        L.ink.font = fontStr(cols === 2 ? 33 : 38, 800);
        const lines = wrapLines(L.ink, lbl, cellW - 56, 2);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
        for (let li = 0; li < lines.length; li++) {{
          L.ink.fillText(lines[li], cx + 30, cy + 62 + li * 42);
        }}
        if (isPrimary) {{
          registerWorldText(sc.id + "__item_" + i, lbl, cx + 30, cy + 60, cx + cellW - 24, cy + 64 + lines.length * 42, tCam, false);
        }}
        L.ink.restore();
      }}
    }}

    // ── 原型 7：kinetic_text（杂志扉页级非对称大字海报） ──
    function drawKineticText(L, sc, items, X0, Y0, BW, BH, localT, boil, tCam, isPrimary) {{
      const p = clamp(0.35 + 0.65 * Cadence.springSettle(localT, 0.04, 7.2, 0.56), 0.35, 1.0);
      const leadItem = items[0] || {{ label: sc.title, subtitle: sc.subtitle || "" }};
      const quote = String(leadItem.label || sc.title);
      const sub = String(leadItem.subtitle || sc.subtitle || "");

      // 左侧竖贯主强调轴线（直接立在物理纸面上，绝不套圆角框）
      const railH = Math.min(360, BH * 0.62) * p;
      if (COMP_ID === "ink_wash_paper") {{
        L.hi.fillStyle = THEME.accent;
        drawOrganicPoly(L.hi, rectPts(X0 + 8, Y0 + 30, 14, railH), boil, 1.6, {{ close: true, fill: true, seed: 201 }});
      }} else if (COMP_ID === "risograph_print") {{
        L.base.fillStyle = RISO_PLATES[0];
        L.base.fillRect(X0 + 6, Y0 + 28, 18, railH);
        L.base.fillStyle = RISO_PLATES[1];
        L.base.fillRect(X0 + 28, Y0 + 42, 8, railH * 0.72);
      }} else if (COMP_ID === "blueprint_draft") {{
        L.hi.fillStyle = THEME.accent;
        L.hi.fillRect(X0 + 6, Y0 + 28, 10, railH);
        L.base.strokeStyle = "rgba(223,246,255,0.45)";
        L.base.lineWidth = 1.6;
        L.base.beginPath();
        L.base.moveTo(X0 + 24, Y0 + 28);
        L.base.lineTo(X0 + 24, Y0 + 28 + railH);
        L.base.stroke();
      }} else if (COMP_ID === "watercolor_journal") {{
        L.base.fillStyle = "rgba(50,100,150,0.45)";
        drawOrganicPoly(L.base, rectPts(X0 + 4, Y0 + 24, 24, railH), boil, 2.5, {{ close: true, fill: true, seed: 205 }});
      }} else {{
        L.hi.fillStyle = THEME.accent;
        L.hi.fillRect(X0 + 8, Y0 + 28, 10, railH);
      }}

      const tx = X0 + 58;
      const tw = BW - 80;
      L.ink.save();
      L.ink.font = fontStr(56, 900);
      const qLines = wrapLines(L.ink, quote, tw, 3);
      L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.94)" : THEME.primary;
      L.ink.textAlign = "left";
      L.ink.textBaseline = "top";
      for (let li = 0; li < qLines.length; li++) {{
        L.ink.fillText(qLines[li], tx, Y0 + 38 + li * 74);
      }}
      if (isPrimary && quote !== sc.title) {{
        registerWorldText(sc.id + "__item_0", quote, tx, Y0 + 36, tx + tw, Y0 + 40 + qLines.length * 74, tCam, false);
      }}
      if (sub) {{
        L.ink.font = fontStr(32, 700);
        const sLines = wrapLines(L.ink, sub, tw, 2);
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.62)" : THEME.muted;
        const sy = Y0 + 68 + qLines.length * 74;
        for (let si = 0; si < sLines.length; si++) {{
          L.ink.fillText(sLines[si], tx, sy + si * 44);
        }}
      }}

      // 若有附加论点（第 2~3 条）以精炼引线横排展示
      for (let k = 1; k < Math.min(3, items.length); k++) {{
        const extra = items[k];
        const ey = Y0 + 345 + (k - 1) * 92;
        if (ey + 60 > Y0 + BH) break;
        const elbl = String(extra.label || "");
        L.ink.fillStyle = COMP_ID === "ink_wash_paper" ? "rgba(0,0,0,0.88)" : THEME.primary;
        const esz = fitFont(L.ink, "—  " + elbl, tw, 34, 24, 700);
        L.ink.fillText("—  " + elbl, tx, ey);
        if (isPrimary && elbl) {{
          registerWorldText(sc.id + "__item_" + k, elbl, tx, ey, tx + Math.min(tw, L.ink.measureText("—  " + elbl).width + 8), ey + esz * 1.15, tCam, false);
        }}
      }}
      L.ink.restore();
    }}

    // 6) 计算当前时刻的跨幕原生媒介转场与节拍错版弹跳
    function computeTransitionState(t) {{
      for (let i = 1; i < SCENES.length; i++) {{
        const cutT = SCENES[i].start_sec;
        const t0 = cutT - TRANS_PRE;
        const t1 = cutT + TRANS_POST;
        if (t >= t0 && t <= t1) {{
          return {{
            progress: clamp((t - t0) / Math.max(0.05, t1 - t0), 0, 1),
            type: SCENES[i - 1].native_transition || THEME.nativeTransition,
            cx: W * 0.5,
            cy: H * 0.36,
          }};
        }}
      }}
      return null;
    }}

    function computeBeatKick(t) {{
      let kick = 0;
      const evs = stage.getEvents();
      for (let i = 0; i < evs.length; i++) {{
        const dt = t - evs[i].t;
        if (dt >= 0 && dt < 0.24 && evs[i].type !== "silence") {{
          kick = Math.max(kick, Math.exp(-dt * 14.0) * (evs[i].intensity || 0.8) * 0.75);
        }}
      }}
      return clamp(kick, 0, 1.0);
    }}

    // 7) 确定性主渲染函数：任意时刻 t 纯函数可重入
    stage.setRenderer(function renderFrame(t) {{
      const tt = clamp(Number(t) || 0, 0, DUR);
      const lt = Cadence.layeredTime(tt, {{ motionFps: CFG.cadenceFps, camFps: CFG.fps }});
      layers.clear();

      // 找到当前主幕（以及过渡窗口内的相邻幕）
      let curIdx = 0;
      for (let i = 0; i < SCENES.length; i++) {{
        if (tt >= SCENES[i].start_sec - 1e-6) curIdx = i;
      }}
      const drawIndices = [];
      if (CFG.continuousStage) {{
        for (let i = Math.max(0, curIdx - 1); i <= Math.min(SCENES.length - 1, curIdx + 1); i++) {{
          // 仅绘制在当前摄影机世界视口附近的幕，避免多余开销
          const camSt = camera.stateAt(lt.tCam);
          const dist = Math.hypot(Number(SCENES[i].world_x || 0) - camSt.x, Number(SCENES[i].world_y || 0) - camSt.y);
          if (i === curIdx || dist < 1650) {{
            drawIndices.push(i);
          }}
        }}
      }} else {{
        drawIndices.push(curIdx);
      }}

      for (let k = 0; k < drawIndices.length; k++) {{
        drawParallaxDecor(SCENES[drawIndices[k]], lt, lt.tCam);
      }}
      for (let k = 0; k < drawIndices.length; k++) {{
        const idx = drawIndices[k];
        drawSceneForeground(SCENES[idx], lt, lt.tCam, idx === curIdx);
      }}

      const trans = computeTransitionState(lt.tCam);
      const beatKick = computeBeatKick(lt.tCam);
      const renderParams = {{
        camera: camera,
        transition: trans,
        beatKick: beatKick,
        overlayAlpha: false,
      }};
      // 为孔版套印提供克制的 1.8px 基础错位 + 节拍弹跳，兼顾真 Riso 错版感与汉字锐利清晰度
      if (COMP_ID === "risograph_print") {{
        const boil = lt.boilIdx;
        const j0 = Math.sin(boil * 1.7 + 0.3) * 0.55;
        const j1 = Math.cos(boil * 2.3 + 1.1) * 0.55;
        const j2 = Math.sin(boil * 2.9 + 2.4) * 0.55;
        const kAmp = 1.0 + beatKick * 2.6;
        renderParams.plateOffsets = [
          (-1.7 + j0) * kAmp, (1.1 - j1) * kAmp,
          (1.6 + j1) * kAmp, (-1.2 + j2) * kAmp,
          (-1.0 - j2) * kAmp, (-1.5 + j0) * kAmp,
        ];
      }}
      compositor.render(lt.tCam, renderParams);
    }});

    // 等待字体加载完成后首帧就绪
    const fontWait = (document.fonts && document.fonts.ready)
      ? document.fonts.load("800 48px " + FF).catch(function () {{}}).then(function () {{ return document.fonts.ready; }})
      : Promise.resolve();
    fontWait.then(function () {{
      stage.seek(0, 0);
      stage.markReady(true);
    }});
  }})();
  </script>
</body>
</html>
"""


def prepare_opuscar_stage_dir(
    work_dir: Path,
    sections: List[Dict[str, Any]],
    mat_cfg: Dict[str, Any],
    *,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    continuous_stage: bool = True,
    sound_plan: Optional[Dict[str, Any]] = None,
) -> Path:
    """将 Opuscar WebGL2 运行时、目标物理合成器与商业中文字体安全注入工作目录，供本地 HTTP 服务加载。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    comp_id = str(mat_cfg["compositor_id"])

    rt_dst = work_dir / "opuscar_runtime"
    comp_dst = rt_dst / "compositors"
    comp_dst.mkdir(parents=True, exist_ok=True)

    for rel_name in ("camera_rig.js", "cadence.js", "stage_contract.js"):
        src_p = OPUSCAR_RUNTIME_DIR / rel_name
        if not src_p.is_file():
            raise FileNotFoundError(f"缺少 Opuscar 运行时文件: {src_p}")
        dst_p = rt_dst / rel_name
        if not dst_p.is_file():
            shutil.copy2(src_p, dst_p)

    for comp_file in ("registry.js", f"{comp_id}.js"):
        src_c = OPUSCAR_RUNTIME_DIR / "compositors" / comp_file
        if not src_c.is_file():
            raise FileNotFoundError(f"缺少 Opuscar 物理材质合成器: {src_c}")
        dst_c = comp_dst / comp_file
        if not dst_c.is_file():
            shutil.copy2(src_c, dst_c)

    font_path = find_commercial_font(mat_cfg.get("font_candidates"))
    font_rel: Optional[str] = None
    if font_path and Path(font_path).is_file():
        f_dir = work_dir / "fonts"
        f_dir.mkdir(parents=True, exist_ok=True)
        dst_f = f_dir / Path(font_path).name
        if not dst_f.exists():
            shutil.copy2(font_path, dst_f)
        font_rel = f"fonts/{dst_f.name}"

    html_src = build_opuscar_scene_html(
        sections,
        mat_cfg,
        font_rel_url=font_rel,
        width=width,
        height=height,
        fps=fps,
        continuous_stage=continuous_stage,
        sound_plan=sound_plan,
    )
    (work_dir / "index.html").write_text(html_src, encoding="utf-8")
    return work_dir


def _run_opuscar_readcheck(
    br: Dict[str, Any],
    stage_dir: Path,
    rc_out: Path,
    *,
    width: int,
    height: int,
    dur: float,
    env: Dict[str, str],
) -> Tuple[int, Dict[str, Any]]:
    res = subprocess.run(
        [
            str(br["node_bin"]),
            str(SCRIPTS_DIR / "capture_html_video.mjs"),
            str(stage_dir),
            "--page", "index.html",
            "--readcheck",
            "--readcheck-out", str(rc_out),
            "--size", f"{int(width)}x{int(height)}",
            "--dur", f"{float(dur):.4f}",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    report: Dict[str, Any] = {}
    if rc_out.is_file():
        try:
            report = json.loads(rc_out.read_text(encoding="utf-8"))
        except Exception:
            report = {}
    return int(res.returncode), report


def _slice_continuous_mp4_to_scenes(
    master_mp4: Path,
    norm_sections: List[Dict[str, Any]],
    slice_outputs: List[Path],
    fps: int,
) -> List[Path]:
    """将连续摄影机母片按各幕边界精准切片为 BT.709 CFR 独立 MP4，无缝回流 Step1->Step4->Step8->render_mp4。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("切片连续舞台需要 ffmpeg。")
    out_paths: List[Path] = []
    for sc, out_p in zip(norm_sections, slice_outputs):
        out_p.parent.mkdir(parents=True, exist_ok=True)
        st = max(0.0, float(sc["start_sec"]))
        du = max(0.5, float(sc["duration_sec"]))
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{st:.4f}",
                "-i", str(master_mp4),
                "-t", f"{du:.4f}",
                "-c:v", "libx264", *BT709_FFMPEG_ARGS,
                "-preset", "fast", "-crf", "17",
                "-r", str(int(fps)), *fps_mode_args("cfr"),
                "-an", "-movflags", "+faststart",
                str(out_p),
            ],
            check=True,
        )
        out_paths.append(out_p)
    return out_paths


def render_opuscar_code_broll(
    output_mp4: Path,
    sections: List[Dict[str, Any]],
    *,
    opuscar_style: Optional[str] = None,
    compositor_id: Optional[str] = None,
    visual_preset: Optional[str] = None,
    title: str = "",
    fps: int = DEFAULT_FPS,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    continuous_stage: bool = True,
    slice_outputs: Optional[List[Path]] = None,
    events_out: Optional[Path] = None,
    readcheck: bool = True,
    auto_extend_readcheck: bool = True,
    readcheck_out: Optional[Path] = None,
    stills_dir: Optional[Path] = None,
    synthesize_audio: bool = False,
    audio_out_dir: Optional[Path] = None,
    mux_audio: bool = False,
    workers: int = 1,
    film_grain: float = 0.0,
    sound_plan: Optional[Dict[str, Any]] = None,
    keep_stage_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    新一代 Opuscar 物理材质与连续摄影机代码视觉渲染主入口。
    - 加载真 assets/opuscar_runtime/{camera_rig,cadence,stage_contract}.js 与 6 套 WebGL2 合成器；
    - 运行 --readcheck 阅读时长门禁（支持不足自动拉宽重验）；
    - 导出 window.EV (events.json) 并可选联动 physical_audio_engine 合成 0ms 物理拟音与有机乐器音景；
    - 支持单页多幕连续摄影机渲染 + 按幕精确切片导出（无缝回流 Step1->Step4->Step8->render_mp4）。
    """
    br = detect_browser_renderer()
    if not br.get("available"):
        raise RuntimeError("Opuscar 物理材质渲染需要可用无头 Chrome 与 playwright-core。")
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Opuscar 物理材质渲染需要 ffmpeg。")

    topic_hint = title or " ".join(str(s.get("on_screen_text") or s.get("title") or "") for s in sections[:2])
    mat_cfg = resolve_opuscar_material_config(
        opuscar_style=opuscar_style,
        compositor_id=compositor_id,
        visual_preset=visual_preset,
        topic_hint=topic_hint,
    )
    norm_sections = _normalize_opuscar_sections(sections, mat_cfg)
    if not norm_sections:
        raise ValueError("Opuscar 渲染至少需要 1 个分幕配置。")

    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    ev_path = Path(events_out) if events_out is not None else output_mp4.with_suffix(".events.json")
    ev_path.parent.mkdir(parents=True, exist_ok=True)

    cap_env = dict(os.environ)
    cap_env["FFMPEG_BIN"] = ffmpeg

    tmp_ctx = tempfile.TemporaryDirectory(prefix="svs_opuscar_stage_") if keep_stage_dir is None else None
    try:
        stage_dir = Path(keep_stage_dir) if keep_stage_dir is not None else Path(tmp_ctx.name)
        prepare_opuscar_stage_dir(
            stage_dir,
            norm_sections,
            mat_cfg,
            width=width,
            height=height,
            fps=fps,
            continuous_stage=continuous_stage,
            sound_plan=sound_plan,
        )

        total_dur = round(sum(float(s["duration_sec"]) for s in norm_sections), 3)
        rc_report: Optional[Dict[str, Any]] = None
        if readcheck:
            rc_file = Path(readcheck_out) if readcheck_out is not None else (stage_dir / "readcheck.json")
            rc_code, rc_report = _run_opuscar_readcheck(
                br, stage_dir, rc_file, width=width, height=height, dur=total_dur, env=cap_env
            )
            if rc_code == 1 and auto_extend_readcheck and isinstance(rc_report, dict):
                # 自动按缺口拉宽阅读时长不足的分幕并复验
                sec_extra: Dict[str, float] = {}
                for fail in rc_report.get("failures") or []:
                    fid = str(fail.get("id") or "")
                    sid = fid.split("__", 1)[0]
                    req_s = float(fail.get("required_sec") or 0.0)
                    vis_s = float(fail.get("visible_sec") or 0.0)
                    need_add = max(0.45, req_s - vis_s + 0.50)
                    if sid:
                        sec_extra[sid] = max(sec_extra.get(sid, 0.0), need_add)
                if sec_extra:
                    print(f"[code_broll] [WARN] --readcheck 检出停留不足，自动拉宽分幕时长: {sec_extra}")
                    cur_t = 0.0
                    for sc in norm_sections:
                        add_s = sec_extra.get(sc["id"], 0.0)
                        if add_s > 0.0:
                            sc["duration_sec"] = round(float(sc["duration_sec"]) + add_s, 3)
                        sc["start_sec"] = round(cur_t, 3)
                        sc["end_sec"] = round(cur_t + float(sc["duration_sec"]), 3)
                        cur_t = sc["end_sec"]
                    total_dur = round(cur_t, 3)
                    prepare_opuscar_stage_dir(
                        stage_dir,
                        norm_sections,
                        mat_cfg,
                        width=width,
                        height=height,
                        fps=fps,
                        continuous_stage=continuous_stage,
                        sound_plan=sound_plan,
                    )
                    rc_code, rc_report = _run_opuscar_readcheck(
                        br, stage_dir, rc_file, width=width, height=height, dur=total_dur, env=cap_env
                    )
            if rc_code != 0:
                print(f"[code_broll] [WARN] --readcheck 退出码 {rc_code}: {rc_report.get('failures') if isinstance(rc_report, dict) else rc_report}")

        smoke_p = stage_dir / "smoke.json"
        cap_cmd = [
            str(br["node_bin"]),
            str(SCRIPTS_DIR / "capture_html_video.mjs"),
            str(stage_dir),
            "--page", "index.html",
            "--fps", str(int(fps)),
            "--dur", f"{total_dur:.4f}",
            "--size", f"{int(width)}x{int(height)}",
            "--jpeg",
            "--workers", str(max(1, int(workers))),
            "--export-events", str(ev_path.resolve()),
            "--out", str(output_mp4.resolve()),
            "--smoke-json", str(smoke_p),
        ]
        if float(film_grain) > 0.0:
            cap_cmd.extend(["--film-grain", f"{float(film_grain):.2f}"])

        res = subprocess.run(cap_cmd, capture_output=True, text=True, env=cap_env)
        if res.returncode != 0 or not output_mp4.is_file() or output_mp4.stat().st_size < 4096:
            raise RuntimeError(f"Opuscar 物理材质渲染失败 ({res.returncode}): {(res.stderr or res.stdout)[-500:]}")

        stills_out_str: Optional[str] = None
        if stills_dir is not None:
            st_dir = Path(stills_dir)
            st_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    str(br["node_bin"]),
                    str(SCRIPTS_DIR / "capture_html_video.mjs"),
                    str(stage_dir),
                    "--page", "index.html",
                    "--stills", "scenes",
                    "--size", f"{int(width)}x{int(height)}",
                    "--out-dir", str(st_dir.resolve()),
                ],
                capture_output=True,
                text=True,
                env=cap_env,
                check=True,
            )
            stills_out_str = str(st_dir)

        soundscape_manifest: Optional[Dict[str, Any]] = None
        if synthesize_audio or audio_out_dir is not None or mux_audio:
            aud_dir = Path(audio_out_dir) if audio_out_dir is not None else (output_mp4.parent / f"{output_mp4.stem}_audio")
            soundscape_manifest = opuscar_synthesize_soundscape(
                ev_path,
                material_id=mat_cfg["compositor_id"],
                duration_sec=total_dur,
                out_dir=aud_dir,
            )
            if mux_audio and soundscape_manifest:
                master_wav = aud_dir / "master_audio.wav"
                master_m4a = aud_dir / "master_audio.m4a"
                files_map = soundscape_manifest.get("files") or {}
                master_info = master_audio_true_peak_safe(
                    master_wav,
                    out_m4a=master_m4a,
                    music_wav=files_map.get("music"),
                    foley_wav=files_map.get("foley"),
                    ambience_wav=files_map.get("ambience"),
                )
                soundscape_manifest["master"] = master_info
                mux_tmp = output_mp4.with_name(output_mp4.stem + ".muxtmp.mp4")
                subprocess.run(
                    [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(output_mp4),
                        "-i", str(master_m4a),
                        "-c:v", "copy", "-c:a", "copy",
                        "-shortest", "-movflags", "+faststart",
                        str(mux_tmp),
                    ],
                    check=True,
                )
                os.replace(mux_tmp, output_mp4)

        sliced_paths: List[Path] = []
        if continuous_stage and slice_outputs:
            sliced_paths = _slice_continuous_mp4_to_scenes(output_mp4, norm_sections, slice_outputs, fps=fps)

        events_count = 0
        if ev_path.is_file():
            try:
                events_count = len((json.loads(ev_path.read_text(encoding="utf-8")) or {}).get("events") or [])
            except Exception:
                events_count = 0

        return {
            "ok": True,
            "output_mp4": str(output_mp4),
            "visual_engine": "opuscar",
            "style_slug": mat_cfg["style_slug"],
            "compositor_id": mat_cfg["compositor_id"],
            "surface_tone": mat_cfg["surface_tone"],
            "cadence_fps": mat_cfg["cadence_fps"],
            "duration_sec": total_dur,
            "continuous_stage": bool(continuous_stage),
            "sections": norm_sections,
            "events_path": str(ev_path),
            "events_count": events_count,
            "readcheck": rc_report,
            "stills_dir": stills_out_str,
            "soundscape": soundscape_manifest,
            "slices": [str(p) for p in sliced_paths],
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def render_code_clip(
    output_mp4: Path,
    mode: str,
    title: str,
    items: List[Dict[str, Any]],
    duration_sec: float = 3.0,
    fps: int = DEFAULT_FPS,
    accent_hex: Optional[str] = None,
    bg_hex: Optional[str] = None,
    style_id: Optional[str] = None,
    track: str = "store",
    register: Optional[str] = None,
    anchor_delay_sec: float = 0.15,
    backend: str = "auto",
    clip_asset: Optional[str] = None,
    prefer_dark: bool = False,
    pip_corner: Optional[str] = None,
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
    events_out: Optional[Path] = None,
    readcheck: bool = False,
    synthesize_audio: bool = False,
    mux_audio: bool = False,
) -> Path:
    """统一代码视频渲染入口：默认 legacy 100% 保护旧路径，--visual-engine opuscar 启用连续摄影机与物理材质。"""
    eff_engine = str(visual_engine or "legacy").strip().lower()
    if eff_engine == "opuscar" or (opuscar_style and str(opuscar_style).strip()):
        if str(backend or "auto").lower() != "pillow" and detect_browser_renderer().get("available"):
            render_opuscar_code_broll(
                output_mp4,
                sections=[{
                    "id": "sec_01",
                    "mode": mode,
                    "on_screen_text": title,
                    "items": items,
                    "duration_sec": max(2.6, float(duration_sec)),
                }],
                opuscar_style=opuscar_style,
                visual_preset=visual_preset,
                title=title,
                fps=fps,
                continuous_stage=False,
                events_out=events_out,
                readcheck=bool(readcheck),
                synthesize_audio=bool(synthesize_audio),
                mux_audio=bool(mux_audio),
            )
            return output_mp4

    eff_visual_preset = normalize_opus_style(visual_preset) or _infer_workspace_visual_preset(output_mp4)
    b_norm = str(backend or "auto").lower()
    if b_norm in ("html", "auto"):
        if detect_browser_renderer().get("available"):
            try:
                return render_broll_clip_html(
                    output_mp4, mode, title, items,
                    duration_sec=duration_sec, fps=fps,
                    accent_hex=accent_hex, bg_hex=bg_hex,
                    style_id=style_id, track=track, register=register,
                    anchor_delay_sec=anchor_delay_sec, clip_asset=clip_asset,
                    prefer_dark=prefer_dark,
                    pip_corner=pip_corner,
                    visual_preset=eff_visual_preset,
                )
            except Exception as exc:
                if b_norm == "html":
                    raise
                print(f"[code_broll] [WARN] HTML 后端异常已自动回退 Pillow: {exc}")
        elif b_norm == "html":
            raise RuntimeError("指定 --backend html 但未检测到可用 Chrome/playwright-core")

    return render_broll_clip_pillow(
        output_mp4, mode, title, items,
        duration_sec=duration_sec, fps=fps,
        accent_hex=accent_hex, bg_hex=bg_hex,
        style_id=style_id, track=track, register=register,
        anchor_delay_sec=anchor_delay_sec,
        prefer_dark=prefer_dark,
        pip_corner=pip_corner,
        visual_preset=eff_visual_preset,
    )


def render_spec_scene_html(
    scene_cfg: Dict[str, Any],
    style_id: Optional[str],
    track: str,
    out_mp4: Path,
    backend: str = "auto",
    prefer_dark: bool = False,
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
) -> Path:
    """按 00_code_spec.json 单幕配置渲染独立高阶动效场景 MP4（保留底部字幕洁净带）。"""
    mode = str(scene_cfg.get("mode") or "kinetic_text")
    title = str(scene_cfg.get("on_screen_text") or scene_cfg.get("title") or scene_cfg.get("name") or "核心重点")
    fallback_sub = str(scene_cfg.get("subtitle") or scene_cfg.get("caption") or "").strip()
    items = scene_cfg.get("items") or [
        {"label": title, "subtitle": fallback_sub}
    ]
    dur = max(2.6, float(scene_cfg.get("duration_sec", 3.5)))
    eff_dark = bool(prefer_dark or scene_cfg.get("prefer_dark"))
    eff_preset = normalize_opus_style(scene_cfg.get("visual_preset") or visual_preset)
    eff_engine = str(scene_cfg.get("visual_engine") or visual_engine or "legacy").strip().lower()
    eff_ostyle = scene_cfg.get("opuscar_style") or opuscar_style
    return render_code_clip(
        out_mp4,
        mode=mode,
        title=title,
        items=items,
        duration_sec=dur,
        style_id=style_id,
        track=track,
        register=scene_cfg.get("register"),
        accent_hex=scene_cfg.get("accent_hex"),
        bg_hex=scene_cfg.get("bg_hex"),
        backend=backend,
        clip_asset=scene_cfg.get("clip_asset"),
        prefer_dark=eff_dark,
        visual_preset=eff_preset,
        visual_engine=eff_engine,
        opuscar_style=eff_ostyle,
    )


def render_spec_scenes_batch(
    scene_tasks: List[Tuple[Dict[str, Any], Path]],
    style_id: Optional[str],
    track: str,
    backend: str = "auto",
    fps: int = DEFAULT_FPS,
    prefer_dark: bool = False,
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
    continuous_stage: bool = False,
    continuous_out_mp4: Optional[Path] = None,
    events_out: Optional[Path] = None,
    stills_dir: Optional[Path] = None,
    synthesize_audio: bool = False,
    readcheck: bool = True,
) -> List[Path]:
    """单 Chrome 实例多幕批处理渲染；当 visual_engine='opuscar' 时支持单舞台跨幕连续摄影机渲染与按幕切片回流。"""
    if not scene_tasks:
        return []
    eff_engine = str(visual_engine or "legacy").strip().lower()
    if eff_engine != "opuscar" and (opuscar_style or any(str(sc.get("visual_engine") or "").lower() == "opuscar" for sc, _ in scene_tasks)):
        eff_engine = "opuscar"

    b_norm = str(backend or "auto").lower()
    br = detect_browser_renderer()
    if eff_engine == "opuscar" and b_norm in ("html", "auto") and br.get("available"):
        use_cont = bool(continuous_stage or len(scene_tasks) > 1)
        sections_list = [dict(sc) for sc, _ in scene_tasks]
        slice_paths = [p for _, p in scene_tasks]
        master_mp4 = continuous_out_mp4 or (
            slice_paths[0].parent / "opuscar_continuous_master.mp4" if use_cont else slice_paths[0]
        )
        render_opuscar_code_broll(
            master_mp4,
            sections=sections_list,
            opuscar_style=opuscar_style,
            visual_preset=visual_preset,
            fps=fps,
            continuous_stage=use_cont,
            slice_outputs=slice_paths if use_cont else None,
            events_out=events_out,
            readcheck=bool(readcheck),
            stills_dir=stills_dir,
            synthesize_audio=bool(synthesize_audio),
        )
        return slice_paths

    if b_norm in ("html", "auto") and br.get("available"):
        try:
            with tempfile.TemporaryDirectory(prefix="svs_html_batch_") as td:
                tdp = Path(td)
                batch_items: List[Dict[str, Any]] = []
                for idx, (sc_cfg, out_mp4) in enumerate(scene_tasks, start=1):
                    out_mp4.parent.mkdir(parents=True, exist_ok=True)
                    mode = str(sc_cfg.get("mode") or "kinetic_text")
                    title = str(sc_cfg.get("on_screen_text") or sc_cfg.get("title") or sc_cfg.get("name") or "核心重点")
                    fallback_sub = str(sc_cfg.get("subtitle") or sc_cfg.get("caption") or "").strip()
                    items = sc_cfg.get("items") or [
                        {"label": title, "subtitle": fallback_sub}
                    ]
                    dur = max(2.6, float(sc_cfg.get("duration_sec", 3.5)))
                    bg_c = sc_cfg.get("bg_hex")
                    eff_preset = normalize_opus_style(sc_cfg.get("visual_preset") or visual_preset)
                    eff_dark = bool(prefer_dark or sc_cfg.get("prefer_dark") or (bg_c and (0.2126 * hex_to_rgba(bg_c, (24, 24, 28, 255))[0] + 0.7152 * hex_to_rgba(bg_c, (24, 24, 28, 255))[1] + 0.0722 * hex_to_rgba(bg_c, (24, 24, 28, 255))[2]) < 120.0))
                    pal = dict(resolve_style_palette(
                        style_id, track=track, register=sc_cfg.get("register"),
                        prefer_dark=eff_dark, visual_preset=eff_preset,
                    ))
                    if sc_cfg.get("bg_hex"):
                        pal["bg_hex"] = sc_cfg["bg_hex"]
                    if sc_cfg.get("accent_hex"):
                        pal["accent_hex"] = sc_cfg["accent_hex"]
                    font_path = find_commercial_font(pal.get("font_candidates"))
                    sub_dir = tdp / f"scene_{idx:02d}"
                    _prepare_html_scene_dir(
                        sub_dir, mode, title, items, dur, pal, font_path,
                        anchor_delay_sec=float(sc_cfg.get("anchor_delay_sec", 0.15)),
                        clip_asset=sc_cfg.get("clip_asset"),
                        fps=fps,
                        visual_preset=eff_preset,
                    )
                    batch_items.append({
                        "projectDir": str(sub_dir),
                        "page": "index.html",
                        "fps": int(fps),
                        "dur": round(dur, 4),
                        "size": f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
                        "jpeg": True,
                        "out": str(out_mp4.resolve()),
                    })
                batch_json_p = tdp / "batch_manifest.json"
                write_json(batch_json_p, {"tasks": batch_items})
                cap_env = dict(os.environ)
                cap_env["FFMPEG_BIN"] = find_bin("ffmpeg")
                res = subprocess.run([
                    str(br["node_bin"]),
                    str(SCRIPTS_DIR / "capture_html_video.mjs"),
                    "--batch-json",
                    str(batch_json_p),
                ], capture_output=True, text=True, env=cap_env)
                if res.returncode == 0 and all(p.is_file() and p.stat().st_size >= 4096 for _, p in scene_tasks):
                    return [p for _, p in scene_tasks]
                if b_norm == "html":
                    raise RuntimeError(f"批量 HTML 渲染失败 ({res.returncode}): {(res.stderr or res.stdout)[-400:]}")
                print(f"[code_broll] [WARN] 批量 HTML 渲染异常，回退逐条 Pillow: {(res.stderr or res.stdout)[-200:]}")
        except Exception as exc:
            if b_norm == "html":
                raise
            print(f"[code_broll] [WARN] 批量 HTML 异常回退 Pillow: {exc}")
    elif b_norm == "html":
        raise RuntimeError("指定 --backend html 但未检测到可用 Chrome/playwright-core")

    return [
        render_spec_scene_html(
            sc_cfg, style_id=style_id, track=track, out_mp4=out_mp4,
            backend="pillow", prefer_dark=prefer_dark, visual_preset=visual_preset,
        )
        for sc_cfg, out_mp4 in scene_tasks
    ]


def generate_demo_media_pack(output_dir: Path, style_id: Optional[str] = None) -> Dict[str, Any]:
    """生成一套完整可用于演示/测试的模拟实拍素材 + 风格化代码补镜 + 对标参考视频。"""
    from PIL import Image, ImageDraw, ImageFont

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 生成演示素材。")
    output_dir.mkdir(parents=True, exist_ok=True)
    font_path = find_commercial_font()
    f_big = ImageFont.truetype(font_path, 68) if font_path else ImageFont.load_default()
    f_sub = ImageFont.truetype(font_path, 40) if font_path else ImageFont.load_default()

    broll_data = output_dir / "code_broll_cost_chart.mp4"
    render_broll_clip_pillow(
        broll_data,
        mode="data_chart",
        title="400元烤羊排成本真相",
        items=[
            {"label": "鲜羊排原料成本", "value": 68, "unit": "%"},
            {"label": "腌制与3小时炭火人工", "value": 24, "unit": "%"},
            {"label": "实际门店净利润", "value": 8, "unit": "%"},
        ],
        duration_sec=3.0,
        style_id=style_id,
    )

    broll_flow = output_dir / "code_broll_process.mp4"
    render_broll_clip_pillow(
        broll_flow,
        mode="flow_diagram",
        title="老赵烧烤三条死规矩",
        items=[
            {"label": "只买清晨现宰鲜羊排", "subtitle": "绝不用冻货充数"},
            {"label": "老师傅腌制2小时+烤3小时", "subtitle": "现点现上保证外焦里嫩"},
            {"label": "不满意现场直接退换", "subtitle": "八年老店底线"},
        ],
        duration_sec=3.2,
        style_id=style_id,
    )

    broll_food = output_dir / "broll_lamb_closeup.mp4"
    proc = subprocess.Popen([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}", "-r", "30",
        "-i", "pipe:0", "-c:v", "libx264", *BT709_FFMPEG_ARGS, str(broll_food),
    ], stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for fi in range(150):
        img = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (54, 34, 24))
        d = ImageDraw.Draw(img)
        shift = int(math.sin(fi / 14.0) * 52)
        d.ellipse([180 + shift, 440, 860 + shift, 1020], fill=(92, 34, 12), outline=(251, 191, 36), width=8)
        d.text((520 + shift, 730), "鲜切烤羊排特写", fill=(255, 255, 255), font=f_big, anchor="mm")
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()

    broll_grill = output_dir / "broll_charcoal_fire.mp4"
    proc2 = subprocess.Popen([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}", "-r", "30",
        "-i", "pipe:0", "-c:v", "libx264", *BT709_FFMPEG_ARGS, str(broll_grill),
    ], stdin=subprocess.PIPE)
    assert proc2.stdin is not None
    for fi in range(150):
        img = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (34, 52, 68))
        d = ImageDraw.Draw(img)
        shift_y = int(math.cos(fi / 12.0) * 44)
        d.rounded_rectangle([140, 420 + shift_y, 820, 960 + shift_y], radius=36, fill=(18, 28, 42), outline=(56, 189, 248), width=6)
        d.text((480, 690 + shift_y), "明档现秤实拍", fill=(255, 255, 255), font=f_big, anchor="mm")
        proc2.stdin.write(img.tobytes())
    proc2.stdin.close()
    proc2.wait()

    bench = output_dir / "benchmark_sample.mp4"
    subprocess.run([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=#1E293B:s=1080x1920:r=30:d=15",
        "-f", "lavfi", "-i", "sine=frequency=330:duration=15",
        "-c:v", "libx264", *BT709_FFMPEG_ARGS, "-c:a", "aac", "-shortest", str(bench),
    ], check=True)

    return {
        "code_broll_cost_chart": str(broll_data),
        "code_broll_process": str(broll_flow),
        "broll_lamb_closeup": str(broll_food),
        "benchmark_sample": str(bench),
    }


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="生成风格谱同步代码驱动叙事补镜视频")
    parser.add_argument("--output-dir", help="生成整套演示补镜素材到指定目录")
    parser.add_argument("--output", help="单条或连续舞台 MP4 输出路径")
    parser.add_argument("--spec-json", help="直接读取 00_code_spec.json 渲染多幕连续舞台或分幕切片")
    parser.add_argument("--slice-dir", help="配合 --continuous-stage 与 --spec-json 按幕切片导出目录")
    parser.add_argument(
        "--mode",
        choices=["kinetic_text", "data_chart", "flow_diagram", "proportion", "day_night", "chips", "versus"],
        default="kinetic_text",
    )
    parser.add_argument("--title", default="核心重点")
    parser.add_argument("--items-json", help="JSON 字符串形式的条目列表")
    parser.add_argument("--duration", type=float, default=3.0)
    parser.add_argument("--style-id", help="绑定风格谱 ID (style_01 ~ style_24)")
    parser.add_argument("--visual-preset", choices=list(OPUS_PRESET_IDS), help="7 大美学预设")
    parser.add_argument(
        "--visual-engine",
        choices=list(VALID_VISUAL_ENGINES),
        default="legacy",
        help="代码制片视觉引擎（legacy=传统DOM卡片 / opuscar=连续摄影机与物理材质）",
    )
    parser.add_argument("--opuscar-style", default=None, help="99 套美学 slug 或 6 大物理材质 ID")
    parser.add_argument("--continuous-stage", action="store_true", help="启用单舞台跨幕连续摄影机渲染")
    parser.add_argument("--export-events", default=None, help="导出 window.EV 事件 JSON 路径")
    parser.add_argument("--readcheck", action="store_true", help="渲染前运行 --readcheck 阅读时长门禁")
    parser.add_argument("--stills-dir", default=None, help="导出各幕审片静帧目录")
    parser.add_argument("--with-audio", action="store_true", help="联动 physical_audio_engine 合成材质拟音与物理乐器音景")
    parser.add_argument("--mux-audio", action="store_true", help="将母带精修物理音景无损合流到输出 MP4")
    parser.add_argument("--workers", type=int, default=1, help="无头渲染并发 Worker 数")
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--register", choices=["warm_food", "craft_paper", "dark_tech"], help="视觉语域保护 (B6)")
    parser.add_argument("--backend", choices=["auto", "pillow", "html"], default="auto", help="渲染引擎")
    parser.add_argument("--extract-clip", help="预抽视频帧源路径（禁在 HTML 内播 <video>）")
    parser.add_argument("--extract-start", type=float, default=0.0)
    args = parser.parse_args()

    if args.extract_clip:
        out_d = Path(args.output or args.output_dir or "clip_frames")
        frames = extract_clip_sequence(Path(args.extract_clip), out_d, start_sec=args.extract_start, duration_sec=args.duration)
        print(f"[code_broll] 已预抽帧 {len(frames)} 张 -> {out_d}")
        return

    if args.spec_json:
        spec_doc = json.loads(Path(args.spec_json).read_text(encoding="utf-8"))
        sections = list(spec_doc.get("sections") or [])
        eff_engine = str(args.visual_engine or spec_doc.get("visual_engine") or "legacy").strip().lower()
        if args.opuscar_style or spec_doc.get("visual_engine") == "opuscar":
            eff_engine = "opuscar"
        eff_ostyle = args.opuscar_style or spec_doc.get("opuscar_style") or (spec_doc.get("opuscar") or {}).get("style_slug")
        eff_comp = spec_doc.get("compositor_id") or (spec_doc.get("opuscar") or {}).get("compositor_id")
        out_mp4 = Path(args.output or (Path(args.spec_json).parent / "code_stage.mp4"))
        slice_outs: Optional[List[Path]] = None
        if args.slice_dir:
            sdir = Path(args.slice_dir)
            slice_outs = [sdir / f"{s.get('id') or f'sec_{i+1:02d}'}.mp4" for i, s in enumerate(sections)]
        if eff_engine == "opuscar":
            info = render_opuscar_code_broll(
                out_mp4,
                sections=sections,
                opuscar_style=eff_ostyle,
                compositor_id=eff_comp,
                visual_preset=args.visual_preset or spec_doc.get("visual_preset"),
                title=str(spec_doc.get("title") or args.title),
                fps=int((spec_doc.get("format") or {}).get("fps") or DEFAULT_FPS),
                continuous_stage=bool(args.continuous_stage or spec_doc.get("continuous_stage") or len(sections) > 1),
                slice_outputs=slice_outs,
                events_out=Path(args.export_events) if args.export_events else None,
                readcheck=bool(args.readcheck or True),
                stills_dir=Path(args.stills_dir) if args.stills_dir else None,
                synthesize_audio=bool(args.with_audio or args.mux_audio),
                mux_audio=bool(args.mux_audio),
                workers=max(1, int(args.workers)),
                sound_plan=spec_doc.get("sound_plan") or (spec_doc.get("opuscar") or {}).get("sound_plan"),
            )
            print(f"[code_broll] Opuscar 舞台渲染完成: {json.dumps(info, ensure_ascii=False)}")
        else:
            sdir = Path(args.slice_dir or out_mp4.parent / "scenes")
            tasks = [(s, sdir / f"{s.get('id') or f'sec_{i+1:02d}'}.mp4") for i, s in enumerate(sections)]
            outs = render_spec_scenes_batch(
                tasks,
                style_id=args.style_id or spec_doc.get("style_id"),
                track=args.track or str(spec_doc.get("track") or "store"),
                backend=args.backend,
                visual_preset=args.visual_preset or spec_doc.get("visual_preset"),
            )
            print(f"[code_broll] 已批量生成 {len(outs)} 条代码场景 -> {sdir}")
        return

    if args.output_dir:
        res = generate_demo_media_pack(Path(args.output_dir), style_id=args.style_id)
        print(f"[code_broll] 已生成代码补镜与演示素材: {json.dumps(res, ensure_ascii=False)}")
        return

    if args.output:
        items = json.loads(args.items_json) if args.items_json else [{"label": args.title, "subtitle": "代码生成补镜"}]
        eff_engine = str(args.visual_engine or "legacy").strip().lower()
        if eff_engine == "opuscar" or args.opuscar_style:
            info = render_opuscar_code_broll(
                Path(args.output),
                sections=[{
                    "id": "sec_01",
                    "mode": args.mode,
                    "on_screen_text": args.title,
                    "items": items,
                    "duration_sec": max(2.6, float(args.duration)),
                }],
                opuscar_style=args.opuscar_style,
                visual_preset=args.visual_preset,
                title=args.title,
                continuous_stage=bool(args.continuous_stage),
                events_out=Path(args.export_events) if args.export_events else None,
                readcheck=bool(args.readcheck),
                stills_dir=Path(args.stills_dir) if args.stills_dir else None,
                synthesize_audio=bool(args.with_audio or args.mux_audio),
                mux_audio=bool(args.mux_audio),
                workers=max(1, int(args.workers)),
            )
            print(f"[code_broll] 已生成 Opuscar 物理材质补镜 -> {info['output_mp4']} ({info['compositor_id']})")
            return
        out = render_code_clip(
            Path(args.output),
            args.mode,
            args.title,
            items,
            duration_sec=args.duration,
            style_id=args.style_id,
            track=args.track,
            register=args.register,
            backend=args.backend,
            visual_preset=args.visual_preset,
        )
        print(f"[code_broll] 已生成风格化补镜 -> {out}")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
