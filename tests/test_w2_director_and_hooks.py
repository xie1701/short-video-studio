#!/usr/bin/env python3
"""
Wave 2 (W2.3) 回归测试：
1. step5_subtitles：05a_semantic_subtitles 任务导出、大模型直通主干、subtitle_source 标记、零 truth_subtitle_patch、text_utils 归一复用；
2. director_plan：紧凑 Schema IR 导出（build_compact_director_tasks）与无损展开校验（expand_compact_director_plan）及完整 schema 兼容；
3. step9_title_cover：铲除营销号废话模板、消费 00_raw_intel 一手情报数字/客诉生成差异化文案、黄金 3 秒三轨错位互补检测与自动纠偏；
4. ending_plan：铲除刻板营销收尾套话，改为基于真实核心数字/痛点/事件回扣的自然克制收口且零省略号截断；
5. run_pipeline：真·模块化 3-Hook 视频赛马（3 条完整可发布 MP4、中后段复用、首帧像素实质不同、三轨互补全过、360px 缩略对比度实测、兼容 FFmpeg 9.0.2）。
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import director_plan
import ending_plan
import run_pipeline
import step5_subtitles
import step9_title_cover
import text_utils


def _make_sample_audio_events() -> dict:
    return {
        "locked_duration_sec": 12.0,
        "sentences": [
            {
                "id": "s001",
                "start_sec": 0.0,
                "end_sec": 3.6,
                "text": "今天带你核对六百平老店的后厨账本。",
                "pause_after_sec": 0.25,
                "keywords": ["六百平", "老店", "后厨账本"],
                "words": [
                    {"word": "今天", "start_sec": 0.0, "end_sec": 0.45},
                    {"word": "带你", "start_sec": 0.45, "end_sec": 0.85},
                    {"word": "核对", "start_sec": 0.85, "end_sec": 1.35},
                    {"word": "六百平", "start_sec": 1.35, "end_sec": 2.0},
                    {"word": "老店", "start_sec": 2.0, "end_sec": 2.45},
                    {"word": "的", "start_sec": 2.45, "end_sec": 2.65},
                    {"word": "后厨账本", "start_sec": 2.65, "end_sec": 3.6},
                ],
            },
            {
                "id": "s002",
                "start_sec": 3.85,
                "end_sec": 8.1,
                "text": "核心不是租金贵，而是冷链损耗占了38%成本。",
                "pause_after_sec": 0.30,
                "keywords": ["租金", "冷链损耗", "38%成本"],
                "words": [
                    {"word": "核心", "start_sec": 3.85, "end_sec": 4.3},
                    {"word": "不是", "start_sec": 4.3, "end_sec": 4.75},
                    {"word": "租金贵", "start_sec": 4.75, "end_sec": 5.4},
                    {"word": "而是", "start_sec": 5.4, "end_sec": 5.85},
                    {"word": "冷链损耗", "start_sec": 5.85, "end_sec": 6.75},
                    {"word": "占了", "start_sec": 6.75, "end_sec": 7.15},
                    {"word": "38%", "start_sec": 7.15, "end_sec": 7.65},
                    {"word": "成本", "start_sec": 7.65, "end_sec": 8.1},
                ],
            },
            {
                "id": "s003",
                "start_sec": 8.4,
                "end_sec": 11.6,
                "text": "我们把当日现采改成分时段进货，每月实省4.2万元。",
                "pause_after_sec": 0.0,
                "keywords": ["分时段进货", "4.2万元"],
                "words": [
                    {"word": "我们", "start_sec": 8.4, "end_sec": 8.75},
                    {"word": "把", "start_sec": 8.75, "end_sec": 8.95},
                    {"word": "当日现采", "start_sec": 8.95, "end_sec": 9.65},
                    {"word": "改成", "start_sec": 9.65, "end_sec": 10.0},
                    {"word": "分时段进货", "start_sec": 10.0, "end_sec": 10.75},
                    {"word": "每月", "start_sec": 10.75, "end_sec": 11.0},
                    {"word": "实省", "start_sec": 11.0, "end_sec": 11.25},
                    {"word": "4.2万元", "start_sec": 11.25, "end_sec": 11.6},
                ],
            },
        ],
    }


def _make_sample_raw_intel() -> dict:
    return {
        "utterance_count": 3,
        "verified_by_real_users": True,
        "pain_keywords": ["冷链损耗", "租金成本", "后厨账本"],
        "customer_questions": ["六百平门店每个月损耗到底吃掉多少钱？"],
        "raw_pain_phrases": [
            {"quote": "生意看着挺忙，月底一算账反倒亏钱", "triggers": ["亏钱"], "is_question": False, "score": 9.0}
        ],
        "proof_assets": [
            {
                "filename": "ledger_oct.jpg",
                "proof_type": "bill",
                "extracted_text": "10月冷链损耗占比38%，分时段进货后月省4.2万元",
                "extracted_numbers": ["38%", "4.2万元", "600平"],
                "extracted_facts": ["10月冷链损耗占比38%，改分时段进货后每月实省4.2万元"],
                "extraction_source": "multimodal_agent",
            }
        ],
        "objection_graph": [
            {
                "id": "obj_01",
                "customer_quote": "是不是房租太高才赚不到钱？",
                "underlying_fear": "误判成本大头",
                "matched_proof_ids": ["ledger_oct.jpg"],
                "concrete_evidence": [
                    "账本实测冷链损耗占38%，远超房租波动",
                    "改分时段进货后每月实省4.2万元",
                ],
                "shootable_scene_hint": "特写冷库出货单与月度损耗表",
                "evidence_backed": True,
                "priority_score": 9.5,
            },
            {
                "id": "obj_02",
                "customer_quote": "换供应商会不会影响出餐速度？",
                "underlying_fear": "担心断货或延误",
                "matched_proof_ids": [],
                "concrete_evidence": [],
                "shootable_scene_hint": "拍摄早晚两次签收单",
                "evidence_backed": False,
                "priority_score": 6.0,
            },
        ],
        "verifiable_facts_ledger": [
            {"fact": "600平老店改分时段进货后每月实省4.2万元", "source": "ledger_oct.jpg"}
        ],
    }


class TestW2SemanticSubtitlesAndTextUtils(unittest.TestCase):
    def test_export_semantic_tasks_and_llm_passthrough_no_truth_patch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_w2_s5_") as td:
            pdir = Path(td)
            ae = _make_sample_audio_events()
            common.write_json(pdir / "03_audio_events.json", ae)
            common.write_json(pdir / "04_edl.json", {"clips": [], "style_id": "store_bold_yellow"})
            common.write_json(pdir / "01_manifest.json", {"items": []})
            (pdir / "terms.txt").write_text("冷链损耗\n分时段进货\n", encoding="utf-8")

            tasks_path = step5_subtitles.export_semantic_subtitle_tasks(pdir, track="store")
            self.assertTrue(tasks_path.is_file())
            self.assertEqual(tasks_path.name, "05a_semantic_subtitle_tasks.json")
            tasks_doc = common.read_json(tasks_path)
            self.assertEqual(tasks_doc["step"], "05a_semantic_subtitle_tasks")
            self.assertEqual(len(tasks_doc["sentences"]), 3)
            self.assertIn("冷链损耗", tasks_doc["protected_terms"])
            self.assertGreaterEqual(tasks_doc["max_chars_per_line"], 4)

            # 写入宿主大模型生成的 05a_semantic_subtitles.json 并验证直通主干
            common.write_json(
                pdir / "05a_semantic_subtitles.json",
                {
                    "source": "llm_semantic",
                    "segments": [
                        {"text": "今天带你核对", "keywords": ["核对"]},
                        {"text": "六百平老店的后厨账本", "keywords": ["六百平", "后厨账本"]},
                        {"text": "核心不是租金贵", "keywords": ["租金贵"]},
                        {"text": "而是冷链损耗占了38%成本", "keywords": ["冷链损耗", "38%成本"]},
                        {"text": "我们把当日现采", "keywords": ["当日现采"]},
                        {"text": "改成分时段进货", "keywords": ["分时段进货"]},
                        {"text": "每月实省4.2万元", "keywords": ["4.2万元"]},
                    ],
                },
            )
            res = step5_subtitles.run_step5(pdir, track="store", template_id="store_bold_yellow")
            self.assertEqual(res["subtitle_source"], "llm_semantic")
            self.assertEqual(res["semantic_override_origin"], "05a_semantic_subtitles")
            self.assertNotIn("truth_subtitle_patch", res)
            disk_doc = common.read_json(pdir / "05_subtitles.json")
            self.assertEqual(disk_doc["subtitle_source"], "llm_semantic")
            self.assertNotIn("truth_subtitle_patch", disk_doc)
            self.assertGreaterEqual(len(disk_doc["entries"]), 5)

    def test_offline_fallback_source_without_semantic_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_w2_s5_fb_") as td:
            pdir = Path(td)
            common.write_json(pdir / "03_audio_events.json", _make_sample_audio_events())
            common.write_json(pdir / "04_edl.json", {"clips": [], "style_id": "store_bold_yellow"})
            common.write_json(pdir / "01_manifest.json", {"items": []})

            res = step5_subtitles.run_step5(pdir, track="store", template_id="store_bold_yellow")
            self.assertEqual(res["subtitle_source"], "offline_fallback")
            self.assertIsNone(res["semantic_override_origin"])
            self.assertNotIn("truth_subtitle_patch", res)

    def test_step5_reuses_text_utils_for_word_boundary_and_tail_stripping(self) -> None:
        self.assertIs(step5_subtitles._tu_strip_dangling_tail, text_utils.strip_dangling_tail)
        self.assertIs(step5_subtitles._tu_cut_at_word_boundary, text_utils.cut_at_word_boundary)
        l1, l2 = step5_subtitles.split_semantic_two_lines("我们核对冷链损耗的，差了三倍", max_first=8)
        self.assertTrue(l1)
        self.assertTrue(l2)
        self.assertLessEqual(len(l1), 8)
        self.assertNotIn(l1[-1], "的得地把被")


class TestW2CompactDirectorIR(unittest.TestCase):
    def test_build_compact_tasks_and_expand_losslessly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_w2_dir_") as td:
            pdir = Path(td)
            ae = _make_sample_audio_events()
            intel = _make_sample_raw_intel()
            common.write_json(pdir / "03_audio_events.json", ae)
            common.write_json(pdir / "00_raw_intel.json", intel)

            compact_tasks_p = director_plan.build_compact_director_tasks(pdir, style_id="style_02")
            self.assertTrue(compact_tasks_p.is_file())
            tasks_doc = common.read_json(compact_tasks_p)
            self.assertEqual(tasks_doc["schema_mode"], "compact_ir")
            self.assertEqual(tuple(tasks_doc["compact_act_fields"]), director_plan.COMPACT_ACT_FIELDS)
            self.assertEqual(len(tasks_doc["sentences"]), 3)
            facts_list = tasks_doc["raw_intel_facts"]
            self.assertTrue(any("38%" in f or "4.2万元" in f for f in facts_list))
            # 验证 concrete_evidence 为 list[str] 正确逐项展开，空列表正确回退 customer_quote，绝不泄漏 Python 列表字面量
            self.assertTrue(any("账本实测冷链损耗占38%" in f for f in facts_list))
            self.assertTrue(any("换供应商会不会影响出餐速度" in f for f in facts_list))
            for f in facts_list:
                self.assertNotIn("['", f)
                self.assertNotIn("']", f)

            compact_plan = {
                "schema_mode": "compact_ir",
                "style_id": "style_02",
                "gbro_cover_9x16_path": "09_gbro_i2i_cover_9x16.png",
                "acts": [
                    {
                        "sentence_ids": ["s001"],
                        "role": "hook",
                        "camera": "slow_push_115",
                        "broll_policy": "lock_aroll",
                        "broll_keywords": ["后厨账本"],
                        "visual_headline": "六百平账本",
                        "music_cue": "delay_entry",
                        "three_track_hook": {
                            "visual_cue": "手写后厨账本特写",
                            "opening_text": "冷链损耗38%",
                            "audio_line": "今天带你核对六百平老店的后厨账本。",
                        },
                    },
                    {
                        "sentence_ids": ["s002"],
                        "role": "twist",
                        "camera": "side_shift_card",
                        "broll_policy": "lock_aroll",
                        "broll_keywords": ["冷链损耗"],
                        "visual_headline": "38%成本",
                        "music_cue": "silence_drop",
                        "three_track_hook": None,
                    },
                    {
                        "sentence_ids": ["s003"],
                        "role": "proof",
                        "camera": "steady_hold",
                        "broll_policy": "lock_aroll",
                        "broll_keywords": ["分时段进货"],
                        "visual_headline": "实省4.2万元",
                        "music_cue": "section_swell",
                        "three_track_hook": None,
                    },
                ],
            }
            snapshot = copy.deepcopy(compact_plan)
            self.assertTrue(director_plan.is_compact_director_plan(compact_plan))
            expanded = director_plan.expand_compact_director_plan(
                compact_plan, ae, style_id="style_02", pipeline_dir=pdir,
            )
            # 不得修改调用方入参
            self.assertEqual(compact_plan, snapshot)
            self.assertEqual(expanded["step"], "03b_director_plan")
            self.assertEqual(expanded["source"], "agent")
            self.assertTrue(expanded["compact_ir_expanded"])
            self.assertEqual(expanded["theme_profile"], "style_02_unified")
            self.assertEqual(len(expanded["acts"]), 3)
            self.assertEqual(len(expanded["music_cues"]), 3)
            self.assertIn("three_track_hook", expanded)
            self.assertEqual(expanded["three_track_hook"]["opening_text"], "冷链损耗38%")
            self.assertEqual(expanded.get("gbro_cover_9x16_path"), "09_gbro_i2i_cover_9x16.png")

            recheck = director_plan.validate_director_plan(expanded, ae)
            self.assertTrue(recheck["ok"], recheck["errors"])

    def test_compact_plan_rejects_hallucinated_headline_and_missing_sentence(self) -> None:
        ae = _make_sample_audio_events()
        bad_hallucination = {
            "schema_mode": "compact_ir",
            "style_id": "style_02",
            "acts": [
                {
                    "sentence_ids": ["s001", "s002", "s003"],
                    "role": "hook",
                    "camera": "steady_hold",
                    "broll_policy": "lock_aroll",
                    "broll_keywords": [],
                    "visual_headline": "宇宙飞船",
                    "music_cue": None,
                    "three_track_hook": None,
                }
            ],
        }
        with self.assertRaises(ValueError) as ctx_h:
            director_plan.expand_compact_director_plan(bad_hallucination, ae)
        self.assertIn("hallucinated_token", str(ctx_h.exception))

        bad_missing = {
            "schema_mode": "compact_ir",
            "style_id": "style_02",
            "acts": [
                {
                    "sentence_ids": ["s001"],
                    "role": "hook",
                    "camera": "steady_hold",
                    "broll_policy": "lock_aroll",
                    "broll_keywords": [],
                    "visual_headline": "六百平",
                    "music_cue": None,
                    "three_track_hook": None,
                }
            ],
        }
        with self.assertRaises(ValueError) as ctx_m:
            director_plan.expand_compact_director_plan(bad_missing, ae)
        self.assertIn("missing_sentence_ids", str(ctx_m.exception))

    def test_full_schema_backward_compatibility(self) -> None:
        ae = _make_sample_audio_events()
        full = director_plan.generate_deterministic_director_plan(ae, style_id="style_02")
        self.assertFalse(director_plan.is_compact_director_plan(full))
        checked = director_plan.expand_compact_director_plan(full, ae)
        self.assertEqual(checked["step"], "03b_director_plan")
        self.assertEqual(len(checked["acts"]), len(full["acts"]))


class TestW2DeTemplatedCopyAndThreeTrackProtocol(unittest.TestCase):
    def test_publish_copy_pack_zero_marketing_cliches_and_uses_raw_intel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_w2_s9_") as td:
            pdir = Path(td)
            ae = _make_sample_audio_events()
            intel = _make_sample_raw_intel()
            common.write_json(pdir / "00_raw_intel.json", intel)

            pack = step9_title_cover.build_publish_copy_pack(
                pdir,
                title_seed="今天带你核对六百平老店的后厨账本",
                hook_text="今天带你核对六百平老店的后厨账本",
                sentences=ae["sentences"],
                keywords=["六百平", "冷链损耗", "分时段进货"],
                track="store",
                cover_main="冷链损耗38%\n每月实省4.2万",
                cover_sub="门店实拍 · 账本核对",
                attribution_code="SVS-W2-01",
            )
            self.assertEqual(pack["attribution_code"], "SVS-W2-01")
            plats = pack["platforms"]
            self.assertEqual(set(plats.keys()), {"douyin_shipinhao", "xiaohongshu", "bilibili"})
            for t in plats["douyin_shipinhao"]["titles"]:
                self.assertLessEqual(len(t), 28)
            self.assertLessEqual(len(plats["douyin_shipinhao"]["copy"]), 100)
            for t in plats["xiaohongshu"]["titles"]:
                self.assertLessEqual(len(t), 20)
            for t in plats["bilibili"]["titles"]:
                self.assertLessEqual(len(t), 40)

            all_texts = [
                pack["preferred_title"],
                *plats["douyin_shipinhao"]["titles"],
                plats["douyin_shipinhao"]["copy"],
                *plats["xiaohongshu"]["titles"],
                *plats["xiaohongshu"]["paragraphs"],
                *plats["bilibili"]["titles"],
                plats["bilibili"]["description"],
                plats["bilibili"]["pinned_comment"],
                (pdir / "09_publish_copy_pack.md").read_text(encoding="utf-8"),
            ]
            joined = "\n".join(all_texts)
            self.assertIsNone(step9_title_cover.contains_marketing_cliche(joined))
            for banned in (
                "做好「",
                "为什么大家总在",
                "看完就明白",
                "收藏备用｜",
                "一次看懂",
                "1️⃣ 先看核心现象",
                "2️⃣ 再看容易忽略的细节",
                "建议先收藏，下次真用到的时候照着核对一遍",
                "【深度拆解】",
                "你平时遇到过类似情况吗？评论区聊聊",
            ):
                self.assertNotIn(banned, joined)
            # 交付物零黑话泄露，且绝不把 objection_graph[*].concrete_evidence (list[str]) 强转成列表字面量泄漏到文案
            self.assertIsNone(common.DELIVERABLE_META_RE.search(joined))
            self.assertNotIn("['", joined)
            self.assertNotIn("']", joined)
            # 一手情报数字/异议内容真实入文案
            self.assertTrue(any(tok in joined for tok in ("38%", "4.2万元", "房租太高", "损耗")))

            # 同步验证 concrete_evidence 兼容旧版 str 形态
            intel_str = copy.deepcopy(intel)
            intel_str["objection_graph"][0]["concrete_evidence"] = "账本实测冷链损耗占38%"
            sig_str = step9_title_cover._extract_fact_signals(ae["sentences"], raw_intel=intel_str)
            self.assertTrue(any("冷链损耗占38%" in ev for ev in sig_str["evidence_items"]))
            self.assertIn("38%", sig_str["intel_numbers"])

    def test_three_track_complementarity_detects_parroting_and_rewrites(self) -> None:
        ae = _make_sample_audio_events()
        intel = _make_sample_raw_intel()
        first_spoken = ae["sentences"][0]["text"]

        # 情形 1：首帧大字照抄第一句口播 -> 必须拦截并自动改写为数字/反常识锚点
        res_dup = step9_title_cover.audit_three_track_complementarity(
            visual_cue="手写后厨账本特写",
            opening_text="核对六百平老店后厨账本",
            first_spoken_line=first_spoken,
            sentences=ae["sentences"],
            raw_intel=intel,
        )
        self.assertTrue(res_dup["overlap_detected"])
        self.assertTrue(res_dup["rewritten"])
        self.assertTrue(res_dup["passed"])
        self.assertNotEqual(res_dup["final_opening_text"], "核对六百平老店后厨账本")
        self.assertLess(res_dup["final_char_jaccard"], 0.50)
        self.assertLess(res_dup["final_lcs_ratio"], 0.55)
        self.assertIsNone(step9_title_cover.contains_marketing_cliche(res_dup["final_opening_text"]))

        # 情形 2：首帧大字天然与第一句口播错位互补 -> 直接放行不改写
        res_ok = step9_title_cover.audit_three_track_complementarity(
            visual_cue="冷库出货单特写",
            opening_text="冷链损耗占38%",
            first_spoken_line=first_spoken,
            sentences=ae["sentences"],
            raw_intel=intel,
        )
        self.assertFalse(res_ok["overlap_detected"])
        self.assertFalse(res_ok["rewritten"])
        self.assertTrue(res_ok["passed"])

    def test_ending_plan_de_templated_and_fact_grounded(self) -> None:
        segs = [
            {"text": "我们店开了八年，每天现切14斤牛肉"},
            {"text": "冷链损耗其实占了38%成本"},
            {"text": "这个账就是这么算出来的"},
        ]
        profile = {
            "store_name": "老杨家烧烤",
            "city": "珠海",
            "main_service": "烧烤",
            "address": "香洲区凤凰路 12 号",
        }
        plan_store = ending_plan.analyze_ending(segs, profile=profile)
        plan_bare = ending_plan.analyze_ending(segs, profile=None)

        all_cands = [c["text"] for c in plan_store["candidates"] + plan_bare["candidates"]]
        joined = "\n".join(all_cands)
        for banned in (
            "评论区说一句，我一条条回",
            "我这人做事实在，不合适会当场说，省得你白花钱",
            "这件事，说到底就是别糊弄人",
            "点赞关注",
        ):
            self.assertNotIn(banned, joined)
        # 必须回扣真实数字/痛点
        self.assertTrue(any(tok in joined for tok in ("八年", "14斤", "38%")))
        # 门店核心事实保留且不省略截断
        best_store = ending_plan.best_card_text(plan_store)
        self.assertIn("珠海", best_store)
        self.assertIn("老杨家烧烤", best_store)
        self.assertIn("凤凰路", best_store)

        for txt in all_cands:
            m_line, s_line = ending_plan.split_card_text(txt)
            self.assertTrue(m_line)
            self.assertNotIn("…", m_line)
            self.assertNotIn("…", s_line)
        persona_bare = next(c["text"] for c in plan_bare["candidates"] if c["type"] == "人设")
        pm, ps = ending_plan.split_card_text(persona_bare)
        self.assertTrue(pm and ps)


class TestW2ModularThreeHookVariants(unittest.TestCase):
    def test_modular_three_hook_variants_full_videos_and_distinct_first_frames(self) -> None:
        ffmpeg = common.find_bin("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg 不可用，跳过真 3-Hook 视频生成测试")

        with tempfile.TemporaryDirectory(prefix="svs_w2_hooks_") as td:
            pdir = Path(td)
            final_mp4 = pdir / "output_final.mp4"

            # 生成 8.0s 竖版合成视频（前 4s 与后 4s 色彩/几何显著不同，且每秒含关键帧，兼容 FFmpeg 9.0.2）
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=0x1e3a8a:s=360x640:r=30:d=4.0",
                "-f", "lavfi", "-i", "color=c=0x14532d:s=360x640:r=30:d=4.0",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8.0",
                "-filter_complex",
                "[0:v]drawbox=x=40:y=180:w=280:h=240:color=0xdc2626@0.9:t=fill[v0];"
                "[1:v]drawbox=x=60:y=120:w=240:h=360:color=0xfacc15@0.95:t=fill[v1];"
                "[v0][v1]concat=n=2:v=1:a=0,format=yuv420p[v]",
                "-map", "[v]", "-map", "2:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-keyint_min", "30",
                "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                str(final_mp4),
            ]
            common.run_cmd(cmd)
            orig_dur = common.media_duration_sec(common.ffprobe_media(final_mp4))
            self.assertGreaterEqual(orig_dur, 7.5)

            ae = {
                "locked_duration_sec": orig_dur,
                "sentences": [
                    {"id": "s001", "start_sec": 0.0, "end_sec": 3.5, "text": "今天带你核对六百平老店的后厨账本。", "keywords": ["六百平", "后厨账本"]},
                    {"id": "s002", "start_sec": 3.5, "end_sec": 7.8, "text": "核心不是租金贵，而是冷链损耗占了38%成本。", "keywords": ["冷链损耗", "38%成本"]},
                ],
            }
            common.write_json(pdir / "03_audio_events.json", ae)
            common.write_json(pdir / "04_edl.json", {
                "clips": [
                    {"clip_id": "c1", "track_role": "a_roll", "timeline_in_sec": 0.0, "timeline_out_sec": 4.0},
                    {"clip_id": "c2", "track_role": "b_roll", "timeline_in_sec": 4.0, "timeline_out_sec": orig_dur},
                ]
            })
            common.write_json(pdir / "00_raw_intel.json", _make_sample_raw_intel())
            common.write_json(pdir / "09_title_cover.json", {
                "titles": ["六百平老店后厨账本实拍", "冷链损耗占了38%成本", "改分时段进货月省4.2万"],
                "cover_main": "冷链损耗38%\n月省4.2万元",
                "card_y": 260,
            })

            out_json_p = run_pipeline._generate_hook_variants(pdir, 3)
            self.assertIsNotNone(out_json_p)
            assert out_json_p is not None
            doc = common.read_json(out_json_p)

            self.assertEqual(doc["kind"], "modular_true_hook_variants")
            self.assertEqual(doc["count"], 3)
            self.assertTrue(doc["source_video_sha256"])
            self.assertGreaterEqual(doc["hook_cut_sec"], 3.0)
            self.assertLessEqual(doc["hook_cut_sec"], 5.0)

            variants = doc["variants"]
            self.assertEqual(
                [v["angle"] for v in variants],
                ["result_reverse", "contrarian_closeup", "number_proof"],
            )

            first_frames = []
            for v in variants:
                self.assertTrue(v["body_reused"], f"{v['variant_id']} 未复用中后段")
                self.assertTrue(v["three_track_passed"], f"{v['variant_id']} 未通过三轨互补")
                self.assertGreaterEqual(v["thumb_360px_contrast"], 3.8, f"{v['variant_id']} 360px 对比度不足")
                self.assertLessEqual(
                    abs(float(v["full_duration_sec"]) - orig_dur),
                    0.75,
                    f"{v['variant_id']} 成片时长 {v['full_duration_sec']} 偏离原片 {orig_dur}",
                )
                mp4_p = Path(v["video_mp4"])
                cov_p = Path(v["cover_jpg"])
                self.assertTrue(mp4_p.is_file() and mp4_p.stat().st_size > 0)
                self.assertTrue(cov_p.is_file() and cov_p.stat().st_size > 0)
                with Image.open(cov_p) as im:
                    first_frames.append(np.asarray(im.convert("RGB").resize((180, 320)), dtype=np.float32))

            # 验证 3 版首帧像素两两存在实质视觉差异（彻底告别仅贴细小标题条的假变体）
            for i in range(3):
                for j in range(i + 1, 3):
                    mad = float(np.mean(np.abs(first_frames[i] - first_frames[j])))
                    self.assertGreaterEqual(
                        mad,
                        10.0,
                        f"hook_v{i + 1} 与 hook_v{j + 1} 首帧像素过于雷同 (MAD={mad:.2f})",
                    )

    def test_red_lines_no_ffmpeg_banned_flags_no_privacy_leak_no_pytorch(self) -> None:
        owned_files = [
            SCRIPTS_DIR / "step5_subtitles.py",
            SCRIPTS_DIR / "director_plan.py",
            SCRIPTS_DIR / "step9_title_cover.py",
            SCRIPTS_DIR / "ending_plan.py",
            SCRIPTS_DIR / "run_pipeline.py",
            Path(__file__).resolve(),
        ]
        bad_home = "/" + "Users/"
        bad_torch = "import " + "torch"
        for fp in owned_files:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(bad_home, txt, f"{fp.name} 泄露个人家目录绝对路径")
            self.assertNotIn(bad_torch, txt, f"{fp.name} 禁止引入 PyTorch 重依赖")

        # 确认 _generate_hook_variants 源码严格零 drawtext、零 -vsync
        rp_src = (SCRIPTS_DIR / "run_pipeline.py").read_text(encoding="utf-8")
        hv_start = rp_src.index("def _render_hook_overlay_png(")
        hv_end = rp_src.index("def write_decisions_made(")
        hv_slice = rp_src[hv_start:hv_end]
        self.assertNotIn("drawtext", hv_slice)
        self.assertNotIn("-vsync", hv_slice)


if __name__ == "__main__":
    unittest.main()
