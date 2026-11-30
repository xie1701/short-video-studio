#!/usr/bin/env python3
"""
Wave B (B2 QA 门禁接入 + B3 质检裁判/剪映导出/盘点盲审/复盘闭环) 专项回归测试：
1. B2 QA 门禁：`10_code_verify_evidence.json` (`sample_checks_passed`) 真实纳入 `qa_inspector.inspect_video` 阻断门禁。
2. B3-2：`export_mode="auto"` 下导出产物实际生成且验收 FAIL 时，`bb_export_contracts` 必须阻断 `all_passed=True`（不破坏既有可选未生成契约）。
3. B3-3：SFX 起音校准容差收紧到 `5.0ms`；`verify_blind_asr_proxy_blackbox` 优先探测 SenseVoice（粤语自考 + 无 Whisper 缓存的干净新机普通话回落）；`project_derived_lut` 全文件 `\x00` 与全文件 UTF-8 校验。
4. B3-4：`export_jianying_native.py` `mat["duration"]` 写入源媒体真实物理时长；`step5_subtitles.py` `style_02` 触发 `_kinetic_stage_suppressed=True` 仍输出完整非空 `05_subtitles.srt`。
5. B3-5：`DELIVERABLE_SYNC_FILES` 纳入 `00_inventory.md` 与 `09_publish_ops.md`；`recommend_angle` 基于实测主体/光线/景别/动作生成贴合建议；`10_blind_review_pack.md` 覆盖 B-roll/code_broll 且清除英文 `purpose`。
6. B3-6：`content_log_review.py` 全部 6 处修复验证（`code_broll` 中文标识、英文 `purpose` 翻译、多观测窗去重防重复诊断、越界 `drop_off_sec` 拒绝瞎猜、零分母防崩溃、`--demo --track creator`）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import (  # noqa: E402
    ASSETS_DIR,
    DELIVERABLE_META_RE,
    review_checks,
    sha256_file,
    write_json,
)
import content_log_review as CLR  # noqa: E402
import export_jianying_native as EJN  # noqa: E402
import independent_verifier as IV  # noqa: E402
import inventory_media as IM  # noqa: E402
import qa_inspector as QA  # noqa: E402
import step5_subtitles as S5  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _make_mp4(out_mp4: Path, dur: float = 2.0) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise unittest.SkipTest("需要 ffmpeg")
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=gray:s=360x640:r=30:d={dur}",
        "-f", "lavfi", "-i", f"sine=f=330:d={dur}:r=48000",
        "-af", "volume=-14dB,aformat=channel_layouts=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(out_mp4),
    ], check=True)


def _write_stereo_wav(path: Path, arr: np.ndarray, sr: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(arr * 32767.0, -32767.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class WaveBQATests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_wave_b_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _seed_minimal_pipeline(self, pdir: Path, dur: float = 2.0) -> Path:
        pdir.mkdir(parents=True, exist_ok=True)
        mp4 = pdir / "output_final.mp4"
        _make_mp4(mp4, dur=dur)
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": dur,
            "locked_duration_frames": int(round(dur * 30)),
            "sentences": [{"id": "s1", "text": "今天实拍给你讲清楚关键细节", "start_sec": 0.1, "end_sec": dur - 0.2}],
            "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
        })
        write_json(pdir / "04_edl.json", {
            "fps": 30,
            "total_duration_sec": dur,
            "total_frames": int(round(dur * 30)),
            "clips": [{
                "clip_id": "c1",
                "media_path": str(mp4),
                "track_role": "a_roll",
                "source_in_sec": 0.0,
                "source_out_sec": dur,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": dur,
                "duration_sec": dur,
            }],
        })
        write_json(pdir / "05_subtitles.json", {"template_id": "style_01", "entries": []})
        write_json(pdir / "06_packaging.json", {"visual_elements": []})
        return mp4

    # ── B2 QA 门禁接入 ──
    def test_b2_code_verify_evidence_gate_blocks_on_fail_and_passes_on_true(self) -> None:
        pdir = self.root / "b2_code_qa"
        mp4 = self._seed_minimal_pipeline(pdir, dur=1.6)
        write_json(pdir / "00_code_spec.json", {"topic": "测试图解", "exact_copy": ["核心结论"]})

        # 1) sample_checks_passed=False（含 failed_checks 英文蛇形键）必须阻断 all_passed=True 且零英文泄漏/无重复描述
        write_json(pdir / "10_code_verify_evidence.json", {
            "frames_requested": 4,
            "frames_sampled": 3,
            "sampling_complete": False,
            "hero_ratio_passed": False,
            "max_hero_height_ratio": 0.12,
            "hero_height_threshold": 0.28,
            "exact_copy_total": 2,
            "exact_copy_matched": 1,
            "failed_checks": ["sampling_complete", "hero_ratio_passed", "exact_copy_matched"],
            "sample_checks_passed": False,
        })
        with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
            rep_fail = QA.inspect_video(pdir, mp4, export_mode="mp4")
        self.assertFalse(rep_fail["all_passed"])
        self.assertEqual(rep_fail["approval_status"], "REJECTED")
        self.assertIn("code_verify_evidence", rep_fail["blocking_checks"])
        ev_chk = next(c for c in rep_fail["checks"] if c["id"] == "code_verify_evidence")
        self.assertEqual(ev_chk["status"], "FAIL")
        self.assertIn("主视觉高度不足", ev_chk["measured"])
        self.assertIn("规定文案仅对上 1/2", ev_chk["measured"])
        for snake_tok in ("sampling_complete", "hero_ratio_passed", "exact_copy_matched"):
            self.assertNotIn(snake_tok, ev_chk["measured"])
            self.assertIsNotNone(DELIVERABLE_META_RE.search(snake_tok))
        qa_md = (pdir / "10_qa_report.md").read_text(encoding="utf-8")
        self.assertEqual(DELIVERABLE_META_RE.findall(qa_md), [])

        # 1b) 仅靠 failed_checks 传英文蛇形键（即使未给量化缺口）也必须全转中文大白话
        write_json(pdir / "10_code_verify_evidence.json", {
            "frames_requested": 4,
            "frames_sampled": 4,
            "sampling_complete": True,
            "hero_ratio_passed": True,
            "exact_copy_total": 0,
            "exact_copy_matched": 0,
            "failed_checks": ["sampling_complete", "hero_ratio_passed", "exact_copy_matched"],
            "sample_checks_passed": False,
        })
        with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
            rep_fc = QA.inspect_video(pdir, mp4, export_mode="mp4")
        ev_fc = next(c for c in rep_fc["checks"] if c["id"] == "code_verify_evidence")
        self.assertIn("关键帧抽样未完整完成", ev_fc["measured"])
        self.assertIn("画面规定文案未全部对齐", ev_fc["measured"])
        qa_fc_md = (pdir / "10_qa_report.md").read_text(encoding="utf-8")
        self.assertEqual(DELIVERABLE_META_RE.findall(qa_fc_md), [])

        # 2) sample_checks_passed=True 放行
        write_json(pdir / "10_code_verify_evidence.json", {
            "frames_requested": 4,
            "frames_sampled": 4,
            "sampling_complete": True,
            "hero_ratio_passed": True,
            "max_hero_height_ratio": 0.35,
            "hero_height_threshold": 0.28,
            "exact_copy_total": 2,
            "exact_copy_matched": 2,
            "sample_checks_passed": True,
        })
        with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
            rep_pass = QA.inspect_video(pdir, mp4, export_mode="mp4")
        ev_ok = next(c for c in rep_pass["checks"] if c["id"] == "code_verify_evidence")
        self.assertEqual(ev_ok["status"], "PASS")
        self.assertNotIn("code_verify_evidence", rep_pass["blocking_checks"])

        # 3) 有 00_code_spec.json 却缺失 10_code_verify_evidence.json 同样 Fail-Closed 阻断
        (pdir / "10_code_verify_evidence.json").unlink()
        with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
            rep_miss = QA.inspect_video(pdir, mp4, export_mode="mp4")
        self.assertIn("code_verify_evidence", rep_miss["blocking_checks"])
        self.assertFalse(rep_miss["all_passed"])

    # ── B3-2: export_mode="auto" 矛盾修复 ──
    def test_b3_auto_export_generated_fail_blocks_all_passed(self) -> None:
        pdir = self.root / "b3_auto_exp"
        mp4 = self._seed_minimal_pipeline(pdir, dur=1.6)

        # 模拟 auto 模式下实际生成了损坏的 jianying_draft（缺少媒体副本）与降级跳过的 hyperframes
        jy_dir = pdir / "jianying_draft"
        jy_dir.mkdir(parents=True)
        (jy_dir / "timeline.fcpxml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<fcpxml version="1.10"><resources>'
            '<asset id="r1"><media-rep kind="original-media" src="media/missing_clip.mp4"/></asset>'
            '</resources><library><event><project><sequence><spine>'
            '<asset-clip ref="r1" offset="0s" start="0s" duration="1s"/>'
            '</spine></sequence></project></event></library></fcpxml>',
            encoding="utf-8",
        )
        write_json(pdir / "jianying_export_status.json", {"status": "success"})
        write_json(pdir / "hyperframes_export_status.json", {"status": "degraded_to_mp4_only", "message": "CLI 未安装"})

        exp_res = IV.verify_exports_blackbox(pdir, "auto")
        self.assertEqual(exp_res["status"], "FAIL")
        self.assertEqual(exp_res["generated_failed_targets"], ["jianying"])
        self.assertTrue(exp_res["targets"]["jianying"]["generated"])

        mock_bb = {
            "checks": [
                {
                    "id": "bb_export_contracts",
                    "name": "[黑盒] 外部宿主工程契约",
                    "status": exp_res["status"],
                    "measured": "jianying=FAIL | hyperframes=SKIPPED_UNAVAILABLE",
                    "threshold": "完整",
                    "detail": exp_res,
                }
            ]
        }
        with patch.object(IV, "run_blackbox_verification", return_value=mock_bb):
            rep = QA.inspect_video(pdir, mp4, export_mode="auto")

        self.assertEqual(rep["deliverables"]["jianying"]["status"], "FAIL")
        self.assertFalse(rep["all_passed"], "auto 模式下实际生成却验收 FAIL 的导出物必须阻断 all_passed")
        self.assertIn("bb_export_contracts", rep["blocking_checks"])
        self.assertEqual(rep["approval_status"], "REJECTED")

        # 向后兼容：未提供 generated 明细的纯合成 auto 检查仍不误拦
        synthetic = [{"id": "bb_export_contracts", "status": "FAIL"}]
        self.assertEqual(review_checks(synthetic, "auto", False), ([], []))

    # ── B3-3: SFX 5ms 容差 & SenseVoice 短路与粤语自考 & raw_bytes 全文件校验 ──
    def test_b3_sfx_5ms_tolerance_and_sensevoice_and_full_lut_validation(self) -> None:
        # 1) SFX 5ms 容差：0ms 对齐通过，15ms 偏移必须被 5ms 容差拦截
        sr = 48000
        dur = 2.0
        n = int(dur * sr)
        t_ax = np.arange(n, dtype=np.float64) / sr
        bg = np.column_stack([0.02 * np.sin(2.0 * np.pi * 220.0 * t_ax)] * 2).astype(np.float32)

        def _make_crisp_sfx(t_hit: float) -> np.ndarray:
            idx = int(round(t_hit * sr))
            sig = np.zeros((n, 2), dtype=np.float32)
            env_len = int(0.08 * sr)
            t_loc = np.arange(env_len, dtype=np.float64) / sr
            burst = (0.45 * np.sin(2.0 * np.pi * 4200.0 * t_loc) * np.exp(-t_loc * 55.0)).astype(np.float32)
            sig[idx : idx + env_len, 0] = burst
            sig[idx : idx + env_len, 1] = burst
            return sig

        pdir_sfx = self.root / "sfx_5ms"
        pdir_sfx.mkdir()
        _write_stereo_wav(pdir_sfx / "08_stem_nosfx.wav", bg, sr=sr)
        write_json(pdir_sfx / "06_packaging.json", {
            "style_id": "style_11",
            "sfx_cues": [{"id": "sfx_1", "time_sec": 1.0, "onset_time_sec": 1.0, "peak_time_sec": 1.0}],
        })
        audio_ok = {"audio_48k": bg + _make_crisp_sfx(1.000), "sr": sr}
        res_ok = IV.verify_sfx_in_window_blackbox(audio_ok, pdir_sfx)
        self.assertEqual(res_ok["status"], "PASS", res_ok)
        self.assertLessEqual(res_ok["median_onset_err_ms"], 5.0)

        audio_off15 = {"audio_48k": bg + _make_crisp_sfx(1.015), "sr": sr}
        res_bad = IV.verify_sfx_in_window_blackbox(audio_off15, pdir_sfx)
        self.assertEqual(res_bad["status"], "FAIL", "15ms 偏移必须被 5ms 容差拦截")
        self.assertEqual(res_bad["onset_sync_ratio"], 0.0)

        # 1b) 对称 ±3ms 通过、±12ms 严格拦截（消除 -5ms 窗偏并保持 tol_ms=5.0）
        for pass_off_ms in (-3.0, 0.0, 3.0):
            res_sym = IV.verify_sfx_in_window_blackbox(
                {"audio_48k": bg + _make_crisp_sfx(1.0 + pass_off_ms / 1000.0), "sr": sr},
                pdir_sfx,
            )
            self.assertEqual(res_sym["status"], "PASS", f"{pass_off_ms:+.1f}ms 应在 [-5ms,+5ms] 对称通过: {res_sym}")
            self.assertLessEqual(res_sym["median_onset_err_ms"], 5.0)
        for fail_off_ms in (-12.0, 12.0):
            res_rej = IV.verify_sfx_in_window_blackbox(
                {"audio_48k": bg + _make_crisp_sfx(1.0 + fail_off_ms / 1000.0), "sr": sr},
                pdir_sfx,
            )
            self.assertEqual(res_rej["status"], "FAIL", f"{fail_off_ms:+.1f}ms 应被 5ms 容差拦截: {res_rej}")
            self.assertEqual(res_rej["onset_sync_ratio"], 0.0)

        # 1c) 多瞬态双峰音效：合成双峰与真实 style_04_transition.wav 在 -12ms 必判 FAIL（绝不误选 +14ms 次峰），-3/0/+3ms 对称 PASS
        def _make_dual_transient_sfx(t_hit: float) -> np.ndarray:
            idx1 = int(round(t_hit * sr))
            idx2 = int(round((t_hit + 0.014) * sr))
            sig = np.zeros((n, 2), dtype=np.float32)
            env_len = int(0.03 * sr)
            t_loc = np.arange(env_len, dtype=np.float64) / sr
            b1 = (0.48 * np.sin(2.0 * np.pi * 4100.0 * t_loc) * np.exp(-t_loc * 160.0)).astype(np.float32)
            b2 = (0.34 * np.sin(2.0 * np.pi * 4500.0 * t_loc) * np.exp(-t_loc * 160.0)).astype(np.float32)
            sig[idx1 : idx1 + env_len, 0] += b1
            sig[idx1 : idx1 + env_len, 1] += b1
            sig[idx2 : idx2 + env_len, 0] += b2
            sig[idx2 : idx2 + env_len, 1] += b2
            return sig

        res_dual_m12 = IV.verify_sfx_in_window_blackbox(
            {"audio_48k": bg + _make_dual_transient_sfx(1.0 - 0.012), "sr": sr},
            pdir_sfx,
        )
        self.assertEqual(res_dual_m12["status"], "FAIL", f"双瞬态 -12ms 必须拦截而非匹配次峰: {res_dual_m12}")
        self.assertEqual(res_dual_m12["onset_sync_ratio"], 0.0)
        res_dual_0 = IV.verify_sfx_in_window_blackbox(
            {"audio_48k": bg + _make_dual_transient_sfx(1.0), "sr": sr},
            pdir_sfx,
        )
        self.assertEqual(res_dual_0["status"], "PASS", res_dual_0)

        trans04_p = ASSETS_DIR / "sound_vibe" / "sfx" / "style_04_transition.wav"
        self.assertTrue(trans04_p.is_file(), f"缺少仓库 CC0 音效: {trans04_p}")
        sfx04, _ = IV.read_wav_as_48k_stereo(trans04_p, target_sr=sr)
        for off_ms, exp_status in ((-12.0, "FAIL"), (-3.0, "PASS"), (0.0, "PASS"), (3.0, "PASS"), (6.0, "FAIL"), (12.0, "FAIL")):
            idx0 = int(round((1.0 + off_ms / 1000.0) * sr))
            m0 = min(len(sfx04), n - idx0)
            sfx_buf = np.zeros_like(bg)
            sfx_buf[idx0 : idx0 + m0] = sfx04[:m0]
            res04 = IV.verify_sfx_in_window_blackbox({"audio_48k": bg + sfx_buf, "sr": sr}, pdir_sfx)
            self.assertEqual(res04["status"], exp_status, f"style_04_transition.wav {off_ms:+.0f}ms 预期 {exp_status}: {res04}")

        # 1d) 同窗内两个独立事件（间距 120ms）各自匹配自身簇首峰，不串台
        two_sig = (_make_crisp_sfx(1.000) + _make_crisp_sfx(1.120)).mean(axis=1).astype(np.float64)
        two_res = IV.measure_event_onset_offsets(
            two_sig, sr, [{"id": "c1", "t": 1.000}, {"id": "c2", "t": 1.120}], window_sec=0.14, thr=0.18, tol_ms=5.0
        )
        self.assertEqual(two_res["sync_ratio"], 1.0, two_res)

        # 1e) 相位+增益双不变净通量差：中高频连续人声受编码器相移和响度缩放(1.25x)影响时，仍能定位精确 1.000s 音效并拦截 1.012s 偏移
        pdir_phase = self.root / "sfx_phase_shift"
        pdir_phase.mkdir()
        bg_hf_ref = np.column_stack([0.08 * np.sin(2.0 * np.pi * 3400.0 * t_ax)] * 2).astype(np.float32)
        bg_hf_shifted = np.column_stack([1.25 * 0.08 * np.sin(2.0 * np.pi * 3400.0 * t_ax + 1.35)] * 2).astype(np.float32)
        _write_stereo_wav(pdir_phase / "08_stem_nosfx.wav", bg_hf_ref, sr=sr)
        write_json(pdir_phase / "06_packaging.json", {
            "style_id": "style_17",
            "sfx_cues": [{"id": "sfx_1", "time_sec": 1.0, "onset_time_sec": 1.0, "peak_time_sec": 1.0}],
        })
        res_ph_ok = IV.verify_sfx_in_window_blackbox(
            {"audio_48k": bg_hf_shifted + _make_crisp_sfx(1.000), "sr": sr}, pdir_phase
        )
        self.assertEqual(res_ph_ok["status"], "PASS", f"相移人声不应干扰 0ms 对齐 SFX: {res_ph_ok}")
        res_ph_bad = IV.verify_sfx_in_window_blackbox(
            {"audio_48k": bg_hf_shifted + _make_crisp_sfx(1.012), "sr": sr}, pdir_phase
        )
        self.assertEqual(res_ph_bad["status"], "FAIL", f"相移修复后 12ms 偏移仍须严格拦截: {res_ph_bad}")
        self.assertEqual(res_ph_bad["onset_sync_ratio"], 0.0)

        # 2) SenseVoice 在无 faster-whisper 缓存干净新机上不得被 L1660 短路，且区分粤语自考与普通话回落
        pdir_asr = self.root / "asr_sv"
        pdir_asr.mkdir()
        wav_p = pdir_asr / "voice.wav"
        _write_stereo_wav(wav_p, bg[:sr], sr=sr)
        write_json(pdir_asr / "03_audio_events.json", {
            "sentences": [{"id": "s1", "text": "呢间老字号茶楼真系好正", "say_text": "呢间老字号茶楼真系好正"}]
        })
        import asr_sensevoice as SV
        with patch.object(IV, "find_cached_whisper_model", return_value=None), \
             patch.object(SV, "available", return_value=(True, "SenseVoice-small (mock)")), \
             patch.object(SV, "try_transcribe", return_value=[{"text": "呢间老字号茶楼真系好正", "asr_lang": "yue"}]):
            yue_res = IV.verify_blind_asr_proxy_blackbox(wav_p, pdir_asr, dialect="cantonese")
        self.assertEqual(yue_res["status"], "PASS", yue_res)
        self.assertEqual(yue_res["model"], "SenseVoice(yue)")
        self.assertEqual(yue_res["detected_language"], "yue")

        # 无 Whisper 缓存时，普通话也应回落 SenseVoice 而非提前返回 SKIPPED_UNAVAILABLE
        write_json(pdir_asr / "03_audio_events.json", {
            "sentences": [{"id": "s1", "text": "今天带你看看真实的后厨", "say_text": "今天带你看看真实的后厨"}]
        })
        with patch.object(IV, "find_cached_whisper_model", return_value=None), \
             patch.object(SV, "available", return_value=(True, "SenseVoice-small (mock)")), \
             patch.object(SV, "try_transcribe", return_value=[{"text": "今天带你看看真实的后厨", "asr_lang": "zh"}]):
            zh_res = IV.verify_blind_asr_proxy_blackbox(wav_p, pdir_asr, dialect="mandarin")
        self.assertEqual(zh_res["status"], "PASS", zh_res)
        self.assertEqual(zh_res["model"], "SenseVoice(zh)")
        self.assertEqual(zh_res["detected_language"], "zh")

        # 两者都不可用时才返回 SKIPPED_UNAVAILABLE
        with patch.object(IV, "find_cached_whisper_model", return_value=None), \
             patch.object(SV, "available", return_value=(False, "no model")):
            skip_res = IV.verify_blind_asr_proxy_blackbox(wav_p, pdir_asr, dialect="mandarin")
        self.assertEqual(skip_res["status"], "SKIPPED_UNAVAILABLE")

        # 3) project_derived_lut 全文件 \x00 与全文件 UTF-8 校验（5KB 之后藏坏字节也必须拦截）
        pdir_lut = self.root / "lut_full_scan"
        pdir_lut.mkdir()
        write_json(pdir_lut / "00_compliance_report.json", {"passed": True, "real_voice_total": 0})
        src_cube = ASSETS_DIR / "luts" / "style_01_lut.cube"
        if not src_cube.is_file():
            src_cube = next((ASSETS_DIR / "luts").glob("*.cube"))
        header_pad = ("LUT_3D_SIZE 17\n" + ("0.5 0.5 0.5\n" * 450)).encode("utf-8")
        self.assertGreater(len(header_pad), 4096)

        bad_nul_lut = pdir_lut / "derived_nul_tail.cube"
        bad_nul_lut.write_bytes(header_pad + b"\x00\x01\x02")
        write_json(pdir_lut / "asset_license_manifest.json", {
            "assets": [{
                "category": "lut",
                "path": str(bad_nul_lut),
                "sha256": sha256_file(bad_nul_lut),
                "source_tier": "project_derived_lut",
                "source_path": str(src_cube),
                "source_sha256": sha256_file(src_cube),
                "commercial_ok": True,
            }]
        })
        self.assertEqual(IV.verify_compliance_and_license_blackbox(pdir_lut)["status"], "FAIL")

        bad_utf8_lut = pdir_lut / "derived_bad_utf8.cube"
        bad_utf8_lut.write_bytes(header_pad + b"\xff\xfe\xfd")
        write_json(pdir_lut / "asset_license_manifest.json", {
            "assets": [{
                "category": "lut",
                "path": str(bad_utf8_lut),
                "sha256": sha256_file(bad_utf8_lut),
                "source_tier": "project_derived_lut",
                "source_path": str(src_cube),
                "source_sha256": sha256_file(src_cube),
                "commercial_ok": True,
            }]
        })
        self.assertEqual(IV.verify_compliance_and_license_blackbox(pdir_lut)["status"], "FAIL")

    # ── B3-4: 剪映原生草稿物理时长 & style_02 非空 .srt ──
    def test_b3_jianying_physical_duration_and_style02_full_srt(self) -> None:
        # 1) 源视频 4.0s，时间线片段仅切 1.2s -> mat["duration"] 必须是 ~4,000,000 us
        pdir_jy = (self.root / "proj_jy" / "pipeline")
        pdir_jy.mkdir(parents=True)
        src_mp4 = self.root / "src_4s.mp4"
        _make_mp4(src_mp4, dur=4.0)
        write_json(pdir_jy / "04_edl.json", {
            "style_id": "style_01",
            "fps": 30,
            "total_duration_sec": 1.2,
            "clips": [{
                "clip_id": "c1",
                "media_path": str(src_mp4),
                "track_role": "a_roll",
                "source_in_sec": 0.5,
                "source_out_sec": 1.7,
                "timeline_in_sec": 0.0,
                "timeline_out_sec": 1.2,
                "duration_sec": 1.2,
            }],
        })
        write_json(pdir_jy / "05_subtitles.json", {"entries": []})
        write_json(pdir_jy / "06_packaging.json", {"visual_elements": []})
        res_jy = EJN.export_native_draft(pdir_jy)
        dc = json.loads(Path(res_jy["draft_content"]).read_text(encoding="utf-8"))
        mat_dur_us = int(dc["materials"]["videos"][0]["duration"])
        seg_dur_us = int(dc["tracks"][0]["segments"][0]["target_timerange"]["duration"])
        self.assertEqual(seg_dur_us, 1_200_000)
        self.assertGreaterEqual(mat_dur_us, 3_900_000, f"mat[duration] 应为源媒体物理总长 4s，实得 {mat_dur_us}")

        # 2) style_02 触发 _kinetic_stage_suppressed=True 时仍必须导出完整非空 05_subtitles.srt
        pdir_s2 = self.root / "proj_s02"
        pdir_s2.mkdir()
        write_json(pdir_s2 / "03_audio_events.json", {
            "locked_duration_sec": 4.2,
            "sentences": [
                {
                    "id": "s1",
                    "text": "做生意最怕只看表面流量。",
                    "start_sec": 0.1,
                    "end_sec": 2.0,
                    "words": [{"word": ch, "start_sec": 0.1 + i * 0.15, "end_sec": 0.25 + i * 0.15} for i, ch in enumerate("做生意最怕只看表面流量")],
                },
                {
                    "id": "s2",
                    "text": "回头客才是利润基本盘。",
                    "start_sec": 2.2,
                    "end_sec": 4.0,
                    "words": [{"word": ch, "start_sec": 2.2 + i * 0.15, "end_sec": 2.35 + i * 0.15} for i, ch in enumerate("回头客才是利润基本盘")],
                },
            ],
        })
        write_json(pdir_s2 / "04_edl.json", {"fps": 30, "clips": []})
        subs_res = S5.run_step5(pdir_s2, template_id="style_02", enable_v6_director=True)
        self.assertTrue(subs_res.get("kinetic_stage_suppressed"))
        srt_path = pdir_s2 / "05_subtitles.srt"
        self.assertTrue(srt_path.is_file())
        srt_txt = srt_path.read_text(encoding="utf-8")
        self.assertGreater(len(srt_txt.strip()), 0, "style_02 不得输出 0 字节 05_subtitles.srt")
        self.assertIn("做生意最怕只看表面流量", srt_txt)
        self.assertIn("回头客才是利润基本盘", srt_txt)
        self.assertIn("-->", srt_txt)

    # ── B3-5: 交付同步、智能盘点反推 & 10_blind_review_pack.md ──
    def test_b3_deliverable_sync_inventory_angle_and_blind_review_pack(self) -> None:
        # 1) DELIVERABLE_SYNC_FILES 包含 00_inventory.md 与 09_publish_ops.md
        self.assertIn("00_inventory.md", WG.DELIVERABLE_SYNC_FILES)
        self.assertIn("09_publish_ops.md", WG.DELIVERABLE_SYNC_FILES)

        # 2) recommend_angle 基于实测主体/光线/景别/质量生成差异化建议，而非固定泛化模板
        clips_grill = [
            {
                "filename": "grill_lamb.mp4",
                "duration_sec": 6.0,
                "suggested_role": "b_roll_candidate",
                "video_grade": "usable",
                "shot_size": "closeup",
                "camera_motion": "pan_right",
                "action_apex_sec": 2.1,
                "sharpness_score": 180.0,
                "stability_score": 0.88,
                "faces": [],
                "quality": {"exposure": "underexposed", "avg_luma": 62.0},
                "scene_tags_zh": ["炭火烤羊排"],
                "semantic_tags": ["炭火烤羊排", "后厨现切"],
                "ocr_texts": ["每日现宰羊排"],
                "description": "炭火烤羊排冒油特写",
                "manual_tags": [],
            },
            {
                "filename": "boss_talk.mp4",
                "duration_sec": 12.0,
                "suggested_role": "a_roll_candidate",
                "video_grade": "usable",
                "shot_size": "medium",
                "camera_motion": "static",
                "action_apex_sec": 0.0,
                "sharpness_score": 210.0,
                "stability_score": 0.92,
                "faces": [{"bbox": {"x": 0.3, "y": 0.2, "w": 0.3, "h": 0.3}}],
                "quality": {"exposure": "normal", "avg_luma": 118.0},
                "scene_tags_zh": ["厨房出镜讲解"],
                "semantic_tags": ["厨房出镜讲解"],
                "ocr_texts": [],
                "description": "老板后厨讲解选肉标准",
                "manual_tags": [],
            },
        ]
        clips_studio = [
            {
                "filename": "skincare_desk.mp4",
                "duration_sec": 8.0,
                "suggested_role": "a_roll_candidate",
                "video_grade": "usable",
                "shot_size": "medium",
                "camera_motion": "static",
                "action_apex_sec": 0.0,
                "sharpness_score": 16.0,
                "stability_score": 0.42,
                "faces": [{"bbox": {"x": 0.3, "y": 0.2, "w": 0.3, "h": 0.3}}],
                "quality": {"exposure": "normal", "avg_luma": 185.0},
                "scene_tags_zh": ["桌面护肤测评"],
                "semantic_tags": ["桌面护肤测评"],
                "ocr_texts": [],
                "description": "亮调桌面护肤品对比讲解",
                "manual_tags": [],
            }
        ]
        rec_grill = IM.recommend_angle(clips_grill, "store", raw_intel={"customer_questions": ["是不是冻肉？"]})
        rec_studio = IM.recommend_angle(clips_studio, "creator", raw_intel=None)
        self.assertIn("炭火烤羊排", rec_grill["recommended_hook"] + rec_grill["recommended_formula"])
        self.assertIn("暗调质感", rec_grill["observed_features"]["lighting_short"])
        self.assertNotEqual(rec_grill["recommended_formula"], rec_studio["recommended_formula"])
        self.assertTrue(any("晃动" in s or "偏糊" in s for s in rec_studio["shooting_suggestions"]))
        md_inv = IM.render_markdown_summary({
            "clip_count": len(clips_grill),
            "clips": [
                {
                    **c,
                    "width": 1080,
                    "height": 1920,
                    "color_meta": {"is_hdr": False},
                    "is_vfr": False,
                    "best_in_sec": 0.0,
                    "issues": [],
                }
                for c in clips_grill
            ],
            "untagged_broll": [],
            "recommendation": rec_grill,
        })
        self.assertEqual(DELIVERABLE_META_RE.findall(md_inv), [], md_inv)

        # 3) 10_blind_review_pack.md 分层抽样覆盖 B-roll/code_broll 并翻译英文 purpose
        pdir_br = self.root / "blind_pack"
        pdir_br.mkdir()
        clips_12 = []
        for i in range(12):
            if i == 5:
                role, purp = "b_roll", "b_roll 补拍细节"
            elif i == 10:
                role, purp = "code_broll", "动态讲解图解(flow_diagram) + exp_pause_tight_01"
            else:
                role, purp = "a_roll", "真人出镜说话"
            clips_12.append({
                "clip_id": f"c_{i}",
                "track_role": role,
                "timeline_in_sec": i * 2.0,
                "timeline_out_sec": (i + 1) * 2.0,
                "purpose": purp,
            })
        pack_p = QA._write_blind_review_pack(
            pdir_br,
            pdir_br / "output_final.mp4",
            {"blackbox_details": {"checks": []}},
            {"total_duration_sec": 24.0, "clips": clips_12},
            {"entries": []},
            {"sentences": [{"text": "这一段对照实拍和图解", "start_sec": 0.0, "end_sec": 24.0}]},
        )
        pack_txt = pack_p.read_text(encoding="utf-8")
        self.assertIn("实拍特写/空镜", pack_txt)
        self.assertIn("图解动画卡片", pack_txt)
        self.assertIn("步骤流程图解", pack_txt)
        self.assertNotIn("flow_diagram", pack_txt)
        self.assertNotIn("exp_pause_tight_01", pack_txt)
        self.assertNotIn("b_roll", pack_txt)
        self.assertEqual(DELIVERABLE_META_RE.findall(pack_txt), [], pack_txt)

    # ── B3-6: content_log_review.py 全部 6 处修复 ──
    def test_b3_content_log_review_all_6_fixes(self) -> None:
        log_dir = self.root / "clr_6fixes"
        edl_p = self.root / "04_edl.json"
        write_json(edl_p, {
            "total_duration_sec": 10.0,
            "clips": [
                {
                    "clip_id": "c1", "track_role": "a_roll",
                    "timeline_in_sec": 0.0, "timeline_out_sec": 4.0, "duration_sec": 4.0,
                    "sentence_text": "开场讲核心痛点", "purpose": "exp_pause_tight_01",
                },
                {
                    "clip_id": "c2", "track_role": "code_broll",
                    "timeline_in_sec": 4.0, "timeline_out_sec": 10.0, "duration_sec": 6.0,
                    "sentence_text": "三步拆解流程", "purpose": "flow_diagram",
                },
            ],
        })

        # ④ 越界 drop_off_sec 绝不误归首镜或末镜
        self.assertIsNone(CLR.diagnose_edl_drop_off({"title": "越界负值", "drop_off_sec": -1.5, "edl_path": str(edl_p)}))
        self.assertIsNone(CLR.diagnose_edl_drop_off({"title": "越界超长", "drop_off_sec": 99.0, "edl_path": str(edl_p)}))

        # ① ② 正常命中 code_broll 且英文 purpose 转为纯中文大白话
        hit_cb = CLR.diagnose_edl_drop_off({"video_id": "v_cb", "title": "图解掉点", "drop_off_sec": 6.5, "edl_path": str(edl_p)})
        self.assertIsNotNone(hit_cb)
        self.assertEqual(hit_cb["track_role"], "code_broll")
        self.assertEqual(hit_cb["purpose"], "步骤流程图解")

        # ③ 同 video_id 多观测窗（24h + 48h）去重：不重复累加计数、不重复输出掉点诊断
        CLR.append_record(log_dir, {
            "video_id": "v_dup", "date": "2026-11-10", "track": "store", "platform": "douyin",
            "traffic_source": "local_feed", "observation_hours": 24, "duration_sec": 10,
            "published_at": "2026-11-10T10:00:00+08:00", "captured_at": "2026-11-11T10:00:00+08:00",
            "title": "图解掉点测试", "drop_off_sec": 6.5, "edl_path": str(edl_p),
            "metrics": {"retention_3s": {"numerator": 100, "denominator": 500}},
        })
        CLR.append_record(log_dir, {
            "video_id": "v_dup", "date": "2026-11-10", "track": "store", "platform": "douyin",
            "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 10,
            "published_at": "2026-11-10T10:00:00+08:00", "captured_at": "2026-11-12T10:00:00+08:00",
            "title": "图解掉点测试", "drop_off_sec": 6.5, "edl_path": str(edl_p),
            "metrics": {"retention_3s": {"numerator": 240, "denominator": 1000}},
        })
        # ⑤ 手工遗留孤立零分母行（单独片长分组）不抛 ZeroDivisionError
        with (log_dir / "records.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "video_id": "v_zero", "date": "2026-11-12", "track": "store", "platform": "douyin",
                "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 52,
                "metrics": {"retention_3s": {"numerator": 0, "denominator": 0}},
            }, ensure_ascii=False) + "\n")
        # 越界 drop_off_sec 记录应输出超界提示而不瞎猜镜头
        CLR.append_record(log_dir, {
            "video_id": "v_oob", "date": "2026-11-12", "track": "store", "platform": "douyin",
            "traffic_source": "local_feed", "observation_hours": 48, "duration_sec": 10,
            "published_at": "2026-11-12T10:00:00+08:00", "captured_at": "2026-11-14T10:00:00+08:00",
            "title": "越界时间测试", "drop_off_sec": 55.0, "edl_path": str(edl_p),
            "metrics": {"retention_3s": {"numerator": 50, "denominator": 200}},
        })

        rev = CLR.generate_weekly_review(log_dir, track="store")
        md_txt = Path(rev["weekly_review_md"]).read_text(encoding="utf-8")
        self.assertEqual(len(rev["drop_diagnoses"]), 1, "同 video_id 多观测窗不得重复输出掉点诊断")
        self.assertEqual(md_txt.count("《图解掉点测试》第 6.5 秒滑走最多"), 1)
        self.assertIn("代码动效/图解卡画面", md_txt)
        self.assertIn("步骤流程图解", md_txt)
        self.assertNotIn("flow_diagram", md_txt)
        self.assertNotIn("exp_pause_tight_01", md_txt)
        self.assertNotIn("发布后 24 小时", md_txt, "同视频应按主/最新 48h 观测窗去重聚合")
        self.assertIn("分母为 0，暂不计算比例", md_txt)
        self.assertIn("超出成片总时长", md_txt)

        # ⑥ --demo --track creator 实跑通过
        ws_root = self.root / "demo_ws"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "content_log_review.py"),
                "--workspace-root", str(ws_root),
                "--track", "creator",
                "--demo",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("weekly_review_creator.md", proc.stdout)

    # ── Iter 5 Issue #4: 84/84 CC0 SFX 前导裁剪 + 2-8kHz 起音校准 + MP4 AAC 往返 & HyperFrames 对齐 ──
    def test_b3_all_84_cc0_sfx_aac_roundtrip_within_5ms(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise unittest.SkipTest("需要 ffmpeg")
        from scipy import signal as sp_sig
        import export_hyperframes as EH
        import step6_packaging as S6
        from step3_lock_audio import SR, load_stereo_wav_np, save_stereo_wav_np

        wavs = sorted((ASSETS_DIR / "sound_vibe" / "sfx").glob("*.wav"))
        self.assertEqual(len(wavs), 84, f"随仓 CC0 音效数量应为 84，实际 {len(wavs)}")

        n_tot = int((len(wavs) + 2) * SR)
        t_ax = np.arange(n_tot, dtype=np.float64) / SR
        bed = np.column_stack([0.02 * np.sin(2.0 * np.pi * 220.0 * t_ax)] * 2).astype(np.float32)
        mix = bed.copy()
        cues = []
        for idx, wp in enumerate(wavs):
            arr, _ = load_stereo_wav_np(wp)
            m_abs = np.abs(arr.mean(axis=1))
            active_m = m_abs[m_abs >= max(1e-4, float(np.max(m_abs)) * 0.15)]
            core_rms = float(np.sqrt(np.mean(active_m ** 2) + 1e-10)) if len(active_m) > 0 else 0.01
            norm_gain = min(10.0, 0.25 / max(1e-4, core_rms))
            peak_cap = 0.85 / max(1e-4, float(np.max(np.abs(arr))))
            arr = (arr * min(norm_gain, peak_cap)).astype(np.float32)
            arr = S6._enhance_sfx_presence(arr, SR)
            arr, cut_idx = S6._trim_sfx_leading_ramp(arr, SR)
            onset_off = S6._measure_sfx_onset_offset_sec(arr, SR)
            peak_off = S6._measure_sfx_peak_offset_sec(arr, SR)
            anchor_t = 1.0 + idx * 1.0
            file_start_sec = max(0.0, anchor_t - onset_off)
            cues.append({
                "id": wp.stem,
                "onset_time_sec": round(file_start_sec + onset_off, 4),
                "peak_time_sec": round(file_start_sec + peak_off, 4),
                "file_start_sec": round(file_start_sec, 4),
                "trim_head_sec": round(cut_idx / float(SR), 4),
            })
            s_i = max(0, int(round(file_start_sec * SR)))
            e_i = min(n_tot, s_i + len(arr))
            mix[s_i:e_i] += arr[: e_i - s_i] * (10.0 ** (-4.5 / 20.0))

        sfx_dir = self.root / "sfx_84_aac"
        sfx_dir.mkdir()
        mix_wav = sfx_dir / "mix.wav"
        out_mp4 = sfx_dir / "mix.mp4"
        dec_wav = sfx_dir / "dec.wav"
        save_stereo_wav_np(mix_wav, mix, SR)
        subprocess.run([
            ffmpeg_bin, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=160x160:r=30:d={len(wavs) + 2}",
            "-i", str(mix_wav),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-shortest", str(out_mp4),
        ], check=True)
        subprocess.run([
            ffmpeg_bin, "-y", "-v", "error",
            "-i", str(out_mp4), "-vn", "-ac", "2", "-ar", str(SR), "-acodec", "pcm_s16le", str(dec_wav),
        ], check=True)

        dec_arr, _ = IV.read_wav_as_48k_stereo(dec_wav, target_sr=SR)
        n_m = min(len(dec_arr), len(bed))
        diff = (dec_arr[:n_m] - bed[:n_m]).mean(axis=1).astype(np.float64)
        sos = sp_sig.butter(4, [2000.0, 8000.0], btype="bandpass", fs=float(SR), output="sos")
        diff_band = sp_sig.sosfiltfilt(sos, diff)
        res = IV.measure_event_onset_offsets(diff_band, SR, cues, window_sec=0.14, thr=0.18, tol_ms=5.0)
        self.assertEqual(res["checked"], 84)
        self.assertEqual(res["synced"], 84, f"84/84 CC0 SFX MP4 AAC 往返必须全部 <= 5.0ms: {res}")
        self.assertLessEqual(res["max_err_ms"], 5.0, res)

        # 端到端校验 step6_packaging.run_step6 (style_01 含前导静音的 style_01_transition.wav) + verify_sfx_in_window_blackbox + HyperFrames 导出
        pdir_s6 = self.root / "s6_style01"
        pdir_s6.mkdir()
        dur_s6 = 5.0
        n_s6 = int(dur_s6 * SR)
        t_s6 = np.arange(n_s6, dtype=np.float64) / SR
        bed_s6 = np.column_stack([0.02 * np.sin(2.0 * np.pi * 220.0 * t_s6)] * 2).astype(np.float32)
        save_stereo_wav_np(pdir_s6 / "03_locked_voice.wav", bed_s6, SR)
        save_stereo_wav_np(pdir_s6 / "03_locked_bgm.wav", np.zeros_like(bed_s6), SR)
        save_stereo_wav_np(pdir_s6 / "08_stem_nosfx.wav", bed_s6, SR)
        write_json(pdir_s6 / "03_audio_events.json", {
            "locked_duration_sec": dur_s6,
            "locked_duration_frames": int(round(dur_s6 * 30)),
            "sentences": [
                {"id": "s1", "text": "先看第一镜效果", "start_sec": 0.2, "end_sec": 2.0, "keywords": ["第一镜"]},
                {"id": "s2", "text": "再看转场节奏", "start_sec": 2.1, "end_sec": 4.5, "keywords": ["转场"]},
            ],
            "events": [
                {"id": "ev_1", "type": "sentence_start", "time_sec": 0.2, "frame": 6, "sentence_id": "s1"},
                {"id": "ev_2", "type": "sentence_start", "time_sec": 2.1, "frame": 63, "sentence_id": "s2"},
            ],
        })
        write_json(pdir_s6 / "04_edl.json", {
            "style_id": "style_01",
            "fps": 30,
            "total_duration_sec": dur_s6,
            "total_frames": int(round(dur_s6 * 30)),
            "clips": [
                {"clip_id": "c1", "track_role": "a_roll", "timeline_in_sec": 0.0, "timeline_out_sec": 2.1, "timeline_in_frame": 0, "timeline_out_frame": 63, "duration_sec": 2.1, "cut_event_id": "ev_1", "cut_event_type": "sentence_start", "cut_event_frame": 0},
                {"clip_id": "c2", "track_role": "b_roll", "timeline_in_sec": 2.1, "timeline_out_sec": 5.0, "timeline_in_frame": 63, "timeline_out_frame": 150, "duration_sec": 2.9, "cut_event_id": "ev_2", "cut_event_type": "sentence_start", "cut_event_frame": 63},
            ],
        })
        write_json(pdir_s6 / "05_subtitles.json", {"template_id": "style_01", "entries": []})
        pkg = S6.run_step6(pdir_s6, style_id="style_01")
        self.assertTrue(pkg["sfx_cues"], "style_01 应生成非空 sfx_cues")
        for cue in pkg["sfx_cues"]:
            self.assertIn("file_start_sec", cue)
            self.assertIn("trim_head_sec", cue)
            self.assertLessEqual(abs(cue["onset_time_sec"] - cue["time_sec"]), 0.005)
        sfx_arr, _ = load_stereo_wav_np(pdir_s6 / "06_sfx_track.wav")
        mix_s6 = bed_s6 + sfx_arr[:n_s6]
        save_stereo_wav_np(pdir_s6 / "mix_s6.wav", mix_s6, SR)
        subprocess.run([
            ffmpeg_bin, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=160x160:r=30:d={dur_s6}",
            "-i", str(pdir_s6 / "mix_s6.wav"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-shortest", str(pdir_s6 / "s6.mp4"),
        ], check=True)
        subprocess.run([
            ffmpeg_bin, "-y", "-v", "error",
            "-i", str(pdir_s6 / "s6.mp4"), "-vn", "-ac", "2", "-ar", str(SR), "-acodec", "pcm_s16le", str(pdir_s6 / "s6_dec.wav"),
        ], check=True)
        dec_s6, _ = IV.read_wav_as_48k_stereo(pdir_s6 / "s6_dec.wav", target_sr=SR)
        bb_res = IV.verify_sfx_in_window_blackbox({"audio_48k": dec_s6, "sr": SR}, pdir_s6)
        self.assertEqual(bb_res["status"], "PASS", bb_res)
        self.assertLessEqual(bb_res["median_onset_err_ms"], 5.0, bb_res)

        # HyperFrames 导出应遵循 file_start_sec 与 trim_head_sec
        hf_dir = pdir_s6 / "hf_draft"
        (hf_dir / "media" / "audio").mkdir(parents=True)
        ae_s6 = json.loads((pdir_s6 / "03_audio_events.json").read_text(encoding="utf-8"))
        clips_html, _ = EH._build_audio_clips(pdir_s6, hf_dir, ae_s6, pkg, {}, dur_s6)
        sfx_tags = [c for c in clips_html if 'id="audio-sfx-' in c]
        self.assertEqual(len(sfx_tags), len(pkg["sfx_cues"]))
        first_cue = sorted(pkg["sfx_cues"], key=lambda c: c["file_start_sec"])[0]
        self.assertIn(f'data-start="{first_cue["file_start_sec"]:.4f}"', sfx_tags[0])
        self.assertIn(f'data-media-start="{first_cue["file_start_sec"]:.4f}"', sfx_tags[0])

    # ── Iter 5 Issue #3: step4_build_edl code_scene 免扣 handle、禁止高语义分绕过倒带/短缺分档、耗尽池补卡 ──
    def test_b2_step4_code_scene_no_handle_and_strict_no_rewind_no_shortfall(self) -> None:
        import clip_boundary_audit as CBA
        import step4_build_edl as S4

        pdir = self.root / "edl_code_scene"
        pdir.mkdir()
        cs1 = pdir / "code_scene_01.mp4"
        cs2 = pdir / "code_scene_02.mp4"
        _make_mp4(cs1, dur=4.2)
        _make_mp4(cs2, dur=4.2)

        # 1) source_is_code_scene 免除实拍 handle 扣减，4.15s 镜头可完整使用 [0.0, 4.15]；
        #    且即使 cs1 剩余不足/将倒带且语义分远高于 cs2（> 6.0），pick_best_broll 也绝不可绕过 Tier 1 选回 cs1
        write_json(pdir / "01_manifest.json", {
            "items": [
                {
                    "id": "cs_01",
                    "role": "b_roll",
                    "source_is_code_scene": True,
                    "video_grade": "usable",
                    "filename": "code_scene_01.mp4",
                    "normalized_mp4": str(cs1),
                    "duration_sec": 4.2,
                    "sharpness_score": 85.0,
                    "stability_score": 1.0,
                    "description": "异步协程事件循环调度与任务队列对比演示",
                    "scene_tags_zh": ["异步协程", "事件循环", "任务调度"],
                },
                {
                    "id": "cs_02",
                    "role": "b_roll",
                    "source_is_code_scene": True,
                    "video_grade": "usable",
                    "filename": "code_scene_02.mp4",
                    "normalized_mp4": str(cs2),
                    "duration_sec": 4.2,
                    "sharpness_score": 85.0,
                    "stability_score": 1.0,
                    "description": "普通流程界面演示",
                    "scene_tags_zh": ["流程"],
                },
            ]
        })
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 8.0,
            "locked_duration_frames": 240,
            "sentences": [
                {"id": "s1", "text": "先看异步协程事件循环如何调度任务队列", "start_sec": 0.0, "end_sec": 4.15, "keywords": ["异步协程", "事件循环"]},
                {"id": "s2", "text": "再看异步协程事件循环为何避免阻塞", "start_sec": 4.15, "end_sec": 8.0, "keywords": ["异步协程", "事件循环"]},
            ],
            "events": [
                {"id": "ev_1", "type": "sentence_start", "time_sec": 0.0, "frame": 0, "sentence_id": "s1"},
                {"id": "ev_2", "type": "sentence_start", "time_sec": 4.15, "frame": 124, "sentence_id": "s2"},
            ],
        })
        edl = S4.run_step4(pdir, track="creator", prefer_broll_only=True, style_id="style_01", j_cut_frames=0)
        clips = edl["clips"]
        self.assertGreaterEqual(len(clips), 2)
        c0 = clips[0]
        self.assertEqual(c0["media_path"], str(cs1))
        self.assertAlmostEqual(c0["source_in_sec"], 0.0, places=3)
        self.assertGreaterEqual(c0["source_out_sec"] - c0["source_in_sec"], c0["duration_sec"] - 0.08)

        # 验证无同源倒带、无 shortfall > 0.08、无 speed < 1.0 慢放掩盖
        last_out = {}
        for c in clips:
            self.assertGreaterEqual(float(c.get("speed") or 1.0), 1.0 - 1e-6)
            if c.get("track_role") != "code_broll":
                mp = str(c["media_path"])
                if mp in last_out:
                    self.assertGreaterEqual(float(c["source_in_sec"]), last_out[mp] - 0.08, clips)
                last_out[mp] = max(last_out.get(mp, 0.0), float(c["source_out_sec"]))
            shortfall = float(c["duration_sec"]) - (float(c["source_out_sec"]) - float(c["source_in_sec"]))
            self.assertLessEqual(shortfall, 0.08 + 1e-6, c)

        # 2) Run 2 模拟 00_excluded_shots.json 标废 cs1 [1.0, 4.2] 并标废 cs2 整条 -> 必须补生成 code_broll 卡，绝不倒带或冻帧
        write_json(pdir / "00_excluded_shots.json", {
            "rules": [
                {"filename": "code_scene_01.mp4", "window": {"start_sec": 1.0, "end_sec": 4.2}},
                {"filename": "code_scene_02.mp4", "full_clip": True},
            ]
        })
        edl_ex = S4.run_step4(pdir, track="creator", prefer_broll_only=True, style_id="style_01", j_cut_frames=0)
        ex_clips = edl_ex["clips"]
        self.assertTrue(any(c.get("track_role") == "code_broll" for c in ex_clips), ex_clips)
        for c in ex_clips:
            self.assertGreaterEqual(float(c.get("speed") or 1.0), 1.0 - 1e-6)
            shortfall = float(c["duration_sec"]) - (float(c["source_out_sec"]) - float(c["source_in_sec"]))
            self.assertLessEqual(shortfall, 0.08 + 1e-6, c)
            if Path(str(c["media_path"])).name == "code_scene_01.mp4":
                self.assertLessEqual(float(c["source_out_sec"]), 1.0 + 1e-6)

        audit = CBA.audit_edl_cut_boundaries(str(cs1), edl_ex)
        self.assertEqual(audit.get("freeze_tail_clips") or [], [], audit)

    def test_first_3s_changes_follows_edit_grammar_opening_cuts(self) -> None:
        """first_3s_changes 须跟随风格白盒 edit_grammar 开场刀数真值（无 style_id 时回落 EDIT_PROFILES）。"""
        pdir = self.root / "opening_cuts_grammar"
        mp4 = self._seed_minimal_pipeline(pdir, dur=4.0)
        evt_frames = {"e1": 24, "e2": 48, "e3": 72}
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 4.0,
            "locked_duration_frames": 120,
            "sentences": [{"id": "s1", "text": "今天实拍给你讲清楚关键细节", "start_sec": 0.1, "end_sec": 3.8}],
            "events": [
                {"id": eid, "type": "sentence_start", "time_sec": round(fr / 30.0, 4), "frame": fr}
                for eid, fr in evt_frames.items()
            ],
        })

        def _check_first3(style_id: str | None, cut_event_ids: list[str]) -> dict:
            pts = [0] + [evt_frames[eid] for eid in cut_event_ids] + [120]
            clips = []
            for idx in range(len(pts) - 1):
                f0, f1 = pts[idx], pts[idx + 1]
                clip = {
                    "clip_id": f"c{idx + 1}",
                    "media_path": str(mp4),
                    "track_role": "b_roll",
                    "source_in_sec": round(f0 / 30.0, 4),
                    "source_out_sec": round(f1 / 30.0, 4),
                    "timeline_in_frame": f0,
                    "timeline_out_frame": f1,
                    "timeline_in_sec": round(f0 / 30.0, 4),
                    "timeline_out_sec": round(f1 / 30.0, 4),
                    "duration_sec": round((f1 - f0) / 30.0, 4),
                }
                if idx > 0:
                    clip["cut_event_id"] = cut_event_ids[idx - 1]
                clips.append(clip)
            edl_payload = {
                "fps": 30,
                "edit_profile": "talking",
                "total_duration_sec": 4.0,
                "total_frames": 120,
                "clips": clips,
            }
            if style_id:
                edl_payload["style_id"] = style_id
            write_json(pdir / "04_edl.json", edl_payload)
            with patch.object(IV, "run_blackbox_verification", return_value={"checks": []}):
                rep = QA.inspect_video(pdir, mp4, export_mode="mp4")
            return next(c for c in rep["checks"] if c["id"] == "first_3s_changes")

        # 1) style_13（白盒真值 cuts_in_first_3s=1）：1 刀 PASS、0 刀 FAIL
        c13_ok = _check_first3("style_13", ["e1"])
        self.assertEqual(c13_ok["status"], "PASS", c13_ok)
        self.assertIn("≥ 1 次", c13_ok["threshold"])
        c13_fail = _check_first3("style_13", [])
        self.assertEqual(c13_fail["status"], "FAIL", c13_fail)

        # 2) style_21（白盒真值 cuts_in_first_3s=3）：2 刀严拒 FAIL、3 刀 PASS
        c21_fail = _check_first3("style_21", ["e1", "e2"])
        self.assertEqual(c21_fail["status"], "FAIL", c21_fail)
        self.assertIn("≥ 3 次", c21_fail["threshold"])
        c21_ok = _check_first3("style_21", ["e1", "e2", "e3"])
        self.assertEqual(c21_ok["status"], "PASS", c21_ok)

        # 3) 无 style_id 时仍沿用 EDIT_PROFILES["talking"]["opening_cuts"] = 2
        cdef_fail = _check_first3(None, ["e1"])
        self.assertEqual(cdef_fail["status"], "FAIL", cdef_fail)
        self.assertIn("≥ 2 次", cdef_fail["threshold"])
        cdef_ok = _check_first3(None, ["e1", "e2"])
        self.assertEqual(cdef_ok["status"], "PASS", cdef_ok)


if __name__ == "__main__":
    unittest.main()
