#!/usr/bin/env python3
"""全 24 套风格真源隔离（step5 -> step7 -> style_lock）及渲染/导出同源联合回归测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import apply_style_spectrum  # noqa: E402
import common  # noqa: E402
import export_hyperframes  # noqa: E402
import export_jianying  # noqa: E402
import render_mp4  # noqa: E402
import step5_subtitles  # noqa: E402
import step7_color_grade  # noqa: E402
import style_lock  # noqa: E402
import style_visual_truth  # noqa: E402


def _bgr_ass_color(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}&"


def _seed_minimal_pipeline(
    pdir: Path,
    style_id: str,
    *,
    duration_sec: float = 4.2,
    native_style_mode: bool = True,
) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    text = "先看清底层前提再谈方法落地"
    words = [
        {"word": "先", "start_sec": 0.2, "end_sec": 0.4, "is_keyword": False},
        {"word": "看清", "start_sec": 0.4, "end_sec": 0.8, "is_keyword": False},
        {"word": "底层", "start_sec": 0.8, "end_sec": 1.3, "is_keyword": False},
        {"word": "前提", "start_sec": 1.3, "end_sec": 1.9, "is_keyword": True},
        {"word": "再谈", "start_sec": 1.9, "end_sec": 2.4, "is_keyword": False},
        {"word": "方法", "start_sec": 2.4, "end_sec": 3.0, "is_keyword": True},
        {"word": "落地", "start_sec": 3.0, "end_sec": 3.8, "is_keyword": False},
    ]
    common.write_json(pdir / "03_audio_events.json", {
        "locked_duration_sec": duration_sec,
        "sentences": [
            {
                "id": "s1",
                "text": text,
                "start_sec": 0.2,
                "end_sec": 3.8,
                "keywords": ["前提", "方法"],
                "words": words,
            },
        ],
    })
    common.write_json(pdir / "03b_director_plan.json", {
        "style_id": style_id,
        "native_style_mode": native_style_mode,
        "acts": [],
    })
    common.write_json(pdir / "04_edl.json", {
        "style_id": style_id,
        "fps": 30,
        "total_duration_sec": duration_sec,
        "total_frames": int(round(duration_sec * 30)),
        "clips": [],
    })


class StyleLock24PipelineTests(unittest.TestCase):
    def test_all_24_styles_apply_step5_step7_pass_style_lock(self) -> None:
        lib = apply_style_spectrum.load_library()
        failures = {}
        for i in range(1, 25):
            sid = f"style_{i:02d}"
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td) / "pipeline"
                _seed_minimal_pipeline(pdir, sid, duration_sec=4.2)
                apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                step5_subtitles.run_step5(pdir, track=track, template_id=sid)
                step7_color_grade.run_step7(pdir, track=track, style_id=sid)
                rep = style_lock.audit_pipeline(pdir)
                if not rep["ok"] or rep["deviations"]:
                    failures[sid] = rep["deviations"]
        self.assertEqual(failures, {}, f"以下风格未通过 style_lock 联合门禁：{failures}")

    def test_template_config_isolation_and_truth_patch_application(self) -> None:
        lib = apply_style_spectrum.load_library()
        templates = common.load_subtitle_templates()

        for sid in ("style_01", "style_11", "style_15", "style_08", "style_03"):
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            expected_patch = dict(style_visual_truth.get_visual_truth(sid).get("subtitle_patch") or {})
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td) / "pipeline"
                _seed_minimal_pipeline(pdir, sid, duration_sec=4.2)
                apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                subs = step5_subtitles.run_step5(pdir, track=track, template_id=sid)

                self.assertEqual(subs["template_config"], templates[sid], sid)
                self.assertEqual(subs.get("truth_subtitle_patch"), expected_patch, sid)
                self.assertFalse(subs.get("kinetic_stage_suppressed"), sid)

                ass_txt = (pdir / "05_subtitles.ass").read_text(encoding="utf-8")
                patched_kw = expected_patch.get("keyword_color")
                if patched_kw:
                    self.assertIn(_bgr_ass_color(patched_kw), ass_txt, sid)
                    orig_kw = templates[sid]["keyword_color"]
                    if orig_kw.upper() != patched_kw.upper():
                        self.assertNotIn(_bgr_ass_color(orig_kw), ass_txt, sid)

                if sid == "style_15":
                    style_line = next(
                        ln for ln in ass_txt.splitlines() if ln.startswith("Style: Default,")
                    )
                    self.assertEqual(style_line.split(",")[2], "58")
                    render_tpl = {**templates[sid], **expected_patch}
                    first_entry = subs["entries"][0]
                    expected_bb, _ = step5_subtitles._compute_authoritative_subtitle_bbox(
                        first_entry["text"],
                        render_tpl,
                        subs["font_path"],
                        [],
                        keywords=first_entry.get("keywords"),
                    )
                    self.assertEqual(first_entry["final_bbox"], expected_bb)
                    unpatched_bb, _ = step5_subtitles._compute_authoritative_subtitle_bbox(
                        first_entry["text"],
                        templates[sid],
                        subs["font_path"],
                        [],
                        keywords=first_entry.get("keywords"),
                    )
                    self.assertLess(first_entry["final_bbox"]["h"], unpatched_bb["h"])

                if sid == "style_03":
                    self.assertFalse(any("display_lines" in e for e in subs["entries"]))

        # style_02 默认走 kinetic_stage，不应写入 truth_subtitle_patch，且模板隔离保持完整
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "pipeline"
            _seed_minimal_pipeline(pdir, "style_02", duration_sec=4.2, native_style_mode=False)
            apply_style_spectrum.apply_to_pipeline(lib, "style_02", pdir)
            subs02 = step5_subtitles.run_step5(pdir, track="creator", template_id="style_02")
            self.assertEqual(subs02["template_config"], templates["style_02"])
            self.assertNotIn("truth_subtitle_patch", subs02)

    def test_short_video_under_12s_render_and_exports_use_truth_subtitle_patch(self) -> None:
        lib = apply_style_spectrum.load_library()
        templates = common.load_subtitle_templates()

        for sid in ("style_01", "style_11", "style_15", "style_08"):
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            expected_patch = dict(style_visual_truth.get_visual_truth(sid).get("subtitle_patch") or {})
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td) / "pipeline"
                _seed_minimal_pipeline(pdir, sid, duration_sec=4.2)
                apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                subs = step5_subtitles.run_step5(pdir, track=track, template_id=sid)
                pkg = {"style_id": sid, "kinetic_stage": {"enabled": False}, "visual_elements": []}

                # <12s 短片也必须合并 truth_subtitle_patch，确保与 step5 final_bbox 100% 同源
                resolved_tpl = render_mp4.resolve_render_subtitle_template(
                    subs, pkg, templates, sid, exact_dur=4.2,
                )
                for k, v in expected_patch.items():
                    self.assertEqual(resolved_tpl.get(k), v, (sid, k))

                # kinetic_stage 启用时不叠加 patch
                resolved_ks = render_mp4.resolve_render_subtitle_template(
                    subs, {"style_id": sid, "kinetic_stage": {"enabled": True}}, templates, sid, exact_dur=15.0,
                )
                self.assertEqual(resolved_ks, templates[sid], sid)

                # export_hyperframes CSS 与 patch 一致
                css, _ = export_hyperframes._build_captions_track_html(
                    subs, templates, track_index=2, font_info=None, total_dur=4.2, pkg=pkg, style_id=sid,
                )
                self.assertIn(f"color: {expected_patch['keyword_color']};", css, sid)
                if "font_size" in expected_patch:
                    self.assertIn(f"font-size: {expected_patch['font_size']}px;", css, sid)
                if sid == "style_08":
                    self.assertIn(f"background: {expected_patch['bg_box_color']};", css)
                if sid == "style_01":
                    self.assertIn(f"-webkit-text-stroke: 8px {expected_patch['stroke_color']};", css)

                # export_jianying 必须与 render_mp4 真实生成的 sub_cache_key 100% 一致并直接命中缓存 PNG
                work_tmp = pdir / "_render_final"
                work_tmp.mkdir(parents=True, exist_ok=True)
                for sub_idx, sub_entry in enumerate(subs["entries"]):
                    sub_png_i = work_tmp / f"sub_{sub_idx:03d}.png"
                    _, _, sub_meta_i = render_mp4.render_subtitle_png_adaptive(
                        sub_entry, resolved_tpl, subs["font_path"], sub_png_i,
                    )
                    render_mp4.write_subtitle_cache_key(
                        work_tmp, sub_idx, sub_entry, resolved_tpl, subs["font_path"], sub_meta_i,
                    )
                first_sub = subs["entries"][0]
                sub_png = work_tmp / "sub_000.png"

                overlays_dir = pdir / "jy_overlays"
                with patch.object(
                    export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                ) as spy_render:
                    layers = export_jianying._prepare_static_overlay_layers(
                        pdir, overlays_dir, {"clips": []}, subs, pkg, {}, fps=30, total_frames=126,
                    )
                self.assertTrue(layers, sid)
                self.assertEqual(spy_render.call_count, 0, f"{sid} 应直接命中 render_mp4 字幕缓存")
                self.assertFalse((work_tmp / "jy_sub_001.png").exists(), sid)

                # 即使缺少 .meta.json，仅凭 7 键 .key 在标准场景下仍应精确命中
                for meta_f in work_tmp.glob("sub_*.meta.json"):
                    meta_f.unlink(missing_ok=True)
                with patch.object(
                    export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                ) as spy_no_meta:
                    export_jianying._prepare_static_overlay_layers(
                        pdir, overlays_dir, {"clips": []}, subs, pkg, {}, fps=30, total_frames=126,
                    )
                self.assertEqual(spy_no_meta.call_count, 0, f"{sid} 无 .meta.json 标准场景仍应命中")

                # 文本变更后缓存键必须失效重渲，绝不误复用旧缓存
                mutated_subs = json.loads(json.dumps(subs))
                mutated_subs["entries"][0]["text"] = "文本已修改触发缓存失效"
                with patch.object(
                    export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                ) as spy_miss:
                    export_jianying._prepare_static_overlay_layers(
                        pdir, overlays_dir, {"clips": []}, mutated_subs, pkg, {}, fps=30, total_frames=126,
                    )
                self.assertEqual(spy_miss.call_count, 1, f"{sid} 文本变更后必须重新渲染")

                if sid == "style_15":
                    # 亮底自适应触发增强/胶囊底托时，export_jianying 也必须同步感知 .meta.json 命中缓存
                    bright_strip = np.full((240, 1080, 3), 245, dtype=np.uint8)
                    _, _, bright_meta = render_mp4.render_subtitle_png_adaptive(
                        first_sub,
                        resolved_tpl,
                        subs["font_path"],
                        sub_png,
                        bg_strip=bright_strip,
                        bg_strip_y0=1320,
                        place_xy=lambda w, h: ((1080 - w) // 2, 1380),
                    )
                    self.assertTrue(
                        bright_meta["bg_pill_applied"]
                        or bright_meta["shadow_boost"] > 1.0
                        or bright_meta["stroke_extra"] > 0,
                        bright_meta,
                    )
                    render_mp4.write_subtitle_cache_key(
                        work_tmp, 0, first_sub, resolved_tpl, subs["font_path"], bright_meta,
                    )
                    with patch.object(
                        export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                    ) as spy_bright:
                        export_jianying._prepare_static_overlay_layers(
                            pdir, overlays_dir, {"clips": []}, subs, pkg, {}, fps=30, total_frames=126,
                        )
                    self.assertEqual(spy_bright.call_count, 0, "亮底自适应缓存应 100% 命中")

                    common.write_json(pdir / "04_edl.json", {
                        "style_id": sid,
                        "fps": 30,
                        "total_duration_sec": 4.2,
                        "total_frames": 126,
                        "clips": [{
                            "clip_id": "clip_001",
                            "track_role": "a_roll",
                            "timeline_in_frame": 0,
                            "timeline_out_frame": 126,
                        }],
                    })
                    clip_media_map = {
                        "clip_001": {
                            "asset_key": "a1",
                            "name": "a1",
                            "asset_dur_frames": 126,
                            "src_start_f": 0,
                            "rel_src": "media/video/a1.mp4",
                        }
                    }
                    fcpxml = export_jianying.build_fcpxml_tree(
                        pdir, "test_proj", layers, clip_media_map, {}, subs, pkg=pkg, exact_dur=4.2,
                    )
                    self.assertIn('fontSize="58"', fcpxml)
                    self.assertNotIn('fontSize="94"', fcpxml)

    def test_legacy_unpatched_duration_fallback_symmetric_across_all_outputs(self) -> None:
        lib = apply_style_spectrum.load_library()
        templates = common.load_subtitle_templates()

        for sid in ("style_15", "style_08"):
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            for dur in (4.0, 15.0):
                frames = int(round(dur * 30))
                with tempfile.TemporaryDirectory() as td:
                    pdir = Path(td) / "pipeline"
                    _seed_minimal_pipeline(pdir, sid, duration_sec=dur)
                    apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                    subs = step5_subtitles.run_step5(pdir, track=track, template_id=sid)
                    # 模拟旧产物：移除 truth_subtitle_patch
                    subs.pop("truth_subtitle_patch", None)
                    common.write_json(pdir / "05_subtitles.json", subs)
                    common.write_json(pdir / "04_edl.json", {
                        "style_id": sid,
                        "fps": 30,
                        "total_duration_sec": dur,
                        "total_frames": frames,
                        "clips": [{
                            "clip_id": "clip_001",
                            "track_role": "a_roll",
                            "timeline_in_frame": 0,
                            "timeline_out_frame": frames,
                        }],
                    })
                    pkg = {"style_id": sid, "kinetic_stage": {"enabled": False}, "visual_elements": []}

                    rm_tpl = render_mp4.resolve_render_subtitle_template(
                        subs, pkg, templates, sid, exact_dur=dur,
                    )
                    hf_css, _ = export_hyperframes._build_captions_track_html(
                        subs, templates, track_index=2, font_info=None, total_dur=dur, pkg=pkg, style_id=sid,
                    )
                    work_tmp = pdir / "_render_final"
                    work_tmp.mkdir(parents=True, exist_ok=True)
                    for sub_idx, sub_entry in enumerate(subs["entries"]):
                        _, _, sub_meta_i = render_mp4.render_subtitle_png_adaptive(
                            sub_entry, rm_tpl, subs["font_path"], work_tmp / f"sub_{sub_idx:03d}.png",
                        )
                        render_mp4.write_subtitle_cache_key(
                            work_tmp, sub_idx, sub_entry, rm_tpl, subs["font_path"], sub_meta_i,
                        )
                    with patch.object(
                        export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                    ) as spy_jy:
                        layers = export_jianying._prepare_static_overlay_layers(
                            pdir, pdir / "jy_overlays", {"clips": []}, subs, pkg, {}, fps=30, total_frames=frames,
                        )
                    self.assertEqual(spy_jy.call_count, 0, (sid, dur))

                    clip_media_map = {
                        "clip_001": {
                            "asset_key": "a1",
                            "name": "a1",
                            "asset_dur_frames": frames,
                            "src_start_f": 0,
                            "rel_src": "media/video/a1.mp4",
                        }
                    }
                    fcpxml = export_jianying.build_fcpxml_tree(
                        pdir, "legacy_proj", layers, clip_media_map, {}, subs, pkg=pkg, exact_dur=dur,
                    )

                    if sid == "style_15":
                        expected_fs = 58 if dur >= 12.0 else 94
                        self.assertEqual(rm_tpl["font_size"], expected_fs, dur)
                        self.assertIn(f"font-size: {expected_fs}px;", hf_css, dur)
                        self.assertIn(f'fontSize="{expected_fs}"', fcpxml, dur)
                    if sid == "style_08":
                        expected_bg = "#0F1116CC" if dur >= 12.0 else templates["style_08"]["bg_box_color"]
                        self.assertEqual(rm_tpl["bg_box_color"], expected_bg, dur)
                        self.assertIn(f"background: {expected_bg};", hf_css, dur)

    def test_kinetic_stage_enabled_suppresses_patch_at_all_four_consumers(self) -> None:
        lib = apply_style_spectrum.load_library()
        templates = common.load_subtitle_templates()

        for sid in ("style_01", "style_15"):
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td) / "pipeline"
                _seed_minimal_pipeline(pdir, sid, duration_sec=15.0)
                apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                subs = step5_subtitles.run_step5(pdir, track=track, template_id=sid)
                self.assertFalse(subs.get("kinetic_stage_suppressed"), sid)
                self.assertTrue(subs.get("truth_subtitle_patch"), sid)

                pkg = {"style_id": sid, "kinetic_stage": {"enabled": True}, "visual_elements": []}
                common.write_json(pdir / "06_packaging.json", pkg)
                common.write_json(pdir / "04_edl.json", {
                    "style_id": sid,
                    "fps": 30,
                    "total_duration_sec": 15.0,
                    "total_frames": 450,
                    "clips": [{
                        "clip_id": "clip_001",
                        "track_role": "a_roll",
                        "timeline_in_frame": 0,
                        "timeline_out_frame": 450,
                    }],
                })

                # 1. render_mp4
                rm_tpl = render_mp4.resolve_render_subtitle_template(
                    subs, pkg, templates, sid, exact_dur=15.0,
                )
                self.assertEqual(rm_tpl, templates[sid], sid)

                # 2. export_hyperframes
                hf_css, _ = export_hyperframes._build_captions_track_html(
                    subs, templates, track_index=2, font_info=None, total_dur=15.0, pkg=pkg, style_id=sid,
                )
                self.assertIn(f"color: {templates[sid]['keyword_color']};", hf_css, sid)
                self.assertIn(f"font-size: {templates[sid]['font_size']}px;", hf_css, sid)

                # 3. export_jianying._prepare_static_overlay_layers（用基线模板建缓存应精准命中）
                work_tmp = pdir / "_render_final"
                work_tmp.mkdir(parents=True, exist_ok=True)
                for sub_idx, sub_entry in enumerate(subs["entries"]):
                    _, _, sub_meta_i = render_mp4.render_subtitle_png_adaptive(
                        sub_entry, templates[sid], subs["font_path"], work_tmp / f"sub_{sub_idx:03d}.png",
                    )
                    render_mp4.write_subtitle_cache_key(
                        work_tmp, sub_idx, sub_entry, templates[sid], subs["font_path"], sub_meta_i,
                    )
                with patch.object(
                    export_jianying, "render_subtitle_png", wraps=export_jianying.render_subtitle_png
                ) as spy_jy:
                    layers = export_jianying._prepare_static_overlay_layers(
                        pdir, pdir / "jy_overlays", {"clips": []}, subs, pkg, {}, fps=30, total_frames=450,
                    )
                self.assertEqual(spy_jy.call_count, 0, sid)

                # 4. export_jianying.build_fcpxml_tree（即使未显式传 pkg 也应读盘上 06_packaging.json 保持一致）
                clip_media_map = {
                    "clip_001": {
                        "asset_key": "a1",
                        "name": "a1",
                        "asset_dur_frames": 450,
                        "src_start_f": 0,
                        "rel_src": "media/video/a1.mp4",
                    }
                }
                fcpxml = export_jianying.build_fcpxml_tree(
                    pdir, "ks_proj", layers, clip_media_map, {}, subs,
                )
                if sid == "style_15":
                    self.assertIn('fontSize="94"', fcpxml)
                    self.assertNotIn('fontSize="58"', fcpxml)

    def test_step5_infers_style_id_from_applied_when_template_omitted(self) -> None:
        lib = apply_style_spectrum.load_library()
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "pipeline"
            _seed_minimal_pipeline(pdir, "style_11", duration_sec=4.2)
            apply_style_spectrum.apply_to_pipeline(lib, "style_11", pdir)
            subs = step5_subtitles.run_step5(pdir, track="creator", template_id=None)
            self.assertEqual(subs["template_id"], "style_11")
            step7_color_grade.run_step7(pdir, track="creator", style_id="style_11")
            rep = style_lock.audit_pipeline(pdir)
            self.assertTrue(rep["ok"], rep)


if __name__ == "__main__":
    unittest.main()
