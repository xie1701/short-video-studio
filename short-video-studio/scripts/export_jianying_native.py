#!/usr/bin/env python3
"""原生剪映草稿导出（可编辑工程路线）。

与 `export_jianying.py`（FCPXML + 烘焙 PNG）不同：这里直接生成剪映自己的
`draft_content.json`，文字是**真文字素材**（沿用源字体族名与字号/描边/底框），
打开剪映就能改字、改样式、改时长，不是烧进画面的图层。

生成结构严格照解密后的真草稿 schema（见 forensic/jianying_ground_truth_full.json，不随包分发）：

  draft_content.json   canvas_config / tracks(video,text,audio) / materials(videos,texts,speeds,audios,..)
  draft_meta_info.json 素材清单与草稿夹路径
  materials/           相对路径留存的媒体副本（##_draftpath_placeholder_## 协议）
  README_原生草稿使用说明.txt

用法:
  python3 scripts/export_jianying_native.py --pipeline-dir <项目>/pipeline [--out <目录>]
"""

from __future__ import annotations

import platform


def _jy_os_value() -> str:
    """剪映草稿里的 `os` 字段：mac 上写 mac，Windows 上写 windows。

    以前写死 "mac"——导到 Windows 版剪映里认不认没人验过，至少别把平台写错。
    """
    return "windows" if platform.system() == "Windows" else "mac"

import argparse
import json
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    ASSETS_DIR,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    ffprobe_media,
    maybe_reexec_in_venv,
    media_duration_sec,
    read_json,
    resolve_audio_stems,
    sha256_file,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

LIB_PATH = ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json"
US = 1_000_000  # 剪映时间单位：微秒


def _uid() -> str:
    return str(uuid.uuid4()).upper()


def _us(sec: float) -> int:
    return int(round(float(sec) * US))


def _hex_to_rgb01(hex_str: str) -> List[float]:
    s = str(hex_str or "#FFFFFF").lstrip("#")
    if len(s) == 8:
        s = s[:6]
    if len(s) != 6:
        return [1.0, 1.0, 1.0]
    return [round(int(s[i : i + 2], 16) / 255.0, 6) for i in (0, 2, 4)]


def _safe_name(raw: str) -> str:
    keep = [c for c in str(raw) if c.isalnum() or c in "._-·（）()【】 "]
    return ("".join(keep).strip() or "draft")[:60]


def load_style_entry(style_id: str) -> Dict[str, Any]:
    if not LIB_PATH.is_file():
        return {}
    lib = read_json(LIB_PATH)
    for s in lib.get("styles") or []:
        if s.get("style_id") == style_id:
            return s
    return {}


# ---------------------------------------------------------------- 素材：文字


