#!/usr/bin/env python3
"""
Wave A (A3 / A4 / A5) 专项回归测试：
1. A3 (step2_transcribe):
   - clean_cue_noise 不误砍正常正文词（「第三/第一/开始/好/得/啦」），真场记口令仍精准清洗
   - sanitize_asr_segments 裁剪片头/片尾口令后同步裁剪 words、校准 start_sec/end_sec 与 keywords
   - filter_offcamera_and_retakes 不将正常排比句误判为 ng_retake
2. A4 (plan_account_calendar + generate_shot_card):
   - creator 个人博主轨真实分流（3 秒停留/干货收藏/关注追更配比），严禁出现门店专属话术
   - run_entry_new_planning 逐条产出 4 周日历分集口播稿、分镜与拍摄任务卡，同时保持向后兼容
3. A5 (交付物大白话清零与 QA 黑话门禁补盲):
   - common.DELIVERABLE_META_RE 与 qa_inspector.forbidden_meta_text 覆盖 6 份 .md + 09_publish_copy_pack.json 全部正文字段
   - 10_qa_report.md 全表（含 <details> 与逐帧表）大白话零黑话，修复 6 处旧键名与 10+ 处缺失映射
   - decisions_made.md 改读 ae["bgm"]["dual_bgm_applied"] 并隐藏内部文件名
   - 11_delivery_summary.md / 09_publish_ops.md / 09_gbro_cover_prompt.md / 00_进度看板.md 零命令行、零脚本名、零本机绝对路径、零 style_XX
   - independent_verifier 使用 find_bin("ffmpeg")、严格拒绝 commercial_ok=False/缺失 的 local_private_self_use、移除 Spectral Flux
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import ASSETS_DIR, DELIVERABLE_META_RE, is_verified_commercial_font, sha256_file, write_json  # noqa: E402
import independent_verifier as IV  # noqa: E402
from plan_account_calendar import build_4w_calendar, build_account_positioning, find_jargon_hits, run_entry_new_planning  # noqa: E402
import qa_inspector as QA  # noqa: E402
import run_pipeline as RP  # noqa: E402
import step2_transcribe as S2  # noqa: E402
import step9_title_cover as S9  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _make_valid_mp4(out_mp4: Path, dur: float = 2.0) -> None:
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=gray:s=540x960:r=30:d={dur}",
        "-f", "lavfi", "-i", f"sine=f=330:d={dur}:r=48000",
        "-af", "volume=-14dB,aformat=channel_layouts=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(out_mp4),
    ], check=True)


class WaveAContentQATests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_wave_a_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    # ── A3: step2_transcribe ──
    def test_a3_clean_cue_noise_preserves_normal_words_and_strips_real_cues(self) -> None:
        # 正常正文词绝不能被误砍
        normal_cases = [
            "第三步才是剪辑",
            "第一天开店就遇到下雨",
            "开始讲重点之前先看这里",
            "这样就很好",
            "把这一步做完就得",
            "其实没那么难啦",
            "现在正式开始",
            "卡在第一步的人特别多",
        ]
        for txt in normal_cases:
            self.assertEqual(S2.clean_cue_noise(txt), txt, f"误砍正常正文: {txt}")

        # 真实场记口令仍必须清洗
        self.assertEqual(S2.clean_cue_noise("系三二一组我系牛哥，我花咗三百万"), "我系牛哥，我花咗三百万")
        self.assertEqual(S2.clean_cue_noise("第三一组今日我就用四张图片"), "今日我就用四张图片")
        self.assertEqual(S2.clean_cue_noise("321开始今天聊实操"), "今天聊实操")
        self.assertEqual(S2.clean_cue_noise("最全做全金湾最正嘅广东早茶ok"), "最全做全金湾最正嘅广东早茶")
        self.assertEqual(S2.clean_cue_noise("今天就讲到这里ok 嚟"), "今天就讲到这里")
        self.assertEqual(S2.clean_cue_noise("这段有点卡，再来一次"), "这段有点卡")

    def test_a3_sanitize_asr_segments_syncs_words_timestamps_and_keywords(self) -> None:
        raw_txt = "三二一组，第三步才是剪辑ok"
        chars = list("三二一组第三步才是剪辑ok")
        # 为每个字符构造递增时间戳（模拟 SenseVoice / Whisper 逐字词表）
        words = []
        t = 0.0
        for ch in chars:
            words.append({"word": ch, "start_sec": round(t, 2), "end_sec": round(t + 0.2, 2)})
            t += 0.2
        # 加入一段纯口令段（剥离后应被丢弃，不能留空区间）
        segs = [
            {
                "id": "seg_001",
                "source_audio": "mic.wav",
                "text": "三二一组",
                "start_sec": 0.0,
                "end_sec": 0.8,
                "words": [{"word": "三", "start_sec": 0.0, "end_sec": 0.8}],
            },
            {
                "id": "seg_002",
                "source_audio": "mic.wav",
                "text": raw_txt,
                "start_sec": 1.0,
                "end_sec": 4.0,
                "words": words,
                "keywords": ["三二一"],
            },
        ]
        stats = S2.sanitize_asr_segments(segs)
        self.assertEqual(stats["garbage_dropped"], 1)
        self.assertEqual(len(segs), 1)
        kept = segs[0]
        self.assertEqual(kept["text"], "第三步才是剪辑")
        word_str = "".join(w["word"] for w in kept["words"])
        self.assertEqual(word_str, "第三步才是剪辑")
        # 原「三二一组」占 0.0..0.8s，正文「第」从 0.8s 开始，加上 orig_start=1.0 -> 校准后应 >= 1.0 且严格对齐 words
        self.assertEqual(kept["start_sec"], 1.0)
        self.assertAlmostEqual(kept["end_sec"], kept["words"][-1]["end_sec"], places=3)
        self.assertLess(kept["start_sec"], kept["end_sec"])
        self.assertNotIn("三二一", kept.get("keywords") or [])

    def test_a3_filter_retakes_protects_parallel_sentences(self) -> None:
        segs = [
            {"id": "s1", "text": "为什么别人拍视频能火", "start_sec": 0.0, "end_sec": 2.0, "is_filler": False},
            {"id": "s2", "text": "为什么你的视频却没人看呢", "start_sec": 2.3, "end_sec": 4.5, "is_filler": False},
            {"id": "s3", "text": "第一种做法是直接现炒现卖", "start_sec": 5.0, "end_sec": 7.0, "is_filler": False},
            {"id": "s4", "text": "第二种做法是提前腌制再出锅", "start_sec": 7.4, "end_sec": 9.8, "is_filler": False},
            # 真实重拍（半句卡顿重来）仍必须淘汰前句
            {"id": "s5", "text": "今天我们来讲一下这个", "start_sec": 10.2, "end_sec": 11.4, "is_filler": False},
            {"id": "s6", "text": "今天我们来讲一下这个最核心的窍门", "start_sec": 11.8, "end_sec": 14.0, "is_filler": False},
        ]
        S2.filter_offcamera_and_retakes(segs)
        for idx in range(4):
            self.assertFalse(segs[idx]["is_filler"], f"排比句被误杀: {segs[idx]}")
        self.assertTrue(segs[4]["is_filler"], "半句重拍 s5 应被淘汰")
        self.assertFalse(segs[5]["is_filler"])

    # ── A4: 入口 1 个人博主轨分流与逐条拍摄卡 ──
    def test_a4_creator_track_splits_goals_and_builds_per_episode_cards(self) -> None:
        pdir = self.root / "creator_plan"
        pos = build_account_positioning(pdir, track="creator", industry="general")
        self.assertEqual(pos["track"], "creator")
        cal = build_4w_calendar(pdir, track="creator", stage=1, industry="general", per_week=3)
        self.assertEqual(cal["goal_counts"], {"前3秒留住新观众": 6, "干货有用愿收藏": 4, "表达观点攒关注": 2})

        res = run_entry_new_planning(pdir, track="creator", industry="general", stage=1, per_week=3)
        self.assertEqual(len(res["episode_cards"]), 12)
        cards_dir = Path(res["episode_cards_dir"])
        self.assertTrue(cards_dir.is_dir())

        forbidden_store_terms = ("门店", "同城街坊", "到店核销", "开档验货", "门头", "老店", "探店", "街坊")
        for ep in res["episode_cards"]:
            self.assertTrue(Path(ep["shot_card_md"]).is_file())
            self.assertTrue(Path(ep["pure_script_txt"]).is_file())
            self.assertTrue(Path(ep["execution_plan_md"]).is_file())
            self.assertTrue(Path(ep["script_lint_md"]).is_file())

        for doc in sorted(pdir.rglob("*")):
            if doc.is_file() and doc.suffix.lower() in (".md", ".txt", ".json"):
                txt = doc.read_text(encoding="utf-8")
                self.assertEqual(find_jargon_hits(txt), [], f"{doc} 命中黑话")
                for term in forbidden_store_terms:
                    self.assertNotIn(term, txt, f"creator 轨 {doc.relative_to(pdir)} 不得出现门店话术 '{term}'")

    # ── A5: 交付物大白话清零与 QA 门禁补盲 ──
    def test_a5_forbidden_meta_text_scans_all_6_md_and_copy_pack_fields(self) -> None:
        pdir = self.root / "qa_meta_scan"
        pdir.mkdir()
        mp4 = pdir / "output_final.mp4"
        if shutil.which("ffmpeg"):
            _make_valid_mp4(mp4, dur=1.5)
        else:
            mp4.write_bytes(b"mp4")

        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 1.5, "locked_duration_frames": 45,
            "sentences": [{"id": "s1", "text": "今天分享三个实用经验", "start_sec": 0.1, "end_sec": 1.3}],
            "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
        })
        write_json(pdir / "04_edl.json", {
            "fps": 30, "total_duration_sec": 1.5, "total_frames": 45,
            "clips": [{"clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll", "source_in_sec": 0.0, "source_out_sec": 1.5, "timeline_in_sec": 0.0, "timeline_out_sec": 1.5, "duration_sec": 1.5}],
        })
        write_json(pdir / "05_subtitles.json", {"template_id": "style_01", "entries": []})
        write_json(pdir / "06_packaging.json", {"visual_elements": []})

        # 测试 09_publish_copy_pack.json 的 copy / paragraphs / description / pinned_comment 均可拦截黑话
        write_json(pdir / "09_publish_copy_pack.json", {
            "preferred_title": "干净标题",
            "platforms": {
                "douyin": {"titles": ["普通标题"], "copy": "这里用A-Roll搭配J-cut剪辑"},
                "xiaohongshu": {"titles": ["收藏标题"], "paragraphs": ["打造个人人设和开篇钩子"]},
                "bilibili": {"titles": ["拆解标题"], "description": "采用Spectral Flux算法", "pinned_comment": "参考style_01"},
            },
        })
        # 测试 6 份 .md 交付物中的 5 份外部文档 + 1 份 10_qa_report.md
        (pdir / "09_publish_copy_pack.md").write_text("这里有 none 标签\n", encoding="utf-8")
        (pdir / "decisions_made.md").write_text("配乐 style_01_bgm.m4a\n", encoding="utf-8")
        (pdir / "11_delivery_summary.md").write_text("请运行 python3 scripts/workflow_guard.py\n", encoding="utf-8")
        (pdir / "09_gbro_cover_prompt.md").write_text("路径：" + "/Users/" + "example_demo/test.png\n", encoding="utf-8")
        (pdir / "00_进度看板.md").write_text("当前样式（style_01）\n", encoding="utf-8")

        leaks = QA.scan_deliverable_leaks(pdir, include_qa_report_md=False)
        tags = "\n".join(leaks)
        for expected_tag in (
            "09_copy.douyin.copy",
            "09_copy.xiaohongshu.paragraphs[0]",
            "09_copy.bilibili.description",
            "09_copy.bilibili.pinned_comment",
            "09_publish_copy_pack.md",
            "decisions_made.md",
            "11_delivery_summary.md",
            "09_gbro_cover_prompt.md",
            "00_进度看板.md",
        ):
            self.assertIn(expected_tag, tags, f"漏扫 {expected_tag}: {leaks}")

        # 独立扫描也必须覆盖 10_qa_report.md
        (pdir / "10_qa_report.md").write_text("实测 A-Roll 与 WCAG 3.8\n", encoding="utf-8")
        leaks_all = QA.scan_deliverable_leaks(pdir, include_qa_report_md=True)
        self.assertTrue(any("10_qa_report.md" in x for x in leaks_all), leaks_all)

        # 如果目录里有脏的 .md，inspect_video 必须把 forbidden_meta_text 判 FAIL
        if shutil.which("ffmpeg"):
            with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
                rep = QA.inspect_video(pdir, mp4, export_mode="mp4")
            fmt = next(c for c in rep["checks"] if c["id"] == "forbidden_meta_text")
            self.assertEqual(fmt["status"], "FAIL")

    def test_a5_qa_report_plain_cn_details_and_clean_deliverables(self) -> None:
        pdir = self.root / "clean_deliv"
        pdir.mkdir()
        mp4 = pdir / "output_final.mp4"
        if shutil.which("ffmpeg"):
            _make_valid_mp4(mp4, dur=1.5)
        else:
            self.skipTest("需要 ffmpeg")

        font_p = ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"
        bgm_p = ASSETS_DIR / "sound_vibe" / "bgm" / "style_01_bgm.m4a"
        write_json(pdir / "01_manifest.json", {"hdr_tonemapped_count": 0, "items": []})
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 1.5, "locked_duration_frames": 45,
            "bgm": {"file": str(bgm_p), "dual_bgm_applied": True},
            "sentences": [{"id": "s1", "text": "每天坚持用新鲜好料", "start_sec": 0.1, "end_sec": 1.3}],
            "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
        })
        write_json(pdir / "04_edl.json", {
            "fps": 30, "style_id": "style_01", "total_duration_sec": 1.5, "total_frames": 45,
            "clips": [{"clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll", "source_in_sec": 0.0, "source_out_sec": 1.5, "timeline_in_sec": 0.0, "timeline_out_sec": 1.5, "duration_sec": 1.5}],
        })
        write_json(pdir / "05_subtitles.json", {"template_id": "style_01", "template_name": "style_01 · 亮黄醒目字", "font_path": str(font_p), "entries": []})
        write_json(pdir / "06_packaging.json", {"budget": {"used_sfx_cues": 1, "used_visual_elements": 1}, "visual_elements": []})
        write_json(pdir / "07_color_plan.json", {"lut_strength": 0.6})
        write_json(pdir / "09_title_cover.json", {"titles": ["新鲜好料每天看"], "best_frame_meta": {"score": 92}})

        # 构造真实黑盒 detail 含工程字段验证 _per_frame_detail_section 与 <details> 全大白话化
        mock_bb = {
            "checks": [
                {"id": "bb_audio_master", "name": "[黑盒] 声学播控 (LUFS/TP/LRA)", "status": "PASS", "measured": "-14.0 LUFS / TP=-0.6 dBTP", "threshold": "达标"},
                {"id": "bb_ocr_av_loop", "name": "[黑盒] 成片OCR安全区", "status": "PASS", "measured": "居中", "threshold": "偏差<=16px", "detail": {
                    "scope_cn": "05_subtitles.final_bbox", "entries_total": 1, "entries_sampled": 1, "crop_ocr_calls": 1,
                    "max_subtitle_center_dev_px": 2, "speech_sub_ocr_ratio": 1.0, "sub_ocr_content_recall": 1.0,
                    "frames": [{"frame": 10, "t_sec": 0.33, "subs": [{"expected_text": "新鲜好料", "ocr_text": "新鲜好料", "text_bbox": [240, 1300, 600, 80], "center_dev_px": 2, "in_safe_zone": True}]}],
                }},
                {"id": "bb_pixel_readability", "name": "[黑盒] WCAG >= 3.8", "status": "PASS", "measured": "均值 6.2:1", "threshold": ">=3.8", "detail": {
                    "scope_cn": "只判字幕层", "wcag_mean_contrast": 6.2, "wcag_samples": 1, "max_face_text_iou": 0.0,
                    "frames": [{"frame": 10, "t_sec": 0.33, "text": "新鲜好料", "text_bbox": [240, 1300, 600, 80], "face_bbox": None, "iou": 0.0, "contrast_ratio": 6.2, "bg_luma": 0.2}],
                }},
                {"id": "bb_color_scope", "name": "[黑盒] BT.709 肤色范围", "status": "PASS", "measured": "0 违规", "threshold": "0 违规", "detail": {
                    "skin_sector_range": {"cb_min": 86, "cb_max": 132, "cr_min": 128, "cr_max": 174},
                    "skin_samples_checked": 1, "skin_sector_violations": 0, "skin_source_limited": 1, "scope_cn": "BT.709 肤色检查",
                    "frames": [{"frame": 10, "t_sec": 0.33, "cb": 105, "cr": 148, "y_median": 120, "skin_px_count": 300, "source_limited": True, "source_limited_reason": "face_in_shadow"}],
                }},
                {"id": "bb_no_visual_freeze", "name": "[黑盒] 视觉静止检测", "status": "PASS", "measured": "0.5s", "threshold": "<=3.0s"},
                {"id": "bb_sfx_in_window_lift", "name": "[黑盒] 2-8kHz 同窗净抬升与声学毫秒起音校准", "status": "PASS", "measured": "+4.0dB", "threshold": ">=2.5dB"},
                {"id": "bb_compliance_and_license", "name": "[黑盒] 广告法合规与商业字体授权清单", "status": "PASS", "measured": "合规=通过", "threshold": "合规且全部可商用", "detail": {}},
            ],
        }
        with patch.object(IV, "run_blackbox_verification", return_value=mock_bb):
            rep = QA.inspect_video(pdir, mp4, export_mode="mp4")

        qa_md = (pdir / "10_qa_report.md").read_text(encoding="utf-8")
        for forbidden in ("J-cut", "A-Roll", "A-roll", "Spectral Flux", "OCR", "WCAG", "IoU", "SKIN_YCBCR_RANGE", "source_limited", "our_subtitle", "bb_sfx_onset_align"):
            self.assertNotIn(forbidden, qa_md, f"10_qa_report.md 仍含黑话: {forbidden}")
        self.assertIn("切画面踩在说话和音乐节拍上", qa_md)
        self.assertIn("提示音和画面动作严丝合缝", qa_md)
        self.assertIn("没有卡顿定格死画面", qa_md)
        self.assertIn("台词文案合规、素材授权状态已核清", qa_md)
        self.assertEqual(DELIVERABLE_META_RE.findall(qa_md), [])

        # 生成其余交付物并统一走 DELIVERABLE_META_RE 零泄漏验证
        RP.write_decisions_made(pdir, "store")
        dec_txt = (pdir / "decisions_made.md").read_text(encoding="utf-8")
        self.assertIn("开场 4 秒用一段情绪铺垫", dec_txt)
        self.assertNotIn("style_01_bgm.m4a", dec_txt)

        ws_mock = {"account_slug": "acc", "project_id": "proj1", "project_dir": str(self.root / "ws" / "proj1"), "raw_dir": str(self.root / "my_raw_dir")}
        RP.write_delivery_summary(pdir, ws_mock, "store", rep)
        S9.write_publish_ops_doc(pdir, attribution_code="SVS-20261128-ABCD", preferred_title="新鲜好料", style_id="style_01", track="store")
        S9.build_gbro_cover_handoff(pdir, title_main="新鲜好料", title_sub="真实过程", hook_text="新鲜好料", track="store", style_id="style_01")
        S9.build_publish_copy_pack(pdir, title_seed="新鲜好料", hook_text="新鲜好料", sentences=[{"text": "每天坚持用新鲜好料"}], keywords=["新鲜好料"], track="store")

        from apply_style_spectrum import apply_to_pipeline, load_library
        apply_to_pipeline(load_library(), "style_01", pdir)
        write_json(pdir / "05_subtitles.json", {"template_id": "style_01", "template_config": {"font_size": 99}, "entries": []})
        WG.render_progress_card(pdir, track="store", write_files=True)

        self.assertEqual(QA.scan_deliverable_leaks(pdir, include_qa_report_md=True), [])
        ops_txt = (pdir / "09_publish_ops.md").read_text(encoding="utf-8")
        self.assertEqual(DELIVERABLE_META_RE.findall(ops_txt), [], ops_txt)

    def test_a5_independent_verifier_ffmpeg_spectral_and_local_private_reject(self) -> None:
        # 1. _drop_sfx_originated_clicks 使用 find_bin("ffmpeg")
        pdir = self.root / "iv_pipe"
        pdir.mkdir()
        stem = pdir / "08_sfx_master.wav"
        stem.write_bytes(b"fake")
        with patch.object(IV, "find_bin", return_value=None) as m_fb:
            res = IV._drop_sfx_originated_clicks([{"time_sec": 0.5}], pdir)
            m_fb.assert_called_once_with("ffmpeg")
            self.assertEqual(res, [{"time_sec": 0.5}])

        # 2. 移除 Spectral Flux 文案
        iv_src = (SCRIPTS_DIR / "independent_verifier.py").read_text(encoding="utf-8")
        self.assertNotIn("Spectral Flux", iv_src)

        # 3. commercial_ok=False / 缺失 / 伪造 commercial_ok=True 的 local_private_self_use 必须均判 FAIL，且 plangothic 通过字体白名单
        self.assertTrue(is_verified_commercial_font("PlangothicP1-Regular.ttf"))
        loc_dir = self.root / "loc_assets"
        sfx_p = loc_dir / "sound_vibe" / "sfx" / "style_01" / "cut.wav"
        sfx_p.parent.mkdir(parents=True)
        sfx_p.write_bytes(b"sfx-bytes")
        write_json(pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})
        old_env = os.environ.get("SVS_LOCAL_ASSETS_DIR")
        os.environ["SVS_LOCAL_ASSETS_DIR"] = str(loc_dir)
        try:
            for asset_entry in (
                {"kind": "sfx", "category": "sfx", "filename": "cut.wav", "path": str(sfx_p), "sha256": sha256_file(sfx_p), "source_tier": "local_private_self_use", "commercial_ok": False, "commercial_verified": False, "self_use_ok": True},
                {"kind": "sfx", "category": "sfx", "filename": "cut.wav", "path": str(sfx_p), "sha256": sha256_file(sfx_p), "source_tier": "local_private_self_use"},
                {"kind": "sfx", "category": "sfx", "filename": "cut.wav", "path": str(sfx_p), "sha256": sha256_file(sfx_p), "source_tier": "local_private_self_use", "commercial_ok": True, "commercial_verified": False},
            ):
                write_json(pdir / "asset_license_manifest.json", {
                    "step": "asset_license_manifest",
                    "passed": True,
                    "all_commercial_verified": False,
                    "self_use_only": True,
                    "assets_count": 1,
                    "unregistered_count": 0,
                    "assets": [asset_entry],
                })
                ver = IV.verify_compliance_and_license_blackbox(pdir)
                self.assertEqual(ver["status"], "FAIL", f"应拒绝: {asset_entry}")
                self.assertFalse(ver["passed"])
                self.assertTrue(ver["self_use_only"])
                self.assertIn("仅限本机自用", ver["commercial_notice"])
        finally:
            if old_env is None:
                os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)
            else:
                os.environ["SVS_LOCAL_ASSETS_DIR"] = old_env

    def test_a5_blackbox_blocks_spoofed_builtin_svs_and_recomputes_all_commercial_verified(self) -> None:
        pdir = self.root / "iv_spoof_builtin"
        pdir.mkdir()
        write_json(pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})

        # 1. 外部路径伪造 source_tier="builtin_svs" 且带合法 sha256 与全 True 顶层字段 -> 黑盒必须判 FAIL
        evil_wav = self.root / "evil_external.wav"
        evil_wav.write_bytes(b"evil-external-wav-bytes")
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "self_use_only": False,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "sfx",
                "category": "sfx",
                "filename": evil_wav.name,
                "path": str(evil_wav),
                "sha256": sha256_file(evil_wav),
                "source_tier": "builtin_svs",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        ver_evil = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_evil["status"], "FAIL", ver_evil)
        self.assertFalse(ver_evil["passed"])
        self.assertFalse(ver_evil["license_ok"])
        self.assertFalse(ver_evil["all_commercial_verified"])
        self.assertIn(str(evil_wav), ver_evil["file_mismatches"])
        self.assertTrue(any("builtin_svs_invalid_path" in t for t in ver_evil["invalid_tiers"]), ver_evil["invalid_tiers"])

        # 2. local_private_self_use 恶意标 commercial_ok=True 且顶层 all_commercial_verified=True -> 黑盒独立重算必须返回 False 且记入 invalid_tiers
        loc_dir = self.root / "loc_assets_spoof"
        priv_wav = loc_dir / "sound_vibe" / "user" / "style_01" / "private_song.wav"
        priv_wav.parent.mkdir(parents=True)
        priv_wav.write_bytes(b"private-song-bytes")
        old_env = os.environ.get("SVS_LOCAL_ASSETS_DIR")
        os.environ["SVS_LOCAL_ASSETS_DIR"] = str(loc_dir)
        try:
            write_json(pdir / "asset_license_manifest.json", {
                "step": "asset_license_manifest",
                "passed": True,
                "all_commercial_verified": True,
                "self_use_only": True,
                "assets_count": 1,
                "unregistered_count": 0,
                "assets": [{
                    "kind": "bgm",
                    "category": "bgm",
                    "filename": priv_wav.name,
                    "path": str(priv_wav),
                    "sha256": sha256_file(priv_wav),
                    "source_tier": "local_private_self_use",
                    "commercial_ok": True,
                    "commercial_verified": True,
                    "self_use_ok": True,
                }],
            })
            ver_loc = IV.verify_compliance_and_license_blackbox(pdir)
            self.assertEqual(ver_loc["status"], "FAIL", ver_loc)
            self.assertFalse(ver_loc["passed"])
            self.assertFalse(ver_loc["license_ok"])
            self.assertFalse(ver_loc["all_commercial_verified"])
            self.assertTrue(
                any("local_private_self_use_spoofed_commercial_ok" in t for t in ver_loc["invalid_tiers"]),
                ver_loc["invalid_tiers"],
            )
        finally:
            if old_env is None:
                os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)
            else:
                os.environ["SVS_LOCAL_ASSETS_DIR"] = old_env

        # 3. 真实随仓 builtin_svs 资产仍正常通过且 all_commercial_verified=True
        real_sfx = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "self_use_only": False,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "sfx",
                "category": "sfx",
                "filename": real_sfx.name,
                "path": str(real_sfx.resolve()),
                "sha256": sha256_file(real_sfx),
                "source_tier": "builtin_svs",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        ver_ok = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_ok["status"], "PASS", ver_ok)
        self.assertTrue(ver_ok["passed"])
        self.assertTrue(ver_ok["license_ok"])
        self.assertTrue(ver_ok["all_commercial_verified"])

    def test_a5_blackbox_blocks_spoofed_verified_font_symlink_and_outside_project_generated(self) -> None:
        pdir = self.root / "iv_spoof_iter3"
        pdir.mkdir()
        write_json(pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})

        # 1. verified_commercial_font 伪装命名符号链接指向未授权字体（跨平台实测）-> 必须判 FAIL
        unverified_target = self.root / "ProprietaryFont.ttc"
        unverified_target.write_bytes(b"proprietary-font-bytes")
        spoof_link = self.root / "AlimamaShuHeiTi_spoofed.ttc"
        spoof_link.symlink_to(unverified_target)
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "self_use_only": False,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "font",
                "category": "font",
                "filename": spoof_link.name,
                "path": str(spoof_link),
                "sha256": sha256_file(spoof_link),
                "source_tier": "verified_commercial_font",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        ver_font = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_font["status"], "FAIL", ver_font)
        self.assertFalse(ver_font["passed"])
        self.assertFalse(ver_font["license_ok"])
        self.assertFalse(ver_font["all_commercial_verified"])
        self.assertIn(spoof_link.name, ver_font["unverified_fonts"])
        self.assertIn(str(spoof_link), ver_font["file_mismatches"])
        self.assertTrue(any("verified_commercial_font_invalid_path" in t for t in ver_font["invalid_tiers"]), ver_font["invalid_tiers"])

        # 若宿主机存在 macOS STHeiti Medium.ttc，追加真实系统字体符号链接验证
        sys_stheiti = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        if sys_stheiti.is_file():
            sys_spoof = self.root / "AlimamaShuHeiTi_sys_spoofed.ttc"
            sys_spoof.symlink_to(sys_stheiti)
            write_json(pdir / "asset_license_manifest.json", {
                "step": "asset_license_manifest",
                "passed": True,
                "all_commercial_verified": True,
                "self_use_only": False,
                "assets_count": 1,
                "unregistered_count": 0,
                "assets": [{
                    "kind": "font",
                    "category": "font",
                    "filename": sys_spoof.name,
                    "path": str(sys_spoof),
                    "sha256": sha256_file(sys_spoof),
                    "source_tier": "verified_commercial_font",
                    "commercial_ok": True,
                    "commercial_verified": True,
                }],
            })
            ver_sys = IV.verify_compliance_and_license_blackbox(pdir)
            self.assertEqual(ver_sys["status"], "FAIL", ver_sys)
            self.assertFalse(ver_sys["all_commercial_verified"])
            self.assertIn(sys_spoof.name, ver_sys["unverified_fonts"])

        # 2. verified_commercial_font 伪造指向非字体后缀或 local_assets_dir 私有目录 -> 必须判 FAIL
        real_wav = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "font",
                "category": "font",
                "filename": real_wav.name,
                "path": str(real_wav),
                "sha256": sha256_file(real_wav),
                "source_tier": "verified_commercial_font",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        self.assertEqual(IV.verify_compliance_and_license_blackbox(pdir)["status"], "FAIL")

        # 3. project_generated 外部无关路径 / 逃逸符号链接 / 纯文件名均必须判 FAIL
        outside_wav = self.root / "evil_outside_pipe.wav"
        outside_wav.write_bytes(b"outside-audio")
        esc_dir = pdir / "04_generated_broll"
        esc_dir.mkdir(parents=True)
        esc_link = esc_dir / "escaped.wav"
        esc_link.symlink_to(outside_wav)
        for bad_path in (str(outside_wav), str(esc_link), "evil_outside_pipe.wav"):
            bad_sha = sha256_file(outside_wav) if bad_path != "evil_outside_pipe.wav" else "0" * 64
            write_json(pdir / "asset_license_manifest.json", {
                "step": "asset_license_manifest",
                "passed": True,
                "all_commercial_verified": True,
                "assets_count": 1,
                "unregistered_count": 0,
                "assets": [{
                    "kind": "sfx",
                    "category": "sfx",
                    "filename": "evil_outside_pipe.wav",
                    "path": bad_path,
                    "sha256": bad_sha,
                    "source_tier": "project_generated",
                    "commercial_ok": True,
                    "commercial_verified": True,
                }],
            })
            ver_gen = IV.verify_compliance_and_license_blackbox(pdir)
            self.assertEqual(ver_gen["status"], "FAIL", f"project_generated 应拦截越界路径 {bad_path}: {ver_gen}")
            self.assertFalse(ver_gen["all_commercial_verified"])
            self.assertTrue(
                any("project_generated_invalid_path" in t for t in ver_gen["invalid_tiers"]),
                ver_gen["invalid_tiers"],
            )

        # 4. 合法工程内 project_generated（pipeline_dir 下与 ../animation/work 下）应正常 PASS
        legit_broll = esc_dir / "card_01.mp4"
        legit_broll.write_bytes(b"legit-broll")
        anim_work_file = self.root / "animation" / "work" / "scene_01.png"
        anim_work_file.parent.mkdir(parents=True)
        anim_work_file.write_bytes(b"legit-anim")
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "assets_count": 2,
            "unregistered_count": 0,
            "assets": [
                {
                    "kind": "code_broll",
                    "category": "code_broll",
                    "filename": legit_broll.name,
                    "path": str(legit_broll.resolve()),
                    "sha256": sha256_file(legit_broll),
                    "source_tier": "project_generated",
                    "commercial_ok": True,
                    "commercial_verified": True,
                },
                {
                    "kind": "graphic",
                    "category": "graphic",
                    "filename": anim_work_file.name,
                    "path": str(anim_work_file.resolve()),
                    "sha256": sha256_file(anim_work_file),
                    "source_tier": "project_generated",
                    "commercial_ok": True,
                    "commercial_verified": True,
                },
            ],
        })
        ver_gen_ok = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_gen_ok["status"], "PASS", ver_gen_ok)
        self.assertTrue(ver_gen_ok["passed"])
        self.assertTrue(ver_gen_ok["all_commercial_verified"])

    def test_a5_blackbox_blocks_spoofed_font_bytes_and_unbounded_derived_lut(self) -> None:
        pdir = self.root / "iv_spoof_iter4"
        pdir.mkdir()
        write_json(pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})

        # 1. .wav 音频改名为 AlimamaShuHeiTi_audio.ttf -> 魔数与 TTFont 拦截判 FAIL
        real_wav = ASSETS_DIR / "sound_vibe" / "sfx" / "style_01_ui.wav"
        wav_font = self.root / "AlimamaShuHeiTi_audio.ttf"
        shutil.copy2(real_wav, wav_font)
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "font",
                "category": "font",
                "filename": wav_font.name,
                "path": str(wav_font),
                "sha256": sha256_file(wav_font),
                "source_tier": "verified_commercial_font",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        ver_wav = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_wav["status"], "FAIL", ver_wav)
        self.assertIn(wav_font.name, ver_wav["unverified_fonts"])

        # 2. 跨平台真实字体族名不一致拷贝（MaShanZheng 拷贝改名为 AlimamaShuHeiTi）-> 判 FAIL
        real_msz = ASSETS_DIR / "fonts" / "MaShanZheng-Regular.ttf"
        cross_copy = self.root / "AlimamaShuHeiTi_cross_copy.ttf"
        shutil.copy2(real_msz, cross_copy)
        write_json(pdir / "asset_license_manifest.json", {
            "step": "asset_license_manifest",
            "passed": True,
            "all_commercial_verified": True,
            "assets_count": 1,
            "unregistered_count": 0,
            "assets": [{
                "kind": "font",
                "category": "font",
                "filename": cross_copy.name,
                "path": str(cross_copy),
                "sha256": sha256_file(cross_copy),
                "source_tier": "verified_commercial_font",
                "commercial_ok": True,
                "commercial_verified": True,
            }],
        })
        ver_cross = IV.verify_compliance_and_license_blackbox(pdir)
        self.assertEqual(ver_cross["status"], "FAIL", ver_cross)
        self.assertIn(cross_copy.name, ver_cross["unverified_fonts"])

        # 若宿主机存在 STHeiti Medium.ttc，直接字节拷贝改名为 AlimamaShuHeiTi_copy.ttc -> 必须判 FAIL
        sys_stheiti = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        if sys_stheiti.is_file():
            sys_copy = self.root / "AlimamaShuHeiTi_copy.ttc"
            shutil.copyfile(sys_stheiti, sys_copy)
            write_json(pdir / "asset_license_manifest.json", {
                "step": "asset_license_manifest",
                "passed": True,
                "all_commercial_verified": True,
                "assets_count": 1,
                "unregistered_count": 0,
                "assets": [{
                    "kind": "font",
                    "category": "font",
                    "filename": sys_copy.name,
                    "path": str(sys_copy),
                    "sha256": sha256_file(sys_copy),
                    "source_tier": "verified_commercial_font",
                    "commercial_ok": True,
                    "commercial_verified": True,
                }],
            })
            ver_st = IV.verify_compliance_and_license_blackbox(pdir)
            self.assertEqual(ver_st["status"], "FAIL", ver_st)
            self.assertIn(sys_copy.name, ver_st["unverified_fonts"])

        # 3. project_derived_lut 越界（外部 .cube、无 source_path、二进制伪装 .cube、指向系统/外部、源位于 local_assets）必须全部判 FAIL
        real_lut = ASSETS_DIR / "style_spectrum" / "luts" / "style_01.cube"
        outside_cube = self.root / "outside_evil.cube"
        shutil.copy2(real_lut, outside_cube)
        esc_cube = pdir / "escaped_derived.cube"
        esc_cube.symlink_to(outside_cube)
        bin_cube = pdir / "fake_bin_lut.cube"
        shutil.copy2(real_wav, bin_cube)
        good_derived = pdir / "07_blended_lut.cube"
        shutil.copy2(real_lut, good_derived)

        bad_lut_cases = [
            {
                "kind": "lut", "category": "lut", "filename": outside_cube.name,
                "path": str(outside_cube), "sha256": sha256_file(outside_cube),
                "source_tier": "project_derived_lut",
                "source_path": str(real_lut.resolve()), "source_sha256": sha256_file(real_lut),
                "commercial_ok": True, "commercial_verified": True,
            },
            {
                "kind": "lut", "category": "lut", "filename": esc_cube.name,
                "path": str(esc_cube), "sha256": sha256_file(esc_cube),
                "source_tier": "project_derived_lut",
                "source_path": str(real_lut.resolve()), "source_sha256": sha256_file(real_lut),
                "commercial_ok": True, "commercial_verified": True,
            },
            {
                "kind": "lut", "category": "lut", "filename": bin_cube.name,
                "path": str(bin_cube), "sha256": sha256_file(bin_cube),
                "source_tier": "project_derived_lut",
                "source_path": str(real_lut.resolve()), "source_sha256": sha256_file(real_lut),
                "commercial_ok": True, "commercial_verified": True,
            },
            {
                "kind": "lut", "category": "lut", "filename": good_derived.name,
                "path": str(good_derived), "sha256": sha256_file(good_derived),
                "source_tier": "project_derived_lut",
                "commercial_ok": True, "commercial_verified": True,
            },
            {
                "kind": "lut", "category": "lut", "filename": good_derived.name,
                "path": str(good_derived), "sha256": sha256_file(good_derived),
                "source_tier": "project_derived_lut",
                "source_path": str(outside_cube), "source_sha256": sha256_file(outside_cube),
                "commercial_ok": True, "commercial_verified": True,
            },
        ]
        for bad_entry in bad_lut_cases:
            write_json(pdir / "asset_license_manifest.json", {
                "step": "asset_license_manifest",
                "passed": True,
                "all_commercial_verified": True,
                "assets_count": 1,
                "unregistered_count": 0,
                "assets": [bad_entry],
            })
            ver_bad_lut = IV.verify_compliance_and_license_blackbox(pdir)
            self.assertEqual(ver_bad_lut["status"], "FAIL", f"project_derived_lut 应拦截: {bad_entry}")
            self.assertTrue(
                any("project_derived_lut_invalid" in t for t in ver_bad_lut["invalid_tiers"]),
                ver_bad_lut["invalid_tiers"],
            )

        # 4. 合法对照组：经 compliance_guard 真实生成的 project_derived_lut 必须 PASS
        import compliance_guard as CG  # noqa: PLC0415

        legit_pdir = self.root / "iv_legit_derived_lut"
        legit_pdir.mkdir()
        write_json(legit_pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})
        legit_blended = legit_pdir / "07_blended_lut.cube"
        shutil.copy2(real_lut, legit_blended)
        write_json(legit_pdir / "05_subtitles.json", {
            "template_id": "style_01",
            "font_path": str(ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"),
            "entries": [],
        })
        write_json(legit_pdir / "07_color_plan.json", {
            "source_lut_path": str(real_lut.resolve()),
            "lut_path": str(legit_blended.resolve()),
            "lut_strength": 0.6,
        })
        CG.build_asset_license_manifest(legit_pdir)
        ver_legit_lut = IV.verify_compliance_and_license_blackbox(legit_pdir)
        self.assertEqual(ver_legit_lut["status"], "PASS", ver_legit_lut)
        self.assertTrue(ver_legit_lut["passed"])
        self.assertTrue(ver_legit_lut["all_commercial_verified"])


if __name__ == "__main__":
    unittest.main()
