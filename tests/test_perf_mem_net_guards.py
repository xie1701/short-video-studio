#!/usr/bin/env python3
"""性能、流式内存(<1/5)、连接增稳(Keep-Alive/重试/断点续传)与并行测试防卡顿护栏回归测试。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import io
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
DEV_TOOLS_DIR = ROOT / "dev_tools"
for _p in (str(SCRIPTS_DIR), str(DEV_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import common  # noqa: E402
import render_mp4  # noqa: E402
import run_tests_fast as RTF  # noqa: E402
import step7_color_grade as S7  # noqa: E402


class _ConnectionCountingServer(ThreadingHTTPServer):
    protocol_version = "HTTP/1.1"
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass):
        super().__init__(server_address, RequestHandlerClass)
        self.accepted_connections = 0
        self._conn_lock = threading.Lock()

    def process_request(self, request, client_address):
        with self._conn_lock:
            self.accepted_connections += 1
        return super().process_request(request, client_address)


class TestPerfMemNetGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="svs_perf_guards_")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        common._HTTP_KEEPALIVE_POOL.close_all()
        self._td.cleanup()

    def _make_dynamic_portrait_video(self, out_mp4: Path, dur: float = 6.0) -> Path:
        ffmpeg = common.find_bin("ffmpeg")
        self.assertTrue(ffmpeg, "测试环境必须可用 ffmpeg")
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        # 每秒平滑变色，确保不同采样帧 RGB 数值完全可分辨
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c=0x305890:s=1080x1920:r=10:d={dur}",
                "-vf", "drawbox=x=120:y=1300:w=840:h=260:color=0xE2C488:t=fill,hue=h=t*60",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-an", str(out_mp4),
            ],
            check=True,
        )
        return out_mp4

    def test_01_streaming_subtitle_bg_strips_pixel_exact_and_fifth_memory(self) -> None:
        ffmpeg = common.find_bin("ffmpeg")
        self.assertTrue(ffmpeg)
        vid = self._make_dynamic_portrait_video(self.root / "dyn.mp4", dur=6.0)

        queries = [
            (0, 0.4, 1280, 1480),
            (1, 1.25, 1300, 1500),
            (2, 2.5, 1320, 1520),  # 刻意测试 2.5s 正好落在帧 2.25s 与 2.75s 等距边界
            (3, 3.7, 1350, 1550),
            (4, 4.9, 1290, 1490),
            (5, 5.6, 1340, 1540),
        ]

        full_cache = render_mp4._extract_subtitle_bg_frames_batch(ffmpeg, vid, fps_sample=2.0)
        self.assertGreaterEqual(len(full_cache), 10)
        full_cache_bytes = sum(arr.nbytes for _, arr in full_cache)

        stream_map = render_mp4._extract_subtitle_bg_strips_streaming(ffmpeg, vid, queries, fps_sample=2.0)
        self.assertEqual(set(stream_map.keys()), {q[0] for q in queries})
        stream_bytes = sum(arr.nbytes for arr in stream_map.values())

        self.assertLess(
            stream_bytes * 5,
            full_cache_bytes,
            f"流式条带驻留 {stream_bytes}B 未达到全画幅 {full_cache_bytes}B 的 1/5 以下",
        )
        for sub_idx, at_sec, y0, y1 in queries:
            old_strip = render_mp4._subtitle_bg_strip_from_cache(full_cache, at_sec, y0, y1)
            self.assertIsNotNone(old_strip)
            assert old_strip is not None
            self.assertTrue(
                np.array_equal(old_strip, stream_map[sub_idx]),
                f"字幕 #{sub_idx} 流式条带与全画幅批缓存像素不一致",
            )

    def test_02_streaming_luma_percentiles_exact(self) -> None:
        ffmpeg = common.find_bin("ffmpeg")
        self.assertTrue(ffmpeg)
        vid = self._make_dynamic_portrait_video(self.root / "luma.mp4", dur=5.0)
        S7._LUMA_PCT_CACHE.clear()
        p05, p50, p95 = S7.probe_luma_percentiles(str(vid), start_sec=0.0, dur_sec=5.0)  # type: ignore[misc]
        self.assertLessEqual(0.0, p05)
        self.assertLessEqual(p05, p50)
        self.assertLessEqual(p50, p95)
        self.assertLessEqual(p95, 1.0)

        # 用全帧直接手算对照一致性（误差 < 1e-5）
        res = subprocess.run(
            [
                ffmpeg, "-v", "error", "-t", "5.000", "-i", str(vid),
                "-vf", "fps=2,scale=64:114", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
            ],
            capture_output=True,
            check=True,
        )
        fb = 64 * 114 * 3
        n = len(res.stdout) // fb
        arr = np.frombuffer(res.stdout[: n * fb], dtype=np.uint8).reshape(n, 114, 64, 3).astype(np.float32) / 255.0
        luma = 0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]
        e05, e50, e95 = (float(v) for v in np.percentile(luma, [5, 50, 95]))
        self.assertAlmostEqual(p05, e05, delta=1e-5)
        self.assertAlmostEqual(p50, e50, delta=1e-5)
        self.assertAlmostEqual(p95, e95, delta=1e-5)

    def test_03_http_keepalive_transient_retry_and_fast_fail_404(self) -> None:
        state = {"flaky_hits": 0, "missing_hits": 0}
        lock = threading.Lock()

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                if self.path == "/ok":
                    body = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/flaky":
                    with lock:
                        state["flaky_hits"] += 1
                        hit = state["flaky_hits"]
                    if hit == 1:
                        err = b"bad gateway"
                        self.send_response(502)
                        self.send_header("Content-Length", str(len(err)))
                        self.end_headers()
                        self.wfile.write(err)
                    elif hit == 2:
                        # 直接强行断开 TCP socket 模拟中途掉线
                        self.close_connection = True
                        self.connection.close()
                    else:
                        body = b"recovered-after-2-faults"
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                elif self.path == "/missing":
                    with lock:
                        state["missing_hits"] += 1
                    msg = b"not found"
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)

        srv = _ConnectionCountingServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1) 连续 3 次 200 请求必须复用同 1 条 TCP Keep-Alive 连接
            for _ in range(3):
                self.assertEqual(common.http_request_bytes(f"{base}/ok", base_backoff_sec=0.01), b'{"status":"ok"}')
            self.assertEqual(srv.accepted_connections, 1)

            # 2) 连续 502 + 掉线后自动恢复成功
            got = common.http_request_bytes(f"{base}/flaky", max_retries=3, base_backoff_sec=0.01)
            self.assertEqual(got, b"recovered-after-2-faults")
            self.assertEqual(state["flaky_hits"], 3)

            # 3) 404 永久错误立即失败且不触发无意义重试
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                common.http_request_bytes(f"{base}/missing", max_retries=3, base_backoff_sec=0.01)
            self.assertEqual(ctx.exception.code, 404)
            self.assertEqual(state["missing_hits"], 1)

            # 4) 验证 mock.patch("urllib.request.urlopen") 下零阻力透明兼容
            class _FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()

            with mock.patch("urllib.request.urlopen", return_value=_FakeResp(b"mocked-bytes")):
                self.assertEqual(common.http_request_bytes("https://example.invalid/api"), b"mocked-bytes")
        finally:
            common._HTTP_KEEPALIVE_POOL.close_all()
            srv.shutdown()
            srv.server_close()

    def test_04_http_download_resumable_midstream_cutoff_206(self) -> None:
        rng = random.Random(20261207)
        payload = rng.randbytes(256 * 1024)
        total_len = len(payload)
        seen_ranges: list[str | None] = []
        calls = {"n": 0}

        class _RangeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                calls["n"] += 1
                rng_hdr = self.headers.get("Range")
                seen_ranges.append(rng_hdr)
                if not rng_hdr:
                    # 首次宣称 total_len，但发送 100KB 后直接断流
                    self.send_response(200)
                    self.send_header("Content-Length", str(total_len))
                    self.end_headers()
                    self.wfile.write(payload[:100_000])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                offset = int(rng_hdr.split("bytes=", 1)[1].split("-", 1)[0])
                tail = payload[offset:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {offset}-{total_len - 1}/{total_len}")
                self.send_header("Content-Length", str(len(tail)))
                self.end_headers()
                self.wfile.write(tail)

        srv = _ConnectionCountingServer(("127.0.0.1", 0), _RangeHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            dst = self.root / "model.onnx"
            got_sz = common.http_download_resumable(
                f"http://127.0.0.1:{srv.server_port}/model.onnx",
                dst,
                max_retries=3,
                base_backoff_sec=0.01,
            )
            self.assertEqual(got_sz, total_len)
            self.assertEqual(dst.stat().st_size, total_len)
            self.assertEqual(hashlib.sha256(dst.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())
            self.assertFalse(dst.with_name(dst.name + ".part").exists())
            self.assertEqual(seen_ranges, [None, "bytes=100000-"])
            self.assertEqual(calls["n"], 2)
        finally:
            common._HTTP_KEEPALIVE_POOL.close_all()
            srv.shutdown()
            srv.server_close()

    def test_05_polite_priority_and_fast_runner_discovery_parity(self) -> None:
        info = common.apply_polite_process_priority(nice_delta=0, enable_bg_qos=False)
        self.assertIn("already_applied", info)
        env = common.polite_subprocess_env({}, threads_cap=2)
        self.assertEqual(env["SVS_POLITE_MODE"], "1")
        self.assertEqual(env["OMP_NUM_THREADS"], "2")

        all_files = sorted((ROOT / "tests").glob("test_*.py"))
        shards = RTF.plan_test_shards(all_files, timing_cache={})
        shard_expected = sum(int(s["expected_tests"]) for s in shards)
        ast_total = sum(int(RTF._inspect_test_file(tf)["total_methods"]) for tf in all_files)
        self.assertEqual(shard_expected, ast_total, "并行分片遗漏了测试用例")

        # 验证每个文件均至少被某分片完整覆盖
        covered_files = {s["file"] for s in shards}
        non_empty_files = {tf.name for tf in all_files if int(RTF._inspect_test_file(tf)["total_methods"]) > 0}
        self.assertEqual(covered_files, non_empty_files)

        # 验证增量 AST 依赖路由精准锁定受影响文件
        selected = {
            p.name
            for p in RTF.select_changed_test_files(["short-video-studio/scripts/storage_gc.py"])
        }
        self.assertIn("test_storage_gc.py", selected)
        self.assertIn("test_repo_lint.py", selected)
        self.assertNotIn("test_studio.py", selected)


if __name__ == "__main__":
    unittest.main()
