#!/usr/bin/env python3
"""Wave B / Iter 3：SKILL.md 瘦身、cli-and-engineering-notes 下沉、
interactive-coach-protocol 15+ 场景最小重算路由器、style_05 归属纠偏与单源一致性测试。
"""
from __future__ import annotations

import importlib.util
import json
import re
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
        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 170, f"SKILL.md 应瘦身至 <=170 行，实际 {len(lines)} 行")
        self.assertGreaterEqual(len(lines), 100, f"SKILL.md 内容过短，实际 {len(lines)} 行")

        # Frontmatter 完整
        self.assertIn("name: short-video-studio", text[:300])
        self.assertRegex(text[:300], r"(?m)^version:\s*\S+")

        # 导航指向下沉工程手册与对话协议
        self.assertIn("references/cli-and-engineering-notes.md", text)
        self.assertIn("references/interactive-coach-protocol.md", text)

        # 5 大编导支柱与后台静默备料 SOP 齐全
        required_tokens = [
            # 1) 三档协作节奏
            "--interaction-mode guided",
            "balanced",
            "autopilot",
            "record-discussion",
            # 2) 6 锚点沟通单 + 账号记忆 + 单集聚焦
            "creative_brief.py",
            "00_creative_brief.json",
            "account_creative_prefs.json",
            "prefill",
            "--single-episode",
            "--pick",
            # 3) Agent 后台静默备料 SOP
            "inventory_media.py",
            "tag_frames.py",
            "--engine agent",
            "00_visual_index.json",
            "script_polish.py",
            "02c_script_final.json",
            "BrollSemanticGateError",
            # 4) 视觉前置所见即所得阶梯 + 5 红线看片 + 双模式
            "--menu-card",
            "00_style_menu_card.jpg",
            "--mode storyboard",
            "04_storyboard_sheet.jpg",
            "--mode hook-sample",
            "--hook-sample-sec",
            "09_hook_sample.mp4",
            "lock-preview",
            "10_audit_preview.mp4",
            "record-audit",
            "decisions_made.md",
            "editorial",
            "replica",
            # 5) 多宿主预览双兜底 + 新手破冰 + 一键音频模型
            "Antigravity",
            "拖进对话框",
            "--download-audio-models",
        ]
        for tok in required_tokens:
            self.assertIn(tok, text, f"SKILL.md 缺少关键能力描述：{tok}")

        # 透明区分 lock-preview 与 hook-sample
        self.assertIn("仅看节奏", text)

    def test_cli_and_engineering_notes_complete_and_no_broken_links(self) -> None:
        self.assertTrue(CLI_NOTES_MD.is_file(), "缺少 references/cli-and-engineering-notes.md")
        text = CLI_NOTES_MD.read_text(encoding="utf-8")

        # 完整承接原 SKILL.md 下沉的历史排障笔记与全部新老 CLI 契约
        must_preserve = [
            "2026-11-23",
            "forensic/text_style_truth.json",
            "_SVS工作区/",
            "gbro-cover-design",
            "PI_PROVIDER=cola",
            "assets/style_spectrum/fonts/<style_id>/",
            "assets/sound_vibe/user/<style_id>/",
            "--interaction-mode",
            "--creative-brief",
            "--hook-sample-sec",
            "--single-episode",
            "--menu-card",
            "--download-audio-models",
            "--mode code-video",
            "--mode knowledge-animation",
            "export_jianying_native.py",
            "export_jianying.py",
            "content_log_review.py",
            "director_plan.py",
            "broll_semantics.py",
            "face_framing.py",
            "compliance_guard.py",
        ]
        for tok in must_preserve:
            self.assertIn(tok, text, f"cli-and-engineering-notes.md 缺失下沉内容：{tok}")

        # 反引号内所有相对路径零断链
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
        text = PROTOCOL_MD.read_text(encoding="utf-8")

        # 1) 100% 零专业黑话硬红线（对齐 test_studio.py）
        m = JARGON_RE.search(text)
        self.assertIsNone(m, f"interactive-coach-protocol.md 出现违禁黑话：{m.group(0) if m else ''}")

        # 2) 新增零门槛破冰剧本 + 6 锚点渐进问法 + 三档协作
        for tok in (
            "guided",
            "balanced",
            "autopilot",
            "零门槛小白破冰剧本",
            "拖进这个对话框",
            "单集聚焦",
            "6 锚点沟通单",
            "1~3 轮",
            "00_creative_brief.json",
            "00_style_menu_card.jpg",
            "04_storyboard_sheet.jpg",
            "09_hook_sample.mp4",
        ):
            self.assertIn(tok, text, f"interactive-coach-protocol.md 缺少要素：{tok}")

        # 3) 彻底拆分 editorial（默认共创）vs replica（1:1 像素复刻）
        self.assertRegex(text, r"###\s*3\.1\s*默认共创模式（`editorial`")
        self.assertRegex(text, r"###\s*3\.2\s*1:1\s*像素复刻模式（`replica`")
        self.assertIn("style_lock.py --waive", text)

        # 4) 提取 §四 一句话改片路由器表格，验证 >= 15 条且均含「最小重算动作」与「绝不重跑的锁定部分」
        sec4_match = re.search(r"##\s*四、[^\n]*\n(.*?)(?=\n##\s*五、|\Z)", text, re.S)
        self.assertIsNotNone(sec4_match, "未找到 §四 小白一句话改片路由器章节")
        sec4 = sec4_match.group(1)

        row_re = re.compile(r"^\|\s*(\d+)\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*$")
        routes: list[tuple[str, str, str, str]] = []
        for line in sec4.splitlines():
            rm = row_re.match(line.strip())
            if rm:
                routes.append((rm.group(1), rm.group(2).strip(), rm.group(3).strip(), rm.group(4).strip()))

        self.assertGreaterEqual(len(routes), 15, f"一句话改片路由器应覆盖 >=15 场景，实际仅 {len(routes)} 条")
        for num, prompt, action, locked in routes:
            self.assertTrue(len(action) >= 10, f"路由 #{num} 最小重算动作过短：{action}")
            self.assertTrue(len(locked) >= 8, f"路由 #{num} 锁定不变部分过短：{locked}")

        # 验证 15 项核心高频场景全覆盖
        joined_prompts = "\n".join(r[1] for r in routes)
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
            self.assertIn(scenario_kw, joined_prompts, f"一句话改片路由器漏掉高频场景：{scenario_kw}")

        # 5) 多宿主展示兜底 + decisions_made.md 对照模板
        self.assertIn("Antigravity", text)
        self.assertIn("open <文件路径>", text)
        self.assertIn("decisions_made.md", text)
        self.assertIn("你提的要求 → 本次怎么兑现的", text)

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

        # SKILL.md 与 cli-and-engineering-notes.md 中 style_05 绝不能再错归门店组
        for doc_path in (SKILL_MD, CLI_NOTES_MD):
            doc_text = doc_path.read_text(encoding="utf-8")
            store_block = re.search(r"门店获客组.*?(?=\n\s*-\s*\*\*个人账号组)", doc_text, re.S)
            creator_block = re.search(r"个人账号组.*?(?=\n-\s*\*\*|\n\n|\Z)", doc_text, re.S)
            self.assertIsNotNone(store_block, f"{doc_path.name} 缺少门店获客组说明")
            self.assertIsNotNone(creator_block, f"{doc_path.name} 缺少个人账号组说明")
            self.assertNotIn("style_05", store_block.group(0), f"{doc_path.name} 仍误将 style_05 归入门店组")
            self.assertNotIn("/05/", store_block.group(0), f"{doc_path.name} 仍误将 05 归入门店组")
            self.assertIn("05", creator_block.group(0), f"{doc_path.name} 个人账号组未包含 style_05")

    def test_readme_brief_sync_and_audit_consistency_pass(self) -> None:
        readme_text = README_MD.read_text(encoding="utf-8")
        for tok in (
            "--interaction-mode",
            "creative_brief.py",
            "--single-episode",
            "--menu-card",
            "--mode storyboard",
            "--mode hook-sample",
            "--download-audio-models",
            "cli-and-engineering-notes.md",
            "editorial",
            "replica",
        ):
            self.assertIn(tok, readme_text, f"README.md 缺少同步项：{tok}")

        brief_text = BRIEF_MD.read_text(encoding="utf-8")
        self.assertIn("README.md", brief_text)
        self.assertIn("short-video-studio/SKILL.md", brief_text)
        self.assertIn("short-video-studio/references/cli-and-engineering-notes.md", brief_text)

        # 实跑 dev_tools/audit_consistency.py 校验全仓单源一致
        spec = importlib.util.spec_from_file_location("audit_consistency", ROOT / "dev_tools" / "audit_consistency.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rc = mod.main()
        self.assertEqual(rc, 0, "dev_tools/audit_consistency.py 必须全绿通过")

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
        targets = [SKILL_MD, CLI_NOTES_MD, PROTOCOL_MD, README_MD, BRIEF_MD, Path(__file__).resolve()]
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            self.assertIsNone(priv_path_re.search(txt), f"{fp.name} 疑似泄漏本机路径或草稿路径")
            if fp != Path(__file__).resolve():
                for bad in forbidden_literals:
                    self.assertNotIn(bad, txt, f"{fp.name} 疑似泄漏私有草稿字面量：{bad}")


if __name__ == "__main__":
    unittest.main()
