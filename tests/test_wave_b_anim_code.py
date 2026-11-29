#!/usr/bin/env python3
"""Wave B (B1/B2/B3) 行为级与端到端闭环回归测试：覆盖知识动画救活、纯代码制片闭环、stop3_final 与审片批注闭环。"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import broll_match as BM
import code_video_spec as CVS
import common as C
import generate_code_broll as GCB
import knowledge_animator as KA
import qa_inspector as QA
import run_pipeline as RP
import step6_packaging as S6
import step9_title_cover as S9


def _write_test_wav_with_silence_gap(path: Path, sr: int = 48000) -> Path:
    """构造 15s 测试配音 WAV：0-5.5s 有人声信号，5.5-9.0s 停顿静音，9.0-15.0s 有人声信号。"""
    dur = 15.0
    n = int(round(dur * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    voice = np.zeros(n, dtype=np.float32)
    m1 = (t >= 0.2) & (t <= 5.5)
    m2 = (t >= 9.0) & (t <= 14.8)
    voice[m1] = 0.28 * np.sin(2.0 * np.pi * 220.0 * t[m1])
    voice[m2] = 0.28 * np.sin(2.0 * np.pi * 260.0 * t[m2])
    pcm = (np.clip(voice, -0.95, 0.95) * 32767.0).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_synthetic_mp4(
    out_mp4: Path,
    *,
    width: int = 192,
    height: int = 320,
    fps: int = 24,
    duration_sec: float = 3.0,
    frame_fn=None,
) -> Path:
    ffmpeg = C.find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 生成合成测试视频")
    n_frames = max(6, int(round(fps * duration_sec)))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "pipe:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    for idx in range(n_frames):
        if frame_fn is not None:
            rgb = frame_fn(idx, n_frames, height, width)
        else:
            rgb = np.full((height, width, 3), 24, dtype=np.uint8)
        proc.stdin.write(rgb.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    err_msg = proc.stderr.read().decode("utf-8", "replace") if proc.stderr is not None else ""
    if proc.stderr is not None:
        proc.stderr.close()
    if rc != 0:
        raise RuntimeError(f"ffmpeg 写测试视频失败: {err_msg}")
    return out_mp4


class WaveBAnimCodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_wave_b_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── B1: knowledge-animation ─────────────────────────────────────────────
    def test_01_cov4k_dict_outputs_and_is_guide_filtered(self) -> None:
        from PIL import Image

        pipe_dir = self.root / "pipe"
        anim_dir = self.root / "anim"
        out_dir = self.root / "out"
        (pipe_dir / "review_pack").mkdir(parents=True, exist_ok=True)
        out_mp4 = pipe_dir / "output_final.mp4"
        _make_synthetic_mp4(out_mp4, duration_sec=2.0)

        land_png = pipe_dir / "09_cover_land_4k.png"
        port_png = pipe_dir / "09_cover_port_4k.png"
        guide_png = pipe_dir / "09_cover_safe_check.png"
        for p in (land_png, port_png, guide_png):
            Image.new("RGB", (120, 90), (20, 30, 50)).save(p)

        cov_4k = {
            "ok": True,
            "outputs": [
                {"path": str(land_png), "ratio": "16:9", "is_guide": False},
                {"path": str(port_png), "ratio": "3:4", "is_guide": False},
                {"path": str(guide_png), "ratio": "16:9", "is_guide": True},
            ],
        }
        lines_cfg = {"lines": [{"id": "l1", "text": "核心拆解第一幕", "hook": True}]}
        audit_res = {
            "passed": True,
            "duration_sec": 8.0,
            "dead_zones": [],
            "flash_frames": [],
            "luminance_fingerprint": {"p99": 180.0, "near_black_frame_ratio": 0.0},
        }
        blind_md = RP._write_anim_blind_review_pack(
            pipe_dir,
            out_mp4,
            anim_title="矩阵直觉",
            anim_idea="用几何视角秒懂线性变换",
            lines_cfg=lines_cfg,
            audit_res=audit_res,
            cov_4k=cov_4k,
        )
        blind_txt = blind_md.read_text(encoding="utf-8")
        self.assertIn("09_cover_land_4k.png", blind_txt)
        self.assertIn("09_cover_port_4k.png", blind_txt)
        self.assertNotIn("09_cover_safe_check.png", blind_txt)

        ws = {"out_dir": out_dir}
        qa = RP._finalize_knowledge_animation_qa(
            pipe_dir,
            out_mp4=out_mp4,
            anim_dir=anim_dir,
            ws=ws,
            track="creator",
            anim_title="矩阵直觉",
            anim_idea="用几何视角秒懂线性变换",
            anim_ratio="16x9",
            init_res={"fonts": {"injected": ["SVSSans"]}},
            audit_res=audit_res,
            audio_mix={"has_audio": True, "integrated_lufs": -14.0, "true_peak_dbtp": -2.0, "sfx_cue_count": 3},
            rp_res={},
            cov_4k=cov_4k,
            copy_pack={"preferred_title": "矩阵直觉"},
            comp_rep={"passed": True},
            lic_rep={"passed": True, "files": []},
            lines_cfg=lines_cfg,
            export_mode="mp4",
        )
        cov_check = next(c for c in qa["checks"] if c["id"] == "anim_dual_4k_covers")
        self.assertIn("2 张主封面", cov_check["measured"])

        RP._sync_anim_out_deliverables(pipe_dir, out_dir, cov_4k)
        self.assertTrue((out_dir / "09_cover_land_4k.png").is_file())
        self.assertTrue((out_dir / "09_cover_port_4k.png").is_file())
        self.assertTrue((out_dir / "09_cover.jpg").is_file())
        self.assertTrue((out_dir / "09_cover_3x4.jpg").is_file())
        self.assertTrue((out_dir / "10_qa_report.md").is_file())
        self.assertTrue((out_dir / "11_delivery_summary.md").is_file())
        self.assertFalse((out_dir / "09_cover_safe_check.png").exists())

    def test_02_anim_audio_first_no_truncation_and_voice_ducking(self) -> None:
        voice_wav = self.root / "voice_15s.wav"
        _write_test_wav_with_silence_gap(voice_wav)
        pipe_dir = self.root / "anim_pipe"
        anim_dir = self.root / "anim_proj"
        pipe_dir.mkdir(parents=True, exist_ok=True)

        lines_in = [
            {"id": "h1", "text": "向量乘法不是机械背公式", "hook": True},
            {"id": "title_card", "text": "线性变换直觉", "card": True, "hold": 1.8},
            {"id": "s1", "text": "网格随着基向量一起发生拉伸和旋转", "scene": True},
            {"id": "s2", "text": "理解这层几何关系后公式一眼就能写对", "scene": True},
        ]
        with mock.patch("step2_transcribe.align_script_to_existing_wav", side_effect=RuntimeError("offline")):
            ae_p, aligned_lines, voice_ready = RP._prepare_anim_audio_events(
                voice_wav,
                anim_dir,
                pipe_dir,
                title="线性变换直觉",
                one_idea="用基向量看穿矩阵乘法",
                lines_override=lines_in,
            )
        self.assertTrue(ae_p.is_file())
        ae_doc = C.read_json(ae_p)
        self.assertGreaterEqual(float(ae_doc["locked_duration_sec"]), 14.8)

        init_res = KA.init_animation_project(
            anim_dir,
            title="线性变换直觉",
            one_idea="用基向量看穿矩阵乘法",
            lines_override=aligned_lines,
            audio_events_path=ae_p,
        )
        self.assertGreaterEqual(float(init_res["total_sec"]), 14.8)

        # 用一段明显更短(8s)的视频验证 mix_animation_audio 绝不截断 15s 配音，且具备动态闪避
        short_silent_mp4 = self.root / "short_8s.mp4"
        _make_synthetic_mp4(short_silent_mp4, duration_sec=8.0)
        mixed_mp4 = self.root / "mixed_out.mp4"
        mix_res = KA.mix_animation_audio(
            video_in=short_silent_mp4,
            video_out=mixed_mp4,
            compiled_timing=init_res["compiled_timing"],
            work_dir=anim_dir / "work",
            voice_wav=voice_ready,
        )
        self.assertTrue(mix_res["has_audio"])
        self.assertTrue(mix_res["ducking_applied"])
        self.assertLess(mix_res["bgm_gain_active_mean"], mix_res["bgm_gain_idle_mean"])
        self.assertGreaterEqual(mix_res["voice_duration_sec"], 14.8)

        info = C.ffprobe_media(mixed_mp4)
        out_dur = float(info["format"]["duration"])
        self.assertGreaterEqual(out_dur, 14.8)

    def test_03_no_fabricated_coffee_prices_planet_or_chopped_copy(self) -> None:
        proj_dir = self.root / "clean_anim"
        init_res = KA.init_animation_project(
            proj_dir,
            title="注意机制核心原理的几何解释",
            one_idea="为什么查询和键的点积能直接筛选出最相关的上下文信息",
            lines_override=[
                {"id": "h1", "text": "很多人学[注意力机制]总卡在公式符号上", "hook": True},
                {"id": "s1", "text": "其实核心就是把相关性算成一个加权权重", "scene": True},
                {"id": "s2", "text": "越契合的词元拿到的权重比例就越大", "scene": True},
            ],
        )
        timing_js = Path(init_res["timing_js"]).read_text(encoding="utf-8")
        cover_js = (proj_dir / "stage" / "cover_data.js").read_text(encoding="utf-8")
        lines_js = (proj_dir / "work" / "lines.json").read_text(encoding="utf-8")

        for forbidden in ("常规中杯", "升级大杯", "高毛利", "VISUAL EXPLAINER", "drawMaterialOrb"):
            self.assertNotIn(forbidden, timing_js)
            self.assertNotIn(forbidden, cover_js)
            self.assertNotIn(forbidden, lines_js)

        cover_html = (ROOT / "short-video-studio" / "assets" / "canvas_runtime" / "cover_4k.html").read_text(encoding="utf-8")
        self.assertNotIn("drawMaterialOrb", cover_html)
        self.assertNotIn("ellipse(0, 0, rx, rx * 0.28", cover_html)
        self.assertIn("visual_theme", cover_html)

    def test_04_audit_animation_video_enforces_near_black_and_spikes(self) -> None:
        # 1) 近黑视频必判 passed=False
        black_mp4 = self.root / "near_black.mp4"
        _make_synthetic_mp4(
            black_mp4,
            duration_sec=2.5,
            frame_fn=lambda i, n, h, w: np.full((h, w, 3), 4, dtype=np.uint8),
        )
        aud_black = KA.audit_animation_video(black_mp4, dark_style=False)
        self.assertGreater(aud_black["luminance_fingerprint"]["near_black_frame_ratio"], 0.25)
        self.assertFalse(aud_black["passed"])

        # 2) 平滑移动视频中间突发 1 帧亮白跳变（亮度 225 < 249，专门检验 single_frame_spikes 进入 passed）
        def _spike_frame(i: int, n: int, h: int, w: int) -> np.ndarray:
            arr = np.full((h, w, 3), 22, dtype=np.uint8)
            x0 = int((i * 7) % max(10, w - 30))
            arr[40:140, x0:x0 + 24] = 220
            if i == n // 2:
                arr[:, :] = 225
            return arr

        spike_mp4 = self.root / "spike.mp4"
        _make_synthetic_mp4(spike_mp4, duration_sec=2.5, frame_fn=_spike_frame)
        aud_spike = KA.audit_animation_video(spike_mp4, dead_sec=2.5, dark_style=True)
        self.assertGreater(len(aud_spike["single_frame_spikes"]), 0)
        self.assertFalse(aud_spike["passed"])

    # ── B2: code-video & broll_match & packaging & cover ────────────────────
    def test_05_broll_match_genuine_code_semantics_and_no_cheat(self) -> None:
        # 1) 有明确中文语义描述的程序画面，能合法命中非餐饮科普台词
        good_clip = {
            "clip_id": "code_scene_01",
            "role": "b_roll",
            "source_is_code_scene": True,
            "description": "Python 异步协程事件循环调度流程图与任务队列对比",
            "scene_tags_zh": ["异步协程", "事件循环", "任务调度"],
            "sharpness_score": 85.0,
            "stability_score": 1.0,
        }
        hit_res = BM.score_clip(
            "理解 Python 异步协程首先要看懂事件循环如何调度任务队列",
            good_clip,
            keywords=["异步协程", "事件循环"],
        )
        self.assertIn(hit_res["tier"], (BM.TIER_HIT, BM.TIER_WEAK))
        self.assertGreater(hit_res["score"], 0.4)

        # 2) 缺描述的程序画面仍必须判 TIER_NONE（禁止放水）
        empty_clip = {
            "clip_id": "code_scene_02",
            "role": "b_roll",
            "source_is_code_scene": True,
            "filename": "code_scene_02.mp4",
        }
        empty_res = BM.score_clip("事件循环是如何调度的", empty_clip, keywords=["事件循环"])
        self.assertEqual(empty_res["tier"], BM.TIER_NONE)
        self.assertEqual(empty_res["score"], 0.0)

        # 3) 描述完全无关的程序画面仍判 TIER_NONE
        unrelated_res = BM.score_clip(
            "周末去海边看日落和吹海风非常惬意",
            good_clip,
            keywords=["海边", "日落"],
        )
        self.assertEqual(unrelated_res["tier"], BM.TIER_NONE)

    def test_06_code_video_clean_copy_dark_style05_and_semantic_gate(self) -> None:
        # style_05 在 prefer_dark=True 时不得变成亮白/米白板
        pal_dark = GCB.resolve_style_palette("style_05", track="creator", prefer_dark=True)
        self.assertFalse(pal_dark["is_light"])
        r, g, b, _ = GCB.hex_to_rgba(pal_dark["bg_hex"], (24, 24, 28, 255))
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        self.assertLess(luma, 60.0)

        # 渲染纯代码场景：验证无 [68,32]/常规误区/白昼现切备料/夜间炭火出炉/visual_state，并真正过 step4 语义门禁
        pipe_dir = self.root / "code_pipe"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        sents = [
            {"id": "s1", "text": "为什么异步协程比多线程更省内存", "start_sec": 0.0, "end_sec": 3.0, "keywords": ["异步协程", "内存"]},
            {"id": "s2", "text": "单线程事件循环靠挂起恢复切换任务", "start_sec": 3.2, "end_sec": 6.4, "keywords": ["事件循环", "任务"]},
            {"id": "s3", "text": "对比传统阻塞等待，吞吐量差距非常直观", "start_sec": 6.6, "end_sec": 9.8, "keywords": ["阻塞", "吞吐量"]},
            {"id": "s4", "text": "分清边界后再决定何时切换计算进程", "start_sec": 10.0, "end_sec": 13.0, "keywords": ["边界", "进程"]},
        ]
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 13.2,
            "locked_duration_frames": int(round(13.2 * 30)),
            "total_duration_sec": 13.2,
            "sentences": sents,
            "events": [
                {"id": f"ev_{i+1}", "type": "sentence_start", "time_sec": s["start_sec"], "frame": int(round(s["start_sec"] * 30)), "sentence_id": s["id"]}
                for i, s in enumerate(sents)
            ],
        })
        CVS.init_code_spec(
            title="异步协程为什么省内存",
            one_idea="事件循环用协作切换取代线程栈开销",
            out_dir=pipe_dir,
            duration_sec=13.2,
            style_id="style_05",
            track="creator",
            exact_copy=["异步协程为什么省内存", "事件循环靠挂起恢复切换"],
        )

        captured_cfgs = []

        def _rich_frame(idx: int, n_frames: int, h: int, w: int) -> np.ndarray:
            arr = np.full((h, w, 3), 18, dtype=np.uint8)
            x0 = 80 + ((idx * 11) % max(40, w - 360))
            arr[240:640, x0:x0 + 260] = (92, 225, 230)
            arr[720:900, 140:w - 140] = (245, 158, 11)
            return arr

        def _fake_batch(tasks, style_id=None, track="store", backend="auto", fps=30, prefer_dark=False):
            outs = []
            for sc, out_p in tasks:
                captured_cfgs.append((sc, prefer_dark))
                _make_synthetic_mp4(
                    out_p,
                    width=720,
                    height=1280,
                    duration_sec=float(sc.get("duration_sec", 3.6)),
                    frame_fn=_rich_frame,
                )
                outs.append(out_p)
            return outs

        with mock.patch("run_pipeline.render_spec_scenes_batch", side_effect=_fake_batch):
            scenes_dir = RP._render_code_scenes_from_spec(
                pipe_dir,
                track="creator",
                active_style_id="style_05",
                code_backend="pillow",
            )

        self.assertGreaterEqual(len(captured_cfgs), 4)
        blob = json.dumps([c[0] for c in captured_cfgs], ensure_ascii=False)
        for bad in ("常规误区", "白昼现切备料", "夜间炭火出炉", "程序确定性渲染", "高清数据拆解", "visual_state"):
            self.assertNotIn(bad, blob)
        self.assertNotIn('"value": 68', blob)
        self.assertNotIn('"value": 32', blob)
        self.assertTrue(all(dark_flag for _, dark_flag in captured_cfgs))

        vis_idx = C.read_json(pipe_dir / "00_visual_index.json")
        self.assertGreaterEqual(len(vis_idx.get("clips", [])), 4)
        inv = C.read_json(pipe_dir / "00_inventory.json")
        self.assertTrue(all(c.get("source_is_code_scene") for c in inv.get("clips", [])))

        # 用真实的 step1 + step4 (enforce_broll_gate=True) 检验真正通过门禁而非作弊绕过
        import step1_normalize as S1
        import step4_build_edl as S4

        S1.run_step1([scenes_dir], pipe_dir)
        edl = S4.run_step4(
            pipe_dir,
            track="creator",
            prefer_broll_only=True,
            style_id="style_05",
            enforce_broll_gate=True,
        )
        gate = edl["broll_semantic"]["gate"]
        self.assertTrue(gate["raw_pass"], f"预期 code-video 通过 B-roll 语义门禁: {gate}")
        self.assertGreaterEqual(edl["broll_semantic"]["hit"], 4)

    def test_07_code_html_sentence_boundary_alignment(self) -> None:
        pipe_dir = self.root / "html_pipe"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        html_file = self.root / "demo.html"
        html_file.write_text("<html><body><h1>Demo</h1></body></html>", encoding="utf-8")

        sents = [
            {"id": "s1", "text": "第一句短句导入", "start_sec": 0.0, "end_sec": 1.8, "keywords": ["短句导入"]},
            {"id": "s2", "text": "第二句把底层原理展开并解释清楚为什么有效", "start_sec": 2.0, "end_sec": 7.5, "keywords": ["底层原理"]},
            {"id": "s3", "text": "第三句给出可落地的判断准则", "start_sec": 7.7, "end_sec": 11.0, "keywords": ["判断准则"]},
        ]
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 11.2,
            "total_duration_sec": 11.2,
            "sentences": sents,
            "events": [],
        })
        CVS.init_code_spec(
            title="原理拆解",
            one_idea="用真实句界切分动画时间",
            out_dir=pipe_dir,
            duration_sec=11.2,
            style_id="style_11",
            track="creator",
        )

        def _fake_sub_run(cmd, *args, **kwargs):
            if "--out" in cmd:
                out_p = Path(cmd[cmd.index("--out") + 1])
                _make_synthetic_mp4(out_p, duration_sec=12.2)
            elif cmd and str(cmd[-1]).endswith(".mp4"):
                _make_synthetic_mp4(Path(cmd[-1]), duration_sec=3.0)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("run_pipeline.detect_browser_renderer", return_value={"available": True, "node_bin": "node"}):
            with mock.patch("subprocess.run", side_effect=_fake_sub_run):
                RP._render_code_scenes_from_spec(
                    pipe_dir,
                    track="creator",
                    active_style_id="style_11",
                    code_html_p=html_file,
                )

        meta = C.read_json(pipe_dir / "01_code_scenes" / "scene_meta.json")
        self.assertEqual(len(meta), 3)
        self.assertAlmostEqual(meta["code_scene_01.mp4"]["aligned_end_sec"], 1.8, places=2)
        self.assertAlmostEqual(meta["code_scene_02.mp4"]["aligned_start_sec"], 2.0, places=2)
        self.assertAlmostEqual(meta["code_scene_02.mp4"]["aligned_end_sec"], 7.5, places=2)
        self.assertTrue(meta["code_scene_02.mp4"]["description"])

    def test_08_step6_code_body_isolation_and_step9_cover_no_chop(self) -> None:
        pipe_dir = self.root / "pkg_pipe"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_dir / "00_code_spec.json", {
            "title": "为什么双指针能把复杂度降到线性",
            "one_idea": "用单调边界免掉重复枚举",
        })
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "locked_duration_sec": 8.0,
            "sentences": [
                {"id": "s1", "text": "双指针真正省掉的是无效状态枚举", "start_sec": 0.2, "end_sec": 3.8, "keywords": ["双指针", "状态枚举"]},
                {"id": "s2", "text": "只要边界单调移动复杂度就降到线性", "start_sec": 4.0, "end_sec": 7.6, "keywords": ["单调移动", "线性复杂度"]},
            ],
            "events": [],
        })
        C.write_json(pipe_dir / "01_manifest.json", {
            "items": [
                {"clip_id": "clip_01", "filename": "shot_01.mp4", "source_path": "/assets/shot_01.mp4"},
                {"clip_id": "clip_02", "filename": "shot_02.mp4", "source_path": "/assets/shot_02.mp4"},
            ]
        })
        C.write_json(pipe_dir / "04_edl.json", {
            "step": "04_edl",
            "fps": 30,
            "total_frames": 240,
            "style_id": "style_11",
            "clips": [
                {
                    "clip_id": "cs_01",
                    "track_role": "b_roll",
                    "source_is_code_scene": True,
                    "media_path": str(pipe_dir / "01_code_scenes" / "code_scene_01.mp4"),
                    "timeline_in_frame": 0,
                    "timeline_out_frame": 240,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 8.0,
                }
            ],
        })
        pkg = S6.run_step6(pipe_dir, style_id="style_11")
        # 深色代码正文全程禁止任何花字/尾卡压屏
        self.assertEqual(pkg["visual_elements"], [])
        if pkg.get("kinetic_stage"):
            fg_items = [
                it for it in pkg["kinetic_stage"].get("items", [])
                if it.get("kind") not in ("caption", "base_caption", "subtitle")
            ]
            self.assertEqual(fg_items, [])

        # step9 封面标题语义拆分，不得出现“实地真算账”跨轨串味或把虚词截成半截
        step9_res = S9.run_step9(pipe_dir, track="creator", style_id="style_11", code_cover_4k=False)
        cov_md = (pipe_dir / "09_title_cover.md").read_text(encoding="utf-8")
        self.assertNotIn("实地真算账", cov_md)
        self.assertIn("封面主大字", cov_md)
        hero_line = [ln for ln in cov_md.splitlines() if "封面主大字" in ln][0]
        self.assertNotIn("`为什么双指针能把", hero_line)
        self.assertIn("双指针", hero_line)
        self.assertTrue((pipe_dir / "09_cover.jpg").is_file())
        self.assertTrue((pipe_dir / "09_cover_3x4.jpg").is_file())

    # ── B2 + B3: evidence before QA + redraw + stop3_final + annotations ────
    def test_09_pre_qa_evidence_redraw_and_stop3_final_before_inspect(self) -> None:
        pipe_dir = self.root / "verify_order"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_dir / "00_code_spec.json", {
            "title": "前置取证测试",
            "one_idea": "核验证据和stop3_final必须在inspect_video之前写入",
            "exact_copy": ["核心命题"],
        })
        C.write_json(pipe_dir / "01_manifest.json", {
            "items": [
                {"clip_id": "clip_01", "filename": "shot_01.mp4", "source_path": "/assets/shot_01.mp4"},
                {"clip_id": "clip_02", "filename": "shot_02.mp4", "source_path": "/assets/shot_02.mp4"},
            ]
        })
        C.write_json(pipe_dir / "04_edl.json", {"fps": 30, "clips": []})
        out_mp4 = pipe_dir / "output_final.mp4"
        _make_synthetic_mp4(out_mp4, duration_sec=2.0)

        observed_at_inspect = {}
        redraw_calls = []

        def _fake_verify(p_dir, spec, v_path):
            passed = len(redraw_calls) >= 1
            ev = {
                "video_path": str(v_path),
                "duration_sec": 2.0,
                "frames_requested": 2,
                "frames_sampled": 2,
                "sampling_complete": True,
                "ocr_frames": 2,
                "frame_evidences": [
                    {"id": "open_hook", "timestamp_sec": 0.3, "hero_height_px": 900, "hero_height_ratio": 0.48 if passed else 0.12, "peak_contrast": 12.0, "ocr_available": True, "ocr_texts": ["核心命题"]},
                ],
                "hero_ratio_passed": passed,
                "sample_checks_passed": passed,
                "checks": [{"name": "hero_ratio_passed", "passed": passed, "detail": "test"}],
                "failed_checks": [] if passed else ["hero_ratio_passed"],
                "exact_copy_total": 1,
                "exact_copy_matched": 1 if passed else 0,
                "facts_total": 0,
                "action_strips_meta": "test",
            }
            C.write_json(p_dir / "10_code_verify_evidence.json", ev)
            return ev

        def _fake_inspect(p_dir, **kwargs):
            ev_p = p_dir / "10_code_verify_evidence.json"
            stops_p = p_dir / "approval_lock.json"
            observed_at_inspect["ev_exists"] = ev_p.is_file()
            observed_at_inspect["ev_passed"] = C.read_json(ev_p).get("sample_checks_passed") if ev_p.is_file() else None
            stops = C.read_json(stops_p).get("interruptions", []) if stops_p.is_file() else []
            observed_at_inspect["stop3_recorded"] = any(s.get("type") == "stop3_final" for s in stops)
            rep = {"all_passed": True, "approval_status": "MACHINE_PASS_PENDING_HUMAN", "blocking_checks": [], "pass_count": 22, "total_checks": 22}
            C.write_json(p_dir / "10_qa_report.json", rep)
            return rep

        with mock.patch("run_pipeline.render_mp4", return_value=out_mp4):
            with mock.patch("run_pipeline.generate_action_strips"):
                with mock.patch("run_pipeline.verify_code_video_evidence", side_effect=_fake_verify):
                    with mock.patch("run_pipeline.inspect_video", side_effect=_fake_inspect):
                        with mock.patch("run_pipeline.export_selection", return_value=([], [])):
                            with mock.patch("run_pipeline.write_decisions_made", return_value=pipe_dir / "11_decisions_made.md"):
                                with mock.patch("run_pipeline.write_delivery_summary", return_value=pipe_dir / "11_delivery_summary.md"):
                                    RP._render_and_verify_only(
                                        pipeline_dir=pipe_dir,
                                        track="creator",
                                        benchmark=None,
                                        simulate_jy_fail=False,
                                        simulate_hf_fail=False,
                                        dialect="mandarin",
                                        store_anchor=None,
                                        require_lock=False,
                                        strict_asr=False,
                                        hook_variants=1,
                                        ws={"out_dir": self.root / "out"},
                                        export_mode="mp4",
                                        non_interactive=True,
                                        code_redraw_cb=lambda ev: redraw_calls.append(ev),
                                    )

        self.assertEqual(len(redraw_calls), 1)
        self.assertTrue(observed_at_inspect["ev_exists"])
        self.assertTrue(observed_at_inspect["ev_passed"])
        self.assertTrue(observed_at_inspect["stop3_recorded"])
        self.assertTrue((pipe_dir / "VERIFY.md").is_file())

    def test_10_review_player_m_pause_and_annotations_consumption(self) -> None:
        pipe_dir = self.root / "ann_pipe"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_dir / "03_audio_events.json", {
            "sentences": [
                {"id": "s1", "text": "第一句说明", "start_sec": 0.0, "end_sec": 3.0},
                {"id": "s2", "text": "第二句实拍展示", "start_sec": 3.1, "end_sec": 6.5},
            ],
        })
        C.write_json(pipe_dir / "01_manifest.json", {
            "items": [
                {"clip_id": "clip_01", "filename": "shot_01.mp4", "source_path": "/assets/shot_01.mp4"},
                {"clip_id": "clip_02", "filename": "shot_02.mp4", "source_path": "/assets/shot_02.mp4"},
            ]
        })
        C.write_json(pipe_dir / "04_edl.json", {
            "fps": 30,
            "clips": [
                {
                    "clip_id": "clip_01",
                    "source_path": "/assets/shot_01.mp4",
                    "media_path": "/assets/shot_01.mp4",
                    "source_in_sec": 0.0,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 3.0,
                },
                {
                    "clip_id": "clip_02",
                    "source_path": "/assets/shot_02.mp4",
                    "media_path": "/assets/shot_02.mp4",
                    "source_in_sec": 1.0,
                    "timeline_in_sec": 3.0,
                    "timeline_out_sec": 6.5,
                },
            ],
        })

        html_p = RP.write_review_player_html(pipe_dir)
        html_txt = html_p.read_text(encoding="utf-8")
        self.assertIn("v.pause()", html_txt)
        self.assertIn("e.key === 'Enter'", html_txt)
        self.assertIn("annotations: marks", html_txt)

        ann_file = pipe_dir / "annotations.json"
        C.write_json(ann_file, {
            "version": 1,
            "fps": 30,
            "annotations": [
                {"time_sec": 4.2, "action": "reshoot_window", "note": "这一段画面虚焦重换镜头"},
                {"time_sec": 1.1, "action": "subtitle_fix", "note": "字幕稍微往下移一点"},
            ],
        })
        loaded = RP.load_review_annotations(ann_file)
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0]["time_sec"], 1.1)

        receipt = RP.apply_review_annotations(pipe_dir, loaded, allow_edl_exclude=True)
        self.assertEqual(receipt["total_annotations"], 2)
        self.assertEqual(receipt["excluded_windows"], 1)
        self.assertEqual(receipt["revision_task_count"], 1)
        self.assertTrue((pipe_dir / "10_annotation_apply_receipt.json").is_file())
        self.assertTrue((pipe_dir / "03d_annotation_revisions.json").is_file())
        mf = C.read_json(pipe_dir / "01_manifest.json")
        shot2 = next(it for it in mf["items"] if it["filename"] == "shot_02.mp4")
        self.assertTrue(shot2.get("excluded_windows"))

    def test_11_prepare_anim_audio_events_tuple_unpacking_and_asr_branch(self) -> None:
        voice_wav = self.root / "voice_tuple.wav"
        _write_test_wav_with_silence_gap(voice_wav)

        # 1) 有 --anim-lines-json 时，align_script_to_existing_wav 返回真实 (segments, mode_tag) 二元组
        pipe_lines = self.root / "pipe_lines"
        anim_lines = self.root / "anim_lines"
        pipe_lines.mkdir(parents=True, exist_ok=True)
        lines_in = [
            {"id": "h1", "text": "价格锚点决定成交率", "hook": True},
            {"id": "s1", "text": "先给高锚点再亮主推方案", "scene": True},
        ]
        real_align_ret = (
            [
                {"id": "seg_001", "text": "价格锚点决定成交率", "start_sec": 0.25, "end_sec": 4.8, "keywords": ["价格锚点"]},
                {"id": "seg_002", "text": "先给高锚点再亮主推方案", "start_sec": 9.1, "end_sec": 14.5, "keywords": ["主推方案"]},
            ],
            "asr_script_forced",
        )
        with mock.patch("step2_transcribe.align_script_to_existing_wav", return_value=real_align_ret):
            ae_p, out_lines, _ = RP._prepare_anim_audio_events(
                voice_wav,
                anim_lines,
                pipe_lines,
                title="为什么客户总嫌贵",
                one_idea="价格锚点决定成交率",
                lines_override=lines_in,
            )
        ae_doc = C.read_json(ae_p)
        self.assertIsInstance(ae_doc["sentences"], list)
        self.assertEqual(len(ae_doc["sentences"]), 2)
        self.assertTrue(all(isinstance(s, dict) for s in ae_doc["sentences"]))
        self.assertAlmostEqual(ae_doc["sentences"][0]["start_sec"], 0.25, places=2)
        self.assertAlmostEqual(ae_doc["sentences"][1]["end_sec"], 14.5, places=2)
        init_res = KA.init_animation_project(
            anim_lines,
            title="为什么客户总嫌贵",
            one_idea="价格锚点决定成交率",
            lines_override=out_lines,
            audio_events_path=ae_p,
        )
        self.assertGreaterEqual(float(init_res["total_sec"]), 14.5)

        # 2) 无词稿（lines_override=None）走真实 ASR 二元组 (segs, backend_tag) 返回，绝不抛 AttributeError 丢弃听写结果
        pipe_asr = self.root / "pipe_asr"
        anim_asr = self.root / "anim_asr"
        pipe_asr.mkdir(parents=True, exist_ok=True)
        real_asr_ret = (
            [
                {"id": "seg_001", "text": "不要直接报出最低底价", "start_sec": 0.3, "end_sec": 5.2, "keywords": ["底价"]},
                {"id": "seg_002", "text": "先建立价值锚点再报价", "start_sec": 9.2, "end_sec": 14.4, "keywords": ["价值锚点"]},
            ],
            "asr_sensevoice",
        )
        with mock.patch("step2_transcribe.asr_transcribe", return_value=real_asr_ret):
            ae_asr_p, asr_lines, _ = RP._prepare_anim_audio_events(
                voice_wav,
                anim_asr,
                pipe_asr,
                title="为什么客户总嫌贵",
                one_idea="价格锚点决定成交率",
                lines_override=None,
            )
        ae_asr_doc = C.read_json(ae_asr_p)
        texts = [s["text"] for s in ae_asr_doc["sentences"]]
        self.assertEqual(texts, ["不要直接报出最低底价", "先建立价值锚点再报价"])
        self.assertNotIn("核心问题拆解", "".join(texts))
        self.assertTrue(any(ln.get("text") == "不要直接报出最低底价" for ln in (asr_lines or [])))
        init_asr = KA.init_animation_project(
            anim_asr,
            title="为什么客户总嫌贵",
            one_idea="价格锚点决定成交率",
            lines_override=asr_lines,
            audio_events_path=ae_asr_p,
        )
        self.assertGreaterEqual(float(init_asr["total_sec"]), 14.4)

        # 3) 真实调用 step2_transcribe.align_script_to_existing_wav（仅底端 ASR 不可用，走真实 VAD 二元组返回）
        pipe_real = self.root / "pipe_real_align"
        anim_real = self.root / "anim_real_align"
        pipe_real.mkdir(parents=True, exist_ok=True)
        with mock.patch("step2_transcribe.asr_transcribe", return_value=(None, "asr_whisper")):
            ae_real_p, real_lines, _ = RP._prepare_anim_audio_events(
                voice_wav,
                anim_real,
                pipe_real,
                title="为什么客户总嫌贵",
                one_idea="价格锚点决定成交率",
                lines_override=lines_in,
            )
        ae_real_doc = C.read_json(ae_real_p)
        self.assertEqual(len(ae_real_doc["sentences"]), 2)
        self.assertTrue(all(isinstance(s, dict) for s in ae_real_doc["sentences"]))
        init_real = KA.init_animation_project(
            anim_real,
            title="为什么客户总嫌贵",
            one_idea="价格锚点决定成交率",
            lines_override=real_lines,
            audio_events_path=ae_real_p,
        )
        self.assertGreaterEqual(float(init_real["total_sec"]), 14.5)

    def test_12_annotations_out_dir_fallback_and_word_boundary_splitting(self) -> None:
        # 1) out/annotations.json 自动探测与优先级
        pipe_dir = self.root / "ann_probe" / "pipeline"
        out_dir = self.root / "ann_probe" / "out"
        pipe_dir.mkdir(parents=True)
        out_dir.mkdir(parents=True)
        self.assertIsNone(RP._resolve_annotations_path(None, pipe_dir, out_dir))

        out_ann = out_dir / "annotations.json"
        C.write_json(out_ann, {"annotations": [{"time_sec": 1.2, "note": "从out目录探测"}]})
        self.assertEqual(RP._resolve_annotations_path(None, pipe_dir, out_dir), out_ann)

        pipe_ann = pipe_dir / "annotations.json"
        C.write_json(pipe_ann, {"annotations": [{"time_sec": 2.4, "note": "pipeline优先"}]})
        self.assertEqual(RP._resolve_annotations_path(None, pipe_dir, out_dir), pipe_ann)

        explicit_ann = self.root / "custom_ann.json"
        self.assertEqual(RP._resolve_annotations_path(str(explicit_ann), pipe_dir, out_dir), explicit_ann)

        # 2) 6-9 字标题走词界平衡切分，不把双音节词拦腰劈断
        l_price = S9._split_balanced_hero_lines("客户嫌贵怎么办", max_chars=9)
        self.assertNotIn("客户嫌", l_price)
        self.assertTrue(all(len(x) <= 9 for x in l_price))
        self.assertEqual("".join(l_price), "客户嫌贵怎么办")

        l_async = S9._split_balanced_hero_lines("异步协程省内存", max_chars=9)
        self.assertNotIn("异步协", l_async)
        self.assertEqual("".join(l_async), "异步协程省内存")

        l_ptr = S9._split_balanced_hero_lines("掌握双指针核心", max_chars=9)
        self.assertNotIn("掌握双", l_ptr)
        self.assertEqual("".join(l_ptr), "掌握双指针核心")

        # 3) _compact_code_title 语义分句/词界裁剪，不出现截断半词
        c1 = RP._compact_code_title("对比传统阻塞等待，吞吐量差距非常直观", limit=10)
        self.assertEqual(c1, "对比传统阻塞等待")
        c2 = RP._compact_code_title("为什么异步协程比多线程更省内存", limit=10)
        self.assertLessEqual(len(c2), 10)
        self.assertFalse(c2.endswith("多线"))

    def test_13_anim_non_near_black_bg_publish_ops_and_adverb_digit_guards(self) -> None:
        # 1) anim_starter.html 与 knowledge_animator 默认暗底亮度 >= 24（绝不触碰 <18 近黑门禁）
        starter_html = (ROOT / "short-video-studio" / "assets" / "canvas_runtime" / "anim_starter.html").read_text(encoding="utf-8")
        self.assertNotIn("#05070d", starter_html)
        self.assertIn("#161E32", starter_html)
        self.assertIn("drawBackdropLayer", starter_html)
        self.assertIn("drawGlassCard", starter_html)
        init_res = KA.init_animation_project(self.root / "pal_check", title="测试标题", one_idea="测试核心命题")
        pal_bg = init_res["compiled_timing"]["palette"]["bg"].lstrip("#")
        r, g, b = int(pal_bg[0:2], 16), int(pal_bg[2:4], 16), int(pal_bg[4:6], 16)
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        self.assertGreaterEqual(luma, 24.0, f"默认舞台底色亮度应 >=24 以免误触发近黑帧门禁，实测 {luma:.1f}")

        # 2) 副词/介词停尾过滤与数字+量词词组保护
        h8 = KA._split_hero_lines("对比传统阻塞等待，吞吐量差距非常直观", max_chars=8)
        self.assertEqual(h8[0], "对比传统阻塞等待")
        self.assertFalse(h8[1].endswith("非常"), f"max_chars=8 不得停在副词'非常': {h8}")
        self.assertEqual(h8[1], "吞吐量差距")
        h9 = KA._split_hero_lines("对比传统阻塞等待，吞吐量差距非常直观", max_chars=9)
        self.assertEqual(h9, ["对比传统阻塞等待", "吞吐量差距非常直观"])

        h_num = S9._split_balanced_hero_lines("3步看懂现金流", max_chars=9)
        self.assertNotIn("3步看", h_num)
        self.assertTrue(h_num[0].startswith("3步"), h_num)
        self.assertEqual("".join(h_num), "3步看懂现金流")

        c_prep = RP._compact_code_title("为什么异步协程比多线程更省内存", limit=10)
        self.assertFalse(c_prep.endswith("比"), f"不得停在介词'比': {c_prep}")
        self.assertEqual(c_prep, "为什么异步协程")

        # 3) knowledge-animation 真实生成 09_publish_ops.md 并同步到 out/09_publish_ops.md（零黑话）
        pipe_dir = self.root / "ka_ops" / "pipeline"
        out_dir = self.root / "ka_ops" / "out"
        pipe_dir.mkdir(parents=True)
        out_dir.mkdir(parents=True)
        attr_code = S9._make_attribution_code(pipe_dir, "3步看懂现金流", "style_11")
        ops_p = S9.write_publish_ops_doc(
            pipe_dir,
            attribution_code=attr_code,
            preferred_title="3步看懂现金流",
            style_id="style_11",
            track="creator",
        )
        self.assertTrue(ops_p.is_file())
        RP._sync_anim_out_deliverables(pipe_dir, out_dir, {"ok": True, "outputs": []})
        out_ops = out_dir / "09_publish_ops.md"
        self.assertTrue(out_ops.is_file())
        ops_txt = out_ops.read_text(encoding="utf-8")
        self.assertIn(attr_code, ops_txt)
        self.assertEqual(C.DELIVERABLE_META_RE.findall(ops_txt), [], ops_txt)

        # 验证 run_pipeline.py knowledge-animation 分支确实调用 write_publish_ops_doc
        rp_src = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("write_publish_ops_doc(", rp_src)

    def test_14_anim_deliverable_plain_cn_gate_and_dangling_adverbs(self) -> None:
        # 1) _compact_code_title / _semantic_phrase_trim 不得停在程度副词'更'/'很'/'最'，纯标点必须兜底
        c_geng = RP._compact_code_title("78%客户让门店更赚钱", limit=10)
        self.assertFalse(c_geng.endswith("更"), f"不得停在程度副词'更': {c_geng}")
        self.assertEqual(c_geng, "78%客户让门店")
        self.assertFalse(S9._semantic_phrase_trim("78%客户让门店更赚钱", max_chars=10).endswith("更"))
        self.assertFalse(KA._semantic_trim("门店比同行客流最旺爆", max_chars=7).endswith("最"))
        self.assertEqual(KA._split_hero_lines("！！！，，，"), ["核心拆解"])
        self.assertEqual(KA._split_hero_lines("……——"), ["核心拆解"])
        self.assertEqual(S9._split_balanced_hero_lines("！！！，，，"), ["核心拆解"])

        # 2) knowledge-animation 交付物纯大白话（零 voice_synced / bgm+sfx / LUFS / dBTP）且接入 scan_deliverable_leaks 门禁
        pipe_dir = self.root / "ka_clean_gate" / "pipeline"
        anim_dir = self.root / "ka_clean_gate" / "anim"
        out_dir = self.root / "ka_clean_gate" / "out"
        (pipe_dir / "review_pack").mkdir(parents=True, exist_ok=True)
        out_mp4 = pipe_dir / "output_final.mp4"
        _make_synthetic_mp4(out_mp4, duration_sec=2.0)

        font_p = ROOT / "short-video-studio" / "assets" / "fonts" / "AlimamaShuHeiTi-Bold.otf"
        C.write_json(pipe_dir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})
        C.write_json(pipe_dir / "asset_license_manifest.json", {
            "passed": True,
            "unregistered_count": 0,
            "assets_count": 1,
            "all_commercial_verified": True,
            "assets": [{
                "path": str(font_p.resolve()),
                "filename": font_p.name,
                "category": "font",
                "source_tier": "verified_commercial_font",
                "commercial_ok": True,
                "sha256": C.sha256_file(font_p),
            }],
        })
        attr_code = S9._make_attribution_code(pipe_dir, "78%客户让门店更赚钱", "style_11")
        copy_pack = S9.build_publish_copy_pack(
            pipe_dir,
            title_seed="78%客户让门店更赚钱",
            hook_text="先看清最关键的一步",
            sentences=[{"id": "s1", "text": "客户看懂价值自然下单"}],
            keywords=["门店", "成交"],
            track="creator",
            has_4k_covers=True,
            attribution_code=attr_code,
        )
        S9.write_publish_ops_doc(
            pipe_dir,
            attribution_code=attr_code,
            preferred_title=copy_pack["preferred_title"],
            style_id="style_11",
            track="creator",
        )

        common_kw = dict(
            out_mp4=out_mp4,
            anim_dir=anim_dir,
            ws={"account_slug": "creator_demo", "project_id": "ka_gate", "project_dir": str(pipe_dir.parent), "out_dir": out_dir, "raw_dir": ""},
            track="creator",
            anim_title="78%客户让门店更赚钱",
            anim_idea="用真实对比看清门店转化密码",
            anim_ratio="16x9",
            init_res={"fonts": {"injected": [{"family": "SVSSans", "file": str(font_p)}]}},
            audit_res={"passed": True, "duration_sec": 2.0, "dead_zones": [], "flash_frames": [], "luminance_fingerprint": {"p99": 180.0, "near_black_frame_ratio": 0.0}},
            rp_res={"contact_png": "review_pack/01_contact_2s.png"},
            cov_4k={"ok": True, "outputs": []},
            copy_pack=copy_pack,
            comp_rep={"passed": True, "must_sentence_count": 0, "warn_hit_count": 0},
            lic_rep={"passed": True},
            lines_cfg={"lines": [{"id": "l1", "text": "客户看懂价值自然下单", "hook": True}]},
            export_mode="mp4",
        )
        qa_voice = RP._finalize_knowledge_animation_qa(
            pipe_dir,
            audio_mix={"has_audio": True, "integrated_lufs": -14.0, "true_peak_dbtp": -1.5, "sfx_cue_count": 4, "voice_mode": "voice_synced"},
            **common_kw,
        )
        qa_md = (pipe_dir / "10_qa_report.md").read_text(encoding="utf-8")
        for jargon in ("voice_synced", "bgm+sfx", "bgm_and_motion_sfx", "LUFS", "dBTP"):
            self.assertNotIn(jargon, qa_md, f"10_qa_report.md 不得出现黑话 {jargon}")
        self.assertIn("人声配音与背景音乐已同步调匀（含动效提示音 4 处）", qa_md)
        self.assertEqual(QA.scan_deliverable_leaks(pipe_dir, include_qa_report_md=True), [])
        plain_chk = next(c for c in qa_voice["checks"] if c["id"] == "plain_cn_deliverables")
        self.assertEqual(plain_chk["status"], "PASS")

        # 3) 当交付物混入黑话时，plain_cn_deliverables 必须拦截判 FAIL
        (pipe_dir / "09_publish_ops.md").write_text("测试混入 LUFS 与 A-roll 黑话\n", encoding="utf-8")
        qa_leaked = RP._finalize_knowledge_animation_qa(
            pipe_dir,
            audio_mix={"has_audio": True, "integrated_lufs": -14.0, "true_peak_dbtp": -1.5, "sfx_cue_count": 2, "voice_mode": "bgm+sfx"},
            **common_kw,
        )
        plain_fail = next(c for c in qa_leaked["checks"] if c["id"] == "plain_cn_deliverables")
        self.assertEqual(plain_fail["status"], "FAIL")
        self.assertFalse(qa_leaked["all_passed"])

    def test_15_anim_hook_allocation_backdrop_and_zhen_punct_guards(self) -> None:
        # 1) hook 分配：4 句短片第 2 句若超过 5.0s 则只有第 1 句标 hook；>=5 句且第 2 句 <=5.0s 可标两句
        wav_p = _write_test_wav_with_silence_gap(self.root / "voice_15s.wav")
        anim_dir = self.root / "hook_4" / "anim"
        pipe_dir = self.root / "hook_4" / "pipeline"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        sents_4 = [
            {"id": "s1", "text": "第一句核心开场", "start_sec": 0.2, "end_sec": 4.2, "keywords": ["核心"]},
            {"id": "s2", "text": "第二句跨过五秒线", "start_sec": 4.4, "end_sec": 8.4, "keywords": ["五秒"]},
            {"id": "s3", "text": "第三句讲底层机制", "start_sec": 8.6, "end_sec": 12.0, "keywords": ["机制"]},
            {"id": "s4", "text": "第四句给出落地结论", "start_sec": 12.2, "end_sec": 14.8, "keywords": ["结论"]},
        ]
        with mock.patch("step2_transcribe.asr_transcribe", return_value={"segments": sents_4}):
            _, lines_4, _ = RP._prepare_anim_audio_events(
                wav_p, anim_dir, pipe_dir, title="开场验证", one_idea="控制前五秒大字占比",
            )
        hooks_4 = [x for x in (lines_4 or []) if not x.get("card")]
        self.assertEqual([bool(x["hook"]) for x in hooks_4], [True, False, False, False])
        self.assertEqual([bool(x["scene"]) for x in hooks_4], [False, True, True, True])

        pipe_dir6 = self.root / "hook_6" / "pipeline"
        pipe_dir6.mkdir(parents=True, exist_ok=True)
        sents_6 = [
            {"id": f"s{i+1}", "text": f"第{i+1}句内容", "start_sec": i * 2.1, "end_sec": i * 2.1 + 1.9, "keywords": ["内容"]}
            for i in range(6)
        ]
        with mock.patch("step2_transcribe.asr_transcribe", return_value={"segments": sents_6}):
            _, lines_6, _ = RP._prepare_anim_audio_events(
                wav_p, self.root / "hook_6" / "anim", pipe_dir6, title="多句验证", one_idea="前两句在五秒内",
            )
        hooks_6 = [x for x in (lines_6 or []) if not x.get("card")]
        self.assertEqual([bool(x["hook"]) for x in hooks_6], [True, True, False, False, False, False])

        # 2) anim_starter.html 与 visual_kit.js 亮度/Hook 字号护栏（保留 #161E32 且不回退 #05070d）
        starter_html = (ROOT / "short-video-studio" / "assets" / "canvas_runtime" / "anim_starter.html").read_text(encoding="utf-8")
        self.assertNotIn("#05070d", starter_html)
        self.assertIn("#161E32", starter_html)
        self.assertIn("bloom: 0.35", starter_html)
        self.assertIn("#0F1523", starter_html)
        vkit_js = (ROOT / "short-video-studio" / "assets" / "canvas_runtime" / "visual_kit.js").read_text(encoding="utf-8")
        self.assertIn("isPortrait ? 58 : 72", vkit_js)
        self.assertIn("isPortrait ? 0.67 : 0.74", vkit_js)

        # 3) '真' 上下文安全剥离 + 【】/ASCII 标点兜底
        self.assertEqual(RP._compact_code_title("这个做法真的太慢", 7), "这个做法")
        self.assertEqual(S9._semantic_phrase_trim("这个做法真的太慢", 7), "这个做法")
        self.assertEqual(S9._semantic_phrase_trim("高清高保真方案", 5), "高清高保真")
        self.assertEqual(KA._semantic_trim("高清高保真方案", 5), "高清高保真")

        for empty_txt in ("【】", "...---", "( )", "《》"):
            self.assertEqual(KA._semantic_trim(empty_txt, 12, fallback="核心拆解"), "核心拆解")
            self.assertEqual(KA._split_hero_lines(empty_txt), ["核心拆解"])
            self.assertEqual(S9._split_balanced_hero_lines(empty_txt), ["核心拆解"])
            self.assertEqual(S9._semantic_phrase_trim(empty_txt, 12), "")

    def test_16_ending_plan_copy_pack_leaks_and_code_html_slice_supply(self) -> None:
        # 1) step9 09_publish_copy_pack.md 翻译 ending_plan，零 none/开篇钩子/人设 泄漏
        pipe_dir = self.root / "copy_ep"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        C.write_json(pipe_dir / "06_packaging.json", {
            "ending_plan": {
                "verdict": "none",
                "reason": "末句是「人设」式收尾，缺少行动指引",
                "framework_map": {"missing": ["开篇钩子", "人设"], "covered": ["共鸣"]},
                "candidates": [{"type": "人设", "text": "关注我每天学一个硬核拆解"}],
            }
        })
        S9.build_publish_copy_pack(
            pipe_dir,
            title_seed="看懂结构化拆解",
            hook_text="先把核心结构看清",
            sentences=[{"id": "s1", "text": "拆清步骤才能真正落地"}],
            keywords=["结构", "拆解"],
            track="creator",
        )
        copy_md = (pipe_dir / "09_publish_copy_pack.md").read_text(encoding="utf-8")
        for forbidden in ("none", "开篇钩子", "人设"):
            self.assertNotIn(forbidden, copy_md)
        self.assertIn("未收住（缺结尾收束与行动指引）", copy_md)
        self.assertIn("开头抓人第一句", copy_md)
        self.assertIn("个人形象", copy_md)

        # missing 为空时不得输出 缺「」
        C.write_json(pipe_dir / "06_packaging.json", {
            "ending_plan": {
                "verdict": "closed",
                "reason": "已明确行动指引",
                "framework_map": {"missing": [], "covered": ["开篇钩子", "共鸣", "人设"]},
                "candidates": [],
            }
        })
        S9.build_publish_copy_pack(
            pipe_dir,
            title_seed="看懂结构化拆解",
            hook_text="先把核心结构看清",
            sentences=[{"id": "s1", "text": "拆清步骤才能真正落地"}],
            keywords=["结构", "拆解"],
            track="creator",
        )
        copy_md_full = (pipe_dir / "09_publish_copy_pack.md").read_text(encoding="utf-8")
        self.assertIn("五格结构：已齐全", copy_md_full)
        self.assertNotIn("缺「」", copy_md_full)
        self.assertEqual(QA.scan_deliverable_leaks(pipe_dir, include_qa_report_md=False), [])

        # 2) common.DELIVERABLE_META_RE 与 qa_inspector.DELIVERABLE_MD_FILES 覆盖 09_publish_ops.md / 10_blind_review_pack.md
        self.assertIn("09_publish_ops.md", QA.DELIVERABLE_MD_FILES)
        self.assertIn("10_blind_review_pack.md", QA.DELIVERABLE_MD_FILES)
        for leak_tok in ("dBTP", "voice_synced", "bgm_and_motion_sfx", "subtitle_narration", "bgm+sfx"):
            self.assertIsNotNone(C.DELIVERABLE_META_RE.search(f"测试 {leak_tok} 词"), leak_tok)

        leak_dir = self.root / "leak_scan"
        leak_dir.mkdir(parents=True, exist_ok=True)
        (leak_dir / "09_publish_ops.md").write_text("响度峰值 -1.0 dBTP，模式 bgm+sfx\n", encoding="utf-8")
        (leak_dir / "10_blind_review_pack.md").write_text("混音模式 voice_synced\n", encoding="utf-8")
        leaks = QA.scan_deliverable_leaks(leak_dir, include_qa_report_md=False)
        self.assertTrue(any(x.startswith("09_publish_ops.md:") for x in leaks), leaks)
        self.assertTrue(any(x.startswith("10_blind_review_pack.md:") for x in leaks), leaks)

        qa_src = (SCRIPTS / "qa_inspector.py").read_text(encoding="utf-8")
        pos_write = qa_src.index("_write_blind_review_pack(pipeline_dir, video_path, report, edl, subs, audio_events)")
        pos_scan = qa_src.index("qa_md_leaks = scan_deliverable_leaks(")
        self.assertLess(pos_write, pos_scan)

        # 3) --code-html 供给侧切片规划：seg_len 覆盖风格最长镜且 master_dur 足够大以保证 t_clip 不左移
        sents_short = [
            {"id": "s1", "text": "第一句", "start_sec": 0.0, "end_sec": 2.88},
            {"id": "s2", "text": "第二句", "start_sec": 3.0, "end_sec": 6.2},
            {"id": "s3", "text": "第三句", "start_sec": 6.4, "end_sec": 9.8},
            {"id": "s4", "text": "第四句", "start_sec": 10.0, "end_sec": 13.0},
        ]
        m_dur, slices = RP._plan_code_html_slices("style_01", 13.5, sents_short, has_excluded_shots=False)
        self.assertTrue(all(sl["seg_len"] >= 6.0 for sl in slices), slices)
        self.assertTrue(all(sl["t_clip"] == sl["g_start"] for sl in slices), slices)
        self.assertGreaterEqual(m_dur, max(sl["t_clip"] + sl["seg_len"] for sl in slices))

        m_dur_ex, slices_ex = RP._plan_code_html_slices("style_01", 13.5, sents_short, has_excluded_shots=True)
        self.assertGreater(slices_ex[0]["seg_len"], slices[0]["seg_len"])
        self.assertGreater(m_dur_ex, m_dur)

    def test_17_code_video_style01_grounding_and_ka_clean_labels_and_hf_stems(self) -> None:
        # 1) code-video 在 style_01 含多句 + scene_meta 对齐下，不得触发 BrollSemanticGateError，且开场避开人声爆点
        pipe_dir = self.root / "cv_style01_grounded"
        pipe_dir.mkdir(parents=True, exist_ok=True)
        sents = [
            {"id": "s1", "text": "为什么异步协程比多线程更省内存", "start_sec": 0.0, "end_sec": 3.5, "keywords": ["异步协程", "内存"]},
            {"id": "s2", "text": "单线程事件循环靠挂起恢复切换任务", "start_sec": 3.7, "end_sec": 6.9, "keywords": ["事件循环", "任务"]},
            {"id": "s3", "text": "对比传统阻塞等待吞吐量差距非常直观", "start_sec": 7.1, "end_sec": 10.2, "keywords": ["阻塞", "吞吐量"]},
            {"id": "s4", "text": "分清边界后再决定何时切换计算进程", "start_sec": 10.4, "end_sec": 13.6, "keywords": ["边界", "进程"]},
        ]
        C.write_json(pipe_dir / "03_audio_events.json", {
            "step": "03_audio_events",
            "fps": 30,
            "locked_duration_sec": 13.8,
            "locked_duration_frames": int(round(13.8 * 30)),
            "total_duration_sec": 13.8,
            "sentences": sents,
            "events": [
                {"id": "ev_s1", "type": "sentence_start", "time_sec": 0.0, "frame": 0, "sentence_id": "s1"},
                {"id": "ev_stress", "type": "stress", "time_sec": 0.85, "frame": 26, "sentence_id": "s1"},
                {"id": "ev_bgm", "type": "bgm_section", "time_sec": 2.40, "frame": 72, "sentence_id": "s1"},
                *[
                    {"id": f"ev_s{i+1}", "type": "sentence_start", "time_sec": s["start_sec"],
                     "frame": int(round(s["start_sec"] * 30)), "sentence_id": s["id"]}
                    for i, s in enumerate(sents[1:], start=1)
                ],
            ],
        })
        CVS.init_code_spec(
            title="异步协程为什么省内存",
            one_idea="事件循环用协作切换取代线程栈开销",
            out_dir=pipe_dir,
            duration_sec=13.8,
            style_id="style_01",
            track="creator",
            exact_copy=["异步协程为什么省内存"],
        )

        def _rich_frame(idx: int, n_frames: int, h: int, w: int) -> np.ndarray:
            arr = np.full((h, w, 3), 18, dtype=np.uint8)
            x0 = 80 + ((idx * 11) % max(40, w - 360))
            arr[240:640, x0:x0 + 260] = (92, 225, 230)
            arr[720:900, 140:w - 140] = (245, 158, 11)
            return arr

        def _fake_batch(tasks, style_id=None, track="store", backend="auto", fps=30, prefer_dark=False):
            outs = []
            for sc, out_p in tasks:
                _make_synthetic_mp4(
                    out_p, width=720, height=1280,
                    duration_sec=float(sc.get("duration_sec", 4.5)), frame_fn=_rich_frame,
                )
                outs.append(out_p)
            return outs

        with mock.patch("run_pipeline.render_spec_scenes_batch", side_effect=_fake_batch):
            scenes_dir = RP._render_code_scenes_from_spec(
                pipe_dir, track="creator", active_style_id="style_01", code_backend="pillow",
            )
        meta = C.read_json(scenes_dir / "scene_meta.json")
        self.assertEqual(len(meta), 4)
        self.assertEqual(meta["code_scene_01.mp4"].get("sentence_ids"), ["s1"])

        import step1_normalize as S1
        import step4_build_edl as S4

        S1.run_step1([scenes_dir], pipe_dir)
        edl = S4.run_step4(pipe_dir, track="creator", prefer_broll_only=True, style_id="style_01", enforce_broll_gate=True)
        self.assertTrue(edl["broll_semantic"]["gate"]["raw_pass"], edl["broll_semantic"])
        self.assertEqual(edl["broll_semantic"]["none"], 0, edl["broll_semantic"])
        # 开场补切优先选 bgm_section (2.40s) 而非 stress (0.85s)
        cut_types = [c.get("cut_event_type") for c in edl["clips"][1:]]
        self.assertNotIn("stress", cut_types[:1], cut_types)

        # 2) knowledge_animator：消除“第二项”占位、等数 (3 vs 3) 误进 bar_compare、以及 split_versus 标题与说明同字
        ka_scenes = KA.build_content_scenes_from_lines(
            {
                "total_sec": 12.0,
                "title": "口播内容表达核心方法",
                "question": "为什么想法比设备更重要",
                "subtitle_en": "",
                "lines": [
                    {"id": "l1", "text": "最贵的不是拍摄，是把想法讲清楚", "start": 0.0, "end": 4.0},
                    {"id": "l2", "text": "两条原则：3秒抓注意力，3步讲清重点", "start": 4.1, "end": 8.2},
                    {"id": "l3", "text": "前3秒留住观众，后10秒完成核心对比", "start": 8.3, "end": 12.0},
                ],
            },
        )
        ka_blob = json.dumps(ka_scenes, ensure_ascii=False)
        self.assertNotIn("第一项", ka_blob)
        self.assertNotIn("第二项", ka_blob)
        vs_sc = ka_scenes[0]
        self.assertEqual(vs_sc["visual_type"], "split_versus")
        self.assertNotEqual(vs_sc["data"]["left"]["title"], vs_sc["data"]["left"]["desc"])
        self.assertNotEqual(vs_sc["data"]["right"]["title"], vs_sc["data"]["right"]["desc"])
        # 等数 (3, 3) 不应误触发 bar_compare
        self.assertNotEqual(ka_scenes[1]["visual_type"], "bar_compare")
        # 异数 (3 vs 10) bar_compare 使用真实提取标签而非占位词
        self.assertEqual(ka_scenes[2]["visual_type"], "bar_compare")

        # 3) knowledge_animator.mix_animation_audio 输出三路分轨，export_hyperframes 从 animation/work 兜底也可出包
        ka_pipe_dir = self.root / "ka_hf_proj" / "pipeline"
        ka_anim_dir = self.root / "ka_hf_proj" / "animation"
        ka_pipe_dir.mkdir(parents=True, exist_ok=True)
        voice_wav = self.root / "ka_voice.wav"
        _write_test_wav_with_silence_gap(voice_wav)
        init_res = KA.init_animation_project(
            ka_anim_dir,
            title="内容表达三步法",
            one_idea="用结构化表达留住观众",
            lines_override=[
                {"id": "h1", "text": "开场先抛痛点再给结论", "hook": True},
                {"id": "s1", "text": "前3秒留住观众后10秒讲清方法", "scene": True},
            ],
        )
        raw_mp4 = ka_anim_dir / "raw.mp4"
        out_mp4 = ka_anim_dir / "out.mp4"
        _make_synthetic_mp4(raw_mp4, duration_sec=6.0)
        mix_res = KA.mix_animation_audio(
            video_in=raw_mp4,
            video_out=out_mp4,
            compiled_timing=init_res["compiled_timing"],
            work_dir=ka_anim_dir / "work",
            voice_wav=voice_wav,
        )
        self.assertTrue(Path(mix_res["voice_master_wav"]).is_file())
        self.assertTrue(Path(mix_res["bgm_ducked_wav"]).is_file())
        self.assertTrue(Path(mix_res["sfx_master_wav"]).is_file())
        C.write_json(ka_pipe_dir / "03_audio_events.json", {
            "locked_duration_sec": float(mix_res["total_duration_sec"]),
            "sentences": [{"id": "s1", "text": "开场先抛痛点再给结论", "start_sec": 0.0, "end_sec": float(mix_res["total_duration_sec"])}],
        })
        C.write_json(ka_pipe_dir / "04_edl.json", {
            "fps": 30,
            "total_duration_sec": float(mix_res["total_duration_sec"]),
            "clips": [{
                "clip_id": "anim_01", "track_role": "code_broll", "media_path": str(out_mp4.resolve()),
                "source_in_sec": 0.0, "source_out_sec": float(mix_res["total_duration_sec"]),
                "timeline_in_sec": 0.0, "timeline_out_sec": float(mix_res["total_duration_sec"]),
            }],
        })
        C.write_json(ka_pipe_dir / "05_subtitles.json", {"entries": []})
        C.write_json(ka_pipe_dir / "06_packaging.json", {"visual_elements": []})
        import export_hyperframes as EHF
        hf_res = EHF.export_hyperframes_draft(ka_pipe_dir)
        self.assertTrue(Path(hf_res["index_html"]).is_file())

        # 4) capture_html_video.mjs 含纯 HTML 确定性兜底垫片且语法校验通过
        cap_js = SCRIPTS / "capture_html_video.mjs"
        cap_txt = cap_js.read_text(encoding="utf-8")
        self.assertIn("__SVS_PLAIN_SHIM", cap_txt)
        node_bin = C.find_bin("node")
        if node_bin:
            chk = subprocess.run([node_bin, "--check", str(cap_js)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_18_code_spec_clean_exact_copy_and_ka_explicit_anim_title_hero(self) -> None:
        # 1) build_code_video_spec / build_clean_exact_copy 产出完整语义短语而非 [:24] 截断残句
        sents = [
            {"id": "s1", "text": "为什么别人拍口播前3秒就能把人留住，你的视频一滑就走", "start_sec": 0.0, "end_sec": 5.5},
            {"id": "s2", "text": "最常见的问题不是设备不够贵，而是开口前两秒还在客套废话", "start_sec": 5.6, "end_sec": 11.2},
            {"id": "s3", "text": "真正有用的做法是第一句直接亮出反差结果，让画面跟着结论走", "start_sec": 11.3, "end_sec": 17.0},
            {"id": "s4", "text": "把这套三步顺序存下来，点个赞去评论区领口播自检清单", "start_sec": 17.1, "end_sec": 22.8},
        ]
        spec = CVS.build_code_video_spec(
            title="为什么别人拍口播前3秒就能把人留住",
            one_idea="用动作和反差留住观众",
            out_dir=self.root / "clean_spec",
            sentences=sents,
            duration_sec=22.8,
            style_id="style_01",
            track="creator",
        )
        ec = spec["exact_copy"]
        self.assertIn("你的视频一滑就走", ec)
        self.assertIn("让画面跟着结论走", ec)
        self.assertIn("把这套三步顺序存下来", ec)
        for bad_chop in ("你的视频一滑", "还在客", "自检清", "让画面跟"):
            self.assertFalse(any(bad_chop in item and len(item) > 12 for item in ec), ec)
        self.assertEqual(len(spec["sections"]), 4)
        self.assertTrue(CVS.validate_code_spec(spec)["passed"])

        # 2) knowledge-animation 显式传入 --anim-title 时锁定封面主标题为其本身而非首句口播短句
        spoken = [
            {"id": "seg_001", "text": "一条口播视频"},
            {"id": "seg_002", "text": "最贵的不是拍摄，是把想法讲清楚"},
        ]
        hero_seed, sub_badge = RP._resolve_ka_cover_copy("口播留存三秒法则", "用动作和反差代替空洞开场白", spoken)
        self.assertEqual(hero_seed, "口播留存三秒法则")
        self.assertNotEqual(hero_seed, "一条口播视频")
        self.assertNotEqual(sub_badge, hero_seed)


if __name__ == "__main__":
    unittest.main()
