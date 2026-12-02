#!/usr/bin/env python3
"""Wave B / Iter 3 流水线串联与 3 套小白端到端场景验证测试：
1. 新 CLI 参数解析与安全边界：
   --interaction-mode / --creative-brief / --mode storyboard / --mode hook-sample /
   --hook-sample-sec (夹紧 [3.0, 12.0]) / --single-episode / --pick；
2. 三档协作节奏门禁与持久化继承：
   - guided 模式未传 --non-interactive 时自动激活确认单门禁（未确认 00_confirm_plan.md 阻断退出码 3）；
   - balanced 老默认 100% 兼容不触发确认单门禁；
   - approval_lock.json 已持久化模式在 CLI 未显式传参时安全继承；
   - --creative-brief 支持显式传入、项目目录自动认领、以及账号常驻偏好自动回填；
3. --mode plan-only 同步产出 2×2 看图选风格对比卡（结合 Brief 置顶最契合款，异常安全降级）；
4. write_decisions_made() 对照 00_creative_brief.json 逐条大白话回显（100% 过 validate_plain_cn + DELIVERABLE_META_RE）；
5. 3 套完整小白端到端场景走查：
   - 剧本 A（实体店零素材）：Brief -> --single-episode 3 选题挑 1 -> 单集脚本与拍摄卡（绝不砸出 40 文件）；
   - 剧本 B（手机杂乱存货 + 禁花字雷区）：Brief -> 2×2 看图对比卡 -> --mode storyboard -> --mode hook-sample 6 秒 100% 真效果试样；
   - 剧本 C（看试样后多轮微调）：guided 模式 3 轮同阶段讨论 + 局部改片参数/锁轨不变验证 + qa_inspector interrupt_budget PASS + 《我替你做的决定》逐条兑现回显；
6. 仓库红线与 style_lock 兼容防回归扫描。
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import (  # noqa: E402
    DELIVERABLE_META_RE,
    LEAK_REGEX_PATTERNS,
    ffprobe_media,
    find_bin,
    media_duration_sec,
    read_json,
    sha256_file,
    write_json,
)
import apply_style_spectrum as ASS  # noqa: E402
import creative_brief as CB  # noqa: E402
import independent_verifier as IV  # noqa: E402
import plan_account_calendar as PAC  # noqa: E402
import qa_inspector as QA  # noqa: E402
import run_pipeline as RP  # noqa: E402
import step4_build_edl as S4  # noqa: E402
import step5_subtitles as S5  # noqa: E402
import step6_packaging as S6  # noqa: E402
import step7_color_grade as S7  # noqa: E402
import style_lock as SL  # noqa: E402
import workflow_guard as WG  # noqa: E402

RUN_PIPELINE_PY = SCRIPTS_DIR / "run_pipeline.py"


def _make_synthetic_clip(
    ffmpeg_bin: str,
    out_mp4: Path,
    *,
    dur: float = 6.0,
    color_hex: str = "0x3B5D8C",
    box_hex: str = "0xC49A6C",
    with_audio: bool = True,
    size: str = "1080x1920",
) -> None:
    """用 FFmpeg 合成竖屏测试实拍素材（零 drawtext、零 -vsync）。"""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color_hex}:s={size}:r=30:d={dur}",
    ]
    if with_audio:
        cmd.extend([
            "-f", "lavfi", "-i", f"sine=f=320:d={dur}:r=48000",
            "-af", "volume=-16dB,aformat=channel_layouts=stereo",
        ])
    cmd.extend([
        "-vf", f"drawbox=x=180:y=460:w=720:h=680:color={box_hex}:t=fill",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
    ])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-ar", "48000", "-ac", "2"])
    else:
        cmd.append("-an")
    cmd.append(str(out_mp4))
    subprocess.run(cmd, check=True)


def _make_stereo_wav(ffmpeg_bin: str, out_wav: Path, dur: float = 12.0, freq: int = 360) -> None:
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
        "-af", "volume=-16dB",
        "-ac", "2", "-ar", "48000",
        str(out_wav),
    ], check=True)


def _seed_prepared_12s_pipeline(
    pdir: Path,
    ffmpeg_bin: str,
    *,
    style_id: str = "style_23",
    brief: Dict[str, Any],
    build_edl: bool = True,
) -> Tuple[Path, Path, Path]:
    """构建真实可渲染的 12s 流水线目录（含 Brief、锁轨音频、01_manifest、可选真实 Step 4 EDL），供场景 B/C 验证。"""
    pdir.mkdir(parents=True, exist_ok=True)
    CB.save_creative_brief(pdir, brief, strict=False)
    ASS.apply_to_pipeline(ASS.load_library(), style_id, pdir)

    raw_dir = pdir.parent / "raw_media"
    clip_a = raw_dir / "IMG_1001_shop_talk.mp4"
    clip_b1 = raw_dir / "IMG_2002_coffee_pour.mp4"
    clip_b2 = raw_dir / "IMG_3003_beans_detail.mp4"
    _make_synthetic_clip(ffmpeg_bin, clip_a, dur=12.0, color_hex="0x3A5878", box_hex="0xD6B48C", with_audio=True)
    _make_synthetic_clip(ffmpeg_bin, clip_b1, dur=6.0, color_hex="0x524034", box_hex="0xE8C89E", with_audio=False)
    _make_synthetic_clip(ffmpeg_bin, clip_b2, dur=6.0, color_hex="0x2F483E", box_hex="0xB8D4B4", with_audio=False)

    voice_wav = pdir / "03_locked_voice.wav"
    bgm_wav = pdir / "03_locked_bgm.wav"
    master_wav = pdir / "08_mixed_master.wav"
    _make_stereo_wav(ffmpeg_bin, voice_wav, dur=12.0, freq=340)
    _make_stereo_wav(ffmpeg_bin, bgm_wav, dur=12.0, freq=220)
    _make_stereo_wav(ffmpeg_bin, master_wav, dur=12.0, freq=340)

    write_json(pdir / "01_manifest.json", {
        "items": [
            {
                "id": "m_a1",
                "filename": clip_a.name,
                "source_path": str(clip_a),
                "normalized_mp4": str(clip_a),
                "role": "a_roll",
                "video_grade": "usable",
                "usable": True,
                "duration_sec": 12.0,
                "faces": [],
                "eye_anchor": {"cx": 0.5, "cy": 0.36},
                "description": "店主在吧台前自然讲解现磨鲜奶拿铁",
                "semantic_tags": ["拿铁", "鲜奶", "吧台"],
            },
            {
                "id": "m_b1",
                "filename": clip_b1.name,
                "source_path": str(clip_b1),
                "normalized_mp4": str(clip_b1),
                "role": "b_roll",
                "video_grade": "usable",
                "usable": True,
                "duration_sec": 6.0,
                "safe_in_sec": 0.2,
                "safe_out_sec": 5.8,
                "faces": [],
                "description": "手冲现磨鲜奶倒入拿铁杯特写拉花，周边写字楼带走鲜奶拿铁",
                "semantic_tags": ["鲜奶", "拿铁", "拉花", "特写", "写字楼"],
                "manual_tags": ["鲜奶", "拿铁", "写字楼"],
                "label_source": "agent_vision",
            },
            {
                "id": "m_b2",
                "filename": clip_b2.name,
                "source_path": str(clip_b2),
                "normalized_mp4": str(clip_b2),
                "role": "b_roll",
                "video_grade": "usable",
                "usable": True,
                "duration_sec": 6.0,
                "safe_in_sec": 0.2,
                "safe_out_sec": 5.8,
                "faces": [],
                "description": "烘焙咖啡豆与现磨咖啡粉细节近景，真鲜奶咖啡温和顺口",
                "semantic_tags": ["咖啡豆", "现磨", "咖啡", "鲜奶", "细节"],
                "manual_tags": ["咖啡豆", "现磨", "咖啡"],
                "label_source": "agent_vision",
            },
        ]
    })

    sentences = [
        {
            "id": "sent_001",
            "text": "清晨现磨一杯鲜奶拿铁，先看手冲倒奶的顺滑质地。",
            "start_sec": 0.2,
            "end_sec": 3.4,
            "keywords": ["鲜奶", "拿铁"],
            "source_media": str(clip_a),
            "source_in_sec": 0.2,
            "source_out_sec": 3.4,
        },
        {
            "id": "sent_002",
            "text": "每天现烘咖啡豆不加植脂末，入口温和不腻。",
            "start_sec": 3.6,
            "end_sec": 6.1,
            "keywords": ["咖啡豆", "现磨"],
            "source_media": str(clip_a),
            "source_in_sec": 3.6,
            "source_out_sec": 6.1,
        },
        {
            "id": "sent_003",
            "text": "周边写字楼路过进店，两分钟就能带走一杯热乎的拿铁。",
            "start_sec": 6.4,
            "end_sec": 9.3,
            "keywords": ["写字楼", "拿铁"],
            "source_media": str(clip_a),
            "source_in_sec": 6.4,
            "source_out_sec": 9.3,
        },
        {
            "id": "sent_004",
            "text": "想喝干净真鲜奶咖啡的朋友，欢迎路过来尝尝。",
            "start_sec": 9.5,
            "end_sec": 11.7,
            "keywords": ["鲜奶", "咖啡"],
            "source_media": str(clip_a),
            "source_in_sec": 9.5,
            "source_out_sec": 11.7,
        },
    ]
    events = [
        {"id": "evt_001", "type": "sentence_start", "time_sec": 0.2, "frame": 6, "sentence_id": "sent_001"},
        {"id": "evt_002", "type": "sentence_start", "time_sec": 3.6, "frame": 108, "sentence_id": "sent_002"},
        {"id": "evt_003", "type": "sentence_start", "time_sec": 6.4, "frame": 192, "sentence_id": "sent_003"},
        {"id": "evt_004", "type": "sentence_start", "time_sec": 9.5, "frame": 285, "sentence_id": "sent_004"},
    ]
    write_json(pdir / "03_audio_events.json", {
        "step": "03_audio_events",
        "style_id": style_id,
        "fps": 30,
        "locked_duration_sec": 12.0,
        "locked_duration_frames": 360,
        "total_duration_sec": 12.0,
        "locked_voice_wav": str(voice_wav),
        "locked_bgm_wav": str(bgm_wav),
        "pause_duration_sec": 0.22,
        "pause_range_sec": [0.20, 0.26],
        "room_tone_source": "extracted_real",
        "sentences": sentences,
        "events": events,
    })

    if build_edl:
        S4.run_step4(
            pdir,
            track="store",
            j_cut_frames=2,
            style_id=style_id,
            edit_profile="documentary",
            enforce_broll_gate=True,
            allow_broll_mismatch=False,
        )

    write_json(pdir / "08_mix_metrics.json", {
        "step": "08_mix_audio",
        "master_wav": str(master_wav),
        "duration_sec": 12.0,
        "integrated_lufs": -14.2,
        "true_peak_dbtp": -1.5,
    })

    return clip_a, clip_b1, master_wav


class TestUxIter3PipelineAndScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_ux_iter3_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    # ── 1. 新 CLI 参数解析与夹紧边界 ────────────────────────────────────────
    def test_01_cli_parser_new_flags_defaults_and_clamping(self) -> None:
        parser = RP.build_argument_parser()

        # 老默认 100% 兼容
        args_def = parser.parse_args([])
        self.assertEqual(args_def.interaction_mode, "balanced")
        self.assertIsNone(args_def.creative_brief)
        self.assertEqual(args_def.hook_sample_sec, 6.0)
        self.assertFalse(args_def.single_episode)
        self.assertEqual(args_def.pick, "")
        rt_def = RP.resolve_runtime_modes(args_def)
        self.assertEqual(rt_def["interaction_mode"], "balanced")
        self.assertEqual(rt_def["hook_sample_sec"], 6.0)
        self.assertEqual(rt_def["creative_mode"], "editorial")

        # 全部新 flag 与两个新 --mode
        for im in ("guided", "balanced", "autopilot"):
            a_im = parser.parse_args(["--interaction-mode", im])
            self.assertEqual(a_im.interaction_mode, im)

        a_sb = parser.parse_args([
            "--mode", "storyboard",
            "--interaction-mode", "guided",
            "--creative-brief", "/tmp/brief.json",
        ])
        self.assertEqual(a_sb.mode, "storyboard")
        self.assertEqual(a_sb.interaction_mode, "guided")
        self.assertEqual(a_sb.creative_brief, "/tmp/brief.json")

        a_hs = parser.parse_args([
            "--mode", "hook-sample",
            "--hook-sample-sec", "8.5",
        ])
        self.assertEqual(a_hs.mode, "hook-sample")
        self.assertEqual(a_hs.hook_sample_sec, 8.5)
        self.assertEqual(RP.resolve_runtime_modes(a_hs)["hook_sample_sec"], 8.5)

        a_se = parser.parse_args(["--entry", "new", "--single-episode", "--pick", "B"])
        self.assertEqual(a_se.entry, "new")
        self.assertTrue(a_se.single_episode)
        self.assertEqual(a_se.pick, "B")

        # --hook-sample-sec 安全夹紧 [3.0, 12.0]
        self.assertEqual(RP._clamp_hook_sample_sec(1.0), 3.0)
        self.assertEqual(RP._clamp_hook_sample_sec(-5.0), 3.0)
        self.assertEqual(RP._clamp_hook_sample_sec(6.0), 6.0)
        self.assertEqual(RP._clamp_hook_sample_sec(18.5), 12.0)
        self.assertEqual(RP._clamp_hook_sample_sec(float("nan")), 6.0)
        self.assertEqual(RP._clamp_hook_sample_sec(None), 6.0)

    # ── 2. interaction_mode 持久化继承 + guided 自动确认单门禁 vs balanced 兼容 ──
    def test_02_guided_confirm_gate_vs_balanced_and_mode_persistence(self) -> None:
        # 2.1 门禁判定逻辑矩阵
        self.assertTrue(RP.should_require_plan_confirm("guided", require_plan_confirm=False, non_interactive=False))
        self.assertFalse(RP.should_require_plan_confirm("guided", require_plan_confirm=False, non_interactive=True))
        self.assertTrue(RP.should_require_plan_confirm("guided", require_plan_confirm=True, non_interactive=True))
        self.assertFalse(RP.should_require_plan_confirm("balanced", require_plan_confirm=False, non_interactive=False))
        self.assertTrue(RP.should_require_plan_confirm("balanced", require_plan_confirm=True, non_interactive=False))
        self.assertFalse(RP.should_require_plan_confirm("autopilot", require_plan_confirm=False, non_interactive=False))

        # 2.2 持久化继承：未显式传参时继承 approval_lock.json，显式传参时覆写持久化
        pdir = self.root / "mode_inherit"
        pdir.mkdir()
        self.assertEqual(RP.resolve_interaction_mode(pdir, "balanced", explicit_cli=False), "balanced")
        self.assertFalse((pdir / WG.LOCK_FILENAME).exists(), "未显式传参且无锁文件时不应多余写锁文件")

        self.assertEqual(RP.resolve_interaction_mode(pdir, "guided", explicit_cli=True), "guided")
        self.assertEqual(read_json(pdir / WG.LOCK_FILENAME)["interaction_mode"], "guided")
        # 后续运行未传 --interaction-mode，安全继承 guided
        self.assertEqual(RP.resolve_interaction_mode(pdir, "balanced", explicit_cli=False), "guided")
        # 后续显式改回 autopilot，正确覆写持久化
        self.assertEqual(RP.resolve_interaction_mode(pdir, "autopilot", explicit_cli=True), "autopilot")
        self.assertEqual(read_json(pdir / WG.LOCK_FILENAME)["interaction_mode"], "autopilot")

        # 2.3 真实 CLI 走查：guided 模式未确认 00_confirm_plan.md 时自动阻断（退出码 3）并产出确认单与 2×2 风格卡
        ffmpeg_bin = find_bin("ffmpeg")
        if ffmpeg_bin:
            ws_root = self.root / "ws_guided_gate"
            raw_d = self.root / "raw_guided"
            _make_synthetic_clip(ffmpeg_bin, raw_d / "clip_01.mp4", dur=3.0)
            script_p = self.root / "guided_script.json"
            write_json(script_p, {
                "sentences": [
                    {"id": "s1", "text": "每天现磨鲜奶咖啡，先确认台词再动手剪。", "start_sec": 0.2, "end_sec": 2.6}
                ]
            })
            env_clean = dict(**{k: v for k, v in __import__("os").environ.items() if k != "SVS_NON_INTERACTIVE"})
            proc = subprocess.run(
                [
                    sys.executable, str(RUN_PIPELINE_PY),
                    "--account", "gate_demo",
                    "--project-id", "p_gate",
                    "--workspace-root", str(ws_root),
                    "--raw-dir", str(raw_d),
                    "--script-json", str(script_p),
                    "--mode", "full",
                    "--interaction-mode", "guided",
                    "--no-vision-package",
                    "--no-polish",
                ],
                capture_output=True, text=True, env=env_clean,
            )
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            pdir_gate = ws_root / "accounts" / "gate_demo" / "projects" / "p_gate" / "pipeline"
            self.assertTrue((pdir_gate / "00_confirm_plan.md").is_file())
            self.assertTrue((pdir_gate / "00_style_menu_card.jpg").is_file())
            self.assertFalse((pdir_gate / "output_final.mp4").exists(), "未确认方案前绝不可盲目全片渲染")
            lock_doc = read_json(pdir_gate / "approval_lock.json")
            self.assertEqual(lock_doc["interaction_mode"], "guided")
            self.assertEqual(lock_doc["dialogue_stage"], "scripting")

    # ── 3. --creative-brief 三路解析 + plan-only 2×2 对比卡安全降级 ──────────
    def test_03_creative_brief_resolution_and_style_menu_card_degradation(self) -> None:
        acct_dir = self.root / "acct_pref_test"
        pdir_explicit = acct_dir / "projects" / "p_exp" / "pipeline"
        pdir_prefill = acct_dir / "projects" / "p_pre" / "pipeline"
        pdir_empty = self.root / "acct_none" / "projects" / "p_none" / "pipeline"
        for d in (pdir_explicit, pdir_prefill, pdir_empty):
            d.mkdir(parents=True)

        # 3.1 无 brief 且无账号偏好 -> 返回 None，零额外落盘
        self.assertIsNone(RP._resolve_and_sync_creative_brief(pdir_empty, account_dir=pdir_empty.parents[2]))
        self.assertFalse((pdir_empty / "00_creative_brief.json").exists())

        # 3.2 显式 --creative-brief -> 同步落盘至 pipeline_dir
        ext_brief_p = self.root / "external_brief.json"
        write_json(ext_brief_p, {
            "goal": "store_leads",
            "audience": "周边社区重视卫生和食材新鲜的宝妈",
            "tone": "warm_story",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "faceless"},
            "platform_and_ref": {"platform": "xiaohongshu"},
            "taboos": ["不要花字", "别快切"],
        })
        b_exp = RP._resolve_and_sync_creative_brief(
            pdir_explicit, explicit_brief_path=ext_brief_p, account_dir=acct_dir,
        )
        self.assertIsNotNone(b_exp)
        self.assertTrue((pdir_explicit / "00_creative_brief.json").is_file())
        self.assertTrue((pdir_explicit / "00_创作沟通单.md").is_file())
        self.assertTrue(b_exp["derived_constraints"]["no_flower_text"])

        # 3.3 账号常驻偏好自动回填（无需传 --creative-brief）
        CB.save_account_prefs(acct_dir, b_exp)
        b_pre = RP._resolve_and_sync_creative_brief(
            pdir_prefill, account_dir=acct_dir, cli_overrides={"topic": "新批次鲜奶上架实拍"},
        )
        self.assertIsNotNone(b_pre)
        self.assertTrue(b_pre["account_prefs_applied"])
        self.assertEqual(b_pre["topic"], "新批次鲜奶上架实拍")
        self.assertIn("不要花字", b_pre["taboos"])

        # 3.4 2×2 风格对比卡生成（结合 Brief faceless + warm_story）及异常安全降级
        card_p = RP._maybe_render_style_menu_card(pdir_explicit, "store", brief=b_exp)
        self.assertIsNotNone(card_p)
        self.assertTrue(card_p.is_file())
        with Image.open(card_p) as im:
            self.assertEqual(im.size, (1080, 1440))

        with mock.patch.object(RP, "render_style_menu_card", side_effect=RuntimeError("mock boom")):
            degraded = RP._maybe_render_style_menu_card(pdir_explicit, "store", brief=b_exp)
            self.assertIsNone(degraded, "风格对比卡异常必须安全降级返回 None 绝不阻塞主流程")

    # ── 4. write_decisions_made 对照 Brief 逐条大白话回显 ────────────────────
    def test_04_write_decisions_made_echoes_brief_plain_cn(self) -> None:
        pdir = self.root / "decisions_brief"
        pdir.mkdir()
        CB.save_creative_brief(pdir, {
            "goal": "store_leads",
            "audience": "周边 3 公里写字楼喜欢真鲜奶咖啡的上班族",
            "tone": "warm_story",
            "duration_and_face": {"target_duration_band": "15-30s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "xiaohongshu", "reference_vibe": "干净清爽、有日常温度"},
            "taboos": ["不要花字", "别快切", "控制在25秒以内", "不提竞品"],
        })
        write_json(pdir / "01_manifest.json", {"hdr_tonemapped_count": 1})
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 18.0,
            "room_tone_source": "extracted_real",
            "pause_range_sec": [0.20, 0.25],
            "bgm": {"file": "warm_cafe.wav", "dual_bgm_applied": False},
            "sentences": [
                {"id": "s1", "text": "每天早上现磨鲜奶拿铁，喝着踏实又顺口。"},
                {"id": "s2", "text": "路过写字楼楼下两分钟就能带走。"},
            ],
        })
        write_json(pdir / "04_edl.json", {
            "total_duration_sec": 18.0,
            "j_cut_applied_count": 2,
            "punch_in_count": 0,
            "clips": [
                {"clip_id": "c1", "track_role": "a_roll", "duration_sec": 6.0},
                {"clip_id": "c2", "track_role": "b_roll", "duration_sec": 6.0},
                {"clip_id": "c3", "track_role": "b_roll", "duration_sec": 6.0},
            ],
        })
        write_json(pdir / "05_subtitles.json", {
            "template_name": "STYLE_23 · 温柔居中白字",
            "font_path": "SourceHanSansCN-Bold.otf",
        })
        write_json(pdir / "06_packaging.json", {
            "budget": {"used_sfx_cues": 2, "used_visual_elements": 0},
            "visual_elements": [],
        })
        write_json(pdir / "07_color_plan.json", {"lut_strength": 0.6})
        write_json(pdir / "09_title_cover.json", {"best_frame_meta": {"score": 91.5}})
        write_json(pdir / "10_qa_report.json", {
            "pass_count": 24, "total_checks": 24,
            "approval_status": "MACHINE_PASS_PENDING_HUMAN",
            "deliverables": {"jianying": {"status": "PASS"}, "hyperframes": {"status": "NOT_REQUESTED"}},
        })

        out_md = RP.write_decisions_made(pdir, "store")
        self.assertTrue(out_md.is_file())
        txt = out_md.read_text(encoding="utf-8")

        # 校验大白话小节与 5 大锚点逐条兑现
        self.assertIn("## 你提的要求 → 本次怎么兑现的", txt)
        self.assertIn("同城引流到店", txt)
        self.assertIn("周边 3 公里写字楼喜欢真鲜奶咖啡的上班族", txt)
        self.assertIn("温柔慢叙事", txt)
        self.assertIn("18.0 秒", txt)
        self.assertIn("25 秒", txt)
        self.assertIn("真人出镜约占 33%", txt)
        self.assertIn("实拍特写与空镜画面约占 67%", txt)
        self.assertIn("花字与贴纸数量为 0 处", txt)
        self.assertIn("平均每镜停留约 6.0 秒", txt)
        self.assertIn("未出现「竞品」", txt)

        # 100% 通过 validate_plain_cn 与 DELIVERABLE_META_RE 零黑话零泄漏校验
        self.assertEqual(PAC.find_jargon_hits(txt), [])
        PAC.validate_plain_cn(txt, "decisions_made.md")
        self.assertEqual(DELIVERABLE_META_RE.findall(txt), [], txt)

        # 无 00_creative_brief.json 时保持老输出结构不变（不强插多余小节）
        (pdir / "00_creative_brief.json").unlink()
        out_legacy = RP.write_decisions_made(pdir, "store")
        txt_legacy = out_legacy.read_text(encoding="utf-8")
        self.assertNotIn("## 你提的要求 → 本次怎么兑现的", txt_legacy)
        PAC.validate_plain_cn(txt_legacy, "decisions_made_legacy.md")

    # ── 5. 剧本 A（实体店零素材）：Brief -> --single-episode 3 选 1 -> 单集脚本与拍摄卡 ──
    def test_05_scenario_a_store_zero_footage_single_episode_e2e(self) -> None:
        ws_root = self.root / "ws_scenario_a"
        acct_dir = ws_root / "accounts" / "coffee_owner"
        brief_seed = self.root / "scenario_a_brief.json"
        write_json(brief_seed, {
            "goal": "store_leads",
            "audience": "周边写字楼爱喝真鲜奶现磨咖啡的上班族",
            "tone": "casual_chat",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "douyin", "reference_vibe": "像跟熟客聊天一样实在"},
            "taboos": ["不要花字", "别快切"],
            "industry": "coffee_bakery",
            "offer": "每天现磨鲜奶拿铁与手工欧包",
            "topic": "鲜奶拿铁和植脂末差别在哪",
        })

        # 第 1 步：--entry new --single-episode 先出 3 个具体事件选题 + 2×2 风格对比卡（绝不砸 40 文件）
        r1 = subprocess.run(
            [
                sys.executable, str(RUN_PIPELINE_PY),
                "--account", "coffee_owner",
                "--project-id", "ep01",
                "--workspace-root", str(ws_root),
                "--entry", "new",
                "--single-episode",
                "--interaction-mode", "guided",
                "--creative-brief", str(brief_seed),
                "--track", "store",
                "--industry", "coffee_bakery",
                "--offer", "每天现磨鲜奶拿铁与手工欧包",
                "--non-interactive",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        pdir = acct_dir / "projects" / "ep01" / "pipeline"
        self.assertTrue((pdir / "00_creative_brief.json").is_file())
        self.assertTrue((pdir / "00_episode_options.json").is_file())
        self.assertTrue((pdir / "00_选题三选一.md").is_file())
        self.assertTrue((pdir / "00_style_menu_card.jpg").is_file())

        # 严禁开局砸出 4 周日历与 40+ 文件
        self.assertFalse((pdir / "calendar_cards").exists())
        self.assertFalse((pdir / "00_content_calendar_4w.md").exists())
        files_step1 = [p for p in pdir.rglob("*") if p.is_file()]
        self.assertLess(len(files_step1), 15, f"三选一阶段文件数过多: {[p.name for p in files_step1]}")

        opts = read_json(pdir / "00_episode_options.json")["options"]
        self.assertEqual([o["option_id"] for o in opts], ["A", "B", "C"])
        lock1 = read_json(pdir / "approval_lock.json")
        self.assertEqual(lock1["interaction_mode"], "guided")
        self.assertEqual(lock1["dialogue_stage"], "topic_pick")

        # 第 2 步：用户挑中选项 B -> 只围绕这 1 集产出自然口播稿与手机拍摄卡（自动继承 guided + Brief）
        r2 = subprocess.run(
            [
                sys.executable, str(RUN_PIPELINE_PY),
                "--account", "coffee_owner",
                "--project-id", "ep01",
                "--workspace-root", str(ws_root),
                "--entry", "new",
                "--single-episode",
                "--pick", "B",
                "--non-interactive",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        for fn in ("00_口播纯享稿.txt", "00_拍摄执行方案.md", "shot_card.md", "shot_card.json", "00_confirm_plan.md"):
            self.assertTrue((pdir / fn).is_file(), f"缺少单集产物 {fn}")
        self.assertFalse((pdir / "calendar_cards").exists())
        files_step2 = [p for p in pdir.rglob("*") if p.is_file()]
        self.assertLess(len(files_step2), 25, f"单集聚焦总文件数不得砸出 40+ 文件: {len(files_step2)}")

        lock2 = read_json(pdir / "approval_lock.json")
        self.assertEqual(lock2["interaction_mode"], "guided")
        self.assertEqual(lock2["dialogue_stage"], "scripting")

        # 全目录文本交付物零黑话、零隐私泄漏
        leak_re = re.compile("|".join(LEAK_REGEX_PATTERNS), re.IGNORECASE)
        for doc_p in pdir.rglob("*"):
            if doc_p.is_file() and doc_p.suffix.lower() in (".md", ".txt"):
                txt = doc_p.read_text(encoding="utf-8")
                self.assertEqual(PAC.find_jargon_hits(txt), [], f"{doc_p.name} 含黑话")
                self.assertEqual(leak_re.findall(txt), [], f"{doc_p.name} 含泄漏")

    # ── 6. 剧本 B（手机杂乱存货 + 禁花字雷区）：Brief -> 2×2 风格卡 -> storyboard -> 6s hook-sample ──
    def test_06_scenario_b_messy_footage_no_flower_storyboard_and_hook_sample_e2e(self) -> None:
        ffmpeg_bin = find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("需要 ffmpeg 实测故事板抽帧与 6 秒真效果微试样渲染")

        proj_dir = self.root / "scenario_b_proj"
        pdir = proj_dir / "pipeline"
        brief_b = {
            "goal": "store_leads",
            "audience": "周边社区喜欢安静喝咖啡的熟客",
            "tone": "warm_story",
            "duration_and_face": {"target_duration_band": "15-30s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "xiaohongshu", "reference_vibe": "温柔克制、画面干净"},
            "taboos": ["不要花字", "别快切"],
        }
        _seed_prepared_12s_pipeline(pdir, ffmpeg_bin, style_id="style_23", brief=brief_b, build_edl=False)

        # 6.1 2×2 看图选风格对比卡：结合 Brief 置顶 warm_story 契合款在 A 位
        card_res = ASS.render_style_menu_card(
            ASS.load_library(), "store", pdir / "00_style_menu_card.jpg", has_aroll=True, brief=brief_b,
        )
        self.assertTrue(card_res["ok"])
        self.assertTrue(card_res["styles"][0]["recommended_by_brief"])
        self.assertEqual(card_res["styles"][0]["style_id"], "style_23")

        # 6.2 --mode storyboard：自动跑通 Step 4（带 Brief 别快切生效）生成图文分镜故事板，绝不渲染全片
        r_sb = subprocess.run(
            [
                sys.executable, str(RUN_PIPELINE_PY),
                "--project-dir", str(proj_dir),
                "--mode", "storyboard",
                "--interaction-mode", "guided",
                "--track", "store",
                "--non-interactive",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_sb.returncode, 0, r_sb.stdout + r_sb.stderr)
        sb_jpg = pdir / "04_storyboard_sheet.jpg"
        sb_md = pdir / "04_storyboard.md"
        self.assertTrue((pdir / "04_edl.json").is_file())
        self.assertTrue(sb_jpg.is_file())
        self.assertTrue(sb_md.is_file())
        self.assertFalse((pdir / "output_final.mp4").exists(), "storyboard 模式绝不可触发全片渲染")
        edl_b = read_json(pdir / "04_edl.json")
        self.assertTrue((edl_b.get("creative_brief_applied") or {}).get("calm_pacing"))
        with Image.open(sb_jpg) as im_sb:
            self.assertEqual(im_sb.width, 1200)
            self.assertGreater(im_sb.height, 400)
        PAC.validate_plain_cn(sb_md.read_text(encoding="utf-8"), "04_storyboard.md")

        # 再次运行 --mode storyboard 复用已锁定 04_edl.json（SHA-256 严格不变）
        edl_sha_locked = sha256_file(pdir / "04_edl.json")
        r_sb2 = subprocess.run(
            [
                sys.executable, str(RUN_PIPELINE_PY),
                "--project-dir", str(proj_dir),
                "--mode", "storyboard",
                "--track", "store",
                "--non-interactive",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_sb2.returncode, 0, r_sb2.stdout + r_sb2.stderr)
        self.assertEqual(sha256_file(pdir / "04_edl.json"), edl_sha_locked)

        lock_sb = read_json(pdir / "approval_lock.json")
        self.assertEqual(lock_sb["dialogue_stage"], "storyboard")
        self.assertTrue(any(it.get("type") == "stop1b_storyboard" for it in lock_sb["interruptions"]))

        # 6.3 --mode hook-sample：自动补跑 Step 5/6/7（带禁花字 Brief 生效），产出 6 秒 100% 真效果 09_hook_sample.mp4 + .json
        r_hs = subprocess.run(
            [
                sys.executable, str(RUN_PIPELINE_PY),
                "--project-dir", str(proj_dir),
                "--mode", "hook-sample",
                "--hook-sample-sec", "6.0",
                "--track", "store",
                "--non-interactive",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_hs.returncode, 0, r_hs.stdout + r_hs.stderr)

        # 验证禁花字雷区真实生效（Step 6 花字数为 0）
        pkg_doc = read_json(pdir / "06_packaging.json")
        self.assertEqual(int((pkg_doc.get("budget") or {}).get("used_visual_elements", -1)), 0)
        self.assertTrue((pkg_doc.get("creative_brief_applied") or {}).get("no_flower_text_enforced"))

        # 验证 09_hook_sample.mp4 & 09_hook_sample.json 真效果输出
        hs_mp4 = pdir / "09_hook_sample.mp4"
        hs_json = pdir / "09_hook_sample.json"
        self.assertTrue(hs_mp4.is_file() and hs_mp4.stat().st_size > 10_000)
        self.assertTrue(hs_json.is_file())
        self.assertFalse((pdir / "output_final.mp4").exists(), "hook-sample 模式绝不可顺带触发全片渲染")

        meta = read_json(hs_json)
        self.assertTrue(meta["ok"])
        self.assertTrue(meta["full_effects_enabled"])
        self.assertEqual(meta["stripped_effects"], [])
        self.assertGreaterEqual(meta["duration_sec"], 4.5)
        self.assertLessEqual(meta["duration_sec"], 7.5)

        probe = ffprobe_media(hs_mp4)
        v_s = next(s for s in probe["streams"] if s.get("codec_type") == "video")
        a_s = next(s for s in probe["streams"] if s.get("codec_type") == "audio")
        self.assertEqual((int(v_s["width"]), int(v_s["height"])), (1080, 1920))
        self.assertIsNotNone(a_s)
        self.assertAlmostEqual(media_duration_sec(probe), meta["duration_sec"], delta=0.4)

        lock_hs = read_json(pdir / "approval_lock.json")
        self.assertEqual(lock_hs["interaction_mode"], "guided")
        self.assertEqual(lock_hs["dialogue_stage"], "hook_sample")
        self.assertTrue(any(it.get("type") == "stop2b_hook_sample" for it in lock_hs["interruptions"]))

    # ── 7. 剧本 C（看试样后多轮微调）：guided 3 轮讨论 + 局部改片参数 + QA interrupt_budget PASS + 决定回显 ──
    def test_07_scenario_c_guided_multiround_refine_qa_and_decisions_e2e(self) -> None:
        ffmpeg_bin = find_bin("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("需要 ffmpeg 实测 QA interrupt_budget 验收")

        proj_dir = self.root / "scenario_c_proj"
        pdir = proj_dir / "pipeline"
        brief_c = {
            "goal": "store_leads",
            "audience": "周边 3 公里写字楼喜欢现磨鲜奶咖啡的上班族",
            "tone": "warm_story",
            "duration_and_face": {"target_duration_band": "15-30s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "douyin", "reference_vibe": "像安静手冲记录、干净克制"},
            "taboos": ["不要花字", "别快切", "控制在20秒以内", "不提竞品"],
        }
        _seed_prepared_12s_pipeline(pdir, ffmpeg_bin, style_id="style_23", brief=brief_c)

        # 7.1 guided 模式记录 3 轮同阶段讨论 + 多次关键里程碑停点（零惩罚）
        WG.set_interaction_mode(pdir, "guided")
        WG.record_stop_once(pdir, "stop0_brief", "对齐 6 锚点创作沟通单")
        WG.record_stop_once(pdir, "stop1_script", "确认口播台词与方向")
        WG.record_stop_once(pdir, "stop1b_storyboard", "核对图文分镜故事板")
        WG.record_stop_once(pdir, "stop2b_hook_sample", "查看开头 6 秒真效果微试样")
        for idx_round, (note, dec) in enumerate([
            ("第 1 轮看试样：确认不要任何花字，画面更干净", "锁定零花字"),
            ("第 2 轮看试样：镜头切得够稳，保留当前 4 段分镜不动", "启用 --keep-edl"),
            ("第 3 轮看试样：整体柔和耐看，准备按同参数出全片", "确认进入全片终审"),
        ], start=1):
            WG.record_discussion(pdir, "hook_sample", summary=note, decision=dec)
        WG.record_stop_once(pdir, "stop3_final", "成片终审确认")

        stop_res = WG.audit_stops(pdir)
        self.assertTrue(stop_res["passed"], stop_res)
        self.assertEqual(stop_res["interaction_mode"], "guided")
        self.assertEqual(stop_res["discussion_count"], 3)
        self.assertEqual(stop_res["count"], 5)
        self.assertFalse(stop_res["over_budget"])

        # 7.2 局部改片参数验证：只换视觉层时 03_audio_events / 04_edl 保持原封不动
        parser = RP.build_argument_parser()
        tweak_args = parser.parse_args([
            "--mode", "reedit-visuals",
            "--keep-edl",
            "--no-flower-text",
            "--style-id", "style_23",
            "--interaction-mode", "guided",
        ])
        self.assertEqual(tweak_args.mode, "reedit-visuals")
        self.assertTrue(tweak_args.keep_edl)
        self.assertTrue(tweak_args.no_flower_text)
        self.assertEqual(tweak_args.interaction_mode, "guided")

        ae_sha_before = sha256_file(pdir / "03_audio_events.json")
        edl_sha_before = sha256_file(pdir / "04_edl.json")
        S5.run_step5(pdir, track="store", template_id="style_23")
        S6.run_step6(pdir, style_id="style_23", no_flower_text=True, keep_manual_texts=True)
        S7.run_step7(pdir, track="store", style_id="style_23")
        self.assertEqual(sha256_file(pdir / "03_audio_events.json"), ae_sha_before)
        self.assertEqual(sha256_file(pdir / "04_edl.json"), edl_sha_before)

        # 7.3 qa_inspector interrupt_budget 在 guided 多轮讨论下 PASS
        final_mp4 = pdir / "output_final.mp4"
        _make_synthetic_clip(ffmpeg_bin, final_mp4, dur=12.0, with_audio=True)
        write_json(pdir / "09_title_cover.json", {
            "titles": ["清晨现磨真鲜奶拿铁"],
            "best_frame_meta": {"score": 90.0},
        })
        mock_bb = {
            "all_passed": True,
            "checks": [
                {"id": "bb_audio_master", "name": "[黑盒] 声学播控", "status": "PASS", "measured": "ok", "threshold": "ok"},
                {"id": "bb_compliance_and_license", "name": "[黑盒] 合规与授权", "status": "PASS", "measured": "ok", "threshold": "ok", "detail": {}},
            ],
        }
        with mock.patch.object(IV, "run_blackbox_verification", return_value=mock_bb):
            qa_rep = QA.inspect_video(pdir, video_path=final_mp4, export_mode="mp4")

        ib_chk = next((c for c in qa_rep["checks"] if c.get("id") == "interrupt_budget"), None)
        self.assertIsNotNone(ib_chk)
        self.assertEqual(ib_chk["status"], "PASS", ib_chk)
        self.assertIn("自由探讨 3 轮", ib_chk["measured"])

        # 7.4 《我替你做的决定》对照 Brief 逐条兑现回显（100% 大白话零泄漏）
        dec_p = RP.write_decisions_made(pdir, "store")
        dec_txt = dec_p.read_text(encoding="utf-8")
        self.assertIn("## 你提的要求 → 本次怎么兑现的", dec_txt)
        self.assertIn("花字与贴纸数量为 0 处", dec_txt)
        self.assertIn("已核对切镜温和稳定", dec_txt)
        self.assertIn("12.0 秒", dec_txt)
        self.assertIn("未出现「竞品」", dec_txt)
        PAC.validate_plain_cn(dec_txt, "decisions_made.md")
        self.assertEqual(DELIVERABLE_META_RE.findall(dec_txt), [])
        self.assertEqual(QA.scan_deliverable_leaks(pdir, include_qa_report_md=True), [])

    # ── 8. style_lock 兼容与本轮专属文件红线静态自检 ──────────────────────────
    def test_08_style_lock_compat_and_owned_files_redlines(self) -> None:
        # 严格保护 DEFAULT_CREATIVE_MODE 与 editorial 提示语
        self.assertEqual(SL.DEFAULT_CREATIVE_MODE, "replica")
        self.assertEqual(SL.CREATIVE_MODES, ("replica", "editorial"))
        rep_ed_ok = SL.render_report({
            "ok": True,
            "style_id": "style_01",
            "style_name_cn": "测试样式",
            "creative_mode": "editorial",
            "deviations": [],
            "waived": [],
            "relaxed": [{"field": "applied.broll_overlay_ratio_target"}],
            "notes": [],
        })
        self.assertIn("PASS", rep_ed_ok)
        self.assertIn("Design Tokens", rep_ed_ok)
        self.assertIn("弹性放行", rep_ed_ok)

        # 红线扫描：零个人家目录绝对路径、零私有草稿字面量
        bad_home = "/" + "Users/"
        owned_files = [
            SCRIPTS_DIR / "run_pipeline.py",
            SCRIPTS_DIR / "style_lock.py",
            Path(__file__).resolve(),
        ]
        for fp in owned_files:
            src = fp.read_text(encoding="utf-8")
            self.assertNotIn(bad_home, src, f"{fp.name} 严禁包含本机绝对路径")


if __name__ == "__main__":
    unittest.main()
