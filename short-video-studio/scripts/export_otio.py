#!/usr/bin/env python3
"""轻量纯 Python OpenTimelineIO (`Timeline.1`) 工程导出器与往返同步校验器。

零强制外部依赖（纯 Python 标准库写出规范 `.otio` JSON），天然可导入 DaVinci Resolve /
Adobe Premiere Pro / 官方 OpenTimelineIO 工具链：
- 完整映射主/叠多视频轨（含 `layered_cutout_over_broll` 底层 B-roll 轨 `V1_Main` +
  顶层抠像人像轨 `V2_Layered_Cutout_FG`）；
- 完整映射独立人声 (`A1_Voice`) / 背景音乐 (`A2_BGM`) / 现场环境声 (`A3_NatSound`,
  优先对接 `08_nat_sound.wav`) / 音效 (`A4_SFX`) 音轨；
- 完整映射字幕 (`05_subtitles.json`) 与花字/动态舞台 (`06_packaging.json`) 时间轴 Markers
  （含 `behind_person` / `z_order` 层级元数据）；
- 内置 `verify_otio_roundtrip()` 校验 `.otio` Schema 合法性、时间轴总长与音画同步误差 `< 1 帧`。

用法:
  python3 scripts/export_otio.py --pipeline-dir <项目>/pipeline [--out <timeline.otio>]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (  # noqa: E402
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    ffprobe_media,
    get_wav_duration_sec,
    maybe_reexec_in_venv,
    media_duration_sec,
    read_json,
    resolve_audio_stems,
    sec_to_frames,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()


# --------------------------------------------------------------------------- #
# OpenTimelineIO Timeline.1 规范原语（纯 Python，零强制外部库）
# --------------------------------------------------------------------------- #


def rational_time(value: float, rate: float) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "RationalTime.1",
        "rate": float(rate),
        "value": float(value),
    }


def time_range(start_frames: float, duration_frames: float, rate: float) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": rational_time(start_frames, rate),
        "duration": rational_time(max(0.0, float(duration_frames)), rate),
    }


def external_reference(
    target_url: str,
    available_duration_frames: Optional[float],
    rate: float,
    *,
    name: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    avail = (
        time_range(0.0, available_duration_frames, rate)
        if (available_duration_frames is not None and float(available_duration_frames) > 0.0)
        else None
    )
    return {
        "OTIO_SCHEMA": "ExternalReference.1",
        "metadata": dict(metadata or {}),
        "name": str(name),
        "available_range": avail,
        "available_image_bounds": None,
        "target_url": str(target_url),
    }


def make_gap(duration_frames: float, rate: float, *, name: str = "") -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Gap.1",
        "metadata": {},
        "name": str(name),
        "source_range": time_range(0.0, duration_frames, rate),
        "effects": [],
        "markers": [],
        "enabled": True,
    }


def make_clip(
    name: str,
    media_ref: Dict[str, Any],
    source_in_frames: float,
    duration_frames: float,
    rate: float,
    *,
    markers: Optional[List[Dict[str, Any]]] = None,
    effects: Optional[List[Dict[str, Any]]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Clip.2",
        "metadata": dict(metadata or {}),
        "name": str(name),
        "source_range": time_range(source_in_frames, duration_frames, rate),
        "effects": list(effects or []),
        "markers": list(markers or []),
        "enabled": True,
        "media_references": {"DEFAULT_MEDIA": media_ref},
        "active_media_reference_key": "DEFAULT_MEDIA",
    }


def make_marker(
    name: str,
    start_frames: float,
    duration_frames: float,
    rate: float,
    *,
    color: str = "GREEN",
    comment: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Marker.2",
        "metadata": dict(metadata or {}),
        "name": str(name),
        "color": str(color),
        "marked_range": time_range(start_frames, duration_frames, rate),
        "comment": str(comment),
    }


def make_track(
    name: str,
    kind: str,
    children: List[Dict[str, Any]],
    *,
    markers: Optional[List[Dict[str, Any]]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Track.1",
        "metadata": dict(metadata or {}),
        "name": str(name),
        "source_range": None,
        "effects": [],
        "markers": list(markers or []),
        "enabled": True,
        "children": list(children),
        "kind": str(kind),
    }


def _linear_time_warp(speed: float) -> Dict[str, Any]:
    return {
        "OTIO_SCHEMA": "LinearTimeWarp.1",
        "metadata": {},
        "name": f"speed_{speed:.2f}x",
        "effect_name": "LinearTimeWarp",
        "time_scalar": round(float(speed), 4),
    }


def _relative_or_posix_url(media_path: Path, base_dir: Path) -> str:
    """尽量返回相对工程目录的便携 POSIX 路径，无法相对化时回退规范 POSIX 路径。"""
    try:
        rel = media_path.resolve().relative_to(base_dir.resolve())
        return rel.as_posix()
    except Exception:
        return media_path.as_posix()


def _load_optional_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_otio_audio_stems(
    pipeline_dir: Path,
    audio_events: Dict[str, Any],
    mix_metrics: Dict[str, Any],
    mix_report: Dict[str, Any],
    pkg: Dict[str, Any],
) -> Dict[str, Optional[Path]]:
    """解析人声 / BGM / NatSound (08_nat_sound.wav) / SFX 四路独立音轨。"""
    base = resolve_audio_stems(pipeline_dir, audio_events=audio_events, mix_metrics=mix_metrics)

    def _pick(*cands: Optional[Union[str, Path]]) -> Optional[Path]:
        for c in cands:
            if not c:
                continue
            p = Path(str(c))
            if p.is_file() and p.stat().st_size > 44:
                return p
        return None

    nat_sound = _pick(
        mix_report.get("nat_sound_wav"),
        mix_metrics.get("nat_sound_wav"),
        pipeline_dir / "08_nat_sound.wav",
    )
    sfx = base.get("sfx") or _pick(pkg.get("sfx_track_wav"), pipeline_dir / "06_sfx_track.wav")
    return {
        "voice": base.get("voice"),
        "bgm": base.get("bgm"),
        "nat_sound": nat_sound,
        "sfx": sfx,
    }


def _is_behind_person_item(
    item: Dict[str, Any],
    layered_ranges_f: List[Tuple[int, int]],
    start_f: int,
    end_f: int,
) -> bool:
    z_layer = str(item.get("z_layer") or "").strip().lower()
    if z_layer == "foreground":
        return False
    if z_layer == "behind_person" or item.get("behind_person") is True:
        return True
    raw_zo = item.get("z_order")
    if isinstance(raw_zo, str) and raw_zo.strip().lower() == "behind_person":
        return True
    if isinstance(raw_zo, (int, float)) and not isinstance(raw_zo, bool):
        if 0 < float(raw_zo) < 30:
            return True
    if layered_ranges_f and str(item.get("kind") or "") == "center_burst_title":
        return any(min(end_f, le) - max(start_f, ls) > 1 for ls, le in layered_ranges_f)
    return False


def _resolve_otio_motion_file(pipeline_dir: Path, raw_path: Any, abs_fallback: Any = None) -> Optional[Path]:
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


def _collect_otio_motion_overlays(
    pipeline_dir: Path,
    edl: Dict[str, Any],
    pkg: Dict[str, Any],
    fps: int,
    total_frames: int,
) -> List[Dict[str, Any]]:
    """收集 V11 动效面板与无框物理材质透明 `.mov` 卡片，供 `V2_MotionOverlays` 独立叠加视频轨精准写入。"""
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
    for idx, item in enumerate(raw_items, start=1):
        src = _resolve_otio_motion_file(pipeline_dir, item.get("path"), item.get("abs_path"))
        if src is None or src.suffix.lower() not in {".mov", ".mp4", ".webm"}:
            continue
        st_f = max(0, min(total_frames, sec_to_frames(float(item.get("start_sec") or 0.0), fps)))
        en_s = float(item.get("end_sec") if item.get("end_sec") is not None else (float(item.get("start_sec") or 0.0) + float(item.get("duration_sec") or 0.0)))
        en_f = max(st_f, min(total_frames, sec_to_frames(en_s, fps)))
        dur_f = en_f - st_f
        if dur_f <= 0:
            continue
        dedup_k = (
            str(item.get("element_id") or ""),
            str(item.get("clip_id") or ""),
            str(src.resolve()),
            st_f,
        )
        if dedup_k in seen:
            continue
        seen.add(dedup_k)
        collected.append({
            **item,
            "id": str(item.get("id") or f"motion_{idx:03d}"),
            "src_path": src,
            "in_f": st_f,
            "out_f": en_f,
            "dur_f": dur_f,
        })
    collected.sort(key=lambda x: (x["in_f"], x["id"]))
    return collected


# --------------------------------------------------------------------------- #
# 核心构建与导出
# --------------------------------------------------------------------------- #


def build_otio_timeline(
    pipeline_dir: Path,
    *,
    out_dir: Optional[Path] = None,
    project_name: Optional[str] = None,
) -> Dict[str, Any]:
    """根据 `pipeline_dir` 内的 04_edl / 05_subtitles / 06_packaging / 08 分轨构建标准 OTIO Timeline.1 字典。"""
    pipeline_dir = Path(pipeline_dir).resolve()
    edl_path = pipeline_dir / "04_edl.json"
    if not edl_path.is_file():
        raise FileNotFoundError(f"缺少 04_edl.json: {edl_path}")

    edl = read_json(edl_path)
    subs = _load_optional_json(pipeline_dir / "05_subtitles.json")
    pkg = _load_optional_json(pipeline_dir / "06_packaging.json")
    audio_events = _load_optional_json(pipeline_dir / "03_audio_events.json")
    mix_metrics = _load_optional_json(pipeline_dir / "08_mix_metrics.json")
    mix_report = _load_optional_json(pipeline_dir / "08_mix_report.json")

    fps = int(edl.get("fps") or DEFAULT_FPS)
    rate = float(fps)
    raw_clips = list(edl.get("clips") or [])
    if not raw_clips:
        raise ValueError("04_edl.json 没有视频分镜，无法构建 OTIO 时间线")

    if edl.get("total_frames") is not None and int(edl["total_frames"]) > 0:
        total_frames = int(edl["total_frames"])
    elif edl.get("total_duration_sec") is not None and float(edl["total_duration_sec"]) > 0:
        total_frames = sec_to_frames(float(edl["total_duration_sec"]), fps)
    else:
        max_out_s = max(
            float(c.get("timeline_out_sec") or (float(c.get("timeline_in_sec") or 0.0) + float(c.get("duration_sec") or 0.0)))
            for c in raw_clips
        )
        total_frames = max(1, sec_to_frames(max_out_s, fps))

    base_dir = Path(out_dir).resolve() if out_dir else pipeline_dir
    style_id = str(edl.get("style_id") or pkg.get("style_id") or "style_01")
    name = str(project_name or f"{pipeline_dir.parent.name if pipeline_dir.name == 'pipeline' else pipeline_dir.name}_{style_id}")

    # 1) 视频轨：V1_Main（常规镜 + layered_cutout 底层 B-roll）与 V2_Layered_Cutout_FG（前景人像抠像叠加轨）
    v1_children: List[Dict[str, Any]] = []
    v2_children: List[Dict[str, Any]] = []
    layered_ranges_f: List[Tuple[int, int]] = []
    v1_cursor_f = 0
    v2_cursor_f = 0
    layered_clip_count = 0

    for idx, clip in enumerate(raw_clips, start=1):
        cid = str(clip.get("clip_id") or f"clip_{idx:03d}")
        if clip.get("timeline_in_frame") is not None:
            in_f = int(clip["timeline_in_frame"])
        else:
            in_f = sec_to_frames(float(clip.get("timeline_in_sec") or 0.0), fps)
        if clip.get("timeline_out_frame") is not None:
            out_f = int(clip["timeline_out_frame"])
        elif clip.get("timeline_out_sec") is not None:
            out_f = sec_to_frames(float(clip["timeline_out_sec"]), fps)
        else:
            out_f = in_f + sec_to_frames(float(clip.get("duration_sec") or 0.0), fps)

        in_f = max(v1_cursor_f, in_f)
        out_f = max(in_f + 1, min(total_frames, out_f)) if in_f < total_frames else in_f
        dur_f = out_f - in_f
        if dur_f <= 0:
            continue

        if in_f > v1_cursor_f:
            v1_children.append(make_gap(in_f - v1_cursor_f, rate, name=f"v1_gap_{idx:03d}"))
            v1_cursor_f = in_f

        pip_cfg = clip.get("pip_layout") if isinstance(clip.get("pip_layout"), dict) else {}
        pip_mode = str(pip_cfg.get("mode") or "")
        sec_mp = str(pip_cfg.get("secondary_media_path") or "")
        is_layered = (pip_mode == "layered_cutout_over_broll" and bool(sec_mp))

        speed = float(clip.get("speed") or 1.0)
        effects = [_linear_time_warp(speed)] if abs(speed - 1.0) > 1e-3 else []

        if is_layered:
            # V1 放底层 B-roll
            bg_p = Path(sec_mp)
            bg_in_f = sec_to_frames(float(pip_cfg.get("secondary_in_sec") or 0.0), fps)
            bg_out_s = float(pip_cfg.get("secondary_out_sec") or (float(pip_cfg.get("secondary_in_sec") or 0.0) + dur_f / rate))
            bg_avail_f = max(bg_in_f + dur_f, sec_to_frames(bg_out_s, fps))
            bg_ref = external_reference(
                _relative_or_posix_url(bg_p, base_dir),
                bg_avail_f,
                rate,
                name=bg_p.name,
                metadata={"role": "b_roll_bg"},
            )
            v1_children.append(
                make_clip(
                    f"{cid}_bg",
                    bg_ref,
                    bg_in_f,
                    dur_f,
                    rate,
                    effects=effects,
                    metadata={
                        "clip_id": cid,
                        "track_role": "b_roll",
                        "layer_role": "background_broll",
                        "z_order": 10,
                        "pip_mode": pip_mode,
                        "sentence_id": clip.get("sentence_id"),
                    },
                )
            )
            v1_cursor_f = out_f

            # V2 放前景人像抠像 A-roll（用 Gap 精准对齐 V1 起止帧）
            if in_f > v2_cursor_f:
                v2_children.append(make_gap(in_f - v2_cursor_f, rate, name=f"v2_gap_{idx:03d}"))
                v2_cursor_f = in_f
            fg_p = Path(str(clip.get("media_path") or ""))
            fg_in_f = sec_to_frames(float(clip.get("source_in_sec") or 0.0), fps)
            fg_out_s = float(clip.get("source_out_sec") or (float(clip.get("source_in_sec") or 0.0) + dur_f / rate))
            fg_avail_f = max(fg_in_f + dur_f, sec_to_frames(fg_out_s, fps))
            fg_ref = external_reference(
                _relative_or_posix_url(fg_p, base_dir),
                fg_avail_f,
                rate,
                name=fg_p.name,
                metadata={"role": "a_roll_cutout_fg"},
            )
            v2_children.append(
                make_clip(
                    f"{cid}_fg_cutout",
                    fg_ref,
                    fg_in_f,
                    dur_f,
                    rate,
                    metadata={
                        "clip_id": cid,
                        "track_role": "a_roll",
                        "layer_role": "foreground_cutout",
                        "z_order": 30,
                        "pip_mode": pip_mode,
                        "cutout": True,
                        "fg_scale": float(pip_cfg["fg_scale"]) if pip_cfg.get("fg_scale") is not None else 1.2,
                        "fg_transform_x": float(pip_cfg["fg_transform_x"]) if pip_cfg.get("fg_transform_x") is not None else 0.0,
                        "fg_transform_y": float(pip_cfg["fg_transform_y"]) if pip_cfg.get("fg_transform_y") is not None else -0.10,
                        "outline_px": int(pip_cfg.get("outline_px") or 0),
                        "outline_hex": str(pip_cfg.get("outline_hex") or "#FFFFFF")[:7],
                        "sentence_id": clip.get("sentence_id"),
                    },
                )
            )
            v2_cursor_f = out_f
            layered_ranges_f.append((in_f, out_f))
            layered_clip_count += 1
        else:
            mp = Path(str(clip.get("media_path") or ""))
            src_in_f = sec_to_frames(float(clip.get("source_in_sec") or 0.0), fps)
            src_out_s = float(clip.get("source_out_sec") or (float(clip.get("source_in_sec") or 0.0) + dur_f / rate))
            avail_f = max(src_in_f + dur_f, sec_to_frames(src_out_s, fps))
            mref = external_reference(
                _relative_or_posix_url(mp, base_dir),
                avail_f,
                rate,
                name=mp.name,
                metadata={"role": str(clip.get("track_role") or "a_roll")},
            )
            v1_children.append(
                make_clip(
                    cid,
                    mref,
                    src_in_f,
                    dur_f,
                    rate,
                    effects=effects,
                    metadata={
                        "clip_id": cid,
                        "track_role": str(clip.get("track_role") or "a_roll"),
                        "layer_role": "main",
                        "z_order": 10,
                        "pip_mode": pip_mode or "none",
                        "sentence_id": clip.get("sentence_id"),
                        "punch_in_zoom": float(clip.get("punch_in_zoom") or 1.0),
                    },
                )
            )
            v1_cursor_f = out_f

    if v1_cursor_f < total_frames:
        v1_children.append(make_gap(total_frames - v1_cursor_f, rate, name="v1_tail_gap"))
        v1_cursor_f = total_frames

    video_tracks: List[Dict[str, Any]] = [
        make_track(
            "V1_Main",
            "Video",
            v1_children,
            metadata={"track_role": "main_video", "z_order": 10},
        )
    ]
    if v2_children:
        if v2_cursor_f < total_frames:
            v2_children.append(make_gap(total_frames - v2_cursor_f, rate, name="v2_tail_gap"))
            v2_cursor_f = total_frames
        video_tracks.append(
            make_track(
                "V2_Layered_Cutout_FG",
                "Video",
                v2_children,
                metadata={
                    "track_role": "layered_cutout_fg",
                    "z_order": 30,
                    "layered_cutout_clips": layered_clip_count,
                },
            )
        )

    # 1.5) 独立材质卡片与动效面板叠加视频轨：V2_MotionOverlays（附真实媒体引用与精确 source_range，总长严格对齐 V1）
    motion_overlays = _collect_otio_motion_overlays(pipeline_dir, edl, pkg, fps, total_frames)
    motion_overlay_clip_count = 0
    if motion_overlays:
        ov_lanes: List[Tuple[List[Dict[str, Any]], int]] = []
        ov_avail_cache: Dict[str, int] = {}
        for idx_mo, mo in enumerate(motion_overlays, start=1):
            src_p = Path(mo["src_path"])
            src_k = str(src_p.resolve())
            if src_k not in ov_avail_cache:
                phys_s = 0.0
                try:
                    phys_s = float(media_duration_sec(ffprobe_media(src_p)) or 0.0)
                except Exception:
                    phys_s = 0.0
                ov_avail_cache[src_k] = sec_to_frames(phys_s, fps) if phys_s > 0.0 else int(mo["dur_f"])

            in_f = int(mo["in_f"])
            out_f = int(mo["out_f"])
            dur_f = int(mo["dur_f"])
            chosen_lane = -1
            for li, (_, cursor_f) in enumerate(ov_lanes):
                if in_f >= cursor_f:
                    chosen_lane = li
                    break
            if chosen_lane < 0:
                chosen_lane = len(ov_lanes)
                ov_lanes.append(([], 0))
            lane_children, lane_cursor = ov_lanes[chosen_lane]
            if in_f > lane_cursor:
                lane_children.append(make_gap(in_f - lane_cursor, rate, name=f"mo_gap_{chosen_lane + 1}_{idx_mo:03d}"))
                lane_cursor = in_f

            avail_f = max(dur_f, ov_avail_cache[src_k])
            mo_ref = external_reference(
                _relative_or_posix_url(src_p, base_dir),
                avail_f,
                rate,
                name=src_p.name,
                metadata={
                    "role": "motion_overlay",
                    "asset_kind": str(mo.get("asset_kind") or "motion_overlay"),
                    "alpha": bool(mo.get("alpha", src_p.suffix.lower() == ".mov")),
                    **({"material": str(mo["material"])} if mo.get("material") else {}),
                },
            )
            mo_meta: Dict[str, Any] = {
                "track_role": "motion_overlays",
                "layer_role": "motion_overlay",
                "asset_kind": str(mo.get("asset_kind") or "motion_overlay"),
                "alpha": bool(mo.get("alpha", src_p.suffix.lower() == ".mov")),
                "z_order": 25,
            }
            for mk in ("clip_id", "element_id", "material", "card_type", "events_json", "renderer", "label"):
                if mo.get(mk):
                    mo_meta[mk] = mo[mk]
            lane_children.append(
                make_clip(
                    str(mo.get("id") or f"motion_ov_{idx_mo:03d}"),
                    mo_ref,
                    0,
                    dur_f,
                    rate,
                    metadata=mo_meta,
                )
            )
            ov_lanes[chosen_lane] = (lane_children, out_f)
            motion_overlay_clip_count += 1

        for lane_no, (lane_children, lane_cursor) in enumerate(ov_lanes, start=1):
            if lane_cursor < total_frames:
                lane_children.append(make_gap(total_frames - lane_cursor, rate, name=f"mo_tail_gap_{lane_no}"))
            trk_name = "V2_MotionOverlays" if lane_no == 1 else f"V2_MotionOverlays_{lane_no}"
            video_tracks.append(
                make_track(
                    trk_name,
                    "Video",
                    lane_children,
                    metadata={
                        "track_role": "motion_overlays",
                        "z_order": 25,
                        "motion_overlay_clips": sum(1 for c in lane_children if c.get("OTIO_SCHEMA") == "Clip.2"),
                    },
                )
            )

    # 2) 独立音轨：A1_Voice / A2_BGM / A3_NatSound (08_nat_sound.wav) / A4_SFX
    stems = _resolve_otio_audio_stems(pipeline_dir, audio_events, mix_metrics, mix_report, pkg)
    audio_tracks: List[Dict[str, Any]] = []
    audio_spec = (
        ("voice", "A1_Voice", "voice"),
        ("bgm", "A2_BGM", "bgm"),
        ("nat_sound", "A3_NatSound", "nat_sound"),
        ("sfx", "A4_SFX", "sfx"),
    )
    for stem_key, track_name, role_tag in audio_spec:
        stem_path = stems.get(stem_key)
        if stem_path is None or not stem_path.is_file():
            continue
        wav_sec = get_wav_duration_sec(stem_path)
        wav_frames = sec_to_frames(wav_sec, fps) if wav_sec > 0.0 else total_frames
        # 当实测音频与视频帧数一致或更长（误差 <= 1 帧或音频含尾余量）时，裁剪到 total_frames 保持 0 帧漂移；
        # 若音频物理短缺 > 1 帧，保留真实音频时长以便 verify_otio_roundtrip 如实检出不同步
        if wav_frames >= total_frames - 1:
            clip_dur_f = total_frames
        else:
            clip_dur_f = max(1, wav_frames)
        aref = external_reference(
            _relative_or_posix_url(stem_path, base_dir),
            max(wav_frames, clip_dur_f),
            rate,
            name=stem_path.name,
            metadata={"audio_role": role_tag, "source_wav_sec": round(wav_sec, 4)},
        )
        aclip = make_clip(
            f"{role_tag}_stem",
            aref,
            0,
            clip_dur_f,
            rate,
            metadata={
                "audio_role": role_tag,
                "source_file": stem_path.name,
                "source_wav_frames": int(wav_frames),
            },
        )
        audio_tracks.append(
            make_track(
                track_name,
                "Audio",
                [aclip],
                metadata={"audio_role": role_tag, "source_file": stem_path.name},
            )
        )

    # 3) 字幕与花字时间轴 Markers
    timeline_markers: List[Dict[str, Any]] = []
    sub_marker_count = 0
    for idx, row in enumerate(subs.get("entries") or [], start=1):
        if row.get("suppressed"):
            continue
        txt = str(row.get("text") or "").strip()
        if not txt:
            continue
        st_f = max(0, min(total_frames, sec_to_frames(float(row.get("start_sec") or 0.0), fps)))
        en_f = max(st_f, min(total_frames, sec_to_frames(float(row.get("end_sec") or 0.0), fps)))
        dur_f = max(1, en_f - st_f) if st_f < total_frames else 0
        if dur_f <= 0:
            continue
        timeline_markers.append(
            make_marker(
                f"SUB: {txt[:24]}",
                st_f,
                dur_f,
                rate,
                color="YELLOW",
                comment=txt,
                metadata={
                    "marker_kind": "subtitle",
                    "subtitle_id": str(row.get("id") or f"sub_{idx:03d}"),
                    "text": txt,
                    "keywords": list(row.get("keywords") or []),
                    "z_order": 40,
                },
            )
        )
        sub_marker_count += 1

    gfx_marker_count = 0
    for idx, el in enumerate(pkg.get("visual_elements") or [], start=1):
        label = str(el.get("text_or_asset") or el.get("text") or "").strip()
        if not label:
            continue
        st_f = max(0, min(total_frames, int(el.get("start_frame") or 0)))
        en_f = max(st_f, min(total_frames, int(el.get("end_frame") or 0)))
        dur_f = max(1, en_f - st_f) if st_f < total_frames else 0
        if dur_f <= 0:
            continue
        behind = _is_behind_person_item(el, layered_ranges_f, st_f, en_f)
        timeline_markers.append(
            make_marker(
                f"GFX: {label[:24]}",
                st_f,
                dur_f,
                rate,
                color="MAGENTA" if behind else "CYAN",
                comment=label,
                metadata={
                    "marker_kind": "graphics",
                    "element_id": str(el.get("id") or f"gfx_{idx:03d}"),
                    "kind": str(el.get("kind") or el.get("type") or ""),
                    "text": label,
                    "behind_person": behind,
                    "z_layer": "behind_person" if behind else str(el.get("z_layer") or "foreground"),
                    "z_order": 20 if behind else 35,
                },
            )
        )
        gfx_marker_count += 1

    ks_block = pkg.get("kinetic_stage") or {}
    if ks_block.get("enabled") and ks_block.get("items"):
        for idx, kit in enumerate(ks_block.get("items") or [], start=1):
            label = str(kit.get("text_or_asset") or "").strip()
            if not label:
                continue
            st_f = max(0, min(total_frames, sec_to_frames(float(kit.get("start_sec") or 0.0), fps)))
            en_f = max(st_f, min(total_frames, sec_to_frames(float(kit.get("end_sec") or 0.0), fps)))
            dur_f = max(1, en_f - st_f) if st_f < total_frames else 0
            if dur_f <= 0:
                continue
            behind = _is_behind_person_item(kit, layered_ranges_f, st_f, en_f)
            timeline_markers.append(
                make_marker(
                    f"STAGE: {label[:24]}",
                    st_f,
                    dur_f,
                    rate,
                    color="MAGENTA" if behind else "CYAN",
                    comment=label,
                    metadata={
                        "marker_kind": "kinetic_stage",
                        "variant": str(kit.get("variant") or ""),
                        "text": label,
                        "behind_person": behind,
                        "z_layer": "behind_person" if behind else str(kit.get("z_layer") or "foreground"),
                        "z_order": 20 if behind else 35,
                    },
                )
            )
            gfx_marker_count += 1

    timeline_markers.sort(key=lambda m: (float(m["marked_range"]["start_time"]["value"]), m["name"]))

    return {
        "OTIO_SCHEMA": "Timeline.1",
        "metadata": {
            "svs_otio_version": "1.0",
            "style_id": style_id,
            "fps": rate,
            "canvas": {"width": CANVAS_WIDTH, "height": CANVAS_HEIGHT},
            "total_frames": int(total_frames),
            "total_duration_sec": round(total_frames / rate, 4),
            "layered_cutout_clips": layered_clip_count,
            "motion_overlay_clips": motion_overlay_clip_count,
            "markers_summary": {
                "subtitle_markers": sub_marker_count,
                "graphics_markers": gfx_marker_count,
            },
        },
        "name": name,
        "global_start_time": rational_time(0.0, rate),
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "metadata": {},
            "name": "tracks",
            "source_range": None,
            "effects": [],
            "markers": timeline_markers,
            "enabled": True,
            "children": video_tracks + audio_tracks,
        },
    }


# --------------------------------------------------------------------------- #
# 往返校验（时间轴总长与音画同步误差 < 1 帧）
# --------------------------------------------------------------------------- #


def _rt_to_seconds(rt: Any) -> Optional[Tuple[float, float]]:
    if not isinstance(rt, dict) or rt.get("OTIO_SCHEMA") != "RationalTime.1":
        return None
    try:
        rate = float(rt["rate"])
        val = float(rt["value"])
    except (KeyError, TypeError, ValueError):
        return None
    if rate <= 0.0:
        return None
    return val / rate, rate


def verify_otio_roundtrip(
    otio_source: Union[str, Path, Dict[str, Any]],
    *,
    expected_duration_sec: Optional[float] = None,
    fps: Optional[float] = None,
    max_drift_frames: float = 1.0,
) -> Dict[str, Any]:
    """往返解析并核验 `.otio` 工程：Schema 完整性、多视频/音轨总时长与音画同步误差 `< 1 帧`。"""
    errors: List[str] = []
    if isinstance(otio_source, (str, Path)):
        p = Path(otio_source)
        if not p.is_file():
            return {"ok": False, "errors": [f"OTIO 文件不存在: {p}"]}
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "errors": [f"OTIO JSON 解析失败: {exc}"]}
    elif isinstance(otio_source, dict):
        doc = otio_source
    else:
        return {"ok": False, "errors": ["无效的 OTIO 输入类型"]}

    if doc.get("OTIO_SCHEMA") != "Timeline.1":
        errors.append(f"顶层 OTIO_SCHEMA 非 Timeline.1: {doc.get('OTIO_SCHEMA')!r}")

    gst = _rt_to_seconds(doc.get("global_start_time"))
    if gst is None:
        errors.append("缺少合法 global_start_time (RationalTime.1)")
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    eff_fps = float(fps or (gst[1] if gst else 0.0) or meta.get("fps") or DEFAULT_FPS)
    if eff_fps <= 0.0:
        eff_fps = float(DEFAULT_FPS)

    tracks_stack = doc.get("tracks")
    if not isinstance(tracks_stack, dict) or tracks_stack.get("OTIO_SCHEMA") != "Stack.1":
        return {"ok": False, "errors": errors + ["缺少合法 tracks Stack.1 节点"]}

    children = tracks_stack.get("children") or []
    video_durs: Dict[str, float] = {}
    audio_durs: Dict[str, float] = {}
    has_layered_track = False
    has_motion_overlays_track = False
    has_nat_sound_track = False
    v1_intervals: Dict[str, Tuple[float, float]] = {}
    v2_intervals: Dict[str, Tuple[float, float]] = {}

    for t_idx, trk in enumerate(children):
        if not isinstance(trk, dict) or trk.get("OTIO_SCHEMA") != "Track.1":
            errors.append(f"轨道 #{t_idx} 的 OTIO_SCHEMA 非 Track.1")
            continue
        t_name = str(trk.get("name") or f"track_{t_idx}")
        t_kind = str(trk.get("kind") or "")
        t_meta = trk.get("metadata") if isinstance(trk.get("metadata"), dict) else {}
        if t_kind not in ("Video", "Audio"):
            errors.append(f"轨道 {t_name} 的 kind 非 Video/Audio: {t_kind!r}")
            continue
        if t_meta.get("track_role") == "layered_cutout_fg" or t_name == "V2_Layered_Cutout_FG":
            has_layered_track = True
        if t_meta.get("track_role") == "motion_overlays" or t_name.startswith("V2_MotionOverlays"):
            has_motion_overlays_track = True
        if t_meta.get("audio_role") == "nat_sound" or t_name == "A3_NatSound":
            has_nat_sound_track = True

        t_cursor_sec = 0.0
        for c_idx, item in enumerate(trk.get("children") or []):
            schema = item.get("OTIO_SCHEMA") if isinstance(item, dict) else None
            if schema not in ("Clip.2", "Gap.1"):
                errors.append(f"轨道 {t_name} 子项 #{c_idx} 的 OTIO_SCHEMA 非法: {schema!r}")
                continue
            sr_obj = item.get("source_range")
            if not isinstance(sr_obj, dict) or sr_obj.get("OTIO_SCHEMA") != "TimeRange.1":
                errors.append(f"轨道 {t_name} 子项 #{c_idx} 缺少合法 source_range (TimeRange.1)")
                continue
            dur_pair = _rt_to_seconds(sr_obj.get("duration"))
            st_pair = _rt_to_seconds(sr_obj.get("start_time"))
            if dur_pair is None or st_pair is None or dur_pair[0] < 0.0:
                errors.append(f"轨道 {t_name} 子项 #{c_idx} 的 RationalTime 非法")
                continue
            if schema == "Clip.2":
                mrefs = item.get("media_references") if isinstance(item.get("media_references"), dict) else {}
                akey = str(item.get("active_media_reference_key") or "DEFAULT_MEDIA")
                ref = mrefs.get(akey)
                if not isinstance(ref, dict) or ref.get("OTIO_SCHEMA") != "ExternalReference.1" or not str(ref.get("target_url") or "").strip():
                    errors.append(f"轨道 {t_name} Clip {item.get('name')} 缺少合法 ExternalReference.1 target_url")
                c_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                cid_m = str(c_meta.get("clip_id") or "")
                if cid_m:
                    if t_name == "V1_Main":
                        v1_intervals[cid_m] = (t_cursor_sec, t_cursor_sec + dur_pair[0])
                    elif t_name == "V2_Layered_Cutout_FG":
                        v2_intervals[cid_m] = (t_cursor_sec, t_cursor_sec + dur_pair[0])
            t_cursor_sec += dur_pair[0]

        if t_kind == "Video":
            video_durs[t_name] = round(t_cursor_sec, 6)
        else:
            audio_durs[t_name] = round(t_cursor_sec, 6)

    if not video_durs:
        errors.append("时间线缺少任何 Video 轨")

    v_main_dur = next(iter(video_durs.values()), 0.0)
    if v_main_dur <= 0.0:
        errors.append("主视频轨总时长为 0")

    # 校验所有叠加视频轨与主视频轨时长一致
    for vname, vdur in video_durs.items():
        v_drift_f = abs(vdur - v_main_dur) * eff_fps
        if v_drift_f >= max_drift_frames:
            errors.append(f"视频轨 {vname} 时长 {vdur:.4f}s 与主轨 {v_main_dur:.4f}s 偏差 {v_drift_f:.2f} 帧 (>= {max_drift_frames})")

    # 校验分层前景与底图起止帧精确咬合
    for cid_m, (fg_s, fg_e) in v2_intervals.items():
        if cid_m in v1_intervals:
            bg_s, bg_e = v1_intervals[cid_m]
            if abs(fg_s - bg_s) * eff_fps >= max_drift_frames or abs(fg_e - bg_e) * eff_fps >= max_drift_frames:
                errors.append(f"分层镜头 {cid_m} 前景 [{fg_s:.3f},{fg_e:.3f}] 与底图 [{bg_s:.3f},{bg_e:.3f}] 错位 >= 1 帧")

    # 校验总时长偏差
    exp_dur = (
        float(expected_duration_sec)
        if expected_duration_sec is not None
        else (float(meta["total_duration_sec"]) if meta.get("total_duration_sec") is not None else v_main_dur)
    )
    dur_drift_sec = abs(v_main_dur - exp_dur)
    dur_drift_frames = dur_drift_sec * eff_fps
    if dur_drift_frames >= max_drift_frames:
        errors.append(f"时间线总时长 {v_main_dur:.4f}s 与预期 {exp_dur:.4f}s 偏差 {dur_drift_frames:.2f} 帧 (>= {max_drift_frames})")

    # 校验每条独立音轨与视频主轨的音画同步误差 < 1 帧
    av_drift_sec = 0.0
    for aname, adur in audio_durs.items():
        d_s = abs(adur - v_main_dur)
        if d_s > av_drift_sec:
            av_drift_sec = d_s
        d_f = d_s * eff_fps
        if d_f >= max_drift_frames:
            errors.append(f"音轨 {aname} 时长 {adur:.4f}s 与主视频轨 {v_main_dur:.4f}s 同步误差 {d_f:.2f} 帧 (>= {max_drift_frames})")
    av_drift_frames = av_drift_sec * eff_fps

    # 校验 Markers 合法性
    markers = list(tracks_stack.get("markers") or [])
    for m_idx, mk in enumerate(markers):
        if not isinstance(mk, dict) or mk.get("OTIO_SCHEMA") != "Marker.2":
            errors.append(f"Marker #{m_idx} 的 OTIO_SCHEMA 非 Marker.2")
            continue
        mr = mk.get("marked_range")
        if not isinstance(mr, dict) or mr.get("OTIO_SCHEMA") != "TimeRange.1":
            errors.append(f"Marker #{m_idx} 缺少合法 marked_range")
            continue
        ms = _rt_to_seconds(mr.get("start_time"))
        md = _rt_to_seconds(mr.get("duration"))
        if ms is None or md is None or ms[0] < -1e-4 or md[0] < 0.0:
            errors.append(f"Marker #{m_idx} 时间范围非法")
        elif ms[0] > v_main_dur + (1.0 / eff_fps):
            errors.append(f"Marker #{m_idx} 起点 {ms[0]:.3f}s 超出视频总长 {v_main_dur:.3f}s")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "fps": eff_fps,
        "video_track_count": len(video_durs),
        "audio_track_count": len(audio_durs),
        "marker_count": len(markers),
        "video_duration_sec": round(v_main_dur, 4),
        "expected_duration_sec": round(exp_dur, 4),
        "duration_drift_frames": round(dur_drift_frames, 4),
        "av_sync_drift_sec": round(av_drift_sec, 6),
        "av_sync_drift_frames": round(av_drift_frames, 4),
        "track_durations_sec": {**video_durs, **audio_durs},
        "has_layered_cutout_track": has_layered_track,
        "has_motion_overlays_track": has_motion_overlays_track,
        "has_nat_sound_track": has_nat_sound_track,
    }


def export_otio_timeline(
    pipeline_dir: Path,
    out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """写出 `.otio` 工程文件、自动执行 `verify_otio_roundtrip()` 校验并落盘状态回执。"""
    pipeline_dir = Path(pipeline_dir).resolve()
    target = Path(out_path).resolve() if out_path else (pipeline_dir / "timeline.otio")
    target.parent.mkdir(parents=True, exist_ok=True)

    timeline = build_otio_timeline(pipeline_dir, out_dir=target.parent)
    write_json(target, timeline)

    edl = read_json(pipeline_dir / "04_edl.json")
    fps = float(edl.get("fps") or DEFAULT_FPS)
    exp_dur = (
        float(edl["total_frames"]) / fps
        if edl.get("total_frames")
        else float(edl.get("total_duration_sec") or 0.0)
    )
    rt = verify_otio_roundtrip(target, expected_duration_sec=exp_dur, fps=fps)

    status = {
        "status": "success" if rt["ok"] else "failed",
        "export_kind": "opentimelineio_timeline_v1",
        "otio_path": str(target),
        "fps": fps,
        "counts": {
            "video_tracks": rt["video_track_count"],
            "audio_tracks": rt["audio_track_count"],
            "markers": rt["marker_count"],
        },
        "has_layered_cutout_track": rt["has_layered_cutout_track"],
        "has_motion_overlays_track": rt["has_motion_overlays_track"],
        "has_nat_sound_track": rt["has_nat_sound_track"],
        "roundtrip_verification": rt,
        "message": (
            f"OTIO 工程导出成功：{rt['video_track_count']} 条视频轨 / {rt['audio_track_count']} 条音轨 / "
            f"{rt['marker_count']} 个时间轴标记（音画误差 {rt['av_sync_drift_frames']:.3f} 帧）"
            if rt["ok"]
            else f"OTIO 往返校验未通过：{'; '.join(rt['errors'])}"
        ),
    }
    write_json(pipeline_dir / "otio_export_status.json", status)
    print(f"[otio] {status['message']} -> {target}")
    return status


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="导出 OpenTimelineIO (Timeline.1) 多轨工程文件")
    parser.add_argument("--pipeline-dir", required=True, type=Path)
    parser.add_argument("--out", default=None, type=Path, help="输出 .otio 路径（默认 <pipeline>/timeline.otio）")
    args = parser.parse_args()
    res = export_otio_timeline(args.pipeline_dir, args.out)
    if res["status"] != "success":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
