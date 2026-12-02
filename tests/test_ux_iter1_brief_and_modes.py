#!/usr/bin/env python3
"""Iter 0 收尾 + Iter 1 核心机制重构专项回归测试：
1. Iter 0 收尾：
   - workflow_guard.TEMP_PROCESS_FILES 包含 08_voice_enhanced.wav，tidy_workspace 正常清理；
   - check_and_setup --download-audio-models（3 套轻量 ONNX + 最小体积校验 + 已存在跳过 + 失败温和降级）与 --check-only 双 ONNX 状态汇报。
2. I1.2 创作目标沟通单（creative_brief.py）：
   - 6 锚点落盘 00_creative_brief.json 与 100% 大白话 00_创作沟通单.md（过 validate_plain_cn，零黑话/零内部枚举/零 Agent）；
   - 雷区自动解析 derived_constraints（no_flower_text / calm_pacing / max_duration_sec / prefer_broll_boost）；
   - 账号级常驻偏好 save_account_prefs / load_account_prefs / prefill_brief 跨项目回填与 CLI save/show/prefill。
3. I1.1 + I1.3 三档协作节奏（workflow_guard.py + qa_inspector.py）：
   - guided / balanced / autopilot 模式分流：
     * 默认 balanced（护航 1,003+ 老单测）：<=3 PASS，超 3 次或重复停点 FAIL；
     * guided：无对齐留痕 FAIL；有创作沟通单/确认/讨论后，5 轮同阶段自由讨论 + 多次里程碑停点依然 PASS；
     * autopilot：0~1 次停点 PASS，>=2 次 FAIL；
   - 9 级 dialogue_stage、新里程碑 STOP_TYPES 与 record_discussion 零惩罚；
   - qa_inspector.inspect_video() interrupt_budget 模式感知与 10_qa_report.md 零黑话。
4. 确认单与进度卡去黑话 & 动态驱动：
   - 00_confirm_plan.md 彻底消除 00_vision_labels.json / vision/grids/ / Agent，同时保留“大模型还没判”语义；
   - render_progress_card() 动态轨道默认款、无“01 号门店爆款款”硬编码、融合 Brief 与 dialogue_stage、预览阶段透明标注 6 秒真效果微试样。
5. I1.3 零素材单集聚焦共创（plan_account_calendar.py）：
   - build_single_episode_options() 产出 3 个差异化具体事件选题（A/B/C，含事件主线 + 适合画面 + 为什么能留人），支持不露脸与双轨隔离；
   - --single-episode 先只产 3 选题卡（不砸 calendar_cards/ 40+ 文件），选定 --pick 后只围绕 1 条出自然口语稿（告别“做这行8年了”）与单集拍摄卡；
   - 不传 --single-episode 保持 4 周 12 集日历零回归。
6. 仓库红线静态扫描：全部 6 个文件零个人家目录绝对路径、零私有草稿字面量。
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_and_setup as CAS  # noqa: E402
from common import ASSETS_DIR, DELIVERABLE_META_RE, LEAK_REGEX_PATTERNS, read_json, write_json  # noqa: E402
import creative_brief as CB  # noqa: E402
import plan_account_calendar as PAC  # noqa: E402
from qa_inspector import inspect_video  # noqa: E402
import workflow_guard as WG  # noqa: E402


def _make_valid_mp4(out_mp4: Path, dur: float = 2.0) -> None:
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=gray:s=1080x1920:r=30:d={dur}",
        "-f", "lavfi", "-i", f"sine=f=330:d={dur}:r=48000",
        "-af", "volume=-14dB,aformat=channel_layouts=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(out_mp4),
    ], check=True)


class _FakeHttpResp(io.BytesIO):
    def __enter__(self) -> "_FakeHttpResp":
        return self

    def __exit__(self, *args) -> None:
        self.close()


class TestUxIter1BriefAndModes(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_ux_iter1_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    # ── 1. Iter 0 收尾 ──────────────────────────────────────────────────────
    def test_01_temp_process_files_includes_voice_enhanced_and_tidy_cleans_it(self) -> None:
        self.assertIn("08_voice_enhanced.wav", WG.TEMP_PROCESS_FILES)
        pdir = self.root / "tidy_pipe"
        out_dir = self.root / "tidy_out"
        pdir.mkdir()
        enh = pdir / "08_voice_enhanced.wav"
        enh.write_bytes(b"RIFF" + b"\x00" * 4096)
        (pdir / "output_final.mp4").write_bytes(b"fake-final-mp4")

        rep = WG.tidy_workspace(pdir, out_dir=out_dir)
        self.assertFalse(enh.exists())
        self.assertIn("08_voice_enhanced.wav", rep["removed_paths"])

    def test_02_check_and_setup_onnx_status_and_download_audio_models(self) -> None:
        models_root = self.root / "models"
        # 1) 空目录：双引擎均汇报未就绪
        st_empty = CAS.inspect_audio_onnx_status(models_root=models_root)
        self.assertFalse(st_empty["speech_enhance"]["ready"])
        self.assertFalse(st_empty["dnsmos"]["ready"])
        self.assertEqual(st_empty["speech_enhance"]["discovered_models"], [])
        self.assertEqual(st_empty["dnsmos"]["discovered_models"], [])

        # 2) mock 下载：体积不足拒绝，达标落盘，再次运行已存在跳过
        payload_by_name = {
            "dpdfnet2_48khz_hr.onnx": b"D" * 5_000_050,
            "gtcrn_simple.onnx": b"G" * 200_050,
            "sig_bak_ovr.onnx": b"S" * 500_050,
        }
        calls: list[str] = []

        def _fake_urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls.append(url)
            for fname, data in payload_by_name.items():
                if fname in url:
                    return _FakeHttpResp(data)
            raise RuntimeError("404")

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res_dl = CAS.ensure_audio_onnx_models_ready(
                download=True,
                offline=False,
                models_root=models_root,
            )
        self.assertTrue(res_dl["speech_enhance"]["ready"])
        self.assertEqual(res_dl["speech_enhance"]["active_model"], "dpdfnet2_48khz_hr.onnx")
        self.assertIn("dpdfnet2_48khz_hr.onnx", res_dl["speech_enhance"]["discovered_models"])
        self.assertIn("gtcrn_simple.onnx", res_dl["speech_enhance"]["discovered_models"])
        self.assertTrue(res_dl["dnsmos"]["ready"])
        self.assertEqual(res_dl["dnsmos"]["active_model"], "sig_bak_ovr.onnx")
        self.assertEqual(res_dl["downloads"]["dpdfnet2_48khz_hr.onnx"]["status"], "downloaded")
        self.assertEqual(res_dl["downloads"]["gtcrn_simple.onnx"]["status"], "downloaded")
        self.assertEqual(res_dl["downloads"]["sig_bak_ovr.onnx"]["status"], "downloaded")

        # 3) 再次调用已存在全部跳过，不再发起网络请求
        calls_before = len(calls)
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("已存在模型不应重复下载")):
            res_skip = CAS.ensure_audio_onnx_models_ready(
                download=True,
                offline=False,
                models_root=models_root,
            )
        self.assertEqual(len(calls), calls_before)
        for fname in payload_by_name:
            self.assertEqual(res_skip["downloads"][fname]["status"], "already_exists")

        # 4) 体积过小与网络异常时温和降级不抛异常、不阻塞
        bad_root = self.root / "models_bad"
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _FakeHttpResp(b"tiny")):
            res_small = CAS.ensure_audio_onnx_models_ready(download=True, offline=False, models_root=bad_root)
        self.assertFalse(res_small["speech_enhance"]["ready"])
        self.assertFalse(res_small["dnsmos"]["ready"])
        for fname in payload_by_name:
            self.assertIn("file_too_small", res_small["downloads"][fname]["status"])

        with mock.patch("urllib.request.urlopen", side_effect=OSError("network down")):
            res_net = CAS.ensure_audio_onnx_models_ready(download=True, offline=False, models_root=bad_root)
        self.assertFalse(res_net["speech_enhance"]["ready"])
        self.assertFalse(res_net["dnsmos"]["ready"])

        # 5) CLI --check-only 正常退出且清晰汇报双 ONNX 引擎状态
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_and_setup.py"), "--check-only"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("人声增强ONNX", proc.stdout)
        self.assertIn("DNSMOS质检", proc.stdout)

    # ── 2. 创作目标沟通单（I1.2） ───────────────────────────────────────────
    def test_03_creative_brief_six_anchors_constraints_account_prefs_and_cli(self) -> None:
        acct_dir = self.root / "acct_coffee"
        pdir1 = acct_dir / "projects" / "p1" / "pipeline"
        pdir2 = acct_dir / "projects" / "p2" / "pipeline"

        brief_in = {
            "goal": "store_leads",
            "audience": "周边写字楼喜欢真鲜奶现磨咖啡的上班族",
            "tone": "warm_story",
            "duration_and_face": {
                "target_duration_band": "35-60s",
                "face_mode": "faceless",
            },
            "platform_and_ref": {
                "platform": "xiaohongshu",
                "reference_vibe": "像安静的手冲咖啡日常记录，画面干干净净不喧闹",
            },
            "taboos": ["不要花字", "别快切", "不提竞品", "控制在42秒以内"],
            "topic": "鲜奶与植脂末冲出来差在哪",
            "offer": "每天现磨手冲咖啡与减糖烘焙面包",
            "industry": "coffee_bakery",
        }
        saved = CB.save_creative_brief(pdir1, brief_in, account_dir=acct_dir, sync_account_prefs=True, strict=True)
        b = saved["brief"]
        self.assertTrue(Path(saved["brief_json"]).is_file())
        self.assertTrue(Path(saved["brief_md"]).is_file())
        self.assertTrue(Path(saved["account_prefs_json"]).is_file())

        # 6 锚点 + 雷区自动解析 derived_constraints
        dc = b["derived_constraints"]
        self.assertTrue(dc["no_flower_text"])
        self.assertTrue(dc["calm_pacing"])
        self.assertEqual(dc["max_duration_sec"], 42)
        self.assertTrue(dc["prefer_broll_boost"])

        # 人读版 100% 大白话、零黑话、零 Agent、零内部枚举泄漏
        md_txt = Path(saved["brief_md"]).read_text(encoding="utf-8")
        self.assertEqual(PAC.find_jargon_hits(md_txt), [])
        PAC.validate_plain_cn(md_txt, "00_创作沟通单.md")
        self.assertIsNone(DELIVERABLE_META_RE.search(md_txt))
        for bad_tok in ("Agent", "store_leads", "warm_story", "faceless", "00_creative_brief.json"):
            self.assertNotIn(bad_tok, md_txt)
        self.assertIn("不要花字", md_txt)
        self.assertIn("42 秒", md_txt)

        # 账号级常驻偏好持久化与跨项目自动回填
        prefs = CB.load_account_prefs(acct_dir)
        self.assertEqual(prefs["goal"], "store_leads")
        self.assertEqual(prefs["tone"], "warm_story")
        self.assertIn("不提竞品", prefs["taboos"])

        filled = CB.prefill_brief(acct_dir, overrides={"topic": "新批次耶加雪菲开袋实拍"})
        self.assertTrue(filled["account_prefs_applied"])
        self.assertEqual(filled["audience"], brief_in["audience"])
        self.assertEqual(filled["duration_and_face"]["face_mode"], "faceless")
        self.assertEqual(filled["topic"], "新批次耶加雪菲开袋实拍")
        self.assertTrue(filled["derived_constraints"]["no_flower_text"])

        # CLI save / show / prefill 端到端测试
        cli_save = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "creative_brief.py"), "save",
                "--pipeline-dir", str(pdir2),
                "--account-dir", str(acct_dir),
                "--save-account-prefs",
                "--goal", "trust_edu",
                "--audience", "想学在家冲好一杯手冲咖啡的新手",
                "--tone", "sharp_insight",
                "--duration-band", "15-30s",
                "--face-mode", "mixed_broll",
                "--platform", "douyin",
                "--taboo", "不要花字、多拍实物",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_save.returncode, 0, cli_save.stderr)
        b2 = CB.load_creative_brief(pdir2)
        self.assertIsNotNone(b2)
        self.assertEqual(b2["goal"], "trust_edu")
        self.assertEqual(b2["derived_constraints"]["max_duration_sec"], 30)
        self.assertTrue(b2["derived_constraints"]["no_flower_text"])
        self.assertTrue(b2["derived_constraints"]["prefer_broll_boost"])
        self.assertFalse(b2["derived_constraints"]["calm_pacing"])

        cli_show = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "creative_brief.py"), "show", "--pipeline-dir", str(pdir2), "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_show.returncode, 0, cli_show.stderr)
        self.assertEqual(json.loads(cli_show.stdout)["tone"], "sharp_insight")

        pdir3 = acct_dir / "projects" / "p3" / "pipeline"
        cli_pre = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "creative_brief.py"), "prefill",
                "--account-dir", str(acct_dir),
                "--pipeline-dir", str(pdir3),
                "--topic", "水温差五度味道差多少",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_pre.returncode, 0, cli_pre.stderr)
        b3 = CB.load_creative_brief(pdir3)
        self.assertIsNotNone(b3)
        self.assertTrue(b3["account_prefs_applied"])
        self.assertEqual(b3["goal"], "trust_edu")
        self.assertEqual(b3["topic"], "水温差五度味道差多少")

    # ── 3. 三档协作节奏 + QA 适配（I1.1 + I1.3） ───────────────────────────
    def test_04_interaction_modes_audit_stops_and_qa_inspector(self) -> None:
        self.assertEqual(WG.INTERACTION_MODES, ("guided", "balanced", "autopilot"))
        self.assertEqual(len(WG.DIALOGUE_STAGES), 9)
        for st_t in ("stop0_brief", "stop1_script", "stop1b_storyboard", "stop2_blind_audio", "stop2_audio_or_shot", "stop2b_hook_sample", "stop3_final"):
            self.assertIn(st_t, WG.STOP_TYPES)

        # 3.1 默认兼容 balanced：<=3 PASS，超过 3 次 FAIL
        p_bal = self.root / "mode_balanced"
        p_bal.mkdir()
        self.assertEqual(WG.audit_stops(p_bal)["interaction_mode"], "balanced")
        WG.record_stop_once(p_bal, "stop1_script", "定稿")
        WG.record_stop_once(p_bal, "stop2_blind_audio", "听声")
        WG.record_stop_once(p_bal, "stop3_final", "看片")
        res_bal_ok = WG.audit_stops(p_bal)
        self.assertTrue(res_bal_ok["passed"])
        self.assertEqual(res_bal_ok["count"], 3)

        WG.record_stop(p_bal, "stop1_script", "第4次打断")
        res_bal_fail = WG.audit_stops(p_bal)
        self.assertFalse(res_bal_fail["passed"])
        self.assertTrue(res_bal_fail["over_budget"])

        # 3.2 guided 模式：无对齐留痕时 FAIL；有沟通单/确认后 5 轮自由探讨 + 5 次停点依然 PASS
        p_gui = self.root / "mode_guided"
        p_gui.mkdir()
        WG.set_interaction_mode(p_gui, "guided")
        res_gui_empty = WG.audit_stops(p_gui)
        self.assertFalse(res_gui_empty["passed"])
        self.assertFalse(res_gui_empty["alignment_passed"])

        CB.save_creative_brief(p_gui, {
            "goal": "creator_growth",
            "audience": "想学省心做饭的上班族",
            "tone": "casual_chat",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "douyin"},
            "taboos": [],
        })
        for i in range(5):
            WG.record_discussion(p_gui, "scripting", summary=f"第 {i + 1} 轮顺口打磨", decision="更自然")
        for s_type in ("stop0_brief", "stop1_script", "stop1b_storyboard", "stop2b_hook_sample", "stop3_final"):
            WG.record_stop(p_gui, s_type, summary=f"对齐 {s_type}")
        res_gui_ok = WG.audit_stops(p_gui)
        self.assertTrue(res_gui_ok["passed"], res_gui_ok)
        self.assertEqual(res_gui_ok["interaction_mode"], "guided")
        self.assertEqual(res_gui_ok["discussion_count"], 5)
        self.assertEqual(res_gui_ok["count"], 5)
        self.assertFalse(res_gui_ok["over_budget"])
        self.assertFalse(res_gui_ok["duplicate_stops"])
        self.assertTrue(res_gui_ok["alignment_passed"])

        # 3.3 autopilot 模式：0~1 次停点 PASS，>=2 次 FAIL
        p_auto = self.root / "mode_autopilot"
        p_auto.mkdir()
        WG.set_interaction_mode(p_auto, "autopilot")
        self.assertTrue(WG.audit_stops(p_auto)["passed"])
        WG.record_stop_once(p_auto, "stop3_final", "终审直出")
        self.assertTrue(WG.audit_stops(p_auto)["passed"])
        WG.record_stop_once(p_auto, "stop1_script", "多一次打扰")
        res_auto_fail = WG.audit_stops(p_auto)
        self.assertFalse(res_auto_fail["passed"])
        self.assertTrue(res_auto_fail["over_budget"])

        # 3.4 qa_inspector 端到端适配 interrupt_budget
        if shutil.which("ffmpeg"):
            for p_case, expected_status in ((p_gui, "PASS"), (p_bal, "FAIL"), (p_auto, "FAIL")):
                mp4 = p_case / "output_final.mp4"
                _make_valid_mp4(mp4, dur=2.0)
                write_json(p_case / "03_audio_events.json", {
                    "locked_duration_sec": 2.0,
                    "locked_duration_frames": 60,
                    "sentences": [{"id": "s1", "text": "现磨手冲香浓顺口", "start_sec": 0.1, "end_sec": 1.8}],
                    "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
                })
                write_json(p_case / "04_edl.json", {
                    "fps": 30, "total_duration_sec": 2.0, "total_frames": 60,
                    "clips": [{
                        "clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll",
                        "source_in_sec": 0.0, "source_out_sec": 2.0,
                        "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0,
                    }],
                })
                write_json(p_case / "05_subtitles.json", {
                    "template_id": "style_01",
                    "font_path": str(ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"),
                    "entries": [],
                })
                write_json(p_case / "06_packaging.json", {"visual_elements": []})
                rep = inspect_video(p_case, mp4, export_mode="mp4")
                ib = next(c for c in rep["checks"] if c["id"] == "interrupt_budget")
                self.assertEqual(ib["status"], expected_status, f"{p_case.name}: {ib}")
                qa_md = (p_case / "10_qa_report.md").read_text(encoding="utf-8")
                self.assertIsNone(DELIVERABLE_META_RE.search(qa_md))

    # ── 4. 确认单零黑话与进度卡动态轨道/透明预览说明 ────────────────────────
    def test_05_confirm_plan_zero_agent_leak_and_progress_card_dynamic(self) -> None:
        pdir = self.root / "confirm_clean"
        (pdir / "vision").mkdir(parents=True)
        (pdir / "vision" / "00_vision_tasks.json").write_text("{}", encoding="utf-8")
        write_json(pdir / "02c_script_final.json", {
            "total_dur": 18.0,
            "lines": [
                {"text": "今天把两款常见食材摆桌上现场比一比", "dur": 4.5},
                {"text": "你看切面纹理和新鲜度一眼就能看出来", "dur": 4.5},
            ],
        })
        write_json(pdir / "01_manifest.json", {
            "items": [
                {"filename": "a1.mp4", "role": "a_roll", "video_grade": "usable"},
                {"filename": "b1.mp4", "role": "b_roll", "video_grade": "usable"},
            ]
        })

        # 确认单：零 Agent、零 00_vision_labels.json、零 vision/grids/，且保留“大模型还没判”语义
        vstate, vnote = WG._vision_coverage(pdir)
        self.assertEqual(vstate, "pending_agent")
        self.assertIn("大模型还没判", vnote)
        for leak in ("00_vision_labels.json", "vision/grids/", "Agent"):
            self.assertNotIn(leak, vnote)

        conf_p = WG.write_confirm_plan_doc(pdir, style_id="style_11")
        conf_txt = conf_p.read_text(encoding="utf-8")
        for leak in ("00_vision_labels.json", "vision/grids/", "Agent", "style_11"):
            self.assertNotIn(leak, conf_txt, f"00_confirm_plan.md 泄漏内部词: {leak}")
        PAC.validate_plain_cn(conf_txt, "00_confirm_plan.md")

        # 进度卡：creator 轨素材阶段不再硬编码“01 号门店爆款款”
        card_creator = WG.render_progress_card(pdir, track="creator", write_files=True)
        self.assertNotIn("01 号门店爆款款", card_creator["markdown_card"])
        self.assertIn(card_creator["default_style_label_cn"], card_creator["markdown_card"])
        self.assertNotIn("门店原生爆款风", card_creator["default_style_label_cn"])
        PAC.validate_plain_cn(card_creator["markdown_card"], "creator 进度卡")

        # 融合 Brief + 粗剪预览阶段：透明标注快速看节奏版与 6 秒真效果微试样，不再硬编码固定三款名
        CB.save_creative_brief(pdir, {
            "goal": "creator_growth",
            "audience": "爱看实在评测的数码玩家",
            "tone": "sharp_insight",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "faceless"},
            "platform_and_ref": {"platform": "bilibili"},
            "taboos": ["不要花字"],
        })
        write_json(pdir / "04_edl.json", {
            "total_duration_sec": 24.0,
            "clips": [{"clip_id": "c1"}, {"clip_id": "c2"}],
        })
        (pdir / "output_preview.mp4").write_bytes(b"fake-preview")
        card_prev = WG.render_progress_card(pdir, track="creator", write_files=True)
        md_prev = card_prev["markdown_card"]
        self.assertIn("快速看节奏版", md_prev)
        self.assertIn("暂未叠调色和小窗特效", md_prev)
        self.assertIn("6 秒真效果微试样", md_prev)
        self.assertIn("本次创作方向", md_prev)
        self.assertNotIn("虚化小窗款 / 黑底双格证据款 / 不露脸快切款", md_prev)
        self.assertNotIn("01 号门店爆款款", md_prev)
        self.assertNotIn("Agent", md_prev)
        PAC.validate_plain_cn(md_prev, "预览阶段进度卡")
        self.assertIsNone(DELIVERABLE_META_RE.search(md_prev))

        # 边界回归：空目录先落盘默认 creator 进度卡 -> 再写入 store Brief -> 再次渲染必须升级为 store 轨与门店默认款
        p_flip = self.root / "track_flip"
        p_flip.mkdir()
        card_init = WG.render_progress_card(p_flip, write_files=True)
        self.assertEqual(card_init["track"], "creator")
        CB.save_creative_brief(p_flip, {
            "goal": "store_leads",
            "audience": "周边 3 公里上班族",
            "tone": "casual_chat",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "douyin"},
            "taboos": [],
        })
        card_after_brief = WG.render_progress_card(p_flip, write_files=True)
        self.assertEqual(card_after_brief["track"], "store")
        self.assertIn("门店", card_after_brief["default_style_label_cn"])

    # ── 5. 零素材「单集聚焦共创」（I1.3） ──────────────────────────────────
    def test_06_single_episode_options_pick_and_legacy_4w_zero_regression(self) -> None:
        # 5.1 基于不露脸 creator Brief 生成 3 个差异化选题（未选定前不砸 40+ 文件）
        p_single = self.root / "single_ep_creator"
        p_single.mkdir()
        CB.save_creative_brief(p_single, {
            "goal": "trust_edu",
            "audience": "想避开选购误区的家装新手",
            "tone": "sharp_insight",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "faceless"},
            "platform_and_ref": {"platform": "xiaohongshu"},
            "taboos": ["不要花字"],
            "topic": "定制衣柜封边工艺真假对比",
            "offer": "教你一眼看穿板材封边与五金门道",
            "industry": "home_furnishing",
        })

        cli_opt = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "plan_account_calendar.py"),
                "--pipeline-dir", str(p_single),
                "--single-episode",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_opt.returncode, 0, cli_opt.stderr)
        self.assertTrue((p_single / "00_episode_options.json").is_file())
        self.assertTrue((p_single / "00_选题三选一.md").is_file())
        self.assertFalse((p_single / "calendar_cards").exists())
        self.assertFalse((p_single / "00_content_calendar_4w.md").exists())

        opts_doc = read_json(p_single / "00_episode_options.json")
        opts = opts_doc["options"]
        self.assertEqual([o["option_id"] for o in opts], ["A", "B", "C"])
        # 3 个选题事件主线必须互不相同，且每条具备适合画面与留人理由
        self.assertEqual(len({o["one_sentence_event"] for o in opts}), 3)
        for o in opts:
            self.assertGreaterEqual(len(o["one_sentence_event"]), 10)
            self.assertGreaterEqual(len(o["suitable_visuals"]), 10)
            self.assertGreaterEqual(len(o["why_it_retains"]), 10)
            # 不露脸模式不得要求真人正脸出镜；creator 轨不得混入门店词
            self.assertNotIn("正脸", o["suitable_visuals"])
            for store_word in ("门店", "门头", "到店核销", "老店"):
                self.assertNotIn(store_word, o["suitable_visuals"] + o["one_sentence_event"] + o["why_it_retains"])

        opts_md = (p_single / "00_选题三选一.md").read_text(encoding="utf-8")
        PAC.validate_plain_cn(opts_md, "00_选题三选一.md")
        self.assertNotIn("Agent", opts_md)

        # 5.2 选定 --pick B：只围绕 B 生成自然口语稿与单集拍摄卡（告别“做这行8年了”和 calendar_cards/）
        cli_pick = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "plan_account_calendar.py"),
                "--pipeline-dir", str(p_single),
                "--single-episode",
                "--pick", "B",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_pick.returncode, 0, cli_pick.stderr)
        self.assertFalse((p_single / "calendar_cards").exists())
        self.assertFalse((p_single / "00_content_calendar_4w.md").exists())
        for fn in ("00_口播纯享稿.txt", "00_拍摄执行方案.md", "shot_card.md", "shot_card.json", "00_confirm_plan.md"):
            self.assertTrue((p_single / fn).is_file(), f"单集选定后缺少 {fn}")

        pure_txt = (p_single / "00_口播纯享稿.txt").read_text(encoding="utf-8")
        self.assertNotIn("做这行8年了", pure_txt)
        self.assertNotIn("做这行5年了", pure_txt)
        self.assertNotIn("研究这块5年了", pure_txt)
        PAC.validate_plain_cn(pure_txt, "单集自然口播稿")
        shot_txt = (p_single / "shot_card.md").read_text(encoding="utf-8")
        self.assertIn("全程不露脸", shot_txt)
        conf_txt = (p_single / "00_confirm_plan.md").read_text(encoding="utf-8")
        PAC.validate_plain_cn(conf_txt, "单集聚焦确认单")
        self.assertNotIn("calendar_cards", conf_txt)

        # 5.2b 边界回归：CLI 等号写法 --track=creator --platform=xiaohongshu 必须成功覆盖 store/douyin Brief
        p_eq = self.root / "single_ep_eq_flags"
        p_eq.mkdir()
        brief_eq_res = CB.save_creative_brief(p_eq, {
            "goal": "store_leads",
            "audience": "同城街坊",
            "tone": "casual_chat",
            "duration_and_face": {"target_duration_band": "35-60s", "face_mode": "mixed_broll"},
            "platform_and_ref": {"platform": "douyin"},
            "taboos": [],
            "topic": "手冲水温对比",
        })
        cli_eq = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "plan_account_calendar.py"),
                "--pipeline-dir", str(p_eq),
                "--single-episode",
                f"--brief={brief_eq_res['brief_json']}",
                "--track=creator",
                "--platform=xiaohongshu",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_eq.returncode, 0, cli_eq.stderr)
        opts_eq = read_json(p_eq / "00_episode_options.json")
        self.assertEqual(opts_eq["track"], "creator")
        self.assertEqual(opts_eq["platform"], "xiaohongshu")

        # 5.3 默认不传 --single-episode：100% 维持既有 4 周 12 集日历行为
        p_4w = self.root / "legacy_4w"
        cli_4w = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "plan_account_calendar.py"),
                "--pipeline-dir", str(p_4w),
                "--track", "store",
                "--industry", "catering",
                "--offer", "现切鲜牛肉火锅",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_4w.returncode, 0, cli_4w.stderr)
        cal = read_json(p_4w / "00_content_calendar_4w.json")
        self.assertEqual(cal["total_items"], 12)
        self.assertTrue((p_4w / "calendar_cards" / "ep_12" / "shot_card.md").is_file())

    # ── 6. 仓库红线静态扫描 ────────────────────────────────────────────────
    def test_07_zero_privacy_path_or_private_draft_leak_in_owned_files(self) -> None:
        owned_files = [
            SCRIPTS_DIR / "check_and_setup.py",
            SCRIPTS_DIR / "creative_brief.py",
            SCRIPTS_DIR / "workflow_guard.py",
            SCRIPTS_DIR / "qa_inspector.py",
            SCRIPTS_DIR / "plan_account_calendar.py",
            ROOT / "tests" / "test_ux_iter1_brief_and_modes.py",
        ]
        home_pat = re.compile(r"/" + r"Users/[A-Za-z0-9._-]+|[A-Z]:\\" + r"Users\\[A-Za-z0-9._-]+")
        priv_draft = "com." + "lveditor.draft"
        for fp in owned_files:
            txt = fp.read_text(encoding="utf-8")
            self.assertIsNone(home_pat.search(txt), f"检测到本机绝对路径泄漏: {fp}")
            self.assertNotIn(priv_draft, txt, f"检测到私有草稿字面量: {fp}")


if __name__ == "__main__":
    unittest.main()
