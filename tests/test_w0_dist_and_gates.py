#!/usr/bin/env python3
"""Wave 0 (W0.2 / W0.3 / W0.4) 回归测试：
1. W0.2：隔离部署目录（仅含 short-video-studio/、无 forensic/）下 treatment_policy 正常可用，
   优先加载包内 assets/style_spectrum/style_trigger_rules_visual.json，缺失回退 forensic/；
   install_skill 校验并完整拷贝可分发子资产。
2. W0.3：run_pipeline --creative-mode {editorial,replica}、--preset {quick,editorial,replica}
   解析与默认 editorial 音效/混音生效、replica 保持 legacy 契约，以及 style_lock 签名探测安全透传。
3. W0.4：workflow_guard record-audit 结构化回执与 approve_final() 硬门禁：
   缺回执、成片 SHA-256 不匹配、任一红线 False 或格式篡改均拒绝放行，5 红线全绿且 SHA 匹配时放行。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "short-video-studio"
SCRIPTS_DIR = SKILL_DIR / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import install_skill  # noqa: E402
import run_pipeline as RP  # noqa: E402
import step8_mix_audio  # noqa: E402
import treatment_policy as TP  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _sample_visual_rules_doc(tag: str = "bundled") -> dict:
    """构造与真实 style_trigger_rules_visual.json 结构一致的最小规则夹具。"""
    transition_sec = {
        "enabled": False,
        "default": "hard_cut",
        "mode": "any_of",
        "default_reason": "默认硬切：这套风格源草稿转场数 = 0",
        "conditions": [
            {
                "id": "user_explicit_whitelist",
                "required": False,
                "check": {"key": "user_explicit"},
                "reason": "用户显式放行转场：{value}",
            }
        ],
        "scope": {
            "allow": ["chapter_break", "user_explicit_whitelist"],
            "forbid": ["mid_sentence", "hook_first_3s"],
        },
        "limits": {"max_count": 0, "max_duration_sec": 0.5},
        "evidence": {"truth_transition_count": 0},
    }
    cutout_on = {
        "enabled": True,
        "default": "conditional",
        "conditions": [
            {
                "id": "style_has_cutout_truth",
                "required": True,
                "check": {"key": "style_truth_positive", "value": 7},
                "reason": "这套风格真值 0 段抠像",
            },
            {
                "id": "on_person_layer",
                "required": True,
                "check": {"key": "track_role_in", "allow": ["a_roll"]},
                "reason": "这一层是 {value}（不是口播真人层）",
            },
            {
                "id": "no_display_object",
                "required": True,
                "check": {"key": "no_display_terms", "terms": ["效果图", "图纸", "屏幕"]},
                "reason": "这一镜画面里正拿着「{value}」",
            },
            {
                "id": "secondary_source_distinct",
                "required": True,
                "check": {"key": "secondary_distinct"},
                "reason": "副镜与主镜是同一段素材",
            },
        ],
        "scope": {"allow": ["a_roll"], "forbid": ["b_roll"], "layer": "person_over_broll"},
        "limits": {"require_face_min_h": 0.12, "require_face_min_w": 0.07, "max_share_of_person_layer": 1.0},
        "evidence": {"truth_segments": 7},
    }
    speed_off = {
        "enabled": False,
        "default": "1.0",
        "conditions": [],
        "scope": {"allow": ["b_roll"], "forbid": ["a_roll"]},
        "limits": {"speed_values_in_truth": []},
        "evidence": {"truth_segments": 0},
    }
    speed_on = {
        "enabled": True,
        "default": "conditional",
        "conditions": [
            {
                "id": "style_has_speed_truth",
                "required": True,
                "check": {"key": "style_truth_positive", "value": 3},
                "reason": "这套风格真值 0 段变速",
            },
            {
                "id": "on_broll_only",
                "required": True,
                "check": {"key": "track_role_in", "allow": ["b_roll"]},
                "reason": "A-roll 口播不许变速",
            },
            {
                "id": "speed_value_in_truth",
                "required": True,
                "check": {"key": "speed_value_in", "values": [2.0], "tol": 0.15},
                "reason": "倍速 {value}× 不在该风格真值里",
            },
            {
                "id": "source_headroom",
                "required": True,
                "check": {"key": "source_headroom"},
                "reason": "素材余量不足",
            },
        ],
        "scope": {"allow": ["b_roll"], "forbid": ["a_roll"]},
        "limits": {"speed_values_in_truth": [2.0]},
        "evidence": {"truth_segments": 3},
    }
    empty_off = {
        "enabled": False,
        "conditions": [],
        "scope": {"allow": [], "forbid": ["*"]},
        "limits": {},
        "evidence": {},
    }
    return {
        "version": "1.0.0",
        "styles": {
            "style_21": {
                "style_id": "style_21",
                "style_name_cn": f"测试样式21-{tag}",
                "transition": transition_sec,
                "cutout": cutout_on,
                "speed": speed_off,
                "overlay": empty_off,
                "effect": empty_off,
            },
            "style_24": {
                "style_id": "style_24",
                "style_name_cn": f"测试样式24-{tag}",
                "transition": transition_sec,
                "cutout": cutout_on,
                "speed": speed_on,
                "overlay": empty_off,
                "effect": empty_off,
            },
        },
    }


def _load_isolated_treatment_policy(skill_root: Path, mod_name: str):
    """在独立模块名下加载指定隔离目录中的 treatment_policy.py。"""
    tp_path = skill_root / "scripts" / "treatment_policy.py"
    spec = importlib.util.spec_from_file_location(mod_name, tp_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def _all_green_redlines() -> dict:
    return {
        "same_scene_consistency": {
            "passed": True,
            "note": "全片同一门店场景实拍，无跨场地混入",
            "evidence_timestamps": ["00:00", "00:08", "00:18"],
        },
        "lip_sync_authenticity": {
            "passed": True,
            "note": "A-roll 口型一致，B-roll 无静音张嘴画面",
            "evidence_timestamps": ["00:02", "00:11"],
        },
        "text_visual_emotion_match": {
            "passed": True,
            "note": "台词语气与画面动作、人物表情一致",
            "evidence_timestamps": ["00:04", "00:14"],
        },
        "frame_cleanliness": {
            "passed": True,
            "note": "无横屏硬裁残字、无双字幕重叠、片尾无截断",
            "evidence_timestamps": ["00:06", "00:19"],
        },
        "pacing_matches_theme": {
            "passed": True,
            "note": "镜长与音效克制，契合口播叙事节奏",
            "evidence_timestamps": ["00:00", "00:15"],
        },
    }


class TestW02DistributionAndTreatmentPolicy(unittest.TestCase):
    def test_isolated_skill_dir_without_forensic_loads_bundled_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            deploy_root = Path(td) / "installed_env"
            iso_skill = deploy_root / "short-video-studio"
            iso_scripts = iso_skill / "scripts"
            iso_assets = iso_skill / "assets" / "style_spectrum"
            iso_scripts.mkdir(parents=True, exist_ok=True)
            iso_assets.mkdir(parents=True, exist_ok=True)

            shutil.copy2(SCRIPTS_DIR / "treatment_policy.py", iso_scripts / "treatment_policy.py")
            shutil.copy2(SCRIPTS_DIR / "pip_policy.py", iso_scripts / "pip_policy.py")

            real_bundled = SKILL_DIR / "assets" / "style_spectrum" / "style_trigger_rules_visual.json"
            bundled_target = iso_assets / "style_trigger_rules_visual.json"
            if real_bundled.is_file():
                shutil.copy2(real_bundled, bundled_target)
            else:
                bundled_target.write_text(
                    json.dumps(_sample_visual_rules_doc("bundled"), ensure_ascii=False),
                    encoding="utf-8",
                )

            self.assertFalse((deploy_root / "forensic").exists())
            mod = _load_isolated_treatment_policy(iso_skill, "iso_tp_w02_no_forensic")

            self.assertEqual(mod.BUNDLED_RULES_PATH.resolve(), bundled_target.resolve())
            self.assertTrue(mod.rules_available())
            self.assertEqual(mod.resolve_rules_path().resolve(), bundled_target.resolve())
            self.assertTrue(mod.style_known("style_21"))
            self.assertTrue(mod.style_known("style_24"))

            ok_tr, reason_tr, _ = mod.allow_transition({"style_id": "style_21"})
            self.assertFalse(ok_tr)
            self.assertIn("硬切", reason_tr)

            ok_cut_good, reason_good, _ = mod.allow_cutout({
                "style_id": "style_21",
                "track_role": "a_roll",
                "duration_sec": 1.2,
                "total_duration_sec": 30.0,
                "person_sec": 12.0,
                "used_sec": 0.0,
                "runs_started": 0,
                "continues_run": False,
                "face_anchor": {"h": 0.22, "w": 0.30, "faces": 1},
                "visual_text": "真人出镜 中景 口播",
                "sentence_text": "今天分享一个简单技巧",
                "main_media": "/p/a.mp4",
                "secondary_media_path": "/p/b.mp4",
            })
            self.assertTrue(ok_cut_good, reason_good)

            ok_cut_sheet, reason_sheet, _ = mod.allow_cutout({
                "style_id": "style_21",
                "track_role": "a_roll",
                "duration_sec": 1.2,
                "total_duration_sec": 30.0,
                "person_sec": 12.0,
                "used_sec": 0.0,
                "runs_started": 0,
                "continues_run": False,
                "face_anchor": {"h": 0.22, "w": 0.30, "faces": 1},
                "visual_text": "手里举着效果图讲解",
                "sentence_text": "今天分享一个简单技巧",
                "main_media": "/p/a.mp4",
                "secondary_media_path": "/p/b.mp4",
            })
            self.assertFalse(ok_cut_sheet)
            self.assertIn("效果图", reason_sheet)

            ok_sp_broll, reason_sp, _ = mod.allow_speed({
                "style_id": "style_24",
                "track_role": "b_roll",
                "duration_sec": 1.8,
                "speed": 2.0,
                "source_headroom_sec": 8.0,
                "total_duration_sec": 30.0,
            })
            self.assertTrue(ok_sp_broll, reason_sp)

            ok_sp_aroll, _, _ = mod.allow_speed({
                "style_id": "style_24",
                "track_role": "a_roll",
                "duration_sec": 1.8,
                "speed": 2.0,
                "source_headroom_sec": 8.0,
                "total_duration_sec": 30.0,
            })
            self.assertFalse(ok_sp_aroll)

    def test_bundled_takes_precedence_and_falls_back_to_forensic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            deploy_root = Path(td) / "dual_env"
            iso_skill = deploy_root / "short-video-studio"
            iso_scripts = iso_skill / "scripts"
            iso_assets = iso_skill / "assets" / "style_spectrum"
            iso_forensic = deploy_root / "forensic"
            for d in (iso_scripts, iso_assets, iso_forensic):
                d.mkdir(parents=True, exist_ok=True)

            shutil.copy2(SCRIPTS_DIR / "treatment_policy.py", iso_scripts / "treatment_policy.py")
            shutil.copy2(SCRIPTS_DIR / "pip_policy.py", iso_scripts / "pip_policy.py")

            bundled_p = iso_assets / "style_trigger_rules_visual.json"
            forensic_p = iso_forensic / "style_trigger_rules_visual.json"
            bundled_p.write_text(json.dumps(_sample_visual_rules_doc("bundled"), ensure_ascii=False), encoding="utf-8")
            forensic_p.write_text(json.dumps(_sample_visual_rules_doc("forensic"), ensure_ascii=False), encoding="utf-8")

            mod = _load_isolated_treatment_policy(iso_skill, "iso_tp_w02_fallback")
            self.assertTrue(mod.rules_available())
            self.assertEqual(mod.resolve_rules_path().resolve(), bundled_p.resolve())
            self.assertEqual(mod.style_rules("style_21")["_meta"]["style_name_cn"], "测试样式21-bundled")

            # 删除包内文件后无需手动切路径即可回退 forensic/
            bundled_p.unlink()
            mod.reload_rules()
            self.assertTrue(mod.rules_available())
            self.assertEqual(mod.resolve_rules_path().resolve(), forensic_p.resolve())
            self.assertEqual(mod.style_rules("style_21")["_meta"]["style_name_cn"], "测试样式21-forensic")

            # monkeypatch BUNDLED_RULES_PATH 时实时生效并自动刷新 style_rules 缓存
            patched_p = iso_assets / "style_trigger_rules_visual_patched.json"
            patched_p.write_text(json.dumps(_sample_visual_rules_doc("patched"), ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(mod, "BUNDLED_RULES_PATH", patched_p):
                self.assertEqual(mod.resolve_rules_path().resolve(), patched_p.resolve())
                self.assertEqual(mod.style_rules("style_21")["_meta"]["style_name_cn"], "测试样式21-patched")

            # 两者都缺失时安全降级为 False
            forensic_p.unlink()
            mod.reload_rules()
            self.assertFalse(mod.rules_available())
            ok_cut, _, _ = mod.allow_cutout({"style_id": "style_21"})
            self.assertFalse(ok_cut)

    def test_install_skill_asset_completeness_and_copy_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "short-video-studio"
            src.mkdir()
            (src / "SKILL.md").write_text("name: short-video-studio\n", encoding="utf-8")

            missing_before = install_skill.missing_distributable_assets(src)
            self.assertIn("assets/style_spectrum/style_trigger_rules_visual.json", missing_before)
            self.assertIn("references/element-causality.md", missing_before)

            for rel in install_skill.REQUIRED_DISTRIBUTABLE_ASSETS:
                fp = src / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                if rel != "SKILL.md":
                    fp.write_text("{}" if fp.suffix == ".json" else "# doc\n", encoding="utf-8")

            self.assertEqual(install_skill.missing_distributable_assets(src), [])
            skills_dir = root / "skills"
            deployed = skills_dir / "short-video-studio"

            # 先按 symlink 部署，再运行 deploy(..., copy=True) 必须转为独立拷贝目录而非短路
            install_skill.deploy(src, skills_dir, copy=False)
            self.assertTrue(deployed.is_symlink())
            backup = install_skill.deploy(src, skills_dir, copy=True)
            self.assertIsNotNone(backup)
            self.assertFalse(deployed.is_symlink())
            self.assertTrue(deployed.is_dir())
            for rel in install_skill.REQUIRED_DISTRIBUTABLE_ASSETS:
                self.assertTrue((deployed / rel).is_file(), f"deploy(copy=True) 缺失 {rel}")

    def test_real_bundled_assets_when_present(self) -> None:
        bundled_rules = SKILL_DIR / "assets" / "style_spectrum" / "style_trigger_rules_visual.json"
        if bundled_rules.is_file():
            TP.reload_rules()
            self.assertTrue(TP.rules_available())
            self.assertEqual(TP.resolve_rules_path().resolve(), bundled_rules.resolve())
            doc = TP.load_rules_doc()
            self.assertEqual(len(doc.get("styles") or {}), 24)

        bundled_causality = SKILL_DIR / "references" / "element-causality.md"
        root_causality = ROOT / "references" / "element-causality.md"
        if bundled_causality.is_file() and root_causality.is_file():
            self.assertEqual(
                common.sha256_file(bundled_causality),
                common.sha256_file(root_causality),
            )


class TestW03CreativeModesAndPresets(unittest.TestCase):
    def _parse(self, argv: list[str]) -> dict:
        parser = RP.build_argument_parser()
        args = parser.parse_args(argv)
        return RP.resolve_runtime_modes(args)

    def test_cli_defaults_and_presets_matrix(self) -> None:
        # 1. 默认：editorial 创作模式 + editorial 音效 + auto -> editorial 减法混音
        m_default = self._parse([])
        self.assertEqual(m_default["creative_mode"], "editorial")
        self.assertEqual(m_default["sfx_mode"], "editorial")
        self.assertEqual(m_default["mix_profile"], "auto")
        self.assertEqual(m_default["resolved_mix_profile"], "editorial")
        self.assertIsNone(m_default["exports"])

        # 2. --preset quick：保持 editorial 高阶音效并默认直出 mp4
        m_quick = self._parse(["--preset", "quick"])
        self.assertEqual(m_quick["creative_mode"], "editorial")
        self.assertEqual(m_quick["sfx_mode"], "editorial")
        self.assertEqual(m_quick["resolved_mix_profile"], "editorial")
        self.assertEqual(m_quick["exports"], "mp4")

        # 3. --preset quick 配合显式 --exports 不覆盖用户显式值
        m_quick_both = self._parse(["--preset", "quick", "--exports", "both"])
        self.assertEqual(m_quick_both["exports"], "both")

        # 4. --preset editorial
        m_ed = self._parse(["--preset", "editorial"])
        self.assertEqual(m_ed["creative_mode"], "editorial")
        self.assertEqual(m_ed["sfx_mode"], "editorial")
        self.assertEqual(m_ed["resolved_mix_profile"], "editorial")

        # 5. --preset replica 与 --creative-mode replica 自动走 legacy 原草稿契约
        for argv in (["--preset", "replica"], ["--creative-mode", "replica"]):
            m_rep = self._parse(argv)
            self.assertEqual(m_rep["creative_mode"], "replica")
            self.assertEqual(m_rep["sfx_mode"], "legacy")
            self.assertEqual(m_rep["mix_profile"], "auto")
            self.assertEqual(m_rep["resolved_mix_profile"], "legacy")

        # 6. 显式参数优先于预设默认值
        m_override = self._parse(["--preset", "replica", "--sfx-mode", "editorial"])
        self.assertEqual(m_override["creative_mode"], "replica")
        self.assertEqual(m_override["sfx_mode"], "editorial")
        self.assertEqual(m_override["resolved_mix_profile"], "editorial")

        m_override_cm = self._parse(["--preset", "replica", "--creative-mode", "editorial"])
        self.assertEqual(m_override_cm["creative_mode"], "editorial")
        self.assertEqual(m_override_cm["sfx_mode"], "editorial")

    def test_step8_auto_mix_profile_follows_sfx_mode(self) -> None:
        self.assertEqual(step8_mix_audio._resolve_mix_profile("auto", {"sfx_mode": "editorial"}), "editorial")
        self.assertEqual(step8_mix_audio._resolve_mix_profile("auto", {"sfx_mode": "legacy"}), "legacy")
        self.assertEqual(step8_mix_audio._resolve_mix_profile("editorial", {"sfx_mode": "legacy"}), "editorial")
        self.assertEqual(step8_mix_audio._resolve_mix_profile("legacy", {"sfx_mode": "editorial"}), "legacy")

    def test_run_visual_to_delivery_propagates_creative_and_sfx_modes(self) -> None:
        for mode_arg, exp_sfx, exp_cm in (
            ("editorial", "editorial", "editorial"),
            ("replica", "legacy", "replica"),
        ):
            with self.subTest(creative_mode=mode_arg), tempfile.TemporaryDirectory() as td:
                pdir = Path(td)
                common.write_json(pdir / "style_spectrum_applied.json", {"style_id": "style_01"})
                captured = {}
                with mock.patch.object(RP, "_ensure_reedit_compliance_report"), \
                     mock.patch.object(RP, "run_step4"), \
                     mock.patch.object(RP, "run_step5"), \
                     mock.patch.object(RP, "run_step6", side_effect=lambda d, **kw: captured.setdefault("step6", kw)), \
                     mock.patch.object(RP, "write_source_review"), \
                     mock.patch.object(RP, "run_step7"), \
                     mock.patch.object(RP, "_enforce_style_lock", side_effect=lambda d, **kw: captured.setdefault("lock", kw)), \
                     mock.patch.object(RP, "run_step8", side_effect=lambda d, **kw: captured.setdefault("step8", kw)), \
                     mock.patch.object(RP, "run_step9"), \
                     mock.patch.object(RP, "render_mp4", return_value=pdir / "output_preview.mp4"):
                    RP.run_visual_to_delivery(
                        pipeline_dir=pdir,
                        track="store",
                        j_cut_frames=0,
                        subtitle_template="style_01",
                        lut_name=None,
                        prefer_broll_only=False,
                        benchmark=None,
                        simulate_jy_fail=False,
                        preview_only=True,
                        style_id="style_01",
                        creative_mode=mode_arg,
                    )
                self.assertEqual(captured["step6"]["sfx_mode"], exp_sfx)
                self.assertEqual(captured["step8"]["mix_profile"], "auto")
                self.assertEqual(captured["lock"]["creative_mode"], exp_cm)
                self.assertEqual(common.read_json(pdir / "style_spectrum_applied.json")["creative_mode"], exp_cm)

    def test_workflow_guard_propagates_applied_creative_mode_to_style_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            common.write_json(pdir / "style_spectrum_applied.json", {"style_id": "style_01", "creative_mode": "editorial"})

            seen = []

            def new_audit(pipeline_dir: Path, creative_mode: str = "replica") -> dict:
                seen.append(("new", creative_mode))
                return {"ok": True, "creative_mode": creative_mode}

            def old_audit(pipeline_dir: Path) -> dict:
                seen.append(("old", None))
                return {"ok": True}

            res_new = WG._audit_style_lock_with_applied_mode(new_audit, pdir)
            self.assertEqual(res_new["creative_mode"], "editorial")
            res_old = WG._audit_style_lock_with_applied_mode(old_audit, pdir)
            self.assertTrue(res_old["ok"])
            self.assertEqual(seen, [("new", "editorial"), ("old", None)])

    def test_style_lock_signature_probing_compat(self) -> None:
        calls = []

        def old_audit(pipeline_dir: Path) -> dict:
            calls.append(("old", pipeline_dir))
            return {"ok": True}

        def new_audit(pipeline_dir: Path, creative_mode: str = "replica") -> dict:
            calls.append(("new", pipeline_dir, creative_mode))
            return {"ok": True, "creative_mode": creative_mode}

        def var_audit(pipeline_dir: Path, **kwargs) -> dict:
            calls.append(("var", pipeline_dir, kwargs.get("creative_mode")))
            return {"ok": True}

        pdir = Path("/nonexistent/pipeline")
        self.assertTrue(RP._audit_style_lock_compat(old_audit, pdir, creative_mode="editorial")["ok"])
        self.assertEqual(
            RP._audit_style_lock_compat(new_audit, pdir, creative_mode="editorial")["creative_mode"],
            "editorial",
        )
        self.assertEqual(
            RP._audit_style_lock_compat(new_audit, pdir, creative_mode="replica")["creative_mode"],
            "replica",
        )
        self.assertTrue(RP._audit_style_lock_compat(var_audit, pdir, creative_mode="editorial")["ok"])
        self.assertEqual(calls[0], ("old", pdir))
        self.assertEqual(calls[1], ("new", pdir, "editorial"))
        self.assertEqual(calls[2], ("new", pdir, "replica"))
        self.assertEqual(calls[3], ("var", pdir, "editorial"))


class TestW04MultimodalAuditHardGate(unittest.TestCase):
    def _make_pipeline(self, root: Path, *, with_preview: bool = True, content: bytes = b"final-video-v1") -> Path:
        pdir = root / "pipeline"
        pdir.mkdir(parents=True, exist_ok=True)
        final_mp4 = pdir / "output_final.mp4"
        final_mp4.write_bytes(content)
        if with_preview:
            (pdir / WG.MULTIMODAL_AUDIT_PREVIEW_FILENAME).write_bytes(b"preview-video-v1")
        common.write_json(pdir / "04_edl.json", {
            "clips": [{"clip_id": "c1", "duration_sec": 3.0}],
            "total_duration_sec": 3.0,
        })
        common.write_json(pdir / "10_qa_report.json", {
            "all_passed": True,
            "machine_passed": True,
            "required_manual_checks": [],
            "plan_sha256": WG.compute_plan_digest(pdir),
            "output_final_sha256": common.sha256_file(final_mp4),
            "export_mode": "mp4",
            "deliverables": {"mp4": {"status": "PENDING_REVIEW"}},
        })
        return pdir

    def test_approve_final_rejects_missing_audit_when_preview_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_pipeline(Path(td), with_preview=True)
            with self.assertRaises(RuntimeError) as ctx:
                WG.approve_final(pdir, note="看完了")
            self.assertIn("10_multimodal_audit.json", str(ctx.exception))

    def test_approve_final_explicit_require_flag_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_pipeline(Path(td), with_preview=False)
            with self.assertRaises(RuntimeError) as ctx:
                WG.approve_final(pdir, note="强校验", require_multimodal_audit=True)
            self.assertIn("10_multimodal_audit.json", str(ctx.exception))

            # 无 10_audit_preview.mp4 且未显式 require 时保持旧测试兼容
            st = WG.approve_final(pdir, note="旧夹具放行")
            self.assertTrue(st["human_approved"])

    def test_approve_final_rejects_sha_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_pipeline(Path(td), with_preview=True, content=b"video-v1")
            WG.record_multimodal_audit(pdir, auditor="vision-llm", redlines=_all_green_redlines())

            # 成片被重新渲染替换（即使同步更新了 QA 报告，但没有重新审片）
            final_mp4 = pdir / "output_final.mp4"
            final_mp4.write_bytes(b"video-v2-changed")
            qa = common.read_json(pdir / "10_qa_report.json")
            qa["output_final_sha256"] = common.sha256_file(final_mp4)
            common.write_json(pdir / "10_qa_report.json", qa)

            with self.assertRaises(RuntimeError) as ctx:
                WG.approve_final(pdir, note="尝试用旧审片回执签字")
            self.assertIn("指纹不匹配", str(ctx.exception))

    def test_approve_final_rejects_any_failed_redline(self) -> None:
        for fail_key in WG.MULTIMODAL_REDLINE_KEYS:
            with self.subTest(failed_redline=fail_key), tempfile.TemporaryDirectory() as td:
                pdir = self._make_pipeline(Path(td), with_preview=True)
                redlines = _all_green_redlines()
                redlines[fail_key]["passed"] = False
                redlines[fail_key]["note"] = f"{fail_key} 检出异常"
                rec = WG.record_multimodal_audit(pdir, auditor="vision-llm", redlines=redlines)
                self.assertFalse(rec["all_passed"])

                with self.assertRaises(RuntimeError) as ctx:
                    WG.approve_final(pdir, note="带病签字应被拦截")
                self.assertIn(fail_key, str(ctx.exception))

    def test_approve_final_rejects_tampered_redline_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_pipeline(Path(td), with_preview=True)
            WG.record_multimodal_audit(pdir, auditor="vision-llm", redlines=_all_green_redlines())
            audit_p = pdir / WG.MULTIMODAL_AUDIT_FILENAME

            # 字符串 "true" 冒充 bool 必须被拦截
            doc = common.read_json(audit_p)
            doc["redlines"]["frame_cleanliness"]["passed"] = "true"
            common.write_json(audit_p, doc)
            with self.assertRaises(RuntimeError):
                WG.approve_final(pdir, note="类型篡改")

            # evidence_timestamps 非 list 必须被拦截
            doc = common.read_json(audit_p)
            doc["redlines"]["frame_cleanliness"]["passed"] = True
            doc["redlines"]["frame_cleanliness"]["evidence_timestamps"] = "00:05"
            common.write_json(audit_p, doc)
            with self.assertRaises(RuntimeError):
                WG.approve_final(pdir, note="时间戳类型篡改")

            # 缺一条红线必须被拦截
            doc = common.read_json(audit_p)
            doc["redlines"]["frame_cleanliness"]["evidence_timestamps"] = ["00:05"]
            del doc["redlines"]["pacing_matches_theme"]
            common.write_json(audit_p, doc)
            with self.assertRaises(RuntimeError):
                WG.approve_final(pdir, note="缺少红线")

    def test_approve_final_passes_when_all_5_redlines_green_and_sha_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = self._make_pipeline(root, with_preview=True)
            out_dir = root / "out"
            WG.tidy_workspace(pdir, out_dir=out_dir)

            rec = WG.record_multimodal_audit(
                pdir,
                auditor="vision-reviewer",
                redlines=_all_green_redlines(),
            )
            self.assertTrue(rec["all_passed"])
            self.assertEqual(rec["output_final_sha256"], common.sha256_file(pdir / "output_final.mp4"))
            self.assertEqual(rec["preview_mp4"], WG.MULTIMODAL_AUDIT_PREVIEW_FILENAME)
            self.assertEqual(rec["auditor"], "vision-reviewer")
            self.assertEqual(set(rec["redlines"].keys()), set(WG.MULTIMODAL_REDLINE_KEYS))

            st = WG.approve_final(pdir, note="已完整审片确认可交付", out_dir=out_dir)
            self.assertTrue(st["human_approved"])
            self.assertTrue(st["multimodal_audit_passed"])
            self.assertEqual(st["multimodal_auditor"], "vision-reviewer")
            self.assertEqual(common.read_json(pdir / "10_qa_report.json")["approval_status"], "APPROVED")
            out_audit = out_dir / WG.MULTIMODAL_AUDIT_FILENAME
            self.assertTrue(out_audit.is_file())
            receipt = common.read_json(out_dir / "archive_receipt.json")
            self.assertIn(WG.MULTIMODAL_AUDIT_FILENAME, receipt["files"])
            self.assertTrue(WG.verify_archive(out_dir)["passed"])

            # 篡改 out/10_multimodal_audit.json 后 verify_archive 必须报 FAIL
            out_audit.write_text('{"tampered": true}\n', encoding="utf-8")
            ver_after_tamper = WG.verify_archive(out_dir)
            self.assertFalse(ver_after_tamper["passed"])
            self.assertIn(WG.MULTIMODAL_AUDIT_FILENAME, ver_after_tamper["changed"])

    def test_cli_record_audit_parsing_and_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = self._make_pipeline(root, with_preview=True)
            redlines_file = root / "redlines_in.json"
            common.write_json(redlines_file, _all_green_redlines())

            # 1) 文件路径模式 + record-audit CLI 主流程
            with mock.patch.object(sys, "argv", [
                "workflow_guard.py",
                "record-audit",
                "--pipeline-dir", str(pdir),
                "--auditor", "cli-auditor",
                "--redlines-json", str(redlines_file),
            ]):
                WG.main()
            self.assertTrue((pdir / WG.MULTIMODAL_AUDIT_FILENAME).is_file())
            self.assertTrue(WG.validate_multimodal_audit(pdir)["passed"])

            # 2) JSON list 仅含 4 条红线，再通过 --redline 补齐第 5 条应成功聚合落盘
            partial_list = [
                {"key": k, **v}
                for k, v in _all_green_redlines().items()
                if k != "pacing_matches_theme"
            ]
            with mock.patch.object(sys, "argv", [
                "workflow_guard.py",
                "record-audit",
                "--pipeline-dir", str(pdir),
                "--auditor", "cli-list-auditor",
                "--redlines-json", json.dumps(partial_list, ensure_ascii=False),
                "--redline", "pacing_matches_theme=pass|节奏匹配|00:00,00:15",
            ]):
                WG.main()
            self.assertTrue(WG.validate_multimodal_audit(pdir)["passed"])

            # 3) 内联 JSON + --redline 含冒号时间戳覆写为 fail -> 退出码 2
            with mock.patch.object(sys, "argv", [
                "workflow_guard.py",
                "record-audit",
                "--pipeline-dir", str(pdir),
                "--auditor", "cli-auditor-2",
                "--redlines-json", json.dumps(_all_green_redlines(), ensure_ascii=False),
                "--redline", "lip_sync_authenticity=fail|00:08画外音张嘴|00:08,00:09",
            ]):
                with self.assertRaises(SystemExit) as ex:
                    WG.main()
                self.assertEqual(ex.exception.code, 2)
            saved = common.read_json(pdir / WG.MULTIMODAL_AUDIT_FILENAME)
            self.assertFalse(saved["all_passed"])
            self.assertEqual(saved["redlines"]["lip_sync_authenticity"]["evidence_timestamps"], ["00:08", "00:09"])
            self.assertFalse(WG.validate_multimodal_audit(pdir)["passed"])


class TestW0PrivacyGuard(unittest.TestCase):
    def test_no_personal_home_path_in_w0_modified_files(self) -> None:
        forbidden = "/" + "Users/"
        targets = [
            SCRIPTS_DIR / "treatment_policy.py",
            SCRIPTS_DIR / "run_pipeline.py",
            SCRIPTS_DIR / "workflow_guard.py",
            ROOT / "install_skill.py",
            SKILL_DIR / "SKILL.md",
            Path(__file__).resolve(),
        ]
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(forbidden, txt, f"{fp.name} 含个人家目录硬编码路径")


if __name__ == "__main__":
    unittest.main()
