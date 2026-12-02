#!/usr/bin/env python3
"""Opuscar Wave 1 · 物理建模乐器与物质拟音引擎全面单元测试。"""

from __future__ import annotations

import importlib
import json
import math
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common as C  # noqa: E402
import opuscar_audio  # noqa: E402
from opuscar_audio import HAS_NUMBA, pluck as P, sfx as S  # noqa: E402
import physical_audio_engine as PAE  # noqa: E402


EXPECTED_PLUCK_PRESETS = (
    "guqin",
    "pipa",
    "shamisen",
    "koto",
    "banjo",
    "acoustic_guitar",
    "nylon_guitar",
    "upright_bass_pizz",
    "harp",
    "kalimba",
    "music_box",
)

EXPECTED_MATERIAL_CUES = {
    "ink_wash_paper": ("ink_drop", "brush_sweep", "seal_stamp", "paper_turn"),
    "risograph_print": ("roller_sweep", "paper_feed", "plate_snap"),
    "blueprint_draft": ("pencil_draw", "ruler_tap", "dial_tick"),
    "archive_lighttable": ("lightbox_click", "slide_advance", "page_flip"),
    "watercolor_journal": ("water_dip", "paper_fold", "wash_stroke"),
    "crt_phosphor": ("crt_power", "tape_latch", "scan_blip"),
}

EXPECTED_MATERIAL_INSTRUMENTS = {
    "ink_wash_paper": ("guqin", "pipa"),
    "risograph_print": ("acoustic_guitar", "kalimba"),
    "blueprint_draft": ("music_box", "upright_bass_pizz"),
    "archive_lighttable": ("upright_bass_pizz", "harp"),
    "watercolor_journal": ("nylon_guitar", "harp"),
    "crt_phosphor": ("shamisen", "kalimba"),
}


def _rms_db(arr: np.ndarray) -> float:
    x = np.asarray(arr, dtype=np.float64)
    val = float(np.sqrt(np.mean(x * x) + 1e-18))
    return 20.0 * math.log10(max(val, 1e-9))


def _make_synthetic_voice_wav(wav_path: Path, dur_sec: float = 8.0, sr: int = 48000) -> Path:
    """构造带语段呼吸停顿的合成语音测试信号（多谐波共振峰 + 自然句间停顿）。"""
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float64) / sr
    # 模拟自然基频起伏（135~185 Hz）与多共振峰人声频谱
    f0 = 155.0 + 18.0 * np.sin(2.0 * np.pi * 0.7 * t)
    ph = 2.0 * np.pi * np.cumsum(f0) / sr
    sig = (
        0.55 * np.sin(ph)
        + 0.35 * np.sin(2.0 * ph)
        + 0.22 * np.sin(3.0 * ph)
        + 0.14 * np.sin(5.0 * ph)
        + 0.08 * np.sin(7.0 * ph)
    )
    # 模拟 3 段口播语句（留出 3.2..4.4s 与末尾停顿）
    env = np.zeros(n, dtype=np.float64)
    for a, b in ((0.3, 3.0), (4.6, 7.2)):
        i0, i1 = int(a * sr), min(n, int(b * sr))
        seg_t = np.linspace(0.0, 1.0, max(1, i1 - i0))
        syll = 0.55 + 0.45 * np.abs(np.sin(2.0 * np.pi * 3.8 * (b - a) * seg_t))
        fade = np.minimum(1.0, seg_t * 15.0) * np.minimum(1.0, (1.0 - seg_t) * 15.0)
        env[i0:i1] = syll * fade
    voice = (sig * env * 0.32).astype(np.float32)
    C.write_wav_48k_stereo(wav_path, voice, sr)
    return wav_path


