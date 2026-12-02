#!/usr/bin/env python3
"""
开发态黄金基准客观评测打榜器（仅驻 dev_tools/，绝不随主包分发）。

能力与边界：
1. 对 test_output/benchmark_corpus/（6 行业原材 + 6 套对抗毒丸）或任意隔离目录（无 forensic/）
   执行 4 项真黑盒客观评测：
   - 脱离 final_bbox 的全帧独立字幕反演与防漂移校验
   - 轻量语音感知质量客观裁判（DNSMOS P.835 ONNX CPU 可选 + 物理信号代理）
   - 跨镜 CIE ΔE2000 色彩连续性与肤色合规校验
   - 画外配音 B-roll 多帧大脸张嘴穿帮检测
2. 可选挂载开发机 DOVER（视频画质美学）与 NISQA v2（语音自然度）钩子：
   未安装时优雅记录 status="optional_not_installed"，绝不崩溃，主包零重型 ML 依赖。
3. 输出 benchmark_leaderboard.json 与 benchmark_leaderboard.md 总结报告（路径全面脱敏）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import write_json
import independent_verifier as IV

INDUSTRY_SUITES: Tuple[str, ...] = (
    "catering",
    "workshop",
    "home_space",
    "clinic_beauty",
    "talking_head",
    "code_demo",
)

ADVERSARIAL_SUITES: Tuple[str, ...] = (
    "poison_reverb_noise",
    "poison_log_mixed_wb",
    "poison_retake_interruption",
    "poison_opaque_filenames",
    "poison_talking_broll",
    "poison_handheld_shake",
)

MEDIA_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
MEDIA_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac"}


def _safe_rel_path(target: Path, base: Path) -> str:
    """将绝对路径脱敏为相对路径（永不泄漏本机用户家目录绝对路径）。"""
    try:
        return target.resolve().relative_to(base.resolve()).as_posix()
    except Exception:
        try:
            return target.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        except Exception:
            return target.name


def _run_external_ml_cmd(cmd_template: str, media_path: Path, timeout_sec: int = 120) -> Optional[Dict[str, Any]]:
    """通过环境变量配置的开发态 CLI 钩子调用外部评测工具，安全解析 JSON 输出。"""
    tokens = shlex.split(cmd_template)
    expanded = [tok.replace("{video}", str(media_path)).replace("{media}", str(media_path)) for tok in tokens]
    if str(media_path) not in expanded:
        expanded.append(str(media_path))
    proc = subprocess.run(
        expanded,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    for line in reversed(raw.splitlines()):
        line_s = line.strip()
        if line_s.startswith("{") and line_s.endswith("}"):
            try:
                parsed = json.loads(line_s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    try:
        val = float(raw.splitlines()[-1].strip())
        return {"score": val}
    except Exception:
        return None


def probe_optional_dover(video_path: Path, *, enabled: bool = True) -> Dict[str, Any]:
    """可选开发态 DOVER 视频感知画质钩子（未安装优雅记录 optional_not_installed）。"""
    if not enabled:
        return {
            "tool": "DOVER",
            "status": "optional_skipped",
            "available": False,
            "score": None,
            "note": "已通过 --skip-optional-ml 跳过可选评测钩子",
        }
    cmd_env = os.environ.get("SVS_DOVER_CMD", "").strip()
    if cmd_env:
        try:
            parsed = _run_external_ml_cmd(cmd_env, video_path)
            if isinstance(parsed, dict) and parsed.get("score") is not None:
                return {
                    "tool": "DOVER",
                    "status": "ok",
                    "available": True,
                    "score": round(float(parsed["score"]), 4),
                    "aesthetic": parsed.get("aesthetic"),
                    "technical": parsed.get("technical"),
                    "via": "env_cmd",
                }
            return {
                "tool": "DOVER",
                "status": "optional_error",
                "available": True,
                "score": None,
                "note": "SVS_DOVER_CMD 未返回有效分数 JSON",
            }
        except Exception as exc:
            return {
                "tool": "DOVER",
                "status": "optional_error",
                "available": True,
                "score": None,
                "note": f"DOVER 调用异常: {type(exc).__name__}",
            }

    if importlib.util.find_spec("dover") is None:
        return {
            "tool": "DOVER",
            "status": "optional_not_installed",
            "available": False,
            "score": None,
            "note": "开发机未安装 DOVER（可通过 SVS_DOVER_CMD 或安装 dover 包启用）",
        }

    return {
        "tool": "DOVER",
        "status": "optional_not_installed",
        "available": False,
        "score": None,
        "note": "检测到 dover 模块但未配置 SVS_DOVER_CMD 权重入口，已安全跳过",
    }


def probe_optional_nisqa_v2(media_path: Path, *, enabled: bool = True) -> Dict[str, Any]:
    """可选开发态 NISQA v2 语音自然度钩子（未安装优雅记录 optional_not_installed）。"""
    if not enabled:
        return {
            "tool": "NISQA_v2",
            "status": "optional_skipped",
            "available": False,
            "score": None,
            "note": "已通过 --skip-optional-ml 跳过可选评测钩子",
        }
    cmd_env = os.environ.get("SVS_NISQA_CMD", "").strip()
    if cmd_env:
        try:
            parsed = _run_external_ml_cmd(cmd_env, media_path)
            score_v = None
            if isinstance(parsed, dict):
                score_v = parsed.get("mos") if parsed.get("mos") is not None else parsed.get("score")
            if score_v is not None:
                return {
                    "tool": "NISQA_v2",
                    "status": "ok",
                    "available": True,
                    "score": round(float(score_v), 4),
                    "mos": round(float(score_v), 4),
                    "noi": parsed.get("noi"),
                    "dis": parsed.get("dis"),
                    "col": parsed.get("col"),
                    "loud": parsed.get("loud"),
                    "via": "env_cmd",
                }
            return {
                "tool": "NISQA_v2",
                "status": "optional_error",
                "available": True,
                "score": None,
                "note": "SVS_NISQA_CMD 未返回有效 MOS JSON",
            }
        except Exception as exc:
            return {
                "tool": "NISQA_v2",
                "status": "optional_error",
                "available": True,
                "score": None,
                "note": f"NISQA v2 调用异常: {type(exc).__name__}",
            }

    if importlib.util.find_spec("nisqa") is None:
        return {
            "tool": "NISQA_v2",
            "status": "optional_not_installed",
            "available": False,
            "score": None,
            "note": "开发机未安装 NISQA v2（可通过 SVS_NISQA_CMD 或安装 nisqa 包启用）",
        }

    return {
        "tool": "NISQA_v2",
        "status": "optional_not_installed",
        "available": False,
        "score": None,
        "note": "检测到 nisqa 模块但未配置 SVS_NISQA_CMD 权重入口，已安全跳过",
    }


def _load_json_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalize_manifest_cuts(raw_cuts: Any) -> Optional[List[float]]:
    """规范化 case_manifest.json 的 sequence_cuts_sec（兼容 float、单点 dict 与 {start,end} 区间列表）。"""
    if not isinstance(raw_cuts, list) or not raw_cuts:
        return None
    pts: List[float] = []
    n_items = len(raw_cuts)
    for idx, item in enumerate(raw_cuts):
        if isinstance(item, (int, float)):
            pts.append(float(item))
        elif isinstance(item, str):
            try:
                pts.append(float(item.strip()))
            except ValueError:
                continue
        elif isinstance(item, dict):
            matched = False
            for key in ("at_sec", "time_sec", "cut_sec", "t_cut", "t_cut_sec", "sec"):
                if item.get(key) is not None:
                    try:
                        pts.append(float(item[key]))
                        matched = True
                        break
                    except (TypeError, ValueError):
                        pass
            if not matched:
                s_val = item.get("start") if item.get("start") is not None else item.get("start_sec")
                e_val = item.get("end") if item.get("end") is not None else item.get("end_sec")
                if s_val is not None:
                    try:
                        sv = float(s_val)
                        if sv > 0.05:
                            pts.append(sv)
                    except (TypeError, ValueError):
                        pass
                if e_val is not None and idx < n_items - 1:
                    try:
                        pts.append(float(e_val))
                    except (TypeError, ValueError):
                        pass
    valid = sorted(p for p in pts if p > 0.05)
    dedup: List[float] = []
    for p in valid:
        if not dedup or abs(p - dedup[-1]) >= 0.05:
            dedup.append(round(p, 3))
    return dedup or None


def discover_benchmark_cases(
    corpus_dir: Path,
    *,
    suites: Optional[Sequence[str]] = None,
    max_items_per_suite: int = 0,
) -> List[Dict[str, Any]]:
    """发现 benchmark_corpus 下的 6 行业原材 + 6 套对抗毒丸样本（完全不依赖 forensic/）。"""
    cdir = Path(corpus_dir)
    if not cdir.exists():
        return []

    wanted = {s.strip() for s in (suites or []) if s and s.strip()}
    cases: List[Dict[str, Any]] = []

    def _collect_media(folder: Path) -> List[Path]:
        items: List[Path] = []
        for p in sorted(folder.rglob("*")):
            if not p.is_file() or p.name.startswith("."):
                continue
            if "forensic" in p.parts:
                continue
            if p.suffix.lower() in MEDIA_VIDEO_EXTS or p.suffix.lower() in MEDIA_AUDIO_EXTS:
                items.append(p)
        return items

    raw_dir = cdir / "raw"
    if raw_dir.is_dir():
        for ind_dir in sorted(p for p in raw_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            suite_id = f"raw/{ind_dir.name}"
            if wanted and ind_dir.name not in wanted and suite_id not in wanted:
                continue
            media_files = _collect_media(ind_dir)
            if max_items_per_suite > 0:
                media_files = media_files[:max_items_per_suite]
            for mp in media_files:
                subs_p = mp.with_suffix(".subtitles.json")
                if not subs_p.is_file() and (mp.parent / "05_subtitles.json").is_file():
                    subs_p = mp.parent / "05_subtitles.json"
                edl_p = mp.with_suffix(".edl.json")
                if not edl_p.is_file() and (mp.parent / "04_edl.json").is_file():
                    edl_p = mp.parent / "04_edl.json"
                cases.append({
                    "case_id": f"raw_{ind_dir.name}_{mp.stem}",
                    "category": "raw",
                    "suite": ind_dir.name,
                    "suite_key": suite_id,
                    "media_path": mp,
                    "rel_path": _safe_rel_path(mp, cdir),
                    "is_audio_only": mp.suffix.lower() in MEDIA_AUDIO_EXTS,
                    "subtitles_path": subs_p if subs_p.is_file() else None,
                    "edl_path": edl_p if edl_p.is_file() else None,
                    "cut_times_sec": None,
                    "check_lip_flap_as_broll": False,
                    "expected_poison": False,
                })

    adv_dir = cdir / "adversarial"
    if adv_dir.is_dir():
        for s_dir in sorted(p for p in adv_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            suite_id = f"adversarial/{s_dir.name}"
            if wanted and s_dir.name not in wanted and suite_id not in wanted:
                continue
            manifest = _load_json_safe(s_dir / "case_manifest.json")
            media_files = _collect_media(s_dir)
            if max_items_per_suite > 0:
                media_files = media_files[:max_items_per_suite]
            seq_cuts = _normalize_manifest_cuts(manifest.get("sequence_cuts_sec"))
            for mp in media_files:
                subs_p = mp.with_suffix(".subtitles.json")
                if not subs_p.is_file() and (mp.parent / "05_subtitles.json").is_file():
                    subs_p = mp.parent / "05_subtitles.json"
                elif not subs_p.is_file() and (s_dir / "05_subtitles.json").is_file():
                    subs_p = s_dir / "05_subtitles.json"
                edl_p = mp.with_suffix(".edl.json")
                if not edl_p.is_file() and (mp.parent / "04_edl.json").is_file():
                    edl_p = mp.parent / "04_edl.json"
                elif not edl_p.is_file() and (s_dir / "04_edl.json").is_file():
                    edl_p = s_dir / "04_edl.json"

                cuts_for_item = seq_cuts if (s_dir.name == "poison_log_mixed_wb" and "sequence" in mp.stem.lower()) else None
                in_broll_pool = ("broll_pool" in mp.parts) or (s_dir.name == "poison_talking_broll" and "broll" in mp.stem.lower())
                cases.append({
                    "case_id": f"adv_{s_dir.name}_{mp.stem}",
                    "category": "adversarial",
                    "suite": s_dir.name,
                    "suite_key": suite_id,
                    "media_path": mp,
                    "rel_path": _safe_rel_path(mp, cdir),
                    "is_audio_only": mp.suffix.lower() in MEDIA_AUDIO_EXTS,
                    "subtitles_path": subs_p if subs_p.is_file() else None,
                    "edl_path": edl_p if edl_p.is_file() else None,
                    "cut_times_sec": cuts_for_item,
                    "check_lip_flap_as_broll": bool(in_broll_pool),
                    "expected_poison": True,
                })

    # 兜底：当传入独立单目录（无 raw/ 或 adversarial/ 子目录）时直接评测其中媒体
    if not cases:
        direct_media = _collect_media(cdir)
        if max_items_per_suite > 0:
            direct_media = direct_media[:max_items_per_suite]
        for mp in direct_media:
            subs_p = mp.with_suffix(".subtitles.json")
            if not subs_p.is_file() and (mp.parent / "05_subtitles.json").is_file():
                subs_p = mp.parent / "05_subtitles.json"
            edl_p = mp.with_suffix(".edl.json")
            if not edl_p.is_file() and (mp.parent / "04_edl.json").is_file():
                edl_p = mp.parent / "04_edl.json"
            cases.append({
                "case_id": f"custom_{mp.stem}",
                "category": "custom",
                "suite": "custom",
                "suite_key": "custom",
                "media_path": mp,
                "rel_path": _safe_rel_path(mp, cdir),
                "is_audio_only": mp.suffix.lower() in MEDIA_AUDIO_EXTS,
                "subtitles_path": subs_p if subs_p.is_file() else None,
                "edl_path": edl_p if edl_p.is_file() else None,
                "cut_times_sec": None,
                "check_lip_flap_as_broll": False,
                "expected_poison": False,
            })

    return cases


def _compute_composite_score(oracles: Dict[str, Any], *, is_audio_only: bool) -> float:
    """将 4 项真黑盒客观指标映射为可解释 0~100 综合分，用于打榜排序。"""
    spq = oracles.get("speech_perceptual_quality") or {}
    ovrl = float(spq.get("ovrl") or 1.0)
    bak = float(spq.get("bak") or 1.0)
    speech_score = max(0.0, min(100.0, ((0.55 * ovrl + 0.45 * bak) - 1.0) / 4.0 * 100.0))
    if not spq.get("has_audio", True):
        # 无音轨的纯画面原材/空镜，语音分不拉胯，按中性分记
        speech_score = 75.0
    if is_audio_only:
        return round(speech_score, 2)

    sub = oracles.get("subtitle_independent_fullframe") or {}
    if sub.get("passed", True):
        drift = float(sub.get("max_claimed_vs_measured_drift_px") or 0.0)
        sub_score = max(70.0, 100.0 - drift * 0.8)
    else:
        sub_score = 15.0 if sub.get("blackbox_geometry_drift_detected") else 40.0

    col = oracles.get("cross_shot_color_continuity") or {}
    max_de = float(col.get("max_delta_e2000") or 0.0)
    skin_v = int(col.get("skin_sector_violations") or 0)
    color_score = max(0.0, 100.0 - max_de * 6.5 - skin_v * 25.0)

    lip = oracles.get("voiceover_lip_flap") or {}
    if lip.get("lip_flap_violation"):
        lip_score = 0.0
    elif lip.get("status") == "SKIPPED_UNAVAILABLE":
        lip_score = 70.0
    else:
        lip_score = 100.0

    total = 0.25 * sub_score + 0.30 * speech_score + 0.25 * color_score + 0.20 * lip_score
    return round(max(0.0, min(100.0, total)), 2)


def evaluate_single_case(
    case: Dict[str, Any],
    *,
    run_optional_ml: bool = True,
    tmp_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """对单个基准样本运行 4 项真黑盒客观裁判 + 可选 DOVER/NISQA v2 钩子。"""
    t0 = time.monotonic()
    mpath = Path(case["media_path"])
    is_audio_only = bool(case.get("is_audio_only"))

    own_td: Optional[tempfile.TemporaryDirectory[str]] = None
    work_dir = Path(tmp_root) if tmp_root is not None else None
    if work_dir is None:
        own_td = tempfile.TemporaryDirectory(prefix="svs_eval_case_")
        work_dir = Path(own_td.name)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        speech_res = IV.measure_speech_perceptual_quality(mpath)
        if is_audio_only:
            sub_res: Dict[str, Any] = {
                "status": "PASS",
                "passed": True,
                "blackbox_geometry_drift_detected": False,
                "max_claimed_vs_measured_drift_px": 0.0,
                "skipped_reason": "audio_only_media",
            }
            color_res: Dict[str, Any] = {
                "status": "PASS",
                "passed": True,
                "cuts_checked": 0,
                "max_delta_e2000": 0.0,
                "skin_sector_violations": 0,
                "skipped_reason": "audio_only_media",
            }
            lip_res: Dict[str, Any] = {
                "status": "PASS",
                "passed": True,
                "lip_flap_violation": False,
                "segments_checked": 0,
                "skipped_reason": "audio_only_media",
            }
        else:
            sub_res = IV.verify_subtitles_independent_fullframe(
                mpath,
                subtitles_json=case.get("subtitles_path"),
                tmp_dir=work_dir / "sub",
            )
            color_res = IV.verify_cross_shot_color_continuity(
                mpath,
                edl=case.get("edl_path"),
                cut_times_sec=case.get("cut_times_sec"),
                tmp_dir=work_dir / "color",
            )
            if case.get("edl_path") is not None or case.get("check_lip_flap_as_broll"):
                lip_res = IV.verify_voiceover_lip_flap_blackbox(
                    mpath,
                    edl=case.get("edl_path"),
                    tmp_dir=work_dir / "lip",
                )
            else:
                lip_res = {
                    "status": "PASS",
                    "passed": True,
                    "lip_flap_violation": False,
                    "segments_checked": 0,
                    "skipped_reason": "raw_clip_not_voiceover_broll",
                }

        dover_res = (
            {
                "tool": "DOVER",
                "status": "optional_skipped",
                "available": False,
                "score": None,
                "note": "纯音频文件不适用 DOVER",
            }
            if is_audio_only
            else probe_optional_dover(mpath, enabled=run_optional_ml)
        )
        nisqa_res = probe_optional_nisqa_v2(mpath, enabled=run_optional_ml)
    finally:
        if own_td is not None:
            own_td.cleanup()

    oracles = {
        "subtitle_independent_fullframe": sub_res,
        "speech_perceptual_quality": speech_res,
        "cross_shot_color_continuity": color_res,
        "voiceover_lip_flap": lip_res,
    }
    optional_ml = {
        "dover": dover_res,
        "nisqa_v2": nisqa_res,
    }

    failed_oracles: List[str] = []
    for k, res in oracles.items():
        st = str(res.get("status") or "")
        # 纯无音轨原材的语音检测不记为视觉失败
        if k == "speech_perceptual_quality" and not res.get("has_audio", True) and not case.get("expected_poison"):
            continue
        if st == "FAIL":
            failed_oracles.append(k)

    composite = _compute_composite_score(oracles, is_audio_only=is_audio_only)
    elapsed = round(time.monotonic() - t0, 3)

    return {
        "case_id": case["case_id"],
        "category": case["category"],
        "suite": case["suite"],
        "suite_key": case["suite_key"],
        "rel_path": case["rel_path"],
        "expected_poison": bool(case.get("expected_poison")),
        "composite_score": composite,
        "oracle_passed": len(failed_oracles) == 0,
        "failed_oracles": failed_oracles,
        "elapsed_sec": elapsed,
        "oracles": {
            "subtitle_independent_fullframe": {
                "status": sub_res.get("status"),
                "passed": sub_res.get("passed"),
                "blackbox_geometry_drift_detected": sub_res.get("blackbox_geometry_drift_detected", False),
                "max_claimed_vs_measured_drift_px": sub_res.get("max_claimed_vs_measured_drift_px", 0.0),
                "max_center_dev_px": sub_res.get("max_center_dev_px", 0.0),
                "localization_backends": sub_res.get("localization_backends", []),
            },
            "speech_perceptual_quality": {
                "status": speech_res.get("status"),
                "passed": speech_res.get("passed"),
                "backend": speech_res.get("backend"),
                "has_audio": speech_res.get("has_audio", False),
                "ovrl": speech_res.get("ovrl"),
                "sig": speech_res.get("sig"),
                "bak": speech_res.get("bak"),
                "metrics": speech_res.get("metrics", {}),
            },
            "cross_shot_color_continuity": {
                "status": color_res.get("status"),
                "passed": color_res.get("passed"),
                "cuts_checked": color_res.get("cuts_checked", 0),
                "max_delta_e2000": color_res.get("max_delta_e2000", 0.0),
                "skin_sector_violations": color_res.get("skin_sector_violations", 0),
            },
            "voiceover_lip_flap": {
                "status": lip_res.get("status"),
                "passed": lip_res.get("passed"),
                "lip_flap_violation": lip_res.get("lip_flap_violation", False),
                "segments_checked": lip_res.get("segments_checked", 0),
                "vision_backend": lip_res.get("vision_backend"),
            },
        },
        "optional_ml": optional_ml,
    }


def _render_leaderboard_markdown(report: Dict[str, Any]) -> str:
    """生成可读性高、路径脱敏的 Markdown 黄金基准打榜总结报告。"""
    s = report["summary"]
    lines: List[str] = [
        "# Short-Video-Studio 黄金基准客观评测打榜报告",
        "",
        f"- **生成时间 (UTC)**：`{report['generated_at_utc']}`",
        f"- **隔离无 forensic/ 模式**：`{'是 (零依赖 forensic/)' if report['isolated_no_forensic_mode'] else '否'}`",
        f"- **样本总数**：`{s['total_cases']}`（原材 `{s['raw_cases']}` / 对抗毒丸 `{s['adversarial_cases']}` / 自定义 `{s['custom_cases']}`）",
        f"- **综合平均分**：`{s['mean_composite_score']:.2f} / 100.0`",
        f"- **可选开发态模型状态**：DOVER=`{s['optional_ml_status']['dover']}` · NISQA v2=`{s['optional_ml_status']['nisqa_v2']}`",
        "",
        "## 一、 套件排行榜（按综合客观分降序）",
        "",
        "| 排名 | 套件 | 类别 | 样本数 | 综合均分 | 语音 OVRL 均分 | 最大跨镜 ΔE2000 | 字幕漂移检出 | 画外音张嘴穿帮 |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for rank, row in enumerate(report["suite_leaderboard"], start=1):
        lines.append(
            f"| {rank} | `{row['suite_key']}` | {row['category']} | {row['cases_count']} | "
            f"**{row['mean_composite_score']:.2f}** | {row['mean_speech_ovrl']:.2f} | "
            f"{row['max_delta_e2000']:.2f} | {row['subtitle_drift_hits']} | {row['lip_flap_hits']} |"
        )

    lines.extend([
        "",
        "## 二、 单样本真黑盒客观指标明细",
        "",
        "| 样本 | 套件 | 综合分 | 语音 (OVRL/BAK/后端) | 跨镜 ΔE2000 | 字幕防漂移 | 画外音张嘴 | DOVER / NISQA |",
        "| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :--- |",
    ])
    for item in report["cases"]:
        oc = item["oracles"]
        sp = oc["speech_perceptual_quality"]
        co = oc["cross_shot_color_continuity"]
        su = oc["subtitle_independent_fullframe"]
        li = oc["voiceover_lip_flap"]
        opt = item["optional_ml"]
        sp_str = f"{sp['ovrl']:.2f}/{sp['bak']:.2f} ({sp['backend']})" if sp.get("has_audio") else "无音轨"
        su_str = "DRIFT!" if su.get("blackbox_geometry_drift_detected") else ("PASS" if su.get("passed") else "FAIL")
        li_str = "LIP_FLAP!" if li.get("lip_flap_violation") else str(li.get("status"))
        d_s = opt["dover"]["score"] if opt["dover"].get("score") is not None else opt["dover"]["status"]
        n_s = opt["nisqa_v2"]["score"] if opt["nisqa_v2"].get("score") is not None else opt["nisqa_v2"]["status"]
        lines.append(
            f"| `{item['rel_path']}` | `{item['suite_key']}` | {item['composite_score']:.1f} | "
            f"{sp_str} | {co['max_delta_e2000']:.2f} | {su_str} | {li_str} | {d_s} / {n_s} |"
        )
    return "\n".join(lines) + "\n"


def run_benchmark_evaluation(
    corpus_dir: Path,
    output_dir: Path,
    *,
    suites: Optional[Sequence[str]] = None,
    max_items_per_suite: int = 0,
    run_optional_ml: bool = True,
) -> Dict[str, Any]:
    """执行黄金基准打榜并落盘 benchmark_leaderboard.json 与 benchmark_leaderboard.md。"""
    cdir = Path(corpus_dir)
    odir = Path(output_dir)
    odir.mkdir(parents=True, exist_ok=True)

    discovered = discover_benchmark_cases(
        cdir,
        suites=suites,
        max_items_per_suite=max_items_per_suite,
    )

    evaluated: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="svs_eval_bench_") as td:
        td_root = Path(td)
        for idx, case in enumerate(discovered):
            res = evaluate_single_case(
                case,
                run_optional_ml=run_optional_ml,
                tmp_root=td_root / f"c_{idx:04d}",
            )
            evaluated.append(res)

    by_suite: Dict[str, List[Dict[str, Any]]] = {}
    for row in evaluated:
        by_suite.setdefault(row["suite_key"], []).append(row)

    suite_leaderboard: List[Dict[str, Any]] = []
    for skey, rows in by_suite.items():
        scores = [float(r["composite_score"]) for r in rows]
        ovrls = [
            float(r["oracles"]["speech_perceptual_quality"]["ovrl"])
            for r in rows
            if r["oracles"]["speech_perceptual_quality"].get("has_audio")
            and r["oracles"]["speech_perceptual_quality"].get("ovrl") is not None
        ]
        des = [float(r["oracles"]["cross_shot_color_continuity"]["max_delta_e2000"]) for r in rows]
        suite_leaderboard.append({
            "suite_key": skey,
            "suite": rows[0]["suite"],
            "category": rows[0]["category"],
            "cases_count": len(rows),
            "oracle_pass_count": sum(1 for r in rows if r["oracle_passed"]),
            "mean_composite_score": round(sum(scores) / len(scores), 2) if scores else 0.0,
            "mean_speech_ovrl": round(sum(ovrls) / len(ovrls), 3) if ovrls else 0.0,
            "max_delta_e2000": round(max(des), 2) if des else 0.0,
            "subtitle_drift_hits": sum(
                1 for r in rows if r["oracles"]["subtitle_independent_fullframe"].get("blackbox_geometry_drift_detected")
            ),
            "lip_flap_hits": sum(
                1 for r in rows if r["oracles"]["voiceover_lip_flap"].get("lip_flap_violation")
            ),
        })
    suite_leaderboard.sort(key=lambda x: (-x["mean_composite_score"], x["suite_key"]))

    all_scores = [float(r["composite_score"]) for r in evaluated]
    dover_statuses = sorted({r["optional_ml"]["dover"]["status"] for r in evaluated}) or ["optional_not_installed"]
    nisqa_statuses = sorted({r["optional_ml"]["nisqa_v2"]["status"] for r in evaluated}) or ["optional_not_installed"]

    report: Dict[str, Any] = {
        "schema_version": "w3.benchmark_leaderboard.v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "isolated_no_forensic_mode": True,
        "depends_on_forensic": False,
        "corpus_has_forensic_dir": (cdir / "forensic").exists(),
        "expected_industry_suites": list(INDUSTRY_SUITES),
        "expected_adversarial_suites": list(ADVERSARIAL_SUITES),
        "summary": {
            "total_cases": len(evaluated),
            "raw_cases": sum(1 for r in evaluated if r["category"] == "raw"),
            "adversarial_cases": sum(1 for r in evaluated if r["category"] == "adversarial"),
            "custom_cases": sum(1 for r in evaluated if r["category"] == "custom"),
            "oracle_pass_count": sum(1 for r in evaluated if r["oracle_passed"]),
            "oracle_fail_count": sum(1 for r in evaluated if not r["oracle_passed"]),
            "mean_composite_score": round(sum(all_scores) / len(all_scores), 2) if all_scores else 0.0,
            "adversarial_detected_count": sum(
                1 for r in evaluated if r["expected_poison"] and not r["oracle_passed"]
            ),
            "optional_ml_status": {
                "dover": ",".join(dover_statuses),
                "nisqa_v2": ",".join(nisqa_statuses),
            },
        },
        "suite_leaderboard": suite_leaderboard,
        "cases": sorted(evaluated, key=lambda x: (-x["composite_score"], x["case_id"])),
    }

    json_path = odir / "benchmark_leaderboard.json"
    md_path = odir / "benchmark_leaderboard.md"
    write_json(json_path, report)
    md_path.write_text(_render_leaderboard_markdown(report), encoding="utf-8")
    return {
        "report": report,
        "json_path": str(json_path),
        "md_path": str(md_path),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="开发态黄金基准客观评测打榜器（零 forensic/ 依赖）")
    parser.add_argument(
        "--corpus-dir",
        default=str(REPO_ROOT / "test_output" / "benchmark_corpus"),
        help="基准语料目录（默认 test_output/benchmark_corpus/）",
    )
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "test_output" / "benchmark_leaderboard"),
        help="排行榜输出目录（写入 benchmark_leaderboard.json 与 benchmark_leaderboard.md）",
    )
    parser.add_argument("--suites", help="可选：逗号分隔套件名过滤（如 catering,poison_reverb_noise）")
    parser.add_argument("--max-items-per-suite", type=int, default=0, help="每套件最大评测样本数（0=全部）")
    parser.add_argument("--skip-optional-ml", action="store_true", help="跳过可选 DOVER/NISQA v2 探测")
    parser.add_argument("--verify-no-forensic", action="store_true", help="若语料目录下出现 forensic/ 则报错退出")
    args = parser.parse_args(argv)

    cdir = Path(args.corpus_dir)
    if args.verify_no_forensic and (cdir / "forensic").exists():
        print("[eval_benchmark] 错误：纯净隔离模式下不应存在 forensic/ 目录", file=sys.stderr)
        return 2

    suite_list = [s.strip() for s in args.suites.split(",")] if args.suites else None
    result = run_benchmark_evaluation(
        corpus_dir=cdir,
        output_dir=Path(args.output_dir),
        suites=suite_list,
        max_items_per_suite=max(0, int(args.max_items_per_suite)),
        run_optional_ml=not args.skip_optional_ml,
    )
    summary = result["report"]["summary"]
    print(
        f"[eval_benchmark] 评测完成：{summary['total_cases']} 样本 | "
        f"均分 {summary['mean_composite_score']:.2f} | "
        f"JSON={Path(result['json_path']).name} | MD={Path(result['md_path']).name}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
