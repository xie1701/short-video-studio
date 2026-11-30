#!/usr/bin/env python3
"""音效策略：每条音效都必须说得出「它凭什么响」，说不出就不出。

用户实测原话：「这一版的音效过于密集，感觉是没有任何缘由就出现……应该好好抽象下这些音效……
是要在什么情况下才会出现，调用的原则是怎样，作用域又是怎样，而不是无脑的硬植入。」

旧 step6 只按「密度 + 最小间隔」把音效铺在每个切点上（2026-11-24 style_21 实测 41 条），
所以成片里每一刀都"呼"一声，却没有任何一处说得清为什么是这一刀。本模块把它换成三层判定：

  1. **锚点（凭什么响）**：cut=贴在结构性切点上；flower=贴在花字出现/退出上；line=贴字幕换行；
     beat=贴 BGM 拍点。四类都挂不上 → 不出。
     `stress`（口播中段的重音微切）、`bgm_beat`（等分节拍微切）不算结构性切点——那正是
     "没有任何缘由就响一声"的来源。
  2. **作用域（在哪能响）**：纯静音段不响（除非该风格实测就允许）、口播中段不响、
     镜头类型要在该风格的允许清单里。
  3. **密度（最多响几次）**：全片每分钟上限、同角色最小间隔、同角色每分钟上限，
     全部来自 `forensic/style_trigger_rules_sfx_flower.json` 的 24 套实测值。

输出给 step6 的每条 cue 都带 `reason` / `anchor_time` / `policy`；没出的连原因一起记进 `dropped`，
所以"为什么这里没有音效"也是可查的。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:  # 同目录导入（scripts/）
    from trigger_policy_common import (  # type: ignore
        SFX_REASONS,
        classify_sfx_anchor,
        in_windows,
        is_structural_cut_type,
        nearest_offset,
        silence_windows,
        sorted_float,
        sliding_count,
        style_rules,
    )
except ImportError:  # pragma: no cover - 兼容直接跑脚本
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from trigger_policy_common import (  # type: ignore
        SFX_REASONS,
        classify_sfx_anchor,
        in_windows,
        is_structural_cut_type,
        nearest_offset,
        silence_windows,
        sorted_float,
        sliding_count,
        style_rules,
    )

# 两条音效之间的绝对下限：比 0.3s 更密的叠音在任何风格里都只会被听成"电流声"
HARD_MIN_GAP_SEC = 0.30
# 规则表里的允许阈值：触发类型占该套音效 ≥10% 才算"这套风格会在这种情况下响"
TRIGGER_ALLOW_SHARE = 0.10


def _role_gap_floor(rules: Dict[str, Any], role: str) -> float:
    roles = rules.get("roles") or {}
    node = roles.get(role) or {}
    gap = node.get("min_gap_sec")
    try:
        gap_v = float(gap) if gap is not None else 0.0
    except (TypeError, ValueError):
        gap_v = 0.0
    # 真值里的 role.min_gap 是从两三条 cue 里量到的极端值，直接当硬闸会把整片卡死；
    # 取它的 60% 作为"同角色不许连击"的门（仍然比全局 min_gap 严格）。
    return max(HARD_MIN_GAP_SEC, round(gap_v * 0.6, 3))


def _role_ppm_cap(rules: Dict[str, Any], role: str) -> Optional[float]:
    caps = rules.get("max_per_min_by_role") or {}
    v = caps.get(role)
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class SfxPolicy:
    """一套风格的音效门禁。用法：policy.evaluate(candidates, context) -> result。"""

    def __init__(self, style_id: str, rules_path: Optional[Path] = None):
        self.style_id = str(style_id)
        node = style_rules(self.style_id, rules_path)
        self.found = bool(node.get("found"))
        self.rules = node.get("sfx") or {}
        self.beat = node.get("beat") or {}
        scope = self.rules.get("scope") or {}
        self.allowed_triggers = [t for t in (self.rules.get("allowed_triggers") or []) if t]
        shares = self.rules.get("trigger_share") or {}
        # 表里的 allowed_triggers 已按 ≥10% 占比筛过；这里再兜一层，防止手改规则表放水
        self.allowed_triggers = [t for t in self.allowed_triggers
                                 if float(shares.get(t, 1.0)) >= TRIGGER_ALLOW_SHARE] or self.allowed_triggers
        self.max_per_min = float(self.rules.get("max_per_min") or 30.0)
        self.min_gap = max(HARD_MIN_GAP_SEC, float(self.rules.get("min_gap_sec") or 0.9))
        self.silence_ban = bool(scope.get("silence_ban", True))
        self.midline_ban = bool(scope.get("midline_ban", True))
        self.structural_cut_only = bool(scope.get("structural_cut_only", True))
        self.allowed_shot_types = set(scope.get("allowed_shot_types") or ["a_roll", "b_roll"])
        self.tol = float(self.rules.get("tol_sec") or 0.12)

    # ── 锚点 ────────────────────────────────────────────────────────────────
    def build_anchors(self, context: Dict[str, Any]) -> Dict[str, Any]:
        cuts_all = sorted_float(context.get("cut_times") or [])
        cut_events = context.get("cut_events") or []
        structural: List[float] = []
        if cut_events:
            for ev in cut_events:
                t = ev.get("time_sec")
                if t is None:
                    continue
                if self.structural_cut_only and not is_structural_cut_type(ev.get("type")):
                    continue
                structural.append(float(t))
            structural = sorted_float(structural)
        else:
            structural = cuts_all
        flowers_in = sorted_float(context.get("flower_starts") or [])
        flowers_out = sorted_float(context.get("flower_ends") or [])
        line_starts = sorted_float(context.get("line_starts") or [])
        beats = sorted_float(context.get("beats") or [])
        conf = float(self.beat.get("confidence") or 0.0)
        if conf and conf < 0.45:
            beats = []  # 节拍估计不可靠就不许拿它当理由
        return {
            "cut": structural,
            "flower": sorted(set(flowers_in) | set(flowers_out)),
            "line": line_starts,
            "beat": beats,
            "_all_cuts": cuts_all,
        }

    # ── 主判定 ──────────────────────────────────────────────────────────────
    def evaluate(
        self,
        candidates: Sequence[Dict[str, Any]],
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """candidates: [{time_sec, role?, file?, label?, event_id?, event_type?, shot_type?, origin?}]
        context: {cut_events|cut_times, flower_starts, flower_ends, line_starts, beats,
                  sentences, duration_sec}
        """
        duration = float(context.get("duration_sec") or 0.0)
        anchors = self.build_anchors(context)
        sents = context.get("sentences") or []
        silences = context.get("silence_windows")
        if silences is None:
            silences = silence_windows(sents, duration) if sents else []

        accepted: List[Dict[str, Any]] = []
        dropped: List[Dict[str, Any]] = []
        rows: List[Dict[str, Any]] = []

        ordered = sorted(candidates, key=lambda c: float(c.get("time_sec") or 0.0))
        acc_times: List[float] = []
        role_times: Dict[str, List[float]] = {}
        free_times: List[float] = []
        free_cap = float(self.rules.get("max_free_per_min") or 0.0)

        for cand in ordered:
            t = round(float(cand.get("time_sec") or 0.0), 3)
            base = {
                "time_sec": t,
                "origin": cand.get("origin") or "",
                "event_id": cand.get("event_id"),
                "event_type": cand.get("event_type"),
            }
            info = classify_sfx_anchor(t, anchors, {"cut": self.tol, "flower": self.tol,
                                                    "line": self.tol, "beat": 0.08})
            reason = info["reason"]
            anchor_time = info["anchor_time"]
            offset = info["offset_sec"]

            def drop(why: str, detail: str = "") -> None:
                dropped.append({**base, "reason": reason, "anchor_time": anchor_time,
                                "offset_sec": offset, "dropped_because": why, "detail": detail})
                rows.append({**base, "decision": "drop", "trigger": reason or "none",
                             "anchor_time": anchor_time, "offset_sec": offset, "why": why})

            if reason is None:
                drop("no_anchor", "最近锚点都不在容差内：不许响")
                continue
            if reason not in self.allowed_triggers:
                drop("trigger_not_in_style",
                     f"{self.style_id} 的源草稿里 {reason} 占比不足/不存在")
                continue
            if reason == "cut" and self.structural_cut_only and cand.get("event_type"):
                if not is_structural_cut_type(cand.get("event_type")):
                    drop("non_structural_cut",
                         f"切点类型 {cand.get('event_type')} 是口播中段微切，不算结构性切点")
                    continue

            role = str(cand.get("role") or "")
            map_role = (self.rules.get("role_for_trigger") or {}).get(reason)
            if not role or (map_role and role != map_role and role not in (self.rules.get("roles") or {})):
                role = map_role or role or ("misc")
            base["role"] = role

            shot_type = cand.get("shot_type")
            if shot_type and shot_type not in self.allowed_shot_types:
                drop("shot_type_scope", f"{shot_type} 不在该风格允许的镜头类型 {sorted(self.allowed_shot_types)} 里")
                continue

            if self.silence_ban and in_windows(t, silences):
                drop("silence_ban", "落在纯静音段（没有人声的空白）里：没画面转折也没人声，不许响")
                continue

            if self.midline_ban and self._is_midline(t, sents, anchors):
                drop("midline_ban", "落在口播句中且不贴切点/换行/花字：不许在句子中间插一声")
                continue

            if acc_times and (t - acc_times[-1]) < self.min_gap - 1e-6:
                drop("global_min_gap", f"距上一条 {t - acc_times[-1]:.3f}s < {self.min_gap:.3f}s")
                continue

            r_gap = _role_gap_floor(self.rules, role)
            rt = role_times.get(role) or []
            if rt and (t - rt[-1]) < r_gap - 1e-6:
                drop("role_min_gap", f"同角色 {role} 距上一条 {t - rt[-1]:.3f}s < {r_gap:.3f}s")
                continue

            if sliding_count(acc_times, t, 60.0) >= int(math.floor(self.max_per_min)):
                drop("max_per_min", f"最近 60s 已满 {self.max_per_min:.0f} 条")
                continue

            cap = _role_ppm_cap(self.rules, role)
            if cap is not None and sliding_count(rt, t, 60.0) >= max(1, int(math.ceil(cap))):
                drop("role_max_per_min", f"{role} 最近 60s 已满 {cap:.1f} 条（源草稿同角色密度）")
                continue

            if free_cap <= 0 and reason == "free":
                drop("no_free_quota", "该风格源草稿里没有任何无锚点音效")
                continue

            cue = {
                **base,
                "role": role,
                "reason": reason,
                "anchor_time": anchor_time,
                "offset_sec": offset,
                "policy": self.describe(reason, role),
            }
            if cand.get("file"):
                cue["file"] = cand["file"]
            accepted.append(cue)
            acc_times.append(t)
            role_times.setdefault(role, []).append(t)
            if reason == "free":
                free_times.append(t)
            rows.append({**base, "decision": "keep", "trigger": reason, "anchor_time": anchor_time,
                         "offset_sec": offset, "why": self._why(reason, anchor_time, offset, role)})

        return {
            "style_id": self.style_id,
            "accepted": accepted,
            "dropped": dropped,
            "rows": rows,
            "n_candidates": len(ordered),
            "n_accepted": len(accepted),
            "n_dropped": len(dropped),
            "rules_used": {
                "allowed_triggers": self.allowed_triggers,
                "min_gap_sec": self.min_gap,
                "max_per_min": self.max_per_min,
                "silence_ban": self.silence_ban,
                "midline_ban": self.midline_ban,
                "structural_cut_only": self.structural_cut_only,
                "allowed_shot_types": sorted(self.allowed_shot_types),
            },
        }

    @staticmethod
    def _is_midline(t: float, sents: Sequence[Dict[str, Any]],
                    anchors: Dict[str, Any]) -> bool:
        """t 是否落在某句人声的"中段"：在句内、离句首超过 0.25s、又不贴任何锚点。"""
        inside = None
        for s in sents:
            try:
                a = float(s.get("start_sec", 0.0))
                b = float(s.get("end_sec", 0.0))
            except (TypeError, ValueError):
                continue
            if a <= t <= b:
                inside = (a, b)
                break
        if inside is None:
            return False
        a, _b = inside
        if t - a <= 0.25:
            return False
        for key in ("cut", "flower", "line", "beat"):
            off, _ = nearest_offset(t, anchors.get(key) or [])
            if off is not None and off <= 0.12:
                return False
        return True

    def describe(self, reason: str, role: str) -> str:
        return (f"{self.style_id} 源草稿触发={reason} 角色={role}"
                f"（allowed={','.join(self.allowed_triggers)} · min_gap={self.min_gap:.2f}s"
                f" · ≤{self.max_per_min:.0f}/min）")

    @staticmethod
    def _why(reason: str, anchor_time: Optional[float], offset: Optional[float], role: str) -> str:
        label = {"cut": "结构性切点", "flower": "花字出现/退出", "line": "字幕换行", "beat": "BGM 拍点"}.get(reason, reason)
        off_txt = f"偏差 {offset * 1000:.0f}ms" if offset is not None else ""
        return f"贴{label} @{anchor_time:.3f}s {off_txt} · 角色 {role}".strip()


def format_table(result: Dict[str, Any], limit: int = 200) -> str:
    """可读的依据清单：每条出/不出 + 理由 + 参照点。"""
    lines = [
        f"音效依据表 · {result.get('style_id')} · 候选 {result.get('n_candidates')} → "
        f"出 {result.get('n_accepted')} / 不出 {result.get('n_dropped')}",
        f"  规则：{result.get('rules_used')}",
        f"  {'时间':>7s}  {'判定':4s} {'触发':7s} {'锚点':>8s} {'偏差':>7s}  理由",
    ]
    rows = sorted(result.get("rows") or [], key=lambda r: r.get("time_sec") or 0.0)
    for r in rows[:limit]:
        anchor = r.get("anchor_time")
        off = r.get("offset_sec")
        lines.append(
            f"  {float(r.get('time_sec') or 0):7.3f}  {'出' if r['decision'] == 'keep' else '不出':4s} "
            f"{str(r.get('trigger') or '-'):7s} {(f'{anchor:.3f}' if anchor is not None else '-'):>8s} "
            f"{(f'{off * 1000:.0f}ms' if off is not None else '-'):>7s}  {r.get('why')}"
        )
    if len(rows) > limit:
        lines.append(f"  … 其余 {len(rows) - limit} 条略")
    return "\n".join(lines)


def policy_for(style_id: str, rules_path: Optional[Path] = None) -> SfxPolicy:
    return SfxPolicy(style_id, rules_path)


EDITORIAL_MIN_GAP_SEC = 4.5
EDITORIAL_OPENING_GUARD_SEC = 0.25
EDITORIAL_OPENING_DEFAULT_SHIFT_SEC = 0.30
EDITORIAL_ENDING_GUARD_SEC = 0.80
EDITORIAL_ENDING_ONSET_MARGIN_SEC = 0.85

EDITORIAL_ROLE_GAIN_DB: Dict[str, float] = {
    "primary_card": 0.0,
    "brush_page": -3.5,
    "air_transition": -5.0,
}

# 严禁在 editorial 模式下触发音效的来源/锚点类型
_EDITORIAL_FORBIDDEN_KINDS = frozenset({
    "persistent_top_bar",
    "flower_exit",
    "line",
    "line_start",
    "ab_cut",
    "ordinary_cut",
    "beat",
    "bgm_beat",
    "plain_bridge",
    "clean_breath",
})

# 锚点优先级与角色映射（高优先级优先保留；同窗去重按优先级胜出）
EDITORIAL_ANCHOR_SPECS: Dict[str, Tuple[int, str]] = {
    "pip_card": (100, "primary_card"),
    "pip_layout": (100, "primary_card"),
    "brand_logo_card": (96, "primary_card"),
    "special_card": (94, "primary_card"),
    "center_burst_title": (92, "primary_card"),
    "quote_citation_card": (88, "primary_card"),
    "kinetic_stage_item": (84, "primary_card"),
    "explainer_broll": (78, "brush_page"),
    "explainer_broll_window": (78, "brush_page"),
    "flower_text": (72, "brush_page"),
    "stamp_tag": (70, "brush_page"),
    "act_chapter_turn": (66, "air_transition"),
    "end_card_cta": (62, "air_transition"),
    "act_role_shift": (42, "air_transition"),
}


def _editorial_target_budget(duration_sec: float) -> Tuple[int, int]:
    """根据片长计算 editorial 模式的理想条数区间 (min_cues, max_cues)。"""
    dur = max(0.0, float(duration_sec))
    if dur <= 1.2:
        return (0, 0)
    if dur < 35.0:
        avail = max(0.0, dur - EDITORIAL_OPENING_GUARD_SEC - EDITORIAL_ENDING_ONSET_MARGIN_SEC)
        fit_max = max(1, min(3, int(math.floor(avail / EDITORIAL_MIN_GAP_SEC)) + 1))
        return (1, fit_max)
    if dur <= 65.0:
        return (3, 6)
    extra = min(9, max(6, int(round(dur / 10.5))))
    return (3, extra)


def _first_sentence_anchor_sec(sentences: Sequence[Dict[str, Any]]) -> float:
    """获取首句有效人声起音秒数（用于 t < 0.25s 开场卡片的轻柔顺延）。"""
    for s in sentences or []:
        if not isinstance(s, dict):
            continue
        try:
            st = float(s.get("start_sec", -1.0))
        except (TypeError, ValueError):
            continue
        if EDITORIAL_OPENING_GUARD_SEC <= st <= 1.20:
            return round(st, 4)
    return EDITORIAL_OPENING_DEFAULT_SHIFT_SEC


def _classify_editorial_role(kind: str, explicit_role: Optional[str] = None) -> str:
    if explicit_role in EDITORIAL_ROLE_GAIN_DB:
        return str(explicit_role)
    if kind in EDITORIAL_ANCHOR_SPECS:
        return EDITORIAL_ANCHOR_SPECS[kind][1]
    if any(k in kind for k in ("pip", "brand", "burst", "quote", "primary")):
        return "primary_card"
    if any(k in kind for k in ("end_card", "act", "transition", "air", "turn")):
        return "air_transition"
    return "brush_page"


def select_editorial_sfx_cues(
    candidates: Sequence[Dict[str, Any]],
    context: Dict[str, Any],
    *,
    palette_id: Optional[str] = None,
    min_gap_sec: float = EDITORIAL_MIN_GAP_SEC,
    max_cues: Optional[int] = None,
) -> Dict[str, Any]:
    """Editorial 克制配音选点算法：
    - 仅接受真实结构/卡片/图解转场锚点（跳过 persistent_top_bar / flower_exit / line_starts / 普通 A/B 切换）；
    - 避开 t < 0.25s（开场卡轻延到首句落点或 ~0.30s）；
    - 严禁片尾最后 0.80s 发声；
    - 全局最小间隔 >= 4.5s；35–65s 成片严格控制在 3–6 条且时空均衡覆盖；
    - 绑定材质拟音家族（ink_organic / craft_blueprint / editorial_swiss / warm_sketch）与分级增益。
    """
    from editorial_audio_catalog import default_palette_for_style, foley_family_for_opus_style

    dur = float(context.get("duration_sec") or 0.0)
    style_id = str(context.get("style_id") or "")
    eff_palette = str(palette_id or default_palette_for_style(style_id))
    sentences = list(context.get("sentences") or [])
    opening_shift_t = _first_sentence_anchor_sec(sentences)
    gap_req = max(float(min_gap_sec), EDITORIAL_MIN_GAP_SEC)
    tail_cutoff = max(0.0, dur - EDITORIAL_ENDING_ONSET_MARGIN_SEC)
    min_target, auto_max = _editorial_target_budget(dur)
    budget_cap = auto_max if max_cues is None else max(0, int(max_cues))

    dropped: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []
    cleaned: List[Dict[str, Any]] = []

    def _drop(t_val: float, kind_s: str, because: str, detail: str) -> None:
        dropped.append({
            "time_sec": round(t_val, 4),
            "reason": kind_s,
            "anchor_time": round(t_val, 4),
            "dropped_because": because,
            "detail": detail,
        })
        rows.append({
            "time_sec": round(t_val, 4),
            "decision": "drop",
            "trigger": kind_s,
            "anchor_time": round(t_val, 4),
            "offset_sec": 0.0,
            "why": detail,
        })

    for raw in candidates or []:
        if not isinstance(raw, dict):
            continue
        try:
            raw_t = float(raw.get("time_sec", -1.0))
        except (TypeError, ValueError):
            continue
        kind = str(raw.get("kind") or raw.get("origin") or "").strip().lower()
        event_type = str(raw.get("event_type") or "").strip().lower()
        if (
            kind in _EDITORIAL_FORBIDDEN_KINDS
            or event_type in _EDITORIAL_FORBIDDEN_KINDS
            or kind.endswith("_exit")
            or kind == "ab_cut"
        ):
            _drop(raw_t, kind or event_type or "forbidden", "editorial_forbidden_anchor", f"editorial 模式过滤 {kind or event_type}")
            continue

        eff_t = raw_t
        shifted_from: Optional[float] = None
        if raw_t < EDITORIAL_OPENING_GUARD_SEC:
            if bool(raw.get("allow_opening_shift", True)) and kind in {
                "pip_card", "pip_layout", "brand_logo_card", "special_card",
                "center_burst_title", "quote_citation_card", "kinetic_stage_item", "flower_text",
            }:
                eff_t = opening_shift_t
                shifted_from = round(raw_t, 4)
            else:
                _drop(raw_t, kind, "opening_0.25s_guard", f"开场 t={raw_t:.2f}s < {EDITORIAL_OPENING_GUARD_SEC:.2f}s 防封面硬切抢音")
                continue

        if eff_t > tail_cutoff or eff_t >= max(0.0, dur - EDITORIAL_ENDING_GUARD_SEC):
            _drop(eff_t, kind, "ending_0.80s_silence_guard", f"落入片尾最后 {EDITORIAL_ENDING_GUARD_SEC:.2f}s 禁声区")
            continue
        if eff_t < EDITORIAL_OPENING_GUARD_SEC:
            _drop(eff_t, kind, "opening_0.25s_guard", f"落入开场 {EDITORIAL_OPENING_GUARD_SEC:.2f}s 禁声区")
            continue

        spec = EDITORIAL_ANCHOR_SPECS.get(kind)
        priority = int(raw.get("priority") if raw.get("priority") is not None else (spec[0] if spec else 65))
        sfx_role = _classify_editorial_role(kind, raw.get("sfx_role"))
        gain_db = float(EDITORIAL_ROLE_GAIN_DB.get(sfx_role, -3.5))
        opus_style = str(raw.get("opus_style") or "").strip() or None
        fam_id = str(raw.get("foley_family") or foley_family_for_opus_style(opus_style, palette_id=eff_palette))

        cleaned.append({
            **raw,
            "kind": kind or "editorial_card",
            "time_sec": round(eff_t, 4),
            "anchor_time": round(raw_t, 4),
            "shifted_from_sec": shifted_from,
            "priority": priority,
            "sfx_role": sfx_role,
            "gain_db": round(gain_db, 1),
            "opus_style": opus_style,
            "foley_family": fam_id,
            "palette_id": eff_palette,
        })

    # 1.2s 近邻同位候选合并（保留更高优先级）
    cleaned.sort(key=lambda c: (-int(c["priority"]), float(c["time_sec"])))
    deduped: List[Dict[str, Any]] = []
    for cand in cleaned:
        t_c = float(cand["time_sec"])
        conflict = next((d for d in deduped if abs(float(d["time_sec"]) - t_c) < 1.2), None)
        if conflict is not None:
            _drop(t_c, cand["kind"], "near_duplicate_anchor", f"与更高优锚点 {conflict['kind']}@{conflict['time_sec']:.2f}s 重合")
            continue
        deduped.append(cand)

    picked: List[Dict[str, Any]] = []
    picked_ids: set = set()

    def _fits_gap(t_val: float) -> bool:
        return all(abs(t_val - float(p["time_sec"])) >= gap_req - 1e-6 for p in picked)

    if budget_cap > 0 and deduped:
        # 第一轮：按前/中/后三段均衡各选 1 个最高优锚点，避免全挤在前 20 秒
        span = max(1.0, tail_cutoff - EDITORIAL_OPENING_GUARD_SEC)
        bins: List[List[Dict[str, Any]]] = [[], [], []]
        for cand in deduped:
            rel = (float(cand["time_sec"]) - EDITORIAL_OPENING_GUARD_SEC) / span
            b_idx = 0 if rel < 1.0 / 3.0 else (1 if rel < 2.0 / 3.0 else 2)
            bins[b_idx].append(cand)
        for b_list in bins:
            b_list.sort(key=lambda c: (-int(c["priority"]), float(c["time_sec"])))
        # 从中段或最高分段先落点，确保各段均衡
        bin_order = sorted(range(3), key=lambda idx: -max((int(c["priority"]) for c in bins[idx]), default=-1))
        for b_idx in bin_order:
            if len(picked) >= budget_cap:
                break
            for cand in bins[b_idx]:
                if _fits_gap(float(cand["time_sec"])):
                    picked.append(cand)
                    picked_ids.add(id(cand))
                    break

        # 第二轮：按优先级补充剩余空档，直到上限
        for cand in deduped:
            if len(picked) >= budget_cap:
                break
            if id(cand) in picked_ids:
                continue
            if _fits_gap(float(cand["time_sec"])):
                picked.append(cand)
                picked_ids.add(id(cand))

    for cand in deduped:
        if id(cand) in picked_ids:
            continue
        t_c = float(cand["time_sec"])
        if len(picked) >= budget_cap:
            _drop(t_c, cand["kind"], "editorial_budget_cap", f"超出 editorial 克制预算上限 {budget_cap} 条")
        else:
            _drop(t_c, cand["kind"], f"min_gap_{gap_req:g}s", f"与邻近音效间距 < {gap_req:.1f}s")

    picked.sort(key=lambda c: float(c["time_sec"]))
    accepted: List[Dict[str, Any]] = []
    for cand in picked:
        t_c = float(cand["time_sec"])
        sh_note = f"（开场从 {cand['shifted_from_sec']:.2f}s 顺延）" if cand.get("shifted_from_sec") is not None else ""
        why = f"editorial {cand['foley_family']}/{cand['sfx_role']} ({cand['gain_db']:+.1f}dB){sh_note}"
        item = {
            **cand,
            "reason": cand["kind"],
            "origin": cand.get("origin") or cand["kind"],
            "role": cand["sfx_role"],
            "offset_sec": round(t_c - float(cand["anchor_time"]), 4),
            "policy": f"editorial:{eff_palette}:{cand['foley_family']}:{cand['sfx_role']}",
        }
        accepted.append(item)
        rows.append({
            "time_sec": t_c,
            "decision": "keep",
            "trigger": cand["kind"],
            "anchor_time": cand["anchor_time"],
            "offset_sec": item["offset_sec"],
            "why": why,
        })

    rows.sort(key=lambda r: float(r.get("time_sec") or 0.0))
    return {
        "style_id": style_id,
        "sfx_mode": "editorial",
        "audio_palette": eff_palette,
        "rules_used": f"editorial:{eff_palette}",
        "target_range": [min_target, budget_cap],
        "n_candidates": len(list(candidates or [])),
        "n_accepted": len(accepted),
        "n_dropped": len(dropped),
        "accepted": accepted,
        "dropped": dropped,
        "rows": rows,
    }
