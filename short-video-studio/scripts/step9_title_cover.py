#!/usr/bin/env python3
"""
[Step 9: 黄金封面帧优选 + 已调色风格同步封套 + 像素测宽防破框 + 去套话标题]
1. 单次批抽策略减少子进程开销，优先对选出帧施加 Step 7 调色滤镜保持封面/成片影调一致。
2. 彻底清除“深蓝底+5px粗黄框”模板味，按 style_id 同步 resolve_style_palette 色板。
3. 使用 Pillow textbbox 动态缩字控制副标签胶囊与主大字宽度，100% 保证落入 SAFE_ZONE 与 3:4 窗内。
4. 避开 CTA 词摘取有效关键短语，防止拼接出“只做【评论区】？”等病句。
输出：pipeline/09_title_cover.md, pipeline/09_title_cover.json, pipeline/09_cover.jpg, pipeline/09_cover_3x4.jpg
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import face_framing
from common import (
    ASSETS_DIR,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    SAFE_ZONE,
    SCRIPTS_DIR,
    SUBSKILLS_DIR,
    bbox_iou,
    contrast_ratio,
    detect_active_agent,
    detect_browser_renderer,
    find_bin,
    find_commercial_font,
    fit_text_line,
    get_cached_font,
    hex_to_rgba,
    load_style_applied,
    load_style_spectrum_entry,
    load_typography_cover_rules,
    maybe_reexec_in_venv,
    read_json,
    run_cmd,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

from generate_code_broll import resolve_style_palette

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
from vision_inspector import compute_laplacian_sharpness, inspect_images, segment_person_mask
from text_utils import (
    cut_at_word_boundary as _tu_cut_at_word_boundary,
    semantic_trim as _tu_semantic_trim,
    strip_dangling_tail as _tu_strip_dangling_tail,
    tokenize_zh as _tu_tokenize_zh,
)

_CTA_STOP_KWS = {"评论区", "点赞", "关注", "私信", "门店地址", "戳链接", "收藏"}


def _fit_text(
    draw: Any,
    text: str,
    font_path: Optional[str],
    start_size: int,
    max_width: int,
    min_size: int = 24,
    *,
    stroke_width: int = 0,
    shadow_dx: int = 0,
    draw_x: Optional[int] = None,
    max_right: Optional[int] = None,
) -> Tuple[Any, str]:
    eff_max_w = int(max_width)
    if draw_x is not None:
        right_limit = int(max_right) if max_right is not None else int(SAFE_ZONE["x_max"])
        eff_max_w = min(eff_max_w, max(16, right_limit - int(draw_x) - 20))
    return fit_text_line(
        draw,
        str(text or ""),
        font_path,
        max_width=eff_max_w,
        max_size=start_size,
        min_size=min_size,
        stroke_width=stroke_width,
        shadow_dx=shadow_dx,
    )


_HERO_COVER_SCENE_TAGS = (
    "门头", "招牌", "迎宾", "红毯", "横幅", "展厅", "门店", "外景",
    "真人出镜", "全景", "主角", "招牌菜", "成品", "特写", "logo", "大堂",
)
_DOC_CLUTTER_SCENE_TAGS = ("折页", "画册", "纸质", "表单", "清单")


def _load_visual_index_tags(pipeline_dir: Path) -> Dict[str, List[str]]:
    vi_p = pipeline_dir / "00_visual_index.json"
    out: Dict[str, List[str]] = {}
    if not vi_p.is_file():
        return out
    try:
        clips = read_json(vi_p).get("clips") or []
    except Exception:
        return out
    for vc in clips:
        if not isinstance(vc, dict):
            continue
        tags: List[str] = []
        for field in ("semantic_tags", "tags"):
            vals = vc.get(field)
            if isinstance(vals, list):
                tags.extend(str(v).strip() for v in vals if str(v).strip())
        desc = str(vc.get("description") or "").strip()
        if desc:
            tags.append(desc)
        if not tags:
            continue
        for k_name in ("filename", "file", "source_path"):
            raw = str(vc.get(k_name) or "").strip()
            if raw:
                out[_norm_media_key(raw)] = tags
    return out


def pick_best_cover_frame(
    edl: Dict[str, Any],
    pipeline_dir: Path,
    work_dir: Path,
    color_plan: Optional[Dict[str, Any]] = None,
    audio_events: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Path], Dict[str, Any]]:
    """结合全片情绪峰值句 + 开篇实拍镜头抽帧最多 12 张，以人脸眼部局部对焦锐度 + 自然睁眼优选黄金封面帧，并同步 Step 7 调色。"""
    ffmpeg = find_bin("ffmpeg")
    clips = edl.get("clips", [])
    if not ffmpeg or not clips:
        return None, {"score": 0.0, "face_bbox": None, "reason": "no_media"}

    real_clips = [c for c in clips if c.get("track_role") != "code_broll" and Path(c["media_path"]).exists()]
    pool = real_clips or [c for c in clips if Path(c["media_path"]).exists()]
    if not pool:
        return None, {"score": 0.0, "face_bbox": None, "reason": "no_existing_file"}

    # 真人出镜镜头优先入池（至少涵盖开篇/中段 A-roll），避免毛坯/无人背影夺走封面
    aroll_pool = [c for c in pool if c.get("track_role") == "a_roll"]
    selected_clips: List[Dict[str, Any]] = []
    seen_cids: set[str] = set()
    for c in (aroll_pool[:4] + pool[:4]):
        if c["clip_id"] not in seen_cids:
            selected_clips.append(c)
            seen_cids.add(c["clip_id"])
        if len(selected_clips) >= 6:
            break
    if audio_events:
        high_sents = [
            s for s in (audio_events.get("sentences") or [])
            if s.get("emotion_or_info") in ("hook", "twist", "persona") or (s.get("keywords") and len(s.get("keywords", [])) >= 2)
        ]
        for hs in high_sents[:4]:
            hs_t = float(hs.get("start_sec", 0.0))
            hit_c = next((c for c in (aroll_pool or pool) if float(c.get("timeline_in_sec", 0.0)) <= hs_t <= float(c.get("timeline_out_sec", 0.0))), None)
            if hit_c and hit_c["clip_id"] not in seen_cids:
                selected_clips.append(hit_c)
                seen_cids.add(hit_c["clip_id"])
            if len(selected_clips) >= 8:
                break

    vf_by_cid = {p["clip_id"]: p.get("vf_filter") for p in (color_plan or {}).get("clip_plans", []) if p.get("apply_color_grade")}
    candidates: List[Tuple[Path, float, str, Optional[str], float]] = []

    for c_idx, c in enumerate(selected_clips):
        c_in = float(c.get("source_in_sec", 0.0))
        c_out = float(c.get("source_out_sec", c_in + 1.0))
        span = max(0.1, c_out - c_in)
        offsets = [0.08, span * 0.45, span * 0.80] if c_idx == 0 else [span * 0.35, span * 0.65]
        for off in offsets:
            if len(candidates) >= 12:
                break
            ts = min(max(0.0, c_out - 0.03), max(0.0, c_in + off))
            out_png = work_dir / f"cand_{len(candidates):02d}.png"
            run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{ts:.3f}", "-i", c["media_path"],
                "-frames:v", "1",
                "-vf", _cover_vf_with_face(str(c.get("media_path") or ""), ts),
                str(out_png),
            ], check=False)
            if out_png.exists():
                candidates.append((out_png, round(float(c.get("timeline_in_sec", 0.0)) + off, 2), c["clip_id"], c["media_path"], ts))
        if len(candidates) >= 12:
            break

    if not candidates:
        return None, {"score": 0.0, "face_bbox": None, "reason": "extract_failed"}

    man_p = pipeline_dir / "01_manifest.json"
    saliency_by_mp: Dict[str, Dict[str, Any]] = {}
    if man_p.is_file():
        try:
            for it in read_json(man_p).get("items") or []:
                if it.get("normalized_mp4") and isinstance(it.get("saliency_bbox"), dict):
                    saliency_by_mp[str(it["normalized_mp4"])] = it["saliency_bbox"]
        except Exception:
            pass

    def _filter_primary_faces(face_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for f in face_list or []:
            bb = f.get("bbox") if isinstance(f, dict) else None
            if not isinstance(bb, dict):
                continue
            bw = float(bb.get("w", 0.0))
            bh = float(bb.get("h", 0.0))
            norm_area = (bw * bh) if max(bw, bh, float(bb.get("x", 0.0)), float(bb.get("y", 0.0))) <= 1.05 else ((bw * bh) / float(CANVAS_WIDTH * CANVAS_HEIGHT))
            if norm_area >= 0.015:
                kept.append(f)
        return kept

    vis_map = inspect_images([p for p, _, _, _, _ in candidates])
    sharps = []
    for p, _, _, _, _ in candidates:
        vr = vis_map.get(str(p), {})
        faces_c = _filter_primary_faces(vr.get("faces") or [])
        with Image.open(p) as im:
            rgb_arr = np.asarray(im.convert("RGB"))
        full_sh = compute_laplacian_sharpness(rgb_arr)
        if faces_c:
            fb = faces_c[0]["bbox"]
            h_i, w_i = rgb_arr.shape[:2]
            x0 = max(0, int(float(fb["x"]) * w_i))
            y0 = max(0, int(float(fb["y"]) * h_i))
            x1 = min(w_i, max(x0 + 16, int((float(fb["x"]) + float(fb["w"])) * w_i)))
            y1 = min(h_i, max(y0 + 16, int((float(fb["y"]) + float(fb["h"])) * h_i)))
            face_sh = compute_laplacian_sharpness(rgb_arr[y0:y1, x0:x1])
            sharps.append(round(face_sh * 0.70 + full_sh * 0.30, 2))
        else:
            sharps.append(full_sh)
    s_min, s_max = min(sharps), max(sharps)

    has_clear_face_cands = any(
        bool(_filter_primary_faces((vis_map.get(str(p), {}) or {}).get("faces") or []))
        for p, _, _, _, _ in candidates
    )
    vi_tags_by_key = _load_visual_index_tags(pipeline_dir) if not has_clear_face_cands else {}
    opening_cids = {c.get("clip_id") for c in pool[:2] if c.get("clip_id")} if len(pool) >= 2 else set()

    best_idx = 0
    best_score = -1.0
    best_face: Optional[Dict[str, float]] = None
    best_has_real_face = False
    best_detail = ""

    for idx, ((p, tl_sec, cid, mp_s, _), sh) in enumerate(zip(candidates, sharps)):
        s_norm = (sh - s_min) / max(1e-4, s_max - s_min) if s_max > s_min else 0.7
        vr = vis_map.get(str(p), {})
        faces = _filter_primary_faces(vr.get("faces") or [])
        if has_clear_face_cands and not faces:
            # 片中有清晰正面人脸帧时，强制剔除无人背影/毛坯空镜，绝不挑工地背影当封面
            continue
        f_bb = None
        if faces:
            f0 = faces[0]
            f_bb = f0.get("bbox")
            eye_r = float(f0.get("eye_open_ratio", 0.24))
            mouth_r = float(f0.get("mouth_open_ratio", 0.15))
            area_f = float(f_bb.get("w", 0.2)) * float(f_bb.get("h", 0.2)) if isinstance(f_bb, dict) else 0.08
            if eye_r < 0.13:
                face_score = 0.15
            elif mouth_r > 0.42:
                face_score = 0.48
            else:
                face_score = min(1.0, 0.72 + (eye_r - 0.13) * 1.8 + min(0.12, area_f))
        else:
            f_bb = saliency_by_mp.get(str(mp_s or ""))
            face_score = 0.55

        comp_score = 0.85
        if f_bb:
            fy_c = float(f_bb["y"]) + float(f_bb["h"]) * 0.5
            if fy_c > 1.0:
                fy_c /= float(CANVAS_HEIGHT)
            comp_score = 1.0 if 0.22 <= fy_c <= 0.65 else 0.55

        scene_bonus = 0.0
        if not has_clear_face_cands:
            if vi_tags_by_key:
                clip_blob = " ".join(vi_tags_by_key.get(_norm_media_key(str(mp_s or "")), []))
                clip_blob_l = clip_blob.lower()
                hero_hits = sum(1 for kw in _HERO_COVER_SCENE_TAGS if kw in clip_blob_l)
                if hero_hits > 0:
                    scene_bonus += min(0.18, 0.06 * hero_hits)
                elif any(kw in clip_blob_l for kw in _DOC_CLUTTER_SCENE_TAGS):
                    scene_bonus -= 0.05
            if cid in opening_cids:
                scene_bonus += 0.04

        total = 0.42 * s_norm + 0.43 * face_score + 0.15 * comp_score + scene_bonus
        if total > best_score:
            best_score = total
            best_idx = idx
            best_face = f_bb
            best_has_real_face = bool(faces)
            best_detail = f"clip={cid}@{tl_sec}s sharp={sh:.0f} face={face_score:.2f}"

    chosen_path, chosen_t, chosen_cid, chosen_mp, chosen_src_ts = candidates[best_idx]
    chosen_clip = next((c for c in selected_clips if c.get("clip_id") == chosen_cid), {})
    vf_grade = vf_by_cid.get(chosen_cid)
    if vf_grade:
        graded_png = work_dir / "best_graded.png"
        run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{chosen_src_ts:.3f}", "-i", chosen_mp,
            "-frames:v", "1",
            "-vf", f"{vf_grade}," + _cover_vf_with_face(str(chosen_mp), chosen_src_ts),
            str(graded_png),
        ], check=False)
        if graded_png.exists():
            chosen_path = graded_png

    return chosen_path, {
        "score": round(best_score, 3),
        "best_frame_sec": chosen_t,
        "best_clip_id": chosen_cid,
        "face_bbox": best_face,
        "has_real_face": best_has_real_face,
        "is_code_broll": bool(chosen_clip.get("track_role") == "code_broll" or chosen_clip.get("source_is_code_scene")),
        "graded_matched": bool(vf_grade),
        "detail": best_detail,
    }


def _cover_vf_with_face(media_path: str, at_sec: float) -> str:
    """封面/首帧的裁切同样以人脸为中心：横屏素材居中裁会把头切掉，封面是最贵的一帧。"""
    try:
        anchor = face_framing.anchor_for(media_path, float(at_sec), 1.0)
    except Exception:
        anchor = None
    return face_framing.cover_crop_vf(CANVAS_WIDTH, CANVAS_HEIGHT, anchor)


def _choose_cover_card_y(face_bbox: Optional[Dict[str, float]], card_h: int = 340) -> int:
    """在 9:16 SAFE_ZONE 与 3:4 窗 [240, 1680] 内选与人脸重叠最小的 Y 坐标。"""
    cand_ys = [280, 980, 340, 880, 1080, 240]
    if not face_bbox:
        return 300
    fx, fy, fw, fh = float(face_bbox["x"]), float(face_bbox["y"]), float(face_bbox["w"]), float(face_bbox["h"])
    if max(fx, fy, fw, fh) <= 1.01:
        f_px = {"x": fx * CANVAS_WIDTH, "y": fy * CANVAS_HEIGHT, "w": fw * CANVAS_WIDTH, "h": fh * CANVAS_HEIGHT}
    else:
        f_px = {"x": fx, "y": fy, "w": fw, "h": fh}
    best_y = cand_ys[0]
    best_iou = 999.0
    for cy in cand_ys:
        c_box = {"x": 80.0, "y": float(cy), "w": 780.0, "h": float(card_h)}
        iou = bbox_iou(c_box, f_px)
        if iou < best_iou:
            best_iou = iou
            best_y = cy
        if iou == 0.0:
            break
    return best_y


def _render_ui_safe_preview(composed: Image.Image, out_path: Path) -> None:
    """生成叠加抖音/小红书平台交互区半透明红区与安全区绿框的验收预览图。"""
    ov = Image.new("RGBA", composed.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    # 顶部搜索与返回区 y < 160
    d.rectangle([0, 0, CANVAS_WIDTH, SAFE_ZONE["y_min"]], fill=(239, 68, 68, 80))
    # 右侧互动按钮区 x > 880
    d.rectangle([SAFE_ZONE["x_max"], SAFE_ZONE["y_min"], CANVAS_WIDTH, SAFE_ZONE["y_max"]], fill=(239, 68, 68, 90))
    # 底部文案与进度条区 y > 1480
    d.rectangle([0, SAFE_ZONE["y_max"], CANVAS_WIDTH, CANVAS_HEIGHT], fill=(239, 68, 68, 105))
    # 合法安全区绿线框
    d.rectangle([SAFE_ZONE["x_min"], SAFE_ZONE["y_min"], SAFE_ZONE["x_max"], SAFE_ZONE["y_max"]], outline=(34, 197, 94, 230), width=4)
    Image.alpha_composite(composed.convert("RGBA"), ov).convert("RGB").save(out_path, quality=88)


def _make_attribution_code(pipeline_dir: Path, title_seed: str, style_id: Optional[str] = "") -> str:
    """生成确定性发布复盘归因码 SVS-YYYYMMDD-XXXX。"""
    day_str = datetime.now().strftime("%Y%m%d")
    raw = f"{pipeline_dir.name}|{style_id or ''}|{title_seed or ''}"
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:4].upper()
    return f"SVS-{day_str}-{suffix}"


def write_publish_ops_doc(
    pipeline_dir: Path,
    attribution_code: str,
    preferred_title: str,
    style_id: Optional[str] = None,
    track: str = "store",
) -> Path:
    """输出发布前 3 秒静音三问自测卡与复盘归因码单 `09_publish_ops.md`（100% 大白话，无绝对路径或脚本命令）。"""
    track_cn = "实体店同城获客" if track == "store" else "个人博主涨粉"
    lines = [
        "# 发布前 3 秒自测卡与复盘归因码",
        "",
        f"- **本次出片归因码**：`{attribution_code}`",
        f"- **账号方向**：{track_cn}",
        f"- **推荐主标题**：{preferred_title}",
        "",
        "## 一、发前 3 秒静音三问自测（关掉声音过一遍，只要 15 秒）",
        "1. [ ] **关掉声音看前 3 秒**：不听解说词，单看开场画面和顶部大字，路人能不能一秒看懂你在讲什么事？",
        "2. [ ] **小图清不清楚**：把 `09_cover_3x4.jpg` 缩到手机列表大小（或看 `09_ui_safe_preview.jpg`），人脸和封面字有没有被平台按钮挡住？",
        "3. [ ] **片尾收住没有**：看到最后一帧时，观众知不知道接下来该点赞、评论还是私信到店？",
        "",
        "## 二、发布后 48 小时复盘填报（把后台数字贴给我即可追踪病因）",
        f"- 记录归因码 `{attribution_code}`，发布满两天后把后台看到的**播放量、前 3 秒留住人数、完整看完人数、点赞评论和私信数**连同该归因码发给我即可自动入库复盘。",
        "",
    ]
    out_p = pipeline_dir / "09_publish_ops.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    return out_p


MARKETING_CLICHE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"做好[「“\"].*?[」”\"][，,]?\s*(?:这处|先盯紧|少走弯路)"),
    re.compile(r"为什么大家总在[「“\"].*?[」”\"]上吃亏"),
    re.compile(r"看完就明白"),
    re.compile(r"收藏备用\s*[｜|]"),
    re.compile(r"一次看懂"),
    re.compile(r"1️⃣\s*先看核心现象"),
    re.compile(r"2️⃣\s*再看容易忽略的细节"),
    re.compile(r"建议先收藏[，,]?\s*下次真用到"),
    re.compile(r"很多人问过[「“\"].*?[」”\"]到底怎么判断"),
    re.compile(r"围绕[「“\"].*?[」”\"]讲透"),
    re.compile(r"做[「“\"].*?[」”\"]别忽略"),
    re.compile(r"本期视频按真实细节逐层拆解"),
    re.compile(r"【深度拆解】"),
    re.compile(r"从原理到细节讲透"),
    re.compile(r"用可核验细节还原真相"),
    re.compile(r"完整过程与常见误区"),
    re.compile(r"附核对清单"),
    re.compile(r"你平时遇到过类似情况吗[？?]\s*评论区聊聊"),
    re.compile(r"下期优先拆解"),
    re.compile(r"关于[^，,。！？!?]{1,12}[，,]?\s*很多人忽略这步"),
    re.compile(r"这处[「“\"].*?[」”\"]细节最关键"),
)

_FACT_NUMBER_RE = re.compile(
    r"(?:[0-9]+(?:\.[0-9]+)?\s*(?:万|亿|%|％|倍|度|平|平米|平方米|斤|克|公斤|元|块|年|个月|月|天|小时|分钟|秒|次|道|步|条|家|间|人|折|成|米|厘米|毫米|毫升|升|分贝|帧|fps|dB|Hz|kHz|MHz|GHz|GB|TB|W|V|K|k|mAh)"
    r"|[一二两三四五六七八九十百千万亿]{1,5}(?:万|亿|倍|度|平|斤|元|块|年|个月|天|小时|分钟|次|道|步|条|家|间|折|成))"
)
_CONTRAST_CLAUSE_RE = re.compile(
    r"(?:不是|并非|唔系|唔係|而是|其实|反而|居然|竟然|结果|差了|相差|省了|省下|亏了|赔了|少了|多了|才发现|真相|别再|千万别|≠|超过|不到|只要|只需)"
)


def contains_marketing_cliche(text: str) -> Optional[str]:
    """检测文本是否命中营销号废话模板；命中返回匹配片段，干净返回 None。"""
    s = str(text or "")
    for pat in MARKETING_CLICHE_PATTERNS:
        m = pat.search(s)
        if m:
            return m.group(0)
    return None


def _norm_track_text(text: str) -> str:
    """归一化用于视/听/文三轨重合度审计的纯字符流。"""
    s = str(text or "").strip().lower()
    s = re.sub(r"[\s,，。！？!?、；;：:·|｜/\\\-_—「」『』“”\"'()（）【】\[\]✕✓≠→]+", "", s)
    return s


def _longest_common_substring_len(a: str, b: str) -> int:
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for ca in a:
        curr = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            if ca == cb:
                v = prev[j - 1] + 1
                curr[j] = v
                if v > best:
                    best = v
        prev = curr
    return best


def _char_jaccard(a: str, b: str) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _extract_fact_signals(
    sentences: Sequence[Dict[str, Any]],
    raw_intel: Optional[Dict[str, Any]] = None,
    keywords: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    从 `00_raw_intel.json`（一手客诉原话 / 物证数字 / Objection Graph / 可核验事实台账）
    与 `03_audio_events.json` 中提取高信噪比的事实、具体数字与冲突事件短句，
    作为去模板化标题、正文与黄金 3 秒三轨互补改写的唯一真实料源。
    """
    intel = raw_intel if isinstance(raw_intel, dict) else {}
    sents = [s for s in (sentences or []) if isinstance(s, dict) and str(s.get("text") or "").strip()]
    clean_clauses = _extract_clean_clauses(list(sents), max_sentences=max(8, len(sents)))
    clean_kws = _clean_cover_keywords(list(sents), list(keywords) if keywords else None)

    customer_quotes: List[str] = []
    evidence_items: List[str] = []
    intel_numbers: List[str] = []

    def _push_unique(bucket: List[str], val: Any, max_len: int = 36) -> None:
        raw_s = str(val or "").strip()
        if not raw_s:
            return
        cleaned = _strip_cover_dangling_tail(
            _trim_sentence_boundary(_strip_leading_meta_intro(_normalize_unpunctuated_copula(raw_s)), max_len),
            min_len=2,
        )
        if not cleaned or len(cleaned) < 2:
            return
        if contains_marketing_cliche(cleaned):
            return
        if cleaned not in bucket:
            bucket.append(cleaned)

    for obj in (intel.get("objection_graph") or []):
        if not isinstance(obj, dict):
            continue
        _push_unique(customer_quotes, obj.get("customer_quote"), max_len=26)
        raw_ev = obj.get("concrete_evidence")
        if isinstance(raw_ev, (list, tuple)):
            ev_list = [str(x or "").strip() for x in raw_ev if str(x or "").strip()]
        elif isinstance(raw_ev, str) and raw_ev.strip():
            ev_list = [raw_ev.strip()]
        else:
            ev_list = []
        for ev_item in ev_list:
            _push_unique(evidence_items, ev_item, max_len=32)
            for m in _FACT_NUMBER_RE.finditer(ev_item):
                tok = m.group(0).strip()
                if tok and tok not in intel_numbers:
                    intel_numbers.append(tok)

    for q in (intel.get("customer_questions") or []):
        _push_unique(customer_quotes, q, max_len=26)
    for rp in (intel.get("raw_pain_phrases") or []):
        if isinstance(rp, dict):
            _push_unique(customer_quotes, rp.get("quote"), max_len=26)
        elif isinstance(rp, str):
            _push_unique(customer_quotes, rp, max_len=26)

    for item in (intel.get("verifiable_facts_ledger") or []):
        txt_f = (
            str(item.get("fact") or item.get("text") or item.get("claim") or item.get("evidence") or "").strip()
            if isinstance(item, dict) else str(item or "").strip()
        )
        _push_unique(evidence_items, txt_f, max_len=34)
        for m in _FACT_NUMBER_RE.finditer(txt_f):
            tok = m.group(0).strip()
            if tok and tok not in intel_numbers:
                intel_numbers.append(tok)

    for pa in (intel.get("proof_assets") or []):
        if not isinstance(pa, dict):
            continue
        for num in (pa.get("extracted_numbers") or []):
            ns = str(num or "").strip()
            if ns and ns not in intel_numbers:
                intel_numbers.append(ns)
        for fct in (pa.get("extracted_facts") or []):
            fs = str(fct or "").strip()
            _push_unique(evidence_items, fs, max_len=34)
            for m in _FACT_NUMBER_RE.finditer(fs):
                tok = m.group(0).strip()
                if tok and tok not in intel_numbers:
                    intel_numbers.append(tok)

    script_numbers: List[Tuple[str, str]] = []
    contrast_clauses: List[str] = []
    question_clauses: List[str] = []
    event_clauses: List[str] = []

    for s in sents:
        raw_t = str(s.get("text") or "").strip()
        if not raw_t:
            continue
        if ("?" in raw_t or "？" in raw_t) and len(raw_t) >= 5:
            _push_unique(question_clauses, raw_t, max_len=28)
        for part in re.split(r"[。！？!?\n]+", raw_t):
            p = part.strip()
            if not p:
                continue
            cleaned_p = _strip_cover_dangling_tail(
                _trim_sentence_boundary(_strip_leading_meta_intro(_normalize_unpunctuated_copula(p)), 30),
                min_len=3,
            )
            if not cleaned_p or len(cleaned_p) < 3 or _is_weak_cover_line(cleaned_p, sentences=list(sents)):
                continue
            if cleaned_p not in event_clauses:
                event_clauses.append(cleaned_p)
            if _CONTRAST_CLAUSE_RE.search(cleaned_p) and cleaned_p not in contrast_clauses:
                contrast_clauses.append(cleaned_p)
            for m in _FACT_NUMBER_RE.finditer(cleaned_p):
                tok = m.group(0).strip()
                if tok and all(x[0] != tok for x in script_numbers):
                    script_numbers.append((tok, cleaned_p))

    for cl in clean_clauses:
        if cl and cl not in event_clauses and not _is_weak_cover_line(cl, sentences=list(sents)):
            event_clauses.append(cl)
        if cl and _CONTRAST_CLAUSE_RE.search(cl) and cl not in contrast_clauses:
            contrast_clauses.append(cl)

    pain_keywords = [
        str(k).strip() for k in (intel.get("pain_keywords") or [])
        if str(k).strip() and len(str(k).strip()) >= 2
    ]

    return {
        "customer_quotes": customer_quotes,
        "evidence_items": evidence_items,
        "intel_numbers": intel_numbers,
        "script_numbers": script_numbers,
        "contrast_clauses": contrast_clauses,
        "question_clauses": question_clauses,
        "event_clauses": event_clauses,
        "keywords": clean_kws,
        "pain_keywords": pain_keywords,
    }


