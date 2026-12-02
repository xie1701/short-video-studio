#!/usr/bin/env python3
"""Wave 1 (P0) 回归测试：MIT 白名单 Vendoring、99 套离线美学索引、BYOL 桥接、Tier 2 扩展与发版/合规门禁。"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "short-video-studio"
SCRIPTS_DIR = SKILL_DIR / "scripts"
ASSETS_DIR = SKILL_DIR / "assets"
DEV_TOOLS_DIR = ROOT / "dev_tools"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_and_setup as CAS  # noqa: E402
import opuscar_bridge as OB  # noqa: E402

FORBIDDEN_MAC_HOME = "/" + "Users/"
FORBIDDEN_LINUX_HOME = "/" + "home/"

EXPECTED_COMPOSITORS = [
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
]

REQUIRED_STYLE_FIELDS = (
    "slug",
    "num",
    "en",
    "cn",
    "category_en",
    "category_cn",
    "film",
    "film_cn",
    "line",
    "line_cn",
    "uses",
    "frame_sec",
    "dur",
    "engine_tier",
    "surface_tone",
    "builtin_compositor",
)


def _load_dev_tool(module_name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(module_name, DEV_TOOLS_DIR / file_name)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestOpuscarCatalogAndCompositorClosure(unittest.TestCase):
    """验证 99 套离线美学索引结构、派生字段与 6 套内置合成器闭环。"""

    def test_99_styles_index_schema_and_routing_integrity(self) -> None:
        idx = OB.load_styles_index()
        self.assertTrue(idx.get("schema_version"))
        self.assertEqual(idx.get("total_styles"), 99)
        self.assertEqual(idx.get("builtin_compositors"), EXPECTED_COMPOSITORS)

        styles = idx.get("styles") or []
        self.assertEqual(len(styles), 99)

        slugs = set()
        nums = set()
        tiers: dict[str, int] = {}
        tones: dict[str, int] = {}
        compositors_used: set[str] = set()
        by_slug = {}

        for item in styles:
            for key in REQUIRED_STYLE_FIELDS:
                self.assertIn(key, item, f"风格 {item.get('slug')} 缺少必填字段 {key}")
            slug = item["slug"]
            self.assertFalse(slug.startswith("_"), f"不应收录模板目录: {slug}")
            self.assertNotIn(slug, slugs, f"重复 slug: {slug}")
            slugs.add(slug)
            nums.add(item["num"])
            by_slug[slug] = item

            self.assertIn(
                item["engine_tier"],
                ("builtin_2d_webgl", "byol_2d_webgl", "tier2_3d", "tier2_image"),
                slug,
            )
            self.assertIn(item["surface_tone"], ("dark", "light", "paper"), slug)
            self.assertIn(item["builtin_compositor"], EXPECTED_COMPOSITORS, slug)

            tiers[item["engine_tier"]] = tiers.get(item["engine_tier"], 0) + 1
            tones[item["surface_tone"]] = tones.get(item["surface_tone"], 0) + 1
            compositors_used.add(item["builtin_compositor"])

        self.assertEqual(len(nums), 99)
        self.assertEqual(compositors_used, set(EXPECTED_COMPOSITORS))
        self.assertEqual(tiers.get("tier2_image"), 3)
        self.assertTrue(23 <= tiers.get("tier2_3d", 0) <= 24, f"tier2_3d 数量应为 23-24，实际 {tiers}")
        self.assertGreaterEqual(tiers.get("builtin_2d_webgl", 0), 6)

        # 关键代表风格路由与底色准确性
        self.assertEqual(by_slug["ink-wash"]["surface_tone"], "paper")
        self.assertEqual(by_slug["ink-wash"]["builtin_compositor"], "ink_wash_paper")
        self.assertEqual(by_slug["risograph"]["surface_tone"], "paper")
        self.assertEqual(by_slug["risograph"]["builtin_compositor"], "risograph_print")
        self.assertEqual(by_slug["watercolor"]["surface_tone"], "paper")
        self.assertEqual(by_slug["watercolor"]["builtin_compositor"], "watercolor_journal")
        self.assertEqual(by_slug["blueprint"]["surface_tone"], "dark")
        self.assertEqual(by_slug["blueprint"]["builtin_compositor"], "blueprint_draft")
        self.assertEqual(by_slug["ascii-crt"]["surface_tone"], "dark")
        self.assertEqual(by_slug["ascii-crt"]["builtin_compositor"], "crt_phosphor")
        self.assertEqual(by_slug["archive-lighttable"]["surface_tone"], "light")
        self.assertEqual(by_slug["archive-lighttable"]["builtin_compositor"], "archive_lighttable")

        # 指定 Three.js / 3D 风格与 image-generation 风格归类正确
        for s3d in (
            "brick-toy", "teardown", "map-explainer", "white-model", "data-physical",
            "backrooms", "hd-2d", "paper-lantern", "security-xray", "thermal-camera", "desktop-flythrough",
        ):
            self.assertEqual(by_slug[s3d]["engine_tier"], "tier2_3d", s3d)
        for simg in ("text-flash-cuts", "comic-history", "manga-panels"):
            self.assertEqual(by_slug[simg]["engine_tier"], "tier2_image", simg)
            self.assertIn("image-generation", by_slug[simg].get("needs") or [], simg)

        # 两位外贡作者署名保留完整，且不含受限角色/商标
        self.assertEqual((by_slug["memphis-diorama"].get("by") or {}).get("name"), "EianLu")
        self.assertEqual((by_slug["crayon-world"].get("by") or {}).get("name"), "2nd1st")
        ls_txt = json.dumps(by_slug["living-screencast"], ensure_ascii=False).lower()
        self.assertNotIn("clawd", ls_txt)
        self.assertNotIn("claude", ls_txt)

    def test_all_99_styles_resolve_cleanly_without_byol(self) -> None:
        idx = OB.load_styles_index()
        with tempfile.TemporaryDirectory() as td:
            empty_home = Path(td) / "empty_byol"
            empty_home.mkdir()
            empty_my = Path(td) / "empty_my_styles"
            empty_my.mkdir()

            for item in idx["styles"]:
                c = OB.resolve_style_contract(
                    item["slug"],
                    home_override=empty_home,
                    my_styles_override=empty_my,
                )
                self.assertEqual(c["slug"], item["slug"])
                self.assertIn(c["builtin_compositor"], EXPECTED_COMPOSITORS)
                self.assertEqual(c["sound_family"], c["builtin_compositor"])
                self.assertIn(c["surface_tone"], ("dark", "light", "paper"))
                self.assertFalse(c["byol_available"])
                self.assertIsNone(c["byol_style_md_path"])
                self.assertTrue(c["fallback_notice"], f"{item['slug']} 无 BYOL 时应有温和中文提示")
                if c["builtin_compositor"] in ("ink_wash_paper", "risograph_print", "watercolor_journal"):
                    self.assertEqual(c["cadence_fps"], 12)
                else:
                    self.assertEqual(c["cadence_fps"], 30)


class TestOpuscarBridgeDualStateAndDiscovery(unittest.TestCase):
    """验证 BYOL 有库/无库双态、my-styles 临时发现、推荐检索、Tier 2 状态与 CLI。"""

    def test_byol_present_and_absent_dual_states(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_byol = root / "no_byol"
            empty_byol.mkdir()
            empty_my = root / "no_my"

            # 无库态
            st_off = OB.detect_byol_library(home_override=empty_byol, my_styles_override=empty_my)
            self.assertFalse(st_off["available"])
            self.assertIsNone(st_off["root"])
            self.assertEqual(st_off["style_md_count"], 0)
            self.assertEqual(st_off["my_styles_count"], 0)

            c_off = OB.resolve_style_contract("ink-wash", home_override=empty_byol, my_styles_override=empty_my)
            self.assertFalse(c_off["byol_available"])
            self.assertIsNone(c_off["byol_style_md_path"])
            self.assertIn("离线", c_off["fallback_notice"])

            # 有库态（仅返回本地真实路径，绝不拷贝内容）
            mock_byol = root / "mock_byol"
            for s in ("ink-wash", "blueprint"):
                d = mock_byol / "styles" / s
                d.mkdir(parents=True)
                (d / "STYLE.md").write_text(f"# Mock local doc for {s}\n", encoding="utf-8")

            st_on = OB.detect_byol_library(home_override=mock_byol, my_styles_override=empty_my)
            self.assertTrue(st_on["available"])
            self.assertEqual(st_on["root"], str(mock_byol.resolve()))
            self.assertEqual(st_on["style_md_count"], 2)

            c_on = OB.resolve_style_contract("ink-wash", home_override=mock_byol, my_styles_override=empty_my)
            self.assertTrue(c_on["byol_available"])
            self.assertEqual(c_on["byol_style_md_path"], str((mock_byol / "styles" / "ink-wash" / "STYLE.md").resolve()))
            self.assertIsNone(c_on["fallback_notice"])
            self.assertNotIn("Mock local doc", json.dumps(c_on, ensure_ascii=False))

            # 环境变量 LEMO_OPUSCAR_HOME 动态发现
            with mock.patch.dict(os.environ, {"LEMO_OPUSCAR_HOME": str(mock_byol), "LEMO_MY_STYLES_DIR": str(empty_my)}):
                st_env = OB.detect_byol_library()
                self.assertTrue(st_env["available"])
                self.assertEqual(st_env["root"], str(mock_byol.resolve()))

            # 也支持按内置合成器名别名直接解析
            c_alias = OB.resolve_style_contract("blueprint_draft", home_override=mock_byol, my_styles_override=empty_my)
            self.assertEqual(c_alias["slug"], "blueprint")
            self.assertEqual(c_alias["cadence_fps"], 30)

    def test_my_styles_discovery_and_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_byol = root / "empty_byol"
            empty_byol.mkdir()
            my_dir = root / "my_styles"
            custom = my_dir / "brand-ink-custom"
            custom.mkdir(parents=True)
            (custom / "style.json").write_text(
                json.dumps({
                    "slug": "brand-ink-custom",
                    "en": "Brand Ink Custom",
                    "cn": "品牌水墨定制",
                    "surface_tone": "paper",
                    "builtin_compositor": "ink_wash_paper",
                    "uses": ["品牌宣传", "茶室"],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (custom / "STYLE.md").write_text("# Custom Brand Style\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"LEMO_MY_STYLES_DIR": str(my_dir)}):
                st = OB.detect_byol_library(home_override=empty_byol)
                self.assertEqual(st["my_styles_dir"], str(my_dir.resolve()))
                self.assertEqual(st["my_styles_count"], 1)

                all_with_my = OB.list_styles(include_my_styles=True)
                all_without_my = OB.list_styles(include_my_styles=False)
                self.assertEqual(len(all_without_my), 99)
                self.assertEqual(len(all_with_my), 100)

                hits = OB.search_styles("品牌水墨定制", include_my_styles=True)
                self.assertTrue(any(h["slug"] == "brand-ink-custom" for h in hits))

                c = OB.resolve_style_contract("brand-ink-custom", home_override=empty_byol)
                self.assertEqual(c["source"], "my_styles")
                self.assertTrue(c["byol_available"])
                self.assertEqual(c["byol_style_md_path"], str((custom / "STYLE.md").resolve()))
                self.assertEqual(c["builtin_compositor"], "ink_wash_paper")
                self.assertEqual(c["cadence_fps"], 12)

    def test_recommend_search_and_tier2_status(self) -> None:
        # 1. 差异化推荐优先覆盖不同内置物理材质合成器
        recs_tea = OB.recommend_styles(topic="国风茶文化非遗", tone="诗意留白", limit=4)
        self.assertEqual(len(recs_tea), 4)
        self.assertEqual(recs_tea[0]["builtin_compositor"], "ink_wash_paper")
        self.assertEqual(len({r["builtin_compositor"] for r in recs_tea}), 4)

        recs_eng = OB.recommend_styles(topic="硬件电路架构原理拆解", tone="硬核科普", limit=4)
        self.assertEqual(recs_eng[0]["builtin_compositor"], "blueprint_draft")

        recs_dark = OB.recommend_styles(topic="科技发布", surface_tone="dark", limit=4)
        self.assertEqual(len(recs_dark), 4)
        self.assertTrue(all(r["surface_tone"] == "dark" for r in recs_dark))

        # 2. 搜索支持中英文/分类/过滤
        s_hits = OB.search_styles("孔版", surface_tone="paper", limit=5)
        self.assertGreaterEqual(len(s_hits), 1)
        self.assertEqual(s_hits[0]["slug"], "risograph")

        # 3. Tier 2 状态检测（缺失与就绪双态）
        with tempfile.TemporaryDirectory() as td:
            troot = Path(td)
            nt_dir = troot / "node_tools"
            models_dir = troot / "models"
            empty_home = troot / "byol_home"

            t2_off = OB.get_tier2_status(node_tools_dir=nt_dir, home_override=empty_home, models_dir=models_dir)
            self.assertFalse(t2_off["three"]["available"])
            self.assertFalse(t2_off["sampler"]["available"])
            self.assertIn("--install-3d", t2_off["three"]["install_cmd"])
            self.assertIn("--install-sampler", t2_off["sampler"]["install_cmd"])

            (nt_dir / "node_modules" / "three").mkdir(parents=True)
            (models_dir / "instruments" / "piano").mkdir(parents=True)
            (models_dir / "instruments" / "piano" / "piano.sfz").write_text("<group>\n", encoding="utf-8")

            t2_on = OB.get_tier2_status(node_tools_dir=nt_dir, home_override=empty_home, models_dir=models_dir)
            self.assertTrue(t2_on["three"]["available"])
            self.assertTrue(t2_on["sampler"]["available"])
            self.assertIsNotNone(t2_on["three"]["path"])
            self.assertIsNotNone(t2_on["sampler"]["path"])

    def test_bridge_cli_commands(self) -> None:
        script = str(SCRIPTS_DIR / "opuscar_bridge.py")
        with tempfile.TemporaryDirectory() as td:
            empty_home = Path(td) / "no_byol"
            empty_home.mkdir()
            empty_my = Path(td) / "no_my"

            for argv, check_fn in (
                (["--list", "--no-my-styles", "--json"], lambda d: self.assertEqual(d["count"], 99)),
                (["--search", "水墨", "--no-my-styles", "--json"], lambda d: self.assertGreaterEqual(d["count"], 1)),
                (["--recommend", "--topic", "美食旅行", "--json"], lambda d: self.assertEqual(d["count"], 4)),
                (
                    ["--resolve", "risograph", "--home", str(empty_home), "--my-styles", str(empty_my), "--json"],
                    lambda d: (
                        self.assertEqual(d["builtin_compositor"], "risograph_print"),
                        self.assertFalse(d["byol_available"]),
                    ),
                ),
                (
                    ["--status", "--home", str(empty_home), "--my-styles", str(empty_my), "--json"],
                    lambda d: (
                        self.assertEqual(d["catalog"]["total_styles"], 99),
                        self.assertFalse(d["byol"]["available"]),
                    ),
                ),
            ):
                r = subprocess.run([sys.executable, script, *argv], capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, 0, f"{argv} failed: {r.stderr}")
                payload = json.loads(r.stdout)
                check_fn(payload)


class TestCheckAndSetupAndReleasePackaging(unittest.TestCase):
    """验证 check_and_setup 新参数与既有契约保护，以及 build_release_zips 合规打包与排除。"""

    def test_check_and_setup_cli_flags_and_contracts(self) -> None:
        # 严禁破坏 CORE_PIP_PKGS 既有契约
        self.assertEqual(
            CAS.CORE_PIP_PKGS,
            ["pillow", "numpy", "scipy", "edge-tts", "fonttools", "pypinyin"],
        )
        self.assertEqual(CAS.AUDIO_PHYSICS_PKGS, ["numba"])
        self.assertEqual(CAS.THREE_JS_VERSION, "0.170.0")

        parser = CAS.build_argument_parser()
        args = parser.parse_args(["--install-3d", "--install-sampler", "--offline", "--check-only"])
        self.assertTrue(args.install_3d)
        self.assertTrue(args.install_sampler)
        self.assertTrue(args.offline)
        self.assertTrue(args.check_only)

        with tempfile.TemporaryDirectory() as td:
            troot = Path(td)
            nt_dir = troot / "node_tools"
            models_dir = troot / "models"
            empty_byol = troot / "no_byol"

            # --install-3d 在 offline 模式下不联网、不报错
            res_3d = CAS.ensure_three_ready("npm", "node", install=True, offline=True, node_tools_dir=nt_dir)
            self.assertFalse(res_3d["available"])

            # --install-sampler 在 offline 模式下初始化目录与 README，放入样例后可探测就绪
            res_smp = CAS.ensure_sampler_ready(
                sys.executable,
                install=True,
                offline=True,
                models_root=models_dir,
                home_override=empty_byol,
                pkg_status={"soundfile": True, "soxr": True},
            )
            self.assertTrue(res_smp["initialized"])
            self.assertFalse(res_smp["available"])
            self.assertTrue((models_dir / "instruments" / "README.txt").is_file())

            (models_dir / "instruments" / "harp.wav").write_bytes(b"RIFF")
            res_smp2 = CAS.ensure_sampler_ready(
                sys.executable,
                install=False,
                offline=True,
                models_root=models_dir,
                home_override=empty_byol,
            )
            self.assertTrue(res_smp2["available"])

        # 实跑 --check-only 正常退出并输出 numba / Tier2 状态
        r = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_and_setup.py"), "--check-only"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("numba:", r.stdout)
        self.assertIn("Tier2 3D组件", r.stdout)
        self.assertIn("Tier2 采样库", r.stdout)

    def test_build_release_zips_includes_opuscar_and_excludes_upstream_md_and_forensic(self) -> None:
        brz = _load_dev_tool("build_release_zips_test", "build_release_zips.py")

        with tempfile.TemporaryDirectory() as td:
            troot = Path(td)
            mock_skill = troot / "mock_skill"
            out_dir = troot / "dist"

            # 复制必要的真实合规与核心文件到 mock_skill，并故意塞入禁止随包分发的文件
            for rel in brz.OPUSCAR_REQUIRED_FILES:
                dst = mock_skill / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(SKILL_DIR / rel, dst)

            # 模拟同波次落盘的 opuscar_runtime 与 opuscar_audio，验证会被打入 ZIP
            (mock_skill / "assets" / "opuscar_runtime").mkdir(parents=True, exist_ok=True)
            (mock_skill / "assets" / "opuscar_runtime" / "camera_rig.js").write_text("// ok\n", encoding="utf-8")
            (mock_skill / "scripts" / "opuscar_audio").mkdir(parents=True, exist_ok=True)
            (mock_skill / "scripts" / "opuscar_audio" / "pluck.py").write_text("# ok\n", encoding="utf-8")

            # 故意放入禁止打包的上游非 MIT 文档与 forensic/ 目录
            (mock_skill / "assets" / "opuscar_catalog" / "STYLE.md").write_text("# forbidden\n", encoding="utf-8")
            (mock_skill / "DIRECTOR.md").write_text("# forbidden\n", encoding="utf-8")
            (mock_skill / "DEMO.md").write_text("# forbidden\n", encoding="utf-8")
            (mock_skill / "forensic").mkdir(parents=True, exist_ok=True)
            (mock_skill / "forensic" / "internal.json").write_text("{}\n", encoding="utf-8")

            zip_path = brz.build_target_zip(
                "macos-arm64",
                out_dir=out_dir,
                include_wheels=False,
                include_ml=False,
                whisper_model="",
                include_node_tools=False,
                include_sensevoice=False,
                skill_src=mock_skill,
            )
            self.assertTrue(zip_path.is_file())

            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())

            for rel in brz.OPUSCAR_REQUIRED_FILES:
                self.assertIn(f"short-video-studio/{rel}", names, f"ZIP 缺少 {rel}")
            self.assertIn("short-video-studio/assets/opuscar_runtime/camera_rig.js", names)
            self.assertIn("short-video-studio/scripts/opuscar_audio/pluck.py", names)

            for name in names:
                base = Path(name).name.upper()
                self.assertNotIn(base, {"STYLE.MD", "DIRECTOR.MD", "DEMO.MD", "TECHNIQUE.MD", "MY-STYLES.MD"}, name)
                self.assertNotIn("forensic", Path(name).parts, name)

            # verify_staged_release_tree 必须拦截未被过滤的违规文件
            bad_stage = troot / "bad_stage"
            bad_skill = bad_stage / "short-video-studio"
            shutil.copytree(mock_skill, bad_skill)
            with self.assertRaises(RuntimeError):
                brz.verify_staged_release_tree(bad_stage, bad_skill)


class TestComplianceAndAuditConsistency(unittest.TestCase):
    """验证 MIT 署名、零个人绝对路径、零上游 .md 落盘及 audit_consistency 合规门禁。"""

    def test_vendored_files_and_notices_integrity_and_zero_private_paths(self) -> None:
        mit_txt = (SKILL_DIR / "LICENSES" / "MIT-LemoLab.txt").read_text(encoding="utf-8")
        self.assertIn("MIT License", mit_txt)
        self.assertIn("Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab", mit_txt)
        self.assertIn("EianLu", mit_txt)
        self.assertIn("2nd1st", mit_txt)

        notices = (SKILL_DIR / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        for must_have in (
            "Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab",
            "EianLu",
            "2nd1st",
            "assets/opuscar_vendor/lib.js",
            "assets/opuscar_vendor/crt.js",
            "assets/opuscar_vendor/readcheck.mjs",
            "assets/opuscar_vendor/three_post.js",
            "scripts/opuscar_audio/pluck.py",
            "scripts/opuscar_audio/sfx.py",
            "assets/opuscar_catalog/styles_index.json",
            "CC BY-NC 4.0",
            "ADDITIONAL PERMISSION",
        ):
            self.assertIn(must_have, notices, f"THIRD_PARTY_NOTICES.md 缺少 {must_have!r}")

        # 4 个 vendored MIT JS/MJS 文件完整且带 SPDX MIT 标识
        for fname in ("lib.js", "crt.js", "readcheck.mjs", "three_post.js"):
            vp = ASSETS_DIR / "opuscar_vendor" / fname
            self.assertTrue(vp.is_file(), f"缺少 vendored 文件: {vp}")
            txt = vp.read_text(encoding="utf-8")
            self.assertIn("SPDX-License-Identifier: MIT", txt, fname)
            self.assertNotIn(FORBIDDEN_MAC_HOME, txt, fname)
            self.assertNotIn(FORBIDDEN_LINUX_HOME, txt, fname)

        # 本任务全部新增/修改文件零个人绝对路径
        owned_files = [
            SKILL_DIR / "LICENSES" / "MIT-LemoLab.txt",
            SKILL_DIR / "THIRD_PARTY_NOTICES.md",
            ASSETS_DIR / "opuscar_vendor" / "lib.js",
            ASSETS_DIR / "opuscar_vendor" / "crt.js",
            ASSETS_DIR / "opuscar_vendor" / "readcheck.mjs",
            ASSETS_DIR / "opuscar_vendor" / "three_post.js",
            ASSETS_DIR / "opuscar_catalog" / "styles_index.json",
            SCRIPTS_DIR / "opuscar_bridge.py",
            SCRIPTS_DIR / "check_and_setup.py",
            DEV_TOOLS_DIR / "build_release_zips.py",
            DEV_TOOLS_DIR / "audit_consistency.py",
            Path(__file__).resolve(),
        ]
        for fp in owned_files:
            body = fp.read_text(encoding="utf-8")
            self.assertNotIn(FORBIDDEN_MAC_HOME, body, f"{fp.name} 不应包含个人家目录路径")
            self.assertNotIn(FORBIDDEN_LINUX_HOME, body, f"{fp.name} 不应包含 Linux 家目录绝对路径")

        # 严禁上游非 MIT .md 落盘在 short-video-studio/ 中
        forbidden_md = {"STYLE.MD", "DEMO.MD", "DIRECTOR.MD", "TECHNIQUE.MD", "MY-STYLES.MD"}
        for p in SKILL_DIR.rglob("*"):
            if p.is_file():
                self.assertNotIn(p.name.upper(), forbidden_md, f"仓库内不得出现上游非 MIT 文档: {p}")

    def test_audit_consistency_passes_and_catches_compliance_violations(self) -> None:
        r = subprocess.run(
            [sys.executable, str(DEV_TOOLS_DIR / "audit_consistency.py")],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            check=False,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS", r.stdout)

        ac = _load_dev_tool("audit_consistency_test", "audit_consistency.py")

        # 1. check_opuscar_compliance 精准抓获上游 STYLE.md、Opus 5.5 / LemoLab 落款与隐私路径
        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            fake_skill = fake_root / "short-video-studio"
            (fake_skill / "LICENSES").mkdir(parents=True)
            (fake_skill / "scripts").mkdir(parents=True)
            (fake_skill / "assets" / "opuscar_vendor").mkdir(parents=True)

            # 合法文件应 0 报错
            (fake_skill / "LICENSES" / "MIT-LemoLab.txt").write_text(
                "Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab\n", encoding="utf-8"
            )
            (fake_skill / "THIRD_PARTY_NOTICES.md").write_text(
                "Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab\n", encoding="utf-8"
            )
            (fake_skill / "assets" / "opuscar_vendor" / "lib.js").write_text(
                "// SPDX-FileCopyrightText: 2026 SecondFirst Pty Ltd, trading as LemoLab\n"
                "// SPDX-License-Identifier: MIT\n"
                "export const clamp = x => x;\n",
                encoding="utf-8",
            )
            (fake_skill / "scripts" / "opuscar_audio").mkdir(parents=True)
            (fake_skill / "scripts" / "opuscar_audio" / "pluck.py").write_text(
                '"""MIT License\nCopyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab\n"""\n'
                "SR = 48000\n",
                encoding="utf-8",
            )
            errs_ok: list[str] = []
            ac.check_opuscar_compliance(errs_ok, skill_root=fake_skill)
            self.assertEqual(errs_ok, [])

            # 注入 4 类违规并断言全部被捕获
            (fake_skill / "assets" / "STYLE.md").write_text("# leaked\n", encoding="utf-8")
            (fake_skill / "scripts" / "bad_credit.py").write_text("CREDIT = 'Made with Opus 5.5'\n", encoding="utf-8")
            (fake_skill / "scripts" / "bad_brand.py").write_text("END_CARD = 'LemoLab'\n", encoding="utf-8")
            (fake_skill / "THIRD_PARTY_NOTICES.md").write_text(
                f"leaked: {FORBIDDEN_MAC_HOME}demo/lemo\n", encoding="utf-8"
            )

            errs_bad: list[str] = []
            ac.check_opuscar_compliance(errs_bad, skill_root=fake_skill)
            joined = "\n".join(errs_bad)
            self.assertIn("STYLE.md", joined)
            self.assertIn("Opus 5.5", joined)
            self.assertIn("LemoLab", joined)
            self.assertIn("本机绝对路径", joined)

        # 2. check_counts 既不误伤「99 款美学契约」「6 套物理材质合成器」，又严格守住 24 套实拍风格
        lib = ac.load_library()
        tpls = ac.load_templates()
        with tempfile.TemporaryDirectory() as td:
            doc_ok = Path(td) / "ok.md"
            doc_ok.write_text(
                "本仓内置 24 套实拍剪辑风格、99 款美学契约、99 套美学风格索引与 6 套物理材质合成器。\n",
                encoding="utf-8",
            )
            doc_bad = Path(td) / "bad.md"
            doc_bad.write_text("本仓内置 25 套剪辑风格与 23 套风格模板。\n", encoding="utf-8")

            with mock.patch.object(ac, "DOCS", [doc_ok]), mock.patch.object(ac, "ROOT", Path(td)):
                errs_c_ok: list[str] = []
                ac.check_counts(errs_c_ok, lib, tpls)
                self.assertEqual(errs_c_ok, [])

            with mock.patch.object(ac, "DOCS", [doc_bad]), mock.patch.object(ac, "ROOT", Path(td)):
                errs_c_bad: list[str] = []
                ac.check_counts(errs_c_bad, lib, tpls)
                self.assertEqual(len(errs_c_bad), 2)


if __name__ == "__main__":
    unittest.main()
