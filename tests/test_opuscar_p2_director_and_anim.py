#!/usr/bin/env python3
"""Opuscar Wave 2 (P2): 导演方法论先导规划器、反 PPT 硬检、连续摄影机物理材质舞台、四分轨物理混音与双端可编辑工程真机端到端测试。"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
ASSETS = ROOT / "short-video-studio" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import common as C
import director_treatment as DT
import knowledge_animator as KA
import plan_account_calendar as PAC


def _has_browser_and_ffmpeg() -> bool:
    ffmpeg = C.find_bin("ffmpeg")
    node = C.find_bin("node")
    if not ffmpeg or not node:
        return False
    info = C.detect_browser_renderer() if hasattr(C, "detect_browser_renderer") else {}
    if info.get("available"):
        return True
    pw_dir = Path.home() / ".short-video-studio" / "node_tools" / "node_modules" / "playwright-core"
    return pw_dir.is_dir()


def _probe_video_stream(mp4_path: Path) -> dict:
    ffprobe = C.find_bin("ffprobe") or "ffprobe"
    out = subprocess.check_output(
        [
            ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,pix_fmt,color_range,color_space,color_primaries,color_transfer,r_frame_rate",
            "-of", "json", str(mp4_path),
        ],
        text=True,
    )
    return json.loads(out)["streams"][0]


def _probe_audio_stream(mp4_path: Path) -> dict:
    ffprobe = C.find_bin("ffprobe") or "ffprobe"
    out = subprocess.check_output(
        [
            ffprobe, "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_rate,channels",
            "-of", "json", str(mp4_path),
        ],
        text=True,
    )
    streams = json.loads(out).get("streams") or []
    return streams[0] if streams else {}


class TestOpuscarP2DirectorAndAnim(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_opus_p2_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── 1. 导演构想器 8 要素 Schema、大白话构想单与反 PPT 门禁 ─────────────

    def test_01_director_treatment_schema_plain_cn_and_anti_ppt_gates(self) -> None:
        out_dir = self.root / "treatment_out"
        segments = [
            "很多人以为把画面塞得越满信息量就越大",
            "其实恰恰相反，把七成留白让出来反而让重点一眼跳出",
            "数据对照显示，留白充裕的页面平均停留翻了 2 倍",
            "第一步先定唯一主角，第二步再留足呼吸空间",
            "好作品靠克制取胜，留一分呼吸才让人记得住",
        ]
        tr = DT.build_treatment(
            topic="为什么留白反而让画面更有力量",
            script_segments=segments,
            style_slug="ink-wash",
            duration_sec=18.0,
            brief={"title": "留白的视觉力量"},
            out_dir=out_dir,
        )

        # 校验 8 要素 Schema 完整落盘
        tr_json_p = out_dir / "00_treatment.json"
        tr_md_p = out_dir / "00_导演构想单.md"
        self.assertTrue(tr_json_p.is_file())
        self.assertTrue(tr_md_p.is_file())

        self.assertEqual(tr["schema_version"], "1.0")
        self.assertEqual(tr["style_slug"], "ink-wash")
        self.assertEqual(tr["compositor_id"], "ink_wash_paper")
        self.assertEqual(tr["surface_tone"], "paper")
        self.assertEqual(tr["cadence_fps"], 12)
        self.assertAlmostEqual(tr["duration_sec"], 18.0, places=2)

        # 3 套候选叙事结构且仅 1 套选中
        cands = tr["candidate_structures"]
        self.assertEqual(len(cands), 3)
        self.assertEqual(sum(1 for c in cands if c.get("selected")), 1)

        # 三幕转折
        acts = tr["three_acts"]
        for k in ("act1_hook", "act2_turn", "act3_payoff"):
            self.assertTrue(str(acts.get(k) or "").strip())

        # 逐镜机位多样性 + 招牌镜头 + 原生转场
        shots = tr["shots"]
        self.assertGreaterEqual(len(shots), 4)
        self.assertGreaterEqual(len({s["camera_move"] for s in shots}), 3)
        self.assertTrue(any(s["is_signature_shot"] for s in shots))
        for sh in shots:
            self.assertEqual(sh["native_transition"], "ink_bleed")
            self.assertIn(sh["visual_archetype"], DT.VALID_VISUAL_ARCHETYPES)
            self.assertTrue(sh["why"])
            self.assertTrue(sh["headline"])

        # 三层声效计划含 silence_drops 与 j_cuts
        sp = tr["sound_plan"]
        self.assertGreaterEqual(len(sp["silence_drops"]), 1)
        self.assertGreaterEqual(len(sp["j_cuts"]), 1)
        self.assertGreaterEqual(len(sp["foley_cues"]), 3)
        self.assertEqual(len(tr["style_frame_times"]), 3)
        self.assertLess(tr["style_frame_times"][0], tr["style_frame_times"][1])
        self.assertLess(tr["style_frame_times"][1], tr["style_frame_times"][2])

        # 00_导演构想单.md 100% 大白话（过 validate_plain_cn 且零工程黑话、零品牌落款）
        md_text = tr_md_p.read_text(encoding="utf-8")
        PAC.validate_plain_cn(md_text, context="导演构想单")
        self.assertEqual(DT.find_extra_tech_jargon(md_text), [])
        for bad_jargon in ("WebGL2", "Karplus-Strong", "TREATMENT.md", "CameraRig", "stepOnTwos", "LUFS", "J-cut"):
            self.assertNotIn(bad_jargon.lower(), md_text.lower())

        # 反 PPT 门禁：正常构想单 PASS
        aud_ok = DT.audit_treatment_anti_ppt(tr, readcheck_report={"status": "PASS", "passed": True, "failures": []})
        self.assertTrue(aud_ok["passed"], aud_ok)
        self.assertEqual(aud_ok["issues"], [])

        # 故意破坏 1：清空 silence_drops -> 精准拦截
        tr_no_sil = copy.deepcopy(tr)
        tr_no_sil["sound_plan"]["silence_drops"] = []
        aud_no_sil = DT.audit_treatment_anti_ppt(tr_no_sil)
        self.assertFalse(aud_no_sil["passed"])
        self.assertTrue(any("静音" in msg or "silence" in msg.lower() for msg in aud_no_sil["issues"]))

        # 故意破坏 2：把转场改成 fade -> 精准拦截
        tr_fade = copy.deepcopy(tr)
        for s in tr_fade["shots"]:
            s["native_transition"] = "fade"
        aud_fade = DT.audit_treatment_anti_ppt(tr_fade)
        self.assertFalse(aud_fade["passed"])
        self.assertTrue(any("转场" in msg or "fade" in msg.lower() for msg in aud_fade["issues"]))

        # 故意破坏 3：机位动词全一样 -> 精准拦截
        tr_flat_cam = copy.deepcopy(tr)
        for s in tr_flat_cam["shots"]:
            s["camera_move"] = "push_in"
        aud_flat = DT.audit_treatment_anti_ppt(tr_flat_cam)
        self.assertFalse(aud_flat["passed"])
        self.assertTrue(any("机位" in msg for msg in aud_flat["issues"]))

        # 故意破坏 4：注入违禁第三方落款 -> 精准拦截
        tr_dirty = copy.deepcopy(tr)
        tr_dirty["logline"] = "powered by " + "Lemo" + "Lab " + "Opus " + "5.5"
        aud_dirty = DT.audit_treatment_anti_ppt(tr_dirty)
        self.assertFalse(aud_dirty["passed"])
        self.assertTrue(any("落款" in msg for msg in aud_dirty["issues"]))

        # 故意破坏 5：传入失败的 readcheck_report -> 精准拦截
        aud_rc_fail = DT.audit_treatment_anti_ppt(
            tr,
            readcheck_report={"status": "FAIL", "passed": False, "failures": [{"id": "headline_S01", "reason": "too_short"}]},
        )
        self.assertFalse(aud_rc_fail["passed"])
        self.assertTrue(any("阅读" in msg for msg in aud_rc_fail["issues"]))

    # ── 2. 真机端到端实渲两支不同物理材质短片（宣纸水墨 + 孔版印刷）────────

    def test_02_real_e2e_render_ink_wash_and_risograph_with_audio_qa_and_editables(self) -> None:
        if not _has_browser_and_ffmpeg():
            self.skipTest("缺少 Headless Chrome / playwright-core 或 ffmpeg 运行环境")

        # (A) 宣纸水墨（paper / 12fps / 7.5s / 1080x1920）
        ink_proj = self.root / "proj_ink_wash"
        ink_tr = DT.build_treatment(
            topic="宋画留白为何更有张力",
            script_segments=[
                "好画面从不靠填满取胜，留白才是视线锚点",
                "把满屏堆砌和七分留白摆在一起对比，主次高下立判",
                "减掉多余装饰，一句核心结论自然印进心里",
            ],
            style_slug="ink-wash",
            duration_sec=7.5,
            brief={"title": "宋画留白之道"},
        )
        ink_res = KA.render_opuscar_animation(
            project_dir=ink_proj,
            treatment=ink_tr,
            ratio="9x16",
            workers=2,
            film_grain="auto",
            export_editables=True,
            fps=30,
        )

        # 校验 1：3 张实码 Style Frame 拼图
        sf_ink = Path(ink_res["style_frames_3up"])
        self.assertTrue(sf_ink.is_file())
        with Image.open(sf_ink) as im_ink:
            arr_ink = np.asarray(im_ink.convert("RGB"), dtype=np.float32)
            self.assertGreater(im_ink.width, 1400)
            self.assertGreater(im_ink.height, 900)
            self.assertGreater(float(arr_ink.std()), 15.0)

        # 校验 2：--readcheck 实测退出码 0 & 通过
        rc_ink = ink_res["readcheck"]
        self.assertEqual(rc_ink["status"], "PASS", rc_ink)
        self.assertTrue(rc_ink["passed"], rc_ink)
        self.assertGreaterEqual(rc_ink["checked_count"], 2)
        self.assertEqual(rc_ink["failed_count"], 0)
        self.assertTrue(ink_res["anti_ppt"]["passed"], ink_res["anti_ppt"])

        # 校验 3：BT.709 TV Range 成片 + 音频轨编码就绪
        mp4_ink = Path(ink_res["video_out"])
        self.assertTrue(mp4_ink.is_file())
        vs_ink = _probe_video_stream(mp4_ink)
        self.assertEqual(int(vs_ink["width"]), 1080)
        self.assertEqual(int(vs_ink["height"]), 1920)
        self.assertEqual(vs_ink["pix_fmt"], "yuv420p")
        self.assertEqual(vs_ink["color_range"], "tv")
        self.assertEqual(vs_ink["color_space"], "bt709")
        self.assertEqual(vs_ink["color_primaries"], "bt709")
        self.assertEqual(vs_ink["color_transfer"], "bt709")

        as_ink = _probe_audio_stream(mp4_ink)
        self.assertEqual(as_ink.get("codec_name"), "aac")
        self.assertEqual(int(as_ink.get("channels") or 0), 2)

        # 校验 4：物理音频四分轨完整 + 响度 -14.0 ± 1.5 LUFS & TP <= -0.5 dBTP + Silence Drop
        aud_audio = ink_res["audio"]
        for stem_key in ("voice", "music", "sfx", "ambience"):
            sp = Path(aud_audio["stems"][stem_key])
            self.assertTrue(sp.is_file(), f"缺少音频分轨: {stem_key}")
            self.assertGreater(sp.stat().st_size, 4096)
        self.assertTrue(aud_audio["master_passed"], aud_audio)
        self.assertGreaterEqual(float(aud_audio["integrated_lufs"]), -15.5)
        self.assertLessEqual(float(aud_audio["integrated_lufs"]), -12.5)
        self.assertLessEqual(float(aud_audio["true_peak_dbtp"]), -0.5)
        self.assertGreaterEqual(len(aud_audio["silence_windows"]), 1)
        self.assertGreaterEqual(int(aud_audio["events_placed_count"]), 3)

        # 校验 5：升级版 audit_animation_video(surface_tone="paper", cadence_fps=12) 全绿
        qa_ink = ink_res["video_audit"]
        self.assertEqual(qa_ink["surface_tone"], "paper")
        self.assertEqual(qa_ink["cadence_fps"], 12.0)
        self.assertEqual(qa_ink["dead_zones"], [], qa_ink)
        self.assertEqual(qa_ink["flash_frames"], [], qa_ink)
        self.assertEqual(qa_ink["single_frame_spikes"], [], qa_ink)
        self.assertTrue(qa_ink["luminance_fingerprint"]["ok"], qa_ink["luminance_fingerprint"])
        self.assertTrue(qa_ink["passed"], qa_ink)

        # 校验 6：HyperFrames 可编辑工程 + 剪映原生草稿结构完整
        ed = ink_res["editables"]
        self.assertTrue(ed["ok"])

        hf_index = Path(ed["hyperframes"]["index_html"])
        hf_json = Path(ed["hyperframes"]["hyperframes_json"])
        hf_export = Path(ed["hyperframes"]["studio_export_json"])
        self.assertTrue(hf_index.is_file())
        self.assertTrue(hf_json.is_file())
        self.assertTrue(hf_export.is_file())
        hf_html = hf_index.read_text(encoding="utf-8")
        self.assertIn('data-composition-id="main"', hf_html)
        self.assertIn('class="clip picture"', hf_html)
        self.assertIn('class="clip cap-clip"', hf_html)
        self.assertIn('08_voice_stem.wav', hf_html)
        self.assertIn('08_music_stem.wav', hf_html)
        self.assertIn('08_sfx_stem.wav', hf_html)
        self.assertIn('08_ambience_stem.wav', hf_html)
        self.assertEqual(ed["hyperframes"]["counts"]["audio"], 4)

        jy_content_p = Path(ed["jianying_native"]["draft_content"])
        jy_meta_p = Path(ed["jianying_native"]["draft_meta_info"])
        self.assertTrue(jy_content_p.is_file())
        self.assertTrue(jy_meta_p.is_file())
        jy_doc = json.loads(jy_content_p.read_text(encoding="utf-8"))
        self.assertEqual(jy_doc["canvas_config"]["width"], 1080)
        self.assertEqual(jy_doc["canvas_config"]["height"], 1920)
        track_types = [t["type"] for t in jy_doc["tracks"]]
        self.assertEqual(track_types.count("video"), 1)
        self.assertEqual(track_types.count("text"), 1)
        self.assertEqual(track_types.count("audio"), 4)
        self.assertEqual(len(jy_doc["materials"]["audios"]), 4)
        self.assertGreaterEqual(len(jy_doc["materials"]["texts"]), 3)
        # 确认剪映草稿中媒体路径全部采用占位符协议，零个人绝对路径
        forbidden_home = "/" + "Users/"
        self.assertNotIn(forbidden_home, jy_content_p.read_text(encoding="utf-8"))
        self.assertNotIn(forbidden_home, jy_meta_p.read_text(encoding="utf-8"))

        # (B) 孔版印刷（risograph / paper / 12fps / 7.5s / 1080x1920）
        riso_proj = self.root / "proj_risograph"
        riso_tr = DT.build_treatment(
            topic="三色套印如何省钱又出彩",
            script_segments=[
                "传统四色印刷成本高，三色孔版套印反而更有个性",
                "蓝黄粉三张油墨版微微错位，自动叠出七种丰富色阶",
                "把限制变成辨识度，就是独立设计的巧思",
            ],
            style_slug="risograph",
            duration_sec=7.5,
            brief={"title": "孔版套印巧思"},
        )
        riso_res = KA.render_opuscar_animation(
            project_dir=riso_proj,
            treatment=riso_tr,
            ratio="9x16",
            workers=2,
            film_grain="auto",
            export_editables=False,
            fps=30,
        )

        self.assertTrue(Path(riso_res["style_frames_3up"]).is_file())
        self.assertTrue(riso_res["readcheck"]["passed"], riso_res["readcheck"])
        self.assertTrue(riso_res["anti_ppt"]["passed"], riso_res["anti_ppt"])
        self.assertTrue(riso_res["audio"]["master_passed"], riso_res["audio"])
        self.assertGreaterEqual(float(riso_res["audio"]["integrated_lufs"]), -15.5)
        self.assertLessEqual(float(riso_res["audio"]["integrated_lufs"]), -12.5)
        self.assertLessEqual(float(riso_res["audio"]["true_peak_dbtp"]), -0.5)

        qa_riso = riso_res["video_audit"]
        self.assertEqual(qa_riso["surface_tone"], "paper")
        self.assertEqual(qa_riso["cadence_fps"], 12.0)
        self.assertEqual(qa_riso["dead_zones"], [], qa_riso)
        self.assertEqual(qa_riso["flash_frames"], [], qa_riso)
        self.assertEqual(qa_riso["single_frame_spikes"], [], qa_riso)
        self.assertTrue(qa_riso["passed"], qa_riso)

        # 验证孔版印刷与宣纸水墨在真实渲染色彩饱和度上存在显著材质区分
        with Image.open(riso_res["style_frames_3up"]) as im_riso:
            arr_riso = np.asarray(im_riso.convert("RGB"), dtype=np.float32)
        sat_ink = float(np.mean(arr_ink.max(axis=2) - arr_ink.min(axis=2)))
        sat_riso = float(np.mean(arr_riso.max(axis=2) - arr_riso.min(axis=2)))
        self.assertGreater(sat_riso, sat_ink + 4.0, f"孔版应比水墨色彩饱和度更高 (riso={sat_riso:.2f}, ink={sat_ink:.2f})")

    # ── 3. 全仓红线静态守卫（零隐私路径、零违禁落款、零 FFmpeg 禁用参数）──

    def test_03_static_redlines_and_legacy_assets_preserved(self) -> None:
        self.assertTrue((ASSETS / "canvas_runtime" / "anim_starter.html").is_file())
        self.assertTrue((ASSETS / "canvas_runtime" / "opuscar_stage.html").is_file())

        forbidden_home = "/" + "Users/"
        brand_a = ("lemo" + "lab").lower()
        brand_b = ("opus " + "5.5").lower()
        targets = (
            SCRIPTS / "director_treatment.py",
            SCRIPTS / "knowledge_animator.py",
            ASSETS / "canvas_runtime" / "opuscar_stage.html",
            Path(__file__).resolve(),
        )
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(forbidden_home, txt, f"{fp.name} 不得包含个人绝对路径")
            self.assertNotIn(brand_a, txt.lower(), f"{fp.name} 不得包含违禁品牌字面量")
            self.assertNotIn(brand_b, txt.lower(), f"{fp.name} 不得包含违禁模型字面量")

        ka_src = (SCRIPTS / "knowledge_animator.py").read_text(encoding="utf-8")
        dt_src = (SCRIPTS / "director_treatment.py").read_text(encoding="utf-8")
        for bad in ("drawtext", "-vsync", "yuvj420p"):
            self.assertNotIn(bad, ka_src)
            self.assertNotIn(bad, dt_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