def audit_three_track_complementarity(
    visual_cue: str,
    opening_text: str,
    first_spoken_line: str,
    *,
    sentences: Optional[List[Dict[str, Any]]] = None,
    raw_intel: Optional[Dict[str, Any]] = None,
    max_jaccard: float = 0.50,
    max_lcs_ratio: float = 0.55,
) -> Dict[str, Any]:
    """
    黄金 3 秒「视 / 听 / 文三轨错位互补协议」审计与自动纠偏：
    - 计算首帧大字 (`opening_text`) 与第一句口播 (`first_spoken_line`) 的字符 Jaccard、
      最长公共子串重合率 (`lcs_ratio`) 及直接子串复读；
    - 当重合率超标（画面大字沦为第一句口播的逐字复读机）时，自动优先用
      「真实数字/物证 -> 后段反常识结果 -> 信息缺口悬念锚点」改写首帧大字，
      强制在视/听/文之间制造信息缺口，并将审计结果落盘 `09_title_cover.json`。
    """
    vis_str = str(visual_cue or "").strip()
    orig_open = str(opening_text or "").strip()
    spoken_str = str(first_spoken_line or "").strip()

    def _measure_pair(open_s: str, spk_s: str) -> Tuple[float, float, bool]:
        na = _norm_track_text(open_s)
        nb = _norm_track_text(spk_s)
        if not na or not nb:
            return 0.0, 0.0, False
        jac = _char_jaccard(na, nb)
        lcs = _longest_common_substring_len(na, nb)
        lcs_r = lcs / float(max(1, min(len(na), len(nb))))
        is_sub = len(na) >= 3 and (na in nb or nb in na)
        return jac, lcs_r, is_sub

    jac0, lcs0, sub0 = _measure_pair(orig_open, spoken_str)
    vis_jac = _char_jaccard(_norm_track_text(vis_str), _norm_track_text(orig_open))
    overlap_detected = bool(
        orig_open and spoken_str and (jac0 >= max_jaccard or lcs0 >= max_lcs_ratio or sub0)
    )

    if not overlap_detected:
        return {
            "passed": True,
            "overlap_detected": False,
            "rewritten": False,
            "original_opening_text": orig_open,
            "final_opening_text": orig_open,
            "visual_cue": vis_str,
            "first_spoken_line": spoken_str,
            "char_jaccard": round(jac0, 4),
            "lcs_ratio": round(lcs0, 4),
            "final_char_jaccard": round(jac0, 4),
            "final_lcs_ratio": round(lcs0, 4),
            "visual_text_jaccard": round(vis_jac, 4),
            "rewrite_strategy": "none",
            "reason": "首帧大字与首句口播已形成错位互补，未出现三轨复读",
        }

    def _passes(cand: str) -> bool:
        c = str(cand or "").strip()
        if not c or len(_norm_track_text(c)) < 2 or len(c) > 12:
            return False
        if contains_marketing_cliche(c):
            return False
        cj, cl, csub = _measure_pair(c, spoken_str)
        return cj < max_jaccard and cl < max_lcs_ratio and not csub

    later_sents = list(sentences[1:]) if sentences and len(sentences) > 1 else []
    sig_later = _extract_fact_signals(later_sents, raw_intel=raw_intel)
    sig_all = _extract_fact_signals(list(sentences or []), raw_intel=raw_intel)

    chosen = ""
    strategy = "none"

    # 策略 1：一手物证/片中后段具体数字锚点（不出现在第一句口播里的真实数字最能制造悬念缺口）
    num_cands: List[str] = []
    for num_tok in sig_later["intel_numbers"]:
        num_cands.append(_semantic_phrase_trim(f"实测{num_tok}" if len(num_tok) <= 4 else num_tok, 9))
        num_cands.append(_semantic_phrase_trim(num_tok, 9))
    for num_tok, clause in sig_later["script_numbers"]:
        short_cl = _semantic_phrase_trim(clause, 9)
        if short_cl:
            num_cands.append(short_cl)
        num_cands.append(_semantic_phrase_trim(f"{num_tok}真相" if len(num_tok) <= 5 else num_tok, 9))
    for ev in sig_later["evidence_items"]:
        num_cands.append(_semantic_phrase_trim(ev, 9))
    for cand in num_cands:
        if _passes(cand):
            chosen = cand
            strategy = "number_anchor"
            break

    # 策略 2：后段反常识结果或对比结论短标
    if not chosen:
        result_cands: List[str] = []
        for cl in sig_later["contrast_clauses"] + sig_later["event_clauses"]:
            trimmed = _strip_cover_dangling_tail(_semantic_phrase_trim(_strip_leading_quantifier(cl), 9), min_len=3)
            if trimmed:
                result_cands.append(trimmed)
        for q in sig_all["customer_quotes"]:
            trimmed_q = _strip_cover_dangling_tail(_semantic_phrase_trim(q, 9), min_len=3)
            if trimmed_q:
                result_cands.append(trimmed_q)
        for cand in result_cands:
            if _passes(cand):
                chosen = cand
                strategy = "contrarian_result"
                break

    # 策略 3：结合视觉物证/具体数字构造互补悬念锚点（保证零复读）
    if not chosen:
        all_nums = [tok for tok, _ in sig_all["script_numbers"]] + list(sig_all["intel_numbers"])
        gap_pool: List[str] = []
        for nt in all_nums:
            if _norm_track_text(nt) not in _norm_track_text(spoken_str):
                gap_pool.append(_semantic_phrase_trim(f"{nt}实测账", 9))
            else:
                gap_pool.append("算清这笔账")
        if vis_str:
            vis_short = _strip_cover_dangling_tail(_semantic_phrase_trim(vis_str, 7), min_len=2)
            if vis_short and len(vis_short) >= 2:
                gap_pool.append(_semantic_phrase_trim(f"{vis_short}实测", 9))
        gap_pool.extend(["实测账单真相", "真实结果对比", "差价出在哪", "看清关键账", "现场实拍实证"])
        for cand in gap_pool:
            if _passes(cand):
                chosen = cand
                strategy = "visual_gap_anchor"
                break

    final_open = chosen or orig_open
    jac1, lcs1, sub1 = _measure_pair(final_open, spoken_str)
    passed_final = bool(final_open and jac1 < max_jaccard and lcs1 < max_lcs_ratio and not sub1)
    return {
        "passed": passed_final,
        "overlap_detected": True,
        "rewritten": final_open != orig_open,
        "original_opening_text": orig_open,
        "final_opening_text": final_open,
        "visual_cue": vis_str,
        "first_spoken_line": spoken_str,
        "char_jaccard": round(jac0, 4),
        "lcs_ratio": round(lcs0, 4),
        "final_char_jaccard": round(jac1, 4),
        "final_lcs_ratio": round(lcs1, 4),
        "visual_text_jaccard": round(_char_jaccard(_norm_track_text(vis_str), _norm_track_text(final_open)), 4),
        "rewrite_strategy": strategy,
        "reason": (
            f"检测到首帧大字与首句口播高度重合(Jaccard={jac0:.2f}, LCS={lcs0:.2f})，已按 {strategy} 自动改写为「{final_open}」制造信息缺口"
            if final_open != orig_open
            else f"首帧大字与首句口播重合(Jaccard={jac0:.2f}, LCS={lcs0:.2f})，需人工微调"
        ),
    }


def measure_360px_thumb_contrast(
    image_or_path: Any,
    eval_box: Optional[Tuple[int, int, int, int]] = None,
) -> Dict[str, Any]:
    """
    在 360px 手机信息流缩略宽度下实测封面/首帧文字区前后景相对亮度对比度。
    输入可为 PIL.Image 或图片路径，eval_box 为原图坐标 (x0, y0, x1, y1)。
    """
    if isinstance(image_or_path, (str, Path)):
        with Image.open(image_or_path) as im_f:
            img = im_f.convert("RGB")
    else:
        img = image_or_path.convert("RGB")
    orig_w, orig_h = img.size
    target_w = 360
    target_h = max(64, int(round(orig_h * target_w / float(max(1, orig_w)))))
    thumb = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
    if eval_box is None:
        box_orig = (60, 140, max(120, orig_w - 60), min(orig_h, int(orig_h * 0.55)))
    else:
        box_orig = eval_box
    x0 = max(0, min(target_w - 8, int(round(box_orig[0] * target_w / float(max(1, orig_w))))))
    y0 = max(0, min(target_h - 8, int(round(box_orig[1] * target_h / float(max(1, orig_h))))))
    x1 = max(x0 + 8, min(target_w, int(round(box_orig[2] * target_w / float(max(1, orig_w))))))
    y1 = max(y0 + 8, min(target_h, int(round(box_orig[3] * target_h / float(max(1, orig_h))))))
    patch = np.asarray(thumb.crop((x0, y0, x1, y1)), dtype=np.float32)
    luma = 0.2126 * patch[:, :, 0] + 0.7152 * patch[:, :, 1] + 0.0722 * patch[:, :, 2]
    luma_std = float(np.std(luma))
    lin = np.clip(luma / 255.0, 0.0, 1.0)
    lin = np.where(lin <= 0.03928, lin / 12.92, ((lin + 0.055) / 1.055) ** 2.4)
    ratio = round(float((np.percentile(lin, 96) + 0.05) / (np.percentile(lin, 8) + 0.05)), 2)
    return {
        "width_px": target_w,
        "height_px": target_h,
        "contrast_ratio": ratio,
        "luma_std": round(luma_std, 2),
        "legible_ok": bool(ratio >= 3.8 and luma_std >= 16.0),
    }


def _build_fact_driven_titles(
    signals: Dict[str, Any],
    *,
    clean_hook: str,
    clean_seed: str,
    core_line: str,
    top_kw: str,
    sec_kw: str,
    max_chars: int,
    style: str,
) -> List[str]:
    """基于真实数字、一手客诉原话、反常识结论与具体事件短句生成 3 条零模板差异化标题。"""
    quotes = list(signals.get("customer_quotes") or [])
    evidences = list(signals.get("evidence_items") or [])
    nums = list(signals.get("script_numbers") or [])
    intel_nums = list(signals.get("intel_numbers") or [])
    contrasts = list(signals.get("contrast_clauses") or [])
    events = list(signals.get("event_clauses") or [])
    questions = list(signals.get("question_clauses") or [])

    raw_pool: List[str] = []
    if style == "douyin":
        if clean_seed:
            raw_pool.append(clean_seed)
        if nums:
            raw_pool.append(nums[0][1])
        if contrasts:
            raw_pool.append(contrasts[0])
        if quotes:
            raw_pool.append(quotes[0])
        if evidences:
            raw_pool.append(evidences[0])
        for ev in events:
            raw_pool.append(ev)
        if clean_hook:
            raw_pool.append(clean_hook)
        if core_line:
            raw_pool.append(core_line)
        if nums and core_line:
            raw_pool.append(f"{nums[0][0]}，{core_line}")
        if intel_nums and top_kw:
            raw_pool.append(f"{top_kw}实测数据：{intel_nums[0]}")
        if top_kw and sec_kw:
            raw_pool.append(f"{top_kw}和{sec_kw}的真实差别")
        if top_kw:
            raw_pool.append(f"{top_kw}一线实拍记录")
            raw_pool.append(f"拍清{top_kw}的真实账")
    elif style == "xhs":
        if quotes:
            raw_pool.append(quotes[0])
        if nums:
            raw_pool.append(f"{nums[0][0]}｜{_semantic_phrase_trim(nums[0][1], max(6, max_chars - len(nums[0][0]) - 1))}")
            raw_pool.append(nums[0][1])
        if intel_nums and top_kw:
            raw_pool.append(f"{top_kw}{intel_nums[0]}实拍记录")
        if evidences:
            raw_pool.append(evidences[0])
        if contrasts:
            raw_pool.append(contrasts[0])
        if questions:
            raw_pool.append(questions[0])
        for ev in events:
            raw_pool.append(ev)
        if clean_hook:
            raw_pool.append(clean_hook)
        if core_line:
            raw_pool.append(core_line)
        if top_kw and sec_kw:
            raw_pool.append(f"{top_kw}与{sec_kw}对照")
        if top_kw:
            raw_pool.append(f"{top_kw}实拍笔记")
            raw_pool.append(f"真看清{top_kw}")
    else:  # bilibili (<=40字：事实 + 冲突/结果/物证组合)
        if clean_hook and contrasts and contrasts[0] != clean_hook:
            raw_pool.append(f"{_trim_sentence_boundary(clean_hook, 19)}：{_trim_sentence_boundary(contrasts[0], 19)}")
        if nums and evidences:
            raw_pool.append(f"{_trim_sentence_boundary(nums[0][1], 20)}｜{_trim_sentence_boundary(evidences[0], 18)}")
        if quotes and core_line:
            raw_pool.append(f"{_trim_sentence_boundary(quotes[0], 18)}？{_trim_sentence_boundary(core_line, 19)}")
        if clean_seed and core_line and clean_seed != core_line:
            raw_pool.append(f"{_trim_sentence_boundary(clean_seed, 19)}，{_trim_sentence_boundary(core_line, 19)}")
        if len(events) >= 2:
            raw_pool.append(f"{_trim_sentence_boundary(events[0], 19)}｜{_trim_sentence_boundary(events[1], 19)}")
        if contrasts:
            raw_pool.append(contrasts[0])
        if evidences:
            raw_pool.append(evidences[0])
        for ev in events:
            raw_pool.append(ev)
        if top_kw and sec_kw:
            raw_pool.append(f"{top_kw}和{sec_kw}到底差在哪？实拍全过程记录")
        if top_kw:
            raw_pool.append(f"{top_kw}现场实拍：把账和过程拍明白")

    out: List[str] = []
    seen_norm: set[str] = set()
    for raw_t in raw_pool:
        cand = _strip_cover_dangling_tail(_trim_sentence_boundary(str(raw_t or "").strip(), max_chars), min_len=3)
        if not cand or len(cand) < 3 or contains_marketing_cliche(cand):
            continue
        nk = _norm_track_text(cand)
        if not nk or nk in seen_norm:
            continue
        seen_norm.add(nk)
        out.append(cand)
        if len(out) >= 3:
            break

    fallbacks = [
        _trim_sentence_boundary(f"{top_kw}现场实拍记录", max_chars),
        _trim_sentence_boundary(f"{top_kw}具体数据实测", max_chars),
        _trim_sentence_boundary(f"{top_kw}前后结果对照", max_chars),
    ]
    for fb in fallbacks:
        if len(out) >= 3:
            break
        nk = _norm_track_text(fb)
        if fb and nk not in seen_norm and not contains_marketing_cliche(fb):
            seen_norm.add(nk)
            out.append(fb)
    return out[:3]


