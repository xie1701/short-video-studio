#!/usr/bin/env python3
"""Opuscar Wave 3 (P3-UX & Docs):
1. 2×2 真渲染物理材质对比卡（Chrome WebGL2 + 无浏览器 Pillow 优雅降级）与大白话零黑话校验
2. 99 款美学契约检索与本地自建风格目录（模拟 ~/lemo-my-styles/）动态发现
3. run_pipeline.py 新 CLI 开关、--opuscar-style 自动升档、--style-frames-only 真实预审产出与卡片零侵扰护栏
4. SKILL.md 行数红线、opuscar-director-craft.md 洁净室合规、改片路由升级与 audit_consistency.py 0 报错
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "short-video-studio"
SCRIPTS_DIR = SKILL_DIR / "scripts"
REFS_DIR = SKILL_DIR / "references"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply_style_spectrum as ASS  # noqa: E402
import director_treatment as DT  # noqa: E402
import run_pipeline as RP  # noqa: E402
from common import detect_browser_renderer, find_bin, read_json, write_json  # noqa: E402
from plan_account_calendar import validate_plain_cn  # noqa: E402

FORBIDDEN_CREDIT_RE = re.compile(r"(?:" + "lemo" + r"lab|" + "opus" + r"\s*5\.5)", re.IGNORECASE)
PRIV_PATH_RE = re.compile(r"/" + r"Users/|C:\\\\Users\\\\")
JARGON_RE = re.compile(
    r"水桶流|漏斗流|痛点|人设|A-roll|B-roll|LUFS|LUT|OCR|Micro-Hook|EDL|FCPXML|WCAG|ASR|VAD|口述稿|提词器|风格谱|流派模板",
    re.IGNORECASE,
)


def _assert_non_blank_image(tc: unittest.TestCase, img_path: Path, min_w: int, min_h: int) -> None:
    tc.assertTrue(img_path.is_file(), f"图像文件未生成：{img_path}")
    tc.assertGreater(img_path.stat().st_size, 4096, f"图像文件过小：{img_path}")
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        tc.assertGreaterEqual(w, min_w, f"图像宽度不足：{w} < {min_w}")
        tc.assertGreaterEqual(h, min_h, f"图像高度不足：{h} < {min_h}")
        arr = np.asarray(rgb, dtype=np.float32)
        tc.assertGreater(float(arr.std()), 15.0, "图像像素方差过低，疑似空白图")
        tc.assertGreater(float(arr.max() - arr.min()), 80.0, "图像动态范围过窄")


class TestOpuscarP3UxAndDocs(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_opuscar_p3_ux_")
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_opuscar_material_menu_card_real_render_and_fallback(self) -> None:
        """真实调用 apply_style_spectrum.py --opuscar-menu-card 生成 2×2 物理材质对比卡并校验降级分支。"""
        out_jpg = self.tmp / "00_opuscar_menu_card.jpg"
        brief_p = self.tmp / "00_creative_brief.json"
        write_json(brief_p, {"topic": "咖啡定价背后的商业心理学", "tone": "sharp_insight"})

        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "apply_style_spectrum.py"),
                "--opuscar-menu-card",
                str(out_jpg),
                "--topic",
                "咖啡定价背后的商业心理学",
                "--brief",
                str(brief_p),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"CLI 失败：\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")

        # CLI stdout 前面可能含 [apply-style] 日志，提取末尾 JSON 对象
        json_start = proc.stdout.find("{")
        self.assertGreaterEqual(json_start, 0, proc.stdout)
        payload = json.loads(proc.stdout[json_start:])

        self.assertTrue(payload["ok"])
        self.assertEqual((payload["width"], payload["height"]), (1080, 1440))
        _assert_non_blank_image(self, out_jpg, min_w=1080, min_h=1440)

        styles = payload["styles"]
        self.assertEqual(len(styles), 4)
        self.assertEqual([s["option"] for s in styles], ["A", "B", "C", "D"])
        self.assertEqual(len({s["compositor_id"] for s in styles}), 4, "4 格物理材质必须互不重复")

        # 若本机有 Chrome + ffmpeg，校验确实走了真实 WebGL2 渲染
        if detect_browser_renderer().get("available") and find_bin("ffmpeg"):
            self.assertEqual(payload["render_backend"], "webgl2_chrome")

        # 全部面向用户文案 100% 大白话、零工程黑话、零第三方落款
        joined_ui = "\n".join(payload.get("rendered_texts") or [])
        validate_plain_cn(joined_ui, context="2x2物理材质对比卡")
        self.assertIsNone(FORBIDDEN_CREDIT_RE.search(joined_ui), joined_ui)
        self.assertEqual(DT.find_extra_tech_jargon(joined_ui), [])

        # 验证无浏览器环境优雅降级 Pillow 质感样卡
        fb_jpg = self.tmp / "00_opuscar_menu_fallback.jpg"
        fb_res = ASS.render_opuscar_material_menu_card(
            fb_jpg,
            topic="手工茶器制作工艺",
            use_browser=False,
        )
        self.assertTrue(fb_res["ok"])
        self.assertEqual(fb_res["render_backend"], "pillow_fallback")
        self.assertEqual([s["option"] for s in fb_res["styles"]], ["A", "B", "C", "D"])
        _assert_non_blank_image(self, fb_jpg, min_w=1080, min_h=1440)

    def test_02_opuscar_search_catalog_and_my_styles(self) -> None:
        """校验 --opuscar-search 检索 99 款美学离线索引及模拟 ~/lemo-my-styles/ 自建风格。"""
        # 1) 检索 99 款离线索引
        proc1 = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "apply_style_spectrum.py"),
                "--opuscar-search",
                "水墨",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        res1 = json.loads(proc1.stdout)
        self.assertGreaterEqual(res1["count"], 1)
        self.assertIn("ink-wash", [s["slug"] for s in res1["styles"]])

        # 2) 模拟用户自建风格目录（不触碰真实 $HOME）
        my_styles_dir = self.tmp / "mock_my_styles"
        custom_dir = my_styles_dir / "amber-lacquer-craft"
        custom_dir.mkdir(parents=True)
        write_json(
            custom_dir / "style.json",
            {
                "slug": "amber-lacquer-craft",
                "cn": "琥珀大漆手工艺",
                "en": "Amber Lacquer Craft",
                "surface_tone": "paper",
                "builtin_compositor": "ink_wash_paper",
                "line_cn": "温润漆面光泽与金箔细节质感",
            },
        )
        (custom_dir / "STYLE.md").write_text("# Amber Lacquer Custom\n", encoding="utf-8")

        proc2 = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "apply_style_spectrum.py"),
                "--opuscar-search",
                "琥珀大漆",
                "--my-styles",
                str(my_styles_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        res2 = json.loads(proc2.stdout)
        self.assertEqual(res2["byol"]["my_styles_count"], 1)
        self.assertTrue(
            any(s["slug"] == "amber-lacquer-craft" and s.get("source") == "my_styles" for s in res2["styles"]),
            res2,
        )

    def test_03_run_pipeline_cli_defaults_auto_upgrade_and_replica_lock(self) -> None:
        """校验 run_pipeline.py 新 CLI 默认值、--opuscar-style 自动升档与 replica 护栏。"""
        parser = RP.build_argument_parser()

        # 1) 默认值严格向后兼容
        d_args = parser.parse_args([])
        self.assertEqual(d_args.visual_engine, "legacy")
        self.assertIsNone(d_args.opuscar_style)
        self.assertEqual(d_args.card_renderer, "legacy")
        self.assertFalse(d_args.style_frames_only)
        d_modes = RP.resolve_runtime_modes(d_args, argv=[])
        self.assertEqual(d_modes["visual_engine"], "legacy")
        self.assertEqual(d_modes["card_renderer"], "legacy")
        self.assertFalse(d_modes["style_frames_only"])

        # 2) 仅传 --opuscar-style 自动升档 visual_engine -> opuscar
        argv_up = ["--opuscar-style", "blueprint"]
        up_args = parser.parse_args(argv_up)
        up_modes = RP.resolve_runtime_modes(up_args, argv=argv_up)
        self.assertEqual(up_modes["visual_engine"], "opuscar")
        self.assertEqual(up_modes["opuscar_style"], "blueprint")

        # 3) 显式指定 --visual-engine legacy 时尊重用户不升档
        argv_keep = ["--visual-engine", "legacy", "--opuscar-style", "blueprint"]
        keep_args = parser.parse_args(argv_keep)
        keep_modes = RP.resolve_runtime_modes(keep_args, argv=argv_keep)
        self.assertEqual(keep_modes["visual_engine"], "legacy")

        # 4) replica 模式强制忽略 --card-renderer opuscar
        argv_rep = ["--creative-mode", "replica", "--card-renderer", "opuscar", "--opuscar-style", "watercolor"]
        rep_args = parser.parse_args(argv_rep)
        rep_modes = RP.resolve_runtime_modes(rep_args, argv=argv_rep)
        self.assertEqual(rep_modes["creative_mode"], "replica")
        self.assertEqual(rep_modes["card_renderer"], "legacy")

    def test_04_card_renderer_isolation_for_gold_styles_and_replica(self) -> None:
        """严守 style_01/02/03/17 与 replica 模式零侵扰；editorial 非黄金风格精准透传卡片与 0ms 物理拟音。"""
        # 黄金风格与 replica 均严禁激活
        for gold_sid in ("style_01", "style_02", "style_03", "style_17"):
            pol = RP.resolve_effective_card_renderer(
                "opuscar",
                creative_mode="editorial",
                style_id=gold_sid,
                opuscar_style="ink-wash",
            )
            self.assertFalse(pol["enabled"], gold_sid)
            self.assertEqual(pol["renderer"], "legacy")

        pol_rep = RP.resolve_effective_card_renderer(
            "opuscar",
            creative_mode="replica",
            style_id="style_11",
            opuscar_style="watercolor",
        )
        self.assertFalse(pol_rep["enabled"])
        self.assertEqual(pol_rep["reason"], "replica_mode_protected")

        # 确认关闭时一字节都不触碰 EDL/Packaging
        pdir_locked = self.tmp / "p_locked"
        pdir_locked.mkdir()
        orig_edl = {
            "fps": 30,
            "total_duration_sec": 3.0,
            "clips": [{"clip_id": "c1", "pip_layout": {"mode": "concept_diagram_pip", "panel_title": "原卡"}}],
        }
        orig_pkg = {
            "visual_elements": [{"id": "e1", "kind": "kinetic_callout", "start_frame": 15, "end_frame": 75, "text_or_asset": "要点"}],
            "sfx_cues": [],
        }
        write_json(pdir_locked / "04_edl.json", orig_edl)
        write_json(pdir_locked / "06_packaging.json", orig_pkg)
        self.assertEqual(RP._apply_opuscar_card_directive_to_edl(pdir_locked, pol_rep), 0)
        self.assertFalse(RP._apply_opuscar_card_directive_to_packaging(pdir_locked, pol_rep)["enabled"])
        self.assertEqual(read_json(pdir_locked / "04_edl.json"), orig_edl)
        self.assertEqual(read_json(pdir_locked / "06_packaging.json"), orig_pkg)

        # editorial + 非黄金风格 style_11 精准激活并写入材质 + 挂接 0ms 物理拟音
        pol_ok = RP.resolve_effective_card_renderer(
            "opuscar",
            creative_mode="editorial",
            style_id="style_11",
            opuscar_style="watercolor",
        )
        self.assertTrue(pol_ok["enabled"])
        self.assertEqual(pol_ok["material"], "watercolor_journal")

        pdir_ed = self.tmp / "p_editorial"
        pdir_ed.mkdir()
        write_json(pdir_ed / "04_edl.json", orig_edl)
        write_json(pdir_ed / "06_packaging.json", orig_pkg)
        touched_edl = RP._apply_opuscar_card_directive_to_edl(pdir_ed, pol_ok)
        self.assertEqual(touched_edl, 1)
        edl_after = read_json(pdir_ed / "04_edl.json")
        self.assertEqual(edl_after["clips"][0]["pip_layout"]["card_renderer"], "opuscar")
        self.assertEqual(edl_after["clips"][0]["pip_layout"]["opuscar_material"], "watercolor_journal")

        pkg_res = RP._apply_opuscar_card_directive_to_packaging(pdir_ed, pol_ok)
        self.assertTrue(pkg_res["enabled"])
        self.assertEqual(pkg_res["touched_elements"], 1)
        self.assertTrue(pkg_res["foley"]["applied"])
        self.assertGreaterEqual(pkg_res["foley"]["count"], 1)
        pkg_after = read_json(pdir_ed / "06_packaging.json")
        self.assertEqual(pkg_after["visual_elements"][0]["opuscar_material"], "watercolor_journal")
        self.assertTrue(pkg_after.get("opuscar_foley_applied"))
        self.assertTrue((pdir_ed / "06_sfx_track.wav").is_file())

    def test_05_run_pipeline_style_frames_only_real_artifacts(self) -> None:
        """真实调用 run_pipeline.py --style-frames-only 校验 00_treatment.json + 00_导演构想单.md + 00_style_frames_3up.png 产出并提前退出。"""
        if not detect_browser_renderer().get("available") or not find_bin("ffmpeg"):
            self.skipTest("需要可用无头 Chrome 与 FFmpeg 运行三帧实码预审")

        ws_root = self.tmp / "ws_sf"
        env = dict(os.environ)
        env["SVS_NON_INTERACTIVE"] = "1"

        # 1) --mode knowledge-animation --style-frames-only
        p_ka = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "run_pipeline.py"),
                "--account", "sf_demo",
                "--project-id", "ka_sf_01",
                "--workspace-root", str(ws_root),
                "--track", "creator",
                "--mode", "knowledge-animation",
                "--anim-title", "咖啡定价逻辑",
                "--anim-idea", "中间选项其实是利润锚点",
                "--anim-ratio", "9x16",
                "--opuscar-style", "ink-wash",
                "--style-frames-only",
                "--non-interactive",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            check=False,
        )
        self.assertEqual(p_ka.returncode, 0, f"KA style-frames-only 失败：\nSTDOUT:{p_ka.stdout}\nSTDERR:{p_ka.stderr}")
        pdir_ka = ws_root / "accounts" / "sf_demo" / "projects" / "ka_sf_01" / "pipeline"
        tr_json = pdir_ka / "00_treatment.json"
        tr_md = pdir_ka / "00_导演构想单.md"
        sf_png = pdir_ka / "00_style_frames_3up.png"
        self.assertTrue(tr_json.is_file())
        self.assertTrue(tr_md.is_file())
        _assert_non_blank_image(self, sf_png, min_w=1200, min_h=900)
        self.assertFalse((pdir_ka / "output_final.mp4").exists(), "--style-frames-only 不应进入全片渲染")

        tr_doc = read_json(tr_json)
        self.assertEqual(tr_doc["compositor_id"], "ink_wash_paper")
        audit_ppt = DT.audit_treatment_anti_ppt(tr_doc)
        self.assertTrue(audit_ppt["passed"], audit_ppt)
        md_txt = tr_md.read_text(encoding="utf-8")
        validate_plain_cn(md_txt, context="构想单")
        self.assertIsNone(FORBIDDEN_CREDIT_RE.search(md_txt))

        # 2) --mode code-video --style-frames-only
        p_cv = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "run_pipeline.py"),
                "--account", "sf_demo",
                "--project-id", "cv_sf_01",
                "--workspace-root", str(ws_root),
                "--track", "creator",
                "--mode", "code-video",
                "--topic", "三步看懂芯片封装散热原理",
                "--visual-engine", "opuscar",
                "--opuscar-style", "blueprint",
                "--style-frames-only",
                "--non-interactive",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            check=False,
        )
        self.assertEqual(p_cv.returncode, 0, f"CV style-frames-only 失败：\nSTDOUT:{p_cv.stdout}\nSTDERR:{p_cv.stderr}")
        pdir_cv = ws_root / "accounts" / "sf_demo" / "projects" / "cv_sf_01" / "pipeline"
        self.assertTrue((pdir_cv / "00_treatment.json").is_file())
        self.assertTrue((pdir_cv / "00_导演构想单.md").is_file())
        _assert_non_blank_image(self, pdir_cv / "00_style_frames_3up.png", min_w=1200, min_h=900)
        self.assertFalse((pdir_cv / "output_final.mp4").exists())
        self.assertEqual(read_json(pdir_cv / "00_treatment.json")["compositor_id"], "blueprint_draft")

    def test_06_docs_skill_limit_craft_router_and_audit_consistency(self) -> None:
        """校验 SKILL.md <= 160 行、opuscar-director-craft.md 合规、改片路由 >= 20 条与 audit_consistency.py 0 报错。"""
        skill_txt = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        skill_lines = skill_txt.splitlines()
        self.assertLessEqual(len(skill_lines), 160, f"SKILL.md 超长：{len(skill_lines)} 行")
        self.assertLessEqual(len(skill_lines), 142, f"SKILL.md 应严控在 <= 142 行，实际 {len(skill_lines)} 行")
        for tok in (
            "references/opuscar-director-craft.md",
            "--opuscar-menu-card",
            "--style-frames-only",
            "--visual-engine opuscar",
            "--card-renderer opuscar",
        ):
            self.assertIn(tok, skill_txt, f"SKILL.md 缺少 Wave 3 导航项：{tok}")

        craft_md = REFS_DIR / "opuscar-director-craft.md"
        self.assertTrue(craft_md.is_file(), "缺少 references/opuscar-director-craft.md")
        craft_txt = craft_md.read_text(encoding="utf-8")
        self.assertIsNone(FORBIDDEN_CREDIT_RE.search(craft_txt), "opuscar-director-craft.md 禁止出现违禁落款")
        self.assertIsNone(PRIV_PATH_RE.search(craft_txt), "opuscar-director-craft.md 禁止出现本机绝对路径")
        for tok in (
            "00_treatment.json",
            "00_导演构想单.md",
            "00_style_frames_3up.png",
            "ink_wash_paper",
            "risograph_print",
            "blueprint_draft",
            "archive_lighttable",
            "watercolor_journal",
            "crt_phosphor",
            "99 款美学契约",
            "--card-renderer opuscar",
            "style_01",
            "--install-3d",
            "--install-sampler",
        ):
            self.assertIn(tok, craft_txt, f"opuscar-director-craft.md 缺少关键章节内容：{tok}")

        # 校验 interactive-coach-protocol.md 新增 3 条口语改片路由（总计 >= 20 条）且零黑话
        proto_txt = (REFS_DIR / "interactive-coach-protocol.md").read_text(encoding="utf-8")
        self.assertIsNone(JARGON_RE.search(proto_txt))
        self.assertIsNone(FORBIDDEN_CREDIT_RE.search(proto_txt))
        sec4 = re.search(r"##\s*四、[^\n]*\n(.*?)(?=\n##\s*五、|\Z)", proto_txt, re.S)
        self.assertIsNotNone(sec4)
        rows = re.findall(r"^\|\s*(\d+)\s*\|", sec4.group(1), re.M)
        self.assertGreaterEqual(len(rows), 20, f"改片路由表应至少 20 条，实际 {len(rows)} 条")
        for kw in ("换画风或物理材质", "微调叠层卡片风格或关掉卡片", "调轻/换物理配乐与留白节奏"):
            self.assertIn(kw, sec4.group(1), f"改片路由表缺少新增口语场景：{kw}")

        # 校验 cli-and-engineering-notes.md 与 README.md 零落款、零绝对路径
        for doc_p in (REFS_DIR / "cli-and-engineering-notes.md", ROOT / "README.md"):
            txt = doc_p.read_text(encoding="utf-8")
            self.assertIsNone(FORBIDDEN_CREDIT_RE.search(txt), f"{doc_p.name} 发现违禁落款")
            self.assertIsNone(PRIV_PATH_RE.search(txt), f"{doc_p.name} 发现本机绝对路径")

        # 实跑 dev_tools/audit_consistency.py 必须 0 报错
        spec = importlib.util.spec_from_file_location("audit_consistency", ROOT / "dev_tools" / "audit_consistency.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.main(), 0, "dev_tools/audit_consistency.py 必须 0 报错通过")


if __name__ == "__main__":
    unittest.main()
