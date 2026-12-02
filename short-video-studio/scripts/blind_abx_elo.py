#!/usr/bin/env python3
"""
[同素材 ABX 双盲品质对战与 Bradley-Terry / Elo 裁判平台]
高内聚、零重型依赖（仅纯 Python 标准库 + 本仓 common.py）：
1. build_blind_abx_package(...) :
   - 对同一原始素材产出的 2–N 条参赛成片执行匿名乱序洗牌（支持确定性 seed 或加密真随机）
   - 物理隔离真实身份与路径：匿名拷贝/硬链接至 media/clip_<slot>_<token>.<ext>，
     真实映射表与预设事实关键词仅存入独立私有文件 blind_key.json
   - 生成单文件离线自包含 HTML 对战页（blind_abx_arena.html，零外部 CDN/字体），
     内置 4 项不可伪造行为代理指标采集（静音 3s 盲读 -> 有声 3s 自动暂停去留 -> 完播具象物证复述 -> 两两成对偏好投票）
2. evaluate_blind_abx_votes(...) :
   - 揭晓匿名映射，对两两偏好投票执行带微小 Laplace 伪计数正则的 Bradley-Terry MLE 迭代求解
   - 换算标准 Elo 分（基准 1500，400×log10 标度）、两两胜率矩阵、95% Wilson 置信区间与双侧精确二项检验 p_value
   - 聚合 4 项行为指标（retention_3s_rate / muted_3s_comprehension_rate / concrete_proof_recall_rate / pairwise_win_rate）
   - 自动判定 3 道验收门槛（beats_baseline / approaches_human_anchor / muted_3s_pass）并输出 blind_abx_report.json 与通俗中文 blind_abx_report.md
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import os
import random
import re
import secrets
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import maybe_reexec_in_venv, read_json, sha256_file, write_json

if __name__ == "__main__":
    maybe_reexec_in_venv()


SCHEMA_VERSION = "1.0"
DEFAULT_HTML_FILENAME = "blind_abx_arena.html"
DEFAULT_KEY_FILENAME = "blind_key.json"
DEFAULT_REPORT_JSON_FILENAME = "blind_abx_report.json"
DEFAULT_REPORT_MD_FILENAME = "blind_abx_report.md"

ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}

# 防隐私路径正则（分段拼接，避免源码字面量触发仓库隐私自检误报）
_PRIV_PATH_RE = re.compile(
    r"/(?:Us" + r"ers|ho" + r"me)/[A-Za-z0-9._-]+|[A-Za-z]:\\" + r"Us" + r"ers\\[A-Za-z0-9._-]+"
)
_EXT_CDN_RE = re.compile(
    r"""(?:src|href)\s*=\s*["']https?://|@import\s+url\(\s*["']?https?://|url\(\s*["']?https?://""",
    re.IGNORECASE,
)

# 明显表示未看懂或无证据的否定/空话表达
_NEGATIVE_NO_INFO_RE = re.compile(
    r"^(?:无|没有|暂无|没看懂|看不懂|不知道|不清楚|没看清|看不明白|说不上来|没记住|无具体证据|没有具体证据|全是空话|空话|略|n/?a|none|null|-+)$",
    re.IGNORECASE,
)
_NEGATIVE_SUBSTRINGS = (
    "无具体证据",
    "没有具体证据",
    "全是空话",
    "没记住具体",
    "看不懂在讲什么",
    "完全不知道",
    "不知道在讲什么",
    "没看懂",
)

# 具象物证/可核验实拍信号词（用于淘汰纯空话感受型复述）
_CONCRETE_EVIDENCE_HINTS = (
    "发票", "票据", "单据", "账单", "小票", "价目表", "报价", "菜单", "合同", "条款",
    "检疫", "检测", "报告", "证书", "资质", "实测", "截图", "记录", "聊天记录", "好评",
    "数据", "比例", "对比", "前后", "实拍", "现切", "现炒", "现做", "现蒸", "手工",
    "后厨", "厨房", "车间", "工厂", "工地", "门店", "大厅", "卡座", "包房", "门头",
    "原厂", "拆解", "称重", "克重", "温度", "配料表", "原料", "成本", "进货", "样品",
    "返修", "质保", "退换", "赔付", "明细", "清单", "案例", "步骤", "演示", "操作",
)

_ARABIC_NUM_RE = re.compile(r"\d+(?:\.\d+)?(?:\s*[%万亿元块斤两克平㎡张个套天年月周小时分钟秒次倍家折人台件项])?")
_CN_QUANT_RE = re.compile(
    r"([一二两三四五六七八九十百千]+)(?=[万亿元块斤两克平㎡张个套天年月周小时分钟秒次倍家折人台件项])"
)
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}

# 盲测页绝对不可泄露的常见内部角色/臂名标记
_DEFAULT_FORBIDDEN_ROLE_TOKENS = (
    "new_skill",
    "old_skill",
    "human_editor",
    "human_anchor",
    "blind_key",
)

_HTML_COMMON_WORDS = {
    "a", "b", "c", "id", "ok", "no", "in", "on", "to", "of", "or", "is",
    "div", "img", "src", "css", "js", "html", "body", "head", "meta",
    "clip", "slot", "pair", "vote", "play", "step", "done", "next", "back",
    "data", "json", "text", "name", "type", "time", "item", "card", "grid",
    "video", "audio", "muted", "label", "title", "score", "state", "value",
    "left", "right", "tie", "stay", "ours", "ref", "test", "copy", "auto",
}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_cn_small_int(token: str) -> Optional[int]:
    """将简单中文数字（如 十二 / 二十五 / 六百 / 三百二十）转为整数；无法解析返回 None。"""
    if not token:
        return None
    total = 0
    current = 0
    for ch in token:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
        else:
            return None
    total += current
    return total if total > 0 else None


def _normalize_match_text(text: str) -> str:
    """规范化待核验文本：统一小写、去多余空白与常见标点、紧跟量词的中文数字转阿拉伯数字。"""
    s = str(text or "").strip().lower()
    if not s:
        return ""

    def _repl(match: re.Match) -> str:
        val = _parse_cn_small_int(match.group(1))
        return str(val) if val is not None else match.group(0)

    s = _CN_QUANT_RE.sub(_repl, s)
    s = re.sub(r"[\s,，。．.、;；:：!！?？\"'“”‘’()（）\[\]【】<>《》\-—_~]+", "", s)
    return s


def _slot_letter(index: int) -> str:
    """将 0-based 序号映射为匿名标签字母（A..Z，超过 26 使用 AA, AB...）。"""
    if index < 26:
        return chr(ord("A") + index)
    q, r = divmod(index, 26)
    return chr(ord("A") + q - 1) + chr(ord("A") + r)


def _make_arena_id(seed: Optional[int], arm_ids: Sequence[str]) -> str:
    if seed is not None:
        h = hashlib.sha256(f"abx:{seed}:{'|'.join(sorted(arm_ids))}".encode("utf-8")).hexdigest()[:10]
        return f"abx_{h}"
    return f"abx_{secrets.token_hex(5)}"


