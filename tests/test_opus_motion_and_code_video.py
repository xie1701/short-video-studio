#!/usr/bin/env python3
"""Opus 美学动效卡片与纯代码制片 7 大视觉预设回归单测。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
TEMPLATES = ROOT / "short-video-studio" / "assets" / "motion_templates"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import code_video_spec as CVS  # noqa: E402
import common as C  # noqa: E402
import generate_code_broll as GCB  # noqa: E402
import motion_html_renderer as MHR  # noqa: E402


EXPECTED_PRESETS = (
    "ink_wash",
    "swiss_motion",
    "briefing_board",
    "sketchnote",
    "blueprint",
    "archive_lighttable",
    "dataviz_card",
)


def _extract_frame_rgb(mp4_path: Path, t_sec: float) -> np.ndarray:
    ffmpeg = C.find_bin("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    out_png = mp4_path.with_name(mp4_path.stem + f"_f_{int(round(t_sec * 100))}.png")
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error",
            "-ss", f"{t_sec:.3f}", "-i", str(mp4_path),
            "-frames:v", "1", str(out_png),
        ],
        check=True,
    )
    with Image.open(out_png) as im:
        return np.asarray(im.convert("RGB"), dtype=np.float32)


def _assert_card_frame_quality(test_case: unittest.TestCase, arr: np.ndarray, tag: str) -> None:
    h, w, _ = arr.shape
    test_case.assertEqual((w, h), (1080, 1920), tag)
    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    # 1) 非纯黑帧 & 具备有效对比度
    test_case.assertGreaterEqual(float(np.mean(luma)), 18.0, f"{tag} mean luma too dark")
    test_case.assertGreaterEqual(float(np.std(luma)), 8.0, f"{tag} frame is flat/blank")

    # 2) 上中区 (y: 220..1120) 内容密度：相对背景基色具有明显结构元素
    upper_roi = arr[220:1120, 60:1020]
    bg_sample = np.median(arr[1240:1420, 120:960].reshape(-1, 3), axis=0)
    upper_diff = np.max(np.abs(upper_roi - bg_sample[None, None, :]), axis=2)
    active_ratio = float(np.mean(upper_diff > 18.0))
    test_case.assertGreaterEqual(active_ratio, 0.06, f"{tag} upper active_ratio={active_ratio:.3f} < 0.06")

    # 3) 底部字幕预留带 (y: 1200..1440, x: 100..980) 洁净无大面积压字/卡框侵入
    sub_band = arr[1200:1440, 100:980]
    sub_diff = np.max(np.abs(sub_band - bg_sample[None, None, :]), axis=2)
    dirty_ratio = float(np.mean(sub_diff > 28.0))
    test_case.assertLessEqual(dirty_ratio, 0.04, f"{tag} subtitle band dirty_ratio={dirty_ratio:.3f} > 0.04")


class OpusMotionAndCodeVideoTests(unittest.TestCase):
    def test_01_opus_styles_js_contract_and_determinism(self) -> None:
        opus_js = TEMPLATES / "opus_styles.js"
        self.assertTrue(opus_js.is_file())
        src = opus_js.read_text(encoding="utf-8")
        self.assertNotIn("Math.random", src)
        self.assertNotIn("Date.now", src)

        node = C.find_bin("node")
        if node:
            chk = subprocess.run([node, "--check", str(opus_js)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)
            probe_js = (
                f"const os = require({json.dumps(str(opus_js))});"
                "console.log(JSON.stringify({"
                "ids: os.PRESET_IDS,"
                "safeY: os.SUBTITLE_SAFE_Y_MAX,"
                "clamped: os.clampSafeY(1120, 100),"
                "s1: os.dampedSpring(0.45, 0.05),"
                "s2: os.dampedSpring(0.45, 0.05),"
                "n1: os.fbm2D(12.3, 45.6, 101, 3),"
                "n2: os.fbm2D(12.3, 45.6, 101, 3),"
                "snap: os.snapEase(0.5)"
                "}));"
            )
            res = subprocess.run([node, "-e", probe_js], capture_output=True, text=True, check=True)
            out = json.loads(res.stdout)
            self.assertEqual(tuple(out["ids"]), EXPECTED_PRESETS)
            self.assertEqual(out["safeY"], 1160)
            self.assertEqual(out["clamped"], 1060)
            self.assertEqual(out["s1"], out["s2"])
            self.assertEqual(out["n1"], out["n2"])
            self.assertTrue(0.0 < out["snap"] < 1.0)

    def test_02_workspace_sync_build_panel_job_spec_and_duration_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage_dir = MHR._ensure_stage_workspace(Path(td) / "stage")
            self.assertTrue((stage_dir / "stage.html").is_file())
            self.assertTrue((stage_dir / "opus_styles.js").is_file())

        # 1) 显式 opus_style 读取与别名规范化
        for preset in EXPECTED_PRESETS:
            spec = MHR.build_panel_job_spec(
                {
                    "mode": "concept_diagram_pip",
                    "diagram_mode": "compare",
                    "opus_style": preset,
                    "panel_title": "架构本质对照",
                    "quote_text": "表面技巧不可复制 底层原理决定上限",
                },
                dur_sec=3.2,
                style_id="style_09",
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec.get("opus_style"), preset)

        spec_alias = MHR.build_panel_job_spec(
            {"mode": "concept_diagram_pip", "opus_style": "dataviz", "panel_title": "数据手稿"},
            style_id="style_14",
        )
        self.assertIsNotNone(spec_alias)
        self.assertEqual(spec_alias.get("opus_style"), "dataviz_card")
        self.assertEqual(spec_alias.get("dur"), MHR.DEFAULT_PANEL_DUR_SEC)

        # 2) 未指定 opus_style 时按 style_id 优雅默认映射，且保留 style_01/02/03/17 既有契约
        self.assertEqual(
            MHR.build_panel_job_spec({"mode": "dark_typewriter_card_pip", "panel_title": "引语"}, 3.0, style_id="style_20").get("opus_style"),
            "ink_wash",
        )
        self.assertEqual(
            MHR.build_panel_job_spec({"mode": "concept_diagram_pip", "panel_title": "秩序"}, 3.0, style_id="style_08").get("opus_style"),
            "swiss_motion",
        )
        self.assertEqual(
            MHR.build_panel_job_spec({"mode": "dark_circle_panel_pip", "variant": "bottom_left_dossier", "panel_title": "实证"}, 3.0, style_id="style_09").get("opus_style"),
            "archive_lighttable",
        )
        self.assertEqual(
            MHR.build_panel_job_spec({"mode": "framed_box_pip", "variant": "s04_dual_yellow_header", "panel_title": "蓝晒"}, 3.0, style_id="style_04").get("opus_style"),
            "blueprint",
        )
        for legacy_sid in ("style_01", "style_02", "style_03", "style_17"):
            leg_spec = MHR.build_panel_job_spec(
                {"mode": "dark_typewriter_card_pip", "variant": "s03_black_typewriter", "panel_title": "保留测试"},
                dur_sec=3.0,
                style_id=legacy_sid,
            )
            self.assertIsNone(leg_spec.get("opus_style"), legacy_sid)

        # 3) 单卡推荐默认时长收紧至 2.5s~5.0s；多镜跨屏组保持所需组时长
        short_s = MHR.build_panel_job_spec({"mode": "concept_diagram_pip", "panel_title": "短时"}, dur_sec=1.1, style_id="style_14")
        long_s = MHR.build_panel_job_spec({"mode": "concept_diagram_pip", "panel_title": "长时"}, dur_sec=9.5, style_id="style_14")
        grp_s = MHR.build_panel_job_spec(
            {"mode": "review_whiteboard_pip", "v11_panel_group_id": "g1", "panel_title": "跨镜组"},
            dur_sec=5.8,
            style_id="style_24",
        )
        self.assertEqual(short_s["dur"], 2.5)
        self.assertEqual(long_s["dur"], 5.0)
        self.assertEqual(grp_s["dur"], 5.8)

    def test_03_headless_chrome_render_7_opus_presets_and_code_modes(self) -> None:
        if not MHR.is_html_motion_available() or not C.detect_browser_renderer().get("available"):
            self.skipTest("无可用 Chromium 浏览器桥接")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            # A) 批量渲染 7 种 opus_style 面板卡片（覆盖引语/圆窗焦点/概念对照/工程工序/实证卡片）
            panel_jobs = {
                "p_ink_wash": MHR.build_panel_job_spec(
                    {
                        "mode": "dark_typewriter_card_pip",
                        "opus_style": "ink_wash",
                        "panel_title": "留白写意法则",
                        "panel_lines": ["先减墨再谈构图", "方寸之间留足呼吸"],
                        "citation": "东方美学札记",
                    },
                    dur_sec=2.6,
                    style_id="style_20",
                ),
                "p_swiss": MHR.build_panel_job_spec(
                    {
                        "mode": "concept_diagram_pip",
                        "diagram_mode": "compare",
                        "with_anchor_circle": False,
                        "opus_style": "swiss_motion",
                        "panel_title": "秩序与反差",
                        "panel_items": [
                            {"label": "杂乱堆砌", "points": ["信息无序铺排", "缺乏视觉重心"]},
                            {"label": "网格秩序", "points": ["12列结构对齐", "信号红精准聚焦"]},
                        ],
                    },
                    dur_sec=2.6,
                    style_id="style_08",
                ),
                "p_briefing": MHR.build_panel_job_spec(
                    {
                        "mode": "review_whiteboard_pip",
                        "opus_style": "briefing_board",
                        "panel_title": "施工痛点简报",
                        "panel_lines": ["底漆面漆不可混用", "按工序逐层验收"],
                    },
                    dur_sec=2.6,
                    style_id="style_24",
                ),
                "p_sketchnote": MHR.build_panel_job_spec(
                    {
                        "mode": "paper_outline_pip",
                        "opus_style": "sketchnote",
                        "panel_title": "手绘三要点",
                        "panel_lines": ["点阵定骨架", "灰笔塑体积", "黄笔标核心"],
                    },
                    dur_sec=2.6,
                    style_id="style_15",
                ),
                "p_blueprint": MHR.build_panel_job_spec(
                    {
                        "mode": "concept_diagram_pip",
                        "diagram_mode": "process",
                        "with_anchor_circle": False,
                        "opus_style": "blueprint",
                        "panel_title": "工程工序三阶",
                        "panel_items": [
                            {"ord": "01", "label": "基准线定位", "desc": "校准坐标与安全边界"},
                            {"ord": "02", "label": "剖面结构绘制", "desc": "双线标注尺寸公差"},
                            {"ord": "03", "label": "红章复核签发", "desc": "定版归档输出"},
                        ],
                    },
                    dur_sec=2.6,
                    style_id="style_04",
                ),
                "p_archive": MHR.build_panel_job_spec(
                    {
                        "mode": "dark_circle_panel_pip",
                        "variant": "bottom_left_dossier",
                        "opus_style": "archive_lighttable",
                        "panel_title": "档案实证记录",
                        "panel_lines": ["原档编号 ARC-042", "实测误差低于千分之二"],
                    },
                    dur_sec=2.6,
                    style_id="style_09",
                ),
                "p_dataviz": MHR.build_panel_job_spec(
                    {
                        "mode": "dark_circle_panel_pip",
                        "variant": "top_large_gold",
                        "opus_style": "dataviz_card",
                        "panel_title": "数据焦点拆解",
                        "panel_lines": ["真实转化提升 38%", "成本结构更清晰"],
                    },
                    dur_sec=2.6,
                    style_id="style_22",
                ),
            }
            rendered_panels = MHR.batch_render_motion_jobs(panel_jobs, work / "panels", fps=30)
            self.assertEqual(set(rendered_panels.keys()), set(panel_jobs.keys()))
            for k, mp4_p in rendered_panels.items():
                self.assertTrue(mp4_p.is_file() and mp4_p.stat().st_size > 4096, k)
                arr = _extract_frame_rgb(mp4_p, 1.4)
                _assert_card_frame_quality(self, arr, k)

            # B) 验证 _prepare_html_scene_dir 复制 opus_styles.js 并批量渲染 6 大纯代码 mode × 7 大预设
            prep_dir = work / "prep_check"
            pal_bp = GCB.resolve_style_palette("style_14", track="creator", visual_preset="blueprint")
            GCB._prepare_html_scene_dir(
                prep_dir,
                mode="flow_diagram",
                title="蓝图工序",
                items=[{"label": "步骤一", "subtitle": "基准校准"}],
                duration_sec=2.8,
                pal=pal_bp,
                font_path=None,
                visual_preset="blueprint",
            )
            self.assertTrue((prep_dir / "opus_styles.js").is_file())
            idx_txt = (prep_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("opus_styles.js", idx_txt)
            self.assertIn("opus-bg-canvas", idx_txt)

            scene_specs = [
                ("ink_wash", "kinetic_text", "水墨命题聚焦", [{"label": "留白即是张力", "subtitle": "少即是多"}]),
                ("swiss_motion", "versus", "平面秩序对比", [
                    {"label": "无序拼贴", "subtitle": "信息过载失焦", "positive": False},
                    {"label": "网格排版", "subtitle": "信号色一眼聚焦", "positive": True},
                ]),
                ("briefing_board", "chips", "简报关键清单", [
                    {"label": "尺寸标注清", "subtitle": ""},
                    {"label": "磁贴锚定", "subtitle": ""},
                    {"label": "红章定案", "subtitle": ""},
                ]),
                ("sketchnote", "flow_diagram", "笔记工作流", [
                    {"label": "先画边框", "subtitle": "确立版面结构"},
                    {"label": "再铺阴影", "subtitle": "增强空间层次"},
                    {"label": "荧光标重点", "subtitle": "三秒抓住结论"},
                ]),
                ("blueprint", "flow_diagram", "蓝图装配流水", [
                    {"label": "中心线定位", "subtitle": "锁定基准坐标"},
                    {"label": "轮廓精绘", "subtitle": "双线标注尺寸"},
                ]),
                ("archive_lighttable", "proportion", "档案构成比例", [
                    {"label": "核心原始档", "value": 62, "subtitle": "原件扫描"},
                    {"label": "实测批注", "value": 38, "subtitle": "尺寸校核"},
                ]),
                ("dataviz_card", "data_chart", "实测增长对比", [
                    {"label": "优化后转化率", "value": 76, "unit": "%"},
                    {"label": "基线平均值", "value": 42, "unit": "%"},
                ]),
            ]
            batch_tasks = []
            for idx, (preset, md, ttl, its) in enumerate(scene_specs, start=1):
                out_p = work / "code_scenes" / f"sc_{idx:02d}_{preset}.mp4"
                batch_tasks.append((
                    {
                        "mode": md,
                        "on_screen_text": ttl,
                        "items": its,
                        "duration_sec": 2.8,
                        "visual_preset": preset,
                    },
                    out_p,
                ))
            outs = GCB.render_spec_scenes_batch(batch_tasks, style_id="style_14", track="creator", backend="html")
            self.assertEqual(len(outs), len(scene_specs))
            for (preset, md, _, _), out_p in zip(scene_specs, outs):
                self.assertTrue(out_p.is_file() and out_p.stat().st_size > 4096, preset)
                arr = _extract_frame_rgb(out_p, 1.5)
                _assert_card_frame_quality(self, arr, f"{preset}:{md}")
                if preset == "blueprint":
                    # 普鲁士蓝特征校验：B 通道均值明显高于 R 通道
                    self.assertGreater(float(np.mean(arr[:, :, 2])), float(np.mean(arr[:, :, 0])) + 20.0)

    def test_04_code_spec_persistence_and_pillow_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = CVS.build_code_video_spec(
                title="纯代码制片测试",
                one_idea="用蓝图工程语言讲透核心结构",
                out_dir=root / "spec_dir",
                sentences=[
                    {"id": "s1", "text": "第一步先把基准坐标画出来", "start_sec": 0.0, "end_sec": 3.0},
                    {"id": "s2", "text": "第二步用双线尺寸校核比例", "start_sec": 3.1, "end_sec": 6.2},
                    {"id": "s3", "text": "第三步加盖红章确认定版", "start_sec": 6.3, "end_sec": 9.5},
                ],
                duration_sec=9.5,
                style_id="style_14",
                track="creator",
                visual_preset="blueprint",
            )
            self.assertEqual(spec.get("visual_preset"), "blueprint")
            persisted = C.read_json(root / "spec_dir" / "00_code_spec.json")
            self.assertEqual(persisted.get("visual_preset"), "blueprint")
            self.assertIn("blueprint", (root / "spec_dir" / "SPEC.md").read_text(encoding="utf-8"))

            # Pillow 无浏览器离线回退校验
            for preset in ("ink_wash", "blueprint", "dataviz_card"):
                out_pil = root / f"pil_{preset}.mp4"
                GCB.render_code_clip(
                    out_pil,
                    mode="data_chart" if preset == "dataviz_card" else "kinetic_text",
                    title=f"{preset} 离线回退",
                    items=[{"label": "核心指标", "value": 82, "unit": "%", "subtitle": "离线兜底可读"}],
                    duration_sec=2.7,
                    backend="pillow",
                    visual_preset=preset,
                )
                self.assertTrue(out_pil.is_file() and out_pil.stat().st_size > 4096)

    def test_05_redline_no_local_private_paths_or_draft_names(self) -> None:
        checked_files = [
            TEMPLATES / "opus_styles.js",
            TEMPLATES / "stage.html",
            SCRIPTS / "motion_html_renderer.py",
            SCRIPTS / "code_video_spec.py",
            SCRIPTS / "generate_code_broll.py",
            SCRIPTS / "run_pipeline.py",
            Path(__file__).resolve(),
        ]
        bad_patterns = [
            re.compile(r"/" + r"Users/[a-zA-Z0-9._-]+"),
            re.compile(r"/" + r"home/[a-zA-Z0-9._-]+"),
            re.compile(r"lemo-" + r"opuscar", re.IGNORECASE),
        ]
        for fp in checked_files:
            content = fp.read_text(encoding="utf-8")
            for pat in bad_patterns:
                self.assertIsNone(pat.search(content), f"Privacy/reference leak in {fp}: {pat.pattern}")

    def test_06_run_pipeline_visual_preset_cli_and_branch_wiring(self) -> None:
        from unittest import mock
        import run_pipeline as RP

        rp_src = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("--visual-preset", rp_src)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "pipe"
            pdir.mkdir(parents=True, exist_ok=True)
            scr_p = root / "script.json"
            scr_p.write_text(json.dumps({
                "sentences": [
                    {"id": "s1", "text": "第一步先把系统中心线画稳", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["中心线"]},
                    {"id": "s2", "text": "第二步用工程图框校核公差", "start_sec": 3.1, "end_sec": 6.2, "keywords": ["工程图框"]},
                    {"id": "s3", "text": "第三步加盖红章正式签发归档", "start_sec": 6.3, "end_sec": 9.4, "keywords": ["红章签发"]},
                ]
            }, ensure_ascii=False), encoding="utf-8")

            def _fake_step2(pipeline_dir: Path, **kwargs):
                C.write_json(pipeline_dir / "02_transcript.json", {
                    "segments": json.loads(scr_p.read_text(encoding="utf-8"))["sentences"]
                })

            def _fake_step3(pipeline_dir: Path, **kwargs):
                sents = json.loads(scr_p.read_text(encoding="utf-8"))["sentences"]
                C.write_json(pipeline_dir / "03_audio_events.json", {
                    "locked_duration_sec": 9.5,
                    "total_duration_sec": 9.5,
                    "sentences": sents,
                    "events": [
                        {"id": f"e{i+1}", "type": "sentence_start", "time_sec": s["start_sec"], "frame": int(s["start_sec"] * 30), "sentence_id": s["id"]}
                        for i, s in enumerate(sents)
                    ],
                })

            captured = []

            def _fake_batch(tasks, style_id=None, track="store", backend="auto", fps=30, prefer_dark=False, visual_preset=None):
                for sc, out_p in tasks:
                    captured.append((sc, prefer_dark, visual_preset))
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    GCB.render_broll_clip_pillow(
                        out_p,
                        mode=sc.get("mode", "kinetic_text"),
                        title=sc.get("on_screen_text", "蓝图测试"),
                        items=sc.get("items") or [{"label": "工程节点"}],
                        duration_sec=float(sc.get("duration_sec", 3.0)),
                        style_id=style_id,
                        track=track,
                        visual_preset=sc.get("visual_preset") or visual_preset,
                    )
                return [p for _, p in tasks]

            with mock.patch("run_pipeline.run_step2", side_effect=_fake_step2), \
                 mock.patch("run_pipeline.run_step3", side_effect=_fake_step3), \
                 mock.patch("run_pipeline.render_spec_scenes_batch", side_effect=_fake_batch):
                scenes_dir = RP._run_code_video_branch(
                    pipeline_dir=pdir,
                    track="creator",
                    script_p=scr_p,
                    code_spec_p=None,
                    code_html_p=None,
                    code_backend="pillow",
                    active_style_id="style_04",
                    bgm_p=None,
                    pause_sec=None,
                    account_profile=None,
                    whitelist_path=None,
                    store_anchor="工程蓝图拆解",
                    visual_preset="blueprint",
                )

            self.assertTrue(scenes_dir.is_dir())
            spec_doc = C.read_json(pdir / "00_code_spec.json")
            self.assertEqual(spec_doc.get("visual_preset"), "blueprint")
            self.assertGreaterEqual(len(captured), 3)
            self.assertTrue(all((vp == "blueprint" or sc.get("visual_preset") == "blueprint") for sc, _, vp in captured))
            self.assertTrue(all(not dark for _, dark, _ in captured))

    def test_07_zero_template_jargon_numeric_pinyin_progress_bar_and_top_safe_y(self) -> None:
        # 1) _pinyin_upper 保留连续阿拉伯数字且为空时不泄露英文模板词
        self.assertEqual(MHR._pinyin_upper("四个20年"), "SI GE 20 NIAN")
        self.assertEqual(MHR._pinyin_upper("每天先扔1件"), "MEI TIAN XIAN RENG 1 JIAN")
        self.assertEqual(MHR._pinyin_upper("..."), "")

        # 2) stamp_text 与 top_safe_y 在 build_panel_job_spec 的透传（含未传时按风格解析、显式传入优先）
        sp_auto_s08 = MHR.build_panel_job_spec(
            {
                "mode": "dark_typewriter_card_pip",
                "panel_title": "先舍才有得",
                "stamp_text": "灯光检平",
                "panel_lines": ["先留出空间", "生活才有秩序"],
            },
            dur_sec=3.2,
            style_id="style_08",
        )
        self.assertEqual(sp_auto_s08["top_safe_y"], 356)
        self.assertEqual(sp_auto_s08["stamp_text"], "灯光检平")

        sp_explicit_160 = MHR.build_panel_job_spec(
            {
                "mode": "concept_diagram_pip",
                "panel_title": "隐去顶栏后让位",
                "top_safe_y": 160,
            },
            dur_sec=3.0,
            style_id="style_08",
        )
        self.assertEqual(sp_explicit_160["top_safe_y"], 160)

        br = C.detect_browser_renderer()
        if not br.get("available") or not MHR.is_html_motion_available():
            self.skipTest("无可用 Chromium 浏览器桥接")

        # 3) 真实无头 Chrome DOM + BBox 验证：零内部词汇、零截断印章、4条目不被进度条切穿、top_safe_y=356 下顺避让
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            stage_dir = MHR._ensure_stage_workspace(work / "stage")
            cases = {
                "tw_clean": MHR.build_panel_job_spec(
                    {
                        "mode": "dark_typewriter_card_pip",
                        "opus_style": "ink_wash",
                        "panel_title": "先舍才有得",
                        "panel_lines": ["空间有余韵", "生活才从容"],
                        "top_safe_y": 356,
                    },
                    dur_sec=3.0,
                    style_id="style_20",
                ),
                "tw_stamp": MHR.build_panel_job_spec(
                    {
                        "mode": "dark_typewriter_card_pip",
                        "opus_style": "archive_lighttable",
                        "panel_title": "见光不见灯",
                        "stamp_text": "灯光检平",
                        "panel_lines": ["墙面侧打强光", "平整度一眼见真章"],
                    },
                    dur_sec=3.0,
                    style_id="style_10",
                ),
                "po_4items": MHR.build_panel_job_spec(
                    {
                        "mode": "paper_outline_pip",
                        "opus_style": "sketchnote",
                        "panel_title": "四个20年",
                        "panel_items": [
                            {"ord": "①", "text": "先装门 · 护边防磕碰"},
                            {"ord": "②", "text": "水泥填缝 · 补实缺口"},
                            {"ord": "③", "text": "腻子收口 · 找平顺直"},
                            {"ord": "④", "text": "刷艺术漆 · 严丝合缝"},
                        ],
                        "top_safe_y": 356,
                    },
                    dur_sec=3.5,
                    style_id="style_08",
                ),
                "dg_safe": MHR.build_panel_job_spec(
                    {
                        "mode": "concept_diagram_pip",
                        "diagram_mode": "compare",
                        "with_anchor_circle": False,
                        "opus_style": "briefing_board",
                        "panel_title": "局部修补对比",
                        "top_safe_y": 356,
                    },
                    dur_sec=3.0,
                    style_id="style_07",
                ),
                "mr_safe": MHR.build_panel_job_spec(
                    {
                        "mode": "review_whiteboard_pip",
                        "opus_style": "briefing_board",
                        "panel_title": "实测核验",
                        "panel_lines": ["第一条真实比对", "第二条数据验证"],
                        "top_safe_y": 356,
                    },
                    dur_sec=3.0,
                    style_id="style_08",
                ),
            }
            job_names: Dict[str, str] = {}
            for cname, spec in cases.items():
                jfile = f"job_{cname}.json"
                (stage_dir / jfile).write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
                job_names[cname] = jfile

            probe_mjs = work / "dom_probe.mjs"
            probe_mjs.write_text(
                """
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const pw = require(process.env.PW_PATH);
const stageDir = process.env.STAGE_DIR;
const jobs = JSON.parse(process.env.JOBS_JSON);

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.otf': 'font/otf',
  '.ttf': 'font/ttf',
};

