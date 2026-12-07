#!/usr/bin/env python3
"""防卡顿多进程/类分片并发测试编排器与 AST 依赖增量测试路由器。

特性：
1. 零删减断言：完整运行 unittest 全部用例，按历史耗时或静态权重执行 LPT 长任务优先调度。
2. 类级安全分片：仅对大文件（>30 方法且 >=2 个测试类、无 load_tests）按 TestCase 类边界拆包，
   100% 尊重 setUpClass/tearDownClass 生命周期，绝不拆散单类。
3. 后台防卡顿礼貌模式（默认开启）：通过 macOS `taskpolicy -b` + `nice(10)` + 线程数封顶，
   把 CPU 优先让给前台应用，同时实现每个分片独立 TMPDIR 隔离防止并发串扰。
4. `--changed [BASE_REF]` 增量模式：结合 git diff 与 AST 静态反向依赖图，秒级跑完受影响测试。
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "short-video-studio" / "scripts"
DEV_TOOLS_DIR = ROOT / "dev_tools"
TESTS_DIR = ROOT / "tests"
CACHE_PATH = Path.home() / ".short-video-studio" / "cache" / "test_shard_timings.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import apply_polite_process_priority, polite_subprocess_env  # noqa: E402

ALWAYS_FAST_GATES: Tuple[str, ...] = (
    "test_repo_lint.py",
    "test_pipeline_contracts.py",
    "test_edit_intent_router.py",
)
_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+([\d.]+)s")
_SKIP_RE = re.compile(r"skipped=(\d+)")


def _inspect_test_file(path: Path) -> Dict[str, Any]:
    src = path.read_text(encoding="utf-8", errors="ignore")
    tree = ast.parse(src, filename=str(path))
    has_load_tests = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "load_tests"
        for n in tree.body
    )
    classes: List[Tuple[str, int, int]] = []
    total_methods = 0
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        m_count = sum(
            1
            for sub in node.body
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test_")
        )
        if m_count <= 0:
            continue
        seg_txt = ast.get_source_segment(src, node) or ""
        sub_refs = seg_txt.count("subprocess.") + seg_txt.count("run_pipeline") + seg_txt.count("ffmpeg")
        classes.append((node.name, m_count, sub_refs))
        total_methods += m_count

    subproc_total = src.count("subprocess.") + src.count("run_pipeline") + src.count("ffmpeg")
    return {
        "path": path,
        "stem": path.stem,
        "has_load_tests": has_load_tests,
        "classes": classes,
        "total_methods": total_methods,
        "subproc_refs": subproc_total,
    }


def _load_timing_cache() -> Dict[str, float]:
    try:
        if CACHE_PATH.is_file():
            doc = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                return {str(k): float(v) for k, v in doc.items() if isinstance(v, (int, float))}
    except Exception:
        pass
    return {}


def _save_timing_cache(timings: Dict[str, float]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(timings, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception:
        pass


def plan_test_shards(
    test_files: Sequence[Path],
    *,
    max_methods_per_class_shard: int = 35,
    timing_cache: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """把测试文件列表切分为保留类生命周期的安全执行分片，并按 LPT 降序排序。"""
    cache = timing_cache if timing_cache is not None else _load_timing_cache()
    shards: List[Dict[str, Any]] = []

    for tf in sorted(test_files):
        meta = _inspect_test_file(tf)
        stem = meta["stem"]
        classes: List[Tuple[str, int, int]] = meta["classes"]
        total = int(meta["total_methods"])
        if total == 0:
            continue

        if (not meta["has_load_tests"]) and total > 30 and len(classes) >= 2:
            # 按类降序贪心装箱，确保同一个 TestCase 类完整落入同一进程
            ordered_cls = sorted(classes, key=lambda c: (c[2] * 4 + c[1]), reverse=True)
            bins: List[Dict[str, Any]] = []
            for cname, mcnt, srefs in ordered_cls:
                chosen = None
                for b in bins:
                    if b["methods"] + mcnt <= max_methods_per_class_shard:
                        chosen = b
                        break
                if chosen is None:
                    chosen = {"classes": [], "methods": 0, "subproc": 0}
                    bins.append(chosen)
                chosen["classes"].append(cname)
                chosen["methods"] += mcnt
                chosen["subproc"] += srefs

            for bi, b in enumerate(bins, 1):
                sid = f"{stem}#part{bi}"
                targets = [f"tests.{stem}.{cname}" for cname in b["classes"]]
                est = cache.get(sid) or float(b["subproc"] * 4 + b["methods"])
                shards.append({
                    "id": sid,
                    "file": tf.name,
                    "targets": targets,
                    "expected_tests": b["methods"],
                    "weight": est,
                })
        else:
            sid = stem
            targets = [f"tests.{stem}"]
            est = cache.get(sid) or float(meta["subproc_refs"] * 4 + total)
            shards.append({
                "id": sid,
                "file": tf.name,
                "targets": targets,
                "expected_tests": total,
                "weight": est,
            })

    shards.sort(key=lambda s: float(s["weight"]), reverse=True)
    return shards


def build_reverse_dependency_map(tests_dir: Path = TESTS_DIR) -> Dict[str, Set[str]]:
    """基于 AST 与脚本名引用的反向映射：{本地模块名 -> 依赖它的测试文件名集合}。"""
    local_mods = (
        {p.stem for p in SCRIPTS_DIR.glob("*.py")}
        | {p.stem for p in DEV_TOOLS_DIR.glob("*.py")}
    )
    rev: Dict[str, Set[str]] = {m: set() for m in local_mods}
    script_ref_re = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9_]+)\.py\b")

    for tf in sorted(tests_dir.glob("test_*.py")):
        txt = tf.read_text(encoding="utf-8", errors="ignore")
        imported: Set[str] = set()
        try:
            tree = ast.parse(txt, filename=str(tf))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        base = alias.name.split(".")[0]
                        if base in local_mods:
                            imported.add(base)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    base = node.module.split(".")[0]
                    if base in local_mods:
                        imported.add(base)
        except SyntaxError:
            pass
        for m in script_ref_re.findall(txt):
            if m in local_mods:
                imported.add(m)
        for mod in imported:
            rev.setdefault(mod, set()).add(tf.name)
    return rev


def detect_changed_repo_files(base_ref: str = "HEAD", repo_root: Path = ROOT) -> List[str]:
    changed: Set[str] = set()
    for cmd in (
        ["git", "diff", "--name-only", base_ref],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ):
        res = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip()
                if line:
                    changed.add(line)
    if not changed and base_ref == "HEAD":
        res_prev = subprocess.run(
            ["git", "diff", "--name-only", "HEAD~1..HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if res_prev.returncode == 0:
            for line in res_prev.stdout.splitlines():
                line = line.strip()
                if line:
                    changed.add(line)
    return sorted(changed)


def select_changed_test_files(
    changed_paths: Sequence[str],
    *,
    tests_dir: Path = TESTS_DIR,
    rev_map: Optional[Dict[str, Set[str]]] = None,
) -> List[Path]:
    """根据变更文件路径精准选出直接受影响的测试文件 + 秒级契约门禁集。"""
    rev = rev_map if rev_map is not None else build_reverse_dependency_map(tests_dir)
    selected: Set[str] = {g for g in ALWAYS_FAST_GATES if (tests_dir / g).is_file()}
    for rel in changed_paths:
        p = Path(rel)
        if p.parent.name == "tests" and p.name.startswith("test_") and p.suffix == ".py":
            if (tests_dir / p.name).is_file():
                selected.add(p.name)
        elif p.suffix == ".py" and p.stem in rev:
            selected.update(rev[p.stem])
        elif p.suffix in (".json", ".mjs", ".js", ".html") and p.name in (
            "style_spectrum_library.json",
            "templates.json",
            "style_element_causality.json",
            "capture_html_video.mjs",
        ):
            selected.add("test_pipeline_contracts.py")
            selected.add("test_wave_a_audio_platform.py")
        elif p.name == "启动HyperFrames工程.command" or p.name == "启动HyperFrames工程.bat":
            selected.add("test_wave_a_audio_platform.py")
    return sorted(tests_dir / name for name in selected if (tests_dir / name).is_file())


def _run_shard(
    shard: Dict[str, Any],
    *,
    python_bin: str,
    polite: bool,
    threads_cap: int,
    verbose: bool = False,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    shard_tmp = Path(tempfile.mkdtemp(prefix=f"svs_t_{shard['id'].replace('#', '_')}_"))
    env = polite_subprocess_env(threads_cap=threads_cap) if polite else dict(os.environ)
    env["TMPDIR"] = str(shard_tmp)
    env["TEMP"] = str(shard_tmp)
    env["TMP"] = str(shard_tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    cmd = [python_bin, "-m", "unittest"]
    if verbose:
        cmd.append("-v")
    cmd.extend(shard["targets"])

    preexec = None
    if polite and sys.platform != "darwin" and hasattr(os, "nice"):
        def _renice() -> None:
            try:
                os.nice(10)
            except OSError:
                pass
        preexec = _renice
    if polite and sys.platform == "darwin" and Path("/usr/bin/taskpolicy").is_file():
        cmd = ["/usr/bin/taskpolicy", "-b", *cmd]

    try:
        res = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            preexec_fn=preexec,
            check=False,
        )
    finally:
        shutil.rmtree(shard_tmp, ignore_errors=True)

    elapsed = round(time.monotonic() - t0, 3)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    m_ran = _RAN_RE.search(combined)
    ran_cnt = int(m_ran.group(1)) if m_ran else int(shard["expected_tests"])
    m_skip = _SKIP_RE.search(combined)
    skip_cnt = int(m_skip.group(1)) if m_skip else 0
    return {
        "id": shard["id"],
        "targets": shard["targets"],
        "returncode": int(res.returncode),
        "elapsed_sec": elapsed,
        "ran": ran_cnt,
        "skipped": skip_cnt,
        "stderr_tail": (res.stderr or "")[-2000:],
        "stdout_tail": (res.stdout or "")[-1000:],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="防卡顿多进程并发与增量路由测试编排器")
    parser.add_argument("--workers", type=int, default=6, help="并发 worker 数量（默认 6，约占本机 40% 核心）")
    parser.add_argument("--polite", dest="polite", action="store_true", default=True, help="启用后台防卡顿调度（默认开启）")
    parser.add_argument("--no-polite", dest="polite", action="store_false", help="禁用后台 QoS 降级")
    parser.add_argument("--threads-cap", type=int, default=2, help="每个子进程内 FFmpeg/BLAS 最大线程数（默认 2）")
    parser.add_argument("--changed", nargs="?", const="HEAD", default=None, help="仅运行受改动影响的测试（可选传入 git 基准如 main）")
    parser.add_argument("--pattern", default="test_*.py", help="测试文件通配符（默认 test_*.py）")
    parser.add_argument("--list-only", action="store_true", help="仅列出选中的测试分片，不实际运行")
    parser.add_argument("--json-report", default=None, help="可选输出 JSON 统计报告路径")
    parser.add_argument("-v", "--verbose", action="store_true", help="透传 unittest -v 输出")
    args = parser.parse_args(argv)

    if args.polite:
        apply_polite_process_priority(nice_delta=10, enable_bg_qos=True)

    if args.changed is not None:
        changed = detect_changed_repo_files(args.changed, ROOT)
        test_files = select_changed_test_files(changed, tests_dir=TESTS_DIR)
        mode_desc = f"增量(--changed={args.changed}, 变更 {len(changed)} 文件)"
    else:
        test_files = sorted(TESTS_DIR.glob(args.pattern))
        mode_desc = f"全量({args.pattern})"

    timings = _load_timing_cache()
    shards = plan_test_shards(test_files, timing_cache=timings)
    total_expected = sum(int(s["expected_tests"]) for s in shards)
    eff_workers = max(1, min(int(args.workers), max(1, len(shards))))
    print(f"[fast-test] 模式={mode_desc} | 测试文件={len(test_files)} | 分片={len(shards)} | 用例={total_expected} | workers={eff_workers} | polite={args.polite}", flush=True)

    if args.list_only:
        for s in shards:
            print(f"  - {s['id']:45s} tests={s['expected_tests']:3d} targets={s['targets']}")
        return 0

    wall_t0 = time.monotonic()
    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=eff_workers) as pool:
        futs = {
            pool.submit(
                _run_shard,
                shard,
                python_bin=sys.executable,
                polite=bool(args.polite),
                threads_cap=int(args.threads_cap),
                verbose=bool(args.verbose),
            ): shard
            for shard in shards
        }
        done_cnt = 0
        for fut in as_completed(futs):
            rec = fut.result()
            results.append(rec)
            done_cnt += 1
            timings[rec["id"]] = rec["elapsed_sec"]
            tag = "OK" if rec["returncode"] == 0 else f"FAIL({rec['returncode']})"
            print(
                f"  [{done_cnt:2d}/{len(shards)}] {rec['id']:42s} {tag:8s} "
                f"ran={rec['ran']:3d} skip={rec['skipped']} {rec['elapsed_sec']:6.2f}s",
                flush=True,
            )

    wall_sec = round(time.monotonic() - wall_t0, 3)
    _save_timing_cache(timings)

    failed = [r for r in results if r["returncode"] != 0]
    total_ran = sum(r["ran"] for r in results)
    total_skip = sum(r["skipped"] for r in results)
    sum_cpu_sec = round(sum(r["elapsed_sec"] for r in results), 2)

    if failed:
        print("\n=== 失败分片详情 ===", file=sys.stderr)
        for f_rec in failed:
            print(f"\n--- {f_rec['id']} (exit={f_rec['returncode']}) ---\n{f_rec['stderr_tail']}", file=sys.stderr)

    summary = {
        "ok": len(failed) == 0,
        "mode": mode_desc,
        "workers": eff_workers,
        "polite": bool(args.polite),
        "test_files": len(test_files),
        "shards": len(shards),
        "total_ran": total_ran,
        "total_skipped": total_skip,
        "failed_shards": [r["id"] for r in failed],
        "wall_sec": wall_sec,
        "sum_shard_sec": sum_cpu_sec,
    }
    if args.json_report:
        rp = Path(args.json_report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps({**summary, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"\n[fast-test] {'PASS' if not failed else 'FAIL'}: "
        f"Ran {total_ran} tests (skipped={total_skip}) in {wall_sec:.2f}s wall "
        f"(累计子进程CPU时间 {sum_cpu_sec:.1f}s, {len(failed)}/{len(shards)} shards failed)",
        flush=True,
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
