#!/usr/bin/env python3
"""确定性改片最小重算路由器（edit_intent_router.py）测试。"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import common  # noqa: E402
import edit_intent_router as ER  # noqa: E402

JARGON_RE = re.compile(
    r"水桶流|漏斗流|痛点|人设|A-roll|B-roll|LUFS|LUT|OCR|Micro-Hook|EDL|FCPXML|WCAG|ASR|VAD|口述稿|提词器|风格谱|流派模板",
    re.IGNORECASE,
)


class EditIntentRouterTests(unittest.TestCase):
    def test_20_plus_routes_and_user_fields_plain_cn(self) -> None:
        self.assertGreaterEqual(len(ER.EDIT_ROUTES), 20)
        seen_ids = set()
        for r in ER.EDIT_ROUTES:
            self.assertNotIn(r.route_id, seen_ids)
            seen_ids.add(r.route_id)
            self.assertTrue(r.minimal_action_cmd.strip())
            self.assertGreaterEqual(len(r.recompute_steps), 1)
            for user_txt in (r.scenario_cn, r.locked_stages_cn, r.user_reply_hint_cn):
                self.assertIsNone(JARGON_RE.search(user_txt), f"{r.route_id} 命中内部黑话: {user_txt}")
                self.assertIsNone(common.DELIVERABLE_META_RE.search(user_txt), f"{r.route_id} 命中交付禁词: {user_txt}")

    def test_high_frequency_utterances_route_accurately(self) -> None:
        cases = {
            "把第三句删掉重改个说法": "patch_lines",
            "故事板第3格换成门头特写": "swap_storyboard_cell",
            "第12秒晃的画面换掉": "swap_shot_at_second",
            "画面顺序挺好，换套样式": "restylize_keep_shots",
            "不要花字全去掉": "remove_all_flower_text",
            "花字有点多吵眼睛": "reduce_flower_text",
            "嫌字太小看不清想换颜色": "adjust_subtitle_size_or_color",
            "切太快了稳一点慢一点": "slow_down_pacing",
            "前半段拖沓紧凑一点": "speed_up_pacing",
            "背景音乐太吵盖过说话了": "adjust_or_swap_bgm",
            "前 3 秒不够炸多出几个开头": "hook_variants_race",
            "整条太长了压到40秒": "shorten_duration",
            "换封面这张表情不好": "update_cover_frame_or_text",
            "少拍脸多放产品特写": "boost_product_broll",
            "导出能改字的剪映草稿": "export_editable_draft",
            "不想露脸全换成实物": "switch_faceless_visual",
            "我就一个科普想法做知识动画": "knowledge_animation_mode",
            "换个宣纸或蓝图物理材质画风": "switch_physical_material_style",
            "信息卡片换个材质或关掉卡片": "toggle_overlay_card_renderer",
            "翻纸声和物理配乐再轻点多留半拍": "adjust_physical_audio_and_breath",
        }
        for utterance, expected_id in cases.items():
            got = ER.route_edit_intent(utterance)
            self.assertEqual(got.route_id, expected_id, f"输入 {utterance!r} 路由错为 {got.route_id}")


if __name__ == "__main__":
    unittest.main()