def build_publish_copy_pack(
    pipeline_dir: Path,
    title_seed: str,
    hook_text: str,
    sentences: List[Dict[str, Any]],
    keywords: List[str],
    track: str = "store",
    cover_main: str = "",
    cover_sub: str = "",
    has_4k_covers: bool = False,
    attribution_code: str = "",
    raw_intel: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    生成分平台差异化发布文案交付包（09_publish_copy_pack.md/.json）：
    基于 00_raw_intel.json（一手客诉原话、物证数字、异议图谱）与 03_audio_events.json 真实事实/数字/冲突事件生成，
    彻底清零营销号废话模板，绝不一键群发同质文案。
    """
    if raw_intel is None:
        intel_p = Path(pipeline_dir) / "00_raw_intel.json"
        if intel_p.is_file():
            try:
                raw_intel = read_json(intel_p)
            except Exception:
                raw_intel = {}
    signals = _extract_fact_signals(sentences, raw_intel=raw_intel, keywords=keywords)
    clean_kws = signals["keywords"]
    clean_clauses = signals["event_clauses"] or _extract_clean_clauses(sentences, max_sentences=6)
    raw_hook_str = _recover_complete_clause(str(hook_text or title_seed or "现场实拍记录"), sentences)
    raw_hook_norm = _strip_leading_meta_intro(_normalize_unpunctuated_copula(raw_hook_str))
    clean_hook = _strip_cover_dangling_tail(
        _trim_sentence_boundary(raw_hook_norm, 28) or (clean_clauses[0] if clean_clauses else "现场实拍记录"),
        min_len=3,
    )
    if _is_weak_cover_line(clean_hook, sentences=sentences):
        clean_hook = (clean_clauses[0] if clean_clauses else "") or "现场实拍记录"
    top_kw = _semantic_phrase_trim(clean_kws[0], 8) if clean_kws else (_semantic_phrase_trim(clean_hook, 6) or "核心事实")
    sec_kw = _semantic_phrase_trim(
        next((k for k in clean_kws[1:] if k != top_kw and k not in top_kw and top_kw not in k), ""),
        8,
    )
    summary_pts = [
        _strip_cover_dangling_tail(
            _trim_sentence_boundary(_strip_leading_meta_intro(_normalize_unpunctuated_copula(str(s.get("text") or "").strip())), 44),
            min_len=3,
        )
        for s in (sentences or [])[:6]
        if str(s.get("text") or "").strip()
        and not _is_weak_cover_line(str(s.get("text") or "").strip(), sentences=sentences)
    ]
    summary_pts = [pt for pt in summary_pts if pt]
    core_line = next(
        (
            pt
            for pt in summary_pts
            if pt != clean_hook and pt not in clean_hook and clean_hook not in pt
        ),
        "",
    )
    if not core_line:
        core_line = next(
            (
                cl
                for cl in clean_clauses
                if cl != clean_hook and cl not in clean_hook and clean_hook not in cl
            ),
            clean_clauses[1] if len(clean_clauses) > 1 else clean_hook,
        )

    raw_seed_str = _recover_complete_clause(str(title_seed or ""), sentences)
    clean_seed = _strip_cover_dangling_tail(
        _trim_sentence_boundary(_strip_leading_meta_intro(_normalize_unpunctuated_copula(raw_seed_str)), 28),
        min_len=3,
    )
    if _is_weak_cover_line(clean_seed, sentences=sentences) or contains_marketing_cliche(clean_seed):
        clean_seed = ""

    dy_titles = _build_fact_driven_titles(
        signals,
        clean_hook=clean_hook,
        clean_seed=clean_seed,
        core_line=core_line,
        top_kw=top_kw,
        sec_kw=sec_kw,
        max_chars=28,
        style="douyin",
    )
    xhs_titles = _build_fact_driven_titles(
        signals,
        clean_hook=clean_hook,
        clean_seed=clean_seed,
        core_line=core_line,
        top_kw=top_kw,
        sec_kw=sec_kw,
        max_chars=20,
        style="xhs",
    )
    bili_titles = _build_fact_driven_titles(
        signals,
        clean_hook=clean_hook,
        clean_seed=clean_seed,
        core_line=core_line,
        top_kw=top_kw,
        sec_kw=sec_kw,
        max_chars=40,
        style="bilibili",
    )

    lead_quote = signals["customer_quotes"][0] if signals["customer_quotes"] else ""
    lead_evidence = signals["evidence_items"][0] if signals["evidence_items"] else ""
    lead_num_tok, lead_num_clause = (
        signals["script_numbers"][0]
        if signals["script_numbers"]
        else ((signals["intel_numbers"][0], lead_evidence or clean_hook) if signals["intel_numbers"] else ("", ""))
    )
    lead_contrast = signals["contrast_clauses"][0] if signals["contrast_clauses"] else ""
    third_fact = next(
        (
            cl for cl in [*signals["evidence_items"], *signals["contrast_clauses"], *clean_clauses]
            if cl and cl != clean_hook and cl != core_line and cl not in clean_hook and cl not in core_line
        ),
        "",
    )

    # 抖音/视频号正文：≤100 字，口语短句直给真实事实/数字/客诉原话
    dy_parts: List[str] = []
    if lead_quote:
        dy_parts.append(_trim_sentence_boundary(lead_quote, 32))
    if lead_num_clause and lead_num_clause not in dy_parts:
        dy_parts.append(_trim_sentence_boundary(lead_num_clause, 36))
    if not dy_parts:
        dy_parts.append(_trim_sentence_boundary(clean_hook, 38))
    if core_line and core_line not in dy_parts[0] and len("。".join(dy_parts)) < 60:
        dy_parts.append(_trim_sentence_boundary(core_line, 36))
    if lead_evidence and lead_evidence not in "。".join(dy_parts) and len("。".join(dy_parts)) < 68:
        dy_parts.append(_trim_sentence_boundary(lead_evidence, 30))
    _VAGUE_ANCHOR_RE = re.compile(
        r"^(?:[\d一二两三四五六七八九十百千万]+[个只次天周月年秒分小时]+|服务|东西|问题|情况|内容|过程|方法|经验|感觉|效果|产品|客户|老板|自己|大家|这个|那个)$"
    )

    def _clean_question_anchor(raw_anchor: str) -> str:
        anc = str(raw_anchor or "").strip()
        if len(anc) < 2 or _VAGUE_ANCHOR_RE.fullmatch(anc):
            return ""
        return anc

    dy_anchor = _clean_question_anchor(lead_num_tok or (signals["pain_keywords"][0] if signals["pain_keywords"] else top_kw))
    dy_tail = (
        f"关于「{dy_anchor}」，你实际碰到过类似情况吗？"
        if dy_anchor and len("。".join(dy_parts)) <= 72
        else ("你平时选这类方案最在意哪一点？" if len("。".join(dy_parts)) <= 76 else "")
    )
    dy_body = _trim_sentence_boundary(
        "。".join([p.rstrip("。！？!?") for p in dy_parts if p]) + ("。" + dy_tail if dy_tail else "。"),
        100,
    )

    # 小红书正文：真实笔记口吻，零 emoji 序号/零营销号套话
    xhs_paragraphs: List[str] = []
    if lead_quote:
        xhs_paragraphs.append(f"先说真实常被问到的一句：「{lead_quote.rstrip('。')}」。")
    else:
        xhs_paragraphs.append(f"{clean_hook.rstrip('。')}。")
    if lead_evidence:
        xhs_paragraphs.append(f"现场能直接核对到的事实：{lead_evidence.rstrip('。')}。")
    elif lead_num_clause and lead_num_clause != clean_hook:
        xhs_paragraphs.append(f"实测数字记在这里：{lead_num_clause.rstrip('。')}。")
    elif core_line and core_line != clean_hook:
        xhs_paragraphs.append(f"{core_line.rstrip('。')}。")
    if lead_contrast and all(lead_contrast not in p for p in xhs_paragraphs):
        xhs_paragraphs.append(f"实际反差落在这一处：{lead_contrast.rstrip('。')}。")
    elif third_fact and all(third_fact not in p for p in xhs_paragraphs):
        xhs_paragraphs.append(f"{third_fact.rstrip('。')}。")
    xhs_anchor = _clean_question_anchor(lead_num_tok or sec_kw or top_kw)
    if xhs_anchor:
        xhs_paragraphs.append(f"把这组「{xhs_anchor}」实拍细节记下来，有不一样的一线情况可以直接在底下补充。")
    else:
        xhs_paragraphs.append("把这组实拍细节记下来，有不一样的一线情况可以直接在底下补充。")

    # B 站简介与置顶评论：信息密度优先，零套话
    bili_bits = [clean_hook.rstrip("。")]
    if core_line and core_line != clean_hook:
        bili_bits.append(core_line.rstrip("。"))
    if lead_evidence and lead_evidence not in "。".join(bili_bits):
        bili_bits.append(f"可核验依据：{lead_evidence.rstrip('。')}")
    elif third_fact and third_fact not in "。".join(bili_bits):
        bili_bits.append(third_fact.rstrip("。"))
    bili_desc = "。".join(bili_bits) + "。"
    bili_anchor = _clean_question_anchor(lead_num_tok or (signals["pain_keywords"][0] if signals["pain_keywords"] else top_kw))
    bili_pinned = (
        f"片里拍到的「{bili_anchor}」，你们平时碰到的是什么版本？评论里直接报经历对比。"
        if bili_anchor
        else "片里提到的这些一线细节，你们平时碰到的是什么版本？欢迎在评论区交流。"
    )

    tags_dy = f"#{top_kw} #真实记录 #一线实拍" + (f" #{sec_kw}" if sec_kw else "") if track == "creator" else f"#{top_kw} #同城探店 #实体店日常 #真实记录"
    tags_xhs = f"#{top_kw} #真实体验 #实测记录" + (f" #{sec_kw}" if sec_kw else "") if track == "creator" else f"#{top_kw} #本地好店 #实体店实拍 #真实体验"
    tags_bili = f"#{top_kw}" + (f" #{sec_kw}" if sec_kw else "") + " #真实记录 #实测数据 #一线实拍"

    # 合规兜底净化：确保自动生成的发布文案包 0 广告法 MUST 级违禁词
    sanitized_count = 0
    try:
        from compliance_guard import audit_text_line as _audit_copy_line
    except Exception:
        _audit_copy_line = None

    def _sanitize_copy_must(text: str) -> str:
        nonlocal sanitized_count
        if not text or _audit_copy_line is None:
            return text
        res = _audit_copy_line(text)
        if res.get("has_must"):
            sanitized_count += 1
            return str(res.get("suggested_text") or text)
        return text

    dy_titles = [_sanitize_copy_must(t) for t in dy_titles]
    xhs_titles = [_sanitize_copy_must(t) for t in xhs_titles]
    bili_titles = [_sanitize_copy_must(t) for t in bili_titles]
    dy_body = _sanitize_copy_must(dy_body)
    xhs_paragraphs = [_sanitize_copy_must(p) for p in xhs_paragraphs]
    bili_desc = _sanitize_copy_must(bili_desc)
    bili_pinned = _sanitize_copy_must(bili_pinned)

    pack = {
        "attribution_code": attribution_code,
        "preferred_title": dy_titles[0],
        "preferred_reason": "第一句直接抛出反常识或具体问题，不绕弯子，信息集中且正文可直接兑现。",
        "compliance_must_sanitized": sanitized_count,
        "platforms": {
            "douyin_shipinhao": {"titles": dy_titles, "copy": dy_body, "hashtags": tags_dy, "limit_note": "标题 <=28字，正文 <=100字"},
            "xiaohongshu": {"titles": xhs_titles, "paragraphs": xhs_paragraphs, "hashtags": tags_xhs, "limit_note": "标题 <=20字，分段易收藏"},
            "bilibili": {
                "titles": bili_titles,
                "description": bili_desc,
                "pinned_comment": bili_pinned,
                "category_hint": "知识 / 生活实录" if track == "creator" else "生活 / 探店纪实",
                "hashtags": tags_bili,
                "limit_note": "标题 <=40字，信息+悬念完整兑现",
            },
        },
        "cover_summary": {
            "main_text": cover_main.replace("\n", " / "),
            "sub_text": cover_sub,
            "has_dual_4k_code_covers": has_4k_covers,
        },
        "fact_checklist": [
            "标题、封面字与视频正文承诺完全一致，没有夸大或标题党",
            "片中出现的数字、价格、时间、出处均已核对准确",
            "示意图或类比已照实说明，未冒充实测结论",
            "已清除其他平台残留词（如小红书不带小黄车口令）",
        ],
    }

    md_lines = [
        f"# 分平台发布文案与封面交付包",
        "",
        *([f"> **复盘归因码**：`{attribution_code}`（发前 3 秒自测见 `09_publish_ops.md`）"] if attribution_code else []),
        f"> **首选推荐标题**：`{pack['preferred_title']}`",
        f"> **推荐理由**：{pack['preferred_reason']}",
        "",
        "## 一、分平台备选标题（按字数上限与场景差异化定制）",
        "",
        "| 平台 | 备选标题 | 规则提示 |",
        "| :--- | :--- | :--- |",
        *[f"| 抖音 / 视频号 | {i}. {t} | ≤28 字，口语直接 |" for i, t in enumerate(dy_titles, 1)],
        *[f"| 小红书 | {i}. {t} | ≤20 字，强调收藏实用 |" for i, t in enumerate(xhs_titles, 1)],
        *[f"| B 站 | {i}. {t} | ≤40 字，信息 + 悬念 |" for i, t in enumerate(bili_titles, 1)],
        "",
        "## 二、各平台可直接复制的发布正文",
        "",
        "### 1. 抖音 / 视频号",
        dy_body,
        "",
        f"**话题**：{tags_dy}",
        "",
        "### 2. 小红书",
        "\n\n".join(xhs_paragraphs),
        "",
        f"**话题**：{tags_xhs}",
        "",
        "### 3. B 站",
        f"**简介**：{bili_desc}",
        "",
        f"**标签**：{tags_bili}",
        f"**建议分区**：{pack['platforms']['bilibili']['category_hint']}",
        f"**置顶评论**：{bili_pinned}",
        "",
        "## 三、封面说明与发布前事实核对",
        f"- **封面主大字**：`{pack['cover_summary']['main_text']}` | **副标签**：`{cover_sub}`",
        (
            "- **4K 代码封面**：`09_cover_land_4k.png`（3840×2160 横版，核心锁中央 4:3）& `09_cover_port_4k.png`（2160×2880 竖版 3:4）"
            if has_4k_covers
            else "- **标准封面**：`09_cover.jpg`（9:16 首帧）& `09_cover_3x4.jpg`（3:4 主页卡片）"
        ),
        "",
        *[f"- [ ] {chk}" for chk in pack["fact_checklist"]],
        "",
    ]
    # 片尾与「下次拍摄补一句」：现成素材最难对上的就是框架最后那一格
    _pk_p = pipeline_dir / "06_packaging.json"
    if _pk_p.is_file():
        try:
            _ep = (read_json(_pk_p).get("ending_plan") or {})
        except Exception:
            _ep = {}
        if _ep:
            _fm = _ep.get("framework_map") or {}
            _verdict_cn_map = {
                "closed": "已收住（有明确行动指引）",
                "soft": "偏软（缺明确行动指引）",
                "none": "未收住（缺结尾收束与行动指引）",
            }
            _slot_cn_map = {
                "开篇钩子": "开头抓人第一句",
                "人设": "个人形象",
            }
            _ep_verdict_cn = _verdict_cn_map.get(
                str(_ep.get("verdict") or "").strip(),
                str(_ep.get("verdict") or "未体检"),
            )
            _ep_reason_cn = re.sub(
                r"开篇钩子",
                "开头抓人第一句",
                re.sub(r"人设", "个人形象", str(_ep.get("reason") or "")),
            )
            _fm_missing_cn = [_slot_cn_map.get(str(x), str(x)) for x in (_fm.get("missing") or [])]
            _fm_covered_cn = [_slot_cn_map.get(str(x), str(x)) for x in (_fm.get("covered") or [])]
            if _fm:
                if _fm_missing_cn:
                    _fm_line = (
                        f"- **五格结构**：缺「{'、'.join(_fm_missing_cn)}」；"
                        f"有素材的是「{'、'.join(_fm_covered_cn)}」"
                    )
                else:
                    _fm_line = (
                        f"- **五格结构：已齐全**（有素材的是「{'、'.join(_fm_covered_cn)}」）"
                        if _fm_covered_cn else "- **五格结构：已齐全**"
                    )
            else:
                _fm_line = "- **五格结构**：未体检"
            md_lines += [
                "## 四、片尾与下次拍摄补一句",
                f"- **这次片尾**：{_ep_verdict_cn} —— {_ep_reason_cn}",
                _fm_line,
                "- **下次拍的时候，末句挑一句这样说**（现在是剪进去的，不改原声）：",
                *[
                    f"  {i + 1}. 【{_slot_cn_map.get(str(c.get('type') or ''), str(c.get('type') or '收尾参考'))}】{c.get('text')}"
                    for i, c in enumerate(_ep.get("candidates") or [])
                ],
                "",
            ]
    (pipeline_dir / "09_publish_copy_pack.md").write_text("\n".join(md_lines), encoding="utf-8")
    write_json(pipeline_dir / "09_publish_copy_pack.json", pack)
    return pack


_COVER_DANGLING_CHARS = set("的了着是在和与把被让从对向比将给但而并及也就只得地过更很最太挺超才这那每某")
_COVER_DANGLING_WORDS = (
    "来了一", "挂了一", "铺了一", "坐了一", "买了一", "做了一", "说了一", "问了一", "拍了一", "换了一",
    "了一个", "有一个", "是一个", "了一", "有一", "是一", "这一", "那一", "一个", "一些", "一种", "一番", "一下",
    "真的", "非常", "十分", "比较", "更加", "特别", "相当", "极其",
    "已经", "正在", "能够", "可以", "关于", "对于", "通过",
    "由于", "因为", "所以", "而且", "但是", "如果", "只要",
    "虽然", "为什么",
    "就能", "就会", "才能", "才会", "不能", "不会", "不要",
    "还要", "也要", "都要", "把人", "让人", "不是", "而是",
    "才是", "就是", "只是", "还是", "也是", "都是",
)
_LEADING_TIME_SCENE_PREFIX_RE = re.compile(
    r"^(?:今天上午|今天下午|今天早上|今天晚上|昨天上午|昨天下午|前两天|刚才|刚刚|这时候|当时)"
)
_COVER_ZHEN_PROTECT_PREV = set("保逼传纯天失认写果当较求仿修返本童清归率")
_COVER_NUM_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?(?:[%％]|分钟|小时|块钱|[个步倍次招条点天年元块折层家套项款批组版万亿]?))"
)
_RAW_ASSET_SLUGS = {
    "broll", "code_broll", "aroll", "a_roll", "b_roll", "charcoal", "lamb",
    "fire", "closeup", "bench", "demo", "hook", "cta", "clip", "frame",
    "shot", "scene", "norm", "mp4", "mov", "png", "jpg", "jpeg", "webp",
    "wav", "m4a", "none", "null", "unknown", "v1", "v2",
}
_META_INTRO_PREFIX_RE = re.compile(
    r"^(?:拍|做|讲|聊|看|发|录|剪)?(?:这|那|一)[个条种次句段场篇部]?(?:口播)?(?:视频|内容|干货|教程|指南|分享|节目|作品)[，,：:\s]*"
)
_META_FILLER_ONLY_RE = re.compile(
    r"^(?:拍|做|讲|聊|看|发|录|剪)?(?:这|那|一)[个条种次句段场篇部]?(?:口播)?(?:视频|内容|干货|教程|指南|分享|节目|作品)?$"
)
_DANGLING_COPULA_LEAD_RE = re.compile(r"^(?:才是|就是|只是|而是|也是|都是|还是|是|才)")
_BROKEN_1CHAR_PREFIX_CHARS = set("法备序么意满续头子才就只")


def _build_script_blob(
    sentences: Optional[List[Dict[str, Any]]] = None,
    extra_texts: Optional[List[str]] = None,
) -> str:
    parts: List[str] = []
    for sent in (sentences or []):
        t = str(sent.get("text") or "").strip() if isinstance(sent, dict) else str(sent or "").strip()
        if t:
            parts.append(t)
    for ex in (extra_texts or []):
        t = str(ex or "").strip()
        if t:
            parts.append(t)
    return " ".join(parts)


def _is_raw_asset_token(token: str, script_blob: str = "") -> bool:
    t = re.sub(r"[\[\]【】（）()《》\"'“”‘’\s]+", "", str(token or "")).strip("，,。！？!?、；;：:.,~…·—-｜|")
    if not t:
        return True
    tl = t.lower()
    if tl in _RAW_ASSET_SLUGS:
        return True
    if re.search(r"\.(?:mp4|mov|png|jpg|jpeg|webp|wav|m4a)$", tl):
        return True
    if re.match(r"^(?:norm_\d+|broll_|code_scene_|clip_\d+)", tl):
        return True
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.\-]{1,}", t):
        if "_" in t and t.islower():
            return True
        if script_blob:
            if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", script_blob, re.IGNORECASE):
                return True
        else:
            if t.islower() and len(t) >= 3:
                return True
    return False


def _is_chopped_asr_fragment(kw: str, sentences: Optional[List[Dict[str, Any]]] = None) -> bool:
    s = str(kw or "").strip()
    if not s:
        return True
    if re.search(r"(?:^|[口播前前后中])[秒天年步倍次]$", s) and not re.search(r"[0-9一二三四五六七八九十两每几]", s):
        return True
    sent_texts = [
        str(x.get("text") or "")
        for x in (sentences or [])
        if isinstance(x, dict) and str(x.get("text") or "").strip()
    ]
    for st in sent_texts:
        st_nodigit = re.sub(r"\d+", "", st)
        if s not in st and s in st_nodigit:
            return True
    try:
        import jieba.posseg as pseg  # type: ignore
        import jieba  # type: ignore
        jieba.setLogLevel(60)
        kw_pairs = [(p.word, p.flag) for p in pseg.lcut(s) if p.word.strip()]
    except Exception:
        kw_pairs = []

    matched_any_sent = False
    aligned_any_sent = False
    if sent_texts and kw_pairs:
        try:
            import jieba.posseg as pseg  # type: ignore
            for st in sent_texts:
                if s not in st:
                    continue
                matched_any_sent = True
                pairs = [(p.word, p.flag) for p in pseg.lcut(st)]
                spans: List[Tuple[int, int, str, str]] = []
                pos = 0
                for w, f in pairs:
                    spans.append((pos, pos + len(w), w, f))
                    pos += len(w)
                start = 0
                while True:
                    idx = st.find(s, start)
                    if idx < 0:
                        break
                    start_ok = any(sp_s == idx for sp_s, _, _, _ in spans)
                    end_ok = any(sp_e == idx + len(s) for _, sp_e, _, _ in spans)
                    prev_ch = st[idx - 1] if idx > 0 else ""
                    ba_chopped = bool(
                        prev_ch in ("把", "被", "让", "给", "第")
                        and len(kw_pairs[0][0]) == 1
                        and len(kw_pairs) >= 2
                    )
                    if start_ok and end_ok and not ba_chopped:
                        aligned_any_sent = True
                        break
                    start = idx + 1
                if aligned_any_sent:
                    break
        except Exception:
            pass
    if matched_any_sent and not aligned_any_sent:
        return True
    if len(kw_pairs) >= 2 and len(kw_pairs[0][0]) == 1:
        w0, _ = kw_pairs[0]
        _, f1 = kw_pairs[1]
        if w0 in _BROKEN_1CHAR_PREFIX_CHARS:
            return True
        if w0 == "人" and f1.startswith(("v", "l")):
            return True
    return False


def _strip_leading_meta_intro(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    m = _META_INTRO_PREFIX_RE.match(s)
    if m:
        rest = s[m.end():].strip(" ，,。！？!?、；;：:")
        if len(rest) >= 4:
            return rest
    return s


def _is_weak_cover_line(
    text: str,
    script_blob: str = "",
    sentences: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    s = re.sub(r"[\[\]【】（）()《》<>\"'“”‘’\s]+", "", str(text or "")).strip("，,。！？!?、；;：:.,~…·—-｜|")
    if len(s) < 2 or not re.sub(r"[，,。！？!?、；;：:.,~…·—\-｜|0-9]+", "", s):
        return True
    if _is_raw_asset_token(s, script_blob):
        return True
    if _META_FILLER_ONLY_RE.fullmatch(s) or s in {"口播视频", "短视频", "这一条", "这条片"}:
        return True
    if _DANGLING_COPULA_LEAD_RE.match(s):
        return True
    if _is_chopped_asr_fragment(s, sentences):
        return True
    return False


def _recover_complete_clause(
    text: str,
    sentences: Optional[List[Dict[str, Any]]] = None,
    fallback_blob: str = "",
) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    stripped = _strip_cover_dangling_tail(s, min_len=3)
    needs_expand = (stripped != s) or any(s.endswith(w) for w in _COVER_DANGLING_WORDS) or (s[-1] in _COVER_DANGLING_CHARS)
    pool_texts = [str(x.get("text") or "").strip() for x in (sentences or []) if isinstance(x, dict)]
    if fallback_blob:
        pool_texts.append(str(fallback_blob).strip())
    if needs_expand:
        for full in pool_texts:
            if not full or s not in full:
                continue
            for clause in re.split(r"[，,。！？!?；;\n]+", full):
                cl = clause.strip()
                if s in cl and len(cl) > len(s) and len(cl) <= 24:
                    clean_cl = _strip_cover_dangling_tail(cl, min_len=3)
                    if clean_cl == cl:
                        return cl
    return stripped or s


def _strip_cover_dangling_tail(text: str, min_len: int = 3) -> str:
    return _tu_strip_dangling_tail(
        text,
        min_len=min_len,
        tail_chars=_COVER_DANGLING_CHARS,
        tail_words=_COVER_DANGLING_WORDS,
        check_dangling_numeral=True,
        check_zhen=True,
    )


def _tokenize_cover_zh(text: str) -> List[str]:
    """中文分词并整体保护'3步/3倍'等数字+量词词组不被拆散（委托 text_utils）。"""
    return _tu_tokenize_zh(text, protect_num_units=True, hmm=True)


def _semantic_phrase_trim(text: str, max_chars: int = 12) -> str:
    """按标点与完整语义短语边界裁剪封面文案，杜绝机械切片造成半截词/副词介词停尾（委托 text_utils）。"""
    return _tu_semantic_trim(
        text,
        max_chars=max_chars,
        min_chars=3,
        fallback="",
        clause_joiner="·",
        clause_split_re=r"[，。！？；：、·｜|]+",
        leading_prefix_re=_LEADING_TIME_SCENE_PREFIX_RE,
        tail_chars=_COVER_DANGLING_CHARS,
        tail_words=_COVER_DANGLING_WORDS,
        check_dangling_numeral=True,
        check_zhen=True,
    )


_COVER_FILLER_KWS = {
    "这个", "那个", "其实", "然后", "就是", "所以", "因为", "但是", "如果", "只要",
    "虽然", "为什么", "怎么", "怎么样", "什么", "大家", "我们", "你们", "他们", "自己",
    "观众", "常见", "有用", "重要", "关键", "明显", "直接", "简单",
    "没有", "不是", "还是", "可以", "能够", "已经", "正在", "非常", "真的", "比较",
    "特别", "知道", "觉得", "感觉", "所有人", "一句话", "时候", "东西", "地方", "事情",
    "不太会", "不会", "不能", "不要", "不太", "不想", "不敢", "不懂", "一直", "专门",
    "本来", "原来", "结果", "后来", "说实话", "老实说", "老实讲", "今天", "昨天",
    "明天", "上午", "下午", "今天上午", "今天下午", "进来", "出去", "过去", "过来",
    "坐坐", "喝杯", "一趟", "一下",
}
_EMPTY_MODAL_VERBS = {
    "会", "能", "要", "想", "敢", "去", "来", "做", "说", "讲", "看", "给", "把", "让", "叫", "到", "太", "不", "没",
}
_EMPTY_POS_TAGS = {"d", "r", "c", "p", "u", "uj", "ul", "y", "f", "t"}
_LEADING_QUANTIFIER_RE = re.compile(r"^(?:这|那|一)[个条种次句段张块位套项款批组版]$")
_LEADING_FILLER_PREFIX_RE = re.compile(
    r"^(?:其实|而且|但是|所以|因为|然后|就是|如果|只要|虽然|关于|对于|通过|而是)"
)
_BROKEN_COPULA_SANDWICH_RE = re.compile(r"^[是的了着在把被让给和与][^\n]*[是的了着在把被让给和与]$")


def _strip_leading_quantifier(text: str) -> str:
    s = str(text or "").strip()
    if len(s) < 4:
        return s
    try:
        import jieba.posseg as pseg  # type: ignore
        import jieba  # type: ignore
        jieba.setLogLevel(60)
        pairs = [(w, f) for w, f in pseg.lcut(s) if w.strip()]
        if len(pairs) >= 2:
            w0, f0 = pairs[0]
            rest = "".join(w for w, _ in pairs[1:])
            if (f0 in ("m", "r", "q") or _LEADING_QUANTIFIER_RE.fullmatch(w0)) and _LEADING_QUANTIFIER_RE.fullmatch(w0) and len(rest) >= 2:
                return rest
    except Exception:
        m = re.match(r"^(?:这|那|一)[个条种次句段张块位套项款批组版]([\u4e00-\u9fff]{2,})$", s)
        if m:
            return m.group(1)
    return s


def _normalize_unpunctuated_copula(text: str) -> str:
    s = str(text or "").strip()
    return re.sub(
        r"(不是(?!是)[\u4e00-\u9fffA-Za-z0-9]{2,6})是(?![的了吗啊呢吧][\u4e00-\u9fff]|$)(?=[\u4e00-\u9fffA-Za-z0-9]{2,})",
        r"\1，而是",
        s,
    )


def _trim_sentence_boundary(text: str, max_chars: int = 28) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip(" ，,。！？!?、；;：:.,~…—\n")
    if not s:
        return ""
    if len(s) <= max_chars:
        return s
    parts = re.split(r"([，,。！？!?；;]+)", s)
    acc = ""
    sep_prev = ""
    for i in range(0, len(parts), 2):
        seg = parts[i].strip()
        sep = parts[i + 1] if i + 1 < len(parts) else ""
        if not seg:
            continue
        cand = seg if not acc else f"{acc}{sep_prev}{seg}"
        if len(cand) <= max_chars:
            acc = cand
            sep_prev = sep
        else:
            break
    if acc and len(acc) >= 4:
        return _strip_cover_dangling_tail(acc.rstrip("，,。！？!?；;：:"), min_len=3)
    first_clause = parts[0].strip() if parts else s
    return _tu_cut_at_word_boundary(
        first_clause or s,
        max_chars,
        min_chars=3,
        strip_tail=True,
        protect_num_units=True,
        tail_chars=_COVER_DANGLING_CHARS,
        tail_words=_COVER_DANGLING_WORDS,
        check_dangling_numeral=True,
        check_zhen=True,
    )


def _extract_clean_clauses(sentences: List[Dict[str, Any]], max_sentences: int = 6) -> List[str]:
    clauses: List[str] = []
    seen: set[str] = set()
    script_blob = _build_script_blob(sentences)
    for sent in (sentences or [])[:max_sentences]:
        raw_txt = _strip_leading_meta_intro(str(sent.get("text") or "").strip())
        raw = _normalize_unpunctuated_copula(raw_txt)
        if not raw:
            continue
        for part in re.split(r"[，,。！？!?；;\n]+", raw):
            cl = re.sub(r"\s+", " ", part).strip(" ，,。！？!?、；;：:.,~…—")
            cl = _strip_leading_meta_intro(cl)
            m_fill = _LEADING_FILLER_PREFIX_RE.match(cl)
            if m_fill and len(cl) - m_fill.end() >= 3:
                cl = cl[m_fill.end():].strip(" ，,。！？!?、；;：:")
            if len(cl) < 3 or cl in _COVER_FILLER_KWS or cl in _CTA_STOP_KWS:
                continue
            if _is_weak_cover_line(cl, script_blob=script_blob, sentences=sentences):
                continue
            if cl not in seen:
                clauses.append(cl)
                seen.add(cl)
    return clauses


def _clean_cover_keywords(
    sentences: List[Dict[str, Any]],
    raw_kps: Optional[List[str]] = None,
) -> List[str]:
    tagged_candidates: List[Tuple[str, bool]] = []
    if raw_kps:
        tagged_candidates.extend((str(k or ""), True) for k in raw_kps)
    for sent in (sentences or [])[:6]:
        for kw in (sent.get("keywords") or []):
            tagged_candidates.append((str(kw or ""), False))
    script_blob = _build_script_blob(sentences)

    def _clean_one(raw_kw: str, from_raw: bool = False) -> str:
        s = re.sub(r"[\[\]【】（）()《》\"'“”‘’\s]+", "", str(raw_kw or "")).strip("，,。！？!?、；;：:.,~…·—-｜|")
        if not s or s in _CTA_STOP_KWS or any(cta in s for cta in _CTA_STOP_KWS):
            return ""
        if _is_raw_asset_token(s, script_blob):
            return ""
        if _BROKEN_COPULA_SANDWICH_RE.fullmatch(s):
            return ""
        if _is_chopped_asr_fragment(s, sentences):
            return ""
        s = _strip_leading_quantifier(s)
        while len(s) >= 2:
            if s[0] in _COVER_DANGLING_CHARS:
                s = s[1:]
                continue
            m_lead = _LEADING_FILLER_PREFIX_RE.match(s)
            if m_lead and len(s) - m_lead.end() >= 2:
                s = s[m_lead.end():]
                continue
            break
        for adv_tail in ("专门", "一直", "本来", "其实"):
            if s.endswith(adv_tail) and len(s) - len(adv_tail) >= 2:
                s = s[:-len(adv_tail)]
        s = _strip_cover_dangling_tail(s, min_len=2)
        s = _strip_leading_quantifier(s)
        if len(s) < 2 or s in _COVER_FILLER_KWS or s in _CTA_STOP_KWS or any(cta in s for cta in _CTA_STOP_KWS):
            return ""
        if _is_raw_asset_token(s, script_blob) or _is_chopped_asr_fragment(s, sentences):
            return ""
        # 来自已保存 audio_events 的旧错词：纯中文且不在当前 script_blob 时，需达到半数以上 2 字连续子串命中，否则视作旧转写残留剔除
        if (
            not from_raw
            and script_blob
            and re.fullmatch(r"[\u4e00-\u9fff]+", s)
            and s not in script_blob
        ):
            total_bi = max(1, len(s) - 1)
            hit_bi = sum(1 for i in range(total_bi) if s[i:i + 2] in script_blob)
            req_bi = 1 if len(s) <= 2 else (total_bi // 2 + 1)
            if hit_bi < req_bi:
                return ""
        if len(s) > 10:
            s = _semantic_phrase_trim(s, 8)
            if len(s) < 2:
                return ""
        try:
            import jieba.posseg as pseg  # type: ignore
            import jieba  # type: ignore
            jieba.setLogLevel(60)
            pairs = [(p.word, p.flag) for p in pseg.lcut(s) if p.word.strip()]
            if not pairs:
                return ""
            if pairs[-1][1] in ("uj", "ul", "c", "p", "u"):
                return ""
            if len(pairs) == 1 and pairs[0][1] in ("a", "ad", "d") and s not in ("极简", "对比"):
                return ""
            if all(
                (f in _EMPTY_POS_TAGS or w in _EMPTY_MODAL_VERBS or w in _COVER_FILLER_KWS)
                for w, f in pairs
            ):
                return ""
            has_content = any(
                f.startswith(("n", "v", "a", "l", "i", "eng", "x"))
                and w not in _COVER_FILLER_KWS
                and w not in _COVER_DANGLING_CHARS
                and w not in _EMPTY_MODAL_VERBS
                for w, f in pairs
            )
            if not has_content:
                return ""
        except Exception:
            pass
        return s

    cleaned: List[str] = []
    seen: set[str] = set()
    for raw_kw, from_raw in tagged_candidates:
        ck = _clean_one(raw_kw, from_raw=from_raw)
        if ck and ck not in seen:
            cleaned.append(ck)
            seen.add(ck)

    if len(cleaned) < 4 and sentences:
        try:
            import jieba.posseg as pseg  # type: ignore
            import jieba  # type: ignore
            jieba.setLogLevel(60)
            for sent in (sentences or [])[:8]:
                stxt = _normalize_unpunctuated_copula(str(sent.get("text") or "").strip())
                if not stxt:
                    continue
                pairs = [(p.word, p.flag) for p in pseg.lcut(stxt) if p.word.strip()]
                idx_p = 0
                while idx_p < len(pairs):
                    w, f = pairs[idx_p]
                    if f.startswith(("n", "eng", "vn", "l", "i")) and len(w) >= 2:
                        phrase = w
                        if idx_p + 1 < len(pairs) and pairs[idx_p + 1][1].startswith(("n", "vn", "eng")) and len(phrase + pairs[idx_p + 1][0]) <= 6:
                            phrase = phrase + pairs[idx_p + 1][0]
                            idx_p += 1
                        ck = _clean_one(phrase, from_raw=False)
                        if ck and ck not in seen and not any(ck in ex for ex in cleaned):
                            cleaned.append(ck)
                            seen.add(ck)
                    elif f in ("a", "m") and idx_p + 1 < len(pairs) and pairs[idx_p + 1][1].startswith(("n", "vn")):
                        phrase = w + pairs[idx_p + 1][0]
                        if not _LEADING_QUANTIFIER_RE.fullmatch(w) and 2 <= len(phrase) <= 6:
                            ck = _clean_one(phrase, from_raw=False)
                            if ck and ck not in seen and not any(ck in ex for ex in cleaned):
                                cleaned.append(ck)
                                seen.add(ck)
                        idx_p += 1
                    idx_p += 1
                    if len(cleaned) >= 8:
                        break
        except Exception:
            pass

    if cleaned and script_blob:
        try:
            import jieba.posseg as pseg  # type: ignore
            import jieba  # type: ignore
            jieba.setLogLevel(60)

            def _entity_rank(kw: str, idx_orig: int) -> Tuple[int, int]:
                in_script = kw in script_blob
                ps = [(p.word, p.flag) for p in pseg.lcut(kw) if p.word.strip()]
                has_proper = any(f in ("nr", "ns", "nt", "nz", "eng") for _, f in ps)
                has_noun = any(f.startswith(("n", "vn", "eng")) for _, f in ps)
                vague_tail = kw.endswith(("话", "里", "事"))
                if in_script and has_proper and len(kw) >= 2:
                    return (0, idx_orig)
                if in_script and has_noun and len(kw) >= 3 and not vague_tail:
                    return (0, idx_orig)
                if in_script and has_noun and not vague_tail:
                    return (1, idx_orig)
                return (2, idx_orig)

            cleaned = [
                kw for _, kw in sorted(
                    ((_entity_rank(kw, i), kw) for i, kw in enumerate(cleaned)),
                    key=lambda x: x[0],
                )
            ]
        except Exception:
            pass
    return cleaned


def _split_balanced_hero_lines(text: str, max_chars: int = 9) -> List[str]:
    """将封面主标题按词界拆分为 1-2 行完整短语（先看标点，再看数字量词保护+jieba词界），拒绝 [:8]/[-8:] 断词。"""
    s = re.sub(r"[\[\]【】（）()《》<>\"'“”‘’\s]+", "", str(text or "")).strip("，,。！？!?、；;：:.,~…·—-｜|")
    if not s or not re.sub(r"[，,。！？!?、；;：:.,~…·—\-｜|]+", "", s):
        return ["核心拆解"]
    parts = [p.strip() for p in re.split(r"[，。！？；：、·｜|]+", _normalize_unpunctuated_copula(s)) if p.strip()]
    if len(parts) >= 2:
        l1 = _semantic_phrase_trim(_strip_leading_quantifier(parts[0]), max_chars)
        p2_clean = _LEADING_FILLER_PREFIX_RE.sub("", parts[1]).strip() or parts[1]
        l2 = _semantic_phrase_trim(_strip_leading_quantifier(p2_clean), max_chars)
        if l1 and l2 and l1 != l2:
            return [l1, l2]
        if l1 or l2:
            return [l1 or l2]
        return ["核心拆解"]
    if len(s) >= 6:
        s = _strip_cover_dangling_tail(s, min_len=3)
    if len(s) < 6:
        return [s]
    toks = _tokenize_cover_zh(s)
    if len(toks) >= 2:
        best_idx = -1
        best_diff = 9999
        cur_len = 0
        tot_len = sum(len(t) for t in toks)
        for idx_t in range(1, len(toks)):
            cur_len += len(toks[idx_t - 1])
            rem_len = tot_len - cur_len
            if cur_len > max_chars + 1:
                continue
            diff = abs(cur_len - rem_len)
            if rem_len > max_chars:
                diff += (rem_len - max_chars) * 2
            prev_t = toks[idx_t - 1]
            if prev_t in _COVER_DANGLING_CHARS or prev_t in _COVER_DANGLING_WORDS or len(prev_t) == 1:
                diff += 3
            if cur_len < 2 or rem_len < 2:
                diff += 4
            if diff < best_diff:
                best_diff = diff
                best_idx = idx_t
        if best_idx > 0:
            l1 = _semantic_phrase_trim("".join(toks[:best_idx]), max_chars)
            l2 = _semantic_phrase_trim("".join(toks[best_idx:]), max_chars)
            if l1 and l2:
                return [l1, l2]
    if len(s) <= max_chars:
        return [s]
    trimmed = _semantic_phrase_trim(s, max_chars * 2)
    if len(trimmed) <= max_chars:
        return [trimmed]
    mid = min(max_chars, max(3, len(trimmed) // 2))
    while mid < len(trimmed) - 2 and trimmed[mid - 1] in _COVER_DANGLING_CHARS:
        mid += 1
    return [trimmed[:mid], trimmed[mid:mid + max_chars]]


def render_dual_4k_code_covers(
    out_dir: Path,
    kicker: str,
    hero_lines: List[str],
    title: str,
    palette: Optional[Dict[str, str]] = None,
    font_mode: str = "serif",
    with_guides: bool = True,
    visual_theme: Optional[str] = None,
) -> Dict[str, Any]:
    """用单源码 cover_4k.html + 无头浏览器 2x 缩放渲染横版 4K (3840×2160，核心锁中央 4:3) + 竖版 4K (2160×2880)。"""
    br = detect_browser_renderer()
    runtime_dir = ASSETS_DIR / "canvas_runtime"
    if not br.get("available") or not (runtime_dir / "cover_4k.html").is_file():
        return {"ok": False, "reason": "browser_or_runtime_unavailable", "outputs": []}

    out_dir.mkdir(parents=True, exist_ok=True)
    check_dir = out_dir / "work_checks"
    with tempfile.TemporaryDirectory(prefix="svs_cover4k_") as td:
        tdp = Path(td)
        for fn in ("stage_clock.js", "visual_kit.js", "cover_4k.html"):
            shutil.copy2(runtime_dir / fn, tdp / fn)
        clean_hero = [_semantic_phrase_trim(str(x), 10) for x in (hero_lines or _split_balanced_hero_lines(title, 9)) if str(x).strip()][:2]
        cov_data = {
            "kicker": _semantic_phrase_trim(str(kicker or ""), 16),
            "hero_lines": clean_hero or [_semantic_phrase_trim(title, 9)],
            "title": _semantic_phrase_trim(str(title or ""), 18),
            "font_mode": font_mode,
            "visual_theme": visual_theme or "structure",
            "palette": palette or {
                "bg": "#040711",
                "ink": "#f1f5f9",
                "sub": "#94a3b8",
                "accent": "#5ce1e6",
                "accent2": "#f59e0b",
                "alert": "#ff6b57",
            },
        }
        (tdp / "cover_data.js").write_text(
            "window.SVS_COVER_DATA = " + json.dumps(cov_data, ensure_ascii=False, indent=2) + ";\n",
            encoding="utf-8",
        )
        try:
            from knowledge_animator import inject_stage_commercial_fonts
            inject_stage_commercial_fonts(
                tdp,
                extra_text=f"{cov_data['kicker']}{''.join(cov_data['hero_lines'])}{cov_data['title']}",
                html_files=("cover_4k.html",),
            )
        except Exception:
            pass
        cmd = [
            str(br["node_bin"]),
            str(SCRIPTS_DIR / "capture_html_video.mjs"),
            str(tdp),
            "--cover-4k",
            "--page", "cover_4k.html",
            "--out-dir", str(out_dir.resolve()),
            "--name", "09_cover",
            "--check-dir", str(check_dir.resolve()),
        ]
        if with_guides:
            cmd.append("--guides")
        cap_env = dict(os.environ)
        ff = find_bin("ffmpeg")
        if ff:
            cap_env["FFMPEG_BIN"] = ff
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=cap_env)
        if proc.returncode != 0:
            return {"ok": False, "reason": (proc.stderr or proc.stdout)[-300:], "outputs": []}
        try:
            return json.loads(proc.stdout)
        except Exception:
            return {
                "ok": (out_dir / "09_cover_land_4k.png").is_file() and (out_dir / "09_cover_port_4k.png").is_file(),
                "outputs": [
                    str((out_dir / "09_cover_land_4k.png").resolve()),
                    str((out_dir / "09_cover_port_4k.png").resolve()),
                ],
            }


_GBRO_STYLE_CATALOG = {
    "style-01": ("深色渐变风", "style-01-深色渐变风.md", "人物居中，大字覆盖人物后方，深色渐变背景，高对比强冲击"),
    "style-02": ("纯色扁平风", "style-02-纯色扁平风.md", "人物抠图感，置于纯色扁平背景上，干净清爽，主体道具近大远小推向镜头"),
    "style-03": ("产品主视觉风", "style-03-产品主视觉风.md", "产品、菜品或UI占画面60-70%绝对主角，人物偏小做引导手势"),
    "style-04": ("对比卡片风", "style-04-对比卡片风.md", "人物手持两张对比卡片，前景大亮后景小暗推向镜头，适合前后对比/算账拆解"),
    "style-05": ("极简留白风", "style-05-极简留白风.md", "大面积浅色留白超60%，文字是唯一视觉锤，人物轻量出镜偏角落"),
    "style-06": ("海报拼贴风", "style-06-海报拼贴风.md", "前中后三层纵深遮挡拼贴，多张参考图叠加构图，叙事丰富纵深感强"),
    "style-07": ("人物侧置留白风", "style-07-人物侧置留白风.md", "人物偏左或偏右占宽约30%，对侧约65%留白放超大标题，版面大气"),
    "style-08": ("背影构图风", "style-08-背影构图风.md", "人物背对镜头不露脸，望向前方主视觉或远景，制造代入感和想象空间"),
    "style-09": ("局部出镜风", "style-09-局部出镜风.md", "只露手部、半脸或侧脸轮廓，产品或菜品是绝对主角，人物只是见证者"),
    "style-10": ("正面对视风", "style-10-正面对视风.md", "人物正面居中直视镜头建立强眼神接触，文字上下两行夹住脸部不遮眼嘴"),
}

_GBRO_STYLE_SPECS: Dict[str, Dict[str, Any]] = {
    "style-01": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "gbro_heavy", "bg_rule": "深色渐变"},
    "style-02": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "gbro_heavy", "bg_rule": "单一纯色扁平无渐变"},
    "style-03": {"requires_fig2": True, "recommended_fig2": True, "forbid_front_face": False, "font_mode": "gbro_heavy", "bg_rule": "浅色或中性干净底"},
    "style-04": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "gbro_heavy", "bg_rule": "深色渐变衬托两张对比卡"},
    "style-05": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "thin_clean", "bg_rule": "浅色极简大留白"},
    "style-06": {"requires_fig2": False, "recommended_fig2": True, "forbid_front_face": False, "font_mode": "editorial_white", "bg_rule": "深色沉稳纵深层"},
    "style-07": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "editorial_dark", "bg_rule": "中性或浅色留白"},
    "style-08": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": True, "font_mode": "editorial_white", "bg_rule": "大气深色渐变"},
    "style-09": {"requires_fig2": False, "recommended_fig2": True, "forbid_front_face": False, "font_mode": "editorial_dark", "bg_rule": "浅色或中性突出主体"},
    "style-10": {"requires_fig2": False, "recommended_fig2": False, "forbid_front_face": False, "font_mode": "gbro_heavy", "bg_rule": "高饱和纯色或深色渐变"},
}

_GBRO_BANNED_FX = ("全息投影", "粒子效果", "发光特效")


def _norm_media_key(path_or_name: str) -> str:
    stem = Path(str(path_or_name or "").replace("\\", "/")).stem
    return re.sub(r"^norm_[0-9]+_", "", stem).lower()


def _open_image_any(path: Path, work_dir: Optional[Path] = None) -> Image.Image:
    """读取常见位图及 macOS HEIC 照片并矫正 EXIF 方向，返回 RGB 图像。"""
    src = Path(path).expanduser()
    try:
        with Image.open(src) as im:
            return ImageOps.exif_transpose(im).convert("RGB")
    except Exception:
        sips_bin = find_bin("sips") or shutil.which("sips")
        if src.suffix.lower() not in (".heic", ".heif") or not sips_bin:
            raise
        if work_dir is not None:
            tmp_jpg = Path(work_dir) / f"_heic_{src.stem}.jpg"
            run_cmd([sips_bin, "-s", "format", "jpeg", str(src), "--out", str(tmp_jpg)], check=True)
            with Image.open(tmp_jpg) as im:
                return ImageOps.exif_transpose(im).convert("RGB")
        with tempfile.TemporaryDirectory(prefix="svs_heic_") as td:
            tmp_jpg = Path(td) / f"{src.stem}.jpg"
            run_cmd([sips_bin, "-s", "format", "jpeg", str(src), "--out", str(tmp_jpg)], check=True)
            with Image.open(tmp_jpg) as im:
                return ImageOps.exif_transpose(im).convert("RGB")


def _find_account_dir_from_pipeline(pipeline_dir: Path) -> Optional[Path]:
    try:
        res = Path(pipeline_dir).resolve()
        # 标准工作区结构：<ws>/accounts/<account_slug>/projects/<project_id>/pipeline
        if (
            res.name == "pipeline"
            and len(res.parents) >= 4
            and res.parents[1].name == "projects"
            and res.parents[3].name == "accounts"
        ):
            return res.parents[2]
    except Exception:
        pass
    return None


def _resolve_cover_photo_config(
    pipeline_dir: Path,
    cover_photo: Optional[Path] = None,
    cover_group_photo: Optional[Path] = None,
    hero_photo: Optional[Path] = None,
) -> Dict[str, Optional[Path]]:
    """解析封面主角照/合照/账号常驻形象照，优先级：显式参数 > 00_cover_config.json > 账号配置。"""
    pipe_dir = Path(pipeline_dir)
    proj_cfg_p = pipe_dir / "00_cover_config.json"
    proj_cfg = read_json(proj_cfg_p) if proj_cfg_p.is_file() else {}
    acc_dir = _find_account_dir_from_pipeline(pipe_dir)
    acc_cfg_p = (acc_dir / "account_cover_config.json") if acc_dir else None
    acc_cfg = read_json(acc_cfg_p) if (acc_cfg_p and acc_cfg_p.is_file()) else {}

    def _valid(raw: Any) -> Optional[Path]:
        s = str(raw or "").strip()
        if not s:
            return None
        p = Path(s).expanduser()
        return p if p.is_file() else None

    eff_cover = _valid(cover_photo) or _valid(proj_cfg.get("cover_photo"))
    eff_group = _valid(cover_group_photo) or _valid(proj_cfg.get("cover_group_photo"))
    eff_hero = _valid(hero_photo) or _valid(proj_cfg.get("hero_photo")) or _valid(acc_cfg.get("hero_photo"))
    if eff_hero is None and acc_dir is not None:
        for ext in ("png", "jpg", "jpeg", "heic"):
            cand = acc_dir / f"hero_portrait.{ext}"
            if cand.is_file():
                eff_hero = cand
                break
    return {
        "cover_photo": eff_cover,
        "cover_group_photo": eff_group,
        "hero_photo": eff_hero,
    }


def _extend_34_to_916_soft(crop_3x4: Image.Image) -> Image.Image:
    """将 3:4 封面等比 2D 扩放 + 高斯虚化 + 上下 28px 柔羽化延展为 1080x1920 竖屏首帧。"""
    bg_916 = ImageOps.fit(crop_3x4, (CANVAS_WIDTH, CANVAS_HEIGHT), method=Image.Resampling.BICUBIC)
    bg_916 = bg_916.filter(ImageFilter.GaussianBlur(radius=42))
    top_edge_arr = np.asarray(crop_3x4.crop((0, 0, CANVAS_WIDTH, 48)), dtype=np.float32)
    bot_edge_arr = np.asarray(crop_3x4.crop((0, 1440 - 48, CANVAS_WIDTH, 1440)), dtype=np.float32)
    edge_arr = np.concatenate([top_edge_arr, bot_edge_arr], axis=0)
    mean_luma = float(np.mean(0.2126 * edge_arr[:, :, 0] + 0.7152 * edge_arr[:, :, 1] + 0.0722 * edge_arr[:, :, 2]))
    if mean_luma >= 170.0:
        soft_bg = ImageEnhance.Brightness(bg_916).enhance(0.94).convert("RGBA")
        veil = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (255, 255, 255, 16))
        composed_rgba = Image.alpha_composite(soft_bg, veil)
    else:
        composed_rgba = ImageEnhance.Brightness(bg_916).enhance(0.68).convert("RGBA")
    alpha_mask = Image.new("L", (CANVAS_WIDTH, 1440), 255)
    am_draw = ImageDraw.Draw(alpha_mask)
    fade_h = 28
    for i_f in range(fade_h):
        val = int(round(255.0 * (i_f + 1) / float(fade_h)))
        am_draw.line([(0, i_f), (CANVAS_WIDTH, i_f)], fill=val)
        am_draw.line([(0, 1440 - 1 - i_f), (CANVAS_WIDTH, 1440 - 1 - i_f)], fill=val)
    fg_34 = crop_3x4.convert("RGBA")
    fg_34.putalpha(alpha_mask)
    composed_rgba.alpha_composite(fg_34, dest=(0, 240))
    return composed_rgba.convert("RGB")


def _build_custom_cover_base(
    cover_photo: Optional[Path],
    cover_group_photo: Optional[Path],
    work_dir: Path,
) -> Tuple[Optional[Path], Dict[str, Any]]:
    """根据用户指定的高清主角照 / 活动合照构建封面底图，严格落在 3:4 安全窗内。"""
    if cover_photo and cover_group_photo:
        hero_im = _open_image_any(cover_photo, work_dir=work_dir)
        grp_im = _open_image_any(cover_group_photo, work_dir=work_dir)

        bg = ImageOps.fit(grp_im, (CANVAS_WIDTH, CANVAS_HEIGHT), method=Image.Resampling.BICUBIC)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=38))
        bg = ImageEnhance.Brightness(bg).enhance(0.32).convert("RGBA")
        scrim = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (8, 10, 14, 70))
        canvas = Image.alpha_composite(bg, scrim)

        def _make_rounded_card(im: Image.Image, w: int, h: int, radius: int, border_rgba: Tuple[int, int, int, int], centering: Tuple[float, float]) -> Image.Image:
            fitted = ImageOps.fit(im, (w, h), method=Image.Resampling.LANCZOS, centering=centering).convert("RGBA")
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, w, h], radius=radius, fill=255)
            fitted.putalpha(mask)
            card = Image.new("RGBA", (w + 16, h + 16), (0, 0, 0, 0))
            sh = Image.new("RGBA", (w + 16, h + 16), (0, 0, 0, 0))
            ImageDraw.Draw(sh).rounded_rectangle([6, 8, w + 12, h + 14], radius=radius, fill=(0, 0, 0, 150))
            sh = sh.filter(ImageFilter.GaussianBlur(radius=6))
            card = Image.alpha_composite(card, sh)
            card.alpha_composite(fitted, dest=(8, 6))
            ImageDraw.Draw(card).rounded_rectangle([8, 6, w + 8, h + 6], radius=radius, outline=border_rgba, width=4)
            return card

        gx0, gy0, gw, gh = 68, 456, 944, 532
        grp_card = _make_rounded_card(grp_im, gw, gh, 24, (245, 214, 123, 235), (0.5, 0.56))
        canvas.alpha_composite(grp_card, dest=(gx0 - 8, gy0 - 6))

        px0, py0, pw, ph = 536, 1012, 476, 568
        hero_card = _make_rounded_card(hero_im, pw, ph, 26, (255, 225, 53, 245), (0.5, 0.22))
        canvas.alpha_composite(hero_card, dest=(px0 - 8, py0 - 6))

        out_p = work_dir / "custom_group_hero_base.png"
        canvas.convert("RGB").save(out_p, quality=95)
        return out_p, {
            "score": 0.98,
            "detail": "custom_group_and_hero_collage",
            "has_real_face": True,
            "graded_matched": True,
            "custom_layout": "group_hero_split",
            "group_box": {"x": gx0, "y": gy0, "w": gw, "h": gh},
            "hero_box": {"x": px0, "y": py0, "w": pw, "h": ph},
            "face_bbox": {"x": (px0 + 95) / float(CANVAS_WIDTH), "y": (py0 + 60) / float(CANVAS_HEIGHT), "w": 280 / float(CANVAS_WIDTH), "h": 280 / float(CANVAS_HEIGHT)},
        }

    single_p = cover_photo or cover_group_photo
    if single_p is None:
        return None, {"score": 0.0, "face_bbox": None, "reason": "no_custom_photo"}

    src_im = _open_image_any(single_p, work_dir=work_dir)
    crop_3x4 = ImageOps.fit(src_im, (CANVAS_WIDTH, 1440), method=Image.Resampling.LANCZOS, centering=(0.5, 0.25))
    full_916 = _extend_34_to_916_soft(crop_3x4)
    out_p = work_dir / "custom_hero_base.png"
    full_916.save(out_p, quality=95)

    face_bbox: Optional[Dict[str, Any]] = None
    try:
        vmap = inspect_images([out_p])
        faces = (vmap.get(str(out_p)) or {}).get("faces") or []
        if faces:
            f0 = max(
                faces,
                key=lambda b: float((b.get("bbox") if isinstance(b.get("bbox"), dict) else b).get("w", 0.0))
                * float((b.get("bbox") if isinstance(b.get("bbox"), dict) else b).get("h", 0.0)),
            )
            bb = f0.get("bbox") if isinstance(f0.get("bbox"), dict) else f0
            face_bbox = {
                "x": float(bb.get("x", 0.30)),
                "y": float(bb.get("y", 0.24)),
                "w": float(bb.get("w", 0.28)),
                "h": float(bb.get("h", 0.22)),
            }
    except Exception:
        face_bbox = None

    if face_bbox is None and cover_photo is not None:
        face_bbox = {"x": 0.30, "y": 0.25, "w": 0.32, "h": 0.22}

    return out_p, {
        "score": 0.97,
        "detail": "custom_hero_photo" if cover_photo else "custom_group_photo",
        "has_real_face": True,
        "graded_matched": True,
        "face_bbox": face_bbox,
    }


def extract_content_ref_frames(
    pipeline_dir: Path,
    subject_hint: str = "",
    style_id: Optional[str] = None,
    max_refs: int = 2,
    group_photo: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    从实拍 B-roll（04_edl.json 优先，回退 01_manifest.json）结合 00_visual_index.json 与 03_audio_events.json
    抽取贴合本片菜品/产品/场景的图2+参考帧（09_content_ref_01.png 等），剔除大面积正面人脸帧避免与图1撞车。
    纯单机口播无实拍 B-roll 时返回 []。
    """
    pipeline_dir = Path(pipeline_dir)
    refs_out: List[Dict[str, Any]] = []
    cfg_photos = _resolve_cover_photo_config(pipeline_dir, cover_group_photo=group_photo)
    eff_group_p = cfg_photos.get("cover_group_photo")
    if eff_group_p is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="svs_grp_ref_") as td_g:
                grp_rgb = _open_image_any(eff_group_p, work_dir=Path(td_g))
                grp_3x4 = ImageOps.fit(grp_rgb, (CANVAS_WIDTH, 1440), method=Image.Resampling.LANCZOS, centering=(0.5, 0.50))
                dest_grp = pipeline_dir / "09_content_ref_01.png"
                grp_3x4.save(dest_grp)
            refs_out.append({
                "path": str(dest_grp.resolve()),
                "source_media": str(eff_group_p.resolve()),
                "time_sec": 0.0,
                "tags": ["合影主视觉", "实体门店", "真人实拍"],
                "description": "指定活动合影/主视觉现场参考照片",
                "score": 180.0,
            })
        except Exception:
            pass

    if len(refs_out) >= max(1, int(max_refs)):
        return refs_out

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return refs_out

    man_p = pipeline_dir / "01_manifest.json"
    edl_p = pipeline_dir / "04_edl.json"
    vi_p = pipeline_dir / "00_visual_index.json"
    ae_p = pipeline_dir / "03_audio_events.json"

    man_items = (read_json(man_p).get("items") or []) if man_p.is_file() else []
    man_by_path: Dict[str, Dict[str, Any]] = {}
    man_by_key: Dict[str, Dict[str, Any]] = {}
    for it in man_items:
        if not isinstance(it, dict):
            continue
        for k in ("normalized_mp4", "source_path"):
            p_raw = str(it.get(k) or "").strip()
            if p_raw:
                man_by_path[p_raw] = it
                man_by_key[_norm_media_key(p_raw)] = it

    vi_clips = (read_json(vi_p).get("clips") or []) if vi_p.is_file() else []
    vi_by_key: Dict[str, Dict[str, Any]] = {}
    for vc in vi_clips:
        if not isinstance(vc, dict):
            continue
        key = _norm_media_key(str(vc.get("filename") or vc.get("file") or vc.get("source_path") or ""))
        if key:
            vi_by_key[key] = vc

    # 汇总候选 B-roll（先取 EDL 实际入片，再用 manifest 补足）
    candidates: List[Dict[str, Any]] = []
    seen_resolved: set[str] = set()

    if edl_p.is_file():
        for c in (read_json(edl_p).get("clips") or []):
            if not isinstance(c, dict) or c.get("track_role") != "b_roll":
                continue
            mp_str = str(c.get("media_path") or "").strip()
            mp = Path(mp_str)
            if not mp_str or not mp.is_file():
                continue
            res_key = str(mp.resolve())
            if res_key in seen_resolved:
                continue
            seen_resolved.add(res_key)
            candidates.append({
                "media_path": mp,
                "t_in": float(c.get("source_in_sec") or 0.0),
                "t_out": float(c.get("source_out_sec") or 0.0),
                "from_edl": True,
            })

    for it in man_items:
        if not isinstance(it, dict):
            continue
        if it.get("role") not in ("b_roll", "b_roll_candidate"):
            continue
        if it.get("usable") is False or it.get("video_grade") == "ng":
            continue
        if it.get("generated") is True or it.get("source") in ("generated", "code", "code_broll"):
            continue
        mp_str = str(it.get("normalized_mp4") or it.get("source_path") or "").strip()
        mp = Path(mp_str)
        if not mp_str or not mp.is_file():
            continue
        res_key = str(mp.resolve())
        if res_key in seen_resolved:
            continue
        seen_resolved.add(res_key)
        dur = float(it.get("duration_sec") or 2.0)
        candidates.append({
            "media_path": mp,
            "t_in": 0.15,
            "t_out": max(0.6, dur - 0.15),
            "from_edl": False,
        })

    if not candidates:
        return refs_out

    query_terms: List[str] = []
    hint_clean = re.sub(r"[\s，。！？、,.!?]+", "", str(subject_hint or "")).strip()
    if len(hint_clean) >= 2:
        query_terms.append(hint_clean)
        for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", hint_clean):
            if tok not in query_terms:
                query_terms.append(tok)
    if ae_p.is_file():
        try:
            for sent in (read_json(ae_p).get("sentences") or [])[:6]:
                for kw in (sent.get("keywords") or []):
                    kws = str(kw).strip()
                    if len(kws) >= 2 and kws not in _CTA_STOP_KWS and kws not in query_terms:
                        query_terms.append(kws)
        except Exception:
            pass

    scored_cands: List[Dict[str, Any]] = []
    for cand in candidates:
        mp: Path = cand["media_path"]
        mkey = _norm_media_key(str(mp))
        man_row = man_by_path.get(str(mp)) or man_by_key.get(mkey) or {}
        vi_row = vi_by_key.get(mkey) or {}
        tags = list(dict.fromkeys(
            str(t).strip()
            for row in (vi_row, man_row)
            for key in ("semantic_tags", "scene_tags_zh", "tags", "manual_tags", "entities")
            for t in (row.get(key) or [])
            if str(t).strip()
        ))
        desc = str(vi_row.get("description") or vi_row.get("summary") or man_row.get("description") or "").strip()
        meta_blob = f"{mkey} {' '.join(tags)} {desc}"

        hint_score = 0.0
        if hint_clean and (hint_clean in meta_blob or any(t in hint_clean for t in tags if len(t) >= 2)):
            hint_score = 120.0
        elif hint_clean:
            hint_toks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", hint_clean)
            hint_score = 60.0 * sum(1 for tk in hint_toks if tk in meta_blob)

        kw_hits = sum(1 for qt in query_terms if qt in meta_blob)
        sharp = float(man_row.get("sharpness_score") or 40.0)
        faces = man_row.get("faces") or []
        large_face = any(
            isinstance(f, dict)
            and float((f.get("bbox") if isinstance(f.get("bbox"), dict) else f).get("w", 0.0))
            * float((f.get("bbox") if isinstance(f.get("bbox"), dict) else f).get("h", 0.0))
            >= 0.04
            for f in faces
        )
        score = (
            (12.0 if cand["from_edl"] else 0.0)
            + hint_score
            + kw_hits * 18.0
            + min(25.0, sharp * 0.25)
            - (80.0 if large_face else 0.0)
        )
        t_in = float(cand["t_in"])
        t_out = max(t_in + 0.2, float(cand["t_out"]))
        apex = man_row.get("action_apex_sec") or man_row.get("best_in_sec")
        if apex is not None and t_in <= float(apex) <= t_out:
            ts = float(apex)
        else:
            ts = t_in + (t_out - t_in) * 0.45
        scored_cands.append({
            "media_path": mp,
            "time_sec": round(ts, 3),
            "tags": tags,
            "description": desc,
            "score": score,
            "hint_score": hint_score,
        })

    scored_cands.sort(key=lambda x: (-x["score"], x["media_path"].name))

    # 若未指定唯一明确命中的 subject_hint，按 style_id 在优质候选池中做确定性轮换，避免全套封面复用同一盘菜
    top_pool = scored_cands[:min(8, len(scored_cands))]
    if style_id and len(top_pool) >= 2:
        top_has_unique_hint = (
            bool(hint_clean)
            and top_pool[0]["hint_score"] > 0
            and top_pool[0]["score"] - top_pool[1]["score"] >= 50.0
        )
        if not top_has_unique_hint:
            m_sid = re.search(r"(\d+)", str(style_id))
            rot = (int(m_sid.group(1)) - 1) % len(top_pool) if m_sid else 0
            top_pool = top_pool[rot:] + top_pool[:rot]

    rest = [c for c in scored_cands if c not in top_pool]
    ordered = top_pool + rest

    refs_out: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="svs_content_ref_") as td:
        td_p = Path(td)
        extracted: List[Tuple[Path, Dict[str, Any]]] = []
        for idx_c, cand in enumerate(ordered[:min(len(ordered), max_refs + 4)]):
            out_tmp = td_p / f"cref_{idx_c:02d}.png"
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{cand['time_sec']:.3f}",
                "-i", str(cand["media_path"]),
                "-frames:v", "1",
                "-vf", "scale=1080:1440:force_original_aspect_ratio=increase,crop=1080:1440",
                str(out_tmp),
            ]
            res = subprocess.run(cmd, check=False)
            if res.returncode == 0 and out_tmp.is_file():
                extracted.append((out_tmp, cand))

        if not extracted:
            return []

        try:
            vis_map = inspect_images([x[0] for x in extracted])
        except Exception:
            vis_map = {}

        # 若存在不含大脸撞车的实拍帧，优先保留无大脸帧
        non_face_picks: List[Tuple[Path, Dict[str, Any]]] = []
        face_picks: List[Tuple[Path, Dict[str, Any]]] = []
        for fpath, cand in extracted:
            vinfo = vis_map.get(str(fpath)) or vis_map.get(str(fpath.resolve())) or {}
            faces = vinfo.get("faces") or []
            big_face = any(
                float((f.get("bbox") if isinstance(f.get("bbox"), dict) else f).get("w", 0.0))
                * float((f.get("bbox") if isinstance(f.get("bbox"), dict) else f).get("h", 0.0))
                >= 0.06
                for f in faces if isinstance(f, dict)
            )
            if big_face:
                face_picks.append((fpath, cand))
            else:
                non_face_picks.append((fpath, cand))

        final_picks = (non_face_picks or face_picks)[:max(0, int(max_refs) - len(refs_out))]
        start_idx = len(refs_out) + 1
        for offset_i, (fpath, cand) in enumerate(final_picks):
            dest = pipeline_dir / f"09_content_ref_{start_idx + offset_i:02d}.png"
            shutil.copy2(fpath, dest)
            refs_out.append({
                "path": str(dest.resolve()),
                "source_media": str(cand["media_path"].resolve()),
                "time_sec": cand["time_sec"],
                "tags": list(cand["tags"])[:6],
                "description": cand["description"][:120],
                "score": round(float(cand["score"]), 2),
            })
    return refs_out


