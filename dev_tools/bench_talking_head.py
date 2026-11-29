#!/usr/bin/env python3
"""Compare completed talking-head editing projects across topics."""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

SCRIPTS = Path(__file__).resolve().parents[1] / "short-video-studio" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from aesthetic_critic import REVIEW_RESULT_FILE, score_aesthetic_review
from common import read_json, write_json

COLUMNS = (
    "project", "qa_fail_count", "max_headline_chars", "highlight_ratio",
    "sfx_count", "has_music_breathing", "critic_mean_score", "passed",
)


def _pipeline(project: Path) -> Path:
    return project / "pipeline" if (project / "pipeline").is_dir() else project


def _read_dict(path: Path) -> dict[str, Any]:
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_kinetic_stage_mode(plan: dict[str, Any], pkg: dict[str, Any]) -> bool:
    stage = pkg.get("kinetic_stage") or {}
    theme = str(plan.get("theme_profile") or stage.get("theme_profile") or "")
    if theme == "style_02_unified":
        return True
    if bool(stage.get("enabled")) or bool(stage.get("items")):
        return True
    if plan.get("native_style_mode") is True:
        return False
    style_id = str(plan.get("style_id") or pkg.get("style_id") or "")
    if style_id and style_id != "style_02":
        return False
    return True


def _native_sfx_bounds(
    pkg: dict[str, Any], audio: dict[str, Any], mix: dict[str, Any],
) -> tuple[int, int]:
    if pkg.get("sfx_disabled_reason"):
        return (0, 0)
    budget = pkg.get("budget") or {}
    max_sfx = budget.get("max_sfx_cues")
    if not isinstance(max_sfx, (int, float)) or max_sfx <= 0:
        dur = float(audio.get("locked_duration_sec") or mix.get("duration_sec") or 60.0)
        sfx_pm = float(pkg.get("sfx_per_min_target") or 30.0)
        max_sfx = max(5, math.ceil(dur * max(15.0, min(72.0, sfx_pm)) / 60.0))
    return (1, int(max_sfx))


def _native_critic_summary(
    offline: dict[str, Any],
    plan: dict[str, Any],
    pkg: dict[str, Any],
    scores: dict[str, Any],
    has_music_breathing: bool,
    sfx_ok: bool,
) -> tuple[float, float]:
    native_scores = dict(offline.get("scores") or {})
    cues = pkg.get("sfx_cues") or []
    times = sorted(float(c["time_sec"]) for c in cues if c.get("time_sec") is not None)
    crowded_native = sum(b - a < 0.5799 for a, b in zip(times, times[1:]))
    native_scores["audio_tension"] = round(
        max(
            0.0,
            min(
                10.0,
                9.5
                - (0.0 if has_music_breathing else 2.4)
                - (0.0 if sfx_ok else 2.5)
                - min(1.5, 0.35 * crowded_native),
            ),
        ),
        2,
    )
    vis_els = pkg.get("visual_elements") or []
    max_vis = (pkg.get("budget") or {}).get("max_visual_elements")
    has_vis = bool(vis_els) or (max_vis == 0)
    snapbacks = int(scores.get("camera_snapbacks") or 0)
    native_scores["motion_craft"] = round(
        max(0.0, min(10.0, (9.0 if has_vis else 6.5) - min(1.5, 0.45 * snapbacks))),
        2,
    )
    style_id = str(pkg.get("style_id") or plan.get("style_id") or "")
    native_scores["theme_fit"] = 9.2 if (style_id and (vis_els or plan.get("style_scene_beats"))) else 7.0
    if not native_scores:
        return (0.0, 0.0)
    mean_score = round(sum(native_scores.values()) / len(native_scores), 2)
    min_score = min(native_scores.values())
    return (mean_score, min_score)


def score_project(project: Path) -> dict[str, Any]:
    pipeline = _pipeline(project)
    offline = score_aesthetic_review(pipeline)
    saved = _read_dict(pipeline / REVIEW_RESULT_FILE)
    has_manual_review = (
        isinstance(saved.get("mean_score"), (int, float))
        and saved.get("source") != "heuristics"
    )
    if not isinstance(saved.get("mean_score"), (int, float)):
        saved = offline
    plan = _read_dict(pipeline / "03b_director_plan.json")
    pkg = _read_dict(pipeline / "06_packaging.json")
    mix = _read_dict(pipeline / "08_mix_metrics.json")
    audio = _read_dict(pipeline / "03_audio_events.json")

    scores = offline["metrics"]
    name = pipeline.parent.name if pipeline.name == "pipeline" else pipeline.name
    ratio = scores["highlight_ratio"]
    use_kinetic_stage = _is_kinetic_stage_mode(plan, pkg)

    if use_kinetic_stage:
        stage = pkg.get("kinetic_stage") or {}
        theme = str(plan.get("theme_profile") or stage.get("theme_profile") or "")
        cov_hi = 0.85 if theme == "style_02_unified" else 0.55
        has_music_breathing = bool(scores["has_music_breathing"])
        mean_score = saved["mean_score"]
        min_score = saved.get("min_score", 0)
        passes = (
            scores["qa_fail_count"] == 0 and 0 < scores["max_headline_chars"] <= 7
            and ratio is not None and 0.35 <= ratio <= cov_hi
            and 6 <= scores["sfx_count"] <= 14 and has_music_breathing
            and mean_score >= 8.5 and min_score >= 8.0
        )
    else:
        has_music_breathing = bool(scores["has_music_breathing"] or mix.get("bgm_ducking_applied"))
        sfx_min, sfx_max = _native_sfx_bounds(pkg, audio, mix)
        sfx_ok = sfx_min <= scores["sfx_count"] <= sfx_max
        if has_manual_review:
            mean_score = saved["mean_score"]
            min_score = saved.get("min_score", 0)
        else:
            mean_score, min_score = _native_critic_summary(
                offline, plan, pkg, scores, has_music_breathing, sfx_ok,
            )
        passes = (
            scores["qa_fail_count"] == 0 and 0 < scores["max_headline_chars"] <= 7
            and ratio is not None and 0.20 <= ratio <= 0.70
            and sfx_ok and has_music_breathing
            and mean_score >= 8.5 and min_score >= 8.0
        )

    row = {"project": name, **{key: scores[key] for key in COLUMNS[1:6]},
           "critic_mean_score": mean_score, "passed": passes}
    row["has_music_breathing"] = has_music_breathing
    return row