const srv = http.createServer((req, res) => {
  const urlPath = (req.url || '/').split('?')[0].replace(/^\\//, '') || 'stage.html';
  const fp = path.join(stageDir, urlPath);
  if (!fs.existsSync(fp) || fs.statSync(fp).isDirectory()) {
    res.writeHead(404); res.end('not found'); return;
  }
  const ext = path.extname(fp).toLowerCase();
  res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream' });
  fs.createReadStream(fp).pipe(res);
});

await new Promise((r) => srv.listen(0, '127.0.0.1', r));
const port = srv.address().port;

const browser = await pw.chromium.launch({
  headless: true,
  executablePath: process.env.CHROME_BIN || undefined,
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--no-sandbox'],
});
const page = await browser.newPage({ viewport: { width: 1080, height: 1920 } });
const out = {};
for (const [name, jfile] of Object.entries(jobs)) {
  await page.goto(`http://127.0.0.1:${port}/stage.html?job=${jfile}`, { waitUntil: 'load' });
  await page.waitForFunction(() => window.READY === true);
  await page.evaluate(() => window.seek(1.8));
  await page.waitForTimeout(40);
  out[name] = await page.evaluate(() => {
    const rect = (sel) => {
      const el = document.querySelector(sel);
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, text: (el.innerText || '').trim() };
    };
    return {
      text: (document.body.innerText || '').trim(),
      twCard: rect('#tw-card'),
      poHead: rect('#po-head'),
      poItem3: rect('#po-item-3'),
      mrTitle: rect('#mr-title'),
      dgTitle: rect('#dg-title'),
      track: rect('#ed-progress-track'),
      seal: rect('.opus-seal, .opus-stamp'),
    };
  });
}
await browser.close();
srv.close();
console.log(JSON.stringify(out));
""",
                encoding="utf-8",
            )
            env = {
                **dict(os.environ),
                "PW_PATH": str(br["playwright_core"]),
                "CHROME_BIN": str(br.get("chrome_bin") or ""),
                "STAGE_DIR": str(stage_dir),
                "JOBS_JSON": json.dumps(job_names, ensure_ascii=False),
            }
            res = subprocess.run([str(br["node_bin"]), str(probe_mjs)], env=env, capture_output=True, text=True, check=True)
            dom_out = json.loads(res.stdout.strip().splitlines()[-1])

            forbidden_words = (
                "GRID //", "BRIEF //", "MOD //", "DATA //", "ARC-", "FIG.01", "NOTE #",
                "CORE QUOTE", "TECH // NOTES", "CATALOGUE RECORD", "CORE FRAMEWORK", "CASE BRIEFING",
                "水墨宣纸", "瑞士平面", "工程简报", "点阵手账", "工程蓝晒", "档案灯箱", "数据手稿",
            )
            for cname, info in dom_out.items():
                body_txt = info["text"]
                for fw in forbidden_words:
                    self.assertNotIn(fw, body_txt, f"{cname} leaked forbidden template string {fw!r}:\n{body_txt}")

            # 检查印章不砍尾字
            self.assertIsNotNone(dom_out["tw_clean"]["seal"])
            self.assertNotIn("先舍才有", dom_out["tw_clean"]["seal"]["text"])
            self.assertEqual(dom_out["tw_stamp"]["seal"]["text"], "灯光检平")

            # 检查数字拼音保留 + 4 条目清单底端不压进度条且 < 1160
            self.assertIn("SI GE 20 NIAN", dom_out["po_4items"]["text"])
            po_item3 = dom_out["po_4items"]["poItem3"]
            track = dom_out["po_4items"]["track"]
            self.assertIsNotNone(po_item3)
            self.assertIsNotNone(track)
            self.assertLessEqual(po_item3["bottom"], track["top"] - 4.0, f"4th item overlapped progress bar: {po_item3} vs {track}")
            self.assertLess(po_item3["bottom"], 1160.0)

            # 检查 top_safe_y = 356 时 4 类卡片顶部安全下顺至 >= 374 且底部 < 1160
            self.assertGreaterEqual(dom_out["tw_clean"]["twCard"]["top"], 374.0)
            self.assertLessEqual(dom_out["tw_clean"]["twCard"]["bottom"], 1160.0)
            self.assertGreaterEqual(dom_out["po_4items"]["poHead"]["top"], 374.0)
            self.assertGreaterEqual(dom_out["dg_safe"]["dgTitle"]["top"], 374.0)
            self.assertGreaterEqual(dom_out["mr_safe"]["mrTitle"]["top"], 374.0)
            self.assertLess(dom_out["mr_safe"]["track"]["bottom"], 1160.0)


if __name__ == "__main__":
    unittest.main()