def extract_best_host_face_frame(
    pipeline_dir: Path,
    hero_photo: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """
    优先采用用户指定的封面主角照或账号常驻形象照作为图1人脸参考；
    未指定时从 A-roll 口播素材中自动筛选五官最清晰、曝光自然的一帧，保存为 pipeline/09_host_face_ref.png。
    """
    pipeline_dir = Path(pipeline_dir)
    cfg_photos = _resolve_cover_photo_config(pipeline_dir, hero_photo=hero_photo)
    eff_hero = cfg_photos.get("hero_photo") if hero_photo is not None else (cfg_photos.get("cover_photo") or cfg_photos.get("hero_photo"))
    if eff_hero is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="svs_hero_ref_") as td_h:
                im_rgb = _open_image_any(eff_hero, work_dir=Path(td_h))
                im_rgb.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                ref_out = pipeline_dir / "09_host_face_ref.png"
                im_rgb.save(ref_out)
            face_meta: Dict[str, Any] = {"has_face": True, "source_kind": "user_hero_photo"}
            try:
                vmap = inspect_images([ref_out])
                faces = (vmap.get(str(ref_out)) or {}).get("faces") or []
                if faces:
                    face_meta["face_bbox"] = faces[0]
            except Exception:
                pass
            return {
                "path": str(ref_out.resolve()),
                "source_media": str(eff_hero.resolve()),
                "time_sec": 0.0,
                "score": 98.0,
                **face_meta,
            }
        except Exception:
            pass

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return None
    man_p = pipeline_dir / "01_manifest.json"
    edl_p = pipeline_dir / "04_edl.json"
    aroll_sources: List[Tuple[Path, float, float, List[Dict[str, Any]]]] = []
    seen_paths: set[str] = set()

    if man_p.is_file():
        for it in (read_json(man_p).get("items") or []):
            if it.get("role") != "a_roll" or it.get("usable") is False or it.get("video_grade") in ("ng", "audio_only") or it.get("media_type") == "audio_only":
                continue
            mp_str = str(it.get("normalized_mp4") or it.get("source_path") or "").strip()
            if not mp_str:
                continue
            mp = Path(mp_str)
            if mp.is_file() and str(mp.resolve()) not in seen_paths:
                seen_paths.add(str(mp.resolve()))
                aroll_sources.append((mp, 0.25, max(0.8, float(it.get("duration_sec") or 4.0) - 0.25), list(it.get("excluded_windows") or [])))
    if not aroll_sources and edl_p.is_file():
        for c in (read_json(edl_p).get("clips") or []):
            if c.get("track_role") != "a_roll":
                continue
            mp = Path(str(c.get("media_path") or ""))
            if mp.is_file() and str(mp.resolve()) not in seen_paths:
                seen_paths.add(str(mp.resolve()))
                aroll_sources.append((mp, float(c.get("source_in_sec") or 0.1), float(c.get("source_out_sec") or 2.0), []))

    if not aroll_sources:
        return None

    from vision_inspector import compute_laplacian_sharpness, inspect_images

    with tempfile.TemporaryDirectory(prefix="svs_host_face_") as td:
        td_p = Path(td)
        cand_items: List[Tuple[Path, Path, float]] = []
        per_clip = max(2, min(6, 14 // max(1, len(aroll_sources))))
        idx_c = 0
        for mp, t_start, t_end, excl in aroll_sources[:4]:
            span = max(0.3, t_end - t_start)
            for k in range(per_clip):
                ts = round(t_start + span * ((k + 0.5) / float(per_clip)), 3)
                if any(float(w.get("start_sec", 0)) <= ts <= float(w.get("end_sec", -1)) for w in excl):
                    continue
                out_f = td_p / f"face_{idx_c:02d}.png"
                res = subprocess.run(
                    [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{ts:.3f}", "-i", str(mp), "-frames:v", "1", str(out_f)],
                    check=False,
                )
                if res.returncode == 0 and out_f.is_file():
                    cand_items.append((out_f, mp, ts))
                    idx_c += 1

        if not cand_items:
            return None

        vis_map = inspect_images([c[0] for c in cand_items])
        best_score = -1e9
        best_pick: Optional[Tuple[Path, Path, float, Dict[str, Any]]] = None
        for fpath, src_mp, ts in cand_items:
            with Image.open(fpath) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                arr = np.asarray(rgb, dtype=np.float32)
            vinfo = vis_map.get(str(fpath)) or vis_map.get(str(fpath.resolve())) or {}
            faces = vinfo.get("faces") or []
            if faces:
                f0 = max(
                    faces,
                    key=lambda b: float((b.get("bbox") if isinstance(b.get("bbox"), dict) else b).get("w", 0.0))
                    * float((b.get("bbox") if isinstance(b.get("bbox"), dict) else b).get("h", 0.0)),
                )
                bb0 = f0.get("bbox") if isinstance(f0.get("bbox"), dict) else f0
                fx, fy = float(bb0.get("x", 0.3)), float(bb0.get("y", 0.15))
                fw, fh = float(bb0.get("w", 0.25)), float(bb0.get("h", 0.25))
                area = fw * fh
                cx = fx + fw * 0.5
                cy = fy + fh * 0.5
                # 人脸区域裁出算五官拉普拉斯清晰度与亮度
                x1, y1 = max(0, int(fx * w)), max(0, int(fy * h))
                x2, y2 = min(w, int((fx + fw) * w)), min(h, int((fy + fh) * h))
                patch = arr[y1:y2, x1:x2] if (x2 - x1 > 16 and y2 - y1 > 16) else arr
                gray_p = 0.2126 * patch[:, :, 0] + 0.7152 * patch[:, :, 1] + 0.0722 * patch[:, :, 2]
                sharp = float(compute_laplacian_sharpness(gray_p))
                luma = float(np.mean(gray_p))
                # 五官正常度：人脸面积合理(4%~35%)、位置靠中上不贴边、曝光不死黑不惨白
                area_score = 35.0 if 0.04 <= area <= 0.35 else max(0.0, 20.0 - abs(area - 0.14) * 80.0)
                center_score = max(0.0, 25.0 - abs(cx - 0.50) * 55.0 - abs(cy - 0.34) * 35.0)
                edge_ok = 12.0 if (fx > 0.05 and fy > 0.04 and fx + fw < 0.95 and fy + fh < 0.85) else -20.0
                luma_score = 18.0 if 75.0 <= luma <= 205.0 else max(-10.0, 18.0 - abs(luma - 140.0) * 0.2)
                sharp_score = min(45.0, sharp * 0.45)
                score = area_score + center_score + edge_ok + luma_score + sharp_score
                meta = {"has_face": True, "face_bbox": f0, "sharpness": round(sharp, 1), "luma": round(luma, 1)}
            else:
                # 非 macOS 降级：取画面上中半区清晰度 + 亮度作为兜底
                roi = arr[int(h * 0.12):int(h * 0.62), int(w * 0.18):int(w * 0.82)]
                gray_p = 0.2126 * roi[:, :, 0] + 0.7152 * roi[:, :, 1] + 0.0722 * roi[:, :, 2]
                sharp = float(compute_laplacian_sharpness(gray_p))
                luma = float(np.mean(gray_p))
                score = min(35.0, sharp * 0.35) + (15.0 if 75.0 <= luma <= 205.0 else 0.0)
                meta = {"has_face": False, "sharpness": round(sharp, 1), "luma": round(luma, 1)}
            if score > best_score:
                best_score = score
                best_pick = (fpath, src_mp, ts, meta)

        if best_pick is None:
            return None
        ref_out = pipeline_dir / "09_host_face_ref.png"
        shutil.copy2(best_pick[0], ref_out)
        return {
            "path": str(ref_out.resolve()),
            "source_media": str(best_pick[1].resolve()),
            "time_sec": best_pick[2],
            "score": round(best_score, 2),
            **best_pick[3],
        }


def _render_gbro_prompt_text(
    rec_key: str,
    *,
    clean_main: str,
    clean_sub: str,
    sub_line: str,
    subject_desc: str,
    expression: str,
    face_ref: Optional[Dict[str, Any]],
    content_refs: List[Dict[str, Any]],
) -> str:
    """严格对照 references/style-01..10.md 生成贴合风格与参考图的 3:4 中文提示词。"""
    style_cn, _, style_desc = _GBRO_STYLE_CATALOG[rec_key]
    has_fig1 = bool(face_ref)
    has_fig2 = len(content_refs) >= 1
    has_fig3 = len(content_refs) >= 2
    expr = expression or ("自信笃定" if rec_key != "style-08" else "")
    subj = subject_desc or clean_main

    fig1_std = (
        f"参考图1（09_host_face_ref.png）的真实五官特征、发型与神态，保持五官一致性，只要半身，{expr}"
        if has_fig1
        else f"真实亲切的行业主理人半身形象，{expr}"
    )
    fig2_note = (
        f"画面主视觉融入图2（{Path(content_refs[0]['path']).name}）所呈现的「{subj}」真实质感与核心画面"
        if has_fig2
        else f"搭配与「{subj}」相关的具象实物道具"
    )
    fig3_note = (
        f"；补充展示图3（{Path(content_refs[1]['path']).name}）作为次要叙事层次。"
        if has_fig3
        else ""
    )
    gbro_font_desc = (
        f"超粗方正中文黑体无衬线大字「{clean_main}」（纯白粗字带轻微暗色投影），重点关键词「{clean_sub}」使用高饱和亮黄色矩形色块配黑色超粗字体突出，字号巨大、行距紧凑、强对比一眼看清"
    )

    if rec_key == "style-01":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【前景主体】{fig1_std}，居中偏下站位，双手自然比划或托举{fig2_note}{fig3_note}",
            f"【文字排版】画面中上部采用{gbro_font_desc}，大字覆盖在人物身后被人物和主体部分遮挡形成层次感，前景散点极少主题小元素只做点缀。",
            "【光影与背景】背景采用深灰至炭黑柔和影棚渐变，主光打亮人物正面与道具轮廓，边缘光勾勒肩线，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-02":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【前景主体】{fig1_std}，人物呈现干净抠图感，手部将与「{subj}」相关的实物道具或卡片近大远小推向镜头（带有轻微动态模糊透视感）。"
            + (f" 道具界面或主盘清晰展示图2内容{fig3_note}" if has_fig2 else ""),
            f"【文字排版】画面上方中央放置{gbro_font_desc}，文字被前景主体部分遮挡形成立体层次，前景散点极少扁平小图标带轻微投影。",
            "【色彩与背景】背景采用单一低饱和纯净扁平底色（色块均匀统一，整体清爽干净），主体高饱和突出，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-03":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【绝对主视觉】参考图2作为画面绝对主视觉，占据画面约 65% 居中偏上展开，清晰锐利展现「{subj}」真实细节与质感{fig3_note}",
            f"【人物引导】{( '参考图1的五官特征，' if has_fig1 else '' )}半身人物体量偏小（约占画面 25%），置于画面右下侧偏下，微笑做引导手势指向图2主视觉方向。",
            f"【文字排版】中文标题「{clean_main}」与「{clean_sub}」采用醒目粗黑体压在主视觉边缘形成层次感，浅色或中性干净背景衬托主角，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-04":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【对比双卡】{fig1_std}，人物居中，左手捏着一张偏小、暗淡破旧感的对比卡片置于远景（写着「{clean_sub}」），右手将一张更大、明亮清晰的对比卡片猛地推向镜头前方带轻微动态模糊（写着「{clean_main}」），形成强烈近大远小与一明一暗对比。"
            + (f" 卡片内部主图参考图2展示「{subj}」{fig3_note}" if has_fig2 else ""),
            f"【文字排版】巨大的中文大字「{clean_main}」与亮点标签「{clean_sub}」覆盖在人物背后形成前后遮挡层次。",
            "【光影与背景】深色系影棚背景衬托双卡强烈对比，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-05":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【轻量人物】{('参考图1的五官特征，' if has_fig1 else '')}半身体量偏小（约占画面 20%），置于画面左下角，轻量自然神态朝向对侧留白区。",
            f"【极简文字】画面上方与右侧保持超过 60% 大面积浅米白留白，中文标题「{clean_main}」占据留白区主体，采用偏细或中等粗细的干净深色无衬线字体，字间距宽松呼吸感强；下方一行较小深灰副标题「{clean_sub}」作补充"
            + (f"（留白区旁轻量点缀图2微缩元素）" if has_fig2 else "。"),
            "【背景规范】整体浅色极简无多余装饰，构图克制高级，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-06":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【三层纵深】前景：将{('图2「' + subj + '」' if has_fig2 else '「' + subj + '」实物')}作为前景大元素置于侧前方带轻微投影与浮动感；中景：{fig1_std}，居于中景与前景元素形成局部遮挡；后景：错落排列 2 至 3 张轻微虚化的相关实拍小卡（{('含图3场景' if has_fig3 else '呼应主题场景')}）作为背景层。",
            f"【文字排版】巨大的中文大字「{clean_main}」与副标「{clean_sub}」采用纯白粗体配暗色描边，压在人物与前景元素之间强化三层纵深遮挡。",
            "【背景规范】深色沉稳背景衬托各层素材，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-07":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【侧置人物】{fig1_std}，置于画面左侧占画面宽度约 30%，身体和眼神自然朝向右侧大留白区。",
            f"【对侧留白】画面右侧约 65% 为大面积浅灰暖白留白区，超大深色中文标题「{clean_main}」与补充标签「{clean_sub}」占满留白区（主字大副字小，呼吸距离充足不拥挤）"
            + (f"，下方轻量嵌入图2「{subj}」参考小图。" if has_fig2 else "。"),
            "【背景规范】中性或浅色柔和背景，版面大气对比鲜明，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-08":
        fig1_back = (
            "参考图1的发型与身形特征，人物背对镜头站在画面中下方，只见后脑、肩膀和背部轮廓，发丝清晰，完全不露脸"
            if has_fig1
            else "人物背对镜头站在画面中下方，只见后脑、肩膀和背部轮廓，完全不露脸"
        )
        front_target = (
            f"人物前方与上方展现图2所呈现的「{subj}」开阔实景与纵深亮光{fig3_note}"
            if has_fig2
            else f"人物前方是通往「{subj}」的开阔纵深空间与温暖远景光影"
        )
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【背影构图】{fig1_back}，微微仰头或迈步向前具有动势感，{front_target}",
            f"【文字排版】巨大的白色中文大字「{clean_main}」与副标「{clean_sub}」位于人物上方开阔空间，字间距宽松，与背景对比清晰。",
            "【光影与背景】大气深色渐变背景营造强烈代入感与纵深感，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    elif rec_key == "style-09":
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【绝对主角】画面主体为「{subj}」，"
            + (f"直接采用图2实拍特写（清晰锐利、细节可读），占据画面约 65%{fig3_note}" if has_fig2 else "以高清特写占据画面约 65%，清晰锐利。"),
            f"【局部出镜】画面右下角边缘仅局部出镜{('参考图1的' if has_fig1 else '')}手部特写或半侧脸轮廓（占画面 15-20%），手指轻触或托举主体，人物只是见证者不抢主角位。",
            f"【文字排版】深色或高对比中文标题「{clean_main}」与标签「{clean_sub}」压在主体上方留白处，浅色中性背景让产品成为绝对焦点，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]
    else:  # style-10
        body = [
            f"【风格定位】{style_cn}（{style_desc}）。",
            f"【正面对视】{fig1_std}，正面居中直视镜头与观众建立强烈眼神接触，手势自然呼应「{subj}」"
            + (f"（脸部侧边极小点缀图2元素{fig3_note}）" if has_fig2 else "。"),
            f"【上下夹字】「{clean_main}」以超大号纯白粗黑体位于人物脸部上方，「{clean_sub}」以高饱和黄底黑字标签位于人物脸部下方，两行文字上下夹住脸部形成自然框架，留足呼吸距离，绝不遮挡眼睛和嘴巴。",
            "【光影与背景】高饱和纯色或深色渐变影棚背景与人物形成高对比，所有关键元素距画面四边至少保留约 10% 安全边距。",
        ]

    raw_prompt = "\n".join(["3:4 竖版构图。", "", *body])
    for banned in _GBRO_BANNED_FX:
        raw_prompt = raw_prompt.replace(banned, "")
    return raw_prompt


def build_gbro_cover_handoff(
    pipeline_dir: Path,
    title_main: str,
    title_sub: str,
    hook_text: str,
    track: str = "store",
    agent_info: Optional[Dict[str, Any]] = None,
    *,
    style_id: Optional[str] = None,
    gbro_style: Optional[str] = None,
    dish_or_subject: str = "",
    dir_plan: Optional[Dict[str, Any]] = None,
    hero_photo: Optional[Path] = None,
    group_photo: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """
    通用衔接内置 `gbro-cover-design` 10 风格多参考图封面制作技能：
    1. 自动从 A-roll 抽取五官最清晰自然的主播人像帧 (09_host_face_ref.png) 作为图1人脸垫图；
    2. 自动从实拍 B-roll 结合视觉索引抽取贴合本片菜品/产品/场景的内容帧 (09_content_ref_*.png) 作为图2+；
    3. 按 `dir_plan`（`gbro_cover_spec` / `cover_copy`）或内容动态匹配全部 10 套风格模板（含 `style-03` 缺图2安全降级），
       输出标准化 `09_gbro_cover_prompt.md` 与 `09_gbro_cover_handoff.json`。
    """
    pipeline_dir = Path(pipeline_dir)
    gbro_dir = SUBSKILLS_DIR / "gbro-cover-design"
    gbro_skill_md = gbro_dir / "SKILL.md"

    if dir_plan is None:
        dp_p = pipeline_dir / "03b_director_plan.json"
        if dp_p.is_file():
            try:
                dir_plan = read_json(dp_p)
            except Exception:
                dir_plan = None

    dp_obj = dir_plan if isinstance(dir_plan, dict) else {}
    gbro_spec = dp_obj.get("gbro_cover_spec") if isinstance(dp_obj.get("gbro_cover_spec"), dict) else {}
    cov_copy = dp_obj.get("cover_copy") if isinstance(dp_obj.get("cover_copy"), dict) else {}

    ae_sentences: List[Dict[str, Any]] = []
    ae_p = pipeline_dir / "03_audio_events.json"
    if ae_p.is_file():
        try:
            ae_sentences = list((read_json(ae_p) or {}).get("sentences") or [])
        except Exception:
            ae_sentences = []
    script_blob = _build_script_blob(ae_sentences, [title_main, title_sub, hook_text])

    eff_style_id = style_id or dp_obj.get("style_id")
    raw_subject_cand = str(
        dish_or_subject
        or gbro_spec.get("dish_or_subject")
        or cov_copy.get("dish_or_subject")
        or ""
    ).strip()
    eff_subject = (
        ""
        if (
            not raw_subject_cand
            or _is_raw_asset_token(raw_subject_cand, script_blob)
            or _is_chopped_asr_fragment(raw_subject_cand, ae_sentences)
            or _is_weak_cover_line(raw_subject_cand, script_blob=script_blob, sentences=ae_sentences)
        )
        else raw_subject_cand
    )

    face_ref = extract_best_host_face_frame(pipeline_dir, hero_photo=hero_photo)
    content_refs = extract_content_ref_frames(
        pipeline_dir,
        subject_hint=eff_subject,
        style_id=eff_style_id,
        max_refs=2,
        group_photo=group_photo,
    )

    cand_style = str(
        gbro_style
        or gbro_spec.get("gbro_style")
        or cov_copy.get("gbro_style")
        or ""
    ).strip()
    if cand_style not in _GBRO_STYLE_CATALOG:
        blob = f"{title_main} {title_sub} {hook_text}"
        m_num = re.search(r"(\d+)", str(eff_style_id or ""))
        idx_num = int(m_num.group(1)) if m_num else 1
        if any(k in blob for k in ("对比", "VS", "差价", "算账", "成本", "真相", "元", "块", "破产")):
            cand_style = "style-04"
        elif content_refs:
            pool_styles = ("style-03", "style-06", "style-09", "style-01")
            cand_style = pool_styles[(idx_num - 1) % len(pool_styles)]
        elif track == "store":
            cand_style = "style-01"
        else:
            cand_style = "style-10"

    fallback_from: Optional[str] = None
    if cand_style == "style-03" and not content_refs:
        fallback_from = "style-03"
        cand_style = "style-01" if track == "store" else "style-10"

    rec_key = cand_style
    style_cn, style_file, _ = _GBRO_STYLE_CATALOG[rec_key]
    style_ref_path = gbro_dir / "references" / style_file

    def _pick_gbro_field(cands: List[str], max_len: int, fallback: str) -> str:
        for raw_v in cands:
            v = _semantic_phrase_trim(str(raw_v or "").replace("\n", " "), max_len)
            if v and not _is_weak_cover_line(v, script_blob=script_blob, sentences=ae_sentences):
                return v
        return fallback

    clean_main = _pick_gbro_field(
        [gbro_spec.get("headline_top") or "", cov_copy.get("headline_top") or "", title_main],
        10,
        "核心真相",
    )
    clean_sub = _pick_gbro_field(
        [gbro_spec.get("highlight_badge") or "", cov_copy.get("highlight_badge") or "", title_sub],
        12,
        "实拍干货",
    )
    raw_gbro_sub = _semantic_phrase_trim(str(gbro_spec.get("sub_line") or cov_copy.get("sub_line") or ""), 14)
    sub_line = (
        raw_gbro_sub
        if raw_gbro_sub and not _is_weak_cover_line(raw_gbro_sub, script_blob=script_blob, sentences=ae_sentences)
        else ""
    )

    def _clean_ref_tags(tags_raw: Any) -> List[str]:
        out_t: List[str] = []
        for t in (tags_raw or []):
            ts = str(t or "").strip()
            if not ts:
                continue
            if _is_raw_asset_token(ts, script_blob) or _is_chopped_asr_fragment(ts, ae_sentences):
                continue
            if _is_weak_cover_line(ts, script_blob=script_blob, sentences=ae_sentences):
                continue
            if ts in _COVER_FILLER_KWS or _strip_cover_dangling_tail(ts, min_len=2) != ts:
                continue
            out_t.append(ts)
        return out_t

    if not eff_subject:
        clean_ref_tags = _clean_ref_tags(content_refs[0].get("tags") if content_refs else [])
        non_generic = [t for t in clean_ref_tags if t not in ("空镜特写", "暗调质感", "实拍特写")]
        eff_subject = (non_generic[0] if non_generic else (clean_ref_tags[0] if clean_ref_tags else "")) or clean_main

    prompt_text = _render_gbro_prompt_text(
        rec_key,
        clean_main=clean_main,
        clean_sub=clean_sub,
        sub_line=sub_line,
        subject_desc=eff_subject,
        expression=str(gbro_spec.get("expression") or "").strip(),
        face_ref=face_ref,
        content_refs=content_refs,
    )

    output_3x4_target = pipeline_dir / "09_gbro_i2i_cover_3x4.png"
    prompt_md = pipeline_dir / "09_gbro_cover_prompt.md"
    fig2_md_lines = (
        [
            f"- **图 {idx + 2}（内容实拍参考图）**：`{Path(str(ref['path'])).name}`（标签：{', '.join(_clean_ref_tags(ref.get('tags'))) or '实拍主视觉'}）"
            for idx, ref in enumerate(content_refs)
        ]
        if content_refs
        else ["- **图 2+（内容实拍参考图）**：当前项目为纯口播单机镜头，无额外实拍特写参考图"]
    )
    face_name = Path(str(face_ref["path"])).name if face_ref and face_ref.get("path") else ""
    prompt_md.write_text(
        "\n".join([
            "# 多参考图 3:4 竖版封面制作指引",
            "",
            "- **画幅要求**：`3:4` 竖版（目标输出：`09_gbro_i2i_cover_3x4.png`）",
            f"- **推荐封面样式**：{style_cn}",
            f"- **核心主体/主题**：`{eff_subject}`",
            f"- **图 1（人脸参考垫图）**：`{face_name}`" if face_name else "- **图 1（人脸参考垫图）**：当前项目无真人出镜镜头，可跳过图1或由用户补充个人照",
            *fig2_md_lines,
            "",
            "## 可直接用于生图模型的 3:4 竖版提示词",
            "",
            "```text",
            prompt_text,
            "```",
            "",
            "> 提醒：生图完成后请逐字核对画面中文标题是否有错字或多笔少笔。",
            "",
        ]),
        encoding="utf-8",
    )

    ref_order = []
    if face_ref:
        ref_order.append("figure_1_face_ref")
    for idx in range(len(content_refs)):
        ref_order.append(f"figure_2_content_refs[{idx}]")

    handoff: Dict[str, Any] = {
        "enabled": True,
        "schema_version": "v12.1",
        "agent": (agent_info or {}).get("agent", "antigravity"),
        "signal": (agent_info or {}).get("signal", "universal"),
        "aspect_ratio": "3:4",
        "subskill_skill_md": str(gbro_skill_md.resolve()) if gbro_skill_md.is_file() else "builtin:gbro_10_styles",
        "recommended_style_id": rec_key,
        "recommended_style_name": style_cn,
        "recommended_style_template": str(style_ref_path.resolve()) if style_ref_path.is_file() else None,
        "gbro_style": rec_key,
        "dish_or_subject": eff_subject,
        "figure_1_face_ref": face_ref,
        "figure_2_content_refs": content_refs,
        "has_broll_content_refs": bool(content_refs),
        "output_path": str(output_3x4_target.resolve()),
        "recommended_lovart_params": {
            "aspect_ratio": "3:4",
            "preferred_models": ["seedream/seedream-5-5", "openai/gpt-image-2", "vertex/nano-banana-2-1"],
            "ref_image_order": ref_order,
        },
        "prompt_md": str(prompt_md.resolve()),
        "prompt_text": prompt_text,
    }
    if fallback_from:
        handoff["style_fallback_from"] = fallback_from
        handoff["style_fallback_reason"] = "style-03 requires mandatory figure_2_content_refs"

    write_json(pipeline_dir / "09_gbro_cover_handoff.json", handoff)
    print(f"[step9] 已抽取多参考图(图1={bool(face_ref)}, 图2+={len(content_refs)})并生成 {rec_key} 封面提示词 -> {prompt_md.name}")
    return handoff


def run_step9(
    pipeline_dir: Path,
    track: str = "store",
    style_id: Optional[str] = None,
    code_cover_4k: bool = False,
    agent: Optional[str] = None,
    cover_photo: Optional[Path] = None,
    cover_group_photo: Optional[Path] = None,
    hero_photo: Optional[Path] = None,
) -> Dict[str, Any]:
    audio_events = read_json(pipeline_dir / "03_audio_events.json")
    edl = read_json(pipeline_dir / "04_edl.json")
    color_p = pipeline_dir / "07_color_plan.json"
    color_plan = read_json(color_p) if color_p.exists() else None
    raw_intel_p = pipeline_dir / "00_raw_intel.json"
    raw_intel = read_json(raw_intel_p) if raw_intel_p.exists() else {}

    eff_style = style_id or edl.get("style_id") or load_style_applied(pipeline_dir)
    pal = resolve_style_palette(eff_style, track=track)

    sentences = audio_events["sentences"]
    code_spec_p = pipeline_dir / "00_code_spec.json"
    is_code_video = bool(code_cover_4k or code_spec_p.is_file() or edl.get("code_video_mode"))
    code_spec_doc = read_json(code_spec_p) if code_spec_p.is_file() else {}
    script_blob = _build_script_blob(
        sentences,
        [str(code_spec_doc.get("title") or ""), str(code_spec_doc.get("one_idea") or "")],
    )

    hook_text = sentences[0]["text"] if sentences else "先看真实对比再决定"
    keywords = _clean_cover_keywords(sentences)
    clean_clauses = _extract_clean_clauses(sentences, max_sentences=6)
    hook_norm = _strip_leading_meta_intro(_normalize_unpunctuated_copula(hook_text))
    hook_clean = _strip_cover_dangling_tail(_trim_sentence_boundary(hook_norm, 22) or "先看真实对比再决定", min_len=3)
    top_kw = _semantic_phrase_trim(keywords[0], 9) if keywords else (_semantic_phrase_trim(hook_clean, 6) or "核心要点")
    sec_kw = _semantic_phrase_trim(
        next((k for k in keywords[1:] if k != top_kw and k not in top_kw and top_kw not in k), ""),
        9,
    )

    sent2_raw = _strip_leading_meta_intro(_normalize_unpunctuated_copula(sentences[1]["text"])) if len(sentences) > 1 else ""
    sent2_clean = _strip_cover_dangling_tail(_trim_sentence_boundary(sent2_raw, 22), min_len=3)
    hook_parts = [p.strip() for p in re.split(r"[，,。！？!?；;\n]+", hook_norm) if p.strip()]

    c1_idx = 0
    core_claim_1 = clean_clauses[0] if clean_clauses else hook_clean
    if (
        len(clean_clauses) >= 2
        and (
            _is_weak_cover_line(core_claim_1, script_blob=script_blob, sentences=sentences)
            or (len(core_claim_1) <= 8 and re.match(r"^(?:拍|做|讲|聊|看)?(?:这|那|一)[个条种次句]", core_claim_1))
        )
    ):
        c1_idx = 1
        core_claim_1 = clean_clauses[1]
    core_claim_1 = _strip_leading_quantifier(core_claim_1)
    core_claim_2 = next(
        (
            c
            for c in clean_clauses[c1_idx + 1:]
            if c != core_claim_1
            and c not in core_claim_1
            and core_claim_1 not in c
            and not _is_weak_cover_line(c, script_blob=script_blob, sentences=sentences)
        ),
        "",
    )
    if core_claim_2:
        core_claim_2 = _strip_leading_quantifier(core_claim_2)
    hook_is_weak = _is_weak_cover_line(hook_clean, script_blob=script_blob, sentences=sentences)
    hook_for_copy = (
        (f"{core_claim_1}，{core_claim_2}" if core_claim_2 else core_claim_1)
        if (c1_idx > 0 or hook_is_weak)
        else hook_clean
    )

    raw_qs = raw_intel.get("customer_questions", [])
    raw_pains = raw_intel.get("pain_keywords", [])
    pain_phrase = ""
    if raw_pains:
        p0 = str(raw_pains[0]).strip()
        if p0 and not _is_raw_asset_token(p0, script_blob):
            pain_phrase = f"{p0}讲透" if p0.endswith("问题") else f"{p0}问题讲透"

    default_sub_fallback = "实拍过程拆解" if track == "store" else "实操核心要点"
    claim1_plain = re.sub(r"[，,。！？!?、；;：:\s]+", "", core_claim_1)
    if len(claim1_plain) > 9:
        hero_split = _split_balanced_hero_lines(core_claim_1, max_chars=9)
        cover_main_l1 = _strip_leading_quantifier(hero_split[0]) or top_kw
        l2_split_cand = hero_split[1] if len(hero_split) > 1 else ""
    else:
        cover_main_l1 = _semantic_phrase_trim(_strip_leading_quantifier(core_claim_1), 9) or top_kw
        l2_split_cand = ""

    l2_candidates = [l2_split_cand, core_claim_2, sec_kw, sent2_clean]
    cover_main_l2 = ""
    for raw_c in l2_candidates:
        if not raw_c:
            continue
        c_no_lead = _LEADING_FILLER_PREFIX_RE.sub("", str(raw_c)).strip() or str(raw_c)
        cand = _semantic_phrase_trim(_strip_leading_quantifier(c_no_lead), 9)
        if (
            len(cand) >= 2
            and cand != cover_main_l1
            and cand not in cover_main_l1
            and cover_main_l1 not in cand
            and not _is_weak_cover_line(cand, script_blob=script_blob, sentences=sentences)
        ):
            cover_main_l2 = cand
            break
    if not cover_main_l2:
        cover_main_l2 = default_sub_fallback

    t_c1 = _trim_sentence_boundary(core_claim_1, 16)
    t_c2 = _trim_sentence_boundary(core_claim_2, 16)
    t_c2_colon = _LEADING_FILLER_PREFIX_RE.sub("", t_c2).strip() or t_c2
    sub_topic = _semantic_phrase_trim(sec_kw or top_kw, 8)
    if sub_topic and (sub_topic in cover_main_l1 or sub_topic in cover_main_l2 or _is_weak_cover_line(sub_topic, script_blob=script_blob, sentences=sentences)):
        alt_st = _semantic_phrase_trim(top_kw if sub_topic == sec_kw else sec_kw, 8)
        sub_topic = alt_st if alt_st and not _is_weak_cover_line(alt_st, script_blob=script_blob, sentences=sentences) else ""

    fact_signals = _extract_fact_signals(sentences, raw_intel=raw_intel, keywords=keywords)
    seed_for_titles = (
        _trim_sentence_boundary(fact_signals["customer_quotes"][0], 26)
        if fact_signals["customer_quotes"]
        else (
            _trim_sentence_boundary(f"{t_c1}，{t_c2}", 26)
            if (t_c2 and t_c2 != t_c1)
            else _trim_sentence_boundary(hook_for_copy, 26)
        )
    )
    titles = _build_fact_driven_titles(
        fact_signals,
        clean_hook=hook_for_copy,
        clean_seed=seed_for_titles,
        core_line=t_c2_colon or t_c1,
        top_kw=top_kw,
        sec_kw=sec_kw,
        max_chars=28,
        style="douyin",
    )
    if track == "store":
        cover_sub = (
            _semantic_phrase_trim(f"门店实拍 · {pain_phrase}", 14)
            if pain_phrase
            else (f"实拍纪实 · {sub_topic}" if sub_topic and sub_topic not in (cover_main_l1, cover_main_l2) else default_sub_fallback)
        )
        hashtags = f"#{top_kw} #同城探店 #实体店日常 #本地生活 #真实记录"
    else:
        cover_sub = (
            f"实操复盘 · {sub_topic}"
            if sub_topic and sub_topic not in (cover_main_l1, cover_main_l2)
            else default_sub_fallback
        )
        hashtags = f"#{top_kw} #真实记录 #一线实拍 #实测数据"

    if is_code_video:
        raw_spec_title = str(code_spec_doc.get("title") or "").strip()
        spec_idea = str(code_spec_doc.get("one_idea") or "").strip()
        spec_title = _recover_complete_clause(raw_spec_title, sentences, spec_idea) if raw_spec_title else ""
        if spec_title and _is_weak_cover_line(spec_title, script_blob=script_blob, sentences=sentences):
            spec_title = ""
        hero_src = spec_title or (clean_clauses[0] if clean_clauses else "") or (hook_parts[0] if hook_parts else hook_clean) or top_kw
        hero_split = _split_balanced_hero_lines(hero_src, max_chars=9)
        cover_main_l1 = _strip_cover_dangling_tail(hero_split[0], min_len=3)
        if len(hero_split) > 1 and hero_split[1] != cover_main_l1 and not _is_weak_cover_line(hero_split[1], script_blob=script_blob, sentences=sentences):
            cover_main_l2 = _strip_cover_dangling_tail(hero_split[1], min_len=3)
        else:
            spec_idea_clauses = [
                _strip_cover_dangling_tail(p.strip(), min_len=3)
                for p in re.split(r"[，,。！？!?；;\n]+", _normalize_unpunctuated_copula(spec_idea))
                if p.strip()
            ]
            l2_pool = [
                *spec_idea_clauses,
                *clean_clauses[1:],
                hook_parts[1] if len(hook_parts) > 1 else "",
                sec_kw,
                top_kw,
                sent2_clean,
                "结构化拆解",
            ]
            cover_main_l2 = next(
                (
                    cand
                    for raw_cand in l2_pool
                    for cand in [_semantic_phrase_trim(raw_cand, 9)]
                    if cand
                    and len(cand) >= 2
                    and cand != cover_main_l1
                    and cand not in cover_main_l1
                    and cover_main_l1 not in cand
                    and not _is_weak_cover_line(cand, script_blob=script_blob, sentences=sentences)
                ),
                "结构化拆解",
            )
        sub_cands_code = [
            *(clean_clauses[1:] if len(clean_clauses) > 1 else []),
            sec_kw,
            *(re.split(r"[，,。！？!?；;\n]+", spec_idea) if spec_idea else []),
            top_kw,
        ]
        cover_sub = next(
            (
                cand
                for raw_s in sub_cands_code
                for cand in [_semantic_phrase_trim(str(raw_s or ""), 12)]
                if cand
                and len(cand) >= 4
                and cand not in (cover_main_l1, cover_main_l2)
                and cand not in f"{cover_main_l1}{cover_main_l2}"
                and f"{cover_main_l1}{cover_main_l2}" not in cand
                and not _is_weak_cover_line(cand, script_blob=script_blob, sentences=sentences)
            ),
            "核心原理拆解",
        )
        if spec_title:
            clean_spec_t = _trim_sentence_boundary(spec_title, 28)
            if clean_spec_t and not _is_weak_cover_line(clean_spec_t, script_blob=script_blob, sentences=sentences):
                titles = [clean_spec_t, *[t for t in titles if t != clean_spec_t][:2]]

    dir_plan_p = pipeline_dir / "03b_director_plan.json"
    dir_plan = read_json(dir_plan_p) if dir_plan_p.is_file() else {}
    dir_acts = list(dir_plan.get("acts") or [])
    cov_spec = dir_plan.get("cover_copy") if isinstance(dir_plan.get("cover_copy"), dict) else None
    is_unified_s02 = (eff_style == "style_02") and (
        str(dir_plan.get("theme_profile") or "") == "style_02_unified" or dir_plan_p.is_file()
    )
    is_canto_script = bool(re.search(r"[喺咗佢咁嘅啲嚟唔睇]", script_blob))
    store_tag_prefix = "粤语实拍" if is_canto_script else "门店实拍"
    if not is_code_video and cov_spec and (cov_spec.get("headline_top") or cov_spec.get("highlight_badge")):
        cand_h1 = _semantic_phrase_trim(str(cov_spec.get("headline_top") or ""), 10)
        cand_h2 = _semantic_phrase_trim(str(cov_spec.get("highlight_badge") or ""), 10)
        if cand_h1 and not _is_weak_cover_line(cand_h1, script_blob=script_blob, sentences=sentences):
            cover_main_l1 = cand_h1
        if (
            cand_h2
            and not _is_weak_cover_line(cand_h2, script_blob=script_blob, sentences=sentences)
            and cand_h2 != cover_main_l1
            and cand_h2 not in cover_main_l1
            and cover_main_l1 not in cand_h2
        ):
            cover_main_l2 = cand_h2
        raw_sub = _semantic_phrase_trim(str(cov_spec.get("sub_line") or ""), 14)
        sub_valid = bool(
            raw_sub
            and not _is_weak_cover_line(raw_sub, script_blob=script_blob, sentences=sentences)
            and raw_sub not in (cover_main_l1, cover_main_l2)
        )
        sub_tag = sub_topic or _semantic_phrase_trim(cover_main_l2, 7) or "核心要点"
        cover_sub = raw_sub if sub_valid else (
            f"{store_tag_prefix} · {sub_tag}" if track == "store" else f"实操复盘 · {sub_tag}"
        )
    elif not is_code_video and dir_acts:
        act0 = dir_acts[0].get("visual_copy") or {}
        act1 = dir_acts[1].get("visual_copy") or {} if len(dir_acts) > 1 else {}
        a0_items = [str(x).strip() for x in (act0.get("items") or []) if str(x).strip()]
        a0_hl = str(act0.get("headline") or "").strip()
        a1_hl = str(act1.get("headline") or "").strip()
        # 自动拼接饱满短句（严禁出现「那年」「六百」单薄二字残片）
        cand_pairs = [
            x for x in [a0_hl, *a0_items, a1_hl]
            if len(x) >= 3 and not _is_weak_cover_line(x, script_blob=script_blob, sentences=sentences)
        ]
        if len(a0_hl) == 2 and a0_items and len(a0_hl + a0_items[0]) <= 8:
            joined_pair = f"{a0_hl}·{a0_items[0]}"
            if not _is_weak_cover_line(joined_pair, script_blob=script_blob, sentences=sentences):
                cand_pairs.insert(0, joined_pair)
        num_item = next((x for x in cand_pairs if any(ch.isdigit() for ch in x)), "")
        cover_main_l1 = _semantic_phrase_trim(num_item or (cand_pairs[0] if cand_pairs else cover_main_l1), 9) or cover_main_l1
        sub_pool = [x for x in cand_pairs if x and x != cover_main_l1 and x not in cover_main_l1]
        if sub_pool:
            cover_main_l2 = _semantic_phrase_trim(sub_pool[0], 9) or cover_main_l2
        elif len(hook_parts) >= 2 and hook_parts[1] != cover_main_l1:
            alt_hp = _semantic_phrase_trim(hook_parts[1], 9)
            if alt_hp and alt_hp != cover_main_l1 and not _is_weak_cover_line(alt_hp, script_blob=script_blob, sentences=sentences):
                cover_main_l2 = alt_hp
        sec_clean = re.sub(r"^(不是|但是|而且|所以)", "", str(cover_main_l2 or "")).strip() or "核心要点"
        sec_tag = _semantic_phrase_trim(sec_clean, 7) or "核心要点"
        cover_sub = (
            f"{store_tag_prefix} · {sec_tag}" if track == "store" else f"实操复盘 · {sec_tag}"
        )
    else:
        # 无总谱时亦禁用 2 字碎片复读，确保封面双行表达完整人话
        if len(cover_main_l1) <= 3 and len(clean_clauses) >= 1 and len(clean_clauses[0]) >= 4:
            cover_main_l1 = _semantic_phrase_trim(_strip_leading_quantifier(clean_clauses[0]), 9) or cover_main_l1
        if len(cover_main_l2) <= 3 or cover_main_l2 == cover_main_l1:
            cand_b = next(
                (
                    _semantic_phrase_trim(_strip_leading_quantifier(cl), 9)
                    for cl in clean_clauses[1:]
                    if len(_semantic_phrase_trim(cl, 9)) >= 4 and _semantic_phrase_trim(cl, 9) != cover_main_l1
                ),
                "",
            )
            cover_main_l2 = cand_b or _semantic_phrase_trim(sent2_clean, 9) or default_sub_fallback

    titles = [_strip_cover_dangling_tail(str(t).rstrip("。"), min_len=3) for t in titles if str(t).strip()]

    # 黄金 3 秒「视 / 听 / 文三轨错位互补协议」强制审计：杜绝首帧大字照抄第一句口播
    dp_tth = dir_plan.get("three_track_hook") if isinstance(dir_plan.get("three_track_hook"), dict) else {}
    edl_clips = list(edl.get("clips") or [])
    first_clip_cue = str((edl_clips[0].get("purpose") or edl_clips[0].get("track_role") or "") if edl_clips else "").strip()
    visual_cue_for_audit = str(
        dp_tth.get("visual_cue")
        or (cov_spec.get("dish_or_subject") if isinstance(cov_spec, dict) else "")
        or first_clip_cue
        or top_kw
        or "主讲人实拍特写"
    ).strip()
    if dp_tth.get("opening_text") and not is_code_video:
        dp_open = _semantic_phrase_trim(str(dp_tth["opening_text"]).strip(), 10)
        if dp_open and not _is_weak_cover_line(dp_open, script_blob=script_blob, sentences=sentences):
            cover_main_l1 = dp_open
    first_spoken_line = str(sentences[0].get("text") or "").strip() if sentences else ""
    three_track_audit = audit_three_track_complementarity(
        visual_cue_for_audit,
        cover_main_l1,
        first_spoken_line,
        sentences=sentences,
        raw_intel=raw_intel,
    )
    if three_track_audit.get("rewritten") and three_track_audit.get("final_opening_text"):
        new_l1 = str(three_track_audit["final_opening_text"]).strip()
        if new_l1 and new_l1 != cover_main_l1:
            cover_main_l1 = new_l1
            if cover_main_l2 == cover_main_l1 or cover_main_l1 in cover_main_l2 or cover_main_l2 in cover_main_l1:
                alt_l2 = next(
                    (
                        _semantic_phrase_trim(cl, 9)
                        for cl in (fact_signals["contrast_clauses"] + fact_signals["evidence_items"] + clean_clauses[1:])
                        if _semantic_phrase_trim(cl, 9)
                        and _semantic_phrase_trim(cl, 9) != cover_main_l1
                        and cover_main_l1 not in _semantic_phrase_trim(cl, 9)
                    ),
                    default_sub_fallback,
                )
                cover_main_l2 = alt_l2 or default_sub_fallback

    cover_main = f"{cover_main_l1}\n{cover_main_l2}"
    cover_path = pipeline_dir / "09_cover.jpg"
    cover_3x4_path = pipeline_dir / "09_cover_3x4.jpg"
    ui_preview_path = pipeline_dir / "09_ui_safe_preview.jpg"

    gbro_i2i_p: Optional[Path] = None
    is_gbro_9x16 = False
    for raw_key, cands, cand_is_9x16 in (
        ("gbro_cover_9x16_path", ("09_gbro_i2i_cover_9x16.png", "09_gbro_i2i_cover_9x16.jpg", "09_gbro_i2i_cover_9x16.jpeg"), True),
        ("gbro_cover_3x4_path", ("09_gbro_i2i_cover_3x4.png", "09_gbro_i2i_cover_3x4.jpg", "09_gbro_i2i_cover_3x4.jpeg"), False),
    ):
        raw_p = str(dir_plan.get(raw_key) or "").strip()
        cand_p: Optional[Path] = Path(raw_p).expanduser() if raw_p else None
        if cand_p and cand_p.is_file():
            gbro_i2i_p = cand_p
            is_gbro_9x16 = cand_is_9x16
            break
        for cand_name in cands:
            cp = pipeline_dir / cand_name
            if cp.is_file():
                gbro_i2i_p = cp
                is_gbro_9x16 = cand_is_9x16
                break
        if gbro_i2i_p is not None:
            break

    person_cutout_applied = False
    person_mask_img: Optional[Image.Image] = None
    best_meta: Dict[str, Any] = {
        "score": 0.98 if is_gbro_9x16 else 0.96,
        "detail": "gbro_i2i_cover_9x16" if is_gbro_9x16 else "gbro_i2i_cover",
        "graded_matched": True,
    }
    cover_mode = "template_composite"
    cover_aspect = "9x16_composite"
    first_frame_cover_enabled = False if dir_plan.get("first_frame_cover_enabled") is False else True

    if gbro_i2i_p is not None and is_gbro_9x16:
        # 9:16 原生封面直出路径：无模糊填边高质量输出 1080x1920，再严格居中裁切中央 1080x1440 安全区。
        cover_mode = "gbro_i2i_generated"
        cover_aspect = "9x16_native"
        with Image.open(gbro_i2i_p) as src_im:
            src_rgb = src_im.convert("RGB")
        if src_rgb.size == (CANVAS_WIDTH, CANVAS_HEIGHT):
            composed = src_rgb
        else:
            composed = ImageOps.fit(
                src_rgb,
                (CANVAS_WIDTH, CANVAS_HEIGHT),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
        composed.save(cover_path, quality=95)

        safe_y0 = (CANVAS_HEIGHT - 1440) // 2
        crop_3x4 = composed.crop((0, safe_y0, CANVAS_WIDTH, safe_y0 + 1440))
        crop_3x4.save(cover_3x4_path, quality=94)

        fit_sub = cover_sub
        card_y = 260
        thumb_eval_box = (80, 260, 1000, 760)
        font_path = find_commercial_font(["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "NotoSansSC-Bold.ttf"])
    elif gbro_i2i_p is not None:
        # V11 真图生图 gbro-cover-design 3:4 回退路径：保持原图文字与人像零二次压字污染，
        # 标准输出 3:4 (1080x1440) 并柔化上下延展成 9:16 (1080x1920) 完整海报。
        cover_mode = "gbro_i2i_generated"
        cover_aspect = "3x4_extended"
        with Image.open(gbro_i2i_p) as src_im:
            src_rgb = src_im.convert("RGB")
        sw, sh = src_rgb.size
        target_ratio = 3.0 / 4.0
        cur_ratio = sw / float(max(1, sh))
        if abs(cur_ratio - target_ratio) > 0.02:
            if cur_ratio > target_ratio:
                nw = int(round(sh * target_ratio))
                x0 = max(0, (sw - nw) // 2)
                src_rgb = src_rgb.crop((x0, 0, x0 + nw, sh))
            else:
                nh = int(round(sw / target_ratio))
                y0 = max(0, (sh - nh) // 2)
                src_rgb = src_rgb.crop((0, y0, sw, y0 + nh))
        crop_3x4 = src_rgb.resize((CANVAS_WIDTH, 1440), Image.Resampling.LANCZOS)
        crop_3x4.save(cover_3x4_path, quality=94)

        composed = _extend_34_to_916_soft(crop_3x4)
        composed.save(cover_path, quality=94)

        fit_sub = cover_sub
        card_y = 260
        thumb_eval_box = (80, 260, 1000, 760)
        font_path = find_commercial_font(["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "NotoSansSC-Bold.ttf"])
    else:
        photo_cfg = _resolve_cover_photo_config(
            pipeline_dir,
            cover_photo=cover_photo,
            cover_group_photo=cover_group_photo,
            hero_photo=hero_photo,
        )
        eff_custom_hero = photo_cfg["cover_photo"] or photo_cfg["hero_photo"]
        eff_custom_group = photo_cfg["cover_group_photo"]

        with tempfile.TemporaryDirectory(prefix="svs_cover_") as td:
            td_p = Path(td)
            if not is_code_video and (eff_custom_hero is not None or eff_custom_group is not None):
                best_frame_p, best_meta = _build_custom_cover_base(eff_custom_hero, eff_custom_group, td_p)
                cover_mode = str(best_meta.get("detail") or "custom_hero_photo")
            else:
                best_frame_p, best_meta = pick_best_cover_frame(
                    edl, pipeline_dir, td_p, color_plan=color_plan, audio_events=audio_events
                )
            if best_frame_p and best_frame_p.exists():
                base_img = Image.open(best_frame_p).convert("RGBA")
                # 决策 2A：若存在真人人脸主体且本机支持 macOS 原生 Apple Vision 前景人像分割，预提取人物前景蒙版用于主体压字纵深海报
                if (
                    best_meta.get("has_real_face", True)
                    and best_meta.get("face_bbox")
                    and not is_code_video
                    and best_meta.get("custom_layout") != "group_hero_split"
                ):
                    mask_p = td_p / "person_mask.png"
                    if segment_person_mask(best_frame_p, mask_p):
                        try:
                            with Image.open(mask_p) as m_im:
                                m_l = m_im.convert("L").resize((CANVAS_WIDTH, CANVAS_HEIGHT), Image.Resampling.BILINEAR)
                                m_arr = np.asarray(m_l, dtype=np.float32)
                                cov = float(np.mean(m_arr >= 128.0))
                                if 0.08 <= cov <= 0.65:
                                    person_mask_img = m_l
                        except Exception:
                            person_mask_img = None
            else:
                base_img = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), hex_to_rgba(pal["bg_hex"], 255))

        cover_rules = load_typography_cover_rules()
        layouts_cfg = cover_rules.get("cover_3x4_layouts") or {}
        style_entry = load_style_spectrum_entry(eff_style) if eff_style else None
        cover_layout_id = str(((style_entry or {}).get("title_cover_layout") or {}).get("layout_id") or "")
        is_code_cover_layout = bool((is_code_video or best_meta.get("is_code_broll")) and not best_meta.get("has_real_face"))
        is_custom_group_split = (not is_code_cover_layout) and (best_meta.get("custom_layout") == "group_hero_split")
        has_custom_hero_single = (not is_code_cover_layout) and (not is_custom_group_split) and str(best_meta.get("detail") or "").startswith("custom_")
        use_gbro_poster = (not is_code_cover_layout) and (not is_custom_group_split) and (
            has_custom_hero_single
            or bool(cov_spec)
            or dir_plan_p.is_file()
            or eff_style == "style_02"
            or cover_layout_id not in ("four_corner_editorial",)
        )
        use_jianying_poster = (not is_code_cover_layout) and (not is_custom_group_split) and (not use_gbro_poster) and (cover_layout_id == "jianying_poster_4zone")
        sub_spec = (style_entry or {}).get("subtitle_spec") or {}
        style_font_cands = sub_spec.get("font_candidates") or pal.get("font_candidates")
        if is_code_cover_layout or is_custom_group_split or use_gbro_poster or is_unified_s02:
            # 狗哥爆款封面 / 自定义主角拼版 / 纯代码封面：超粗无衬线方正黑体，硬朗高点击视觉冲击
            style_font_cands = ["AlimamaShuHeiTi-Bold.otf", "SourceHanSansCN-Bold.otf", "NotoSansSC-Bold.ttf"]
        kw_hex_style = "#FFE135" if (use_gbro_poster or is_code_cover_layout or is_custom_group_split) else str(sub_spec.get("keyword_color") or pal.get("accent_hex") or "#FFBF17")

        card_x1, card_x2 = 80, SAFE_ZONE["x_max"] - 20  # [80, 860] -> w=780
        card_h = 340
        card_y = _choose_cover_card_y(best_meta.get("face_bbox"), card_h=card_h)

        scrim_layer = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
        overlay = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
        mid_layer = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        scrim_draw = ImageDraw.Draw(scrim_layer)
        font_path = find_commercial_font(style_font_cands)

        if is_code_cover_layout:
            # 纯代码 / --code-html 封面专版：深色背景虚化压暗 + 顶部安全区独立头牌(y=256..528) + 下方居中圆角展示框(y=548..1458)，
            # 彻底杜绝大字砸中 HTML <h1> 或底部指标卡，同时 100% 落入 SAFE_ZONE 与 3:4 窗内
            src_w, src_h = base_img.size
            crop_top = 110 if src_h >= 1680 else 0
            crop_bot = min(src_h, 1680)
            html_crop = base_img.crop((0, crop_top, src_w, max(crop_top + 100, crop_bot)))
            bg_blur = ImageEnhance.Brightness(base_img.convert("RGB")).enhance(0.18).filter(ImageFilter.GaussianBlur(radius=28))
            base_img = bg_blur.convert("RGBA")
            scrim_draw.rectangle([0, 0, CANVAS_WIDTH, CANVAS_HEIGHT], fill=(6, 10, 20, 210))

            safe_x = 84
            safe_w = SAFE_ZONE["x_max"] - safe_x - 16  # 780px
            accent_rgb = hex_to_rgba(pal.get("accent_hex") or "#5CE1E6", 255)[:3]
            if contrast_ratio(accent_rgb, (16, 24, 42)) < 4.5:
                accent_rgb = (92, 225, 230)

            f_sub_c, fit_sub = _fit_text(
                draw, cover_sub, font_path, 34, safe_w - 40, min_size=22,
                stroke_width=0, shadow_dx=0, draw_x=safe_x,
            )
            sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub_c)
            badge_w = min(safe_w, max(200, int(sub_bb[2] - sub_bb[0]) + 44))
            badge_h = 52
            draw.rounded_rectangle(
                [safe_x, 258, safe_x + badge_w, 258 + badge_h],
                radius=12, fill=(18, 30, 52, 245), outline=(*accent_rgb, 230), width=2,
            )
            draw.text(
                (safe_x + badge_w // 2, 258 + badge_h // 2 - int(sub_bb[1] // 3)),
                fit_sub, fill=(*accent_rgb, 255), font=f_sub_c, anchor="mm",
            )

            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 82, safe_w, min_size=44,
                stroke_width=4, shadow_dx=3, draw_x=safe_x, max_right=SAFE_ZONE["x_max"],
            )
            draw.text((safe_x + 3, 326 + 4), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=4, stroke_fill=(0, 0, 0, 235))
            draw.text((safe_x, 326), fit_l1, fill=(255, 255, 255, 255), font=f_l1, stroke_width=4, stroke_fill=(0, 0, 0, 255))

            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, 74, safe_w, min_size=40,
                stroke_width=4, shadow_dx=3, draw_x=safe_x, max_right=SAFE_ZONE["x_max"],
            )
            draw.text((safe_x + 3, 422 + 4), fit_l2, fill=(0, 0, 0, 235), font=f_l2, stroke_width=4, stroke_fill=(0, 0, 0, 235))
            draw.text((safe_x, 422), fit_l2, fill=(255, 225, 53, 255), font=f_l2, stroke_width=4, stroke_fill=(0, 0, 0, 255))
            draw.rounded_rectangle([safe_x, 514, safe_x + 180, 519], radius=3, fill=(*accent_rgb, 235))

            # 将底层 HTML 主画面缩放入下方独立展示卡 [y=544..1458]，不与顶部大字或安全区边框冲突
            cw_s, ch_s = html_crop.size
            max_cw, max_ch = safe_w, 900
            sc_card = min(max_cw / float(max(1, cw_s)), max_ch / float(max(1, ch_s)))
            new_cw = max(120, int(round(cw_s * sc_card)))
            new_ch = max(160, int(round(ch_s * sc_card)))
            card_img = html_crop.resize((new_cw, new_ch), Image.Resampling.LANCZOS).convert("RGBA")
            c_mask = Image.new("L", (new_cw, new_ch), 0)
            ImageDraw.Draw(c_mask).rounded_rectangle([0, 0, new_cw, new_ch], radius=22, fill=255)
            card_img.putalpha(c_mask)
            cx_pos = safe_x + (safe_w - new_cw) // 2
            cy_pos = 544 + max(0, (max_ch - new_ch) // 2)
            draw.rounded_rectangle(
                [cx_pos - 4, cy_pos - 4, cx_pos + new_cw + 4, cy_pos + new_ch + 4],
                radius=24, fill=(10, 16, 30, 220), outline=(*accent_rgb, 145), width=2,
            )
            overlay.alpha_composite(card_img, dest=(cx_pos, cy_pos))
            draw = ImageDraw.Draw(overlay)
            card_y = 258
            l1_bb = draw.textbbox((safe_x, 326), fit_l1, font=f_l1, stroke_width=4)
            thumb_eval_box = (
                safe_x - 4,
                252,
                min(860, max(safe_x + 360, int(l1_bb[2]) + 16)),
                524,
            )
        elif is_custom_group_split:
            # 双焦点拼版封面：顶部横幅标题 + 中上活动/实景大合照画框 + 左下亮黄焦点词卡 + 右下主角高清肖像
            for gy in range(0, 460, 4):
                a = int(170 * (1.0 - gy / 460.0))
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(8, 10, 14, a))

            safe_x = 76
            top_safe_w = SAFE_ZONE["x_max"] - safe_x - 16
            fit_sub = cover_sub
            if cover_sub:
                f_sub_s, fit_sub = _fit_text(
                    draw, cover_sub, font_path, 34, top_safe_w, min_size=22,
                    stroke_width=4, shadow_dx=2, draw_x=safe_x,
                )
                draw.text((safe_x + 2, 266 + 3), fit_sub, fill=(0, 0, 0, 220), font=f_sub_s, stroke_width=4, stroke_fill=(0, 0, 0, 220))
                draw.text((safe_x, 266), fit_sub, fill=(255, 225, 53, 255), font=f_sub_s, stroke_width=4, stroke_fill=(0, 0, 0, 255))

            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 92, top_safe_w, min_size=48,
                stroke_width=6, shadow_dx=4, draw_x=safe_x,
            )
            l1_y = 318
            draw.text((safe_x + 4, l1_y + 5), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 235))
            draw.text((safe_x, l1_y), fit_l1, fill=(255, 255, 255, 255), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 255))
            l1_bb = draw.textbbox((safe_x, l1_y), fit_l1, font=f_l1, stroke_width=6)

            # 左下区严格限定在 [76, 508] 内，绝不触碰右侧 536px 主角像框
            left_col_w = 432
            if len(re.sub(r"\s+", "", cover_main_l2)) >= 6:
                split_lines = _split_balanced_hero_lines(cover_main_l2, max_chars=5)
                l2_lines = [ln for ln in split_lines if ln][:2] or [cover_main_l2]
            else:
                l2_lines = [cover_main_l2]

            fitted_lines: List[Tuple[Any, str, Tuple[int, int, int, int]]] = []
            max_line_w = 0
            tot_line_h = 0
            for ln_txt in l2_lines:
                f_ln, s_ln = _fit_text(draw, ln_txt, font_path, 72 if len(l2_lines) > 1 else 78, left_col_w - 44, min_size=36)
                bb_ln = draw.textbbox((0, 0), s_ln, font=f_ln)
                lw_i = int(bb_ln[2] - bb_ln[0])
                lh_i = max(52, int(bb_ln[3] - bb_ln[1]))
                fitted_lines.append((f_ln, s_ln, (bb_ln[0], bb_ln[1], lw_i, lh_i)))
                max_line_w = max(max_line_w, lw_i)
                tot_line_h += lh_i

            line_gap = 18 if len(fitted_lines) > 1 else 0
            pill_w = min(left_col_w, max(220, max_line_w + 48))
            pill_h = tot_line_h + line_gap + 44
            pill_x = safe_x
            pill_y = 1130 if len(fitted_lines) > 1 else 1170
            draw.rounded_rectangle([pill_x + 4, pill_y + 6, pill_x + pill_w + 4, pill_y + pill_h + 6], radius=16, fill=(0, 0, 0, 185))
            draw.rounded_rectangle([pill_x, pill_y, pill_x + pill_w, pill_y + pill_h], radius=16, fill=(255, 225, 53, 255))
            cur_y = pill_y + 22
            for f_ln, s_ln, (bx0, by0, lw_i, lh_i) in fitted_lines:
                draw.text(
                    (pill_x + pill_w // 2, cur_y + lh_i // 2 - int(by0 // 3)),
                    s_ln, fill=(14, 14, 18, 255), font=f_ln, anchor="mm",
                )
                cur_y += lh_i + line_gap

            extra_tag = sub_topic or (cover_sub.split("·")[-1].strip() if "·" in cover_sub else "")
            if extra_tag and extra_tag not in cover_main_l2 and extra_tag not in cover_main_l1:
                f_ex, s_ex = _fit_text(draw, f"现场实拍 · {extra_tag}", font_path, 32, left_col_w - 8, min_size=22, stroke_width=4, shadow_dx=2)
                ex_y = pill_y + pill_h + 28
                if ex_y + 44 <= 1560:
                    draw.rounded_rectangle([pill_x, ex_y, pill_x + 72, ex_y + 5], radius=3, fill=(245, 214, 123, 235))
                    draw.text((pill_x + 2, ex_y + 22), s_ex, fill=(0, 0, 0, 220), font=f_ex, stroke_width=4, stroke_fill=(0, 0, 0, 220))
                    draw.text((pill_x, ex_y + 20), s_ex, fill=(245, 245, 248, 255), font=f_ex, stroke_width=4, stroke_fill=(0, 0, 0, 255))

            card_y = l1_y
            thumb_eval_box = (
                safe_x - 8,
                260,
                min(860, max(safe_x + 360, int(l1_bb[2]) + 16)),
                min(448, int(l1_bb[3]) + 12),
            )
        elif use_gbro_poster:
            # gbro-cover-design 统一爆款封面：深色柔焦渐变背景 + 清晰正脸人物立体前置 + 上方超粗白字 + 高饱和亮黄警示色块黑字（10% 四边安全区）
            if person_mask_img is not None:
                # 有人像抠像：轻微压暗背景并柔和边缘，突出前景真人立体质感
                dim_bg = ImageEnhance.Brightness(base_img.convert("RGB")).enhance(0.68)
                dim_bg = dim_bg.filter(ImageFilter.GaussianBlur(radius=2.8))
                base_rgb = dim_bg.convert("RGBA")
                fg_p = base_img.copy()
                fg_p.putalpha(person_mask_img)
                base_img = Image.alpha_composite(base_rgb, fg_p)
                person_cutout_applied = True
            top_band_arr = np.asarray(base_img.convert("RGB").crop((0, 240, CANVAS_WIDTH, 420)), dtype=np.float32)
            top_band_luma = float(np.mean(0.2126 * top_band_arr[:, :, 0] + 0.7152 * top_band_arr[:, :, 1] + 0.0722 * top_band_arr[:, :, 2]))
            top_peak_a = 215 if top_band_luma >= 140.0 else 175
            for gy in range(0, 620, 4):
                if gy <= 300:
                    a = top_peak_a if top_band_luma >= 140.0 else int(top_peak_a * (1.0 - gy / 620.0))
                else:
                    ratio_g = (gy - 300) / 320.0 if top_band_luma >= 140.0 else (gy / 620.0)
                    a = int(top_peak_a * max(0.0, 1.0 - ratio_g))
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 18, a))
            for gy in range(1120, CANVAS_HEIGHT, 4):
                a = int(195 * min(1.0, (gy - 1120) / 480.0))
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 18, a))

            safe_x = 104  # >= 约10% 左安全区，右不超过 SAFE_ZONE["x_max"] (880)
            safe_w = SAFE_ZONE["x_max"] - safe_x - 16
            fb_raw = best_meta.get("face_bbox")
            face_top_px = 9999.0
            face_bot_px = 0.0
            if isinstance(fb_raw, dict):
                rfy = float(fb_raw.get("y", 0.5))
                rfh = float(fb_raw.get("h", 0.18))
                is_norm = max(rfy, rfh, float(fb_raw.get("w", 0.1))) <= 1.05
                face_top_px = rfy * CANVAS_HEIGHT if is_norm else rfy
                face_bot_px = face_top_px + (rfh * CANVAS_HEIGHT if is_norm else rfh)

            # 1) 上半部超粗纯白主标题（紧守 [256, 1680] 3:4 窗且绝不压额头眉眼）
            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 96, safe_w, min_size=50,
                stroke_width=6, shadow_dx=4, draw_x=safe_x,
            )
            l1_bb = draw.textbbox((0, 0), fit_l1, font=f_l1, stroke_width=6)
            l1_h = max(68, int(l1_bb[3] - l1_bb[1]))
            l1_y = 264
            if face_top_px < 460:
                l1_y = max(248, min(286, int(face_top_px) - l1_h - 14))
            draw.text((safe_x + 4, l1_y + 6), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 235))
            draw.text((safe_x, l1_y), fit_l1, fill=(255, 255, 255, 255), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 255))

            # 2) 高饱和亮黄色 #FFE135 警示牌矩形色块 + 超粗纯黑大字（头顶宽裕放标题下方，大头近景落胸前下方绝不遮脸）
            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, 76, safe_w - 48, min_size=40,
                stroke_width=0, shadow_dx=0, draw_x=safe_x,
            )
            l2_bb = draw.textbbox((0, 0), fit_l2, font=f_l2)
            l2_tw = int(l2_bb[2] - l2_bb[0])
            l2_th = max(56, int(l2_bb[3] - l2_bb[1]))
            pill_w = min(safe_w, l2_tw + 52)
            pill_h = l2_th + 30
            head_clear = 92 if has_custom_hero_single else 44
            if face_top_px >= l1_y + l1_h + pill_h + head_clear:
                pill_y = l1_y + l1_h + 24
            else:
                pill_y = max(int(face_bot_px) + (52 if has_custom_hero_single else 34) if face_bot_px > 0 else 1180, 1210)
                pill_y = min(1450 - pill_h, pill_y)
            draw.rounded_rectangle(
                [safe_x + 4, pill_y + 5, safe_x + pill_w + 4, pill_y + pill_h + 5],
                radius=12, fill=(0, 0, 0, 180),
            )
            draw.rounded_rectangle(
                [safe_x, pill_y, safe_x + pill_w, pill_y + pill_h],
                radius=12, fill=(255, 225, 53, 255),
            )
            draw.text(
                (safe_x + pill_w // 2, pill_y + pill_h // 2 - int(l2_bb[1] // 3)),
                fit_l2, fill=(14, 14, 18, 255), font=f_l2, anchor="mm",
            )

            fit_sub = cover_sub
            if cover_sub and (has_custom_hero_single or face_top_px < 560) and pill_y >= 1150:
                f_sub_p, fit_sub = _fit_text(
                    draw, cover_sub, font_path, 38, safe_w, min_size=24,
                    stroke_width=4, shadow_dx=2, draw_x=safe_x,
                )
                sub_y = max(pill_y - 54, int(face_bot_px) + 12) if pill_y - int(face_bot_px) >= 92 else pill_y + pill_h + 18
                if sub_y + 42 <= 1540:
                    draw.text((safe_x + 2, sub_y + 2), fit_sub, fill=(0, 0, 0, 220), font=f_sub_p, stroke_width=4, stroke_fill=(0, 0, 0, 220))
                    draw.text((safe_x, sub_y), fit_sub, fill=(245, 245, 248, 255), font=f_sub_p, stroke_width=4, stroke_fill=(0, 0, 0, 255))

            card_y = l1_y
            eval_bot_y = (
                l1_y + l1_h + 16
                if (pill_y - (l1_y + l1_h)) > 120
                else max(l1_y + l1_h, pill_y + pill_h) + 12
            )
            thumb_eval_box = (
                safe_x - 8,
                l1_y - 8,
                min(860, max(safe_x + 360, safe_x + max(int(l1_bb[2] - l1_bb[0]), pill_w) + 16)),
                eval_bot_y,
            )
        elif use_jianying_poster:
            # 四区高低错落无闷框爆款封面（底图压暗渐变留在主体图层下方，保人物清晰）
            for gy in range(0, 560, 4):
                a = int(125 * (1.0 - gy / 560.0))
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 16, a))
            for gy in range(1060, CANVAS_HEIGHT, 4):
                a = int(145 * min(1.0, (gy - 1060) / 520.0))
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 16, a))

            safe_w = SAFE_ZONE["x_max"] - 80  # 800px，严格在 [80, 880] 内不触碰右侧栏
            # 起始 y=262，严格落在 3:4 主页封面裁切 [240, 1680] 内部，绝不齐头切字！
            lead_small = "门店真实记录" if track == "store" else "实操真相拆解"
            f_lead, fit_lead = _fit_text(
                draw, lead_small, font_path, 46, 420, min_size=28,
                stroke_width=5, shadow_dx=0, draw_x=88,
            )
            draw.text((88, 262), fit_lead, fill=(255, 255, 255, 255), font=f_lead, stroke_width=5, stroke_fill=(0, 0, 0, 255))

            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 106, safe_w - 20, min_size=54,
                stroke_width=7, shadow_dx=4, draw_x=84,
            )
            draw.text((84 + 4, 326 + 6), fit_l1, fill=(0, 0, 0, 220), font=f_l1, stroke_width=7, stroke_fill=(0, 0, 0, 220))
            draw.text((84, 326), fit_l1, fill=(255, 42, 36, 255), font=f_l1, stroke_width=7, stroke_fill=(0, 0, 0, 255))

            # 中左区：微倾斜明黄黑边贴纸字（cover_main_l2），严格转换归一化 face_bbox 到像素坐标并钳制右边界 <= 868
            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, 80, safe_w - 80, min_size=42,
                stroke_width=6, shadow_dx=3, draw_x=84,
            )
            l2_tmp = Image.new("RGBA", (safe_w + 80, 180), (0, 0, 0, 0))
            l2_d = ImageDraw.Draw(l2_tmp)
            l2_d.text((28 + 3, 42 + 4), fit_l2, fill=(0, 0, 0, 220), font=f_l2, stroke_width=6, stroke_fill=(0, 0, 0, 220))
            l2_d.text((28, 42), fit_l2, fill=(255, 226, 52, 255), font=f_l2, stroke_width=6, stroke_fill=(0, 0, 0, 220))
            l2_rot = l2_tmp.rotate(4.5, resample=Image.Resampling.BICUBIC, expand=True)
            l2_bb = l2_rot.getbbox()
            if l2_bb:
                l2_rot = l2_rot.crop(l2_bb)
            max_rot_w = SAFE_ZONE["x_max"] - 84 - 20
            if l2_rot.width > max_rot_w:
                sc_r = max_rot_w / float(l2_rot.width)
                l2_rot = l2_rot.resize((max(1, int(l2_rot.width * sc_r)), max(1, int(l2_rot.height * sc_r))), Image.Resampling.LANCZOS)
            fb_raw = best_meta.get("face_bbox")
            face_y_px = 9999.0
            face_bottom_px = 0.0
            if isinstance(fb_raw, dict):
                raw_fy = float(fb_raw.get("y", 0.5))
                raw_fh = float(fb_raw.get("h", 0.16))
                face_y_px = raw_fy * CANVAS_HEIGHT if max(raw_fy, raw_fh) <= 1.01 else raw_fy
                face_bottom_px = face_y_px + (raw_fh * CANVAS_HEIGHT if max(raw_fy, raw_fh) <= 1.01 else raw_fh)
            l2_y = 1010 if face_y_px < 860.0 else 760
            if face_bottom_px > 0:
                l2_y = max(l2_y, int(face_bottom_px) + 28)
            l2_y = max(500, min(1210 - l2_rot.height, l2_y))

            l2_put_front = False
            if person_mask_img is not None:
                lx1 = max(0, min(CANVAS_WIDTH - 1, 84))
                ly1 = max(0, min(CANVAS_HEIGHT - 1, int(l2_y)))
                lx2 = max(lx1 + 1, min(CANVAS_WIDTH, 84 + l2_rot.width))
                ly2 = max(ly1 + 1, min(CANVAS_HEIGHT, int(l2_y) + l2_rot.height))
                l2_mask_roi = np.asarray(person_mask_img, dtype=np.float32)[ly1:ly2, lx1:lx2]
                if l2_mask_roi.size > 0 and float(np.mean(l2_mask_roi >= 128.0)) > 0.15:
                    l2_put_front = True
            if l2_put_front:
                overlay.alpha_composite(l2_rot, dest=(84, l2_y))
                draw = ImageDraw.Draw(overlay)
            else:
                mid_layer.alpha_composite(l2_rot, dest=(84, l2_y))

            # 下方转化区：白字黑边副标 + 红白双色大字（严格落在 y <= 1460 安全区内）
            f_sub, fit_sub = _fit_text(
                draw, cover_sub, font_path, 44, safe_w - 20, min_size=26,
                stroke_width=4, shadow_dx=2, draw_x=88,
            )
            draw.text((88 + 2, 1228 + 3), fit_sub, fill=(0, 0, 0, 220), font=f_sub, stroke_width=4, stroke_fill=(0, 0, 0, 220))
            draw.text((88, 1228), fit_sub, fill=(255, 255, 255, 255), font=f_sub, stroke_width=4, stroke_fill=(0, 0, 0, 255))

            cta_kw = _semantic_phrase_trim(top_kw, 4)
            cta_punch = (cta_kw + "实测") if len(cta_kw) >= 2 else "一线实拍"
            f_cta, fit_cta = _fit_text(
                draw, cta_punch, font_path, 86, safe_w - 32, min_size=46,
                stroke_width=6, shadow_dx=3, draw_x=86,
            )
            split_at = max(1, len(fit_cta) // 2)
            p_left, p_right = fit_cta[:split_at], fit_cta[split_at:]
            draw.text((86 + 3, 1296 + 5), p_left, fill=(0, 0, 0, 225), font=f_cta, stroke_width=6, stroke_fill=(0, 0, 0, 225))
            draw.text((86, 1296), p_left, fill=(255, 36, 56, 255), font=f_cta, stroke_width=6, stroke_fill=(0, 0, 0, 255))
            lw = int(draw.textlength(p_left, font=f_cta))
            if p_right:
                draw.text((86 + lw + 3, 1296 + 5), p_right, fill=(0, 0, 0, 225), font=f_cta, stroke_width=6, stroke_fill=(0, 0, 0, 225))
                draw.text((86 + lw, 1296), p_right, fill=(255, 255, 255, 255), font=f_cta, stroke_width=6, stroke_fill=(0, 0, 0, 255))

            card_y = 262
            l1_w = int(draw.textbbox((0, 0), fit_l1, font=f_l1, stroke_width=7)[2])
            thumb_eval_box = (80, 256, min(860, max(380, 88 + l1_w + 24)), 460)
        elif cover_layout_id == "top_giant_bottom_sub":
            # 顶部胶囊标签 + 顶部大号主标题 + 底部双行副标构图
            grad = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
            gd = ImageDraw.Draw(grad)
            for gy in range(200, 620, 4):
                a = int(185 * (1.0 - abs(gy - 360) / 260.0))
                gd.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 18, max(0, a)))
            for gy in range(1180, 1520, 4):
                a = int(185 * (1.0 - abs(gy - 1340) / 180.0))
                gd.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 18, max(0, a)))
            overlay = Image.alpha_composite(overlay, grad)
            draw = ImageDraw.Draw(overlay)

            safe_w = SAFE_ZONE["x_max"] - 80
            kw_rgba = hex_to_rgba(kw_hex_style, 255)
            if contrast_ratio(kw_rgba[:3], (10, 12, 18)) < 5.5:
                kw_rgba = (255, 214, 55, 255)
            f_sub, fit_sub = _fit_text(
                draw, cover_sub, font_path, 36, safe_w - 80, min_size=22,
                stroke_width=0, shadow_dx=0, draw_x=84,
            )
            sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub)
            cap_w = min(safe_w, max(240, int(sub_bb[2] - sub_bb[0]) + 56))
            cap_x = 84
            draw.rounded_rectangle([cap_x, 262, cap_x + cap_w, 322], radius=16, fill=(183, 28, 28, 240))
            draw.text((cap_x + cap_w // 2, 292), fit_sub, fill=(255, 255, 255, 255), font=f_sub, anchor="mm")

            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 104, safe_w - 20, min_size=52,
                stroke_width=7, shadow_dx=4, draw_x=84,
            )
            draw.text((84 + 4, 344 + 5), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=7, stroke_fill=(0, 0, 0, 235))
            draw.text((84, 344), fit_l1, fill=kw_rgba, font=f_l1, stroke_width=7, stroke_fill=(0, 0, 0, 255))

            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, 78, safe_w - 20, min_size=42,
                stroke_width=5, shadow_dx=3, draw_x=84,
            )
            draw.text((84 + 3, 1280 + 4), fit_l2, fill=(0, 0, 0, 235), font=f_l2, stroke_width=5, stroke_fill=(0, 0, 0, 235))
            draw.text((84, 1280), fit_l2, fill=(255, 255, 255, 255), font=f_l2, stroke_width=5, stroke_fill=(0, 0, 0, 255))
            card_y = 262
            l1_w = int(draw.textbbox((0, 0), fit_l1, font=f_l1, stroke_width=7)[2])
            thumb_eval_box = (80, 258, min(860, max(380, 88 + max(cap_w, l1_w) + 24)), 475)
        elif cover_layout_id == "four_corner_editorial":
            # 四角留白 / 黑底画框高定构图封面
            grad = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
            gd = ImageDraw.Draw(grad)
            gd.rectangle([0, 0, CANVAS_WIDTH, 475], fill=(8, 10, 14, 215))
            gd.rectangle([0, 1210, CANVAS_WIDTH, CANVAS_HEIGHT], fill=(8, 10, 14, 220))
            editorial_right = SAFE_ZONE["x_max"] - 12  # 868px 内框右线
            gd.rectangle([68, 252, editorial_right, 1456], outline=(255, 245, 137, 200), width=3)
            overlay = Image.alpha_composite(overlay, grad)
            draw = ImageDraw.Draw(overlay)

            safe_w = editorial_right - 96 - 20
            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, 96, safe_w, min_size=48,
                stroke_width=6, shadow_dx=3, draw_x=96, max_right=editorial_right,
            )
            draw.text((96 + 3, 286 + 4), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 235))
            draw.text((96, 286), fit_l1, fill=(255, 245, 137, 255), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 255))
            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, 68, safe_w, min_size=36,
                stroke_width=5, shadow_dx=0, draw_x=96, max_right=editorial_right,
            )
            draw.text((96, 1252), fit_l2, fill=(255, 255, 255, 255), font=f_l2, stroke_width=5, stroke_fill=(0, 0, 0, 245))
            f_sub, fit_sub = _fit_text(
                draw, cover_sub, font_path, 36, safe_w, min_size=22,
                stroke_width=3, shadow_dx=0, draw_x=96, max_right=editorial_right,
            )
            draw.text((96, 1348), fit_sub, fill=(255, 245, 137, 240), font=f_sub, stroke_width=3, stroke_fill=(0, 0, 0, 230))
            card_y = 276
            l1_w = int(draw.textbbox((0, 0), fit_l1, font=f_l1, stroke_width=6)[2])
            thumb_eval_box = (84, 268, min(860, max(380, 96 + l1_w + 28)), 445)
        elif cover_layout_id == "left_right_split":
            lr_zones = (layouts_cfg.get("left_right_split") or {}).get("zones") or {}
            hl_z = lr_zones.get("left_headline_col") or {"x": 80, "y": 330, "max_w": 520, "size": 88, "color": "#FFBF17"}
            aux_z = lr_zones.get("left_aux_points") or {"x": 84, "y": 540, "max_w": 480, "size": 36, "color": "#FFFFFF"}
            ban_z = lr_zones.get("bottom_banner") or {"x": 80, "y": 1270, "max_w": 760, "size": 68, "color": "#FFFFFF"}

            for gx in range(0, 620, 6):
                a = int(190 * (1.0 - gx / 620.0))
                scrim_draw.rectangle([gx, 210, gx + 6, 1140], fill=(10, 12, 18, max(0, a)))
            for gy in range(1140, 1490, 4):
                scrim_draw.rectangle([0, gy, CANVAS_WIDTH, gy + 4], fill=(10, 12, 18, 180))

            # 归一化 face_bbox -> 含额头上方安全余量的像素避让框，防止副标胶囊压中眉眼
            padded_face: Optional[Dict[str, float]] = None
            fb_raw = best_meta.get("face_bbox")
            if isinstance(fb_raw, dict):
                fx = float(fb_raw.get("x", 0.0))
                fy = float(fb_raw.get("y", 0.0))
                fw = float(fb_raw.get("w", 0.0))
                fh = float(fb_raw.get("h", 0.0))
                if max(fx, fy, fw, fh) <= 1.01:
                    fx, fy, fw, fh = fx * CANVAS_WIDTH, fy * CANVAS_HEIGHT, fw * CANVAS_WIDTH, fh * CANVAS_HEIGHT
                if fw > 10 and fh > 10:
                    head_pad_top = max(60.0, fh * 0.36)
                    padded_face = {
                        "x": fx - 24.0,
                        "y": fy - head_pad_top,
                        "w": fw + 48.0,
                        "h": fh + head_pad_top + 24.0,
                    }

            hl_col = hex_to_rgba(str(hl_z.get("color") or kw_hex_style), 255)
            if contrast_ratio(hl_col[:3], (10, 12, 18)) < 5.0:
                hl_col = (255, 214, 55, 255)
            hx = int(hl_z.get("x", 80))
            hy = int(hl_z.get("y", 330))
            hw = min(int(hl_z.get("max_w", 520)), SAFE_ZONE["x_max"] - hx - 20)
            f_l1, fit_l1 = _fit_text(
                draw, cover_main_l1, font_path, int(hl_z.get("size", 88)), hw, min_size=42,
                stroke_width=6, shadow_dx=3, draw_x=hx,
            )
            l1_bb_pre = draw.textbbox((hx, hy), fit_l1, font=f_l1, stroke_width=6)
            l1_h_pre = max(60, int(l1_bb_pre[3] - l1_bb_pre[1]))
            l1_box_pre = {"x": float(hx), "y": float(hy), "w": float(max(120, l1_bb_pre[2] - l1_bb_pre[0])), "h": float(l1_h_pre)}
            if padded_face and bbox_iou(l1_box_pre, padded_face) > 0.0:
                hy = max(258, min(hy, int(padded_face["y"] - l1_h_pre - 12)))
            draw.text((hx + 3, hy + 4), fit_l1, fill=(0, 0, 0, 235), font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 235))
            draw.text((hx, hy), fit_l1, fill=hl_col, font=f_l1, stroke_width=6, stroke_fill=(0, 0, 0, 255))

            bx = int(ban_z.get("x", 80))
            by = int(ban_z.get("y", 1270))
            ax = int(aux_z.get("x", 84))
            ay = int(aux_z.get("y", 540))
            aw = min(int(aux_z.get("max_w", 480)), SAFE_ZONE["x_max"] - ax - 20)
            f_sub, fit_sub = _fit_text(draw, cover_sub, font_path, int(aux_z.get("size", 36)), aw - 32, min_size=22)
            sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub)
            cap_w = min(aw, max(200, int(sub_bb[2] - sub_bb[0]) + 40))
            if padded_face and bbox_iou({"x": float(ax), "y": float(ay), "w": float(cap_w), "h": 58.0}, padded_face) > 0.0:
                left_gap = int(padded_face["x"]) - 12 - ax
                if left_gap >= 280:
                    aw = min(aw, left_gap)
                    f_sub, fit_sub = _fit_text(draw, cover_sub, font_path, int(aux_z.get("size", 36)), aw - 32, min_size=20)
                    sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub)
                    cap_w = min(aw, max(200, int(sub_bb[2] - sub_bb[0]) + 40))
                else:
                    # 居中大头像：自动让位至下方暗角横幅正上方，绝不压脸/眉眼
                    ax = bx
                    ay = max(int(padded_face["y"] + padded_face["h"] + 24), by - 78)
                    aw = min(int(ban_z.get("max_w", 760)), SAFE_ZONE["x_max"] - ax - 20)
                    f_sub, fit_sub = _fit_text(draw, cover_sub, font_path, int(aux_z.get("size", 36)), aw - 32, min_size=22)
                    sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub)
                    cap_w = min(aw, max(200, int(sub_bb[2] - sub_bb[0]) + 40))

            draw.rounded_rectangle([ax, ay, ax + cap_w, ay + 58], radius=12, fill=(22, 26, 36, 230), outline=hl_col, width=2)
            draw.text((ax + cap_w // 2, ay + 29), fit_sub, fill=(255, 255, 255, 255), font=f_sub, anchor="mm")

            bw_max = min(int(ban_z.get("max_w", 760)), SAFE_ZONE["x_max"] - bx - 20)
            f_l2, fit_l2 = _fit_text(
                draw, cover_main_l2, font_path, int(ban_z.get("size", 68)), bw_max, min_size=36,
                stroke_width=5, shadow_dx=3, draw_x=bx,
            )
            draw.text((bx + 3, by + 4), fit_l2, fill=(0, 0, 0, 235), font=f_l2, stroke_width=5, stroke_fill=(0, 0, 0, 235))
            draw.text((bx, by), fit_l2, fill=(255, 255, 255, 255), font=f_l2, stroke_width=5, stroke_fill=(0, 0, 0, 255))
            card_y = hy
            l1_bb = draw.textbbox((hx, hy), fit_l1, font=f_l1, stroke_width=6)
            thumb_eval_box = (
                max(0, min(hx, int(l1_bb[0]))),
                max(0, min(hy, int(l1_bb[1]))),
                min(860, max(380, int(l1_bb[2]) + 24)),
                min(SAFE_ZONE["y_max"], max(hy + 140, int(l1_bb[3]) + 24)),
            )
        else:
            # 通用杂志卡片封套
            card_fill = hex_to_rgba(pal["card_bg_hex"], 224 if pal.get("is_light") else 212)
            border_col = hex_to_rgba(pal["border_hex"], 230)
            accent_col = hex_to_rgba(pal["accent_hex"], 255)
            badge_txt_col = hex_to_rgba(pal["badge_text_hex"], 255)
            main_txt_col = hex_to_rgba(pal["title_hex"], 255)

            if contrast_ratio(main_txt_col[:3], card_fill[:3]) < 4.5:
                main_txt_col = (17, 24, 39, 255) if pal.get("is_light") else (255, 255, 255, 255)
            l2_col = accent_col if contrast_ratio(accent_col[:3], card_fill[:3]) >= 3.2 else main_txt_col

            draw.rounded_rectangle([card_x1, card_y, card_x2, card_y + card_h], radius=22, fill=card_fill, outline=border_col, width=2)
            draw.rounded_rectangle([card_x1, card_y + 24, card_x1 + 8, card_y + card_h - 24], radius=4, fill=accent_col)

            inner_x = card_x1 + 32
            max_inner_w = (card_x2 - 28) - inner_x
            f_sub, fit_sub = _fit_text(draw, cover_sub, font_path, 34, max_inner_w - 44, min_size=22)
            sub_bb = draw.textbbox((0, 0), fit_sub, font=f_sub)
            cap_w = min(max_inner_w, max(220, int(sub_bb[2] - sub_bb[0]) + 44))
            draw.rounded_rectangle([inner_x, card_y + 28, inner_x + cap_w, card_y + 84], radius=12, fill=accent_col)
            draw.text((inner_x + cap_w // 2, card_y + 56), fit_sub, fill=badge_txt_col, font=f_sub, anchor="mm")

            f_l1, fit_l1 = _fit_text(draw, cover_main_l1, font_path, 78, max_inner_w, min_size=40)
            f_l2, fit_l2 = _fit_text(draw, cover_main_l2, font_path, 72, max_inner_w, min_size=36)
            draw.text((inner_x, card_y + 114), fit_l1, fill=main_txt_col, font=f_l1)
            draw.text((inner_x, card_y + 216), fit_l2, fill=l2_col, font=f_l2)
            l1_w = int(draw.textbbox((0, 0), fit_l1, font=f_l1)[2])
            l2_w = int(draw.textbbox((0, 0), fit_l2, font=f_l2)[2])
            thumb_eval_box = (card_x1, card_y, min(card_x2, max(card_x1 + 320, inner_x + max(cap_w, l1_w, l2_w) + 28)), card_y + card_h)

        stage_bg = Image.alpha_composite(base_img, scrim_layer)
        if use_jianying_poster:
            # 纵深合成：压暗底图 -> 中景贴纸字 -> (可选)前景人像边缘主体压字(重叠<=35%) -> 顶/底主标题清晰保底
            stage = Image.alpha_composite(stage_bg, mid_layer)
            if person_mask_img is not None:
                tx1, ty1, tx2, ty2 = (
                    max(0, min(CANVAS_WIDTH - 1, int(thumb_eval_box[0]))),
                    max(0, min(CANVAS_HEIGHT - 1, int(thumb_eval_box[1]))),
                    max(1, min(CANVAS_WIDTH, int(thumb_eval_box[2]))),
                    max(1, min(CANVAS_HEIGHT, int(thumb_eval_box[3]))),
                )
                title_region_mask = np.asarray(person_mask_img, dtype=np.float32)[ty1:ty2, tx1:tx2]
                fg_overlap = float(np.mean(title_region_mask >= 128.0)) if title_region_mask.size > 0 else 0.0
                if fg_overlap <= 0.35:
                    fg_person = base_img.copy()
                    fg_person.putalpha(person_mask_img)
                    stage = Image.alpha_composite(stage, fg_person)
                    person_cutout_applied = True
            composed = Image.alpha_composite(stage, overlay).convert("RGB")
        else:
            composed = Image.alpha_composite(stage_bg, overlay).convert("RGB")
        composed.save(cover_path, quality=92)

        crop_3x4 = composed.crop((0, 240, CANVAS_WIDTH, 1680))
        crop_3x4.save(cover_3x4_path, quality=92)

    _render_ui_safe_preview(composed, ui_preview_path)

    # 360px 手机信息流真实缩略对照图（左侧单列流 360px 首帧 + 右侧双列瀑布流 176px 主页封面，一眼看清手机上字清不清）
    feed_preview_path = pipeline_dir / "09_cover_360px_feed.jpg"
    try:
        feed_canvas = Image.new("RGB", (600, 720), (18, 20, 26))
        fd = ImageDraw.Draw(feed_canvas)
        f_lbl = get_cached_font(font_path, 20)
        card_916 = composed.resize((320, 568), Image.Resampling.LANCZOS)
        card_34 = composed.crop((0, 240, CANVAS_WIDTH, 1680)).resize((180, 240), Image.Resampling.LANCZOS)
        feed_canvas.paste(card_916, (24, 56))
        feed_canvas.paste(card_34, (382, 56))
        fd.text((24, 22), "手机单列全屏预览 (320px)", fill=(226, 232, 240), font=f_lbl)
        fd.text((382, 22), "双列瀑布流预览 (180px)", fill=(250, 204, 21), font=f_lbl)
        fd.text((382, 316), "一眼辨字检查：", fill=(226, 232, 240), font=f_lbl)
        fd.text((382, 348), "不放大能看清大字吗？", fill=(148, 163, 184), font=f_lbl)
        fd.text((382, 380), "主体有没有被切掉？", fill=(148, 163, 184), font=f_lbl)
        feed_canvas.save(feed_preview_path, quality=92)
    except Exception:
        pass

    # 180px 缩略图真实像素对比度与清晰度验收（直接从最终合成像素采样，消灭硬编码黑白 21:1 假检）
    thumb_180 = composed.resize((180, 320))
    tx0 = max(0, min(176, int(thumb_eval_box[0] * 180 / CANVAS_WIDTH)))
    ty0 = max(0, min(316, int(thumb_eval_box[1] * 320 / CANVAS_HEIGHT)))
    tx1_t = max(tx0 + 4, min(180, int(thumb_eval_box[2] * 180 / CANVAS_WIDTH)))
    ty1_t = max(ty0 + 4, min(320, int(thumb_eval_box[3] * 320 / CANVAS_HEIGHT)))
    thumb_box = (tx0, ty0, tx1_t, ty1_t)
    thumb_patch = np.asarray(thumb_180.crop(thumb_box), dtype=np.float32)
    thumb_luma = 0.2126 * thumb_patch[:, :, 0] + 0.7152 * thumb_patch[:, :, 1] + 0.0722 * thumb_patch[:, :, 2]
    thumb_luma_std = float(np.std(thumb_luma))
    # 实测文字墨迹区域前后景相对亮度极端对比 (p96 vs p08)
    lin_l = np.clip(thumb_luma / 255.0, 0.0, 1.0)
    lin_l = np.where(lin_l <= 0.03928, lin_l / 12.92, ((lin_l + 0.055) / 1.055) ** 2.4)
    measured_cover_wcag = round(float((np.percentile(lin_l, 96) + 0.05) / (np.percentile(lin_l, 8) + 0.05)), 2)
    thumb_180_legible_ok = bool(measured_cover_wcag >= 3.8 and thumb_luma_std >= 18.0)
    thumb_360px_metrics = measure_360px_thumb_contrast(composed, eval_box=thumb_eval_box)

    md_content = "\n".join([
        "# 标题与黄金封面交付方案",
        "",
        f"- **轨道策略**：{'门店轨（强信任与评论咨询转化）' if track=='store' else '博主轨（强好奇与完播留存）'}",
        f"- **黄金封面选帧**：{best_meta.get('detail', '首帧回退')} (综合分 `{best_meta.get('score', 0)}` | 卡片Y={card_y} | 调色同步={'是' if best_meta.get('graded_matched') else '否'} | 180px缩略图={'通过' if thumb_180_legible_ok else '偏低'})",
        f"- **封面主大字**：`{cover_main.replace(chr(10), ' / ')}`",
        f"- **封面副标签**：`{fit_sub}`",
        f"- **首帧大字与口播配合**：{'已错位互补（不复读首句）' if three_track_audit.get('passed') else '建议微调大字避免与第一句口播重复'}",
        f"- **双构图封面**：`{cover_path.name}` (9:16 首帧) & `{cover_3x4_path.name}` (3:4 主页网格) & `{ui_preview_path.name}` (平台UI遮罩预览)",
        "",
        "## 备选发布标题（3 选 1，已去 AI 套话）",
        *[f"{i}. {t}" for i, t in enumerate(titles, start=1)],
        "",
        "## 推荐话题标签",
        hashtags,
        "",
    ])
    (pipeline_dir / "09_title_cover.md").write_text(md_content, encoding="utf-8")
    dual_4k_res: Optional[Dict[str, Any]] = None
    if code_cover_4k:
        dual_title_cand = next(
            (
                t for t in titles
                if t and _semantic_phrase_trim(t, 16) not in (cover_main_l1, cover_main_l2, f"{cover_main_l1}{cover_main_l2}")
            ),
            titles[0] if titles else cover_main_l1,
        )
        dual_4k_res = render_dual_4k_code_covers(
            pipeline_dir,
            kicker=fit_sub,
            hero_lines=[cover_main_l1, cover_main_l2],
            title=_semantic_phrase_trim(dual_title_cand, 16),
            palette={
                "bg": "#05070d",
                "ink": "#f1f5f9",
                "sub": "#94a3b8",
                "accent": pal.get("accent_hex", "#5ce1e6"),
                "accent2": "#f59e0b",
                "alert": "#ff6b57",
            },
        )
    has_4k = bool(dual_4k_res and dual_4k_res.get("ok"))
    attr_code = _make_attribution_code(pipeline_dir, titles[0] if titles else hook_for_copy, eff_style)
    copy_pack = build_publish_copy_pack(
        pipeline_dir,
        title_seed=titles[0] if titles else hook_for_copy,
        hook_text=hook_for_copy,
        sentences=sentences,
        keywords=keywords,
        track=track,
        cover_main=cover_main,
        cover_sub=fit_sub,
        has_4k_covers=has_4k,
        attribution_code=attr_code,
        raw_intel=raw_intel,
    )
    ops_path = write_publish_ops_doc(
        pipeline_dir,
        attribution_code=attr_code,
        preferred_title=copy_pack["preferred_title"],
        style_id=eff_style,
        track=track,
    )

    # 全环境与全部 24 套风格默认产出 gbro-cover-design 交接资产（09_host_face_ref.png + 09_content_ref_*.png + 09_gbro_cover_prompt.md）
    agent_info = detect_active_agent(agent)
    _dp_gbro = dir_plan.get("gbro_cover_spec") if isinstance(dir_plan.get("gbro_cover_spec"), dict) else {}
    _dp_cov = dir_plan.get("cover_copy") if isinstance(dir_plan.get("cover_copy"), dict) else {}
    gbro_handoff: Optional[Dict[str, Any]] = build_gbro_cover_handoff(
        pipeline_dir,
        title_main=cover_main_l1,
        title_sub=cover_main_l2,
        hook_text=hook_clean,
        track=track,
        agent_info=agent_info,
        style_id=eff_style,
        gbro_style=str(_dp_gbro.get("gbro_style") or _dp_cov.get("gbro_style") or "").strip() or None,
        dish_or_subject=str(_dp_gbro.get("dish_or_subject") or _dp_cov.get("dish_or_subject") or "").strip(),
        dir_plan=dir_plan,
        hero_photo=cover_photo or hero_photo,
        group_photo=cover_group_photo,
    )

    out = {
        "step": "09_title_cover",
        "attribution_code": attr_code,
        "titles": titles,
        "cover_main": cover_main,
        "cover_sub": fit_sub,
        "three_track_audit": three_track_audit,
        "hashtags": hashtags,
        "best_frame_meta": best_meta,
        "card_y": card_y,
        "thumb_180_legible_ok": thumb_180_legible_ok,
        "measured_cover_wcag": measured_cover_wcag,
        "thumb_180_contrast_ratio": measured_cover_wcag,
        "thumb_360px_contrast": thumb_360px_metrics,
        "person_cutout_applied": person_cutout_applied,
        "cover_mode": cover_mode,
        "cover_aspect": cover_aspect,
        "first_frame_cover_enabled": first_frame_cover_enabled,
        "gbro_cover_source": str(gbro_i2i_p.resolve()) if gbro_i2i_p is not None else None,
        "cover_jpg": str(cover_path.resolve()),
        "cover_3x4_jpg": str(cover_3x4_path.resolve()),
        "ui_safe_preview_jpg": str(ui_preview_path.resolve()),
        "feed_360px_preview_jpg": str(feed_preview_path.resolve()) if feed_preview_path.is_file() else None,
        "publish_copy_pack_md": str((pipeline_dir / "09_publish_copy_pack.md").resolve()),
        "publish_copy_pack_json": str((pipeline_dir / "09_publish_copy_pack.json").resolve()),
        "publish_ops_md": str(ops_path.resolve()),
        "dual_4k_covers": dual_4k_res,
        "preferred_title": copy_pack["preferred_title"],
        "gbro_cover_handoff": gbro_handoff,
    }
    write_json(pipeline_dir / "09_title_cover.json", out)
    print(f"[step9] 黄金封面(9:16+3:4)与分平台文案包已生成 (选帧分 {best_meta.get('score', 0)}) -> 09_cover.jpg")
    return out


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 9: 黄金封面帧优选与去套话标题")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--style-id", help="绑定视觉模板 ID")
    parser.add_argument("--code-cover-4k", action="store_true", help="同时用代码绘制横版 16:9 + 竖版 3:4 双比例 4K 封面")
    parser.add_argument("--agent", default=None, help="可选：显式指定运行智能体（如 cola 自动调用内置 gbro-cover-design）")
    args = parser.parse_args()
    run_step9(Path(args.pipeline_dir), track=args.track, style_id=args.style_id, code_cover_4k=args.code_cover_4k, agent=args.agent)


if __name__ == "__main__":
    main()
