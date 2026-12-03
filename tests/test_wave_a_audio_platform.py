#!/usr/bin/env python3
"""Wave A1 跨机 CC0 音频、双段配乐、manifest 清洁与跨平台运行时回归测试。"""

from __future__ import annotations

import json
import math
import os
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
DEV_TOOLS = ROOT / "dev_tools"
for _p in (ROOT, SCRIPTS, DEV_TOOLS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from common import maybe_reexec_in_venv

maybe_reexec_in_venv()

import common  # noqa: E402
import step3_lock_audio as S3  # noqa: E402
import step6_packaging as S6  # noqa: E402
import vibe_sound  # noqa: E402
from tests.test_style_sfx_truth import _write_pipeline, _write_wav  # noqa: E402

ASSETS = ROOT / "short-video-studio" / "assets"


def _write_speech_wav(path: Path, dur_sec: float = 6.5, sr: int = 48000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / sr
    sig = 0.22 * np.sin(2.0 * math.pi * 210.0 * t) * (0.6 + 0.4 * np.sin(2.0 * math.pi * 3.0 * t))
    stereo = np.stack([sig, sig], axis=1)
    common.write_wav_48k_stereo(path, stereo, sr=sr)
    return path


class WaveAAudioAndPlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.empty_local = self.root / "empty_local_assets"
        self.empty_local.mkdir(parents=True)
        self._old_local = os.environ.get("SVS_LOCAL_ASSETS_DIR")
        os.environ["SVS_LOCAL_ASSETS_DIR"] = str(self.empty_local)
        self.addCleanup(self._restore_local_env)

    def _restore_local_env(self) -> None:
        if self._old_local is not None:
            os.environ["SVS_LOCAL_ASSETS_DIR"] = self._old_local
        else:
            os.environ.pop("SVS_LOCAL_ASSETS_DIR", None)

    # ── 1. 干净新机下 24 套风格全部具备合法 CC0 BGM 与平铺 SFX ──────────────
    def test_clean_env_all_24_styles_have_cc0_bgm_and_sfx(self):
        sfx_dir = ASSETS / "sound_vibe" / "sfx"
        self.assertEqual([p for p in sfx_dir.glob("style_*") if p.is_dir()], [])

        for idx in range(1, 25):
            sid = f"style_{idx:02d}"
            bgm_p = S3._resolve_default_bgm("creator" if sid == "style_11" else "store", sid)
            self.assertTrue(bgm_p.is_file(), f"{sid} BGM 文件不存在: {bgm_p}")
            self.assertNotEqual(bgm_p.name, "_no_bgm.wav", f"{sid} 干净环境不得回落静音占位")
            self.assertEqual(bgm_p.name, f"{sid}_bgm.m4a", f"{sid} 不得跨风格借曲: {bgm_p}")
            beat_json = bgm_p.with_suffix(".json")
            self.assertTrue(beat_json.is_file(), f"{sid} 缺节拍元数据: {beat_json}")
            beat_data = json.loads(beat_json.read_text(encoding="utf-8"))
            self.assertGreater(float(beat_data.get("bpm") or 0), 40.0)
            self.assertTrue(beat_data.get("beat_times_sec"))

            pool = S6.scan_style_sfx(sid)
            self.assertTrue(pool, f"{sid} 在干净环境下 SFX 池为空")
            for role, paths in pool.items():
                for p in paths:
                    self.assertTrue(p.name.startswith(f"{sid}_"), f"{sid} 混入非本风格 SFX: {p.name}")
                    with wave.open(str(p)) as wf:
                        self.assertEqual(wf.getnchannels(), 2)
                        self.assertEqual(wf.getframerate(), 48000)
                        self.assertGreaterEqual(wf.getnframes(), int(0.10 * 48000))

            prof = vibe_sound.get_style_sound_profile(sid)
            self.assertIsNotNone(prof)
            self.assertTrue(str(prof.get("bgm_wav") or "").endswith(f"{sid}_bgm.m4a"))
            self.assertTrue(prof.get("sfx"))

    # ── 2. 干净环境 sfx_count==0 强制保持静音 ─────────────────────────────
    def test_sfx_count_zero_keeps_silent_even_with_flat_wavs(self):
        iso_assets = self.root / "iso_assets"
        (iso_assets / "sound_vibe" / "sfx").mkdir(parents=True)
        (iso_assets / "sound_vibe" / "sfx_truth").mkdir(parents=True)
        _write_wav(iso_assets / "sound_vibe" / "sfx" / "style_04_transition.wav")
        common.write_json(iso_assets / "sound_vibe" / "sfx_truth" / "style_04.json", {
            "style_id": "style_04", "sfx_count": 0, "sfx_per_min": 0.0, "files": [],
        })
        pdir = _write_pipeline(self.root / "p_sil_04")
        with mock.patch.object(S6, "ASSETS_DIR", iso_assets):
            res = S6.run_step6(pdir, style_id="style_04")
        self.assertEqual(res["sfx_cues"], [])
        self.assertIn("sfx_count=0", res["sfx_disabled_reason"])

    def test_sfx_count_zero_keeps_silent_in_style02_kinetic_stage_mode(self):
        iso_assets = self.root / "iso_assets_s02"
        (iso_assets / "sound_vibe" / "sfx").mkdir(parents=True)
        (iso_assets / "sound_vibe" / "sfx_truth").mkdir(parents=True)
        _write_wav(iso_assets / "sound_vibe" / "sfx" / "style_02_accent.wav")
        _write_wav(iso_assets / "sound_vibe" / "sfx" / "style_02_transition.wav")
        _write_wav(iso_assets / "sound_vibe" / "sfx" / "style_02_ui.wav")
        common.write_json(iso_assets / "sound_vibe" / "sfx_truth" / "style_02.json", {
            "style_id": "style_02", "sfx_count": 0, "sfx_per_min": 0.0, "files": [],
        })
        pdir = _write_pipeline(self.root / "p_sil_02")
        with mock.patch.object(S6, "ASSETS_DIR", iso_assets):
            res = S6.run_step6(pdir, style_id="style_02")
        self.assertEqual(res["sfx_cues"], [])
        self.assertIn("sfx_count=0", res["sfx_disabled_reason"] or "")
        self.assertEqual(res["budget"]["used_sfx_cues"], 0)
        with wave.open(str(pdir / "06_sfx_track.wav")) as wf:
            frames = wf.readframes(wf.getnframes())
        self.assertEqual(max((abs(b) for b in frames), default=0), 0)

    # ── 3. 干净环境双段配乐全打通且绝不跨风格借曲 ──────────────────────────
    def test_clean_env_dual_bgm_works_for_enabled_styles_without_borrowing(self):
        dual_styles = ("style_01", "style_11", "style_12", "style_15", "style_20", "style_21", "style_23", "style_24")
        for sid in dual_styles:
            pdir = self.root / f"dual_{sid}"
            src_wav = _write_speech_wav(pdir / "raw.wav", dur_sec=6.6)
            common.write_json(pdir / "02_transcript.json", {
                "primary_audio": str(src_wav),
                "segments": [
                    {
                        "id": "s1", "text": "门店现炒锅气直接上桌", "keywords": ["现炒"],
                        "start_sec": 0.1, "end_sec": 2.4, "source_audio": str(src_wav),
                        "emotion": "hook",
                        "words": [
                            {"word": "门店", "start_sec": 0.1, "end_sec": 0.6},
                            {"word": "现炒", "start_sec": 0.6, "end_sec": 1.2},
                            {"word": "锅气", "start_sec": 1.2, "end_sec": 1.8},
                            {"word": "上桌", "start_sec": 1.8, "end_sec": 2.4},
                        ],
                    },
                    {
                        "id": "s2", "text": "每天清晨六点准时到店备菜", "keywords": ["备菜"],
                        "start_sec": 2.6, "end_sec": 6.2, "source_audio": str(src_wav),
                        "emotion": "info",
                        "words": [
                            {"word": "每天", "start_sec": 2.6, "end_sec": 3.4},
                            {"word": "清晨", "start_sec": 3.4, "end_sec": 4.2},
                            {"word": "准时", "start_sec": 4.2, "end_sec": 5.2},
                            {"word": "备菜", "start_sec": 5.2, "end_sec": 6.2},
                        ],
                    },
                ],
            })
            ae = S3.run_step3(pdir, track="creator" if sid == "style_11" else "store", style_id=sid)
            bgm_node = ae["bgm"]
            self.assertTrue(bgm_node["dual_bgm_applied"], f"{sid} 在干净环境未启用双段配乐: {bgm_node}")
            self.assertIsNotNone(bgm_node["dual_bgm_switch_sec"])
            self.assertTrue(Path(bgm_node["file"]).name.startswith(f"{sid}_bgm"))
            sw_meta = bgm_node.get("dual_bgm_switch") or {}
            intro_file = str(sw_meta.get("intro_file") or sw_meta.get("sting_file") or "")
            for other_sid in ("style_02_bgm", "style_03_bgm", "style_05_bgm", "style_06_bgm"):
                self.assertNotIn(other_sid, intro_file, f"{sid} 双段引子跨风格借曲: {intro_file}")

    # ── 4. manifest、build_sound_packs 与 parity_review 零私有残留 ────────
    def test_manifest_and_docs_have_zero_mp3_and_zero_leaks(self):
        cola_marker = "~" + "/cola"
        mf_p = ASSETS / "sound_vibe" / "vibe_sound_manifest.json"
        mf_txt = mf_p.read_text(encoding="utf-8")
        self.assertEqual(mf_txt.lower().count(".mp3"), 0)
        self.assertNotIn(cola_marker, mf_txt)
        self.assertNotIn("source_draft_local_only", mf_txt)
        mf = json.loads(mf_txt)
        self.assertEqual(len(mf.get("styles") or {}), 24)
        for sid, node in mf["styles"].items():
            self.assertEqual(node.get("bgm_license"), "CC0-1.0")
            self.assertFalse(node.get("bgm_is_silence_placeholder"))
            self.assertTrue((ASSETS / node["bgm_wav"]).is_file(), f"缺少随仓 BGM: {node['bgm_wav']}")

        bsp_txt = (DEV_TOOLS / "build_sound_packs.py").read_text(encoding="utf-8")
        self.assertNotIn(cola_marker, bsp_txt)
        self.assertNotIn("source_draft_local_only", bsp_txt)

        rev_p = ROOT / "reports" / "style_parity_review_2026-11-22.md"
        if rev_p.is_file():
            rev_txt = rev_p.read_text(encoding="utf-8")
            self.assertNotIn("42-社会评论", rev_txt)

    # ── 5. ffmpeg / ffprobe 自动探测（Python 脚本 & capture_html_video.mjs）
    def test_ffmpeg_bin_resolution_across_python_and_mjs(self):
        import anim_render
        import apply_replica_template
        import face_framing
        import replica_template
        import sticker_render
        import trigger_policy_common

        for mod in (anim_render, sticker_render, trigger_policy_common, replica_template, apply_replica_template, face_framing):
            self.assertTrue(hasattr(mod, "find_bin"), f"{mod.__name__} 未接入 common.find_bin")

        with mock.patch.object(replica_template, "find_bin", return_value="/nonexistent/custom_ffprobe"):
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("probed")) as m_run:
                self.assertEqual(replica_template.probe_duration_sec("a.mp4"), 0.0)
                self.assertEqual(m_run.call_args[0][0][0], "/nonexistent/custom_ffprobe")

        with mock.patch.object(trigger_policy_common, "find_bin", return_value="/nonexistent/custom_ffmpeg"):
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("probed")) as m_run:
                arr = trigger_policy_common._decode_mono(Path("a.mp4"), 0.0, 1.0)
                self.assertEqual(len(arr), 0)
                self.assertEqual(m_run.call_args[0][0][0], "/nonexistent/custom_ffmpeg")

        mjs_src = (SCRIPTS / "capture_html_video.mjs").read_text(encoding="utf-8")
        self.assertIn("resolveFfmpegBin()", mjs_src)
        self.assertIn('"vendor", "bin"', mjs_src)
        chk = subprocess.run(["node", "--check", str(SCRIPTS / "capture_html_video.mjs")], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

    # ── 6. 跨平台安装脚本、ASR 模型按需引导与启动器默认 style_01 ───────────
    def test_cross_platform_installers_and_launchers(self):
        for sh in (ROOT / "install.sh", ROOT / "启动HyperFrames工程.command"):
            res = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

        sh_txt = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("sys.version_info >= (3, 10)", sh_txt)
        self.assertIn("uv", sh_txt)

        isk_txt = (ROOT / "install_skill.py").read_text(encoding="utf-8")
        self.assertNotIn('sys.platform != "win32" and gemini.is_dir()', isk_txt)
        self.assertIn("--download-sensevoice", isk_txt)
        self.assertIn("--offline", isk_txt)
        self.assertNotIn("python3 short-video-studio/scripts/", isk_txt)

        chk_txt = (SCRIPTS / "check_and_setup.py").read_text(encoding="utf-8")
        self.assertIn("--download-sensevoice", chk_txt)
        self.assertIn("--offline", chk_txt)
        self.assertNotIn("python3 short-video-studio/scripts/", chk_txt)

        # 无网/离线标记下 --check-only 与 --download-sensevoice --offline 均不阻塞
        for extra in (["--check-only"], ["--download-sensevoice", "--offline"]):
            r = subprocess.run(
                [sys.executable, str(SCRIPTS / "check_and_setup.py"), *extra],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr[-500:])
            self.assertIn("SenseVoice", r.stdout)

        bat_txt = (ROOT / "启动HyperFrames工程.bat").read_text(encoding="utf-8")
        cmd_txt = (ROOT / "启动HyperFrames工程.command").read_text(encoding="utf-8")
        self.assertIn("style_01", bat_txt)
        self.assertNotIn("style_14", bat_txt)
        self.assertIn(r".short-video-studio\venv\Scripts\python.exe", bat_txt)
        self.assertIn("style_01", cmd_txt)
        self.assertNotIn("style_14", cmd_txt)


if __name__ == "__main__":
    unittest.main()
