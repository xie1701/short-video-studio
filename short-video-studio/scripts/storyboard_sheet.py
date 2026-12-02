#!/usr/bin/env python3
"""
[6~9 格图文分镜故事板 (Storyboard Sheet)]
在 Step 1–4 产出 04_edl.json 之后、无需跑耗时渲染，2 秒内快速抽取代表帧并拼出：
1. 04_storyboard_sheet.jpg : 纯 Pillow 3 列高清图文分镜网格（零中文豆腐块、缺帧安全占位降级）
2. 04_storyboard.md        : 100% 大白话文字分镜清单（严格通过 validate_plain_cn 校验）

CLI 用法：
  python3 storyboard_sheet.py --pipeline-dir <dir> [--max-panels 9]
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    IMAGE_EXTS,
    clamp_speed,
    ensure_image_decodable,
    find_bin,
    find_commercial_font,
    fit_text_line,
    get_cached_font,
    maybe_reexec_in_venv,
    normalize_display_glyphs,
    plain_cn_clip_purpose,
    read_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()


_ROLE_PLAIN_CN: Dict[str, str] = {
    "a_roll": "真人出镜",
    "b_roll": "实拍特写",
    "code_broll": "动态图解",
}

_PLAIN_CN_REPLACEMENTS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])style[_-]?\d+(?![A-Za-z0-9_])", re.IGNORECASE), "所选样式"),
    (re.compile(r"(?<![A-Za-z0-9_])a-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "真人出镜"),
    (re.compile(r"(?<![A-Za-z0-9_])b-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "实拍特写"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:J-cut|L-cut)(?![A-Za-z0-9_])", re.IGNORECASE), "声画衔接"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:LUFS|LUT|OCR|Room\s*Tone|Micro-Hook)(?![A-Za-z0-9_])", re.IGNORECASE), "音画处理"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:5A|A[1-5])(?![A-Za-z0-9_])", re.IGNORECASE), "阶段"),
    (re.compile(r"水桶流|漏斗流"), "推流方式"),
    (re.compile(r"爆点前置"), "开头抓重点"),
    (re.compile(r"完播率"), "看完的人数"),
    (re.compile(r"人设"), "个人形象"),
    (re.compile(r"钩子"), "开场看点"),
)


def _sanitize_plain_cn(text: Any) -> str:
    """将文本中可能混入的内部黑话或英文缩写转译为纯大白话，确保 100% 通过 validate_plain_cn。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    for pat, repl in _PLAIN_CN_REPLACEMENTS:
        s = pat.sub(repl, s)
    return s.strip()


def _validate_plain_cn_output(text: str, context: str) -> None:
    """复用仓内 plan_account_calendar.validate_plain_cn 强校验 100% 大白话零黑话。"""
    from plan_account_calendar import validate_plain_cn

    validate_plain_cn(text, context=context)


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(float(sec))))
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


def _wrap_cn_text(draw: Any, text: str, font: Any, max_width: int, max_lines: int = 2) -> List[str]:
    clean = normalize_display_glyphs(re.sub(r"\s+", " ", str(text or "")).strip())
    if not clean:
        return []
    lines: List[str] = []
    cur = ""
    for ch in clean:
        cand = cur + ch
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and len(lines) == max_lines:
        last = lines[-1]
        while len(last) > 2 and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        lines[-1] = last.rstrip("，。；、 ") + "…"
    return lines[:max_lines]


def _spoken_text_for_span(
    t_in: float,
    t_out: float,
    clip: Dict[str, Any],
    sentences: List[Dict[str, Any]],
    subtitles: List[Dict[str, Any]],
) -> str:
    """获取某分镜时间段对应的口播原话摘要（优先音频句子，次选 EDL 挂靠台词与字幕）。"""
    overlapping: List[Tuple[float, str]] = []
    for sent in sentences:
        s0 = float(sent.get("start_sec") or 0.0)
        s1 = float(sent.get("end_sec") or s0)
        ov = min(t_out, s1) - max(t_in, s0)
        txt = str(sent.get("text") or "").strip()
        if ov > 0.05 and txt:
            overlapping.append((ov, txt))
    if overlapping:
        overlapping.sort(key=lambda x: -x[0])
        joined = overlapping[0][1]
        if len(joined) < 12 and len(overlapping) > 1:
            joined = f"{joined} {overlapping[1][1]}"
        return _sanitize_plain_cn(joined)

    clip_txt = str(clip.get("sentence_text") or "").strip()
    if clip_txt:
        return _sanitize_plain_cn(clip_txt)

    for sub in subtitles:
        s0 = float(sub.get("start_sec") or 0.0)
        s1 = float(sub.get("end_sec") or s0)
        txt = str(sub.get("text") or "").strip()
        if min(t_out, s1) - max(t_in, s0) > 0.05 and txt:
            return _sanitize_plain_cn(txt)
    return "（当前段落为画面过渡或停顿）"