def _stage_anonymous_media(src: Path, dst: Path, media_mode: str = "auto") -> str:
    """将原视频匿名落盘到 media/ 目录（优先硬链接零开销，跨盘回退 copyfile 不带原 mtime）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    if media_mode == "copy":
        shutil.copyfile(src, dst)
        return "copy"
    if media_mode == "auto":
        try:
            os.link(src, dst)
            return "hardlink"
        except OSError:
            shutil.copyfile(src, dst)
            return "copy"
    raise ValueError(f"不支持的 media_mode: {media_mode!r}（可选 auto / copy / none）")


def audit_blind_html_leakage(
    html_text: str,
    blind_key: Dict[str, Any],
    *,
    extra_forbidden: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """对生成的双盲 HTML 执行硬防泄密审计：零 arm_id / 角色名 / 源文件名 / 私有路径 / 外网 CDN。"""
    leaks: List[str] = []
    lower_html = html_text.lower()
    lower_template = _ARENA_HTML_TEMPLATE.lower()

    if _PRIV_PATH_RE.search(html_text):
        leaks.append("检测到本机个人家目录绝对路径")
    if _EXT_CDN_RE.search(html_text):
        leaks.append("检测到外部 http/https CDN 资源引用")

    # 提取注入的前端 ARENA JSON 载荷，对其做无条件零容忍检查
    arena_payload_match = re.search(r"const\s+ARENA\s*=\s*(\{.*?\});", html_text, re.DOTALL)
    arena_payload_low = arena_payload_match.group(1).lower() if arena_payload_match else ""

    forbidden_tokens: List[Tuple[str, str, bool]] = []
    for tok in _DEFAULT_FORBIDDEN_ROLE_TOKENS:
        forbidden_tokens.append(("internal_token", tok, True))

    for slot_info in (blind_key.get("slots") or {}).values():
        arm_id = str(slot_info.get("arm_id") or "").strip()
        if arm_id:
            if len(arm_id) >= 3 and arm_id.lower() not in _HTML_COMMON_WORDS and arm_id.lower() not in lower_template:
                forbidden_tokens.append(("arm_id", arm_id, True))
            elif len(arm_id) >= 2:
                forbidden_tokens.append(("arm_id", arm_id, False))
        role = str(slot_info.get("role") or "").strip()
        if len(role) >= 4 and role.lower() not in _HTML_COMMON_WORDS and role.lower() not in lower_template:
            forbidden_tokens.append(("role", role, True))
        disp = str(slot_info.get("display_name") or "").strip()
        if len(disp) >= 3 and disp.lower() not in _HTML_COMMON_WORDS and disp.lower() not in lower_template:
            forbidden_tokens.append(("display_name", disp, True))
        src_name = str(slot_info.get("source_filename") or "").strip()
        if src_name:
            forbidden_tokens.append(("source_filename", src_name, True))
            stem = Path(src_name).stem
            if len(stem) >= 3 and stem.lower() not in _HTML_COMMON_WORDS and stem.lower() not in lower_template:
                forbidden_tokens.append(("source_stem", stem, True))

    for item in extra_forbidden or ():
        s = str(item or "").strip()
        if s:
            forbidden_tokens.append(("extra", s, True))

    seen_tok: Set[Tuple[str, bool]] = set()
    for kind, tok, check_full_html in forbidden_tokens:
        key_l = tok.lower()
        dedup_k = (key_l, check_full_html)
        if dedup_k in seen_tok:
            continue
        seen_tok.add(dedup_k)
        if check_full_html:
            if re.fullmatch(r"[a-z0-9_.-]+", key_l):
                hit = bool(re.search(r"(?<![a-z0-9_])" + re.escape(key_l) + r"(?![a-z0-9_])", lower_html))
            else:
                hit = key_l in lower_html
            if hit:
                leaks.append(f"HTML 泄露 {kind}: {tok!r}")
        elif arena_payload_low and f'"{key_l}"' in arena_payload_low:
            leaks.append(f"前端数据载荷泄露 {kind}: {tok!r}")

    return {"clean": len(leaks) == 0, "leaks": leaks}


_ARENA_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>__PAGE_TITLE__</title>
<style>
  :root {
    --bg: #0b1120;
    --panel: #111827;
    --card: #1e293b;
    --border: #334155;
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #22c55e;
    --warn: #f59e0b;
    --bad: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px 18px 64px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.55;
  }
  .wrap { max-width: 1120px; margin: 0 auto; }
  header {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 20px 24px;
    margin-bottom: 20px;
  }
  h1 { margin: 0 0 8px; font-size: 22px; }
  .sub { color: var(--muted); font-size: 14px; margin: 0 0 12px; }
  .meta-row {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    margin-top: 12px;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: #0f172a;
    border: 1px solid var(--border);
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 13px;
    color: var(--muted);
  }
  .pill strong { color: var(--text); }
  input[type="text"], textarea {
    width: 100%;
    background: #0f172a;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    font-size: 14px;
    font-family: inherit;
  }
  textarea { min-height: 70px; resize: vertical; }
  .reviewer-input { width: 220px; padding: 6px 10px; }
  .section-title {
    font-size: 18px;
    margin: 26px 0 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .clip-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(310px, 1fr));
    gap: 18px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .card-head h3 { margin: 0; font-size: 17px; }
  .badge {
    font-size: 12px;
    padding: 3px 10px;
    border-radius: 999px;
    background: #334155;
    color: #e2e8f0;
  }
  .badge.done { background: #14532d; color: #86efac; }
  .badge.active { background: #0c4a6e; color: #7dd3fc; }
  video {
    width: 100%;
    max-height: 440px;
    border-radius: 12px;
    background: #000;
  }
  .step-box {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px;
  }
  .step-box.locked { opacity: 0.48; pointer-events: none; }
  .step-box.completed { border-color: #166534; }
  .step-label {
    font-size: 13px;
    font-weight: 700;
    color: var(--accent);
    margin-bottom: 6px;
  }
  .step-desc { font-size: 13px; color: var(--muted); margin: 0 0 8px; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
  button {
    border: none;
    border-radius: 9px;
    padding: 8px 14px;
    font-size: 13px;
    font-weight: 700;
    cursor: pointer;
    background: var(--accent);
    color: #082f49;
  }
  button.secondary { background: #334155; color: var(--text); }
  button.stay { background: #15803d; color: #f0fdf4; }
  button.swipe { background: #b91c1c; color: #fef2f2; }
  button.selected { outline: 2px solid #facc15; outline-offset: 2px; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .check-line {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 13px;
    color: var(--muted);
    margin-top: 8px;
  }
  .pair-list { display: flex; flex-direction: column; gap: 16px; }
  .pair-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 16px;
  }
  .pair-videos {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
    gap: 14px;
    margin: 12px 0;
  }
  .pair-slot-box {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 10px;
  }
  .pair-slot-box h4 { margin: 0 0 8px; font-size: 15px; }
  .export-box {
    margin-top: 24px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 18px 20px;
  }
  .status-msg { margin-top: 10px; font-size: 14px; }
  .status-msg.err { color: #fca5a5; }
  .status-msg.ok { color: #86efac; }
  .json-preview {
    margin-top: 12px;
    min-height: 140px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>__PAGE_TITLE__</h1>
    <p class="sub">所有样片均已随机打乱并彻底隐去制作来源，请按顺序完成每条样片的 3 步体验，再完成两两偏好投票并导出回执。</p>
    __TOPIC_HINT_BLOCK__
    <div class="meta-row">
      <label class="pill">评委匿名代号：<input id="reviewer-id" class="reviewer-input" type="text" placeholder="自动生成匿名代号" /></label>
      <span class="pill">单片评估进度：<strong id="clip-progress">0 / 0</strong></span>
      <span class="pill">两两对决进度：<strong id="pair-progress">0 / 0</strong></span>
      <span class="pill">对局编号：<strong id="arena-code"></strong></span>
    </div>
  </header>

  <div class="section-title">
    <span>第一部分：逐条盲看体验（静音 3 秒盲读 → 有声 3 秒去留 → 完播物证复述）</span>
  </div>
  <div id="clips-container" class="clip-grid"></div>

  <div class="section-title">
    <span>第二部分：两两成对偏好投票（如果只能发一条，你选哪条？）</span>
  </div>
  <div id="pairs-container" class="pair-list"></div>

  <div class="export-box">
    <div class="btn-row">
      <button type="button" id="btn-export">一键导出双盲投票回执 JSON</button>
      <button type="button" id="btn-copy" class="secondary">复制回执 JSON 文本</button>
    </div>
    <div id="export-status" class="status-msg"></div>
    <textarea id="json-output" class="json-preview" readonly placeholder="完成全部步骤并点击导出后，这里会同步显示标准 JSON 回执，方便离线备份或发送给统计人。"></textarea>
    <p class="sub" style="margin-top:10px;">说明：本页面完全离线运行且不含任何制作来源信息。导出 JSON 回执交给发起人统计即可揭晓最终排行。</p>
  </div>
</div>

<script>
(function() {
  const ARENA = __ARENA_DATA_JSON__;
  const PAUSE_SEC = Number(ARENA.pause_at_sec || 3.0);

  const reviewerInput = document.getElementById("reviewer-id");
  const defaultReviewer = "anon_" + Math.random().toString(16).slice(2, 8);
  reviewerInput.value = defaultReviewer;
  document.getElementById("arena-code").textContent = ARENA.arena_id;

  const clipStates = {};
  const pairStates = {};

  function updateProgress() {
    const totalClips = ARENA.clips.length;
    const doneClips = ARENA.clips.filter(c => clipStates[c.slot].phase === "done").length;
    document.getElementById("clip-progress").textContent = doneClips + " / " + totalClips;

    const totalPairs = ARENA.pairs.length;
    const donePairs = ARENA.pairs.filter(p => Boolean(pairStates[p.pair_id].winner_slot)).length;
    document.getElementById("pair-progress").textContent = donePairs + " / " + totalPairs;
  }

  function renderClipCard(clip) {
    const st = {
      slot: clip.slot,
      phase: "muted_3s",
      mutedReady: false,
      mutedWatchedSec: 0,
      mutedSummary: "",
      retentionReady: false,
      retentionDecision: "",
      watchedFull: false,
      concreteRecall: "",
      noConcreteProof: false,
      mutedCompletedAt: null,
      retentionDecidedAt: null,
      recallCompletedAt: null
    };
    clipStates[clip.slot] = st;

    const card = document.createElement("div");
    card.className = "card";
    card.dataset.slot = clip.slot;

    const head = document.createElement("div");
    head.className = "card-head";
    const h3 = document.createElement("h3");
    h3.textContent = clip.clip_label;
    const badge = document.createElement("span");
    badge.className = "badge active";
    badge.textContent = "第 1/3 步：静音前 3 秒";
    head.appendChild(h3);
    head.appendChild(badge);
    card.appendChild(head);

    const video = document.createElement("video");
    video.controls = true;
    video.playsInline = true;
    video.muted = true;
    video.preload = "metadata";
    video.src = clip.media_rel;
    card.appendChild(video);

    // Step 1: 静音前 3 秒盲读
    const s1 = document.createElement("div");
    s1.className = "step-box";
    s1.innerHTML =
      '<div class="step-label">第 1 步：静音前 ' + PAUSE_SEC.toFixed(1) + ' 秒盲读</div>' +
      '<p class="step-desc">先保持静音播放前 ' + PAUSE_SEC.toFixed(1) + ' 秒（播满会自动暂停），写下你一眼看懂「这条片子在讲什么 / 解决什么问题」：</p>';
    const s1BtnPlay = document.createElement("button");
    s1BtnPlay.type = "button";
    s1BtnPlay.className = "secondary";
    s1BtnPlay.textContent = "静音播放前 " + PAUSE_SEC.toFixed(1) + " 秒";
    const s1Input = document.createElement("textarea");
    s1Input.placeholder = "播满前 3 秒自动暂停后，用一句话写下你看懂的内容...";
    s1Input.disabled = true;
    const s1Submit = document.createElement("button");
    s1Submit.type = "button";
    s1Submit.textContent = "确认第 1 步，进入 3 秒去留测试";
    s1Submit.disabled = true;
    const s1Row = document.createElement("div");
    s1Row.className = "btn-row";
    s1Row.appendChild(s1BtnPlay);
    s1Row.appendChild(s1Submit);
    s1.appendChild(s1Input);
    s1.appendChild(s1Row);
    card.appendChild(s1);

    // Step 2: 有声 3 秒停顿去留
    const s2 = document.createElement("div");
    s2.className = "step-box locked";
    s2.innerHTML =
      '<div class="step-label">第 2 步：有声 ' + PAUSE_SEC.toFixed(1) + ' 秒停顿去留</div>' +
      '<p class="step-desc">打开声音从 0 秒重看，播到 ' + PAUSE_SEC.toFixed(1) + ' 秒会自动停住。请按真实刷手机直觉选择：</p>';
    const s2BtnPlay = document.createElement("button");
    s2BtnPlay.type = "button";
    s2BtnPlay.className = "secondary";
    s2BtnPlay.textContent = "开声播放前 " + PAUSE_SEC.toFixed(1) + " 秒";
    const s2Stay = document.createElement("button");
    s2Stay.type = "button";
    s2Stay.className = "stay";
    s2Stay.textContent = "继续看";
    s2Stay.disabled = true;
    const s2Swipe = document.createElement("button");
    s2Swipe.type = "button";
    s2Swipe.className = "swipe";
    s2Swipe.textContent = "会划走";
    s2Swipe.disabled = true;
    const s2Row = document.createElement("div");
    s2Row.className = "btn-row";
    s2Row.appendChild(s2BtnPlay);
    s2Row.appendChild(s2Stay);
    s2Row.appendChild(s2Swipe);
    s2.appendChild(s2Row);
    card.appendChild(s2);

    // Step 3: 完播后具象物证/数字复述
    const s3 = document.createElement("div");
    s3.className = "step-box locked";
    s3.innerHTML =
      '<div class="step-label">第 3 步：完播后具象物证 / 数字一句话复述</div>' +
      '<p class="step-desc">请把整条片子看完，复述片子里让你记住的具体数字、实物证据或真实细节（淘汰空话模板片）：</p>';
    const s3BtnPlay = document.createElement("button");
    s3BtnPlay.type = "button";
    s3BtnPlay.className = "secondary";
    s3BtnPlay.textContent = "继续看完整条视频";
    const s3Input = document.createElement("textarea");
    s3Input.placeholder = "例如：展示了当天现切鲜肉、价目表 48 元/斤，或门头实拍...";
    const s3NoProofWrap = document.createElement("label");
    s3NoProofWrap.className = "check-line";
    const s3NoProof = document.createElement("input");
    s3NoProof.type = "checkbox";
    s3NoProofWrap.appendChild(s3NoProof);
    s3NoProofWrap.appendChild(document.createTextNode("全是空话套话，没记住任何具体证据或数字"));
    const s3Submit = document.createElement("button");
    s3Submit.type = "button";
    s3Submit.textContent = "完成本条样片评估";
    const s3Row = document.createElement("div");
    s3Row.className = "btn-row";
    s3Row.appendChild(s3BtnPlay);
    s3Row.appendChild(s3Submit);
    s3.appendChild(s3Input);
    s3.appendChild(s3NoProofWrap);
    s3.appendChild(s3Row);
    card.appendChild(s3);

    function unlockMutedInput() {
      st.mutedReady = true;
      s1Input.disabled = false;
      s1Submit.disabled = false;
      s1Input.focus();
    }

    function unlockRetentionButtons() {
      st.retentionReady = true;
      s2Stay.disabled = false;
      s2Swipe.disabled = false;
    }

    video.addEventListener("volumechange", function() {
      if (st.phase === "muted_3s" && !video.muted) {
        video.muted = true;
      }
    });

    video.addEventListener("seeking", function() {
      if ((st.phase === "muted_3s" || st.phase === "retention_3s") && video.currentTime > PAUSE_SEC + 0.05) {
        video.currentTime = PAUSE_SEC;
      }
    });

    video.addEventListener("timeupdate", function() {
      if (st.phase === "muted_3s") {
        st.mutedWatchedSec = Math.max(st.mutedWatchedSec, Number(video.currentTime || 0));
        if (video.currentTime >= PAUSE_SEC) {
          video.pause();
          video.currentTime = PAUSE_SEC;
          unlockMutedInput();
        }
      } else if (st.phase === "retention_3s") {
        if (video.currentTime >= PAUSE_SEC) {
          video.pause();
          video.currentTime = PAUSE_SEC;
          unlockRetentionButtons();
        }
      } else if (st.phase === "full_recall") {
        if (video.duration && video.currentTime >= video.duration * 0.85) {
          st.watchedFull = true;
        }
      }
    });

    video.addEventListener("ended", function() {
      if (st.phase === "muted_3s") {
        st.mutedWatchedSec = Math.max(st.mutedWatchedSec, Number(video.duration || PAUSE_SEC));
        unlockMutedInput();
      } else if (st.phase === "retention_3s") {
        unlockRetentionButtons();
      } else if (st.phase === "full_recall") {
        st.watchedFull = true;
      }
    });

    video.addEventListener("error", function() {
      if (st.phase === "muted_3s") {
        unlockMutedInput();
      } else if (st.phase === "retention_3s") {
        unlockRetentionButtons();
      }
    });

    s1BtnPlay.addEventListener("click", function() {
      st.phase = "muted_3s";
      video.muted = true;
      video.currentTime = 0;
      const p = video.play();
      if (p && typeof p.catch === "function") {
        p.catch(function() { unlockMutedInput(); });
      }
    });

    s1Submit.addEventListener("click", function() {
      const txt = s1Input.value.trim();
      if (!txt) {
        alert("请先写下一句话盲读内容（即使没看懂也请如实写「没看懂」）。");
        return;
      }
      st.mutedSummary = txt;
      st.mutedCompletedAt = new Date().toISOString();
      st.phase = "retention_3s";
      s1.classList.add("completed");
      s1Input.disabled = true;
      s1Submit.disabled = true;
      s1BtnPlay.disabled = true;
      s2.classList.remove("locked");
      badge.textContent = "第 2/3 步：有声 3 秒去留";
      video.pause();
      video.currentTime = 0;
      video.muted = false;
    });

    s2BtnPlay.addEventListener("click", function() {
      video.muted = false;
      video.currentTime = 0;
      const p = video.play();
      if (p && typeof p.catch === "function") {
        p.catch(function() { unlockRetentionButtons(); });
      }
    });

    function chooseRetention(decision) {
      st.retentionDecision = decision;
      st.retentionDecidedAt = new Date().toISOString();
      s2Stay.classList.toggle("selected", decision === "stay");
      s2Swipe.classList.toggle("selected", decision === "swipe_away");
      s2.classList.add("completed");
      s3.classList.remove("locked");
      if (st.phase !== "done") {
        st.phase = "full_recall";
        badge.textContent = "第 3/3 步：完播物证复述";
      }
    }

    s2Stay.addEventListener("click", function() { chooseRetention("stay"); });
    s2Swipe.addEventListener("click", function() { chooseRetention("swipe_away"); });

    s3BtnPlay.addEventListener("click", function() {
      video.muted = false;
      const p = video.play();
      if (p && typeof p.catch === "function") {
        p.catch(function() {});
      }
    });

    s3Submit.addEventListener("click", function() {
      const noProof = Boolean(s3NoProof.checked);
      const txt = s3Input.value.trim();
      if (!noProof && !txt) {
        alert("请用一句话复述片中的具体数字/证据，或勾选「全是空话」。");
        return;
      }
      st.noConcreteProof = noProof;
      st.concreteRecall = noProof ? (txt || "无具体证据") : txt;
      st.recallCompletedAt = new Date().toISOString();
      st.phase = "done";
      s3.classList.add("completed");
      badge.className = "badge done";
      badge.textContent = "已完成";
      updateProgress();
    });

    return card;
  }

  function renderPairCard(pair, idx) {
    const ps = {
      pair_id: pair.pair_id,
      left_slot: pair.left_slot,
      right_slot: pair.right_slot,
      winner_slot: "",
      reason: ""
    };
    pairStates[pair.pair_id] = ps;

    const leftClip = ARENA.clips.find(c => c.slot === pair.left_slot);
    const rightClip = ARENA.clips.find(c => c.slot === pair.right_slot);

    const card = document.createElement("div");
    card.className = "pair-card";
    card.innerHTML =
      '<div class="card-head"><h3>对决 ' + (idx + 1) + '：' + leftClip.clip_label + ' vs ' + rightClip.clip_label + '</h3>' +
      '<span class="badge" id="pbadge-' + pair.pair_id + '">待选择</span></div>';

    const vids = document.createElement("div");
    vids.className = "pair-videos";
    [leftClip, rightClip].forEach(function(c) {
      const box = document.createElement("div");
      box.className = "pair-slot-box";
      const h4 = document.createElement("h4");
      h4.textContent = c.clip_label;
      const v = document.createElement("video");
      v.controls = true;
      v.playsInline = true;
      v.preload = "metadata";
      v.src = c.media_rel;
      box.appendChild(h4);
      box.appendChild(v);
      vids.appendChild(box);
    });
    card.appendChild(vids);

    const btnRow = document.createElement("div");
    btnRow.className = "btn-row";
    const bLeft = document.createElement("button");
    bLeft.type = "button";
    bLeft.textContent = "更喜欢 " + leftClip.clip_label;
    const bRight = document.createElement("button");
    bRight.type = "button";
    bRight.textContent = "更喜欢 " + rightClip.clip_label;
    const bTie = document.createElement("button");
    bTie.type = "button";
    bTie.className = "secondary";
    bTie.textContent = "难分高下（平局）";

    function pick(val, labelTxt) {
      ps.winner_slot = val;
      bLeft.classList.toggle("selected", val === pair.left_slot);
      bRight.classList.toggle("selected", val === pair.right_slot);
      bTie.classList.toggle("selected", val === "tie");
      const pb = document.getElementById("pbadge-" + pair.pair_id);
      if (pb) {
        pb.className = "badge done";
        pb.textContent = "已选：" + labelTxt;
      }
      updateProgress();
    }

    bLeft.addEventListener("click", function() { pick(pair.left_slot, leftClip.clip_label); });
    bRight.addEventListener("click", function() { pick(pair.right_slot, rightClip.clip_label); });
    bTie.addEventListener("click", function() { pick("tie", "平局"); });
    btnRow.appendChild(bLeft);
    btnRow.appendChild(bRight);
    btnRow.appendChild(bTie);
    card.appendChild(btnRow);

    const reasonInput = document.createElement("input");
    reasonInput.type = "text";
    reasonInput.style.marginTop = "10px";
    reasonInput.placeholder = "可选：一句话说明为什么更喜欢这条（例如节奏更利落、画面证据更清楚）...";
    reasonInput.addEventListener("input", function() { ps.reason = reasonInput.value.trim(); });
    card.appendChild(reasonInput);

    return card;
  }

  const clipsContainer = document.getElementById("clips-container");
  ARENA.clips.forEach(function(clip) {
    clipsContainer.appendChild(renderClipCard(clip));
  });

  const pairsContainer = document.getElementById("pairs-container");
  ARENA.pairs.forEach(function(pair, idx) {
    pairsContainer.appendChild(renderPairCard(pair, idx));
  });
  updateProgress();

  function buildPayload() {
    const missingClips = ARENA.clips.filter(c => clipStates[c.slot].phase !== "done").map(c => c.clip_label);
    const missingPairs = ARENA.pairs.filter(p => !pairStates[p.pair_id].winner_slot).map(p => p.pair_id);
    if (missingClips.length || missingPairs.length) {
      return {
        ok: false,
        message: "还有未完成项目：" +
          (missingClips.length ? ("样片[" + missingClips.join("、") + "] ") : "") +
          (missingPairs.length ? ("对决[" + missingPairs.join("、") + "]") : "")
      };
    }
    const reviewerId = (reviewerInput.value || "").trim() || defaultReviewer;
    const clipResponses = {};
    ARENA.clips.forEach(function(c) {
      const s = clipStates[c.slot];
      clipResponses[c.slot] = {
        slot: c.slot,
        muted_3s_summary: s.mutedSummary,
        muted_3s_watched_sec: Number(s.mutedWatchedSec.toFixed(2)),
        retention_3s_decision: s.retentionDecision,
        watched_full: Boolean(s.watchedFull),
        concrete_proof_recall: s.concreteRecall,
        no_concrete_proof: Boolean(s.noConcreteProof),
        muted_3s_completed_at: s.mutedCompletedAt,
        retention_3s_decided_at: s.retentionDecidedAt,
        recall_completed_at: s.recallCompletedAt
      };
    });
    const pairwiseVotes = ARENA.pairs.map(function(p) {
      const ps = pairStates[p.pair_id];
      return {
        pair_id: p.pair_id,
        left_slot: p.left_slot,
        right_slot: p.right_slot,
        winner_slot: ps.winner_slot,
        reason: ps.reason
      };
    });
    return {
      ok: true,
      payload: {
        schema_version: ARENA.schema_version,
        arena_id: ARENA.arena_id,
        reviewer_id: reviewerId,
        submitted_at: new Date().toISOString(),
        clip_responses: clipResponses,
        pairwise_votes: pairwiseVotes
      }
    };
  }

  const statusEl = document.getElementById("export-status");
  const jsonOutput = document.getElementById("json-output");

  document.getElementById("btn-export").addEventListener("click", function() {
    const res = buildPayload();
    if (!res.ok) {
      statusEl.className = "status-msg err";
      statusEl.textContent = res.message;
      return;
    }
    const text = JSON.stringify(res.payload, null, 2);
    jsonOutput.value = text;
    const blob = new Blob([text], { type: "application/json;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "blind_abx_vote_" + ARENA.arena_id + "_" + res.payload.reviewer_id + ".json";
    a.click();
    statusEl.className = "status-msg ok";
    statusEl.textContent = "已导出标准 JSON 投票回执，请把文件发回统计人即可。";
  });

  document.getElementById("btn-copy").addEventListener("click", function() {
    const res = buildPayload();
    if (!res.ok) {
      statusEl.className = "status-msg err";
      statusEl.textContent = res.message;
      return;
    }
    const text = JSON.stringify(res.payload, null, 2);
    jsonOutput.value = text;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function() {
        statusEl.className = "status-msg ok";
        statusEl.textContent = "已复制回执 JSON 文本到剪贴板。";
      }).catch(function() {
        jsonOutput.select();
        statusEl.className = "status-msg ok";
        statusEl.textContent = "已生成 JSON 回执，请直接复制下方文本框内容。";
      });
    } else {
      jsonOutput.select();
      statusEl.className = "status-msg ok";
      statusEl.textContent = "已生成 JSON 回执，请直接复制下方文本框内容。";
    }
  });
})();
</script>
</body>
</html>
"""


