#!/usr/bin/env python3
"""Wave C C1 图解补镜重做与 style_21 描边参数回归单测。"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import common as C  # noqa: E402
import generate_code_broll as GCB  # noqa: E402
import step4_build_edl as S4  # noqa: E402


class WaveC1ExplainerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_wave_c1_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_build_explainer_card_spec_single_short_sentence_and_context(self) -> None:
        # 1) 单句极短触发句：绝不产出 <2 条 item，且标题不得退化成 2~3 字孤词 ("30%" / "第一")
        single_cases = [
            (
                {"sentence_id": "s1", "trigger_cue": "30%", "suggested_mode": "data_chart", "sentence_text": "其实成本占了30%"},
                [{"id": "s1", "text": "其实成本占了30%", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["成本"]}],
                "30%",
            ),
            (
                {"sentence_id": "s1", "trigger_cue": "第一", "suggested_mode": "flow_diagram", "sentence_text": "第一先看选址"},
                [{"id": "s1", "text": "第一先看选址", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["选址"]}],
                "第一",
            ),
            (
                {"sentence_id": "s1", "trigger_cue": "其实", "suggested_mode": "versus", "sentence_text": "很多人做短片其实成本占了30%"},
                [{"id": "s1", "text": "很多人做短片其实成本占了30%", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["成本"]}],
                "其实",
            ),
        ]
        for ew, sents, bad_orphan in single_cases:
            with self.subTest(sentence=ew["sentence_text"]):
                spec = S4._build_explainer_card_spec(ew, sents, {})
                self.assertGreaterEqual(len(spec["items"]), 2, spec)
                self.assertLessEqual(len(spec["items"]), 4, spec)
                self.assertGreaterEqual(len(spec["title"]), 6, spec)
                self.assertLessEqual(len(spec["title"]), 12, spec)
                self.assertNotEqual(spec["title"].strip(), bad_orphan)
                for it in spec["items"]:
                    self.assertTrue(str(it.get("label") or "").strip(), it)

        # 2) 多句上下文（含 CTA 过滤）：提取 ±1 非 CTA 句并忽略 CTA 句
        ctx_sents = [
            {"id": "s0", "text": "很多人先砸钱做装修", "start_sec": 0.0, "end_sec": 2.0, "keywords": ["装修"]},
            {"id": "s1", "text": "其实房租占了35%，人工占了28%", "start_sec": 2.1, "end_sec": 5.0, "keywords": ["房租", "人工"]},
            {"id": "s2", "text": "欢迎点赞收藏评论区见", "start_sec": 5.1, "end_sec": 7.0, "emotion_or_info": "cta"},
        ]
        ew_num = {
            "sentence_id": "s1",
            "trigger_cue": "35%",
            "suggested_mode": "data_chart",
            "sentence_text": ctx_sents[1]["text"],
        }
        spec_num = S4._build_explainer_card_spec(ew_num, ctx_sents, {})
        self.assertGreaterEqual(len(spec_num["items"]), 2)
        self.assertLessEqual(len(spec_num["items"]), 4)
        vals = [it.get("value") for it in spec_num["items"] if isinstance(it.get("value"), (int, float))]
        self.assertEqual(vals, [35, 28], spec_num)
        blob = str(spec_num)
        self.assertNotIn("点赞收藏", blob)

    def test_02_build_broll_html_page_pip_corner_tr_and_four_cards(self) -> None:
        pal_light = GCB.resolve_style_palette("style_12", track="creator")
        items_4 = [
            {"label": "核心指标 35%", "value": 35, "unit": "%", "subtitle": "房租占比过高会挤压现金流"},
            {"label": "人工成本 28%", "value": 28, "unit": "%", "subtitle": "排班结构决定门店人效"},
            {"label": "原料损耗 18%", "value": 18, "unit": "%", "subtitle": "现切备料控制损耗率"},
            {"label": "净利留存 19%", "value": 19, "unit": "%", "subtitle": "稳定复购决定利润空间"},
        ]
        html_tr = GCB._build_broll_html_page(
            "data_chart",
            "单店成本结构真实拆解",
            items_4,
            3.2,
            pal_light,
            font_rel_url=None,
            pip_corner="tr",
        )
        m_tw = re.search(r"\.title-wrap\s*\{[^}]*left:\s*(\d+)px;[^}]*width:\s*(\d+)px;", html_tr)
        self.assertIsNotNone(m_tw)
        self.assertLessEqual(int(m_tw.group(1)) + int(m_tw.group(2)), 680)
        m_hf = re.search(r"\.header-frame\s*\{[^}]*left:\s*(\d+)px;[^}]*top:\s*(\d+)px;[^}]*width:\s*(\d+)px;[^}]*height:\s*(\d+)px;", html_tr)
        self.assertIsNotNone(m_hf)
        self.assertLess(int(m_hf.group(1)) + int(m_hf.group(3)), 690)
        self.assertLess(int(m_hf.group(2)) + int(m_hf.group(4)), 550)
        m_sf = re.search(r"\.stage-frame\s*\{[^}]*top:\s*(\d+)px;", html_tr)
        self.assertIsNotNone(m_sf)
        self.assertGreater(int(m_sf.group(1)), 550)
        m_ca = re.search(r"\.cards-area\s*\{[^}]*top:\s*(\d+)px;[^}]*height:\s*(\d+)px;", html_tr)
        self.assertIsNotNone(m_ca)
        self.assertGreaterEqual(int(m_ca.group(1)), 570)
        self.assertTrue(580 <= int(m_ca.group(2)) <= 620)
        self.assertIn("maxItems = (FRAME_SEQ && FRAME_SEQ.length > 0) ? 3 : 4", html_tr)
        self.assertIn("inset: 0;", html_tr)
        self.assertIn("summary-band", html_tr)

        # 默认 pip_corner=None 保持原有 code-video 布局不变
        html_default = GCB._build_broll_html_page(
            "data_chart",
            "单店成本结构真实拆解",
            items_4,
            3.2,
            pal_light,
            font_rel_url=None,
        )
        m_ca_def = re.search(r"\.cards-area\s*\{[^}]*top:\s*(\d+)px;", html_default)
        self.assertIsNotNone(m_ca_def)
        self.assertEqual(int(m_ca_def.group(1)), 446)

    def test_03_render_light_style_explainer_no_blank_white_screen(self) -> None:
        sents = [
            {"id": "s1", "text": "很多人做短片其实成本占了30%", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["成本"]},
            {"id": "s2", "text": "另外人工和场地又占了45%", "start_sec": 3.1, "end_sec": 6.0, "keywords": ["人工", "场地"]},
        ]
        wins = S4.detect_explainer_broll_windows(sents)
        self.assertTrue(wins)
        spec = S4._build_explainer_card_spec(wins[0], sents, {})
        self.assertGreaterEqual(len(spec["items"]), 2)

        ffmpeg = C.find_bin("ffmpeg")
        self.assertTrue(ffmpeg)
        for sid in ("style_12", "style_05"):
            out_mp4 = self.root / f"exp_{sid}.mp4"
            GCB.render_code_clip(
                out_mp4,
                mode=spec["mode"],
                title=spec["title"],
                items=spec["items"],
                duration_sec=2.8,
                style_id=sid,
                track="creator",
                backend="auto",
                pip_corner="tr",
            )
            self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 4096)

            frame_png = self.root / f"exp_{sid}_frame.png"
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-ss", "2.0", "-i", str(out_mp4), "-frames:v", "1", str(frame_png)],
                check=True,
            )
            arr = np.asarray(Image.open(frame_png).convert("RGB"), dtype=np.int16)
            pal = GCB.resolve_style_palette(sid, track="creator")
            bg_rgb = np.array(GCB.hex_to_rgba(pal["bg_hex"], (246, 245, 240, 255))[:3], dtype=np.int16)
            diff = np.max(np.abs(arr - bg_rgb), axis=2)
            non_bg_ratio = float(np.mean(diff > 15))
            near_white_ratio = float(np.mean(np.all(arr >= 242, axis=2)))
            self.assertGreaterEqual(non_bg_ratio, 0.25, f"{sid} 非背景内容占比过低: {non_bg_ratio:.3f}")
            self.assertLess(near_white_ratio, 0.50, f"{sid} 惨白像素占比过高: {near_white_ratio:.3f}")

        # 验证 Pillow 4 卡 + pip_corner="tr" 回退路径可正常出片
        pillow_mp4 = self.root / "exp_pillow_4cards.mp4"
        GCB.render_broll_clip_pillow(
            pillow_mp4,
            mode="kinetic_text",
            title="四要点结构拆解",
            items=[
                {"label": "要点一", "subtitle": "成本控制"},
                {"label": "要点二", "subtitle": "效率提升"},
                {"label": "要点三", "subtitle": "动线优化"},
                {"label": "要点四", "subtitle": "复购留存"},
            ],
            duration_sec=2.8,
            style_id="style_12",
            track="creator",
            pip_corner="tr",
        )
        self.assertTrue(pillow_mp4.is_file() and pillow_mp4.stat().st_size > 4096)

    def test_04_ensure_code_broll_pool_multi_items_and_style21_outline_px(self) -> None:
        # 1) ensure_code_broll_pool 在 mock render_broll_clip_pillow 下仍走兼容路径且至少产出 2 条结构化要点
        sents = [{"id": "s1", "text": "今天讲核心成本拆解", "keywords": ["成本"]}]
        with mock.patch("step4_build_edl.render_broll_clip_pillow") as m_pil:
            pool = S4.ensure_code_broll_pool(
                self.root / "pool_pipe",
                sents,
                [],
                "creator",
                style_id="style_12",
                total_dur=5.0,
                replenish_sentence=sents[0],
                min_duration_sec=2.5,
            )
            self.assertEqual(len(pool), 1)
            m_pil.assert_called_once()
            items_arg = m_pil.call_args.kwargs["items"]
            self.assertGreaterEqual(len(items_arg), 2, items_arg)

        # 2) style_21 默认 outline_px_layer 已调优为 7（仍 > 0）
        s4_src = (SCRIPTS / "step4_build_edl.py").read_text(encoding="utf-8")
        self.assertIn("outline_px_layer = 7", s4_src)
        self.assertNotIn("outline_px_layer = 12", s4_src)

    def test_05_explainer_card_spec_no_duplicate_subtitle_and_no_fake_versus(self) -> None:
        sents = [
            {"id": "s0", "text": "很多人一上来就猛讲产品参数", "start_sec": 0.0, "end_sec": 2.4, "keywords": ["产品参数"]},
            {"id": "s1", "text": "八成的问题其实都出在开头那三秒", "start_sec": 2.5, "end_sec": 5.2, "keywords": ["开头三秒"]},
            {"id": "s2", "text": "先把钩子抛出来再讲干货细节", "start_sec": 5.3, "end_sec": 8.0, "keywords": ["钩子"]},
        ]
        spec = S4._build_explainer_card_spec(
            {"sentence_id": "s1", "trigger_cue": "其实", "suggested_mode": "versus", "sentence_text": sents[1]["text"]},
            sents,
            {},
        )
        self.assertNotEqual(spec["mode"], "versus")
        subs = [str(it.get("subtitle") or "").strip() for it in spec["items"] if str(it.get("subtitle") or "").strip()]
        self.assertEqual(len(subs), len(set(subs)), f"卡片副标题不得重复: {spec}")
        labels = [str(it.get("label") or "") for it in spec["items"]]
        self.assertNotIn("八成的问题", labels, f"主谓不得腰斩成孤立卡片: {spec}")

        # 真对照句（不是...而是...）仍正确保留 versus 与正误标注且不复用同一副标题
        vs_sents = [
            {"id": "s1", "text": "最贵的不是设备太差，而是开场没有抓手", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["设备", "抓手"]},
        ]
        spec_vs = S4._build_explainer_card_spec(
            {"sentence_id": "s1", "trigger_cue": "不是", "suggested_mode": "versus", "sentence_text": vs_sents[0]["text"]},
            vs_sents,
            {},
        )
        self.assertEqual(spec_vs["mode"], "versus")
        vs_subs = [str(it.get("subtitle") or "").strip() for it in spec_vs["items"] if str(it.get("subtitle") or "").strip()]
        self.assertEqual(len(vs_subs), len(set(vs_subs)), spec_vs)

    def test_06_step4_consecutive_aroll_framing_contrast_toggle(self) -> None:
        pipe_dir = self.root / "aroll_contrast"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        voice_mp4 = pipe_dir / "voice_norm.mp4"
        voice_mp4.write_bytes(b"")
        sents = [
            {"id": f"s{i+1}", "text": f"第{i+1}句单人口播示范讲解", "start_sec": round(i * 2.5, 2), "end_sec": round((i + 1) * 2.5, 2),
             "start_frame": i * 75, "end_frame": (i + 1) * 75, "source_media": str(voice_mp4),
             "source_in_sec": round(i * 2.5, 2), "source_out_sec": round((i + 1) * 2.5, 2), "keywords": ["口播"]}
            for i in range(5)
        ]
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 12.5,
            "locked_duration_frames": 375,
            "sentences": sents,
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"],
                 "time_sec": s["start_sec"], "frame": s["start_frame"]}
                for i, s in enumerate(sents)
            ],
        })
        C.write_json(pipe_dir / "01_manifest.json", {
            "items": [
                {"id": "a1", "role": "a_roll", "normalized_mp4": str(voice_mp4), "duration_sec": 14.0, "video_grade": "usable",
                 "faces": [{"x": 0.36, "y": 0.22, "w": 0.26, "h": 0.24}]}
            ]
        })
        C.write_json(pipe_dir / "03b_director_plan.json", {
            "native_style_mode": True,
            "theme_profile": "store_vibrant",
            "acts": [
                {"act_id": f"act_{i+1}", "start_sec": round(i * 2.5, 2), "end_sec": round((i + 1) * 2.5, 2),
                 "sentence_ids": [f"s{i+1}"],
                 "primitive": "none",
                 "camera_intent": "punch_closeup" if i < 2 else ("slow_pull_115" if i == 2 else ("steady_hold" if i == 3 else "slow_push_115")),
                 "broll_policy": "lock_aroll"}
                for i in range(5)
            ],
        })
        edl = S4.run_step4(pipe_dir, track="creator", style_id="style_11", enable_v6_director=True, enforce_broll_gate=False)
        a_clips = [c for c in edl["clips"] if c.get("track_role") == "a_roll"]
        self.assertGreaterEqual(len(a_clips), 3)

        def _ez(c_obj):
            kb = c_obj.get("ken_burns")
            if isinstance(kb, dict):
                return float(kb.get("zoom_start") or 1.0), float(kb.get("zoom_end") or 1.0)
            pz = float(c_obj.get("punch_in_zoom") or 1.0)
            return pz, pz

        for prev_c, cur_c in zip(a_clips, a_clips[1:]):
            _, p_exit = _ez(prev_c)
            c_entry, _ = _ez(cur_c)
            self.assertGreaterEqual(abs(c_entry - p_exit), 0.12, f"连续 A-roll 切点缺景别反差: {prev_c} -> {cur_c}")

    def test_07_preserve_ordinal_step_prefix_and_t0_visible_non_overlapping_html(self) -> None:
        # 1) 第一步/第二步/第三步 绝不得被剥成 步写稿/步录音/步才是剪辑
        sents = [
            {"id": "s1", "text": "第一步写稿，第二步录音，第三步才是剪辑", "start_sec": 0.0, "end_sec": 4.2, "keywords": ["写稿", "剪辑"]},
        ]
        spec = S4._build_explainer_card_spec(
            {"sentence_id": "s1", "trigger_cue": "第一步", "suggested_mode": "flow_diagram", "sentence_text": sents[0]["text"]},
            sents,
            {},
        )
        labels = [str(it.get("label") or "") for it in spec["items"]]
        self.assertIn("第一步写稿", labels, spec)
        self.assertIn("第二步录音", labels, spec)
        self.assertIn("第三步才是剪辑", labels, spec)
        for bad in ("步写稿", "步录音", "步才是剪辑"):
            self.assertNotIn(bad, labels, spec)

        # 2) generate_code_broll HTML：t=0 卡片直接可见(opacity='1') 且 pip_corner=None 时 title-wrap 与 cards-area(446) 无重叠
        pal = GCB.resolve_style_palette("style_11", track="creator")
        html_src = GCB._build_broll_html_page(
            "kinetic_text",
            "让画面跟着结论走",
            [{"label": "第一步写稿", "subtitle": "先写清核心句"}, {"label": "第二步录音", "subtitle": "再配合画外音"}],
            3.0,
            pal,
            font_rel_url=None,
            pip_corner=None,
        )
        self.assertIn("cn.el.style.opacity = '1';", html_src)
        m_tw = re.search(r"\.title-wrap\s*\{[^}]*top:\s*(\d+)px;", html_src)
        m_ca = re.search(r"\.cards-area\s*\{[^}]*top:\s*(\d+)px;", html_src)
        self.assertIsNotNone(m_tw)
        self.assertIsNotNone(m_ca)
        self.assertEqual(int(m_ca.group(1)), 446)
        self.assertLessEqual(int(m_tw.group(1)), 280)

    def test_08_code_broll_never_zoomed_and_person_behind_crown_clearance(self) -> None:
        # 1) code_broll（C1 动态图解卡）即使原 A-roll 有 punch_in_zoom，转成 code_broll 后也必须归 1.0 且无 vf_extra
        pipe_dir = self.root / "cb_no_zoom"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        voice_mp4 = pipe_dir / "voice_norm.mp4"
        voice_mp4.write_bytes(b"")
        sents = [
            {"id": "s1", "text": "先看正常开场白", "start_sec": 0.0, "end_sec": 2.2, "source_media": str(voice_mp4), "source_in_sec": 0.0, "source_out_sec": 2.2, "keywords": ["开场"]},
            {"id": "s2", "text": "第二步录音其实占了30%", "start_sec": 2.3, "end_sec": 5.0, "source_media": str(voice_mp4), "source_in_sec": 2.3, "source_out_sec": 5.0, "keywords": ["录音"]},
            {"id": "s3", "text": "第三步才是剪辑收尾", "start_sec": 5.1, "end_sec": 7.8, "source_media": str(voice_mp4), "source_in_sec": 5.1, "source_out_sec": 7.8, "keywords": ["剪辑"]},
        ]
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 7.8,
            "locked_duration_frames": 234,
            "sentences": sents,
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"], "time_sec": s["start_sec"], "frame": int(round(s["start_sec"] * 30))}
                for i, s in enumerate(sents)
            ],
        })
        C.write_json(pipe_dir / "01_manifest.json", {
            "items": [{
                "id": "a1", "role": "a_roll", "normalized_mp4": str(voice_mp4), "duration_sec": 9.0, "video_grade": "usable",
                "faces": [{"x": 0.35, "y": 0.16, "w": 0.34, "h": 0.19}],
            }]
        })

        def _fake_render_clip(out_p, *args, **kwargs):
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"0" * 16)
            return out_p

        with mock.patch("step4_build_edl.render_code_clip", side_effect=_fake_render_clip):
            edl = S4.run_step4(pipe_dir, track="creator", style_id="style_11", enforce_broll_gate=False)
        cb_clips = [c for c in edl["clips"] if c.get("track_role") == "code_broll"]
        self.assertTrue(cb_clips, edl["clips"])
        for c in cb_clips:
            self.assertEqual(float(c.get("punch_in_zoom") or 1.0), 1.0, c)
            self.assertEqual(str(c.get("vf_extra") or ""), "", c)
            self.assertIsNone(c.get("ken_burns"), c)

        # 2) person_behind_giant_text_pip 头顶余量不足 (head_top_px < 260) 时切换无遮挡 framed_box_pip (s04_focus_giant_word)
        pipe_pb = self.root / "pb_tight"
        pipe_pb.mkdir(parents=True, exist_ok=True)
        v_pb = pipe_pb / "voice_norm.mp4"
        v_pb.write_bytes(b"")
        sents_pb = [
            {"id": f"s{i+1}", "text": "最贵的不是拍摄而是把想法讲清楚" if i == 1 else f"第{i+1}句讲述口播核心要点",
             "start_sec": round(i * 3.2, 2), "end_sec": round((i + 1) * 3.2, 2),
             "source_media": str(v_pb), "source_in_sec": round(i * 3.2, 2), "source_out_sec": round((i + 1) * 3.2, 2),
             "keywords": ["讲清楚"]}
            for i in range(5)
        ]
        C.write_json(pipe_pb / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 16.0,
            "locked_duration_frames": 480,
            "sentences": sents_pb,
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"],
                 "time_sec": s["start_sec"], "frame": int(round(s["start_sec"] * 30))}
                for i, s in enumerate(sents_pb)
            ],
        })
        C.write_json(pipe_pb / "01_manifest.json", {
            "items": [{
                "id": "a1", "role": "a_roll", "normalized_mp4": str(v_pb), "duration_sec": 18.0, "video_grade": "usable",
                "faces": [{"x": 0.35, "y": 0.1589, "w": 0.34, "h": 0.1945}],
            }]
        })
        C.write_json(pipe_pb / "03b_director_plan.json", {
            "native_style_mode": False,
            "acts": [],
            "style_scene_beats": [
                {
                    "frac": 0.30,
                    "target_sec": 4.8,
                    "max_dur": 4.0,
                    "layout": {"mode": "person_behind_giant_text_pip", "giant_color": "#D9F94D", "y_center": 410},
                }
            ],
        })
        edl_pb = S4.run_step4(pipe_pb, track="creator", style_id="style_11", enforce_broll_gate=False)
        pb_lays = [c.get("pip_layout") for c in edl_pb["clips"] if c.get("pip_layout")]
        self.assertTrue(pb_lays, edl_pb["clips"])
        self.assertEqual(pb_lays[0]["mode"], "framed_box_pip", pb_lays[0])
        self.assertEqual(pb_lays[0]["variant"], "s04_focus_giant_word", pb_lays[0])

        # 3) 当 head_top_px >= 260（头顶留白充足）时保留 person_behind_giant_text_pip 且 y_center 置于头顶上方
        pipe_pb_ok = self.root / "pb_ample"
        pipe_pb_ok.mkdir(parents=True, exist_ok=True)
        v_pb_ok = pipe_pb_ok / "voice_norm.mp4"
        v_pb_ok.write_bytes(b"")
        C.write_json(pipe_pb_ok / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 16.0,
            "locked_duration_frames": 480,
            "sentences": [dict(s, source_media=str(v_pb_ok)) for s in sents_pb],
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"],
                 "time_sec": s["start_sec"], "frame": int(round(s["start_sec"] * 30))}
                for i, s in enumerate(sents_pb)
            ],
        })
        C.write_json(pipe_pb_ok / "01_manifest.json", {
            "items": [{
                "id": "a1", "role": "a_roll", "normalized_mp4": str(v_pb_ok), "duration_sec": 18.0, "video_grade": "usable",
                "faces": [{"x": 0.35, "y": 0.30, "w": 0.34, "h": 0.18}],
            }]
        })
        C.write_json(pipe_pb_ok / "03b_director_plan.json", {
            "native_style_mode": False,
            "acts": [],
            "style_scene_beats": [
                {
                    "frac": 0.30,
                    "target_sec": 4.8,
                    "max_dur": 4.0,
                    "layout": {"mode": "person_behind_giant_text_pip", "giant_color": "#D9F94D", "y_center": 410},
                }
            ],
        })
        edl_pb_ok = S4.run_step4(pipe_pb_ok, track="creator", style_id="style_11", enforce_broll_gate=False)
        pb_lays_ok = [c.get("pip_layout") for c in edl_pb_ok["clips"] if c.get("pip_layout")]
        self.assertTrue(pb_lays_ok, edl_pb_ok["clips"])
        self.assertEqual(pb_lays_ok[0]["mode"], "person_behind_giant_text_pip", pb_lays_ok[0])
        self.assertLessEqual(int(pb_lays_ok[0]["y_center"]), 320, pb_lays_ok[0])


if __name__ == "__main__":
    unittest.main()
