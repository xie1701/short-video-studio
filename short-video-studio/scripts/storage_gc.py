#!/usr/bin/env python3
"""
[工作区存储体检、硬链接无损去重、旧项目温封存与共享缓存 LRU 水位线回收 · storage_gc.py]

设计原则（KISS + 零误删安全底线）：
1. 绝不触碰任何项目的 `out/` 成品交付目录、以及用户原始素材目录 (`raw_media` / `raw_selected`)。
2. 同卷同哈希的不可变媒体文件通过 `os.replace(tmp_hardlink, dst)` 原子合并为单份物理块。
3. 超过 `seal_inactive_days`（默认 7 天）且 `out/output_final.mp4` 已归档的老项目自动温封存：
   清理大体积中间 WAV 与重复成品实体，仅保留轻量化 JSON/MD 剪辑配方账本。
4. `accounts/*/shared_cache/normalized/` 超出 `max_shared_cache_gb`（默认 15 GB）时，
   仅按最久未访问顺序淘汰 `st_nlink == 1`（未被任何活跃工程或草稿硬链接引用）的孤儿缓存。
"""

from __future__ import annotations

import collections
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (  # noqa: E402
    IMMUTABLE_MEDIA_EXTS,
    maybe_reexec_in_venv,
    resolve_default_workspace_root,
    sha256_file,
    write_json,
)

DEFAULT_SEAL_INACTIVE_DAYS = 7.0
DEFAULT_MAX_SHARED_CACHE_GB = 15.0
_MIN_DEDUP_BYTES = 256 * 1024
_NOISE_MTIME_NAMES = frozenset({
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    "tidy_report.json",
    "gc_report.json",
    "sealed_receipt.json",
})


def _resolve_ws_root(workspace_root: Optional[Path] = None) -> Path:
    return Path(workspace_root).expanduser() if workspace_root is not None else resolve_default_workspace_root()


def _iter_regular_files(root: Path):
    if not root.is_dir():
        return
    for p in root.rglob("*"):
        try:
            if p.is_symlink() or not p.is_file():
                continue
            if p.name.startswith(".svs_dedup_"):
                continue
        except OSError:
            continue
        yield p


def _project_last_active_ts(proj_dir: Path) -> Optional[float]:
    latest: Optional[float] = None
    for f in _iter_regular_files(proj_dir):
        if f.name in _NOISE_MTIME_NAMES:
            continue
        try:
            mt = f.stat().st_mtime
        except OSError:
            continue
        if latest is None or mt > latest:
            latest = mt
    return latest


def _project_has_pipeline_temp_or_heavy_media(pipeline_dir: Path) -> bool:
    if not pipeline_dir.is_dir():
        return False
    from workflow_guard import (  # noqa: E402
        DEEP_CLEAN_FILES,
        DEEP_CLEAN_SUBDIRS,
        SEALED_EXTRA_FILES,
        TEMP_PROCESS_FILES,
        TEMP_SUBDIRS,
    )

    for dname in TEMP_SUBDIRS + DEEP_CLEAN_SUBDIRS:
        if (pipeline_dir / dname).is_dir():
            return True
    for fname in TEMP_PROCESS_FILES + DEEP_CLEAN_FILES + SEALED_EXTRA_FILES:
        if (pipeline_dir / fname).is_file():
            return True
    if any(pipeline_dir.glob("_bb_tmp*")):
        return True
    return False


def _dir_physical_and_logical_bytes(root: Path) -> Tuple[int, int, int]:
    if not root.is_dir():
        return 0, 0, 0
    seen_inos: Dict[Tuple[int, int], int] = {}
    logical = 0
    count = 0
    for f in _iter_regular_files(root):
        try:
            st = f.stat()
        except OSError:
            continue
        logical += st.st_size
        count += 1
        key = (st.st_dev, st.st_ino)
        if key not in seen_inos:
            seen_inos[key] = st.st_size
    return sum(seen_inos.values()), logical, count


