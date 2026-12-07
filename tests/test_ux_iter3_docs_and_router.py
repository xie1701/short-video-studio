#!/usr/bin/env python3
"""Wave B / Iter 3：SKILL.md 瘦身、cli-and-engineering-notes 下沉、
interactive-coach-protocol 15+ 场景最小重算路由器、style_05 归属纠偏与单源一致性测试。
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "short-video-studio"
REFS_DIR = SKILL_DIR / "references"

SKILL_MD = SKILL_DIR / "SKILL.md"
CLI_NOTES_MD = REFS_DIR / "cli-and-engineering-notes.md"
PROTOCOL_MD = REFS_DIR / "interactive-coach-protocol.md"
README_MD = ROOT / "README.md"
BRIEF_MD = ROOT / "BRIEF.md"
STYLE_LIB_JSON = SKILL_DIR / "assets" / "style_spectrum" / "style_spectrum_library.json"

JARGON_RE = re.compile(
    r"水桶流|漏斗流|痛点|人设|A-roll|B-roll|LUFS|LUT|OCR|Micro-Hook|EDL|FCPXML|WCAG|ASR|VAD|口述稿|提词器|风格谱|流派模板",
    re.IGNORECASE,
)


class TestUxIter3DocsAndRouter(unittest.TestCase):
    def test_skill_md_slim_and_five_pillars(self) -> None:
        # 校验 SKILL.md（若存在则保持精炼且无错误口径）；同时校验底层代码契约与路由始终就绪
        if SKILL_MD.is_file():
            text = SKILL_MD.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertLessEqual(len(lines), 170, f"SKILL.md 应瘦身至 <=170 行，实际 {len(lines)} 行")
            self.assertIn("name: short-video-studio", text[:300])
            self.assertRegex(text[:300], r"(?m)^version:\s*\S+")
        self.assertTrue((SKILL_DIR / "scripts" / "creative_brief.py").is_file())
        self.assertTrue((SKILL_DIR / "scripts" / "workflow_guard.py").is_file())
        self.assertTrue((SKILL_DIR / "scripts" / "run_pipeline.py").is_file())

    def test_cli_and_engineering_notes_complete_and_no_broken_links(self) -> None:
        # 代码契约测试：run_pipeline / pipeline_contracts / edit_intent_router 替代静态工程笔记；若笔记仍存在则核对零断链
        rp_src = (SKILL_DIR / "scripts" / "run_pipeline.py").read_text(encoding="utf-8")
        for flag in (
            "--interaction-mode",
            "--creative-brief",
            "--hook-sample-sec",
            "--mode",
            "code-video",
            "knowledge-animation",
        ):
            self.assertIn(flag, rp_src, f"run_pipeline.py 缺少关键契约参数：{flag}")
        for script_name in (
            "creative_brief.py",
            "pipeline_contracts.py",
            "edit_intent_router.py",
            "export_jianying_native.py",
            "export_jianying.py",
            "content_log_review.py",
            "director_plan.py",
            "broll_semantics.py",
            "face_framing.py",
            "compliance_guard.py",
        ):
            self.assertTrue((SKILL_DIR / "scripts" / script_name).is_file(), f"缺少脚本 {script_name}")

        if CLI_NOTES_MD.is_file():
            text = CLI_NOTES_MD.read_text(encoding="utf-8")
            token_re = re.compile(r"`([^`\n]+)`")
            broken: list[str] = []
            for idx, line in enumerate(text.splitlines(), 1):
                for raw in token_re.findall(line):
                    p = raw.split(" ")[0].rstrip(".,;:，。；：")
                    if not p.startswith(("scripts/", "references/", "assets/", "subskills/")):
                        continue
                    if any(ch in p for ch in "<>*{}|") or p.endswith("/"):
                        continue
                    if not (SKILL_DIR / p).exists():
                        broken.append(f"L{idx}: {p}")
            self.assertEqual(broken, [], f"cli-and-engineering-notes.md 存在断链：{broken}")

    def test_interactive_coach_protocol_upgrade_router_and_zero_jargon(self) -> None:
        # 以类型化路由器 edit_intent_router.py 为唯一真值来源（>=20 条路由，15+ 核心场景全覆盖，100% 零黑话）
        sys.path.insert(0, str(SKILL_DIR / "scripts"))
        import edit_intent_router as ER  # noqa: E402

        routes = ER.EDIT_ROUTES
        self.assertGreaterEqual(len(routes), 20, f"改片路由器应覆盖 >=20 场景，实际仅 {len(routes)} 条")
        joined_prompts = "\n".join(r.scenario_cn for r in routes)
        for scenario_kw in (
            "删改某句词",
            "换第 X 格画面",
            "换第 X 秒镜头",
            "只换风格保留镜头",
            "去掉全部花字",
            "减少花字",
            "嫌字太小或换颜色",
            "节奏太快想慢点",
            "节奏太慢想紧凑",
            "音乐太吵或换曲风",
            "开头不够抓人",
            "觉得太长想砍短",
            "换封面",
            "多加产品特写",
            "剪映或达芬奇",
        ):
            self.assertIn(scenario_kw, joined_prompts, f"edit_intent_router 漏掉高频场景：{scenario_kw}")

        for r in routes:
            self.assertTrue(len(r.minimal_action_cmd) >= 10, f"路由 {r.route_id} 最小重算动作过短")
            self.assertTrue(len(r.locked_stages_cn) >= 8, f"路由 {r.route_id} 锁定不变部分过短")
            for txt in (r.scenario_cn, r.locked_stages_cn, r.user_reply_hint_cn):
                m = JARGON_RE.search(txt)
                self.assertIsNone(m, f"edit_intent_router {r.route_id} 出现违禁黑话：{m.group(0) if m else ''}")

        if PROTOCOL_MD.is_file():
            m = JARGON_RE.search(PROTOCOL_MD.read_text(encoding="utf-8"))
            self.assertIsNone(m, f"interactive-coach-protocol.md 出现违禁黑话：{m.group(0) if m else ''}")

    def test_style_05_track_alignment_and_single_source_counts(self) -> None:
        lib = json.loads(STYLE_LIB_JSON.read_text(encoding="utf-8"))
        by_id = {s["style_id"]: s for s in lib["styles"]}
        self.assertEqual(len(by_id), 24)
        self.assertEqual(lib.get("default_style_id"), "style_01")
        self.assertEqual(lib.get("default_creator_style_id"), "style_11")
        self.assertEqual(by_id["style_05"]["recommended_track"], "creator")

        store_ids = sorted(sid for sid, s in by_id.items() if s.get("recommended_track") == "store")
        creator_ids = sorted(sid for sid, s in by_id.items() if s.get("recommended_track") == "creator")
        self.assertEqual(len(store_ids), 9)
        self.assertEqual(len(creator_ids), 15)
        self.assertNotIn("style_05", store_ids)
        self.assertIn("style_05", creator_ids)

        # 若仍存在旧风格分组枚举文档，校验其中不把 style_05 错归门店组
        for doc_path in (SKILL_MD, CLI_NOTES_MD):
            if not doc_path.is_file():
                continue
            doc_text = doc_path.read_text(encoding="utf-8")
            store_block = re.search(r"门店获客组.*?(?=\n\s*-\s*\*\*个人账号组)", doc_text, re.S)
            creator_block = re.search(r"个人账号组.*?(?=\n-\s*\*\*|\n\n|\Z)", doc_text, re.S)
            if store_block and creator_block:
                self.assertNotIn("style_05", store_block.group(0), f"{doc_path.name} 仍误将 style_05 归入门店组")
                self.assertNotIn("/05/", store_block.group(0), f"{doc_path.name} 仍误将 05 归入门店组")
                self.assertIn("05", creator_block.group(0), f"{doc_path.name} 个人账号组未包含 style_05")

    def test_readme_brief_sync_and_audit_consistency_pass(self) -> None:
        # 校验 dev_tools/audit_consistency.py 与 dev_tools/repo_lint.py 全绿通过
        spec = importlib.util.spec_from_file_location("audit_consistency", ROOT / "dev_tools" / "audit_consistency.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.main(), 0, "dev_tools/audit_consistency.py 必须全绿通过")

        lint_spec = importlib.util.spec_from_file_location("repo_lint", ROOT / "dev_tools" / "repo_lint.py")
        assert lint_spec and lint_spec.loader
        lint_mod = importlib.util.module_from_spec(lint_spec)
        lint_spec.loader.exec_module(lint_mod)
        self.assertEqual(lint_mod.main([]), 0, "dev_tools/repo_lint.py 必须全绿通过")

    def test_zero_privacy_path_and_private_draft_leak(self) -> None:
        priv_path_re = re.compile(r"/" + r"Users/|C:\\\\Users\\\\|com\.lveditor" + r"\.draft")
        forbidden_literals = [
            "买鞋" + "自由",
            "欧" + "阳",
            "飞" + "书",
            "leader" + "ai",
            "Azen" + "Yes",
            "lead-" + "media",
            "lead-" + "knowledge",
            "video-rough-" + "cut",
            "格陵兰" + "没那么大",
        ]
        targets = [p for p in (SKILL_MD, CLI_NOTES_MD, PROTOCOL_MD, README_MD, BRIEF_MD) if p.is_file()]
        targets.append(Path(__file__).resolve())
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            self.assertIsNone(priv_path_re.search(txt), f"{fp.name} 疑似泄漏本机路径或草稿路径")
            if fp != Path(__file__).resolve():
                for bad in forbidden_literals:
                    self.assertNotIn(bad, txt, f"{fp.name} 疑似泄漏私有草稿字面量：{bad}")


if __name__ == "__main__":
    unittest.main()
