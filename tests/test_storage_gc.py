#!/usr/bin/env python3
"""工作区存储体检、媒体硬链接复用、7天旧项目温封存与共享缓存 LRU 回收专项测试。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import export_jianying_native  # noqa: E402
import storage_gc  # noqa: E402
import workflow_guard  # noqa: E402


def _make_sample_mp4(path: Path, color: str = "#223344", dur_sec: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = common.find_bin("ffmpeg")
    if ffmpeg:
        cmd = [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x240:r=24:d={dur_sec}",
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
        if res.returncode == 0 and path.is_file():
            return
    path.write_bytes((f"MP4:{color}:".encode() * 40000)[: 320 * 1024])


def _set_tree_mtime(root: Path, target_ts: float, exclude_names: set[str] | None = None) -> None:
    ex = exclude_names or set()
    for p in root.rglob("*"):
        if p.name in ex:
            continue
        try:
            os.utime(p, (target_ts, target_ts))
        except OSError:
            pass
    try:
        os.utime(root, (target_ts, target_ts))
    except OSError:
        pass


class StorageGcTests(unittest.TestCase):
    def test_01_media_hardlink_vs_text_copy_and_jianying_native(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj_a"
            pdir = proj / "pipeline"
            odir = proj / "out"
            pdir.mkdir(parents=True)

            src_mp4 = pdir / "clip_01.mp4"
            _make_sample_mp4(src_mp4, "#334455", 1.0)
            final_mp4 = pdir / "output_final.mp4"
            _make_sample_mp4(final_mp4, "#554433", 1.0)
            edl_p = pdir / "04_edl.json"
            common.write_json(edl_p, {
                "fps": 30,
                "style_id": "style_01",
                "total_duration_sec": 1.0,
                "clips": [{
                    "clip_id": "c1",
                    "track_role": "a_roll",
                    "media_path": str(src_mp4),
                    "source_in_sec": 0.0,
                    "source_out_sec": 1.0,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": 1.0,
                }],
            })
            common.write_json(pdir / "03_audio_events.json", {
                "locked_duration_sec": 1.0,
                "sentences": [{"id": "s1", "text": "实拍测试", "start_sec": 0.0, "end_sec": 1.0}],
                "events": [{"id": "e1", "type": "sentence_start", "time_sec": 0.0, "frame": 0}],
            })
            common.write_json(pdir / "05_subtitles.json", {"entries": []})
            common.write_json(pdir / "06_packaging.json", {"style_id": "style_01", "visual_elements": []})

            # 1) tidy_workspace：媒体走硬链接共享 inode，JSON 保持独立副本防串改
            workflow_guard.tidy_workspace(pdir, out_dir=odir)
            self.assertEqual(final_mp4.stat().st_ino, (odir / "output_final.mp4").stat().st_ino)
            self.assertGreaterEqual(final_mp4.stat().st_nlink, 2)
            self.assertNotEqual(edl_p.stat().st_ino, (odir / "04_edl.json").stat().st_ino)

            # 修改 out/04_edl.json 不影响 pipeline/04_edl.json，且 verify_archive 必须检出变更
            (odir / "04_edl.json").write_text("{}", encoding="utf-8")
            self.assertIn("media_path", edl_p.read_text(encoding="utf-8"))
            self.assertEqual(workflow_guard.verify_archive(odir)["changed"], ["04_edl.json"])

            # 2) export_jianying_native：草稿素材媒体同卷硬链接，不翻倍占盘
            jy_res = export_jianying_native.export_native_draft(pdir)
            self.assertEqual(jy_res["status"], "success")
            draft_dir = Path(jy_res["draft_dir"])
            staged_videos = list((draft_dir / "materials" / "video").glob("*.mp4"))
            self.assertEqual(len(staged_videos), 1)
            self.assertEqual(staged_videos[0].stat().st_ino, src_mp4.stat().st_ino)

    def test_02_atomic_dedup_merges_identical_and_keeps_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            acc = ws / "accounts" / "acc1"
            norm_mp4 = acc / "shared_cache" / "normalized" / "fp1.mp4"
            out_mp4 = acc / "projects" / "p1" / "out" / "output_final.mp4"
            copy_mp4 = acc / "deliverables" / "ep1" / "video.mp4"
            diff_mp4 = acc / "projects" / "p2" / "out" / "output_final.mp4"

            payload_a = b"A" * (400 * 1024)
            payload_b = b"B" * (400 * 1024)
            for p in (norm_mp4, out_mp4, copy_mp4):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(payload_a)
            diff_mp4.parent.mkdir(parents=True, exist_ok=True)
            diff_mp4.write_bytes(payload_b)

            before_phys = storage_gc.inspect_workspace_storage(ws)["physical_bytes"]
            res_dry = storage_gc.deduplicate_immutable_media(ws, dry_run=True)
            self.assertEqual(res_dry["dedup_groups"], 1)
            self.assertEqual(res_dry["merged_files"], 2)
            self.assertEqual(res_dry["estimated_freed_bytes"], 2 * len(payload_a))

            res = storage_gc.deduplicate_immutable_media(ws, dry_run=False)
            after_phys = storage_gc.inspect_workspace_storage(ws)["physical_bytes"]
            self.assertEqual(res["merged_files"], 2)
            self.assertEqual(norm_mp4.stat().st_ino, out_mp4.stat().st_ino)
            self.assertEqual(norm_mp4.stat().st_ino, copy_mp4.stat().st_ino)
            self.assertNotEqual(norm_mp4.stat().st_ino, diff_mp4.stat().st_ino)
            self.assertEqual(before_phys - after_phys, 2 * len(payload_a))
            self.assertEqual(copy_mp4.read_bytes(), payload_a)
            self.assertEqual(diff_mp4.read_bytes(), payload_b)

    def test_03_seven_day_active_protection_and_seal_ignores_ds_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            acc = ws / "accounts" / "acc1" / "projects"
            now_ts = time.time()

            def _seed_finished_proj(name: str, age_days: float, add_ds_store: bool = False) -> Path:
                proj = acc / name
                pdir = proj / "pipeline"
                odir = proj / "out"
                raw_dir = proj / "raw_media"
                backup_dir = proj / "_backup_old"
                pdir.mkdir(parents=True)
                odir.mkdir(parents=True)
                raw_dir.mkdir(parents=True)
                backup_dir.mkdir(parents=True)

                (raw_dir / "source_clip.mp4").write_bytes(b"RAW" * 1000)
                (pdir / "04_edl.json").write_text('{"clips": []}', encoding="utf-8")
                (pdir / "03_locked_voice.wav").write_bytes(b"WAV" * (120 * 1024))
                (pdir / "output_final.mp4").write_bytes(b"FINAL" * (120 * 1024))
                (odir / "output_final.mp4").write_bytes((b"OUT:" + name.encode()) * (80 * 1024))
                (backup_dir / "old_backup.mp4").write_bytes(b"BAK" * (80 * 1024))
                (pdir / "_render_final").mkdir()
                (pdir / "_render_final" / "frame_001.png").write_bytes(b"PNG" * 1000)

                ts = now_ts - age_days * 86400.0
                _set_tree_mtime(proj, ts)
                if add_ds_store:
                    # 模拟 Finder 刚刚碰过目录写入新 .DS_Store，不得欺骗判定为刚活跃
                    (proj / ".DS_Store").write_bytes(b"DSSTORE")
                return proj

            proj_hot = _seed_finished_proj("proj_hot_3d", 3.0)
            proj_old = _seed_finished_proj("proj_old_9d", 9.0, add_ds_store=True)

            rep = storage_gc.gc_workspace(
                ws,
                seal_inactive_days=7.0,
                max_shared_cache_gb=15.0,
                deduplicate=False,
                now_ts=now_ts,
            )
            self.assertEqual(rep["seal"]["active_projects_kept"], 1)
            self.assertEqual(rep["seal"]["sealed_projects"], 1)
            self.assertEqual(rep["seal"]["removed_backups"], 1)

            # 3 天内活跃项目：仅清纯临时帧目录，锁轨 WAV 与完整 pipeline 保留支持秒级返工
            self.assertFalse((proj_hot / "pipeline" / "_render_final").exists())
            self.assertTrue((proj_hot / "pipeline" / "03_locked_voice.wav").is_file())
            self.assertTrue((proj_hot / "pipeline" / "output_final.mp4").is_file())
            self.assertTrue((proj_hot / "_backup_old").is_dir())

            # 9 天前超期项目（虽有全新 .DS_Store）：已温封存，中间 WAV 与冗余副本清除，配方账本 + out + raw 完好
            self.assertFalse((proj_old / "pipeline" / "03_locked_voice.wav").exists())
            self.assertFalse((proj_old / "pipeline" / "output_final.mp4").exists())
            self.assertFalse((proj_old / "_backup_old").exists())
            self.assertTrue((proj_old / "pipeline" / "04_edl.json").is_file())
            self.assertTrue((proj_old / "pipeline" / "sealed_receipt.json").is_file())
            self.assertTrue((proj_old / "out" / "output_final.mp4").is_file())
            self.assertTrue((proj_old / "raw_media" / "source_clip.mp4").is_file())

    def test_04_shared_cache_lru_eviction_protects_hardlinked_refs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            acc = ws / "accounts" / "acc1"
            norm_dir = acc / "shared_cache" / "normalized"
            proj_dir = acc / "projects" / "active_p" / "pipeline" / "01_normalized"
            norm_dir.mkdir(parents=True)
            proj_dir.mkdir(parents=True)

            now_ts = time.time()
            mb1 = 1024 * 1024

            # A（最旧，-20 天）：存在硬链接引用（st_nlink == 2），绝不可淘汰
            a_mp4 = norm_dir / "sig_a.mp4"
            a_wav = norm_dir / "sig_a.wav"
            a_mp4.write_bytes(b"A" * mb1)
            a_wav.write_bytes(b"a" * (mb1 // 2))
            common.link_or_copy(a_mp4, proj_dir / "sig_a.mp4")

            # B（次旧，-10 天）：孤儿缓存（st_nlink == 1），超限应最先被淘汰
            b_mp4 = norm_dir / "sig_b.mp4"
            b_wav = norm_dir / "sig_b.wav"
            b_mp4.write_bytes(b"B" * mb1)
            b_wav.write_bytes(b"b" * (mb1 // 2))

            # C（最新，-1 天）：孤儿缓存，但若淘汰 B 后已在上限内，应保留
            c_mp4 = norm_dir / "sig_c.mp4"
            c_mp4.write_bytes(b"C" * mb1)

            for p in (a_mp4, a_wav):
                os.utime(p, (now_ts - 20 * 86400, now_ts - 20 * 86400))
            for p in (b_mp4, b_wav):
                os.utime(p, (now_ts - 10 * 86400, now_ts - 10 * 86400))
            os.utime(c_mp4, (now_ts - 1 * 86400, now_ts - 1 * 86400))

            # 总共 4.0 MB，设上限 3.0 MB (~0.00293 GB)：必须仅淘汰 1.5 MB 的 B，留存 A (1.5 MB) + C (1.0 MB) = 2.5 MB
            max_gb = 3.0 / 1024.0
            res = storage_gc.prune_shared_cache(ws, max_shared_cache_gb=max_gb, dry_run=False)
            self.assertEqual(res["protected_active_clusters"], 1)
            self.assertEqual(res["evicted_clusters"], 1)
            self.assertTrue(a_mp4.is_file() and a_wav.is_file())
            self.assertFalse(b_mp4.exists() or b_wav.exists())
            self.assertTrue(c_mp4.is_file())

    def test_05_plain_cn_report_zero_leaks_and_cli_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            (ws / "accounts" / "acc1" / "projects").mkdir(parents=True)
            rep = storage_gc.gc_workspace(ws, seal_inactive_days=7.0, max_shared_cache_gb=15.0, dry_run=True)
            txt = storage_gc.render_storage_report_cn(rep)
            self.assertIn("工作区存储健康报告", txt)
            self.assertIsNone(common.DELIVERABLE_META_RE.search(txt), f"泄漏黑话或路径: {txt}")

            cli_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "workflow_guard.py"),
                    "storage-report",
                    "--workspace-root",
                    str(ws),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            self.assertIn("工作区存储体检账单", cli_res.stdout)


if __name__ == "__main__":
    unittest.main()
