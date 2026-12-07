#!/usr/bin/env python3
"""Wave 0.1 回归测试：单一视觉真源四端零漂移、Playbook 完整性、旁路封堵与 style_lock 双模式门禁。"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
ASSETS = ROOT / "short-video-studio" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import apply_style_spectrum  # noqa: E402
import common  # noqa: E402
import step5_subtitles  # noqa: E402
import step7_color_grade  # noqa: E402
import style_lock  # noqa: E402
import style_visual_truth  # noqa: E402

STYLE_IDS = tuple(f"style_{i:02d}" for i in range(1, 25))
BG_BOX_STYLES = frozenset({"style_02", "style_08", "style_17"})
NO_SHADOW_STYLES = frozenset({"style_08"})
CUTOUT_STYLES = frozenset({
    "style_01", "style_02", "style_03", "style_05", "style_07", "style_09",
    "style_10", "style_11", "style_12", "style_13", "style_14", "style_16",
    "style_18", "style_19", "style_21", "style_22", "style_23", "style_24",
})
STYLE_LOCK_SCRIPT = SCRIPTS / "style_lock.py"
PRIVACY_PATH_RE = re.compile(r"/(?:U" + r"sers|h" + r"ome)/[A-Za-z0-9._-]+")
FULL_CUTOUT_CLOSING = "（人满屏叠在满屏副镜上，抠不抠看不出窗，只是把原背景换掉）"


def _hex_to_ass_bgr(hex_rgb: str) -> str:
    h = str(hex_rgb or "").strip().lstrip("#").upper()
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}"


def _seed_pipeline(pdir: Path, style_id: str, *, duration_sec: float = 15.0) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    frames = int(round(duration_sec * 30))
    common.write_json(pdir / "03_audio_events.json", {
        "locked_duration_sec": duration_sec,
        "locked_duration_frames": frames,
        "sentences": [
            {
                "id": "sent_001",
                "text": "先把单一视觉真源和风格锁完全对齐",
                "start_sec": 0.2,
                "end_sec": min(duration_sec - 0.2, 4.0),
                "keywords": ["视觉真源", "风格锁"],
            },
        ],
        "events": [],
    })
    common.write_json(pdir / "04_edl.json", {
        "style_id": style_id,
        "fps": 30,
        "total_duration_sec": duration_sec,
        "total_frames": frames,
        "clips": [
            {
                "clip_id": "clip_001",
                "track_role": "a_roll",
                "media_path": "a1.mp4",
                "source_in_sec": 0.0,
                "source_out_sec": duration_sec,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": duration_sec,
                "timeline_in_frame": 0,
                "timeline_out_frame": frames,
                "duration_sec": duration_sec,
            }
        ],
    })
    common.write_json(pdir / "03b_director_plan.json", {
        "style_id": style_id,
        "native_style_mode": True,
        "acts": [],
    })


class W0SingleSourceTruthTests(unittest.TestCase):
    """验收维度 1：24 套风格四端零漂移（templates / library / visual_truth / playbooks + forensic 真值）。"""

    def test_24_styles_four_way_zero_drift(self) -> None:
        templates = common.load_subtitle_templates()
        lib_doc = common.read_json(ASSETS / "style_spectrum" / "style_spectrum_library.json")
        lib_styles = {s["style_id"]: s for s in lib_doc["styles"]}
        pb_doc = common.read_json(ASSETS / "style_spectrum" / "style_playbooks.json")
        pb_styles = pb_doc["styles"]

        self.assertEqual(set(STYLE_IDS), set(lib_styles.keys()))
        self.assertEqual(set(STYLE_IDS), set(pb_styles.keys()))
        self.assertEqual(set(STYLE_IDS), set(style_visual_truth.STYLE_VISUAL_TRUTH.keys()))

        for sid in STYLE_IDS:
            tpl = templates[sid]
            sub_spec = lib_styles[sid]["subtitle_spec"]
            pb_tp = pb_styles[sid]["typography_and_palette"]
            vt_patch = style_visual_truth.get_visual_truth(sid).get("subtitle_patch")

            # 1) style_visual_truth.py 严禁任何字幕旁路补丁或假描边注入
            self.assertEqual(vt_patch, {}, f"{sid} style_visual_truth.subtitle_patch 必须为空字典")

            # 2) templates.json vs style_spectrum_library.json 严格零漂移
            self.assertEqual(tpl["stroke_mode"], "none", sid)
            self.assertEqual(int(tpl["stroke_width"]), 0, sid)
            self.assertEqual(sub_spec["stroke_mode"], "none", sid)
            self.assertEqual(int(sub_spec["stroke_width"]), 0, sid)
            self.assertEqual(bool(tpl["shadow"]), sid not in NO_SHADOW_STYLES, sid)
            self.assertEqual(bool(tpl["shadow"]), bool(sub_spec["shadow"]), sid)
            self.assertEqual(tpl["shadow_color"], sub_spec["shadow_color"], sid)
            self.assertEqual(tpl["shadow_offset"], sub_spec["shadow_offset"], sid)
            self.assertAlmostEqual(float(tpl["shadow_blur_px"]), float(sub_spec["shadow_blur_px"]), places=2, msg=sid)
            self.assertEqual(tpl["primary_color"].upper(), sub_spec["primary_color"].upper(), sid)
            self.assertEqual(tpl["keyword_color"].upper(), sub_spec["keyword_color"].upper(), sid)

            expect_bg = "#000000B2" if sid in BG_BOX_STYLES else "#00000000"
            expect_shape = "square" if sid in BG_BOX_STYLES else "none"
            self.assertEqual(tpl["bg_box_color"].upper(), expect_bg, sid)
            self.assertEqual(tpl["bg_shape"], expect_shape, sid)
            self.assertEqual(sub_spec["bg_box_color"].upper(), expect_bg, sid)
            self.assertEqual(sub_spec["bg_shape"], expect_shape, sid)

            # 3) templates.json 的 ass_style 同样零残留描边且与字号/关键词色/阴影一致
            ass_parts = [p.strip() for p in str(tpl["ass_style"]).split(",")]
            self.assertEqual(len(ass_parts), 23, sid)
            self.assertEqual(ass_parts[2], str(tpl["font_size"]), f"{sid} ass_style Fontsize 未对齐")
            self.assertEqual(ass_parts[3].upper(), _hex_to_ass_bgr(tpl["primary_color"]), sid)
            self.assertEqual(ass_parts[4].upper(), _hex_to_ass_bgr(tpl["keyword_color"]), sid)
            self.assertEqual(ass_parts[16], "0", f"{sid} ass_style Outline 必须为 0")
            if sid in NO_SHADOW_STYLES:
                self.assertEqual(ass_parts[17], "0", f"{sid} 无阴影，ass_style Shadow 必须为 0")
            else:
                self.assertGreater(int(ass_parts[17]), 0, f"{sid} 有阴影，ass_style Shadow 必须 > 0")

            # 4) style_playbooks.json 与 templates.json 100% 对齐
            self.assertEqual(pb_tp["primary_color"].upper(), tpl["primary_color"].upper(), sid)
            self.assertEqual(pb_tp["keyword_color"].upper(), tpl["keyword_color"].upper(), sid)
            self.assertEqual(pb_tp["stroke_mode"], "none", sid)
            self.assertEqual(int(pb_tp["stroke_width"]), 0, sid)
            self.assertEqual(pb_tp["stroke_color"].upper(), "#00000000", sid)
            self.assertEqual(bool(pb_tp["shadow"]), bool(tpl["shadow"]), sid)
            self.assertEqual(pb_tp["shadow_color"].upper(), tpl["shadow_color"].upper(), sid)
            self.assertEqual(pb_tp["shadow_offset"], tpl["shadow_offset"], sid)
            self.assertAlmostEqual(float(pb_tp["shadow_blur_px"]), float(tpl["shadow_blur_px"]), places=2, msg=sid)
            self.assertEqual(pb_tp["bg_box_color"].upper(), expect_bg, sid)
            self.assertEqual(pb_tp["bg_shape"], expect_shape, sid)
            if sid in BG_BOX_STYLES:
                self.assertIn("#000000B2", str(pb_tp["bg_slab"]).upper(), sid)
            else:
                self.assertEqual(pb_tp["bg_slab"], "none", sid)

            # 5) 资产级与深层 DNA 体检全绿
            self.assertTrue(style_lock.audit_assets(sid)["ok"], sid)
            self.assertTrue(style_lock.check_style_dna_integrity(sid)["ok"], sid)

        # 若仓库含解密真值文件，核对全局实测口径与（若 style_sources.json 存在）24 套逐项一致
        truth_p = ROOT / "forensic" / "text_style_truth.json"
        if truth_p.is_file():
            truth_doc = common.read_json(truth_p)
            all_styles = truth_doc.get("all_styles") or {}
            self.assertGreaterEqual(int(all_styles.get("projects") or 0), 24)
            self.assertLess(float(all_styles.get("real_stroke_ratio") or 1.0), 0.1)
            src_p = ROOT / "forensic" / "style_sources.json"
            if src_p.is_file():
                projects = truth_doc.get("projects") or {}
                srcs = (common.read_json(src_p) or {}).get("styles") or {}
                checked = 0
                for sid, src in sorted(srcs.items()):
                    draft = src if isinstance(src, str) else src.get("draft")
                    tr = projects.get(draft or "") or projects.get(common.truth_project_key(draft or ""))
                    if not tr or "error" in tr or sid not in templates:
                        continue
                    checked += 1
                    self.assertEqual(templates[sid]["stroke_mode"], tr["stroke_mode"], sid)
                    self.assertEqual(bool(templates[sid]["shadow"]), bool((tr.get("shadow") or {}).get("enabled")), sid)
                self.assertGreaterEqual(checked, 20)


class W0PlaybooksIntegrityTests(unittest.TestCase):
    """验收维度 2：单源 style_playbooks.json（及可选 playbooks/*.md）无截断乱句、无描边/底框冲突且零隐私路径泄漏。"""

    def test_24_playbooks_no_truncation_no_fake_stroke_no_bg_conflict(self) -> None:
        templates = common.load_subtitle_templates()
        pb_dir = ASSETS / "style_spectrum" / "playbooks"
        pb_json_p = ASSETS / "style_spectrum" / "style_playbooks.json"
        pb_json_txt = pb_json_p.read_text(encoding="utf-8")

        self.assertNotIn("...", pb_json_txt, "style_playbooks.json 不应存在省略号截断")
        self.assertNotIn("抠不...", pb_json_txt)
        self.assertIsNone(PRIVACY_PATH_RE.search(pb_json_txt), "style_playbooks.json 存在路径隐私泄漏")

        pb_doc = json.loads(pb_json_txt)
        for sid in STYLE_IDS:
            entry = pb_doc["styles"][sid]
            typo = entry["typography_and_palette"]
            tpl = templates[sid]
            self.assertEqual(int(typo.get("stroke_width", 0)), 0, f"{sid} stroke_width 必须为 0")
            self.assertEqual(typo["primary_color"], tpl["primary_color"], sid)
            self.assertEqual(typo["keyword_color"], tpl["keyword_color"], sid)

            cutout_json = entry["packaging_and_visual_grammar"]["cutout_rule"]
            if sid in CUTOUT_STYLES:
                self.assertIn(FULL_CUTOUT_CLOSING, cutout_json, f"{sid} JSON 缺少完整抠像说明句")

            md_p = pb_dir / f"{sid}.md"
            if md_p.is_file():
                txt = md_p.read_text(encoding="utf-8")
                self.assertNotIn("...", txt, f"{sid}.md 仍存在截断省略号")
                self.assertNotIn("抠不...", txt, f"{sid}.md 仍存在抠像截断残句")
                self.assertIsNone(PRIVACY_PATH_RE.search(txt), f"{sid}.md 存在路径隐私泄漏")
                if sid in CUTOUT_STYLES:
                    self.assertIn(FULL_CUTOUT_CLOSING, txt, f"{sid}.md 缺少完整抠像说明句")
                palette_lines = [ln for ln in txt.splitlines() if ln.startswith("- **唯一色盘**：")]
                self.assertEqual(len(palette_lines), 1, f"{sid}.md 唯一色盘行应唯一")
                pline = palette_lines[0]
                self.assertNotRegex(pline, r"描边\s*`#", f"{sid}.md 色盘行仍误标有色描边: {pline}")
                self.assertIn("stroke_width=0", pline, f"{sid}.md 色盘行必须标明无描边: {pline}")
                self.assertIn(f"主字 `{tpl['primary_color']}`", pline, sid)
                self.assertIn(f"核心高光 `{tpl['keyword_color']}`", pline, sid)
                if sid in NO_SHADOW_STYLES:
                    self.assertIn("shadow=false", pline, f"{sid}.md 必须标明无阴影: {pline}")
                else:
                    self.assertIn(f"阴影 `{tpl['shadow_color']}`", pline, f"{sid}.md 阴影色与真值不符: {pline}")
                if sid in BG_BOX_STYLES:
                    self.assertIn("`#000000B2`", pline, f"{sid}.md 应标明实测方角底框 #000000B2: {pline}")
                else:
                    self.assertIn("底框 无（`#00000000`）", pline, f"{sid}.md 无底框风格不应虚构底框: {pline}")


class W0BypassRemovalAndTamperGateTests(unittest.TestCase):
    """验收维度 3：旁路覆写彻底废除，step5 输出与渲染解析 100% 一致，篡改或残留旁路必 FAIL。"""

    def test_step5_and_resolve_render_template_zero_bypass(self) -> None:
        lib = apply_style_spectrum.load_library()
        templates = common.load_subtitle_templates()

        for sid in ("style_01", "style_08", "style_11", "style_15", "style_17"):
            entry = apply_style_spectrum.get_style_entry(lib, sid)
            track = str(entry.get("recommended_track") or "store")
            with tempfile.TemporaryDirectory() as td:
                pdir = Path(td) / "pipeline"
                _seed_pipeline(pdir, sid, duration_sec=15.0)
                apply_style_spectrum.apply_to_pipeline(lib, sid, pdir)
                subs = step5_subtitles.run_step5(pdir, track=track, template_id=sid)

                self.assertNotIn("truth_subtitle_patch", subs, sid)
                self.assertEqual(subs["template_config"], templates[sid], sid)

                for dur in (4.0, 15.0):
                    resolved = common.resolve_render_subtitle_template(
                        subs, {"style_id": sid}, templates, sid, exact_dur=dur,
                    )
                    self.assertEqual(resolved, subs["template_config"], (sid, dur))
                    self.assertEqual(int(resolved.get("stroke_width") or 0), 0, (sid, dur))

                # 即使旧文件/外部人为塞入 truth_subtitle_patch，resolve_render_subtitle_template 也绝不生效
                forged_subs = copy.deepcopy(subs)
                forged_subs["truth_subtitle_patch"] = {
                    "stroke_width": 4,
                    "stroke_color": "#0A0A0A",
                    "keyword_color": "#00FF00",
                    "font_size": 42,
                }
                resolved_forged = common.resolve_render_subtitle_template(
                    forged_subs, {"style_id": sid}, templates, sid, exact_dur=15.0,
                )
                self.assertEqual(resolved_forged, templates[sid], f"{sid} 伪造旁路补丁不得生效")

                # style_lock 直接拦截残留的 truth_subtitle_patch（两种模式皆 FAIL）
                common.write_json(pdir / "05_subtitles.json", forged_subs)
                for mode in ("replica", "editorial"):
                    rep_forged = style_lock.audit_pipeline(pdir, creative_mode=mode)
                    self.assertFalse(rep_forged["ok"], (sid, mode))
                    fields = {d["field"] for d in rep_forged["deviations"]}
                    self.assertIn("subtitles.truth_subtitle_patch", fields, (sid, mode))

    def test_tampering_template_config_or_visual_truth_triggers_fail(self) -> None:
        lib = apply_style_spectrum.load_library()
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "pipeline"
            _seed_pipeline(pdir, "style_01", duration_sec=15.0)
            apply_style_spectrum.apply_to_pipeline(lib, "style_01", pdir)
            subs = step5_subtitles.run_step5(pdir, track="store", template_id="style_01")
            step7_color_grade.run_step7(pdir, track="store", style_id="style_01")

            self.assertTrue(style_lock.audit_pipeline(pdir, creative_mode="replica")["ok"])
            self.assertTrue(style_lock.audit_pipeline(pdir, creative_mode="editorial")["ok"])

            # 篡改描边、阴影、安全区、字族等视觉 Design Token：两种模式都必须 FAIL
            mutated = copy.deepcopy(subs)
            mutated["template_config"]["stroke_width"] = 4
            mutated["template_config"]["stroke_mode"] = "heavy_black"
            mutated["template_config"]["safe_y_center"] = 1200
            mutated["template_config"]["source_font_family"] = "FakeFont"
            common.write_json(pdir / "05_subtitles.json", mutated)

            for mode in ("replica", "editorial"):
                rep = style_lock.audit_pipeline(pdir, creative_mode=mode)
                self.assertFalse(rep["ok"], mode)
                fields = {d["field"] for d in rep["deviations"]}
                self.assertTrue(
                    {"subtitles.stroke_width", "subtitles.stroke_mode", "subtitles.safe_y_center", "subtitles.source_font_family"}.issubset(fields),
                    (mode, fields),
                )

        # 若有人再次向 style_visual_truth 塞入违规 subtitle_patch，资产锁与 DNA 体检必须拦截
        with mock.patch.object(
            style_lock, "_visual_truth_subtitle_patch", return_value={"stroke_width": 4, "stroke_mode": "stroke"},
        ):
            asset_rep = style_lock.audit_assets("style_01", creative_mode="editorial")
            self.assertFalse(asset_rep["ok"])
            self.assertIn("visual_truth.subtitle_patch", {d["field"] for d in asset_rep["deviations"]})
            dna_rep = style_lock.check_style_dna_integrity("style_01")
            self.assertFalse(dna_rep["ok"])


class W0StyleLockCreativeModeTests(unittest.TestCase):
    """验收维度 4：style_lock 双模式 replica vs editorial（API、自动持久化读取与 CLI）。"""

    def _build_editorial_mutated_pipeline(self, root: Path, style_id: str = "style_01") -> Path:
        pdir = root / "pipeline"
        lib = apply_style_spectrum.load_library()
        _seed_pipeline(pdir, style_id, duration_sec=15.0)
        apply_style_spectrum.apply_to_pipeline(lib, style_id, pdir)
        step5_subtitles.run_step5(pdir, track="store", template_id=style_id)
        step7_color_grade.run_step7(pdir, track="store", style_id=style_id)

        # 修改叙事节奏项：镜长、B-roll 占比、花字/巨字数量、画中画与包装技法（但保持硬切与视觉 Design Tokens 不变）
        edl = common.read_json(pdir / "04_edl.json")
        edl["clips"][0]["duration_sec"] = 6.5
        edl["clips"][0]["timeline_out_sec"] = 6.5
        edl["clips"][0]["timeline_out_frame"] = 195
        common.write_json(pdir / "04_edl.json", edl)

        applied = common.read_json(pdir / "style_spectrum_applied.json")
        applied["broll_overlay_ratio_target"] = 0.15
        applied["packaging_techniques"] = dict(applied.get("packaging_techniques") or {}, giant_impact_count=1)
        applied["pip_composition_spec"] = {"mode": "custom_editorial_pip", "main": {"scale": 1.0}, "windows": []}
        applied["giant_text_spec"] = {"enabled": False, "count": 0}
        tp = dict(applied.get("transition_and_packaging") or {})
        tp["broll_overlay_ratio_target"] = 0.15
        tp["sfx_per_min_target"] = 2.0
        applied["transition_and_packaging"] = tp
        common.write_json(pdir / "style_spectrum_applied.json", applied)
        return pdir

    def test_replica_fails_but_editorial_passes_on_narrative_pacing_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_editorial_mutated_pipeline(Path(td), "style_01")

            # replica 模式维持 100% 硬锁：全部叙事节奏改动必须报 FAIL
            rep_replica = style_lock.audit_pipeline(pdir, creative_mode="replica")
            self.assertFalse(rep_replica["ok"], rep_replica)
            self.assertEqual(rep_replica["creative_mode"], "replica")
            replica_fields = {d["field"] for d in rep_replica["deviations"]}
            self.assertTrue(
                {
                    "applied.broll_overlay_ratio_target",
                    "applied.packaging_techniques",
                    "applied.pip_composition_spec",
                    "applied.giant_text_spec",
                    "applied.transition_and_packaging",
                }.issubset(replica_fields),
                replica_fields,
            )

            # editorial 模式放行叙事节奏项并清晰记录在 relaxed
            rep_editorial = style_lock.audit_pipeline(pdir, creative_mode="editorial")
            self.assertTrue(rep_editorial["ok"], rep_editorial)
            self.assertEqual(rep_editorial["creative_mode"], "editorial")
            self.assertEqual(rep_editorial["deviations"], [])
            relaxed_fields = {r["field"] for r in rep_editorial["relaxed"]}
            self.assertIn("applied.broll_overlay_ratio_target", relaxed_fields)
            self.assertIn("applied.packaging_techniques", relaxed_fields)

            # 蓝图巨字数量在 replica 拦截、editorial 放行
            bad_bps = copy.deepcopy(style_lock._blueprints())
            bad_bps["style_01"]["overlay_style"]["giant_count"] = 99
            with mock.patch.object(style_lock, "_blueprints", return_value=bad_bps):
                self.assertFalse(style_lock.audit_pipeline(pdir, creative_mode="replica")["ok"])
                rep_ed_bp = style_lock.audit_pipeline(pdir, creative_mode="editorial")
                self.assertTrue(rep_ed_bp["ok"], rep_ed_bp)
                self.assertIn(
                    "blueprint.overlay_style.giant_count",
                    {r["field"] for r in rep_ed_bp["relaxed"]},
                )
                self.assertFalse(style_lock.audit_assets("style_01", creative_mode="replica")["ok"])
                self.assertTrue(style_lock.audit_assets("style_01", creative_mode="editorial")["ok"])

    def test_editorial_still_blocks_visual_brand_design_tokens_and_lut_and_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_editorial_mutated_pipeline(Path(td), "style_01")

            # 1) 篡改 LUT：editorial 必 FAIL
            cp_p = pdir / "07_color_plan.json"
            cp_orig = common.read_json(cp_p)
            cp_bad = dict(cp_orig, lut_name="wrong_lut.cube")
            common.write_json(cp_p, cp_bad)
            rep_lut = style_lock.audit_pipeline(pdir, creative_mode="editorial")
            self.assertFalse(rep_lut["ok"])
            self.assertIn("color_and_lut.lut_file", {d["field"] for d in rep_lut["deviations"]})
            common.write_json(cp_p, cp_orig)

            # 2) 篡改硬切转场为叠化：editorial 必 FAIL
            app_p = pdir / "style_spectrum_applied.json"
            app_orig = common.read_json(app_p)
            app_bad_tr = copy.deepcopy(app_orig)
            app_bad_tr["transition_and_packaging"]["transitions"] = ["叠化"]
            common.write_json(app_p, app_bad_tr)
            rep_tr = style_lock.audit_pipeline(pdir, creative_mode="editorial")
            self.assertFalse(rep_tr["ok"])
            self.assertIn(
                "applied.transition_and_packaging.transitions",
                {d["field"] for d in rep_tr["deviations"]},
            )
            common.write_json(app_p, app_orig)

            # 3) 篡改字幕阴影规范：editorial 必 FAIL
            subs_p = pdir / "05_subtitles.json"
            subs_bad = common.read_json(subs_p)
            subs_bad["template_config"]["shadow"] = False
            common.write_json(subs_p, subs_bad)
            rep_shadow = style_lock.audit_pipeline(pdir, creative_mode="editorial")
            self.assertFalse(rep_shadow["ok"])
            self.assertIn("subtitles.shadow", {d["field"] for d in rep_shadow["deviations"]})

    def test_persisted_creative_mode_autoload_and_cli_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._build_editorial_mutated_pipeline(Path(td), "style_01")

            # 未持久化 creative_mode 时，不传参默认回退 replica（100% 向后兼容旧调用方）
            rep_default = style_lock.audit_pipeline(pdir)
            self.assertFalse(rep_default["ok"])
            self.assertEqual(rep_default["creative_mode"], "replica")

            # 持久化 creative_mode="editorial" 后，未传参调用（如 qa_inspector）自动闭环生效
            applied = common.read_json(pdir / "style_spectrum_applied.json")
            applied["creative_mode"] = "editorial"
            common.write_json(pdir / "style_spectrum_applied.json", applied)
            rep_auto = style_lock.audit_pipeline(pdir)
            self.assertTrue(rep_auto["ok"], rep_auto)
            self.assertEqual(rep_auto["creative_mode"], "editorial")

            # 显式传 creative_mode="replica" 覆盖持久化值，必须 FAIL
            rep_override = style_lock.audit_pipeline(pdir, creative_mode="replica")
            self.assertFalse(rep_override["ok"])
            self.assertEqual(rep_override["creative_mode"], "replica")

            # 非法模式抛出 ValueError
            with self.assertRaises(ValueError):
                style_lock.audit_pipeline(pdir, creative_mode="invalid_mode")

            # CLI 双模式端到端校验：--creative-mode replica 返回 3，--creative-mode editorial 返回 0
            r_rep = subprocess.run(
                [sys.executable, str(STYLE_LOCK_SCRIPT), "--pipeline-dir", str(pdir), "--creative-mode", "replica", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_rep.returncode, 3, r_rep.stdout + r_rep.stderr)
            p_rep = json.loads(r_rep.stdout)
            self.assertFalse(p_rep["ok"])
            self.assertEqual(p_rep["creative_mode"], "replica")

            r_ed = subprocess.run(
                [sys.executable, str(STYLE_LOCK_SCRIPT), "--pipeline-dir", str(pdir), "--creative-mode", "editorial", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_ed.returncode, 0, r_ed.stdout + r_ed.stderr)
            p_ed = json.loads(r_ed.stdout)
            self.assertTrue(p_ed["ok"])
            self.assertEqual(p_ed["creative_mode"], "editorial")

            # CLI 不传 --creative-mode 时读取 style_spectrum_applied.json 的 creative_mode="editorial"
            r_auto = subprocess.run(
                [sys.executable, str(STYLE_LOCK_SCRIPT), "--pipeline-dir", str(pdir), "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_auto.returncode, 0, r_auto.stdout + r_auto.stderr)
            p_auto = json.loads(r_auto.stdout)
            self.assertTrue(p_auto["ok"])
            self.assertEqual(p_auto["creative_mode"], "editorial")


if __name__ == "__main__":
    unittest.main()
