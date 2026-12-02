#!/usr/bin/env python3
"""
Iter 2 视觉前置对齐与 Brief 下游消费回归测试：
1. 修复风格点单 3 处真实错配 Bug：
   - 不露脸博主严禁推露脸圆头像款 (style_09 / style_14)，且 100% 通过 dev_tools/audit_consistency.py
   - style_11 名称与无底框简介一致，无「半透明圆角底框」矛盾
   - --menu 移除「实测：中位镜长…占比…」半技术黑话（保留至 --list），支持 --brief 按 tone 置顶选 A
2. 纯 Pillow 2×2「看图选风格」对比卡 (--menu-card / render_style_menu_card) 真实产出可读 JPEG 且全大白话
3. 6~9 格图文分镜故事板 (storyboard_sheet.py) 快速抽帧 + 缺帧降级占位 + 100% 大白话 04_storyboard.md
4. step4_build_edl & step6_packaging 消费可选 00_creative_brief.json（含缺文件 100% 零回归）
5. 隐私红线 / FFmpeg 9.0.2 红线 / 零 PyTorch 依赖静态审计
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from PIL import Image
import numpy as np

from apply_style_spectrum import (
    build_style_menu,
    filter_styles_by_aroll,
    get_style_entry,
    load_library,
    render_style_menu_card,
)
from common import find_bin, write_json
from plan_account_calendar import validate_plain_cn
import step4_build_edl as S4
import step6_packaging as S6
import storyboard_sheet as SB


def _make_synthetic_mp4(out_path: Path, color: str = "0x244B7A", duration: float = 4.0) -> bool:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=360x640:r=30:d={duration:.2f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 256


def _seed_minimal_pipeline(pdir: Path, video_a: Path, video_b: Path, total_dur: float = 12.0) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    write_json(pdir / "01_manifest.json", {
        "items": [
            {
                "id": "m_aroll",
                "role": "a_roll",
                "media_type": "video",
                "video_grade": "usable",
                "normalized_mp4": str(video_a),
                "source_path": str(video_a),
                "duration_sec": total_dur,
                "sharpness_score": 420.0,
                "stability_score": 0.92,
                "has_audio": True,
            },
            {
                "id": "m_broll_1",
                "role": "b_roll",
                "media_type": "video",
                "video_grade": "usable",
                "normalized_mp4": str(video_b),
                "source_path": str(video_b),
                "duration_sec": total_dur,
                "sharpness_score": 450.0,
                "stability_score": 0.95,
                "has_audio": False,
                "description": "门店食材现切特写与干净操作台画面",
                "tags": ["门店", "食材", "特写", "操作台"],
            },
        ],
    })
    sentences = []
    events = []
    seg_texts = [
        ("s1", 0.0, 2.5, "今天带大家看看门店现切食材到底有多新鲜", ["现切食材", "新鲜"], "hook"),
        ("s2", 2.5, 5.0, "全套操作台每天消毒三次完全透明看得见", ["消毒三次", "透明"], "info"),
        ("s3", 5.0, 7.5, "很多顾客省下百分之三十预算就是因为选对做法", ["省下30%预算"], "accent"),
        ("s4", 7.5, 10.0, "不需要花里胡哨的套路只要把基础细节做到位", ["基础细节"], "detail"),
        ("s5", 10.0, 12.0, "下次进店直接照着这三条核对心里就有底", ["三条核对"], "cta"),
    ]
    for idx, (sid, st, en, txt, kws, emo) in enumerate(seg_texts):
        sentences.append({
            "id": sid,
            "text": txt,
            "keywords": kws,
            "start_sec": st,
            "end_sec": en,
            "start_frame": int(round(st * 30)),
            "end_frame": int(round(en * 30)),
            "source_media": str(video_a),
            "source_in_sec": st,
            "source_out_sec": en,
            "emotion_or_info": emo,
        })
        events.append({
            "id": f"ev_s_{idx+1}",
            "type": "sentence_start",
            "time_sec": st,
            "frame": int(round(st * 30)),
            "sentence_id": sid,
        })
        if en < total_dur:
            events.append({
                "id": f"ev_p_{idx+1}",
                "type": "pause_start",
                "time_sec": round(en - 0.15, 2),
                "frame": int(round((en - 0.15) * 30)),
                "sentence_id": sid,
            })
    write_json(pdir / "03_audio_events.json", {
        "locked_duration_sec": total_dur,
        "locked_duration_frames": int(round(total_dur * 30)),
        "fps": 30,
        "sentences": sentences,
        "events": events,
    })


class TestUxIter2VisualAlignment(unittest.TestCase):
    def test_bug1_faceless_menu_excludes_face_windows_and_passes_audit(self):
        lib = load_library()

        # style_09 与 style_14 本质上是圆窗露脸头像款，必须标为 required
        self.assertEqual(get_style_entry(lib, "style_09").get("requires_aroll"), "required")
        self.assertEqual(get_style_entry(lib, "style_14").get("requires_aroll"), "required")

        # 不露脸博主点单严禁混入 style_09 / style_14 或任何 required 款
        creator_faceless = build_style_menu(lib, "creator", has_aroll=False)
        creator_ids = [s["style_id"] for s in creator_faceless]
        self.assertEqual(len(creator_ids), 4)
        self.assertNotIn("style_09", creator_ids)
        self.assertNotIn("style_14", creator_ids)
        self.assertTrue(all(s.get("recommended_track") == "creator" for s in creator_faceless))
        self.assertTrue(all(str(s.get("requires_aroll") or "optional") != "required" for s in creator_faceless))
        self.assertEqual(creator_ids[:2], ["style_24", "style_22"])
        self.assertEqual(set(creator_ids), {"style_24", "style_22", "style_16", "style_06"})

        # 不露脸门店点单同样严格合规
        store_faceless = build_style_menu(lib, "store", has_aroll=False)
        self.assertTrue(3 <= len(store_faceless) <= 4)
        self.assertTrue(all(s.get("recommended_track") == "store" for s in store_faceless))
        self.assertTrue(all(str(s.get("requires_aroll") or "optional") != "required" for s in store_faceless))

        # filter_styles_by_aroll(has_aroll=False) 也不含 style_09 / style_14
        filtered_ids = {s["style_id"] for s in filter_styles_by_aroll(lib, has_aroll=False)}
        self.assertNotIn("style_09", filtered_ids)
        self.assertNotIn("style_14", filtered_ids)
        self.assertIn("style_24", filtered_ids)

        # 单源一致性审计脚本 100% 通过
        r = subprocess.run(
            [sys.executable, str(ROOT / "dev_tools" / "audit_consistency.py")],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        self.assertEqual(r.returncode, 0, (r.stdout + r.stderr)[-1200:])

    def test_bug2_style_11_pitch_matches_transparent_borderless_subtitle(self):
        lib = load_library()
        s11 = get_style_entry(lib, "style_11")
        sub = s11.get("subtitle_spec") or {}
        pitch = str(s11.get("plain_cn_pitch") or "")
        self.assertEqual(sub.get("bg_box_color"), "#00000000")
        self.assertNotIn("半透明圆角底框", pitch)
        self.assertNotIn("底框字幕", pitch)
        self.assertIn("无底框", pitch)
        validate_plain_cn(pitch, "style_11 plain_cn_pitch")

    def test_bug3_plain_menu_no_tech_jargon_and_brief_tone_pinning(self):
        lib = load_library()
        script = ROOT / "short-video-studio" / "scripts" / "apply_style_spectrum.py"

        # 1) --menu 不出现「实测：」「中位镜长」「占比」，保留「选 A」
        r_menu = subprocess.run(
            [sys.executable, str(script), "--menu", "creator", "--has-aroll", "no"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_menu.returncode, 0, r_menu.stderr[-400:])
        self.assertIn("选 A", r_menu.stdout)
        self.assertNotIn("中位镜长", r_menu.stdout)
        self.assertNotIn("特写/空镜占比", r_menu.stdout)
        self.assertNotIn("实测：", r_menu.stdout)
        self.assertNotIn("style_09", r_menu.stdout)
        self.assertNotIn("style_14", r_menu.stdout)

        # 2) --list 保留专业实测列
        r_list = subprocess.run(
            [sys.executable, str(script), "--list"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_list.returncode, 0, r_list.stderr[-400:])
        self.assertIn("中位镜长", r_list.stdout)

        # 3) 按 Brief 的 4 种 tone 智能置顶选 A
        self.assertEqual(build_style_menu(lib, "creator", True, brief={"tone": "warm_story"})[0]["style_id"], "style_06")
        self.assertEqual(build_style_menu(lib, "creator", True, brief={"tone": "sharp_insight"})[0]["style_id"], "style_16")
        self.assertEqual(build_style_menu(lib, "creator", True, brief={"tone": "high_energy"})[0]["style_id"], "style_24")
        self.assertEqual(build_style_menu(lib, "creator", True, brief={"tone": "casual_chat"})[0]["style_id"], "style_11")
        self.assertEqual(build_style_menu(lib, "store", True, brief={"tone": "warm_story"})[0]["style_id"], "style_23")
        self.assertEqual(build_style_menu(lib, "store", True, brief={"tone": "high_energy"})[0]["style_id"], "style_21")

        # 4) CLI 传入 --brief 时显示「选 A（最搭你刚才说的感觉）」且自动识别 faceless
        with tempfile.TemporaryDirectory(prefix="svs_ux2_brief_") as td:
            brief_p = Path(td) / "00_creative_brief.json"
            write_json(brief_p, {
                "goal": "creator_growth",
                "tone": "warm_story",
                "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "faceless"},
                "taboos": [],
            })
            r_brief = subprocess.run(
                [sys.executable, str(script), "--menu", "creator", "--brief", str(brief_p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_brief.returncode, 0, r_brief.stderr[-400:])
            self.assertIn("选 A（最搭你刚才说的感觉）", r_brief.stdout)
            self.assertIn("无需真人出镜", r_brief.stdout)
            self.assertIn("style_06", r_brief.stdout.splitlines()[2])
            self.assertNotIn("style_09", r_brief.stdout)
            self.assertNotIn("style_14", r_brief.stdout)

    def test_menu_card_pillow_2x2_generation_and_plain_cn(self):
        lib = load_library()
        script = ROOT / "short-video-studio" / "scripts" / "apply_style_spectrum.py"
        with tempfile.TemporaryDirectory(prefix="svs_ux2_card_") as td:
            td_p = Path(td)
            brief_p = td_p / "00_creative_brief.json"
            write_json(brief_p, {
                "goal": "creator_growth",
                "tone": "sharp_insight",
                "duration_and_face": {"face_mode": "faceless"},
            })

            # API 调用验证
            card_api = td_p / "menu_card_api.jpg"
            meta = render_style_menu_card(lib, "creator", card_api, has_aroll=False, brief=brief_p)
            self.assertTrue(meta["ok"])
            self.assertTrue(card_api.is_file())
            self.assertGreater(card_api.stat().st_size, 30_000)
            self.assertEqual(len(meta["styles"]), 4)
            self.assertEqual(meta["styles"][0]["style_id"], "style_16")
            self.assertTrue(meta["styles"][0]["recommended_by_brief"])
            self.assertNotIn("style_09", [s["style_id"] for s in meta["styles"]])
            self.assertNotIn("style_14", [s["style_id"] for s in meta["styles"]])

            with Image.open(card_api) as im:
                self.assertEqual(im.size, (1080, 1440))
                self.assertEqual(im.mode, "RGB")
                arr = np.asarray(im, dtype=np.float32)
                self.assertGreater(float(arr.std()), 20.0, "视觉对比卡不应是空白或纯色")

            # 卡片全部文案严格过 validate_plain_cn（零黑话、零内部编号）
            joined_texts = "\n".join(meta.get("rendered_texts") or [])
            validate_plain_cn(joined_texts, "2×2 看图选风格对比卡文案")
            self.assertIsNone(re.search(r"style[_-]?\d+", joined_texts, re.IGNORECASE))

            # CLI --menu-card 验证
            card_cli = td_p / "menu_card_cli.jpg"
            r = subprocess.run(
                [sys.executable, str(script), "--menu", "store", "--menu-card", str(card_cli)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertTrue(card_cli.is_file())
            with Image.open(card_cli) as im2:
                self.assertEqual(im2.size, (1080, 1440))

    def test_storyboard_sheet_end_to_end_and_missing_frame_fallback(self):
        with tempfile.TemporaryDirectory(prefix="svs_ux2_sb_") as td:
            td_p = Path(td)
            pdir = td_p / "pipeline"
            pdir.mkdir()
            v1 = td_p / "clip_blue.mp4"
            v2 = td_p / "clip_warm.mp4"
            ok1 = _make_synthetic_mp4(v1, color="0x1D4E89", duration=4.0)
            ok2 = _make_synthetic_mp4(v2, color="0xB85D19", duration=4.0)

            clips = []
            sentences = []
            for i in range(8):
                st = round(i * 2.0, 2)
                en = round((i + 1) * 2.0, 2)
                # 第 4 镜故意给一个不存在的文件路径，验证缺帧安全占位降级绝不崩溃
                if i == 3:
                    mp = str(td_p / "nonexistent_clip.mp4")
                    role = "b_roll"
                    purpose = "b_roll 展示细节 style_01"
                else:
                    mp = str(v1 if i % 2 == 0 else v2) if (ok1 and ok2) else ""
                    role = "a_roll" if i % 2 == 0 else "b_roll"
                    purpose = "真人讲述重点" if role == "a_roll" else "实拍细节特写"
                clips.append({
                    "clip_id": f"clip_{i+1:03d}",
                    "track_role": role,
                    "media_path": mp,
                    "source_in_sec": 0.2,
                    "source_out_sec": 2.2,
                    "timeline_in_sec": st,
                    "timeline_out_sec": en,
                    "duration_sec": 2.0,
                    "purpose": purpose,
                    "sentence_text": f"第{i+1}段口播讲解真实店里细节，不搞套路",
                    "punch_in_zoom": 1.16 if i == 2 else 1.0,
                    "pip_layout": {"mode": "geometry_pip_window"} if i == 5 else None,
                })
                sentences.append({
                    "id": f"s{i+1}",
                    "text": f"第{i+1}段口播讲解真实店里细节，不搞套路",
                    "start_sec": st,
                    "end_sec": en,
                })

            write_json(pdir / "04_edl.json", {
                "step": "04_build_edl",
                "fps": 30,
                "style_id": "style_01",
                "total_duration_sec": 16.0,
                "clips": clips,
            })
            write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 16.0,
                "sentences": sentences,
                "events": [],
            })
            write_json(pdir / "06_packaging.json", {
                "visual_elements": [
                    {
                        "id": "pkg_001",
                        "kind": "center_burst_title",
                        "text_or_asset": "省下三成预算",
                        "start_frame": 0,
                        "end_frame": 60,
                    }
                ],
            })

            res = SB.build_storyboard_sheet(pdir, max_panels=9)
            self.assertEqual(res["panel_count"], 8)
            self.assertTrue(6 <= res["panel_count"] <= 9)
            self.assertLess(res["elapsed_sec"], 10.0)

            jpg_p = Path(res["sheet_jpg"])
            md_p = Path(res["storyboard_md"])
            self.assertTrue(jpg_p.is_file() and jpg_p.name == "04_storyboard_sheet.jpg")
            self.assertTrue(md_p.is_file() and md_p.name == "04_storyboard.md")

            with Image.open(jpg_p) as im:
                self.assertEqual(im.width, 1200)
                self.assertGreater(im.height, 900)
                self.assertGreater(float(np.asarray(im, dtype=np.float32).std()), 18.0)

            # 缺帧那格安全降级为占位卡，有真实视频的格走真帧抽帧
            self.assertTrue(res["panels"][3]["frame_fallback"])
            if ok1 and ok2:
                self.assertFalse(res["panels"][0]["frame_fallback"])

            # 04_storyboard.md 100% 大白话通过 validate_plain_cn，含交互引导语、嵌套缩进与拟配大字提示
            md_txt = md_p.read_text(encoding="utf-8")
            validate_plain_cn(md_txt, "04_storyboard.md")
            self.assertIn("第 X 格换成 XX 画面", md_txt)
            self.assertIn("  - 对应口播：", md_txt)
            self.assertIn("省下三成预算", md_txt)
            self.assertIn("小窗口同框", md_txt)

            # 少于 6 镜的长视频也能自动均匀展开为 6 格故事板，且 CLI 跑通
            pdir_short = td_p / "pipeline_short"
            pdir_short.mkdir()
            write_json(pdir_short / "04_edl.json", {
                "fps": 30,
                "total_duration_sec": 12.0,
                "clips": [
                    {
                        "clip_id": "c1",
                        "track_role": "a_roll",
                        "media_path": str(v1) if ok1 else "",
                        "source_in_sec": 0.0,
                        "source_out_sec": 4.0,
                        "timeline_in_sec": 0.0,
                        "timeline_out_sec": 6.0,
                        "duration_sec": 6.0,
                        "sentence_text": "前半段介绍产品亮点",
                    },
                    {
                        "clip_id": "c2",
                        "track_role": "b_roll",
                        "media_path": str(v2) if ok2 else "",
                        "source_in_sec": 0.0,
                        "source_out_sec": 4.0,
                        "timeline_in_sec": 6.0,
                        "timeline_out_sec": 12.0,
                        "duration_sec": 6.0,
                        "sentence_text": "后半段看实拍细节",
                    },
                ],
            })
            r_cli = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "storyboard_sheet.py"), "--pipeline-dir", str(pdir_short)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_cli.returncode, 0, r_cli.stderr[-400:])
            self.assertTrue((pdir_short / "04_storyboard_sheet.jpg").is_file())
            self.assertTrue((pdir_short / "04_storyboard.md").is_file())
            short_md = (pdir_short / "04_storyboard.md").read_text(encoding="utf-8")
            self.assertIn("第 6 格", short_md)
            validate_plain_cn(short_md, "short 04_storyboard.md")

    def test_step4_and_step6_consume_creative_brief_with_zero_regression_when_absent(self):
        with tempfile.TemporaryDirectory(prefix="svs_ux2_s46_") as td:
            td_p = Path(td)
            va = td_p / "aroll.mp4"
            vb = td_p / "broll.mp4"
            self.assertTrue(_make_synthetic_mp4(va, color="0x2B4C7E", duration=12.5))
            self.assertTrue(_make_synthetic_mp4(vb, color="0x7E4C2B", duration=12.5))

            # 1) 无 00_creative_brief.json：零行为改变，无 creative_brief_applied
            p_base = td_p / "p_base"
            _seed_minimal_pipeline(p_base, va, vb, total_dur=12.0)
            edl_base = S4.run_step4(p_base, track="store", style_id="style_01", allow_broll_mismatch=True)
            self.assertNotIn("creative_brief_applied", edl_base)
            pkg_base = S6.run_step6(p_base, style_id="style_01")
            self.assertNotIn("creative_brief_applied", pkg_base)
            self.assertFalse(pkg_base["no_flower_text"])
            self.assertGreaterEqual(len(pkg_base["visual_elements"]), 1)
            base_vis_budget = pkg_base["budget"]["max_visual_elements"]

            # 2) 有 00_creative_brief.json（faceless + calm_pacing + max_duration_sec=8 + no_flower_text）
            p_brief = td_p / "p_brief"
            _seed_minimal_pipeline(p_brief, va, vb, total_dur=12.0)
            write_json(p_brief / "00_creative_brief.json", {
                "goal": "store_leads",
                "tone": "warm_story",
                "duration_and_face": {
                    "target_duration_band": "15-30s",
                    "face_mode": "faceless",
                },
                "taboos": ["不要花字", "别快切"],
                "derived_constraints": {
                    "no_flower_text": True,
                    "calm_pacing": True,
                    "max_duration_sec": 8,
                    "prefer_broll_boost": True,
                },
            })
            edl_b = S4.run_step4(p_brief, track="store", style_id="style_01", allow_broll_mismatch=True)
            cba4 = edl_b.get("creative_brief_applied")
            self.assertIsInstance(cba4, dict)
            self.assertEqual(cba4["face_mode"], "faceless")
            self.assertTrue(cba4["calm_pacing"])
            self.assertGreaterEqual(edl_b["broll_ratio_target"], 0.85)
            self.assertGreater(cba4["broll_target_after"], cba4["broll_target_before"])
            self.assertGreaterEqual(cba4["min_shot_gap_after"], 2.0)
            self.assertTrue(cba4["duration_over_limit"])
            self.assertIn("超出", cba4["duration_warning"])

            pkg_b = S6.run_step6(p_brief, style_id="style_01")
            cba6 = pkg_b.get("creative_brief_applied")
            self.assertIsInstance(cba6, dict)
            self.assertTrue(pkg_b["no_flower_text"])
            self.assertTrue(cba6["no_flower_text_enforced"])
            self.assertEqual(len(pkg_b["visual_elements"]), 0)

            # 3) 仅靠 taboos 命中“不要花字”（未填 derived_constraints）同样自动抑制花字
            p_taboo = td_p / "p_taboo"
            _seed_minimal_pipeline(p_taboo, va, vb, total_dur=12.0)
            S4.run_step4(p_taboo, track="store", style_id="style_01", allow_broll_mismatch=True)
            write_json(p_taboo / "00_creative_brief.json", {
                "taboos": ["全程别加花字"],
            })
            pkg_t = S6.run_step6(p_taboo, style_id="style_01")
            self.assertTrue(pkg_t["no_flower_text"])
            self.assertEqual(len(pkg_t["visual_elements"]), 0)
            self.assertIn("全程别加花字", pkg_t["creative_brief_applied"]["taboos_matched"])

            # 4) calm_pacing=True（不禁用花字）→ 温和降低视觉包装密度上限
            p_calm = td_p / "p_calm"
            _seed_minimal_pipeline(p_calm, va, vb, total_dur=12.0)
            write_json(p_calm / "00_creative_brief.json", {
                "tone": "warm_story",
                "taboos": ["克制花字"],
                "derived_constraints": {
                    "no_flower_text": False,
                    "calm_pacing": True,
                },
            })
            S4.run_step4(p_calm, track="store", style_id="style_01", allow_broll_mismatch=True)
            pkg_c = S6.run_step6(p_calm, style_id="style_01")
            self.assertFalse(pkg_c["no_flower_text"])
            cba_c = pkg_c["creative_brief_applied"]
            self.assertTrue(cba_c["calm_pacing_enforced"])
            if base_vis_budget >= 2:
                self.assertLess(pkg_c["budget"]["max_visual_elements"], base_vis_budget)

            # 5) 跨分支语义对齐：默认 face_mode="mixed_broll" + prefer_broll_boost=False + 空 taboos
            #    绝不可强制上调 broll_target_ratio；只有显式 prefer_broll_boost=True 或雷区含“多给特写”时才上调
            p_mixed_default = td_p / "p_mixed_default"
            _seed_minimal_pipeline(p_mixed_default, va, vb, total_dur=12.0)
            write_json(p_mixed_default / "00_creative_brief.json", {
                "goal": "store_leads",
                "tone": "casual_chat",
                "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
                "taboos": [],
                "derived_constraints": {
                    "no_flower_text": False,
                    "calm_pacing": False,
                    "max_duration_sec": 60,
                    "prefer_broll_boost": False,
                },
            })
            edl_md = S4.run_step4(p_mixed_default, track="store", style_id="style_01", allow_broll_mismatch=True)
            cba_md = edl_md["creative_brief_applied"]
            self.assertFalse(cba_md["prefer_broll_boost"])
            self.assertEqual(cba_md["broll_target_after"], cba_md["broll_target_before"])
            self.assertNotIn("prefer_broll_boost", cba_md["applied_actions"])

            p_mixed_taboo = td_p / "p_mixed_taboo"
            _seed_minimal_pipeline(p_mixed_taboo, va, vb, total_dur=12.0)
            write_json(p_mixed_taboo / "00_creative_brief.json", {
                "goal": "store_leads",
                "tone": "casual_chat",
                "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
                "taboos": ["多给特写"],
                "derived_constraints": {
                    "no_flower_text": False,
                    "calm_pacing": False,
                    "max_duration_sec": 60,
                    "prefer_broll_boost": False,
                },
            })
            edl_mt = S4.run_step4(p_mixed_taboo, track="store", style_id="style_01", allow_broll_mismatch=True)
            cba_mt = edl_mt["creative_brief_applied"]
            self.assertTrue(cba_mt["prefer_broll_boost"])
            self.assertGreater(cba_mt["broll_target_after"], cba_mt["broll_target_before"])
            self.assertIn("prefer_broll_boost", cba_mt["applied_actions"])

            p_mixed_flag = td_p / "p_mixed_flag"
            _seed_minimal_pipeline(p_mixed_flag, va, vb, total_dur=12.0)
            write_json(p_mixed_flag / "00_creative_brief.json", {
                "goal": "store_leads",
                "tone": "casual_chat",
                "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
                "taboos": [],
                "derived_constraints": {
                    "no_flower_text": False,
                    "calm_pacing": False,
                    "max_duration_sec": 60,
                    "prefer_broll_boost": True,
                },
            })
            edl_mf = S4.run_step4(p_mixed_flag, track="store", style_id="style_01", allow_broll_mismatch=True)
            cba_mf = edl_mf["creative_brief_applied"]
            self.assertTrue(cba_mf["prefer_broll_boost"])
            self.assertGreater(cba_mf["broll_target_after"], cba_mf["broll_target_before"])
            self.assertIn("prefer_broll_boost", cba_mf["applied_actions"])

    def test_redlines_hygiene_and_forbidden_patterns(self):
        owned_files = [
            SCRIPTS_DIR / "apply_style_spectrum.py",
            SCRIPTS_DIR / "storyboard_sheet.py",
            SCRIPTS_DIR / "step4_build_edl.py",
            SCRIPTS_DIR / "step6_packaging.py",
            ROOT / "short-video-studio" / "assets" / "style_spectrum" / "style_spectrum_library.json",
            ROOT / "tests" / "test_ux_iter2_visual_alignment.py",
        ]
        user_home_lit = "/" + "Users" + "/"
        for path in owned_files:
            txt = path.read_text(encoding="utf-8")
            self.assertNotIn(user_home_lit, txt, f"检测到个人家目录绝对路径泄漏: {path.name}")
        for py_path in (SCRIPTS_DIR / "apply_style_spectrum.py", SCRIPTS_DIR / "storyboard_sheet.py"):
            txt = py_path.read_text(encoding="utf-8")
            self.assertNotIn("drawtext", txt, f"禁止 FFmpeg drawtext: {py_path.name}")
            self.assertNotIn("-vsync", txt, f"禁止 FFmpeg -vsync: {py_path.name}")
            self.assertNotIn("import torch", txt, f"禁止引入 PyTorch 重依赖: {py_path.name}")


if __name__ == "__main__":
    unittest.main()
