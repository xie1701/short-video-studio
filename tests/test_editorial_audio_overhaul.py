#!/usr/bin/env python3
"""
V7 Editorial Audio & Mixing Overhaul Regression Suite
验证范围：
1. sfx_curator：CC0/商业授权过滤、48kHz Stereo 标准化、静音裁剪、5–9kHz 刺耳度测量与压制。
2. audio_diagnostics：procedural-audio 合成/变换、check_audio() 体检指标与 PNG 频谱图、无 pyloudnorm 时 FFmpeg 降级。
3. editorial_audio_catalog：6 套声学套系 + 4 套物理拟音家族解析（空目录优雅降级 + Mock 完整目录）。
4. step3_lock_audio：--audio-palette 选曲与 --keep-voice 100% 保留既有原声/时间轴并刷新许可清单 sha256。
5. sfx_policy & step6_packaging：editorial 锚点筛选（过滤 line/ab_cut/flower_exit/persistent_top_bar）、
   0.25s 开场防呆、0.80s 片尾禁声、4.5s 最小间隔、3–6 条控制、材质拟音不连击、--sfx-only 无损重编。
6. step8_mix_audio & independent_verifier & compliance_guard：
   editorial 250–4kHz 闪避 (SNR 13–14.5dB)、0.8s/1.5s 淡入淡出、宽频 <=1.6x 轻抬、-14.5±0.5 LUFS / <=-1.0 dBTP、
   BB-20 软拟音稳过、assets/audio_editorial 商业合规 PASS 且 local_assets 拦截保持严苛、隐私静态零泄漏。
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audio_diagnostics  # noqa: E402
import common  # noqa: E402
import compliance_guard  # noqa: E402
import editorial_audio_catalog  # noqa: E402
import element_rules  # noqa: E402
import independent_verifier  # noqa: E402
import sfx_curator  # noqa: E402
import sfx_policy  # noqa: E402
import step3_lock_audio  # noqa: E402
import step6_packaging  # noqa: E402
import step8_mix_audio  # noqa: E402


SR = 48000


def _sine_stereo(freq_hz: float, dur_sec: float, amp: float = 0.25, sr: int = SR) -> np.ndarray:
    t = np.arange(int(round(dur_sec * sr)), dtype=np.float32) / float(sr)
    sig = (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    return np.column_stack([sig, sig])


def _soft_foley_pulse(dur_sec: float = 0.28, center_hz: float = 950.0, amp: float = 0.22, sr: int = SR) -> np.ndarray:
    """生成温和木质感/纸拂感物理拟音脉冲（主能量位于 300–4kHz，非 6–8kHz 刺耳啸叫）。"""
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    env = np.sin(np.minimum(1.0, t / 0.015) * (math.pi * 0.5)) * np.exp(-t * 14.0)
    rng = np.random.default_rng(int(center_hz))
    body = (
        0.55 * np.sin(2.0 * math.pi * center_hz * t)
        + 0.30 * np.sin(2.0 * math.pi * (center_hz * 1.48) * t)
        + 0.15 * rng.normal(0.0, 0.35, size=n)
    )
    mono = (amp * env * body).astype(np.float32)
    return np.column_stack([mono, mono])


def _build_mock_editorial_assets(base_assets: Path) -> Path:
    """在临时目录中构造完整 mock 6 套配乐 + 4 套拟音家族 + catalog/licenses。"""
    ed_root = base_assets / "audio_editorial"
    bgm_dir = ed_root / "bgm"
    sfx_root = ed_root / "sfx"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    sfx_root.mkdir(parents=True, exist_ok=True)

    lic_assets = []
    catalog_palettes = {}
    for idx, pid in enumerate(editorial_audio_catalog.AUDIO_PALETTES):
        freq = 220.0 + idx * 35.0
        bgm_wav = bgm_dir / f"{pid}.wav"
        # 生成带温和和声的立体声 BGM（20s）
        t = np.arange(int(20.0 * SR), dtype=np.float32) / float(SR)
        pad = 0.12 * np.sin(2.0 * math.pi * freq * t) + 0.08 * np.sin(2.0 * math.pi * (freq * 1.5) * t)
        step3_lock_audio.save_stereo_wav_np(bgm_wav, np.column_stack([pad, pad * 0.96]).astype(np.float32), SR)
        beat_meta = bgm_wav.with_suffix(".json")
        beat_meta.write_text(json.dumps({
            "bpm": 96.0 + idx * 2,
            "beat_times_sec": [round(i * 0.6, 3) for i in range(32)],
            "downbeat_times_sec": [round(i * 2.4, 3) for i in range(8)],
        }), encoding="utf-8")
        catalog_palettes[pid] = {
            "bgm": f"bgm/{pid}.wav",
            "beat_meta": f"bgm/{pid}.json",
            "foley_family": editorial_audio_catalog.AUDIO_PALETTES[pid]["default_foley_family"],
        }
        lic_assets.append({
            "id": pid,
            "rel_path": f"bgm/{pid}.wav",
            "source": "Freesound CC0 Mock",
            "source_id": f"fs_{1000 + idx}",
            "license": "CC0-1.0",
            "commercial_ok": True,
        })

    catalog_families = {}
    for fidx, (fid, fspec) in enumerate(editorial_audio_catalog.FOLEY_FAMILIES.items()):
        fdir = sfx_root / fid
        fdir.mkdir(parents=True, exist_ok=True)
        files_map = {}
        for j, fname in enumerate(fspec["expected_files"]):
            fpath = fdir / fname
            foley = _soft_foley_pulse(0.28, center_hz=680.0 + fidx * 90.0 + j * 110.0, amp=0.25)
            step3_lock_audio.save_stereo_wav_np(fpath, foley, SR)
            files_map[Path(fname).stem] = f"sfx/{fid}/{fname}"
            lic_assets.append({
                "id": f"{fid}/{Path(fname).stem}",
                "rel_path": f"sfx/{fid}/{fname}",
                "source": "Mixkit Commercial Mock",
                "license": "Mixkit Free License",
                "commercial_ok": True,
            })
        catalog_families[fid] = {"files": files_map}

    (ed_root / "catalog.json").write_text(json.dumps({
        "version": 1,
        "palettes": catalog_palettes,
        "foley_families": catalog_families,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (ed_root / "licenses.json").write_text(json.dumps({
        "version": 1,
        "assets": lic_assets,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return ed_root


class TestSfxCurator(unittest.TestCase):
    def test_license_filtering_and_record_validation(self) -> None:
        self.assertTrue(sfx_curator.is_commercial_license("CC0-1.0"))
        self.assertTrue(sfx_curator.is_commercial_license("Mixkit Sound Effects Free License"))
        self.assertFalse(sfx_curator.is_commercial_license("CC-BY-NC-4.0"))
        self.assertFalse(sfx_curator.is_commercial_license("Sampling+"))

        cands = [
            {"id": "1", "source": "freesound", "title": "paper", "license": "CC0-1.0", "commercial_ok": True},
            {"id": "2", "source": "freesound", "title": "nc", "license": "CC-BY-NC-3.0"},
        ]
        kept = sfx_curator.filter_commercial_candidates(cands)
        self.assertEqual([c["id"] for c in kept], ["1"])

        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "paper.wav"
            step3_lock_audio.save_stereo_wav_np(wav_p, _soft_foley_pulse(0.25), SR)
            rec = sfx_curator.build_license_record(wav_p, source="freesound", license_name="CC0-1.0", source_id="42", root_dir=Path(td))
            ok, msg = sfx_curator.validate_commercial_license_entry(rec)
            self.assertTrue(ok, msg)

        bad_rec = {"rel_path": "x.wav", "source": "freesound", "license": "CC-BY-NC", "commercial_ok": False}
        ok_bad, _ = sfx_curator.validate_commercial_license_entry(bad_rec)
        self.assertFalse(ok_bad)

    def test_normalize_trim_and_harshness_taming(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            raw_p = td_p / "raw.wav"
            out_p = td_p / "norm.wav"
            # 构造前导 0.30s 静音 + 0.40s 刺耳 6.8kHz 啸叫(峰值 0.92 > -3dBFS) + 0.30s 尾静音
            pad = np.zeros((int(0.30 * SR), 2), dtype=np.float32)
            harsh = _sine_stereo(6800.0, 0.40, amp=0.92)
            arr = np.concatenate([pad, harsh, pad], axis=0)
            step3_lock_audio.save_stereo_wav_np(raw_p, arr, SR)

            info = sfx_curator.normalize_to_48k_stereo(raw_p, out_p, trim=True, peak_dbfs=-3.0)
            self.assertEqual(info["sample_rate"], 48000)
            self.assertEqual(info["channels"], 2)
            self.assertLess(info["duration_sec"], 0.65)
            self.assertAlmostEqual(info["peak_dbfs"], -3.0, delta=0.4)

            h_report = sfx_curator.measure_harshness_5_9k(out_p)
            self.assertTrue(h_report["is_harsh"])
            self.assertGreater(h_report["harsh_ratio"], 0.5)

            tamed = sfx_curator.tame_harshness_5_9k(step3_lock_audio.load_stereo_wav_np(out_p)[0], SR, cut_db=-8.0)
            h_after = sfx_curator.measure_harshness_5_9k(tamed, SR)
            self.assertLess(h_after["harsh_5_9k_db"], h_report["harsh_5_9k_db"] - 5.0)


class TestAudioDiagnostics(unittest.TestCase):
    def test_procedural_helpers_and_layouts(self) -> None:
        sw = audio_diagnostics.noise_sweep(0.8, 200.0, 3200.0, sr=SR)
        self.assertEqual(sw.shape, (int(0.8 * SR), 2))
        sd = audio_diagnostics.sub_drop(0.6, 120.0, 42.0, sr=SR)
        self.assertEqual(sd.shape[1], 2)
        rev = audio_diagnostics.reverse(sw)
        self.assertEqual(rev.ndim, 2)
        self.assertEqual(rev.shape[1], 2)
        self.assertGreater(rev.shape[0], 1000)
        self.assertLessEqual(rev.shape[0], sw.shape[0])
        fd = audio_diagnostics.fade(sw, fade_in=0.05, fade_out=0.05, sr=SR)
        self.assertAlmostEqual(float(np.max(np.abs(fd[0]))), 0.0, places=5)

        # 同时兼容 (2, N) channels-first 输入
        cf = fd.T.copy()
        cf_faded = audio_diagnostics.fade(cf, fade_in=0.05, fade_out=0.05, sr=SR)
        self.assertEqual(cf_faded.shape, cf.shape)
        self.assertIsInstance(audio_diagnostics.kweighted_db(cf, sr=SR), float)

    def test_check_audio_png_and_no_pyloudnorm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            wav_p = td_p / "diag.wav"
            png_p = td_p / "diag.png"
            sig = _sine_stereo(440.0, 2.0, amp=0.25)
            step3_lock_audio.save_stereo_wav_np(wav_p, sig, SR)

            rep = audio_diagnostics.check_audio(wav_p, bpm=120.0, png=png_p)
            self.assertTrue(png_p.is_file())
            self.assertGreater(png_p.stat().st_size, 1000)
            self.assertEqual(rep["clipped_samples"], 0)
            self.assertGreater(rep["lr_phase_corr"], 0.95)
            self.assertGreater(len(rep["beat_loudness_db"]), 2)
            self.assertLess(rep["integrated_lufs"], 0.0)

            # 无 pyloudnorm 时自动降级使用 FFmpeg ebur128
            with mock.patch.dict(sys.modules, {"pyloudnorm": None}):
                rep_fb = audio_diagnostics.check(wav_p)
                self.assertEqual(rep_fb["lufs_backend"], "ffmpeg_ebur128")
                self.assertLess(rep_fb["integrated_lufs"], 0.0)


class TestEditorialAudioCatalog(unittest.TestCase):
    def test_graceful_degradation_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_assets = Path(td)
            res_b = editorial_audio_catalog.resolve_palette_bgm("warmgold_acoustic", assets_dir=empty_assets)
            self.assertFalse(res_b["found"])
            self.assertIsNone(res_b["bgm_path"])

            res_s = editorial_audio_catalog.resolve_palette_sfx("warmgold_acoustic", opus_style="ink_wash", assets_dir=empty_assets)
            self.assertFalse(res_s["found"])
            self.assertEqual(res_s["family_id"], "ink_organic")
            self.assertEqual(res_s["files"], [])

            ver = editorial_audio_catalog.verify_editorial_catalog(assets_dir=empty_assets)
            self.assertFalse(ver["all_ready"])
            self.assertEqual(ver["palettes_ready"], 0)
            self.assertEqual(ver["families_ready"], 0)

    def test_mocked_catalog_resolves_6_palettes_and_4_families(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_assets = Path(td)
            _build_mock_editorial_assets(base_assets)
            ver = editorial_audio_catalog.verify_editorial_catalog(assets_dir=base_assets)
            self.assertTrue(ver["all_ready"])
            self.assertEqual(ver["palettes_ready"], 6)
            self.assertEqual(ver["families_ready"], 4)

            mapping = {
                "ink_wash": "ink_organic",
                "warm_editorial": "ink_organic",
                "blueprint": "craft_blueprint",
                "archive_lighttable": "craft_blueprint",
                "swiss_motion": "editorial_swiss",
                "briefing_board": "editorial_swiss",
                "dataviz_card": "editorial_swiss",
                "sketchnote": "warm_sketch",
            }
            for op, fam in mapping.items():
                r = editorial_audio_catalog.resolve_palette_sfx("editorial_clarity", opus_style=op, assets_dir=base_assets)
                self.assertTrue(r["found"])
                self.assertEqual(r["family_id"], fam)
                self.assertTrue(r["by_role"]["primary_card"])


class TestStep3KeepVoiceAndPalette(unittest.TestCase):
    def test_keep_voice_preserves_voice_and_updates_license_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mock_assets = td_p / "assets"
            _build_mock_editorial_assets(mock_assets)

            pipe = td_p / "pipeline"
            pipe.mkdir()
            voice_p = pipe / "03_locked_voice.wav"
            voice_arr = _sine_stereo(185.0, 6.0, amp=0.18)
            step3_lock_audio.save_stereo_wav_np(voice_p, voice_arr, SR)
            voice_sha_before = common.sha256_file(voice_p)
            voice_bytes_before = voice_p.read_bytes()

            old_bgm_p = pipe / "old_bgm.wav"
            step3_lock_audio.save_stereo_wav_np(old_bgm_p, _sine_stereo(110.0, 6.0, amp=0.08), SR)
            locked_bgm_p = pipe / "03_locked_bgm.wav"
            step3_lock_audio.save_stereo_wav_np(locked_bgm_p, _sine_stereo(110.0, 6.0, amp=0.08), SR)

            # 既有字体条目应当保留其 sha256 不被破坏
            font_dummy = mock_assets / "fonts" / "SourceHanSansCN-Bold.otf"
            font_dummy.parent.mkdir(parents=True, exist_ok=True)
            font_dummy.write_bytes(b"FONT_DUMMY_BYTES_PRESERVED")
            font_sha = common.sha256_file(font_dummy)

            orig_sents = [{"id": "s1", "text": "第一句", "start_sec": 0.4, "end_sec": 2.4}]
            orig_events = [{"id": "ev_001", "type": "sentence_start", "time_sec": 0.4, "frame": 12}]
            ae_doc = {
                "step": "03_audio_events",
                "locked_voice_wav": str(voice_p.resolve()),
                "locked_bgm_wav": str(locked_bgm_p.resolve()),
                "locked_duration_sec": 6.0,
                "total_duration_sec": 6.0,
                "sentences": orig_sents,
                "events": orig_events,
                "bgm": {"file": str(old_bgm_p.resolve()), "bpm": 100.0},
            }
            (pipe / "03_audio_events.json").write_text(json.dumps(ae_doc), encoding="utf-8")
            (pipe / "asset_license_manifest.json").write_text(json.dumps({
                "passed": True,
                "assets": [
                    {
                        "kind": "font",
                        "category": "font",
                        "filename": font_dummy.name,
                        "path": str(font_dummy.resolve()),
                        "exists": True,
                        "sha256": font_sha,
                        "source_tier": "verified_commercial_font",
                        "license": "OFL-1.1",
                        "commercial_ok": True,
                    },
                    {
                        "kind": "bgm",
                        "category": "bgm",
                        "filename": old_bgm_p.name,
                        "path": str(old_bgm_p.resolve()),
                        "exists": True,
                        "sha256": common.sha256_file(old_bgm_p),
                        "source_tier": "builtin_svs",
                        "license": "old",
                        "commercial_ok": True,
                    },
                ],
            }), encoding="utf-8")

            with mock.patch.object(common, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(step3_lock_audio, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(compliance_guard, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(editorial_audio_catalog, "ASSETS_DIR", mock_assets):
                updated = step3_lock_audio.run_step3(
                    pipe,
                    track="creator",
                    audio_palette="warmgold_acoustic",
                    keep_voice=True,
                )

            self.assertEqual(common.sha256_file(voice_p), voice_sha_before)
            self.assertEqual(voice_p.read_bytes(), voice_bytes_before)
            self.assertEqual(updated["sentences"], orig_sents)
            self.assertEqual(updated["events"], orig_events)
            self.assertEqual(updated["bgm"]["audio_palette"], "warmgold_acoustic")
            self.assertFalse(updated["bgm"]["dual_bgm_applied"])
            self.assertIn("warmgold_acoustic.wav", updated["bgm"]["file"])

            lic = json.loads((pipe / "asset_license_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(lic["passed"])
            font_entries = [a for a in lic["assets"] if a.get("kind") == "font"]
            bgm_entries = [a for a in lic["assets"] if a.get("kind") == "bgm"]
            self.assertEqual(font_entries[0]["sha256"], font_sha)
            self.assertEqual(len(bgm_entries), 1)
            self.assertIn("warmgold_acoustic.wav", bgm_entries[0]["filename"])
            self.assertEqual(bgm_entries[0]["audio_palette"], "warmgold_acoustic")


class TestEditorialSfxPolicyAndStep6(unittest.TestCase):
    def test_select_editorial_sfx_cues_hard_rules(self) -> None:
        dur = 50.0
        cands = [
            {"kind": "pip_card", "time_sec": 0.0, "opus_style": "ink_wash", "allow_opening_shift": True},
            {"kind": "persistent_top_bar", "time_sec": 1.0},
            {"kind": "flower_exit", "time_sec": 2.5},
            {"kind": "line", "time_sec": 4.0},
            {"kind": "ab_cut", "time_sec": 5.0},
            {"kind": "pip_card", "time_sec": 8.0, "opus_style": "blueprint"},
            {"kind": "explainer_broll", "time_sec": 14.5, "opus_style": "swiss_motion"},
            {"kind": "brand_logo_card", "time_sec": 22.0, "opus_style": "warm_editorial"},
            {"kind": "kinetic_stage_item", "time_sec": 28.5, "opus_style": "sketchnote"},
            {"kind": "act_chapter_turn", "time_sec": 35.0, "opus_style": "blueprint"},
            {"kind": "flower_text", "time_sec": 42.0, "opus_style": "ink_wash"},
            # 片尾最后 0.80s 禁声区（49.40s > 49.20s），必须丢弃
            {"kind": "end_card_cta", "time_sec": 49.40, "allow_opening_shift": False},
        ]
        res = sfx_policy.select_editorial_sfx_cues(
            cands,
            {"style_id": "style_03", "duration_sec": dur, "sentences": [{"start_sec": 0.38, "end_sec": 2.8}]},
            palette_id="warmgold_acoustic",
        )
        acc = res["accepted"]
        self.assertGreaterEqual(len(acc), 3)
        self.assertLessEqual(len(acc), 6)
        times = [c["time_sec"] for c in acc]
        self.assertTrue(all(t >= 0.25 for t in times), f"开场未避开 0.25s: {times}")
        self.assertTrue(all(t <= dur - 0.80 for t in times), f"片尾 0.80s 内不应发声: {times}")
        for t1, t2 in zip(times, times[1:]):
            self.assertGreaterEqual(t2 - t1, 4.5 - 1e-6)
        reasons = {c["reason"] for c in acc}
        self.assertTrue(reasons.isdisjoint({"persistent_top_bar", "flower_exit", "line", "ab_cut"}))

    def test_step6_editorial_mode_and_sfx_only_preserves_visuals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mock_assets = td_p / "assets"
            _build_mock_editorial_assets(mock_assets)
            pipe = td_p / "pipeline"
            pipe.mkdir()

            dur = 42.0
            fps = 30
            sents = [
                {"id": f"s{i}", "text": f"第{i}句讲解核心工艺原理与真实细节", "start_sec": round(0.4 + i * 6.5, 2), "end_sec": round(5.8 + i * 6.5, 2)}
                for i in range(6)
            ]
            (pipe / "03_audio_events.json").write_text(json.dumps({
                "locked_duration_sec": dur,
                "sentences": sents,
                "events": [{"id": f"e{i}", "type": "sentence_start", "time_sec": s["start_sec"], "frame": int(s["start_sec"] * fps)} for i, s in enumerate(sents)],
                "bgm": {"audio_palette": "teahouse_oriental", "beat_times_sec": [1.0, 2.0, 3.0]},
            }), encoding="utf-8")

            # 多片 pip_layout + brand_logo_card + explainer_broll_windows + 普通 A/B 切换
            (pipe / "04_edl.json").write_text(json.dumps({
                "style_id": "style_04",
                "clips": [
                    {
                        "clip_id": "clip_001", "track_role": "a_roll", "timeline_in_frame": 0, "timeline_out_frame": 180,
                        "cut_event_frame": 0, "cut_event_type": "opening",
                        "pip_layout": {"mode": "paper_outline_pip", "opus_style": "ink_wash", "v11_panel_group_id": "grp1"},
                    },
                    # 同一 grp1 不应重复响两次
                    {
                        "clip_id": "clip_002", "track_role": "a_roll", "timeline_in_frame": 180, "timeline_out_frame": 360,
                        "cut_event_frame": 180, "cut_event_type": "sentence_start",
                        "pip_layout": {"mode": "paper_outline_pip", "opus_style": "ink_wash", "v11_panel_group_id": "grp1"},
                    },
                    # 普通 A/B 切换（无卡/无图解），editorial 必须过滤
                    {"clip_id": "clip_003", "track_role": "b_roll", "media_path": "normal_shot_01.mp4", "timeline_in_frame": 360, "timeline_out_frame": 540, "cut_event_frame": 360, "cut_event_type": "sentence_start"},
                    # brand_logo_card 去重
                    {"clip_id": "clip_004", "track_role": "b_roll", "media_path": "norm_03_brand_logo_card.mp4", "timeline_in_frame": 540, "timeline_out_frame": 720, "cut_event_frame": 540, "cut_event_type": "brand_logo_card"},
                    {"clip_id": "clip_005", "track_role": "b_roll", "media_path": "norm_03_brand_logo_card.mp4", "timeline_in_frame": 720, "timeline_out_frame": 900, "cut_event_frame": 720, "cut_event_type": "sentence_start"},
                    {
                        "clip_id": "clip_006", "track_role": "a_roll", "timeline_in_frame": 900, "timeline_out_frame": int(dur * fps),
                        "cut_event_frame": 900, "cut_event_type": "sentence_start",
                        "pip_layout": {"mode": "concept_diagram_pip", "opus_style": "blueprint", "v11_panel_group_id": "grp2"},
                    },
                ],
                "explainer_broll_windows": [{"id": "exp_1", "start_sec": 12.0, "end_sec": 15.0, "opus_style": "swiss_motion"}],
            }), encoding="utf-8")

            # 03b acts：普通 plain_bridge 不应触发，仅显式章节大转折才触发
            (pipe / "03b_director_plan.json").write_text(json.dumps({
                "acts": [
                    {"sentence_id": "s0", "primitive": "plain_bridge", "dramatic_role": "setup", "sfx_budget": 0},
                    {"sentence_id": "s1", "primitive": "plain_bridge", "dramatic_role": "setup", "sfx_budget": 0},
                    {"sentence_id": "s5", "primitive": "chapter_card", "dramatic_role": "summary", "sfx_budget": 1, "start_sec": 34.0},
                ]
            }), encoding="utf-8")

            # 既有 06_packaging.json 用于测试 --sfx-only 100% 保留视觉元素
            kept_visuals = [
                {"id": "pkg_keep_1", "kind": "persistent_top_bar", "start_frame": 0, "end_frame": 1200, "text_or_asset": "置顶栏"},
                {"id": "pkg_keep_2", "kind": "flower_text", "start_frame": 780, "end_frame": 840, "text_or_asset": "核心工艺"},
            ]
            kept_ending = {"enabled": True, "text": "保留尾卡"}
            kept_kinetic = {"enabled": True, "items": [{"id": "ks_1", "start_sec": 24.5, "end_sec": 27.0, "sfx_role": "whoosh", "opus_style": "sketchnote"}]}
            (pipe / "06_packaging.json").write_text(json.dumps({
                "step": "06_packaging",
                "style_id": "style_04",
                "no_flower_text": False,
                "bgm": {"file": None},
                "budget": {"max_visual_elements": 8, "used_visual_elements": 2, "max_sfx_cues": 6, "used_sfx_cues": 0},
                "visual_elements": kept_visuals,
                "kinetic_stage": kept_kinetic,
                "ending_plan": kept_ending,
                "flower_dropped": [],
                "flower_justification": {"rules_used": "test", "n_candidates": 2, "n_accepted": 2, "rows": []},
            }), encoding="utf-8")

            with mock.patch.object(common, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(step6_packaging, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(editorial_audio_catalog, "ASSETS_DIR", mock_assets):
                pkg = step6_packaging.run_step6(
                    pipe,
                    style_id="style_04",
                    sfx_mode="editorial",
                    audio_palette="teahouse_oriental",
                    sfx_only=True,
                )

            self.assertEqual(pkg["sfx_mode"], "editorial")
            self.assertEqual(pkg["visual_elements"], kept_visuals)
            self.assertEqual(pkg["kinetic_stage"], kept_kinetic)
            self.assertEqual(pkg["ending_plan"], kept_ending)

            cues = pkg["sfx_cues"]
            self.assertGreaterEqual(len(cues), 3)
            self.assertLessEqual(len(cues), 6)
            for c1, c2 in zip(cues, cues[1:]):
                self.assertGreaterEqual(c2["time_sec"] - c1["time_sec"], 4.5 - 1e-6)
                self.assertNotEqual(c1["sfx_name"], c2["sfx_name"], "同音色不连击")

            sfx_wav, _ = step3_lock_audio.load_stereo_wav_np(pipe / "06_sfx_track.wav")
            head_pk = float(np.max(np.abs(sfx_wav[: int(0.24 * SR)])))
            tail_pk = float(np.max(np.abs(sfx_wav[int((dur - 0.79) * SR):])))
            self.assertLess(head_pk, 1e-6)
            self.assertLess(tail_pk, 1e-6)


class TestStep8EditorialMixAndBlackbox(unittest.TestCase):
    def test_editorial_mix_bb20_and_compliance_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mock_assets = td_p / "assets"
            ed_root = _build_mock_editorial_assets(mock_assets)
            local_priv = td_p / "local_assets"
            local_priv.mkdir()
            priv_clip = local_priv / "private.wav"
            step3_lock_audio.save_stereo_wav_np(priv_clip, _sine_stereo(200.0, 1.0, amp=0.1), SR)

            pipe = td_p / "pipeline"
            pipe.mkdir()
            dur = 18.0
            fps = 30

            # 构造 18s 真实起伏模拟口播（句段之间留呼吸停顿，句内含中高频语谱模拟）
            t = np.arange(int(dur * SR), dtype=np.float32) / float(SR)
            v_mono = np.zeros_like(t)
            spans = [(0.6, 4.8), (5.3, 9.6), (10.2, 14.5), (15.0, 17.2)]
            for s0, s1 in spans:
                i0, i1 = int(s0 * SR), int(s1 * SR)
                ts = t[i0:i1] - s0
                speech = 0.24 * (
                    0.55 * np.sin(2.0 * math.pi * 190.0 * ts)
                    + 0.30 * np.sin(2.0 * math.pi * 620.0 * ts)
                    + 0.15 * np.sin(2.0 * math.pi * 2400.0 * ts)
                ) * (0.65 + 0.35 * np.sin(2.0 * math.pi * 3.8 * ts))
                v_mono[i0:i1] = speech.astype(np.float32)

            voice_p = pipe / "03_locked_voice.wav"
            step3_lock_audio.save_stereo_wav_np(voice_p, np.column_stack([v_mono, v_mono]), SR)

            bgm_src = ed_root / "bgm" / "editorial_clarity.wav"
            bgm_p = pipe / "03_locked_bgm.wav"
            bgm_arr, _ = step3_lock_audio.load_stereo_wav_np(bgm_src)
            bgm_arr = bgm_arr[: int(dur * SR)]
            step3_lock_audio.save_stereo_wav_np(bgm_p, bgm_arr, SR)

            sents = [{"id": f"s{i}", "start_sec": a, "end_sec": b, "text": f"测试第{i}句口播"} for i, (a, b) in enumerate(spans)]
            (pipe / "00_compliance_report.json").write_text(json.dumps({
                "step": "00_compliance_report",
                "passed": True,
                "findings": [],
                "unresolved_must_count": 0,
                "unacked_warn_count": 0,
            }), encoding="utf-8")
            (pipe / "03_audio_events.json").write_text(json.dumps({
                "locked_voice_wav": str(voice_p.resolve()),
                "locked_bgm_wav": str(bgm_p.resolve()),
                "locked_duration_sec": dur,
                "sentences": sents,
                "events": [{"id": f"ev{i}", "type": "sentence_start", "time_sec": a, "frame": int(a * fps)} for i, (a, _) in enumerate(spans)],
                "bgm": {"file": str(bgm_src.resolve()), "audio_palette": "editorial_clarity", "bpm": 100.0},
            }), encoding="utf-8")
            (pipe / "style_spectrum_applied.json").write_text(json.dumps({"style_id": "style_03"}), encoding="utf-8")
            (pipe / "04_edl.json").write_text(json.dumps({
                "style_id": "style_03",
                "clips": [
                    {
                        "clip_id": "c1", "track_role": "a_roll", "timeline_in_frame": 0, "timeline_out_frame": int(dur * fps),
                        "timeline_in_sec": 0.0, "timeline_out_sec": dur, "cut_event_frame": 0, "audio_locked": True,
                        "pip_layout": {"mode": "concept_diagram_pip", "opus_style": "swiss_motion", "v11_panel_group_id": "g1"},
                    }
                ],
                "explainer_broll_windows": [
                    {"id": "w1", "start_sec": 5.3, "end_sec": 7.5, "opus_style": "swiss_motion"},
                    {"id": "w2", "start_sec": 10.2, "end_sec": 12.5, "opus_style": "blueprint"},
                    {"id": "w3", "start_sec": 15.0, "end_sec": 16.8, "opus_style": "warm_sketch"},
                ],
            }), encoding="utf-8")
            (pipe / "06_packaging.json").write_text(json.dumps({
                "step": "06_packaging",
                "style_id": "style_03",
                "sfx_mode": "editorial",
                "bgm": {"file": str(bgm_src.resolve())},
                "visual_elements": [],
                "ending_plan": {},
                "flower_dropped": [],
                "flower_justification": {"rules_used": "test", "n_candidates": 0, "n_accepted": 0, "rows": []},
                "budget": {"max_visual_elements": 4, "used_visual_elements": 0, "max_sfx_cues": 4, "used_sfx_cues": 3},
            }), encoding="utf-8")

            with mock.patch.object(common, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(step6_packaging, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(editorial_audio_catalog, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(compliance_guard, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(independent_verifier, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(compliance_guard, "local_assets_dir", return_value=local_priv), \
                 mock.patch.object(independent_verifier, "local_assets_dir", return_value=local_priv):
                pkg = step6_packaging.run_step6(
                    pipe,
                    style_id="style_03",
                    sfx_mode="editorial",
                    audio_palette="editorial_clarity",
                    sfx_only=True,
                )
                self.assertEqual(pkg["sfx_mode"], "editorial")
                self.assertGreaterEqual(len(pkg["sfx_cues"]), 3)

                mix = step8_mix_audio.run_step8(pipe)
                self.assertEqual(mix["mix_profile"], "editorial")
                self.assertGreaterEqual(mix["voice_bgm_snr_db"], 13.0)
                self.assertLessEqual(mix["voice_bgm_snr_db"], 14.5)
                self.assertGreaterEqual(mix["measured_lufs"], -15.0)
                self.assertLessEqual(mix["measured_lufs"], -14.0)
                self.assertLessEqual(mix["true_peak_dbtp"], -1.0)
                self.assertGreaterEqual(mix["mono_phase_corr"], 0.85)
                self.assertLessEqual(mix["sfx_max_lift_scale"], 2.4)
                self.assertAlmostEqual(mix["bgm_fade_in_sec"], 0.80, delta=0.05)
                self.assertAlmostEqual(mix["bgm_fade_out_sec"], 1.50, delta=0.05)

                # 验证 08_bgm_ducked.wav 片头 0.8s 渐入和片尾 1.5s 渐弱真实存在
                ducked_bgm, _ = step3_lock_audio.load_stereo_wav_np(pipe / "08_bgm_ducked.wav")
                self.assertLess(float(np.max(np.abs(ducked_bgm[: int(0.01 * SR)]))), 5e-4)
                self.assertLess(float(np.max(np.abs(ducked_bgm[-int(0.02 * SR):]))), 5e-4)
                mid_seg = ducked_bgm[int(2.0 * SR): int(4.0 * SR)]
                mid_rms = float(np.sqrt(np.mean(mid_seg ** 2) + 1e-12))
                head_rms = float(np.sqrt(np.mean(ducked_bgm[: int(0.25 * SR)] ** 2) + 1e-12))
                tail_rms = float(np.sqrt(np.mean(ducked_bgm[-int(0.40 * SR):] ** 2) + 1e-12))
                self.assertLess(head_rms, mid_rms * 0.35)
                self.assertLess(tail_rms, mid_rms * 0.35)

                # 黑盒 BB-20 验收：柔和编辑模式下无需刺耳高频即可 PASS
                bb_audio_48k, bb_sr = common.read_wav_as_48k_stereo(pipe / "08_mixed_master.wav", target_sr=SR)
                audio_ctx = {
                    "wav_path": str((pipe / "08_mixed_master.wav").resolve()),
                    "audio_48k": bb_audio_48k,
                    "sr": bb_sr,
                    "r128": {"integrated_lufs": mix["measured_lufs"], "true_peak_dbtp": mix["true_peak_dbtp"], "lra_lu": mix["lra_lu"]},
                    "mono_phase_corr": mix["mono_phase_corr"],
                    "long_silences": [],
                    "speech_spans": spans,
                }
                bb20 = independent_verifier.verify_sfx_in_window_blackbox(audio_ctx, pipe)
                self.assertTrue(bb20["passed"], f"BB-20 未通过: {bb20}")
                self.assertEqual(bb20["sfx_mode"], "editorial")
                self.assertEqual(bb20["minimum_lift_db"], 1.0)

                # 许可清单黑盒：assets/audio_editorial 注册为 builtin_svs + commercial_ok=True，local_private_count=0
                bb_lic = independent_verifier.verify_compliance_and_license_blackbox(pipe)
                self.assertTrue(bb_lic["passed"], f"许可校验失败: {bb_lic}")
                self.assertTrue(bb_lic["license_ok"])
                self.assertTrue(bb_lic["all_commercial_verified"])
                self.assertEqual(bb_lic["local_private_count"], 0)
                self.assertEqual(bb_lic["unregistered_count"], 0)
                lic_doc = json.loads((pipe / "asset_license_manifest.json").read_text(encoding="utf-8"))
                self.assertTrue(all(a["source_tier"] == "builtin_svs" and a["commercial_ok"] for a in lic_doc["assets"]))

                # 红线验证：local_assets_dir 私有素材严禁放松拦截
                priv_cls = compliance_guard._classify_asset_license(priv_clip, "bgm", pipe, {}, common.sha256_file(priv_clip))
                self.assertEqual(priv_cls["source_tier"], "local_private_self_use")
                self.assertFalse(priv_cls["commercial_ok"])

                # element_rules 校验 style_01 启用 editorial 时不误报
                (pipe / "style_spectrum_applied.json").write_text(json.dumps({"style_id": "style_01"}), encoding="utf-8")
                er_report = element_rules.audit(pipe)
                sfx_fails = [r for r in er_report.get("rows", []) if r[0] == "sfx" and "FAIL" in r[4]]
                self.assertEqual(sfx_fails, [])

    def test_editorial_mix_quiet_voice_snr_convergence(self) -> None:
        """安静人声（如 -26dB RMS）在 editorial_mix 下仍应精准收敛至 13.0–14.5 dB 且保持 <=2.4x 防掩蔽。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mock_assets = td_p / "assets"
            ed_root = _build_mock_editorial_assets(mock_assets)
            pipe = td_p / "pipe_quiet"
            pipe.mkdir()
            dur = 10.0
            fps = 30

            # 构造约 -26 dBFS RMS 的偏轻人声（0.05 振幅正弦+语谱模拟）
            t = np.arange(int(dur * SR), dtype=np.float32) / float(SR)
            v_mono = np.zeros_like(t)
            for s0, s1 in ((0.6, 4.5), (5.0, 9.2)):
                i0, i1 = int(s0 * SR), int(s1 * SR)
                ts = t[i0:i1] - s0
                sig = 0.068 * (
                    0.65 * np.sin(2.0 * math.pi * 180.0 * ts)
                    + 0.25 * np.sin(2.0 * math.pi * 680.0 * ts)
                    + 0.10 * np.sin(2.0 * math.pi * 2200.0 * ts)
                )
                v_mono[i0:i1] = sig.astype(np.float32)
            voice_p = pipe / "03_locked_voice.wav"
            step3_lock_audio.save_stereo_wav_np(voice_p, np.column_stack([v_mono, v_mono]), SR)

            bgm_src = ed_root / "bgm" / "editorial_clarity.wav"
            bgm_arr, _ = step3_lock_audio.load_stereo_wav_np(bgm_src)
            bgm_p = pipe / "03_locked_bgm.wav"
            step3_lock_audio.save_stereo_wav_np(bgm_p, bgm_arr[: int(dur * SR)], SR)

            # 注入柔和物理拟音到 06_sfx_track.wav 验证 <=2.4x 宽频防掩蔽
            foley = _soft_foley_pulse(0.28, center_hz=720.0, amp=0.05)
            sfx_buf = np.zeros((int(dur * SR), 2), dtype=np.float32)
            on_sec = 5.5
            idx0 = int(round(on_sec * SR))
            sfx_buf[idx0 : idx0 + len(foley)] += foley
            sfx_p = pipe / "06_sfx_track.wav"
            step3_lock_audio.save_stereo_wav_np(sfx_p, sfx_buf, SR)

            (pipe / "03_audio_events.json").write_text(json.dumps({
                "locked_voice_wav": str(voice_p.resolve()),
                "locked_bgm_wav": str(bgm_p.resolve()),
                "locked_duration_sec": dur,
                "sentences": [
                    {"id": "s0", "start_sec": 0.6, "end_sec": 4.5, "text": "第一句偏轻人声测试"},
                    {"id": "s1", "start_sec": 5.0, "end_sec": 9.2, "text": "第二句偏轻人声测试"},
                ],
                "events": [],
                "bgm": {"file": str(bgm_src.resolve()), "audio_palette": "editorial_clarity", "bpm": 100.0},
            }), encoding="utf-8")
            (pipe / "06_packaging.json").write_text(json.dumps({
                "step": "06_packaging",
                "style_id": "style_03",
                "sfx_mode": "editorial",
                "sfx_cues": [{
                    "id": "sfx_001",
                    "file": str((ed_root / "sfx" / "editorial_swiss" / "soft_wood_tick.wav").resolve()),
                    "time_sec": on_sec,
                    "onset_time_sec": on_sec,
                    "peak_time_sec": on_sec + 0.04,
                    "frame": int(on_sec * fps),
                    "gain_db": 0.0,
                }],
            }), encoding="utf-8")

            with mock.patch.object(common, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(compliance_guard, "ASSETS_DIR", mock_assets), \
                 mock.patch.object(editorial_audio_catalog, "ASSETS_DIR", mock_assets):
                mix = step8_mix_audio.run_step8(pipe, mix_profile="editorial")

            self.assertEqual(mix["mix_profile"], "editorial")
            self.assertGreaterEqual(mix["voice_bgm_snr_db"], 13.0)
            self.assertLessEqual(mix["voice_bgm_snr_db"], 14.5)
            self.assertGreaterEqual(mix["measured_lufs"], -15.0)
            self.assertLessEqual(mix["measured_lufs"], -14.0)
            self.assertLessEqual(mix["true_peak_dbtp"], -1.0)
            self.assertLessEqual(mix["sfx_max_lift_scale"], 2.4)


class TestRunPipelineAndPrivacyStatic(unittest.TestCase):
    def test_run_pipeline_cli_help_exposes_new_flags(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "run_pipeline.py"), "--help"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("--audio-palette", proc.stdout)
        self.assertIn("--sfx-mode", proc.stdout)
        self.assertIn("--mix-profile", proc.stdout)

    def test_no_personal_paths_or_draft_names_in_overhaul_files(self) -> None:
        forbidden_prefix = "/" + "Users/"
        target_files = [
            SCRIPTS_DIR / "sfx_curator.py",
            SCRIPTS_DIR / "audio_diagnostics.py",
            SCRIPTS_DIR / "editorial_audio_catalog.py",
            SCRIPTS_DIR / "step3_lock_audio.py",
            SCRIPTS_DIR / "sfx_policy.py",
            SCRIPTS_DIR / "step6_packaging.py",
            SCRIPTS_DIR / "step8_mix_audio.py",
            SCRIPTS_DIR / "independent_verifier.py",
            SCRIPTS_DIR / "compliance_guard.py",
            SCRIPTS_DIR / "element_rules.py",
            SCRIPTS_DIR / "qa_inspector.py",
            SCRIPTS_DIR / "run_pipeline.py",
            Path(__file__).resolve(),
        ]
        for fp in target_files:
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(forbidden_prefix, txt, f"{fp} 含硬编码个人家目录路径")


if __name__ == "__main__":
    unittest.main()
