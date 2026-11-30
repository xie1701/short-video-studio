#!/usr/bin/env python3
"""
9:16 原生封面直出、居中 3:4 安全区裁切、第 0 帧封面压制及黑盒/白盒 QA 护栏回归单测。
"""

from __future__ import annotations

import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common as C  # noqa: E402
import independent_verifier as IV  # noqa: E402
import qa_inspector as QA  # noqa: E402
import render_mp4  # noqa: E402
import step9_title_cover as S9  # noqa: E402
from platform_probe import fps_mode_args  # noqa: E402


def _make_9x16_distinct_cover(path: Path, size: tuple[int, int] = (1080, 1920)) -> Image.Image:
    """构造 9:16 高区分度封面：顶带深青、中央安全区亮黄+紫块、底带深红，用于验证无模糊延展与居中裁切。"""
    w, h = size
    im = Image.new("RGB", (w, h), (18, 90, 130))
    dr = ImageDraw.Draw(im)
    y_top = int(round(h * 0.125))
    y_bot = h - y_top
    # 顶部 12.5% 延展区画高对比竖条（若走了模糊填边，方差会被大幅打散）
    for x in range(0, w, 40):
        col = (24, 150, 190) if (x // 40) % 2 == 0 else (16, 48, 86)
        dr.rectangle([x, 0, min(w - 1, x + 39), y_top - 1], fill=col)
    # 中央 3:4 安全区 (y=240..1680 on 1080x1920)
    dr.rectangle([0, y_top, w - 1, y_bot - 1], fill=(240, 200, 36))
    dr.rectangle([int(w * 0.15), int(h * 0.25), int(w * 0.85), int(h * 0.55)], fill=(95, 35, 165))
    dr.rectangle([int(w * 0.20), int(h * 0.62), int(w * 0.80), int(h * 0.80)], fill=(25, 185, 145))
    # 底部 12.5% 延展区
    dr.rectangle([0, y_bot, w - 1, h - 1], fill=(175, 32, 48))
    im.save(path)
    return im


def _make_tone_wav(wav_path: Path, dur_sec: float = 2.0, sr: int = 48000) -> None:
    import wave

    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    # -14 LUFS 左右清晰正弦测试音，避免静音检测告警
    sig = (0.22 * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
    pcm = np.clip(sig * 32767.0, -32767, 32767).astype("<i2")
    stereo = np.column_stack([pcm, pcm]).ravel()
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _extract_single_frame(ffmpeg_bin: str, mp4_path: Path, frame_idx: int, out_jpg: Path) -> Path:
    subprocess.run(
        [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(mp4_path),
            "-vf", f"select='eq(n\\,{frame_idx})',scale=1080:1920",
            *fps_mode_args("passthrough"),
            "-frames:v", "1", "-q:v", "2",
            str(out_jpg),
        ],
        check=True,
    )
    return out_jpg


def _seed_render_pipeline(pdir: Path, dur_sec: float = 2.0, with_sub_at_zero: bool = True) -> tuple[Path, Path]:
    ffmpeg_bin = C.find_bin("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("测试环境缺少 ffmpeg")
    pdir.mkdir(parents=True, exist_ok=True)
    src_mp4 = pdir / "norm_aroll.mp4"
    wav_p = pdir / "08_mixed_master.wav"
    # 纯亮绿底色正片（与封面紫/黄/红完全不同）
    bg = Image.new("RGB", (1080, 1920), (36, 175, 72))
    bg_png = pdir / "aroll_bg.png"
    bg.save(bg_png)
    subprocess.run(
        [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "30", "-t", f"{dur_sec:.3f}", "-i", str(bg_png),
            "-vf", "setsar=1,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", *C.BT709_FFMPEG_ARGS, str(src_mp4),
        ],
        check=True,
    )
    _make_tone_wav(wav_p, dur_sec=dur_sec)

    total_frames = int(round(dur_sec * 30))
    C.write_json(pdir / "01_manifest.json", {
        "items": [{
            "id": "a1",
            "role": "a_roll",
            "normalized_mp4": str(src_mp4),
            "duration_sec": dur_sec,
            "faces": [],
        }]
    })
    C.write_json(pdir / "03_audio_events.json", {
        "step": "03_audio_events",
        "locked_duration_sec": dur_sec,
        "sentences": [
            {
                "id": "s1",
                "text": "实拍施工不混漆",
                "start_sec": 0.0,
                "end_sec": dur_sec,
                "keywords": ["不混漆"],
                "words": [
                    {"word": ch, "start_sec": round(i * 0.2, 3), "end_sec": round((i + 1) * 0.2, 3)}
                    for i, ch in enumerate("实拍施工不混漆")
                ],
            }
        ],
        "events": [],
    })
    C.write_json(pdir / "04_edl.json", {
        "style_id": "style_01",
        "edit_profile": "talking",
        "fps": 30,
        "total_duration_sec": dur_sec,
        "total_frames": total_frames,
        "clips": [{
            "clip_id": "c1",
            "track_role": "a_roll",
            "media_path": str(src_mp4),
            "source_in_sec": 0.0,
            "source_out_sec": dur_sec,
            "timeline_in_sec": 0.0,
            "timeline_out_sec": dur_sec,
            "timeline_in_frame": 0,
            "timeline_out_frame": total_frames,
            "duration_sec": dur_sec,
            "audio_locked": True,
        }],
    })
    entries = []
    if with_sub_at_zero:
        entries.append({
            "id": "sub_001",
            "sentence_id": "s1",
            "text": "实拍施工不混漆",
            "start_sec": 0.0,
            "end_sec": dur_sec,
            "bbox": {"x": 260, "y": 1270, "w": 560, "h": 84},
            "final_bbox": {"x": 260, "y": 1270, "w": 560, "h": 84},
        })
    C.write_json(pdir / "05_subtitles.json", {"template_id": "style_01", "entries": entries})
    C.write_json(pdir / "06_packaging.json", {
        "style_id": "style_01",
        "visual_elements": [{
            "id": "pkg_top_001",
            "kind": "persistent_top_bar",
            "text_or_asset": "老屋施工实录",
            "start_frame": 0,
            "end_frame": total_frames,
            "bbox": {"x": 180, "y": 162, "w": 720, "h": 64},
            "final_bbox": {"x": 180, "y": 162, "w": 720, "h": 64},
        }],
        "sfx_cues": [],
    })
    C.write_json(pdir / "07_color_plan.json", {"clip_plans": []})
    return src_mp4, wav_p


class Cover9x16AndFirstFrameTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_step9_9x16_native_priority_no_blur_pad_and_center_3x4_crop(self) -> None:
        # 1) 同时存在 3x4 与 9x16 原图时，优先命中 9:16 原生图
        pdir = self.root / "proj_9x16"
        pdir.mkdir(parents=True, exist_ok=True)
        C.write_json(pdir / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 10.0,
            "sentences": [{"id": "s1", "text": "底漆面漆绝不混用", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["底漆"]}],
            "events": [],
        })
        C.write_json(pdir / "04_edl.json", {"step": "04_edl", "style_id": "style_01", "fps": 30, "clips": []})
        # 旧 3:4 图（全灰）+ 新 9:16 原生图（顶条纹/中央亮黄紫绿/底深红）
        Image.new("RGB", (900, 1200), (120, 120, 120)).save(pdir / "09_gbro_i2i_cover_3x4.png")
        src_916 = _make_9x16_distinct_cover(pdir / "09_gbro_i2i_cover_9x16.png")

        res = S9.run_step9(pdir, track="store", style_id="style_01")
        self.assertEqual(res["cover_mode"], "gbro_i2i_generated")
        self.assertEqual(res["cover_aspect"], "9x16_native")
        self.assertTrue(res["first_frame_cover_enabled"])
        self.assertEqual(Path(res["gbro_cover_source"]).name, "09_gbro_i2i_cover_9x16.png")

        cov_916_p = pdir / "09_cover.jpg"
        cov_3x4_p = pdir / "09_cover_3x4.jpg"
        feed_p = pdir / "09_cover_360px_feed.jpg"
        self.assertTrue(cov_916_p.is_file())
        self.assertTrue(cov_3x4_p.is_file())
        self.assertTrue(feed_p.is_file())

        with Image.open(cov_916_p) as im916:
            self.assertEqual(im916.size, (1080, 1920))
            arr_out = np.asarray(im916.convert("RGB"), dtype=np.float32)
        arr_src = np.asarray(src_916.convert("RGB"), dtype=np.float32)
        # 顶/底 12.5% 区域无模糊填边、直接高保真直出
        top_mad = float(np.mean(np.abs(arr_out[0:220] - arr_src[0:220])))
        bot_mad = float(np.mean(np.abs(arr_out[1700:1920] - arr_src[1700:1920])))
        self.assertLess(top_mad, 4.0, f"顶部区域不应走模糊延展: top_mad={top_mad:.2f}")
        self.assertLess(bot_mad, 4.0, f"底部区域不应走模糊延展: bot_mad={bot_mad:.2f}")

        # 3:4 封面必须严格等于 9:16 中央 [0:1080, 240:1680] 安全区裁切
        with Image.open(cov_3x4_p) as im34:
            self.assertEqual(im34.size, (1080, 1440))
            arr_34 = np.asarray(im34.convert("RGB"), dtype=np.float32)
        center_mad = float(np.mean(np.abs(arr_34 - arr_src[240:1680])))
        self.assertLess(center_mad, 4.0, f"3:4 封面必须严格居中裁切中央 1080x1440 安全区: mad={center_mad:.2f}")

        # 2) dir_plan["gbro_cover_9x16_path"] 优先级高于本地文件且支持非 1080x1920 同比例缩放到位
        pdir_dp = self.root / "proj_dp_9x16"
        pdir_dp.mkdir(parents=True, exist_ok=True)
        C.write_json(pdir_dp / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 10.0,
            "sentences": [{"id": "s1", "text": "环保印在桶上", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["环保"]}],
            "events": [],
        })
        C.write_json(pdir_dp / "04_edl.json", {"step": "04_edl", "style_id": "style_01", "fps": 30, "clips": []})
        ext_cov = self.root / "custom_9x16.jpg"
        _make_9x16_distinct_cover(ext_cov, size=(720, 1280))
        C.write_json(pdir_dp / "03b_director_plan.json", {"gbro_cover_9x16_path": str(ext_cov)})
        res_dp = S9.run_step9(pdir_dp, track="store", style_id="style_01")
        self.assertEqual(res_dp["cover_aspect"], "9x16_native")
        self.assertEqual(Path(res_dp["gbro_cover_source"]).resolve(), ext_cov.resolve())
        with Image.open(pdir_dp / "09_cover.jpg") as im_dp:
            self.assertEqual(im_dp.size, (1080, 1920))
        with Image.open(pdir_dp / "09_cover_3x4.jpg") as im_dp34:
            self.assertEqual(im_dp34.size, (1080, 1440))

    def test_render_mp4_first_frame_cover_and_blackbox_verification(self) -> None:
        ffmpeg_bin = C.find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("缺少 ffmpeg")

        pdir = self.root / "proj_render_ff"
        _seed_render_pipeline(pdir, dur_sec=2.0, with_sub_at_zero=True)
        _make_9x16_distinct_cover(pdir / "09_gbro_i2i_cover_9x16.png")
        cov_res = S9.run_step9(pdir, track="store", style_id="style_01")
        self.assertTrue(cov_res["first_frame_cover_enabled"])

        # 1) preview=True 不压制第 0 帧封面，也不写回 first_frame_cover_applied
        prev_mp4 = render_mp4.render_mp4(pdir, preview=True)
        self.assertTrue(prev_mp4.is_file())
        cov_after_prev = C.read_json(pdir / "09_title_cover.json")
        self.assertNotIn("first_frame_cover_applied", cov_after_prev)

        # 2) preview=False 正式成片压入第 0 帧封面
        final_mp4 = render_mp4.render_mp4(pdir, preview=False)
        self.assertTrue(final_mp4.is_file())
        cov_after_final = C.read_json(pdir / "09_title_cover.json")
        self.assertIs(cov_after_final.get("first_frame_cover_applied"), True)
        self.assertEqual(cov_after_final.get("first_frame_cover_frames"), 1)

        # 时长与帧数零偏差校验
        probe = C.ffprobe_media(final_mp4)
        streams = probe.get("streams", [])
        v_s = next(s for s in streams if s.get("codec_type") == "video")
        a_s = next(s for s in streams if s.get("codec_type") == "audio")
        v_dur = float(v_s.get("duration") or 0.0)
        a_dur = float(a_s.get("duration") or 0.0)
        self.assertLess(abs(v_dur - 2.0), 0.04, f"视频时长偏移: {v_dur}")
        self.assertLess(abs(v_dur - a_dur), 1.0 / 30.0 + 1e-4, f"音视频时长差超 1 帧: v={v_dur}, a={a_dur}")
        cnt_out = subprocess.check_output([
            "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_frames", "-of", "default=noprint_wrappers=1:nokey=1",
            str(final_mp4),
        ]).decode().strip()
        self.assertEqual(int(cnt_out), 60)

        # 第 0 帧 (n=0) 与 09_cover.jpg 像素对齐，且第 1 帧 (n=1) 立即为绿色正片
        f0 = _extract_single_frame(ffmpeg_bin, final_mp4, 0, self.root / "f0.jpg")
        f1 = _extract_single_frame(ffmpeg_bin, final_mp4, 1, self.root / "f1.jpg")
        f15 = _extract_single_frame(ffmpeg_bin, final_mp4, 15, self.root / "f15.jpg")

        cov_arr = np.asarray(Image.open(pdir / "09_cover.jpg").convert("RGB").resize((270, 480)), dtype=np.float32)
        f0_arr = np.asarray(Image.open(f0).convert("RGB").resize((270, 480)), dtype=np.float32)
        f1_arr = np.asarray(Image.open(f1).convert("RGB").resize((270, 480)), dtype=np.float32)
        f15_arr = np.asarray(Image.open(f15).convert("RGB").resize((270, 480)), dtype=np.float32)

        mad0 = float(np.mean(np.abs(cov_arr - f0_arr)))
        corr0 = float(np.corrcoef(cov_arr.ravel(), f0_arr.ravel())[0, 1])
        self.assertLess(mad0, 18.0, f"第 0 帧与封面 MAD 过大: {mad0:.2f}")
        self.assertGreater(corr0, 0.92, f"第 0 帧与封面相关系数过低: {corr0:.4f}")

        # 第 0 帧底部边缘应为封面深红区（完全压住 t=0 字幕），第 1 帧背景恢复亮绿正片 (G > R + 60)
        f0_bot = f0_arr[435:475, 40:230].mean(axis=(0, 1))
        self.assertGreater(f0_bot[0], f0_bot[1] + 50.0, f"第 0 帧底部未压住正片/字幕: rgb={f0_bot}")
        f1_mid = f1_arr[120:220, 40:230].mean(axis=(0, 1))
        self.assertGreater(f1_mid[1], f1_mid[0] + 60.0, f"第 1 帧未切回绿色正片: rgb={f1_mid}")
        f15_mid = f15_arr[120:220, 40:230].mean(axis=(0, 1))
        self.assertGreater(f15_mid[1], f15_mid[0] + 60.0, f"t=0.5s 帧异常: rgb={f15_mid}")

        # 3) 黑盒 verify_visual_and_subtitle_blackbox & run_blackbox_verification 全检
        sub_res, read_res, color_res, meta_res, freeze_res = IV.verify_visual_and_subtitle_blackbox(
            final_mp4, self.root / "bb_tmp", [(0.0, 2.0)], pipeline_dir=pdir
        )
        self.assertIn("first_frame_cover", sub_res)
        self.assertTrue(sub_res["first_frame_cover"]["passed"], sub_res["first_frame_cover"])
        self.assertEqual(color_res["status"], "PASS", color_res)
        self.assertEqual(freeze_res["status"], "PASS", freeze_res)
        if sub_res.get("ocr_supported"):
            # t==0.0 应被跳过且标记 first_frame_cover_skipped=True，常规帧 t>=0.5s 正常校验
            self.assertEqual(sub_res["frames"][0]["t_sec"], 0.0)
            self.assertTrue(sub_res["frames"][0].get("first_frame_cover_skipped"))
            self.assertEqual(sub_res["frames"][0]["subs"], [])
            self.assertTrue(len(sub_res["frames"][1]["subs"]) >= 1, sub_res["frames"][1])
            self.assertEqual(sub_res["status"], "PASS", sub_res)
            self.assertEqual(read_res["status"], "PASS", read_res)
            self.assertEqual(meta_res["status"], "PASS", meta_res)

        bb_full = IV.run_blackbox_verification(final_mp4, pipeline_dir=pdir, export_mode="mp4")
        bb_by_id = {c["id"]: c for c in bb_full["checks"]}
        self.assertIn("bb_first_frame_cover", bb_by_id)
        self.assertEqual(bb_by_id["bb_first_frame_cover"]["status"], "PASS", bb_by_id["bb_first_frame_cover"])

        # 4) QA 综合体检报告 & 盲审取证包含首帧信息且零内部黑话泄露
        with mock.patch.object(IV, "run_blackbox_verification", return_value=bb_full):
            qa_rep = QA.inspect_video(pdir, final_mp4, export_mode="mp4")
        qa_by_id = {c["id"]: c for c in qa_rep["checks"]}
        self.assertEqual(qa_by_id["bb_first_frame_cover"]["status"], "PASS")
        self.assertEqual(qa_by_id["forbidden_meta_text"]["status"], "PASS", qa_by_id["forbidden_meta_text"])
        self.assertIn("第 0 帧封面", (pdir / "10_qa_report.md").read_text(encoding="utf-8"))
        self.assertIn("第 0 帧封面", (pdir / "10_blind_review_pack.md").read_text(encoding="utf-8"))

        # 5) 若用未压封面的 preview_mp4（或全黑视频）冒充成片送入黑盒核验，bb_first_frame_cover 必须 FAIL 并阻塞
        bb_bad = IV.run_blackbox_verification(prev_mp4, pipeline_dir=pdir, export_mode="mp4")
        bb_bad_by_id = {c["id"]: c for c in bb_bad["checks"]}
        self.assertEqual(bb_bad_by_id["bb_first_frame_cover"]["status"], "FAIL")
        self.assertIn("bb_first_frame_cover", bb_bad["blocking_checks"])

    def test_render_mp4_skips_first_frame_cover_when_disabled(self) -> None:
        ffmpeg_bin = C.find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("缺少 ffmpeg")

        pdir = self.root / "proj_disabled_ff"
        _seed_render_pipeline(pdir, dur_sec=1.5, with_sub_at_zero=False)
        _make_9x16_distinct_cover(pdir / "09_gbro_i2i_cover_9x16.png")
        C.write_json(pdir / "03b_director_plan.json", {"first_frame_cover_enabled": False})
        cov_res = S9.run_step9(pdir, track="store", style_id="style_01")
        self.assertIs(cov_res["first_frame_cover_enabled"], False)

        final_mp4 = render_mp4.render_mp4(pdir, preview=False)
        cov_after = C.read_json(pdir / "09_title_cover.json")
        self.assertIs(cov_after.get("first_frame_cover_applied"), False)
        self.assertEqual(cov_after.get("first_frame_cover_frames"), 0)

        f0 = _extract_single_frame(ffmpeg_bin, final_mp4, 0, self.root / "dis_f0.jpg")
        f0_arr = np.asarray(Image.open(f0).convert("RGB").resize((270, 480)), dtype=np.float32)
        f0_mid = f0_arr[120:220, 40:230].mean(axis=(0, 1))
        self.assertGreater(f0_mid[1], f0_mid[0] + 60.0, f"禁用后第 0 帧应保持绿色正片: rgb={f0_mid}")

    def test_step9_3x4_fallback_compat_sets_3x4_extended(self) -> None:
        pdir = self.root / "proj_3x4_fb"
        pdir.mkdir(parents=True, exist_ok=True)
        C.write_json(pdir / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 8.0,
            "sentences": [{"id": "s1", "text": "老老实实报价", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["报价"]}],
            "events": [],
        })
        C.write_json(pdir / "04_edl.json", {"step": "04_edl", "style_id": "style_01", "fps": 30, "clips": []})
        Image.new("RGB", (900, 1200), (42, 68, 110)).save(pdir / "09_gbro_i2i_cover_3x4.png")

        res = S9.run_step9(pdir, track="store", style_id="style_01")
        self.assertEqual(res["cover_mode"], "gbro_i2i_generated")
        self.assertEqual(res["cover_aspect"], "3x4_extended")
        self.assertIs(res["first_frame_cover_enabled"], True)
        with Image.open(pdir / "09_cover.jpg") as im916:
            self.assertEqual(im916.size, (1080, 1920))
        with Image.open(pdir / "09_cover_3x4.jpg") as im34:
            self.assertEqual(im34.size, (1080, 1440))

    def test_render_mp4_no_overlays_still_applies_first_frame_cover(self) -> None:
        ffmpeg_bin = C.find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("缺少 ffmpeg")

        pdir = self.root / "proj_no_ov"
        _seed_render_pipeline(pdir, dur_sec=1.5, with_sub_at_zero=False)
        C.write_json(pdir / "06_packaging.json", {"style_id": "style_01", "visual_elements": [], "sfx_cues": []})
        _make_9x16_distinct_cover(pdir / "09_gbro_i2i_cover_9x16.png")
        S9.run_step9(pdir, track="store", style_id="style_01")

        final_mp4 = render_mp4.render_mp4(pdir, preview=False)
        cov_after = C.read_json(pdir / "09_title_cover.json")
        self.assertIs(cov_after.get("first_frame_cover_applied"), True)
        self.assertEqual(cov_after.get("first_frame_cover_frames"), 1)

        f0 = _extract_single_frame(ffmpeg_bin, final_mp4, 0, self.root / "noov_f0.jpg")
        f1 = _extract_single_frame(ffmpeg_bin, final_mp4, 1, self.root / "noov_f1.jpg")
        cov_arr = np.asarray(Image.open(pdir / "09_cover.jpg").convert("RGB").resize((270, 480)), dtype=np.float32)
        f0_arr = np.asarray(Image.open(f0).convert("RGB").resize((270, 480)), dtype=np.float32)
        f1_arr = np.asarray(Image.open(f1).convert("RGB").resize((270, 480)), dtype=np.float32)
        self.assertLess(float(np.mean(np.abs(cov_arr - f0_arr))), 18.0)
        f1_mid = f1_arr[120:220, 40:230].mean(axis=(0, 1))
        self.assertGreater(f1_mid[1], f1_mid[0] + 60.0)

    def test_render_mp4_broll_stabilizer_integration_and_fallback(self) -> None:
        ffmpeg_bin = C.find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("缺少 ffmpeg")

        pdir = self.root / "proj_stab"
        aroll_mp4, _ = _seed_render_pipeline(pdir, dur_sec=2.0, with_sub_at_zero=False)
        C.write_json(pdir / "06_packaging.json", {"style_id": "style_01", "visual_elements": [], "sfx_cues": []})

        # 构造一段带高频平移抖动的 1.2s 非代码 b_roll 视频（丰富几何特征保证相位相关稳定追踪）
        broll_mp4 = pdir / "shaky_broll.mp4"
        frames_dir = pdir / "_shaky_frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        for fi in range(36):
            dx = int(round(18.0 * math.sin(fi * 1.45)))
            dy = int(round(14.0 * math.cos(fi * 1.75)))
            im = Image.new("RGB", (540, 960), (24, 30, 44))
            dr = ImageDraw.Draw(im)
            for gx in range(-60, 620, 60):
                dr.line([(gx + dx, 0), (gx + dx, 960)], fill=(70, 95, 130), width=3)
            for gy in range(-60, 1020, 60):
                dr.line([(0, gy + dy), (540, gy + dy)], fill=(70, 95, 130), width=3)
            dr.rectangle([130 + dx, 240 + dy, 410 + dx, 680 + dy], fill=(220, 165, 55), outline=(245, 245, 245), width=6)
            dr.ellipse([200 + dx, 360 + dy, 340 + dx, 500 + dy], fill=(45, 120, 210))
            im.resize((1080, 1920), Image.Resampling.BILINEAR).save(frames_dir / f"f_{fi:04d}.png")
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-framerate", "30", "-i", str(frames_dir / "f_%04d.png"),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", *C.BT709_FFMPEG_ARGS, str(broll_mp4),
            ],
            check=True,
        )

        C.write_json(pdir / "01_manifest.json", {
            "items": [
                {"id": "a1", "role": "a_roll", "normalized_mp4": str(aroll_mp4), "duration_sec": 2.0, "faces": []},
                {"id": "b1", "role": "b_roll", "normalized_mp4": str(broll_mp4), "duration_sec": 1.2, "faces": []},
            ]
        })
        C.write_json(pdir / "04_edl.json", {
            "style_id": "style_01",
            "edit_profile": "talking",
            "fps": 30,
            "total_duration_sec": 2.0,
            "total_frames": 60,
            "clips": [
                {
                    "clip_id": "c1", "track_role": "a_roll", "media_path": str(aroll_mp4),
                    "source_in_sec": 0.0, "source_out_sec": 0.8,
                    "timeline_in_sec": 0.0, "timeline_out_sec": 0.8,
                    "timeline_in_frame": 0, "timeline_out_frame": 24, "duration_sec": 0.8, "audio_locked": True,
                },
                {
                    "clip_id": "c2", "track_role": "b_roll", "media_path": str(broll_mp4),
                    "source_in_sec": 0.0, "source_out_sec": 1.2,
                    "timeline_in_sec": 0.8, "timeline_out_sec": 2.0,
                    "timeline_in_frame": 24, "timeline_out_frame": 60, "duration_sec": 1.2,
                },
            ],
        })

        # 1) 真实调用 stabilize_broll_segment 并缓存到 pipeline_dir / "01_stabilized"
        out_mp4 = render_mp4.render_mp4(pdir, preview=False)
        self.assertTrue(out_mp4.is_file())
        stab_dir = pdir / "01_stabilized"
        self.assertTrue(stab_dir.is_dir())
        stab_mp4s = list(stab_dir.glob("*.mp4"))
        self.assertTrue(stab_mp4s, "非代码抖动 b_roll 应生成 01_stabilized/*.mp4 缓存")
        prof = C.read_json(pdir / "render_profile.json")
        self.assertEqual(prof["broll_stabilizer"]["checked"], 1)
        self.assertEqual(prof["broll_stabilizer"]["stabilized"], 1)

        # 2) 当 stabilize_broll_segment 返回 stabilized=False 时无缝回退走原素材
        pdir_fb = self.root / "proj_stab_fb"
        aroll_fb, _ = _seed_render_pipeline(pdir_fb, dur_sec=1.5, with_sub_at_zero=False)
        C.write_json(pdir_fb / "06_packaging.json", {"style_id": "style_01", "visual_elements": [], "sfx_cues": []})
        C.write_json(pdir_fb / "01_manifest.json", {
            "items": [
                {"id": "b_smooth", "role": "b_roll", "normalized_mp4": str(aroll_fb), "duration_sec": 1.5, "faces": []},
            ]
        })
        C.write_json(pdir_fb / "04_edl.json", {
            "style_id": "style_01", "edit_profile": "talking", "fps": 30,
            "total_duration_sec": 1.5, "total_frames": 45,
            "clips": [{
                "clip_id": "c_b", "track_role": "b_roll", "media_path": str(aroll_fb),
                "source_in_sec": 0.0, "source_out_sec": 1.5,
                "timeline_in_sec": 0.0, "timeline_out_sec": 1.5,
                "timeline_in_frame": 0, "timeline_out_frame": 45, "duration_sec": 1.5,
            }],
        })
        with mock.patch("video_stabilizer.stabilize_broll_segment", return_value={
            "stabilized": False, "out_path": str(aroll_fb), "before_acc": 0.2, "after_acc": 0.2, "reason": "already_smooth"
        }) as m_stab:
            out_fb = render_mp4.render_mp4(pdir_fb, preview=False)
        self.assertEqual(m_stab.call_count, 1)
        self.assertTrue(out_fb.is_file())
        prof_fb = C.read_json(pdir_fb / "render_profile.json")
        self.assertEqual(prof_fb["broll_stabilizer"]["checked"], 1)
        self.assertEqual(prof_fb["broll_stabilizer"]["stabilized"], 0)

        # 3) code_broll 切片不触发稳像
        pdir_code = self.root / "proj_code_no_stab"
        aroll_c, _ = _seed_render_pipeline(pdir_code, dur_sec=1.5, with_sub_at_zero=False)
        C.write_json(pdir_code / "06_packaging.json", {"style_id": "style_01", "visual_elements": [], "sfx_cues": []})
        C.write_json(pdir_code / "04_edl.json", {
            "style_id": "style_01", "edit_profile": "talking", "fps": 30,
            "total_duration_sec": 1.5, "total_frames": 45,
            "clips": [{
                "clip_id": "c_code", "track_role": "code_broll", "media_path": str(aroll_c),
                "source_in_sec": 0.0, "source_out_sec": 1.5,
                "timeline_in_sec": 0.0, "timeline_out_sec": 1.5,
                "timeline_in_frame": 0, "timeline_out_frame": 45, "duration_sec": 1.5,
            }],
        })
        with mock.patch("video_stabilizer.stabilize_broll_segment") as m_code_stab:
            out_code = render_mp4.render_mp4(pdir_code, preview=False)
        self.assertTrue(out_code.is_file())
        self.assertEqual(m_code_stab.call_count, 0)

    def test_render_mp4_hides_persistent_top_bar_during_panels_and_passes_top_safe_y(self) -> None:
        ffmpeg_bin = C.find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("缺少 ffmpeg")

        # 1) 区间减法纯函数验证
        self.assertEqual(
            render_mp4._subtract_time_spans(0.0, 10.0, [(2.0, 4.0), (3.5, 5.0), (7.5, 8.5)]),
            [(0.0, 2.0), (5.0, 7.5), (8.5, 10.0)],
        )

        # 2) style_08 全片常驻顶栏遇到 paper_outline_pip 卡片时段时：
        #    a) 切出卡片前 (0.0..0.8s) 与恢复后 (2.0..3.0s) 显示常驻顶栏，卡片时段 (0.8..2.0s) 暂停隐去
        #    b) build_panel_job_spec 提前收到正确的 top_safe_y (>= 356)
        pdir = self.root / "proj_topbar_hide"
        aroll_mp4, _ = _seed_render_pipeline(pdir, dur_sec=3.0, with_sub_at_zero=False)
        C.write_json(pdir / "04_edl.json", {
            "style_id": "style_08",
            "edit_profile": "talking",
            "fps": 30,
            "total_duration_sec": 3.0,
            "total_frames": 90,
            "clips": [
                {
                    "clip_id": "c0", "track_role": "a_roll", "media_path": str(aroll_mp4),
                    "source_in_sec": 0.0, "source_out_sec": 0.8,
                    "timeline_in_sec": 0.0, "timeline_out_sec": 0.8,
                    "timeline_in_frame": 0, "timeline_out_frame": 24, "duration_sec": 0.8, "audio_locked": True,
                },
                {
                    "clip_id": "c1_panel", "track_role": "a_roll", "media_path": str(aroll_mp4),
                    "source_in_sec": 0.8, "source_out_sec": 2.0,
                    "timeline_in_sec": 0.8, "timeline_out_sec": 2.0,
                    "timeline_in_frame": 24, "timeline_out_frame": 60, "duration_sec": 1.2, "audio_locked": True,
                    "pip_layout": {
                        "mode": "paper_outline_pip",
                        "variant": "s08_sketchnote",
                        "panel_title": "空间腾出秩序",
                        "panel_lines": ["每天扔1件", "空间自然顺"],
                    },
                },
                {
                    "clip_id": "c2", "track_role": "a_roll", "media_path": str(aroll_mp4),
                    "source_in_sec": 2.0, "source_out_sec": 3.0,
                    "timeline_in_sec": 2.0, "timeline_out_sec": 3.0,
                    "timeline_in_frame": 60, "timeline_out_frame": 90, "duration_sec": 1.0, "audio_locked": True,
                },
            ],
        })
        C.write_json(pdir / "06_packaging.json", {
            "style_id": "style_08",
            "visual_elements": [{
                "id": "tb_001",
                "kind": "persistent_top_bar",
                "top_bar_mode": "s08_slash_dual_top_left",
                "text_or_asset": "旧房翻新",
                "subtext": "每天扔1件",
                "start_frame": 0,
                "end_frame": 90,
                "bbox": {"x": 72, "y": 164, "w": 640, "h": 152},
                "final_bbox": {"x": 72, "y": 164, "w": 640, "h": 152},
            }],
            "sfx_cues": [],
        })

        import motion_html_renderer as mhr  # noqa: E402
        seen_panel_layouts: list[dict] = []
        orig_build_panel = mhr.build_panel_job_spec

        def _spy_build_panel(pip_layout, dur_sec=None, style_id=""):
            seen_panel_layouts.append(dict(pip_layout))
            return orig_build_panel(pip_layout, dur_sec=dur_sec, style_id=style_id)

        captured_overlays: list[tuple] = []
        orig_composite = render_mp4._composite_layers

        def _spy_composite(ff_bin, v_in, ovs, out_p, w_dir, **kwargs):
            captured_overlays.extend(ovs)
            return orig_composite(ff_bin, v_in, ovs, out_p, w_dir, **kwargs)

        with (
            mock.patch.object(mhr, "build_panel_job_spec", side_effect=_spy_build_panel),
            mock.patch.object(render_mp4, "_composite_layers", side_effect=_spy_composite),
        ):
            out_mp4 = render_mp4.render_mp4(pdir, preview=False)

        self.assertTrue(out_mp4.is_file())
        self.assertTrue(seen_panel_layouts, "build_panel_job_spec 应被调用")
        self.assertGreaterEqual(int(seen_panel_layouts[0].get("top_safe_y") or 0), 356, seen_panel_layouts[0])

        # 常驻顶栏应被拆分为 [0.0, 0.8] 与 [2.0, 3.0] 两段，卡片期间 [0.8, 2.0] 不应有顶栏叠加
        tb_spans = sorted((round(ov[3], 3), round(ov[4], 3)) for ov in captured_overlays if "pkg_000" in str(ov[0]))
        self.assertEqual(tb_spans, [(0.0, 0.8), (2.0, 3.0)], f"常驻顶栏时间窗应扣除卡片区间: {tb_spans}")


if __name__ == "__main__":
    unittest.main()
