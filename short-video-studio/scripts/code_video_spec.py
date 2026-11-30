#!/usr/bin/env python3
"""
[入口 3：纯代码制片规约、可读性校验与像素证据核验工具]
1. init_code_spec：把简短选题与实测资产清单收敛为 00_code_spec.json + SPEC.md + STRUCTURE.md。
2. validate_code_spec：校验一句命题、分幕时长和 (±10%)、中文/英文最低可读停留底线、1080p 字号底线 (28/36/64) 与底部字幕洁净区。
3. generate_verify_template：基于 SPEC + 成片实测生成强制要求「时间戳 + 像素观感」证据的 VERIFY.md。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    EDIT_PROFILES,
    SAFE_ZONE,
    SUBTITLE_SAFE_ZONE,
    ffprobe_media,
    find_bin,
    find_commercial_font,
    maybe_reexec_in_venv,
    read_json,
    write_json,
)
from motion_html_renderer import OPUS_PRESET_IDS, normalize_opus_style


def _resolve_visual_preset(visual_preset: Optional[str]) -> Optional[str]:
    if not visual_preset or not str(visual_preset).strip():
        return None
    return normalize_opus_style(visual_preset) or str(visual_preset).strip()


_CLAUSE_PREFIX_RE = re.compile(
    r"^(?:呃+|嗯+|啊+|那个|就是|其实|所以|而是|但是|但|不过|另外|而且|同时|然后|接下来|那么|你看|大家看)[，,、\s]*"
)
_CLAUSE_BAD_TAIL = set("的嘅地得是系係之把被从向给和与在喺着过了呢吧嘛呀啊哦啦更很最比")


def extract_scene_clause(raw_text: str, max_chars: int = 12, min_chars: int = 5) -> str:
    """从台词或短句中提炼完整语义分句/词界短语，杜绝 [:24] 机械腰斩半词。"""
    txt = re.sub(r"[“”‘’\"'（）()《》【】\[\]]+", "", str(raw_text or "")).strip()
    txt = re.sub(r"[，,。！？；;、：:\s]+$", "", txt)
    txt = re.sub(r"^[，,。！？；;、：:\s]+", "", txt)
    if not txt:
        return ""

    def _strip_prefix(s: str) -> str:
        out = s.strip()
        for _ in range(2):
            nxt = _CLAUSE_PREFIX_RE.sub("", out).strip()
            if nxt == out or len(nxt) < 4:
                break
            out = nxt
        return out

    clauses: List[str] = []
    for part in re.split(r"[，,。！？；;、·•]+", txt):
        p_clean = _strip_prefix(part)
        if p_clean:
            clauses.append(p_clean)
    if not clauses:
        clauses = [_strip_prefix(txt) or txt]

    # 优先选长度落在 [min_chars, max_chars] 的完整语义分句（偏向动作/结论句）
    for cl in clauses:
        if min_chars <= len(cl) <= max_chars and not cl.endswith(("?", "？")) and "点个赞" not in cl and "评论区" not in cl:
            return cl
    for cl in clauses:
        if min_chars <= len(cl) <= max_chars:
            return cl

    # 没有恰好落在长度窗内的分句：对首条/最优分句按词界安全裁剪
    cand_src = next((c for c in clauses if len(c) > max_chars), clauses[0])
    if len(cand_src) <= max_chars:
        return cand_src
    try:
        import jieba  # type: ignore
        tokens = [t for t in jieba.lcut(cand_src, cut_all=False) if t]
    except Exception:
        tokens = re.findall(r"\d+(?:\.\d+)?[%％秒天年个次步条万亿]?|[A-Za-z0-9]+|[\u4e00-\u9fff]", cand_src)

    # 合并紧邻数字与量词单位，防把 "3秒" 切开
    merged_tokens: List[str] = []
    i_t = 0
    while i_t < len(tokens):
        tok = tokens[i_t]
        if (
            tok.isdigit()
            and i_t + 1 < len(tokens)
            and re.match(r"^(?:%|％|秒|天|年|个|次|步|条|点|招|万|亿|倍|元|块)$", tokens[i_t + 1])
        ):
            merged_tokens.append(tok + tokens[i_t + 1])
            i_t += 2
            continue
        merged_tokens.append(tok)
        i_t += 1

    acc = ""
    for tok in merged_tokens:
        if len(acc) + len(tok) > max_chars:
            break
        acc += tok
    if len(acc) < min_chars:
        acc = cand_src[:max_chars]
    while len(acc) > min_chars and acc[-1] in _CLAUSE_BAD_TAIL:
        acc = acc[:-1]
    return acc.strip() or cand_src[:max_chars]


def build_clean_exact_copy(
    texts: List[str],
    *,
    title: str = "",
    max_chars: int = 12,
    max_items: int = 6,
) -> List[str]:
    """生成完整、无截断残词的 exact_copy 白名单列表，确保与屏幕渲染文字一致。"""
    out: List[str] = []
    seen_norm: set = set()

    def _add(raw: str) -> None:
        cl = extract_scene_clause(raw, max_chars=max_chars)
        if not cl:
            return
        norm = re.sub(r"\s+", "", cl).casefold()
        if not norm or norm in seen_norm:
            return
        seen_norm.add(norm)
        out.append(cl)

    if title:
        _add(title)
    for t in (texts or []):
        if len(out) >= max_items:
            break
        _add(t)
    return out


def build_code_video_spec(
    title: str,
    one_idea: str,
    out_dir: Path,
    sentences: Optional[List[Dict[str, Any]]] = None,
    duration_sec: float = 15.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    style_id: str = "style_14",
    track: str = "store",
    exact_copy: Optional[List[str]] = None,
    facts: Optional[List[Dict[str, str]]] = None,
    asset_paths: Optional[List[Path]] = None,
    visual_preset: Optional[str] = None,
) -> Dict[str, Any]:
    """基于真实句界与语义分句构建可直出 OCR 核验的 00_code_spec.json。"""
    sents = [dict(s) for s in (sentences or []) if str(s.get("show") or s.get("text") or "").strip()]
    sections: List[Dict[str, Any]] = []
    if sents:
        max_secs = 8
        if len(sents) <= max_secs:
            groups = [[s] for s in sents]
        else:
            step_n = (len(sents) + max_secs - 1) // max_secs
            groups = [sents[i:i + step_n] for i in range(0, len(sents), step_n)]
        while len(groups) >= 2:
            short_i = next(
                (
                    i for i, g in enumerate(groups)
                    if (float(g[-1].get("end_sec", 0.0)) - float(g[0].get("start_sec", 0.0))) < 2.6
                ),
                None,
            )
            if short_i is None:
                break
            if short_i + 1 < len(groups):
                groups[short_i] = groups[short_i] + groups[short_i + 1]
                groups.pop(short_i + 1)
            else:
                groups[short_i - 1] = groups[short_i - 1] + groups[short_i]
                groups.pop(short_i)
        total_d = round(max(3.0, float(duration_sec)), 3)
        cur_t = 0.0
        for gi, grp in enumerate(groups):
            raw_s = str(grp[0].get("show") or grp[0].get("text") or title).strip()
            clause = extract_scene_clause(raw_s, max_chars=12) or extract_scene_clause(title, max_chars=12) or "核心要点"
            g_start = round(cur_t, 3)
            if gi == len(groups) - 1:
                g_end = total_d
            else:
                raw_end = float(grp[-1].get("end_sec", g_start + 2.5))
                nxt_start = float(groups[gi + 1][0].get("start_sec", raw_end))
                g_end = round(max(g_start + 1.2, min(total_d - 0.8, (raw_end + nxt_start) * 0.5)), 3)
            sd = round(max(0.8, g_end - g_start), 3)
            cur_t = g_end
            sections.append({
                "id": f"sec_{gi+1:02d}",
                "name": clause,
                "start_sec": g_start,
                "end_sec": g_end,
                "duration_sec": sd,
                "hold_sec": sd,
                "mode": "kinetic_text",
                "visual_state": "卡片结构化要点展开",
                "on_screen_text": clause,
                "items": [{"label": clause, "subtitle": extract_scene_clause(one_idea, max_chars=18)}],
                "is_title": gi == 0,
                "transition_to_next": "硬切至下一要点" if gi < len(groups) - 1 else "尾帧收束定格",
            })
    clean_copy = list(exact_copy) if exact_copy else build_clean_exact_copy(
        [s.get("on_screen_text", "") for s in sections] or [str(s.get("show") or s.get("text") or "") for s in sents],
        title=title,
        max_chars=12,
        max_items=8,
    )
    return init_code_spec(
        title=extract_scene_clause(title, max_chars=14) or title[:14],
        one_idea=one_idea,
        out_dir=out_dir,
        duration_sec=duration_sec,
        width=width,
        height=height,
        fps=fps,
        style_id=style_id,
        track=track,
        sections=sections or None,
        exact_copy=clean_copy,
        facts=facts,
        asset_paths=asset_paths,
        visual_preset=visual_preset,
    )


def estimate_reading_hold_sec(text: str, is_title: bool = False) -> float:
    """估算屏幕文案最低可读停留时长：中文 chars/4.5 + 1.5s，英文 letters/15 + 1.5s（混排合并计）。"""
    clean = re.sub(r"[\s，。！？、；：“”‘’（）().,!?;:\"'《》【】\[\]\-]+", "", str(text or ""))
    if not clean:
        return 2.0 if is_title else 1.5
    cjk_cnt = sum(1 for ch in clean if "\u4e00" <= ch <= "\u9fff")
    other_cnt = len(clean) - cjk_cnt
    raw = (cjk_cnt / 4.5) + (other_cnt / 15.0) + 1.5
    return round(max(2.0 if is_title else 1.5, raw), 2)


def probe_uploaded_assets(asset_paths: Optional[List[Path]]) -> List[Dict[str, Any]]:
    """探测外部资产真实规格，绝不凭猜测补全元数据。"""
    probed: List[Dict[str, Any]] = []
    for raw_p in (asset_paths or []):
        p = Path(raw_p).expanduser().resolve()
        if not p.is_file():
            probed.append({"path": str(raw_p), "exists": False, "type": "missing", "handling": "缺失文件，禁止引用"})
            continue
        ext = p.suffix.lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            size_info: Dict[str, Any] = {}
            try:
                from PIL import Image
                with Image.open(p) as im:
                    size_info = {"width": im.width, "height": im.height}
            except Exception:
                pass
            probed.append({
                "path": str(p),
                "exists": True,
                "type": "image",
                "meta": size_info,
                "handling": "等比缩放保持原生影调；若做 UI 演示需与原图 50% 叠图校验",
            })
        elif ext in (".mp4", ".mov", ".mkv", ".m4v", ".wav", ".m4a", ".mp3"):
            meta: Dict[str, Any] = {}
            try:
                info = ffprobe_media(p)
                streams = info.get("streams") or []
                vs = next((s for s in streams if s.get("codec_type") == "video"), None)
                aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
                dur = float(info.get("format", {}).get("duration") or (vs or aus or {}).get("duration") or 0.0)
                meta = {
                    "duration_sec": round(dur, 3),
                    "has_audio": aus is not None,
                }
                if vs:
                    fps_str = str(vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "30/1")
                    num, _, den = fps_str.partition("/")
                    fps_val = float(num) / max(1.0, float(den or 1)) if den else float(num or 30.0)
                    meta.update({
                        "width": int(vs.get("width", 0)),
                        "height": int(vs.get("height", 0)),
                        "fps": round(fps_val, 3),
                    })
            except Exception as exc:
                meta = {"probe_error": str(exc)}
            is_vid = ext in (".mp4", ".mov", ".mkv", ".m4v")
            probed.append({
                "path": str(p),
                "exists": True,
                "type": "video" if is_vid else "audio",
                "meta": meta,
                "handling": "内嵌代码场景前须 extract_clip_sequence() 预抽 JPG 帧序列，禁播 <video>" if is_vid else "按单一时间线直混音轨",
            })
        else:
            probed.append({"path": str(p), "exists": True, "type": "other", "meta": {"bytes": p.stat().st_size}, "handling": "原样使用"})
    return probed


def init_code_spec(
    title: str,
    one_idea: str,
    out_dir: Path,
    duration_sec: float = 15.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    fps: int = DEFAULT_FPS,
    style_id: str = "style_14",
    track: str = "store",
    sections: Optional[List[Dict[str, Any]]] = None,
    exact_copy: Optional[List[str]] = None,
    facts: Optional[List[Dict[str, str]]] = None,
    asset_paths: Optional[List[Path]] = None,
    risks: Optional[List[str]] = None,
    must_haves: Optional[List[str]] = None,
    visual_preset: Optional[str] = None,
) -> Dict[str, Any]:
    """初始化并持久化 00_code_spec.json、SPEC.md 与 STRUCTURE.md。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target_dur = round(max(3.0, float(duration_sec)), 3)
    fps_i = max(12, int(fps))
    total_frames = int(round(target_dur * fps_i))

    if not sections:
        t1 = round(min(3.5, target_dur * 0.25), 2)
        t3 = round(min(4.0, target_dur * 0.27), 2)
        t2 = round(max(2.0, target_dur - t1 - t3), 2)
        t_clean = extract_scene_clause(title, max_chars=12) or title[:12]
        idea_clean = extract_scene_clause(one_idea, max_chars=12) or one_idea[:12]
        sections = [
            {
                "id": "sec_01",
                "name": "开篇抓眼设问",
                "start_sec": 0.0,
                "end_sec": t1,
                "duration_sec": t1,
                "mode": "kinetic_text",
                "visual_state": "大字标题弹簧弹出 + 重点胶囊高亮",
                "on_screen_text": t_clean,
                "items": [{"label": t_clean, "subtitle": extract_scene_clause(one_idea, max_chars=18)}],
                "is_title": True,
                "transition_to_next": "共享主题色强调条横向滑入下一幕",
            },
            {
                "id": "sec_02",
                "name": "核心机制拆解",
                "start_sec": t1,
                "end_sec": round(t1 + t2, 2),
                "duration_sec": t2,
                "mode": "kinetic_text",
                "visual_state": "核心命题逐层展开",
                "on_screen_text": idea_clean,
                "items": [{"label": idea_clean}],
                "is_title": False,
                "transition_to_next": "切入结论卡",
            },
            {
                "id": "sec_03",
                "name": "结论收束与核验指引",
                "start_sec": round(t1 + t2, 2),
                "end_sec": target_dur,
                "duration_sec": t3,
                "mode": "flow_diagram",
                "visual_state": "步骤卡片逐级高亮与收尾定格停留",
                "on_screen_text": "核心结论一目了然",
                "items": [
                    {"label": "真实结论", "subtitle": extract_scene_clause(one_idea, max_chars=18)},
                ],
                "is_title": False,
                "transition_to_next": "尾帧平稳定格",
            },
        ]

    eff_copy = list(exact_copy or [s.get("on_screen_text", "") for s in sections if s.get("on_screen_text")])
    if exact_copy is None and title:
        t_head = extract_scene_clause(title, max_chars=12) or title
        if t_head and t_head not in eff_copy:
            eff_copy.insert(0, t_head)
    elif title and title not in eff_copy:
        eff_copy.insert(0, title)

    font_path = find_commercial_font()
    eff_risks = list(risks or [
        "文字停留时长不足导致观众来不及读完",
        "图形主视觉高度 < 画幅 1/3 或侵入底部字幕区 [1180, 1468]",
        "帧渲染读 wall-clock 或随机数闪烁导致首尾卡顿",
    ])
    eff_musts = list(must_haves or [
        f"画面清脆呈献核心命题：{one_idea}",
        "所有上屏数字与文案 100% 源自 exact_copy 与 facts 台账",
        f"核心主图或信息卡高度 >= 画幅 1/3 ({round(height / 3)}px) 且底部字幕带洁净无压字",
        "音画与音效起音严格同步（单一时间线，无壁钟抖动）",
    ])

    eff_visual_preset = _resolve_visual_preset(visual_preset)
    spec: Dict[str, Any] = {
        "version": 1,
        "mode": "code_video",
        "track": track,
        "style_id": style_id,
        "visual_preset": eff_visual_preset,
        "title": title,
        "one_idea": one_idea,
        "format": {
            "width": int(width),
            "height": int(height),
            "fps": fps_i,
            "target_duration_sec": target_dur,
            "duration_tolerance_pct": 10.0,
            "frame_count": total_frames,
            "codec": "h264",
            "pix_fmt": "yuv420p",
            "audio_required": True,
        },
        "typography": {
            "font_path": font_path or "",
            "min_title_px": 64,
            "min_subtitle_px": 36,
            "min_label_px": 28,
        },
        "layout": {
            "safe_zone": SAFE_ZONE,
            "subtitle_reserved_band": SUBTITLE_SAFE_ZONE,
            "hero_min_height_ratio": 0.33,
            "diagram_min_coverage_ratio": 0.60,
        },
        "exact_copy": eff_copy,
        "facts": list(facts or []),
        "assets": probe_uploaded_assets(asset_paths),
        "sections": sections,
        "risks": eff_risks,
        "must_haves": eff_musts,
    }

    write_json(out_dir / "00_code_spec.json", spec)

    spec_md = [
        f"# Code2Video 生产规约 SPEC · {title}",
        "",
        f"- **一句话命题 (One Idea)**：{one_idea}",
        f"- **画幅格式**：`{width}x{height}` @ `{fps_i}fps` | 目标时长 `{target_dur}s`（总帧数 `{total_frames}`，允许误差 `±10%`） | 视觉风格 `{style_id}`（`{track}` 轨）"
        + (f" | 美学预设 `{eff_visual_preset}`" if eff_visual_preset else ""),
        f"- **主字体**：`{Path(font_path).name if font_path else '系统商业回退字体'}` | 字号下限：标题 `≥64px` / 字幕 `≥36px` / 标签 `≥28px`",
        f"- **安全区与字幕预留带**：主文字安全区 `SAFE_ZONE={SAFE_ZONE}`；字幕保留带 `y∈[{SUBTITLE_SAFE_ZONE['y_min']}, {SUBTITLE_SAFE_ZONE['y_max']}]`（代码画面信息避让该带）",
        "",
        "## 一、 Exact Copy 白名单（未入此表严禁上屏）",
        *[f"{idx}. `{txt}`" for idx, txt in enumerate(eff_copy, start=1)],
        "",
        "## 二、 Fact Ledger 事实台账",
        *(
            [f"- `{f.get('item', '')}` = `{f.get('value', '')}`（来源：{f.get('source', '用户提供')}）" for f in spec["facts"]]
            if spec["facts"]
            else ["- 本片暂未录入额外量化数值台账（禁止AI臆造数字/价格/参数）。"]
        ),
        "",
        "## 三、 资产处理规约",
        *(
            [f"- `{a['path']}` ({a['type']}): `{json.dumps(a.get('meta', {}), ensure_ascii=False)}` → {a['handling']}" for a in spec["assets"]]
            if spec["assets"]
            else ["- 纯程序矢量生成，无外部输入素材。"]
        ),
        "",
        "## 四、 高危风险与必检清单 (Must-Haves)",
        *[f"- [风险] {r}" for r in eff_risks],
        *[f"- [必检 #{i}] {m}" for i, m in enumerate(eff_musts, start=1)],
        "",
    ]
    (out_dir / "SPEC.md").write_text("\n".join(spec_md), encoding="utf-8")

    struct_md = [
        f"# 分幕视觉演进与转场结构表 STRUCTURE · {title}",
        "",
        "| 幕号 | 名称 | 时间窗 (s) | 时长 | 版式 | 视觉状态与主动作 | 转场衔接手法 |",
        "| :--- | :--- | :--- | :---: | :--- | :--- | :--- |",
    ]
    for sec in sections:
        st_s = float(sec.get("start_sec", 0.0))
        du_s = float(sec.get("duration_sec", 0.0))
        en_s = float(sec.get("end_sec", st_s + du_s))
        struct_md.append(
            f"| {sec.get('id', '')} | {sec.get('name', '')} | `{st_s:.2f}–{en_s:.2f}` | `{du_s:.2f}s` "
            f"| `{sec.get('mode', 'kinetic_text')}` | {sec.get('visual_state', '')} | {sec.get('transition_to_next', '')} |"
        )
    struct_md.append("")
    (out_dir / "STRUCTURE.md").write_text("\n".join(struct_md), encoding="utf-8")
    return spec