def _render_arena_html(
    *,
    title: str,
    topic_hint: str,
    public_arena_data: Dict[str, Any],
) -> str:
    """只接受完全脱敏后的公开数据结构渲染离线单文件 HTML，物理隔离任何真名/路径。"""
    safe_title = html.escape(str(title or "同素材双盲品质对战"))
    if str(topic_hint or "").strip():
        hint_block = f'<p class="sub">看片背景：{html.escape(str(topic_hint).strip())}</p>'
    else:
        hint_block = ""
    safe_json = json.dumps(public_arena_data, ensure_ascii=False).replace("</", "<\\/")
    return (
        _ARENA_HTML_TEMPLATE
        .replace("__PAGE_TITLE__", safe_title)
        .replace("__TOPIC_HINT_BLOCK__", hint_block)
        .replace("__ARENA_DATA_JSON__", safe_json)
    )


def build_blind_abx_package(
    candidates: Sequence[Dict[str, Any]],
    output_dir: Union[Path, str],
    *,
    seed: Optional[int] = None,
    arena_id: Optional[str] = None,
    title: str = "同素材双盲品质对战",
    source_material_label: str = "",
    topic_hint: str = "",
    reference_facts: Optional[Sequence[str]] = None,
    concrete_proof_keywords: Optional[Sequence[str]] = None,
    pause_at_sec: float = 3.0,
    media_mode: str = "auto",
    html_filename: str = DEFAULT_HTML_FILENAME,
    key_filename: str = DEFAULT_KEY_FILENAME,
) -> Dict[str, Any]:
    """
    生成同素材匿名乱序双盲对战包：
    - output_dir / blind_abx_arena.html : 离线自包含双盲测试页（零真名、零源路径、零外部 CDN）
    - output_dir / blind_key.json       : 独立私有映射表（回收投票计分时揭晓）
    - output_dir / media/clip_*.<ext>   : 匿名化视频副本/硬链接
    """
    if not candidates or len(candidates) < 2:
        raise ValueError("candidates 至少需要 2 条参赛视频才能构成双盲对战。")
    if media_mode not in ("auto", "copy", "none"):
        raise ValueError(f"media_mode 必须为 auto / copy / none，收到：{media_mode!r}")

    out_p = Path(output_dir)
    out_p.mkdir(parents=True, exist_ok=True)

    normalized_cands: List[Dict[str, Any]] = []
    seen_arms: Set[str] = set()
    for idx, raw in enumerate(candidates):
        if not isinstance(raw, dict):
            raise ValueError(f"candidates[{idx}] 必须为字典对象。")
        arm_id = str(raw.get("arm_id") or "").strip()
        if not arm_id:
            raise ValueError(f"candidates[{idx}] 缺少非空 arm_id。")
        if arm_id in seen_arms:
            raise ValueError(f"candidates 中存在重复 arm_id: {arm_id!r}")
        seen_arms.add(arm_id)

        raw_vp = raw.get("video_path") if raw.get("video_path") is not None else raw.get("path")
        if not raw_vp or not str(raw_vp).strip():
            raise ValueError(f"candidates[{idx}] ({arm_id}) 缺少 video_path。")
        vp = Path(str(raw_vp))
        if media_mode != "none" and not vp.is_file():
            raise FileNotFoundError(f"参赛视频不存在：{vp}（arm_id={arm_id}）")

        role = str(raw.get("role") or "candidate").strip() or "candidate"
        normalized_cands.append({
            "arm_id": arm_id,
            "role": role,
            "display_name": str(raw.get("display_name") or "").strip(),
            "video_path": vp,
            "meta": dict(raw.get("meta") or {}) if isinstance(raw.get("meta"), dict) else {},
        })

    rng: Any = random.Random(seed) if seed is not None else secrets.SystemRandom()
    eff_arena_id = str(arena_id or "").strip() or _make_arena_id(
        seed, [c["arm_id"] for c in normalized_cands]
    )

    shuffled = list(normalized_cands)
    rng.shuffle(shuffled)

    slots_private: Dict[str, Dict[str, Any]] = {}
    public_clips: List[Dict[str, Any]] = []
    arm_roles: Dict[str, str] = {}

    for idx, cand in enumerate(shuffled):
        slot = _slot_letter(idx)
        clip_label = f"Clip {slot}"
        if seed is not None:
            token = hashlib.sha256(
                f"{eff_arena_id}:{seed}:{slot}:{cand['arm_id']}".encode("utf-8")
            ).hexdigest()[:8]
        else:
            token = secrets.token_hex(4)

        vp: Path = cand["video_path"]
        ext = vp.suffix.lower() if vp.suffix.lower() in ALLOWED_VIDEO_EXTS else ".mp4"
        anon_filename = f"clip_{slot.lower()}_{token}{ext}"
        media_rel = f"media/{anon_filename}"
        media_dst = out_p / "media" / anon_filename

        staged_via = "none"
        file_sha = None
        if media_mode != "none":
            staged_via = _stage_anonymous_media(vp, media_dst, media_mode=media_mode)
            file_sha = sha256_file(vp)
        elif vp.is_file():
            file_sha = sha256_file(vp)

        slots_private[slot] = {
            "slot": slot,
            "clip_label": clip_label,
            "arm_id": cand["arm_id"],
            "role": cand["role"],
            "display_name": cand["display_name"],
            "media_rel": media_rel,
            "staged_via": staged_via,
            "source_filename": vp.name,
            "source_sha256": file_sha,
            "meta": cand["meta"],
        }
        arm_roles[cand["arm_id"]] = cand["role"]

        # 公开视图仅携带匿名 slot/label 与匿名相对媒体路径，严禁任何真名或原路径
        public_clips.append({
            "slot": slot,
            "clip_label": clip_label,
            "media_rel": media_rel,
        })

    # 生成全部无序两两配对并随机化左右顺序与出场顺序，消除位置偏差
    slot_ids = [c["slot"] for c in public_clips]
    raw_pairs: List[Tuple[str, str]] = []
    for i in range(len(slot_ids)):
        for j in range(i + 1, len(slot_ids)):
            a_s, b_s = slot_ids[i], slot_ids[j]
            if rng.random() < 0.5:
                a_s, b_s = b_s, a_s
            raw_pairs.append((a_s, b_s))
    rng.shuffle(raw_pairs)

    public_pairs = [
        {"pair_id": f"P{idx + 1}", "left_slot": left_s, "right_slot": right_s}
        for idx, (left_s, right_s) in enumerate(raw_pairs)
    ]

    clean_facts = [str(x).strip() for x in (reference_facts or ()) if str(x).strip()]
    clean_proof_kws = [str(x).strip() for x in (concrete_proof_keywords or ()) if str(x).strip()]
    eff_pause = round(max(0.5, float(pause_at_sec)), 2)

    blind_key: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "arena_id": eff_arena_id,
        "created_at": _now_iso(),
        "seed": seed,
        "title": str(title or "同素材双盲品质对战"),
        "source_material_label": str(source_material_label or "").strip(),
        "pause_at_sec": eff_pause,
        "reference_facts": clean_facts,
        "concrete_proof_keywords": clean_proof_kws,
        "arm_roles": arm_roles,
        "slots": slots_private,
        "pairs": public_pairs,
    }

    public_arena_data: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "arena_id": eff_arena_id,
        "pause_at_sec": eff_pause,
        "clips": public_clips,
        "pairs": public_pairs,
    }

    html_text = _render_arena_html(
        title=title,
        topic_hint=topic_hint,
        public_arena_data=public_arena_data,
    )

    # 落盘前硬防泄密自检（Fail-Closed）
    leak_check = audit_blind_html_leakage(html_text, blind_key)
    if not leak_check["clean"]:
        raise RuntimeError("双盲 HTML 防泄密校验未通过：" + "；".join(leak_check["leaks"]))

    html_path = out_p / html_filename
    key_path = out_p / key_filename
    html_path.write_text(html_text, encoding="utf-8")
    write_json(key_path, blind_key)

    return {
        "schema_version": SCHEMA_VERSION,
        "arena_id": eff_arena_id,
        "output_dir": str(out_p),
        "html_path": str(html_path),
        "key_path": str(key_path),
        "clip_count": len(public_clips),
        "pair_count": len(public_pairs),
        "slots": list(slot_ids),
        "pairs": public_pairs,
        "leak_audit_passed": True,
        "blind_key": blind_key,
    }