def build_text_material(
    text: str,
    sub: Dict[str, Any],
    *,
    start_sec: float,
    end_sec: float,
    size_units: Optional[float] = None,
    is_flower: bool = False,
    fill_hex: Optional[str] = None,
    stroke_hex: Optional[str] = None,
    stroke_units: Optional[float] = None,
    x_norm: float = 0.0,
    y_norm: Optional[float] = None,
    bg_alpha_override: Optional[float] = None,
    bg_color_override: Optional[str] = None,
    inline_parts: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """返回 (text 素材, text segment)。文字是真文字，剪映里可直接编辑。"""
    mat_id, seg_id = _uid(), _uid()
    src_font = str(sub.get("source_font_family") or sub.get("font_family") or "")
    size = float(size_units if size_units is not None else sub.get("font_size_jianying_units") or 15.0)
    fill = str(fill_hex or sub.get("primary_color") or "#FFFFFF")
    kw = str(sub.get("keyword_color") or fill)
    stroke_c = str(stroke_hex if stroke_hex is not None else (sub.get("stroke_color") or "#000000"))
    stroke_w = float(stroke_units if stroke_units is not None else (sub.get("stroke_width") or 0) / 4.0)
    bg_ratio = float(sub.get("bg_ratio_measured") or 0.0)
    bg_alpha = float(sub.get("bg_box_alpha") or 0.0)
    radius = float(sub.get("bg_radius") or 0.0)

    if isinstance(inline_parts, list) and inline_parts:
        styles = []
        pos_c = 0
        for pt in inline_parts:
            p_txt = str(pt.get("text") or "")
            if not p_txt:
                continue
            p_col = str(pt.get("color") or fill)
            p_sz = float(pt.get("size_units") or size)
            styles.append({
                "fill": {"content": {"solid": {"color": _hex_to_rgb01(p_col)}}},
                "font": {"path": "", "id": ""},
                "size": p_sz,
                "useLetterColor": True,
                "range": [pos_c, pos_c + len(p_txt)],
            })
            pos_c += len(p_txt)
        if not styles:
            styles = [{"fill": {"content": {"solid": {"color": _hex_to_rgb01(fill)}}}, "font": {"path": "", "id": ""}, "size": size, "useLetterColor": True, "range": [0, len(text)]}]
    else:
        styles = [{
            "fill": {"content": {"solid": {"color": _hex_to_rgb01(fill)}}},
            "font": {"path": "", "id": ""},
            "size": size,
            "useLetterColor": True,
            "range": [0, len(text)],
        }]
        if kw and kw.lower() != fill.lower():
            styles[0]["useLetterColor"] = False
    content = json.dumps({"text": text, "styles": styles}, ensure_ascii=False)
    if bg_alpha_override is not None:
        need_bg = float(bg_alpha_override) > 0.01
        eff_bg_alpha = round(float(bg_alpha_override), 2)
        eff_bg_color = str(bg_color_override or "#000000")[:7]
    else:
        need_bg = (bg_ratio > 0.01 or bg_alpha > 0.01) and not is_flower
        eff_bg_alpha = 1.0 if need_bg else 0.0
        eff_bg_color = str(sub.get("bg_box_color") or "#000000")[:7] if need_bg else ""

    mat: Dict[str, Any] = {
        "add_type": 0,
        "alignment": 1,
        "background_alpha": eff_bg_alpha if need_bg else 0.0,
        "background_color": eff_bg_color if need_bg else "",
        "background_height": 0.14 if need_bg else 0.0,
        "background_horizontal_offset": 0.0,
        "background_round_radius": round(radius * 4 / max(1.0, 1920.0), 4) if radius else 0.0,
        "background_style": 1 if need_bg else 0,
        "background_vertical_offset": 0.0,
        "background_width": 0.82 if need_bg else 0.0,
        "base_content": "",
        "beats": [],
        "bold": True,
        "border_alpha": 1.0 if stroke_w > 0 and stroke_c else 0.0,
        "border_color": stroke_c if stroke_c else "#000000",
        "border_width": round(min(0.2, stroke_w / 30.0), 4) if (stroke_w > 0 and stroke_c) else 0.0,
        "caption_template_info": {"path": "", "resource_id": ""},
        "check_flag": 39,
        "combo_info": {},
        "content": content,
        "current_words": {},
        "fixed_height": -1,
        "fixed_width": -1,
        "font_category_id": "",
        "font_category_name": "",
        "font_id": "",
        "font_name": src_font,
        "font_path": "",
        "font_resource_id": "",
        "font_size": size,
        "font_source_platform": "",
        "font_team_id": "",
        "font_title": "",
        "font_url": "",
        "fonts": [{"path": "", "id": ""}] if src_font else [],
        "force_apply_line_max_width": False,
        "global_alpha": 1.0,
        "group_id": "",
        "has_shadow": bool(sub.get("shadow")),
        "id": mat_id,
        "initial_scale": 1.0,
        "inner_padding": -1.0,
        "is_rich_text": True,
        "italic_degree": 0,
        "language": "",
        "layer_weight": 1,
        "letter_spacing": 0.0,
        "line_feed": 1,
        "line_max_width": round(min(1.0, max(0.5, float(sub.get("symmetry_max_width_px") or 640) / CANVAS_WIDTH)), 3),
        "line_spacing": 0.02,
        "lyrics_template": {"lyrics_template_id": "", "lyrics_template_name": "", "path": "", "resource_id": ""},
        "multi_language_current": "none",
        "name": "",
        "original_size": [],
        "preset_category": "",
        "preset_category_id": "",
        "preset_has_set_alignment": False,
        "preset_id": "",
        "preset_index": 0,
        "preset_name": "",
        "recognize_type": 0,
        "relevance_segment": [],
        "shadow_alpha": 0.44 if sub.get("shadow") else 0.0,
        "shadow_angle": -45,
        "shadow_color": str(sub.get("shadow_color") or "#000000")[:7],
        "shadow_distance": 8.0,
        "shadow_point": {"x": 0.0, "y": 0.0},
        "shadow_smoothing": 0.45,
        "shape_clip_x": False,
        "shape_clip_y": False,
        "style_name": "",
        "sub_type": 0,
        "text_alpha": 1.0,
        "text_color": fill,
        "text_effect_style": "",
        "text_effect_strength": 0.5,
        "text_size": size,
        "text_to_audio_ids": [],
        "typesetting": 0,
        "underline": False,
        "underline_offset": 0.22,
        "underline_width": 0.05,
        "type": "text",
        "use_effect_default_color": True,
        "words": {},
    }
    y_ratio = float(sub.get("safe_y_ratio") or 0.76)
    jy_y = float(y_norm) if y_norm is not None else round((0.5 - y_ratio) * 2.0, 4)
    seg: Dict[str, Any] = {
        "caption_info": None,
        "cartoon": False,
        "clip": {
            "alpha": 1.0,
            "flip": {},
            "rotation": 0.0,
            "scale": {"x": 1.0, "y": 1.0},
            "transform": {"x": round(float(x_norm), 4), "y": round(jy_y, 4)},
        },
        "common_keyframes": [],
        "enable_adjust": False,
        "enable_adjust_mask": False,
        "enable_color_adjust": False,
        "enable_color_correct_adjust": False,
        "enable_color_curves": False,
        "enable_color_match_adjust": False,
        "enable_color_wheels": False,
        "enable_hsl": False,
        "enable_lut": False,
        "enable_smart_color_adjust": False,
        "extra_material_refs": [],
        "group_id": "",
        "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
        "id": seg_id,
        "intensifies_audio": False,
        "is_placeholder": False,
        "is_tone_modify": False,
        "keyframe_refs": [],
        "last_nonzero_volume": 1.0,
        "material_id": mat_id,
        "render_index": 0,
        "render_timerange": {},
        "responsive_layout": {"enable": False, "horizontal_pos_layout": 0, "target_follow": False, "vertical_pos_layout": 0},
        "reverse": False,
        "source": "segmentsourcenormal",
        "source_timerange": {"duration": _us(end_sec - start_sec), "start": 0},
        "speed": 1.0,
        "target_timerange": {"duration": _us(end_sec - start_sec), "start": _us(start_sec)},
        "template_id": "",
        "template_scene": "default",
        "track_attribute": 0,
        "track_render_index": 0,
        "uniform_scale": {"on": True, "value": 1.0},
        "visible": True,
        "volume": 1.0,
    }
    return mat, seg


# ---------------------------------------------------------------- 素材：视频


def build_video_material(
    path: Path,
    dur_sec: float,
    root_uuid: str,
    draft_name: str,
    *,
    rel_dir: str = "materials/video",
    has_audio: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    mat_id, speed_id = _uid(), _uid()
    rel = f"{rel_dir.strip('/')}/{path.name}"
    mat: Dict[str, Any] = {
        "aigc_type": "none",
        "audio_fade": None,
        "beauty_face_auto_preset": {},
        "category_name": "local",
        "check_flag": 62978047,
        "crop": {
            "lower_left_x": 0.0,
            "lower_left_y": 1.0,
            "lower_right_x": 1.0,
            "lower_right_y": 1.0,
            "upper_left_x": 0.0,
            "upper_left_y": 0.0,
            "upper_right_x": 1.0,
            "upper_right_y": 0.0,
        },
        "crop_ratio": "free",
        "crop_scale": 1.0,
        "duration": _us(dur_sec),
        "height": CANVAS_HEIGHT,
        "id": mat_id,
        "local_material_id": _uid(),
        "material_id": "",
        "material_name": path.name,
        "matting": {"path": "", "strokes": []},
        "stable": {"time_range": {}},
        "media_path": "",
        "path": f"##_draftpath_placeholder_{root_uuid}_##/{rel}",
        "type": "video",
        "video_algorithm": {"path": "", "story_video_modify_video_config": {}},
        "width": CANVAS_WIDTH,
        "has_audio": bool(has_audio),
    }
    speed = {"curve_speed": None, "id": speed_id, "mode": 0, "speed": 1.0, "type": "speed"}
    return mat, speed


def build_video_segment(
    mat_id: str,
    speed_id: str,
    src_in: float,
    dur: float,
    tl_start: float,
    *,
    render_index: int = 0,
    track_render_index: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    volume: float = 1.0,
) -> Dict[str, Any]:
    return {
        "cartoon": False,
        "clip": {
            "alpha": 1.0,
            "flip": {"horizontal": False, "vertical": False},
            "rotation": 0.0,
            "scale": {"x": round(float(scale_x), 4), "y": round(float(scale_y), 4)},
            "transform": {"x": round(float(transform_x), 4), "y": round(float(transform_y), 4)},
        },
        "common_keyframes": [],
        "enable_adjust": True,
        "enable_adjust_mask": False,
        "enable_color_adjust": True,
        "enable_color_correct_adjust": False,
        "enable_color_curves": True,
        "enable_color_match_adjust": False,
        "enable_color_wheels": True,
        "enable_hsl": True,
        "enable_lut": True,
        "enable_smart_color_adjust": False,
        "extra_material_refs": [speed_id],
        "group_id": "",
        "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
        "id": _uid(),
        "intensifies_audio": False,
        "is_placeholder": False,
        "is_tone_modify": False,
        "keyframe_refs": [],
        "last_nonzero_volume": float(volume if volume > 0 else 1.0),
        "material_id": mat_id,
        "render_index": int(render_index),
        "responsive_layout": {"enable": False, "horizontal_pos_layout": 0, "target_follow": False, "vertical_pos_layout": 0},
        "render_timerange": {},
        "reverse": False,
        "source": "segmentsourcenormal",
        "source_timerange": {"duration": _us(dur), "start": _us(src_in)},
        "speed": 1.0,
        "target_timerange": {"duration": _us(dur), "start": _us(tl_start)},
        "template_id": "",
        "template_scene": "default",
        "track_attribute": 0,
        "track_render_index": int(track_render_index),
        "uniform_scale": {"on": True, "value": round(float(scale_x), 4)},
        "visible": True,
        "volume": float(volume),
    }


def _apply_cutout_matting(mat: Dict[str, Any], pip_cfg: Dict[str, Any]) -> None:
    """为 layered_cutout_over_broll 前景人像素材挂载剪映原生智能人像抠像属性（零隐私路径）。"""
    outline_px = int(pip_cfg.get("outline_px") or 0)
    outline_hex = str(pip_cfg.get("outline_hex") or "#FFFFFF")[:7]
    strokes: List[Dict[str, Any]] = []
    if outline_px > 0:
        strokes.append({
            "color": [*_hex_to_rgb01(outline_hex), 1.0],
            "resource_name": "matting_stroke",
            "adjust_params": [
                {"name": "effects_adjust_size", "value": round(min(1.0, outline_px / 30.0), 4)},
            ],
        })
    mat["matting"] = {
        "custom_matting_id": "",
        "enable_matting_stroke": bool(outline_px > 0),
        "expansion": 0,
        "feather": 0,
        "flag": 2,
        "has_use_quick_brush": False,
        "has_use_quick_eraser": False,
        "interactiveTime": [],
        "path": "",
        "reverse": False,
        "strokes": strokes,
    }


def _is_behind_person_element(
    el: Dict[str, Any],
    layered_spans: List[Tuple[float, float]],
    st: float,
    en: float,
) -> bool:
    """按 behind_person / z_order 判定展示字/花字是否应夹在底层 B-roll 与前景抠像人像之间。"""
    z_layer = str(el.get("z_layer") or "").strip().lower()
    if z_layer == "foreground":
        return False
    if z_layer == "behind_person" or el.get("behind_person") is True:
        return True
    raw_zo = el.get("z_order")
    if isinstance(raw_zo, str) and raw_zo.strip().lower() == "behind_person":
        return True
    if isinstance(raw_zo, (int, float)) and not isinstance(raw_zo, bool):
        if 0 < float(raw_zo) < 30:
            return True
    if layered_spans and str(el.get("kind") or "") == "center_burst_title":
        return any(min(en, le) - max(st, ls) > 0.04 for ls, le in layered_spans)
    return False


def build_audio_material(path: Path, dur_sec: float, root_uuid: str, name: str, category: str) -> Dict[str, Any]:
    return {
        "app_id": 0,
        "category_id": category,
        "category_name": category,
        "check_flag": 1,
        "duration": _us(dur_sec),
        "effect_id": "",
        "id": _uid(),
        "intensifies_path": "",
        "local_material_id": _uid(),
        "music_id": _uid(),
        "name": name,
        "path": f"##_draftpath_placeholder_{root_uuid}_##/materials/audio/{path.name}",
        "request_id": "",
        "resource_id": "",
        "source_platform": 0,
        "team_id": "",
        "type": "extract_music",
    }


def build_audio_segment(mat_id: str, dur: float, tl_start: float, volume: float = 1.0) -> Dict[str, Any]:
    return {
        "clip": None,
        "common_keyframes": [],
        "extra_material_refs": [],
        "hdr_settings": None,
        "id": _uid(),
        "keyframe_refs": [],
        "last_nonzero_volume": volume,
        "material_id": mat_id,
        "render_index": 0,
        "reverse": False,
        "source_timerange": {"duration": _us(dur), "start": 0},
        "speed": 1.0,
        "target_timerange": {"duration": _us(dur), "start": _us(tl_start)},
        "track_attribute": 0,
        "track_render_index": 0,
        "visible": True,
        "volume": volume,
    }


def _resolve_motion_overlay_file(pipeline_dir: Path, raw_path: Any, abs_fallback: Any = None) -> Optional[Path]:
    for cand in (raw_path, abs_fallback):
        s = str(cand or "").strip()
        if not s:
            continue
        p = Path(s)
        if p.is_file() and p.stat().st_size > 0:
            return p
        rel = Path(pipeline_dir) / s
        if rel.is_file() and rel.stat().st_size > 0:
            return rel
    return None


def _collect_jianying_motion_overlays(
    pipeline_dir: Path,
    edl: Dict[str, Any],
    pkg: Dict[str, Any],
    fps: int,
    max_dur_sec: float,
) -> List[Dict[str, Any]]:
    """收集 6 类 V11 动效面板与新一代无框物理材质透明 `.mov` 卡片资产。"""
    raw_items: List[Dict[str, Any]] = []
    for item in (pkg.get("rendered_motion_assets") or []):
        if isinstance(item, dict):
            raw_items.append(dict(item))
    manifest_p = Path(pipeline_dir) / "motion_assets" / "manifest.json"
    if manifest_p.is_file():
        try:
            m_doc = read_json(manifest_p)
            for item in (m_doc.get("assets") or []) if isinstance(m_doc, dict) else []:
                if isinstance(item, dict):
                    raw_items.append(dict(item))
        except Exception:
            pass
    for idx_c, clip in enumerate(edl.get("clips") or [], start=1):
        if not isinstance(clip, dict):
            continue
        ov = clip.get("motion_overlay_asset")
        if isinstance(ov, dict):
            item = dict(ov)
            item.setdefault("clip_id", str(clip.get("clip_id") or f"clip_{idx_c:03d}"))
            st_c = float(clip.get("timeline_in_sec") or 0.0)
            en_c = float(clip.get("timeline_out_sec") if clip.get("timeline_out_sec") is not None else (st_c + float(clip.get("duration_sec") or 0.0)))
            item.setdefault("start_sec", st_c)
            item.setdefault("end_sec", en_c)
            raw_items.append(item)
    for idx_e, el in enumerate(pkg.get("visual_elements") or [], start=1):
        if not isinstance(el, dict):
            continue
        ov = el.get("motion_overlay_asset")
        if isinstance(ov, dict):
            item = dict(ov)
            item.setdefault("element_id", str(el.get("id") or f"pkg_{idx_e:03d}"))
            item.setdefault("start_sec", float(el.get("start_frame") or 0) / float(max(1, fps)))
            item.setdefault("end_sec", float(el.get("end_frame") or 0) / float(max(1, fps)))
            raw_items.append(item)
        elif el.get("rendered_mov"):
            raw_items.append({
                "id": f"overlay_{el.get('id') or f'pkg_{idx_e:03d}'}",
                "element_id": str(el.get("id") or f"pkg_{idx_e:03d}"),
                "path": str(el["rendered_mov"]),
                "asset_kind": "opuscar_card" if el.get("opuscar_material") else "kinetic_callout",
                "material": el.get("opuscar_material"),
                "start_sec": float(el.get("start_frame") or 0) / float(max(1, fps)),
                "end_sec": float(el.get("end_frame") or 0) / float(max(1, fps)),
                "alpha": True,
                "z_layer": str(el.get("z_layer") or "foreground"),
            })

    collected: List[Dict[str, Any]] = []
    seen: set = set()
    cap_sec = max(0.05, float(max_dur_sec))
    for idx, item in enumerate(raw_items, start=1):
        src = _resolve_motion_overlay_file(pipeline_dir, item.get("path"), item.get("abs_path"))
        if src is None or src.suffix.lower() not in {".mov", ".mp4", ".webm"}:
            continue
        st = max(0.0, float(item.get("start_sec") or 0.0))
        en = float(item.get("end_sec") if item.get("end_sec") is not None else (st + float(item.get("duration_sec") or 0.0)))
        en = min(cap_sec, en)
        if en <= st + 0.02:
            continue
        dedup_k = (
            str(item.get("element_id") or ""),
            str(item.get("clip_id") or ""),
            str(src.resolve()),
            round(st, 2),
        )
        if dedup_k in seen:
            continue
        seen.add(dedup_k)
        collected.append({
            **item,
            "id": str(item.get("id") or f"motion_{idx:03d}"),
            "src_path": src,
            "start_sec": st,
            "end_sec": en,
            "duration_sec": round(en - st, 4),
        })
    collected.sort(key=lambda x: (x["start_sec"], x["id"]))
    return collected


def _draft_rel_path_from_placeholder(placeholder_path: str, fallback_name: str) -> str:
    s = str(placeholder_path or "")
    marker = "_##/"
    if marker in s:
        return "./" + s.split(marker, 1)[1].lstrip("/")
    return "./materials/video/" + fallback_name


# ---------------------------------------------------------------- 主流程


def export_native_draft(pipeline_dir: Path, out_dir: Optional[Path] = None) -> Dict[str, Any]:
    pipeline_dir = Path(pipeline_dir).resolve()
    edl_path = pipeline_dir / "04_edl.json"
    subs_path = pipeline_dir / "05_subtitles.json"
    pkg_path = pipeline_dir / "06_packaging.json"
    if not edl_path.is_file():
        raise FileNotFoundError(f"缺少 04_edl.json: {edl_path}")

    edl = read_json(edl_path)
    subs = read_json(subs_path) if subs_path.is_file() else {}
    pkg = read_json(pkg_path) if pkg_path.is_file() else {}

    style_id = str(edl.get("style_id") or pkg.get("style_id") or "style_01")
    entry = load_style_entry(style_id)
    sub_spec = entry.get("subtitle_spec") or (subs.get("template_config") or {})

    proj_name = _safe_name(pipeline_dir.parent.name + "·" + style_id)
    root = Path(out_dir).resolve() if out_dir else pipeline_dir / "jianying_native"
    draft_dir = root / proj_name
    (draft_dir / "materials" / "video").mkdir(parents=True, exist_ok=True)
    (draft_dir / "materials" / "audio").mkdir(parents=True, exist_ok=True)

    staged_video_files: set = set()
    staged_audio_files: set = set()
    staged_src_by_dst: Dict[Path, Path] = {}

    def _sync_media_file(src_path: Path, dst: Path) -> None:
        """始终同步最新源媒体至草稿目录，绝不静默跳过已过期的同名旧文件。"""
        if dst.exists():
            try:
                if src_path.resolve() == dst.resolve():
                    return
            except Exception:
                pass
            try:
                src_st = src_path.stat()
                dst_st = dst.stat()
                if src_st.st_size == dst_st.st_size and sha256_file(src_path) == sha256_file(dst):
                    return
            except Exception:
                pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)

    root_uuid = _uid()
    total_sec = float(edl.get("total_duration_sec") or 0.0)

    # 视频轨（单调微秒游标对齐；完整支持 layered_cutout_over_broll：主轨放底层 B-roll，独立叠加轨放带抠像属性前景人像）
    video_mats: List[Dict[str, Any]] = []
    speeds: List[Dict[str, Any]] = []
    video_segs: List[Dict[str, Any]] = []
    fg_cutout_segs: List[Dict[str, Any]] = []
    layered_spans: List[Tuple[float, float]] = []
    media_seen: Dict[str, str] = {}
    used_dst_names: set = set()
    media_phys_dur_us: Dict[str, int] = {}

    def _stage_video_file(src_path: Path) -> Tuple[str, int]:
        src_key = str(src_path)
        if src_key not in media_seen:
            cand_name = src_path.name
            if cand_name in used_dst_names:
                cand_name = f"{src_path.stem}_{len(media_seen) + 1}{src_path.suffix}"
            used_dst_names.add(cand_name)
            dst = draft_dir / "materials" / "video" / cand_name
            _sync_media_file(src_path, dst)
            staged_video_files.add(dst.name)
            staged_src_by_dst[dst] = src_path
            media_seen[src_key] = cand_name
        if src_key not in media_phys_dur_us:
            phys_sec = 0.0
            try:
                phys_sec = float(media_duration_sec(ffprobe_media(src_path)) or 0.0)
            except Exception:
                phys_sec = 0.0
            media_phys_dur_us[src_key] = _us(phys_sec) if phys_sec > 0.0 else 0
        return media_seen[src_key], media_phys_dur_us[src_key]

    prev_end_us = 0
    for clip in edl.get("clips") or []:
        src = Path(str(clip.get("media_path") or ""))
        if not src.is_file():
            continue
        tl_in = float(clip.get("timeline_in_sec") or 0.0)
        raw_dur = float(clip.get("duration_sec") or 0.0)
        tl_out = float(clip.get("timeline_out_sec") if clip.get("timeline_out_sec") is not None else (tl_in + raw_dur))
        tl_in_us = max(prev_end_us, _us(tl_in))
        tl_out_us = max(tl_in_us + 1, _us(tl_out))
        dur_us = tl_out_us - tl_in_us
        dur = dur_us / US

        pip_cfg = clip.get("pip_layout") if isinstance(clip.get("pip_layout"), dict) else {}
        is_layered = str(pip_cfg.get("mode") or "") == "layered_cutout_over_broll"
        sec_path_str = str(pip_cfg.get("secondary_media_path") or "") if is_layered else ""
        sec_path = Path(sec_path_str) if sec_path_str else None
        if is_layered and sec_path is not None and sec_path.is_file():
            # 1) 主视频轨（render_index=0）放底层 B-roll
            bg_name, bg_phys_us = _stage_video_file(sec_path)
            if bg_phys_us <= 0:
                bg_phys_us = max(dur_us, _us(float(pip_cfg.get("secondary_out_sec") or 0.0)))
            bg_mat, bg_spd = build_video_material(draft_dir / "materials" / "video" / bg_name, bg_phys_us / US, root_uuid, proj_name)
            bg_mat["duration"] = bg_phys_us
            video_mats.append(bg_mat)
            speeds.append(bg_spd)
            bg_seg = build_video_segment(
                bg_mat["id"], bg_spd["id"],
                float(pip_cfg.get("secondary_in_sec") or 0.0), dur, tl_in_us / US,
                render_index=0, track_render_index=0, volume=0.0,
            )
            bg_seg["source_timerange"]["duration"] = dur_us
            bg_seg["target_timerange"]["start"] = tl_in_us
            bg_seg["target_timerange"]["duration"] = dur_us
            video_segs.append(bg_seg)

            # 2) 独立叠加视频轨（render_index=20 > behind_person_text 10 > bg 0）放带抠像属性的前景 A-roll 人像层
            fg_name, fg_phys_us = _stage_video_file(src)
            if fg_phys_us <= 0:
                src_dur_fb = float(clip.get("source_duration_sec") or 0.0)
                fg_phys_us = _us(src_dur_fb) if src_dur_fb > 0.0 else dur_us
            fg_mat, fg_spd = build_video_material(draft_dir / "materials" / "video" / fg_name, fg_phys_us / US, root_uuid, proj_name)
            fg_mat["duration"] = fg_phys_us
            _apply_cutout_matting(fg_mat, pip_cfg)
            video_mats.append(fg_mat)
            speeds.append(fg_spd)
            raw_scale = pip_cfg.get("fg_scale")
            raw_tx = pip_cfg.get("fg_transform_x")
            raw_ty = pip_cfg.get("fg_transform_y")
            fg_scale = max(0.35, min(1.65, float(raw_scale) if raw_scale is not None else 1.2))
            fg_tx = max(-0.6, min(0.6, float(raw_tx) if raw_tx is not None else 0.0))
            fg_ty = max(-0.6, min(0.4, float(raw_ty) if raw_ty is not None else -0.10))
            fg_seg = build_video_segment(
                fg_mat["id"], fg_spd["id"],
                float(clip.get("source_in_sec") or 0.0), dur, tl_in_us / US,
                render_index=20, track_render_index=1,
                scale_x=fg_scale, scale_y=fg_scale,
                transform_x=fg_tx, transform_y=fg_ty,
                volume=1.0,
            )
            fg_seg["source_timerange"]["duration"] = dur_us
            fg_seg["target_timerange"]["start"] = tl_in_us
            fg_seg["target_timerange"]["duration"] = dur_us
            fg_cutout_segs.append(fg_seg)
            layered_spans.append((tl_in_us / US, tl_out_us / US))
        else:
            dst_name, phys_dur_us = _stage_video_file(src)
            if phys_dur_us <= 0:
                src_dur_fb = float(clip.get("source_duration_sec") or 0.0)
                phys_dur_us = _us(src_dur_fb) if src_dur_fb > 0.0 else dur_us
            mat, spd = build_video_material(draft_dir / "materials" / "video" / dst_name, phys_dur_us / US, root_uuid, proj_name)
            mat["duration"] = phys_dur_us
            video_mats.append(mat)
            speeds.append(spd)
            vseg = build_video_segment(
                mat["id"], spd["id"],
                float(clip.get("source_in_sec") or 0.0), dur, tl_in_us / US,
                render_index=0, track_render_index=0,
            )
            vseg["source_timerange"]["duration"] = dur_us
            vseg["target_timerange"]["start"] = tl_in_us
            vseg["target_timerange"]["duration"] = dur_us
            video_segs.append(vseg)
        prev_end_us = tl_out_us

    # 独立材质动效叠加视频轨（读取 rendered_motion_assets / shot.motion_overlay_asset，含 V11 面板与无框物理材质透明 .mov）
    fps = int(edl.get("fps") or DEFAULT_FPS)
    max_main_end_sec = max(total_sec, prev_end_us / US) if prev_end_us > 0 else total_sec
    motion_overlay_items = _collect_jianying_motion_overlays(pipeline_dir, edl, pkg, fps, max_main_end_sec)
    motion_overlay_lanes: List[List[Dict[str, Any]]] = []
    lane_end_us: List[int] = []
    ov_seen: Dict[str, str] = {}
    ov_used_names: set = set()
    ov_phys_dur_us: Dict[str, int] = {}

    if motion_overlay_items:
        res_motion_dir = draft_dir / "Resources" / "motion_overlays"
        res_overlays_dir = draft_dir / "Resources" / "overlays"
        res_motion_dir.mkdir(parents=True, exist_ok=True)
        res_overlays_dir.mkdir(parents=True, exist_ok=True)
        for ov_item in motion_overlay_items:
            ov_src = Path(ov_item["src_path"])
            ov_key = str(ov_src.resolve())
            if ov_key not in ov_seen:
                cand_name = ov_src.name
                if cand_name in ov_used_names:
                    cand_name = f"{ov_src.stem}_{len(ov_seen) + 1}{ov_src.suffix}"
                ov_used_names.add(cand_name)
                dst_m = res_motion_dir / cand_name
                dst_o = res_overlays_dir / cand_name
                _sync_media_file(ov_src, dst_m)
                if dst_o.exists():
                    try:
                        dst_o.unlink()
                    except Exception:
                        pass
                try:
                    dst_o.hardlink_to(dst_m)
                except OSError:
                    shutil.copy2(dst_m, dst_o)
                ov_seen[ov_key] = cand_name
            if ov_key not in ov_phys_dur_us:
                phys_s = 0.0
                try:
                    phys_s = float(media_duration_sec(ffprobe_media(ov_src)) or 0.0)
                except Exception:
                    phys_s = 0.0
                ov_phys_dur_us[ov_key] = _us(phys_s) if phys_s > 0.0 else 0

            ov_name = ov_seen[ov_key]
            tl_st_us = max(0, _us(float(ov_item["start_sec"])))
            tl_en_us = min(_us(max_main_end_sec), _us(float(ov_item["end_sec"])))
            ov_dur_us = tl_en_us - tl_st_us
            if ov_dur_us <= 0:
                continue
            phys_us = ov_phys_dur_us[ov_key] or ov_dur_us
            mat_dur_us = max(phys_us, ov_dur_us)
            ov_mat, ov_spd = build_video_material(
                res_motion_dir / ov_name,
                mat_dur_us / US,
                root_uuid,
                proj_name,
                rel_dir="Resources/motion_overlays",
                has_audio=False,
            )
            ov_mat["duration"] = mat_dur_us
            video_mats.append(ov_mat)
            speeds.append(ov_spd)

            lane_idx = -1
            for li, cur_end in enumerate(lane_end_us):
                if tl_st_us >= cur_end:
                    lane_idx = li
                    break
            if lane_idx < 0:
                lane_idx = len(motion_overlay_lanes)
                motion_overlay_lanes.append([])
                lane_end_us.append(0)
            lane_end_us[lane_idx] = tl_en_us

            ov_render_idx = 12 if str(ov_item.get("z_layer") or "").strip().lower() == "behind_person" else 25
            base_trk_idx = 2 if fg_cutout_segs else 1
            ov_seg = build_video_segment(
                ov_mat["id"],
                ov_spd["id"],
                0.0,
                ov_dur_us / US,
                tl_st_us / US,
                render_index=ov_render_idx,
                track_render_index=base_trk_idx + lane_idx,
                volume=0.0,
            )
            ov_seg["source_timerange"]["duration"] = min(ov_dur_us, mat_dur_us)
            ov_seg["target_timerange"]["start"] = tl_st_us
            ov_seg["target_timerange"]["duration"] = ov_dur_us
            motion_overlay_lanes[lane_idx].append(ov_seg)

    has_layered_cutout = bool(fg_cutout_segs)
    has_motion_overlays = any(motion_overlay_lanes)
    fg_text_render_idx = 30 if (has_layered_cutout or has_motion_overlays) else 0
    behind_text_render_idx = 10

    # 字幕轨 / 动态花字舞台多轨（真文字，可编辑；支持 behind_person / z_order 夹在背景与前景人像之间）
    texts: List[Dict[str, Any]] = []
    sub_segs: List[Dict[str, Any]] = []
    ks_lanes_segs: Dict[int, List[Dict[str, Any]]] = {}
    ks_behind_lanes_segs: Dict[int, List[Dict[str, Any]]] = {}
    ks_block = pkg.get("kinetic_stage") or {}
    if ks_block.get("enabled") and ks_block.get("items"):
        from render_template_overlays import kinetic_item_paint

        default_lanes = {"negation_line": 2, "pillar_badge": 1, "concept_card": 1, "semantic_diagram_card": 1, "editorial_ticker": 4}
        for kit in ks_block.get("items") or []:
            variant = kit.get("variant")
            ktxt = str(kit.get("text_or_asset") or "").strip()
            card_lines = kit.get("card_lines")
            parts = kit.get("inline_parts")
            paint = kinetic_item_paint(kit)
            size = float(kit.get("font_size_units") or 16.0)
            if variant in ("concept_card", "semantic_diagram_card") and card_lines:
                ktxt = "\n".join(card_lines)
                parts = [
                    {"text": ("\n" if idx else "") + line,
                     "color": paint["accent_hex"] if idx == 0 and kit.get("card_has_headline") else paint["fg_hex"],
                     "size_units": size if idx == 0 and kit.get("card_has_headline") else size * 0.83}
                    for idx, line in enumerate(card_lines)
                ]
            elif variant == "negation_line" and ktxt.startswith("✕"):
                parts = [{"text": "✕", "color": paint["marker_hex"], "size_units": size},
                         {"text": ktxt[1:], "color": paint["fg_hex"], "size_units": size}]
            kst, ken = float(kit.get("start_sec") or 0.0), float(kit.get("end_sec") or 0.0)
            if not ktxt or ken <= kst:
                continue
            lane = int(kit["track_lane"]) if kit.get("track_lane") is not None else default_lanes.get(variant, 0)
            is_unified = kit.get("theme_profile") == "style_02_unified"
            if paint:
                text_spec = {**sub_spec, "bg_radius": paint["radius_px"]}
            elif is_unified:
                u_rad = 8 if variant == "red_pill" else (6 if variant == "bridge_bar" else 0)
                text_spec = {**sub_spec, "bg_radius": u_rad, "font_family": "Source Han Sans CN"}
            else:
                text_spec = sub_spec
            fg = paint["fg_hex"] if paint else str(kit.get("fg_hex") or "#FFFFFF")
            bg = paint["bg_hex"] if paint else str(kit.get("bg_hex") or "#000000")
            bg_alpha = paint["bg_alpha"] if paint else float(kit.get("bg_alpha") or 0.0)
            stroke = "" if paint else str(kit.get("stroke_hex") or "")
            mat, seg = build_text_material(
                ktxt, text_spec, start_sec=kst, end_sec=ken,
                size_units=size, is_flower=(variant not in ("bridge_bar", "red_pill")),
                fill_hex=fg, stroke_hex=stroke, stroke_units=2.0 if stroke else 0.0,
                x_norm=float(kit.get("x_norm") or 0.0),
                y_norm=float(kit.get("y_norm", -0.45) if paint else (kit.get("y_norm") or -0.45)),
                bg_alpha_override=bg_alpha, bg_color_override=bg, inline_parts=parts,
            )
            if paint:
                mat["background_width"] = {
                    "pillar_badge": 0.19, "concept_card": 0.46, "semantic_diagram_card": 0.56, "editorial_ticker": 0.22,
                }.get(variant, 0.62)
                mat["background_height"] = {
                    "pillar_badge": 0.05, "concept_card": 0.14, "semantic_diagram_card": 0.18, "editorial_ticker": 0.035,
                }.get(variant, 0.075)
            texts.append(mat)
            if has_layered_cutout and _is_behind_person_element(kit, layered_spans, kst, ken):
                seg["render_index"] = behind_text_render_idx
                ks_behind_lanes_segs.setdefault(lane, []).append(seg)
            else:
                seg["render_index"] = fg_text_render_idx
                ks_lanes_segs.setdefault(lane, []).append(seg)
    else:
        for row in subs.get("entries") or []:
            if row.get("suppressed"):
                continue
            text = str(row.get("text") or "").strip()
            if not text:
                continue
            st, en = float(row.get("start_sec") or 0.0), float(row.get("end_sec") or 0.0)
            if en <= st:
                continue
            mat, seg = build_text_material(text, sub_spec, start_sec=st, end_sec=en)
            seg["render_index"] = fg_text_render_idx
            texts.append(mat)
            sub_segs.append(seg)

    # 花字轨（同样保留为文字素材；behind_person / z_order 元素排在 bg=0 与 fg_cutout=20 之间的 render_index=10）
    flower_texts: List[Dict[str, Any]] = []
    flower_segs: List[Dict[str, Any]] = []
    behind_flower_segs: List[Dict[str, Any]] = []
    for el in pkg.get("visual_elements") or []:
        label = str(el.get("text_or_asset") or "").strip()
        if not label or not any("\u4e00" <= ch <= "\u9fff" for ch in label):
            continue
        st = float(el.get("start_frame") or 0) / fps
        en = float(el.get("end_frame") or 0) / fps
        if en <= st:
            continue
        mat, seg = build_text_material(
            label, sub_spec, start_sec=st, end_sec=en,
            size_units=float(sub_spec.get("font_size_jianying_units") or 15.0) * 2.2,
            is_flower=True,
            fill_hex=str(el.get("fg_hex") or "") or None,
            stroke_hex=str(el.get("stroke_hex") or "") or None,
        )
        flower_texts.append(mat)
        if _is_behind_person_element(el, layered_spans, st, en):
            seg["render_index"] = behind_text_render_idx
            behind_flower_segs.append(seg)
        else:
            seg["render_index"] = fg_text_render_idx
            flower_segs.append(seg)

    # 音频轨：人声母带 / BGM / 音效（存在才挂）
    # 三端同源：走 common.resolve_audio_stems()，优先 08_voice_master / 08_bgm_ducked / 08_sfx_master，
    # 缺 08 时才回退 03 锁定音轨与 06 音效轨（旧代码只找从未被创建的 media/audio/，导出物永远无声音）。
    def _rj(p: Path) -> Dict[str, Any]:
        try:
            return read_json(p) if p.is_file() else {}
        except Exception:
            return {}

    _ae = _rj(pipeline_dir / "03_audio_events.json")
    _mix = _rj(pipeline_dir / "08_mix_metrics.json")
    stems = resolve_audio_stems(pipeline_dir, _ae, _mix)
    audios: List[Dict[str, Any]] = []
    audio_tracks: List[List[Dict[str, Any]]] = []
    for cand, cat in (
        (stems.get("voice"), "voice"),
        (stems.get("bgm"), "bgm"),
        (stems.get("sfx") or Path(str(pkg.get("sfx_track_wav") or "")), "sfx"),
    ):
        p = Path(str(cand))
        if not p.is_file():
            continue
        dst = draft_dir / "materials" / "audio" / p.name
        _sync_media_file(p, dst)
        staged_audio_files.add(dst.name)
        staged_src_by_dst[dst] = p
        dur = max(0.1, total_sec)
        mat = build_audio_material(dst, dur, root_uuid, p.stem, cat)
        audios.append(mat)
        audio_tracks.append([build_audio_segment(mat["id"], dur, 0.0, 1.0)])

    # 清理草稿目录中不再被引用的历史残留媒体，并校验全部已同步媒体的完整性与新鲜度
    removed_orphans = 0
    for mat_sub, keep_names in (
        (draft_dir / "materials" / "video", staged_video_files),
        (draft_dir / "materials" / "audio", staged_audio_files),
    ):
        if not mat_sub.is_dir():
            continue
        for existing in list(mat_sub.iterdir()):
            if existing.is_file() and existing.name not in keep_names:
                try:
                    existing.unlink()
                    removed_orphans += 1
                except Exception:
                    pass

    missing_media = 0
    stale_media = 0
    for dst_p, src_p in staged_src_by_dst.items():
        if not dst_p.is_file():
            missing_media += 1
            continue
        try:
            if dst_p.stat().st_size != src_p.stat().st_size:
                stale_media += 1
        except Exception:
            stale_media += 1

    tracks: List[Dict[str, Any]] = []
    # 严格按 render_index 升序铺轨：主视频底图(0) -> 人后展示字/花字(10) -> 前景抠像叠加人像视频(20) -> 常规前景文字/字幕(30) -> 音频轨
    if video_segs:
        tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "", "segments": video_segs, "type": "video"})
    if behind_flower_segs:
        tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": False, "name": "behind_person_text", "segments": behind_flower_segs, "type": "text"})
    for lane in sorted(ks_behind_lanes_segs.keys()):
        segs_bl = ks_behind_lanes_segs[lane]
        if segs_bl:
            tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": False, "name": f"kinetic_behind_T{lane}", "segments": segs_bl, "type": "text"})
    if fg_cutout_segs:
        tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": False, "name": "layered_cutout_fg", "segments": fg_cutout_segs, "type": "video"})
    for ov_lane_i, ov_lane_segs in enumerate(motion_overlay_lanes, start=1):
        if ov_lane_segs:
            ov_trk_name = "motion_overlays" if ov_lane_i == 1 else f"motion_overlays_{ov_lane_i}"
            tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": False, "name": ov_trk_name, "segments": ov_lane_segs, "type": "video"})
    for segs in (sub_segs, flower_segs):
        if segs:
            tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "", "segments": segs, "type": "text"})
    for lane in sorted(ks_lanes_segs.keys()):
        segs_l = ks_lanes_segs[lane]
        if segs_l:
            tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": f"kinetic_T{lane}", "segments": segs_l, "type": "text"})
    for segs in audio_tracks:
        tracks.append({"attribute": 0, "flag": 0, "id": _uid(), "is_default_name": True, "name": "", "segments": segs, "type": "audio"})

    now_us = int(time.time() * US)
    content = {
        "canvas_config": {"height": CANVAS_HEIGHT, "ratio": "original", "width": CANVAS_WIDTH},
        "color_space": 0,
        "config": {
            "adjust_max_index": 1,
            "attachment_info": [],
            "combination_max_index": 1,
            "export_range": None,
            "extract_audio_last_index": len(audios),
            "lyrics_recognition_id": "",
            "lyrics_sync": True,
            "lyrics_taskinfo": [],
            "maintrack_adsorb": True,
            "material_save_mode": 0,
            "multi_language_current": "none",
            "multi_language_list": [],
            "multi_language_main": "none",
            "multi_language_mode": "none",
            "original_sound_last_index": 1,
            "record_audio_last_index": 1,
            "sticker_max_index": 1,
            "subtitle_keywords_config": None,
            "subtitle_recognition_id": "",
            "subtitle_sync": True,
            "subtitle_taskinfo": [],
            "system_font_list": [],
            "video_mute": False,
            "zoom_info_params": None,
        },
        "duration": _us(max(total_sec, max((s["target_timerange"]["start"] + s["target_timerange"]["duration"]) / US for t in tracks for s in t["segments"]))),
        "extra_info": None,
        "fps": float(fps),
        "function_assistant_info": {"fps": {}},
        "free_render_index_mode_on": False,
        "group_container": None,
        "id": _uid(),
        "is_minimal_draft": True,
        "keyframe_graph_list": [],
        "keyframes": {
            "adjusts": [], "audios": [], "effects": [], "filters": [],
            "handwrites": [], "stickers": [], "texts": [], "videos": [],
        },
        "last_modified_platform": {"app_id": 3704, "app_source": "lv", "app_version": "11.8.0", "os": _jy_os_value()},
        "materials": {
            "audios": audios,
            "beats": [],
            "canvases": [],
            "material_animations": [],
            "material_colors": [],
            "placeholder_infos": [],
            "sound_channel_mappings": [],
            "speeds": speeds,
            "texts": texts + flower_texts,
            "transitions": [],
            "videos": video_mats,
            "vocal_separations": [],
        },
        "mutable_config": None,
        "name": proj_name,
        "new_version": "125.0.0",
        "path": "",
        "platform": {"app_id": 3704, "app_source": "lv", "app_version": "11.8.0", "os": _jy_os_value()},
        "relationships": [],
        "render_index_track_mode_on": True,
        "retouch_cover": None,
        "smart_ads_info": {},
        "source": "default",
        "static_cover_image_path": "",
        "time_marks": None,
        "tracks": tracks,
        "uneven_animation_template_info": {"composition": "none", "content": "", "order": "none", "sub_template_id": ""},
        "update_time": now_us,
        "version": 360000,
    }

    write_json(draft_dir / "draft_content.json", content)

    meta = {
        "cloud_draft_cover": False,
        "cloud_draft_sync": False,
        "draft_cloud_last_action_download": False,
        "draft_cover": "draft_cover.jpg",
        "draft_deeplink_url": "",
        "draft_fold_path": str(draft_dir).replace("\\", "/"),
        "draft_id": _uid(),
        "draft_is_ae_produce": False,
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_article_video_draft": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_invisible": False,
        "draft_is_web_article_video": False,
        "draft_materials": [
            {
                "type": 0,
                "value": [
                    {
                        "duration": m["duration"],
                        "extra_info": m["material_name"],
                        "file_Path": _draft_rel_path_from_placeholder(m.get("path", ""), m["material_name"]),
                        "height": m["height"],
                        "id": m["local_material_id"],
                        "metetype": "video",
                        "roughcut_time_range": {"duration": -1, "start": -1},
                        "sub_time_range": {"duration": -1, "start": -1},
                        "type": 0,
                        "width": m["width"],
                    }
                    for m in video_mats
                ],
            },
            {"type": 1, "value": []},
            {"type": 2, "value": []},
            {"type": 3, "value": []},
            {"type": 6, "value": []},
            {"type": 7, "value": []},
            {"type": 8, "value": []},
        ],
        "draft_name": proj_name,
        "draft_removable_storage_device": "",
        "draft_root_path": str(draft_dir.parent).replace("\\", "/"),
        "draft_timeline_materials_size_": 0,
        "draft_type": "",
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_duration": int(content["duration"]),
    }
    write_json(draft_dir / "draft_meta_info.json", meta)

    readme = "\n".join([
        f"【{proj_name} 原生剪映草稿（可编辑工程）】",
        "",
        "1. 把整个目录放进剪映的草稿根目录（剪映「全局设置 → 草稿位置」里能看到该路径）。",
        "2. 打开剪映专业版即可在草稿列表看到它；文字、花字、画面、音频分轨独立，可直接改。",
        "3. 这里没有烘焙的透明 PNG 图层，字幕与花字都是**真文字素材**，",
        f"   字体族沿用源模版的「{sub_spec.get('source_font_family') or sub_spec.get('font_family') or '未知'}」，",
        "   本机没装该字体会回落到剪映默认字体（样式参数不变）。",
        "4. 版式参数（字号/描边/底框/位置）按源草稿实测写入，改字不会跑版。",
        "",
        f"风格：{style_id}  {entry.get('style_name_cn', '')}",
        f"时长：{total_sec:.2f}s  画面段：{len(video_segs)}  "
        + (f"分层抠像：{len(fg_cutout_segs)}  " if fg_cutout_segs else "")
        + f"字幕条：{len(sub_segs)}  花字条：{len(flower_segs) + len(behind_flower_segs)}  音轨：{len(audios)}",
    ]) + "\n"
    (draft_dir / "README_原生草稿使用说明.txt").write_text(readme, encoding="utf-8")

    ks_count = sum(len(v) for v in ks_lanes_segs.values()) + sum(len(v) for v in ks_behind_lanes_segs.values())
    total_flower_count = len(flower_segs) + len(behind_flower_segs)
    behind_text_count = len(behind_flower_segs) + sum(len(v) for v in ks_behind_lanes_segs.values())
    if ks_count > 0:
        export_msg = f"原生剪映草稿导出成功：{len(video_segs)} 段画面 / {ks_count} 条动态花字（{len(ks_lanes_segs) + len(ks_behind_lanes_segs)} 轨可编辑），文字可编辑。"
    else:
        export_msg = f"原生剪映草稿导出成功：{len(video_segs)} 段画面 / {len(sub_segs)} 条字幕 / {total_flower_count} 条花字，文字可编辑。"

    motion_ov_seg_count = sum(len(lane) for lane in motion_overlay_lanes)
    status = {
        "status": "success",
        "export_kind": "jianying_native_draft",
        "editable_text": True,
        "baked_layers": False,
        "draft_dir": str(draft_dir),
        "draft_content": str(draft_dir / "draft_content.json"),
        "style_id": style_id,
        "counts": {
            "video_segments": len(video_segs),
            "layered_cutout_segments": len(fg_cutout_segs),
            "motion_overlay_segments": motion_ov_seg_count,
            "motion_overlay_tracks": len(motion_overlay_lanes),
            "subtitle_segments": len(sub_segs),
            "flower_segments": total_flower_count,
            "behind_person_text_segments": behind_text_count,
            "kinetic_stage_segments": ks_count,
            "kinetic_stage_tracks": len(ks_lanes_segs) + len(ks_behind_lanes_segs),
            "audio_tracks": len(audios),
        },
        "source_font_family": sub_spec.get("source_font_family") or sub_spec.get("font_family"),
        "media_integrity": {
            "video_files": len(staged_video_files),
            "audio_files": len(staged_audio_files),
            "missing_media": missing_media,
            "stale_media": stale_media,
            "removed_orphans": removed_orphans,
        },
        "message": export_msg,
    }
    write_json(pipeline_dir / "jianying_native_status.json", status)
    print(f"[jianying-native] {status['message']} -> {draft_dir}")
    return status


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="原生剪映草稿导出（文字可编辑，非烘焙 PNG）")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--out", default=None, help="输出父目录（默认 <pipeline>/jianying_native）")
    args = parser.parse_args()
    export_native_draft(Path(args.pipeline_dir), Path(args.out) if args.out else None)


if __name__ == "__main__":
    main()
