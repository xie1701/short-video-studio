#!/usr/bin/env python3
"""消融实验复现失败模式（FM1–FM5）回归与护栏测试集。

将 9 路消融与盲审暴露的全部高频失败模式固化为可执行回归测试，替代反复叠写提示词：
- FM1: QA 报告与黑话转译不得泄漏 flower_text / no_sfx / sfx_cues 等内部字段名
- FM2: 次级音效入口 attach_opuscar_card_foley_to_packaging 不得绕过 00_creative_brief.no_sfx
- FM3: no_flower_text=True 仅禁装饰花字，不得误杀 persistent_top_bar / opening_profile_card / end_card_cta
- FM4: audit_edl_clip_windows 不得静默回退缺失字段，并严拦 bool / NaN / 非 dict 下标漂移 / 重叠与缝隙
- FM5: 根 AGENTS.md 字节预算 <= 1024 B 且禁止已裁撤冗余/生成型 Markdown 回潮
"""
from __future__ import annotations

import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
ASSETS_DIR = ROOT / "short-video-studio" / "assets"
DEV_TOOLS_DIR = ROOT / "dev_tools"

for p in (SCRIPTS_DIR, DEV_TOOLS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import common  # noqa: E402
import creative_brief  # noqa: E402
import pipeline_contracts  # noqa: E402
import qa_inspector  # noqa: E402
import repo_lint  # noqa: E402
import step3_lock_audio  # noqa: E402
import step4_build_edl  # noqa: E402
import step6_packaging  # noqa: E402


def _write_silence_wav(path: Path, dur_sec: float = 2.0) -> None:
    sr = step3_lock_audio.SR
    step3_lock_audio.save_stereo_wav_np(
        path,
        np.zeros((max(1, int(round(dur_sec * sr))), 2), dtype=np.float32),
        sr,
    )


def _write_non_silent_wav(path: Path, dur_sec: float = 2.0) -> None:
    sr = step3_lock_audio.SR
    n = max(1, int(round(dur_sec * sr)))
    tone = (0.25 * np.sin(2.0 * np.pi * 880.0 * (np.arange(n) / float(sr)))).astype(np.float32)
    stereo = np.stack([tone, tone], axis=1)
    step3_lock_audio.save_stereo_wav_np(path, stereo, sr)


def _make_minimal_mp4(path: Path, dur_sec: float = 2.0) -> bool:
    ffmpeg = common.find_bin("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#243040:s=1080x1920:r=30:d={dur_sec}",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=48000:cl=stereo:d={dur_sec}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode == 0 and path.is_file()


class AblationFailureModesTests(unittest.TestCase):
    def test_fm1_and_fm3_brief_constraints_qa_isolation_and_zero_jargon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            brief_doc = creative_brief.normalize_creative_brief({
                "goal": "store_leads",
                "tone": "casual_chat",
                "taboos": ["不要花字", "不要音效"],
            })
            self.assertTrue(brief_doc["derived_constraints"]["no_flower_text"])
            self.assertTrue(brief_doc["derived_constraints"]["no_sfx"])
            self.assertEqual(
                pipeline_contracts.validate_stage_artifact("00_creative_brief", brief_doc),
                [],
            )
            common.write_json(pdir / "00_creative_brief.json", brief_doc)
            common.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 2.0,
                "locked_duration_frames": 60,
                "sentences": [{"id": "s1", "text": "实拍到店看一眼", "start_sec": 0.1, "end_sec": 1.8}],
                "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
            })
            _write_silence_wav(pdir / "06_sfx_track.wav", 2.0)

            # FM3: 结构性模板层（顶栏/开头名片/尾卡）必须 PASS，绝不能误判为装饰花字
            common.write_json(pdir / "06_packaging.json", {
                "sfx_cues": [],
                "visual_elements": [
                    {"id": "top_1", "kind": "persistent_top_bar", "text": "门店真实拆解"},
                    {"id": "card_1", "kind": "opening_profile_card", "text": "主理人简介"},
                    {"id": "cta_1", "kind": "end_card_cta", "text": "欢迎到店了解"},
                ],
            })
            chk_ok = qa_inspector._evaluate_brief_constraints_honored(pdir)
            self.assertIsNotNone(chk_ok)
            self.assertEqual(chk_ok["status"], "PASS", chk_ok)
            self.assertIsNone(common.DELIVERABLE_META_RE.search(chk_ok["measured"]))

            # max_duration_sec 超限 -> FAIL（使用中文“秒”）
            brief_short = dict(brief_doc)
            brief_short["derived_constraints"] = {**brief_doc["derived_constraints"], "max_duration_sec": 1}
            common.write_json(pdir / "00_creative_brief.json", brief_short)
            chk_over = qa_inspector._evaluate_brief_constraints_honored(pdir)
            self.assertEqual(chk_over["status"], "FAIL")
            self.assertIn("秒", chk_over["measured"])
            self.assertIsNone(common.DELIVERABLE_META_RE.search(chk_over["measured"]))
            # 缺省 00_creative_brief.json -> PASS
            (pdir / "00_creative_brief.json").unlink()
            self.assertEqual(qa_inspector._evaluate_brief_constraints_honored(pdir)["status"], "PASS")
            common.write_json(pdir / "00_creative_brief.json", brief_doc)

            # FM1 + FM3: 混入真正装饰花字 + 偷溜音效 -> FAIL，且文案绝不泄漏 flower_text / sfx_cues
            common.write_json(pdir / "06_packaging.json", {
                "sfx_cues": [{"id": "sfx_001", "frame": 10, "time_sec": 0.33}],
                "visual_elements": [
                    {
                        "id": "top_1",
                        "kind": "persistent_top_bar",
                        "text_or_asset": "门店真实拆解",
                        "start_frame": 0,
                        "end_frame": 60,
                        "final_bbox": [120, 80, 960, 180],
                    },
                    {
                        "id": "fl_1",
                        "kind": "flower_text",
                        "text_or_asset": "全场爆款",
                        "start_frame": 5,
                        "end_frame": 35,
                        "final_bbox": [240, 620, 840, 740],
                    },
                    {
                        "id": "gt_1",
                        "kind": "giant_text",
                        "text_or_asset": "重点数字",
                        "start_frame": 36,
                        "end_frame": 58,
                        "final_bbox": [240, 620, 840, 760],
                    },
                ],
            })
            chk_bad = qa_inspector._evaluate_brief_constraints_honored(pdir)
            self.assertIsNotNone(chk_bad)
            self.assertEqual(chk_bad["status"], "FAIL")
            for field in (chk_bad["name"], chk_bad["measured"], chk_bad["threshold"]):
                self.assertIsNone(
                    common.DELIVERABLE_META_RE.search(field),
                    f"QA 检查字段泄漏内部词或黑话: {field!r}",
                )

            # 若本机 ffmpeg 就绪，跑一次真实 inspect_video 验证主干报告 10_qa_report.md 零泄漏
            mp4 = pdir / "output_final.mp4"
            if _make_minimal_mp4(mp4, 2.0):
                common.write_json(pdir / "03_audio_events.json", {
                    "locked_duration_sec": 2.0,
                    "locked_duration_frames": 60,
                    "sentences": [{"id": "s1", "text": "实拍到店看一眼", "start_sec": 0.1, "end_sec": 1.8}],
                    "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
                })
                common.write_json(pdir / "04_edl.json", {
                    "fps": 30,
                    "total_duration_sec": 2.0,
                    "total_frames": 60,
                    "clips": [{
                        "clip_id": "c1",
                        "media_path": str(mp4),
                        "track_role": "a_roll",
                        "source_in_sec": 0.0,
                        "source_out_sec": 2.0,
                        "timeline_in_sec": 0.0,
                        "timeline_out_sec": 2.0,
                        "timeline_in_frame": 0,
                        "timeline_out_frame": 60,
                        "duration_sec": 2.0,
                    }],
                })
                common.write_json(pdir / "05_subtitles.json", {
                    "template_id": "style_01",
                    "font_path": str(ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"),
                    "entries": [],
                })
                rep = qa_inspector.inspect_video(pdir, mp4, export_mode="mp4")
                bchk = next((c for c in rep["checks"] if c["id"] == "brief_constraints_honored"), None)
                self.assertIsNotNone(bchk)
                self.assertEqual(bchk["status"], "FAIL")
                self.assertEqual(qa_inspector.scan_deliverable_leaks(pdir), [])

    def test_fm2_no_sfx_enforced_across_step6_and_secondary_opuscar_foley(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            brief_doc = creative_brief.normalize_creative_brief({
                "goal": "creator_authority",
                "tone": "calm_review",
                "taboos": ["不要花字", "去掉提示音"],
            })
            self.assertTrue(brief_doc["derived_constraints"]["no_sfx"])
            brief_md = creative_brief.render_creative_brief_md(brief_doc)
            self.assertIn("不加提示音", brief_md)
            self.assertIsNone(common.DELIVERABLE_META_RE.search(brief_md))
            common.write_json(pdir / "00_creative_brief.json", brief_doc)

            # 准备最小 03/04/05/06 与带非静音脏轨道，以及伪造 .events.json 诱发二次拟音
            common.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 2.5,
                "locked_duration_frames": 75,
                "sentences": [{"id": "s1", "text": "先看材质手感再看做工", "start_sec": 0.1, "end_sec": 2.3}],
                "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
            })
            common.write_json(pdir / "04_edl.json", {
                "fps": 30,
                "total_duration_sec": 2.5,
                "total_frames": 75,
                "style_id": "style_02",
                "clips": [{
                    "clip_id": "c1",
                    "track_role": "a_roll",
                    "source_in_sec": 0.0,
                    "source_out_sec": 2.5,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 2.5,
                    "timeline_in_frame": 0,
                    "timeline_out_frame": 75,
                    "duration_sec": 2.5,
                }],
            })
            common.write_json(pdir / "05_subtitles.json", {"entries": []})

            # 1) 跑常规 run_step6
            pkg_full = step6_packaging.run_step6(pdir, fps=30, style_id="style_02")
            self.assertTrue(pkg_full["no_sfx_enforced"])
            self.assertEqual(pkg_full["sfx_cues"], [])
            peak_full = qa_inspector._measure_wav_peak_abs(pdir / "06_sfx_track.wav")
            self.assertIsNotNone(peak_full)
            self.assertLessEqual(peak_full, 1e-4)

            # 2) 故意覆盖写非静音轨道与旧 sfx_cues 后，跑 --sfx-only 重编，必须清零重置为静音
            _write_non_silent_wav(pdir / "06_sfx_track.wav", 2.5)
            pkg_full["sfx_cues"] = [{"id": "sfx_999", "frame": 12, "time_sec": 0.4}]
            common.write_json(pdir / "06_packaging.json", pkg_full)
            pkg_sfx_only = step6_packaging.run_step6(pdir, fps=30, style_id="style_02", sfx_only=True)
            self.assertTrue(pkg_sfx_only["no_sfx_enforced"])
            self.assertEqual(pkg_sfx_only["sfx_cues"], [])
            peak_only = qa_inspector._measure_wav_peak_abs(pdir / "06_sfx_track.wav")
            self.assertIsNotNone(peak_only)
            self.assertLessEqual(peak_only, 1e-4)

            # 3) 调次级入口 attach_opuscar_card_foley_to_packaging 并喂入卡片事件，绝不可绕过 no_sfx
            ev_json = pdir / "card_01.events.json"
            common.write_json(ev_json, [{"type": "card_enter", "time_sec": 0.5, "label": "核心拆解"}])
            _write_non_silent_wav(pdir / "06_sfx_track.wav", 2.5)
            foley_res = step6_packaging.attach_opuscar_card_foley_to_packaging(
                pdir,
                rendered_motion_assets=[{"events_json": str(ev_json), "start_sec": 0.5, "duration_sec": 1.2}],
                fps=30,
            )
            self.assertFalse(foley_res["applied"])
            self.assertEqual(foley_res["count"], 0)
            self.assertTrue(foley_res["no_sfx_enforced"])
            pkg_after = common.read_json(pdir / "06_packaging.json")
            self.assertEqual(pkg_after["sfx_cues"], [])
            self.assertFalse(pkg_after.get("opuscar_foley_applied"))
            peak_after = qa_inspector._measure_wav_peak_abs(pdir / "06_sfx_track.wav")
            self.assertIsNotNone(peak_after)
            self.assertLessEqual(peak_after, 1e-4)

    def test_fm4_audit_edl_clip_windows_strict_edges(self) -> None:
        ae_ref = {
            "fps": 30,
            "cut_events": [{"frame": 0}, {"frame": 45}, {"frame": 75}],
        }
        # 1) 合法连续窗口（支持双签名：clips+audio_events 与整包 edl dict） -> PASS
        good_clips = [
            {"clip_id": "c1", "track_role": "a_roll", "source_in_sec": 0.0, "source_out_sec": 1.5, "timeline_in_frame": 0, "timeline_out_frame": 45},
            {"clip_id": "c2", "track_role": "b_roll", "source_in_sec": 2.0, "source_out_sec": 3.2, "safe_in_sec": 1.5, "safe_out_sec": 4.0, "timeline_in_frame": 45, "timeline_out_frame": 75, "j_cut_lead_frames": 0},
        ]
        ok_3 = step4_build_edl.audit_edl_clip_windows(good_clips, ae_ref, fps=30)
        self.assertTrue(ok_3["ok"], ok_3)
        self.assertTrue(ok_3["passed"], ok_3)
        self.assertEqual(ok_3["violation_count"], 0)
        ok_1 = step4_build_edl.audit_edl_clip_windows({"fps": 30, "clips": good_clips})
        self.assertTrue(ok_1["ok"], ok_1)

        # 2) 重叠与空隙 + code_broll 豁免 vs 普通镜头 excessive_freeze + cut_event_misaligned + safe_window_exceeded
        mixed_clips = [
            {"clip_id": "c1", "track_role": "a_roll", "source_in_sec": 0.0, "source_out_sec": 0.5, "timeline_in_frame": 0, "timeline_out_frame": 30},
            {"clip_id": "c2", "track_role": "b_roll", "source_in_sec": 0.4, "source_out_sec": 1.4, "safe_in_sec": 0.8, "safe_out_sec": 2.0, "timeline_in_frame": 35, "timeline_out_frame": 65, "j_cut_lead_frames": 0},
            {"clip_id": "c3", "track_role": "code_broll", "source_in_sec": 0.0, "source_out_sec": 0.2, "timeline_in_frame": 65, "timeline_out_frame": 110, "j_cut_lead_frames": -10},
        ]
        res_mixed = step4_build_edl.audit_edl_clip_windows(mixed_clips, ae_ref, fps=30)
        self.assertFalse(res_mixed["ok"])
        kinds_by_idx = {(v["clip_index"], v["kind"]) for v in res_mixed["violations"]}
        self.assertIn((0, "excessive_freeze_or_invalid_source"), kinds_by_idx)
        self.assertIn((1, "timeline_gap_or_overlap"), kinds_by_idx)
        self.assertIn((1, "safe_window_exceeded"), kinds_by_idx)
        self.assertIn((1, "cut_event_misaligned"), kinds_by_idx)
        # code_broll 不可被误报 excessive_freeze
        self.assertNotIn((2, "excessive_freeze_or_invalid_source"), kinds_by_idx)

        # 3) 缺失字段（禁止隐式填 0）、bool 混入（True 是 int 子类）、NaN、非 dict 不漂移下标
        nasty_edl = {
            "fps": 30,
            "clips": [
                "not_a_dict_at_idx_0",
                {"clip_id": "missing_tl_in", "source_in_sec": 0.0, "source_out_sec": 1.0, "timeline_out_frame": 30},
                {"clip_id": "bool_tl", "source_in_sec": 0.0, "source_out_sec": 1.0, "timeline_in_frame": False, "timeline_out_frame": True},
                {"clip_id": "nan_src", "source_in_sec": math.nan, "source_out_sec": 1.0, "timeline_in_frame": 0, "timeline_out_frame": 30},
                {"clip_id": "freeze_bad", "track_role": "a_roll", "source_in_sec": 0.0, "source_out_sec": 0.4, "timeline_in_frame": 0, "timeline_out_frame": 60},
            ],
        }
        bad = step4_build_edl.audit_edl_clip_windows(nasty_edl)
        self.assertFalse(bad["ok"])
        reasons_by_idx = {(v["clip_index"], v["reason"]) for v in bad["violations"]}
        self.assertIn((0, "clip_not_dict"), reasons_by_idx)
        self.assertIn((1, "invalid_timeline_frames"), reasons_by_idx)
        self.assertIn((2, "invalid_timeline_frames"), reasons_by_idx)
        self.assertIn((3, "invalid_source_window"), reasons_by_idx)
        self.assertIn((4, "excessive_freeze"), reasons_by_idx)

    def test_fm5_repo_lint_enforces_plain_cn_coverage_and_context_diet(self) -> None:
        self.assertEqual(repo_lint.check_qa_plain_cn_coverage(ROOT), [])
        self.assertEqual(repo_lint.check_context_budget_and_no_bloat(ROOT), [])
        self.assertLessEqual((ROOT / "AGENTS.md").stat().st_size, 1024)


if __name__ == "__main__":
    unittest.main()