def validate_code_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """机器强校验纯代码制片规约：命题、偶分辨率、分幕闭合、字号下限与中文可读停留时间。"""
    errors: List[str] = []
    warnings: List[str] = []

    if not str(spec.get("one_idea") or "").strip():
        errors.append("SPEC 缺少核心命题 one_idea")

    fmt = spec.get("format") or {}
    w = int(fmt.get("width", 0))
    h = int(fmt.get("height", 0))
    fps = int(fmt.get("fps", 0))
    target_dur = float(fmt.get("target_duration_sec", 0.0))
    tol_pct = float(fmt.get("duration_tolerance_pct", 10.0)) / 100.0
    if w <= 0 or h <= 0 or (w % 2 != 0) or (h % 2 != 0):
        errors.append(f"画幅宽高必须为正偶数: {w}x{h}")
    if fps <= 0:
        errors.append(f"无效帧率 fps={fps}")
    if target_dur < 2.0:
        errors.append(f"目标时长过短 target_duration_sec={target_dur}")

    typo = spec.get("typography") or {}
    if int(typo.get("min_label_px", 28)) < 28:
        errors.append(f"最小标签字号 {typo.get('min_label_px')}px < 28px 底线")
    if int(typo.get("min_subtitle_px", 36)) < 36:
        errors.append(f"最小字幕字号 {typo.get('min_subtitle_px')}px < 36px 底线")
    if int(typo.get("min_title_px", 64)) < 48:
        warnings.append(f"主标题字号 {typo.get('min_title_px')}px 偏小（建议 ≥64px）")

    layout = spec.get("layout") or {}
    if float(layout.get("hero_min_height_ratio", 0.33)) < 0.28:
        errors.append("hero_min_height_ratio 低于 0.28，主体过小难以辨识")

    sections = spec.get("sections") or []
    if not sections:
        errors.append("STRUCTURE 缺少分幕 sections 规划")
        sec_sum = 0.0
    else:
        sec_sum = round(sum(float(s.get("duration_sec", 0.0)) for s in sections), 3)
        if target_dur > 0 and abs(sec_sum - target_dur) > max(0.3, target_dur * tol_pct):
            errors.append(f"分幕总时长 {sec_sum:.2f}s 偏离目标时长 {target_dur:.2f}s (±{tol_pct*100:.0f}%)")

        for sec in sections:
            sid = sec.get("id", "sec")
            du = float(sec.get("duration_sec", 0.0))
            if du <= 0.4:
                errors.append(f"{sid} 持续时长过短 ({du:.2f}s)")
                continue
            txt = str(sec.get("on_screen_text") or "").strip()
            if txt:
                hold = float(sec.get("hold_sec", du))
                req_hold = estimate_reading_hold_sec(txt, is_title=bool(sec.get("is_title", False)))
                if hold + 0.05 < req_hold:
                    msg = f"{sid} 文案 '{txt[:12]}' 停留 {hold:.2f}s < 可读底线 {req_hold:.2f}s (chars/4.5+1.5)"
                    if hold < max(1.2, req_hold * 0.65):
                        errors.append(msg)
                    else:
                        warnings.append(msg)

    passed = len(errors) == 0
    return {
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "section_duration_sum": sec_sum,
    }


