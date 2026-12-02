#!/usr/bin/env python3
"""Opuscar Wave 1 (P1): GPU/多 Worker 渲染桥、WATCH_GL_LOST、readcheck 与亮底/拍二 QA 门禁测试。"""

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

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import common as C
import independent_verifier as IV
import knowledge_animator as KA

CAPTURE_MJS = SCRIPTS / "capture_html_video.mjs"


def _make_video_from_fn(
    out_mp4: Path,
    *,
    width: int = 240,
    height: int = 360,
    fps: int = 30,
    duration_sec: float = 3.0,
    frame_fn,
) -> Path:
    ffmpeg = C.find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("需要 ffmpeg 合成测试视频")
    n_frames = max(6, int(round(fps * duration_sec)))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "pipe:0",
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-color_range", "tv",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    for idx in range(n_frames):
        rgb = frame_fn(idx, n_frames, height, width)
        proc.stdin.write(rgb.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    if proc.stderr:
        proc.stderr.close()
    if rc != 0:
        raise RuntimeError(f"ffmpeg 写合成视频失败: {err}")
    return out_mp4


def _probe_video_stream(mp4_path: Path) -> dict:
    ffprobe = C.find_bin("ffprobe") or "ffprobe"
    out = subprocess.check_output(
        [
            ffprobe, "-v", "error", "-count_frames",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,pix_fmt,color_range,color_space,color_primaries,color_transfer,r_frame_rate,nb_read_frames",
            "-of", "json", str(mp4_path),
        ],
        text=True,
    )
    doc = json.loads(out)
    return doc["streams"][0]


def _run_capture(args: list[str], *, env_extra: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    import os

    node = C.find_bin("node") or "node"
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [node, str(CAPTURE_MJS), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _has_browser_runtime() -> bool:
    info = C.detect_browser_renderer() if hasattr(C, "detect_browser_renderer") else {}
    if info.get("available"):
        return True
    node = C.find_bin("node")
    pw_dir = Path.home() / ".short-video-studio" / "node_tools" / "node_modules" / "playwright-core"
    return bool(node and pw_dir.is_dir())


class TestOpuscarP1RenderAndQA(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="svs_opus_p1_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── 1. 静态语法、红线与 WATCH_GL_LOST 源码守卫 ─────────────────────────

    def test_01_static_syntax_contracts_and_redlines(self) -> None:
        node = C.find_bin("node") or "node"
        chk = subprocess.run([node, "--check", str(CAPTURE_MJS)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        mjs_src = CAPTURE_MJS.read_text(encoding="utf-8")
        for token in (
            "WATCH_GL_LOST",
            "__SVS_GL_LOST",
            "HTMLCanvasElement.prototype.getContext",
            "webglcontextlost",
            "--use-angle=metal",
            "--use-angle=swiftshader",
            "--force-color-profile=srgb",
            "resolveFfmpegBin()",
            "__SVS_PLAIN_SHIM",
            "noise=c0s=",
            "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709",
        ):
            self.assertIn(token, mjs_src)

        # 红线：4 个本波次文件零个人家目录路径、零废弃参数/yuvj420p
        forbidden_home = chr(47) + "Users" + chr(47)
        for fp in (
            CAPTURE_MJS,
            SCRIPTS / "knowledge_animator.py",
            SCRIPTS / "independent_verifier.py",
            Path(__file__).resolve(),
        ):
            txt = fp.read_text(encoding="utf-8")
            self.assertNotIn(forbidden_home, txt, f"{fp.name} 不得包含个人绝对路径")
        for bad in ("-vsync", "-filter_complex_script", "drawtext", "yuvj420p"):
            self.assertNotIn(bad, mjs_src)

    # ── 2. Headless Chrome --readcheck 四大情形 ─────────────────────────────

    def test_02_readcheck_four_cases_real_chrome(self) -> None:
        if not _has_browser_runtime():
            self.skipTest("缺少 node / playwright-core 运行环境")

        proj = self.root / "rc_proj"
        proj.mkdir(parents=True, exist_ok=True)

        # (a) 阅读时间足够 -> exit 0（含 pass:true 装饰字与 window.render 兼容）
        (proj / "ok.html").write_text(
            """<!doctype html><html><body style="margin:0;background:#f4efe4;">
            <script>
              window.DUR = 5.0;
              window.render = function(t) { window.__t = t; };
              window.TEXTS = function(t) {
                const res = [];
                // 6 个汉字 -> max(1.5, 6/4.5 + 1.5) = 2.833s，此处完整可见 3.6s -> PASS
                if (t >= 0.4 && t <= 4.0) {
                  res.push({ id: "headline", text: "水墨宣纸质感", x0: 100, y0: 300, x1: 980, y1: 420 });
                }
                // pass:true 不计时
                if (t >= 0.0 && t <= 0.3) {
                  res.push({ id: "decor", text: "一闪而过的装饰印章文字", x0: 20, y0: 20, x1: 260, y1: 80, pass: true });
                }
                return res;
              };
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        rc_ok_json = self.root / "rc_ok.json"
        r_ok = _run_capture([
            str(proj), "--readcheck", "--page", "ok.html",
            "--size", "1080x1920", "--readcheck-step", "0.04",
            "--readcheck-out", str(rc_ok_json),
        ])
        self.assertEqual(r_ok.returncode, 0, f"stdout={r_ok.stdout}\nstderr={r_ok.stderr}")
        doc_ok = json.loads(rc_ok_json.read_text(encoding="utf-8"))
        self.assertEqual(doc_ok["status"], "PASS")
        self.assertTrue(doc_ok["passed"])
        self.assertEqual(doc_ok["checked_count"], 1)
        self.assertEqual(doc_ok["passing_count"], 1)

        # (b) 文字停留太短 -> exit 1
        (proj / "short.html").write_text(
            """<!doctype html><html><body style="margin:0;">
            <script>
              window.DUR = 4.0;
              window.seek = function(t) {};
              window.TEXTS = function(t) {
                // 10 个汉字需要 3.72s，但仅停留 0.8s -> FAIL too_short
                if (t >= 0.5 && t <= 1.3) {
                  return [{ id: "fast", text: "这段标题闪得实在太快", x0: 120, y0: 400, x1: 960, y1: 500 }];
                }
                return [];
              };
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        rc_short_json = self.root / "rc_short.json"
        r_short = _run_capture([
            str(proj), "--readcheck", "--page", "short.html",
            "--size", "1080x1920", "--readcheck-out", str(rc_short_json),
        ])
        self.assertEqual(r_short.returncode, 1, f"stdout={r_short.stdout}\nstderr={r_short.stderr}")
        doc_short = json.loads(rc_short_json.read_text(encoding="utf-8"))
        self.assertEqual(doc_short["status"], "FAIL")
        self.assertFalse(doc_short["passed"])
        self.assertEqual(doc_short["failures"][0]["reason"], "too_short")

        # (c) 文字裁出画外 -> exit 1 (never_fully_visible)
        (proj / "cropped.html").write_text(
            """<!doctype html><html><body style="margin:0;">
            <script>
              window.DUR = 4.0;
              window.seek = function(t) {};
              window.TEXTS = function(t) {
                return [{ id: "oob", text: "裁出画外标题", x0: 800, y0: 300, x1: 1180, y1: 420 }];
              };
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        rc_crop_json = self.root / "rc_crop.json"
        r_crop = _run_capture([
            str(proj), "--readcheck", "--page", "cropped.html",
            "--size", "1080x1920", "--readcheck-out", str(rc_crop_json),
        ])
        self.assertEqual(r_crop.returncode, 1, f"stdout={r_crop.stdout}\nstderr={r_crop.stderr}")
        doc_crop = json.loads(rc_crop_json.read_text(encoding="utf-8"))
        self.assertEqual(doc_crop["failures"][0]["reason"], "never_fully_visible")

        # (d) 无 window.TEXTS -> exit 2 (NOT_CHECKED)
        (proj / "no_texts.html").write_text(
            """<!doctype html><html><body style="margin:0;">
            <script>
              window.DUR = 3.0;
              window.seek = function(t) {};
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        rc_none_json = self.root / "rc_none.json"
        r_none = _run_capture([
            str(proj), "--readcheck", "--page", "no_texts.html",
            "--size", "1080x1920", "--readcheck-out", str(rc_none_json),
        ])
        self.assertEqual(r_none.returncode, 2, f"stdout={r_none.stdout}\nstderr={r_none.stderr}")
        doc_none = json.loads(rc_none_json.read_text(encoding="utf-8"))
        self.assertEqual(doc_none["status"], "NOT_CHECKED")
        self.assertFalse(doc_none["passed"])

    # ── 3. Headless Chrome --export-events 导出 window.EV ──────────────────

    def test_03_export_events_persists_window_ev(self) -> None:
        if not _has_browser_runtime():
            self.skipTest("缺少 node / playwright-core 运行环境")

        proj = self.root / "ev_proj"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "index.html").write_text(
            """<!doctype html><html><body style="margin:0;background:#ece6d8;">
            <script>
              window.DUR = 6.5;
              window.OPUSCAR_META = { compositorId: "ink_wash_paper", surfaceTone: "paper", cadenceFps: 12 };
              window.EV = [
                { t: 2.2, type: "silence", t1: 3.4, reason: "breathe" },
                { t: 0.35, type: "brush_stroke", material: "ink_wash_paper", intensity: 0.85, pan: -0.2 },
                { t: 4.1, type: "seal_stamp", material: "ink_wash_paper", intensity: 1.0, pan: 0.1 }
              ];
              window.seek = function(t) {};
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        ev_out = self.root / "out" / "events.json"
        r = _run_capture([str(proj), "--export-events", str(ev_out)])
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout}\nstderr={r.stderr}")
        self.assertTrue(ev_out.is_file())
        doc = json.loads(ev_out.read_text(encoding="utf-8"))
        self.assertAlmostEqual(doc["dur"], 6.5, places=2)
        self.assertEqual(len(doc["events"]), 3)
        # 校验按 t 排序与核心字段完整
        self.assertEqual([e["type"] for e in doc["events"]], ["brush_stroke", "silence", "seal_stamp"])
        self.assertEqual(doc["meta"]["compositorId"], "ink_wash_paper")
        self.assertEqual(doc["meta"]["surfaceTone"], "paper")
        self.assertEqual(doc["meta"]["cadenceFps"], 12)

    # ── 4. Headless Chrome --workers 2 + --film-grain 4 实渲 2s 1080x1920 ──

    def test_04_workers2_film_grain_and_bt709_tv_range_real_render(self) -> None:
        if not _has_browser_runtime() or not C.find_bin("ffmpeg"):
            self.skipTest("缺少 Chrome/Playwright 或 ffmpeg")

        proj = self.root / "render_proj"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "index.html").write_text(
            """<!doctype html><html><body style="margin:0;overflow:hidden;background:#efe9dc;">
            <canvas id="c" width="1080" height="1920" style="display:block;width:1080px;height:1920px;"></canvas>
            <script>
              window.DUR = 2.0;
              window.EV = [{ t: 0.5, type: "impact", material: "ink_wash_paper", intensity: 0.9 }];
              const cv = document.getElementById("c");
              const ctx = cv.getContext("2d");
              window.seek = function(t) {
                ctx.fillStyle = "#efe9dc";
                ctx.fillRect(0, 0, 1080, 1920);
                // 移动深墨方块与朱砂点，确保每帧画面真实变化且亮底墨迹清晰
                const x = 140 + Math.round((t / 2.0) * 520);
                ctx.fillStyle = "#1f2328";
                ctx.fillRect(x, 420, 320, 480);
                ctx.fillStyle = "#b83b2a";
                ctx.fillRect(x + 60, 980, 200, 180);
              };
              window.seek(0);
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        out_mp4 = self.root / "out" / "w2_grain4.mp4"
        ev_json = self.root / "out" / "w2_events.json"
        r = _run_capture([
            str(proj),
            "--fps", "30",
            "--dur", "2",
            "--size", "1080x1920",
            "--workers", "2",
            "--film-grain", "4",
            "--export-events", str(ev_json),
            "--out", str(out_mp4),
        ])
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout}\nstderr={r.stderr}")
        self.assertTrue(out_mp4.is_file())
        self.assertTrue(ev_json.is_file())
        self.assertIn("GPU/WebGL2 mode=", r.stderr)

        stream = _probe_video_stream(out_mp4)
        self.assertEqual(int(stream["width"]), 1080)
        self.assertEqual(int(stream["height"]), 1920)
        self.assertEqual(stream["r_frame_rate"], "30/1")
        self.assertEqual(int(stream["nb_read_frames"]), 60)
        self.assertEqual(stream["pix_fmt"], "yuv420p")
        self.assertNotEqual(stream["pix_fmt"], "yuvj420p")
        self.assertEqual(stream.get("color_range"), "tv")
        self.assertEqual(stream.get("color_space"), "bt709")
        self.assertEqual(stream.get("color_primaries"), "bt709")
        self.assertEqual(stream.get("color_transfer"), "bt709")

        # 顺手校验 --no-gpu 回落 SwiftShader 日志与正常出片
        out_sw = self.root / "out" / "sw_test.mp4"
        r_sw = _run_capture([
            str(proj), "--fps", "10", "--frames", "4", "--size", "320x480",
            "--no-gpu", "--out", str(out_sw),
        ])
        self.assertEqual(r_sw.returncode, 0, f"stdout={r_sw.stdout}\nstderr={r_sw.stderr}")
        self.assertIn("swiftshader", r_sw.stderr.lower())
        self.assertTrue(out_sw.is_file())

        # 顺手校验 --alpha + --workers 2 自动安全退回单 Worker 输出 qtrle/argb .mov
        out_mov = self.root / "out" / "alpha_fallback.mov"
        r_alpha = _run_capture([
            str(proj), "--fps", "10", "--frames", "4", "--size", "320x480",
            "--alpha", "--workers", "2", "--out", str(out_mov),
        ])
        self.assertEqual(r_alpha.returncode, 0, f"stdout={r_alpha.stdout}\nstderr={r_alpha.stderr}")
        self.assertIn("single worker", r_alpha.stderr.lower())
        self.assertTrue(out_mov.is_file())
        mov_stream = _probe_video_stream(out_mov)
        self.assertEqual(mov_stream["pix_fmt"], "argb")

    # ── 5. WATCH_GL_LOST 触发硬拦截（绝不静默产出全黑废片） ────────────────

    def test_05_watch_gl_lost_aborts_nonzero_and_removes_bad_output(self) -> None:
        if not _has_browser_runtime() or not C.find_bin("ffmpeg"):
            self.skipTest("缺少 Chrome/Playwright 或 ffmpeg")

        proj = self.root / "gl_lost_proj"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "index.html").write_text(
            """<!doctype html><html><body style="margin:0;background:#111;">
            <canvas id="glc" width="320" height="480"></canvas>
            <script>
              window.DUR = 1.0;
              const cv = document.getElementById("glc");
              const gl = cv.getContext("webgl2") || cv.getContext("webgl");
              let triggered = false;
              window.seek = function(t) {
                if (gl) {
                  gl.clearColor(0.2, 0.4, 0.7, 1.0);
                  gl.clear(gl.COLOR_BUFFER_BIT);
                }
                if (!triggered && t >= 0.15) {
                  triggered = true;
                  const ext = gl && gl.getExtension("WEBGL_lose_context");
                  if (ext) ext.loseContext();
                  else cv.dispatchEvent(new Event("webglcontextlost"));
                }
              };
              window.seek(0);
              window.READY = true;
            </script></body></html>""",
            encoding="utf-8",
        )
        bad_mp4 = self.root / "out" / "should_not_exist.mp4"
        r = _run_capture([
            str(proj), "--fps", "20", "--dur", "1.0", "--size", "320x480",
            "--out", str(bad_mp4),
        ])
        self.assertNotEqual(r.returncode, 0, f"WebGL 上下文丢失必须返回非零退出码！stdout={r.stdout}\nstderr={r.stderr}")
        self.assertIn("webgl_context_lost", (r.stderr + r.stdout).lower())
        self.assertFalse(bad_mp4.exists(), "发生 webgl_context_lost 后不得残留黑屏废片")

    def test_05b_timeout_sec_circuit_breaker(self) -> None:
        if not _has_browser_runtime():
            self.skipTest("缺少 Chrome/Playwright")
        proj = self.root / "hang_proj"
        proj.mkdir(parents=True, exist_ok=True)
        # 故意永远不设置 window.READY = true，测试 --timeout-sec 超时熔断
        (proj / "index.html").write_text(
            """<!doctype html><html><body><script>
              window.seek = function(t) {};
              window.READY = false;
            </script></body></html>""",
            encoding="utf-8",
        )
        r = _run_capture(
            [str(proj), "--timeout-sec", "3", "--frames", "2", "--out", str(self.root / "out" / "never.mp4")],
            timeout=20,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("timeout", (r.stderr + r.stdout).lower())

    # ── 6. audit_animation_video：亮纸/宣纸指纹、12fps 拍二、readcheck、暗底兼容 ─

    def test_06_audit_paper_tone_and_white_screen_rejection(self) -> None:
        if not C.find_bin("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        # (a) 宣纸亮底 + 真实水墨连续平滑运动内容 -> paper 模式 PASS
        def _paper_ink_frame(i: int, n: int, h: int, w: int) -> np.ndarray:
            arr = np.empty((h, w, 3), dtype=np.uint8)
            arr[:, :, 0] = 240
            arr[:, :, 1] = 234
            arr[:, :, 2] = 222
            x0 = int(20 + (w - 110) * 0.5 * (1.0 + math.sin(i * 0.14)))
            arr[60:220, x0 : x0 + 70] = (34, 32, 30)  # 墨块占比 > 10%
            return arr

        paper_mp4 = _make_video_from_fn(self.root / "paper_ok.mp4", duration_sec=2.5, frame_fn=_paper_ink_frame)
        aud_paper = KA.audit_animation_video(paper_mp4, dead_sec=2.5, surface_tone="paper")
        self.assertEqual(aud_paper["surface_tone"], "paper")
        self.assertTrue(aud_paper["luminance_fingerprint"]["ok"], aud_paper["luminance_fingerprint"])
        self.assertGreaterEqual(aud_paper["luminance_fingerprint"]["contrast_span"], 28.0)
        self.assertEqual(aud_paper["flash_frames"], [])
        self.assertTrue(aud_paper["passed"], aud_paper)

        # (b) 全白死屏 -> paper 模式必判 FAIL
        white_mp4 = _make_video_from_fn(
            self.root / "white_dead.mp4",
            duration_sec=2.5,
            frame_fn=lambda i, n, h, w: np.full((h, w, 3), 255, dtype=np.uint8),
        )
        aud_white = KA.audit_animation_video(white_mp4, dead_sec=2.5, surface_tone="paper")
        self.assertFalse(aud_white["luminance_fingerprint"]["ok"])
        self.assertFalse(aud_white["passed"])

        # (b2) 亮底单帧剧烈白闪（均值骤升 > 55 并回落）-> paper 模式精准抓出 flash_frames
        def _paper_flash_frame(i: int, n: int, h: int, w: int) -> np.ndarray:
            arr = np.full((h, w, 3), 140, dtype=np.uint8)
            x0 = int(20 + (w - 110) * 0.5 * (1.0 + math.sin(i * 0.14)))
            arr[60:220, x0 : x0 + 70] = (40, 40, 40)
            if i == n // 2:
                arr[:, :] = 250
            return arr

        flash_mp4 = _make_video_from_fn(self.root / "paper_flash.mp4", duration_sec=2.5, frame_fn=_paper_flash_frame)
        aud_flash = KA.audit_animation_video(flash_mp4, dead_sec=2.5, surface_tone="paper")
        self.assertGreater(len(aud_flash["flash_frames"]), 0)
        self.assertFalse(aud_flash["passed"])

        # (c) 传入 readcheck 失败报告时纳入最终 passed 判定
        aud_rc_fail = KA.audit_animation_video(
            paper_mp4,
            dead_sec=2.5,
            surface_tone="paper",
            readcheck_report={
                "status": "FAIL",
                "passed": False,
                "failures": [{"id": "t1", "reason": "too_short", "visible_sec": 0.9, "required_sec": 2.8}],
            },
        )
        self.assertFalse(aud_rc_fail["passed"])
        self.assertEqual(aud_rc_fail["readcheck"]["failed_count"], 1)

        aud_rc_ok = KA.audit_animation_video(
            paper_mp4,
            dead_sec=2.5,
            surface_tone="paper",
            readcheck_report={"status": "PASS", "passed": True, "failures": []},
        )
        self.assertTrue(aud_rc_ok["passed"])
        self.assertTrue(aud_rc_ok["readcheck"]["passed"])

    def test_07_audit_12fps_step_on_twos_no_false_positive_but_catches_real_glitch(self) -> None:
        if not C.find_bin("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        # 30fps 容器承载 12fps 拍二动画：每拍翻动产生显著画面位移（delta > 12），中间保持帧 delta ≈ 0
        def _twos_frame(i: int, n: int, h: int, w: int, glitch_idx: int | None = None) -> np.ndarray:
            arr = np.empty((h, w, 3), dtype=np.uint8)
            arr[:, :, 0] = 238
            arr[:, :, 1] = 232
            arr[:, :, 2] = 220
            t_sec = i / 30.0
            step_idx = int(math.floor(t_sec * 12.0 + 1e-6))
            # 交替横向大幅移动深墨块，确保每次 12fps 翻帧全帧平均差分 > 12
            x0 = 10 + ((step_idx * 37) % max(10, w - 100))
            y0 = 40 + ((step_idx * 23) % max(10, h - 180))
            arr[y0 : y0 + 120, x0 : x0 + 90] = (28, 30, 34)
            if glitch_idx is not None and i == glitch_idx:
                # 真实单帧错乱：突发整屏暗青错帧
                arr[:, :] = (32, 36, 44)
            return arr

        twos_clean = _make_video_from_fn(
            self.root / "twos_clean.mp4",
            fps=30,
            duration_sec=3.0,
            frame_fn=lambda i, n, h, w: _twos_frame(i, n, h, w, glitch_idx=None),
        )
        # 不传 cadence_fps 时旧逻辑会把拍二当跳变误杀（验证根因复现）
        aud_naive = KA.audit_animation_video(twos_clean, dead_sec=2.5, surface_tone="paper")
        self.assertGreater(aud_naive["single_frame_spike_count"], 0, "预期不指定 cadence_fps 时旧邻帧中位数会误杀拍二")

        # 传入 cadence_fps=12 时：0 误杀且通过！
        aud_twos = KA.audit_animation_video(twos_clean, dead_sec=2.5, surface_tone="paper", cadence_fps=12.0)
        self.assertEqual(aud_twos["single_frame_spike_count"], 0, aud_twos["single_frame_spikes"])
        self.assertEqual(aud_twos["cadence_fps"], 12.0)
        self.assertTrue(aud_twos["passed"], aud_twos)

        # 插入真实单帧错乱（无论落在保持帧还是步进帧）：cadence_fps=12 仍必须精准抓获！
        twos_glitch = _make_video_from_fn(
            self.root / "twos_glitch.mp4",
            fps=30,
            duration_sec=3.0,
            frame_fn=lambda i, n, h, w: _twos_frame(i, n, h, w, glitch_idx=46),
        )
        aud_glitch = KA.audit_animation_video(twos_glitch, dead_sec=2.5, surface_tone="paper", cadence_fps=12.0)
        self.assertGreater(aud_glitch["single_frame_spike_count"], 0, "拍二模式仍必须精准抓出真实单帧错乱")
        self.assertFalse(aud_glitch["passed"])

    def test_08_audit_dark_style_default_backward_compatible(self) -> None:
        if not C.find_bin("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        # 暗底标准画面（均值 ~22，高亮占比 ~2.5%，p99 >= 180，平滑运动）在默认 dark_style=True 下 100% PASS
        def _dark_ok_frame(i: int, n: int, h: int, w: int) -> np.ndarray:
            arr = np.full((h, w, 3), 20, dtype=np.uint8)
            x0 = int(20 + (w - 70) * 0.5 * (1.0 + math.sin(i * 0.14)))
            arr[80:140, x0 : x0 + 30] = (230, 235, 240)
            return arr

        dark_mp4 = _make_video_from_fn(self.root / "dark_ok.mp4", duration_sec=2.5, frame_fn=_dark_ok_frame)
        aud = KA.audit_animation_video(dark_mp4)
        self.assertEqual(aud["surface_tone"], "dark")
        self.assertTrue(aud["luminance_fingerprint"]["ok"], aud["luminance_fingerprint"])
        self.assertTrue(aud["passed"], aud)

    # ── 7. independent_verifier bb_no_visual_freeze 显式 holds 协调 ────────

    def test_09_independent_verifier_freeze_respects_declared_holds(self) -> None:
        if not C.find_bin("ffmpeg"):
            self.skipTest("需要 ffmpeg")

        # 构造 7.5s 视频：0~1.0s 运动、1.0~5.0s 刻意定格标题（4.0s > 3.0s 静止阈值）、5.0~7.5s 运动
        def _hold_title_frame(i: int, n: int, h: int, w: int) -> np.ndarray:
            t_sec = i / 30.0
            arr = np.full((h, w, 3), 26, dtype=np.uint8)
            if 1.0 <= t_sec <= 5.0:
                # 4 秒静止标题定格
                arr[120:200, 50:190] = (210, 200, 185)
            else:
                x0 = 15 + int((i * 11) % max(10, w - 70))
                arr[80:220, x0 : x0 + 55] = (90, 185, 220)
            return arr

        hold_mp4 = _make_video_from_fn(
            self.root / "hold_title.mp4",
            width=270,
            height=480,
            fps=30,
            duration_sec=7.5,
            frame_fn=_hold_title_frame,
        )

        # Mock inspect_images 加速视觉抽帧测试，聚焦 bb_no_visual_freeze 真实像素差分行为
        def _fake_inspect(paths):
            return {str(p): {"backend": "apple_vision", "faces": [], "texts": []} for p in paths}

        with mock.patch.object(IV, "inspect_images", side_effect=_fake_inspect):
            # (a) 无 holds 声明：必须按原黑盒逻辑判 FAIL
            pipe_no_hold = self.root / "pipe_no_hold"
            pipe_no_hold.mkdir(parents=True, exist_ok=True)
            _, _, _, _, freeze_no_hold = IV.verify_visual_and_subtitle_blackbox(
                hold_mp4, self.root / "tmp_no_hold", [], pipeline_dir=pipe_no_hold
            )
            self.assertFalse(freeze_no_hold["passed"], freeze_no_hold)
            self.assertGreater(freeze_no_hold["max_static_sec"], 3.0)

            # (b) 00_treatment.json 显式声明合法停顿 [1.0, 5.0]：剔除该窗口后 PASS
            pipe_with_hold = self.root / "pipe_with_hold"
            pipe_with_hold.mkdir(parents=True, exist_ok=True)
            C.write_json(pipe_with_hold / "00_treatment.json", {
                "title": "定格标题停顿测试",
                "holds": [[1.0, 5.0]],
            })
            _, _, _, _, freeze_with_hold = IV.verify_visual_and_subtitle_blackbox(
                hold_mp4, self.root / "tmp_with_hold", [], pipeline_dir=pipe_with_hold
            )
            self.assertTrue(freeze_with_hold["passed"], freeze_with_hold)
            self.assertLessEqual(freeze_with_hold["max_static_sec"], freeze_with_hold["threshold_sec"])
            self.assertGreater(freeze_with_hold.get("exempted_hold_steps", 0), 0)

            # (c) 只声明了 [0.0, 0.5] 的无关停顿，1.0~5.0s 的未声明停顿仍必须判 FAIL（绝不放水）
            pipe_wrong_hold = self.root / "pipe_wrong_hold"
            pipe_wrong_hold.mkdir(parents=True, exist_ok=True)
            C.write_json(pipe_wrong_hold / "00_treatment.json", {
                "holds": [[0.0, 0.5]],
            })
            _, _, _, _, freeze_wrong = IV.verify_visual_and_subtitle_blackbox(
                hold_mp4, self.root / "tmp_wrong_hold", [], pipeline_dir=pipe_wrong_hold
            )
            self.assertFalse(freeze_wrong["passed"], freeze_wrong)


if __name__ == "__main__":
    unittest.main()
