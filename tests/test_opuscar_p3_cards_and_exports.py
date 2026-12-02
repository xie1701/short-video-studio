#!/usr/bin/env python3
"""Opuscar Wave 2 (P3): 无框物理材质动效卡片、0ms 物理拟音与三端可编辑导出端到端真机测试。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
TEMPLATES = ROOT / "short-video-studio" / "assets" / "motion_templates"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import common as C  # noqa: E402
import export_hyperframes as EHF  # noqa: E402
import export_jianying_native as EJN  # noqa: E402
import export_otio as EOTIO  # noqa: E402
import independent_verifier as IV  # noqa: E402
import motion_html_renderer as MHR  # noqa: E402
import physical_audio_engine as PAE  # noqa: E402
import render_mp4 as RM  # noqa: E402
import step6_packaging as S6  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _extract_rgba_frame(mov_path: Path, t_sec: float) -> np.ndarray:
    """用 FFmpeg 抽取透明 .mov 单帧并保留完整 RGBA 4 通道。"""
    ffmpeg = C.find_bin("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    out_png = mov_path.with_name(f"{mov_path.stem}_rgba_{int(round(t_sec * 100))}.png")
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error",
            "-ss", f"{t_sec:.3f}",
            "-i", str(mov_path),
            "-frames:v", "1",
            "-pix_fmt", "rgba",
            str(out_png),
        ],
        check=True,
    )
    with Image.open(out_png) as im:
        return np.asarray(im.convert("RGBA"), dtype=np.uint8)


def _generate_talking_head_sim_video(ffmpeg_bin: str, out_mp4: Path, dur_sec: float = 4.0) -> Path:
    """生成带真实人像轮廓与环境光影层次的 1080x1920 模拟实拍口播底片（纯 PIL + FFmpeg，零 drawtext）。"""
    bg_png = out_mp4.with_suffix(".bg.png")
    img = Image.new("RGB", (1080, 1920), (34, 42, 54))
    arr = np.zeros((1920, 1080, 3), dtype=np.uint8)
    yy = np.linspace(0.0, 1.0, 1920)[:, None]
    xx = np.linspace(0.0, 1.0, 1080)[None, :]
    # 室内自然窗光渐变墙面 + 暖木景深
    r = np.clip(48 + 72 * (1.0 - yy * 0.7) + 34 * np.exp(-((xx - 0.25) ** 2 + (yy - 0.22) ** 2) / 0.12), 0, 255)
    g = np.clip(52 + 64 * (1.0 - yy * 0.65) + 26 * np.exp(-((xx - 0.25) ** 2 + (yy - 0.22) ** 2) / 0.12), 0, 255)
    b = np.clip(62 + 54 * (1.0 - yy * 0.6) + 18 * np.exp(-((xx - 0.80) ** 2 + (yy - 0.30) ** 2) / 0.15), 0, 255)
    arr[:, :, 0] = r.astype(np.uint8)
    arr[:, :, 1] = g.astype(np.uint8)
    arr[:, :, 2] = b.astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    drw = ImageDraw.Draw(img)
    # 模拟书架/室内纵深与实拍中景主播轮廓（肩部与头部居中偏下）
    drw.rectangle([40, 200, 310, 1180], fill=(64, 52, 44))
    drw.rectangle([760, 240, 1040, 1140], fill=(56, 60, 68))
    drw.ellipse([392, 690, 688, 1015], fill=(214, 174, 146))  # 主播面部
    drw.ellipse([438, 820, 488, 855], fill=(42, 34, 30))
    drw.ellipse([592, 820, 642, 855], fill=(42, 34, 30))
    drw.arc([490, 895, 590, 955], start=10, end=170, fill=(142, 74, 68), width=7)
    drw.rounded_rectangle([240, 1005, 840, 1920], radius=160, fill=(38, 48, 66))  # 主播西装肩部
    # 模拟底部居中白字字幕带参考标线（位于 y:1260..1360）
    drw.rounded_rectangle([240, 1290, 840, 1365], radius=14, fill=(18, 22, 28))
    img.save(bg_png)

    subprocess.run(
        [
            ffmpeg_bin, "-y", "-v", "error",
            "-loop", "1", "-framerate", "30", "-t", f"{dur_sec:.3f}",
            "-i", str(bg_png),
            "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


def _write_simple_cube_lut(out_cube: Path) -> Path:
    lines = [
        'TITLE "TestCleanLUT"',
        "LUT_3D_SIZE 2",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    for b_i in (0, 1):
        for g_i in (0, 1):
            for r_i in (0, 1):
                lines.append(f"{min(1.0, r_i * 0.94 + 0.04):.6f} {min(1.0, g_i * 0.95 + 0.03):.6f} {min(1.0, b_i * 0.92 + 0.02):.6f}")
    out_cube.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_cube


def _write_sine_wav(ffmpeg_bin: str, out_wav: Path, dur_sec: float, freq_hz: int = 330) -> Path:
    subprocess.run(
        [
            ffmpeg_bin, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq_hz}:sample_rate=48000:duration={dur_sec:.3f}",
            "-ac", "2", "-ar", "48000",
            str(out_wav),
        ],
        check=True,
    )
    return out_wav


class TestOpuscarP3CardsAndExports(unittest.TestCase):
    def test_01_isolation_guards_for_legacy_styles_and_replica_mode(self) -> None:
        """严守 style_01/02/03/17 与 replica 模式零侵扰红线。"""
        for sid in ("style_01", "style_02", "style_03", "style_17"):
            self.assertIsNone(MHR.resolve_panel_opus_style({"mode": "dark_typewriter_card_pip"}, style_id=sid), sid)
            self.assertIsNone(
                MHR.resolve_opuscar_card_material(
                    {"mode": "concept_diagram_pip", "frameless_card": True},
                    style_id=sid,
                    creative_mode="editorial",
                ),
                sid,
            )
            self.assertIsNone(
                MHR.resolve_opuscar_card_material(
                    {"mode": "concept_diagram_pip", "frameless_card": True},
                    style_id=sid,
                    creative_mode="replica",
                ),
                sid,
            )

        # replica 模式下即使是非传统风格且设了 frameless_card，未显式指定 opuscar_material/card_renderer 也不得激活
        self.assertIsNone(
            MHR.resolve_opuscar_card_material(
                {"mode": "concept_diagram_pip", "frameless_card": True},
                style_id="style_14",
                creative_mode="replica",
            )
        )
        # editorial 模式启用 frameless_card 或显式指定 6 大物理材质时正常激活
        self.assertEqual(
            MHR.resolve_opuscar_card_material(
                {"mode": "concept_diagram_pip", "frameless_card": True},
                style_id="style_20",
                creative_mode="editorial",
            ),
            "ink_wash_paper",
        )
        for mat in MHR.OPUSCAR_MATERIAL_IDS:
            spec = MHR.build_panel_job_spec(
                {"mode": "opuscar_overlay_card", "opuscar_material": mat, "panel_title": "实测核心结论"},
                dur_sec=3.0,
                style_id="style_14",
                creative_mode="editorial",
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["page"], "opuscar_cards.html")
            self.assertEqual(spec["material"], mat)
            self.assertTrue(spec["alpha"])
            self.assertTrue(spec["export_events"])

        # step6 未启用无框材质卡片时严格返回空列表（零侵扰原 SFX 管线）
        with tempfile.TemporaryDirectory() as td:
            evs = S6.collect_opuscar_card_foley_events(
                Path(td),
                {"clips": [{"clip_id": "c1", "timeline_in_sec": 0.0, "timeline_out_sec": 3.0}]},
                [{"id": "pkg_001", "kind": "center_burst_title", "start_frame": 10, "end_frame": 60, "text_or_asset": "普通花字"}],
                fps=30,
                total_dur=3.0,
            )
            self.assertEqual(evs, [])

    def test_02_headless_chrome_frameless_alpha_cards_events_foley_and_overlay(self) -> None:
        """真机 Headless Chrome 渲染多套无框物理材质透明 .mov，验 Alpha、字幕安全带、.events.json、0ms 拟音与实拍叠加。"""
        if not MHR.is_html_motion_available() or not C.detect_browser_renderer().get("available"):
            self.skipTest("无可用 Chromium 浏览器桥接")
        ffmpeg = C.find_bin("ffmpeg")
        if not ffmpeg:
            self.skipTest("无可用 FFmpeg")

        card_cases = {
            "ink_quote": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "ink_wash_paper",
                "card_type": "quote_seal",
                "title": "先留白再落墨",
                "lines": ["删掉多余装饰框", "重点自然跳出画面"],
                "stamp_text": "留白",
                "citation": "实拍构图札记",
            },
            "riso_metric": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "risograph_print",
                "card_type": "metric",
                "metric_value": "38%",
                "title": "完播率实测提升",
                "subtitle": "前 3 秒把核心结论压进视野重心",
                "stamp_text": "实测",
            },
            "blueprint_process": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "blueprint_draft",
                "card_type": "process",
                "title": "三步校准画面结构",
                "items": [
                    {"ord": "01", "label": "锁定视线锚点", "desc": "避开顶部栏位"},
                    {"ord": "02", "label": "无框材质叠层", "desc": "零黑底通透叠加"},
                    {"ord": "03", "label": "留空字幕安全带", "desc": "底区干净可读"},
                ],
                "stamp_text": "校核",
            },
            "archive_compare": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "archive_lighttable",
                "card_type": "compare",
                "title": "叠加方式对照",
                "items": [
                    {"label": "居中圆角大黑盒", "desc": "遮挡人物且割裂画面", "positive": False},
                    {"label": "无框物理材质贴层", "desc": "融进实拍光线与节奏", "positive": True},
                ],
                "stamp_text": "对照",
            },
            "watercolor_checklist": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "watercolor_journal",
                "card_type": "checklist",
                "title": "手账出镜三要点",
                "items": [
                    {"ord": "01", "label": "手撕纸边贴紧左缘"},
                    {"ord": "02", "label": "水彩晕染自然过渡"},
                    {"ord": "03", "label": "针管笔标注收住视线"},
                ],
            },
            "crt_core": {
                "mode": "opuscar_overlay_card",
                "opuscar_material": "crt_phosphor",
                "card_type": "core_point",
                "title": "0ms 声画材质统一",
                "lines": ["每张卡片同步导出事件时间戳", "入场落印自动触发物理拟音"],
                "stamp_text": "同步",
            },
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = {
                k: MHR.build_opuscar_card_job_spec(cfg, dur_sec=2.6, style_id="style_14", creative_mode="editorial")
                for k, cfg in card_cases.items()
            }
            rendered = MHR.batch_render_motion_jobs(jobs, root / "render_work", fps=30)
            self.assertEqual(set(rendered.keys()), set(card_cases.keys()))

            base_talk = _generate_talking_head_sim_video(ffmpeg, root / "talking_head.mp4", dur_sec=2.8)
            composited_imgs: List[Tuple[str, Image.Image]] = []

            for k, cfg in card_cases.items():
                mov_p = rendered[k]
                self.assertTrue(mov_p.is_file() and mov_p.stat().st_size > 4096, k)
                self.assertEqual(mov_p.suffix.lower(), ".mov")

                # 1) 校验 RGBA 透明通道真实有效 + 底部字幕带 y:1200..1440 dirty_ratio <= 0.04
                rgba = _extract_rgba_frame(mov_p, 1.3)
                self.assertEqual(rgba.shape, (1920, 1080, 4), k)
                alpha = rgba[:, :, 3]
                corners = [
                    int(alpha[8, 8]),
                    int(alpha[8, 1071]),
                    int(alpha[1911, 8]),
                    int(alpha[1911, 1071]),
                ]
                self.assertEqual(corners, [0, 0, 0, 0], f"{k} corners not fully transparent: {corners}")
                self.assertGreater(int(alpha.max()), 200, f"{k} card body max alpha <= 200")
                opaque_ratio = float(np.mean(alpha[160:1160, :] > 180))
                self.assertGreaterEqual(opaque_ratio, 0.05, f"{k} body opaque_ratio too small: {opaque_ratio:.4f}")

                sub_band_alpha = alpha[1200:1440, 100:980]
                dirty_ratio = float(np.mean(sub_band_alpha > 12))
                self.assertLessEqual(dirty_ratio, 0.04, f"{k} subtitle band dirty_ratio={dirty_ratio:.4f} > 0.04")

                # 2) 校验 .events.json 导出且可驱动 physical_audio_engine.render_foley_cue()
                ev_p = MHR.motion_events_path_for(mov_p)
                self.assertIsNotNone(ev_p, f"{k} missing .events.json")
                ev_doc = json.loads(ev_p.read_text(encoding="utf-8"))
                self.assertGreaterEqual(len(ev_doc.get("events") or []), 2, k)
                self.assertEqual(ev_doc["meta"]["compositorId"], cfg["opuscar_material"])
                first_ev = ev_doc["events"][0]
                wav_out = root / f"foley_{k}.wav"
                foley_arr = PAE.render_foley_cue(
                    first_ev["material"],
                    first_ev["type"],
                    out_wav=wav_out,
                    intensity=float(first_ev.get("intensity", 0.9)),
                    stereo=True,
                )
                self.assertTrue(wav_out.is_file() and wav_out.stat().st_size > 1024, k)
                self.assertGreater(float(np.max(np.abs(foley_arr))), 0.05, k)

                # 3) 实测 FFmpeg overlay 叠到模拟实拍底片上，检查输出帧完整清晰
                comp_mp4 = root / f"comp_{k}.mp4"
                cmd = MHR.build_html_motion_panel_cmd(
                    ffmpeg_bin=ffmpeg,
                    media_path=str(base_talk),
                    src_in=0.0,
                    src_avail=2.6,
                    base_vf_chain="fps=fps=30,trim=duration=2.6000,setpts=PTS-STARTPTS",
                    pip_layout={**cfg, "_v11_html_motion_is_overlay": True},
                    rendered_bg_or_ov=mov_p,
                    clip_frames=78,
                    fps=30,
                    out_mp4=comp_mp4,
                    style_id="style_14",
                )
                self.assertIsNotNone(cmd, k)
                subprocess.run(cmd, check=True, capture_output=True)
                self.assertTrue(comp_mp4.is_file() and comp_mp4.stat().st_size > 4096, k)
                comp_png = root / f"comp_{k}.png"
                subprocess.run(
                    [ffmpeg, "-y", "-v", "error", "-ss", "1.300", "-i", str(comp_mp4), "-frames:v", "1", str(comp_png)],
                    check=True,
                )
                with Image.open(comp_png) as cim:
                    composited_imgs.append((cfg["opuscar_material"], cim.convert("RGB").copy()))

            # 生成 3x2 实拍叠层可视化拼图（仅当显式传入 SVS_OPUSCAR_SCREENSHOT_OUT 时同步落盘审验图）
            grid_out_env = os.environ.get("SVS_OPUSCAR_SCREENSHOT_OUT", "").strip()
            tile_w, tile_h = 360, 640
            cols, rows = 3, 2
            pad = 16
            grid = Image.new("RGB", (cols * tile_w + (cols + 1) * pad, rows * tile_h + (rows + 1) * pad), (18, 20, 24))
            for idx_im, (_, im_rgb) in enumerate(composited_imgs[:6]):
                r_i, c_i = divmod(idx_im, cols)
                resized = im_rgb.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                grid.paste(resized, (pad + c_i * (tile_w + pad), pad + r_i * (tile_h + pad)))
            tmp_grid = root / "opuscar_cards_grid.png"
            grid.save(tmp_grid)
            self.assertTrue(tmp_grid.is_file() and tmp_grid.stat().st_size > 10000)
            if grid_out_env:
                dst_grid = Path(grid_out_env)
                dst_grid.parent.mkdir(parents=True, exist_ok=True)
                grid.save(dst_grid)

    def test_03_end_to_end_cache_key_100pct_hit_and_three_exporters_with_motion_overlays(self) -> None:
        """端到端实测：段缓存 100% 命中（0 降级）+ step6 0ms 物理拟音 + HyperFrames / 剪映原生 / OTIO 三端独立叠加轨。"""
        if not MHR.is_html_motion_available() or not C.detect_browser_renderer().get("available"):
            self.skipTest("无可用 Chromium 浏览器桥接")
        ffmpeg = C.find_bin("ffmpeg")
        if not ffmpeg:
            self.skipTest("无可用 FFmpeg")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "demo_proj" / "pipeline"
            pdir.mkdir(parents=True, exist_ok=True)

            clip_a = _generate_talking_head_sim_video(ffmpeg, pdir / "clip_a.mp4", dur_sec=6.2)
            lut_p = _write_simple_cube_lut(pdir / "clean.cube")
            voice_wav = _write_sine_wav(ffmpeg, pdir / "08_voice_master.wav", dur_sec=6.0, freq_hz=320)
            bgm_wav = _write_sine_wav(ffmpeg, pdir / "08_bgm_ducked.wav", dur_sec=6.0, freq_hz=180)
            nat_wav = _write_sine_wav(ffmpeg, pdir / "08_nat_sound.wav", dur_sec=6.0, freq_hz=120)
            master_wav = _write_sine_wav(ffmpeg, pdir / "08_mixed_master.wav", dur_sec=6.0, freq_hz=260)

            C.write_json(pdir / "01_manifest.json", {
                "items": [{
                    "normalized_mp4": str(clip_a),
                    "role": "a_roll",
                    "duration_sec": 6.2,
                    "faces": [],
                    "eye_anchor": {"cx": 0.5, "cy": 0.42},
                }],
            })
            C.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 6.0,
                "total_duration_sec": 6.0,
                "locked_voice_wav": str(voice_wav),
                "locked_bgm_wav": str(bgm_wav),
                "sentences": [
                    {"id": "s1", "text": "无框物理材质卡片叠在实拍画面上。", "start_sec": 0.2, "end_sec": 2.8},
                    {"id": "s2", "text": "三端工程都能直接保留透明叠加轨。", "start_sec": 3.0, "end_sec": 5.8},
                ],
            })
            C.write_json(pdir / "04_edl.json", {
                "step": "step4",
                "style_id": "style_14",
                "creative_mode": "editorial",
                "fps": 30,
                "canvas": {"width": 1080, "height": 1920},
                "total_duration_sec": 6.0,
                "total_frames": 180,
                "clip_count": 2,
                "clips": [
                    {
                        "clip_id": "c1",
                        "track_role": "a_roll",
                        "media_path": str(clip_a),
                        "source_in_sec": 0.0,
                        "source_out_sec": 3.0,
                        "timeline_in_sec": 0.0,
                        "timeline_out_sec": 3.0,
                        "timeline_in_frame": 0,
                        "timeline_out_frame": 90,
                        "duration_sec": 3.0,
                        "ken_burns": {"zoom_start": 1.0, "zoom_end": 1.05},
                        "pip_layout": {
                            "mode": "opuscar_overlay_card",
                            "opuscar_material": "ink_wash_paper",
                            "card_type": "quote_seal",
                            "panel_title": "无框水墨批注",
                            "panel_lines": ["不遮主播视线", "真透明通道叠加"],
                            "stamp_text": "留白",
                            "face_anchor": None,
                        },
                    },
                    {
                        "clip_id": "c2",
                        "track_role": "a_roll",
                        "media_path": str(clip_a),
                        "source_in_sec": 2.0,
                        "source_out_sec": 5.0,
                        "timeline_in_sec": 3.0,
                        "timeline_out_sec": 6.0,
                        "timeline_in_frame": 90,
                        "timeline_out_frame": 180,
                        "duration_sec": 3.0,
                        "ken_burns": {"zoom_start": 1.0, "zoom_end": 1.04},
                    },
                ],
            })
            C.write_json(pdir / "05_subtitles.json", {
                "step": "step5",
                "template_id": "style_14",
                "entries": [
                    {
                        "id": "sub_01",
                        "text": "无框物理材质卡片叠在实拍画面上",
                        "keywords": ["物理材质"],
                        "start_sec": 0.2,
                        "end_sec": 2.8,
                        "final_bbox": {"x": 220, "y": 1280, "w": 640, "h": 92},
                    },
                    {
                        "id": "sub_02",
                        "text": "三端工程都能保留透明叠加轨",
                        "keywords": ["透明叠加轨"],
                        "start_sec": 3.0,
                        "end_sec": 5.8,
                        "final_bbox": {"x": 220, "y": 1280, "w": 640, "h": 92},
                    },
                ],
            })
            C.write_json(pdir / "06_packaging.json", {
                "step": "step6",
                "style_id": "style_14",
                "sfx_cues": [],
                "visual_elements": [
                    {
                        "id": "pkg_card_02",
                        "kind": "opuscar_overlay_card",
                        "card_renderer": "opuscar",
                        "opuscar_material": "blueprint_draft",
                        "card_type": "metric",
                        "metric_value": "100%",
                        "text_or_asset": "缓存同源命中",
                        "subtext": "零重复重渲降级",
                        "start_frame": 96,
                        "end_frame": 172,
                        "final_bbox": {"x": 160, "y": 240, "w": 760, "h": 340},
                    },
                ],
            })
            lut_esc = str(lut_p).replace("\\", "/").replace(":", "\\:")
            color_vf = f"eq=contrast=1.04,lut3d='{lut_esc}'"
            C.write_json(pdir / "07_color_plan.json", {
                "step": "step7",
                "lut_path": str(lut_p),
                "clip_plans": [
                    {"clip_id": "c1", "apply_color_grade": True, "vf_filter": color_vf},
                    {"clip_id": "c2", "apply_color_grade": True, "vf_filter": color_vf},
                ],
            })
            C.write_json(pdir / "08_mix_metrics.json", {
                "step": "step8",
                "master_wav": str(master_wav),
                "voice_master_wav": str(voice_wav),
                "bgm_ducked_wav": str(bgm_wav),
                "nat_sound_wav": str(nat_wav),
                "duration_sec": 6.0,
            })

            # 1) 跑正式 render_mp4：生成 _render_final/seg_XXX_f.mp4 + .sha256 + .meta.json 并持久化 motion_assets/
            final_mp4 = RM.render_mp4(pdir, preview=False)
            self.assertTrue(final_mp4.is_file() and final_mp4.stat().st_size > 8192)
            self.assertTrue((pdir / "_render_final" / "seg_000_f.mp4").is_file())
            self.assertTrue((pdir / "_render_final" / "seg_000_f.sha256").is_file())
            self.assertTrue((pdir / "_render_final" / "seg_001_f.mp4").is_file())
            self.assertTrue((pdir / "_render_final" / "seg_001_f.sha256").is_file())

            pkg_after = C.read_json(pdir / "06_packaging.json")
            persisted_assets = pkg_after.get("rendered_motion_assets") or []
            self.assertGreaterEqual(len(persisted_assets), 2, f"应持久化 2 个透明动效卡片: {persisted_assets}")
            for a in persisted_assets:
                ap = pdir / a["path"]
                self.assertTrue(ap.is_file() and ap.suffix.lower() == ".mov", a)
                self.assertTrue(a.get("events_json") and (pdir / a["events_json"]).is_file(), a)

            edl_after = C.read_json(pdir / "04_edl.json")
            self.assertIsInstance(edl_after["clips"][0].get("motion_overlay_asset"), dict)

            # 2) 用 .events.json 挂载 step6 0ms 物质拟音 WAV 并校验混入 06_sfx_track.wav
            foley_res = S6.attach_opuscar_card_foley_to_packaging(pdir)
            self.assertTrue(foley_res["applied"])
            self.assertGreaterEqual(foley_res["count"], 4)
            sfx_wav_p = pdir / "06_sfx_track.wav"
            self.assertTrue(sfx_wav_p.is_file() and sfx_wav_p.stat().st_size > 4096)
            C.write_json(pdir / "08_mix_metrics.json", {
                **C.read_json(pdir / "08_mix_metrics.json"),
                "sfx_master_wav": str(sfx_wav_p),
            })

            # 3) 断点 A + B 实测：export_hyperframes 100% 命中段缓存（0 次调用 _export_graded_segment）并保留 30fps 透明 .mov！
            with mock.patch("export_hyperframes._export_graded_segment") as mock_rerender:
                hf_st = EHF.export_hyperframes_draft(pdir, prepared_segments=True)
            self.assertEqual(hf_st["status"], "success", hf_st)
            self.assertEqual(mock_rerender.call_count, 0, "段缓存必须 100% 命中，严禁回退重渲！")
            self.assertEqual(hf_st["segment_cache_hits"], 2)
            self.assertEqual(hf_st["segment_cache_misses"], 0)
            self.assertEqual(hf_st["segment_cache_hit_rate"], 1.0)
            self.assertGreaterEqual(hf_st["motion_overlays_count"], 2)

            draft_dir = Path(hf_st["draft_dir"])
            nodes = EHF.StudioMarkup(draft_dir / "index.html").nodes
            ov_vids = [a for tag, a in nodes if tag == "video" and a.get("data-track-kind") == "graphics"]
            self.assertGreaterEqual(len(ov_vids), 2, "HyperFrames index.html 必须包含 30fps 透明材质卡片 <video> 叠加轨")
            for ov in ov_vids:
                self.assertEqual(ov.get("data-alpha-channel"), "true")
                self.assertTrue(ov["src"].startswith("media/overlays/"))
                self.assertTrue((draft_dir / ov["src"]).is_file())
            with mock.patch.object(IV, "_hyperframes_cli", return_value=None):
                iv_hf = IV._verify_hyperframes(pdir)
            self.assertEqual(iv_hf["status"], "SKIPPED_UNAVAILABLE", iv_hf)
            self.assertEqual(iv_hf["errors"], ["未找到可执行 HyperFrames CLI"])

            # 负例防伪：篡改 LUT 文件内容后 verify_graded_segment_cache 必须立即失效返回 False
            lut_p.write_text(lut_p.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
            still_valid, _ = RM.verify_graded_segment_cache(
                prepared_mp4=pdir / "_render_final" / "seg_000_f.mp4",
                ffmpeg_bin=ffmpeg,
                shot=edl_after["clips"][0],
                color_vf=color_vf,
                eye_by_mp4={str(clip_a): {"cx": 0.5, "cy": 0.42}},
                fps=30,
                style_id="style_14",
                lut_path=str(lut_p),
                pipeline_dir=pdir,
                preview=False,
            )
            self.assertFalse(still_valid, "LUT 改动后段缓存键必须严格失效")

            # 4) 模拟 tidy_workspace 清理 _render_final 后，motion_assets/ 必须幸存且剪映原生 + OTIO 导出完整！
            WG.tidy_workspace(pdir, out_dir=pdir.parent / "out")
            self.assertFalse((pdir / "_render_final").exists())
            self.assertTrue((pdir / "motion_assets" / "manifest.json").is_file())

            # 5) 断点 C-1：剪映原生草稿包含独立叠加视频轨、Resources/overlays/ 复制到位、层级位于主画面之上且字幕之下、离线黑盒 0 报错
            jy_st = EJN.export_native_draft(pdir)
            self.assertEqual(jy_st["status"], "success", jy_st)
            self.assertGreaterEqual(jy_st["counts"]["motion_overlay_segments"], 2)
            self.assertGreaterEqual(jy_st["counts"]["motion_overlay_tracks"], 1)
            jy_draft = Path(jy_st["draft_dir"])
            self.assertTrue((jy_draft / "Resources" / "overlays").is_dir())
            self.assertGreaterEqual(len(list((jy_draft / "Resources" / "overlays").glob("*.mov"))), 2)

            jy_doc = C.read_json(Path(jy_st["draft_content"]))
            vid_tracks = [t for t in jy_doc["tracks"] if t["type"] == "video"]
            txt_tracks = [t for t in jy_doc["tracks"] if t["type"] == "text"]
            ov_tracks = [t for t in vid_tracks if str(t.get("name") or "").startswith("motion_overlays")]
            self.assertGreaterEqual(len(ov_tracks), 1)
            main_ri = vid_tracks[0]["segments"][0]["render_index"]
            ov_ri = ov_tracks[0]["segments"][0]["render_index"]
            sub_ri = txt_tracks[0]["segments"][0]["render_index"]
            self.assertLess(main_ri, ov_ri, "叠加视频轨层级必须高于主视频轨")
            self.assertLess(ov_ri, sub_ri, "叠加视频轨层级必须低于字幕轨")
            self.assertEqual(IV._verify_jianying_native_dir(pdir), [], "剪映原生离线黑盒校验必须 0 报错")

            # 6) 断点 C-2：OTIO 包含 V2_MotionOverlays 独立叠加视频轨且往返校验 < 1 帧漂移
            otio_st = EOTIO.export_otio_timeline(pdir)
            self.assertEqual(otio_st["status"], "success", otio_st)
            self.assertTrue(otio_st["has_motion_overlays_track"])
            self.assertTrue(otio_st["roundtrip_verification"]["ok"], otio_st["roundtrip_verification"]["errors"])
            self.assertLess(otio_st["roundtrip_verification"]["av_sync_drift_frames"], 1.0)
            otio_doc = C.read_json(Path(otio_st["otio_path"]))
            tmap = {t["name"]: t for t in otio_doc["tracks"]["children"]}
            self.assertIn("V2_MotionOverlays", tmap)
            mo_clips = [c for c in tmap["V2_MotionOverlays"]["children"] if c["OTIO_SCHEMA"] == "Clip.2"]
            self.assertGreaterEqual(len(mo_clips), 2)
            for mc in mo_clips:
                ref = mc["media_references"]["DEFAULT_MEDIA"]
                self.assertEqual(ref["OTIO_SCHEMA"], "ExternalReference.1")
                self.assertTrue(ref["target_url"].endswith(".mov"))
                self.assertGreater(mc["source_range"]["duration"]["value"], 0)

    def test_04_redlines_no_private_paths_no_brand_leak_and_determinism(self) -> None:
        """合规红线审计：零个人路径、零上游落款、模板零随机/时钟调用。"""
        checked = [
            TEMPLATES / "opuscar_cards.html",
            SCRIPTS / "motion_html_renderer.py",
            SCRIPTS / "step6_packaging.py",
            SCRIPTS / "render_mp4.py",
            SCRIPTS / "export_hyperframes.py",
            SCRIPTS / "export_jianying_native.py",
            SCRIPTS / "export_otio.py",
            Path(__file__).resolve(),
        ]
        bad_pats = [
            re.compile(r"/" + r"Users/[a-zA-Z0-9._-]+"),
            re.compile(r"/" + r"home/[a-zA-Z0-9._-]+"),
            re.compile(r"Lemo" + r"Lab", re.IGNORECASE),
            re.compile(r"Opus\s*5\.5", re.IGNORECASE),
        ]
        for fp in checked:
            txt = fp.read_text(encoding="utf-8")
            for pat in bad_pats:
                self.assertIsNone(pat.search(txt), f"Redline violation in {fp.name}: {pat.pattern}")

        cards_html = (TEMPLATES / "opuscar_cards.html").read_text(encoding="utf-8")
        self.assertNotIn("Math.random", cards_html)
        self.assertNotIn("Date.now", cards_html)


if __name__ == "__main__":
    unittest.main()