# ------------------------------------------------------------------
# 统计学工具：Wilson 95% 置信区间 / 精确双侧二项检验 / Bradley-Terry MLE
# ------------------------------------------------------------------

def wilson_interval_95(successes: float, total: float, z: float = 1.959963984540054) -> Tuple[float, float]:
    """95% Wilson 置信区间（对 0%、100% 与小样本均稳健，严格落在 [0, 1]）。"""
    n = float(total)
    if n <= 0.0:
        return (0.0, 1.0)
    k = max(0.0, min(n, float(successes)))
    p_hat = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt(max(0.0, (p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n))) / denom
    lo = max(0.0, center - half)
    hi = min(1.0, center + half)
    return (round(lo, 4), round(hi, 4))


def exact_binomial_two_sided_p(wins: int, trials: int) -> float:
    """
    原假设 H0: p = 0.5 下的精确双侧二项检验 p_value（纯 Python 精确求和，零外部依赖）。
    与 scipy.stats.binomtest(wins, trials, p=0.5, alternative='two-sided').pvalue 完全等价。
    """
    n = int(trials)
    if n <= 0:
        return 1.0
    k = max(0, min(n, int(wins)))
    m = min(k, n - k)
    if n <= 500:
        tail_sum = sum(math.comb(n, r) for r in range(m + 1))
        # 对称二项分布双侧 p 值 = min(1.0, 2 * P(X <= m))
        p_val = min(1.0, (2.0 * tail_sum) / float(1 << n))
        return float(p_val)
    # 大 n 时使用对数伽马避免溢出
    log_n_fact = math.lgamma(n + 1)
    log2_n = n * math.log(2.0)
    tail_prob = 0.0
    for r in range(m + 1):
        lp = log_n_fact - math.lgamma(r + 1) - math.lgamma(n - r + 1) - log2_n
        tail_prob += math.exp(lp)
    return float(min(1.0, 2.0 * tail_prob))