def format_markdown(rows: list[dict[str, Any]]) -> str:
    def cell(value: Any) -> str:
        if value is None:
            return "—"
        if isinstance(value, bool):
            return "是" if value else "否"
        return str(value).replace("|", r"\|").replace("\n", " ")

    lines = ["| " + " | ".join(COLUMNS) + " |", "| " + " | ".join("---" for _ in COLUMNS) + " |"]
    lines.extend("| " + " | ".join(cell(row[key]) for key in COLUMNS) + " |" for row in rows)
    return "\n".join(lines)


def _is_completed_project(project: Path) -> bool:
    pipe = _pipeline(project)
    return (pipe / "10_qa_report.json").is_file() and (pipe / "06_packaging.json").is_file()


def _workspace_projects(root: Path, *, skipped: Optional[list[Path]] = None) -> list[Path]:
    pools = sorted(root.glob("accounts/*/projects/*"))
    if (root / "pipeline").is_dir() or (root / "03_audio_events.json").is_file():
        pools.append(root)
    pools.extend(sorted(p for p in root.glob("*") if (p / "pipeline").is_dir()))
    candidates = list(dict.fromkeys(p for p in pools if p.is_dir()))
    ready: list[Path] = []
    for cand in candidates:
        if _is_completed_project(cand):
            ready.append(cand)
        elif skipped is not None:
            skipped.append(cand)
    return ready


def _smoke_project(directory: Path, theme: str, label: str) -> None:
    pipeline = directory / "pipeline"
    texts = (label, "这里先停一停", "看真实需求", "接着解释", "比较两种做法", "中间留一口气", "利润分开算", "说到这里")
    sentences = [{"id": f"s{i}", "text": text, "start_sec": i * 4, "end_sec": (i + 1) * 4}
                 for i, text in enumerate(texts)]
    acts = [
        {"act_id": f"a{i}", "sentence_ids": [s["id"]],
         "primitive": "clean_breath" if i % 2 else "hero_intro_pop",
         "visual_copy": {"headline": "" if i % 2 else s["text"]}, "sfx_budget": 0 if i % 2 else 2}
        for i, s in enumerate(sentences)
    ]
    items = [
        {"act_id": acts[i]["act_id"], "variant": "hero_lime", "text_or_asset": s["text"],
         "z_layer": "foreground", "theme_profile": theme, "render_backend": "web_spring"}
        for i, s in enumerate(sentences) if i % 2 == 0
    ]
    cue = {"type": "delay_entry", "start_sec": 0, "end_sec": 2.0, "depth_db": -36.0, "fade_ms": 100}
    docs = {
        "03_audio_events.json": {"sentences": sentences, "locked_duration_sec": 32},
        "03b_director_plan.json": {"acts": acts, "theme_profile": theme, "music_cues": [cue]},
        "01b_composition_profile.json": {"allow_behind_person": theme == "store_vibrant"},
        "06_packaging.json": {"kinetic_stage": {"items": items, "theme_profile": theme},
                              "sfx_cues": [{"time_sec": t, "sfx_role": "pop"} for t in (0, 1.5, 8, 9.5, 16, 24)]},
        "08_mix_metrics.json": {"music_cue_metrics": {"applied_count": 1, "applied_cues": [cue]}},
        "10_qa_report.json": {"fail_count": 0},
    }
    for filename, data in docs.items():
        write_json(pipeline / filename, data)


def _smoke_rows() -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="talking-head-bench-") as directory:
        root = Path(directory)
        samples = (
            ("商业复盘", "business_editorial", "现金流要算清"),
            ("粤语探店", "store_vibrant", "招牌叉烧"),
            ("方法清单", "business_editorial", "先问生意前提"),
        )
        for name, theme, label in samples:
            _smoke_project(root / name, theme, label)
        return [score_project(root / name) for name, _, _ in samples]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--projects", nargs="+", type=Path)
    target.add_argument("--workspace-root", type=Path)
    target.add_argument("--smoke", action="store_true")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    if args.smoke:
        rows = _smoke_rows()
    else:
        skipped: list[Path] = []
        projects = args.projects or _workspace_projects(args.workspace_root.expanduser(), skipped=skipped)
        if skipped:
            print(
                f"[bench] 已跳过 {len(skipped)} 个未完工目录（缺少 10_qa_report.json 或 06_packaging.json）",
                file=sys.stderr,
            )
        if not projects:
            parser.error("没有找到可评测的项目目录")
        rows = [score_project(project.expanduser()) for project in projects]
    if args.format == "json":
        print(json.dumps({"mode": "smoke" if args.smoke else "projects", "projects": rows},
                         ensure_ascii=False, indent=2))
    else:
        print(format_markdown(rows))
    return 0 if all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
