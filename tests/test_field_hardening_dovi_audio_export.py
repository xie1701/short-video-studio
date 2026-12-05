#!/usr/bin/env python3
"""实战回灌回归测试（覆盖 7 项通用工程加固）：
P0-1: iPhone 杜比视界 Profile 8.4 原生 AVFoundation 解码路由与非 macOS 优雅降级
P0-2: Apple APAC 空间音频流自动跳过与标准立体声选轨（common / step1 / inventory / run_pipeline）
P0-3: 原生剪映草稿导出覆盖陈旧同名媒体、清理历史残留孤儿文件与 media_integrity 自检
P0-4: B-roll 现场人声闲聊音节调制拦截 + 视觉索引 talking_face_detected / has_usable_nat_sound 尊重
P1-1: 发布文案包 0 广告法 MUST 词兜底净化与空泛时间/虚词锚点过滤
P1-2: step4 B-roll 时长全量统计（防贪心吞 A-roll）与 qa_inspector calm_pacing 前 3 秒口径对齐
P1-3: 字幕动宾代词与时间锚点防越窗护栏 + QA 动宾代词/顶真修辞误报精修
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common as C
import compliance_guard as CG
import export_jianying_native as EXJ
import step1_normalize as S1
import step5_subtitles as S5
import step8_mix_audio as S8
import step9_title_cover as S9


class TestDolbyVisionAndApacAudio(unittest.TestCase):
    def test_detect_dolby_vision_variants(self) -> None:
        dovi_side_data = {
            "streams": [{
                "codec_type": "video",
                "codec_name": "hevc",
                "color_transfer": "arib-std-b67",
                "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8}],
            }]
        }
        dovi_tag = {
            "streams": [{
                "codec_type": "video",
                "codec_name": "hevc",
                "codec_tag_string": "dvh1",
            }]
        }
        apple_hlg_stripped_dovi = {
            "streams": [{
                "codec_type": "video",
                "codec_name": "hevc",
                "color_transfer": "arib-std-b67",
                "side_data_list": [{"side_data_type": "Ambient viewing environment"}],
            }]
        }
        plain_hlg = {
            "streams": [{
                "codec_type": "video",
                "codec_name": "hevc",
                "color_transfer": "arib-std-b67",
                "side_data_list": [{"side_data_type": "Display Matrix"}],
            }]
        }
        plain_sdr = {
            "streams": [{
                "codec_type": "video",
                "codec_name": "h264",
                "color_transfer": "bt709",
            }]
        }
        self.assertTrue(S1.detect_dolby_vision(dovi_side_data))
        self.assertTrue(S1.detect_dolby_vision(dovi_tag))
        self.assertTrue(S1.detect_dolby_vision(apple_hlg_stripped_dovi))
        self.assertFalse(S1.detect_dolby_vision(plain_hlg))
        self.assertFalse(S1.detect_dolby_vision(plain_sdr))

    def test_build_normalize_vf_chain_dolby_vision_routes(self) -> None:
        crop_tx = {"scaled_w": 1080, "scaled_h": 1920, "crop_x": 0, "crop_y": 0}
        # macOS 原生 AVFoundation 路径：直通 10-bit，不再叠加静态 HLG LUT
        plan_avf = S1.build_normalize_vf_chain(
            crop_tx, was_hdr=True, log_profile="hlg", is_dolby_vision=True, use_avf_dovi=True
        )
        self.assertEqual(plan_avf["cst_method"], "avf_dovi_sdr")
        self.assertTrue(plan_avf["hdr_tonemapped"])
        self.assertIsNone(plan_avf["cst_lut_applied"])
        self.assertNotIn("hlg_to_rec709.cube", plan_avf["vf_chain"])

        # 非 macOS 降级路径：绕开静态 3.60x HLG LUT，走 zscale/tonemap 或 colorspace 降级
        plan_fb = S1.build_normalize_vf_chain(
            crop_tx, was_hdr=True, log_profile="hlg", is_dolby_vision=True, use_avf_dovi=False
        )
        self.assertIn(plan_fb["cst_method"], ("dovi_zscale_tonemap", "dovi_colorspace_fallback"))
        self.assertIsNone(plan_fb["cst_lut_applied"])
        self.assertNotIn("hlg_to_rec709.cube", plan_fb["vf_chain"])

        # 非杜比视界的普通 HLG 保持原有 Camera CST LUT 路由零退化
        plan_hlg = S1.build_normalize_vf_chain(
            crop_tx, was_hdr=True, log_profile="hlg", is_dolby_vision=False, use_avf_dovi=False
        )
        if S1.ffmpeg_has_filter("lut3d") and (S1.CST_LUT_DIR / "hlg_to_rec709.cube").is_file():
            self.assertEqual(plan_hlg["cst_method"], "camera_cst_lut3d")
            self.assertEqual(plan_hlg["cst_lut_applied"], "hlg_to_rec709.cube")

    def test_avf_dovi_swift_source_clean_and_no_home_leak(self) -> None:
        swift_path = SCRIPTS_DIR / "avf_dovi_to_sdr.swift"
        self.assertTrue(swift_path.is_file(), "缺少内置 avf_dovi_to_sdr.swift")
        src = swift_path.read_text(encoding="utf-8")
        self.assertIn("warmupFrames = 5", src)
        self.assertNotIn("/Users/", src)
        self.assertNotIn("/home/", src)

    def test_pick_preferred_audio_stream_skips_apple_apac(self) -> None:
        meta_iphone = {
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "hevc", "duration": "60.0"},
                {"index": 1, "codec_type": "audio", "codec_name": "apac", "codec_tag_string": "apac", "channels": 4, "duration": "60.0"},
                {"index": 2, "codec_type": "audio", "codec_name": "aac", "codec_tag_string": "mp4a", "channels": 2, "duration": "60.0"},
            ]
        }
        stream, amap = C.pick_preferred_audio_stream(meta_iphone)
        self.assertIsNotNone(stream)
        self.assertEqual(stream["codec_name"], "aac")
        self.assertEqual(amap, "0:a:1")
        self.assertAlmostEqual(C.media_duration_sec(meta_iphone), 60.0, places=2)

        meta_single = {
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264"},
                {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2},
            ]
        }
        s1, m1 = C.pick_preferred_audio_stream(meta_single)
        self.assertEqual(s1["codec_name"], "aac")
        self.assertEqual(m1, "0:a:0")

        meta_no_audio = {"streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}]}
        self.assertEqual(C.pick_preferred_audio_stream(meta_no_audio), (None, None))


class TestJianyingNativeFreshness(unittest.TestCase):
    def test_export_native_draft_overwrites_stale_media_and_prunes_orphans(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_jy_fresh_") as td:
            root = Path(td)
            proj = root / "demo_proj"
            pipe = proj / "pipeline"
            norm = pipe / "01_normalized"
            norm.mkdir(parents=True)

            # 创建最新版本的视频与音频文件（WAV 须 >44 字节以满足 resolve_audio_stems 头校验）
            vid_v2 = norm / "norm_01_main.mp4"
            vid_v2.write_bytes(b"NEW_DOVI_FIXED_VIDEO_CONTENT_V2_" + b"X" * 128)
            aud_v2 = pipe / "08_voice_master.wav"
            aud_v2.write_bytes(b"RIFF_NEW_VOICE_V2_" + b"A" * 128)

            (pipe / "04_edl.json").write_text(json.dumps({
                "style_id": "style_01",
                "total_duration_sec": 3.0,
                "clips": [{
                    "clip_id": "clip_001",
                    "role": "a_roll",
                    "media_path": str(vid_v2),
                    "source_in_sec": 0.0,
                    "source_out_sec": 3.0,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 3.0,
                    "duration_sec": 3.0,
                }],
            }), encoding="utf-8")
            (pipe / "05_subtitles.json").write_text(json.dumps({"entries": []}), encoding="utf-8")
            (pipe / "06_packaging.json").write_text(json.dumps({"style_id": "style_01", "overlays": []}), encoding="utf-8")
            (pipe / "03_audio_events.json").write_text(json.dumps({"locked_voice_wav": str(aud_v2)}), encoding="utf-8")

            out_root = proj / "out_jy"
            draft_dir = out_root / "demo_proj·style_01"
            (draft_dir / "materials" / "video").mkdir(parents=True)
            (draft_dir / "materials" / "audio").mkdir(parents=True)

            # 预先埋入旧版惨白同名视频、旧版音频、以及历史残留孤儿文件
            stale_vid = draft_dir / "materials" / "video" / "norm_01_main.mp4"
            stale_vid.write_bytes(b"OLD_WASHED_OUT_STALE_VIDEO_V1")
            orphan_vid = draft_dir / "materials" / "video" / "norm_99_old_unused.mp4"
            orphan_vid.write_bytes(b"ORPHAN_VIDEO")
            stale_aud = draft_dir / "materials" / "audio" / "08_voice_master.wav"
            stale_aud.write_bytes(b"OLD_AUDIO_V1_" + b"0" * 64)
            orphan_aud = draft_dir / "materials" / "audio" / "old_bgm_unused.wav"
            orphan_aud.write_bytes(b"ORPHAN_AUDIO")

            with mock.patch.object(EXJ, "ffprobe_media", return_value={"format": {"duration": "3.0"}, "streams": []}):
                status = EXJ.export_native_draft(pipe, out_dir=out_root)

            # 1) 旧版同名视频与音频已被强制覆盖为最新版本
            self.assertEqual(stale_vid.read_bytes(), vid_v2.read_bytes())
            self.assertEqual(stale_aud.read_bytes(), aud_v2.read_bytes())
            # 2) 历史残留孤儿文件已被清理
            self.assertFalse(orphan_vid.exists())
            self.assertFalse(orphan_aud.exists())
            # 3) 导出状态准确回报 media_integrity
            mi = status["media_integrity"]
            self.assertEqual(mi["missing_media"], 0)
            self.assertEqual(mi["stale_media"], 0)
            self.assertEqual(mi["removed_orphans"], 2)


class TestBrollSpeechChatterGuard(unittest.TestCase):
    def test_assess_nat_sound_quality_rejects_speech_chatter_and_keeps_foley(self) -> None:
        sr = S8.SR
        dur = 2.0
        n = int(dur * sr)
        t = np.arange(n, dtype=np.float32) / float(sr)

        # 合成具备典型 4Hz 音节包络起伏（>14dB 动态）+ 语音频带共振峰（500/1100/2200Hz）的现场闲聊人声
        syllable_env = (0.04 + 0.96 * np.maximum(0.0, np.sin(2.0 * math.pi * 4.0 * t)) ** 2).astype(np.float32)
        voice_carrier = (
            0.45 * np.sin(2.0 * math.pi * 520.0 * t)
            + 0.35 * np.sin(2.0 * math.pi * 1180.0 * t)
            + 0.20 * np.sin(2.0 * math.pi * 2250.0 * t)
        ).astype(np.float32)
        chatter = 0.25 * syllable_env * voice_carrier
        q_chat = S8.assess_nat_sound_quality(np.column_stack([chatter, chatter]), sr)
        self.assertFalse(q_chat["usable"], f"人声闲聊应被拦截: {q_chat}")
        self.assertIn("speech_chatter_detected", q_chat["reasons"])

        # 平稳物理动作声（宽带刷涂摩擦白噪 / 稳定煎烤声）不应被误杀
        rng = np.random.default_rng(7)
        broadband_foley = (0.12 * rng.normal(0.0, 1.0, n)).astype(np.float32)
        q_foley = S8.assess_nat_sound_quality(np.column_stack([broadband_foley, broadband_foley]), sr)
        self.assertTrue(q_foley["usable"], f"宽带动作声不应被误杀: {q_foley}")


class TestPublishCopyPackCompliance(unittest.TestCase):
    def test_publish_copy_pack_zero_must_and_filters_vague_anchors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="svs_test_copy_") as td:
            pipe = Path(td)
            sentences = [
                {"id": "s1", "start_sec": 0.0, "end_sec": 3.0, "text": "这个方案是行业里最好的标准，两个月前就开始做了。"},
                {"id": "s2", "start_sec": 3.1, "end_sec": 6.0, "text": "我们用最高等级的工艺把基层做好，绝不敷衍。"},
            ]
            pack = S9.build_publish_copy_pack(
                pipeline_dir=pipe,
                title_seed="基层处理标准",
                hook_text="这个方案是行业里最好的标准，两个月前就开始做了",
                sentences=sentences,
                keywords=["基层", "两个月"],
                track="store",
                cover_main="基层怎么做好\n两个月前就开始准备",
                cover_sub="实拍记录",
                attribution_code="",
                has_4k_covers=False,
                raw_intel={},
            )
            self.assertNotIn("最高", pack["preferred_reason"])
            md_text = (pipe / "09_publish_copy_pack.md").read_text(encoding="utf-8")
            for line in md_text.splitlines():
                res = CG.audit_text_line(line)
                self.assertFalse(res.get("has_must"), f"发布文案包仍含广告法 MUST 词: {line} -> {res['hits']}")
            self.assertNotIn("关于「两个月」，你实际碰到的数据或情况是多少", md_text)


class TestSubtitleAndEdlQaConsistency(unittest.TestCase):
    def test_rebalance_keeps_object_pronoun_before_conjunction_and_guards_sync(self) -> None:
        # 1) 动宾结构「去适配他」后接假设连词「假如…」，绝不可剥离宾语「他」到下句开头
        sents_conj = [
            {
                "id": "s1", "source_media": "m1.mp4", "start_sec": 1.0, "end_sec": 2.4,
                "text": "我们有不同方案去适配他",
                "words": [{"word": ch, "start_sec": 1.0 + i * 0.12, "end_sec": 1.12 + i * 0.12} for i, ch in enumerate("我们有不同方案去适配他")],
            },
            {
                "id": "s2", "source_media": "m1.mp4", "start_sec": 2.5, "end_sec": 4.0,
                "text": "假如真的不行再给建议",
                "words": [{"word": ch, "start_sec": 2.5 + i * 0.14, "end_sec": 2.64 + i * 0.14} for i, ch in enumerate("假如真的不行再给建议")],
            },
        ]
        out1 = S5.rebalance_asr_sentences(sents_conj, max_chars=12)
        self.assertTrue(out1[0]["text"].endswith("适配他"), f"宾语不应被剥离: {out1}")
        self.assertTrue(out1[1]["text"].startswith("假如"), f"下句连词前不应强塞宾语: {out1}")

        # 2) 时间锚点护栏：若剥离尾字会令下句起点左移 >0.25s，拒绝硬拽引发 subtitle_sync 越窗
        sents_wide_word = [
            {
                "id": "s1", "source_media": "m1.mp4", "start_sec": 1.0, "end_sec": 2.0,
                "text": "来到这里逛了一圈我",
                "words": [
                    *[{"word": ch, "start_sec": 1.0 + i * 0.08, "end_sec": 1.08 + i * 0.08} for i, ch in enumerate("来到这里逛了一圈")],
                    {"word": "我", "start_sec": 1.65, "end_sec": 2.0},
                ],
            },
            {
                "id": "s2", "source_media": "m1.mp4", "start_sec": 2.10, "end_sec": 3.0,
                "text": "花了不少时间研究",
                "words": [{"word": ch, "start_sec": 2.10 + i * 0.10, "end_sec": 2.20 + i * 0.10} for i, ch in enumerate("花了不少时间研究")],
            },
        ]
        out2 = S5.rebalance_asr_sentences(sents_wide_word, max_chars=12)
        self.assertAlmostEqual(float(out2[1]["start_sec"]), 2.10, places=2)

    def test_step4_cur_b_sec_counts_all_non_aroll_and_qa_calm_pacing_sync(self) -> None:
        step4_src = (SCRIPTS_DIR / "step4_build_edl.py").read_text(encoding="utf-8")
        self.assertIn(
            'cur_b_sec = sum(seg_durs_est[i] for i in range(n_segs) if roles[i] != "a_roll")',
            step4_src,
        )
        qa_src = (SCRIPTS_DIR / "qa_inspector.py").read_text(encoding="utf-8")
        self.assertIn('bool(_qa_brief.get("calm_pacing")) and _qa_cmode != "replica"', qa_src)
        self.assertIn("plain_nxt.startswith(_CLAUSE_CONJ_STARTERS)", qa_src)


if __name__ == "__main__":
    unittest.main()