def _flower_or_pip_hint_for_span(
    t_in: float,
    t_out: float,
    clip: Dict[str, Any],
    visual_elements: List[Dict[str, Any]],
    fps: int,
) -> Tuple[str, str]:
    """提取对应时间段的拟配大字/小窗提示，返回 (底部完整提示, 画面右上角短徽章)。"""
    best_flower = ""
    best_ov = 0.0
    for ve in visual_elements:
        kind = str(ve.get("kind") or "")
        if kind == "indicator_sticker":
            continue
        sf = float(ve.get("start_frame") or 0) / float(max(1, fps))
        ef = float(ve.get("end_frame") or 0) / float(max(1, fps))
        ov = min(t_out, ef) - max(t_in, sf)
        txt = _sanitize_plain_cn(ve.get("text_or_asset") or "")
        if ov > best_ov and txt:
            best_ov = ov
            best_flower = txt

    pip = clip.get("pip_layout") if isinstance(clip.get("pip_layout"), dict) else {}
    pip_mode = str(pip.get("mode") or "").strip()
    has_pip = bool(pip_mode and pip_mode not in ("none", "None"))
    has_zoom = float(clip.get("punch_in_zoom") or 1.0) > 1.04
    role = str(clip.get("track_role") or "")

    badge = ""
    if has_pip:
        badge = "小窗同框"
    elif best_flower:
        badge = "重点大字"
    elif role == "code_broll":
        badge = "图解展示"
    elif has_zoom:
        badge = "拉近特写"

    if best_flower and has_pip:
        return f"拟配大字：「{best_flower[:14]}」 · 同步小窗展示", badge
    if best_flower:
        return f"拟配大字：「{best_flower[:16]}」", badge
    if has_pip:
        return "画面提示：主画面搭配小窗口同框展示", badge
    if role == "code_broll":
        return "画面提示：配合台词展示信息图解卡片", badge
    if has_zoom:
        return "画面提示：讲到重点时画面轻轻拉近", badge
    return "画面提示：干净展示当前实拍画面", badge


def _shot_label_cn(clip: Dict[str, Any]) -> str:
    role = str(clip.get("track_role") or "")
    base = _ROLE_PLAIN_CN.get(role, "实拍画面")
    purpose_cn = _sanitize_plain_cn(plain_cn_clip_purpose(clip.get("purpose"), track_role=role))
    if purpose_cn and purpose_cn != base and len(purpose_cn) <= 6 and base not in purpose_cn:
        return f"{base}·{purpose_cn}"
    return base