def _measure_frame_pixel_geometry(img_path: Path) -> Dict[str, Any]:
    """直接在原始 RGB 帧像素缓冲区上测量主视觉区 y∈[180,1148] 的主体包围盒高度比与峰值对比度。"""
    import numpy as np
    from PIL import Image

    with Image.open(img_path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    h, w, _ = arr.shape
    y0 = max(0, min(h - 1, int(round(180 * h / float(CANVAS_HEIGHT)))))
    y1 = max(y0 + 1, min(h, int(round(1148 * h / float(CANVAS_HEIGHT)))))
    x0 = max(0, min(w - 1, int(round(72 * w / float(CANVAS_WIDTH)))))
    x1 = max(x0 + 1, min(w, int(round(920 * w / float(CANVAS_WIDTH)))))

    # 采样四个角落估算背景基准色
    corners = np.concatenate([
        arr[:20, :20].reshape(-1, 3),
        arr[:20, -20:].reshape(-1, 3),
        arr[-20:, :20].reshape(-1, 3),
        arr[-20:, -20:].reshape(-1, 3),
    ], axis=0)
    bg_rgb = np.median(corners, axis=0)

    roi = arr[y0:y1, x0:x1]
    diff = np.linalg.norm(roi - bg_rgb[None, None, :], axis=2)
    fg_mask = diff >= 22.0
    active_rows = np.flatnonzero(np.any(fg_mask, axis=1))
    active_cols = np.flatnonzero(np.any(fg_mask, axis=0))
    if len(active_rows) >= 2 and len(active_cols) >= 2:
        box_y_min = int(round((y0 + int(active_rows[0])) * CANVAS_HEIGHT / float(h)))
        box_y_max = int(round((y0 + int(active_rows[-1])) * CANVAS_HEIGHT / float(h)))
        box_x_min = int(round((x0 + int(active_cols[0])) * CANVAS_WIDTH / float(w)))
        box_x_max = int(round((x0 + int(active_cols[-1])) * CANVAS_WIDTH / float(w)))
        hero_h_px = max(0, box_y_max - box_y_min)
        hero_h_ratio = round(hero_h_px / float(CANVAS_HEIGHT), 3)
        coverage_ratio = round(float(np.mean(fg_mask)), 3)
    else:
        box_x_min = box_y_min = box_x_max = box_y_max = 0
        hero_h_px = 0
        hero_h_ratio = 0.0
        coverage_ratio = 0.0

    luma = 0.2126 * (roi[:, :, 0] / 255.0) + 0.7152 * (roi[:, :, 1] / 255.0) + 0.0722 * (roi[:, :, 2] / 255.0)
    p98 = float(np.percentile(luma, 98))
    p02 = float(np.percentile(luma, 2))
    peak_contrast = round((p98 + 0.05) / (p02 + 0.05), 2)

    return {
        "bbox_1080p": {"x_min": box_x_min, "y_min": box_y_min, "x_max": box_x_max, "y_max": box_y_max},
        "hero_height_px": hero_h_px,
        "hero_height_ratio": hero_h_ratio,
        "fg_coverage_ratio": coverage_ratio,
        "peak_contrast": peak_contrast,
    }


def verify_code_video_evidence(
    pipeline_dir: Path,
    spec: Dict[str, Any],
    video_path: Path,
) -> Dict[str, Any]:
    """对成片执行自动抽帧像素几何测量 + Apple Vision OCR 事实台账核对，生成可复核的客观证据。"""
    ffmpeg = find_bin("ffmpeg")
    dur = 0.0
    if video_path.is_file():
        try:
            info = ffprobe_media(video_path)
            vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            dur = float(info.get("format", {}).get("duration") or vs.get("duration") or 0.0)
        except Exception:
            dur = 0.0

    sections = spec.get("sections") or []
    sample_points: List[Tuple[str, float, str]] = []
    if dur > 0.2:
        t_open = round(min(0.80, max(0.25, dur * 0.12)), 2)
        sample_points.append(("open_hook", t_open, "开篇第一眼主视觉"))
        if sections:
            for idx, sec in enumerate(sections[:10], start=1):
                st = float(sec.get("start_sec", 0.0))
                en = float(sec.get("end_sec", min(dur, st + float(sec.get("duration_sec", 3.0)))))
                t_mid = round(max(0.2, min(dur - 0.1, (st + en) * 0.5)), 2)
                sample_points.append((str(sec.get("id") or f"sec_{idx:02d}"), t_mid, str(sec.get("on_screen_text") or sec.get("name") or "")))
        else:
            sample_points.append(("mid_body", round(max(0.3, dur * 0.5), 2), "中段主体画面"))

    frame_evidences: List[Dict[str, Any]] = []
    all_ocr_texts: List[str] = []

    if ffmpeg and video_path.is_file() and sample_points:
        with tempfile.TemporaryDirectory(prefix="svs_code_ev_") as td:
            tdp = Path(td)
            extracted_files: List[Tuple[str, float, str, Path]] = []
            for tag_id, t_sec, exp_txt in sample_points:
                fp = tdp / f"{tag_id}_{int(round(t_sec*100)):05d}.jpg"
                proc = subprocess.run([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{t_sec:.3f}", "-i", str(video_path),
                    "-frames:v", "1", "-q:v", "3", str(fp),
                ], capture_output=True)
                if proc.returncode == 0 and fp.is_file() and fp.stat().st_size > 0:
                    extracted_files.append((tag_id, t_sec, exp_txt, fp))

            vision_results: Dict[str, Any] = {}
            if extracted_files:
                try:
                    from vision_inspector import inspect_images
                    vision_results = inspect_images([x[3] for x in extracted_files])
                except Exception:
                    pass

            for tag_id, t_sec, exp_txt, fp in extracted_files:
                geom = _measure_frame_pixel_geometry(fp)
                vision = vision_results.get(str(fp), {})
                ocr_available = vision.get("backend") == "apple_vision" and not vision.get("error")
                txts = [box["text"].strip() for box in vision.get("texts", []) if box.get("text")] if ocr_available else []
                all_ocr_texts.extend(txts)
                frame_evidences.append({
                    "id": tag_id,
                    "timestamp_sec": t_sec,
                    "expected_text": exp_txt,
                    "ocr_texts": txts,
                    "ocr_available": ocr_available,
                    **geom,
                })

    screen_texts = [
        re.sub(r"\s+", "", " ".join(frame["ocr_texts"])).casefold()
        for frame in frame_evidences if frame["ocr_available"]
    ]

    exact_copy = [str(x).strip() for x in (spec.get("exact_copy") or []) if str(x).strip()]
    matched_copy = []
    for copy in exact_copy:
        normalized = re.sub(r"\s+", "", copy).casefold()
        if not normalized:
            continue
        prefix = r"(?<![\d.])" if normalized[0].isdigit() else ""
        suffix = r"(?!\d|\.\d|[%％])" if normalized[-1].isdigit() else ""
        pattern = re.compile(prefix + re.escape(normalized) + suffix)
        if any(pattern.search(text) for text in screen_texts):
            matched_copy.append(copy)

    facts = spec.get("facts") or []
    edit = pipeline_dir / "04_edl.json"
    profile = read_json(edit).get("edit_profile", "explainer") if edit.is_file() else "explainer"
    default_hero_ratio = EDIT_PROFILES.get(profile, EDIT_PROFILES["explainer"])["hero_height_ratio"]
    min_req_ratio = float((spec.get("layout") or {}).get("hero_min_height_ratio") or default_hero_ratio)
    max_hero_ratio = max((frame["hero_height_ratio"] for frame in frame_evidences), default=None)
    min_hero_ratio = min((frame["hero_height_ratio"] for frame in frame_evidences), default=None)
    open_frame = next((frame for frame in frame_evidences if frame["id"] == "open_hook"), None)
    hero_ok = open_frame is not None and open_frame["hero_height_ratio"] >= min_req_ratio
    sampling_complete = bool(sample_points) and len(frame_evidences) == len(sample_points)
    ocr_complete = sampling_complete and len(screen_texts) == len(frame_evidences)
    copy_ok = not exact_copy or (ocr_complete and len(matched_copy) == len(exact_copy))
    unmatched_copy = [c for c in exact_copy if c not in matched_copy]
    checks = [
        {
            "name": "sampling_complete",
            "passed": sampling_complete,
            "detail": f"{len(frame_evidences)}/{len(sample_points)} 抽帧成功",
        },
        {
            "name": "hero_ratio_passed",
            "passed": hero_ok,
            "detail": f"open_hook 前景高占比 {round(float((open_frame or {}).get('hero_height_ratio') or 0.0), 3)} vs 阈值 {min_req_ratio}",
        },
        {
            "name": "exact_copy_matched",
            "passed": copy_ok,
            "detail": f"OCR 命中 {len(matched_copy)}/{len(exact_copy)} 条规定文案",
        },
    ]
    failed_checks = [c["name"] for c in checks if not c["passed"]]

    strips_p = pipeline_dir / "10_action_strips.jpg"
    strips_meta = "未生成"
    if strips_p.is_file():
        try:
            from PIL import Image
            with Image.open(strips_p) as sim:
                strips_meta = f"`10_action_strips.jpg` ({sim.width}x{sim.height}px, {strips_p.stat().st_size} bytes)"
        except Exception:
            strips_meta = f"`10_action_strips.jpg` ({strips_p.stat().st_size} bytes)"

    ev_report = {
        "video_path": str(video_path),
        "duration_sec": round(dur, 3),
        "frames_requested": len(sample_points),
        "frames_sampled": len(frame_evidences),
        "sampling_complete": sampling_complete,
        "ocr_frames": len(screen_texts),
        "frame_evidences": frame_evidences,
        "max_hero_height_ratio": max_hero_ratio,
        "min_hero_height_ratio": min_hero_ratio,
        "hero_ratio_passed": hero_ok,
        "hero_height_threshold": min_req_ratio,
        "sample_checks_passed": sampling_complete and hero_ok and copy_ok,
        "checks": checks,
        "failed_checks": failed_checks,
        "exact_copy_total": len(exact_copy),
        "exact_copy_matched": len(matched_copy),
        "unmatched_copy": unmatched_copy,
        "matched_copy_samples": matched_copy[:6],
        "facts_total": len(facts),
        "facts_status": "PENDING_HUMAN" if facts else "NOT_APPLICABLE",
        "ocr_sample_texts": all_ocr_texts[:10],
        "action_strips_meta": strips_meta,
    }
    write_json(pipeline_dir / "10_code_verify_evidence.json", ev_report)
    return ev_report


def generate_verify_template(
    pipeline_dir: Path,
    spec_path: Optional[Path] = None,
    video_path: Optional[Path] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Path:
    """基于 00_code_spec.json 与实际成片执行像素级自动取证，生成填满真实测量证据的 VERIFY.md。"""
    sp = spec_path or (pipeline_dir / "00_code_spec.json")
    spec = read_json(sp) if sp.is_file() else {}
    musts = spec.get("must_haves") or [
        "核心主视觉轮廓在一秒内可被路人直观识别",
        "屏显中文文案 100% 匹配 SPEC 且字号/对比度合格、留够阅读停留",
        "底部字幕带 [1180, 1468] 与代码图文严格互不压挡",
        "前 3 秒动作连拍 (10_action_strips.jpg) 无闪烁、跳帧或瞬移",
    ]

    v_cand = video_path or (pipeline_dir / "output_final.mp4")
    v_meta_str = "待成片渲染后探测"
    if v_cand.is_file():
        try:
            info = ffprobe_media(v_cand)
            vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            aus = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
            dur = float(info.get("format", {}).get("duration") or 0.0)
            v_meta_str = f"`{vs.get('width')}x{vs.get('height')}` | `{vs.get('codec_name')}/{vs.get('pix_fmt')}` | `{dur:.2f}s` | audio={'有' if aus else '无'}"
        except Exception as exc:
            v_meta_str = f"探测异常: {exc}"

    qa_p = pipeline_dir / "10_qa_report.json"
    qa_summary = "待运行 22 项黑盒质检"
    qa_obj: Dict[str, Any] = {}
    if qa_p.is_file():
        try:
            qa_obj = read_json(qa_p)
            qa_summary = f"`{qa_obj.get('pass_count', 0)}/{qa_obj.get('total_checks', 22)}` 项机检与黑盒 ({qa_obj.get('approval_status', '')})"
        except Exception:
            pass


    ev = evidence if evidence is not None else verify_code_video_evidence(pipeline_dir, spec, v_cand)
    frames = ev["frame_evidences"]
    opening = next((frame for frame in frames if frame["id"] == "open_hook"), None)
    opening_summary = "未取得开篇画面，几何检查不可用。"
    if opening is not None:
        geometry_status = "通过" if ev["hero_ratio_passed"] else "未通过"
        opening_summary = (
            f"{opening['timestamp_sec']:.2f}s 的前景高 {opening['hero_height_px']}px，"
            f"占画幅 {opening['hero_height_ratio'] * 100:.1f}%，几何阈值{geometry_status}。"
        )

    fact_count = ev["facts_total"]
    fact_summary = f"{fact_count} 条待人工回查原始来源。" if fact_count else "事实台账为空。"
    lines = [
        f"# 成片抽样与复核记录 · {spec.get('title', pipeline_dir.parent.name)}",
        "",
        f"- **成片流信息**：{v_meta_str}",
        f"- **通用机检**：{qa_summary}",
        f"- **采样覆盖**：取得 {ev['frames_sampled']}/{ev['frames_requested']} 个检查点，OCR 可用 {ev['ocr_frames']} 帧。检查点覆盖片头和最多前六幕的中点。",
        f"- **开篇画面**：{opening_summary}",
        f"- **上屏文案**：OCR 检出 {ev['exact_copy_matched']}/{ev['exact_copy_total']} 条规定文案。",
        f"- **事实台账**：{fact_summary}",
        f"- **动作连拍条**：{ev['action_strips_meta']}。",
        "",
        "## 人工复核",
        "",
        "核对事实来源、遮挡、阅读时间、跨帧闪烁与观众能否理解。",
        "",
        *[f"- 待复核：{requirement}" for requirement in musts],
    ]

    if frames:
        lines.extend([
            "",
            "## 分幕抽帧与文字识别",
            "",
            "| 检查点 | 时间 | 前景高度占比 | 峰值对比度估计 | 画面 OCR |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ])
        for frame in frames:
            recognized = " · ".join(frame["ocr_texts"][:3])
            ocr = recognized or ("未检出文字" if frame["ocr_available"] else "不可用")
            ocr = ocr.replace("|", "｜").replace("\n", " ")
            lines.append(
                f"| {frame['id']} | {frame['timestamp_sec']:.2f}s | "
                f"{frame['hero_height_ratio'] * 100:.1f}% | {frame['peak_contrast']}:1 | {ocr} |"
            )

    lines.append("")
    out_md = pipeline_dir / "VERIFY.md"
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Code2Video 规约初始化、校验与像素取证生成")
    parser.add_argument("--init-spec", action="store_true", help="生成 00_code_spec.json / SPEC.md / STRUCTURE.md")
    parser.add_argument("--validate-spec", help="校验指定 00_code_spec.json")
    parser.add_argument("--init-verify", help="为指定 pipeline 目录生成 VERIFY.md")
    parser.add_argument("--title", default="纯代码商业科普短片")
    parser.add_argument("--one-idea", default="用直观视觉对照说清一个核心事实")
    parser.add_argument("--out-dir", help="输出目录 (与 --init-spec 配合)")
    parser.add_argument("--duration", type=float, default=15.0)
    parser.add_argument("--style-id", default="style_14")
    parser.add_argument("--visual-preset", choices=list(OPUS_PRESET_IDS), default=None, help="美学视觉预设")
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--assets", nargs="*", help="需探针测量的外部素材路径列表")
    parser.add_argument("--video", help="与 --init-verify 配合指定成片路径")
    args = parser.parse_args()

    if args.init_spec:
        od = Path(args.out_dir or ".")
        asset_ps = [Path(a) for a in (args.assets or [])]
        spec = init_code_spec(
            title=args.title,
            one_idea=args.one_idea,
            out_dir=od,
            duration_sec=args.duration,
            style_id=args.style_id,
            track=args.track,
            asset_paths=asset_ps,
            visual_preset=args.visual_preset,
        )
        print(f"[code_spec] 已初始化规约 -> {od / '00_code_spec.json'} & SPEC.md & STRUCTURE.md")
        res = validate_code_spec(spec)
        if res["warnings"]:
            print(f"[code_spec] 提示: {res['warnings']}")
        if not res["passed"]:
            print(f"[code_spec] [FAIL] 初始校验未过: {res['errors']}")
            sys.exit(2)
        return

    if args.validate_spec:
        spec = read_json(Path(args.validate_spec))
        res = validate_code_spec(spec)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res["passed"] else 2)

    if args.init_verify:
        pdir = Path(args.init_verify)
        vp = Path(args.video) if args.video else None
        out_p = generate_verify_template(pdir, video_path=vp)
        print(f"[code_spec] 已生成像素验收单 -> {out_p}")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
