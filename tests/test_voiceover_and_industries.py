"""原生独立纯音频配音端到端支持 + 12 大常用线下门店行业覆盖单测。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "short-video-studio" / "scripts"))

from common import AUDIO_EXTS, DELIVERABLE_META_RE, is_voiceover_audio_file, maybe_reexec_in_venv, read_json, write_json

maybe_reexec_in_venv()


class StandaloneVoiceoverAndIndustriesTests(unittest.TestCase):
    """验证：独立纯音频配音免外壳视频端到端走通 + 12 类常见线下实体门店全覆盖零黑话。"""

    def test_is_voiceover_audio_file_filters_bgm_and_sfx(self):
        self.assertIn(".mp3", AUDIO_EXTS)
        self.assertIn(".m4a", AUDIO_EXTS)
        self.assertTrue(is_voiceover_audio_file(Path("/tmp/素材/老板娘配音录音.mp3")))
        self.assertTrue(is_voiceover_audio_file(Path("/tmp/素材/voiceover_01.m4a")))
        self.assertFalse(is_voiceover_audio_file(Path("/tmp/素材/bgm_piano.mp3")))
        self.assertFalse(is_voiceover_audio_file(Path("/tmp/素材/背景音乐_轻快.wav")))
        self.assertFalse(is_voiceover_audio_file(Path("/tmp/素材/sfx/whoosh.wav")))
        self.assertFalse(is_voiceover_audio_file(Path("/tmp/素材/IMG_1001.MOV")))

    def test_inventory_step1_step2_step4_native_voiceover_audio_end_to_end(self):
        from inventory_media import build_shot_log_dict, inventory_directory
        from step1_normalize import run_step1
        from step2_transcribe import run_step2
        from step3_lock_audio import run_step3
        from step4_build_edl import run_step4

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            raw_dir = root / "raw"
            raw_dir.mkdir()
            pipe_dir = root / "pipeline"
            pipe_dir.mkdir()

            # 1) 生成 1 条独立纯音频配音 + 1 条故意混放的 BGM 干扰音频 + 2 条带清晰纹理和现场底声的实拍视频
            vo_mp3 = raw_dir / "店长配音录音.mp3"
            bgm_mp3 = raw_dir / "background_bgm.mp3"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3.2",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=0.6",
                "-f", "lavfi", "-i", "sine=frequency=580:duration=3.2",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
                "-map", "[a]", "-c:a", "libmp3lame", "-b:a", "128k", str(vo_mp3),
            ], check=True)
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                "-i", "sine=frequency=220:duration=4.5",
                "-c:a", "libmp3lame", "-b:a", "128k", str(bgm_mp3),
            ], check=True)

            b1 = raw_dir / "IMG_2001.MOV"
            b2 = raw_dir / "IMG_2002.MOV"
            for vid, src_filter in (
                (b1, "testsrc2=size=540x960:rate=30:duration=6.0"),
                (b2, "smptebars=size=540x960:rate=30:duration=6.0"),
            ):
                subprocess.run([
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", src_filter,
                    "-f", "lavfi", "-i", "sine=frequency=500:duration=6.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(vid),
                ], check=True)

            write_json(pipe_dir / "00_visual_index.json", {
                "clips": [
                    {
                        "filename": "IMG_2001.MOV",
                        "semantic_tags": ["红毯", "横幅", "展厅"],
                        "description": "家居展厅门口铺红毯挂横幅迎宾实拍",
                        "source": "agent_frames",
                        "visual_indexed": True,
                    },
                    {
                        "filename": "IMG_2002.MOV",
                        "semantic_tags": ["沙发", "面料", "体验"],
                        "description": "客户在展厅真皮沙发旁伸手触摸面料",
                        "source": "agent_frames",
                        "visual_indexed": True,
                    },
                ]
            })

            # 2) 盘点：独立配音入主声音、BGM 被屏蔽、带音频实拍自动分流为 b_roll_candidate
            inv = inventory_directory(
                raw_dir, "store",
                visual_index_path=pipe_dir / "00_visual_index.json",
            )
            write_json(pipe_dir / "00_inventory.json", inv)
            write_json(pipe_dir / "00_shot_log.json", build_shot_log_dict(inv))

            filenames = {c["filename"] for c in inv["clips"]}
            self.assertIn("店长配音录音.mp3", filenames)
            self.assertNotIn("background_bgm.mp3", filenames)
            vo_clip = next(c for c in inv["clips"] if c["filename"] == "店长配音录音.mp3")
            self.assertEqual(vo_clip["media_type"], "audio_voiceover")
            self.assertEqual(vo_clip["suggested_role"], "a_roll_candidate")
            self.assertEqual(vo_clip["video_grade"], "audio_only")
            for vname in ("IMG_2001.MOV", "IMG_2002.MOV"):
                vc = next(c for c in inv["clips"] if c["filename"] == vname)
                self.assertEqual(vc["suggested_role"], "b_roll_candidate")

            # 3) Step 1：纯音频转 48kHz WAV 且 normalized_mp4=None；现场视频全部规整为 b_roll
            mf = run_step1([raw_dir], pipe_dir)
            ar_items = [it for it in mf["items"] if it["role"] == "a_roll"]
            br_items = [it for it in mf["items"] if it["role"] == "b_roll"]
            self.assertEqual(len(ar_items), 1)
            self.assertEqual(len(br_items), 2)
            self.assertEqual(ar_items[0]["media_type"], "audio_only")
            self.assertIsNone(ar_items[0]["normalized_mp4"])
            self.assertTrue(Path(ar_items[0]["normalized_wav"]).is_file())

            # 4) Step 2 + Step 3 + Step 4：用脚本对齐独立配音，且不传 --prefer-broll-only 自动全铺实拍画面
            script_p = root / "script.json"
            write_json(script_p, {
                "sentences": [
                    {"text": "红毯从门口铺进来横幅挂一整排"},
                    {"text": "顾客一张沙发地坐一块面料地摸"},
                ]
            })
            old_env = os.environ.get("SVS_LOCAL_ASSETS_DIR")
            with tempfile.TemporaryDirectory() as empty_assets:
                os.environ["SVS_LOCAL_ASSETS_DIR"] = empty_assets
                try:
                    tr = run_step2(pipe_dir, track="store", script_json_path=script_p)
                    self.assertEqual(tr["source_type"] != "tts", True)
                    self.assertTrue(all(s["source_video_grade"] == "audio_only" for s in tr["segments"]))
                    run_step3(pipe_dir, track="store")
                    edl = run_step4(
                        pipe_dir,
                        track="store",
                        style_id="style_23",
                        edit_profile="documentary",
                        enforce_broll_gate=True,
                    )
                finally:
                    if old_env is None:
                        os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)
                    else:
                        os.environ["SVS_LOCAL_ASSETS_DIR"] = old_env

            self.assertGreaterEqual(len(edl["clips"]), 2)
            self.assertTrue(all(c["track_role"] == "b_roll" for c in edl["clips"]))
            self.assertTrue(all(c["audio_only_masked"] for c in edl["clips"]))
            self.assertTrue(all(Path(c["media_path"]).is_file() for c in edl["clips"]))
            self.assertTrue(edl["broll_semantic"]["gate"]["pass"], edl["broll_semantic"])

    def test_12_offline_industries_in_calendar_and_shot_card_zero_jargon(self):
        from generate_shot_card import DEFAULT_SHOTS, INDUSTRY_CHECKLISTS, generate_shot_card
        from plan_account_calendar import INDUSTRY_DEFAULTS, build_4w_calendar, build_account_positioning, find_jargon_hits

        expected_12 = {
            "general", "catering", "coffee_bakery", "home_furnishing", "auto_repair",
            "beauty_salon", "retail_apparel", "fitness_sports", "pet_service",
            "medical_clinic", "education_art", "local_lifestyle",
        }
        self.assertEqual(set(INDUSTRY_DEFAULTS.keys()), expected_12)
        self.assertEqual(set(INDUSTRY_CHECKLISTS.keys()), expected_12)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for ind in sorted(expected_12):
                ind_dir = base / ind
                pos = build_account_positioning(ind_dir, track="store", industry=ind)
                self.assertEqual(pos["industry"], ind)
                cal = build_4w_calendar(ind_dir, track="store", stage=1, industry=ind, per_week=3)
                self.assertEqual(len(cal["items"]), 12)
                card_md = base / f"card_{ind}.md"
                generate_shot_card(card_md, cal["items"][0]["title"], "store", DEFAULT_SHOTS, industry=ind)
                txt = card_md.read_text(encoding="utf-8")
                self.assertEqual(find_jargon_hits(txt), [], f"{ind} card leaked jargon")
                self.assertIsNone(DELIVERABLE_META_RE.search(txt), f"{ind} card leaked meta regex")
                for row in cal["items"]:
                    self.assertEqual(find_jargon_hits(row["title"]), [], f"{ind} title leaked jargon")
                    self.assertEqual(find_jargon_hits(row["one_sentence_event"]), [], f"{ind} event leaked jargon")


class EndingAndCoverPolishTests(unittest.TestCase):
    """回归：实体店自然到店邀约收尾识别 + 封面断词/虚词清理 + 门面定场优先选帧。"""

    def test_ending_plan_recognizes_natural_store_invitation(self):
        import ending_plan as EP

        # 末两句为极短品牌落款，前面刚说过地址与到店泡茶邀约 -> 必须判为已收住，不硬插无关尾卡
        segs_natural = [
            {"text": "开了十年社区门店"},
            {"text": "中山大道三楼门一直开着想了解的来坐坐"},
            {"text": "我给你们泡茶"},
            {"text": "春和堂"},
            {"text": "随时来坐坐"},
        ]
        plan = EP.analyze_ending(segs_natural, profile={"store_name": "春和堂", "city": "珠海", "main_service": "茶叶"})
        self.assertEqual(plan["verdict"], "closed")
        self.assertTrue(plan["has_cta"])
        self.assertFalse(plan["needs_operator_line"])

        # 干巴巴停在事实陈述 -> 仍需标记缺少转化收尾
        segs_dry = [
            {"text": "开了十年社区门店"},
            {"text": "今天备料花了四小时"},
            {"text": "这个方案就这样"},
        ]
        dry_plan = EP.analyze_ending(segs_dry, profile={"store_name": "春和堂", "city": "珠海", "main_service": "茶叶"})
        self.assertIn(dry_plan["verdict"], ("soft", "none"))
        self.assertFalse(dry_plan["has_cta"])
        self.assertTrue(dry_plan["needs_operator_line"])

    def test_step9_cover_trim_keywords_and_hero_scene_bonus(self):
        import step9_title_cover as S9

        # 1) 时间状语开头 + 数字结尾绝不截成半截数词“来了一”
        trimmed_visit = S9._semantic_phrase_trim("今天上午店里来了一屋子人", 9)
        self.assertEqual(trimmed_visit, "店里来了一屋子人")
        self.assertFalse(trimmed_visit.endswith("一"))

        trimmed_carpet = S9._semantic_phrase_trim("门口红毯铺了一长条", 7)
        self.assertFalse(trimmed_carpet.endswith(("一", "了", "铺了")))
        self.assertGreaterEqual(len(trimmed_carpet), 4)

        # 2) 否定副词/泛时间词彻底剔除，优先具体业务实体词
        sents = [
            {"id": "s1", "text": "我不太会讲漂亮话", "keywords": ["不太会", "漂亮话"]},
            {"id": "s2", "text": "今天上午商会交流专程到家居展厅", "keywords": ["今天上午", "专门", "商会交流", "家居展厅", "真皮沙发"]},
        ]
        cleaned = S9._clean_cover_keywords(
            sents,
            raw_kps=["不太会", "今天上午", "专门", "商会交流", "家居展厅", "真皮沙发"],
        )
        for filler in ("不太会", "今天上午", "专门"):
            self.assertNotIn(filler, cleaned)
        self.assertIn("商会交流", cleaned[:3])
        self.assertIn("家居展厅", cleaned[:3])

        # 3) 无正脸场景下，00_visual_index.json 标有「门头/红毯/迎宾」的开篇帧优于「折页/桌面」中段帧
        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            hero_mp4 = pipe / "norm_01_IMG_1001.mp4"
            mid_mp4 = pipe / "norm_02_IMG_1002.mp4"
            doc_mp4 = pipe / "norm_03_IMG_1003.mp4"
            for out_mp4 in (hero_mp4, mid_mp4, doc_mp4):
                subprocess.run([
                    "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=540x960:rate=30:duration=1.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_mp4),
                ], check=True)
            write_json(pipe / "00_visual_index.json", {
                "clips": [
                    {"filename": "IMG_1001.MOV", "semantic_tags": ["门头", "红毯", "迎宾"], "description": "门头红毯迎宾"},
                    {"filename": "IMG_1002.MOV", "semantic_tags": ["大厅"], "description": "普通走廊"},
                    {"filename": "IMG_1003.MOV", "semantic_tags": ["折页", "桌面"], "description": "桌面折页清单"},
                ]
            })
            vi_map = S9._load_visual_index_tags(pipe)
            self.assertIn("门头", vi_map.get(S9._norm_media_key("norm_01_IMG_1001.mp4"), []))
            self.assertIn("折页", vi_map.get(S9._norm_media_key("norm_03_IMG_1003.mp4"), []))

            mock_edl = {
                "clips": [
                    {
                        "clip_id": "clip_001", "track_role": "b_roll", "media_path": str(hero_mp4),
                        "source_in_sec": 0.0, "source_out_sec": 1.4, "timeline_in_sec": 0.0, "timeline_out_sec": 1.4,
                    },
                    {
                        "clip_id": "clip_002", "track_role": "b_roll", "media_path": str(mid_mp4),
                        "source_in_sec": 0.0, "source_out_sec": 1.4, "timeline_in_sec": 1.4, "timeline_out_sec": 2.8,
                    },
                    {
                        "clip_id": "clip_003", "track_role": "b_roll", "media_path": str(doc_mp4),
                        "source_in_sec": 0.0, "source_out_sec": 1.4, "timeline_in_sec": 2.8, "timeline_out_sec": 4.2,
                    },
                ]
            }
            cov_tmp = pipe / "cover_tmp"
            cov_tmp.mkdir()
            best_p, best_meta = S9.pick_best_cover_frame(mock_edl, pipe, cov_tmp)
            self.assertIsNotNone(best_p)
            self.assertEqual(best_meta["best_clip_id"], "clip_001")

    def test_blind_asr_anchor_matches_registered_homophone_in_glossary(self):
        import independent_verifier as IV

        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            (pipe / "术语表.txt").write_text("春禾糖 => 春和堂\n", encoding="utf-8")

            ok_hom, matched = IV._match_store_anchor_with_glossary(
                "春和堂", "我给你们泡茶春禾糖随时来坐坐", pipe
            )
            self.assertTrue(ok_hom)
            self.assertEqual(matched, "春禾糖")

            ok_exact, matched_exact = IV._match_store_anchor_with_glossary(
                "春和堂", "我给你们泡茶春和堂随时来坐坐", pipe
            )
            self.assertTrue(ok_exact)
            self.assertIsNone(matched_exact)

            ok_miss, matched_miss = IV._match_store_anchor_with_glossary(
                "春和堂", "今天天气不错欢迎过来聊聊", pipe
            )
            self.assertFalse(ok_miss)
            self.assertIsNone(matched_miss)

    def test_step6_skips_filler_giant_words_and_auto_end_card_on_keep_manual(self):
        import step6_packaging as S6

        # 1) 口语虚词“不太会”不再作为开场巨字抽词结果
        self.assertEqual(
            S6._extract_clean_flower_phrase({"text": "我不太会讲漂亮话", "keywords": ["不太会", "漂亮话"]}),
            "漂亮话",
        )

        # 2) keep_manual_texts=True 时，旧自动补位尾卡不得继承进新 06_packaging.json
        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            write_json(pipe / "01_manifest.json", {"items": []})
            write_json(pipe / "02_transcript.json", {
                "segments": [
                    {"id": "s1", "text": "我不太会讲漂亮话"},
                    {"id": "s2", "text": "中山大道三楼门一直开着想了解的来坐坐"},
                    {"id": "s3", "text": "我给你们泡茶"},
                    {"id": "s4", "text": "春和堂"},
                    {"id": "s5", "text": "随时来坐坐"},
                ]
            })
            write_json(pipe / "03_audio_events.json", {
                "locked_duration_sec": 6.0,
                "sentences": [
                    {"id": "sent_001", "text": "我不太会讲漂亮话", "start_sec": 0.0, "end_sec": 2.5, "keywords": ["不太会", "漂亮话"]},
                    {"id": "sent_002", "text": "中山大道三楼门一直开着想了解的来坐坐", "start_sec": 2.6, "end_sec": 6.0, "keywords": ["门一直开着", "来坐坐"]},
                ],
                "events": [],
            })
            write_json(pipe / "04_edl.json", {
                "style_id": "style_23",
                "total_frames": 180,
                "clips": [
                    {
                        "clip_id": "clip_001",
                        "track_role": "b_roll",
                        "media_path": str(pipe / "missing.mp4"),
                        "timeline_in_frame": 0,
                        "timeline_out_frame": 180,
                        "timeline_in_sec": 0.0,
                        "timeline_out_sec": 6.0,
                    }
                ],
            })
            write_json(pipe / "06_packaging.json", {
                "visual_elements": [
                    {
                        "id": "pkg_001",
                        "kind": "center_burst_title",
                        "text_or_asset": "人工主标",
                        "start_frame": 0,
                        "end_frame": 50,
                        "bbox": {"x": 220, "y": 210, "w": 640, "h": 140},
                        "final_bbox": {"x": 220, "y": 210, "w": 640, "h": 140},
                    },
                    {
                        "id": "pkg_002",
                        "kind": "end_card_cta",
                        "trigger": "ending",
                        "deviation_from_style_source": True,
                        "text_or_asset": "我这人做事实在，不合适的我会当场告诉…",
                        "start_frame": 110,
                        "end_frame": 175,
                        "bbox": {"x": 220, "y": 160, "w": 640, "h": 132},
                        "final_bbox": {"x": 220, "y": 160, "w": 640, "h": 132},
                    },
                ]
            })
            pkg = S6.run_step6(pipe, style_id="style_23", keep_manual_texts=True)
            self.assertEqual((pkg.get("ending_plan") or {}).get("verdict"), "closed")
            kinds = [e.get("kind") for e in pkg.get("visual_elements", [])]
            texts = [e.get("text_or_asset") for e in pkg.get("visual_elements", [])]
            self.assertIn("人工主标", texts)
            self.assertNotIn("end_card_cta", kinds)


if __name__ == "__main__":
    unittest.main()
