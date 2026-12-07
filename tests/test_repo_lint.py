#!/usr/bin/env python3
"""dev_tools/repo_lint.py 静态门禁与拦截能力自测。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "dev_tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "dev_tools"))

import repo_lint as RL  # noqa: E402


class RepoLintTests(unittest.TestCase):
    def test_repo_lint_passes_on_workspace(self) -> None:
        self.assertEqual(RL.main([]), 0)

    def test_catches_empty_test_and_unconditional_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            (tdir / "test_bad.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_empty(self):\n"
                "        pass\n"
                "    @unittest.skip('later')\n"
                "    def test_skipped(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            errs = RL.check_test_integrity_ast(tdir)
            self.assertEqual(len(errs), 2, f"应抓出 2 处 test_integrity 违规，实际: {errs}")

    def test_catches_privacy_path_and_broken_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "short-video-studio" / "scripts").mkdir(parents=True)
            (root / "short-video-studio" / "scripts" / "demo.py").write_text(
                "import argparse\np = argparse.ArgumentParser()\np.add_argument('--ok-flag')\n",
                encoding="utf-8",
            )
            fake_home = "/" + "Users/" + "alice_demo/secret"
            (root / "short-video-studio" / "scripts" / "bad.py").write_text(
                f"PATH = '{fake_home}'\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text(
                "运行 `python3 scripts/demo.py --nonexistent-flag`\n",
                encoding="utf-8",
            )
            priv_errs = RL.check_privacy_and_hygiene(root)
            self.assertTrue(any("绝对路径" in e for e in priv_errs), priv_errs)
            doc_errs = RL.check_existing_markdown_sync(root)
            self.assertTrue(any("--nonexistent-flag" in e for e in doc_errs), doc_errs)

    def test_catches_missing_qa_plain_cn_and_context_bloat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "short-video-studio" / "scripts").mkdir(parents=True)
            (root / "short-video-studio" / "scripts" / "qa_inspector.py").write_text(
                "def _mk_check(cid, n, s, m, t):\n"
                "    return {'id': cid}\n"
                "def f():\n"
                "    _check_plain_cn = {'known_id': '已登记'}\n"
                "    return [_mk_check('known_id', 'n', 'PASS', 'm', 't'), _mk_check('unmapped_id', 'n', 'FAIL', 'm', 't')]\n",
                encoding="utf-8",
            )
            qa_errs = RL.check_qa_plain_cn_coverage(root)
            self.assertEqual(len(qa_errs), 1)
            self.assertIn("unmapped_id", qa_errs[0])

            (root / "AGENTS.md").write_text("x" * 1200, encoding="utf-8")
            (root / "short-video-studio" / "SKILL.md").write_text("# bloat\n", encoding="utf-8")
            (root / "references").mkdir(parents=True)
            (root / "references" / "element-causality.md").write_text("# gen\n", encoding="utf-8")
            bloat_errs = RL.check_context_budget_and_no_bloat(root)
            joined = "\n".join(bloat_errs)
            self.assertIn("AGENTS.md", joined)
            self.assertIn("SKILL.md", joined)
            self.assertIn("element-causality.md", joined)


if __name__ == "__main__":
    unittest.main()
