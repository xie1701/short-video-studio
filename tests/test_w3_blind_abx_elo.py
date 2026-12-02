#!/usr/bin/env python3
"""Wave 3 (W3.2) 回归测试：同素材 ABX 双盲品质对战与 Bradley-Terry / Elo 裁判平台。

覆盖范围：
1. 匿名乱序 HTML 防泄密硬检查（HTML 中零 new_skill / old_skill / human_editor / 真实路径 / 外部 CDN）
2. 确定性 seed 可复现、匿名媒体文件隔离、预设事实不剧透、单字符源文件名零误报
3. >=20 份模拟盲测票的 Bradley-Terry / Elo 求解、精确双侧二项检验 p < 0.05 显著性判定、
   95% Wilson 置信区间、3 秒去留 / 静音盲读（含中文数字归一） / 具象物证复述（淘汰空话片）聚合
4. 全绿通过、指标不达标 FAIL、小样本胜率达 75% 但统计不显著 FAIL、100% 全胜防发散、平局与串包隔离
5. workflow_guard.py 盲测入口升级向后兼容（旧位置参数 + 新 candidates 模式 + 兼容别名文件）、
   Wave 0 approve_final/10_multimodal_audit.json 与 Wave 2 00_confirm_plan.md 保护、
   blind_abx_elo.py & workflow_guard.py CLI 端到端以及零隐私路径/零外部 CDN/零 PyTorch 红线
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import maybe_reexec_in_venv  # noqa: E402

maybe_reexec_in_venv()

import blind_abx_elo as ABX  # noqa: E402
from common import read_json, sha256_file, write_json  # noqa: E402
import workflow_guard as WG  # noqa: E402


class TestW3BlindAbxElo(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w3_abx_")
        self.root = Path(self._td.name).resolve()
        self.media_src = self.root / "raw_exports"
        self.media_src.mkdir(parents=True, exist_ok=True)

        self.vid_new = self.media_src / "new_skill_v5_final_cut.mp4"
        self.vid_old = self.media_src / "old_skill_v3_legacy.mp4"
        self.vid_human = self.media_src / "human_editor_master_cut.mp4"
        self.vid_new.write_bytes(b"fake-mp4-stream-new-skill-001")
        self.vid_old.write_bytes(b"fake-mp4-stream-old-skill-002")
        self.vid_human.write_bytes(b"fake-mp4-stream-human-editor-003")

        self.candidates: List[Dict[str, Any]] = [
            {
                "arm_id": "new_skill",
                "role": "candidate",
                "display_name": "新版自动剪辑流水线",
                "video_path": str(self.vid_new),
            },
            {
                "arm_id": "old_skill",
                "role": "baseline",
                "display_name": "旧版自动剪辑基线",
                "video_path": str(self.vid_old),
            },
            {
                "arm_id": "human_editor",
                "role": "human_anchor",
                "display_name": "资深真人剪辑师成片",
                "video_path": str(self.vid_human),
            },
        ]
        self.reference_facts = ["600平", "纯手工", "现切羊排"]

    def tearDown(self) -> None:
        self._td.cleanup()

    @staticmethod
    def _arm_to_slot(blind_key: Dict[str, Any]) -> Dict[str, str]:
        return {
            str(info["arm_id"]): str(slot)
            for slot, info in (blind_key.get("slots") or {}).items()
        }

    def _build_synthetic_votes(
        self,
        blind_key: Dict[str, Any],
        *,
        n_votes: int,
        new_vs_old_wins: int,
        new_vs_human_wins: int,
        human_vs_old_wins: int,
        new_muted_ok: int,
        new_stay: int,
        new_proof_ok: int,
        old_muted_ok: int = 8,
        old_stay: int = 8,
        old_proof_ok: int = 4,
        human_muted_ok: int = 18,
        human_stay: int = 18,
        human_proof_ok: int = 17,
    ) -> List[Dict[str, Any]]:
        a2s = self._arm_to_slot(blind_key)
        s_new = a2s["new_skill"]
        s_old = a2s["old_skill"]
        s_hum = a2s["human_editor"]
        arena_id = blind_key["arena_id"]

        votes: List[Dict[str, Any]] = []
        for idx in range(n_votes):
            # 交替使用阿拉伯数字和中文数字，验证静音 3 秒盲读中文数字归一匹配
            if idx < new_muted_ok:
                new_m3 = "讲一家六百平纯手工茶楼后厨" if idx % 2 == 0 else "门店现切羊排600平透明厨房"
            else:
                new_m3 = "没看懂"

            if idx < new_proof_ok:
                new_pr = "展示了48元一斤的进货账单和后厨现切过程" if idx % 2 == 0 else "实拍三百万投入和25张卡座明细"
                new_no_pr = False
            else:
                new_pr = "画面不错挺好看"
                new_no_pr = False

            old_m3 = "纯手工茶楼介绍" if idx < old_muted_ok else "随便拍了拍门外马路"
            if idx < old_proof_ok:
                old_pr = "片子里展示了600平场地"
                old_no_pr = False
            elif idx % 2 == 0:
                old_pr = "氛围不错很有感觉"
                old_no_pr = False
            else:
                old_pr = "无具体证据"
                old_no_pr = True

            hum_m3 = "介绍六百平现切羊排门店" if idx < human_muted_ok else "不知道在讲什么"
            hum_pr = "给出检疫报告和35斤当天备料实拍" if idx < human_proof_ok else "剪得挺流畅挺好看"

            pw_votes = [
                {
                    "pair_id": "P_NO",
                    "left_slot": s_new,
                    "right_slot": s_old,
                    "winner_slot": s_new if idx < new_vs_old_wins else s_old,
                    "reason": "节奏和证据更清晰",
                },
                {
                    "pair_id": "P_NH",
                    "left_slot": s_new,
                    "right_slot": s_hum,
                    "winner_slot": s_new if idx < new_vs_human_wins else s_hum,
                    "reason": "开头信息传达更快",
                },
                {
                    "pair_id": "P_HO",
                    "left_slot": s_hum,
                    "right_slot": s_old,
                    "winner_slot": s_hum if idx < human_vs_old_wins else s_old,
                    "reason": "质感更稳",
                },
            ]
            votes.append({
                "schema_version": "1.0",
                "arena_id": arena_id,
                "reviewer_id": f"anon_{idx:03d}",
                "clip_responses": {
                    s_new: {
                        "slot": s_new,
                        "muted_3s_summary": new_m3,
                        "retention_3s_decision": "stay" if idx < new_stay else "swipe_away",
                        "watched_full": True,
                        "concrete_proof_recall": new_pr,
                        "no_concrete_proof": new_no_pr,
                    },
                    s_old: {
                        "slot": s_old,
                        "muted_3s_summary": old_m3,
                        "retention_3s_decision": "stay" if idx < old_stay else "swipe_away",
                        "watched_full": True,
                        "concrete_proof_recall": old_pr,
                        "no_concrete_proof": old_no_pr,
                    },
                    s_hum: {
                        "slot": s_hum,
                        "muted_3s_summary": hum_m3,
                        "retention_3s_decision": "stay" if idx < human_stay else "swipe_away",
                        "watched_full": True,
                        "concrete_proof_recall": hum_pr,
                        "no_concrete_proof": False,
                    },
                },
                "pairwise_votes": pw_votes,
            })
        return votes

    # ------------------------------------------------------------------
    # 1. 匿名乱序 HTML 防泄密硬检查与确定性封装
    # ------------------------------------------------------------------
    def test_build_blind_package_zero_leakage_and_deterministic_seed(self) -> None:
        out_a = self.root / "arena_seed42_a"
        out_b = self.root / "arena_seed42_b"

        pkg_a = ABX.build_blind_abx_package(
            self.candidates,
            out_a,
            seed=42,
            title="同素材双盲品质对战测试",
            topic_hint="请以普通观众第一眼观感独立作答",
            reference_facts=self.reference_facts,
            concrete_proof_keywords=["48元", "进货账单"],
        )
        pkg_b = ABX.build_blind_abx_package(
            self.candidates,
            out_b,
            seed=42,
            title="同素材双盲品质对战测试",
            topic_hint="请以普通观众第一眼观感独立作答",
            reference_facts=self.reference_facts,
            concrete_proof_keywords=["48元", "进货账单"],
        )

        self.assertTrue(pkg_a["leak_audit_passed"])
        self.assertEqual(pkg_a["clip_count"], 3)
        self.assertEqual(pkg_a["pair_count"], 3)
        self.assertEqual(pkg_a["arena_id"], pkg_b["arena_id"])
        self.assertEqual(pkg_a["pairs"], pkg_b["pairs"])

        key_a = read_json(Path(pkg_a["key_path"]))
        key_b = read_json(Path(pkg_b["key_path"]))
        self.assertEqual(
            {k: v["arm_id"] for k, v in key_a["slots"].items()},
            {k: v["arm_id"] for k, v in key_b["slots"].items()},
        )
        self.assertEqual(set(key_a["slots"].keys()), {"A", "B", "C"})

        html_text = Path(pkg_a["html_path"]).read_text(encoding="utf-8")
        html_low = html_text.lower()

        # 硬防泄密：HTML / JS 中绝对不得出现任何 arm_id、角色、展示名、源文件名、真实路径或预设事实答案
        forbidden_literals = [
            "new_skill",
            "old_skill",
            "human_editor",
            "human_anchor",
            "baseline",
            "blind_key",
            "new_skill_v5_final_cut",
            "old_skill_v3_legacy",
            "human_editor_master_cut",
            "新版自动剪辑流水线",
            "旧版自动剪辑基线",
            "资深真人剪辑师成片",
            "raw_exports",
            str(self.root).lower(),
            "600平",
            "现切羊排",
            "进货账单",
            "http://",
            "https://",
        ]
        for bad in forbidden_literals:
            self.assertNotIn(bad.lower(), html_low, f"双盲 HTML 意外泄露敏感字符串: {bad!r}")

        # 必须通过内置防泄密审计
        self.assertTrue(ABX.audit_blind_html_leakage(html_text, key_a)["clean"])

        # 人为注入泄密词/外网 CDN 时，audit_blind_html_leakage 必须拦截
        tampered_arm = html_text + "<!-- new_skill -->"
        self.assertFalse(ABX.audit_blind_html_leakage(tampered_arm, key_a)["clean"])
        tampered_cdn = html_text + '<script src="https://cdn.example.com/lib.js"></script>'
        self.assertFalse(ABX.audit_blind_html_leakage(tampered_cdn, key_a)["clean"])
        fake_priv = "/" + "Us" + "ers/demo_user/secret.mp4"
        self.assertFalse(ABX.audit_blind_html_leakage(html_text + fake_priv, key_a)["clean"])

        # 验证匿名媒体文件真实落盘、使用匿名相对路径且内容指纹与源视频一致
        orig_sha_by_arm = {
            "new_skill": sha256_file(self.vid_new),
            "old_skill": sha256_file(self.vid_old),
            "human_editor": sha256_file(self.vid_human),
        }
        for slot, info in key_a["slots"].items():
            rel = info["media_rel"]
            self.assertTrue(rel.startswith(f"media/clip_{slot.lower()}_"))
            self.assertIn(rel, html_text)
            staged = out_a / rel
            self.assertTrue(staged.is_file())
            self.assertEqual(sha256_file(staged), orig_sha_by_arm[info["arm_id"]])
            self.assertEqual(info["source_sha256"], orig_sha_by_arm[info["arm_id"]])

        # 验证 4 项不可伪造行为采集交互要素均在单文件离线 HTML 中齐备
        for ui_marker in (
            "Clip A",
            "Clip B",
            "Clip C",
            "静音前",
            "继续看",
            "会划走",
            "完播后具象物证",
            "两两成对偏好投票",
            "一键导出双盲投票回执 JSON",
            "volumechange",
            "timeupdate",
            "retention_3s_decision",
            "muted_3s_summary",
            "concrete_proof_recall",
            "pairwise_votes",
        ):
            self.assertIn(ui_marker, html_text)

    def test_single_hex_char_source_filename_no_false_positive_leak(self) -> None:
        # 回归边界：源文件名若为 a.mp4 / e.mp4 等单字符名，不应与匿名 token 末字符撞车误报泄密
        short_dir = self.root / "short_names"
        short_dir.mkdir()
        va = short_dir / "a.mp4"
        vb = short_dir / "e.mp4"
        va.write_bytes(b"short-a")
        vb.write_bytes(b"short-e")
        for seed in range(1, 20):
            pkg = ABX.build_blind_abx_package(
                [
                    {"arm_id": "arm_alpha", "role": "candidate", "video_path": str(va)},
                    {"arm_id": "arm_beta", "role": "baseline", "video_path": str(vb)},
                ],
                self.root / f"short_out_{seed}",
                seed=seed,
            )
            self.assertTrue(pkg["leak_audit_passed"])

    # ------------------------------------------------------------------
    # 2. Bradley-Terry / Elo 统计裁判、精确二项检验与全绿/不达标门禁
    # ------------------------------------------------------------------
    def test_exact_binomial_and_wilson_math_accuracy(self) -> None:
        self.assertAlmostEqual(ABX.exact_binomial_two_sided_p(15, 20), 43400 / 1048576, places=12)
        self.assertAlmostEqual(ABX.exact_binomial_two_sided_p(16, 20), 12392 / 1048576, places=12)
        self.assertAlmostEqual(ABX.exact_binomial_two_sided_p(6, 8), 74 / 256, places=12)
        self.assertAlmostEqual(ABX.exact_binomial_two_sided_p(10, 20), 1.0, places=12)
        self.assertAlmostEqual(ABX.exact_binomial_two_sided_p(20, 20), 2 / 1048576, places=12)
        self.assertEqual(ABX.exact_binomial_two_sided_p(0, 0), 1.0)

        # 大样本 log-gamma 支路与对称性
        p_large = ABX.exact_binomial_two_sided_p(320, 600)
        self.assertGreater(p_large, 0.0)
        self.assertLess(p_large, 1.0)
        self.assertAlmostEqual(p_large, ABX.exact_binomial_two_sided_p(280, 600), places=10)

        lo, hi = ABX.wilson_interval_95(17, 20)
        self.assertGreater(lo, 0.60)
        self.assertLess(lo, 0.85)
        self.assertGreater(hi, 0.85)
        self.assertLess(hi, 1.0)
        self.assertEqual(ABX.wilson_interval_95(0, 0), (0.0, 1.0))

    def test_evaluate_24_votes_all_gates_pass_and_reports_written(self) -> None:
        arena_dir = self.root / "arena_pass"
        pkg = ABX.build_blind_abx_package(
            self.candidates,
            arena_dir,
            seed=2026,
            reference_facts=self.reference_facts,
        )
        votes = self._build_synthetic_votes(
            pkg["blind_key"],
            n_votes=24,
            new_vs_old_wins=20,      # 83.33% >= 75%, p=0.001544 < 0.05
            new_vs_human_wins=13,    # 54.17% >= 45%
            human_vs_old_wins=19,    # 79.17%
            new_muted_ok=22,         # 91.67% >= 85%
            new_stay=21,             # 87.50%
            new_proof_ok=20,         # 83.33%
            old_muted_ok=9,
            old_stay=8,
            old_proof_ok=4,
            human_muted_ok=21,
            human_stay=20,
            human_proof_ok=19,
        )

        report_dir = self.root / "report_pass"
        rep = ABX.evaluate_blind_abx_votes(
            votes,
            Path(pkg["key_path"]),
            output_dir=report_dir,
        )

        self.assertEqual(rep["vote_count"], 24)
        self.assertEqual(rep["total_pairwise_votes"], 72)
        self.assertTrue(rep["bt_convergence"]["converged"])

        # 验证 Elo 排序与基准 1500 几何均值归零性质
        elo_new = rep["arms"]["new_skill"]["elo"]
        elo_hum = rep["arms"]["human_editor"]["elo"]
        elo_old = rep["arms"]["old_skill"]["elo"]
        self.assertGreater(elo_new, elo_hum)
        self.assertGreater(elo_hum, elo_old)
        self.assertAlmostEqual((elo_new + elo_hum + elo_old) / 3.0, 1500.0, delta=0.05)
        self.assertEqual([r["arm_id"] for r in rep["rankings"]], ["new_skill", "human_editor", "old_skill"])

        # 验证 4 项行为指标精准聚合（含空话淘汰与中文数字归一）
        arm_new = rep["arms"]["new_skill"]
        arm_old = rep["arms"]["old_skill"]
        self.assertAlmostEqual(arm_new["retention_3s_rate"], round(21 / 24, 4), places=4)
        self.assertAlmostEqual(arm_new["muted_3s_comprehension_rate"], round(22 / 24, 4), places=4)
        self.assertAlmostEqual(arm_new["concrete_proof_recall_rate"], round(20 / 24, 4), places=4)
        self.assertAlmostEqual(arm_new["pairwise_win_rate"], round(33 / 48, 4), places=4)
        self.assertAlmostEqual(arm_old["concrete_proof_recall_rate"], round(4 / 24, 4), places=4)

        # 验证两两矩阵精确二项检验与 Wilson CI
        cell_no = rep["pairwise_matrix"]["new_skill"]["old_skill"]
        self.assertEqual(cell_no["wins"], 20)
        self.assertEqual(cell_no["losses"], 4)
        self.assertAlmostEqual(cell_no["win_rate"], round(20 / 24, 4), places=4)
        self.assertLess(cell_no["p_value"], 0.005)
        self.assertTrue(cell_no["significant_p05"])
        self.assertLess(cell_no["wilson_ci_95"][0], cell_no["win_rate"])
        self.assertGreater(cell_no["wilson_ci_95"][1], cell_no["win_rate"])

        # 三道验收门槛全绿
        gates = rep["gates"]
        self.assertTrue(gates["beats_baseline"]["passed"])
        self.assertTrue(gates["approaches_human_anchor"]["passed"])
        self.assertTrue(gates["muted_3s_pass"]["passed"])
        self.assertTrue(gates["all_passed"])

        # 落盘报告完整校验
        rep_json = report_dir / ABX.DEFAULT_REPORT_JSON_FILENAME
        rep_md = report_dir / ABX.DEFAULT_REPORT_MD_FILENAME
        self.assertTrue(rep_json.is_file())
        self.assertTrue(rep_md.is_file())
        md_txt = rep_md.read_text(encoding="utf-8")
        self.assertIn("通过全部验收门槛", md_txt)
        self.assertIn("new_skill", md_txt)
        self.assertIn("human_editor", md_txt)
        self.assertIsNone(ABX._PRIV_PATH_RE.search(md_txt))

    def test_evaluate_gates_fail_on_low_metrics_and_non_significant_small_sample(self) -> None:
        arena_dir = self.root / "arena_fail"
        pkg = ABX.build_blind_abx_package(
            self.candidates,
            arena_dir,
            seed=99,
            reference_facts=self.reference_facts,
        )

        # 场景 A：20 票三项门槛均不达标
        bad_votes = self._build_synthetic_votes(
            pkg["blind_key"],
            n_votes=20,
            new_vs_old_wins=12,      # 60% < 75%, p=0.5034 >= 0.05
            new_vs_human_wins=6,     # 30% < 45%
            human_vs_old_wins=17,
            new_muted_ok=14,         # 70% < 85%
            new_stay=10,
            new_proof_ok=9,
        )
        rep_fail = ABX.evaluate_blind_abx_votes(bad_votes, pkg["blind_key"])
        self.assertFalse(rep_fail["gates"]["beats_baseline"]["passed"])
        self.assertFalse(rep_fail["gates"]["approaches_human_anchor"]["passed"])
        self.assertFalse(rep_fail["gates"]["muted_3s_pass"]["passed"])
        self.assertFalse(rep_fail["gates"]["all_passed"])
        self.assertGreaterEqual(rep_fail["gates"]["beats_baseline"]["p_value"], 0.05)

        # 场景 B：仅 8 票、6 胜 2 负（胜率恰好 75%，但 p=0.289 >= 0.05 统计不显著 -> beats_baseline 必须 FAIL）
        small_votes = self._build_synthetic_votes(
            pkg["blind_key"],
            n_votes=8,
            new_vs_old_wins=6,       # 75.0%, p=74/256=0.2890625 >= 0.05
            new_vs_human_wins=5,     # 62.5% >= 45%
            human_vs_old_wins=6,
            new_muted_ok=7,          # 87.5% >= 85%
            new_stay=7,
            new_proof_ok=7,
            old_muted_ok=2,
            old_stay=2,
            old_proof_ok=1,
            human_muted_ok=7,
            human_stay=7,
            human_proof_ok=6,
        )
        rep_small = ABX.evaluate_blind_abx_votes(small_votes, pkg["blind_key"])
        self.assertAlmostEqual(rep_small["gates"]["beats_baseline"]["win_rate"], 0.75, places=4)
        self.assertGreaterEqual(rep_small["gates"]["beats_baseline"]["p_value"], 0.05)
        self.assertFalse(rep_small["gates"]["beats_baseline"]["passed"])
        self.assertTrue(rep_small["gates"]["approaches_human_anchor"]["passed"])
        self.assertTrue(rep_small["gates"]["muted_3s_pass"]["passed"])
        self.assertFalse(rep_small["gates"]["all_passed"])

    def test_perfect_sweep_regularization_ties_and_mismatched_arena_guard(self) -> None:
        arena_dir = self.root / "arena_sweep"
        pkg = ABX.build_blind_abx_package(
            self.candidates[:2],
            arena_dir,
            seed=7,
            reference_facts=self.reference_facts,
        )
        a2s = self._arm_to_slot(pkg["blind_key"])
        s_new, s_old = a2s["new_skill"], a2s["old_skill"]

        # 20 场 100% 全胜 + 2 场平局 + 1 份串包 arena_id 脏票
        votes: List[Dict[str, Any]] = []
        for i in range(22):
            win_val = s_new if i < 20 else "tie"
            votes.append({
                "arena_id": pkg["arena_id"],
                "reviewer_id": f"r_{i}",
                "clip_responses": {
                    s_new: {
                        "muted_3s_summary": "纯手工600平茶楼",
                        "retention_3s_decision": "stay",
                        "concrete_proof_recall": "现场现切48元一斤",
                    },
                    s_old: {
                        "muted_3s_summary": "不知道",
                        "retention_3s_decision": "swipe_away",
                        "concrete_proof_recall": "还不错",
                    },
                },
                "pairwise_votes": [
                    {"pair_id": "P1", "left_slot": s_new, "right_slot": s_old, "winner_slot": win_val}
                ],
            })
        votes.append({
            "arena_id": "abx_wrong_arena_999",
            "reviewer_id": "rogue",
            "pairwise_votes": [
                {"pair_id": "P1", "left_slot": s_new, "right_slot": s_old, "winner_slot": s_old}
            ],
        })

        rep = ABX.evaluate_blind_abx_votes(votes, pkg["blind_key"])
        self.assertEqual(rep["vote_count"], 22)
        self.assertEqual(rep["mismatched_arena_votes"], 1)
        self.assertTrue(rep["bt_convergence"]["converged"])
        for aid in ("new_skill", "old_skill"):
            self.assertTrue(math.isfinite(rep["arms"][aid]["elo"]))
            self.assertTrue(math.isfinite(rep["arms"][aid]["bt_strength"]))
        self.assertGreater(rep["arms"]["new_skill"]["elo"], rep["arms"]["old_skill"]["elo"] + 250.0)
        cell = rep["pairwise_matrix"]["new_skill"]["old_skill"]
        self.assertEqual(cell["wins"], 20)
        self.assertEqual(cell["losses"], 0)
        self.assertEqual(cell["ties"], 2)
        self.assertEqual(cell["decisive_matches"], 20)
        self.assertAlmostEqual(cell["win_rate"], round(21.0 / 22.0, 4), places=4)
        self.assertLess(cell["p_value"], 1e-4)

    # ------------------------------------------------------------------
    # 3. workflow_guard.py 盲测入口向后兼容、Wave0/Wave2 零回归与 CLI 端到端
    # ------------------------------------------------------------------
    def test_workflow_guard_blind_review_upgrade_compat_and_guards_intact(self) -> None:
        # 1) 旧式位置参数调用 (ref_mp4, out_mp4, out_dir, contrast_mp4=...)
        legacy_out = self.root / "wg_legacy_blind"
        pkg_legacy = WG.generate_blind_review_page(
            self.vid_human,
            self.vid_new,
            legacy_out,
            contrast_mp4=self.vid_old,
            seed=11,
        )
        self.assertTrue(Path(pkg_legacy["html_path"]).is_file())
        self.assertTrue(Path(pkg_legacy["key_path"]).is_file())
        self.assertTrue((legacy_out / "replication_blind_test.html").is_file())
        self.assertTrue((legacy_out / "blind_test_answer_key.json").is_file())

        legacy_key = read_json(legacy_out / "blind_test_answer_key.json")
        self.assertEqual(set(legacy_key["mapping"].keys()), {"A", "B", "C"})
        legacy_html = (legacy_out / "replication_blind_test.html").read_text(encoding="utf-8")
        self.assertNotIn("new_skill_v5_final_cut", legacy_html)
        self.assertNotIn("human_editor_master_cut", legacy_html)
        self.assertNotIn(str(self.root), legacy_html)

        # 2) 新式 candidates 列表调用
        modern_out = self.root / "wg_modern_blind"
        pkg_modern = WG.generate_blind_review_page(
            self.candidates,
            modern_out,
            seed=12,
            reference_facts=self.reference_facts,
        )
        self.assertEqual(pkg_modern["clip_count"], 3)
        self.assertTrue((modern_out / ABX.DEFAULT_HTML_FILENAME).is_file())
        self.assertTrue((modern_out / ABX.DEFAULT_KEY_FILENAME).is_file())

        # 3) 验证 Wave 0 (approve_final / record_multimodal_audit / validate_multimodal_audit) 与 Wave 2 (write_confirm_plan_doc) 零破坏
        pdir = self.root / "pipe_guard_intact"
        pdir.mkdir()
        (pdir / "output_final.mp4").write_bytes(b"final-video-bytes")
        (pdir / WG.MULTIMODAL_AUDIT_PREVIEW_FILENAME).write_bytes(b"preview-bytes")
        write_json(pdir / "02_transcript.json", {
            "kept_segments": [{"id": "s1", "text": "六百平透明厨房当天现切", "start_sec": 0.0, "end_sec": 3.0}]
        })
        confirm_p = WG.write_confirm_plan_doc(pdir, style_id="style_01")
        self.assertTrue(confirm_p.is_file())
        self.assertIn("六百平透明厨房当天现切", confirm_p.read_text(encoding="utf-8"))

        write_json(pdir / "10_qa_report.json", {
            "all_passed": True,
            "machine_passed": True,
            "required_manual_checks": [],
            "plan_sha256": WG.compute_plan_digest(pdir),
            "output_final_sha256": sha256_file(pdir / "output_final.mp4"),
            "export_mode": "mp4",
            "deliverables": {"mp4": {"status": "PENDING_REVIEW"}},
        })
        # 缺少 10_multimodal_audit.json 时 Wave 0 门禁必须仍拦停
        with self.assertRaises(RuntimeError):
            WG.approve_final(pdir, note="测试签字")

        redlines = {
            k: {"passed": True, "note": "全片已复核通过", "evidence_timestamps": ["00:00"]}
            for k in WG.MULTIMODAL_REDLINE_KEYS
        }
        WG.record_multimodal_audit(pdir, auditor="verifier_test", redlines=redlines)
        st = WG.approve_final(pdir, note="复核无误放行")
        self.assertTrue(st["human_approved"])
        self.assertTrue(st["multimodal_audit_passed"])

    def test_cli_end_to_end_both_scripts(self) -> None:
        cli_dir = self.root / "cli_arena"
        abx_script = str(SCRIPTS_DIR / "blind_abx_elo.py")
        wg_script = str(SCRIPTS_DIR / "workflow_guard.py")

        # 1) blind_abx_elo.py build
        r_build = subprocess.run(
            [
                sys.executable, abx_script, "build",
                "--out-dir", str(cli_dir),
                "--arm", f"new_skill:candidate:{self.vid_new}",
                "--arm", f"old_skill:baseline:{self.vid_old}",
                "--arm", f"human_editor:human_anchor:{self.vid_human}",
                "--seed", "77",
                "--fact", "600平",
                "--fact", "纯手工",
                "--fact", "现切羊排",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_build.returncode, 0, r_build.stdout + r_build.stderr)
        key_p = cli_dir / ABX.DEFAULT_KEY_FILENAME
        self.assertTrue(key_p.is_file())
        self.assertTrue((cli_dir / ABX.DEFAULT_HTML_FILENAME).is_file())

        # 写出 20 份独立投票 JSON 文件到目录，测试目录级回收计分
        votes_dir = self.root / "cli_votes_pass"
        votes_dir.mkdir()
        key_doc = read_json(key_p)
        pass_votes = self._build_synthetic_votes(
            key_doc,
            n_votes=20,
            new_vs_old_wins=17,      # 85% >= 75%, p=0.002577 < 0.05
            new_vs_human_wins=11,    # 55% >= 45%
            human_vs_old_wins=16,
            new_muted_ok=18,         # 90% >= 85%
            new_stay=18,
            new_proof_ok=17,
        )
        for idx, v in enumerate(pass_votes):
            write_json(votes_dir / f"vote_{idx:02d}.json", v)

        # 2) blind_abx_elo.py score --fail-on-gate（全绿应返回 0）
        r_score = subprocess.run(
            [
                sys.executable, abx_script, "score",
                "--blind-key", str(key_p),
                "--votes", str(votes_dir),
                "--out-dir", str(cli_dir),
                "--fail-on-gate",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_score.returncode, 0, r_score.stdout + r_score.stderr)
        self.assertIn("gates=PASS", r_score.stdout)
        rep_doc = read_json(cli_dir / ABX.DEFAULT_REPORT_JSON_FILENAME)
        self.assertTrue(rep_doc["gates"]["all_passed"])

        # 3) workflow_guard.py blind-abx-build & blind-abx-score --fail-on-gate（不达标返回 2）
        wg_dir = self.root / "cli_wg_arena"
        r_wg_b = subprocess.run(
            [
                sys.executable, wg_script, "blind-abx-build",
                "--out-dir", str(wg_dir),
                "--arm", f"new_skill:candidate:{self.vid_new}",
                "--arm", f"old_skill:baseline:{self.vid_old}",
                "--arm", f"human_editor:human_anchor:{self.vid_human}",
                "--seed", "88",
                "--fact", "600平",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_wg_b.returncode, 0, r_wg_b.stdout + r_wg_b.stderr)
        self.assertTrue((wg_dir / "replication_blind_test.html").is_file())

        fail_votes_file = self.root / "fail_votes.json"
        write_json(
            fail_votes_file,
            self._build_synthetic_votes(
                read_json(wg_dir / ABX.DEFAULT_KEY_FILENAME),
                n_votes=20,
                new_vs_old_wins=11,
                new_vs_human_wins=5,
                human_vs_old_wins=16,
                new_muted_ok=12,
                new_stay=10,
                new_proof_ok=8,
            ),
        )
        r_wg_s = subprocess.run(
            [
                sys.executable, wg_script, "blind-abx-score",
                "--blind-key", str(wg_dir / ABX.DEFAULT_KEY_FILENAME),
                "--votes", str(fail_votes_file),
                "--out-dir", str(wg_dir),
                "--fail-on-gate",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_wg_s.returncode, 2, r_wg_s.stdout + r_wg_s.stderr)
        self.assertIn("gates=FAIL", r_wg_s.stdout)

    # ------------------------------------------------------------------
    # 4. 源码零隐私路径、零外部 CDN 与零 PyTorch 重依赖红线
    # ------------------------------------------------------------------
    def test_redlines_zero_private_paths_zero_cdn_zero_torch(self) -> None:
        priv_re = re.compile(
            r"/(?:Us" + r"ers|ho" + r"me)/[A-Za-z0-9._-]+|[A-Za-z]:\\" + r"Us" + r"ers\\[A-Za-z0-9._-]+"
        )
        priv_lit = "/" + "Us" + "ers/"
        torch_re = re.compile(r"^\s*(?:import|from)\s+torch\b", re.MULTILINE)

        for target in (
            SCRIPTS_DIR / "blind_abx_elo.py",
            SCRIPTS_DIR / "workflow_guard.py",
            Path(__file__).resolve(),
        ):
            src = target.read_text(encoding="utf-8")
            self.assertIsNone(priv_re.search(src), f"源码含个人家目录绝对路径: {target}")
            self.assertNotIn(priv_lit, src, f"源码含硬编码家目录字面量: {target}")
            self.assertIsNone(torch_re.search(src), f"严禁引入 PyTorch 重依赖: {target}")

        abx_src = (SCRIPTS_DIR / "blind_abx_elo.py").read_text(encoding="utf-8")
        self.assertNotIn("http://", abx_src)
        self.assertNotIn("https://", abx_src)


if __name__ == "__main__":
    unittest.main()
