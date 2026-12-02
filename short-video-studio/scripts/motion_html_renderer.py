#!/usr/bin/env python3
"""
motion_html_renderer.py · V11.0 真 30fps HTML/CSS/JS 动态视觉与柔羽化合成引擎

基于仓库内置 `capture_html_video.mjs`（Playwright Chromium + 确定性 `window.seek(t)`），
以单浏览器实例 `--batch-json` 高速批量输出带无损 Alpha 通道的 30fps 动态 `.mov`，
彻底替代 V10.0 的静态死 PNG 面板与静态花字：
- 真逐字敲击 + 闪烁光标打字机（style_03 / 14 / 16 / 18 / 20）
- 真纸质感米白大纲清单白板（style_15 原母本真魂）
- 真浅灰杂志测评白板与交错弹入卡片（style_24 原母本真魂）
- 真纯黑纪实双区逐句高亮引号/卷宗卡（style_09 / 19 / 22）
- 真柔和径向羽化圆窗 + 动态问号/痛点/国风金句（style_03 / 07 / 12 / 13 / 14 / 17 / 18 / 20 / 23）
- 真圆角方窗 + 双卡对比（style_04 / 05 / 10 / 13 / 17 / 24）
- 真商业口播风格自适应动态概念图解卡（compare / trio / chain）
- 真 30fps 透明前景动效花字（竖排大黄字/悬浮概念卡/胶囊气泡/发光金句/满屏白字冲击）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter

from common import (
    ASSETS_DIR,
    BT709_FFMPEG_ARGS,
    BT709_VF_SUFFIX,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    SCRIPTS_DIR,
    find_bin,
    normalize_display_glyphs,
)

STAGE_HTML_SRC = ASSETS_DIR / "motion_templates" / "stage.html"
OPUS_STYLES_SRC = ASSETS_DIR / "motion_templates" / "opus_styles.js"
OPUSCAR_CARDS_HTML_SRC = ASSETS_DIR / "motion_templates" / "opuscar_cards.html"
OPUSCAR_RUNTIME_SRC_DIR = ASSETS_DIR / "opuscar_runtime"
FONTS_SRC_DIR = ASSETS_DIR / "fonts"
CAPTURE_SCRIPT = SCRIPTS_DIR / "capture_html_video.mjs"

OPUSCAR_MATERIAL_IDS: Tuple[str, ...] = (
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
)
OPUSCAR_CARD_TYPES: Tuple[str, ...] = (
    "core_point",
    "compare",
    "checklist",
    "metric",
    "process",
    "quote_seal",
)
_OPUSCAR_MATERIAL_ALIASES: Dict[str, str] = {
    "ink_wash_paper": "ink_wash_paper",
    "ink-wash-paper": "ink_wash_paper",
    "ink_wash": "ink_wash_paper",
    "ink-wash": "ink_wash_paper",
    "xuan_paper": "ink_wash_paper",
    "risograph_print": "risograph_print",
    "risograph-print": "risograph_print",
    "risograph": "risograph_print",
    "riso": "risograph_print",
    "swiss_motion": "risograph_print",
    "swiss-motion": "risograph_print",
    "blueprint_draft": "blueprint_draft",
    "blueprint-draft": "blueprint_draft",
    "blueprint": "blueprint_draft",
    "blue-print": "blueprint_draft",
    "cyanotype": "blueprint_draft",
    "archive_lighttable": "archive_lighttable",
    "archive-lighttable": "archive_lighttable",
    "lighttable": "archive_lighttable",
    "briefing_board": "archive_lighttable",
    "briefing-board": "archive_lighttable",
    "watercolor_journal": "watercolor_journal",
    "watercolor-journal": "watercolor_journal",
    "watercolor": "watercolor_journal",
    "sketchnote": "watercolor_journal",
    "sketch-note": "watercolor_journal",
    "crt_phosphor": "crt_phosphor",
    "crt-phosphor": "crt_phosphor",
    "crt": "crt_phosphor",
    "phosphor": "crt_phosphor",
    "dataviz_card": "crt_phosphor",
    "dataviz-card": "crt_phosphor",
    "dataviz": "crt_phosphor",
}
_OPUSCAR_OVERLAY_MODES = frozenset({"opuscar_overlay_card", "frameless_material_card"})

OPUS_PRESET_IDS: Tuple[str, ...] = (
    "ink_wash",
    "swiss_motion",
    "briefing_board",
    "sketchnote",
    "blueprint",
    "archive_lighttable",
    "dataviz_card",
)
_OPUS_PRESET_ALIASES: Dict[str, str] = {
    "ink-wash": "ink_wash",
    "inkwash": "ink_wash",
    "swiss-motion": "swiss_motion",
    "swissmotion": "swiss_motion",
    "briefing-board": "briefing_board",
    "briefingboard": "briefing_board",
    "sketch-note": "sketchnote",
    "blue-print": "blueprint",
    "archive-lighttable": "archive_lighttable",
    "archivelighttable": "archive_lighttable",
    "dataviz": "dataviz_card",
    "data-viz": "dataviz_card",
    "dataviz-card": "dataviz_card",
}

# 保留既有黄金契约的传统风格（仅在显式指定 opus_style 时才覆写美学预设）
PRESERVED_LEGACY_STYLES = frozenset({"style_01", "style_02", "style_03", "style_17"})

# 其余风格按视觉基因默认映射至 7 大美学预设
DEFAULT_STYLE_OPUS_MAP: Dict[str, str] = {
    "style_04": "blueprint",
    "style_05": "sketchnote",
    "style_06": "ink_wash",
    "style_07": "dataviz_card",
    "style_08": "swiss_motion",
    "style_09": "archive_lighttable",
    "style_10": "swiss_motion",
    "style_11": "swiss_motion",
    "style_12": "sketchnote",
    "style_13": "archive_lighttable",
    "style_14": "briefing_board",
    "style_15": "sketchnote",
    "style_16": "archive_lighttable",
    "style_18": "briefing_board",
    "style_19": "archive_lighttable",
    "style_20": "ink_wash",
    "style_21": "sketchnote",
    "style_22": "dataviz_card",
    "style_23": "ink_wash",
    "style_24": "briefing_board",
}

DEFAULT_PANEL_DUR_SEC = 3.5
PANEL_DUR_MIN_SEC = 2.5
PANEL_DUR_MAX_SEC = 5.0

_HTML_PANEL_MODES = frozenset({
    "dark_circle_panel_pip",
    "dark_typewriter_card_pip",
    "framed_box_pip",
    "review_whiteboard_pip",
    "paper_outline_pip",
    "concept_diagram_pip",
})


def normalize_opus_style(name: Optional[str]) -> Optional[str]:
    """将输入预设名或别名规范化为 7 大美学预设 ID 之一；未命中返回 None。"""
    if not name:
        return None
    raw = str(name).strip().lower()
    if raw in OPUS_PRESET_IDS:
        return raw
    if raw in _OPUS_PRESET_ALIASES:
        return _OPUS_PRESET_ALIASES[raw]
    under = raw.replace("-", "_")
    if under in OPUS_PRESET_IDS:
        return under
    return None


def resolve_panel_opus_style(pip_layout: Dict[str, Any], style_id: str = "") -> Optional[str]:
    """显式读取 pip_layout.get('opus_style')；未指定时按 style_id 优雅默认映射（保留 style_01/02/03/17 契约）。"""
    explicit = normalize_opus_style(pip_layout.get("opus_style") or pip_layout.get("visual_preset"))
    if explicit:
        return explicit
    sid = str(style_id or pip_layout.get("_style_id") or "").strip()
    if sid in PRESERVED_LEGACY_STYLES:
        return None
    if sid in DEFAULT_STYLE_OPUS_MAP:
        return DEFAULT_STYLE_OPUS_MAP[sid]
    return None


def clamp_panel_duration(dur_sec: Optional[float], pip_layout: Optional[Dict[str, Any]] = None) -> float:
    """将单卡推荐默认时长收紧至 2.5s~5.0s；多镜跨屏组按组时长保留底线 2.5s。"""
    lay = pip_layout if isinstance(pip_layout, dict) else {}
    if dur_sec is None:
        raw = float(lay.get("max_dur") or DEFAULT_PANEL_DUR_SEC)
        return round(max(PANEL_DUR_MIN_SEC, min(PANEL_DUR_MAX_SEC, raw)), 3)
    raw = float(dur_sec)
    if lay.get("v11_panel_group_id"):
        return round(max(PANEL_DUR_MIN_SEC, raw), 3)
    return round(max(PANEL_DUR_MIN_SEC, min(PANEL_DUR_MAX_SEC, raw)), 3)


def is_html_motion_available() -> bool:
    """检查本机是否具备 node + capture_html_video.mjs + playwright-core + 浏览器与舞台模板。"""
    if os.environ.get("SVS_DISABLE_HTML_MOTION", "").strip() in ("1", "true", "yes"):
        return False
    if not STAGE_HTML_SRC.is_file() or not CAPTURE_SCRIPT.is_file():
        return False
    node_bin = shutil.which("node")
    if not node_bin:
        return False
    pw_dir = Path.home() / ".short-video-studio" / "node_tools" / "node_modules" / "playwright-core"
    if not pw_dir.exists() and not os.environ.get("SVS_PLAYWRIGHT_DIR"):
        return False
    return True


def _sync_stage_file(src: Path, dst: Path) -> None:
    if not src.is_file():
        return
    if (
        (not dst.is_file())
        or (dst.stat().st_mtime < src.stat().st_mtime)
        or (dst.stat().st_size != src.stat().st_size)
    ):
        shutil.copy2(src, dst)


def normalize_opuscar_material(name: Optional[str]) -> Optional[str]:
    """将材质名称或别名规范化为 6 套物理材质合成器 ID 之一；未命中返回 None。"""
    if not name:
        return None
    raw = str(name).strip().lower()
    if raw in OPUSCAR_MATERIAL_IDS:
        return raw
    if raw in _OPUSCAR_MATERIAL_ALIASES:
        return _OPUSCAR_MATERIAL_ALIASES[raw]
    under = raw.replace("-", "_").replace(" ", "_")
    if under in OPUSCAR_MATERIAL_IDS:
        return under
    if under in _OPUSCAR_MATERIAL_ALIASES:
        return _OPUSCAR_MATERIAL_ALIASES[under]
    return None


def resolve_opuscar_card_material(
    cfg: Dict[str, Any],
    style_id: str = "",
    creative_mode: str = "replica",
) -> Optional[str]:
    """解析无框物理材质卡片材质 ID。

    隔离红线：
    - `replica` 模式下未显式指定 `opuscar_material` / `card_renderer == "opuscar"` / `mode == "opuscar_overlay_card"` 时严禁激活；
    - `style_01/02/03/17` 未显式指定上述字段时一律返回 None，保护黄金门店/口播风格零侵扰。
    """
    if not isinstance(cfg, dict):
        return None
    mode = str(cfg.get("mode") or cfg.get("kind") or "").strip().lower()
    renderer = str(cfg.get("card_renderer") or cfg.get("renderer") or "").strip().lower()
    explicit_mat = normalize_opuscar_material(
        cfg.get("opuscar_material") or (cfg.get("material") if (renderer == "opuscar" or mode in _OPUSCAR_OVERLAY_MODES) else None)
    )
    if explicit_mat:
        return explicit_mat

    explicit_enable = (mode in _OPUSCAR_OVERLAY_MODES) or (renderer == "opuscar")
    sid = str(style_id or cfg.get("_style_id") or "").strip()
    cmode = str(creative_mode or cfg.get("creative_mode") or "replica").strip().lower()

    if not explicit_enable:
        if cmode != "editorial":
            return None
        if sid in PRESERVED_LEGACY_STYLES:
            return None
        if not bool(cfg.get("frameless_card") or cfg.get("use_opuscar_cards")):
            return None

    from_opus = normalize_opuscar_material(cfg.get("opus_style") or cfg.get("visual_preset"))
    if from_opus:
        return from_opus
    if sid and sid not in PRESERVED_LEGACY_STYLES and sid in DEFAULT_STYLE_OPUS_MAP:
        mapped = normalize_opuscar_material(DEFAULT_STYLE_OPUS_MAP[sid])
        if mapped:
            return mapped
    return "ink_wash_paper" if explicit_enable else None


def _infer_opuscar_card_type(cfg: Dict[str, Any]) -> str:
    raw = str(cfg.get("card_type") or "").strip().lower().replace("-", "_")
    if raw in OPUSCAR_CARD_TYPES:
        return raw
    dm = str(cfg.get("diagram_mode") or "").strip().lower()
    if dm in ("compare", "versus", "dual"):
        return "compare"
    if dm in ("process", "flow", "flow_diagram", "steps", "chain"):
        return "process"
    if dm in ("metric", "data", "stat", "number", "data_chart"):
        return "metric"
    if dm in ("checklist", "list", "outline", "trio", "chips"):
        return "checklist"
    if dm in ("quote", "quote_seal", "seal"):
        return "quote_seal"
    mode = str(cfg.get("mode") or cfg.get("kind") or "").strip().lower()
    if mode == "paper_outline_pip":
        return "checklist"
    if mode in ("dark_typewriter_card_pip", "quote_citation_card"):
        return "quote_seal"
    if cfg.get("metric_value") is not None:
        return "metric"
    if cfg.get("citation") or cfg.get("stamp_text"):
        return "quote_seal"
    items = cfg.get("panel_items") if isinstance(cfg.get("panel_items"), list) else cfg.get("items")
    if isinstance(items, list) and len(items) >= 3:
        return "checklist"
    return "core_point"


def build_opuscar_card_job_spec(
    card_cfg: Dict[str, Any],
    dur_sec: Optional[float] = None,
    style_id: str = "",
    creative_mode: str = "editorial",
) -> Optional[Dict[str, Any]]:
    """构造无框物理材质透明叠层卡片（`opuscar_cards.html`）的 30fps Alpha `.mov` + `.events.json` 渲染规格。"""
    if not isinstance(card_cfg, dict):
        return None
    eff_style = str(style_id or card_cfg.get("_style_id") or "").strip()
    material = resolve_opuscar_card_material(card_cfg, style_id=eff_style, creative_mode=creative_mode)
    if not material:
        return None
    card_type = _infer_opuscar_card_type(card_cfg)
    title = normalize_display_glyphs(
        str(
            card_cfg.get("title")
            or card_cfg.get("panel_title")
            or card_cfg.get("text_or_asset")
            or card_cfg.get("text")
            or "核心要点"
        ).strip()
    )
    subtitle = normalize_display_glyphs(
        str(card_cfg.get("subtitle") or card_cfg.get("panel_subtitle") or card_cfg.get("subtext") or "").strip()
    )
    quote = normalize_display_glyphs(str(card_cfg.get("quote_text") or "").strip())
    raw_lines = card_cfg.get("lines") if isinstance(card_cfg.get("lines"), list) else card_cfg.get("panel_lines")
    lines = [normalize_display_glyphs(str(x).strip()) for x in (raw_lines or []) if str(x).strip()]
    if not lines and quote and quote != title:
        lines = _semantic_wrap(quote, max_chars=12, max_lines=3)
    raw_items = card_cfg.get("items") if isinstance(card_cfg.get("items"), list) else card_cfg.get("panel_items")
    items: List[Any] = []
    if isinstance(raw_items, list):
        for it in raw_items[:4]:
            if isinstance(it, dict):
                clean_it = dict(it)
                for fk in ("label", "text", "title", "desc", "subtitle", "ord"):
                    if fk in clean_it and clean_it[fk] is not None:
                        clean_it[fk] = normalize_display_glyphs(str(clean_it[fk]).strip())
                items.append(clean_it)
            elif str(it).strip():
                items.append(normalize_display_glyphs(str(it).strip()))

    dur = clamp_panel_duration(dur_sec, card_cfg)
    top_safe_y = _resolve_top_safe_y(card_cfg, style_id=eff_style)
    spec: Dict[str, Any] = {
        "page": "opuscar_cards.html",
        "renderer": "opuscar",
        "kind": "opuscar_overlay_card",
        "material": material,
        "card_type": card_type,
        "dur": dur,
        "opaque": False,
        "alpha": True,
        "export_events": True,
        "title": title,
        "subtitle": subtitle,
        "lines": lines,
        "items": items,
        "top_safe_y": top_safe_y,
    }
    if eff_style:
        spec["style_id"] = eff_style
    if card_cfg.get("position"):
        spec["position"] = str(card_cfg["position"]).strip()
    if card_cfg.get("citation"):
        spec["citation"] = normalize_display_glyphs(str(card_cfg["citation"]).strip())
    if card_cfg.get("stamp_text"):
        spec["stamp_text"] = normalize_display_glyphs(str(card_cfg["stamp_text"]).strip())
    if card_cfg.get("metric_value") is not None:
        spec["metric_value"] = str(card_cfg["metric_value"]).strip()
    if card_cfg.get("metric_unit"):
        spec["metric_unit"] = str(card_cfg["metric_unit"]).strip()
    if card_cfg.get("cadence_fps") is not None:
        spec["cadence_fps"] = int(card_cfg["cadence_fps"])
    return spec


def motion_events_path_for(media_path: Path) -> Optional[Path]:
    """若动效媒体旁路存在 `.events.json` 事件文件则返回路径，否则返回 None。"""
    p = Path(media_path).with_suffix(".events.json")
    return p if p.is_file() else None


def _opuscar_runtime_hash() -> str:
    h = hashlib.sha256()
    if OPUSCAR_CARDS_HTML_SRC.is_file():
        h.update(OPUSCAR_CARDS_HTML_SRC.read_bytes())
    if OPUSCAR_RUNTIME_SRC_DIR.is_dir():
        for fp in sorted(OPUSCAR_RUNTIME_SRC_DIR.rglob("*.js")):
            h.update(fp.relative_to(OPUSCAR_RUNTIME_SRC_DIR).as_posix().encode("utf-8"))
            h.update(fp.read_bytes())
    return h.hexdigest()[:10]


def _ensure_stage_workspace(stage_dir: Path) -> Path:
    """准备供本地 HTTP 静态服务器托管的舞台目录（stage.html + opus_styles.js + opuscar_cards.html + opuscar_runtime/ + 随包商业字体）。"""
    stage_dir = Path(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    _sync_stage_file(STAGE_HTML_SRC, stage_dir / "stage.html")
    _sync_stage_file(OPUS_STYLES_SRC, stage_dir / "opus_styles.js")
    _sync_stage_file(OPUSCAR_CARDS_HTML_SRC, stage_dir / "opuscar_cards.html")
    runtime_dst = stage_dir / "opuscar_runtime"
    if OPUSCAR_RUNTIME_SRC_DIR.is_dir():
        if runtime_dst.is_symlink() and not runtime_dst.exists():
            runtime_dst.unlink(missing_ok=True)
        if not runtime_dst.exists():
            try:
                runtime_dst.symlink_to(OPUSCAR_RUNTIME_SRC_DIR.resolve(), target_is_directory=True)
            except Exception:
                shutil.copytree(OPUSCAR_RUNTIME_SRC_DIR, runtime_dst, dirs_exist_ok=True)
    fonts_dst = stage_dir / "fonts"
    if not fonts_dst.exists():
        try:
            fonts_dst.symlink_to(FONTS_SRC_DIR.resolve(), target_is_directory=True)
        except Exception:
            fonts_dst.mkdir(parents=True, exist_ok=True)
            for fp in FONTS_SRC_DIR.glob("*.*"):
                if fp.suffix.lower() in (".otf", ".ttf", ".woff", ".woff2"):
                    shutil.copy2(fp, fonts_dst / fp.name)
    return stage_dir


def _semantic_wrap(text: str, max_chars: int = 12, max_lines: int = 4) -> List[str]:
    """用 step5 语义分词器安全折行，并做粤语高清展示字形映射（𠮶 -> 嗰）。"""
    clean = normalize_display_glyphs(re.sub(r"\s+", "", str(text or "").strip()))
    if not clean:
        return []
    try:
        from step5_subtitles import dp_segment_short_lines
        segs = dp_segment_short_lines(
            clean,
            max_width_px=max(280, max_chars * 68),
            font_path=None,
            font_size=56,
            max_chars=max(5, max_chars),
            strip_punct=False,
        )
        lines = [t.strip("，、；：,;:。！？!? ") for _, _, t in segs if t.strip("，、；：,;:。！？!? ")]
        if lines:
            return lines[:max_lines]
    except Exception:
        pass
    parts = [p for p in re.split(r"[，。！？、,.!?；;]+", clean) if p]
    return parts[:max_lines] if parts else [clean[:max_chars]]


def _pinyin_upper(text: str) -> str:
    """将中文与连续阿拉伯数字转为大写拼音混合副标（如 '四个20年' -> 'SI GE 20 NIAN'）。"""
    norm = normalize_display_glyphs(str(text or "").strip())
    tokens = re.findall(r"[\u4e00-\u9fff]|[0-9]+", norm)[:10]
    if not tokens:
        return ""
    clean = "".join(tokens)
    try:
        from pypinyin import Style, pinyin  # type: ignore
        parts = [str(x[0]).strip().upper() for x in pinyin(clean, style=Style.NORMAL) if x and str(x[0]).strip()]
        return " ".join(parts)
    except Exception:
        return ""


def _resolve_top_safe_y(pip_layout: Dict[str, Any], style_id: str = "") -> int:
    """解析顶栏安全线：优先尊重调用方显式传入的 top_safe_y，未传时读取风格常驻顶栏安全区。"""
    raw_top_safe = pip_layout.get("top_safe_y")
    if raw_top_safe is not None:
        try:
            return int(raw_top_safe)
        except Exception:
            pass
    sid = str(style_id or pip_layout.get("_style_id") or "").strip()
    if sid:
        try:
            from style_visual_truth import get_top_safe_y
            return int(get_top_safe_y(sid))
        except Exception:
            pass
    return 160


def soft_circle_mask_png(cache_dir: Path, radius: int, feather_px: int = 14) -> Path:
    """生成带柔和径向羽化边缘的抗锯齿圆形 Alpha 遮罩（告别生硬剪纸圆边）。"""
    r = max(24, int(radius))
    f = max(2, min(28, int(feather_px)))
    p = Path(cache_dir) / f"_v11_soft_cmask_r{r}_f{f}.png"
    if p.is_file():
        return p
    d = r * 2
    hi = Image.new("L", (d * 2, d * 2), 0)
    inset = max(4, f * 2)
    ImageDraw.Draw(hi).ellipse([(inset, inset), (d * 2 - inset - 1, d * 2 - inset - 1)], fill=255)
    hi = hi.filter(ImageFilter.GaussianBlur(radius=f * 0.9))
    hi.resize((d, d), Image.Resampling.LANCZOS).save(p)
    return p


def soft_rounded_mask_png(cache_dir: Path, w: int, h: int, radius: int) -> Path:
    w, h, r = max(32, int(w) & ~1), max(32, int(h) & ~1), max(8, int(radius))
    p = Path(cache_dir) / f"_v11_rmask_{w}x{h}_r{r}.png"
    if p.is_file():
        return p
    hi = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(hi).rounded_rectangle([(4, 4), (w * 2 - 5, h * 2 - 5)], radius=r * 2, fill=255)
    hi.resize((w, h), Image.Resampling.LANCZOS).save(p)
    return p


def _cover_crop_vf(w: int, h: int, face_bias: bool = True) -> str:
    w_e = max(2, int(w) & ~1)
    h_e = max(2, int(h) & ~1)
    y_expr = "(ih-oh)*0.22" if face_bias else "(ih-oh)/2"
    return f"scale={w_e}:{h_e}:force_original_aspect_ratio=increase:flags=lanczos,crop={w_e}:{h_e}:(iw-ow)/2:{y_expr},setsar=1"


def resolve_concept_diagram_geometry(pip_layout: Dict[str, Any], style_id: str = "") -> Dict[str, int]:
    """单一真值几何解析器：保证 HTML 外环与 FFmpeg 实拍圆窗圆心/半径/安全顶距 100% 同步。"""
    sid = str(style_id or pip_layout.get("_style_id") or "").strip()
    top_safe_y = _resolve_top_safe_y(pip_layout, style_id=sid)
    has_top_bar = top_safe_y > 160
    cr = int(pip_layout.get("circle_r") or 92)
    cx = int(pip_layout.get("circle_cx") or 888)
    raw_cy = pip_layout.get("circle_cy")
    if raw_cy is not None:
        cy = int(raw_cy)
        if has_top_bar:
            cy = max(cy, top_safe_y + cr)
    else:
        cy = max(top_safe_y + cr + 10, 458) if has_top_bar else 220
    return {
        "circle_cx": cx,
        "circle_cy": cy,
        "circle_r": cr,
        "top_safe_y": top_safe_y,
        "has_top_bar": int(has_top_bar),
    }


def build_panel_job_spec(
    pip_layout: Dict[str, Any],
    dur_sec: Optional[float] = None,
    style_id: str = "",
    creative_mode: str = "replica",
) -> Optional[Dict[str, Any]]:
    """将 EDL clip 的 pip_layout 转换为 stage.html 或 opuscar_cards.html 消费的标准化 30fps 动效任务规格。"""
    mode = str(pip_layout.get("mode") or "").strip()
    eff_style = str(style_id or pip_layout.get("_style_id") or "").strip()
    if resolve_opuscar_card_material(pip_layout, style_id=eff_style, creative_mode=creative_mode):
        return build_opuscar_card_job_spec(
            pip_layout,
            dur_sec=dur_sec,
            style_id=eff_style,
            creative_mode=creative_mode,
        )
    if mode not in _HTML_PANEL_MODES:
        return None
    variant = str(pip_layout.get("variant") or "")
    title = normalize_display_glyphs(str(pip_layout.get("panel_title") or pip_layout.get("giant_back_text") or "核心要点").strip())
    quote = normalize_display_glyphs(str(pip_layout.get("quote_text") or title).strip())
    subtitle = normalize_display_glyphs(str(pip_layout.get("panel_subtitle") or "").strip())
    accent = str(pip_layout.get("accent_hex") or "#FFE14D")
    accent2 = str(pip_layout.get("accent2_hex") or "#DC2626")
    fg = str(pip_layout.get("fg_hex") or "#F8FAFC")
    opus_style = resolve_panel_opus_style(pip_layout, style_id=eff_style)
    resolved_top_safe_y = _resolve_top_safe_y(pip_layout, style_id=eff_style)
    dur = clamp_panel_duration(dur_sec, pip_layout)
    sec_media = str(pip_layout.get("secondary_media_path") or "")
    has_sec = bool(sec_media and Path(sec_media).is_file())
    custom_lines = [normalize_display_glyphs(str(x)) for x in (pip_layout.get("panel_lines") or []) if str(x).strip()]
    custom_items = pip_layout.get("panel_items") if isinstance(pip_layout.get("panel_items"), list) else []

    def _with_opus(spec_dict: Dict[str, Any]) -> Dict[str, Any]:
        if opus_style:
            spec_dict["opus_style"] = opus_style
        if eff_style:
            spec_dict["style_id"] = eff_style
        if "top_safe_y" not in spec_dict:
            spec_dict["top_safe_y"] = resolved_top_safe_y
        if pip_layout.get("kicker"):
            spec_dict["kicker"] = normalize_display_glyphs(str(pip_layout["kicker"]))
        if pip_layout.get("stamp_text"):
            spec_dict["stamp_text"] = normalize_display_glyphs(str(pip_layout["stamp_text"]))
        return spec_dict

    if mode == "dark_typewriter_card_pip":
        is_blur = variant in ("s16_blur_dark_typewriter", "s18_blur_white_strip")
        lines = custom_lines or _semantic_wrap(quote, max_chars=12 if is_blur else 13, max_lines=4)
        return _with_opus({
            "kind": "typewriter_quote",
            "variant": variant,
            "dur": dur,
            "opaque": not is_blur,
            "alpha": is_blur,
            "title": title,
            "subtitle": subtitle,
            "citation": normalize_display_glyphs(str(pip_layout.get("citation") or "")),
            "lines": lines,
            "accent": accent,
            "accent2": accent2,
            "fg": fg,
            "font_role": "serif" if variant in ("s03_black_typewriter", "s20_black_quote_top") else "sans",
        })

    if mode == "paper_outline_pip":
        items = custom_items or [
            {"ord": ["一、", "二、", "三、"][i], "text": ln}
            for i, ln in enumerate((custom_lines or _semantic_wrap(quote, max_chars=11, max_lines=3))[:3])
        ]
        return _with_opus({
            "kind": "paper_outline_whiteboard",
            "variant": variant or "s15_paper_outline",
            "dur": dur,
            "opaque": True,
            "alpha": False,
            "title": title[:10] or "核心三要素",
            "pinyin_sub": _pinyin_upper(title or "核心要素"),
            "items": items,
            "circle_cx": int(pip_layout.get("circle_cx") or 184),
            "circle_cy": int(pip_layout.get("circle_cy") or 216),
            "circle_r": int(pip_layout.get("circle_r") or 106),
            "accent": accent,
        })

    if mode == "review_whiteboard_pip":
        pts = custom_items or [{"text": ln} for ln in (custom_lines or _semantic_wrap(quote, max_chars=10, max_lines=2))]
        return _with_opus({
            "kind": "magazine_review_whiteboard",
            "variant": variant or "s24_whiteboard_multi",
            "dur": dur,
            "opaque": True,
            "alpha": False,
            "title": title[:7] or "实测拆解",
            "items": pts[:3],
            "accent": accent,
            "font_role": "oblique",
        })

    if mode == "concept_diagram_pip":
        geom = resolve_concept_diagram_geometry(pip_layout, style_id=eff_style)
        return _with_opus({
            "kind": "concept_diagram_card",
            "diagram_mode": str(pip_layout.get("diagram_mode") or "compare"),
            "light_theme": bool(pip_layout.get("light_theme")),
            "with_anchor_circle": bool(pip_layout.get("with_anchor_circle", True)),
            "circle_cx": geom["circle_cx"],
            "circle_cy": geom["circle_cy"],
            "circle_r": geom["circle_r"],
            "top_safe_y": geom["top_safe_y"],
            "dur": dur,
            "opaque": True,
            "alpha": False,
            "title": title[:10] or "核心拆解",
            "subtitle": subtitle,
            "lines": custom_lines or _semantic_wrap(quote, max_chars=10, max_lines=3),
            "items": custom_items,
            "accent": accent,
            "accent2": accent2,
            "font_role": str(pip_layout.get("font_role") or "sans"),
        })

    if mode == "dark_circle_panel_pip":
        if variant.startswith("bottom_left"):
            lines = custom_lines or _semantic_wrap(quote, max_chars=14, max_lines=4)
            return _with_opus({
                "kind": "doc_evidence_panel",
                "variant": variant,
                "dur": dur,
                "opaque": True,
                "alpha": False,
                "has_sec": has_sec,
                "title": title[:10],
                "subtitle": subtitle,
                "lines": lines,
                "circle_cx": 205,
                "circle_cy": 1085,
                "circle_r": 114,
                "accent": accent,
                "accent2": accent2,
                "font_role": "serif" if variant == "bottom_left_yellow_quote" else "sans",
            })
        is_blur_bg = variant in ("top_blur_qmark", "top_blur_gold")
        lines = custom_lines or _semantic_wrap(quote, max_chars=9, max_lines=2)
        return _with_opus({
            "kind": "circle_focus_panel",
            "variant": variant,
            "dur": dur,
            "opaque": not is_blur_bg,
            "alpha": is_blur_bg,
            "title": title,
            "subtitle": subtitle,
            "lines": lines[:2],
            "circle_cx": int(pip_layout.get("circle_cx") or 540),
            "circle_cy": int(pip_layout.get("circle_cy") or 520),
            "circle_r": int(pip_layout.get("circle_r") or 220),
            "accent": accent,
            "accent2": accent2,
            "font_role": "serif" if variant in ("top_guofeng_gold", "top_blur_gold", "top_red_pain", "top_blur_qmark") else "sans",
        })

    if mode == "framed_box_pip":
        if variant == "s04_dual_yellow_header":
            fx, fy, fw, fh, rad = 130, 400, 820, 800, 38
        elif variant == "s04_focus_giant_word":
            fx, fy, fw, fh, rad = 200, 210, 680, 680, 36
        elif variant == "s05_center_pip":
            fx, fy, fw, fh, rad = 140, 440, 800, 560, 20
        elif variant == "s10_green_tag_box":
            fx, fy, fw, fh, rad = 130, 330, 820, 640, 26
        elif variant == "s13_red_warn_box":
            fx, fy, fw, fh, rad = 130, 430, 820, 740, 24
        elif variant == "s24_rounded_impact":
            fx, fy, fw, fh, rad = 80, 320, 920, 640, 36
        else:
            fx, fy, fw, fh, rad = 110, 260, 860, 760, 22
        lines = custom_lines or _semantic_wrap(quote, max_chars=10, max_lines=2)
        return _with_opus({
            "kind": "framed_box_panel",
            "variant": variant,
            "dur": dur,
            "opaque": True,
            "alpha": False,
            "fx": fx, "fy": fy, "fw": fw, "fh": fh, "rad": rad,
            "title": title,
            "subtitle": subtitle,
            "lines": lines,
            "accent": accent,
            "accent2": accent2,
            "font_role": "serif" if variant in ("s04_dual_yellow_header", "s13_red_warn_box") else "sans",
        })
    return None


def build_callout_job_spec(
    elem: Dict[str, Any],
    style_id: str,
    dur_sec: float,
    top_safe_y: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """将前景动态花字元素转为透明通道 30fps HTML 动效任务规格。"""
    kind = str(elem.get("kind") or elem.get("type") or "")
    if kind not in ("center_burst_title", "flower_text", "stamp_tag", "kinetic_callout"):
        return None
    if kind == "stamp_tag" and elem.get("burst_tags"):
        return None
    text = normalize_display_glyphs(str(elem.get("text_or_asset") or elem.get("text") or "").strip())
    if not text:
        return None
    # 保护 style_01 三拍开场综艺斜标 / style_02 舞台 / style_03 / style_17 既有契约
    if style_id in ("style_01", "style_02", "style_03", "style_17"):
        return None
    custom_var = str(elem.get("callout_variant") or "")
    sub = normalize_display_glyphs(str(elem.get("subtext") or "").strip())
    items = elem.get("items") if isinstance(elem.get("items"), list) else []
    dur = max(0.6, min(6.0, round(float(dur_sec), 3)))

    var_map = {
        "style_05": ("s05_crimson_3d", "serif", 960, "#FDE047"),
        "style_06": ("s06_warm_gold", "serif_bold", 980, "#F4E2A8"),
        "style_08": ("s08_giant_white", "sans", 900, "#FFE14D"),
        "style_10": ("s08_giant_white", "sans", 920, "#FFE135"),
        "style_12": ("s12_pill_bubbles", "sans", 940, "#FFE135"),
        "style_15": ("s15_glow_white", "sans", 960, "#FFE14D"),
        "style_16": ("s16_glow_white", "sans", 950, "#FACC15"),
        "style_18": ("s18_blur_white_strip", "sans", 560, "#DC2626"),
        "style_19": ("s08_giant_white", "sans", 930, "#FFD426"),
        "style_20": ("s20_crimson_plate", "serif", 1030, "#F3D37A"),
        "style_21": ("s21_lime_arrow", "sans", 240, "#D9F94D"),
        "style_22": ("s22_floating_tags", "serif_bold", 820, "#DC2626"),
        "style_23": ("s06_warm_gold", "serif_bold", 980, "#FDE68A"),
        "style_24": ("s24_vertical_yellow", "oblique", 310, "#FFE135"),
    }
    def_var, def_font, def_y, def_acc = var_map.get(style_id, ("s08_giant_white", "sans", 940, "#FFE14D"))
    variant = custom_var or def_var
    lines = _semantic_wrap(text, max_chars=8, max_lines=2)
    z_layer = str(elem.get("z_layer") or "")
    eff_top_safe = int(top_safe_y if top_safe_y is not None else (elem.get("top_safe_y") or 160))
    if elem.get("callout_y") is not None:
        y_val = int(elem["callout_y"])
    elif z_layer == "behind_person" or (style_id in ("style_10", "style_16") and kind == "center_burst_title"):
        fb = elem.get("final_bbox") or elem.get("bbox") or {}
        y_val = int(fb.get("y") or 280)
    else:
        y_val = def_y
    if eff_top_safe > 160 and z_layer != "behind_person":
        y_val = max(y_val, eff_top_safe + 12)
    return {
        "kind": "kinetic_callout",
        "variant": variant,
        "dur": dur,
        "opaque": False,
        "alpha": True,
        "title": text[:16],
        "subtitle": sub,
        "lines": lines,
        "items": items,
        "y": y_val,
        "top_safe_y": eff_top_safe,
        "z_layer": z_layer,
        "accent": str(elem.get("accent_hex") or def_acc),
        "font_role": str(elem.get("font_role") or def_font),
    }


def batch_render_motion_jobs(
    jobs: Dict[str, Dict[str, Any]],
    work_dir: Path,
    fps: int = 30,
) -> Dict[str, Path]:
    """
    将一条视频中所有 HTML 30fps 动态面板、无框物理材质透明卡片与透明前景花字，合并为单次 Chromium `--batch-json` 高速批渲染。
    内置内容哈希缓存，同一批规格不重复渲染；带 `export_events=True` 的卡片同步导出 `.events.json` 供 0ms 物理拟音咬合。
    返回 {job_key: rendered_media_path}。
    """
    if not jobs or not is_html_motion_available():
        return {}

    stage_dir = _ensure_stage_workspace(Path(work_dir) / "_v11_motion_stage")
    stage_html_hash = hashlib.sha256(STAGE_HTML_SRC.read_bytes()).hexdigest()[:10] if STAGE_HTML_SRC.is_file() else ""
    opus_js_hash = hashlib.sha256(OPUS_STYLES_SRC.read_bytes()).hexdigest()[:10] if OPUS_STYLES_SRC.is_file() else ""
    opuscar_rt_hash = _opuscar_runtime_hash()
    out_map: Dict[str, Path] = {}
    batch_tasks: List[Dict[str, Any]] = []
    pending_keys: List[Tuple[str, Path]] = []

    for jkey, spec in jobs.items():
        page_name = str(spec.get("page") or "stage.html").strip() or "stage.html"
        use_alpha = bool(spec.get("alpha"))
        want_events = bool(spec.get("export_events") or page_name == "opuscar_cards.html")
        ext = ".mov" if use_alpha else ".mp4"
        payload_dict = {
            **spec,
            "fps": int(fps),
            "_page": page_name,
            "_stage_html": stage_html_hash,
            "_opus_styles": opus_js_hash,
        }
        if page_name == "opuscar_cards.html":
            payload_dict["_opuscar_rt"] = opuscar_rt_hash
        payload = json.dumps(payload_dict, ensure_ascii=False, sort_keys=True)
        h12 = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
        out_file = stage_dir / f"m_{h12}{ext}"
        events_file = out_file.with_suffix(".events.json")
        if out_file.is_file() and out_file.stat().st_size > 2048 and ((not want_events) or events_file.is_file()):
            out_map[jkey] = out_file
            continue
        job_json_name = f"job_{h12}.json"
        (stage_dir / job_json_name).write_text(payload, encoding="utf-8")
        task_item: Dict[str, Any] = {
            "projectDir": str(stage_dir.resolve()),
            "page": page_name,
            "query": f"job={job_json_name}",
            "fps": int(fps),
            "dur": float(spec.get("dur") or DEFAULT_PANEL_DUR_SEC),
            "size": f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
            "alpha": use_alpha,
            "jpeg": not use_alpha,
            "out": str(out_file.resolve()),
        }
        if want_events:
            task_item["exportEvents"] = str(events_file.resolve())
        batch_tasks.append(task_item)
        pending_keys.append((jkey, out_file))

    if batch_tasks:
        manifest_sig = hashlib.sha256(json.dumps(batch_tasks, sort_keys=True).encode("utf-8")).hexdigest()[:8]
        manifest_p = stage_dir / f"batch_{manifest_sig}.json"
        manifest_p.write_text(json.dumps({"tasks": batch_tasks}, ensure_ascii=False, indent=2), encoding="utf-8")
        env = dict(os.environ)
        env["FFMPEG_BIN"] = find_bin("ffmpeg")
        cmd = ["node", str(CAPTURE_SCRIPT), "--batch-json", str(manifest_p)]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        if res.returncode != 0:
            print(f"[v11_motion] [WARN] HTML 批渲染失败，回退 PIL: {(res.stderr or res.stdout)[-300:]}", file=sys.stderr)
        for jkey, out_file in pending_keys:
            if out_file.is_file() and out_file.stat().st_size > 2048:
                out_map[jkey] = out_file
    return out_map


def build_html_motion_panel_cmd(
    ffmpeg_bin: str,
    media_path: str,
    src_in: float,
    src_avail: float,
    base_vf_chain: str,
    pip_layout: Dict[str, Any],
    rendered_bg_or_ov: Path,
    clip_frames: int,
    fps: int,
    out_mp4: Path,
    style_id: str = "",
) -> Optional[List[str]]:
    """
    将预先由 Chromium 30fps 渲染好的动态底板/透明层视频，与实拍主播/B-roll 实时合成为最终片段 MP4。
    支持新一代无框物理材质透明 `.mov` 直接叠在实拍画面之上（不遮挡、无黑底、严守字幕安全带）。
    """
    mode = str(pip_layout.get("mode") or "").strip()
    is_opuscar_overlay = bool(
        mode in _OPUSCAR_OVERLAY_MODES
        or pip_layout.get("_v11_html_motion_is_overlay")
        or str(pip_layout.get("card_renderer") or "").strip().lower() == "opuscar"
        or pip_layout.get("opuscar_material")
    ) and Path(rendered_bg_or_ov).suffix.lower() == ".mov"
    if (not is_opuscar_overlay and mode not in _HTML_PANEL_MODES) or not Path(rendered_bg_or_ov).is_file():
        return None
    work = out_mp4.parent
    tail_str = ",".join(BT709_VF_SUFFIX)
    variant = str(pip_layout.get("variant") or "")
    sec_media = str(pip_layout.get("secondary_media_path") or "")
    sec_in = max(0.0, float(pip_layout.get("secondary_in_sec") or 0.0))
    has_sec = bool(sec_media and Path(sec_media).is_file() and str(Path(sec_media).resolve()) != str(Path(media_path).resolve()))
    clip_dur = max(0.2, clip_frames / float(max(1, fps)))
    mov_p = str(rendered_bg_or_ov)
    panel_ss = max(0.0, float(pip_layout.get("v11_panel_offset_sec") or 0.0))
    need_tail_pad = (not pip_layout.get("v11_panel_group_id")) and (clip_dur > 4.65)
    mov_pad = f",tpad=stop_mode=clone:stop_duration={max(1.0, clip_dur - 4.0):.2f}" if need_tail_pad else ""
    mov_in_args = (
        ["-ss", f"{panel_ss:.4f}", "-t", f"{clip_dur + 0.18:.4f}", "-i", mov_p]
        if panel_ss > 0.005
        else ["-i", mov_p]
    )

    # 0) 新一代无框物理材质透明叠层卡片（保留完整实拍底片，qtrle argb 透明通道无缝叠加）
    if is_opuscar_overlay:
        fc = (
            f"[0:v]{base_vf_chain}[bg];"
            f"[1:v]fps=fps={fps},setpts=PTS-STARTPTS,format=rgba{mov_pad}[ov];"
            f"[bg][ov]overlay=0:0:eof_action=pass:shortest=0,{tail_str}[vout]"
        )
        inputs = ["-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path, *mov_in_args]
        return [
            ffmpeg_bin, "-y", *inputs, "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 1) 真打字机卡（炭墨全屏动态 mp4 或 透明 mov 叠重虚化视频）
    if mode == "dark_typewriter_card_pip":
        is_blur = variant in ("s16_blur_dark_typewriter", "s18_blur_white_strip")
        if is_blur:
            fc = (
                f"[0:v]{base_vf_chain},boxblur=26:3,eq=brightness=-0.26:saturation=0.66[bg];"
                f"[1:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[ov];"
                f"[bg][ov]overlay=0:0:shortest=1,{tail_str}[vout]"
            )
            inputs = ["-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path, *mov_in_args]
        else:
            # 炭墨动态打字机直接作为高画质主视频（带微动态光标与逐字敲出，杜绝静止检测）
            fc = f"[0:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad},{tail_str}[vout]"
            inputs = [*mov_in_args]
        return [
            ffmpeg_bin, "-y", *inputs, "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 2) style_15 纸底大纲清单白板（左上柔和圆窗主播 + 动态逐条展开大纲）
    if mode == "paper_outline_pip":
        cx = int(pip_layout.get("circle_cx") or 184)
        cy = int(pip_layout.get("circle_cy") or 216)
        cr = int(pip_layout.get("circle_r") or 106)
        diam = cr * 2
        cmask = soft_circle_mask_png(work, cr, feather_px=10)
        fc = (
            f"[0:v]{base_vf_chain},{_cover_crop_vf(diam, diam, face_bias=True)},format=rgba[c_raw];"
            f"[1:v]format=gray[cm];[c_raw][cm]alphamerge[c_ok];"
            f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
            f"[bg][c_ok]overlay=x={cx - cr}:y={cy - cr}:shortest=1,{tail_str}[vout]"
        )
        return [
            ffmpeg_bin, "-y",
            "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
            "-loop", "1", "-framerate", str(fps), "-i", str(cmask),
            *mov_in_args,
            "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 3) 商业口播风格自适应动态概念图解卡（可选右上角柔和主播圆窗）
    if mode == "concept_diagram_pip":
        if bool(pip_layout.get("with_anchor_circle", True)):
            geom = resolve_concept_diagram_geometry(pip_layout, style_id=str(style_id or pip_layout.get("_style_id") or ""))
            cx = geom["circle_cx"]
            cy = geom["circle_cy"]
            cr = geom["circle_r"]
            diam = cr * 2
            cmask = soft_circle_mask_png(work, cr, feather_px=10)
            fc = (
                f"[0:v]{base_vf_chain},{_cover_crop_vf(diam, diam, face_bias=True)},format=rgba[c_raw];"
                f"[1:v]format=gray[cm];[c_raw][cm]alphamerge[c_ok];"
                f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
                f"[bg][c_ok]overlay=x={cx - cr}:y={cy - cr}:shortest=1,{tail_str}[vout]"
            )
            inputs = [
                "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                "-loop", "1", "-framerate", str(fps), "-i", str(cmask),
                *mov_in_args,
            ]
        else:
            fc = f"[0:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad},{tail_str}[vout]"
            inputs = [*mov_in_args]
        return [
            ffmpeg_bin, "-y", *inputs, "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 4) style_24 杂志纸底测评白板（中央圆角实拍视频卡槽 + 顶部黄蓝大字 + 底部交错弹入卡片）
    if mode == "review_whiteboard_pip":
        fw, fh, rad = 860, 500, 28
        rmask = soft_rounded_mask_png(work, fw, fh, rad)
        vid_src = sec_media if has_sec else media_path
        vid_in = sec_in if has_sec else src_in
        vid_vf = f"fps=fps={fps},trim=duration={clip_dur:.4f},setpts=PTS-STARTPTS" if has_sec else base_vf_chain
        fc = (
            f"[0:v]{vid_vf},{_cover_crop_vf(fw, fh, face_bias=not has_sec)},format=rgba[p_raw];"
            f"[1:v]format=gray[rm];[p_raw][rm]alphamerge[p_ok];"
            f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
            f"[bg][p_ok]overlay=x=110:y=316:shortest=1,{tail_str}[vout]"
        )
        return [
            ffmpeg_bin, "-y",
            "-ss", f"{vid_in:.4f}", "-t", f"{(clip_dur if has_sec else src_avail) + 0.15:.4f}", "-i", vid_src,
            "-loop", "1", "-framerate", str(fps), "-i", str(rmask),
            *mov_in_args,
            "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 5) 柔和羽化圆窗看板（顶部/左下，兼容纯黑/虚化/双区实拍）
    if mode == "dark_circle_panel_pip":
        is_bottom_left = variant.startswith("bottom_left")
        is_blur_bg = variant in ("top_blur_qmark", "top_blur_gold")
        if is_bottom_left:
            cx, cy, cr = 205, 1085, 114
            feather = 10
        else:
            cx = int(pip_layout.get("circle_cx") or 540)
            cy = int(pip_layout.get("circle_cy") or 520)
            cr = int(pip_layout.get("circle_r") or 220)
            feather = 18
        diam = cr * 2
        cmask = soft_circle_mask_png(work, cr, feather_px=feather)

        if is_blur_bg:
            fc = (
                f"[0:v]{base_vf_chain},split=2[b_src][c_src];"
                f"[b_src]boxblur=24:2,eq=brightness=-0.22:saturation=0.72[bg_blur];"
                f"[c_src]{_cover_crop_vf(diam, diam, face_bias=True)},format=rgba[c_raw];"
                f"[1:v]format=gray[cm];[c_raw][cm]alphamerge[c_ok];"
                f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[ov];"
                f"[bg_blur][ov]overlay=0:0:shortest=1[m1];"
                f"[m1][c_ok]overlay=x={cx - cr}:y={cy - cr}:shortest=1,{tail_str}[vout]"
            )
            inputs = [
                "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                "-loop", "1", "-framerate", str(fps), "-i", str(cmask),
                *mov_in_args,
            ]
        elif variant == "bottom_left_doc" and has_sec:
            sec_trim = f"fps=fps={fps},trim=duration={clip_dur:.4f},setpts=PTS-STARTPTS"
            fc = (
                f"[0:v]{base_vf_chain},{_cover_crop_vf(diam, diam, face_bias=True)},format=rgba[c_raw];"
                f"[1:v]format=gray[cm];[c_raw][cm]alphamerge[c_ok];"
                f"[3:v]{sec_trim},{_cover_crop_vf(920, 526, face_bias=False)}[ev];"
                f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
                f"[bg][ev]overlay=x=80:y=252:shortest=1[m1];"
                f"[m1][c_ok]overlay=x={cx - cr}:y={cy - cr}:shortest=1,{tail_str}[vout]"
            )
            inputs = [
                "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                "-loop", "1", "-framerate", str(fps), "-i", str(cmask),
                *mov_in_args,
                "-ss", f"{sec_in:.4f}", "-t", f"{clip_dur + 0.2:.4f}", "-i", sec_media,
            ]
        else:
            fc = (
                f"[0:v]{base_vf_chain},{_cover_crop_vf(diam, diam, face_bias=True)},format=rgba[c_raw];"
                f"[1:v]format=gray[cm];[c_raw][cm]alphamerge[c_ok];"
                f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
                f"[bg][c_ok]overlay=x={cx - cr}:y={cy - cr}:shortest=1,{tail_str}[vout]"
            )
            inputs = [
                "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                "-loop", "1", "-framerate", str(fps), "-i", str(cmask),
                *mov_in_args,
            ]
        return [
            ffmpeg_bin, "-y", *inputs, "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    # 6) 圆角方窗 / 双卡对比（动态弹入标题 + 圆角实时视频）
    if mode == "framed_box_pip":
        if variant == "s17_dual_compare_cards":
            fw, fh, rad = 880, 380, 24
            rmask = soft_rounded_mask_png(work, fw, fh, rad)
            if has_sec:
                sec_trim = f"fps=fps={fps},trim=duration={clip_dur:.4f},setpts=PTS-STARTPTS"
                fc = (
                    f"[0:v]{base_vf_chain},{_cover_crop_vf(fw, fh, face_bias=True)},format=rgba[t_raw];"
                    f"[3:v]{sec_trim},{_cover_crop_vf(fw, fh, face_bias=False)},format=rgba[b_raw];"
                    f"[1:v]format=gray,split=2[m1][m2];"
                    f"[t_raw][m1]alphamerge[t_ok];[b_raw][m2]alphamerge[b_ok];"
                    f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
                    f"[bg][t_ok]overlay=x=100:y=170:shortest=1[s1];"
                    f"[s1][b_ok]overlay=x=100:y=585:shortest=1,{tail_str}[vout]"
                )
                inputs = [
                    "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                    "-loop", "1", "-framerate", str(fps), "-i", str(rmask),
                    *mov_in_args,
                    "-ss", f"{sec_in:.4f}", "-t", f"{clip_dur + 0.2:.4f}", "-i", sec_media,
                ]
            else:
                fc = (
                    f"[0:v]{base_vf_chain},split=2[sa][sb];"
                    f"[sa]{_cover_crop_vf(fw, fh, face_bias=True)},format=rgba[t_raw];"
                    f"[sb]scale=iw*1.16:ih*1.16,crop=iw/1.16:ih/1.16,{_cover_crop_vf(fw, fh, face_bias=True)},format=rgba[b_raw];"
                    f"[1:v]format=gray,split=2[m1][m2];"
                    f"[t_raw][m1]alphamerge[t_ok];[b_raw][m2]alphamerge[b_ok];"
                    f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
                    f"[bg][t_ok]overlay=x=100:y=170:shortest=1[s1];"
                    f"[s1][b_ok]overlay=x=100:y=585:shortest=1,{tail_str}[vout]"
                )
                inputs = [
                    "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
                    "-loop", "1", "-framerate", str(fps), "-i", str(rmask),
                    *mov_in_args,
                ]
            return [
                ffmpeg_bin, "-y", *inputs, "-an", "-filter_complex", fc, "-map", "[vout]",
                "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
                "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
            ]

        spec = build_panel_job_spec(pip_layout, clip_dur) or {}
        fx, fy = int(spec.get("fx") or 130), int(spec.get("fy") or 400)
        fw, fh = int(spec.get("fw") or 820), int(spec.get("fh") or 800)
        rad = int(spec.get("rad") or 36)
        rmask = soft_rounded_mask_png(work, fw, fh, rad)
        fc = (
            f"[0:v]{base_vf_chain},{_cover_crop_vf(fw, fh, face_bias=True)},format=rgba[f_raw];"
            f"[1:v]format=gray[rm];[f_raw][rm]alphamerge[f_ok];"
            f"[2:v]fps=fps={fps},setpts=PTS-STARTPTS{mov_pad}[bg];"
            f"[bg][f_ok]overlay=x={fx}:y={fy}:shortest=1,{tail_str}[vout]"
        )
        return [
            ffmpeg_bin, "-y",
            "-ss", f"{src_in:.4f}", "-t", f"{src_avail + 0.1:.4f}", "-i", media_path,
            "-loop", "1", "-framerate", str(fps), "-i", str(rmask),
            *mov_in_args,
            "-an", "-filter_complex", fc, "-map", "[vout]",
            "-frames:v", str(clip_frames), "-c:v", "libx264", "-preset", "fast", "-crf", "16",
            "-pix_fmt", "yuv420p", *BT709_FFMPEG_ARGS, str(out_mp4),
        ]

    return None