def select_storyboard_panels(
    edl: Dict[str, Any],
    *,
    audio_events: Optional[Dict[str, Any]] = None,
    packaging: Optional[Dict[str, Any]] = None,
    subtitles: Optional[Dict[str, Any]] = None,
    max_panels: int = 9,
    min_panels: int = 6,
) -> List[Dict[str, Any]]:
    """从 04_edl.json 按时间均匀兼顾关键段落挑选 6~9 个代表分镜格。"""
    clips = [c for c in (edl.get("clips") or []) if isinstance(c, dict)]
    fps = int(edl.get("fps") or 30)
    total_dur = float(edl.get("total_duration_sec") or 0.0)
    if total_dur <= 0.0 and clips:
        total_dur = max(float(c.get("timeline_out_sec") or 0.0) for c in clips)

    sentences = list((audio_events or {}).get("sentences") or [])
    visual_elements = list((packaging or {}).get("visual_elements") or [])
    sub_entries = list((subtitles or {}).get("entries") or [])

    eff_max = max(1, min(12, int(max_panels)))
    eff_min = max(1, min(eff_max, int(min_panels)))

    if not clips:
        return [{
            "panel_index": 1,
            "clip_id": "clip_000",
            "media_path": "",
            "timeline_in_sec": 0.0,
            "timeline_out_sec": round(max(1.0, total_dur), 2),
            "time_range_label": f"00:00–{_fmt_mmss(max(1.0, total_dur))}",
            "sample_sec": 0.0,
            "source_sample_sec": 0.0,
            "shot_label_cn": "待补充画面",
            "spoken_summary": "（当前还没有排入画面片段）",
            "flower_or_pip_hint": "画面提示：添加素材后将自动生成分镜缩略图",
            "corner_badge": "",
        }]

    selected_specs: List[Tuple[Dict[str, Any], float, float, float]] = []
    # (clip, slot_in, slot_out, sample_timeline_sec)
    if len(clips) >= eff_min:
        target_n = min(eff_max, len(clips))
        chosen_indices: List[int] = [0]
        if target_n >= 2 and len(clips) > 1:
            chosen_indices.append(len(clips) - 1)
        if target_n > 2:
            need_mid = target_n - 2
            t_start = float(clips[0].get("timeline_in_sec") or 0.0)
            t_end = float(clips[-1].get("timeline_out_sec") or total_dur or 1.0)
            used = set(chosen_indices)
            for k in range(1, need_mid + 1):
                target_t = t_start + (t_end - t_start) * (k / float(need_mid + 1))
                cands = [i for i in range(len(clips)) if i not in used]
                if not cands:
                    break

                def _cand_cost(ci: int) -> Tuple[float, int]:
                    c = clips[ci]
                    c_in = float(c.get("timeline_in_sec") or 0.0)
                    c_out = float(c.get("timeline_out_sec") or c_in)
                    c_mid = 0.5 * (c_in + c_out)
                    dist = abs(c_mid - target_t)
                    # 若某镜头有独特小窗/图解且距离很近，轻微优先展示多样性
                    bonus = 0.25 if (c.get("pip_layout") or c.get("track_role") == "code_broll") else 0.0
                    return (max(0.0, dist - bonus), ci)

                best_i = min(cands, key=_cand_cost)
                used.add(best_i)
                chosen_indices.append(best_i)
        chosen_indices = sorted(set(chosen_indices))[:target_n]
        for ci in chosen_indices:
            c = clips[ci]
            c_in = float(c.get("timeline_in_sec") or 0.0)
            c_out = float(c.get("timeline_out_sec") or (c_in + float(c.get("duration_sec") or 1.0)))
            selected_specs.append((c, c_in, c_out, 0.5 * (c_in + c_out)))
    else:
        # 镜头段数少于 6 时，按时间均匀展开至 6 格（只要片长足够），保证 3 列视觉网格饱满直观
        target_n = min(eff_max, eff_min) if total_dur >= 3.0 else len(clips)
        if target_n <= len(clips):
            for c in clips[:target_n]:
                c_in = float(c.get("timeline_in_sec") or 0.0)
                c_out = float(c.get("timeline_out_sec") or (c_in + float(c.get("duration_sec") or 1.0)))
                selected_specs.append((c, c_in, c_out, 0.5 * (c_in + c_out)))
        else:
            step = total_dur / float(target_n)
            for k in range(target_n):
                s_in = step * k
                s_out = total_dur if k == target_n - 1 else step * (k + 1)
                mid = 0.5 * (s_in + s_out)
                hit = next(
                    (
                        c for c in clips
                        if float(c.get("timeline_in_sec") or 0.0) <= mid <= float(c.get("timeline_out_sec") or 0.0) + 1e-3
                    ),
                    clips[min(len(clips) - 1, int(k * len(clips) / target_n))],
                )
                selected_specs.append((hit, s_in, s_out, mid))

    panels: List[Dict[str, Any]] = []
    for idx, (clip, s_in, s_out, sample_t) in enumerate(selected_specs, start=1):
        c_in = float(clip.get("timeline_in_sec") or 0.0)
        src_in = float(clip.get("source_in_sec") or 0.0)
        src_out = float(clip.get("source_out_sec") or (src_in + max(0.5, s_out - s_in)))
        speed = clamp_speed(clip.get("speed"), default=1.0)
        rel_offset = max(0.0, sample_t - c_in) * speed
        src_sample = min(max(src_in, src_in + rel_offset), max(src_in, src_out - 0.05))

        hint_text, badge = _flower_or_pip_hint_for_span(s_in, s_out, clip, visual_elements, fps)
        panels.append({
            "panel_index": idx,
            "clip_id": str(clip.get("clip_id") or f"clip_{idx:03d}"),
            "media_path": str(clip.get("media_path") or clip.get("source_path") or ""),
            "timeline_in_sec": round(s_in, 2),
            "timeline_out_sec": round(s_out, 2),
            "time_range_label": f"{_fmt_mmss(s_in)}–{_fmt_mmss(s_out)}",
            "sample_sec": round(sample_t, 2),
            "source_sample_sec": round(src_sample, 3),
            "shot_label_cn": _shot_label_cn(clip),
            "spoken_summary": _spoken_text_for_span(s_in, s_out, clip, sentences, sub_entries),
            "flower_or_pip_hint": hint_text,
            "corner_badge": badge,
        })
    return panels