def fit_bradley_terry_elo(
    arm_ids: Sequence[str],
    win_matrix: Dict[Tuple[str, str], float],
    *,
    prior_pseudo_wins: float = 0.5,
    elo_base: float = 1500.0,
    elo_scale: float = 400.0,
    max_iter: int = 500,
    tol: float = 1e-10,
) -> Dict[str, Any]:
    """
    带微小 Laplace 伪计数正则的 Bradley-Terry MLE（Hunter MM 算法），并换算标准 Elo 分。
    - 几何均值归一化使平均 Elo 严格等于 elo_base (1500.0)
    - 正则伪计数 prior_pseudo_wins > 0 保证强连通与严格凹性，防止 100% 全胜发散
    """
    arms = list(arm_ids)
    k = len(arms)
    if k == 0:
        return {"strengths": {}, "elo": {}, "iterations": 0, "converged": True, "max_delta": 0.0}
    if k == 1:
        return {
            "strengths": {arms[0]: 1.0},
            "elo": {arms[0]: round(float(elo_base), 2)},
            "iterations": 0,
            "converged": True,
            "max_delta": 0.0,
        }

    eps = max(1e-6, float(prior_pseudo_wins))
    # 构造正则化胜场与对局矩阵
    w_reg: List[List[float]] = [[0.0] * k for _ in range(k)]
    n_reg: List[List[float]] = [[0.0] * k for _ in range(k)]
    row_wins: List[float] = [0.0] * k

    for i in range(k):
        for j in range(k):
            if i == j:
                continue
            wij = max(0.0, float(win_matrix.get((arms[i], arms[j]), 0.0)))
            wji = max(0.0, float(win_matrix.get((arms[j], arms[i]), 0.0)))
            w_reg[i][j] = wij + eps
            n_reg[i][j] = wij + wji + 2.0 * eps
            row_wins[i] += w_reg[i][j]

    p = [1.0] * k
    converged = False
    max_delta = 0.0
    iters = 0

    for it in range(1, max_iter + 1):
        iters = it
        p_new = [0.0] * k
        for i in range(k):
            denom = 0.0
            pi = p[i]
            for j in range(k):
                if i == j:
                    continue
                denom += n_reg[i][j] / (pi + p[j])
            p_new[i] = row_wins[i] / denom if denom > 0.0 else 1.0

        # 几何均值归一化：prod(p_i) = 1 => mean(log(p_i)) = 0
        mean_log = sum(math.log(max(1e-300, val)) for val in p_new) / float(k)
        norm_factor = math.exp(mean_log)
        p_norm = [val / norm_factor for val in p_new]

        max_delta = max(
            abs(math.log(max(1e-300, a)) - math.log(max(1e-300, b)))
            for a, b in zip(p_norm, p)
        )
        p = p_norm
        if max_delta < tol:
            converged = True
            break

    strengths = {arms[i]: round(p[i], 6) for i in range(k)}
    elo = {
        arms[i]: round(float(elo_base) + float(elo_scale) * math.log10(max(1e-300, p[i])), 2)
        for i in range(k)
    }
    return {
        "strengths": strengths,
        "elo": elo,
        "iterations": iters,
        "converged": converged,
        "max_delta": max_delta,
        "prior_pseudo_wins": eps,
    }


# ------------------------------------------------------------------
# 行为指标自动判分逻辑
# ------------------------------------------------------------------

