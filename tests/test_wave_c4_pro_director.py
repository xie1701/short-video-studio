"""Wave C C4 回归单测：--pro-director 舞台修复、单人口播镜头调度、store_vibrant 卡片层次与 style_21~24 校准。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from common import ASSETS_DIR, read_json, write_json  # noqa: E402
import director_plan as DP  # noqa: E402
import kinetic_choreographer as KC  # noqa: E402
import run_pipeline as RP  # noqa: E402
import step4_build_edl as S4  # noqa: E402
import step5_subtitles as S5  # noqa: E402
import step6_packaging as S6  # noqa: E402


def _seed_pro_director_pipeline(pdir: Path, style_id: str, *, track: str = "creator") -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    voice = pdir / "voice.mp4"
    voice.touch()
    sents = [
        {"id": "s1", "text": "很多人拍口播不是内容差，而是开场三秒留不住人", "start_sec": 0.0, "end_sec": 3.0,
         "start_frame": 0, "end_frame": 90, "source_media": str(voice), "source_in_sec": 0.0, "source_out_sec": 3.0,
         "keywords": ["口播", "开场三秒"]},
        {"id": "s2", "text": "因为前两秒没动作，所以观众直接划走了", "start_sec": 3.2, "end_sec": 6.4,
         "start_frame": 96, "end_frame": 192, "source_media": str(voice), "source_in_sec": 3.2, "source_out_sec": 6.4,
         "keywords": ["动作"]},
        {"id": "s3", "text": "第一先用动作破冰，第二再用反差句抛出结果", "start_sec": 6.6, "end_sec": 10.0,
         "start_frame": 198, "end_frame": 300, "source_media": str(voice), "source_in_sec": 6.6, "source_out_sec": 10.0,
         "keywords": ["动作破冰", "反差句"]},
    ]
    events = [
        {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"],
         "time_sec": s["start_sec"], "frame": s["start_frame"]}
        for i, s in enumerate(sents)
    ]
    write_json(pdir / "01_manifest.json", {
        "items": [
            {"id": "a1", "role": "a_roll", "normalized_mp4": str(voice), "duration_sec": 12.0, "video_grade": "usable",
             "faces": [{"x": 0.34, "y": 0.22, "w": 0.28, "h": 0.24}]}
        ]
    })
    write_json(pdir / "03_audio_events.json", {
        "locked_duration_sec": 10.0,
        "locked_duration_frames": 300,
        "sentences": sents,
        "events": events,
    })
    write_json(pdir / "01b_composition_profile.json", {
        "step": "01b_composition_profile",
        "primary_stage_mode": "closeup_chest_stage",
        "allow_behind_person": False,
        "theme_hint": "business_editorial" if track == "creator" else "store_vibrant",
        "aroll_profiles": [
            {"media_path": str(voice), "allow_behind_person": False, "safe_center_shift_x": 0.08,
             "face_bbox": {"x": 0.34, "y": 0.22, "w": 0.28, "h": 0.24}}
        ],
    })


class WaveC4ProDirectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_pro_director_enables_step4_step6_without_suppressing_step5_and_avoids_double_caption(self) -> None:
        for sid, track in (("style_01", "store"), ("style_11", "creator")):
            with self.subTest(style_id=sid):
                pdir = self.root / f"pro_{sid}"
                _seed_pro_director_pipeline(pdir, sid, track=track)
                dp_path = RP._maybe_prepare_pro_director_plan(
                    pdir, style_id=sid, pro_director=True, no_v6_director=False, director_plan_path=None,
                )
                self.assertIsNotNone(dp_path)
                dp_doc = read_json(Path(str(dp_path)))
                self.assertTrue(dp_doc.get("native_style_mode"))

                calls = {}

                def _fake_step4(d, **kw):
                    calls["step4"] = kw
                    write_json(d / "04_edl.json", {"clips": [], "style_id": sid, "total_duration_sec": 10.0})
                    return {}

                def _fake_step5(d, **kw):
                    calls["step5"] = kw
                    return S5.run_step5(d, track=kw.get("track", track), template_id=kw.get("template_id"),
                                        enable_v6_director=bool(kw.get("enable_v6_director", False)))

                def _fake_step6(d, **kw):
                    calls["step6"] = kw
                    return S6.run_step6(d, style_id=kw.get("style_id"), no_flower_text=bool(kw.get("no_flower_text")),
                                        no_v6_director=bool(kw.get("no_v6_director")),
                                        enable_v6_director=bool(kw.get("enable_v6_director", False)))

                with mock.patch.object(RP, "_ensure_reedit_compliance_report"), \
                     mock.patch.object(RP, "run_step4", side_effect=_fake_step4), \
                     mock.patch.object(RP, "run_step5", side_effect=_fake_step5), \
                     mock.patch.object(RP, "run_step6", side_effect=_fake_step6), \
                     mock.patch.object(RP, "write_source_review"), \
                     mock.patch.object(RP, "run_step7"), \
                     mock.patch.object(RP, "_enforce_style_lock"), \
                     mock.patch.object(RP, "run_step8"), \
                     mock.patch.object(RP, "run_step9"), \
                     mock.patch.object(RP, "_render_and_verify_only", return_value={"ok": True}):
                    RP.run_visual_to_delivery(
                        pipeline_dir=pdir,
                        track=track,
                        j_cut_frames=0,
                        subtitle_template=sid,
                        lut_name=None,
                        prefer_broll_only=False,
                        benchmark=None,
                        simulate_jy_fail=False,
                        style_id=sid,
                        pro_director=True,
                        director_plan=dp_path,
                    )

                self.assertTrue(calls["step4"].get("enable_v6_director"), "step4 必须收到 enable_v6_director=True")
                self.assertFalse(calls["step5"].get("enable_v6_director"), "native_style_mode 下 step5 不得压制底字幕")
                self.assertTrue(calls["step6"].get("enable_v6_director"), "step6 必须收到 enable_v6_director=True")

                subs = read_json(pdir / "05_subtitles.json")
                self.assertFalse(subs.get("kinetic_stage_suppressed"))
                self.assertTrue(any(not e.get("suppressed") for e in subs.get("entries") or []))

                pkg = read_json(pdir / "06_packaging.json")
                ks = pkg.get("kinetic_stage") or {}
                self.assertTrue(ks.get("enabled"))
                items = ks.get("items") or []
                self.assertFalse(
                    any(it.get("base_caption") or it.get("variant") == "bridge_bar" for it in items),
                    f"开启原生底字幕时禁止再输出 bridge_bar 造成双字幕叠字: {items}",
                )
                fg_cards = [it for it in items if it.get("z_layer", "foreground") == "foreground"]
                self.assertTrue(fg_cards)
                self.assertTrue(
                    all(float(it.get("y_norm", 0.0)) >= -0.34 - 1e-6 for it in fg_cards),
                    f"前景高光卡片必须上抬到 -0.34 以上避让底字幕: {fg_cards}",
                )

    def test_step6_native_style_mode_retains_top_bar_while_non_native_wipes_visual_elements(self) -> None:
        # style_08 带 persistent_top_bar：native_style_mode=True 保留顶栏，native_style_mode=False 清空 visual_elements
        for native_mode in (True, False):
            with self.subTest(native_style_mode=native_mode):
                pdir = self.root / f"ve_{native_mode}"
                _seed_pro_director_pipeline(pdir, "style_08", track="store")
                write_json(pdir / "04_edl.json", {"clips": [], "style_id": "style_08", "total_duration_sec": 10.0})
                S5.run_step5(pdir, track="store", template_id="style_08", enable_v6_director=(not native_mode))
                plan = read_json(pdir / "03b_director_plan.json") if (pdir / "03b_director_plan.json").is_file() else (
                    DP.generate_deterministic_director_plan(read_json(pdir / "03_audio_events.json"), style_id="style_08")
                )
                plan["native_style_mode"] = native_mode
                write_json(pdir / "03b_director_plan.json", plan)
                pkg = S6.run_step6(pdir, style_id="style_08", enable_v6_director=True)
                ve = pkg.get("visual_elements") or []
                if native_mode:
                    self.assertTrue(any(v.get("kind") == "persistent_top_bar" for v in ve), ve)
                else:
                    self.assertEqual(ve, [])

    def test_single_person_talking_head_breathing_cadence_and_structured_cards_and_ken_burns(self) -> None:
        pdir = self.root / "talking_head"
        pdir.mkdir()
        voice = pdir / "voice.mp4"
        voice.touch()
        sents = [
            {"id": "s1", "text": "核心不是设备差，而是没有抓手", "start_sec": 0.0, "end_sec": 2.4,
             "start_frame": 0, "end_frame": 72, "source_media": str(voice), "source_in_sec": 0.0, "source_out_sec": 2.4},
            {"id": "s2", "text": "今天我们把节奏拆开讲清楚", "start_sec": 2.5, "end_sec": 5.3,
             "start_frame": 75, "end_frame": 159, "source_media": str(voice), "source_in_sec": 2.5, "source_out_sec": 5.3},
            {"id": "s3", "text": "只要节奏稳住，就能提升完播率", "start_sec": 5.4, "end_sec": 8.2,
             "start_frame": 162, "end_frame": 246, "source_media": str(voice), "source_in_sec": 5.4, "source_out_sec": 8.2},
            {"id": "s4", "text": "接下来看看实际怎么落地执行", "start_sec": 8.3, "end_sec": 11.2,
             "start_frame": 249, "end_frame": 336, "source_media": str(voice), "source_in_sec": 8.3, "source_out_sec": 11.2},
            {"id": "s5", "text": "第一先定钩子，第二再做画面切分", "start_sec": 11.3, "end_sec": 14.5,
             "start_frame": 339, "end_frame": 435, "source_media": str(voice), "source_in_sec": 11.3, "source_out_sec": 14.5},
            {"id": "s6", "text": "最后记得把结尾总结收住", "start_sec": 14.6, "end_sec": 17.6,
             "start_frame": 438, "end_frame": 528, "source_media": str(voice), "source_in_sec": 14.6, "source_out_sec": 17.6},
        ]
        audio = {
            "locked_duration_sec": 17.6,
            "locked_duration_frames": 528,
            "sentences": sents,
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "sentence_id": s["id"],
                 "time_sec": s["start_sec"], "frame": s["start_frame"]}
                for i, s in enumerate(sents)
            ],
        }
        plan = DP.generate_deterministic_director_plan(audio, style_id="style_11")
        acts = plan["acts"]
        prims = [a["primitive"] for a in acts]
        self.assertIn("concept_split_card", prims)
        self.assertIn("framework_pillar", prims)
        self.assertTrue(
            any(p in ("semantic_diagram_card", "negation_strike", "concept_split_card") for p in prims),
            prims,
        )
        # 连续两个长于 1.6s 的单人口播幕不得连着 steady_hold
        for a, b in zip(acts, acts[1:]):
            self.assertFalse(
                a["camera_intent"] == "steady_hold" and b["camera_intent"] == "steady_hold",
                f"单人口播出现连续 steady_hold: {a['act_id']} -> {b['act_id']}",
            )

        # 验证 step4 _apply_director_cameras 对 steady_hold > 2.4s 补防静止微缓推 ken_burns
        clips = [{
            "clip_id": "clip_001", "track_role": "a_roll", "media_path": str(voice),
            "timeline_in_sec": 0.0, "timeline_out_sec": 3.0, "duration_sec": 3.0,
        }]
        S4._apply_director_cameras(
            clips,
            [{"act_id": "act_01", "start_sec": 0.0, "end_sec": 3.0, "camera_intent": "steady_hold"}],
            {str(voice): {}},
            allow_punch=False,
        )
        self.assertIsNotNone(clips[0]["ken_burns"])
        self.assertEqual(clips[0]["ken_burns"]["reason"], "单人口播防静止微缓推")
        self.assertGreater(clips[0]["ken_burns"]["zoom_end"], clips[0]["ken_burns"]["zoom_start"])

    def test_store_vibrant_prioritizes_director_structured_cards_over_legacy_stage(self) -> None:
        pdir = self.root / "store_cards"
        _seed_pro_director_pipeline(pdir, "style_01", track="store")
        audio = read_json(pdir / "03_audio_events.json")
        # 构造 store_vibrant 总谱，包含 framework_pillar 与 concept_split_card
        acts = [
            {
                "act_id": "act_01", "sentence_ids": ["s1"], "dramatic_role": "twist",
                "emotion_intensity": 0.9, "primitive": "concept_split_card",
                "visual_copy": {"headline": "开场留人", "items": ["✕ 内容差", "✓ 留住人"], "accent_token": "留住人", "footnote": ""},
                "camera_intent": "side_shift_card", "broll_policy": "lock_aroll", "sfx_budget": 1,
            },
            {
                "act_id": "act_02", "sentence_ids": ["s2"], "dramatic_role": "setup",
                "emotion_intensity": 0.2, "primitive": "clean_breath",
                "visual_copy": {"headline": "", "items": [], "accent_token": "", "footnote": ""},
                "camera_intent": "slow_pull_115", "broll_policy": "lock_aroll", "sfx_budget": 0,
            },
            {
                "act_id": "act_03", "sentence_ids": ["s3"], "dramatic_role": "framework",
                "emotion_intensity": 0.8, "primitive": "framework_pillar",
                "visual_copy": {"headline": "破冰步骤", "items": ["第一先用动作", "第二抛出结果"], "accent_token": "", "footnote": ""},
                "camera_intent": "slow_push_115", "broll_policy": "lock_aroll", "sfx_budget": 1,
            },
        ]
        plan = {
            "step": "03b_director_plan",
            "source": "agent",
            "style_id": "style_01",
            "native_style_mode": True,
            "theme_profile": "store_vibrant",
            "acts": acts,
            "music_cues": [],
        }
        stage = KC.plan_kinetic_stage(
            audio, style_id="style_01", pipeline_dir=pdir, director_plan=plan, enable_v6_director=True,
        )
        items = stage.get("items") or []
        variants = {it.get("variant") for it in items}
        prims = {it.get("anim_style_v6") for it in items}
        self.assertIn("concept_card", variants, items)
        self.assertIn("concept_split_card", prims, items)
        self.assertIn("framework_pillar", prims, items)

    def test_style_21_to_24_broll_target_ratio_calibrated_85_to_100_percent(self) -> None:
        lib = read_json(ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json")
        by_id = {s["style_id"]: s for s in lib["styles"]}
        for sid in ("style_21", "style_22", "style_23", "style_24"):
            entry = by_id[sid]
            tgt = float(entry["broll_overlay_ratio_target"])
            tp_tgt = float(entry["transition_and_packaging"]["broll_overlay_ratio_target"])
            band = entry["broll_target_band_pct"]
            self.assertGreaterEqual(tgt, 0.85, sid)
            self.assertLessEqual(tgt, 1.00, sid)
            self.assertAlmostEqual(tgt, tp_tgt, places=3, msg=sid)
            self.assertGreaterEqual(tgt * 100.0, band[0], sid)
            self.assertLessEqual(tgt * 100.0, band[1], sid)

    def test_style_02_ending_complete_no_top_safe_y_unbound_error(self) -> None:
        pdir = self.root / "s02_ending"
        _seed_pro_director_pipeline(pdir, "style_02", track="creator")
        # 末句不带 CTA 且非 business_editorial，触发 step6_packaging 片尾补卡路径读取 top_safe_y
        ae = read_json(pdir / "03_audio_events.json")
        ae["sentences"][-1]["text"] = "今天讲到这里，你可以再想想看"
        write_json(pdir / "03_audio_events.json", ae)
        write_json(pdir / "04_edl.json", {"clips": [], "style_id": "style_02", "fps": 30, "total_duration_sec": 10.0})
        write_json(pdir / "02_transcript.json", {
            "segments": [{"text": s["text"], "start_sec": s["start_sec"], "end_sec": s["end_sec"]} for s in ae["sentences"]]
        })
        S5.run_step5(pdir, track="creator", template_id="style_02", enable_v6_director=True)
        plan = DP.generate_deterministic_director_plan(ae, style_id="style_02")
        plan["native_style_mode"] = False
        plan["theme_profile"] = "style_02_unified"
        write_json(pdir / "03b_director_plan.json", plan)
        pkg = S6.run_step6(pdir, style_id="style_02", enable_v6_director=True)
        ending = pkg.get("ending_analysis") or {}
        self.assertNotIn("UnboundLocalError", str(ending.get("reason") or ""))
        self.assertNotIn("top_safe_y", str(ending.get("reason") or ""))

    def test_pro_director_foreground_strictly_above_y1140_high_coverage_and_0ms_sfx(self) -> None:
        import independent_verifier as IV
        import qa_inspector as QA

        for sid, track in (("style_11", "creator"), ("style_01", "store")):
            with self.subTest(style_id=sid):
                pdir = self.root / f"pd_qa_{sid}"
                _seed_pro_director_pipeline(pdir, sid, track=track)
                write_json(pdir / "04_edl.json", {
                    "clips": [{
                        "clip_id": "c1", "track_role": "a_roll", "media_path": str(pdir / "voice.mp4"),
                        "source_in_sec": 0.0, "source_out_sec": 10.0,
                        "timeline_in_sec": 0.0, "timeline_out_sec": 10.0,
                        "timeline_in_frame": 0, "timeline_out_frame": 300,
                        "duration_sec": 10.0,
                    }],
                    "style_id": sid, "fps": 30, "total_duration_sec": 10.0, "total_frames": 300,
                })
                S5.run_step5(pdir, track=track, template_id=sid, enable_v6_director=False)
                plan = DP.generate_deterministic_director_plan(
                    read_json(pdir / "03_audio_events.json"),
                    style_id=sid,
                    composition_profile=read_json(pdir / "01b_composition_profile.json"),
                    pipeline_dir=pdir,
                )
                plan["native_style_mode"] = True
                write_json(pdir / "03b_director_plan.json", plan)
                pkg = S6.run_step6(pdir, style_id=sid, enable_v6_director=True)
                ks = pkg.get("kinetic_stage") or {}
                items = ks.get("items") or []
                self.assertTrue(items)
                self.assertFalse(any(it.get("base_caption") or it.get("variant") == "bridge_bar" for it in items))
                for it in items:
                    if it.get("z_layer", "foreground") != "foreground":
                        continue
                    self.assertGreaterEqual(float(it["y_norm"]), -0.04 - 1e-6, it)
                    self.assertLessEqual(int(it["center_px"][1]), 1000, it)
                    if it.get("variant") in ("concept_card", "semantic_diagram_card"):
                        self.assertGreaterEqual(float(it["y_norm"]), 0.02 - 1e-6, it)
                        self.assertLessEqual(int(it["center_px"][1]), 945, it)

                ks_by_id = {str(it.get("id")): it for it in items if it.get("id")}
                for cue in pkg.get("sfx_cues") or []:
                    eid = str(cue.get("event_id") or "")
                    if eid in ks_by_id:
                        err_ms = abs(float(cue["time_sec"]) - float(ks_by_id[eid]["start_sec"])) * 1000.0
                        self.assertLessEqual(err_ms, 1.0, cue)

                vpath = pdir / "out.mp4"
                vpath.write_bytes(b"0")
                with mock.patch.object(
                    QA, "ffprobe_media",
                    return_value={
                        "format": {"duration": "10.0"},
                        "streams": [
                            {"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1", "duration": "10.0"},
                            {"codec_type": "audio", "duration": "10.0"},
                        ],
                    },
                ), \
                     mock.patch.object(QA, "detect_black_intervals", return_value=("PASS", [])), \
                     mock.patch.object(QA, "evaluate_cut_boundary_cleanliness", return_value=QA._mk_check("cut_boundary_clean", "切点干净", "PASS", "ok", "ok")), \
                     mock.patch.object(IV, "extract_audio_context_once", return_value={"r128": {"integrated_lufs": -14.0, "true_peak_dbtp": -1.5}, "long_silences": []}), \
                     mock.patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
                    rep = QA.inspect_video(pdir, vpath, export_mode="mp4")
                    by_id = {c["id"]: c for c in rep["checks"]}
                    self.assertEqual(by_id["kinetic_stage_sync"]["status"], "PASS", by_id["kinetic_stage_sync"])
                    self.assertEqual(by_id["double_caption_overlap"]["status"], "PASS", by_id["double_caption_overlap"])

                    # 若人为把卡片压回 y_norm=-0.34 (y=1286px 撞底字幕)，double_caption_overlap 必须拦截 FAIL
                    pkg_bad = json.loads(json.dumps(pkg))
                    for it in pkg_bad["kinetic_stage"]["items"]:
                        if it.get("z_layer", "foreground") == "foreground":
                            it["y_norm"] = -0.34
                            it["center_px"] = [540, 1286]
                    write_json(pdir / "06_packaging.json", pkg_bad)
                    rep_bad = QA.inspect_video(pdir, vpath, export_mode="mp4")
                    bad_by_id = {c["id"]: c for c in rep_bad["checks"]}
                    self.assertEqual(bad_by_id["double_caption_overlap"]["status"], "FAIL", bad_by_id["double_caption_overlap"])

    def test_semantic_diagram_card_and_concept_split_card_never_start_empty(self) -> None:
        import render_template_overlays as RTO

        words_late = [
            {"word": "这", "start_sec": 0.1, "end_sec": 0.3},
            {"word": "样", "start_sec": 0.3, "end_sec": 0.5},
            {"word": "做", "start_sec": 0.5, "end_sec": 0.8},
            {"word": "之", "start_sec": 0.8, "end_sec": 1.0},
            {"word": "后", "start_sec": 1.0, "end_sec": 1.2},
            {"word": "效", "start_sec": 2.55, "end_sec": 2.75},
            {"word": "果", "start_sec": 2.75, "end_sec": 2.95},
            {"word": "才", "start_sec": 2.95, "end_sec": 3.1},
            {"word": "好", "start_sec": 3.1, "end_sec": 3.2},
        ]
        sent = {"id": "s1", "text": "这样做之后效果才好", "start_sec": 0.0, "end_sec": 3.2, "words": words_late}
        comp = {"allow_behind_person": False, "safe_center_shift_x": 0.0}
        act_diag = {
            "act_id": "act_diag", "group_id": "g_diag", "start_sec": 0.0, "end_sec": 3.2,
            "primitive": "semantic_diagram_card", "camera_intent": "steady_hold", "side_shift_x": 0.0,
            "visual_copy": {"headline": "效果", "items": ["这样做"], "accent_token": "效果"},
        }
        items_diag = KC._director_items(act_diag, [sent], comp, 1, "business_editorial", 30)
        self.assertEqual(len(items_diag), 1)
        bo_d = items_diag[0]["beat_offsets"]
        self.assertLessEqual(bo_d["nodes"][0], 0.12, bo_d)
        # 在 t=0.22s 时节点 0 已有可见不透明度，绝不出现 2.55s 黑底空框
        layout = RTO._semantic_diagram_layout(
            items_diag[0], RTO.find_commercial_font(), RTO.kinetic_item_paint(items_diag[0]), 3.2,
        )
        self.assertIsNotNone(layout)
        st_early = RTO._element_frame_state(layout, 0.22)
        self.assertGreater(st_early["layers"]["node_0"]["alpha"], 0.7, st_early["layers"])

        act_split = {
            "act_id": "act_split", "group_id": "g_split", "start_sec": 0.0, "end_sec": 3.2,
            "primitive": "concept_split_card", "camera_intent": "steady_hold", "side_shift_x": 0.0,
            "visual_copy": {"headline": "", "items": ["效果", "这样做"], "accent_token": ""},
        }
        items_split = KC._director_items(act_split, [sent], comp, 2, "business_editorial", 30)
        self.assertEqual(len(items_split), 1)
        self.assertLessEqual(items_split[0]["beat_offsets"]["left"], 0.16, items_split[0]["beat_offsets"])

    def test_step5_protects_qian_3_miao_even_when_3_miao_is_keyword(self) -> None:
        txt = "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走？"
        words = []
        t = 0.2
        for ch in "为什么别人拍口播前3秒就能把人留住你的视频一滑就走":
            words.append({"word": ch, "start_sec": round(t, 3), "end_sec": round(t + 0.14, 3), "is_keyword": ch in "3秒"})
            t += 0.15
        sent = {
            "id": "s1", "text": txt, "start_sec": 0.2, "end_sec": round(t, 3),
            "keywords": ["3秒", "口播"], "display_keywords": ["3秒", "口播"], "words": words,
        }
        chunks = S5.split_sentence_into_chunks(sent)
        joined_texts = [c["text"] for c in chunks]
        self.assertTrue(any("前3秒" in ct for ct in joined_texts), f"前3秒被腰斩: {joined_texts}")

    def test_step2_keywords_no_chopped_fragments_and_anadiplosis_clean(self) -> None:
        import qa_inspector as QA
        import step2_transcribe as S2

        bad_frags = {"法讲清楚", "口播前秒", "人留住", "是拍摄是", "备不够贵", "满不如先", "序存下来"}
        samples = [
            "最贵的不是拍摄是把想法讲清楚",
            "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走？",
            "最常见的问题不是设备不够贵，而是开口前两秒还在客套寒暄。",
            "与其把特效加满不如先把一句没有用的废话删干净",
            "把这套三步顺序存下来，下次开拍前照着核对一遍。",
        ]
        for line in samples:
            kws = S2.extract_auto_keywords(line)
            self.assertFalse(any(k in bad_frags for k in kws), f"切出破词 {kws} <- {line}")
            if "前3秒" in line:
                self.assertIn("前3秒", kws)

        # 顶真修辞应放行，真实残句重拍仍必须拦截
        ana = QA.scan_residual_repeats([
            {"start_sec": 58.7, "text": "别等一个完美的版本才开始"},
            {"start_sec": 61.0, "text": "完美的版本不会来"},
        ])
        self.assertTrue(ana["clean"], ana)

        # 跨句排比递进（同5字句首 + 不同谓语续写）放行，长句重叠或句内口吃仍拦截
        para = QA.scan_residual_repeats([
            {"start_sec": 47.0, "text": "一定会有人踩坑的"},
            {"start_sec": 49.0, "text": "一定会有人走弯路我们试过"},
        ])
        self.assertTrue(para["clean"], para)

        long_overlap = QA.scan_residual_repeats([
            {"start_sec": 1.0, "text": "一定会有人踩这个坑的"},
            {"start_sec": 2.5, "text": "一定会有人踩这个大坑"},
        ])
        self.assertFalse(long_overlap["clean"], long_overlap)

        retake = QA.scan_residual_repeats([
            {"start_sec": 0.2, "text": "地图上"},
            {"start_sec": 1.0, "text": "地图上看起来一模一样"},
            {"start_sec": 3.5, "text": "看起来一模一样但真实差距很大"},
        ])
        self.assertFalse(retake["clean"], retake)

    def test_inventory_md_humanizes_broll_filenames_zero_meta_leaks(self) -> None:
        from common import DELIVERABLE_META_RE
        import inventory_media as IM

        clips = [
            {
                "filename": "broll_charcoal_fire.mp4",
                "duration_sec": 5.0,
                "width": 1080,
                "height": 1920,
                "color_meta": {"is_hdr": False},
                "is_vfr": False,
                "best_in_sec": 1.2,
                "sharpness_score": 800.0,
                "stability_score": 0.85,
                "faces": [],
                "suggested_role": "b_roll_candidate",
                "video_grade": "usable",
                "quality": {"exposure": "dark", "avg_luma": 42.0},
                "scene_tags_zh": ["炭火细节"],
                "semantic_tags": ["炭火细节"],
                "ocr_texts": [],
                "description": "炭火慢烤细节",
                "issues": ["画面整体偏暗，后期调色会自动提亮"],
                "shot_scale": "closeup",
                "camera_motion": "static",
                "action_apex": False,
            },
            {
                "filename": "code_broll_cost_chart.mp4",
                "duration_sec": 3.0,
                "width": 1080,
                "height": 1920,
                "color_meta": {"is_hdr": False},
                "is_vfr": False,
                "best_in_sec": 0.8,
                "sharpness_score": 1500.0,
                "stability_score": 1.0,
                "faces": [],
                "suggested_role": "b_roll_candidate",
                "video_grade": "usable",
                "quality": {"exposure": "normal", "avg_luma": 130.0},
                "scene_tags_zh": ["成本图解"],
                "semantic_tags": ["成本图解"],
                "ocr_texts": [],
                "description": "成本对比图解",
                "issues": [],
                "shot_scale": "medium",
                "camera_motion": "static",
                "action_apex": False,
            },
        ]
        rec = IM.recommend_angle(clips, "creator")
        md = IM.render_markdown_summary({
            "clip_count": len(clips),
            "clips": clips,
            "untagged_broll": [],
            "recommendation": rec,
        })
        self.assertEqual(DELIVERABLE_META_RE.findall(md), [], md)
        self.assertEqual(clips[0]["filename"], "broll_charcoal_fire.mp4")

    def test_enforce_foreground_safe_y_staggers_concurrent_overlapping_items_zero_overlap(self) -> None:
        import qa_inspector as QA

        # 同幕 negation_strike（原本 -0.25 与 -0.35）以及跨幕重叠项同时被 min_y=-0.04 钳位，必须自动纵向错位
        items = [
            {
                "id": "ks_v6_02_01", "group_id": "v6_02", "act_id": "act_02",
                "variant": "hero_lime", "text_or_asset": "把想法讲清楚", "z_layer": "foreground",
                "start_sec": 1.41, "end_sec": 4.75, "x_norm": 0.0, "y_norm": -0.25, "center_px": [540, 1200],
                "track_lane": 1,
            },
            {
                "id": "ks_v6_02_02", "group_id": "v6_02", "act_id": "act_02",
                "variant": "negation_line", "text_or_asset": "✕ 不是拍摄", "z_layer": "foreground",
                "start_sec": 2.13, "end_sec": 4.75, "x_norm": 0.0, "y_norm": -0.35, "center_px": [540, 1296],
                "track_lane": 2,
            },
            {
                "id": "ks_v6_03_01", "group_id": "v6_03", "act_id": "act_03",
                "variant": "hero_white", "text_or_asset": "核心方法", "z_layer": "foreground",
                "start_sec": 4.40, "end_sec": 6.20, "x_norm": 0.35, "y_norm": -0.30, "center_px": [729, 1248],
                "track_lane": 1,
            },
        ]
        KC.enforce_foreground_safe_y(items, min_y=-0.04, card_min_y=0.02)
        for it in items:
            self.assertGreaterEqual(float(it["y_norm"]), -0.04 - 1e-6, it)
            self.assertLessEqual(int(it["center_px"][1]), 1000, it)
            self.assertGreaterEqual(int(it["center_px"][1]), 260, it)
        self.assertGreaterEqual(abs(items[0]["y_norm"] - items[1]["y_norm"]), 0.16, items[:2])
        self.assertGreaterEqual(abs(items[0]["y_norm"] - items[2]["y_norm"]), 0.14, items)
        self.assertGreaterEqual(abs(items[1]["y_norm"] - items[2]["y_norm"]), 0.14, items)

        pdir = self.root / "overlap_qa"
        _seed_pro_director_pipeline(pdir, "style_11", track="creator")
        write_json(pdir / "04_edl.json", {
            "clips": [{
                "clip_id": "c1", "track_role": "a_roll", "media_path": str(pdir / "voice.mp4"),
                "source_in_sec": 0.0, "source_out_sec": 10.0,
                "timeline_in_sec": 0.0, "timeline_out_sec": 10.0,
                "timeline_in_frame": 0, "timeline_out_frame": 300,
                "duration_sec": 10.0,
            }],
            "style_id": "style_11", "fps": 30, "total_duration_sec": 10.0, "total_frames": 300,
        })
        S5.run_step5(pdir, track="creator", template_id="style_11", enable_v6_director=False)
        plan = DP.generate_deterministic_director_plan(
            read_json(pdir / "03_audio_events.json"),
            style_id="style_11",
            composition_profile=read_json(pdir / "01b_composition_profile.json"),
            pipeline_dir=pdir,
        )
        plan["native_style_mode"] = True
        write_json(pdir / "03b_director_plan.json", plan)
        pkg = S6.run_step6(pdir, style_id="style_11", enable_v6_director=True)
        pkg["kinetic_stage"]["items"] = items
        write_json(pdir / "06_packaging.json", pkg)

        import independent_verifier as IV
        vpath = pdir / "out.mp4"
        vpath.write_bytes(b"0")
        with mock.patch.object(
            QA, "ffprobe_media",
            return_value={
                "format": {"duration": "10.0"},
                "streams": [
                    {"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1", "duration": "10.0"},
                    {"codec_type": "audio", "duration": "10.0"},
                ],
            },
        ), \
             mock.patch.object(QA, "detect_black_intervals", return_value=("PASS", [])), \
             mock.patch.object(QA, "evaluate_cut_boundary_cleanliness", return_value=QA._mk_check("cut_boundary_clean", "切点干净", "PASS", "ok", "ok")), \
             mock.patch.object(IV, "extract_audio_context_once", return_value={"r128": {"integrated_lufs": -14.0, "true_peak_dbtp": -1.5}, "long_silences": []}), \
             mock.patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
            rep = QA.inspect_video(pdir, vpath, export_mode="mp4")
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(by_id["overlay_cross_act_overlap"]["status"], "PASS", by_id["overlay_cross_act_overlap"])

    def test_style11_wcag_accessible_pill_and_pro_director_native_subtitle_patch(self) -> None:
        from common import contrast_ratio, hex_to_rgba, load_subtitle_templates, resolve_render_subtitle_template
        import render_template_overlays as RTO
        import style_visual_truth as SVT

        dna11 = KC.get_style_dna("style_11")
        self.assertIsNotNone(dna11)
        pal11 = dna11["palette"]
        bg_rgb = hex_to_rgba(pal11["pill_bg"])[:3]
        self.assertGreaterEqual(contrast_ratio(hex_to_rgba(pal11["lime"])[:3], bg_rgb), 4.5, pal11)
        self.assertGreaterEqual(contrast_ratio(hex_to_rgba(pal11["red"])[:3], bg_rgb), 4.5, pal11)

        paint = RTO.kinetic_item_paint({
            "variant": "hero_lime",
            "theme_profile": "business_editorial",
            "style_id": "style_11",
            "style_palette": pal11,
        })
        self.assertIsNotNone(paint)
        self.assertGreaterEqual(
            contrast_ratio(hex_to_rgba(paint["fg_hex"])[:3], hex_to_rgba(paint["bg_hex"])[:3]),
            4.5,
            paint,
        )

        # 单一视觉真源契约（Wave 0）：已彻底废除 truth_subtitle_patch 旁路覆写，
        # --pro-director 原生底字幕激活时，resolve_render_subtitle_template 与 subs["template_config"] / templates["style_11"] 100% 一致
        pdir = self.root / "s11_patch"
        _seed_pro_director_pipeline(pdir, "style_11", track="creator")
        write_json(pdir / "04_edl.json", {
            "clips": [{
                "clip_id": "c1", "track_role": "a_roll", "media_path": str(pdir / "voice.mp4"),
                "source_in_sec": 0.0, "source_out_sec": 10.0,
                "timeline_in_sec": 0.0, "timeline_out_sec": 10.0,
                "timeline_in_frame": 0, "timeline_out_frame": 300,
                "duration_sec": 10.0,
            }],
            "style_id": "style_11", "fps": 30, "total_duration_sec": 10.0, "total_frames": 300,
        })
        subs = S5.run_step5(pdir, track="creator", template_id="style_11", enable_v6_director=False)
        plan = DP.generate_deterministic_director_plan(
            read_json(pdir / "03_audio_events.json"),
            style_id="style_11",
            composition_profile=read_json(pdir / "01b_composition_profile.json"),
            pipeline_dir=pdir,
        )
        plan["native_style_mode"] = True
        write_json(pdir / "03b_director_plan.json", plan)
        pkg = S6.run_step6(pdir, style_id="style_11", enable_v6_director=True)
        templates = load_subtitle_templates()
        self.assertEqual(dict(SVT.get_visual_truth("style_11").get("subtitle_patch") or {}), {})
        self.assertNotIn("truth_subtitle_patch", subs)
        tpl = resolve_render_subtitle_template(subs, pkg, templates, "style_11", exact_dur=10.0)
        self.assertEqual(tpl, subs["template_config"])
        self.assertEqual(tpl["keyword_color"], templates["style_11"]["keyword_color"], tpl)
        self.assertEqual(int(tpl.get("stroke_width") or 0), 0, tpl)


if __name__ == "__main__":
    unittest.main()