def inspect_workspace_storage(
    workspace_root: Optional[Path] = None,
    *,
    seal_inactive_days: float = DEFAULT_SEAL_INACTIVE_DAYS,
    max_shared_cache_gb: float = DEFAULT_MAX_SHARED_CACHE_GB,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """扫描工作区真实物理占用（按 inode 去重）与活跃/超期项目分布。"""
    ws = _resolve_ws_root(workspace_root)
    eff_now = float(now_ts if now_ts is not None else time.time())
    if not ws.is_dir():
        return {
            "exists": False,
            "physical_bytes": 0,
            "logical_bytes": 0,
            "file_count": 0,
            "shared_cache_physical_bytes": 0,
            "projects_physical_bytes": 0,
            "pipelines_physical_bytes": 0,
            "account_count": 0,
            "active_projects": 0,
            "inactive_projects": 0,
            "sealed_projects": 0,
            "max_shared_cache_gb": float(max_shared_cache_gb),
            "seal_inactive_days": float(seal_inactive_days),
        }

    total_phys, total_log, total_cnt = _dir_physical_and_logical_bytes(ws)
    sc_seen: Dict[Tuple[int, int], int] = {}
    proj_seen: Dict[Tuple[int, int], int] = {}
    pipe_seen: Dict[Tuple[int, int], int] = {}

    accounts_dir = ws / "accounts"
    acc_dirs = [d for d in sorted(accounts_dir.iterdir()) if d.is_dir()] if accounts_dir.is_dir() else []
    active_projects = 0
    inactive_projects = 0
    sealed_projects = 0

    for acc in acc_dirs:
        sc_dir = acc / "shared_cache"
        for f in _iter_regular_files(sc_dir):
            try:
                st = f.stat()
            except OSError:
                continue
            sc_seen.setdefault((st.st_dev, st.st_ino), st.st_size)

        projs_dir = acc / "projects"
        if not projs_dir.is_dir():
            continue
        for proj in sorted(projs_dir.iterdir()):
            if not proj.is_dir():
                continue
            for f in _iter_regular_files(proj):
                try:
                    st = f.stat()
                except OSError:
                    continue
                proj_seen.setdefault((st.st_dev, st.st_ino), st.st_size)
            pdir = proj / "pipeline"
            for f in _iter_regular_files(pdir):
                try:
                    st = f.stat()
                except OSError:
                    continue
                pipe_seen.setdefault((st.st_dev, st.st_ino), st.st_size)

            last_ts = _project_last_active_ts(proj)
            age_days = (eff_now - last_ts) / 86400.0 if last_ts is not None else 0.0
            if (pdir / "sealed_receipt.json").is_file() and not _project_has_pipeline_temp_or_heavy_media(pdir):
                sealed_projects += 1
            if age_days <= seal_inactive_days:
                active_projects += 1
            else:
                inactive_projects += 1

    return {
        "exists": True,
        "physical_bytes": total_phys,
        "logical_bytes": total_log,
        "file_count": total_cnt,
        "shared_cache_physical_bytes": sum(sc_seen.values()),
        "projects_physical_bytes": sum(proj_seen.values()),
        "pipelines_physical_bytes": sum(pipe_seen.values()),
        "account_count": len(acc_dirs),
        "active_projects": active_projects,
        "inactive_projects": inactive_projects,
        "sealed_projects": sealed_projects,
        "max_shared_cache_gb": float(max_shared_cache_gb),
        "seal_inactive_days": float(seal_inactive_days),
    }


def _anchor_priority(path: Path) -> Tuple[int, str]:
    posix = path.as_posix()
    if "/shared_cache/normalized/" in posix:
        return (0, posix)
    if "/shared_cache/" in posix:
        return (1, posix)
    if "/out/" in posix:
        return (2, posix)
    return (3, posix)


def deduplicate_immutable_media(
    workspace_root: Optional[Path] = None,
    *,
    dry_run: bool = False,
    min_bytes: int = _MIN_DEDUP_BYTES,
) -> Dict[str, Any]:
    """扫描同卷同大小同哈希的不可变媒体，通过同目录原子硬链接消除重复物理块。"""
    ws = _resolve_ws_root(workspace_root)
    if not ws.is_dir():
        return {"merged_files": 0, "dedup_groups": 0, "estimated_freed_bytes": 0}

    by_dev_size: Dict[Tuple[int, int], List[Tuple[Path, int, int]]] = collections.defaultdict(list)
    for f in _iter_regular_files(ws):
        if f.suffix.lower() not in IMMUTABLE_MEDIA_EXTS:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_size < min_bytes:
            continue
        by_dev_size[(st.st_dev, st.st_size)].append((f, st.st_ino, st.st_nlink))

    merged_files = 0
    dedup_groups = 0
    estimated_freed_bytes = 0
    pid = os.getpid()

    for (dev_id, fsize), items in by_dev_size.items():
        if len({ino for _, ino, _ in items}) < 2:
            continue
        by_hash: Dict[str, List[Tuple[Path, int, int]]] = collections.defaultdict(list)
        for fp, ino, nlink in items:
            try:
                digest = sha256_file(fp)
            except OSError:
                continue
            by_hash[digest].append((fp, ino, nlink))

        for _, group in by_hash.items():
            if len({ino for _, ino, _ in group}) < 2:
                continue
            dedup_groups += 1
            anchor_fp, anchor_ino, _ = min(group, key=lambda x: _anchor_priority(x[0]))
            ino_group_counts: Dict[int, int] = collections.Counter(ino for _, ino, _ in group)
            ino_orig_nlink: Dict[int, int] = {}
            for _, ino, nlink in group:
                ino_orig_nlink[ino] = max(ino_orig_nlink.get(ino, 0), nlink)

            replaced_per_ino: Dict[int, int] = collections.Counter()
            for idx, (target_fp, ino, _) in enumerate(group):
                if ino == anchor_ino:
                    continue
                if dry_run:
                    merged_files += 1
                    replaced_per_ino[ino] += 1
                    continue
                tmp_link = target_fp.parent / f".svs_dedup_{pid}_{idx}.tmp"
                try:
                    if tmp_link.exists() or tmp_link.is_symlink():
                        tmp_link.unlink()
                    os.link(anchor_fp, tmp_link)
                    os.replace(tmp_link, target_fp)
                    merged_files += 1
                    replaced_per_ino[ino] += 1
                except OSError:
                    try:
                        tmp_link.unlink(missing_ok=True)
                    except OSError:
                        pass

            for old_ino, rep_cnt in replaced_per_ino.items():
                if old_ino != anchor_ino and rep_cnt >= ino_orig_nlink.get(old_ino, rep_cnt + 1):
                    estimated_freed_bytes += fsize

    return {
        "merged_files": merged_files,
        "dedup_groups": dedup_groups,
        "estimated_freed_bytes": estimated_freed_bytes,
    }


def _estimate_seal_freed_bytes(pipeline_dir: Path, out_dir: Path) -> Tuple[int, List[str]]:
    from workflow_guard import (  # noqa: E402
        DEEP_CLEAN_FILES,
        DEEP_CLEAN_SUBDIRS,
        SEALED_EXTRA_FILES,
        TEMP_PROCESS_FILES,
        TEMP_SUBDIRS,
        _collect_protected_paths,
        _dir_size,
    )

    protected = _collect_protected_paths(pipeline_dir)
    freed = 0
    items: List[str] = []

    for dname in TEMP_SUBDIRS + DEEP_CLEAN_SUBDIRS:
        dp = pipeline_dir / dname
        if not dp.is_dir():
            continue
        dp_res = dp.resolve()
        if any(dp_res == pr or dp_res in pr.parents for pr in protected):
            continue
        freed += _dir_size(dp)
        items.append(dname + "/")

    cand_files = list(TEMP_PROCESS_FILES) + list(DEEP_CLEAN_FILES)
    if (out_dir / "output_final.mp4").is_file() and out_dir.resolve() != pipeline_dir.resolve():
        for fn in SEALED_EXTRA_FILES:
            if (out_dir / fn).is_file() and fn not in cand_files:
                cand_files.append(fn)
        for cref in sorted(pipeline_dir.glob("09_content_ref_*.png")):
            if cref.name not in cand_files:
                cand_files.append(cref.name)

    for fname in cand_files:
        fp = pipeline_dir / fname
        if not fp.is_file() or fp.resolve() in protected:
            continue
        try:
            st = fp.stat()
            if st.st_nlink <= 1:
                freed += st.st_size
            items.append(fname)
        except OSError:
            pass
    for tmp_cand in pipeline_dir.glob("_bb_tmp*"):
        if tmp_cand.is_dir():
            freed += _dir_size(tmp_cand)
            items.append(tmp_cand.name + "/")
    return freed, items


def seal_inactive_projects(
    workspace_root: Optional[Path] = None,
    *,
    seal_inactive_days: float = DEFAULT_SEAL_INACTIVE_DAYS,
    dry_run: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """对超出保留期的已完结旧项目执行温封存（绝不删 out/ 与 raw_media/raw_selected），活跃期只清纯临时渲染帧目录。"""
    from workflow_guard import _dir_size, tidy_workspace  # noqa: E402

    ws = _resolve_ws_root(workspace_root)
    accounts_dir = ws / "accounts"
    if not accounts_dir.is_dir():
        return {"sealed_projects": 0, "active_projects_kept": 0, "removed_backups": 0, "estimated_freed_bytes": 0}

    eff_now = float(now_ts if now_ts is not None else time.time())
    sealed_count = 0
    active_kept = 0
    removed_backups = 0
    estimated_freed = 0

    for acc in sorted(accounts_dir.iterdir()):
        projs_dir = acc / "projects"
        if not projs_dir.is_dir():
            continue
        for proj in sorted(projs_dir.iterdir()):
            if not proj.is_dir():
                continue
            last_ts = _project_last_active_ts(proj)
            age_days = (eff_now - last_ts) / 86400.0 if last_ts is not None else 0.0
            pdir = proj / "pipeline"
            odir = proj / "out"

            if age_days <= seal_inactive_days:
                active_kept += 1
                if pdir.is_dir():
                    for tmp_dname in ("_render_final", "_render_preview"):
                        tdp = pdir / tmp_dname
                        if tdp.is_dir():
                            estimated_freed += _dir_size(tdp)
                            if not dry_run:
                                shutil.rmtree(tdp, ignore_errors=True)
                    for btmp in pdir.glob("_bb_tmp*"):
                        if btmp.is_dir():
                            estimated_freed += _dir_size(btmp)
                            if not dry_run:
                                shutil.rmtree(btmp, ignore_errors=True)
                continue

            # 超期项目：必须确认 out/output_final.mp4 已完结归档，才执行温封存与老升级备份清理
            has_final_out = (odir / "output_final.mp4").is_file()
            if has_final_out and pdir.is_dir() and _project_has_pipeline_temp_or_heavy_media(pdir):
                est_b, _ = _estimate_seal_freed_bytes(pdir, odir)
                if dry_run:
                    estimated_freed += est_b
                    sealed_count += 1
                else:
                    rep = tidy_workspace(pdir, out_dir=odir, keep_temp=False, deep_clean=True)
                    estimated_freed += int(rep.get("freed_bytes") or 0)
                    write_json(pdir / "sealed_receipt.json", {
                        "sealed_at": int(eff_now),
                        "seal_inactive_days": float(seal_inactive_days),
                        "project_age_days": round(age_days, 2),
                        "removed_paths": rep.get("removed_paths") or [],
                        "out_final_preserved": True,
                    })
                    sealed_count += 1

            if has_final_out:
                for bdir in sorted(proj.glob("_backup_*")):
                    if not bdir.is_dir():
                        continue
                    b_ts = _project_last_active_ts(bdir)
                    b_age = (eff_now - b_ts) / 86400.0 if b_ts is not None else age_days
                    if b_age > seal_inactive_days:
                        b_size = _dir_size(bdir)
                        estimated_freed += b_size
                        removed_backups += 1
                        if not dry_run:
                            shutil.rmtree(bdir, ignore_errors=True)

    return {
        "sealed_projects": sealed_count,
        "active_projects_kept": active_kept,
        "removed_backups": removed_backups,
        "estimated_freed_bytes": estimated_freed,
    }


def _cache_cluster_key(rel_path: Path) -> str:
    name = rel_path.name
    if name.endswith(".motion.json"):
        return rel_path.with_name(name[: -len(".motion.json")]).as_posix()
    return rel_path.with_suffix("").as_posix()


def prune_shared_cache(
    workspace_root: Optional[Path] = None,
    *,
    max_shared_cache_gb: float = DEFAULT_MAX_SHARED_CACHE_GB,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """超限时按 LRU 仅淘汰未被引用的孤儿 shared_cache/normalized 缓存（st_nlink > 1 绝对受保护）。"""
    ws = _resolve_ws_root(workspace_root)
    accounts_dir = ws / "accounts"
    limit_bytes = int(max(0.0, float(max_shared_cache_gb)) * (1024 ** 3))
    if not accounts_dir.is_dir():
        return {
            "before_physical_bytes": 0,
            "limit_bytes": limit_bytes,
            "evicted_clusters": 0,
            "evicted_files": 0,
            "protected_active_clusters": 0,
            "estimated_freed_bytes": 0,
        }

    all_sc_inos: Dict[Tuple[int, int], int] = {}
    clusters: Dict[Tuple[str, str], List[Tuple[Path, Tuple[int, int], int, int, float]]] = collections.defaultdict(list)

    for acc in sorted(accounts_dir.iterdir()):
        sc_dir = acc / "shared_cache"
        for f in _iter_regular_files(sc_dir):
            try:
                st = f.stat()
            except OSError:
                continue
            ino_key = (st.st_dev, st.st_ino)
            all_sc_inos.setdefault(ino_key, st.st_size)

        norm_dir = sc_dir / "normalized"
        for f in _iter_regular_files(norm_dir):
            try:
                st = f.stat()
            except OSError:
                continue
            rel = f.relative_to(norm_dir)
            ckey = (acc.name, _cache_cluster_key(rel))
            clusters[ckey].append((f, (st.st_dev, st.st_ino), st.st_size, st.st_nlink, st.st_mtime))

    cur_phys = sum(all_sc_inos.values())
    if cur_phys <= limit_bytes:
        return {
            "before_physical_bytes": cur_phys,
            "limit_bytes": limit_bytes,
            "evicted_clusters": 0,
            "evicted_files": 0,
            "protected_active_clusters": 0,
            "estimated_freed_bytes": 0,
        }

    orphan_candidates: List[Tuple[float, Tuple[str, str], List[Tuple[Path, Tuple[int, int], int, int, float]]]] = []
    protected_clusters = 0

    for ckey, members in clusters.items():
        has_active_ref = any(
            (fp.suffix.lower() in IMMUTABLE_MEDIA_EXTS and nlink > 1)
            for fp, _, _, nlink, _ in members
        )
        if has_active_ref:
            protected_clusters += 1
            continue
        newest_mtime = max(mt for _, _, _, _, mt in members)
        orphan_candidates.append((newest_mtime, ckey, members))

    orphan_candidates.sort(key=lambda x: x[0])

    evicted_clusters = 0
    evicted_files = 0
    freed_bytes = 0
    remaining = cur_phys

    for _, _, members in orphan_candidates:
        if remaining <= limit_bytes:
            break
        evicted_clusters += 1
        cluster_inos: Dict[Tuple[int, int], int] = {}
        for fp, ikey, sz, nlink, _ in members:
            if dry_run:
                evicted_files += 1
                if nlink <= 1 and ikey in all_sc_inos:
                    cluster_inos.setdefault(ikey, sz)
            else:
                try:
                    fp.unlink(missing_ok=True)
                    evicted_files += 1
                    if nlink <= 1 and ikey in all_sc_inos:
                        cluster_inos.setdefault(ikey, sz)
                except OSError:
                    pass
        delta = sum(cluster_inos.values())
        for ik in cluster_inos:
            all_sc_inos.pop(ik, None)
        remaining = max(0, remaining - delta)
        freed_bytes += delta

    return {
        "before_physical_bytes": cur_phys,
        "limit_bytes": limit_bytes,
        "evicted_clusters": evicted_clusters,
        "evicted_files": evicted_files,
        "protected_active_clusters": protected_clusters,
        "estimated_freed_bytes": freed_bytes,
    }


def gc_workspace(
    workspace_root: Optional[Path] = None,
    *,
    seal_inactive_days: float = DEFAULT_SEAL_INACTIVE_DAYS,
    max_shared_cache_gb: float = DEFAULT_MAX_SHARED_CACHE_GB,
    deduplicate: bool = True,
    dry_run: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """执行三级无损回收：1) 同卷原子硬链接去重 2) 超期旧项目温封存 3) 共享缓存超限 LRU 清理。"""
    ws = _resolve_ws_root(workspace_root)
    before = inspect_workspace_storage(
        ws,
        seal_inactive_days=seal_inactive_days,
        max_shared_cache_gb=max_shared_cache_gb,
        now_ts=now_ts,
    )

    dedup_res = (
        deduplicate_immutable_media(ws, dry_run=dry_run)
        if deduplicate
        else {"merged_files": 0, "dedup_groups": 0, "estimated_freed_bytes": 0}
    )
    seal_res = seal_inactive_projects(
        ws,
        seal_inactive_days=seal_inactive_days,
        dry_run=dry_run,
        now_ts=now_ts,
    )
    cache_res = prune_shared_cache(
        ws,
        max_shared_cache_gb=max_shared_cache_gb,
        dry_run=dry_run,
    )

    if dry_run:
        est_freed = (
            int(dedup_res["estimated_freed_bytes"])
            + int(seal_res["estimated_freed_bytes"])
            + int(cache_res["estimated_freed_bytes"])
        )
        after = dict(before)
        after["physical_bytes"] = max(0, before["physical_bytes"] - est_freed)
        freed_bytes = est_freed
    else:
        after = inspect_workspace_storage(
            ws,
            seal_inactive_days=seal_inactive_days,
            max_shared_cache_gb=max_shared_cache_gb,
            now_ts=now_ts,
        )
        freed_bytes = max(0, before["physical_bytes"] - after["physical_bytes"])

    return {
        "dry_run": bool(dry_run),
        "seal_inactive_days": float(seal_inactive_days),
        "max_shared_cache_gb": float(max_shared_cache_gb),
        "before": before,
        "after": after,
        "dedup": dedup_res,
        "seal": seal_res,
        "cache": cache_res,
        "freed_physical_bytes": freed_bytes,
        "freed_physical_mb": round(freed_bytes / (1024.0 * 1024.0), 2),
        "freed_physical_gb": round(freed_bytes / (1024.0 ** 3), 3),
    }


def _fmt_size_cn(num_bytes: int) -> str:
    mb = num_bytes / (1024.0 * 1024.0)
    if mb >= 1024.0:
        return f"{mb / 1024.0:.2f} GB"
    return f"{mb:.1f} MB"


def render_storage_report_cn(rep: Dict[str, Any]) -> str:
    """将体检或回收结果格式化为面向用户的纯中文大白话说明（零个人路径与内部术语）。"""
    if "before" in rep and "after" in rep:
        b = rep["before"]
        a = rep["after"]
        mode_cn = "试运行预估（未实际改动磁盘）" if rep.get("dry_run") else "已完成真实安全瘦身"
        dedup = rep.get("dedup") or {}
        seal = rep.get("seal") or {}
        cache = rep.get("cache") or {}
        lines = [
            f"【工作区存储健康报告 · {mode_cn}】",
            f"- 账号数量：{b.get('account_count', 0)} 个；近期热态项目（{rep.get('seal_inactive_days', 7):.0f} 天内）：{a.get('active_projects', 0)} 个；超期旧项目：{a.get('inactive_projects', 0)} 个",
            f"- 实际物理占盘：瘦身前 {_fmt_size_cn(int(b.get('physical_bytes', 0)))} → 瘦身后 {_fmt_size_cn(int(a.get('physical_bytes', 0)))}（累计节省 {_fmt_size_cn(int(rep.get('freed_physical_bytes', 0)))}）",
            f"- 共享素材缓存：当前实占 {_fmt_size_cn(int(a.get('shared_cache_physical_bytes', 0)))} / 上限 {rep.get('max_shared_cache_gb', 15):.1f} GB",
            f"- 第 1 步同内容去重合并：{dedup.get('dedup_groups', 0)} 组共 {dedup.get('merged_files', 0)} 个重复媒体文件改为零占用共享链接",
            f"- 第 2 步超期旧项目温封存：封存 {seal.get('sealed_projects', 0)} 个已完结老项目、清理 {seal.get('removed_backups', 0)} 个历史迁移备份（成品与原素材 100% 完好）",
            f"- 第 3 步共享缓存容量修剪：清理 {cache.get('evicted_clusters', 0)} 组超限无引用缓存（保护 {cache.get('protected_active_clusters', 0)} 组热用缓存）",
        ]
        return "\n".join(lines)

    lines = [
        "【工作区存储体检账单】",
        f"- 账号数量：{rep.get('account_count', 0)} 个；近期热态项目（{rep.get('seal_inactive_days', 7):.0f} 天内）：{rep.get('active_projects', 0)} 个；超期旧项目：{rep.get('inactive_projects', 0)} 个（已封存 {rep.get('sealed_projects', 0)} 个）",
        f"- 实际物理占盘：{_fmt_size_cn(int(rep.get('physical_bytes', 0)))}（逻辑展示大小 {_fmt_size_cn(int(rep.get('logical_bytes', 0)))}，共 {rep.get('file_count', 0)} 个文件）",
        f"- 共享素材缓存实占：{_fmt_size_cn(int(rep.get('shared_cache_physical_bytes', 0)))} / 上限 {rep.get('max_shared_cache_gb', 15):.1f} GB",
        f"- 各项目目录实占：{_fmt_size_cn(int(rep.get('projects_physical_bytes', 0)))}",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    maybe_reexec_in_venv()
