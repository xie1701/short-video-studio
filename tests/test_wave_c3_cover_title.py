#!/usr/bin/env python3
"""
Wave C — C3 回归单测：
1. 9:16 封面延展：2D 等比扩放 + radius=42 高斯虚化 + 自适应亮度柔化，消灭 12px→280px 1D 条纹拉伸。
2. 顶部主大字与描边/阴影安全边界：fit_text_line 与 _fit_text 计入 stroke_width / shadow_dx，右缘严格 <= SAFE_ZONE["x_max"] (880) 与 four_corner_editorial 内框 (868)。
3. 多句语义标题与封面双行文案：_clean_cover_keywords / _extract_clean_clauses / run_step9 / build_publish_copy_pack 消灭病句残片与机械拼接。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common as C  # noqa: E402
import step9_title_cover as S9  # noqa: E402


class WaveC3CoverTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_minimal_audio_and_edl(
        self,
        pipe_dir: Path,
        sentences: list[dict],
        style_id: str = "style_11",
    ) -> None:
        pipe_dir.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 12.0,
            "sentences": sentences,
            "events": [],
        })
        C.write_json(pipe_dir / "04_edl.json", {
            "step": "04_edl",
            "style_id": style_id,
            "fps": 30,
            "total_frames": 360,
            "clips": [],
        })

    # ── C3-1: 9:16 延展 2D 高斯虚化，零 1D 条纹重复 ────────────────────────
    def test_c3_1_916_cover_extension_smooth_2d_blur_no_1d_stripe_repetition(self) -> None:
        # 1) 深色高纹理条纹 3:4 原图：顶/底 12px 为高反差竖条纹，而 y=30..160 为深海蓝平滑区
        # 若走旧 12px→280px 1D 垂直拉伸，y=0..220 会全段重复顶部亮条纹且行间完全雷同；
        # 改为 ImageOps.fit + GaussianBlur(42) 后，延展带呈现平滑 2D 虚化过渡且亮暗随原图纵向分布渐变。
        pipe_dark = self.root / "ext_dark"
        self._write_minimal_audio_and_edl(
            pipe_dark,
            [{"id": "s1", "text": "单人口播三秒留住观众", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["口播"]}],
            style_id="style_09",
        )
        src_dark = Image.new("RGB", (900, 1200), (16, 26, 46))
        dr = ImageDraw.Draw(src_dark)
        # 顶部 0..10px 画强对比黑白/青黄竖条纹，y=45..160 画暗橙色块，底部同理
        for x in range(0, 900, 18):
            col = (240, 220, 60) if (x // 18) % 2 == 0 else (20, 140, 220)
            dr.rectangle([x, 0, x + 17, 10], fill=col)
            dr.rectangle([x, 1189, x + 17, 1199], fill=col)
        dr.rectangle([0, 45, 900, 160], fill=(120, 48, 28))
        dr.rectangle([0, 1040, 900, 1155], fill=(120, 48, 28))
        src_dark_p = pipe_dark / "09_gbro_i2i_cover_3x4.png"
        src_dark.save(src_dark_p)

        res = S9.run_step9(pipe_dark, track="creator", style_id="style_09")
        self.assertEqual(res["cover_mode"], "gbro_i2i_generated")
        with Image.open(pipe_dark / "09_cover_3x4.jpg") as im34:
            self.assertEqual(im34.size, (1080, 1440))
        with Image.open(pipe_dark / "09_cover.jpg") as im916:
            self.assertEqual(im916.size, (1080, 1920))
            arr = np.asarray(im916.convert("RGB"), dtype=np.float32)

        # 顶/底 220px 延展带必须 2D 平滑：相邻像素差分极小、水平列条纹已被 GaussianBlur(42) 彻底打散
        top_band = arr[0:200, :, :]
        bot_band = arr[1720:1920, :, :]
        for band_name, band in (("top", top_band), ("bot", bot_band)):
            horiz_col_std = float(np.std(np.mean(band, axis=(0, 2))))
            self.assertLess(
                horiz_col_std, 12.0,
                f"{band_name} 延展带不应保留 1D 竖条纹重复结构 (std={horiz_col_std:.2f})",
            )
            max_adj_diff = float(np.max(np.abs(np.diff(band, axis=0))))
            self.assertLess(max_adj_diff, 8.0, f"{band_name} 延展带垂直过渡应平滑 (max_diff={max_adj_diff:.2f})")
            # 确认不是把 y=0..10 的亮青/亮黄条纹死板铺满整个 200px 顶部带（0.68 压暗 + 2D 背景融合）
            band_luma = float(np.mean(0.2126 * band[:, :, 0] + 0.7152 * band[:, :, 1] + 0.0722 * band[:, :, 2]))
            self.assertLess(band_luma, 100.0, f"{band_name} 深色封面的延展带应柔和压暗 ({band_luma:.1f})")

        # 2) 浅底封面 (mean_luma >= 170) 自动切换柔光 (0.94 + light veil)，不得压成灰脏黑边
        pipe_light = self.root / "ext_light"
        self._write_minimal_audio_and_edl(
            pipe_light,
            [{"id": "s1", "text": "极简留白封面测试", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["极简"]}],
            style_id="style_05",
        )
        src_light = Image.new("RGB", (900, 1200), (242, 244, 248))
        dl = ImageDraw.Draw(src_light)
        dl.rectangle([160, 260, 740, 920], fill=(35, 42, 58))
        src_light.save(pipe_light / "09_gbro_i2i_cover_3x4.png")

        S9.run_step9(pipe_light, track="creator", style_id="style_05")
        with Image.open(pipe_light / "09_cover.jpg") as im_light:
            arr_l = np.asarray(im_light.convert("RGB"), dtype=np.float32)
        top_luma = float(np.mean(0.2126 * arr_l[0:200, :, 0] + 0.7152 * arr_l[0:200, :, 1] + 0.0722 * arr_l[0:200, :, 2]))
        bot_luma = float(np.mean(0.2126 * arr_l[1720:1920, :, 0] + 0.7152 * arr_l[1720:1920, :, 1] + 0.0722 * arr_l[1720:1920, :, 2]))
        self.assertGreaterEqual(top_luma, 200.0, f"浅底封面顶部延展应保持柔和亮底而非灰脏黑边: {top_luma:.1f}")
        self.assertGreaterEqual(bot_luma, 200.0, f"浅底封面底部延展应保持柔和亮底而非灰脏黑边: {bot_luma:.1f}")

    # ── C3-2: 顶部大字 + stroke_width=7 严格落入 SAFE_ZONE 与内框 ──────────
    def test_c3_2_fit_text_line_and_cover_layouts_respect_safe_zone_with_stroke(self) -> None:
        font_path = C.find_commercial_font(["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "NotoSansSC-Bold.ttf"])
        probe_img = Image.new("RGBA", (C.CANVAS_WIDTH, C.CANVAS_HEIGHT), (0, 0, 0, 0))
        probe_draw = ImageDraw.Draw(probe_img)

        long_headline = "为什么大家都在拍口播视频依然很难留住观众"
        # 1) 直接验证 common.fit_text_line(stroke_width=7, shadow_dx=4) 不会超出 max_width
        draw_x = 84
        max_w = C.SAFE_ZONE["x_max"] - draw_x - 20  # 776
        fnt, fitted = C.fit_text_line(
            probe_draw, long_headline, font_path,
            max_width=max_w, max_size=106, min_size=42,
            stroke_width=7, shadow_dx=4,
        )
        bb = probe_draw.textbbox((draw_x, 326), fitted, font=fnt, stroke_width=7)
        self.assertLessEqual(
            bb[2] + 4, C.SAFE_ZONE["x_max"],
            f"fit_text_line 含 stroke_width=7 与 shadow_dx=4 右边缘 {bb[2]+4} 越过 SAFE_ZONE[x_max]={C.SAFE_ZONE['x_max']}",
        )

        # 2) 验证 step9_title_cover._fit_text 传入 draw_x & max_right=868 (four_corner_editorial 内框)
        fnt_ed, fitted_ed = S9._fit_text(
            probe_draw, long_headline, font_path, 96, 800, min_size=36,
            stroke_width=6, shadow_dx=3, draw_x=96, max_right=868,
        )
        bb_ed = probe_draw.textbbox((96, 286), fitted_ed, font=fnt_ed, stroke_width=6)
        self.assertLessEqual(bb_ed[2] + 3, 868, f"four_corner_editorial 描边+投影右边缘 {bb_ed[2]+3} 撞入 868px 框线")

        # 3) 实测 run_step9 在不同封面路径渲染出的真实像素边界（hook 用超长无逗号句压测最大宽度）
        sents = [{"id": "s1", "text": "为什么拍口播最贵的不是设备而是前期脚本节奏", "start_sec": 0.0, "end_sec": 4.0, "keywords": ["口播脚本", "前期节奏"]}]
        drawn_calls: list[tuple[str, int, int, int]] = []
        orig_text_fn = ImageDraw.ImageDraw.text

        def _spy_text(self_d, xy, text, *args, **kwargs):
            sw = int(kwargs.get("stroke_width", 0) or 0)
            f = kwargs.get("font")
            anchor = kwargs.get("anchor")
            if f is not None and not anchor and isinstance(xy, (tuple, list)) and len(xy) >= 2:
                bx = int(xy[0])
                tbb = self_d.textbbox((bx, int(xy[1])), str(text), font=f, stroke_width=sw)
                drawn_calls.append((str(text), bx, int(tbb[2]), sw))
            return orig_text_fn(self_d, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", _spy_text):
            # 3a. use_gbro_poster (style_11)
            p_gbro = self.root / "layout_gbro"
            self._write_minimal_audio_and_edl(p_gbro, sents, style_id="style_11")
            drawn_calls.clear()
            S9.run_step9(p_gbro, track="creator", style_id="style_11")
            self.assertTrue(drawn_calls)
            for txt_s, bx, r_edge, sw in drawn_calls:
                self.assertLessEqual(r_edge, C.SAFE_ZONE["x_max"], f"gbro_poster 文本 {txt_s!r} 右缘 {r_edge} > 880")

            # 3b. four_corner_editorial (style_06, 无 03b_director_plan.json)
            p_ed = self.root / "layout_editorial"
            self._write_minimal_audio_and_edl(p_ed, sents, style_id="style_06")
            drawn_calls.clear()
            S9.run_step9(p_ed, track="store", style_id="style_06")
            self.assertTrue(drawn_calls)
            for txt_s, bx, r_edge, sw in drawn_calls:
                self.assertLessEqual(r_edge, 868, f"four_corner_editorial 文本 {txt_s!r} 右缘 {r_edge} > 内框 868")

            # 3c. 模拟 top_giant_bottom_sub（style_02 默认走 gbro_poster，这里显式验证非 editorial 分支被调到时的渲染边界）
            # 直接通过覆盖 use_gbro_poster 的 style_entry 测试 top_giant_bottom_sub 路径不可行则校验 _fit_text 与 real draw
            orig_load_entry = S9.load_style_spectrum_entry
            with patch.object(S9, "load_style_spectrum_entry", side_effect=lambda sid: {**(orig_load_entry(sid) or {}), "title_cover_layout": {"layout_id": "top_giant_bottom_sub"}}):
                # 注：top_giant_bottom_sub 当前与 use_gbro_poster 共用触发条件时，至少确保 SAFE_ZONE 绝不越界
                p_tg = self.root / "layout_top_giant"
                self._write_minimal_audio_and_edl(p_tg, sents, style_id="style_10")
                drawn_calls.clear()
                S9.run_step9(p_tg, track="creator", style_id="style_10")
                for txt_s, bx, r_edge, sw in drawn_calls:
                    self.assertLessEqual(r_edge, C.SAFE_ZONE["x_max"], f"top_giant 文本 {txt_s!r} 右缘 {r_edge} > 880")

    # ── C3-3: 语义关键词清洗 + 多句语义标题 + 双行封面去病句 ──────────────
    def test_c3_3_semantic_titles_and_cover_copy_no_chop_or_mechanical_templates(self) -> None:
        # 1) _clean_cover_keywords 过滤 CTA、量词碎片段 ("一条口播视频") 与虚词残片 ("是拍摄是")
        sents_dirty = [
            {"id": "s1", "text": "拍一条口播视频，最贵的不是拍摄是后期节奏没卡准", "start_sec": 0.0, "end_sec": 4.0, "keywords": ["一条口播视频", "是拍摄是", "评论区", "其实"]},
            {"id": "s2", "text": "很多人一上来就买设备，其实前三秒留不住人全白搭", "start_sec": 4.2, "end_sec": 8.0, "keywords": ["前三秒", "留不住人"]},
            {"id": "s3", "text": "把开头废话剪掉，观众自然愿意往下看", "start_sec": 8.2, "end_sec": 11.5, "keywords": ["点赞", "关注"]},
        ]
        cleaned_kws = S9._clean_cover_keywords(sents_dirty, raw_kps=["一条口播视频", "是拍摄是", "评论区"])
        self.assertNotIn("一条口播视频", cleaned_kws)
        self.assertNotIn("是拍摄是", cleaned_kws)
        self.assertNotIn("评论区", cleaned_kws)
        self.assertNotIn("其实", cleaned_kws)
        self.assertIn("口播视频", cleaned_kws)

        # 2) creator 轨完整 run_step9：零机械模板、零“一条口播视频”/“是拍摄是”/半截断词
        pipe_creator = self.root / "sem_creator"
        self._write_minimal_audio_and_edl(pipe_creator, sents_dirty, style_id="style_11")
        res_c = S9.run_step9(pipe_creator, track="creator", style_id="style_11")

        joined_artifacts = "\n".join([
            (pipe_creator / "09_title_cover.md").read_text(encoding="utf-8"),
            (pipe_creator / "09_publish_copy_pack.md").read_text(encoding="utf-8"),
            (pipe_creator / "09_gbro_cover_prompt.md").read_text(encoding="utf-8"),
            json.dumps(res_c["titles"], ensure_ascii=False),
            res_c["cover_main"],
            res_c["cover_sub"],
        ])
        for banned in ("放在一起看", "摆在一起看", "一条口播视频", "是拍摄是", "少走弯路的一条实操细节", "实地真算账"):
            self.assertNotIn(banned, joined_artifacts, f"产物中不得再出现病句/机械模板 {banned!r}:\n{joined_artifacts}")

        l1, l2 = res_c["cover_main"].split("\n")
        self.assertTrue(len(l1) >= 2 and len(l2) >= 2 and l1 != l2, (l1, l2))
        self.assertNotIn(l1[-1], S9._COVER_DANGLING_CHARS, f"封面行1停在虚词: {l1}")
        self.assertNotIn(l2[-1], S9._COVER_DANGLING_CHARS, f"封面行2停在虚词: {l2}")

        # 3) store 轨非成本主题：不得强塞“真实成本摊开算一遍”
        sents_store = [
            {"id": "s1", "text": "每天凌晨四点起床熬汤，底料绝对不用预制包", "start_sec": 0.0, "end_sec": 3.8, "keywords": ["现熬老汤", "预制包"]},
            {"id": "s2", "text": "老客喝一口就能分辨，新鲜大骨熬够六小时", "start_sec": 4.0, "end_sec": 8.0, "keywords": ["大骨熬汤", "六小时"]},
        ]
        pipe_store = self.root / "sem_store"
        self._write_minimal_audio_and_edl(pipe_store, sents_store, style_id="style_01")
        res_s = S9.run_step9(pipe_store, track="store", style_id="style_01")
        store_text = "\n".join([
            (pipe_store / "09_title_cover.md").read_text(encoding="utf-8"),
            (pipe_store / "09_publish_copy_pack.md").read_text(encoding="utf-8"),
            json.dumps(res_s["titles"], ensure_ascii=False),
        ])
        self.assertNotIn("真实成本摊开算一遍", store_text)
        self.assertNotIn("摆在一起看", store_text)
        sl1, sl2 = res_s["cover_main"].split("\n")
        self.assertNotEqual(sl1, sl2)
        self.assertNotIn(sl1[-1], S9._COVER_DANGLING_CHARS)
        self.assertNotIn(sl2[-1], S9._COVER_DANGLING_CHARS)

    # ── C3-4: 真实114s口播/英文素材名过滤 + --code-html 封面不截断不重叠 ─────
    def test_c3_4_real_transcript_noise_asset_leaks_and_code_html_cover_layout(self) -> None:
        # 1) 噪声 ASR 残片与英文素材名过滤
        sents_real = [
            {"id": "s0", "text": "一条口播视频", "start_sec": 0.0, "end_sec": 1.2, "keywords": ["口播视频"]},
            {"id": "s1", "text": "拍一条口播视频最贵的不是拍摄是把想法讲清楚", "start_sec": 1.3, "end_sec": 4.2, "keywords": ["是拍摄是", "法讲清楚", "charcoal"]},
            {"id": "s2", "text": "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走", "start_sec": 4.3, "end_sec": 7.5, "keywords": ["口播前秒", "人留住", "lamb", "broll"]},
            {"id": "s3", "text": "最常见的问题不是设备不够贵", "start_sec": 7.6, "end_sec": 9.8, "keywords": ["备不够贵", "常见"]},
            {"id": "s4", "text": "第一步写稿第二步录音", "start_sec": 10.0, "end_sec": 11.8, "keywords": ["二步录音"]},
            {"id": "s5", "text": "第三步才是剪辑", "start_sec": 12.0, "end_sec": 13.5, "keywords": ["第三步", "是剪辑"]},
        ]
        cleaned = S9._clean_cover_keywords(
            sents_real,
            raw_kps=["法讲清楚", "口播前秒", "人留住", "charcoal", "lamb", "备不够贵", "二步录音", "是拍摄是"],
        )
        for bad_kw in ("法讲清楚", "口播前秒", "人留住", "charcoal", "lamb", "broll", "备不够贵", "二步录音", "是拍摄是", "常见"):
            self.assertNotIn(bad_kw, cleaned, f"噪声残片/英文素材词不得留存: {cleaned}")

        # 2) 真实 114s 剧本 + 污染的 03b_director_plan.json + 英文 broll_charcoal_fire 索引
        pipe_real = self.root / "real_114s_store"
        self._write_minimal_audio_and_edl(pipe_real, sents_real, style_id="style_01")
        C.write_json(pipe_real / "03b_director_plan.json", {
            "style_id": "style_01",
            "cover_copy": {
                "headline_top": "一条口播视频",
                "highlight_badge": "才是剪辑",
                "sub_line": "charcoal",
                "gbro_style": "style-03",
                "dish_or_subject": "charcoal",
            },
            "gbro_cover_spec": {
                "gbro_style": "style-03",
                "dish_or_subject": "charcoal",
                "headline_top": "一条口播视频",
                "highlight_badge": "才是剪辑",
                "sub_line": "charcoal",
            },
            "acts": [],
        })
        C.write_json(pipe_real / "00_visual_index.json", {
            "clips": [
                {"filename": "broll_charcoal_fire.mp4", "tags": ["charcoal", "fire", "明档现秤实拍"], "description": ""},
            ]
        })
        res_real = S9.run_step9(pipe_real, track="store", style_id="style_01")
        real_all = "\n".join([
            (pipe_real / "09_title_cover.md").read_text(encoding="utf-8"),
            (pipe_real / "09_publish_copy_pack.md").read_text(encoding="utf-8"),
            (pipe_real / "09_gbro_cover_prompt.md").read_text(encoding="utf-8"),
            json.dumps(res_real["titles"], ensure_ascii=False),
            res_real["cover_main"],
            res_real["cover_sub"],
            str((res_real.get("gbro_cover_handoff") or {}).get("dish_or_subject") or ""),
        ])
        for forbidden in ("一条口播视频", "才是剪辑", "charcoal", "口播前秒", "粤语实拍"):
            self.assertNotIn(forbidden, real_all, f"不得泄漏 {forbidden!r}:\n{real_all}")
        self.assertIsNone(re.search(r"(?<!想)法讲清楚", real_all), f"不得泄漏断词 '法讲清楚':\n{real_all}")
        self.assertNotIn("人留住", real_all.replace("把人留住", ""))

        # 3) --mode code-video --code-html 封面：不截出 "拍口播前3秒就能"，且顶部头牌不与 HTML <h1>/底部指标卡重叠
        pipe_cv = self.root / "code_html_cov"
        sents_cv = [
            {"id": "s0", "text": "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走？", "start_sec": 0.0, "end_sec": 4.5, "keywords": ["3秒", "口播前秒", "人留住"]},
            {"id": "s1", "text": "最常见的问题不是设备不够贵，而是开口前两秒还在客套寒暄。", "start_sec": 4.6, "end_sec": 8.2, "keywords": ["两秒", "常见", "备不够贵"]},
            {"id": "s2", "text": "真正有用的做法是第一句直接亮出反差结果，让画面跟着结论走。", "start_sec": 8.3, "end_sec": 12.0, "keywords": ["真正有", "反差结果", "让画面"]},
        ]
        pipe_cv.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_cv / "00_code_spec.json", {
            "mode": "code_video",
            "title": "为什么别人拍口播前3秒就能",
            "one_idea": "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走？ 最常见的问题不是设备不够贵，",
        })
        # 合成一张带顶部亮白 H1 (y=240..360) 与底部指标卡 (y=1380..1580) 的 code_broll 视频帧
        html_frame = Image.new("RGB", (C.CANVAS_WIDTH, C.CANVAS_HEIGHT), (12, 18, 32))
        hd = ImageDraw.Draw(html_frame)
        hd.rectangle([90, 220, 990, 380], fill=(235, 240, 250))  # 模拟 HTML <h1> 亮块
        hd.rectangle([90, 1360, 990, 1580], fill=(220, 175, 55))  # 模拟底部指标卡亮块
        frame_png = pipe_cv / "html_src.png"
        html_frame.save(frame_png)
        html_mp4 = pipe_cv / "code_scene_01.mp4"
        ffmpeg = C.find_bin("ffmpeg")
        self.assertIsNotNone(ffmpeg)
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-i", str(frame_png),
             "-t", "1.0", "-r", "30", "-pix_fmt", "yuv420p", str(html_mp4)],
            check=True,
        )
        C.write_json(pipe_cv / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 12.0,
            "sentences": sents_cv,
            "events": [],
        })
        C.write_json(pipe_cv / "04_edl.json", {
            "step": "04_edl",
            "style_id": "style_01",
            "code_video_mode": True,
            "fps": 30,
            "total_frames": 360,
            "clips": [{
                "clip_id": "cs_01",
                "track_role": "code_broll",
                "source_is_code_scene": True,
                "media_path": str(html_mp4),
                "source_in_sec": 0.0,
                "source_out_sec": 1.0,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 1.0,
            }],
        })

        res_cv = S9.run_step9(pipe_cv, track="creator", style_id="style_01", code_cover_4k=False)
        cv_all = "\n".join([
            (pipe_cv / "09_title_cover.md").read_text(encoding="utf-8"),
            (pipe_cv / "09_publish_copy_pack.md").read_text(encoding="utf-8"),
            (pipe_cv / "09_gbro_cover_prompt.md").read_text(encoding="utf-8"),
            json.dumps(res_cv["titles"], ensure_ascii=False),
            res_cv["cover_main"],
            res_cv["cover_sub"],
        ])
        self.assertIsNone(
            re.search(r"拍口播前3秒就能(?!把人留住)", cv_all),
            f"code-html 产物不得包含截断词 '拍口播前3秒就能':\n{cv_all}",
        )
        self.assertNotIn("口播前秒", cv_all)
        self.assertIsNone(re.search(r"(?<!设)备不够贵", cv_all), cv_all)
        self.assertIsNone(re.search(r"真正有(?!用)", cv_all), cv_all)
        self.assertFalse(res_cv["cover_main"].endswith("就能"), res_cv["cover_main"])
        cv_l1, cv_l2 = res_cv["cover_main"].split("\n")
        self.assertFalse(cv_l1.endswith(("就能", "把", "是")), cv_l1)
        self.assertFalse(cv_l2.endswith(("就能", "把", "是")), cv_l2)
        self.assertNotIn(cv_l1[-1], S9._COVER_DANGLING_CHARS)
        self.assertNotIn(cv_l2[-1], S9._COVER_DANGLING_CHARS)
        self.assertTrue(res_cv["thumb_180_legible_ok"])

        # 验证 09_cover.jpg 底部指标区 y=1320..1460 不被黄色 pill 压盖，顶部 y=250..520 为深色头牌底
        with Image.open(pipe_cv / "09_cover.jpg") as im_cv:
            arr_cv = np.asarray(im_cv.convert("RGB"), dtype=np.float32)
        # 左上纯背景空白区 (x=20..70, y=260..420) 必须维持深色暗底，证明 HTML <h1> 已被缩放移入下方展示卡
        top_margin_luma = float(np.mean(arr_cv[260:420, 20:70, :]))
        self.assertLess(top_margin_luma, 35.0, f"顶部头牌边区应为深色独立暗底，不应被原图 <h1> 亮块穿底: {top_margin_luma:.1f}")
        # 底部指标卡位置 (y=1340..1440, x=90..150) 不应被亮黄 pill (#FFE135) 压死
        bot_strip = arr_cv[1340:1440, 90:150, :]
        yellow_ratio = float(np.mean((bot_strip[:, :, 0] > 235) & (bot_strip[:, :, 1] > 210) & (bot_strip[:, :, 2] < 80)))
        self.assertLess(yellow_ratio, 0.05, f"code-html 封面底部不应压盖黄色大字胶囊: yellow_ratio={yellow_ratio:.3f}")

    # ── C3-4: 账号常驻形象照 / 指定主角照 / 活动合照双焦点封面 ───────────────
    def test_c3_4_custom_hero_and_group_photo_override_video_frame_and_preserve_gbro_ref(self) -> None:
        sents = [
            {"id": "s0", "text": "老房翻新收两三万反而亏钱，买十八个箱子替业主打包", "start_sec": 0.0, "end_sec": 4.2, "keywords": ["老房翻新", "十八个箱子"]},
            {"id": "s1", "text": "门口接待多位到访嘉宾与老邻居参观体验", "start_sec": 4.3, "end_sec": 8.0, "keywords": ["嘉宾参观", "实拍"]},
        ]

        def _make_portrait(path: Path) -> None:
            im = Image.new("RGB", (900, 1200), (225, 212, 194))
            d = ImageDraw.Draw(im)
            d.ellipse([300, 260, 600, 600], fill=(216, 168, 136))
            d.rectangle([220, 640, 680, 1180], fill=(92, 134, 178))
            im.save(path)

        def _make_group(path: Path) -> None:
            im = Image.new("RGB", (1200, 900), (42, 34, 28))
            d = ImageDraw.Draw(im)
            d.rectangle([80, 180, 1120, 320], fill=(186, 36, 36))
            d.rectangle([120, 620, 1080, 780], fill=(196, 40, 40))
            im.save(path)

        # 1) 账号目录常驻形象照 account_cover_config.json 自动生效（即使无 A-roll 镜头也能产出图1人脸参考）
        acc_dir = self.root / "accounts" / "sample_store"
        pipe_acc = acc_dir / "projects" / "ep_acc" / "pipeline"
        self._write_minimal_audio_and_edl(pipe_acc, sents, style_id="style_17")
        hero_acc = self.root / "host_portrait.png"
        _make_portrait(hero_acc)
        C.write_json(acc_dir / "account_cover_config.json", {"hero_photo": str(hero_acc)})

        with patch.object(S9, "inspect_images", return_value={}):
            res_acc = S9.run_step9(pipe_acc, track="store", style_id="style_17")
        self.assertEqual(res_acc["cover_mode"], "custom_hero_photo")
        self.assertTrue((pipe_acc / "09_host_face_ref.png").is_file())
        handoff_acc = res_acc["gbro_cover_handoff"]
        self.assertIsNotNone(handoff_acc)
        self.assertEqual((handoff_acc.get("figure_1_face_ref") or {}).get("source_kind"), "user_hero_photo")
        self.assertTrue(res_acc["thumb_180_legible_ok"])
        with Image.open(pipe_acc / "09_cover.jpg") as im_a, Image.open(pipe_acc / "09_cover_3x4.jpg") as im_a34:
            self.assertEqual(im_a.size, (1080, 1920))
            self.assertEqual(im_a34.size, (1080, 1440))

        # 2) 单条同时指定主角照 + 合照：走双焦点拼版、全部文字不出安全区且不闯入右侧主角框 (x >= 536)
        pipe_split = acc_dir / "projects" / "ep_split" / "pipeline"
        self._write_minimal_audio_and_edl(pipe_split, sents, style_id="style_13")
        grp_p = self.root / "group_banner.png"
        _make_group(grp_p)
        drawn_boxes: list[tuple[str, int, int, int]] = []
        orig_text_fn = ImageDraw.ImageDraw.text

        def _spy_split(self_d, xy, text, *args, **kwargs):
            sw = int(kwargs.get("stroke_width", 0) or 0)
            f = kwargs.get("font")
            anchor = kwargs.get("anchor")
            if f is not None and isinstance(xy, (tuple, list)) and len(xy) >= 2:
                bb = self_d.textbbox((int(xy[0]), int(xy[1])), str(text), font=f, stroke_width=sw, anchor=anchor)
                drawn_boxes.append((str(text), int(bb[0]), int(bb[1]), int(bb[2])))
            return orig_text_fn(self_d, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", _spy_split):
            res_sp = S9.run_step9(
                pipe_split,
                track="store",
                style_id="style_13",
                cover_photo=hero_acc,
                cover_group_photo=grp_p,
            )
        self.assertEqual(res_sp["cover_mode"], "custom_group_and_hero_collage")
        self.assertTrue(res_sp["thumb_180_legible_ok"])
        self.assertTrue((pipe_split / "09_content_ref_01.png").is_file())
        handoff_sp = res_sp["gbro_cover_handoff"]
        self.assertEqual(Path(handoff_sp["figure_2_content_refs"][0]["source_media"]).resolve(), grp_p.resolve())
        for txt_s, x0, y0, x1 in drawn_boxes:
            self.assertLessEqual(x1, C.SAFE_ZONE["x_max"], f"双焦点封面文字 {txt_s!r} 右缘越界: {x1}")
            if y0 >= 1000:
                self.assertLessEqual(x1, 520, f"左下焦点文案 {txt_s!r} 不得侵入右侧主角框 (x>=536): {x1}")


if __name__ == "__main__":
    unittest.main()
