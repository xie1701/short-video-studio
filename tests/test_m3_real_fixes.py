#!/usr/bin/env python3
"""
M3 阻塞根因修复回归单测：
1. P0-1: export_jianying_native 单调微秒游标 0 重叠 + independent_verifier 多轨独立与非截断总时长校验
2. P0-2: run_pipeline include_jianying_native 参数兼容（不破坏 v6/non-v6 旧行为，main() 同步进 QA）
3. P1-1: step4 D2a 允许非首镜 f_pa_in < 3*fps（如第 89 帧）替换 B-roll 以跳过后续甩镜
4. P1-2: step8 BGM 上限归一(-8.58dB 压回，-14.07dB 保持 0.0)与 SNR>=6.5 护栏；
        step3 同源无间隙停顿收紧；step4 冻尾跨伪停顿合并+A-roll 出点句界超界自愈；
        step2 半截虚词重起 ng_retake（正反例）
"""

from __future__ import annotations

import ast
import inspect
import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
DEV_TOOLS_DIR = ROOT / "dev_tools"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(DEV_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(DEV_TOOLS_DIR))

from common import write_json  # noqa: E402
from export_jianying_native import export_native_draft  # noqa: E402
from independent_verifier import _verify_jianying  # noqa: E402
import run_pipeline as rp  # noqa: E402
import step2_transcribe as s2  # noqa: E402
import step3_lock_audio as s3  # noqa: E402
import step4_build_edl as s4  # noqa: E402
import step8_mix_audio as s8  # noqa: E402
import v12_e2e_suite as v12  # noqa: E402


def _make_mp4(out_path: Path, dur: float = 4.0) -> None:
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=gray:s=540x960:r=30:d={dur}",
        "-f", "lavfi", "-i", f"sine=f=330:d={dur}:r=48000",
        "-af", "volume=-16dB,aformat=channel_layouts=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(out_path),
    ], check=True)


