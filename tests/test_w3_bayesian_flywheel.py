#!/usr/bin/env python3
"""Wave 3 (W3.3) 回归测试：
1. 逐秒留存曲线多拐点归因（diagnose_retention_curve）：
   - 兼容数值数组（0-100 百分数 / 0-1 小数）与字典列表输入
   - 计算逐秒一阶导数（含抗噪平滑），精准锁定 Top-3 断崖流失拐点与复播回升峰
   - 精确反查映射 04_edl.json 镜头、03_audio_events.json 台词/停顿、06_packaging.json 花字动效
   - 大白话归因建议零专业黑话，且保留既有 diagnose_edl_drop_off() 行为
2. 账号近 10 条滚动中位数 Relative Uplift（compute_relative_uplift）：
   - 覆盖 5 大核心指标（retention_3s / retention_5s / avg_watch_ratio / organic_pool_tier / high_intent_per_1k）
   - 窗口精确滑出早期离群记录，历史不足 3 条时诚实降级 baseline_status="insufficient_history"
   - 同步接通 generate_weekly_review() 与 CLI
3. 4 个高杠杆创意实验因子注册（hook_angle / opening_visual / proof_type / pacing_arc）+ 既有 7 微标量参数兼容
4. 分层共轭贝叶斯（Beta-Binomial & Normal-Normal）收缩特性 + Thompson Sampling（recommend_next_arm）与 CLI
5. 零 PyMC/DuckDB/PyTorch 重依赖、零隐私路径与零私有草稿字面量红线
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import content_experiment as CE  # noqa: E402
import content_log_review as CLR  # noqa: E402


def _sample_pipeline_artifacts() -> tuple[dict, dict, dict]:
    edl = {
        "fps": 30,
        "total_duration_sec": 14.5,
        "clips": [
            {
                "clip_id": "clip_01",
                "track_role": "a_roll",
                "shot_type": "medium_closeup",
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 3.5,
                "duration_sec": 3.5,
                "sentence_text": "今天聊聊门店怎么选鲜牛肉",
                "purpose": "开场讲清主题",
            },
            {
                "clip_id": "clip_02",
                "track_role": "a_roll",
                "shot_type": "talking_long",
                "timeline_in_sec": 3.5,
                "timeline_out_sec": 8.5,
                "duration_sec": 5.0,
                "sentence_text": "这批货每天早上五点从屠宰场直达",
                "purpose": "真人出镜说明来货渠道",
            },
            {
                "clip_id": "clip_03",
                "track_role": "b_roll",
                "shot_type": "receipt_closeup",
                "timeline_in_sec": 8.5,
                "timeline_out_sec": 11.2,
                "duration_sec": 2.7,
                "sentence_text": "你看进货单上清清楚楚写着四十八块五一斤",
                "purpose": "实拍进货单特写",
            },
            {
                "clip_id": "clip_04",
                "track_role": "code_broll",
                "shot_type": "data_card",
                "timeline_in_sec": 11.2,
                "timeline_out_sec": 14.5,
                "duration_sec": 3.3,
                "sentence_text": "接下来讲讲我们后厨的切配工艺",
                "purpose": "data_chart",
            },
        ],
    }
    audio_events = {
        "fps": 30,
        "locked_duration_sec": 14.5,
        "sentences": [
            {
                "id": "sent_001",
                "text": "今天聊聊门店怎么选鲜牛肉",
                "start_sec": 0.0,
                "end_sec": 3.2,
                "pause_after_sec": 0.3,
                "pause_reason": "normal",
            },
            {
                "id": "sent_002",
                "text": "这批货每天早上五点从屠宰场直达",
                "start_sec": 3.5,
                "end_sec": 6.6,
                "pause_after_sec": 0.8,
                "pause_reason": "long_gap",
            },
            {
                "id": "sent_003",
                "text": "你看进货单上清清楚楚写着四十八块五一斤",
                "start_sec": 7.4,
                "end_sec": 11.0,
                "pause_after_sec": 0.2,
                "pause_reason": "normal",
            },
            {
                "id": "sent_004",
                "text": "接下来讲讲我们后厨的切配工艺",
                "start_sec": 11.2,
                "end_sec": 14.0,
                "pause_after_sec": 0.0,
                "pause_reason": "ending",
            },
        ],
        "events": [
            {"id": "evt_001", "type": "pause_start", "time_sec": 6.6, "beat_hold_sec": 0.8, "description": "较长句间停顿"},
            {"id": "evt_002", "type": "keyword_accent", "time_sec": 9.8, "description": "报出进货单价"},
        ],
    }
    packaging = {
        "fps": 30,
        "visual_elements": [
            {
                "id": "pkg_001",
                "kind": "center_burst_title",
                "text_or_asset": "进货价48.5元/斤",
                "start_frame": 255,
                "end_frame": 330,
                "anim_primitive": "弹入",
            },
            {
                "id": "pkg_002",
                "kind": "flower_text",
                "text_or_asset": "切配工艺细节说明",
                "start_frame": 345,
                "end_frame": 405,
                "jianying_anim_name": "缩小",
            },
        ],
    }
    return edl, audio_events, packaging


class TestW3RetentionCurveDiagnosis(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w3_curve_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_diagnose_curve_formats_top3_cliffs_rewatch_and_artifact_mapping(self) -> None:
        curve_pct = [
            100.0, 95.0, 92.0, 70.0, 68.0,
            66.0, 65.0, 48.0, 47.0, 52.0,
            54.0, 51.0, 38.0, 37.0, 36.0,
        ]
        curve_ratio = [round(v / 100.0, 4) for v in curve_pct]
        curve_dicts = [{"sec": i, "retention_pct": v} for i, v in enumerate(curve_pct)]
        edl, audio_events, packaging = _sample_pipeline_artifacts()

        res_pct = CLR.diagnose_retention_curve(
            curve_pct, edl=edl, audio_events=audio_events, packaging=packaging, top_k=3
        )
        res_ratio = CLR.diagnose_retention_curve(
            curve_ratio, edl=edl, audio_events=audio_events, packaging=packaging, top_k=3
        )
        res_dicts = CLR.diagnose_retention_curve(
            curve_dicts, edl=edl, audio_events=audio_events, packaging=packaging, top_k=3
        )

        self.assertEqual(res_pct["input_scale"], "percent_0_100")
        self.assertEqual(res_ratio["input_scale"], "ratio_0_1")
        self.assertEqual(res_dicts["input_scale"], "percent_0_100")

        for res in (res_pct, res_ratio, res_dicts):
            cliff_secs = [c["sec"] for c in res["cliffs"]]
            self.assertEqual(cliff_secs, [3.0, 7.0, 12.0], res["cliffs"])
            peak_secs = [p["sec"] for p in res["rewatch_peaks"]]
            self.assertEqual(peak_secs, [10.0], res["rewatch_peaks"])

        # 验证三源精确反查
        c1, c2, c3 = res_pct["cliffs"]
        self.assertEqual(c1["clip"]["clip_id"], "clip_01")
        self.assertEqual(c1["clip"]["shot_type"], "medium_closeup")
        self.assertAlmostEqual(c1["clip"]["duration"], 3.5, places=2)
        self.assertIn("鲜牛肉", c1["audio"]["text"])

        # 第 7 秒精准命中 clip_02 与句间 0.8s 长停顿
        self.assertEqual(c2["clip"]["clip_id"], "clip_02")
        self.assertAlmostEqual(c2["clip"]["duration"], 5.0, places=2)
        self.assertTrue(c2["audio"]["in_pause"])
        self.assertAlmostEqual(c2["audio"]["pause_sec"], 0.8, places=2)

        # 第 12 秒精准命中 clip_04 与对应花字 pkg_002
        self.assertEqual(c3["clip"]["clip_id"], "clip_04")
        self.assertEqual(c3["clip"]["shot_type"], "data_card")
        self.assertTrue(any(p["id"] == "pkg_002" for p in c3["packaging"]))

        # 第 10 秒复播回升峰精准命中 clip_03、进货单台词与大字 pkg_001
        peak = res_pct["rewatch_peaks"][0]
        self.assertAlmostEqual(peak["rebound_pct"], 7.0, places=2)
        self.assertEqual(peak["clip"]["clip_id"], "clip_03")
        self.assertEqual(peak["clip"]["shot_type"], "receipt_closeup")
        self.assertIn("进货单", peak["audio"]["text"])
        self.assertTrue(any(p["id"] == "pkg_001" for p in peak["packaging"]))

        # 所有通俗归因文案必须 100% 零专业黑话
        all_cn_texts = [res_pct["summary_cn"], *res_pct["suggestions_cn"]]
        for txt in all_cn_texts:
            self.assertEqual(common.DELIVERABLE_META_RE.findall(txt), [], f"归因建议泄露黑话: {txt}")

    def test_smooth_curve_and_glitch_spike_do_not_false_alarm(self) -> None:
        # 温和匀速衰减不误报断崖或复播峰
        smooth = [100.0 - 1.5 * i for i in range(12)]
        res_smooth = CLR.diagnose_retention_curve(smooth, top_k=3)
        self.assertEqual(res_smooth["cliffs"], [])
        self.assertEqual(res_smooth["rewatch_peaks"], [])

        # 单秒采集毛刺（第 4 秒骤降 12pp 后第 5 秒立刻弹回 11pp）不误报为真断崖
        glitch = [100.0, 98.0, 96.0, 94.0, 82.0, 93.0, 91.0, 89.0, 87.0]
        res_glitch = CLR.diagnose_retention_curve(glitch, top_k=3)
        self.assertFalse(any(c["sec"] == 4.0 for c in res_glitch["cliffs"]), res_glitch["cliffs"])

    def test_legacy_diagnose_edl_drop_off_preserved(self) -> None:
        edl, _, _ = _sample_pipeline_artifacts()
        edl_p = self.root / "04_edl.json"
        common.write_json(edl_p, edl)
        hit = CLR.diagnose_edl_drop_off({
            "video_id": "v_old",
            "title": "老接口回归",
            "drop_off_sec": 4.2,
            "edl_path": str(edl_p),
        })
        self.assertIsNotNone(hit)
        self.assertEqual(hit["clip_id"], "clip_02")
        # 越界时间点仍必须返回 None
        oob = CLR.diagnose_edl_drop_off({
            "video_id": "v_old",
            "title": "越界测试",
            "drop_off_sec": 99.0,
            "edl_path": str(edl_p),
        })
        self.assertIsNone(oob)


class TestW3RelativeUpliftAndWeeklyReview(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w3_uplift_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_rolling_median_window_10_five_core_metrics(self) -> None:
        # 前 2 条为极低旧记录，应被 window=10 滑出不污染中位数
        history = [
            {
                "video_id": f"old_{i}",
                "date": f"2026-11-{i:02d}",
                "track": "store",
                "retention_3s": 0.10,
                "retention_5s": 0.05,
                "avg_watch_ratio": 0.10,
                "organic_pool_tier": 500,
                "high_intent_per_1k": 0.2,
            }
            for i in (1, 2)
        ]
        r3_vals = [0.45, 0.46, 0.48, 0.49, 0.50, 0.50, 0.51, 0.52, 0.54, 0.55]
        r5_vals = [0.35, 0.36, 0.38, 0.39, 0.40, 0.40, 0.41, 0.42, 0.44, 0.45]
        aw_vals = [0.42, 0.44, 0.46, 0.48, 0.50, 0.50, 0.52, 0.54, 0.56, 0.58]
        tier_vals = [500, 500, 3000, 3000, 3000, 3000, 3000, 3000, 10000, 10000]
        hi_vals = [1.5, 1.6, 1.8, 1.9, 2.0, 2.0, 2.1, 2.2, 2.4, 2.5]
        for idx in range(10):
            history.append({
                "video_id": f"h_{idx + 1:02d}",
                "date": f"2026-11-{idx + 3:02d}",
                "track": "store",
                "retention_3s": r3_vals[idx],
                "retention_5s": r5_vals[idx],
                "avg_watch_ratio": aw_vals[idx],
                "organic_pool_tier": tier_vals[idx],
                "high_intent_per_1k": hi_vals[idx],
            })

        current = {
            "video_id": "cur_01",
            "date": "2026-11-15",
            "track": "store",
            "retention_3s": 60.0,  # 故意传 0-100 百分数验证标度统一
            "retention_5s": 0.48,
            "avg_watch_sec": 24.0,
            "duration_sec": 40.0,  # 推导 avg_watch_ratio = 0.60
            "organic_pool_tier": "10000+",
            "high_intent_per_1k": 3.0,
        }
        res = CLR.compute_relative_uplift(current, history, window=10)
        self.assertEqual(res["baseline_status"], "ready")
        self.assertEqual(res["history_count_used"], 10)
        self.assertAlmostEqual(res["metrics"]["retention_3s"]["baseline_median"], 0.50, places=4)
        self.assertAlmostEqual(res["metrics"]["retention_3s"]["relative_uplift_pct"], 20.0, places=2)
        self.assertAlmostEqual(res["metrics"]["retention_5s"]["relative_uplift_pct"], 20.0, places=2)
        self.assertAlmostEqual(res["metrics"]["avg_watch_ratio"]["relative_uplift_pct"], 20.0, places=2)
        self.assertAlmostEqual(res["metrics"]["organic_pool_tier"]["baseline_median"], 3000.0, places=2)
        self.assertAlmostEqual(res["metrics"]["organic_pool_tier"]["relative_uplift_pct"], 233.33, places=2)
        self.assertAlmostEqual(res["metrics"]["high_intent_per_1k"]["relative_uplift_pct"], 50.0, places=2)
        self.assertEqual(common.DELIVERABLE_META_RE.findall(res["summary_cn"]), [])

    def test_insufficient_history_honest_degradation(self) -> None:
        current = {
            "video_id": "new_v",
            "retention_3s": 0.85,
            "retention_5s": 0.72,
            "avg_watch_ratio": 0.78,
            "organic_pool_tier": 10000,
            "high_intent_per_1k": 5.0,
        }
        # 仅 0 / 1 / 2 条历史记录时，绝不能虚报暴涨
        for n_hist in (0, 1, 2):
            hist = [
                {
                    "video_id": f"prev_{i}",
                    "retention_3s": 0.30,
                    "retention_5s": 0.20,
                    "avg_watch_ratio": 0.25,
                    "organic_pool_tier": 500,
                    "high_intent_per_1k": 0.5,
                }
                for i in range(n_hist)
            ]
            res = CLR.compute_relative_uplift(current, hist, window=10)
            self.assertEqual(res["baseline_status"], "insufficient_history")
            self.assertIsNone(res["composite_relative_uplift_pct"])
            for m in res["metrics"].values():
                self.assertEqual(m["baseline_status"], "insufficient_history")
                self.assertIsNone(m["relative_uplift_pct"])
                self.assertIsNone(m["baseline_median"])

    def test_weekly_review_integrates_curve_and_uplift_plain_cn(self) -> None:
        log_dir = self.root / "log_weekly"
        pipe_dir = self.root / "pipe"
        pipe_dir.mkdir(parents=True)
        edl, ae, pkg = _sample_pipeline_artifacts()
        common.write_json(pipe_dir / "04_edl.json", edl)
        common.write_json(pipe_dir / "03_audio_events.json", ae)
        common.write_json(pipe_dir / "06_packaging.json", pkg)

        for idx, rec in enumerate(CLR.DEMO_RECORDS):
            row = dict(rec)
            if idx == len(CLR.DEMO_RECORDS) - 1:
                row["edl_path"] = str(pipe_dir / "04_edl.json")
                row["retention_curve"] = [
                    100.0, 95.0, 92.0, 70.0, 68.0, 66.0, 65.0, 48.0, 47.0, 52.0, 54.0, 51.0, 38.0, 37.0, 36.0
                ]
            CLR.append_record(log_dir, row)

        rev = CLR.generate_weekly_review(log_dir, track="store")
        self.assertEqual(len(rev["curve_diagnoses"]), 1)
        self.assertEqual([c["sec"] for c in rev["curve_diagnoses"][0]["cliffs"]], [3.0, 7.0, 12.0])
        self.assertTrue(any(u["baseline_status"] == "ready" for u in rev["relative_uplifts"]))

        md_txt = Path(rev["weekly_review_md"]).read_text(encoding="utf-8")
        self.assertIn("对比自己近 10 条历史中位表现", md_txt)
        self.assertIn("逐秒观看留存拐点诊断", md_txt)
        self.assertNotIn("去重快照", md_txt)
        self.assertNotIn("95% 区间", md_txt)
        self.assertEqual(common.DELIVERABLE_META_RE.findall(md_txt), [], md_txt)


class TestW3CreativeFactorsAndBayesianFlywheel(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w3_bayes_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_four_creative_factors_registered_and_seven_legacy_preserved(self) -> None:
        # 既有 7 个微标量参数完整保留
        self.assertEqual(
            set(CE.PARAMETER_LIMITS.keys()),
            {
                "pause_sec",
                "persona_pause_sec",
                "twist_pause_sec",
                "narrative_pause_sec",
                "target_median_shot_sec",
                "target_aroll_ratio",
                "micro_hook_max_sec",
            },
        )
        # 4 个高杠杆创意因子与全部选项精准注册
        self.assertEqual(
            CE.CREATIVE_FACTORS,
            {
                "hook_angle": ("result_reverse", "contrarian_closeup", "number_proof", "story_mid"),
                "opening_visual": ("closeup_face", "action_peak_broll", "data_card", "split_contrast"),
                "proof_type": ("receipt_photo", "live_demo", "chat_quote", "before_after"),
                "pacing_arc": ("fast_hook_steady_body", "tight_punchy", "documentary_breath"),
            },
        )
        factors_info = CE.list_experiment_factors()
        self.assertEqual(len(factors_info["micro_scalar_parameters"]), 7)
        self.assertEqual(len(factors_info["creative_factors"]), 4)

        log_dir = self.root / "exp_log"
        # 验证 4 个高杠杆创意因子均可登记并通过完整预登记/评估/激活闭环
        for factor, opts in CE.CREATIVE_FACTORS.items():
            plan = {
                "id": f"exp_{factor}",
                "track": "creator",
                "design": "matched",
                "platform": "douyin",
                "traffic_source": "organic",
                "observation_hours": 48,
                "duration_band_sec": [20, 45],
                "variable": factor,
                "parameter": factor,
                "control_value": opts[0],
                "variant_value": opts[1],
                "primary_metric": "retention_3s",
                "min_units_per_arm": 5,
                "min_effect": 0.04,
            }
            reg_p = CE.register_plan(log_dir, plan)
            self.assertTrue(reg_p.is_file())

            # 非法创意选项必须被严格拦截
            bad_plan = {**plan, "id": f"bad_{factor}", "variant_value": "nonexistent_option"}
            with self.assertRaises(ValueError):
                CE.validate_plan(bad_plan)

        # 验证一个高杠杆创意因子可完整走完 evaluate -> activate 写入账号配置
        reg_doc = common.read_json(log_dir / "experiment_plans" / "exp_hook_angle.json")
        pub_t = datetime.fromisoformat(reg_doc["registered_at"]) + timedelta(seconds=10)
        rows = []
        for i in range(6):
            for arm, val, num in (("control", "result_reverse", 45 + i), ("variant", "contrarian_closeup", 60 + i)):
                row = {
                    "track": "creator",
                    "platform": "douyin",
                    "video_id": f"ha_{arm}_{i}",
                    "observation_hours": 48,
                    "duration_sec": 30,
                    "traffic_source": "organic",
                    "published_at": pub_t.isoformat(),
                    "captured_at": (pub_t + timedelta(hours=48)).isoformat(),
                    "metrics": {"retention_3s": {"numerator": num, "denominator": 100}},
                    "experiment": {"id": "exp_hook_angle", "pair_id": str(i), "arm": arm, "variable": "hook_angle", "value": val},
                }
                CLR.append_record(log_dir, row)
                rows.append(row)
        cands = CE.refresh_candidates(log_dir, rows, "creator")
        cand = next(c for c in cands if c["plan"]["id"] == "exp_hook_angle")
        self.assertEqual(cand["status"], "CANDIDATE")
        prof_p = CE.activate_candidate(log_dir, rows, cand["candidate_id"])
        self.assertEqual(common.read_json(prof_p)["hook_angle"], "contrarian_closeup")

    def test_bayesian_rate_shrinkage_small_sample_guard_and_clear_winner(self) -> None:
        # 1) 仅 2 条小样本（二项计数）：后验严格向全局先验收缩，且绝不 adopt_winner
        res_tiny = CE.evaluate_bayesian_rate_arms(
            {"result_reverse": {"successes": 2, "trials": 2}, "story_mid": {"successes": 0, "trials": 2}},
            prior_strength=6.0,
            seed=42,
        )
        prior_m = res_tiny["prior"]["prior_mean"]
        self.assertAlmostEqual(prior_m, 0.5, places=4)
        self.assertLess(res_tiny["arms"]["result_reverse"]["posterior_mean"], 1.0)
        self.assertGreater(res_tiny["arms"]["result_reverse"]["posterior_mean"], prior_m)
        self.assertGreater(res_tiny["arms"]["story_mid"]["posterior_mean"], 0.0)
        self.assertLess(res_tiny["arms"]["story_mid"]["posterior_mean"], prior_m)
        self.assertNotEqual(res_tiny["decision"], "adopt_winner")
        self.assertEqual(res_tiny["decision"], "keep_exploring")

        # 2) 仅 2 条大曝光视频列表：视频级防过离散生效，仍严格向先验收缩且绝不 adopt_winner
        res_2vid = CE.evaluate_bayesian_rate_arms(
            {
                "result_reverse": [{"numerator": 700, "denominator": 1000}, {"numerator": 720, "denominator": 1000}],
                "story_mid": [{"numerator": 440, "denominator": 1000}, {"numerator": 460, "denominator": 1000}],
            },
            prior_strength=6.0,
            seed=42,
        )
        self.assertGreater(res_2vid["arms"]["result_reverse"]["shrinkage_weight"], 0.15)
        self.assertLess(res_2vid["arms"]["result_reverse"]["posterior_mean"], 0.71)
        self.assertGreater(res_2vid["arms"]["story_mid"]["posterior_mean"], 0.45)
        self.assertNotEqual(res_2vid["decision"], "adopt_winner")
        self.assertEqual(res_2vid["decision"], "keep_exploring")

        # 3) 中等领先区间（0.70 <= prob_best < 0.90）：输出 prefer_explore_winner
        res_mid = CE.evaluate_bayesian_rate_arms(
            {
                "number_proof": [{"numerator": 590, "denominator": 1000}] * 5,
                "story_mid": [{"numerator": 490, "denominator": 1000}] * 5,
            },
            prior_strength=6.0,
            seed=42,
        )
        self.assertGreaterEqual(res_mid["leader_prob_best"], 0.70)
        self.assertLess(res_mid["leader_prob_best"], 0.90)
        self.assertEqual(res_mid["decision"], "prefer_explore_winner")

        # 4) 充分拉开差距且达最低观察门槛（>=5 条）：prob_best > 0.90 且正确 adopt_winner
        res_win = CE.evaluate_bayesian_rate_arms(
            {
                "result_reverse": [{"numerator": 680, "denominator": 1000}] * 6,
                "story_mid": [{"numerator": 440, "denominator": 1000}] * 6,
            },
            prior_strength=6.0,
            seed=42,
        )
        self.assertEqual(res_win["leader_arm"], "result_reverse")
        self.assertGreater(res_win["arms"]["result_reverse"]["prob_best"], 0.90)
        self.assertEqual(res_win["decision"], "adopt_winner")
        self.assertLess(
            res_win["arms"]["result_reverse"]["expected_regret"],
            res_win["arms"]["story_mid"]["expected_regret"],
        )
        for info in res_win["arms"].values():
            self.assertLess(info["cri_low"], info["posterior_mean"])
            self.assertLess(info["posterior_mean"], info["cri_high"])

    def test_bayesian_uplift_shrinkage_scale_invariance_and_thompson_reproducibility(self) -> None:
        # 1) 2 条小样本 Normal-Normal 收缩且绝不 adopt_winner
        small_u = {"live_demo": [24.0, 16.0], "receipt_photo": [4.0, -4.0]}
        res_small = CE.evaluate_bayesian_uplift_arms(small_u, prior_strength=3.0, seed=42)
        self.assertAlmostEqual(res_small["prior"]["prior_mean"], 10.0, places=4)
        self.assertAlmostEqual(res_small["arms"]["live_demo"]["posterior_mean"], 14.0, places=4)
        self.assertAlmostEqual(res_small["arms"]["receipt_photo"]["posterior_mean"], 6.0, places=4)
        self.assertNotEqual(res_small["decision"], "adopt_winner")
        self.assertEqual(res_small["decision"], "keep_exploring")

        # 2) 零组内方差小样本不除零崩溃，且仍向先验收缩
        zero_var = CE.evaluate_bayesian_uplift_arms({"a": [20.0, 20.0], "b": [0.0, 0.0]}, prior_strength=3.0, seed=42)
        self.assertAlmostEqual(zero_var["arms"]["a"]["posterior_mean"], 14.0, places=4)
        self.assertAlmostEqual(zero_var["arms"]["b"]["posterior_mean"], 6.0, places=4)
        self.assertNotEqual(zero_var["decision"], "adopt_winner")

        # 3) 充分拉开差距（6 条）且验证标度不变性（百分数 vs 小数）
        win_pct = {
            "live_demo": [28.0, 32.0, 25.0, 35.0, 30.0, 29.0],
            "receipt_photo": [2.0, -1.0, 5.0, 0.0, 3.0, -2.0],
        }
        win_ratio = {k: [v / 100.0 for v in vals] for k, vals in win_pct.items()}
        res_pct = CE.evaluate_bayesian_uplift_arms(win_pct, prior_strength=3.0, seed=42)
        res_ratio = CE.evaluate_bayesian_uplift_arms(win_ratio, prior_strength=3.0, seed=42)
        self.assertEqual(res_pct["leader_arm"], "live_demo")
        self.assertGreater(res_pct["leader_prob_best"], 0.90)
        self.assertEqual(res_pct["decision"], "adopt_winner")
        self.assertAlmostEqual(res_pct["leader_prob_best"], res_ratio["leader_prob_best"], places=5)
        self.assertEqual(res_pct["decision"], res_ratio["decision"])

        # 4) Thompson Sampling recommend_next_arm 同 seed 严格可复现 + 每周 3 条发片排期
        rec_a = CE.recommend_next_arm(res_small, seed=42, slots=3)
        rec_b = CE.recommend_next_arm(res_small, seed=42, slots=3)
        self.assertEqual(rec_a["recommended_arm"], rec_b["recommended_arm"])
        self.assertEqual(rec_a["sampled_scores"], rec_b["sampled_scores"])
        self.assertEqual(rec_a["weekly_3_slot_plan"], rec_b["weekly_3_slot_plan"])
        self.assertEqual(len(rec_a["weekly_3_slot_plan"]), 3)
        self.assertEqual(rec_a["strategy"], "thompson_sampling")

        # 直接传原始观测数据也能自动评估并推荐
        rec_direct = CE.recommend_next_arm(win_pct, mode="uplift", seed=42, slots=3)
        self.assertEqual(rec_direct["recommended_arm"], "live_demo")
        self.assertEqual(rec_direct["strategy"], "exploit_adopted_winner")
        self.assertEqual(len(rec_direct["weekly_3_slot_plan"]), 3)

    def test_cli_subcommands_end_to_end(self) -> None:
        # 1) content_experiment.py CLI: list-factors / bayesian-eval / recommend-next
        arms_json = self.root / "arms.json"
        common.write_json(arms_json, {
            "model": "rate",
            "arms": {
                "result_reverse": [{"numerator": 680, "denominator": 1000}] * 6,
                "story_mid": [{"numerator": 440, "denominator": 1000}] * 6,
            },
        })
        eval_out = self.root / "eval_out.json"

        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["content_experiment.py", "list-factors"]), contextlib.redirect_stdout(buf):
            CE.main()
        lf = json.loads(buf.getvalue())
        self.assertEqual(set(lf["creative_factors"].keys()), set(CE.CREATIVE_FACTORS.keys()))

        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            ["content_experiment.py", "bayesian-eval", "--input", str(arms_json), "--seed", "42", "--output", str(eval_out)],
        ), contextlib.redirect_stdout(buf):
            CE.main()
        ev = json.loads(buf.getvalue())
        self.assertEqual(ev["decision"], "adopt_winner")
        self.assertTrue(eval_out.is_file())

        # 将上一步评估 JSON 直接喂给 recommend-next
        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            ["content_experiment.py", "recommend-next", "--input", str(eval_out), "--seed", "42", "--slots", "3"],
        ), contextlib.redirect_stdout(buf):
            CE.main()
        rn = json.loads(buf.getvalue())
        self.assertEqual(rn["recommended_arm"], "result_reverse")
        self.assertEqual(len(rn["weekly_3_slot_plan"]), 3)

        # 2) content_log_review.py CLI: --diagnose-curve / --relative-uplift
        edl, ae, pkg = _sample_pipeline_artifacts()
        edl_p = self.root / "04_edl.json"
        ae_p = self.root / "03_audio_events.json"
        pkg_p = self.root / "06_packaging.json"
        common.write_json(edl_p, edl)
        common.write_json(ae_p, ae)
        common.write_json(pkg_p, pkg)

        curve_str = json.dumps([100, 95, 92, 70, 68, 66, 65, 48, 47, 52, 54, 51, 38, 37, 36])
        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            [
                "content_log_review.py",
                "--diagnose-curve", curve_str,
                "--edl", str(edl_p),
                "--audio-events", str(ae_p),
                "--packaging", str(pkg_p),
            ],
        ), contextlib.redirect_stdout(buf):
            CLR.main()
        dc = json.loads(buf.getvalue())
        self.assertEqual([c["sec"] for c in dc["cliffs"]], [3.0, 7.0, 12.0])

        log_dir = self.root / "cli_log"
        for rec in CLR.DEMO_RECORDS:
            CLR.append_record(log_dir, dict(rec))
        cur_str = json.dumps({"video_id": "v_999", "retention_3s": 0.72, "high_intent_per_1k": 2.4})
        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            ["content_log_review.py", "--log-dir", str(log_dir), "--track", "store", "--relative-uplift", cur_str],
        ), contextlib.redirect_stdout(buf):
            CLR.main()
        ru = json.loads(buf.getvalue())
        self.assertEqual(ru["baseline_status"], "ready")
        self.assertIn("retention_3s", ru["metrics"])

        # 3) content_log_review.py CLI: --bayesian-eval / --recommend-next（兼容 {model, arms} 包装格式）
        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            ["content_log_review.py", "--bayesian-eval", str(arms_json), "--seed", "42"],
        ), contextlib.redirect_stdout(buf):
            CLR.main()
        bev = json.loads(buf.getvalue())
        self.assertEqual(bev["model"], "beta_binomial_hierarchical")
        self.assertEqual(bev["decision"], "adopt_winner")

        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv",
            ["content_log_review.py", "--recommend-next", str(arms_json), "--seed", "42", "--slots", "3"],
        ), contextlib.redirect_stdout(buf):
            CLR.main()
        brn = json.loads(buf.getvalue())
        self.assertEqual(brn["recommended_arm"], "result_reverse")
        self.assertEqual(len(brn["weekly_3_slot_plan"]), 3)


class TestW3RedlinesAndZeroHeavyDeps(unittest.TestCase):
    def test_zero_heavy_ml_imports_and_zero_privacy_path_leaks(self) -> None:
        forbidden_pkgs = {"pymc", "pymc3", "duckdb", "torch", "pytorch"}
        priv_path_re = re.compile(
            r"(?:" + "/" + r"(?:Users|home)/[A-Za-z0-9._-]+|C:\\" + r"Users\\[A-Za-z0-9._-]+)"
        )
        targets = [
            SCRIPTS_DIR / "content_experiment.py",
            SCRIPTS_DIR / "content_log_review.py",
            Path(__file__).resolve(),
        ]
        for path in targets:
            src = path.read_text(encoding="utf-8")
            self.assertIsNone(priv_path_re.search(src), f"隐私绝对路径泄漏: {path}")
            tree = ast.parse(src, filename=str(path))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0].lower())
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0].lower())
            self.assertEqual(imported & forbidden_pkgs, set(), f"禁止引入重依赖 {imported & forbidden_pkgs}: {path}")


if __name__ == "__main__":
    unittest.main()