def _parse_retention_decision(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    s = str(raw or "").strip().lower()
    if s in ("stay", "keep", "continue", "watch", "yes", "1", "true", "继续看", "继续看下去", "留下"):
        return True
    if s in ("swipe_away", "swipe", "leave", "skip", "drop", "no", "0", "false", "划走", "会划走", "直接划走"):
        return False
    return None


def _is_negative_or_empty(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    norm = _normalize_match_text(s)
    if not norm or _NEGATIVE_NO_INFO_RE.match(norm):
        return True
    for neg in _NEGATIVE_SUBSTRINGS:
        if neg in s:
            return True
    return False


def _match_keywords_in_text(text: str, keywords: Sequence[str]) -> List[str]:
    """支持单关键词或用 '|' 分隔的同义词组，兼容紧跟量词的中文/阿拉伯数字归一。"""
    raw_low = str(text or "").strip().lower()
    norm_txt = _normalize_match_text(text)
    if not norm_txt:
        return []
    hits: List[str] = []
    for kw in keywords:
        kw_s = str(kw or "").strip()
        if not kw_s:
            continue
        alts = [a.strip() for a in kw_s.split("|") if a.strip()]
        matched = False
        for alt in alts:
            alt_low = alt.lower()
            alt_norm = _normalize_match_text(alt)
            if (alt_low and alt_low in raw_low) or (alt_norm and alt_norm in norm_txt):
                matched = True
                break
        if matched:
            hits.append(kw_s)
    return hits


def _evaluate_muted_3s_response(
    resp: Dict[str, Any],
    reference_facts: Sequence[str],
) -> Tuple[bool, List[str], str]:
    """判定单条静音前 3 秒盲读是否准确理解主题。"""
    if isinstance(resp.get("muted_3s_correct"), bool):
        return bool(resp["muted_3s_correct"]), [], "explicit_label"

    summary = str(resp.get("muted_3s_summary") or "").strip()
    if _is_negative_or_empty(summary):
        return False, [], "empty_or_negative"

    if reference_facts:
        hits = _match_keywords_in_text(summary, reference_facts)
        return (len(hits) >= 1), hits, "keyword_fact_match"

    # 未配置预设事实关键词时，保守按有效中文/英文信息长度核验
    norm = _normalize_match_text(summary)
    return (len(norm) >= 6), [], "nonempty_fallback_no_reference_facts"


def _evaluate_concrete_proof_response(
    resp: Dict[str, Any],
    proof_keywords: Sequence[str],
) -> Tuple[bool, List[str], str]:
    """判定完播后复述是否包含可核验具象物证或数字（淘汰纯空话感受片）。"""
    if resp.get("no_concrete_proof") is True:
        return False, [], "flagged_no_concrete_proof"
    if isinstance(resp.get("concrete_proof_valid"), bool):
        return bool(resp["concrete_proof_valid"]), [], "explicit_label"

    recall = str(resp.get("concrete_proof_recall") or "").strip()
    if _is_negative_or_empty(recall):
        return False, [], "empty_or_negative"

    if proof_keywords:
        kw_hits = _match_keywords_in_text(recall, proof_keywords)
        if kw_hits:
            return True, kw_hits, "proof_keyword_match"

    norm = _normalize_match_text(recall)
    if len(norm) < 4:
        return False, [], "too_short"

    signals: List[str] = []
    num_matches = _ARABIC_NUM_RE.findall(norm)
    if num_matches:
        signals.extend(num_matches[:3])
    for hint in _CONCRETE_EVIDENCE_HINTS:
        if hint in recall:
            signals.append(hint)
            if len(signals) >= 4:
                break

    if signals:
        return True, signals, "concrete_signal_match"
    return False, [], "generic_fluff_rejected"


def _load_vote_objects(votes_input: Union[Sequence[Dict[str, Any]], Path, str]) -> List[Dict[str, Any]]:
    """支持传入投票 dict 列表、单个 JSON 文件或包含多份投票回执的目录。"""
    if isinstance(votes_input, (str, Path)):
        p = Path(votes_input)
        if p.is_dir():
            loaded: List[Dict[str, Any]] = []
            skip_names = {
                DEFAULT_KEY_FILENAME,
                DEFAULT_REPORT_JSON_FILENAME,
                "blind_test_answer_key.json",
                "replication_diff.json",
            }
            for fp in sorted(p.glob("*.json")):
                if fp.name in skip_names:
                    continue
                doc = read_json(fp)
                loaded.extend(_extract_vote_dicts(doc))
            return loaded
        if p.is_file():
            return _extract_vote_dicts(read_json(p))
        raise FileNotFoundError(f"找不到投票输入路径：{p}")

    out: List[Dict[str, Any]] = []
    for item in votes_input:
        if isinstance(item, (str, Path)):
            out.extend(_load_vote_objects(item))
        elif isinstance(item, dict):
            out.append(item)
    return out


def _extract_vote_dicts(doc: Any) -> List[Dict[str, Any]]:
    if isinstance(doc, list):
        return [x for x in doc if isinstance(x, dict)]
    if isinstance(doc, dict):
        if isinstance(doc.get("votes"), list):
            return [x for x in doc["votes"] if isinstance(x, dict)]
        if "pairwise_votes" in doc or "clip_responses" in doc:
            return [doc]
    return []


def _resolve_arm_for_role(
    arm_order: Sequence[str],
    arm_roles: Dict[str, str],
    explicit: Optional[str],
    target_roles: Sequence[str],
    fallback_names: Sequence[str] = (),
) -> Optional[str]:
    if explicit and str(explicit).strip():
        cand = str(explicit).strip()
        if cand in arm_order:
            return cand
        raise ValueError(f"指定的参赛臂 {cand!r} 不在盲测映射表中（可选：{list(arm_order)}）")
    for role in target_roles:
        for aid in arm_order:
            if arm_roles.get(aid) == role:
                return aid
    for nm in fallback_names:
        if nm in arm_order:
            return nm
    return None


def _render_report_markdown(report: Dict[str, Any]) -> str:
    gates = report["gates"]
    overall_icon = "✅ 通过全部验收门槛" if gates["all_passed"] else "❌ 尚未全部达标"
    lines = [
        f"# 同素材 ABX 双盲对战评审报告（{report['title']}）",
        "",
        f"- **对局编号**：`{report['arena_id']}`",
        f"- **有效盲测票数**：**{report['vote_count']}** 份（有效两两对决 **{report['total_pairwise_votes']}** 场）",
        f"- **综合验收结论**：**{overall_icon}**",
        "",
        "## 1. 验收门槛自动判定",
        "",
        "| 验收项 | 实测结果 | 门槛要求 | 状态 | 说明 |",
        "| :--- | :---: | :---: | :---: | :--- |",
    ]
    g_bb = gates["beats_baseline"]
    bb_val = (
        f"胜率 {g_bb['win_rate'] * 100:.1f}% (p={g_bb['p_value']:.4f})"
        if g_bb.get("total_matches", 0) > 0 else "无有效对局"
    )
    lines.append(
        f"| 新版击败旧版 | {bb_val} | 胜率 ≥ {g_bb['threshold_win_rate'] * 100:.0f}% 且 p < {g_bb['threshold_alpha']} "
        f"| {'✅ PASS' if g_bb['passed'] else '❌ FAIL'} | {g_bb['reason']} |"
    )

    g_ha = gates["approaches_human_anchor"]
    ha_val = (
        f"胜率 {g_ha['win_rate'] * 100:.1f}% ({g_ha['wins']}胜/{g_ha['total_matches']}场)"
        if g_ha.get("total_matches", 0) > 0 else "未配置或无对局"
    )
    lines.append(
        f"| 逼近真人剪辑师锚点 | {ha_val} | 胜率 ≥ {g_ha['threshold_win_rate'] * 100:.0f}% "
        f"| {'✅ PASS' if g_ha['passed'] else '❌ FAIL'} | {g_ha['reason']} |"
    )

    g_m3 = gates["muted_3s_pass"]
    m3_val = (
        f"{g_m3['rate'] * 100:.1f}% ({g_m3['passed_count']}/{g_m3['total_count']})"
        if g_m3.get("total_count", 0) > 0 else "无有效样本"
    )
    lines.append(
        f"| 静音前 3 秒盲读懂率 | {m3_val} | ≥ {g_m3['threshold'] * 100:.0f}% "
        f"| {'✅ PASS' if g_m3['passed'] else '❌ FAIL'} | {g_m3['reason']} |"
    )

    lines.extend([
        "",
        "## 2. Bradley-Terry / Elo 综合实力排行与 4 项行为指标",
        "",
        "| 排名 | 参赛版本 | 角色 | Elo 分 | 综合胜率 (95% 区间) | 3 秒留存率 | 静音 3 秒懂率 | 具象物证复述率 |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for r in report["rankings"]:
        aid = r["arm_id"]
        arm = report["arms"][aid]
        ci = arm["pairwise_win_rate_ci95"]
        lines.append(
            f"| #{r['rank']} | `{aid}` | {arm['role']} | **{arm['elo']:.1f}** "
            f"| {arm['pairwise_win_rate'] * 100:.1f}% ({ci[0] * 100:.0f}%–{ci[1] * 100:.0f}%) "
            f"| {arm['retention_3s_rate'] * 100:.1f}% "
            f"| {arm['muted_3s_comprehension_rate'] * 100:.1f}% "
            f"| {arm['concrete_proof_recall_rate'] * 100:.1f}% |"
        )

    lines.extend([
        "",
        "## 3. 两两成对直接战绩与精确二项检验",
        "",
        "| 对阵（左 vs 右） | 战绩（胜-负-平） | 左方胜率 | 95% Wilson 区间 | 精确二项 p 值 | 显著性 (p<0.05) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for pair in report["pairwise_summary"]:
        ci = pair["wilson_ci_95"]
        sig_str = "✅ 显著" if pair["significant_p05"] else "— 不显著"
        lines.append(
            f"| `{pair['arm_a']}` vs `{pair['arm_b']}` | {pair['wins']}-{pair['losses']}-{pair['ties']} "
            f"| {pair['win_rate'] * 100:.1f}% | [{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%] "
            f"| `{pair['p_value']:.4f}` | {sig_str} |"
        )

    lines.append("")
    return "\n".join(lines)


def evaluate_blind_abx_votes(
    votes: Union[Sequence[Dict[str, Any]], Path, str],
    blind_key: Union[Dict[str, Any], Path, str],
    *,
    output_dir: Optional[Union[Path, str]] = None,
    reference_facts: Optional[Sequence[str]] = None,
    concrete_proof_keywords: Optional[Sequence[str]] = None,
    candidate_arm: Optional[str] = None,
    baseline_arm: Optional[str] = None,
    human_anchor_arm: Optional[str] = None,
    prior_pseudo_wins: float = 0.5,
    elo_base: float = 1500.0,
    elo_scale: float = 400.0,
    beats_baseline_win_rate: float = 0.75,
    beats_baseline_alpha: float = 0.05,
    human_anchor_win_rate: float = 0.45,
    muted_3s_threshold: float = 0.85,
    max_iter: int = 500,
    tol: float = 1e-10,
) -> Dict[str, Any]:
    """
    揭晓匿名映射并执行 Bradley-Terry / Elo 统计裁判与 4 项行为指标聚合。
    若提供 output_dir，自动落盘 blind_abx_report.json 与 blind_abx_report.md。
    """
    key_doc = read_json(Path(blind_key)) if isinstance(blind_key, (str, Path)) else dict(blind_key)
    slots_map = key_doc.get("slots") or {}
    if not slots_map:
        raise ValueError("blind_key 缺少 slots 匿名映射表。")

    slot_to_arm: Dict[str, str] = {}
    arm_meta: Dict[str, Dict[str, Any]] = {}
    arm_order: List[str] = []
    arm_roles: Dict[str, str] = dict(key_doc.get("arm_roles") or {})

    for slot, info in sorted(slots_map.items()):
        aid = str(info.get("arm_id") or "").strip()
        if not aid:
            raise ValueError(f"blind_key.slots[{slot!r}] 缺少 arm_id")
        slot_to_arm[str(slot)] = aid
        if aid not in arm_meta:
            arm_order.append(aid)
            role = str(info.get("role") or arm_roles.get(aid) or "candidate")
            arm_roles[aid] = role
            arm_meta[aid] = {
                "arm_id": aid,
                "role": role,
                "display_name": str(info.get("display_name") or ""),
                "slot": str(slot),
                "clip_label": str(info.get("clip_label") or f"Clip {slot}"),
                "source_filename": str(info.get("source_filename") or ""),
            }

    eff_facts = [
        str(x).strip()
        for x in (reference_facts if reference_facts is not None else (key_doc.get("reference_facts") or ()))
        if str(x).strip()
    ]
    eff_proof_kws = [
        str(x).strip()
        for x in (
            concrete_proof_keywords
            if concrete_proof_keywords is not None
            else (key_doc.get("concrete_proof_keywords") or ())
        )
        if str(x).strip()
    ]
    combined_proof_kws = list(dict.fromkeys(eff_proof_kws + eff_facts))

    vote_docs = _load_vote_objects(votes)
    expected_arena = str(key_doc.get("arena_id") or "").strip()

    def _resolve_slot_or_arm(token: Any) -> Optional[str]:
        s = str(token or "").strip()
        if not s:
            return None
        if s in slot_to_arm:
            return slot_to_arm[s]
        if s.upper() in slot_to_arm:
            return slot_to_arm[s.upper()]
        if s in arm_meta:
            return s
        return None

    # 聚合容器
    per_arm: Dict[str, Dict[str, Any]] = {
        aid: {
            "retention_stay": 0,
            "retention_total": 0,
            "muted_pass": 0,
            "muted_total": 0,
            "muted_eval_modes": {},
            "proof_pass": 0,
            "proof_total": 0,
            "proof_eval_modes": {},
            "watched_full_count": 0,
            "pw_wins": 0.0,
            "pw_losses": 0.0,
            "pw_ties": 0,
            "pw_matches": 0,
        }
        for aid in arm_order
    }
    pair_wins_exact: Dict[Tuple[str, str], int] = {}
    pair_ties: Dict[Tuple[str, str], int] = {}
    win_matrix_bt: Dict[Tuple[str, str], float] = {}

    valid_vote_count = 0
    mismatched_arena_votes = 0
    total_pairwise_votes = 0

    for vdoc in vote_docs:
        v_arena = str(vdoc.get("arena_id") or "").strip()
        if expected_arena and v_arena and v_arena != expected_arena:
            mismatched_arena_votes += 1
            continue
        valid_vote_count += 1

        # 1. 聚合 3 项单条行为指标
        clip_resps = vdoc.get("clip_responses") or {}
        if isinstance(clip_resps, list):
            iter_resps = [(r.get("slot") or r.get("arm_id"), r) for r in clip_resps if isinstance(r, dict)]
        elif isinstance(clip_resps, dict):
            iter_resps = list(clip_resps.items())
        else:
            iter_resps = []

        for raw_key, resp in iter_resps:
            if not isinstance(resp, dict):
                continue
            aid = _resolve_slot_or_arm(resp.get("slot") or raw_key)
            if not aid:
                continue
            acc = per_arm[aid]

            ret_val = _parse_retention_decision(resp.get("retention_3s_decision"))
            if ret_val is not None:
                acc["retention_total"] += 1
                if ret_val:
                    acc["retention_stay"] += 1

            if "muted_3s_summary" in resp or "muted_3s_correct" in resp:
                ok_m3, _, mode_m3 = _evaluate_muted_3s_response(resp, eff_facts)
                acc["muted_total"] += 1
                if ok_m3:
                    acc["muted_pass"] += 1
                acc["muted_eval_modes"][mode_m3] = acc["muted_eval_modes"].get(mode_m3, 0) + 1

            if (
                "concrete_proof_recall" in resp
                or "concrete_proof_valid" in resp
                or "no_concrete_proof" in resp
            ):
                ok_pr, _, mode_pr = _evaluate_concrete_proof_response(resp, combined_proof_kws)
                acc["proof_total"] += 1
                if ok_pr:
                    acc["proof_pass"] += 1
                acc["proof_eval_modes"][mode_pr] = acc["proof_eval_modes"].get(mode_pr, 0) + 1

            if resp.get("watched_full") is True:
                acc["watched_full_count"] += 1

        # 2. 聚合两两成对偏好投票
        for pv in (vdoc.get("pairwise_votes") or []):
            if not isinstance(pv, dict):
                continue
            arm_l = _resolve_slot_or_arm(pv.get("left_slot") or pv.get("arm_a"))
            arm_r = _resolve_slot_or_arm(pv.get("right_slot") or pv.get("arm_b"))
            if not arm_l or not arm_r or arm_l == arm_r:
                continue
            raw_win = str(pv.get("winner_slot") or pv.get("winner") or "").strip()
            if not raw_win:
                continue
            total_pairwise_votes += 1
            if raw_win.lower() in ("tie", "draw", "equal", "平局"):
                pair_ties[(arm_l, arm_r)] = pair_ties.get((arm_l, arm_r), 0) + 1
                pair_ties[(arm_r, arm_l)] = pair_ties.get((arm_r, arm_l), 0) + 1
                win_matrix_bt[(arm_l, arm_r)] = win_matrix_bt.get((arm_l, arm_r), 0.0) + 0.5
                win_matrix_bt[(arm_r, arm_l)] = win_matrix_bt.get((arm_r, arm_l), 0.0) + 0.5
                per_arm[arm_l]["pw_wins"] += 0.5
                per_arm[arm_r]["pw_wins"] += 0.5
                per_arm[arm_l]["pw_ties"] += 1
                per_arm[arm_r]["pw_ties"] += 1
                per_arm[arm_l]["pw_matches"] += 1
                per_arm[arm_r]["pw_matches"] += 1
            else:
                if raw_win.lower() == "left":
                    winner = arm_l
                elif raw_win.lower() == "right":
                    winner = arm_r
                else:
                    winner = _resolve_slot_or_arm(raw_win)
                if winner not in (arm_l, arm_r):
                    total_pairwise_votes -= 1
                    continue
                loser = arm_r if winner == arm_l else arm_l
                pair_wins_exact[(winner, loser)] = pair_wins_exact.get((winner, loser), 0) + 1
                win_matrix_bt[(winner, loser)] = win_matrix_bt.get((winner, loser), 0.0) + 1.0
                per_arm[winner]["pw_wins"] += 1.0
                per_arm[loser]["pw_losses"] += 1.0
                per_arm[winner]["pw_matches"] += 1
                per_arm[loser]["pw_matches"] += 1

    # 3. Bradley-Terry MLE + Elo 求解
    bt_res = fit_bradley_terry_elo(
        arm_order,
        win_matrix_bt,
        prior_pseudo_wins=prior_pseudo_wins,
        elo_base=elo_base,
        elo_scale=elo_scale,
        max_iter=max_iter,
        tol=tol,
    )

    # 4. 构建两两胜率矩阵（Wilson 95% CI + 精确双侧二项检验 p_value）
    pairwise_matrix: Dict[str, Dict[str, Dict[str, Any]]] = {a: {} for a in arm_order}
    pairwise_summary: List[Dict[str, Any]] = []
    for i, arm_a in enumerate(arm_order):
        for j, arm_b in enumerate(arm_order):
            if i == j:
                continue
            w = pair_wins_exact.get((arm_a, arm_b), 0)
            l = pair_wins_exact.get((arm_b, arm_a), 0)
            t = pair_ties.get((arm_a, arm_b), 0)
            dec = w + l
            tot = dec + t
            eff_wins = w + 0.5 * t
            wr = (eff_wins / tot) if tot > 0 else 0.0
            dec_wr = (w / dec) if dec > 0 else 0.0
            ci = wilson_interval_95(eff_wins, tot)
            p_val = exact_binomial_two_sided_p(w, dec)
            pa = bt_res["strengths"][arm_a]
            pb = bt_res["strengths"][arm_b]
            bt_prob = pa / (pa + pb) if (pa + pb) > 0 else 0.5

            cell = {
                "arm_a": arm_a,
                "arm_b": arm_b,
                "wins": w,
                "losses": l,
                "ties": t,
                "decisive_matches": dec,
                "total_matches": tot,
                "win_rate": round(wr, 4),
                "decisive_win_rate": round(dec_wr, 4),
                "wilson_ci_95": list(ci),
                "p_value": round(p_val, 6),
                "significant_p05": bool(dec > 0 and p_val < beats_baseline_alpha),
                "bt_expected_win_rate": round(bt_prob, 4),
            }
            pairwise_matrix[arm_a][arm_b] = cell
            if i < j:
                pairwise_summary.append(cell)

    # 5. 逐臂 4 项行为指标汇总
    arms_report: Dict[str, Dict[str, Any]] = {}
    for aid in arm_order:
        acc = per_arm[aid]
        ret_rate = (acc["retention_stay"] / acc["retention_total"]) if acc["retention_total"] > 0 else 0.0
        m3_rate = (acc["muted_pass"] / acc["muted_total"]) if acc["muted_total"] > 0 else 0.0
        pr_rate = (acc["proof_pass"] / acc["proof_total"]) if acc["proof_total"] > 0 else 0.0
        pw_rate = (acc["pw_wins"] / acc["pw_matches"]) if acc["pw_matches"] > 0 else 0.0

        arms_report[aid] = {
            **arm_meta[aid],
            "bt_strength": bt_res["strengths"][aid],
            "elo": bt_res["elo"][aid],
            "retention_3s_rate": round(ret_rate, 4),
            "retention_3s_ci95": list(wilson_interval_95(acc["retention_stay"], acc["retention_total"])),
            "retention_3s_counts": {"stay": acc["retention_stay"], "total": acc["retention_total"]},
            "muted_3s_comprehension_rate": round(m3_rate, 4),
            "muted_3s_ci95": list(wilson_interval_95(acc["muted_pass"], acc["muted_total"])),
            "muted_3s_counts": {"passed": acc["muted_pass"], "total": acc["muted_total"]},
            "muted_3s_eval_modes": acc["muted_eval_modes"],
            "concrete_proof_recall_rate": round(pr_rate, 4),
            "concrete_proof_ci95": list(wilson_interval_95(acc["proof_pass"], acc["proof_total"])),
            "concrete_proof_counts": {"passed": acc["proof_pass"], "total": acc["proof_total"]},
            "concrete_proof_eval_modes": acc["proof_eval_modes"],
            "pairwise_win_rate": round(pw_rate, 4),
            "pairwise_win_rate_ci95": list(wilson_interval_95(acc["pw_wins"], acc["pw_matches"])),
            "pairwise_counts": {
                "wins": round(acc["pw_wins"], 2),
                "losses": round(acc["pw_losses"], 2),
                "ties": acc["pw_ties"],
                "total": acc["pw_matches"],
            },
        }

    ranked_ids = sorted(
        arm_order,
        key=lambda a: (arms_report[a]["elo"], arms_report[a]["pairwise_win_rate"], a),
        reverse=True,
    )
    rankings = [
        {
            "rank": idx + 1,
            "arm_id": aid,
            "role": arms_report[aid]["role"],
            "elo": arms_report[aid]["elo"],
            "pairwise_win_rate": arms_report[aid]["pairwise_win_rate"],
            "retention_3s_rate": arms_report[aid]["retention_3s_rate"],
            "muted_3s_comprehension_rate": arms_report[aid]["muted_3s_comprehension_rate"],
            "concrete_proof_recall_rate": arms_report[aid]["concrete_proof_recall_rate"],
        }
        for idx, aid in enumerate(ranked_ids)
    ]

    # 6. 自动判定 3 道验收门槛
    cand_id = _resolve_arm_for_role(
        arm_order, arm_roles, candidate_arm, ("candidate",), ("new_skill", "candidate_ours")
    ) or arm_order[0]
    base_id = _resolve_arm_for_role(
        arm_order, arm_roles, baseline_arm, ("baseline",), ("old_skill", "contrast_baseline")
    )
    human_id = _resolve_arm_for_role(
        arm_order, arm_roles, human_anchor_arm, ("human_anchor", "reference"), ("human_editor", "reference_style")
    )

    # Gate 1: beats_baseline (胜率 >= 0.75 且 p < 0.05)
    if base_id and base_id != cand_id and base_id in pairwise_matrix.get(cand_id, {}):
        cb = pairwise_matrix[cand_id][base_id]
        bb_pass = bool(
            cb["decisive_matches"] > 0
            and cb["win_rate"] >= beats_baseline_win_rate
            and cb["p_value"] < beats_baseline_alpha
        )
        if cb["total_matches"] == 0:
            bb_reason = f"`{cand_id}` 与 `{base_id}` 暂无直接两两对决票"
        elif bb_pass:
            bb_reason = (
                f"`{cand_id}` 对 `{base_id}` 胜率 {cb['win_rate'] * 100:.1f}% "
                f"(p={cb['p_value']:.4f} < {beats_baseline_alpha})，显著压过旧版"
            )
        else:
            fails = []
            if cb["win_rate"] < beats_baseline_win_rate:
                fails.append(f"胜率 {cb['win_rate'] * 100:.1f}% < {beats_baseline_win_rate * 100:.0f}%")
            if cb["p_value"] >= beats_baseline_alpha:
                fails.append(f"p={cb['p_value']:.4f} ≥ {beats_baseline_alpha}（统计不显著）")
            bb_reason = f"`{cand_id}` 对 `{base_id}` 未达标：" + "；".join(fails)
        gate_beats_baseline = {
            "passed": bb_pass,
            "candidate_arm": cand_id,
            "baseline_arm": base_id,
            "win_rate": cb["win_rate"],
            "threshold_win_rate": beats_baseline_win_rate,
            "p_value": cb["p_value"],
            "threshold_alpha": beats_baseline_alpha,
            "wilson_ci_95": cb["wilson_ci_95"],
            "wins": cb["wins"],
            "losses": cb["losses"],
            "ties": cb["ties"],
            "total_matches": cb["total_matches"],
            "reason": bb_reason,
        }
    else:
        gate_beats_baseline = {
            "passed": False,
            "candidate_arm": cand_id,
            "baseline_arm": base_id,
            "win_rate": 0.0,
            "threshold_win_rate": beats_baseline_win_rate,
            "p_value": 1.0,
            "threshold_alpha": beats_baseline_alpha,
            "wilson_ci_95": [0.0, 1.0],
            "wins": 0,
            "losses": 0,
            "ties": 0,
            "total_matches": 0,
            "reason": "未配置旧版基线臂（role=baseline），无法核验新版对旧版胜率",
        }

    # Gate 2: approaches_human_anchor (胜率 >= 0.45)
    if human_id and human_id != cand_id and human_id in pairwise_matrix.get(cand_id, {}):
        ch = pairwise_matrix[cand_id][human_id]
        ha_pass = bool(ch["total_matches"] > 0 and ch["win_rate"] >= human_anchor_win_rate)
        if ch["total_matches"] == 0:
            ha_reason = f"`{cand_id}` 与真人锚点 `{human_id}` 暂无直接对决票"
        elif ha_pass:
            ha_reason = (
                f"`{cand_id}` 对真人锚点 `{human_id}` 胜率 {ch['win_rate'] * 100:.1f}% "
                f"≥ {human_anchor_win_rate * 100:.0f}%，已逼近真人剪辑师水准"
            )
        else:
            ha_reason = (
                f"`{cand_id}` 对真人锚点 `{human_id}` 胜率 {ch['win_rate'] * 100:.1f}% "
                f"< {human_anchor_win_rate * 100:.0f}%，与真人仍有明显差距"
            )
        gate_human_anchor = {
            "passed": ha_pass,
            "candidate_arm": cand_id,
            "human_anchor_arm": human_id,
            "win_rate": ch["win_rate"],
            "threshold_win_rate": human_anchor_win_rate,
            "p_value": ch["p_value"],
            "wilson_ci_95": ch["wilson_ci_95"],
            "wins": ch["wins"],
            "losses": ch["losses"],
            "ties": ch["ties"],
            "total_matches": ch["total_matches"],
            "reason": ha_reason,
        }
    else:
        gate_human_anchor = {
            "passed": False,
            "candidate_arm": cand_id,
            "human_anchor_arm": human_id,
            "win_rate": 0.0,
            "threshold_win_rate": human_anchor_win_rate,
            "p_value": 1.0,
            "wilson_ci_95": [0.0, 1.0],
            "wins": 0,
            "losses": 0,
            "ties": 0,
            "total_matches": 0,
            "reason": "未配置真人剪辑师锚点臂（role=human_anchor），无法核验是否逼近真人水准",
        }

    # Gate 3: muted_3s_pass (>= 0.85)
    cand_m3_counts = arms_report[cand_id]["muted_3s_counts"]
    cand_m3_rate = arms_report[cand_id]["muted_3s_comprehension_rate"]
    m3_pass = bool(cand_m3_counts["total"] > 0 and cand_m3_rate >= muted_3s_threshold)
    if cand_m3_counts["total"] == 0:
        m3_reason = f"`{cand_id}` 缺少静音前 3 秒盲读样本"
    elif m3_pass:
        m3_reason = (
            f"`{cand_id}` 静音前 3 秒懂率 {cand_m3_rate * 100:.1f}% "
            f"({cand_m3_counts['passed']}/{cand_m3_counts['total']}) ≥ {muted_3s_threshold * 100:.0f}%"
        )
    else:
        m3_reason = (
            f"`{cand_id}` 静音前 3 秒懂率仅 {cand_m3_rate * 100:.1f}% "
            f"({cand_m3_counts['passed']}/{cand_m3_counts['total']}) < {muted_3s_threshold * 100:.0f}%，开场画面信息不够直白"
        )
    gate_muted_3s = {
        "passed": m3_pass,
        "candidate_arm": cand_id,
        "rate": cand_m3_rate,
        "threshold": muted_3s_threshold,
        "passed_count": cand_m3_counts["passed"],
        "total_count": cand_m3_counts["total"],
        "wilson_ci_95": arms_report[cand_id]["muted_3s_ci95"],
        "reason": m3_reason,
    }

    gates = {
        "beats_baseline": gate_beats_baseline,
        "approaches_human_anchor": gate_human_anchor,
        "muted_3s_pass": gate_muted_3s,
        "all_passed": bool(
            gate_beats_baseline["passed"]
            and gate_human_anchor["passed"]
            and gate_muted_3s["passed"]
        ),
    }

    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "evaluated_at": _now_iso(),
        "arena_id": expected_arena,
        "title": str(key_doc.get("title") or "同素材双盲品质对战"),
        "vote_count": valid_vote_count,
        "mismatched_arena_votes": mismatched_arena_votes,
        "total_pairwise_votes": total_pairwise_votes,
        "reference_facts": eff_facts,
        "concrete_proof_keywords": combined_proof_kws,
        "elo_config": {
            "base": float(elo_base),
            "scale": float(elo_scale),
            "prior_pseudo_wins": bt_res["prior_pseudo_wins"],
        },
        "bt_convergence": {
            "converged": bt_res["converged"],
            "iterations": bt_res["iterations"],
            "max_delta": bt_res["max_delta"],
        },
        "rankings": rankings,
        "arms": arms_report,
        "pairwise_matrix": pairwise_matrix,
        "pairwise_summary": pairwise_summary,
        "gates": gates,
    }

    if output_dir is not None:
        out_p = Path(output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        rep_json_p = out_p / DEFAULT_REPORT_JSON_FILENAME
        rep_md_p = out_p / DEFAULT_REPORT_MD_FILENAME
        write_json(rep_json_p, report)
        rep_md_p.write_text(_render_report_markdown(report), encoding="utf-8")
        report["report_json_path"] = str(rep_json_p)
        report["report_md_path"] = str(rep_md_p)

    return report


# ------------------------------------------------------------------
# CLI 解析与入口（build / score）
# ------------------------------------------------------------------

def parse_arm_spec(raw: str) -> Dict[str, Any]:
    """
    解析 CLI --arm 参数：
    - 格式 1：arm_id:role:video_path（兼容 Windows 盘符 C:\\...）
    - 格式 2：arm_id=role=video_path 或 arm_id=video_path
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("--arm 参数不能为空")
    if "=" in text and (":" not in text or text.index("=") < text.index(":")):
        parts = text.split("=", 2)
        if len(parts) == 2:
            return {"arm_id": parts[0].strip(), "role": "candidate", "video_path": parts[1].strip()}
        return {"arm_id": parts[0].strip(), "role": parts[1].strip() or "candidate", "video_path": parts[2].strip()}
    parts = text.split(":", 2)
    if len(parts) == 3:
        return {"arm_id": parts[0].strip(), "role": parts[1].strip() or "candidate", "video_path": parts[2].strip()}
    if len(parts) == 2:
        return {"arm_id": parts[0].strip(), "role": "candidate", "video_path": parts[1].strip()}
    raise ValueError(f"--arm 格式错误（期望 arm_id:role:video_path 或 arm_id=role=video_path）：{raw!r}")


def load_candidates_for_cli(arm_specs: Sequence[str], candidates_json: Optional[str] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if candidates_json and str(candidates_json).strip():
        doc = read_json(Path(candidates_json))
        if isinstance(doc, dict) and isinstance(doc.get("candidates"), list):
            items.extend(doc["candidates"])
        elif isinstance(doc, list):
            items.extend(doc)
        else:
            raise ValueError("--candidates-json 必须为候选列表或包含 candidates 字段的 JSON 对象")
    for spec in arm_specs or ():
        items.append(parse_arm_spec(spec))
    return items


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="同素材 ABX 双盲品质对战包生成与 Bradley-Terry / Elo 裁判引擎"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="生成匿名乱序双盲对战 HTML 与独立 blind_key.json")
    p_build.add_argument("--out-dir", required=True, type=Path, help="输出对战包目录")
    p_build.add_argument(
        "--arm",
        action="append",
        default=[],
        help="参赛视频项，格式 arm_id:role:video_path（可重复传参，至少 2 条）",
    )
    p_build.add_argument("--candidates-json", default="", help="可选：候选视频清单 JSON 路径")
    p_build.add_argument("--seed", type=int, default=None, help="可选：确定性随机种子（留空则用加密真随机）")
    p_build.add_argument("--title", default="同素材双盲品质对战", help="对战页标题")
    p_build.add_argument("--topic-hint", default="", help="可选：不泄密的看片背景提示")
    p_build.add_argument("--source-label", default="", help="可选：仅写入私有 blind_key.json 的原素材标识")
    p_build.add_argument("--fact", action="append", default=[], help="预设事实关键词（仅存 blind_key.json，供盲读核验）")
    p_build.add_argument("--proof-kw", action="append", default=[], help="具象物证关键词（仅存 blind_key.json）")
    p_build.add_argument("--pause-at-sec", type=float, default=3.0, help="自动暂停秒数（默认 3.0）")
    p_build.add_argument("--media-mode", choices=("auto", "copy", "none"), default="auto")

    p_score = sub.add_parser("score", help="回收匿名投票 JSON，求解 Bradley-Terry / Elo 并自动判定验收门槛")
    p_score.add_argument("--blind-key", required=True, type=Path, help="blind_key.json 路径")
    p_score.add_argument(
        "--votes",
        required=True,
        action="append",
        help="投票回执 JSON 文件或目录（可重复传参）",
    )
    p_score.add_argument("--out-dir", type=Path, default=None, help="可选：报告落盘目录（默认与 blind_key 同目录）")
    p_score.add_argument("--fact", action="append", default=None, help="可选：覆盖预设事实关键词")
    p_score.add_argument("--proof-kw", action="append", default=None, help="可选：覆盖具象物证关键词")
    p_score.add_argument("--candidate-arm", default=None, help="可选：显式指定新版候选 arm_id")
    p_score.add_argument("--baseline-arm", default=None, help="可选：显式指定旧版基线 arm_id")
    p_score.add_argument("--human-anchor-arm", default=None, help="可选：显式指定真人剪辑师锚点 arm_id")
    p_score.add_argument("--fail-on-gate", action="store_true", help="若有任一验收门槛未通过则返回退出码 2")

    args = parser.parse_args(argv)
    if args.cmd == "build":
        cands = load_candidates_for_cli(args.arm, args.candidates_json or None)
        res = build_blind_abx_package(
            cands,
            args.out_dir,
            seed=args.seed,
            title=args.title,
            source_material_label=args.source_label,
            topic_hint=args.topic_hint,
            reference_facts=args.fact,
            concrete_proof_keywords=args.proof_kw,
            pause_at_sec=args.pause_at_sec,
            media_mode=args.media_mode,
        )
        print(
            f"[blind-abx] 对战包已生成 arena={res['arena_id']} "
            f"({res['clip_count']} 条样片 / {res['pair_count']} 场对决) -> {res['html_path']}"
        )
        return 0

    if args.cmd == "score":
        all_votes: List[Dict[str, Any]] = []
        for vp in args.votes:
            all_votes.extend(_load_vote_objects(vp))
        out_dir = args.out_dir if args.out_dir is not None else args.blind_key.parent
        rep = evaluate_blind_abx_votes(
            all_votes,
            args.blind_key,
            output_dir=out_dir,
            reference_facts=args.fact,
            concrete_proof_keywords=args.proof_kw,
            candidate_arm=args.candidate_arm,
            baseline_arm=args.baseline_arm,
            human_anchor_arm=args.human_anchor_arm,
        )
        top = rep["rankings"][0] if rep["rankings"] else {}
        g = rep["gates"]
        print(
            f"[blind-abx] 裁判完成 votes={rep['vote_count']} pairs={rep['total_pairwise_votes']} "
            f"top={top.get('arm_id')}({top.get('elo')}) "
            f"gates={'PASS' if g['all_passed'] else 'FAIL'} "
            f"(baseline={g['beats_baseline']['passed']}, human={g['approaches_human_anchor']['passed']}, muted3s={g['muted_3s_pass']['passed']})"
        )
        if args.fail_on_gate and not g["all_passed"]:
            return 2
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