def _render_synth_video(out_p: Path, dur: float, whip_head_sec: float = 0.0, stripe_offset: int = 0) -> None:
    w, h, fps = 360, 640, 30
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(out_p),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        base = Image.new("RGB", (w, h), (26, 30, 38))
        dr = ImageDraw.Draw(base)
        for y in range(0, h, 36):
            for x in range(0, w, 36):
                if ((x // 36 + y // 36 + stripe_offset) % 2) == 0:
                    dr.rectangle([x, y, x + 35, y + 35], fill=(230, 224, 210))
        for x in range(0, w, 54):
            dr.line([(x, 0), (x + 100, h)], fill=(40, 140, 210), width=5)
        n_frames = int(round(dur * fps))
        for idx_f in range(n_frames):
            t_f = idx_f / float(fps)
            if whip_head_sec > 0.0 and t_f < whip_head_sec:
                shift = (idx_f * 90) % 240
                fr = Image.new("RGB", (w, h), (18 + (idx_f % 2) * 140, 22 + ((idx_f + 1) % 2) * 120, 30))
                fdr = ImageDraw.Draw(fr)
                fdr.rectangle([shift, 80, shift + 110, h - 80], fill=(240, 240, 240) if idx_f % 2 == 0 else (30, 30, 30))
                fr = fr.filter(ImageFilter.GaussianBlur(radius=10))
            else:
                fr = base
            proc.stdin.write(np.asarray(fr, dtype=np.uint8).tobytes())
    finally:
        proc.stdin.close()
    err = (proc.stderr.read() if proc.stderr is not None else b"").decode("utf-8", "replace")
    if proc.stderr is not None:
        proc.stderr.close()
    if proc.wait() != 0:
        raise RuntimeError(err)


def _write_stereo_wav(path: Path, arr: np.ndarray, sr: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(arr * 32767.0, -32767.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class M3RealFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_m3_fix_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    # ── P0-1 ──
    def test_p0_1_export_jianying_native_zero_rounding_overlap_and_verifier_multitrack(self) -> None:
        pdir = self.root / "p_p01" / "pipeline"
        pdir.mkdir(parents=True)
        mp4 = self.root / "clip_src.mp4"
        _make_mp4(mp4, dur=3.5)

        jy_dir = pdir / "jianying_draft"
        (jy_dir / "media").mkdir(parents=True)
        shutil.copy2(mp4, jy_dir / "media" / "clip.mp4")
        (jy_dir / "timeline.fcpxml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<fcpxml version="1.10"><resources>'
            '<format id="r1" frameDuration="1/30s" width="1080" height="1920"/>'
            '<asset id="r2" src="media/clip.mp4" start="0s" duration="567/30s" hasVideo="1" hasAudio="1"/>'
            '</resources><library><event><project><sequence format="r1"><spine>'
            '<asset-clip ref="r2" offset="0s" start="0s" duration="567/30s"/>'
            '</spine></sequence></project></event></library></fcpxml>\n',
            encoding="utf-8",
        )

        # 精确复现 15.0667 + 0.8667 = 15.9334 vs 15.9333 的 100us 舍入陷阱
        write_json(pdir / "04_edl.json", {
            "style_id": "style_01",
            "fps": 30,
            "total_duration_sec": 18.9,
            "clips": [
                {
                    "clip_id": "clip_001", "media_path": str(mp4), "track_role": "a_roll",
                    "source_in_sec": 0.0, "source_out_sec": 3.0,
                    "timeline_in_sec": 0.0, "timeline_out_sec": 15.0667, "duration_sec": 15.0667,
                },
                {
                    "clip_id": "clip_002", "media_path": str(mp4), "track_role": "a_roll",
                    "source_in_sec": 0.0, "source_out_sec": 0.8667,
                    "timeline_in_sec": 15.0667, "timeline_out_sec": 15.9333, "duration_sec": 0.8667,
                },
                {
                    "clip_id": "clip_003", "media_path": str(mp4), "track_role": "a_roll",
                    "source_in_sec": 0.0, "source_out_sec": 2.9667,
                    "timeline_in_sec": 15.9333, "timeline_out_sec": 18.9, "duration_sec": 2.9667,
                },
            ],
        })
        write_json(pdir / "05_subtitles.json", {
            "entries": [{"id": "s1", "text": "单调微秒测试", "start_sec": 0.2, "end_sec": 1.8}],
        })
        write_json(pdir / "06_packaging.json", {"visual_elements": []})

        res = export_native_draft(pdir)
        self.assertEqual(res["status"], "success")
        dc_path = Path(res["draft_content"])
        dc = json.loads(dc_path.read_text(encoding="utf-8"))
        vtrks = [t for t in dc["tracks"] if t.get("type") == "video"]
        self.assertEqual(len(vtrks), 1)
        segs = vtrks[0]["segments"]
        self.assertEqual(len(segs), 3)
        for k in range(len(segs) - 1):
            end_k = segs[k]["target_timerange"]["start"] + segs[k]["target_timerange"]["duration"]
            start_nxt = segs[k + 1]["target_timerange"]["start"]
            self.assertLessEqual(end_k, start_nxt)
            self.assertEqual(segs[k]["source_timerange"]["duration"], segs[k]["target_timerange"]["duration"])
        self.assertEqual(_verify_jianying(pdir)["status"], "PASS")

        # 多视频轨并行不误报重叠
        dc_multi = json.loads(dc_path.read_text(encoding="utf-8"))
        pip_seg = json.loads(json.dumps(segs[0]))
        pip_seg["id"] = "pip_seg_01"
        pip_seg["target_timerange"] = {"start": 1_000_000, "duration": 2_000_000}
        dc_multi["tracks"].append({
            "attribute": 0, "flag": 0, "id": "pip_trk_1", "is_default_name": False,
            "name": "pip", "segments": [pip_seg], "type": "video",
        })
        write_json(dc_path, dc_multi)
        self.assertEqual(_verify_jianying(pdir)["status"], "PASS")

        # 同轨真重叠仅报重叠，不因 break 截断总时长计算而误报「总时长不一致」
        dc_ov = json.loads(json.dumps(dc))
        dc_ov["tracks"][0]["segments"][1]["target_timerange"]["start"] -= 500_000
        write_json(dc_path, dc_ov)
        ver_ov = _verify_jianying(pdir)
        self.assertEqual(ver_ov["status"], "FAIL")
        self.assertTrue(any("视频段重叠" in e for e in ver_ov["errors"]))
        self.assertFalse(any("不一致" in e for e in ver_ov["errors"]))

    # ── P0-2 ──
    def test_p0_2_run_pipeline_include_jianying_native_compat_and_order(self) -> None:
        sig_rv = inspect.signature(rp._render_and_verify_only)
        sig_vd = inspect.signature(rp.run_visual_to_delivery)
        self.assertIn("include_jianying_native", sig_rv.parameters)
        self.assertIs(sig_rv.parameters["include_jianying_native"].default, False)
        self.assertIn("include_jianying_native", sig_vd.parameters)
        self.assertIs(sig_vd.parameters["include_jianying_native"].default, False)

        # 检查 main() 所有调用点均显式传入 include_jianying_native=True
        tree = ast.parse(inspect.getsource(rp.main))
        calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", "") in ("_render_and_verify_only", "run_visual_to_delivery")
        ]
        self.assertEqual(len(calls), 4)
        for call in calls:
            kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg}
            self.assertIn("include_jianying_native", kw_map)
            self.assertIsInstance(kw_map["include_jianying_native"], ast.Constant)
            self.assertIs(kw_map["include_jianying_native"].value, True)

        # 验证 include_jianying_native=True 时先于 inspect_video 导出，False 时保持旧行为
        pdir = self.root / "p_p02"
        pdir.mkdir()
        write_json(pdir / "04_edl.json", {"clips": [], "fps": 30, "style_id": "style_01", "total_duration_sec": 1.0})
        write_json(pdir / "05_subtitles.json", {"entries": []})
        write_json(pdir / "06_packaging.json", {"visual_elements": []})
        call_order = []

        def _fake_export_native(_pdir):
            call_order.append("export_native")
            return {"status": "success", "draft_content": str(_pdir / "dc.json")}

        def _fake_inspect(*_args, **_kwargs):
            call_order.append("inspect_video")
            return {"all_passed": True, "fail_count": 0, "blocking_checks": [], "checks": [], "approval_status": "PASS"}

        with patch.object(rp, "render_mp4", return_value=pdir / "out.mp4"), \
             patch.object(rp, "generate_action_strips"), \
             patch.object(rp, "export_jianying_draft", return_value={"status": "success"}), \
             patch.object(rp, "export_hyperframes_draft", return_value={"status": "success"}), \
             patch.object(rp, "inspect_video", side_effect=_fake_inspect), \
             patch.object(rp, "write_decisions_made", return_value=pdir / "dec.md"), \
             patch.object(rp, "write_review_player_html"), \
             patch.object(rp, "write_delivery_summary", return_value=pdir / "del.md"), \
             patch("export_jianying_native.export_native_draft", side_effect=_fake_export_native):
            res_on = rp._render_and_verify_only(
                pipeline_dir=pdir, track="store", benchmark=None, simulate_jy_fail=False,
                simulate_hf_fail=False, dialect="mandarin", store_anchor=None, require_lock=False,
                strict_asr=False, hook_variants=1, ws=None, style_id="style_01",
                include_jianying_native=True,
            )
            self.assertEqual(call_order, ["export_native", "inspect_video"])
            self.assertIn("jianying_native", res_on)

            call_order.clear()
            res_off = rp._render_and_verify_only(
                pipeline_dir=pdir, track="store", benchmark=None, simulate_jy_fail=False,
                simulate_hf_fail=False, dialect="mandarin", store_anchor=None, require_lock=False,
                strict_asr=False, hook_variants=1, ws=None, style_id="style_01",
                include_jianying_native=False,
            )
            self.assertEqual(call_order, ["inspect_video"])
            self.assertNotIn("jianying_native", res_off)

    # ── P1-1 ──
    def test_p1_1_step4_d2a_allows_frame_89_non_first_clip_to_heal_head_whip(self) -> None:
        pdir = self.root / "p_p11"
        pdir.mkdir()
        a1 = self.root / "a1_clean.mp4"
        a2 = self.root / "a2_whip.mp4"
        b1 = self.root / "b1_tea.mp4"
        _render_synth_video(a1, 18.0, whip_head_sec=0.0, stripe_offset=0)
        _render_synth_video(a2, 6.0, whip_head_sec=0.35, stripe_offset=1)
        _render_synth_video(b1, 8.0, whip_head_sec=0.0, stripe_offset=2)

        write_json(pdir / "01_manifest.json", {
            "items": [
                {"id": "m_a1", "role": "a_roll", "video_grade": "usable", "normalized_mp4": str(a1), "duration_sec": 18.0},
                {"id": "m_a2", "role": "a_roll", "video_grade": "usable", "normalized_mp4": str(a2), "duration_sec": 6.0},
                {
                    "id": "m_b1", "role": "b_roll", "video_grade": "usable", "normalized_mp4": str(b1),
                    "duration_sec": 8.0, "safe_in_sec": 0.4, "safe_out_sec": 7.6,
                    "description": "茶楼大厅全景", "semantic_tags": ["茶楼", "招牌"], "manual_tags": ["茶楼"],
                },
            ],
        })
        sents = [
            {"id": "sent_001", "text": "今日带大家看茶楼", "start_sec": 0.0, "end_sec": 1.0667, "source_media": str(a1), "source_in_sec": 0.0, "source_out_sec": 1.0667, "pause_after_sec": 0.0},
            {"id": "sent_002", "text": "招牌茶楼非常漂亮", "start_sec": 1.0667, "end_sec": 4.9000, "source_media": str(a1), "source_in_sec": 1.0667, "source_out_sec": 4.9000, "pause_after_sec": 0.0},
            {"id": "sent_003", "text": "中间上边", "start_sec": 4.9000, "end_sec": 7.5000, "source_media": str(a2), "source_in_sec": 0.0, "source_out_sec": 2.6000, "pause_after_sec": 0.0},
            {"id": "sent_004", "text": "大家快来看看整体环境", "start_sec": 7.5000, "end_sec": 16.0000, "source_media": str(a1), "source_in_sec": 5.2, "source_out_sec": 13.7, "pause_after_sec": 0.0},
        ]
        evts = [
            {"id": "evt_001", "type": "sentence_start", "time_sec": 0.0, "frame": 0, "sentence_id": "sent_001"},
            {"id": "evt_002", "type": "sentence_start", "time_sec": 1.0667, "frame": 32, "sentence_id": "sent_002"},
            {"id": "evt_003", "type": "keyword_accent", "time_sec": 2.9667, "frame": 89, "sentence_id": "sent_002"},
            {"id": "evt_004", "type": "sentence_start", "time_sec": 4.9000, "frame": 147, "sentence_id": "sent_003"},
            {"id": "evt_005", "type": "bgm_downbeat", "time_sec": 5.3000, "frame": 159, "sentence_id": "sent_003"},
            {"id": "evt_006", "type": "sentence_start", "time_sec": 7.5000, "frame": 225, "sentence_id": "sent_004"},
        ]
        write_json(pdir / "03_audio_events.json", {
            "sentences": sents, "events": evts, "locked_duration_sec": 16.0, "locked_duration_frames": 480, "fps": 30,
        })
        # 锁定 sent_001/002/003 以确保初排时 clip_003 (f=89..147) 保持 a_roll，仅在 D2a 阶段被放行替换
        fake_plan = {
            "cuts": [{"candidate": {"event": e}} for e in (evts[1], evts[2], evts[3], evts[5])],
            "notes": [],
        }
        with patch.object(s4, "select_cuts", return_value=fake_plan):
            edl = s4.run_step4(pdir, track="store", j_cut_frames=0, style_id="style_12")
        clips = edl["clips"]
        c_at_89 = next((c for c in clips if c["timeline_in_frame"] == 89), None)
        self.assertIsNotNone(c_at_89)
        self.assertEqual(c_at_89["track_role"], "b_roll", clips)
        c_a2 = next((c for c in clips if c["media_path"] == str(a2)), None)
        self.assertIsNotNone(c_a2)
        self.assertGreaterEqual(float(c_a2["source_in_sec"]), 0.35, c_a2)

    # ── P1-2: step8 ──
    def test_p1_2_step8_bgm_ceiling_norm_and_snr_guard(self) -> None:
        sr = 48000
        t = np.linspace(0, 2.0, sr * 2, endpoint=False, dtype=np.float32)

        # -8.58 dB 过响 BGM 必须下压至约 -14.5 dB
        amp_hot = float(10.0 ** (-8.58 / 20.0) * math.sqrt(2.0))
        hot_bgm = np.stack([amp_hot * np.sin(2 * math.pi * 220 * t)] * 2, axis=1).astype(np.float32)
        norm_hot, g_hot = s8._normalize_bgm_ref_level(hot_bgm)
        self.assertLess(g_hot, -4.0)
        rms_hot_after = 20.0 * math.log10(float(np.sqrt(np.mean(norm_hot ** 2))))
        self.assertAlmostEqual(rms_hot_after, -14.5, delta=0.5)

        # -14.07 dB 正常 BGM 保持 0.0
        ok_bgm = np.stack([0.28 * np.sin(2 * math.pi * 220 * t)] * 2, axis=1).astype(np.float32)
        _, g_ok = s8._normalize_bgm_ref_level(ok_bgm)
        self.assertEqual(g_ok, 0.0)

        # 端到端混音验证 SNR >= 6.5 dB 护栏
        pdir = self.root / "p_step8"
        pdir.mkdir()
        t3 = np.linspace(0, 3.0, sr * 3, endpoint=False, dtype=np.float32)
        voice = np.stack([0.15 * np.sin(2 * math.pi * 300 * t3)] * 2, axis=1).astype(np.float32)
        bgm = np.stack([0.52 * np.sin(2 * math.pi * 110 * t3)] * 2, axis=1).astype(np.float32)
        voice_wav = pdir / "03_locked_voice.wav"
        bgm_wav = pdir / "03_locked_bgm.wav"
        _write_stereo_wav(voice_wav, voice, sr)
        _write_stereo_wav(bgm_wav, bgm, sr)
        write_json(pdir / "03_audio_events.json", {
            "style_id": "style_11",
            "locked_voice_wav": str(voice_wav),
            "locked_bgm_wav": str(bgm_wav),
            "locked_duration_sec": 3.0,
            "sentences": [],
            "events": [],
        })
        write_json(pdir / "01_manifest.json", {"items": []})
        write_json(pdir / "06_packaging.json", {"style_id": "style_11", "sfx_cues": []})

        metrics = s8.run_step8(pdir, bgm_base_gain_db=-2.0, duck_depth_db=-2.0)
        self.assertLess(metrics["bgm_ref_norm_gain_db"], -4.0)
        self.assertGreaterEqual(metrics["voice_bgm_snr_db"], 6.5)

    # ── P1-2: step3 ──
    def test_p1_2_step3_same_source_tight_gap_clamps_pause(self) -> None:
        pdir = self.root / "p_step3"
        pdir.mkdir()
        sr = 48000
        dur = 5.5
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        voice = np.zeros((len(t), 2), dtype=np.float32)
        for s_t, e_t in ((0.2, 1.5), (1.51, 2.8), (3.4, 4.8)):
            i0, i1 = int(s_t * sr), int(e_t * sr)
            voice[i0:i1] = 0.25 * np.sin(2 * math.pi * 320 * t[i0:i1])[:, None]
        src_wav = self.root / "src_a.wav"
        bgm_wav = self.root / "bgm.wav"
        _write_stereo_wav(src_wav, voice, sr)
        _write_stereo_wav(bgm_wav, np.zeros_like(voice), sr)

        write_json(pdir / "02_transcript.json", {
            "primary_audio": str(src_wav),
            "segments": [
                {
                    "id": "seg_001", "text": "什么是钩子就是三秒留人", "start_sec": 0.20, "end_sec": 1.50,
                    "source_media": "a.mp4", "source_audio": str(src_wav), "is_filler": False, "words": [],
                },
                {
                    "id": "seg_002", "text": "别的都不算", "start_sec": 1.51, "end_sec": 2.80,
                    "source_media": "a.mp4", "source_audio": str(src_wav), "is_filler": False, "words": [],
                },
                {
                    "id": "seg_003", "text": "写稿录音剪辑", "start_sec": 3.40, "end_sec": 4.80,
                    "source_media": "a.mp4", "source_audio": str(src_wav), "is_filler": False, "words": [],
                },
            ],
        })
        ae = s3.run_step3(pdir, track="creator", bgm_path=bgm_wav, pause_sec=0.17)
        sents = ae["sentences"]
        self.assertEqual(sents[0]["pause_reason"], "same_source_tight_gap")
        self.assertLessEqual(sents[0]["pause_after_sec"], 0.03)
        self.assertGreaterEqual(sents[1]["pause_after_sec"], 0.12)

    # ── P1-2: step4 freeze merge + sentence lock heal ──
    def test_p1_2_step4_freeze_merge_and_sentence_lock_heal(self) -> None:
        pdir = self.root / "p_step4_heal"
        pdir.mkdir()
        a_mp4 = self.root / "single_cam.mp4"
        _make_mp4(a_mp4, dur=12.0)
        write_json(pdir / "01_manifest.json", {
            "items": [{
                "id": "m_a", "role": "a_roll", "video_grade": "usable",
                "normalized_mp4": str(a_mp4), "duration_sec": 12.0,
                "stability_score": 0.96, "sharpness_score": 800.0,
            }],
        })
        # 复现：s2->s3 间插了 0.17s 停顿但 src_gap=0.01s（切在 s3 句首时导致 s2 冻尾），s3->s4 留有 0.66s 源余量
        sents = [
            {"id": "sent_001", "text": "开场说第一句", "start_sec": 0.0, "end_sec": 2.0, "source_media": str(a_mp4), "source_in_sec": 0.0, "source_out_sec": 2.0, "pause_after_sec": 0.17},
            {"id": "sent_002", "text": "接着讲第二句", "start_sec": 2.17, "end_sec": 4.20, "source_media": str(a_mp4), "source_in_sec": 2.17, "source_out_sec": 4.20, "pause_after_sec": 0.17},
            {"id": "sent_003", "text": "别的都不算", "start_sec": 4.37, "end_sec": 6.00, "source_media": str(a_mp4), "source_in_sec": 4.21, "source_out_sec": 5.84, "pause_after_sec": 0.17},
            {"id": "sent_004", "text": "最后看结尾", "start_sec": 6.17, "end_sec": 8.50, "source_media": str(a_mp4), "source_in_sec": 6.50, "source_out_sec": 8.83, "pause_after_sec": 0.0},
        ]
        evts = [
            {"id": "evt_001", "type": "sentence_start", "time_sec": 0.0, "frame": 0, "sentence_id": "sent_001"},
            {"id": "evt_002", "type": "sentence_end", "time_sec": 2.0, "frame": 60, "sentence_id": "sent_001"},
            {"id": "evt_003", "type": "sentence_start", "time_sec": 2.17, "frame": 65, "sentence_id": "sent_002"},
            {"id": "evt_004", "type": "sentence_end", "time_sec": 4.20, "frame": 126, "sentence_id": "sent_002"},
            {"id": "evt_005", "type": "pause_start", "time_sec": 4.20, "frame": 126, "sentence_id": "sent_002"},
            {"id": "evt_006", "type": "sentence_start", "time_sec": 4.37, "frame": 131, "sentence_id": "sent_003"},
            {"id": "evt_007", "type": "sentence_end", "time_sec": 6.00, "frame": 180, "sentence_id": "sent_003"},
            {"id": "evt_008", "type": "pause_start", "time_sec": 6.00, "frame": 180, "sentence_id": "sent_003"},
            {"id": "evt_009", "type": "sentence_start", "time_sec": 6.17, "frame": 185, "sentence_id": "sent_004"},
        ]
        write_json(pdir / "03_audio_events.json", {
            "sentences": sents, "events": evts, "locked_duration_sec": 8.5, "locked_duration_frames": 255, "fps": 30,
        })
        fake_plan = {
            "cuts": [{"candidate": {"event": e}} for e in (evts[2], evts[5], evts[8])],
            "notes": [],
        }
        with patch.object(s4, "select_cuts", return_value=fake_plan), \
             patch.object(s4, "ensure_code_broll_pool", return_value=[]):
            edl = s4.run_step4(pdir, track="creator", j_cut_frames=0, style_id="style_08")

        self.assertTrue(all(c["track_role"] == "a_roll" for c in edl["clips"]), edl["clips"])
        for c in edl["clips"]:
            span = float(c["source_out_sec"]) - float(c["source_in_sec"])
            self.assertLessEqual(float(c["duration_sec"]) - span, 1.0 / 30 + 0.015, c)

        # 用 qa_inspector 同款逻辑核验 aroll_sentence_lock 零违规
        for ci, c in enumerate(edl["clips"]):
            if c["track_role"] != "a_roll" or ci == len(edl["clips"]) - 1:
                continue
            ov = [s for s in sents if min(float(c["timeline_out_sec"]), s["end_sec"]) - max(float(c["timeline_in_sec"]), s["start_sec"]) > 0.04]
            last_s = ov[-1]
            pa = float(last_s.get("pause_after_sec", 0.08))
            src_ok = float(c["source_out_sec"]) <= float(last_s["source_out_sec"]) + max(0.06, pa + 0.06)
            lim = max(last_s["end_sec"] + 0.08, last_s["end_sec"] + pa + 0.04 if src_ok else last_s["end_sec"] + 0.08)
            self.assertLessEqual(float(c["timeline_out_sec"]) - lim, 0.04, c)

    # ── P1-2: step2 ──
    def test_p1_2_step2_half_restart_particle_ng_retake_positive_and_negative(self) -> None:
        # 正例：半截卡在虚词 '才'，0.36s 后用共享短语 '完美的版本' 重起完整句
        segs_pos = [
            {"id": "seg_025", "text": "先做出来再改", "start_sec": 61.26, "end_sec": 62.70, "is_filler": False},
            {"id": "seg_026", "text": "别等一个完美的版本才", "start_sec": 63.00, "end_sec": 64.98, "is_filler": False},
            {"id": "seg_027", "text": "完美的版本不会来", "start_sec": 65.34, "end_sec": 66.77, "is_filler": False},
        ]
        res_pos = s2.filter_offcamera_and_retakes(segs_pos)
        self.assertGreaterEqual(res_pos["retake_dropped"], 1)
        self.assertTrue(segs_pos[1]["is_filler"])
        self.assertTrue(str(segs_pos[1].get("drop_reason") or "").startswith("ng_retake"))
        self.assertFalse(segs_pos[2]["is_filler"])

        # 反例 1：间隔 > 2.0s 不误杀
        segs_gap = [
            {"id": "g1", "text": "别等一个完美的版本才", "start_sec": 10.0, "end_sec": 12.0, "is_filler": False},
            {"id": "g2", "text": "完美的版本不会来", "start_sec": 14.5, "end_sec": 16.0, "is_filler": False},
        ]
        s2.filter_offcamera_and_retakes(segs_gap)
        self.assertFalse(segs_gap[0]["is_filler"])
        self.assertFalse(segs_gap[1]["is_filler"])

        # 反例 2：正常排比句（共享>=4字且同以虚词结尾）不误杀
        segs_par = [
            {"id": "p1", "text": "做好产品是我们一直坚持的", "start_sec": 1.0, "end_sec": 2.2, "is_filler": False},
            {"id": "p2", "text": "服务客户是我们一直坚持的", "start_sec": 2.6, "end_sec": 3.8, "is_filler": False},
            {"id": "p3", "text": "第一点是做好基础", "start_sec": 4.2, "end_sec": 5.5, "is_filler": False},
            {"id": "p4", "text": "第二点是做好细节", "start_sec": 5.9, "end_sec": 7.2, "is_filler": False},
        ]
        s2.filter_offcamera_and_retakes(segs_par)
        for seg in segs_par:
            self.assertFalse(seg["is_filler"], seg)

    # ── P1-3: 盲测收口三项精准修复回归 ──
    def test_p1_3_step8_loud_bgm_snr_guard_11db(self) -> None:
        sr = 48000
        pdir = self.root / "p_step8_11db"
        pdir.mkdir()
        t3 = np.linspace(0, 3.0, sr * 3, endpoint=False, dtype=np.float32)
        voice = np.stack([0.15 * np.sin(2 * math.pi * 300 * t3)] * 2, axis=1).astype(np.float32)
        bgm_hot = np.stack([0.45 * np.sin(2 * math.pi * 110 * t3)] * 2, axis=1).astype(np.float32)
        voice_wav = pdir / "03_locked_voice.wav"
        bgm_wav = pdir / "03_locked_bgm.wav"
        _write_stereo_wav(voice_wav, voice, sr)
        _write_stereo_wav(bgm_wav, bgm_hot, sr)
        write_json(pdir / "03_audio_events.json", {
            "style_id": "style_11",
            "locked_voice_wav": str(voice_wav),
            "locked_bgm_wav": str(bgm_wav),
            "locked_duration_sec": 3.0,
            "sentences": [],
            "events": [],
        })
        write_json(pdir / "01_manifest.json", {"items": []})
        write_json(pdir / "06_packaging.json", {"style_id": "style_11", "sfx_cues": []})

        metrics = s8.run_step8(pdir, bgm_base_gain_db=-4.0, duck_depth_db=-3.0)
        self.assertGreaterEqual(metrics["voice_bgm_snr_db"], 11.0)

        # 验证已高于 10.5 dB 的柔和 BGM（模拟 style_02 ~12+ dB）不被 11 dB 护栏多余下压
        pdir_soft = self.root / "p_step8_soft"
        pdir_soft.mkdir()
        voice_soft = np.stack([0.45 * np.sin(2 * math.pi * 300 * t3)] * 2, axis=1).astype(np.float32)
        bgm_soft = np.stack([0.28 * np.sin(2 * math.pi * 110 * t3)] * 2, axis=1).astype(np.float32)
        v_soft = pdir_soft / "03_locked_voice.wav"
        b_soft = pdir_soft / "03_locked_bgm.wav"
        _write_stereo_wav(v_soft, voice_soft, sr)
        _write_stereo_wav(b_soft, bgm_soft, sr)
        write_json(pdir_soft / "03_audio_events.json", {
            "style_id": "style_02",
            "locked_voice_wav": str(v_soft),
            "locked_bgm_wav": str(b_soft),
            "locked_duration_sec": 3.0,
            "sentences": [],
            "events": [],
        })
        write_json(pdir_soft / "01_manifest.json", {"items": []})
        write_json(pdir_soft / "06_packaging.json", {"style_id": "style_02", "sfx_cues": []})
        metrics_soft = s8.run_step8(pdir_soft, bgm_base_gain_db=-8.0, duck_depth_db=-4.0)
        self.assertEqual(metrics_soft["bgm_ref_norm_gain_db"], 0.0)
        self.assertGreater(metrics_soft["voice_bgm_snr_db"], 11.5)

    def test_p1_3_step4_sil_pass_merges_over_16_same_source_fragments(self) -> None:
        pdir = self.root / "p_step4_sil64"
        pdir.mkdir()
        a_mp4 = self.root / "long_cam.mp4"
        _make_mp4(a_mp4, dur=98.0)
        write_json(pdir / "01_manifest.json", {
            "items": [{
                "id": "m_a", "role": "a_roll", "video_grade": "usable",
                "normalized_mp4": str(a_mp4), "duration_sec": 98.0,
                "stability_score": 0.96, "sharpness_score": 800.0,
            }],
        })
        # 先构造 3.0s 开场句，随后构造 20 段各含 4.0s 主体 + 0.6s 低语音尾部的同源句（合并后 4.6s，两两超 7.2s 不再二次合并），
        # 强制产生 20 处低语音短尾碎镜（> 原 16 轮上限），验证 range(64) 全部并回前镜
        sents = [{
            "id": "sent_000", "text": "开场先讲重点", "start_sec": 0.0, "end_sec": 3.0,
            "source_media": str(a_mp4), "source_in_sec": 0.0, "source_out_sec": 3.0,
            "pause_after_sec": 0.0,
            "words": [{"word": "开场", "start_sec": 0.1, "end_sec": 2.9}],
        }]
        evts = [
            {"id": "evt_000", "type": "sentence_start", "time_sec": 0.0, "frame": 0, "sentence_id": "sent_000"},
        ]
        cut_evts = []
        t_cur = 3.0
        for i in range(1, 21):
            sid = f"sent_{i:03d}"
            t_mid = round(t_cur + 4.0, 4)
            t_end = round(t_cur + 4.6, 4)
            sents.append({
                "id": sid, "text": f"第{i}段示范句子",
                "start_sec": t_cur, "end_sec": t_end,
                "source_media": str(a_mp4), "source_in_sec": t_cur, "source_out_sec": t_end,
                "pause_after_sec": 0.0,
                "words": [
                    {"word": f"第{i}段", "start_sec": t_cur, "end_sec": t_mid},
                    {"word": "尾", "start_sec": t_mid, "end_sec": round(t_mid + 0.05, 4)},
                ],
            })
            ev_main = {"id": f"evt_{i}_a", "type": "sentence_start", "time_sec": t_cur, "frame": int(round(t_cur * 30)), "sentence_id": sid}
            ev_tail = {"id": f"evt_{i}_b", "type": "pause_start", "time_sec": t_mid, "frame": int(round(t_mid * 30)), "sentence_id": sid}
            evts.extend([ev_main, ev_tail])
            cut_evts.extend([ev_main, ev_tail])
            t_cur = t_end

        write_json(pdir / "03_audio_events.json", {
            "sentences": sents, "events": evts,
            "locked_duration_sec": t_cur, "locked_duration_frames": int(round(t_cur * 30)), "fps": 30,
        })
        fake_plan = {
            "cuts": [{"candidate": {"event": e}} for e in cut_evts],
            "notes": [],
        }
        with patch.object(s4, "select_cuts", return_value=fake_plan), \
             patch.object(s4, "ensure_code_broll_pool", return_value=[]):
            edl = s4.run_step4(pdir, track="creator", j_cut_frames=0, style_id="style_08")

        # 若仍受限于 16 轮上限，会残留 >=4 个 0.6s 短尾镜（总数 >=25）；放开至 64 轮后 20 处碎片应全部合并（总数=21）
        self.assertEqual(len(edl["clips"]), 21, [round(c["duration_sec"], 2) for c in edl["clips"]])
        self.assertFalse(any(float(c["duration_sec"]) < 1.0 for c in edl["clips"]), edl["clips"])

    def test_p1_3_detect_dangling_particles_copula_de_final_only(self) -> None:
        # 合法句末「是/系……的/嘅」完成/判断结构在 final_flag=True 时精准放行
        self.assertEqual(v12.detect_dangling_particles(["手感是练出来的"], is_sentence_final=[True]), [])
        self.assertEqual(v12.detect_dangling_particles(["手感是练出来的。"], is_sentence_final=[True]), [])
        self.assertEqual(v12.detect_dangling_particles(["之前系做茶餐厅嘅"], is_sentence_final=[True]), [])

        # 非句末以及孤立名词定语（如 T1-G1-01 的 "岭南元素嘅"）必须 100% 严格拦截
        self.assertEqual(len(v12.detect_dangling_particles(["岭南元素嘅"], is_sentence_final=[True])), 1)
        self.assertEqual(len(v12.detect_dangling_particles(["手感是练出来的"], is_sentence_final=[False])), 1)
        self.assertEqual(len(v12.detect_dangling_particles(["之前系做茶餐厅嘅"], is_sentence_final=[False])), 1)
        self.assertEqual(len(v12.detect_dangling_particles(["是我们想事情的"], is_sentence_final=[False])), 1)
        self.assertEqual(len(v12.detect_dangling_particles(["是我们想事情的"], is_sentence_final=[True])), 1)

    def test_p1_3_detect_dangling_particles_rejects_truncated_clauses(self) -> None:
        # 对抗残句/从句边界（无宾语光杆动词、从属连词开头、是+形容词+的、缺中心语定语从句）必须全部拦截
        for bad in (
            "之前系做嘅",
            "因为这是好的",
            "这是好的",
            "就是这样做的",
            "这是我想买的",
            "也是他刚刚写的",
            "因为他是从广东来的",
            "是做的",
            "我买了一个很贵的",
            "其实不是这样的",
            "这是他说的",
            "之前喺茶餐厅做嘅",
            "之前系做咗嘅",
        ):
            self.assertEqual(
                len(v12.detect_dangling_particles([bad], is_sentence_final=[True])),
                1,
                f"预期拦截残句/从句: {bad!r}",
            )


if __name__ == "__main__":
    unittest.main()