class TestOpuscarAudioKernel(unittest.TestCase):
    """验证 MIT 物理音频内核（sfx.py + pluck.py）与无 numba 降级鲁棒性。"""

    def test_mit_headers_exports_and_hygiene(self) -> None:
        self.assertIs(opuscar_audio.sfx, S)
        self.assertIs(opuscar_audio.pluck, P)
        self.assertIsInstance(HAS_NUMBA, bool)

        owned_files = [
            SCRIPTS_DIR / "opuscar_audio" / "__init__.py",
            SCRIPTS_DIR / "opuscar_audio" / "sfx.py",
            SCRIPTS_DIR / "opuscar_audio" / "pluck.py",
            SCRIPTS_DIR / "physical_audio_engine.py",
            REPO_ROOT / "tests" / "test_opuscar_p1_physical_audio.py",
        ]
        private_prefix = "/" + "Users/"
        torch_imp_1 = "import " + "torch"
        torch_imp_2 = "from " + "torch"
        for fp in owned_files:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(private_prefix, txt, f"{fp} 严禁包含个人家目录绝对路径")
            self.assertNotIn(torch_imp_1, txt, f"{fp} 严禁引入 PyTorch")
            self.assertNotIn(torch_imp_2, txt, f"{fp} 严禁引入 PyTorch")

        for mit_file in (SCRIPTS_DIR / "opuscar_audio" / "sfx.py", SCRIPTS_DIR / "opuscar_audio" / "pluck.py"):
            head = mit_file.read_text(encoding="utf-8")[:1200]
            self.assertIn("SPDX-License-Identifier: MIT", head)
            self.assertIn("SecondFirst Pty Ltd, trading as LemoLab", head)
            self.assertIn("Permission is hereby granted, free of charge", head)

    def test_all_15_sfx_primitives_and_tools(self) -> None:
        S.seed(7)
        samples = [
            S.click(),
            S.clack(),
            S.crash(),
            S.whoosh(0.28),
            S.creak(),
            S.thump(),
            S.step(),
            S.ding(),
            S.pop(),
            S.quindar(),
            S.rumble(0.4),
            S.ignite(),
            S.roar(0.4),
            S.heartbeat(),
            S.radio(S.pop()),
        ]
        for idx, arr in enumerate(samples):
            self.assertGreater(len(arr), 100, f"sfx primitive #{idx} 太短")
            self.assertTrue(np.all(np.isfinite(arr)), f"sfx primitive #{idx} 存在 NaN/Inf")
            self.assertGreater(float(np.max(np.abs(arr))), 0.05, f"sfx primitive #{idx} 静音")

        # 核心工具链检查
        br = S.brown(0.2)
        self.assertTrue(np.all(np.isfinite(S.bp(br, 200, 2000))))
        self.assertTrue(np.all(np.isfinite(S.lp(br, 1000))))
        self.assertTrue(np.all(np.isfinite(S.hp(br, 200))))
        self.assertTrue(np.all(np.isfinite(S.compress(br))))
        self.assertTrue(np.all(np.isfinite(S.limit(br, ceil=0.8))))
        buf = np.zeros((S.SR, 2), dtype=np.float64)
        S.add(buf, S.click(), 0.1, gain=0.8, pan=-0.3)
        self.assertGreater(float(np.max(np.abs(buf))), 0.1)

    def test_all_11_pluck_presets_and_expressions(self) -> None:
        self.assertEqual(tuple(P.PRESETS.keys()), EXPECTED_PLUCK_PRESETS)
        P.seed(11)
        pitches = {
            "guqin": "D3",
            "pipa": "E4",
            "shamisen": "C4",
            "koto": "G4",
            "banjo": "D4",
            "acoustic_guitar": "E3",
            "nylon_guitar": "A3",
            "upright_bass_pizz": "E2",
            "harp": "C4",
            "kalimba": "G4",
            "music_box": "C5",
        }
        for preset in EXPECTED_PLUCK_PRESETS:
            y = P.pluck(preset, pitches[preset], dur=0.35, vel=0.75)
            self.assertEqual(y.dtype, np.float32, f"{preset} 必须返回 float32")
            self.assertGreater(len(y), int(0.30 * P.SR), f"{preset} 长度不足")
            self.assertTrue(np.all(np.isfinite(y)), f"{preset} 包含 NaN/Inf")
            rms = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)))
            pk = float(np.max(np.abs(y)))
            self.assertGreater(rms, 0.004, f"{preset} 过静 rms={rms}")
            self.assertLessEqual(pk, 0.91, f"{preset} 峰值越界 pk={pk}")

        # 特殊技法：古琴滑音吟猱 / 古琴泛音 / 琵琶轮指 / 扫弦 strum
        y_bend = P.pluck("guqin", "D3", dur=0.5, vel=0.7, bend=[(0.1, 0), (0.35, 2)], vib=(5, 0.2, 0.3))
        y_harm = P.pluck("guqin", "A4", dur=0.5, harmonic=True)
        y_trem = P.pluck("pipa", "E4", dur=0.45, trem=14)
        y_strum = P.strum("acoustic_guitar", ["G3", "B3", "D4"], dur=0.4, vel=0.7)
        for tag, arr in (("bend", y_bend), ("harm", y_harm), ("trem", y_trem), ("strum", y_strum)):
            self.assertTrue(np.all(np.isfinite(arr)), f"{tag} 含 NaN/Inf")
            self.assertGreater(float(np.max(np.abs(arr))), 0.05, f"{tag} 静音")

    def test_no_numba_graceful_fallback_runtime_and_cold_import(self) -> None:
        # 1) 波导核心数值一致性：纯 Python/NumPy 回退与 Numba JIT 一致
        rng = np.random.default_rng(42)
        n = 4096
        exc = np.zeros(n, dtype=np.float64)
        exc[:240] = rng.standard_normal(240) * 0.4
        D = np.full(n, 220.5, dtype=np.float64)
        y_py = P._loop_py(exc, D, 0.995, 0.25, -0.1, 2, 0.4, 0.18)
        self.assertTrue(np.all(np.isfinite(y_py)))
        self.assertGreater(float(np.max(np.abs(y_py))), 0.05)
        if P._loop_jit is not None:
            y_jit = P._loop_jit(exc, D, 0.995, 0.25, -0.1, 2, 0.4, 0.18)
            max_diff = float(np.max(np.abs(y_py - y_jit)))
            self.assertLess(max_diff, 1e-5, f"_loop_py 与 _loop_jit 数值偏差过大: {max_diff}")

        # 2) 运行时禁用 numba：降级成功、仅触发一次告警、零崩溃
        orig_has_internal = P._HAS_NUMBA
        orig_has_public = P.HAS_NUMBA
        orig_warned = P._FALLBACK_WARNED
        try:
            P._HAS_NUMBA = False
            P.HAS_NUMBA = False
            P._FALLBACK_WARNED = False
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                P.seed(19)
                a1 = P.pluck("guqin", "D3", dur=0.18, vel=0.7)
                a2 = P.pluck("shamisen", "C4", dur=0.18, vel=0.7)
            rt_warns = [w for w in caught if issubclass(w.category, RuntimeWarning)]
            self.assertEqual(len(rt_warns), 1, f"无 numba 回退应仅警告一次，实得 {len(rt_warns)}")
            for arr in (a1, a2):
                self.assertTrue(np.all(np.isfinite(arr)))
                self.assertGreater(float(np.max(np.abs(arr))), 0.05)
        finally:
            P._HAS_NUMBA = orig_has_internal
            P.HAS_NUMBA = orig_has_public
            P._FALLBACK_WARNED = orig_warned

        # 3) 冷启动无 numba 模块导入（在干净子进程中阻断 numba）：绝不抛出 ImportError
        code = (
            "import sys, warnings; "
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
            "sys.modules['numba'] = None; "
            "from opuscar_audio import pluck, HAS_NUMBA; "
            "assert HAS_NUMBA is False, HAS_NUMBA; "
            "assert pluck._HAS_NUMBA is False; "
            "warnings.simplefilter('ignore'); "
            "y = pluck.pluck('guqin', 'D3', dur=0.12, vel=0.7); "
            "assert y.shape[0] > 4000 and float(abs(y).max()) > 0.05; "
            "print('FALLBACK_OK')"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertIn("FALLBACK_OK", res.stdout)


class TestPhysicalAudioEngine(unittest.TestCase):
    """验证 6 套材质配方、拟音、配乐、事件对齐、Silence Drop 与真峰安全母带。"""

    def test_material_normalization_and_legacy_presets(self) -> None:
        self.assertEqual(PAE.CANONICAL_MATERIALS, tuple(EXPECTED_MATERIAL_CUES.keys()))
        # 6 大内置材质直通
        for mat in PAE.CANONICAL_MATERIALS:
            self.assertEqual(PAE.normalize_material_id(mat), mat)
            self.assertEqual(PAE.normalize_material_id(mat.replace("_", "-")), mat)

        # 7 个历史 OPUS_PRESET_IDS 全部自动映射至 6 大物理材质
        legacy_expected = {
            "ink_wash": "ink_wash_paper",
            "blueprint": "blueprint_draft",
            "sketchnote": "watercolor_journal",
            "swiss_motion": "risograph_print",
            "briefing_board": "archive_lighttable",
            "archive_lighttable": "archive_lighttable",
            "dataviz_card": "crt_phosphor",
        }
        for legacy_id, canonical in legacy_expected.items():
            self.assertEqual(PAE.normalize_material_id(legacy_id), canonical)

        # 验证每套配方的拟音清单与物理乐器配置
        for mat, cues in EXPECTED_MATERIAL_CUES.items():
            rec = PAE.MATERIAL_SOUND_RECIPES[mat]
            self.assertEqual(tuple(rec["foley_cues"]), cues)
            inst_pair = (rec["instruments"]["lead"], rec["instruments"]["accent"])
            self.assertEqual(inst_pair, EXPECTED_MATERIAL_INSTRUMENTS[mat])

    def test_all_6_materials_foley_cues_and_musical_cues(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_pae_cues_") as td:
            td_p = Path(td)
            for mat, cues in EXPECTED_MATERIAL_CUES.items():
                for idx, cue in enumerate(cues):
                    out_wav = td_p / f"{mat}_{cue}.wav" if idx == 0 else None
                    arr = PAE.render_foley_cue(mat, cue, out_wav=out_wav, intensity=0.95, seed=7 + idx)
                    self.assertEqual(arr.dtype, np.float32)
                    self.assertEqual(arr.ndim, 1)
                    self.assertGreater(len(arr), int(0.05 * PAE.SR), f"{mat}/{cue} 太短")
                    self.assertTrue(np.all(np.isfinite(arr)), f"{mat}/{cue} 含 NaN/Inf")
                    self.assertGreater(float(np.max(np.abs(arr))), 0.10, f"{mat}/{cue} 过静")
                    if out_wav is not None:
                        self.assertTrue(out_wav.is_file() and out_wav.stat().st_size > 1000)

                # 物理建模有机配乐层（3.0s 轻量快速验证）
                music = PAE.compose_musical_cue(mat, duration_sec=3.0, seed=11)
                self.assertEqual(music.dtype, np.float32)
                self.assertEqual(music.shape, (int(3.0 * PAE.SR), 2))
                self.assertTrue(np.all(np.isfinite(music)), f"{mat} music 含 NaN/Inf")
                self.assertGreater(float(np.max(np.abs(music))), 0.08, f"{mat} music 静音")
                self.assertLessEqual(float(np.max(np.abs(music))), 0.90, f"{mat} music 削波")

    def test_synthesize_soundscape_event_timing_jcut_and_silence_drop(self) -> None:
        events_payload = {
            "dur": 9.0,
            "meta": {"compositorId": "ink_wash_paper", "surfaceTone": "paper", "cadenceFps": 12},
            "events": [
                {"t": 1.20, "type": "impact", "intensity": 1.0, "pan": -0.1},
                {"t": 2.80, "type": "transition", "intensity": 1.0, "pan": 0.0},
                {"t": 4.20, "t1": 5.60, "type": "silence", "reason": "dramatic_breath"},
                {"t": 6.80, "type": "stamp", "intensity": 1.0, "pan": 0.15},
            ],
        }
        with tempfile.TemporaryDirectory(prefix="test_pae_sc_") as td:
            td_p = Path(td)
            ev_json = td_p / "events.json"
            ev_json.write_text(json.dumps(events_payload, ensure_ascii=False), encoding="utf-8")

            manifest = PAE.synthesize_soundscape(
                events=ev_json,
                material_id="ink_wash",  # 测试历史别名兼容
                duration_sec=9.0,
                out_dir=td_p / "out",
                sr=PAE.SR,
                enable_music=True,
                j_cut_sec=0.18,
                seed=11,
            )
            self.assertEqual(manifest["material_id"], "ink_wash_paper")
            self.assertEqual(len(manifest["events_placed"]), 3)
            self.assertEqual(len(manifest["silence_windows"]), 1)
            self.assertIsInstance(manifest["credits"], list)

            for key in ("ambience", "foley", "music", "soundscape_mix", "manifest"):
                p = Path(manifest["files"][key])
                self.assertTrue(p.is_file() and p.stat().st_size > 100, f"缺少输出 {key}: {p}")

            foley, sr_f = C.read_wav_as_48k_stereo(Path(manifest["files"]["foley"]))
            music, _ = C.read_wav_as_48k_stereo(Path(manifest["files"]["music"]))
            amb, _ = C.read_wav_as_48k_stereo(Path(manifest["files"]["ambience"]))
            self.assertEqual(sr_f, 48000)

            # 1) 验证 foley 峰值精准命中每个事件时刻（误差 < 20ms）
            foley_mono = np.max(np.abs(foley), axis=1)
            for ev_t, ev_type in ((1.20, "impact"), (2.80, "transition"), (6.80, "stamp")):
                w0 = max(0, int((ev_t - 0.25) * sr_f))
                w1 = min(len(foley_mono), int((ev_t + 0.25) * sr_f))
                seg = foley_mono[w0:w1]
                pk_val = float(np.max(seg))
                self.assertGreater(pk_val, 0.15, f"{ev_type} @ {ev_t}s 拟音能量过弱")
                peak_t = (w0 + int(np.argmax(seg))) / sr_f
                err_ms = abs(peak_t - ev_t) * 1000.0
                self.assertLess(
                    err_ms,
                    20.0,
                    f"{ev_type} @ {ev_t}s 拟音峰值偏移 {err_ms:.2f}ms >= 20ms (peak_t={peak_t:.4f}s)",
                )

            # 验证 transition 具备真实 J-cut 声先入画（[2.62s, 2.75s] 切点前已有明显扫纸声）
            pre_j0, pre_j1 = int(2.63 * sr_f), int(2.76 * sr_f)
            self.assertGreater(float(np.max(foley_mono[pre_j0:pre_j1])), 0.04, "transition 未生效 J-cut 声先入画")

            # 2) 验证 silence 窗口 [4.20, 5.60] 内 music + ambience RMS 真实下降 >= 25 dB
            bed = music + amb
            sil_i0, sil_i1 = int(4.22 * sr_f), int(5.58 * sr_f)
            act_pre = bed[int(0.40 * sr_f):int(3.90 * sr_f)]
            act_post = bed[int(5.90 * sr_f):int(8.50 * sr_f)]
            active_bed = np.concatenate([act_pre, act_post], axis=0)

            active_db = _rms_db(active_bed)
            silent_db = _rms_db(bed[sil_i0:sil_i1])
            drop_db = active_db - silent_db
            self.assertGreaterEqual(
                drop_db,
                25.0,
                f"silence 窗口 music+ambience RMS 下降仅 {drop_db:.2f} dB (< 25 dB; active={active_db:.1f}, silent={silent_db:.1f})",
            )
            # 确认 ambience 本身也同步静音呼吸
            amb_drop_db = _rms_db(amb[int(0.40 * sr_f):int(3.90 * sr_f)]) - _rms_db(amb[sil_i0:sil_i1])
            self.assertGreaterEqual(amb_drop_db, 25.0, f"ambience silence 下降不足: {amb_drop_db:.2f} dB")

    def test_master_audio_true_peak_safe_unvoiced_voiced_and_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_pae_master_") as td:
            td_p = Path(td)
            events = [
                {"t": 1.0, "type": "impact", "intensity": 1.0},
                {"t": 3.5, "type": "transition", "intensity": 1.0},
                {"t": 6.0, "type": "stamp", "intensity": 1.0},
            ]
            sc = PAE.synthesize_soundscape(
                events=events,
                material_id="risograph_print",
                duration_sec=8.0,
                out_dir=td_p / "sc",
                enable_music=True,
                seed=17,
            )

            # Case A: 无人声纯物理音景 -> WAV + M4A 实测 ebur128 双达标
            wav_a = td_p / "master_unvoiced.wav"
            m4a_a = td_p / "master_unvoiced.m4a"
            res_a = PAE.master_audio_true_peak_safe(
                out_wav=wav_a,
                out_m4a=m4a_a,
                music_wav=sc["files"]["music"],
                foley_wav=sc["files"]["foley"],
                ambience_wav=sc["files"]["ambience"],
                target_lufs=-14.0,
                max_dbtp=-0.5,
            )
            self.assertTrue(res_a["passed"], f"无人声母带未达标: {res_a}")
            for label, fp in (("unvoiced_wav", wav_a), ("unvoiced_m4a", m4a_a)):
                m = C.measure_lufs_ebur128(fp)
                self.assertGreaterEqual(m["integrated_lufs"], -15.5, f"{label} LUFS 偏低: {m}")
                self.assertLessEqual(m["integrated_lufs"], -12.5, f"{label} LUFS 偏高: {m}")
                self.assertLessEqual(m["true_peak_dbtp"], -0.5, f"{label} 真峰超标: {m}")

            # Case B: 有人声四分轨混合 -> WAV + M4A 实测 ebur128 双达标
            voice_wav = _make_synthetic_voice_wav(td_p / "voice.wav", dur_sec=8.0)
            wav_b = td_p / "master_voiced.wav"
            m4a_b = td_p / "master_voiced.m4a"
            res_b = PAE.master_audio_true_peak_safe(
                out_wav=wav_b,
                out_m4a=m4a_b,
                voice_wav=voice_wav,
                music_wav=sc["files"]["music"],
                foley_wav=sc["files"]["foley"],
                ambience_wav=sc["files"]["ambience"],
                target_lufs=-14.0,
                max_dbtp=-0.5,
            )
            self.assertTrue(res_b["passed"], f"有人声母带未达标: {res_b}")
            for label, fp in (("voiced_wav", wav_b), ("voiced_m4a", m4a_b)):
                m = C.measure_lufs_ebur128(fp)
                self.assertGreaterEqual(m["integrated_lufs"], -15.5, f"{label} LUFS 偏低: {m}")
                self.assertLessEqual(m["integrated_lufs"], -12.5, f"{label} LUFS 偏高: {m}")
                self.assertLessEqual(m["true_peak_dbtp"], -0.5, f"{label} 真峰超标: {m}")

            # Case C: 触发真峰超标重压回路（首轮模拟 AAC 真峰回抬至 -0.15 dBTP，验证自动调低 ceiling
            # 从原始未压缩 WAV 重压并由真实 FFmpeg ebur128 实测回落 <= -0.5 dBTP）
            wav_c = td_p / "master_retry.wav"
            m4a_c = td_p / "master_retry.m4a"
            real_measure = PAE.measure_lufs_ebur128
            m4a_checks = {"count": 0}

            def _sim_first_aac_overshoot(media_path: Path, raise_on_error: bool = True):
                res_m = real_measure(media_path, raise_on_error=raise_on_error)
                if Path(media_path).suffix.lower() == ".m4a":
                    m4a_checks["count"] += 1
                    if m4a_checks["count"] == 1:
                        res_m = dict(res_m)
                        res_m["true_peak_dbtp"] = -0.15
                return res_m

            with mock.patch.object(PAE, "measure_lufs_ebur128", side_effect=_sim_first_aac_overshoot):
                res_c = PAE.master_audio_true_peak_safe(
                    out_wav=wav_c,
                    out_m4a=m4a_c,
                    voice_wav=voice_wav,
                    music_wav=sc["files"]["music"],
                    foley_wav=sc["files"]["foley"],
                    ambience_wav=sc["files"]["ambience"],
                    target_lufs=-14.0,
                    max_dbtp=-0.5,
                )
            self.assertTrue(res_c["passed"], f"重压回路未达标: {res_c}")
            self.assertEqual(res_c["attempts"], 2, f"应精确触发第 2 轮重压: {res_c}")
            self.assertLess(res_c["limiter_ceiling_db"], -1.6, f"重压应调低 ceiling: {res_c}")
            for label, fp in (("retry_wav", wav_c), ("retry_m4a", m4a_c)):
                m = C.measure_lufs_ebur128(fp)
                self.assertGreaterEqual(m["integrated_lufs"], -15.5, f"{label} LUFS 偏低: {m}")
                self.assertLessEqual(m["integrated_lufs"], -12.5, f"{label} LUFS 偏高: {m}")
                self.assertLessEqual(m["true_peak_dbtp"], -0.5, f"{label} 真峰超标: {m}")

    def test_tier2_sampler_detection_credits_and_cli(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_pae_t2_") as td:
            td_p = Path(td)
            # 无采样库时 100% 离线回落 Tier 1
            info = PAE.detect_tier2_sampler(instruments_dir=td_p / "empty_dir")
            self.assertFalse(info["available"])
            self.assertEqual(info["tier"], "tier1_physical_offline")
            self.assertEqual(info["credits"], [])
            self.assertEqual(info["fallback_engine"], "opuscar_audio (pluck.py + sfx.py)")

            # CC-BY 署名规则钩子
            creds = PAE.get_tier2_sampler_credits(["piano", "drum_kit", "piano"])
            self.assertEqual(len(creds), 2)
            self.assertTrue(any("Salamander Grand Piano V3" in c and "CC BY 3.0" in c for c in creds))
            self.assertTrue(any("MuldjordKit" in c and "CC BY 4.0" in c for c in creds))

            # CLI --status 与全链路 --events + --master --json
            res_st = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "physical_audio_engine.py"), "--status"],
                capture_output=True,
                text=True,
                check=True,
            )
            st_obj = json.loads(res_st.stdout)
            self.assertEqual(len(st_obj["materials"]), 6)
            self.assertEqual(len(st_obj["pluck_presets"]), 11)
            self.assertEqual(st_obj["loudness_standard"]["target_lufs"], -14.0)
            self.assertEqual(st_obj["loudness_standard"]["max_dbtp"], -0.5)

            ev_p = td_p / "cli_events.json"
            ev_p.write_text(json.dumps([{"t": 0.8, "type": "impact"}, {"t": 2.2, "type": "transition"}]), encoding="utf-8")
            out_dir = td_p / "cli_out"
            out_m4a = out_dir / "master.m4a"
            res_cli = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "physical_audio_engine.py"),
                    "--events", str(ev_p),
                    "--material", "blueprint",
                    "--dur", "4.5",
                    "--out-dir", str(out_dir),
                    "--master",
                    "--out-m4a", str(out_m4a),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            cli_obj = json.loads(res_cli.stdout)
            self.assertEqual(cli_obj["soundscape"]["material_id"], "blueprint_draft")
            self.assertTrue(cli_obj["master"]["passed"])
            self.assertLessEqual(cli_obj["master"]["true_peak_dbtp"], -0.5)
            self.assertGreaterEqual(cli_obj["master"]["lufs"], -15.5)
            self.assertLessEqual(cli_obj["master"]["lufs"], -12.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
