"""Evaluate predeclared video-level experiments and activate one measured parameter."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any

try:
    import numpy as _np
except ImportError:  # pragma: no cover - optional pure-python fallback
    _np = None

try:
    from scipy import stats as _scipy_stats
except ImportError:  # pragma: no cover - optional pure-python fallback
    _scipy_stats = None

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import read_json, resolve_workspace_paths, write_json


PARAMETER_LIMITS = {
    "pause_sec": (0.14, 0.32),
    "persona_pause_sec": (0.18, 0.32),
    "twist_pause_sec": (0.20, 0.36),
    "narrative_pause_sec": (0.16, 0.30),
    "target_median_shot_sec": (1.12, 2.82),
    "target_aroll_ratio": (0.0, 0.75),
    "micro_hook_max_sec": (3.0, 20.0),
}

# 高杠杆创意实验因子池（与既有 7 个微标量参数并存，支持预登记与分层贝叶斯评估）
CREATIVE_FACTORS: dict[str, tuple[str, ...]] = {
    "hook_angle": (
        "result_reverse",
        "contrarian_closeup",
        "number_proof",
        "story_mid",
    ),
    "opening_visual": (
        "closeup_face",
        "action_peak_broll",
        "data_card",
        "split_contrast",
    ),
    "proof_type": (
        "receipt_photo",
        "live_demo",
        "chat_quote",
        "before_after",
    ),
    "pacing_arc": (
        "fast_hook_steady_body",
        "tight_punchy",
        "documentary_breath",
    ),
}

CREATIVE_FACTOR_LABELS: dict[str, str] = {
    "hook_angle": "开头切入角度",
    "opening_visual": "第一眼画面形态",
    "proof_type": "核心实拍证据",
    "pacing_arc": "整片节奏弧线",
}

CREATIVE_OPTION_LABELS: dict[str, dict[str, str]] = {
    "hook_angle": {
        "result_reverse": "先亮结果再倒推过程",
        "contrarian_closeup": "反常识一句话直切",
        "number_proof": "直接报真实关键数字",
        "story_mid": "从冲突现场中间切入",
    },
    "opening_visual": {
        "closeup_face": "人物近景直面说话",
        "action_peak_broll": "最抓眼动作特写先上",
        "data_card": "直观对比数字卡片",
        "split_contrast": "前后或左右同屏对比",
    },
    "proof_type": {
        "receipt_photo": "票据单据实拍佐证",
        "live_demo": "现场实操过程演示",
        "chat_quote": "顾客原话聊天截屏",
        "before_after": "前后效果实拍对照",
    },
    "pacing_arc": {
        "fast_hook_steady_body": "前三秒快切、中段稳讲",
        "tight_punchy": "全片紧凑高密度推进",
        "documentary_breath": "留出呼吸感纪实讲述",
    },
}

METRICS = {
    "store": {"inquiry_rate", "store_visit_rate"},
    "creator": {"retention_3s", "completion_rate", "follow_rate"},
}

_Z_90 = 1.6448536269514722
_DEFAULT_MAX_EFF_TRIALS_PER_VIDEO = 10.0


def list_experiment_factors() -> dict[str, Any]:
    """返回全部可注册实验因子（7 个微标量参数 + 4 个高杠杆创意因子 + 风格切换）。"""
    return {
        "micro_scalar_parameters": {
            k: {"min": v[0], "max": v[1]} for k, v in PARAMETER_LIMITS.items()
        },
        "creative_factors": {
            k: {
                "label_cn": CREATIVE_FACTOR_LABELS.get(k, k),
                "options": list(opts),
                "option_labels_cn": dict(CREATIVE_OPTION_LABELS.get(k) or {}),
            }
            for k, opts in CREATIVE_FACTORS.items()
        },
        "style_factor": "preferred_style_id",
    }


def _identifier(value: Any) -> str:
    identifier = str(value or "")
    if not re.fullmatch(r"[\w-]{1,64}", identifier):
        raise ValueError("实验编号须为 1 至 64 个字母、数字、下划线或短横线")
    return identifier


def _fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _timestamp(value: str) -> datetime:
    written = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if written.tzinfo is None:
        raise ValueError("实验时间必须包含时区")
    return written.astimezone(timezone.utc)


def validate_plan(plan: dict[str, Any]) -> None:
    _identifier(plan["id"])
    if plan.get("design") not in ("matched", "randomized"):
        raise ValueError("设计须为 matched 或 randomized")
    if plan.get("primary_metric") not in METRICS.get(plan.get("track"), set()):
        raise ValueError("主指标与账号轨道不匹配")
    if not all(isinstance(plan.get(key), str) and plan[key].strip() for key in ("platform", "traffic_source", "variable")):
        raise ValueError("须预先记录平台、流量来源和唯一变量")
    if not 0 < float(plan["observation_hours"]) <= 24 * 90:
        raise ValueError("观察时长须在 90 天内")
    lower, upper = plan["duration_band_sec"]
    if not 0 < float(lower) <= float(upper) < math.inf:
        raise ValueError("片长范围无效")
    if not isinstance(plan.get("min_units_per_arm"), int) or plan["min_units_per_arm"] < 5:
        raise ValueError("每组须预先指定至少 5 个独立视频")
    if not 0 < float(plan["min_effect"]) < 1:
        raise ValueError("最小有意义提升须以 0 到 1 的比例表示")
    if "control_value" not in plan or "variant_value" not in plan or plan["control_value"] == plan["variant_value"]:
        raise ValueError("须指定两个不同的对照值")
    variable = str(plan["variable"]).strip()
    if variable in CREATIVE_FACTORS:
        allowed_opts = CREATIVE_FACTORS[variable]
        if not all(isinstance(plan[key], str) and plan[key] in allowed_opts for key in ("control_value", "variant_value")):
            raise ValueError(f"创意因子 {variable} 取值须属于 {', '.join(allowed_opts)}")
    parameter = plan.get("parameter")
    if parameter and parameter != plan["variable"]:
        raise ValueError("可启用的参数必须与唯一实验变量一致")
    if parameter == "preferred_style_id":
        if not all(re.fullmatch(r"style_(0[1-9]|1\d|2[0-4])", str(plan[key])) for key in ("control_value", "variant_value")):
            raise ValueError("风格编号无效")
    elif parameter in CREATIVE_FACTORS:
        allowed_opts = CREATIVE_FACTORS[parameter]
        if not all(isinstance(plan[key], str) and plan[key] in allowed_opts for key in ("control_value", "variant_value")):
            raise ValueError(f"创意因子 {parameter} 取值须属于 {', '.join(allowed_opts)}")
    elif parameter:
        if parameter not in PARAMETER_LIMITS:
            raise ValueError("该变量当前不能自动写入制作配置")
        low, high = PARAMETER_LIMITS[parameter]
        if not all(low <= float(plan[key]) <= high for key in ("control_value", "variant_value")):
            raise ValueError("参数超出制作范围")


def register_plan(log_dir: Path, plan: dict[str, Any]) -> Path:
    validate_plan(plan)
    path = log_dir / "experiment_plans" / f"{plan['id']}.json"
    if path.is_file():
        if read_json(path)["plan"] != plan:
            raise ValueError("实验编号已登记。修改规则时使用新实验编号")
        return path
    write_json(path, {"plan": plan, "registered_at": datetime.now(timezone.utc).isoformat()})
    return path


def snapshot_key(record: dict[str, Any]) -> tuple[Any, ...] | None:
    if record.get("platform") and record.get("video_id") and record.get("observation_hours") is not None:
        return (str(record["platform"]).strip().casefold(), str(record["video_id"]), float(record["observation_hours"]))
    if record.get("video_id"):
        return ("legacy", record.get("track", "store"), str(record["video_id"]), record.get("observation_hours"))
    return None


def validate_snapshot(record: dict[str, Any]) -> None:
    metrics = record.get("metrics")
    if metrics is None:
        return
    required = ("platform", "video_id", "observation_hours", "duration_sec", "traffic_source", "published_at", "captured_at")
    if any(record.get(key) in (None, "") for key in required):
        raise ValueError("带原始分子分母的快照须提供来源、时间与片长")
    expected = float(record["observation_hours"])
    captured_hours = (_timestamp(record["captured_at"]) - _timestamp(record["published_at"])).total_seconds() / 3600
    if not 0 < expected <= 24 * 90 or not math.isfinite(float(record["duration_sec"])) or float(record["duration_sec"]) <= 0:
        raise ValueError("观察时长或视频时长无效")
    if abs(captured_hours - expected) > min(1.0, expected * 0.05):
        raise ValueError("实际取数时间与声明的观察窗口不一致")
    if not isinstance(metrics, dict) or not metrics:
        raise ValueError("metrics 不能为空")
    for name, metric in metrics.items():
        numerator, denominator = metric["numerator"], metric["denominator"]
        if type(numerator) is not int or type(denominator) is not int or not 0 <= numerator <= denominator or denominator == 0:
            raise ValueError(f"指标 {name} 须提供整数分子及正分母")
    if record.get("experiment"):
        _identifier(record["experiment"]["id"])


def _bootstrap(control: list[float], variant: list[float], paired: bool) -> tuple[float, float]:
    rng = random.Random(302117)
    estimates = []
    if paired:
        differences = [b - a for a, b in zip(control, variant)]
        estimates = [mean(rng.choices(differences, k=len(differences))) for _ in range(2000)]
    else:
        for _ in range(2000):
            estimates.append(mean(rng.choices(variant, k=len(variant))) - mean(rng.choices(control, k=len(control))))
    estimates.sort()
    return estimates[50], estimates[1949]


def evaluate_plan(
    plan: dict[str, Any], records: list[dict[str, Any]], registered_at: str | None,
) -> dict[str, Any]:
    validate_plan(plan)
    timestamp = _timestamp(registered_at) if registered_at else None
    lo, hi = map(float, plan["duration_band_sec"])
    groups: dict[str, list[dict[str, Any]]] = {"control": [], "variant": []}
    seen_videos: set[str] = set()
    excluded = 0
    for row in records:
        trial = row.get("experiment") or {}
        if trial.get("id") != plan["id"]:
            continue
        arm = trial.get("arm")
        compatible = (
            arm in groups and row.get("track", "store") == plan["track"]
            and str(row.get("platform")).casefold() == plan["platform"].casefold()
            and row.get("traffic_source") == plan["traffic_source"]
            and row.get("observation_hours") is not None
            and float(row["observation_hours"]) == float(plan["observation_hours"])
            and row.get("duration_sec") is not None and lo <= float(row["duration_sec"]) <= hi
            and trial.get("variable") == plan["variable"]
            and trial.get("value") == plan[f"{arm}_value"]
            and plan["primary_metric"] in (row.get("metrics") or {})
            and str(row.get("video_id")) not in seen_videos
            and (not timestamp or (row.get("published_at") and _timestamp(row["published_at"]) >= timestamp))
        )
        if not compatible:
            excluded += 1
            continue
        try:
            validate_snapshot(row)
        except ValueError:
            excluded += 1
            continue
        seen_videos.add(str(row["video_id"]))
        groups[arm].append(row)

    matched = plan["design"] == "matched"
    if matched:
        pairs: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for arm, rows in groups.items():
            for row in rows:
                key = row["experiment"].get("pair_id")
                if key:
                    pairs.setdefault(str(key), {"control": [], "variant": []})[arm].append(row)
        compare_pairs = [pair for _, pair in sorted(pairs.items())
                         if len(pair["control"]) == len(pair["variant"]) == 1]
        excluded += sum(map(len, groups.values())) - len(compare_pairs) * 2
        groups = {arm: [pair[arm][0] for pair in compare_pairs] for arm in groups}

    rates = {}
    for arm, rows in groups.items():
        metrics = [row["metrics"][plan["primary_metric"]] for row in sorted(rows, key=lambda row: str(row["video_id"]))] if not matched else [
            row["metrics"][plan["primary_metric"]] for row in rows
        ]
        rates[arm] = [m["numerator"] / m["denominator"] for m in metrics]
    counts = {arm: len(values) for arm, values in rates.items()}
    evidence = {
        "plan": plan, "registered_at": registered_at, "units": counts, "excluded_snapshots": excluded,
        "included": {arm: sorted((str(row["video_id"]), row["metrics"][plan["primary_metric"]]) for row in rows)
                     for arm, rows in groups.items()},
        "method": "paired video bootstrap" if matched else "video-level bootstrap",
        "basis": "descriptive matched comparison" if matched else "operator-declared random assignment",
        "status": "INSUFFICIENT",
    }
    if min(counts.values()) >= plan["min_units_per_arm"]:
        effect = mean(rates["variant"]) - mean(rates["control"])
        interval = _bootstrap(rates["control"], rates["variant"], matched)
        evidence.update(effect=effect, interval_95=list(interval),
                        status="CANDIDATE" if interval[0] >= float(plan["min_effect"]) else "INCONCLUSIVE")
    evidence["candidate_id"] = _fingerprint(evidence)[:20]
    evidence["activation_allowed"] = bool(timestamp and plan.get("parameter") and evidence["status"] == "CANDIDATE")
    return evidence


def refresh_candidates(log_dir: Path, records: list[dict[str, Any]], track: str) -> list[dict[str, Any]]:
    out = []
    for path in sorted((log_dir / "experiment_plans").glob("*.json")):
        registered = read_json(path)
        if registered["plan"]["track"] == track:
            candidate = evaluate_plan(registered["plan"], records, registered["registered_at"])
            write_json(log_dir / "candidates" / f"{candidate['candidate_id']}.json", candidate)
            out.append(candidate)
    return out


def activate_candidate(log_dir: Path, records: list[dict[str, Any]], candidate_id: str) -> Path:
    candidate = read_json(log_dir / "candidates" / f"{_identifier(candidate_id)}.json")
    plan = candidate["plan"]
    registered = read_json(log_dir / "experiment_plans" / f"{_identifier(plan['id'])}.json")
    current = evaluate_plan(registered["plan"], records, registered["registered_at"])
    if current["candidate_id"] != candidate_id or not current["activation_allowed"]:
        raise ValueError("候选版本已失效或证据不足，请重新生成复盘")
    profile_path = log_dir / f"account_profile_{plan['track']}.json"
    profile = read_json(profile_path) if profile_path.is_file() else {"track": plan["track"]}
    if profile.get("active_candidate") == candidate_id:
        return profile_path
    if profile.get("active_candidate") and str(profile.get("platform") or "").casefold() != str(plan["platform"]).casefold():
        raise ValueError("当前配置属于其他平台，需要独立账号配置")
    if profile_path.is_file():
        write_json(log_dir / "profile_history" / f"{plan['track']}_{_fingerprint(profile)[:20]}.json", profile)
    profile.update({
        plan["parameter"]: plan["variant_value"],
        "sample_sufficient": True, "active_candidate": candidate_id, "platform": plan["platform"],
        "activated_at": datetime.now(timezone.utc).isoformat(),
    })
    write_json(profile_path, profile)
    return profile_path


# ---------------------------------------------------------------------------
# 小样本分层共轭贝叶斯收缩估计与 Thompson Sampling（零 PyMC / DuckDB / PyTorch）
# ---------------------------------------------------------------------------

def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _quantile_sorted(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _normalize_rate_arm_observations(
    arm_observations: dict[str, Any] | list[dict[str, Any]],
    max_eff_trials_per_video: float = _DEFAULT_MAX_EFF_TRIALS_PER_VIDEO,
) -> list[dict[str, Any]]:
    """将多形态输入归一化为统一的臂观测表，同时保留原始计数与防视频过离散的有效样本量。"""
    if isinstance(arm_observations, list):
        mapping: dict[str, Any] = {}
        for idx, item in enumerate(arm_observations):
            if not isinstance(item, dict):
                raise ValueError("列表形态的 arm_observations 每项须为字典")
            name = str(item.get("arm") or item.get("name") or item.get("arm_id") or f"arm_{idx + 1}").strip()
            if not name:
                raise ValueError("臂名称不能为空")
            mapping[name] = item
    elif isinstance(arm_observations, dict):
        mapping = arm_observations
    else:
        raise ValueError("arm_observations 须为字典或字典列表")

    if not mapping:
        raise ValueError("arm_observations 不能为空")

    parsed: list[dict[str, Any]] = []
    cap = max(1.0, float(max_eff_trials_per_video))

    for raw_name, obs in mapping.items():
        arm_name = str(raw_name).strip()
        if not arm_name:
            raise ValueError("臂名称不能为空")

        # 形态 A：单个聚合字典 {"successes": s, "trials": n[, "videos": v]} 或 numerator/denominator
        if isinstance(obs, dict):
            s_val = _finite_float(obs.get("successes") if "successes" in obs else obs.get("numerator"))
            n_val = _finite_float(obs.get("trials") if "trials" in obs else obs.get("denominator"))
            if s_val is None or n_val is None:
                raise ValueError(f"臂 {arm_name} 缺少 successes/trials 或 numerator/denominator")
            if n_val < 0 or s_val < 0 or s_val > n_val + 1e-9:
                raise ValueError(f"臂 {arm_name} 的成功次数与总次数无效: {s_val}/{n_val}")
            s_val = min(s_val, n_val)
            v_raw = obs.get("videos") if "videos" in obs else obs.get("n_videos", obs.get("video_count"))
            if v_raw is not None:
                v_cnt = max(0, int(v_raw))
                granularity = "video_cluster"
                obs_units = v_cnt
                if n_val > 0 and v_cnt > 0 and n_val > v_cnt * cap:
                    eff_n = float(v_cnt) * cap
                    eff_s = eff_n * (s_val / n_val)
                else:
                    eff_n = float(n_val)
                    eff_s = float(s_val)
            else:
                granularity = "trial_aggregate"
                obs_units = int(round(n_val))
                eff_n = float(n_val)
                eff_s = float(s_val)
            raw_rate = (s_val / n_val) if n_val > 0 else None
            parsed.append({
                "arm": arm_name,
                "granularity": granularity,
                "observation_units": obs_units,
                "raw_successes": float(s_val),
                "raw_trials": float(n_val),
                "eff_successes": float(eff_s),
                "eff_trials": float(eff_n),
                "raw_rate": raw_rate,
            })
            continue

        # 形态 B：二元组 (successes, trials)
        if isinstance(obs, tuple) and len(obs) == 2 and all(not isinstance(x, (dict, list, tuple)) for x in obs):
            s_val = _finite_float(obs[0])
            n_val = _finite_float(obs[1])
            if s_val is None or n_val is None or n_val < 0 or s_val < 0 or s_val > n_val + 1e-9:
                raise ValueError(f"臂 {arm_name} 的二元组观测无效: {obs!r}")
            s_val = min(s_val, n_val)
            parsed.append({
                "arm": arm_name,
                "granularity": "trial_aggregate",
                "observation_units": int(round(n_val)),
                "raw_successes": float(s_val),
                "raw_trials": float(n_val),
                "eff_successes": float(s_val),
                "eff_trials": float(n_val),
                "raw_rate": (s_val / n_val) if n_val > 0 else None,
            })
            continue

        # 形态 C：按视频/逐次试验列表
        if isinstance(obs, (list, tuple)):
            raw_s = 0.0
            raw_n = 0.0
            eff_s = 0.0
            eff_n = 0.0
            units = 0
            all_bernoulli = bool(obs) and all(
                isinstance(x, (bool, int)) and int(x) in (0, 1) for x in obs
            )
            for item in obs:
                if isinstance(item, dict):
                    sv = _finite_float(item.get("successes") if "successes" in item else item.get("numerator"))
                    nv = _finite_float(item.get("trials") if "trials" in item else item.get("denominator"))
                    if sv is None or nv is None:
                        rv = _finite_float(item.get("rate") if "rate" in item else item.get("value"))
                        if rv is None:
                            continue
                        if 1.0 < rv <= 100.0:
                            rv = rv / 100.0
                        if not 0.0 <= rv <= 1.0:
                            raise ValueError(f"臂 {arm_name} 包含越界比率值: {rv}")
                        units += 1
                        raw_s += rv
                        raw_n += 1.0
                        eff_n += cap
                        eff_s += cap * rv
                        continue
                    if nv <= 0 or sv < 0 or sv > nv + 1e-9:
                        raise ValueError(f"臂 {arm_name} 存在无效分子分母: {sv}/{nv}")
                    sv = min(sv, nv)
                    units += 1
                    raw_s += sv
                    raw_n += nv
                    if nv <= 1.0:
                        eff_n += nv
                        eff_s += sv
                    else:
                        w = min(nv, cap)
                        eff_n += w
                        eff_s += w * (sv / nv)
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    sv = _finite_float(item[0])
                    nv = _finite_float(item[1])
                    if sv is None or nv is None or nv <= 0 or sv < 0 or sv > nv + 1e-9:
                        raise ValueError(f"臂 {arm_name} 存在无效分子分母项: {item!r}")
                    sv = min(sv, nv)
                    units += 1
                    raw_s += sv
                    raw_n += nv
                    w = nv if nv <= 1.0 else min(nv, cap)
                    eff_n += w
                    eff_s += w * (sv / nv)
                elif all_bernoulli:
                    b = 1.0 if int(item) == 1 else 0.0
                    units += 1
                    raw_s += b
                    raw_n += 1.0
                    eff_s += b
                    eff_n += 1.0
                else:
                    rv = _finite_float(item)
                    if rv is None:
                        continue
                    if 1.0 < rv <= 100.0:
                        rv = rv / 100.0
                    if not 0.0 <= rv <= 1.0:
                        raise ValueError(f"臂 {arm_name} 包含越界比率值: {rv}")
                    units += 1
                    raw_s += rv
                    raw_n += 1.0
                    eff_n += cap
                    eff_s += cap * rv

            parsed.append({
                "arm": arm_name,
                "granularity": "bernoulli_list" if all_bernoulli else "video_list",
                "observation_units": units,
                "raw_successes": float(raw_s),
                "raw_trials": float(raw_n),
                "eff_successes": float(eff_s),
                "eff_trials": float(eff_n),
                "raw_rate": (eff_s / eff_n) if eff_n > 0 else None,
            })
            continue

        raise ValueError(f"臂 {arm_name} 的观测数据格式不支持: {type(obs).__name__}")

    return parsed


def _decide_bayesian_action(
    arm_names: list[str],
    arm_results: dict[str, dict[str, Any]],
    *,
    min_observations_to_adopt: int,
    adopt_prob_threshold: float,
    explore_prob_threshold: float,
) -> tuple[str, str, str]:
    """分级决策：严格防小样本虚报（<=2 条绝不 adopt_winner）。"""
    leader_arm = max(
        arm_names,
        key=lambda n: (arm_results[n]["prob_best"], arm_results[n]["posterior_mean"]),
    )
    leader_prob = float(arm_results[leader_arm]["prob_best"])
    leader_units = int(arm_results[leader_arm]["observation_units"])
    min_arm_units = min(int(arm_results[n]["observation_units"]) for n in arm_names)

    if len(arm_names) < 2:
        return (
            leader_arm,
            "keep_exploring",
            "目前只有 1 个备选做法，至少需要 2 个做法对照才能判断谁更稳。",
        )

    sample_gate_met = (
        min_arm_units >= int(min_observations_to_adopt)
        and leader_units >= int(min_observations_to_adopt)
    )
    if leader_prob >= float(adopt_prob_threshold) and sample_gate_met:
        return (
            leader_arm,
            "adopt_winner",
            f"「{leader_arm}」在足够多条实测视频中稳稳领先（胜出把握 {leader_prob:.1%}），建议直接固化为下一阶段默认做法。",
        )
    if leader_prob >= float(explore_prob_threshold) and min_arm_units >= 3:
        if not sample_gate_met and leader_prob >= float(adopt_prob_threshold):
            reason = (
                f"「{leader_arm}」目前看起来明显占优（胜出把握 {leader_prob:.1%}），"
                f"但各做法最少只有 {min_arm_units} 条样本，未达定案门槛（{min_observations_to_adopt} 条），"
                "建议多安排它发片验证，暂不锁死结论。"
            )
        else:
            reason = (
                f"「{leader_arm}」暂时略占上风（胜出把握 {leader_prob:.1%}），"
                "建议下一周多给它一点发片名额，同时继续保留对照验证。"
            )
        return leader_arm, "prefer_explore_winner", reason

    if min_arm_units <= 2:
        reason = (
            f"目前最少的一组只有 {min_arm_units} 条样本，偶然波动还很大，"
            "不能因为一两条表现好就下定论，请继续按轮换节奏积累样本。"
        )
    else:
        reason = (
            f"各做法目前差距还不够稳定（领先者「{leader_arm}」胜出把握 {leader_prob:.1%}），"
            "建议继续探索并积累更多实测视频。"
        )
    return leader_arm, "keep_exploring", reason


def evaluate_bayesian_rate_arms(
    arm_observations: dict[str, Any] | list[dict[str, Any]],
    prior_strength: float = 6.0,
    seed: int = 42,
    *,
    n_draws: int = 20000,
    min_observations_to_adopt: int = 5,
    adopt_prob_threshold: float = 0.90,
    explore_prob_threshold: float = 0.70,
    max_eff_trials_per_video: float = _DEFAULT_MAX_EFF_TRIALS_PER_VIDEO,
) -> dict[str, Any]:
    """
    Beta-Binomial 经验贝叶斯分层共轭收缩与 Thompson Sampling 评估（面向留存率/完播率/咨询率等比例指标）。

    - 使用全局各臂池化均值构造共享先验 Beta(alpha0, beta0)，小样本自动向全局均值收缩；
    - 输出每臂后验均值、90% 可信区间 [cri_low, cri_high]、Thompson Sampling 胜出概率 prob_best、
      期望遗憾 expected_regret 与分级决策建议（adopt_winner / prefer_explore_winner / keep_exploring）。
    """
    kappa = _finite_float(prior_strength)
    if kappa is None or kappa <= 0.0:
        raise ValueError("prior_strength 必须为正数")
    draws_n = max(1000, int(n_draws))

    parsed = _normalize_rate_arm_observations(
        arm_observations,
        max_eff_trials_per_video=max_eff_trials_per_video,
    )
    arm_names = [row["arm"] for row in parsed]
    total_eff_n = sum(row["eff_trials"] for row in parsed)
    total_eff_s = sum(row["eff_successes"] for row in parsed)
    pooled_rate = (total_eff_s / total_eff_n) if total_eff_n > 0.0 else 0.5
    prior_mean = min(0.995, max(0.005, pooled_rate))
    alpha0 = kappa * prior_mean
    beta0 = kappa * (1.0 - prior_mean)

    post_params: list[tuple[float, float]] = []
    for row in parsed:
        a_k = max(1e-6, alpha0 + row["eff_successes"])
        b_k = max(1e-6, beta0 + max(0.0, row["eff_trials"] - row["eff_successes"]))
        post_params.append((a_k, b_k))

    k_arms = len(arm_names)
    prob_best_list = [1.0] * k_arms
    regret_list = [0.0] * k_arms
    fallback_cri: list[tuple[float, float]] = [(0.0, 1.0)] * k_arms

    if k_arms >= 2 or _scipy_stats is None:
        if _np is not None:
            rng = _np.random.default_rng(int(seed))
            samples = _np.empty((k_arms, draws_n), dtype=_np.float64)
            for idx, (a_k, b_k) in enumerate(post_params):
                samples[idx] = rng.beta(a_k, b_k, size=draws_n)
            if k_arms >= 2:
                max_vals = samples.max(axis=0)
                winners = samples.argmax(axis=0)
                for idx in range(k_arms):
                    prob_best_list[idx] = float(_np.mean(winners == idx))
                    regret_list[idx] = float(_np.mean(max_vals - samples[idx]))
            if _scipy_stats is None:
                for idx in range(k_arms):
                    q_lo, q_hi = _np.quantile(samples[idx], [0.05, 0.95])
                    fallback_cri[idx] = (float(q_lo), float(q_hi))
        else:
            py_draws = min(draws_n, 6000)
            py_rng = random.Random(int(seed))
            per_arm_draws: list[list[float]] = [[] for _ in range(k_arms)]
            win_counts = [0] * k_arms
            regret_sums = [0.0] * k_arms
            for _ in range(py_draws):
                vec = [py_rng.betavariate(a_k, b_k) for a_k, b_k in post_params]
                best_val = max(vec)
                best_idx = vec.index(best_val)
                win_counts[best_idx] += 1
                for idx, val in enumerate(vec):
                    per_arm_draws[idx].append(val)
                    regret_sums[idx] += best_val - val
            if k_arms >= 2:
                prob_best_list = [c / py_draws for c in win_counts]
                regret_list = [s / py_draws for s in regret_sums]
            if _scipy_stats is None:
                for idx in range(k_arms):
                    sv = sorted(per_arm_draws[idx])
                    fallback_cri[idx] = (_quantile_sorted(sv, 0.05), _quantile_sorted(sv, 0.95))

    arms_out: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(parsed):
        a_k, b_k = post_params[idx]
        ab = a_k + b_k
        post_mean = a_k / ab
        post_std = math.sqrt((a_k * b_k) / ((ab * ab) * (ab + 1.0)))
        if _scipy_stats is not None:
            cri_low = float(_scipy_stats.beta.ppf(0.05, a_k, b_k))
            cri_high = float(_scipy_stats.beta.ppf(0.95, a_k, b_k))
        else:
            cri_low, cri_high = fallback_cri[idx]
        shrink_w = kappa / (kappa + row["eff_trials"])
        arms_out[row["arm"]] = {
            "arm": row["arm"],
            "granularity": row["granularity"],
            "observation_units": int(row["observation_units"]),
            "raw_successes": round(row["raw_successes"], 4),
            "raw_trials": round(row["raw_trials"], 4),
            "raw_rate": round(row["raw_rate"], 6) if row["raw_rate"] is not None else None,
            "eff_successes": round(row["eff_successes"], 4),
            "eff_trials": round(row["eff_trials"], 4),
            "alpha_post": round(a_k, 6),
            "beta_post": round(b_k, 6),
            "posterior_mean": round(post_mean, 6),
            "posterior_std": round(post_std, 6),
            "cri_90": [round(cri_low, 6), round(cri_high, 6)],
            "cri_low": round(cri_low, 6),
            "cri_high": round(cri_high, 6),
            "shrinkage_weight": round(shrink_w, 6),
            "prob_best": round(prob_best_list[idx], 6),
            "expected_regret": round(regret_list[idx], 6),
        }

    leader_arm, decision, reason_cn = _decide_bayesian_action(
        arm_names,
        arms_out,
        min_observations_to_adopt=min_observations_to_adopt,
        adopt_prob_threshold=adopt_prob_threshold,
        explore_prob_threshold=explore_prob_threshold,
    )

    return {
        "model": "beta_binomial_hierarchical",
        "backend": "scipy+numpy" if (_scipy_stats is not None and _np is not None) else ("numpy" if _np is not None else "stdlib"),
        "seed": int(seed),
        "n_draws": draws_n,
        "prior": {
            "prior_strength": round(kappa, 4),
            "pooled_mean": round(pooled_rate, 6),
            "prior_mean": round(prior_mean, 6),
            "alpha0": round(alpha0, 6),
            "beta0": round(beta0, 6),
        },
        "thresholds": {
            "min_observations_to_adopt": int(min_observations_to_adopt),
            "adopt_prob_threshold": float(adopt_prob_threshold),
            "explore_prob_threshold": float(explore_prob_threshold),
        },
        "arms": arms_out,
        "leader_arm": leader_arm,
        "leader_prob_best": arms_out[leader_arm]["prob_best"],
        "recommended_expected_regret": arms_out[leader_arm]["expected_regret"],
        "decision": decision,
        "decision_reason_cn": reason_cn,
    }


def _normalize_uplift_arms(arm_uplifts: dict[str, Any] | list[dict[str, Any]]) -> list[tuple[str, list[float]]]:
    if isinstance(arm_uplifts, list):
        mapping: dict[str, Any] = {}
        for idx, item in enumerate(arm_uplifts):
            if not isinstance(item, dict):
                raise ValueError("列表形态的 arm_uplifts 每项须为字典")
            name = str(item.get("arm") or item.get("name") or item.get("arm_id") or f"arm_{idx + 1}").strip()
            vals = item.get("uplifts") if "uplifts" in item else item.get("values", [])
            mapping[name] = vals
    elif isinstance(arm_uplifts, dict):
        mapping = arm_uplifts
    else:
        raise ValueError("arm_uplifts 须为字典或字典列表")

    if not mapping:
        raise ValueError("arm_uplifts 不能为空")

    out: list[tuple[str, list[float]]] = []
    for raw_name, raw_vals in mapping.items():
        arm_name = str(raw_name).strip()
        if not arm_name:
            raise ValueError("臂名称不能为空")
        if isinstance(raw_vals, dict):
            raw_seq = raw_vals.get("uplifts") if "uplifts" in raw_vals else raw_vals.get("values", [])
        elif isinstance(raw_vals, (list, tuple)):
            raw_seq = raw_vals
        else:
            single = _finite_float(raw_vals)
            raw_seq = [single] if single is not None else []
        cleaned: list[float] = []
        for elem in raw_seq:
            if isinstance(elem, dict):
                v = _finite_float(
                    elem.get("relative_uplift_pct")
                    if "relative_uplift_pct" in elem
                    else elem.get("uplift", elem.get("value"))
                )
            else:
                v = _finite_float(elem)
            if v is not None:
                cleaned.append(v)
        out.append((arm_name, cleaned))
    return out


def evaluate_bayesian_uplift_arms(
    arm_uplifts: dict[str, Any] | list[dict[str, Any]],
    prior_strength: float = 3.0,
    seed: int = 42,
    *,
    n_draws: int = 20000,
    min_samples_to_adopt: int = 5,
    adopt_prob_threshold: float = 0.90,
    explore_prob_threshold: float = 0.70,
) -> dict[str, Any]:
    """
    Normal-Normal 经验贝叶斯分层共轭收缩与 Thompson Sampling 评估（面向 Relative Uplift 连续指标）。

    - 使用全局各臂池化均值 mu0 与标度不变的经验贝叶斯观测方差 sigma^2 构造共享先验 N(mu0, sigma^2 / prior_strength)；
    - 小样本自动向全局均值收缩，输出每臂后验均值、90% 可信区间 [cri_low, cri_high]、prob_best、
      expected_regret 与分级决策建议（adopt_winner / prefer_explore_winner / keep_exploring）。
    """
    kappa = _finite_float(prior_strength)
    if kappa is None or kappa <= 0.0:
        raise ValueError("prior_strength 必须为正数")
    draws_n = max(1000, int(n_draws))

    parsed = _normalize_uplift_arms(arm_uplifts)
    arm_names = [name for name, _ in parsed]
    all_vals = [v for _, vals in parsed for v in vals]

    if not all_vals:
        prior_mean = 0.0
        obs_variance = 1.0
    else:
        prior_mean = sum(all_vals) / len(all_vals)
        if len(all_vals) >= 2:
            s_total_sq = sum((v - prior_mean) ** 2 for v in all_vals) / (len(all_vals) - 1)
        else:
            s_total_sq = 0.0
        if s_total_sq > 0.0:
            data_spread_sq = s_total_sq
        elif abs(prior_mean) > 1e-6:
            data_spread_sq = (abs(prior_mean) * 0.25) ** 2
        else:
            data_spread_sq = 1.0

        within_ss = 0.0
        within_df = 0
        for _, vals in parsed:
            if len(vals) >= 2:
                m_k = sum(vals) / len(vals)
                within_ss += sum((v - m_k) ** 2 for v in vals)
                within_df += len(vals) - 1
        if within_df >= 1:
            nu0 = 2.0
            s_within_sq = within_ss / within_df
            obs_variance = (within_df * s_within_sq + nu0 * (0.25 * data_spread_sq)) / (within_df + nu0)
        else:
            obs_variance = data_spread_sq
        obs_variance = max(obs_variance, 1e-12)

    prior_variance = obs_variance / kappa
    post_params: list[tuple[float, float]] = []
    for _, vals in parsed:
        n_k = len(vals)
        if n_k > 0:
            s_mean = sum(vals) / n_k
            post_mean = (kappa * prior_mean + n_k * s_mean) / (kappa + n_k)
        else:
            post_mean = prior_mean
        post_std = math.sqrt(obs_variance / (kappa + n_k))
        post_params.append((post_mean, post_std))

    k_arms = len(arm_names)
    prob_best_list = [1.0] * k_arms
    regret_list = [0.0] * k_arms

    if k_arms >= 2:
        if _np is not None:
            rng = _np.random.default_rng(int(seed))
            samples = _np.empty((k_arms, draws_n), dtype=_np.float64)
            for idx, (mu_k, sd_k) in enumerate(post_params):
                samples[idx] = rng.normal(mu_k, sd_k, size=draws_n)
            max_vals = samples.max(axis=0)
            winners = samples.argmax(axis=0)
            for idx in range(k_arms):
                prob_best_list[idx] = float(_np.mean(winners == idx))
                regret_list[idx] = float(_np.mean(max_vals - samples[idx]))
        else:
            py_draws = min(draws_n, 6000)
            py_rng = random.Random(int(seed))
            win_counts = [0] * k_arms
            regret_sums = [0.0] * k_arms
            for _ in range(py_draws):
                vec = [py_rng.gauss(mu_k, sd_k) for mu_k, sd_k in post_params]
                best_val = max(vec)
                best_idx = vec.index(best_val)
                win_counts[best_idx] += 1
                for idx, val in enumerate(vec):
                    regret_sums[idx] += best_val - val
            prob_best_list = [c / py_draws for c in win_counts]
            regret_list = [s / py_draws for s in regret_sums]

    z_90 = float(_scipy_stats.norm.ppf(0.95)) if _scipy_stats is not None else _Z_90
    arms_out: dict[str, dict[str, Any]] = {}
    for idx, (arm_name, vals) in enumerate(parsed):
        n_k = len(vals)
        sample_mean = (sum(vals) / n_k) if n_k > 0 else None
        mu_k, sd_k = post_params[idx]
        cri_low = mu_k - z_90 * sd_k
        cri_high = mu_k + z_90 * sd_k
        shrink_w = kappa / (kappa + n_k)
        arms_out[arm_name] = {
            "arm": arm_name,
            "observation_units": n_k,
            "sample_count": n_k,
            "sample_mean": round(sample_mean, 6) if sample_mean is not None else None,
            "posterior_mean": round(mu_k, 6),
            "posterior_std": round(sd_k, 6),
            "cri_90": [round(cri_low, 6), round(cri_high, 6)],
            "cri_low": round(cri_low, 6),
            "cri_high": round(cri_high, 6),
            "shrinkage_weight": round(shrink_w, 6),
            "prob_best": round(prob_best_list[idx], 6),
            "expected_regret": round(regret_list[idx], 6),
        }

    leader_arm, decision, reason_cn = _decide_bayesian_action(
        arm_names,
        arms_out,
        min_observations_to_adopt=min_samples_to_adopt,
        adopt_prob_threshold=adopt_prob_threshold,
        explore_prob_threshold=explore_prob_threshold,
    )

    return {
        "model": "normal_normal_hierarchical",
        "backend": "scipy+numpy" if (_scipy_stats is not None and _np is not None) else ("numpy" if _np is not None else "stdlib"),
        "seed": int(seed),
        "n_draws": draws_n,
        "prior": {
            "prior_strength": round(kappa, 4),
            "prior_mean": round(prior_mean, 6),
            "obs_std": round(math.sqrt(obs_variance), 6),
            "prior_std": round(math.sqrt(prior_variance), 6),
        },
        "thresholds": {
            "min_samples_to_adopt": int(min_samples_to_adopt),
            "adopt_prob_threshold": float(adopt_prob_threshold),
            "explore_prob_threshold": float(explore_prob_threshold),
        },
        "arms": arms_out,
        "leader_arm": leader_arm,
        "leader_prob_best": arms_out[leader_arm]["prob_best"],
        "recommended_expected_regret": arms_out[leader_arm]["expected_regret"],
        "decision": decision,
        "decision_reason_cn": reason_cn,
    }


def _infer_bayesian_mode(raw_arms: dict[str, Any] | list[dict[str, Any]]) -> str:
    """自动区分比例型观测（rate）与连续相对提升观测（uplift）。"""
    items = raw_arms if isinstance(raw_arms, list) else list(raw_arms.values())
    for obs in items:
        if isinstance(obs, dict):
            if any(k in obs for k in ("successes", "trials", "numerator", "denominator")):
                return "rate"
            if any(k in obs for k in ("uplifts", "values")):
                return "uplift"
        elif isinstance(obs, tuple) and len(obs) == 2 and all(isinstance(x, (int, float)) for x in obs):
            if obs[1] >= obs[0] >= 0:
                return "rate"
        elif isinstance(obs, list) and obs:
            first = obs[0]
            if isinstance(first, dict) and any(k in first for k in ("successes", "trials", "numerator", "denominator")):
                return "rate"
            if isinstance(first, (list, tuple)) and len(first) == 2:
                return "rate"
            if isinstance(first, dict) and any(k in first for k in ("relative_uplift_pct", "uplift")):
                return "uplift"
            nums = [_finite_float(x) for x in obs]
            valid = [x for x in nums if x is not None]
            if any(x < 0.0 or x > 1.0 for x in valid):
                return "uplift"
    return "uplift"


def recommend_next_arm(
    eval_or_arms: dict[str, Any] | list[dict[str, Any]],
    *,
    mode: str = "auto",
    seed: int = 42,
    prior_strength: float | None = None,
    slots: int = 3,
) -> dict[str, Any]:
    """
    基于分层后验的 Thompson Sampling 推荐下一条（以及本周 3 条发片槽位）待测创意臂。

    - 支持直接传入 evaluate_bayesian_rate_arms / evaluate_bayesian_uplift_arms 的返回结果，
      或直接传入原始各臂观测数据；
    - 相同 seed 严格可复现，适配中小账号每周 3 条的真实发片节奏。
    """
    if (
        isinstance(eval_or_arms, dict)
        and eval_or_arms.get("model") in ("beta_binomial_hierarchical", "normal_normal_hierarchical")
        and isinstance(eval_or_arms.get("arms"), dict)
    ):
        evaluation = eval_or_arms
    else:
        raw_input: dict[str, Any] | list[dict[str, Any]] = eval_or_arms
        eff_mode_req = str(mode).strip().lower()
        if isinstance(eval_or_arms, dict) and "arms" in eval_or_arms and isinstance(eval_or_arms["arms"], (dict, list)):
            raw_input = eval_or_arms["arms"]
            if eff_mode_req == "auto" and eval_or_arms.get("model") in ("rate", "uplift"):
                eff_mode_req = str(eval_or_arms["model"])
        eff_mode = _infer_bayesian_mode(raw_input) if eff_mode_req == "auto" else eff_mode_req
        if eff_mode == "rate":
            evaluation = evaluate_bayesian_rate_arms(
                raw_input,
                prior_strength=6.0 if prior_strength is None else float(prior_strength),
                seed=seed,
            )
        elif eff_mode == "uplift":
            evaluation = evaluate_bayesian_uplift_arms(
                raw_input,
                prior_strength=3.0 if prior_strength is None else float(prior_strength),
                seed=seed,
            )
        else:
            raise ValueError(f"未知贝叶斯评估模式: {mode}")

    arms: dict[str, dict[str, Any]] = evaluation["arms"]
    arm_names = list(arms.keys())
    if not arm_names:
        raise ValueError("没有可供推荐的候选臂")

    model_kind = str(evaluation["model"])
    n_slots = max(1, int(slots))

    def _draw_one(rng_obj: Any) -> dict[str, float]:
        drawn: dict[str, float] = {}
        for name in arm_names:
            info = arms[name]
            if model_kind == "beta_binomial_hierarchical":
                a_k = max(1e-6, float(info["alpha_post"]))
                b_k = max(1e-6, float(info["beta_post"]))
                val = float(rng_obj.beta(a_k, b_k)) if _np is not None else float(rng_obj.betavariate(a_k, b_k))
            else:
                mu_k = float(info["posterior_mean"])
                sd_k = max(1e-9, float(info["posterior_std"]))
                val = float(rng_obj.normal(mu_k, sd_k)) if _np is not None else float(rng_obj.gauss(mu_k, sd_k))
            drawn[name] = val
        return drawn

    ts_rng = _np.random.default_rng(int(seed)) if _np is not None else random.Random(int(seed))
    first_draw = _draw_one(ts_rng)
    sampled_arm = max(arm_names, key=lambda n: (first_draw[n], arms[n]["prob_best"]))
    leader_arm = str(evaluation["leader_arm"])
    decision = str(evaluation["decision"])

    if decision == "adopt_winner":
        recommended = leader_arm
        strategy = "exploit_adopted_winner"
        slot_plan = [leader_arm] * n_slots
        if n_slots >= 3 and len(arm_names) >= 2:
            # 稳赢主方案占绝大多数槽位，保留最后一槽轻度对照防环境漂移
            slot_plan[-1] = sampled_arm
        reason_cn = (
            f"「{leader_arm}」已通过样本量与把握度双门槛（胜出把握 {evaluation['leader_prob_best']:.1%}），"
            f"建议下一条直接用它；本周 {n_slots} 条发片可主打「{leader_arm}」。"
        )
    else:
        recommended = sampled_arm
        strategy = "thompson_sampling"
        slot_plan = [sampled_arm]
        for _ in range(n_slots - 1):
            d_i = _draw_one(ts_rng)
            slot_plan.append(max(arm_names, key=lambda n: (d_i[n], arms[n]["prob_best"])))
        reason_cn = (
            f"当前仍处于边发边测阶段，按后验概率抽样推荐下一条优先拍「{recommended}」"
            f"（当前暂时领先为「{leader_arm}」，胜出把握 {evaluation['leader_prob_best']:.1%}），"
            f"本周 {n_slots} 条建议排期：{' → '.join(slot_plan)}。"
        )

    return {
        "model": model_kind,
        "seed": int(seed),
        "strategy": strategy,
        "decision": decision,
        "recommended_arm": recommended,
        "leader_arm": leader_arm,
        "leader_prob_best": evaluation["leader_prob_best"],
        "sampled_scores": {k: round(v, 6) for k, v in first_draw.items()},
        "weekly_3_slot_plan": slot_plan,
        "reason_cn": reason_cn,
        "evaluation": evaluation,
    }


def aggregate_factor_arms_from_records(
    records: list[dict[str, Any]],
    factor: str,
    *,
    metric: str = "retention_3s",
    track: str | None = None,
) -> dict[str, list[Any]]:
    """从 records.jsonl 历史快照中按指定实验因子自动聚合各臂观测数据。"""
    arm_data: dict[str, list[Any]] = {}
    for row in records:
        if track and row.get("track", "store") != track:
            continue
        arm_val = None
        cf = row.get("creative_factors")
        if isinstance(cf, dict) and cf.get(factor) not in (None, ""):
            arm_val = str(cf[factor]).strip()
        if arm_val is None:
            exp = row.get("experiment")
            if isinstance(exp, dict) and exp.get("variable") == factor and exp.get("value") not in (None, ""):
                arm_val = str(exp["value"]).strip()
        if arm_val is None and row.get(factor) not in (None, ""):
            arm_val = str(row[factor]).strip()
        if not arm_val:
            continue

        metrics = row.get("metrics") or {}
        if metric in metrics and isinstance(metrics[metric], dict) and "numerator" in metrics[metric] and "denominator" in metrics[metric]:
            arm_data.setdefault(arm_val, []).append({
                "numerator": metrics[metric]["numerator"],
                "denominator": metrics[metric]["denominator"],
            })
        else:
            scalar = _finite_float(row.get(metric))
            if scalar is not None:
                arm_data.setdefault(arm_val, []).append(scalar)
    return arm_data


def _load_json_arg(raw: str) -> Any:
    text = str(raw or "").strip()
    if text.startswith(("{", "[")):
        return json.loads(text)
    return read_json(Path(text))


def _load_jsonl_records(jsonl_path: Path) -> list[dict[str, Any]]:
    if not jsonl_path.is_file():
        return []
    indexed: dict[tuple[Any, ...], dict[str, Any]] = {}
    with jsonl_path.open(encoding="utf-8") as handle:
        for idx, line in enumerate(handle):
            if not line.strip():
                continue
            row = json.loads(line)
            key = snapshot_key(row) or ("legacy-row", idx)
            indexed[key] = row
    return list(indexed.values())


def main() -> None:
    parser = argparse.ArgumentParser(description="高杠杆创意实验与小样本分层贝叶斯 / Thompson Sampling 决策引擎")
    sub = parser.add_subparsers(dest="command")

    p_factors = sub.add_parser("list-factors", help="列出全部可测微标量参数与高杠杆创意因子")
    p_factors.set_defaults(command="list-factors")

    for cmd_name, help_txt in (
        ("bayesian-eval", "对各实验臂运行分层共轭贝叶斯收缩评估与胜出概率计算"),
        ("recommend-next", "按 Thompson Sampling 推荐下一条及本周 3 条发片待测臂"),
    ):
        p = sub.add_parser(cmd_name, help=help_txt)
        p.add_argument("--input", help="各臂观测数据 JSON 文件路径或内联 JSON")
        p.add_argument("--log-dir", help="可选：从 content-log 目录的 records.jsonl 按 --factor 聚合")
        p.add_argument("--account", help="可选：按账号自动定位 content-log 目录")
        p.add_argument("--workspace-root", help="可选：自定义专属工作区根目录")
        p.add_argument("--track", choices=["store", "creator"], help="可选：按轨道过滤历史记录")
        p.add_argument("--factor", help="当从 records.jsonl 聚合时指定因子名（如 hook_angle）")
        p.add_argument("--metric", default="retention_3s", help="聚合评估指标名（默认 retention_3s）")
        p.add_argument("--model", choices=["auto", "rate", "uplift"], default="auto", help="统计模型类型")
        p.add_argument("--prior-strength", type=float, default=None, help="经验贝叶斯共享先验强度")
        p.add_argument("--seed", type=int, default=42, help="可复现随机种子（默认 42）")
        if cmd_name == "recommend-next":
            p.add_argument("--slots", type=int, default=3, help="每周发片推荐槽位数（默认 3）")
        p.add_argument("--output", type=Path, help="可选：输出结果至 JSON 文件")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return

    if args.command == "list-factors":
        print(json.dumps(list_experiment_factors(), ensure_ascii=False, indent=2))
        return

    model_choice = args.model
    is_precomputed_eval = False
    if args.input:
        payload = _load_json_arg(args.input)
        if (
            isinstance(payload, dict)
            and payload.get("model") in ("beta_binomial_hierarchical", "normal_normal_hierarchical")
            and isinstance(payload.get("arms"), dict)
            and args.command == "recommend-next"
        ):
            arms_payload = payload
            is_precomputed_eval = True
        elif isinstance(payload, dict) and "arms" in payload and isinstance(payload["arms"], (dict, list)):
            arms_payload = payload["arms"]
            if model_choice == "auto" and payload.get("model") in ("rate", "uplift"):
                model_choice = str(payload["model"])
        else:
            arms_payload = payload
    elif args.factor:
        if args.log_dir:
            log_dir = Path(args.log_dir)
        else:
            ws = resolve_workspace_paths(
                account=args.account or "default",
                workspace_root=Path(args.workspace_root) if args.workspace_root else None,
            )
            log_dir = ws["content_log_dir"]
        records = _load_jsonl_records(log_dir / "records.jsonl")
        arms_payload = aggregate_factor_arms_from_records(
            records, args.factor, metric=args.metric, track=args.track
        )
        if not arms_payload:
            raise SystemExit(f"在 {log_dir / 'records.jsonl'} 中未找到包含因子 {args.factor} 的有效记录")
    else:
        raise SystemExit("请提供 --input <JSON> 或 --factor <因子名>（配合 --log-dir/--account）")

    if is_precomputed_eval:
        res = recommend_next_arm(
            arms_payload,
            mode="auto",
            seed=args.seed,
            prior_strength=args.prior_strength,
            slots=args.slots,
        )
    else:
        eff_mode = _infer_bayesian_mode(arms_payload) if model_choice == "auto" else model_choice
        if args.command == "bayesian-eval":
            if eff_mode == "rate":
                res = evaluate_bayesian_rate_arms(
                    arms_payload,
                    prior_strength=6.0 if args.prior_strength is None else args.prior_strength,
                    seed=args.seed,
                )
            else:
                res = evaluate_bayesian_uplift_arms(
                    arms_payload,
                    prior_strength=3.0 if args.prior_strength is None else args.prior_strength,
                    seed=args.seed,
                )
        else:
            res = recommend_next_arm(
                arms_payload,
                mode=eff_mode,
                seed=args.seed,
                prior_strength=args.prior_strength,
                slots=args.slots,
            )

    if args.output:
        write_json(args.output, res)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
