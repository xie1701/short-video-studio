#!/usr/bin/env python3
"""Opuscar Wave 2 P2：code-video 连续摄影机与物理材质升级真机单元测试。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
ASSETS = ROOT / "short-video-studio" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import code_video_spec as CVS  # noqa: E402
import common as C  # noqa: E402
import generate_code_broll as GCB  # noqa: E402
import physical_audio_engine as PAE  # noqa: E402


def _extract_frame_rgb(mp4_path: Path, t_sec: float, out_png: Path) -> np.ndarray:
    ffmpeg = C.find_bin("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{t_sec:.3f}", "-i", str(mp4_path),
            "-frames:v", "1", str(out_png),
        ],
        check=True,
    )
    with Image.open(out_png) as im:
        return np.asarray(im.convert("RGB"), dtype=np.float32)


def _probe_video_stream(mp4_path: Path) -> Dict[str, Any]:
    info = C.ffprobe_media(mp4_path)
    streams = info.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    assert vs is not None, f"missing video stream in {mp4_path}"
    return vs


def _measure_subtitle_band_dirty_ratio(arr: np.ndarray) -> float:
    """测量底部字幕预留带 (y: 1200..1440, x: 100..980) 相对底板纹理的污染占比。"""
    sub_band = arr[1200:1440, 100:980]
    bg_sample = np.median(sub_band.reshape(-1, 3), axis=0)
    sub_diff = np.max(np.abs(sub_band - bg_sample[None, None, :]), axis=2)
    return float(np.mean(sub_diff > 28.0))


def _load_label_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    cands = [
        ASSETS / "fonts" / "AlimamaShuHeiTi-Bold.otf",
        ASSETS / "fonts" / "SourceHanSerifCN-Bold.otf",
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
    ]
    for fp in cands:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _compose_comparison_sheet(
    panels: List[Tuple[str, str, Path]],
    out_path: Path,
) -> Path:
    """将 2 套材质 × 3 幕代表帧拼合为 3×2 高清视觉对比图。"""
    cols = 3
    rows = max(1, (len(panels) + cols - 1) // cols)
    tw, th = 360, 640
    pad = 24
    header_h = 88
    label_h = 54
    total_w = pad + cols * (tw + pad)
    total_h = header_h + pad + rows * (th + label_h + pad)

    sheet = Image.new("RGB", (total_w, total_h), (14, 17, 24))
    draw = ImageDraw.Draw(sheet)
    f_head = _load_label_font(26)
    f_sub = _load_label_font(16)
    f_lbl = _load_label_font(15)

    draw.text(
        (pad, 20),
        "Opuscar Code-Video · Continuous CameraRig & WebGL2 Physical Materials (1080x1920)",
        fill=(240, 244, 250),
        font=f_head,
    )
    draw.text(
        (pad, 54),
        "Row 1: blueprint_draft (30fps) · Row 2: risograph_print (12fps) · data_chart / flow_diagram / versus · Subtitle band y:1200..1440 clean",
        fill=(148, 163, 184),
        font=f_sub,
    )

    for idx, (title, subtitle, img_p) in enumerate(panels):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (tw + pad)
        y0 = header_h + pad + r * (th + label_h + pad)
        with Image.open(img_p) as im:
            tile = im.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        sheet.paste(tile, (x0, y0))
        draw.rectangle([x0 - 1, y0 - 1, x0 + tw, y0 + th], outline=(64, 76, 94), width=2)
        draw.text((x0 + 4, y0 + th + 8), title, fill=(241, 245, 249), font=f_sub)
        draw.text((x0 + 4, y0 + th + 30), subtitle, fill=(148, 163, 184), font=f_lbl)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return out_path


class OpuscarP2CodeVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_opuscar_p2_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_code_video_spec_opuscar_blueprint_and_ink_wash_cli_and_schema(self) -> None:
        """验证 code_video_spec.py --visual-engine opuscar --opuscar-style blueprint 与 ink-wash 规约字段。"""
        self.assertEqual(CVS.RECOMMENDED_CODE_VIDEO_ENGINE, "opuscar")

        # 1) 默认调用仍保持 legacy，100% 保护旧测试
        legacy_dir = self.root / "legacy_spec"
        legacy_spec = CVS.init_code_spec(
            title="旧模式守护测试",
            one_idea="保持原有契约不变",
            out_dir=legacy_dir,
            duration_sec=12.0,
        )
        self.assertEqual(legacy_spec.get("visual_engine"), "legacy")
        self.assertNotIn("opuscar", legacy_spec)

        # 2) CLI 实测 --visual-engine opuscar --opuscar-style blueprint 与 ink-wash
        sents = [
            {"id": "s1", "text": "核心成本占比68%，人工占24%", "start_sec": 0.0, "end_sec": 4.2},
            {"id": "s2", "text": "第一步校准坐标，第二步画剖面，第三步审核定版", "start_sec": 4.3, "end_sec": 8.6},
            {"id": "s3", "text": "最贵的不是设备堆砌，而是结构设计清晰", "start_sec": 8.7, "end_sec": 13.0},
            {"id": "s4", "text": "最后牢记三条核心要点原则", "start_sec": 13.1, "end_sec": 17.2},
        ]
        sents_file = self.root / "sents.json"
        sents_file.write_text(json.dumps({"sentences": sents}, ensure_ascii=False), encoding="utf-8")

        cases = [
            ("blueprint", "blueprint_draft", "dark", 30, "blueprint_scan"),
            ("ink-wash", "ink_wash_paper", "paper", 12, "ink_bleed"),
        ]
        for slug, exp_comp, exp_tone, exp_cfps, exp_trans in cases:
            with self.subTest(style=slug):
                out_d = self.root / f"spec_{slug}"
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS / "code_video_spec.py"),
                        "--init-spec",
                        "--visual-engine", "opuscar",
                        "--opuscar-style", slug,
                        "--title", "系统架构与成本拆解",
                        "--one-idea", "用真实工程逻辑讲透结构优势",
                        "--duration", "17.2",
                        "--sentences-json", str(sents_file),
                        "--out-dir", str(out_d),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, f"CLI failed: {proc.stderr}\n{proc.stdout}")
                spec = C.read_json(out_d / "00_code_spec.json")
                self.assertEqual(spec["visual_engine"], "opuscar")
                self.assertEqual(spec["compositor_id"], exp_comp)
                self.assertEqual(spec["surface_tone"], exp_tone)
                self.assertEqual(spec["cadence_fps"], exp_cfps)
                self.assertEqual(spec["native_transition"], exp_trans)
                self.assertTrue(spec.get("continuous_stage"))

                sections = spec["sections"]
                self.assertGreaterEqual(len(sections), 3)

                # 严禁硬切 + 媒介原生转场
                for s in sections:
                    self.assertNotIn("硬切", str(s.get("transition_to_next") or ""))
                    self.assertEqual(s.get("native_transition"), exp_trans)
                    self.assertIn("world_x", s)
                    self.assertIn("world_y", s)
                    self.assertIn(s.get("camera_move"), CVS.OPUSCAR_CAMERA_MOVES)
                    self.assertIn(s.get("framing"), CVS.OPUSCAR_FRAMINGS)
                    self.assertTrue(str(s.get("why") or "").strip())

                # 机位多样性 >= 3
                uniq_moves = {s["camera_move"] for s in sections}
                self.assertGreaterEqual(len(uniq_moves), 3, f"机位多样性不足: {uniq_moves}")

                # 严禁全幕单调 kinetic_text
                uniq_modes = {s["mode"] for s in sections}
                self.assertGreaterEqual(len(uniq_modes), 3, f"原型单一: {[s['mode'] for s in sections]}")
                self.assertNotEqual(uniq_modes, {"kinetic_text"})

                # 世界坐标空间锚点互不重合
                anchors = [(float(s["world_x"]), float(s["world_y"])) for s in sections]
                self.assertEqual(len(set(anchors)), len(anchors), anchors)
                for a0, a1 in zip(anchors, anchors[1:]):
                    dist = ((a1[0] - a0[0]) ** 2 + (a1[1] - a0[1]) ** 2) ** 0.5
                    self.assertGreaterEqual(dist, 900.0, f"相邻幕世界坐标过近: {a0} -> {a1}")

                # silence_drop 留白标记存在
                self.assertTrue(
                    any(isinstance(s.get("silence_drop"), dict) for s in sections),
                    "至少应规划 1 处呼吸静音留白 silence_drop",
                )
                self.assertTrue((out_d / "SPEC.md").is_file())
                self.assertTrue((out_d / "STRUCTURE.md").is_file())
                val_res = CVS.validate_code_spec(spec)
                self.assertTrue(val_res["passed"], val_res)

    def test_02_code_video_spec_treatment_passthrough(self) -> None:
        """验证与 director_treatment.py 00_treatment.json 契约的完整透传。"""
        treatment = {
            "schema_version": "1.0",
            "title": "孔版印刷色彩原理",
            "topic": "孔版三色分版如何叠出丰富层次",
            "logline": "三种原色错位叠印也能呈现丰沛层次",
            "style_slug": "risograph",
            "compositor_id": "risograph_print",
            "surface_tone": "paper",
            "cadence_fps": 12,
            "duration_sec": 12.6,
            "shots": [
                {
                    "shot_id": "S01",
                    "t_start": 0.0,
                    "t_end": 4.2,
                    "framing": "wide",
                    "camera_move": "push_in",
                    "why": "开篇缓慢推近建立纸面印刷质感",
                    "native_transition": "roller_sweep",
                    "visual_archetype": "data_reveal",
                    "headline": "三版覆盖率实测",
                    "subline": "蓝黄粉三原色叠加",
                    "elements": ["宝蓝版 72%", "明黄版 54%", "荧光粉 41%"],
                    "is_signature_shot": True,
                    "hold_range": [1.0, 3.6],
                },
                {
                    "shot_id": "S02",
                    "t_start": 4.2,
                    "t_end": 8.4,
                    "framing": "medium",
                    "camera_move": "pan_right",
                    "why": "向右横移顺着工序展示分色流程",
                    "native_transition": "roller_sweep",
                    "visual_archetype": "timeline_scroll",
                    "headline": "三步孔版套印流程",
                    "subline": "制版滚筒逐色叠压",
                    "elements": ["分色出片", "滚筒上墨", "错位压印"],
                    "is_signature_shot": False,
                    "hold_range": [4.8, 7.8],
                },
                {
                    "shot_id": "S03",
                    "t_start": 8.4,
                    "t_end": 12.6,
                    "framing": "close_up",
                    "camera_move": "drift_orbit",
                    "why": "轻盈环漂对比数码与孔版观感",
                    "native_transition": "roller_sweep",
                    "visual_archetype": "comparison_split",
                    "headline": "数码直出与孔版对照",
                    "subline": "微错位赋予呼吸生命力",
                    "elements": ["数码死板平涂", "孔版网点叠印"],
                    "is_signature_shot": False,
                    "hold_range": [9.0, 12.2],
                },
            ],
            "sound_plan": {
                "ambience": "印坊纸面轻响",
                "foley_cues": [{"t": 0.2, "type": "impact", "desc": "走纸落版"}],
                "music_motif": "木吉他轻拨留白",
                "silence_drops": [{"t0": 8.0, "t1": 8.4, "reason": "转入高潮对照前短促吸气"}],
                "j_cuts": [{"t": 4.0, "target_shot": "S02", "lead_sec": 0.2}],
            },
        }
        treat_path = self.root / "00_treatment.json"
        treat_path.write_text(json.dumps(treatment, ensure_ascii=False, indent=2), encoding="utf-8")

        spec = CVS.init_code_spec(
            title="孔版印刷色彩原理",
            one_idea="三种原色错位叠印也能呈现丰沛层次",
            out_dir=self.root / "from_treatment",
            duration_sec=12.6,
            treatment=treat_path,
        )
        self.assertEqual(spec["visual_engine"], "opuscar")
        self.assertEqual(spec["compositor_id"], "risograph_print")
        self.assertEqual(spec["surface_tone"], "paper")
        self.assertEqual(spec["cadence_fps"], 12)
        self.assertEqual(spec["opuscar"]["style_slug"], "risograph")
        self.assertTrue(spec["opuscar"]["treatment_linked"])

        secs = spec["sections"]
        self.assertEqual(len(secs), 3)
        self.assertEqual([s["camera_move"] for s in secs], ["push_in", "pan_right", "drift_orbit"])
        self.assertEqual([s["framing"] for s in secs], ["wide", "medium", "close_up"])
        self.assertEqual([s["mode"] for s in secs], ["data_chart", "flow_diagram", "versus"])
        self.assertEqual(secs[0]["why"], "开篇缓慢推近建立纸面印刷质感")
        self.assertEqual(secs[0]["native_transition"], "roller_sweep")
        self.assertIsNotNone(secs[1].get("silence_drop") or secs[2].get("silence_drop"))
        self.assertEqual(spec["sound_plan"]["ambience"], "印坊纸面轻响")
        self.assertEqual(len(spec["sound_plan"]["silence_drops"]), 1)

    def test_03_real_chrome_render_blueprint_and_risograph_continuous_parallax_audio_and_readcheck(self) -> None:
        """真机 Headless Chrome 实渲 blueprint_draft 与 risograph_print 连续 3 幕 (data_chart + flow_diagram + versus)。"""
        br = C.detect_browser_renderer()
        if not br.get("available"):
            self.skipTest("当前环境无可用无头 Chrome / playwright-core")

        shared_sections = [
            {
                "id": "sec_01",
                "mode": "data_chart",
                "on_screen_text": "门店成本拆解",
                "camera_move": "push_in",
                "framing": "wide",
                "duration_sec": 3.8,
                "world_x": 0.0,
                "world_y": 0.0,
                "items": [
                    {"label": "鲜切原料", "value": 64, "unit": "%", "subtitle": "核心品质投入"},
                    {"label": "炭火人工", "value": 24, "unit": "%", "subtitle": "现点现烤工序"},
                    {"label": "门店净利", "value": 12, "unit": "%", "subtitle": "真实留存空间"},
                ],
            },
            {
                "id": "sec_02",
                "mode": "flow_diagram",
                "on_screen_text": "三步核心流程",
                "camera_move": "pan_right",
                "framing": "medium",
                "duration_sec": 3.8,
                "world_x": 1360.0,
                "world_y": 90.0,
                "items": [
                    {"label": "校准基准", "subtitle": "先定清核心尺标"},
                    {"label": "逐层拆解", "subtitle": "理顺因果逻辑链"},
                    {"label": "像素复核", "subtitle": "终检无误后定版"},
                ],
            },
            {
                "id": "sec_03",
                "mode": "versus",
                "on_screen_text": "误区与真相",
                "camera_move": "drift_orbit",
                "framing": "close_up",
                "duration_sec": 3.8,
                "world_x": 2540.0,
                "world_y": 650.0,
                "silence_drop": {"t0": 7.45, "t1": 7.80, "reason": "对照高潮前吸气留白"},
                "items": [
                    {"label": "生硬堆砌卡片", "subtitle": "满屏套框缺呼吸", "positive": False},
                    {"label": "物理材质叙事", "subtitle": "连续运镜一眼聚焦", "positive": True},
                ],
            },
        ]

        materials = [
            ("blueprint", "blueprint_draft", "Blueprint 30fps"),
            ("risograph", "risograph_print", "Risograph 12fps"),
        ]
        comparison_panels: List[Tuple[str, str, Path]] = []

        for slug, exp_comp, tag_label in materials:
            with self.subTest(material=exp_comp):
                mat_dir = self.root / f"render_{exp_comp}"
                mat_dir.mkdir(parents=True, exist_ok=True)
                out_mp4 = mat_dir / f"{exp_comp}_continuous.mp4"
                ev_json = mat_dir / f"{exp_comp}_events.json"
                rc_json = mat_dir / f"{exp_comp}_readcheck.json"
                aud_dir = mat_dir / "audio"
                slices_dir = mat_dir / "slices"
                slice_paths = [slices_dir / f"sec_0{i}.mp4" for i in range(1, 4)]

                info = GCB.render_opuscar_code_broll(
                    out_mp4,
                    sections=[dict(s) for s in shared_sections],
                    opuscar_style=slug,
                    title=f"{tag_label} 连续镜头测试",
                    fps=30,
                    continuous_stage=True,
                    slice_outputs=slice_paths,
                    events_out=ev_json,
                    readcheck=True,
                    auto_extend_readcheck=True,
                    readcheck_out=rc_json,
                    synthesize_audio=True,
                    audio_out_dir=aud_dir,
                    mux_audio=False,
                )

                # 1) 校验 MP4 存在与严格 BT.709 yuv420p TV Range
                self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 16384)
                self.assertEqual(info["compositor_id"], exp_comp)
                vs = _probe_video_stream(out_mp4)
                self.assertEqual((int(vs["width"]), int(vs["height"])), (1080, 1920))
                self.assertEqual(vs.get("pix_fmt"), "yuv420p", vs)
                self.assertEqual(vs.get("color_space"), "bt709", vs)
                self.assertEqual(vs.get("color_primaries"), "bt709", vs)
                self.assertEqual(vs.get("color_transfer"), "bt709", vs)
                self.assertEqual(vs.get("color_range"), "tv", vs)

                # 2) 校验 --readcheck 返回 0 (PASS)
                rc = info["readcheck"]
                self.assertIsNotNone(rc)
                self.assertEqual(rc.get("exit_code"), 0, rc)
                self.assertTrue(rc.get("passed"), rc)
                self.assertGreaterEqual(int(rc.get("checked_count", 0)), 6, rc)

                # 3) 校验 window.EV 导出 + physical_audio_engine 真实物理声音
                self.assertTrue(ev_json.is_file())
                ev_doc = C.read_json(ev_json)
                events = ev_doc.get("events") or []
                ev_types = {e.get("type") for e in events}
                self.assertGreaterEqual(len(events), 6, ev_doc)
                self.assertIn("reveal", ev_types)
                self.assertIn("transition", ev_types)
                self.assertIn("silence", ev_types)

                ss = info["soundscape"]
                self.assertIsNotNone(ss)
                self.assertEqual(ss.get("material_id"), exp_comp)
                mix_wav = Path(ss["files"]["soundscape_mix"])
                foley_wav = Path(ss["files"]["foley"])
                music_wav = Path(ss["files"]["music"])
                for wp in (mix_wav, foley_wav, music_wav):
                    self.assertTrue(wp.is_file() and wp.stat().st_size > 8192, wp)
                mix_arr, sr = C.read_wav_as_48k_stereo(mix_wav)
                self.assertEqual(sr, PAE.SR)
                rms = float(np.sqrt(np.mean(mix_arr ** 2)))
                self.assertGreater(rms, 0.005, f"{exp_comp} 物理音景能量过低: rms={rms}")

                # 4) 校验三幕代表帧非全黑/非全白 + 底部字幕带洁净度 <= 0.04 + 色彩物理特征
                rep_times = [
                    (1.9, "sec_01 data_chart"),
                    (5.7, "sec_02 flow_diagram"),
                    (9.5, "sec_03 versus"),
                ]
                scene_frames: List[np.ndarray] = []
                for t_mid, desc in rep_times:
                    png_p = mat_dir / f"rep_{exp_comp}_{desc.split()[0]}.png"
                    arr = _extract_frame_rgb(out_mp4, t_mid, png_p)
                    scene_frames.append(arr)
                    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
                    mean_y = float(np.mean(luma))
                    std_y = float(np.std(luma))
                    self.assertGreaterEqual(mean_y, 14.0, f"{exp_comp} {desc} 过暗: {mean_y}")
                    self.assertLessEqual(mean_y, 248.0, f"{exp_comp} {desc} 过白: {mean_y}")
                    self.assertGreaterEqual(std_y, 12.0, f"{exp_comp} {desc} 画面缺乏层次: std={std_y}")

                    dirty = _measure_subtitle_band_dirty_ratio(arr)
                    self.assertLessEqual(dirty, 0.04, f"{exp_comp} {desc} 字幕带污染 dirty_ratio={dirty:.4f} > 0.04")

                    if exp_comp == "blueprint_draft":
                        # 深普鲁士蓝：B 通道显著高于 R 通道
                        self.assertGreater(float(np.mean(arr[:, :, 2])), float(np.mean(arr[:, :, 0])) + 25.0)
                    elif exp_comp == "risograph_print":
                        # 暖米孔版原纸 + 三色油墨：整体明快偏暖纸色
                        self.assertGreater(mean_y, 145.0)

                    comparison_panels.append((f"{tag_label} · {desc.split()[1]}", f"t={t_mid:.1f}s · dirty={dirty:.3f} · BT.709", png_p))

                # 5) 校验连续摄影机真实视差运动（非静态 PPT）：
                #    a) 同一幕内部不同时刻存在平滑运动差异（非静止帧）
                f_in_a = _extract_frame_rgb(out_mp4, 1.2, mat_dir / "motion_in_a.png")
                f_in_b = _extract_frame_rgb(out_mp4, 2.8, mat_dir / "motion_in_b.png")
                intra_diff = float(np.mean(np.abs(f_in_a - f_in_b)))
                self.assertGreater(intra_diff, 1.2, f"{exp_comp} 幕内镜头过于静止: intra_diff={intra_diff:.3f}")

                #    b) 跨幕过渡区间 t=3.70s -> 3.85s -> 4.00s 逐帧平滑演变（非硬切瞬跳）
                f_tr_0 = _extract_frame_rgb(out_mp4, 3.68, mat_dir / "tr_0.png")
                f_tr_1 = _extract_frame_rgb(out_mp4, 3.85, mat_dir / "tr_1.png")
                f_tr_2 = _extract_frame_rgb(out_mp4, 4.05, mat_dir / "tr_2.png")
                d01 = float(np.mean(np.abs(f_tr_1 - f_tr_0)))
                d12 = float(np.mean(np.abs(f_tr_2 - f_tr_1)))
                self.assertGreater(d01, 2.0, f"{exp_comp} 跨幕过渡前段无变化: {d01:.3f}")
                self.assertGreater(d12, 2.0, f"{exp_comp} 跨幕过渡后段无变化: {d12:.3f}")

                # 6) 校验连续母片按幕切片导出均有效且严格 BT.709 yuv420p
                self.assertEqual(len(info["slices"]), 3)
                for sp in slice_paths:
                    self.assertTrue(sp.is_file() and sp.stat().st_size > 4096, sp)
                    svs = _probe_video_stream(sp)
                    self.assertEqual(svs.get("pix_fmt"), "yuv420p")
                    self.assertEqual(svs.get("color_space"), "bt709")

        # 拼合 2 套材质 × 3 幕实渲对比图
        env_cmp = os.environ.get("SVS_OPUSCAR_P2_COMPARISON_OUT", "").strip()
        cmp_out = Path(env_cmp) if env_cmp else (self.root / "opuscar_code_video_comparison.png")
        _compose_comparison_sheet(comparison_panels, cmp_out)
        self.assertTrue(cmp_out.is_file() and cmp_out.stat().st_size > 20000)

    def test_04_readcheck_auto_extend_and_redline_compliance(self) -> None:
        """验证阅读时长自动拉宽保护，以及新增/修改文件的零隐私、零违禁词红线。"""
        checked_files = [
            SCRIPTS / "code_video_spec.py",
            SCRIPTS / "generate_code_broll.py",
            Path(__file__).resolve(),
        ]
        bad_patterns = [
            re.compile(r"/" + r"Users/[a-zA-Z0-9._-]+"),
            re.compile(r"/" + r"home/[a-zA-Z0-9._-]+"),
            re.compile(r"lemo-" + r"opuscar", re.IGNORECASE),
            re.compile(r"Lemo" + r"Lab"),
            re.compile(r"Opus\s*5\.5"),
        ]
        for fp in checked_files:
            content = fp.read_text(encoding="utf-8")
            for pat in bad_patterns:
                self.assertIsNone(pat.search(content), f"Redline violation in {fp}: {pat.pattern}")

        # CLI 单条 --visual-engine opuscar 烟雾验证 + 自动 readcheck 拉宽（故意给极短 2.6s 放 14 字标题）
        br = C.detect_browser_renderer()
        if not br.get("available"):
            self.skipTest("当前环境无可用无头 Chrome / playwright-core")
        out_short = self.root / "auto_extend_ink.mp4"
        res = GCB.render_opuscar_code_broll(
            out_short,
            sections=[{
                "id": "sec_01",
                "mode": "kinetic_text",
                "on_screen_text": "宣纸湿墨扩散与自动停留保护",
                "duration_sec": 2.6,
                "items": [{"label": "宣纸湿墨扩散与自动停留保护", "subtitle": "字多时自动拉宽防一闪而过"}],
            }],
            opuscar_style="ink-wash",
            fps=30,
            continuous_stage=False,
            readcheck=True,
            auto_extend_readcheck=True,
        )
        self.assertTrue(out_short.is_file() and out_short.stat().st_size > 8192)
        self.assertEqual(res["compositor_id"], "ink_wash_paper")
        self.assertGreater(float(res["duration_sec"]), 3.5, f"应自动拉宽超长标题停留时长: {res}")
        self.assertEqual(res["readcheck"]["exit_code"], 0, res["readcheck"])


if __name__ == "__main__":
    unittest.main()
