#!/usr/bin/env python3
"""
M2 闭环专项回归测试：
1. 入口 1 账号定位四件套 + 4 周大白话内容日历（含黑话清零与「事件一句话」必填校验）
2. run_pipeline.py --entry new 无 --raw-dir 时跳过假媒体生成，真实串联策划包与停点记账
3. workflow_guard.record_stop_once 幂等去重 + --non-interactive / SVS_NON_INTERACTIVE=1 + qa_inspector interrupt_budget
4. independent_verifier._verify_jianying_native_dir 离线黑盒结构与防断链校验
5. knowledge-animation TP_MAX_DBTP(-0.5) / 黑盒检项 / 盲审包 / 交付清单对齐 + --pro-director 与 step3 诚实标注
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import ASSETS_DIR, TP_MAX_DBTP, read_json, write_json  # noqa: E402
from export_jianying_native import export_native_draft  # noqa: E402
from independent_verifier import _verify_jianying  # noqa: E402
from plan_account_calendar import (  # noqa: E402
    build_4w_calendar,
    build_account_positioning,
    find_jargon_hits,
    run_entry_new_planning,
)
from qa_inspector import inspect_video  # noqa: E402
import run_pipeline  # noqa: E402
import step3_lock_audio  # noqa: E402
from workflow_guard import audit_stops, record_stop, record_stop_once  # noqa: E402


def _make_valid_mp4(out_mp4: Path, dur: float = 2.0) -> None:
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=gray:s=1080x1920:r=30:d={dur}",
        "-f", "lavfi", "-i", f"sine=f=330:d={dur}:r=48000",
        "-af", "volume=-14dB,aformat=channel_layouts=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(out_mp4),
    ], check=True)


class BriefGapClosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_m2_gap_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_entry_new_positioning_and_4w_calendar_jargon_and_event_validation(self) -> None:
        pdir = self.root / "entry_new_plan"
        pos = build_account_positioning(
            pdir,
            track="store",
            account_name="南山老陈现炒牛油火锅",
            industry="catering",
            offer="当天现熬牛油锅底与鲜切吊龙",
            audience="南山周边图新鲜实在的上班族和聚餐家庭",
        )
        self.assertTrue((pdir / "00_account_positioning.md").is_file())
        self.assertTrue((pdir / "00_account_positioning.json").is_file())
        self.assertEqual(pos["homepage_four_pieces"]["account_name"], "南山老陈现炒牛油火锅")
        self.assertEqual(len(pos["homepage_four_pieces"]["bio_four_lines"]), 4)
        self.assertEqual(len(pos["audience_six_dimensions"]), 6)

        # 三阶段配比 + 12~16 条 + 9 列大白话 + 黑话零命中
        for stage, expected_goals in (
            (1, {"拉新让更多人认识": 6, "建信任记住老板": 4, "打消顾虑促咨询": 2}),
            (2, {"拉新让更多人认识": 4, "建信任记住老板": 5, "打消顾虑促咨询": 3}),
            (3, {"建信任记住老板": 2, "打消顾虑促咨询": 4, "照顾老客": 4, "宠粉互动": 2}),
        ):
            cal = build_4w_calendar(
                pdir,
                track="store",
                stage=stage,
                industry="catering",
                offer="现熬牛油锅底",
                per_week=3,
            )
            self.assertEqual(cal["total_items"], 12)
            self.assertEqual(cal["goal_counts"], expected_goals)
            cal_md = (pdir / "00_content_calendar_4w.md").read_text(encoding="utf-8")
            self.assertIn("一句话讲清什么事", cal_md)
            self.assertEqual(find_jargon_hits(cal_md), [])

        # 自定义日历缺「事件一句话」或带黑话时必须报错拦截
        with self.assertRaises(ValueError):
            build_4w_calendar(
                pdir,
                per_week=3,
                custom_events=[{"one_sentence_event": ""}],
            )
        with self.assertRaises(ValueError):
            build_4w_calendar(
                pdir,
                per_week=3,
                custom_events=[{"one_sentence_event": "用漏斗流钩子和A-roll拉新"}],
            )

        # 全量策划串联（含双文件纯享稿、口播体检、拍摄卡 SVG 与确认单）
        full_pdir = self.root / "entry_new_full"
        res = run_entry_new_planning(
            full_pdir,
            track="store",
            style_id="style_01",
            industry="catering",
            stage=1,
            offer="每天现切鲜牛肉",
        )
        for key in (
            "positioning_md", "positioning_json", "calendar_md", "calendar_json",
            "pure_script_txt", "execution_plan_md", "script_lint_md",
            "shot_card_md", "shot_card_json", "confirm_plan_md",
        ):
            self.assertTrue(Path(res[key]).is_file(), f"missing {key}")
        self.assertGreaterEqual(len(list((full_pdir / "shot_sketches").glob("shot_*.svg"))), 4)
        conf_txt = Path(res["confirm_plan_md"]).read_text(encoding="utf-8")
        self.assertEqual(find_jargon_hits(conf_txt), [])
        self.assertIn("还没有收到你拍好的视频素材", conf_txt)

    def test_jargon_chinese_juxtaposition_and_clause_trimming(self) -> None:
        # 1. 中文紧邻英文/数字时仍必须精确命中黑话，含类似字母组合的正常英文词不得误报
        for bad in ("用style_01拍美甲", "针对A3人群", "用Aroll拍", "加一点LUFS试试"):
            self.assertTrue(find_jargon_hits(bad), f"应拦截黑话: {bad}")
        for clean in ("lifestyle01", "scroll", "payroll", "A6", "use overlays cleanly", "studio"):
            self.assertEqual(find_jargon_hits(clean), [], f"正常英文词误报: {clean}")

        pdir = self.root / "jargon_jux"
        with self.assertRaises(ValueError):
            build_4w_calendar(
                pdir,
                per_week=3,
                custom_events=[{
                    "one_sentence_event": "老板现场对比三种美甲胶的附着力和气味",
                    "title": "用style_01拍美甲避坑",
                }],
            )

        # 2. 默认开拍策划包不因硬切片出现「并对。」「与上门。」等半截词
        for ind in ("general", "catering", "auto_repair"):
            sub_pdir = self.root / f"clause_{ind}"
            res = run_entry_new_planning(
                sub_pdir,
                track="store",
                style_id="style_01",
                industry=ind,
                stage=1,
            )
            pure_txt = Path(res["pure_script_txt"]).read_text(encoding="utf-8")
            self.assertNotIn("并对", pure_txt)
            self.assertNotIn("与上门。", pure_txt)
            self.assertNotIn("与实在。", pure_txt)
            self.assertNotIn("与原。", pure_txt)
            if ind == "general":
                self.assertIn("主打靠谱好用的核心产品与上门售后。", pure_txt)
            for line in pure_txt.splitlines():
                line = line.strip()
                if line:
                    self.assertNotRegex(line, r"[并和与对在把给][。！？]?$", f"{ind} 句末出现半截词: {line}")

    def test_run_pipeline_entry_new_without_raw_dir_skips_demo_media_and_records_rehearsal_stop(self) -> None:
        ws_root = self.root / "ws"
        cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "run_pipeline.py"),
            "--account", "entry_new_smoke",
            "--project-id", "p1",
            "--workspace-root", str(ws_root),
            "--entry", "new",
            "--track", "store",
            "--industry", "catering",
            "--stage", "1",
            "--offer", "现炒老火锅",
            "--non-interactive",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])

        proj_dir = ws_root / "accounts" / "entry_new_smoke" / "projects" / "p1"
        pdir = proj_dir / "pipeline"
        # 不得生成虚假 _demo_raw_media
        self.assertFalse((proj_dir / "_demo_raw_media").exists())
        for fn in (
            "00_account_positioning.md",
            "00_content_calendar_4w.md",
            "00_口播纯享稿.txt",
            "00_拍摄执行方案.md",
            "shot_card.md",
            "00_confirm_plan.md",
            "00_progress_card.json",
            "approval_lock.json",
        ):
            self.assertTrue((pdir / fn).is_file(), f"missing {fn}")
        stop_st = audit_stops(pdir)
        self.assertTrue(stop_st["passed"])
        self.assertEqual(stop_st["count"], 0)
        lock_doc = read_json(pdir / "approval_lock.json")
        self.assertEqual(len(lock_doc["interruptions"]), 1)
        self.assertEqual(lock_doc["interruptions"][0]["type"], "stop1_script")
        self.assertTrue(lock_doc["interruptions"][0]["rehearsal"])

    def test_record_stop_once_idempotency_and_qa_interrupt_budget(self) -> None:
        pdir = self.root / "stops_pipe"
        pdir.mkdir()
        # 1. 空账本默认 PASS
        self.assertEqual(audit_stops(pdir)["count"], 0)
        self.assertTrue(audit_stops(pdir)["passed"])

        # 2. record_stop_once 幂等覆盖同一 stop_type 不重复入列
        record_stop_once(pdir, "stop1_script", summary="v1")
        record_stop_once(pdir, "stop1_script", summary="v2")
        st1 = audit_stops(pdir)
        self.assertEqual(st1["count"], 1)
        self.assertFalse(st1["duplicate_stops"])
        self.assertTrue(st1["passed"])

        # 3. 3 个不同停点满额依然 PASS
        record_stop_once(pdir, "stop2_blind_audio", summary="audio ok")
        record_stop_once(pdir, "stop3_final", summary="final ok")
        st3 = audit_stops(pdir)
        self.assertEqual(st3["count"], 3)
        self.assertTrue(st3["passed"])

        # 4. qa_inspector 真实接入 interrupt_budget：<=3 PASS，违规重复/超限 FAIL
        if shutil.which("ffmpeg"):
            mp4 = pdir / "output_final.mp4"
            _make_valid_mp4(mp4, dur=2.0)
            write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 2.0,
                "locked_duration_frames": 60,
                "sentences": [{"id": "s1", "text": "现切牛肉每天到店", "start_sec": 0.1, "end_sec": 1.8}],
                "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.1, "frame": 3}],
            })
            write_json(pdir / "04_edl.json", {
                "fps": 30, "total_duration_sec": 2.0, "total_frames": 60,
                "clips": [{
                    "clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll",
                    "source_in_sec": 0.0, "source_out_sec": 2.0,
                    "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0,
                }],
            })
            write_json(pdir / "05_subtitles.json", {
                "template_id": "style_01",
                "font_path": str(ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"),
                "entries": [],
            })
            write_json(pdir / "06_packaging.json", {"visual_elements": []})

            rep_ok = inspect_video(pdir, mp4, export_mode="mp4")
            ib_ok = next((c for c in rep_ok["checks"] if c["id"] == "interrupt_budget"), None)
            self.assertIsNotNone(ib_ok)
            self.assertEqual(ib_ok["status"], "PASS")

            # 用非幂等 record_stop 制造第 4 次重复打断 -> FAIL
            record_stop(pdir, "stop1_script", summary="extra")
            rep_bad = inspect_video(pdir, mp4, export_mode="mp4")
            ib_bad = next((c for c in rep_bad["checks"] if c["id"] == "interrupt_budget"), None)
            self.assertIsNotNone(ib_bad)
            self.assertEqual(ib_bad["status"], "FAIL")

    def test_verify_jianying_native_dir_blackbox_contracts(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")
        pdir = self.root / "jy_native_bb"
        pdir.mkdir()
        mp4 = pdir / "clip.mp4"
        _make_valid_mp4(mp4, dur=2.0)

        # 构造合法 FCPXML（无 jianying_native 时保持旧逻辑 PASS）
        jy_dir = pdir / "jianying_draft"
        jy_dir.mkdir()
        (jy_dir / "media").mkdir()
        shutil.copy2(mp4, jy_dir / "media" / "clip.mp4")
        (jy_dir / "timeline.fcpxml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<fcpxml version="1.10"><resources>'
            '<format id="r1" frameDuration="1/30s" width="1080" height="1920"/>'
            '<asset id="r2" src="media/clip.mp4" start="0s" duration="2/1s" hasVideo="1" hasAudio="1"/>'
            '</resources><library><event><project><sequence format="r1"><spine>'
            '<asset-clip ref="r2" offset="0s" start="0s" duration="2/1s"/>'
            '</spine></sequence></project></event></library></fcpxml>\n',
            encoding="utf-8",
        )
        self.assertEqual(_verify_jianying(pdir)["status"], "PASS")

        # 导出真实原生剪映草稿并验证 PASS
        write_json(pdir / "04_edl.json", {
            "fps": 30, "style_id": "style_01", "total_duration_sec": 2.0,
            "clips": [{
                "clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll",
                "source_in_sec": 0.0, "source_out_sec": 2.0,
                "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0,
            }],
        })
        write_json(pdir / "05_subtitles.json", {
            "entries": [{"id": "sub1", "text": "现切牛肉不隔夜", "start_sec": 0.1, "end_sec": 1.8}],
        })
        write_json(pdir / "06_packaging.json", {"visual_elements": []})
        st = export_native_draft(pdir)
        self.assertEqual(st["status"], "success")
        self.assertEqual(_verify_jianying(pdir)["status"], "PASS")

        dc_p = Path(st["draft_content"])
        orig_raw = dc_p.read_text(encoding="utf-8")
        orig_json = json.loads(orig_raw)

        # 破坏场景 1：4eGa0 密文头
        dc_p.write_text("4eGa0ENCRYPTED", encoding="utf-8")
        res1 = _verify_jianying(pdir)
        self.assertEqual(res1["status"], "FAIL")
        self.assertTrue(any("4eGa0" in e for e in res1["errors"]))

        # 破坏场景 2：悬空 material_id
        mut2 = json.loads(orig_raw)
        mut2["tracks"][0]["segments"][0]["material_id"] = "DANGLING_ID_404"
        write_json(dc_p, mut2)
        res2 = _verify_jianying(pdir)
        self.assertEqual(res2["status"], "FAIL")
        self.assertTrue(any("悬空" in e for e in res2["errors"]))

        # 破坏场景 3：文字素材 type != "text"
        mut3 = json.loads(orig_raw)
        mut3["materials"]["texts"][0]["type"] = "sticker"
        write_json(dc_p, mut3)
        res3 = _verify_jianying(pdir)
        self.assertEqual(res3["status"], "FAIL")
        self.assertTrue(any("type 非 text" in e for e in res3["errors"]))

        # 破坏场景 4：删除引用的相对媒体文件
        write_json(dc_p, orig_json)
        for vf in (Path(st["draft_dir"]) / "materials" / "video").glob("*"):
            vf.unlink()
        res4 = _verify_jianying(pdir)
        self.assertEqual(res4["status"], "FAIL")
        self.assertTrue(any("相对资产缺失" in e for e in res4["errors"]))

        # 破坏场景 5（Challenger Bug #2）：05_subtitles 非空但清空 texts/text轨 + 追加 overlay 轨 + overlays/ 路径
        st5 = export_native_draft(pdir)
        self.assertEqual(st5["status"], "success")
        dc_p5 = Path(st5["draft_content"])
        mut5 = json.loads(dc_p5.read_text(encoding="utf-8"))
        mut5["materials"]["texts"] = []
        mut5["tracks"] = [t for t in mut5["tracks"] if t.get("type") != "text"]
        mut5["tracks"].append({"attribute": 0, "flag": 0, "id": "ov_trk_1", "type": "overlay", "segments": []})
        ov_dir = Path(st5["draft_dir"]) / "overlays"
        ov_dir.mkdir(exist_ok=True)
        (ov_dir / "card.png").write_bytes(b"PNG_STUB")
        mut5["materials"]["videos"].append({
            "id": "ov_vid_1",
            "path": "##_draftpath_placeholder_TESTUUID_##/overlays/card.png",
        })
        write_json(dc_p5, mut5)
        res5 = _verify_jianying(pdir)
        self.assertEqual(res5["status"], "FAIL")
        self.assertTrue(any("overlay" in e for e in res5["errors"]))
        self.assertTrue(any("overlays 资产" in e for e in res5["errors"]))
        self.assertTrue(any("缺少可编辑文字轨" in e for e in res5["errors"]))

        # 场景 6（Reviewer Minor 2 防误伤）：字幕文本含英文 "overlays" 仍必须 PASS
        pdir_minor2 = self.root / "jy_native_minor2"
        pdir_minor2.mkdir()
        shutil.copytree(jy_dir, pdir_minor2 / "jianying_draft")
        write_json(pdir_minor2 / "04_edl.json", {
            "fps": 30, "style_id": "style_01", "total_duration_sec": 2.0,
            "clips": [{
                "clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll",
                "source_in_sec": 0.0, "source_out_sec": 2.0,
                "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0,
            }],
        })
        write_json(pdir_minor2 / "05_subtitles.json", {
            "entries": [{"id": "sub1", "text": "use overlays cleanly", "start_sec": 0.1, "end_sec": 1.8}],
        })
        write_json(pdir_minor2 / "06_packaging.json", {"visual_elements": []})
        st6 = export_native_draft(pdir_minor2)
        self.assertEqual(st6["status"], "success")
        res6 = _verify_jianying(pdir_minor2)
        self.assertEqual(res6["status"], "PASS", res6)

        # 场景 7（纯剪辑无字幕防误伤）：无字幕且无包装花字时 texts=[] 仍必须 PASS
        pdir_nosub = self.root / "jy_native_nosub"
        pdir_nosub.mkdir()
        shutil.copytree(jy_dir, pdir_nosub / "jianying_draft")
        write_json(pdir_nosub / "04_edl.json", {
            "fps": 30, "style_id": "style_01", "total_duration_sec": 2.0,
            "clips": [{
                "clip_id": "c1", "media_path": str(mp4), "track_role": "a_roll",
                "source_in_sec": 0.0, "source_out_sec": 2.0,
                "timeline_in_sec": 0.0, "timeline_out_sec": 2.0, "duration_sec": 2.0,
            }],
        })
        write_json(pdir_nosub / "05_subtitles.json", {"entries": []})
        write_json(pdir_nosub / "06_packaging.json", {"visual_elements": []})
        st7 = export_native_draft(pdir_nosub)
        self.assertEqual(st7["status"], "success")
        res7 = _verify_jianying(pdir_nosub)
        self.assertEqual(res7["status"], "PASS", res7)

    def test_knowledge_animation_qa_alignment_and_tp_threshold(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg")
        self.assertEqual(TP_MAX_DBTP, -0.5)
        pdir = self.root / "anim_pipe"
        anim_dir = self.root / "animation"
        pdir.mkdir()
        (anim_dir / "work").mkdir(parents=True)
        out_mp4 = pdir / "output_final.mp4"
        _make_valid_mp4(out_mp4, dur=2.0)

        font_p = ASSETS_DIR / "fonts" / "AlimamaShuHeiTi-Bold.otf"
        write_json(pdir / "00_compliance_report.json", {"passed": True, "unacked_warn_count": 0})
        write_json(pdir / "asset_license_manifest.json", {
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
                "sha256": run_pipeline.sha256_file(font_p),
            }],
        })

        common_kwargs = dict(
            out_mp4=out_mp4,
            anim_dir=anim_dir,
            ws={"account_slug": "demo", "project_id": "anim1", "project_dir": str(self.root), "raw_dir": ""},
            track="creator",
            anim_title="注意力的价格",
            anim_idea="看清每天被偷走的专注时间",
            anim_ratio="16x9",
            init_res={"fonts": {"injected": [{"family": "SVSSans", "file": str(font_p)}]}},
            audit_res={"passed": True, "duration_sec": 2.0, "dead_zones": [], "flash_frames": [], "luminance_fingerprint": {"p99": 210}},
            rp_res={"contact_png": "review_pack/01_contact_2s.png"},
            cov_4k={"ok": True, "outputs": []},
            copy_pack={"preferred_title": "注意力的价格"},
            comp_rep={"passed": True, "must_sentence_count": 0, "warn_hit_count": 0},
            lic_rep={"passed": True},
            lines_cfg={"lines": [{"id": "l1", "text": "每天解锁手机九十六次", "hook": True}]},
            export_mode="mp4",
        )

        # TP = -0.6 <= TP_MAX_DBTP (-0.5) 应通过 anim_audio_mux，且含黑盒/打断检项与盲审/交付文档
        qa_pass = run_pipeline._finalize_knowledge_animation_qa(
            pdir,
            audio_mix={"has_audio": True, "integrated_lufs": -14.0, "true_peak_dbtp": -0.6, "sfx_cue_count": 3, "voice_mode": "bgm+sfx"},
            **common_kwargs,
        )
        ids = {c["id"] for c in qa_pass["checks"]}
        self.assertTrue({
            "anim_pixel_audit", "anim_audio_mux", "anim_commercial_fonts",
            "anim_dual_4k_covers", "anim_compliance",
            "bb_audio_master", "bb_compliance_and_license", "interrupt_budget",
        } <= ids)
        self.assertTrue((pdir / "10_blind_review_pack.md").is_file())
        self.assertTrue((pdir / "11_delivery_summary.md").is_file())
        mux_pass = next(c for c in qa_pass["checks"] if c["id"] == "anim_audio_mux")
        self.assertEqual(mux_pass["status"], "PASS")

        # TP = -0.2 > TP_MAX_DBTP (-0.5) 应判 FAIL
        qa_fail = run_pipeline._finalize_knowledge_animation_qa(
            pdir,
            audio_mix={"has_audio": True, "integrated_lufs": -14.0, "true_peak_dbtp": -0.2, "sfx_cue_count": 3, "voice_mode": "bgm+sfx"},
            **common_kwargs,
        )
        mux_fail = next(c for c in qa_fail["checks"] if c["id"] == "anim_audio_mux")
        self.assertEqual(mux_fail["status"], "FAIL")

    def test_pro_director_isolation_and_step3_and_setup_guidance(self) -> None:
        # 1. 默认 _v6_style_active 对 style_01 / style_11 仍严格保持 False
        self.assertFalse(run_pipeline._v6_style_active("style_01", v6_director=False))
        self.assertFalse(run_pipeline._v6_style_active("style_11", v6_director=False))

        # 2. --pro-director 生成 native_style_mode=True 的 03b_director_plan.json
        pdir = self.root / "pro_dir"
        pdir.mkdir()
        write_json(pdir / "03_audio_events.json", {
            "locked_duration_sec": 3.0,
            "sentences": [
                {"id": "s1", "text": "现切鲜肉早上六点到店", "start_sec": 0.1, "end_sec": 1.5, "keywords": ["现切"]},
                {"id": "s2", "text": "绝不用隔夜冻货糊弄人", "start_sec": 1.6, "end_sec": 2.9, "keywords": ["冻货"]},
            ],
        })
        dp_path = run_pipeline._maybe_prepare_pro_director_plan(
            pdir, style_id="style_01", pro_director=True, no_v6_director=False, director_plan_path=None,
        )
        self.assertIsNotNone(dp_path)
        dp_doc = read_json(Path(str(dp_path)))
        self.assertTrue(dp_doc.get("native_style_mode"))

        # 3. step3_lock_audio 谷值检测文档字符串诚实声明非视觉嘴型识别
        doc = step3_lock_audio._snap_tail_to_closed_mouth_valley.__doc__ or ""
        self.assertIn("声学能量谷值检测", doc)
        self.assertIn("非视觉嘴型关键点识别", doc)

        # 4. check_and_setup --check-only 正常退出且含 SenseVoice/引导信息
        setup_res = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_and_setup.py"), "--check-only"],
            capture_output=True, text=True,
        )
        self.assertEqual(setup_res.returncode, 0, setup_res.stderr[-400:])
        self.assertIn("SenseVoice", setup_res.stdout)

    def test_entry_new_outputs_and_progress_card_zero_leak_and_jargon(self) -> None:
        import re
        from common import LEAK_REGEX_PATTERNS
        from workflow_guard import render_progress_card

        leak_re = re.compile("|".join(LEAK_REGEX_PATTERNS), re.IGNORECASE)
        for track, acc, ind in (("store", "bakery_clean", "catering"), ("creator", "creator_clean", "general")):
            ws_root = self.root / f"ws_clean_{track}"
            cmd = [
                sys.executable,
                str(SCRIPTS_DIR / "run_pipeline.py"),
                "--account", acc,
                "--project-id", "p1",
                "--workspace-root", str(ws_root),
                "--entry", "new",
                "--track", track,
                "--industry", ind,
                "--stage", "1",
                "--non-interactive",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr[-500:])

            pdir = ws_root / "accounts" / acc / "projects" / "p1" / "pipeline"
            for doc_p in sorted(pdir.rglob("*")):
                if doc_p.is_file() and doc_p.suffix.lower() in (".md", ".txt", ".svg"):
                    txt = doc_p.read_text(encoding="utf-8")
                    self.assertEqual(leak_re.findall(txt), [], f"{track} {doc_p.name} leak: {leak_re.findall(txt)}")
                    self.assertEqual(find_jargon_hits(txt), [], f"{track} {doc_p.name} jargon: {find_jargon_hits(txt)}")

            card = render_progress_card(pdir, track=track, write_files=False)
            self.assertEqual(leak_re.findall(card["markdown_card"]), [])
            self.assertEqual(find_jargon_hits(card["markdown_card"]), [])
            self.assertIn("画面样式", card["markdown_card"])
            self.assertNotIn("style_01", card["markdown_card"])
            self.assertNotIn("style_11", card["markdown_card"])


if __name__ == "__main__":
    unittest.main()
