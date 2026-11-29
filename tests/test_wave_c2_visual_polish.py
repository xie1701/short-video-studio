#!/usr/bin/env python3
"""Wave C2 回归测试：花字词对齐/断尾/去重、人后避让与边界钳位、伪名言清零、style_01/12 顶牌与摘要、style_21 抠像与指向红箭头。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common import SAFE_ZONE, check_bbox_in_safe_zone, write_json  # noqa: E402
import director_plan  # noqa: E402
import flower_policy as FP  # noqa: E402
import kinetic_choreographer as KC  # noqa: E402
import render_mp4  # noqa: E402
import render_template_overlays as RTO  # noqa: E402
import step6_packaging as S6  # noqa: E402
import style_visual_truth as SVT  # noqa: E402

STAGE_HTML_PATH = ROOT / "short-video-studio" / "assets" / "motion_templates" / "stage.html"
LIB_PATH = ROOT / "short-video-studio" / "assets" / "style_spectrum" / "style_spectrum_library.json"
PM_PATH = SCRIPTS / "person_matting.py"
RMP4_PATH = SCRIPTS / "render_mp4.py"


def _make_pipeline(
    pdir: Path,
    style_id: str,
    sentences,
    total_sec: float,
    *,
    fps: int = 30,
    face_norm=None,
    clips=None,
    subtitles=None,
    raw_pain_kws=None,
) -> Path:
    pdir.mkdir(parents=True, exist_ok=True)
    rows = []
    for raw in sentences:
        st = float(raw["start_sec"])
        en = float(raw["end_sec"])
        rows.append({
            **raw,
            "start_frame": int(round(st * fps)),
            "end_frame": int(round(en * fps)),
        })
    events = [
        {"id": f"e{i}", "type": "sentence_start", "time_sec": r["start_sec"], "frame": r["start_frame"], "sentence_id": r["id"]}
        for i, r in enumerate(rows, start=1)
    ]
    dummy_aroll = str((pdir / "norm_aroll.mp4").resolve())
    if clips is None:
        clips = [
            {
                "clip_id": f"c{i}",
                "track_role": "a_roll",
                "media_path": dummy_aroll,
                "sentence_id": r["id"],
                "timeline_in_sec": r["start_sec"],
                "timeline_out_sec": r["end_sec"],
                "timeline_in_frame": r["start_frame"],
                "timeline_out_frame": r["end_frame"],
                "duration_sec": round(r["end_sec"] - r["start_sec"], 3),
                "cut_event_frame": r["start_frame"],
                "cut_event_id": f"e{i}",
            }
            for i, r in enumerate(rows, start=1)
        ]
    write_json(pdir / "03_audio_events.json", {
        "locked_duration_sec": float(total_sec),
        "sentences": rows,
        "events": events,
    })
    write_json(pdir / "04_edl.json", {
        "style_id": style_id,
        "fps": fps,
        "total_duration_sec": float(total_sec),
        "clips": clips,
    })
    faces = [{"bbox": face_norm}] if face_norm else []
    write_json(pdir / "01_manifest.json", {
        "items": [{"normalized_mp4": dummy_aroll, "role": "a_roll", "duration_sec": float(total_sec), "faces": faces}]
    })
    if subtitles is not None:
        write_json(pdir / "05_subtitles.json", {"template_id": style_id, "entries": subtitles})
    if raw_pain_kws is not None:
        write_json(pdir / "00_raw_intel.json", {"pain_keywords": list(raw_pain_kws)})
    return pdir


class WaveC2VisualPolishTests(unittest.TestCase):
    # ── C2-a: 断尾拦截 + 词时间戳对齐 + 句末封顶 + 底字幕去重 ──
    def test_c2a_copula_tail_rejection_and_shishiqiushi_preserved(self) -> None:
        for bad in ("最贵的不是拍摄是", "核心问题在", "工作地点在", "利润结构的", "把成本给"):
            self.assertTrue(FP.text_quality_issue(bad), f"expected reject: {bad}")
        self.assertEqual(FP.text_quality_issue("实事求是"), "")
        self.assertEqual(FP.text_quality_issue("利润结构"), "")

        cleaned = S6._extract_clean_flower_phrase({"text": "最贵的不是拍摄是", "keywords": []})
        self.assertFalse(cleaned.endswith("是"), cleaned)
        self.assertEqual(S6._trim_giant_phrase("实事求是", max_chars=4), "实事求是")
        self.assertFalse(S6._trim_giant_phrase("最贵的不是拍摄是", max_chars=8).endswith("是"))

        # director_plan 保护 "系统" 首字不被误杀，同时拦截末尾单独 "是"
        self.assertFalse(director_plan._is_dangling_head("系统化"))
        self.assertTrue("是" in director_plan._DANGLING_HARD_PARTICLES)

    def test_c2a_flower_policy_sentence_end_clamp_and_step6_word_align(self) -> None:
        pol = FP.FlowerPolicy("style_21", ROOT / "forensic" / "style_trigger_rules_sfx_flower.json")
        res = pol.evaluate(
            [{
                "text": "三百万",
                "start_sec": 1.2,
                "sentence_text": "我们投了三百万",
                "sentence_start_sec": 0.0,
                "sentence_end_sec": 2.1,
            }],
            {"duration_sec": 20.0, "cut_times": [], "line_starts": [], "sentences": [{"start_sec": 0.0, "end_sec": 2.1, "text": "我们投了三百万"}]},
        )
        self.assertEqual(res["n_accepted"], 1)
        self.assertLessEqual(res["accepted"][0]["end_sec"], 2.1)

        with tempfile.TemporaryDirectory() as td:
            pdir = _make_pipeline(
                Path(td) / "p_align",
                "style_03",
                [
                    {"id": "s1", "text": "很多人做错了第一步", "keywords": ["第一步"], "start_sec": 0.0, "end_sec": 2.6, "emotion_or_info": "hook"},
                    {
                        "id": "s2",
                        "text": "其实最核心的是看利润结构再谈扩张",
                        "keywords": ["利润结构"],
                        "start_sec": 2.6,
                        "end_sec": 7.6,
                        "emotion_or_info": "twist",
                        "words": [
                            {"word": "其实", "start_sec": 2.65, "end_sec": 3.0},
                            {"word": "最核心的是看", "start_sec": 3.05, "end_sec": 4.4},
                            {"word": "利润", "start_sec": 4.6, "end_sec": 5.0},
                            {"word": "结构", "start_sec": 5.0, "end_sec": 5.4},
                            {"word": "再谈扩张", "start_sec": 5.45, "end_sec": 7.5},
                        ],
                    },
                    {"id": "s3", "text": "下一句接着拆", "keywords": ["接着拆"], "start_sec": 7.6, "end_sec": 11.0, "emotion_or_info": "info"},
                    {"id": "s4", "text": "评论区聊聊你的想法", "keywords": ["评论区"], "start_sec": 11.0, "end_sec": 14.0, "emotion_or_info": "ending"},
                ],
                14.0,
            )
            pkg = S6.run_step6(pdir, style_id="style_03")
            stamps = [e for e in pkg["visual_elements"] if e.get("kind") in ("stamp_tag", "flower_text", "quote_citation_card") and "利润结构" in str(e.get("text_or_asset") or "")]
            self.assertTrue(stamps, pkg["visual_elements"])
            st = stamps[0]
            # 关键词在 4.6s 才开口，花字不得在 2.6s 句首抢跑，且不得越过 s2 句末 7.6s (frame 228)
            self.assertGreaterEqual(st["start_frame"], int(round(4.4 * 30)), st)
            self.assertLessEqual(st["end_frame"], int(round(7.6 * 30)), st)

            # director_plan._build_style_callouts 同样对齐词级起音并封顶句末
            ae = json.loads((pdir / "03_audio_events.json").read_text(encoding="utf-8"))
            dp = director_plan.generate_deterministic_director_plan(ae, style_id="style_03", pipeline_dir=pdir)
            for co in dp.get("style_callouts") or []:
                for sent in ae["sentences"]:
                    if sent["start_sec"] <= co["start_sec"] < sent["end_sec"]:
                        self.assertLessEqual(co["end_sec"], sent["end_sec"] + 1e-6)

    def test_c2a_subtitle_prededupe_prevents_phantom_sfx_and_render_defends_callouts(self) -> None:
        self.assertTrue(render_mp4._flower_duplicates_subtitle("两块钱背后藏", 0.0, 1.8, [{"text": "钱背后藏着定价真相", "start_sec": 0.0, "end_sec": 2.0}]))
        self.assertFalse(render_mp4._flower_duplicates_subtitle("门店实拍核验", 0.0, 1.8, [{"text": "钱背后藏着定价真相", "start_sec": 0.0, "end_sec": 2.0}]))

        with tempfile.TemporaryDirectory() as td:
            pdir = _make_pipeline(
                Path(td) / "p_dedupe",
                "style_03",
                [
                    {"id": "s1", "text": "揭秘真实成本", "keywords": ["真实成本"], "start_sec": 0.0, "end_sec": 3.0, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "利润结构决定生死", "keywords": ["利润结构"], "start_sec": 3.0, "end_sec": 6.5, "emotion_or_info": "info"},
                    {"id": "s3", "text": "点赞收藏防走丢", "keywords": ["点赞"], "start_sec": 6.5, "end_sec": 9.0, "emotion_or_info": "ending"},
                ],
                9.0,
                subtitles=[
                    {"id": "sub_1", "text": "揭秘真实成本", "start_sec": 0.0, "end_sec": 3.0},
                    {"id": "sub_2", "text": "利润结构决定生死", "start_sec": 3.0, "end_sec": 6.5},
                ],
            )
            pkg = S6.run_step6(pdir, style_id="style_03")
            # s2 的 "利润结构" 被底字幕完全覆盖，必须在 step6 提前抑制，且不能残留 s2 时段 [3.0, 6.5] 的幽灵 flower SFX
            s2_elems = [e for e in pkg["visual_elements"] if e.get("kind") in ("stamp_tag", "flower_text", "quote_citation_card") and e.get("start_frame", 0) >= 80]
            self.assertEqual(s2_elems, [])
            flower_sfx = [c for c in pkg["sfx_cues"] if c.get("reason") == "flower" and 2.8 <= float(c.get("time_sec", 0.0)) <= 6.8]
            self.assertEqual(flower_sfx, [])

    # ── C2-b: behind_person 人脸避让与单镜边界防泄漏 ──
    def test_c2b_large_face_behind_person_downgrades_and_kinetic_crown_padding(self) -> None:
        # 大特写人脸 (area ~ 0.145, head_top ~ 96px) 必须降级 foreground 胸口安全区，避免人头切碎大字
        large_face = {"x": 0.28, "y": 0.25, "w": 0.44, "h": 0.33}
        with tempfile.TemporaryDirectory() as td:
            pdir = _make_pipeline(
                Path(td) / "p_bigface",
                "style_10",
                [
                    {"id": "s1", "text": "三秒看懂核心逻辑", "keywords": ["三秒"], "start_sec": 0.0, "end_sec": 2.4, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "第二条利润结构最关键", "keywords": ["利润结构"], "start_sec": 2.5, "end_sec": 6.0, "emotion_or_info": "twist"},
                    {"id": "s3", "text": "记住这一点就够了", "keywords": ["这一点"], "start_sec": 6.1, "end_sec": 9.5, "emotion_or_info": "ending"},
                ],
                9.5,
                face_norm=large_face,
            )
            pkg = S6.run_step6(pdir, style_id="style_10")
            bursts = [e for e in pkg["visual_elements"] if e.get("kind") == "center_burst_title"]
            self.assertTrue(bursts)
            for b in bursts:
                self.assertEqual(b.get("z_layer"), "foreground", b)
                self.assertGreaterEqual(int(b.get("callout_y") or 0), 750, b)

        # kinetic_choreographer._retarget_legacy_composition 必须计入 0.55*fh 发冠高度
        stage = {
            "items": [{
                "id": "it1",
                "z_layer": "behind_person",
                "start_sec": 0.0,
                "end_sec": 2.0,
                "track_lane": 3,
                "x_norm": 0.0,
                "y_norm": 0.60,
                "center_px": list(KC.norm_to_canvas_px(0.0, 0.60)),  # y01=0.20, 刚好落进高发冠区
            }],
            "groups": [{"group_id": "g1", "self_matting": True}],
            "matting_windows": [{"group_id": "g1"}],
        }
        # fy=0.26, fh=0.22 -> head_top = 0.26 - 0.121 = 0.139 < 0.25 -> 必须降级 foreground
        profile = {"primary_stage_mode": "headroom_stage", "allow_behind_person": True, "face_area_ratio": 0.06, "face_bbox": {"x": 0.35, "y": 0.26, "w": 0.30, "h": 0.22}}
        KC._retarget_legacy_composition(stage, [{"id": "s1", "start_sec": 0.0, "end_sec": 2.0, "text": "测试"}], profile)
        self.assertEqual(stage["items"][0]["z_layer"], "foreground")
        self.assertEqual(stage["matting_windows"], [])

    def test_c2b_render_mp4_no_behind_person_spill_and_clamped_back_overlays(self) -> None:
        # 行为验证：
        # 1) 大特写人脸 (area >= 0.10, high crown) 不触发 self_matting_behind_text；
        # 2) 单句 behind_person 跨到后续 b_roll 时，不通过 extra_uncovered_overlays 泄出到 b_roll；
        # 3) back_overlays 的 rel_end 严格钳位在 clip duration 内。
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "proj_c2b"
            pdir.mkdir(parents=True, exist_ok=True)
            aroll_p = pdir / "aroll.mp4"
            broll_p = pdir / "broll.mp4"
            wav_p = pdir / "08_mixed_master.wav"
            aroll_p.write_bytes(b"0" * 64)
            broll_p.write_bytes(b"0" * 64)
            wav_p.write_bytes(b"0" * 64)

            captured = {}

            def _fake_base(_pdir, edl_arg, *_a, **_kw):
                captured["edl"] = edl_arg
                out_b = pdir / "_render_final" / "base.mp4"
                out_b.parent.mkdir(parents=True, exist_ok=True)
                out_b.write_bytes(b"0" * 64)
                return out_b

            def _fake_comp(_ff, _base, ovs, out_p, *_a, **_kw):
                captured["overlays"] = list(ovs)
                out_p.write_bytes(b"0" * 64)
                return out_p

            # Case 1: 大特写人脸 (0.45 * 0.34 = 0.153 >= 0.10) 不应触发 self_matting_behind_text
            write_json(pdir / "01_manifest.json", {
                "items": [
                    {"normalized_mp4": str(aroll_p), "role": "a_roll", "duration_sec": 2.0,
                     "faces": [{"bbox": {"x": 0.25, "y": 0.24, "w": 0.45, "h": 0.34}}]},
                    {"normalized_mp4": str(broll_p), "role": "b_roll", "duration_sec": 2.0, "faces": []},
                ]
            })
            write_json(pdir / "04_edl.json", {
                "style_id": "style_10", "fps": 30, "total_duration_sec": 4.0,
                "clips": [
                    {"clip_id": "c1", "track_role": "a_roll", "media_path": str(aroll_p),
                     "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0},
                    {"clip_id": "c2", "track_role": "b_roll", "media_path": str(broll_p),
                     "timeline_in_sec": 2.0, "timeline_out_sec": 4.0, "duration_sec": 2.0},
                ],
            })
            write_json(pdir / "05_subtitles.json", {"template_id": "style_10", "entries": []})
            write_json(pdir / "07_color_plan.json", {"clip_plans": []})
            write_json(pdir / "06_packaging.json", {
                "style_id": "style_10",
                "visual_elements": [{
                    "id": "pkg_001", "kind": "center_burst_title", "z_layer": "behind_person",
                    "callout_y": 280, "text_or_asset": "核心逻辑", "fg_hex": "#FFFFFF", "accent_hex": "#FFE135",
                    "start_frame": 0, "end_frame": 90,
                    "bbox": {"x": 200, "y": 280, "w": 680, "h": 150},
                    "final_bbox": {"x": 200, "y": 280, "w": 680, "h": 150},
                }],
            })
            with (
                patch.object(render_mp4, "find_bin", return_value="ffmpeg"),
                patch.object(render_mp4, "_resolve_master_wav", return_value=(wav_p, False)),
                patch.object(render_mp4, "get_wav_duration_sec", return_value=4.0),
                patch.object(render_mp4, "build_base_video_track", side_effect=_fake_base),
                patch.object(render_mp4, "_composite_layers", side_effect=_fake_comp),
                patch.object(render_mp4, "run_cmd", side_effect=lambda cmd, **_kw: Path(cmd[-1]).write_bytes(b"0" * 64)),
            ):
                render_mp4.render_mp4(pdir, preview=False)
            c1_lay = captured["edl"]["clips"][0].get("pip_layout") or {}
            self.assertNotEqual(c1_lay.get("mode"), "self_matting_behind_text")

            # Case 2: 正常人脸触发 self_matting_behind_text，且 0..3s behind_person 不泄出到 2..4s b_roll，rel_end <= 2.0
            captured.clear()
            write_json(pdir / "01_manifest.json", {
                "items": [
                    {"normalized_mp4": str(aroll_p), "role": "a_roll", "duration_sec": 2.0,
                     "faces": [{"bbox": {"x": 0.36, "y": 0.25, "w": 0.24, "h": 0.16}}]},
                    {"normalized_mp4": str(broll_p), "role": "b_roll", "duration_sec": 2.0, "faces": []},
                ]
            })
            with (
                patch.object(render_mp4, "find_bin", return_value="ffmpeg"),
                patch.object(render_mp4, "_resolve_master_wav", return_value=(wav_p, False)),
                patch.object(render_mp4, "get_wav_duration_sec", return_value=4.0),
                patch.object(render_mp4, "build_base_video_track", side_effect=_fake_base),
                patch.object(render_mp4, "_composite_layers", side_effect=_fake_comp),
                patch.object(render_mp4, "run_cmd", side_effect=lambda cmd, **_kw: Path(cmd[-1]).write_bytes(b"0" * 64)),
            ):
                render_mp4.render_mp4(pdir, preview=False)
            c1_lay2 = captured["edl"]["clips"][0].get("pip_layout") or {}
            self.assertEqual(c1_lay2.get("mode"), "self_matting_behind_text")
            bovs = c1_lay2.get("back_overlays") or []
            self.assertTrue(bovs)
            self.assertLessEqual(bovs[0]["rel_end"], 2.0)
            # 不得有 extra_uncovered_overlays 泄到 b_roll [2.0, 3.0]
            leaked = [ov for ov in captured.get("overlays", []) if float(ov[3]) >= 1.99]
            self.assertEqual(leaked, [], leaked)

    # ── C2-c: 伪名言署名彻底清零 ──
    def test_c2c_no_pseudo_quotes_in_director_step6_or_stage_html(self) -> None:
        html_txt = STAGE_HTML_PATH.read_text(encoding="utf-8")
        self.assertNotIn("—— ${subtitle}", html_txt)

        sents = [
            {"id": "s1", "text": "很多人卡在这一步", "keywords": ["这一步"], "start_sec": 0.0, "end_sec": 3.0},
            {"id": "s2", "text": "三秒决定客户留不留", "keywords": ["三秒"], "start_sec": 3.0, "end_sec": 6.5},
            {"id": "s3", "text": "先把结构理顺再谈放大", "keywords": ["结构"], "start_sec": 6.5, "end_sec": 10.0},
        ]
        ae = {"locked_duration_sec": 10.0, "sentences": sents}
        dp = director_plan.generate_deterministic_director_plan(ae, style_id="style_03")
        for b in dp.get("style_scene_beats") or []:
            cit = str((b.get("layout") or {}).get("citation") or "")
            self.assertFalse(cit.startswith("——"), f"pseudo citation found: {cit}")

        with tempfile.TemporaryDirectory() as td:
            pdir = _make_pipeline(Path(td) / "p_quote", "style_03", sents, 10.0)
            pkg = S6.run_step6(pdir, style_id="style_03")
            for el in pkg["visual_elements"]:
                sub_t = str(el.get("subtext") or "")
                self.assertFalse(sub_t.startswith("——"), f"step6 pseudo citation: {el}")

    # ── C2-d: style_01 清理「门店招牌」 & style_12 顶牌与摘要修正 ──
    def test_c2d_style01_no_store_signboard_and_style12_non_full_duration_clean_topbar(self) -> None:
        lib = json.loads(LIB_PATH.read_text(encoding="utf-8"))
        s01 = next(s for s in lib["styles"] if s["style_id"] == "style_01")
        s12 = next(s for s in lib["styles"] if s["style_id"] == "style_12")
        self.assertNotEqual((s01.get("giant_text_spec") or {}).get("tag_label"), "门店招牌")
        self.assertTrue((s12.get("packaging_techniques") or {}).get("persistent_top_bar"))

        with tempfile.TemporaryDirectory() as td:
            pdir = _make_pipeline(
                Path(td) / "p_s01",
                "style_01",
                [
                    {"id": "s1", "text": "为什么你的口播没人看", "keywords": ["口播"], "start_sec": 0.0, "end_sec": 2.5, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "前3秒没有给出真实痛点", "keywords": ["真实痛点"], "start_sec": 2.5, "end_sec": 6.0, "emotion_or_info": "info"},
                    {"id": "s3", "text": "评论区聊聊你的选题", "keywords": ["选题"], "start_sec": 6.0, "end_sec": 9.0, "emotion_or_info": "ending"},
                ],
                9.0,
                raw_pain_kws=["前3秒痛点"],
            )
            pkg01 = S6.run_step6(pdir, style_id="style_01")
            dump01 = json.dumps(pkg01, ensure_ascii=False)
            self.assertNotIn("门店招牌", dump01)
            self.assertNotIn("门店实拍", dump01)
            _, layers = RTO._build_style01_layers(
                {"kind": "flower_text", "text_or_asset": "口播没人看", "subtext": "真实痛点", "tag_label": ""},
                None,
                None,
            )
            self.assertTrue(layers)

        # style_12 top_bar 不再全片滞留
        tb12 = SVT.get_persistent_top_bar_spec("style_12")
        self.assertIsNotNone(tb12)
        self.assertFalse(bool(tb12.get("full_duration")))
        with tempfile.TemporaryDirectory() as td:
            pdir12 = _make_pipeline(
                Path(td) / "p_s12",
                "style_12",
                [
                    {"id": "s1", "text": "做对这三步账号才能起量", "keywords": ["起量"], "start_sec": 0.0, "end_sec": 4.0, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "核心是前3秒给出反常识结论", "keywords": ["反常识"], "start_sec": 4.0, "end_sec": 9.0, "emotion_or_info": "twist"},
                    {"id": "s3", "text": "再用真实案例佐证观点", "keywords": ["真实案例"], "start_sec": 9.0, "end_sec": 14.0, "emotion_or_info": "info"},
                    {"id": "s4", "text": "最后别忘了点赞关注防走丢", "keywords": ["点赞"], "start_sec": 14.0, "end_sec": 22.0, "emotion_or_info": "ending"},
                ],
                22.0,
            )
            pkg12 = S6.run_step6(pdir12, style_id="style_12")
            tbs = [e for e in pkg12["visual_elements"] if e.get("kind") == "persistent_top_bar"]
            self.assertTrue(tbs)
            self.assertLessEqual(tbs[0]["end_frame"], int(round(4.2 * 30)) + 1)
            self.assertLess(tbs[0]["end_frame"], int(round(22.0 * 30)))

        # extract_top_bar_two_lines 绝不按字符硬切拼碎词，且排除 CTA 尾句
        l1, l2 = SVT.extract_top_bar_two_lines([
            {"text": "做对这三步账号才能起量", "keywords": ["三步起量"], "emotion_or_info": "hook"},
            {"text": "核心是前3秒给出反常识结论", "keywords": ["反常识结论"], "emotion_or_info": "twist"},
            {"text": "最后点赞关注不迷路", "keywords": ["点赞关注"], "emotion_or_info": "cta"},
        ])
        self.assertNotIn("点赞", l1 + l2)
        self.assertNotIn("账号才能起量核心", l1 + l2)
        self.assertLessEqual(len(l1), 9)
        self.assertLessEqual(len(l2), 9)
        self.assertNotEqual(l1, l2)

        # director_plan 封面 highlight_badge 不再把末句 CTA 当顶牌亮点
        ae_cov = {
            "locked_duration_sec": 12.0,
            "sentences": [
                {"id": "s1", "text": "高客单获客靠这三招", "keywords": ["高客单获客"], "start_sec": 0.0, "end_sec": 4.0},
                {"id": "s2", "text": "第一招先把信任背书立住", "keywords": ["信任背书"], "start_sec": 4.0, "end_sec": 8.0},
                {"id": "s3", "text": "记得点赞关注收藏评论区见", "keywords": ["评论区"], "start_sec": 8.0, "end_sec": 12.0},
            ],
        }
        dp12 = director_plan.generate_deterministic_director_plan(ae_cov, style_id="style_12")
        hb = (dp12.get("cover_copy") or {}).get("highlight_badge") or ""
        self.assertNotIn("评论区", hb)
        self.assertNotIn("点赞", hb)

    # ── C2-e: style_21 平滑抠像与指向型红箭头 ──
    def test_c2e_style21_matting_clean_and_directional_red_arrow(self) -> None:
        pm_txt = PM_PATH.read_text(encoding="utf-8")
        rmp4_txt = RMP4_PATH.read_text(encoding="utf-8")
        html_txt = STAGE_HTML_PATH.read_text(encoding="utf-8")

        self.assertIn('quality: str = "accurate"', pm_txt)
        self.assertNotIn("setValue(4.2", pm_txt)
        self.assertNotIn("CIDisplacementDistortion", pm_txt)
        self.assertNotIn("0.04, forKey: kCIInputBrightnessKey", pm_txt)
        self.assertNotIn("CIMorphologyMaximum", pm_txt)
        self.assertIn("CIColorMatrix", pm_txt)
        self.assertIn("CIColorClamp", pm_txt)
        self.assertIn("gblur=sigma=0.35[om]", rmp4_txt)

        # stage.html s21_lime_arrow 读取 cfg.y 且包含真实箭头三角形
        idx = html_txt.find('variant === "s21_lime_arrow"')
        self.assertNotEqual(idx, -1)
        seg = html_txt[idx:idx + 1100]
        self.assertNotIn("top:240px", seg)
        self.assertIn("cfg.y", seg)
        self.assertIn("<polygon", seg)
        self.assertIn("kc-arrow-head", seg)

        # render_template_overlays 支持 left/right/up/down 四方向指向型红箭头
        for pdir_val in ("right", "left", "down", "up"):
            im = RTO._render_indicator_sticker_png({"sticker_kind": "red_arrow", "point_dir": pdir_val})
            self.assertEqual(im.size, (180, 180))
            arr = np.asarray(im)
            red_mask = (arr[:, :, 0] > 200) & (arr[:, :, 1] < 90) & (arr[:, :, 3] > 200)
            self.assertGreater(int(red_mask.sum()), 300, pdir_val)
            ys, xs = np.where(red_mask)
            if pdir_val == "right":
                self.assertGreater(int(xs.max()), 145)
            elif pdir_val == "left":
                self.assertLess(int(xs.min()), 35)
            elif pdir_val == "down":
                self.assertGreater(int(ys.max()), 145)
            elif pdir_val == "up":
                self.assertLess(int(ys.min()), 35)

        # step6_packaging 宽字块自动放上方(down)或下方(up)，不左右撞出安全区
        with tempfile.TemporaryDirectory() as td:
            pdir21 = _make_pipeline(
                Path(td) / "p_s21",
                "style_21",
                [
                    {"id": "s1", "text": "揭秘十八元真成本到底花在哪里", "keywords": ["成本"], "start_sec": 0.0, "end_sec": 2.6, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "三大核心工艺一眼看穿高溢价", "keywords": ["核心工艺"], "start_sec": 2.6, "end_sec": 6.0, "emotion_or_info": "twist"},
                    {"id": "s3", "text": "后厨当天现切成本真的高很多", "keywords": ["当天现切"], "start_sec": 6.0, "end_sec": 9.8, "emotion_or_info": "info"},
                    {"id": "s4", "text": "评论区留言聊聊你的真实看法", "keywords": ["评论区"], "start_sec": 9.8, "end_sec": 13.0, "emotion_or_info": "cta"},
                ],
                13.0,
            )
            pkg21 = S6.run_step6(pdir21, style_id="style_21")
            stickers = [e for e in pkg21["visual_elements"] if e.get("kind") == "indicator_sticker"]
            self.assertTrue(stickers)
            for st in stickers:
                self.assertTrue(st.get("paired_element_id"))
                self.assertIn(st.get("point_dir"), ("left", "right", "up", "down"))
                self.assertTrue(check_bbox_in_safe_zone(st["final_bbox"])[0], st["final_bbox"])

    def test_c2e_style21_tight_headroom_giant_box_avoids_face_cleanly(self) -> None:
        from common import bbox_iou

        tight_face = {"x": 0.3468, "y": 0.1589, "w": 0.3457, "h": 0.1945}
        face_px = {
            "x": int(round(tight_face["x"] * 1080)),
            "y": int(round(tight_face["y"] * 1920)),
            "w": int(round(tight_face["w"] * 1080)),
            "h": int(round(tight_face["h"] * 1920)),
        }
        padded = S6._pad_faces_for_head_avoidance([face_px])
        alt = S6._avoid_faces_for_pkg({"x": 292, "y": 460, "w": 496, "h": 364}, padded, y_min_safe=160)
        self.assertGreaterEqual(alt["y"], 720, alt)
        self.assertLessEqual(alt["y"] + alt["h"], 1120, alt)
        self.assertEqual(bbox_iou(alt, padded[0]), 0.0, alt)
        self.assertTrue(check_bbox_in_safe_zone(alt)[0], alt)

        with tempfile.TemporaryDirectory() as td:
            pdir21 = _make_pipeline(
                Path(td) / "p_s21_tight",
                "style_21",
                [
                    {"id": "s1", "text": "最贵的不是拍摄是把想法讲清楚", "keywords": ["讲清楚"], "start_sec": 0.0, "end_sec": 2.4, "emotion_or_info": "hook"},
                    {"id": "s2", "text": "开头别绕直接抛出核心结论", "keywords": ["核心结论"], "start_sec": 2.4, "end_sec": 6.0, "emotion_or_info": "twist"},
                    {"id": "s3", "text": "评论区聊聊你的真实看法", "keywords": ["评论区"], "start_sec": 6.0, "end_sec": 9.5, "emotion_or_info": "cta"},
                ],
                9.5,
                face_norm=tight_face,
            )
            pkg21 = S6.run_step6(pdir21, style_id="style_21")
            bursts = [e for e in pkg21["visual_elements"] if e.get("kind") == "center_burst_title"]
            self.assertTrue(bursts, pkg21["visual_elements"])
            for b in bursts:
                self.assertEqual(bbox_iou(b["final_bbox"], padded[0]), 0.0, b)


if __name__ == "__main__":
    unittest.main()
