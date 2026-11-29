import csv
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
DEV_TOOLS = ROOT / "dev_tools"
SCRIPTS = ROOT / "short-video-studio" / "scripts"
for _p in (DEV_TOOLS, SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_talking_head  # noqa: E402
import director_plan  # noqa: E402
import v12_e2e_suite  # noqa: E402
import verify_style_parity  # noqa: E402
from common import truth_project_key, write_json  # noqa: E402


def _build_minimal_project(
    proj_dir: Path,
    *,
    handoff: dict,
) -> Path:
    """Construct a minimal valid project layout for _validate_single_project_artifacts."""
    pipe_dir = v12_e2e_suite._make_audio_events_fixture(
        proj_dir,
        [("sent_001", "单店盈利模型完全跑通了", 0.0, 1.8)],
    )
    out_dir = proj_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    frames = [
        np.clip((235 if i < 8 else 30) + rng.integers(-10, 11, size=(240, 180, 3)), 0, 255).astype(np.uint8)
        for i in range(16)
    ]
    v12_e2e_suite.write_synthetic_mp4(out_dir / "output_final.mp4", frames, fps=8)

    ae = json.loads((pipe_dir / "03_audio_events.json").read_text(encoding="utf-8"))
    base_plan = director_plan.generate_deterministic_director_plan(ae, style_id="style_10")
    pos_plan = dict(base_plan)
    pos_plan["cover_copy"] = {
        "headline_top": "单店盈利模型",
        "highlight_badge": "跑通复购",
        "sub_line": "",
        "gbro_style": handoff.get("recommended_style_id", "style-10"),
    }
    pos_plan["semantic_subtitles"] = [
        {"text": "单店盈利模型", "keywords": ["盈利"]},
        {"text": "完全跑通了", "keywords": []},
    ]
    pos_plan["style_scene_beats"] = []
    pos_plan["style_callouts"] = [{"text": "跑通模型", "start_sec": 1.6, "end_sec": 1.8}]

    write_json(
        pipe_dir / "10_qa_report.json",
        {"all_passed": True, "blackbox_details": {"checks": [{"id": "bb_no_visual_freeze", "status": "PASS"}]}},
    )
    write_json(pipe_dir / "03b_director_plan.json", pos_plan)
    write_json(
        pipe_dir / "05_subtitles.json",
        {
            "entries": [
                {"id": "sub_1", "sentence_id": "sent_001", "text": "单店盈利模型", "start_sec": 0.0, "end_sec": 0.9},
                {"id": "sub_2", "sentence_id": "sent_001", "text": "完全跑通了", "start_sec": 0.9, "end_sec": 1.8},
            ]
        },
    )
    write_json(pipe_dir / "06_packaging.json", {"visual_elements": [], "sfx_cues": []})
    write_json(pipe_dir / "04_edl.json", {"total_duration_sec": 1.8, "clips": [{"duration_sec": 1.8}]})
    Image.new("RGB", (1080, 1440), (30, 32, 38)).save(pipe_dir / "09_cover_3x4.jpg")
    Image.new("RGB", (1080, 1920), (20, 22, 28)).save(pipe_dir / "09_cover.jpg")
    write_json(pipe_dir / "09_gbro_cover_handoff.json", handoff)
    return proj_dir


def _build_bench_project(
    proj_dir: Path,
    *,
    style_id: str,
    native_style_mode: bool,
    theme_profile: str,
    sfx_count: int,
    max_sfx_cues: int = 40,
    bgm_ducking_applied: bool = True,
    applied_music_cues: int = 0,
    qa_fail_count: int = 0,
    write_heuristic_review: bool = False,
) -> Path:
    pipe = proj_dir / "pipeline"
    texts = (
        "现金流要算清", "这里先停一停", "看真实需求", "接着解释",
        "比较两种做法", "中间留一口气", "利润分开算", "说到这里",
    )
    sentences = [
        {"id": f"s{i}", "text": txt, "start_sec": i * 4.0, "end_sec": (i + 1) * 4.0}
        for i, txt in enumerate(texts)
    ]
    acts = [
        {
            "act_id": f"a{i}",
            "sentence_ids": [s["id"]],
            "primitive": "clean_breath" if i % 2 else "hero_intro_pop",
            "visual_copy": {"headline": "" if i % 2 else s["text"]},
            "sfx_budget": 0 if i % 2 else 2,
        }
        for i, s in enumerate(sentences)
    ]
    cue = {"type": "delay_entry", "start_sec": 0.0, "end_sec": 2.0, "depth_db": -36.0, "fade_ms": 100}
    items = []
    if not native_style_mode:
        items = [
            {
                "act_id": acts[i]["act_id"],
                "variant": "hero_lime",
                "text_or_asset": s["text"],
                "z_layer": "foreground",
                "theme_profile": theme_profile,
                "render_backend": "web_spring",
            }
            for i, s in enumerate(sentences)
            if i % 2 == 0
        ]
    visual_elements = (
        [{"kind": "giant_smash", "text": "现金流", "start_frame": 10, "end_frame": 50}]
        if native_style_mode
        else []
    )
    sfx_cues = [{"time_sec": round(i * 1.4, 2), "sfx_role": "pop"} for i in range(sfx_count)]
    docs = {
        "03_audio_events.json": {"sentences": sentences, "locked_duration_sec": 32.0},
        "03b_director_plan.json": {
            "style_id": style_id,
            "native_style_mode": native_style_mode,
            "theme_profile": theme_profile,
            "acts": acts,
            "music_cues": [cue] if applied_music_cues else [],
            "style_scene_beats": [{"target_sec": 1.0}] if native_style_mode else [],
        },
        "01b_composition_profile.json": {"allow_behind_person": False},
        "06_packaging.json": {
            "style_id": style_id,
            "sfx_per_min_target": 30.0,
            "budget": {"max_sfx_cues": max_sfx_cues, "max_visual_elements": 8},
            "visual_elements": visual_elements,
            "kinetic_stage": (
                {"enabled": True, "items": items, "theme_profile": theme_profile}
                if not native_style_mode
                else None
            ),
            "sfx_cues": sfx_cues,
        },
        "08_mix_metrics.json": {
            "duration_sec": 32.0,
            "bgm_ducking_applied": bgm_ducking_applied,
            "music_cue_metrics": {
                "applied_count": applied_music_cues,
                "applied_cues": [cue] if applied_music_cues else [],
            },
        },
        "10_qa_report.json": {"fail_count": qa_fail_count, "all_passed": qa_fail_count == 0},
    }
    for fname, payload in docs.items():
        write_json(pipe / fname, payload)
    if write_heuristic_review:
        write_json(
            pipe / "10b_aesthetic_review.json",
            {"step": "10b_aesthetic_review", "source": "heuristics", "mean_score": 7.1, "min_score": 2.0},
        )
    return proj_dir


class V12E2EFigure2ValidationTests(unittest.TestCase):
    def test_pure_talking_head_allows_empty_fig2_when_not_style03(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _build_minimal_project(
                Path(td) / "talking_head_proj",
                handoff={
                    "recommended_style_id": "style-10",
                    "aspect_ratio": "3:4",
                    "has_broll_content_refs": False,
                    "figure_1_face_ref": {"path": "09_host_face_ref.png"},
                    "figure_2_content_refs": [],
                    "prompt_text": "3:4 竖版构图，保留10%安全区，图1人物居中稳重，标题「单店盈利模型」。",
                },
            )
            ok, errs = v12_e2e_suite._validate_single_project_artifacts(proj, require_gbro_covers=True)
            self.assertTrue(ok, f"纯口播无 B-roll 不应误报 fig2 缺失: {errs}")
            self.assertEqual(errs, [])

    def test_style03_or_broll_flag_requires_nonempty_fig2(self):
        with tempfile.TemporaryDirectory() as td:
            proj_s03 = _build_minimal_project(
                Path(td) / "style03_empty_fig2",
                handoff={
                    "recommended_style_id": "style-03",
                    "aspect_ratio": "3:4",
                    "has_broll_content_refs": False,
                    "figure_1_face_ref": {"path": "09_host_face_ref.png"},
                    "figure_2_content_refs": [],
                    "prompt_text": "3:4 竖版构图，保留10%安全区，图1人物推荐，标题「单店盈利模型」。",
                },
            )
            ok_s03, errs_s03 = v12_e2e_suite._validate_single_project_artifacts(proj_s03, require_gbro_covers=True)
            self.assertFalse(ok_s03)
            self.assertIn("cover:empty_figure_2_content_refs", errs_s03)

            proj_broll = _build_minimal_project(
                Path(td) / "broll_empty_fig2",
                handoff={
                    "recommended_style_id": "style-01",
                    "aspect_ratio": "3:4",
                    "has_broll_content_refs": True,
                    "figure_1_face_ref": {"path": "09_host_face_ref.png"},
                    "figure_2_content_refs": [],
                    "prompt_text": "3:4 竖版构图，保留10%安全区，图1人物推荐，标题「单店盈利模型」。",
                },
            )
            ok_br, errs_br = v12_e2e_suite._validate_single_project_artifacts(proj_broll, require_gbro_covers=True)
            self.assertFalse(ok_br)
            self.assertIn("cover:empty_figure_2_content_refs", errs_br)

            proj_s03_ok = _build_minimal_project(
                Path(td) / "style03_valid_fig2",
                handoff={
                    "recommended_style_id": "style-03",
                    "aspect_ratio": "3:4",
                    "has_broll_content_refs": True,
                    "figure_1_face_ref": {"path": "09_host_face_ref.png"},
                    "figure_2_content_refs": [{"path": "09_content_ref_01.png"}],
                    "prompt_text": "3:4 竖版构图，保留10%安全区，图2实拍特写与图1人物推荐，标题「单店盈利模型」。",
                },
            )
            ok_valid, errs_valid = v12_e2e_suite._validate_single_project_artifacts(proj_s03_ok, require_gbro_covers=True)
            self.assertTrue(ok_valid, f"有效 style-03 双图应通过: {errs_valid}")


class VerifyStyleParityTruthKeyTests(unittest.TestCase):
    def test_verify_style_parity_imports_truth_project_key_and_resolves_hashed_keys(self):
        self.assertIs(verify_style_parity.truth_project_key, truth_project_key)
        synth_draft = "synthetic_parity_project_alpha"
        hashed_key = truth_project_key(synth_draft)
        self.assertTrue(hashed_key.startswith("p_"))

        lib_doc = json.loads(verify_style_parity.LIB.read_text(encoding="utf-8"))
        sample_style = next(
            s for s in lib_doc["styles"]
            if (s.get("subtitle_spec") or {}).get("stroke_mode") in ("none", "stroke")
        )
        sid = sample_style["style_id"]
        sub = sample_style["subtitle_spec"]
        truth_entry = {
            "stroke_mode": sub.get("stroke_mode") or "none",
            "stroke_width_px": int(round(float(sub.get("stroke_width") or 0))),
            "shadow": {
                "enabled": bool(sub.get("shadow")),
                "distance_units": float(sub.get("shadow_distance_units") or 0.0),
                "alpha": float(sub.get("shadow_alpha") or 0.0),
                "point": sub.get("shadow_point") or {"x": 0.636396103067893, "y": -0.636396103067893},
            },
        }
        # 验证 truth.get(draft) 未命中时能经 truth_project_key(draft) 精确命中脱敏键
        truth_map = {hashed_key: truth_entry}
        resolved = truth_map.get(synth_draft) or truth_map.get(verify_style_parity.truth_project_key(synth_draft))
        self.assertEqual(resolved, truth_entry)

    def test_verify_style_parity_check_runs_nonzero_subtitle_paint_checks(self):
        src_path = ROOT / "forensic" / "style_sources.json"
        tt_path = ROOT / "forensic" / "text_style_truth.json"
        if not (src_path.is_file() and tt_path.is_file()):
            self.skipTest("缺少本地 forensic 取证文件，跳过实仓 parity 命令检查")
        res = subprocess.run(
            [sys.executable, str(DEV_TOOLS / "verify_style_parity.py"), "--check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        m = re.search(r"subtitle paint vs draft truth:\s*(\d+)\s*checks", res.stdout)
        self.assertIsNotNone(m, f"输出缺少 subtitle paint checks 统计: {res.stdout}")
        self.assertGreater(int(m.group(1)), 0)

    def test_style_parity_matrix_csv_is_sanitized_and_all_pass(self):
        csv_path = ROOT / "reports" / "style_parity_matrix.csv"
        self.assertTrue(csv_path.is_file(), f"缺少 {csv_path}")
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 24)
        for row in rows:
            self.assertEqual(row.get("parity"), "PASS", f"{row.get('style')} parity 非 PASS: {row}")
            self.assertRegex(
                row.get("source_actual") or "",
                r"^p_[0-9a-f]{12}$",
                f"{row.get('style')} 的 source_actual 未脱敏: {row.get('source_actual')}",
            )


class BenchTalkingHeadValidationTests(unittest.TestCase):
    def test_workspace_projects_skips_incomplete_dirs_without_crash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ready = _build_bench_project(
                root / "accounts" / "acc1" / "projects" / "ready_proj",
                style_id="style_07",
                native_style_mode=True,
                theme_profile="business_editorial",
                sfx_count=22,
            )
            incomplete_wave2 = root / "accounts" / "acc1" / "projects" / "wave2_incomplete"
            (incomplete_wave2 / "pipeline").mkdir(parents=True, exist_ok=True)
            write_json(incomplete_wave2 / "pipeline" / "03_audio_events.json", {"sentences": []})

            blind_incomplete = root / "blind_incomplete"
            (blind_incomplete / "pipeline").mkdir(parents=True, exist_ok=True)

            skipped: list[Path] = []
            found = bench_talking_head._workspace_projects(root, skipped=skipped)
            self.assertEqual([p.resolve() for p in found], [ready.resolve()])
            self.assertEqual(
                {p.name for p in skipped},
                {"wave2_incomplete", "blind_incomplete"},
            )

            cli = subprocess.run(
                [sys.executable, str(DEV_TOOLS / "bench_talking_head.py"), "--workspace-root", str(root), "--format", "json"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            self.assertIn("已跳过 2 个未完工目录", cli.stderr)
            payload = json.loads(cli.stdout)
            self.assertEqual([row["project"] for row in payload["projects"]], ["ready_proj"])

    def test_distinguishes_style02_unified_vs_native_style_criteria(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 原生风格：sfx=25 在 style 自身 budget(40) 内、bgm_ducking_applied=True，应判通过（忽略旧 heuristics 缓存）
            native_ok = _build_bench_project(
                root / "native_ok",
                style_id="style_07",
                native_style_mode=True,
                theme_profile="business_editorial",
                sfx_count=25,
                max_sfx_cues=40,
                bgm_ducking_applied=True,
                applied_music_cues=0,
                write_heuristic_review=True,
            )
            res_native_ok = bench_talking_head.score_project(native_ok)
            self.assertTrue(res_native_ok["passed"], res_native_ok)
            self.assertTrue(res_native_ok["has_music_breathing"])
            self.assertGreaterEqual(res_native_ok["critic_mean_score"], 8.5)

            # 原生风格若缺少混音 ducking（无呼吸空间），仍应判失败
            native_no_duck = _build_bench_project(
                root / "native_no_duck",
                style_id="style_07",
                native_style_mode=True,
                theme_profile="business_editorial",
                sfx_count=25,
                max_sfx_cues=40,
                bgm_ducking_applied=False,
                applied_music_cues=0,
            )
            res_no_duck = bench_talking_head.score_project(native_no_duck)
            self.assertFalse(res_no_duck["passed"], res_no_duck)
            self.assertFalse(res_no_duck["has_music_breathing"])

            # style_02_unified：仍然严格受 6..14 音效上限与 music_cues 约束，超出即判失败
            s02_over_sfx = _build_bench_project(
                root / "s02_over_sfx",
                style_id="style_02",
                native_style_mode=False,
                theme_profile="style_02_unified",
                sfx_count=25,
                max_sfx_cues=40,
                bgm_ducking_applied=True,
                applied_music_cues=1,
            )
            res_s02_fail = bench_talking_head.score_project(s02_over_sfx)
            self.assertFalse(res_s02_fail["passed"], res_s02_fail)

            s02_valid = _build_bench_project(
                root / "s02_valid",
                style_id="style_02",
                native_style_mode=False,
                theme_profile="style_02_unified",
                sfx_count=10,
                max_sfx_cues=14,
                bgm_ducking_applied=True,
                applied_music_cues=1,
            )
            res_s02_ok = bench_talking_head.score_project(s02_valid)
            self.assertTrue(res_s02_ok["passed"], res_s02_ok)


if __name__ == "__main__":
    unittest.main()
