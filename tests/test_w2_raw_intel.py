#!/usr/bin/env python3
"""Wave 2 (W2.1) 回归测试：
1. raw_intel_ingest.extract_proof_asset_content：
   - 图片凭证自动调用 vision_backend.run_ocr 提取真实文字、价格数字、比率、日期与关键声明
   - 支持同目录预提取文本/JSON 缓存与可选 SVS_VLM_ENDPOINT 抄录
   - OCR 不可用时诚实标 ocr_status="unavailable"，绝不从文件名瞎编内容
   - 文本凭证（.txt/.json/.csv/.md）安全限长读取并提取关键事实与数字
2. raw_intel_ingest.extract_raw_intel：
   - 基于图内真实提取内容（而非仅文件名）构建结构化 objection_graph 与 verifiable_facts_ledger
   - 保留 proof_assets 与 00_raw_intel.json 全部既有字段向后兼容
3. audit_opening_promise：识别空洞营销号开场白、未兑现承诺缺口、因果归因谬误，放行实证扎实脚本
4. recommend_length_stop_loss：干瘪/注水素材精准触发 18–25s 紧凑止损，充实素材不误触发，全大白话零黑话
5. 00_confirm_plan.md（workflow_guard & plan_account_calendar）：展示一手实证与开头兑现自检 + 节奏与时长止损建议，
   完整通过 validate_plain_cn、creator 轨零门店话术，且 Wave 0 approve_final / record-audit 门禁零破坏
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import sha256_file, write_json  # noqa: E402
from plan_account_calendar import (  # noqa: E402
    find_jargon_hits,
    run_entry_new_planning,
    validate_plain_cn,
)
import raw_intel_ingest as RI  # noqa: E402
import vision_backend as VB  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _all_green_redlines() -> dict:
    return {
        "same_scene_consistency": {
            "passed": True,
            "note": "同场实拍一致",
            "evidence_timestamps": ["00:00", "00:10"],
        },
        "lip_sync_authenticity": {
            "passed": True,
            "note": "口型一致，无画外静音张嘴",
            "evidence_timestamps": ["00:02", "00:08"],
        },
        "text_visual_emotion_match": {
            "passed": True,
            "note": "文案与画面情绪匹配",
            "evidence_timestamps": ["00:03"],
        },
        "frame_cleanliness": {
            "passed": True,
            "note": "画面整洁无重影残字",
            "evidence_timestamps": ["00:05"],
        },
        "pacing_matches_theme": {
            "passed": True,
            "note": "节奏克制自然",
            "evidence_timestamps": ["00:00", "00:12"],
        },
    }


class TestW2RawIntelMultimodal(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_w2_raw_intel_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_extract_proof_image_ocr_cache_and_vlm(self) -> None:
        proof_dir = self.root / "proofs"
        proof_dir.mkdir()

        # 1) 图片走 Wave 0 vision_backend.run_ocr 提取真实价格、比率、日期与声明
        img_inv = proof_dir / "IMG_2048.jpg"
        img_inv.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-bytes")
        mock_ocr_payload = {
            "ok": True,
            "status": "ok",
            "backend": "apple_vision",
            "diagnostic": "",
            "width": 1080,
            "height": 1440,
            "texts": [
                {"text": "日期：2026-03-18", "confidence": 0.99, "bbox": {"x": 0.1, "y": 0.1, "w": 0.4, "h": 0.05}},
                {"text": "鲜切牛吊龙 48.5元/斤 数量 35斤", "confidence": 0.98, "bbox": {"x": 0.1, "y": 0.2, "w": 0.7, "h": 0.05}},
                {"text": "合计 ¥1697.50", "confidence": 0.97, "bbox": {"x": 0.1, "y": 0.3, "w": 0.4, "h": 0.05}},
                {"text": "检疫合格率 100% 零添加防腐剂", "confidence": 0.96, "bbox": {"x": 0.1, "y": 0.4, "w": 0.7, "h": 0.05}},
            ],
            "full_text": "日期：2026-03-18\n鲜切牛吊龙 48.5元/斤 数量 35斤\n合计 ¥1697.50\n检疫合格率 100% 零添加防腐剂",
        }
        with mock.patch.object(VB, "run_ocr", return_value=mock_ocr_payload) as m_ocr:
            res = RI.extract_proof_asset_content(img_inv)
            m_ocr.assert_called_once()

        self.assertEqual(res["ocr_status"], "ok")
        self.assertEqual(res["extraction_source"], "vision_ocr:apple_vision")
        self.assertIn("鲜切牛吊龙", res["extracted_text"])
        self.assertIn("2026-03-18", res["extracted_dates"])
        for expected_num in ("48.5元/斤", "35斤", "¥1697.50", "100%"):
            self.assertIn(expected_num, res["extracted_numbers"])
        self.assertTrue(any("零添加防腐剂" in f for f in res["extracted_facts"]))

        # 2) 同目录预提取 JSON 缓存命中时不重复调 OCR
        img_cached = proof_dir / "receipt_02.png"
        img_cached.write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
        write_json(proof_dir / "receipt_02.ocr.json", {
            "full_text": "2026年3月19日 原厂刹车片 单价 260元 质保 2年",
        })
        with mock.patch.object(VB, "run_ocr") as m_ocr_skip:
            res_cached = RI.extract_proof_asset_content(img_cached)
            m_ocr_skip.assert_not_called()
        self.assertEqual(res_cached["extraction_source"], "preextracted_cache")
        self.assertEqual(res_cached["ocr_status"], "cached")
        self.assertIn("260元", res_cached["extracted_numbers"])
        self.assertIn("2年", res_cached["extracted_numbers"])
        self.assertIn("2026年3月19日", res_cached["extracted_dates"])

        # 3) OCR 不可用但显式配置 SVS_VLM_ENDPOINT 时走外部 VLM 抄录，且诚实保留 ocr_status="unavailable"
        img_vlm = proof_dir / "lab_03.webp"
        img_vlm.write_bytes(b"RIFFfake-webp")
        fake_vlm_resp = json.dumps({
            "choices": [{
                "message": {"content": "检测日期 2026-03-20\n甲醛释放量 0.018mg 未检出超标 合格率 99.6%"}
            }]
        }).encode("utf-8")

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        unavail = {"ok": False, "status": "unavailable", "backend": "unavailable", "texts": [], "full_text": ""}
        with mock.patch.object(VB, "run_ocr", return_value=unavail), \
             mock.patch.dict(os.environ, {"SVS_VLM_ENDPOINT": "http://127.0.0.1:11434/v1"}, clear=False), \
             mock.patch("urllib.request.urlopen", return_value=_FakeResp(fake_vlm_resp)):
            res_vlm = RI.extract_proof_asset_content(img_vlm)

        self.assertEqual(res_vlm["extraction_source"], "vlm_endpoint")
        self.assertEqual(res_vlm["ocr_status"], "unavailable")
        self.assertEqual(res_vlm["vlm_status"], "ok")
        self.assertIn("99.6%", res_vlm["extracted_numbers"])
        self.assertIn("2026-03-20", res_vlm["extracted_dates"])

    def test_extract_proof_ocr_unavailable_never_fabricates_from_filename(self) -> None:
        proof_dir = self.root / "proofs_unavail"
        proof_dir.mkdir()
        # 故意在文件名塞入数字和关键词，OCR 不可用时绝不可把文件名当图内提取内容
        img_p = proof_dir / "进货发票_48元一斤_100合格_2026-03-18.jpg"
        img_p.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

        unavail = {"ok": False, "status": "unavailable", "backend": "unavailable", "texts": [], "full_text": "", "diagnostic": "no ocr"}
        env_clean = {k: v for k, v in os.environ.items() if not k.startswith("SVS_VLM_")}
        with mock.patch.dict(os.environ, env_clean, clear=True), \
             mock.patch.object(VB, "run_ocr", return_value=unavail):
            res = RI.extract_proof_asset_content(img_p)

        self.assertEqual(res["ocr_status"], "unavailable")
        self.assertEqual(res["extraction_source"], "unavailable")
        self.assertEqual(res["extracted_text"], "")
        self.assertEqual(res["extracted_numbers"], [])
        self.assertEqual(res["extracted_dates"], [])
        self.assertEqual(res["extracted_facts"], [])

    def test_extract_proof_text_files_and_size_bound(self) -> None:
        proof_dir = self.root / "text_proofs"
        proof_dir.mkdir()

        # .json 凭证
        p_json = proof_dir / "检疫报告.json"
        write_json(p_json, {
            "report_date": "2026-03-15",
            "product": "当日现切鲜羊排",
            "batch_pass_rate": "100%",
            "unit_cost": "46元/斤",
            "conclusion": "菌落总数未检出异常，检疫合格",
        })
        r_json = RI.extract_proof_asset_content(p_json)
        self.assertEqual(r_json["extraction_source"], "text_read:json")
        self.assertEqual(r_json["ocr_status"], "not_applicable")
        self.assertIn("46元/斤", r_json["extracted_numbers"])
        self.assertIn("100%", r_json["extracted_numbers"])
        self.assertIn("2026-03-15", r_json["extracted_dates"])
        self.assertTrue(any("检疫合格" in f for f in r_json["extracted_facts"]))

        # .csv 凭证
        p_csv = proof_dir / "成本账单.csv"
        p_csv.write_text("品名,单价,重量,日期\n鲜牛吊龙,48.5元/斤,35斤,2026-03-18\n", encoding="utf-8")
        r_csv = RI.extract_proof_asset_content(p_csv)
        self.assertEqual(r_csv["extraction_source"], "text_read:csv")
        self.assertIn("48.5元/斤", r_csv["extracted_numbers"])
        self.assertIn("35斤", r_csv["extracted_numbers"])

        # .md 凭证
        p_md = proof_dir / "售后承诺.md"
        p_md.write_text("# 售后兜底\n- 7天无理由包退，质保2年免费换新\n- 实测返修率仅 1.2%\n", encoding="utf-8")
        r_md = RI.extract_proof_asset_content(p_md)
        self.assertEqual(r_md["extraction_source"], "text_read:md")
        self.assertIn("7天", r_md["extracted_numbers"])
        self.assertIn("2年", r_md["extracted_numbers"])
        self.assertIn("1.2%", r_md["extracted_numbers"])

        # 超长 .txt 凭证按 max_text_bytes 安全截断读取，不崩且不读取截断区之外内容
        p_txt = proof_dir / "长记录.txt"
        head_line = "实测单价 39元/份 合格率 98%\n"
        tail_marker = "尾部隐藏数字 9999元\n"
        p_txt.write_text(head_line + ("填充说明行\n" * 600) + tail_marker, encoding="utf-8")
        r_txt = RI.extract_proof_asset_content(p_txt, max_text_bytes=1024)
        self.assertEqual(r_txt["extraction_source"], "text_read:txt")
        self.assertIn("39元/份", r_txt["extracted_numbers"])
        self.assertNotIn("9999元", r_txt["extracted_text"])

    def test_objection_graph_content_matching_and_honest_unbacked_marking(self) -> None:
        cmts = self.root / "comments.txt"
        cmts.write_text(
            "\n".join([
                "客户A：你们家牛肉是不是冷冻拼接肉？有没有检疫证明？",
                "客户B：鲜切牛肉多少钱一斤？会不会有隐形收费？",
                "客户C：周末开车过去停车方便吗？",
                "客服：欢迎到店咨询",
            ]),
            encoding="utf-8",
        )
        proof_dir = self.root / "proofs_graph"
        proof_dir.mkdir()

        # 文件名无语义的图，通过 OCR 真实提取出牛肉价格与检疫信息
        img_real = proof_dir / "IMG_9988.jpg"
        img_real.write_bytes(b"\xff\xd8\xff\xe0real-invoice")
        # 文件名带「停车」与「价格」，但 OCR 不可用 —— 严禁凭文件名虚假配对！
        img_unavail = proof_dir / "停车路线与价格表.jpg"
        img_unavail.write_bytes(b"\xff\xd8\xff\xe0unreadable")
        # 目录缓存文件不应被重复当作独立 proof_asset 索引
        write_json(proof_dir / "proof_ocr_cache.json", {"unrelated.jpg": "忽略"})

        def _fake_ocr(p: Path):
            if Path(p).name == "IMG_9988.jpg":
                return {
                    "ok": True,
                    "status": "ok",
                    "backend": "apple_vision",
                    "full_text": "日期：2026-03-18\n鲜切牛吊龙 48.5元/斤 数量 35斤\n当天屠宰 零添加防腐剂 检疫合格率 100%",
                    "texts": [],
                }
            return {
                "ok": False,
                "status": "unavailable",
                "backend": "unavailable",
                "full_text": "",
                "texts": [],
            }

        env_clean = {k: v for k, v in os.environ.items() if not k.startswith("SVS_VLM_")}
        with mock.patch.dict(os.environ, env_clean, clear=True), \
             mock.patch.object(VB, "run_ocr", side_effect=_fake_ocr):
            intel = RI.extract_raw_intel([cmts], proof_dir=proof_dir, track="store", verified_customer_export=True)

        # 1) 旧字段 100% 兼容 + 新字段完整
        self.assertTrue(intel["verified_by_real_users"])
        self.assertEqual(len(intel["proof_assets"]), 2)
        by_name = {a["filename"]: a for a in intel["proof_assets"]}
        real_asset = by_name["IMG_9988.jpg"]
        unavail_asset = by_name["停车路线与价格表.jpg"]
        for legacy_key in ("id", "sha256", "locator", "filename", "path", "ext", "proof_type"):
            self.assertIn(legacy_key, real_asset)
        for new_key in ("extracted_text", "extracted_numbers", "extracted_facts", "extraction_source", "ocr_status"):
            self.assertIn(new_key, real_asset)
        self.assertEqual(real_asset["ocr_status"], "ok")
        self.assertEqual(unavail_asset["ocr_status"], "unavailable")
        self.assertEqual(unavail_asset["extracted_facts"], [])

        # 2) verifiable_facts_ledger 仅入账真实提取出内容的凭证
        ledger = intel["verifiable_facts_ledger"]
        self.assertGreaterEqual(len(ledger), 2)
        self.assertTrue(all(item["proof_id"] == real_asset["id"] for item in ledger))

        # 3) objection_graph 结构完整、基于提取内容配对、无内容物证绝不虚报 evidence_backed
        graph = intel["objection_graph"]
        self.assertEqual(len(graph), 3)
        required_obj_keys = (
            "id",
            "customer_quote",
            "underlying_fear",
            "matched_proof_ids",
            "concrete_evidence",
            "shootable_scene_hint",
            "evidence_backed",
            "priority_score",
        )
        for node in graph:
            for k in required_obj_keys:
                self.assertIn(k, node, f"objection_graph 缺少字段 {k}")

        beef_node = next(n for n in graph if "冷冻拼接" in n["customer_quote"])
        price_node = next(n for n in graph if "多少钱" in n["customer_quote"])
        park_node = next(n for n in graph if "停车" in n["customer_quote"])

        self.assertTrue(beef_node["evidence_backed"])
        self.assertIn(real_asset["id"], beef_node["matched_proof_ids"])
        self.assertNotIn(unavail_asset["id"], beef_node["matched_proof_ids"])
        self.assertTrue(any("100%" in ev or "48.5" in ev or "零添加" in ev for ev in beef_node["concrete_evidence"]))

        self.assertTrue(price_node["evidence_backed"])
        self.assertIn(real_asset["id"], price_node["matched_proof_ids"])
        self.assertNotIn(unavail_asset["id"], price_node["matched_proof_ids"])

        # 停车问题没有任何提取内容匹配，即使文件名含「停车」也必须诚实标 evidence_backed=False
        self.assertFalse(park_node["evidence_backed"])
        self.assertEqual(park_node["matched_proof_ids"], [])
        self.assertEqual(park_node["concrete_evidence"], [])
        self.assertIn("缺对应实证", park_node["shootable_scene_hint"])

    def test_audit_opening_promise_hollow_unfulfilled_fallacy_and_grounded(self) -> None:
        # 1) 空洞营销号开场白 + 未兑现 + 归因谬误
        hollow_script = (
            "90%的人都不知道挑牛肉的秘密，看完就明白！\n"
            "平时买东西一定要多留心眼。\n"
            "觉得有帮助记得点赞收藏关注我。"
        )
        r_hollow = RI.audit_opening_promise(hollow_script)
        self.assertFalse(r_hollow["passed"])
        self.assertTrue(r_hollow["has_hollow_marketing_opening"])
        self.assertFalse(r_hollow["promise_fulfilled"])
        self.assertFalse(r_hollow["has_verifiable_fact"])
        self.assertTrue(r_hollow["has_attribution_fallacy"])
        self.assertEqual(find_jargon_hits(r_hollow["plain_cn_summary"]), [])

        # 2) 开头有具体承诺（3个细节+进货单算账），但正文没兑现
        unfulfilled_script = [
            {"text": "3个挑牛肉避坑细节，今天把48.5元进货单拆开算账。"},
            {"text": "其实大家平时买东西都很看重品质。"},
            {"text": "想要完整清单的评论区扣1，下期再详细讲。"},
        ]
        r_gap = RI.audit_opening_promise(unfulfilled_script)
        self.assertFalse(r_gap["passed"])
        self.assertTrue(r_gap["opening_has_concrete_anchor"])
        self.assertFalse(r_gap["has_hollow_marketing_opening"])
        self.assertFalse(r_gap["promise_fulfilled"])
        codes_gap = {i["code"] for i in r_gap["issues"]}
        self.assertIn("unfulfilled_opening_promise", codes_gap)

        # 3) 因果归因谬误识别
        fallacy_script = [
            {"text": "今天把3款咖啡豆成本拆开对比。"},
            {"text": "只要换了这个滤纸，你的生意就一定能爆单翻倍。"},
            {"text": "这是28元一斤的豆子实拍细节。"},
        ]
        r_fal = RI.audit_opening_promise(fallacy_script)
        self.assertFalse(r_fal["passed"])
        self.assertTrue(r_fal["has_attribution_fallacy"])
        self.assertTrue(len(r_fal["fallacy_hits"]) >= 1)

        # 4) 扎实开头 + 正文逐句兑现 + 命中一手事实台账
        raw_intel = {
            "pain_keywords": ["冻肉", "价格"],
            "verifiable_facts_ledger": [
                {
                    "id": "vfact_001",
                    "fact": "鲜切牛吊龙 48.5元/斤 数量 35斤",
                    "numbers": ["48.5元/斤", "35斤"],
                    "dates": [],
                    "proof_id": "proof:abc",
                    "proof_filename": "进货单.jpg",
                    "verified": True,
                },
                {
                    "id": "vfact_002",
                    "fact": "日期：2026-03-18 检疫合格率 100%",
                    "numbers": ["100%"],
                    "dates": ["2026-03-18"],
                    "proof_id": "proof:abc",
                    "proof_filename": "进货单.jpg",
                    "verified": True,
                },
            ],
        }
        grounded_script = [
            {"text": "都说鲜牛肉贵，今天把48.5元/斤的进货单摆桌上算细账。", "start_sec": 0.0, "end_sec": 3.0},
            {"text": "你看这张2026-03-18的单据，当天鲜切35斤，检疫合格率100%。", "start_sec": 3.1, "end_sec": 7.0},
            {"text": "按一盘半斤算光生肉成本就24块，所以低价拼接冻肉根本做不出来。", "start_sec": 7.1, "end_sec": 11.5},
            {"text": "想看当天单据原件进门直接找吧台核对就行。", "start_sec": 11.6, "end_sec": 15.0},
        ]
        r_ok = RI.audit_opening_promise(grounded_script, raw_intel=raw_intel)
        self.assertTrue(r_ok["passed"], r_ok)
        self.assertGreaterEqual(r_ok["score"], 90)
        self.assertTrue(r_ok["opening_has_concrete_anchor"])
        self.assertFalse(r_ok["has_hollow_marketing_opening"])
        self.assertTrue(r_ok["promise_fulfilled"])
        self.assertIn(2, r_ok["payoff_sentence_indices"])
        self.assertTrue(r_ok["has_verifiable_fact"])
        self.assertGreaterEqual(len(r_ok["matched_ledger_facts"]), 1)
        self.assertFalse(r_ok["has_attribution_fallacy"])
        validate_plain_cn(r_ok["plain_cn_summary"], "opening_audit.plain_cn_summary")

    def test_recommend_length_stop_loss_dry_vs_rich(self) -> None:
        # 1) 干瘪素材 + 无物证 + 45 秒注水口播 -> 必须触发紧凑止损
        thin_inventory = {
            "clips": [
                {"filename": "a1.mp4", "suggested_role": "a_roll_candidate", "duration_sec": 8.0, "usable": True},
                {"filename": "b1.mp4", "suggested_role": "b_roll_candidate", "duration_sec": 6.0, "usable": True},
                {"filename": "bad1.mp4", "suggested_role": "b_roll_candidate", "duration_sec": 20.0, "usable": False, "video_grade": "ng"},
                {"filename": "bad2.mp4", "suggested_role": "b_roll_candidate", "duration_sec": 18.0, "video_grade": "ng"},
            ]
        }
        empty_intel = {"proof_assets": [], "verifiable_facts_ledger": []}
        watery_script = [
            {"text": "大家好今天聊聊品质这件事", "dur": 4.2},
            {"text": "其实做好品质真的很重要", "dur": 4.0},
            {"text": "很多朋友都很在意体验感", "dur": 4.1},
            {"text": "所以我们一直用心在做产品", "dur": 4.2},
            {"text": "用心做好每一个细节非常关键", "dur": 4.3},
            {"text": "只要用心大家就能感受到诚意", "dur": 4.2},
            {"text": "真诚对待每一位朋友一直是原则", "dur": 4.4},
            {"text": "好口碑都是慢慢积累起来的", "dur": 4.0},
            {"text": "希望大家以后多多支持我们", "dur": 4.0},
            {"text": "喜欢的话记得点个赞收藏一下", "dur": 3.8},
            {"text": "评论区留言聊聊你的看法吧", "dur": 3.8},
        ]
        res_dry = RI.recommend_length_stop_loss(
            inventory=thin_inventory,
            raw_intel=empty_intel,
            script_sentences=watery_script,
        )
        self.assertTrue(res_dry["triggered"])
        self.assertGreaterEqual(res_dry["current_est_sec"], 40.0)
        self.assertLessEqual(res_dry["recommended_max_sec"], 25)
        self.assertGreaterEqual(res_dry["recommended_max_sec"], 12)
        self.assertGreaterEqual(len(res_dry["reasons"]), 3)
        self.assertIn("别硬凑长视频", res_dry["plain_cn_advice"])
        validate_plain_cn(res_dry["plain_cn_advice"], "stop_loss.plain_cn_advice")
        for r in res_dry["reasons"]:
            validate_plain_cn(r, "stop_loss.reason")

        # 2) 充实镜头 + 真实物证 + 高密度扎实口播 -> 绝不误触发止损
        rich_inventory = {
            "clips": [
                {"filename": f"a{i}.mp4", "suggested_role": "a_roll_candidate", "duration_sec": 12.0, "usable": True}
                for i in range(2)
            ] + [
                {"filename": f"b{i}.mp4", "suggested_role": "b_roll_candidate", "duration_sec": 8.5, "usable": True}
                for i in range(6)
            ]
        }
        rich_intel = {
            "proof_assets": [
                {
                    "id": "proof:1",
                    "filename": "进货单.jpg",
                    "extracted_text": "鲜切牛吊龙 48.5元/斤 35斤",
                    "extracted_numbers": ["48.5元/斤", "35斤"],
                    "extracted_facts": ["鲜切牛吊龙 48.5元/斤 35斤"],
                }
            ],
            "verifiable_facts_ledger": [
                {"id": "vfact_001", "fact": "鲜切牛吊龙 48.5元/斤 35斤", "numbers": ["48.5元/斤"], "verified": True}
            ],
        }
        tight_script = [
            {"text": "早上6点刚到的鲜牛吊龙，进价48.5元一斤。", "dur": 4.2},
            {"text": "这批一共35斤，检疫合格率100%贴在墙上。", "dur": 4.5},
            {"text": "你看切面纹理，现切肉立在盘子上不会倒。", "dur": 4.2},
            {"text": "对比冷冻拼接肉，下锅8秒就能吃出差别。", "dur": 4.3},
            {"text": "按一盘半斤算光生肉成本就24块多。", "dur": 4.0},
            {"text": "明码标价68元一盘，分量当面过秤。", "dur": 4.0},
            {"text": "来之前想看当天单据直接找吧台核对。", "dur": 4.0},
        ]
        res_rich = RI.recommend_length_stop_loss(
            inventory=rich_inventory,
            raw_intel=rich_intel,
            script_sentences=tight_script,
        )
        self.assertFalse(res_rich["triggered"], res_rich)
        self.assertEqual(res_rich["reasons"], [])
        validate_plain_cn(res_rich["plain_cn_advice"], "stop_loss.rich.plain_cn_advice")

    def test_confirm_plan_integration_plain_cn_and_w0_gate_zero_regression(self) -> None:
        # 1) workflow_guard.write_confirm_plan_doc 展示两新小节且 100% 过 validate_plain_cn
        pdir = self.root / "wg_confirm"
        pdir.mkdir()
        write_json(pdir / "00_raw_intel.json", {
            "step": "00_raw_intel",
            "track": "store",
            "verified_by_real_users": True,
            "utterance_count": 2,
            "pain_keywords": ["冻肉", "价格"],
            "customer_questions": ["你们家牛肉是不是冷冻拼接肉？"],
            "proof_assets": [
                {
                    "id": "proof:aaa111",
                    "filename": "进货单.jpg",
                    "extracted_text": "鲜切牛吊龙 48.5元/斤 检疫合格率100%",
                    "extracted_numbers": ["48.5元/斤", "100%"],
                    "extracted_facts": ["鲜切牛吊龙 48.5元/斤 检疫合格率100%"],
                    "extraction_source": "vision_ocr:apple_vision",
                    "ocr_status": "ok",
                },
                {
                    "id": "proof:bbb222",
                    "filename": "模糊价目.jpg",
                    "extracted_text": "",
                    "extracted_numbers": [],
                    "extracted_facts": [],
                    "extraction_source": "unavailable",
                    "ocr_status": "unavailable",
                },
            ],
            "verifiable_facts_ledger": [
                {
                    "id": "vfact_001",
                    "fact": "鲜切牛吊龙 48.5元/斤 检疫合格率100%",
                    "numbers": ["48.5元/斤", "100%"],
                    "dates": [],
                    "proof_id": "proof:aaa111",
                    "proof_filename": "进货单.jpg",
                    "verified": True,
                }
            ],
            "objection_graph": [
                {
                    "id": "obj_001",
                    "customer_quote": "你们家牛肉是不是冷冻拼接肉？",
                    "underlying_fear": "担心买到不新鲜或拼接肉",
                    "matched_proof_ids": ["proof:aaa111"],
                    "concrete_evidence": ["鲜切牛吊龙 48.5元/斤 检疫合格率100%"],
                    "shootable_scene_hint": "操作台近景特写展示当天进货单和现切牛肉",
                    "evidence_backed": True,
                    "priority_score": 20.0,
                }
            ],
        })
        write_json(pdir / "00_inventory.json", {
            "clips": [
                {"filename": "a1.mp4", "role": "a_roll", "duration_sec": 7.0, "usable": True},
                {"filename": "b1.mp4", "role": "b_roll", "duration_sec": 6.0, "usable": True},
            ]
        })
        write_json(pdir / "02c_script_final.json", {
            "total_dur": 40.0,
            "lines": [
                {"text": "90%的人都不知道挑牛肉的秘密，看完就明白。", "dur": 5.0},
                {"text": "其实大家平时买东西都很看重品质。", "dur": 5.0},
                {"text": "我们一直用心对待每一位朋友。", "dur": 5.0},
                {"text": "好口碑都是慢慢攒起来的。", "dur": 5.0},
                {"text": "细节决定成败这话很有道理。", "dur": 5.0},
                {"text": "希望大家以后多多支持我们。", "dur": 5.0},
                {"text": "喜欢就点个赞收藏一下吧。", "dur": 5.0},
                {"text": "评论区聊聊你的想法。", "dur": 5.0},
            ],
        })

        conf_p = WG.write_confirm_plan_doc(pdir, style_id="style_01")
        conf_txt = conf_p.read_text(encoding="utf-8")
        self.assertIn("一手实证与开头兑现自检", conf_txt)
        self.assertIn("节奏与时长止损建议", conf_txt)
        self.assertIn("48.5元/斤", conf_txt)
        self.assertIn("你们家牛肉是不是冷冻拼接肉", conf_txt)
        self.assertIn("别硬凑长视频", conf_txt)
        self.assertIn("未能自动读出图内文字", conf_txt)
        self.assertEqual(find_jargon_hits(conf_txt), [], f"confirm_plan 命中黑话: {find_jargon_hits(conf_txt)}")
        validate_plain_cn(conf_txt, "workflow_guard 00_confirm_plan.md")

        # 2) plan_account_calendar.run_entry_new_planning（store & creator 双轨验证）
        store_dir = self.root / "entry1_store"
        store_intel_p = self.root / "store_intel.json"
        write_json(store_intel_p, json.loads((pdir / "00_raw_intel.json").read_text(encoding="utf-8")))
        res_store = run_entry_new_planning(
            store_dir,
            track="store",
            industry="catering",
            stage=1,
            offer="当天现切鲜牛肉",
            raw_intel_path=store_intel_p,
        )
        store_conf = Path(res_store["confirm_plan_md"]).read_text(encoding="utf-8")
        self.assertIn("一手实证与开头兑现自检", store_conf)
        self.assertIn("节奏与时长止损建议", store_conf)
        self.assertIn("48.5元/斤", store_conf)
        self.assertEqual(find_jargon_hits(store_conf), [])

        creator_dir = self.root / "entry1_creator"
        creator_intel_p = self.root / "creator_intel.json"
        write_json(creator_intel_p, {
            "step": "00_raw_intel",
            "track": "creator",
            "verified_by_real_users": True,
            "utterance_count": 1,
            "pain_keywords": ["实测", "平替"],
            "customer_questions": ["这款平替工具实测省电多少？"],
            "proof_assets": [
                {
                    "id": "proof:ccc333",
                    "filename": "实测记录.txt",
                    "extracted_text": "实测省电 32% 单价 59元",
                    "extracted_numbers": ["32%", "59元"],
                    "extracted_facts": ["实测省电 32% 单价 59元"],
                    "extraction_source": "text_read:txt",
                    "ocr_status": "not_applicable",
                }
            ],
            "verifiable_facts_ledger": [
                {
                    "id": "vfact_001",
                    "fact": "实测省电 32% 单价 59元",
                    "numbers": ["32%", "59元"],
                    "dates": [],
                    "proof_id": "proof:ccc333",
                    "proof_filename": "实测记录.txt",
                    "verified": True,
                }
            ],
            "objection_graph": [
                {
                    "id": "obj_001",
                    "customer_quote": "这款平替工具实测省电多少？",
                    "underlying_fear": "担心实际效果跟说的不一样",
                    "matched_proof_ids": ["proof:ccc333"],
                    "concrete_evidence": ["实测省电 32% 单价 59元"],
                    "shootable_scene_hint": "桌面实拍完整操作步骤与计时对比",
                    "evidence_backed": True,
                    "priority_score": 18.0,
                }
            ],
        })
        res_creator = run_entry_new_planning(
            creator_dir,
            track="creator",
            industry="general",
            stage=1,
            raw_intel_path=creator_intel_p,
        )
        creator_conf = Path(res_creator["confirm_plan_md"]).read_text(encoding="utf-8")
        self.assertIn("一手实证与开头兑现自检", creator_conf)
        self.assertIn("节奏与时长止损建议", creator_conf)
        self.assertIn("32%", creator_conf)
        self.assertEqual(find_jargon_hits(creator_conf), [])
        for forbidden in ("门店", "同城街坊", "到店核销", "开档验货", "门头", "老店", "探店", "街坊"):
            self.assertNotIn(forbidden, creator_conf, f"creator 确认单混入门店词 {forbidden}")

        # 3) Wave 0 多模态审片硬门禁（record_multimodal_audit / validate_multimodal_audit / approve_final）零破坏
        gate_dir = self.root / "w0_gate_check"
        gate_dir.mkdir()
        final_mp4 = gate_dir / "output_final.mp4"
        final_mp4.write_bytes(b"fake-final-mp4-content-w2")
        (gate_dir / WG.MULTIMODAL_AUDIT_PREVIEW_FILENAME).write_bytes(b"fake-preview-mp4")
        write_json(gate_dir / "04_edl.json", {"clip_count": 1, "total_duration_sec": 12.0})
        digest = WG.compute_plan_digest(gate_dir)
        mp4_sha = sha256_file(final_mp4)
        write_json(gate_dir / "10_qa_report.json", {
            "all_passed": True,
            "plan_sha256": digest,
            "output_final_sha256": mp4_sha,
            "required_manual_checks": [],
            "required_package_hashes": {},
            "deliverables": {"mp4": {"status": "PENDING_REVIEW"}},
        })
        # 缺 10_multimodal_audit.json 时必须拦截
        with self.assertRaises(RuntimeError):
            WG.approve_final(gate_dir, note="未审片尝试签字")
        # 落盘 5 条全绿审片回执后放行
        audit_doc = WG.record_multimodal_audit(
            gate_dir,
            auditor="test-auditor",
            redlines=_all_green_redlines(),
        )
        self.assertTrue(audit_doc["all_passed"])
        self.assertTrue(WG.validate_multimodal_audit(gate_dir)["passed"])
        approved = WG.approve_final(gate_dir, note="五条红线全绿已核对")
        self.assertTrue(approved["human_approved"])
        self.assertTrue(approved["multimodal_audit_passed"])


        # 4) find_jargon_hits / validate_plain_cn 精确词界正负向回归（含落盘后的完整 00_raw_intel.json）
        for bad in (
            "用style_01拍美甲",
            "针对A3人群",
            "针对5A人群",
            "用Aroll拍",
            "用A-roll和B-roll",
            "加一点LUFS试试",
            "用OCR识别",
            "加LUT调色",
            "加个J-cut和Micro-Hook",
            "用漏斗流钩子和人设拉新",
        ):
            self.assertTrue(find_jargon_hits(bad), f"黑话应被拦截: {bad}")
        for clean in (
            "ocr_status",
            "vision_ocr:apple_vision",
            "solution",
            "resolution",
            "gluten",
            "bluetooth",
            "democracy",
            "mediocre",
            "lifestyle01",
            "scroll",
            "payroll",
            "A6",
            "9f5a1bc2e4d0a3f1",
            "use overlays cleanly",
            "studio",
        ):
            self.assertEqual(find_jargon_hits(clean), [], f"正常词或 JSON 键名误报: {clean}")

        # 真实落盘的 00_raw_intel.json（含 ocr_status / vision_ocr / sha256）全文件扫黑话也应零误报
        for raw_intel_file in (pdir / "00_raw_intel.json", creator_dir / "00_raw_intel.json"):
            self.assertEqual(
                find_jargon_hits(raw_intel_file.read_text(encoding="utf-8")),
                [],
                f"{raw_intel_file.name} 触发黑话误报",
            )
        # 含正常英文词（solution/bluetooth/gluten）的实证写入确认单不得触发 validate_plain_cn 误报
        en_pdir = self.root / "en_clean_confirm"
        en_pdir.mkdir()
        write_json(en_pdir / "00_raw_intel.json", {
            "step": "00_raw_intel",
            "track": "creator",
            "verified_by_real_users": True,
            "utterance_count": 1,
            "customer_questions": ["这款蓝牙耳机连接稳定吗？"],
            "proof_assets": [{
                "id": "proof:en01",
                "filename": "spec.txt",
                "extracted_text": "bluetooth 5.3 solution 续航 36小时 gluten free",
                "extracted_numbers": ["36小时"],
                "extracted_facts": ["bluetooth 5.3 solution 续航 36小时"],
                "extraction_source": "vision_ocr:apple_vision",
                "ocr_status": "ok",
            }],
            "verifiable_facts_ledger": [{
                "id": "vfact_001",
                "fact": "bluetooth 5.3 solution 续航 36小时",
                "numbers": ["36小时"],
                "dates": [],
                "proof_id": "proof:en01",
                "proof_filename": "spec.txt",
                "verified": True,
            }],
        })
        en_conf = WG.write_confirm_plan_doc(en_pdir, style_id="style_11").read_text(encoding="utf-8")
        self.assertIn("36小时", en_conf)
        validate_plain_cn(en_conf, "含正常英文词的 00_confirm_plan.md")


if __name__ == "__main__":
    unittest.main()