def _center_crop_resize(img: Any, target_w: int, target_h: int) -> Any:
    """将任意横竖屏图像等比铺满并居中裁切至 (target_w, target_h)，绝不拉伸变形。"""
    from PIL import Image

    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        return Image.new("RGB", (target_w, target_h), (30, 36, 48))
    scale = max(target_w / float(iw), target_h / float(ih))
    nw = max(target_w, int(round(iw * scale)))
    nh = max(target_h, int(round(ih * scale)))
    resized = img.convert("RGB").resize((nw, nh), Image.Resampling.LANCZOS)
    x0 = max(0, (nw - target_w) // 2)
    y0 = max(0, (nh - target_h) // 2)
    return resized.crop((x0, y0, x0 + target_w, y0 + target_h))


def _make_placeholder_thumb(panel: Dict[str, Any], w: int, h: int, font_path: Optional[str]) -> Any:
    """单帧缺失或抽帧异常时的安全降级占位预览卡（清晰美观、绝不崩溃）。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (w, h), (30, 38, 54))
    draw = ImageDraw.Draw(img)
    for dy in range(h):
        t = dy / float(max(1, h - 1))
        col = (
            int(round(34 * (1.0 - t) + 18 * t)),
            int(round(44 * (1.0 - t) + 23 * t)),
            int(round(64 * (1.0 - t) + 34 * t)),
        )
        draw.line([(0, dy), (w, dy)], fill=col)

    draw.rounded_rectangle((18, 18, w - 18, h - 18), radius=14, outline=(88, 108, 142), width=2)
    f_big = get_cached_font(font_path, 32)
    f_mid = get_cached_font(font_path, 22)
    f_sm = get_cached_font(font_path, 16)
    draw.text((w // 2, int(h * 0.34)), f"第 {panel['panel_index']} 格", font=f_big, fill=(245, 197, 66), anchor="mm")
    draw.text((w // 2, int(h * 0.50)), panel["shot_label_cn"], font=f_mid, fill=(235, 240, 248), anchor="mm")
    draw.text((w // 2, int(h * 0.64)), panel["time_range_label"], font=f_sm, fill=(168, 182, 206), anchor="mm")
    draw.text((w // 2, int(h * 0.78)), "（暂以示意卡占位预览）", font=f_sm, fill=(138, 154, 178), anchor="mm")
    return img


def _extract_panel_thumb(
    panel: Dict[str, Any],
    thumb_w: int,
    thumb_h: int,
    tmp_dir: Path,
    ffmpeg_bin: Optional[str],
    font_path: Optional[str],
) -> Tuple[Any, bool]:
    """抽取单格真实视频帧/图片缩略图；失败时安全降级为清晰占位卡并标记 frame_fallback=True。"""
    from PIL import Image

    raw_mp = str(panel.get("media_path") or "").strip()
    if raw_mp:
        mp = Path(raw_mp)
        if mp.is_file():
            ext = mp.suffix.lower()
            if ext in IMAGE_EXTS:
                try:
                    dec = ensure_image_decodable(mp, cache_dir=tmp_dir) or mp
                    with Image.open(dec) as im:
                        return _center_crop_resize(im, thumb_w, thumb_h), False
                except Exception:
                    pass
            elif ffmpeg_bin:
                out_frame = tmp_dir / f"panel_{panel['panel_index']:02d}.jpg"
                sample_s = max(0.0, float(panel.get("source_sample_sec") or 0.0))
                for seek_s in (sample_s, 0.0):
                    cmd = [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{seek_s:.3f}",
                        "-i", str(mp),
                        "-frames:v", "1",
                        "-vf", f"scale='min({max(480, thumb_w)},iw)':-2",
                        "-q:v", "4",
                        str(out_frame),
                    ]
                    try:
                        res = subprocess.run(
                            cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=6,
                            check=False,
                        )
                        if res.returncode == 0 and out_frame.is_file() and out_frame.stat().st_size > 128:
                            with Image.open(out_frame) as im:
                                return _center_crop_resize(im, thumb_w, thumb_h), False
                    except Exception:
                        continue
    return _make_placeholder_thumb(panel, thumb_w, thumb_h, font_path), True


def _render_storyboard_markdown(
    panels: List[Dict[str, Any]],
    total_dur: float,
    sheet_jpg_name: str,
) -> str:
    """生成 100% 大白话分镜故事板文字版 04_storyboard.md，并经 validate_plain_cn 强校验。"""
    lines = [
        f"# 成片图文分镜故事板（共 {len(panels)} 格）",
        "",
        f"> 还没正式花时间精剪出片！这份预览一共挑出 **{len(panels)} 个关键画面**（全片总长约 **{total_dur:.1f} 秒**），"
        f"配套拼图已保存为 `{sheet_jpg_name}`，方便你一眼核对画面顺序和每段配什么话。",
        "",
        "## 逐格画面与口播核对",
        "",
    ]
    for p in panels:
        lines.append(
            f"- **第 {p['panel_index']} 格 · {p['time_range_label']} · {p['shot_label_cn']}**"
        )
        lines.append(f"  - 对应口播：{p['spoken_summary']}")
        lines.append(f"  - {p['flower_or_pip_hint']}")
    lines.extend([
        "",
        "## 怎么微调",
        "- 想换哪一格，直接回复**「第 X 格换成 XX 画面」**即可（比如“第 3 格换成门头特写”）。",
        "- 觉得整体画面顺序和口播搭配顺眼，直接回复**「这版分镜没问题，继续出片」**咱们就往下走。",
        "",
    ])
    md_text = "\n".join(lines)
    # 逐行防黑话兜底（保留 Markdown 换行与行首嵌套缩进）
    safe_lines = [
        (ln[: len(ln) - len(ln.lstrip(" "))] + _sanitize_plain_cn(ln.lstrip(" "))) if ln.strip() else ""
        for ln in md_text.splitlines()
    ]
    final_md = "\n".join(safe_lines) + "\n"
    _validate_plain_cn_output(final_md, context="04_storyboard.md")
    return final_md


def build_storyboard_sheet(
    pipeline_dir: Path,
    max_panels: int = 9,
    *,
    min_panels: int = 6,
    out_jpg: Optional[Path] = None,
    out_md: Optional[Path] = None,
) -> Dict[str, Any]:
    """在 Step 1–4 后快速生成 3 列高清故事板拼图 (04_storyboard_sheet.jpg) 与大白话文档 (04_storyboard.md)。"""
    from PIL import Image, ImageDraw

    t0 = time.monotonic()
    pdir = Path(pipeline_dir)
    edl_path = pdir / "04_edl.json"
    if not edl_path.is_file():
        raise FileNotFoundError(f"未找到剪辑表 04_edl.json：{edl_path}")

    edl = read_json(edl_path)
    ae_p = pdir / "03_audio_events.json"
    audio_events = read_json(ae_p) if ae_p.is_file() else {}
    pkg_p = pdir / "06_packaging.json"
    packaging = read_json(pkg_p) if pkg_p.is_file() else {}
    sub_p = pdir / "05_subtitles.json"
    subtitles = read_json(sub_p) if sub_p.is_file() else {}

    total_dur = float(edl.get("total_duration_sec") or audio_events.get("locked_duration_sec") or 0.0)
    panels = select_storyboard_panels(
        edl,
        audio_events=audio_events,
        packaging=packaging,
        subtitles=subtitles,
        max_panels=max_panels,
        min_panels=min_panels,
    )

    ui_font_path = find_commercial_font(
        ["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "SourceHanSerifCN-Bold.otf"],
        verified_only=True,
    )
    ffmpeg_bin = find_bin("ffmpeg")

    cols = 3
    rows = max(1, (len(panels) + cols - 1) // cols)
    W = 1200
    margin_x = 24
    gap_x = 24
    gap_y = 24
    header_h = 124
    footer_h = 56
    card_w = (W - margin_x * 2 - gap_x * (cols - 1)) // cols
    thumb_w = card_w - 24
    thumb_h = 340
    card_h = 46 + thumb_h + 126
    H = header_h + rows * card_h + (rows - 1) * gap_y + 32 + footer_h

    # 并行抽取各格真实帧（缺帧/异常自动安全降级占位卡）
    thumbs: List[Tuple[Any, bool]] = []
    with tempfile.TemporaryDirectory(prefix="svs_sb_") as td:
        tmp_dir = Path(td)
        max_workers = min(6, max(1, len(panels)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(_extract_panel_thumb, p, thumb_w, thumb_h, tmp_dir, ffmpeg_bin, ui_font_path)
                for p in panels
            ]
            thumbs = [f.result() for f in futs]

    sheet = Image.new("RGB", (W, H), (14, 17, 24))
    draw = ImageDraw.Draw(sheet)

    # 顶部抬头条
    draw.rectangle((0, 0, W, header_h - 14), fill=(21, 26, 38))
    draw.line([(0, header_h - 14), (W, header_h - 14)], fill=(48, 58, 82), width=2)
    head_title = f"成片分镜故事板预览 · 共 {len(panels)} 格（全长约 {total_dur:.1f} 秒）"
    head_sub = "想换哪一格，直接回复「第 X 格换成 XX 画面」即可 · 看顺眼再正式出片"
    f_h1, h1_fit = fit_text_line(draw, head_title, ui_font_path, max_width=W - 56, max_size=34, min_size=22)
    f_h2, h2_fit = fit_text_line(draw, head_sub, ui_font_path, max_width=W - 56, max_size=20, min_size=14)
    draw.text((28, 24), h1_fit, font=f_h1, fill=(248, 250, 252))
    draw.text((28, 70), h2_fit, font=f_h2, fill=(176, 192, 214))

    f_badge = get_cached_font(ui_font_path, 15)
    f_spoken = get_cached_font(ui_font_path, 17)
    f_hint = get_cached_font(ui_font_path, 15)

    for idx, (panel, (thumb_im, is_fallback)) in enumerate(zip(panels, thumbs)):
        panel["frame_fallback"] = bool(is_fallback)
        r_idx, c_idx = divmod(idx, cols)
        x0 = margin_x + c_idx * (card_w + gap_x)
        y0 = header_h + r_idx * (card_h + gap_y)
        x1 = x0 + card_w
        y1 = y0 + card_h

        draw.rounded_rectangle((x0, y0, x1, y1), radius=18, fill=(24, 30, 44), outline=(54, 66, 92), width=2)

        # 顶部信息栏：第 X 格 · 00:03–00:07 · 镜头标签
        top_txt = f"第 {panel['panel_index']} 格 · {panel['time_range_label']} · {panel['shot_label_cn']}"
        f_top, top_fit = fit_text_line(draw, top_txt, ui_font_path, max_width=card_w - 24, max_size=17, min_size=13)
        draw.text((x0 + 12, y0 + 13), top_fit, font=f_top, fill=(245, 208, 86))

        # 中间画面缩略图（圆角贴图）
        tx0, ty0 = x0 + 12, y0 + 44
        mask = Image.new("L", (thumb_w, thumb_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, thumb_w - 1, thumb_h - 1), radius=12, fill=255)
        sheet.paste(thumb_im, (tx0, ty0), mask)
        draw.rounded_rectangle((tx0, ty0, tx0 + thumb_w - 1, ty0 + thumb_h - 1), radius=12, outline=(72, 86, 114), width=1)

        # 右上角效果胶囊徽章
        badge_txt = str(panel.get("corner_badge") or "").strip()
        if badge_txt:
            bw = int(draw.textlength(badge_txt, font=f_badge)) + 18
            bx1 = tx0 + thumb_w - 10
            bx0 = bx1 - bw
            by0 = ty0 + 10
            draw.rounded_rectangle((bx0, by0, bx1, by0 + 26), radius=10, fill=(18, 24, 36), outline=(245, 197, 66), width=1)
            draw.text((bx0 + bw // 2, by0 + 13), badge_txt, font=f_badge, fill=(250, 224, 120), anchor="mm")

        # 底部口播原话摘要（最多 2 行）+ 拟配花字/小窗提示（1 行）
        text_y = ty0 + thumb_h + 12
        spoken_lines = _wrap_cn_text(draw, f"口播：{panel['spoken_summary']}", f_spoken, card_w - 24, max_lines=2)
        for ln in spoken_lines:
            draw.text((x0 + 12, text_y), ln, font=f_spoken, fill=(238, 244, 252))
            text_y += 25

        hint_y = y1 - 36
        draw.line([(x0 + 12, hint_y - 8), (x1 - 12, hint_y - 8)], fill=(45, 56, 78), width=1)
        f_h_fit, hint_fit = fit_text_line(draw, panel["flower_or_pip_hint"], ui_font_path, max_width=card_w - 24, max_size=15, min_size=12)
        draw.text((x0 + 12, hint_y), hint_fit, font=f_h_fit, fill=(134, 214, 246))

    # 底部温和说明
    foot_txt = "本图仅用于提前核对镜头顺序与口播搭配，正式出片时将自动叠加你选定的字幕与画面风格。"
    f_foot, foot_fit = fit_text_line(draw, foot_txt, ui_font_path, max_width=W - 56, max_size=17, min_size=13)
    draw.text((W // 2, H - footer_h // 2), foot_fit, font=f_foot, fill=(148, 163, 184), anchor="mm")

    jpg_path = Path(out_jpg) if out_jpg else (pdir / "04_storyboard_sheet.jpg")
    md_path = Path(out_md) if out_md else (pdir / "04_storyboard.md")
    jpg_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)

    sheet.save(jpg_path, format="JPEG", quality=91, optimize=True)
    md_text = _render_storyboard_markdown(panels, total_dur, jpg_path.name)
    md_path.write_text(md_text, encoding="utf-8")

    elapsed = round(time.monotonic() - t0, 3)
    print(f"[storyboard] 图文分镜故事板已生成（{len(panels)} 格，耗时 {elapsed:.2f}s）-> {jpg_path} & {md_path}")
    return {
        "sheet_jpg": str(jpg_path),
        "storyboard_md": str(md_path),
        "panel_count": len(panels),
        "panels": panels,
        "elapsed_sec": elapsed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 6~9 格图文分镜故事板（04_storyboard_sheet.jpg & 04_storyboard.md）")
    parser.add_argument("--pipeline-dir", required=True, type=Path, help="流水线目录（需含 04_edl.json）")
    parser.add_argument("--max-panels", type=int, default=9, help="最大分镜格数（默认 9，范围 1~12）")
    parser.add_argument("--min-panels", type=int, default=6, help="片长足够时的最少分镜格数（默认 6）")
    parser.add_argument("--out-jpg", type=Path, default=None, help="可选：自定义故事板拼图输出路径")
    parser.add_argument("--out-md", type=Path, default=None, help="可选：自定义大白话分镜文档输出路径")
    args = parser.parse_args()
    build_storyboard_sheet(
        args.pipeline_dir,
        max_panels=args.max_panels,
        min_panels=args.min_panels,
        out_jpg=args.out_jpg,
        out_md=args.out_md,
    )


if __name__ == "__main__":
    main()
