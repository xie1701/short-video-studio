#!/usr/bin/env python3
"""
short-video-studio 专业制片流水线编排器
支持以下核心工作模式：
1. full                : 跑通 Step 1 -> Step 9 -> 渲染成片 -> 导出剪映/HyperFrames -> 22+项白盒+黑盒质检 -> 完工清理
2. plan-only           : 产出开剪前文案确认单（或入口 1 策划/单集三选一选题卡）+ 2×2 看图选风格对比卡
3. storyboard          : 跑通至 04_edl.json 后生成 6~9 格图文分镜故事板 (04_storyboard_sheet.jpg / 04_storyboard.md)，不跑全片渲染
4. hook-sample         : 就绪 Step 4-8 后生成开头 6 秒 100% 真效果微试样 (09_hook_sample.mp4 / 09_hook_sample.json)
5. lock-preview        : 停在声音节奏试听点，输出锁定音轨与低清粗剪预览 (output_preview.mp4)
6. reedit-visuals      : 严格保持 Step 3 锁定音轨不变（如 01_normalized 已被 tidy 自动按需重建），重排 Step 4-9 + 出片 + 质检
7. relock-voice        : 回到 Step 2/3 重新锁定音轨，再重排 Step 4-9 + 出片 + 质检
8. patch-lines         : 仅增量替换指定句子的配音/文案，保持其余原声不动
9. render-locked       : 校验 approval_lock 指纹锁后直接按锁定方案终稿渲染、导出与质检
10. code-video         : [入口 3 纯代码制片] 00_code_spec 规约 -> Step 2/3 音轨先锁 -> Chrome HTML/Pillow 渲染分幕 -> Step 1/4-9 -> VERIFY.md
11. knowledge-animation: [入口 3 零实拍知识讲解动画] 单源时间轴 -> 商业字体注入 -> 无头逐帧渲染 -> BGM+拟音/配音混音封装 -> 4K 双比例封面与多平台文案包 -> 归档
"""

from __future__ import annotations

import argparse
import inspect
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
SCRIPTS_DIR = Path(__file__).resolve().parent
from common import (
    AUDIO_EXTS,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    DELIVERABLE_META_RE,
    EDIT_PROFILES,
    TP_MAX_DBTP,
    sha256_file,
    EXPORT_CHOICES,
    export_selection,
    SAFE_ZONE,
    SUBTITLE_CENTER_X,
    apply_polite_process_priority,
    detect_browser_renderer,
    estimate_task_eta,
    ffprobe_media,
    find_bin,
    fit_text_line,
    default_style_id,
    load_style_applied,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    media_duration_sec,
    parse_fps,
    pick_preferred_audio_stream,
    read_json,
    resolve_workspace_paths,
    run_cmd,
    sync_deliverable_or_tree_file,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

from PIL import Image, ImageDraw
from apply_style_spectrum import (
    apply_to_pipeline,
    load_library,
    render_style_menu_card,
    resolve_style_runtime_config,
)
from code_video_spec import (
    build_clean_exact_copy,
    build_code_video_spec,
    extract_scene_clause,
    generate_verify_template,
    init_code_spec,
    validate_code_spec,
    verify_code_video_evidence,
)
from compliance_guard import audit_script_compliance, build_asset_license_manifest
from creative_brief import (
    DURATION_BAND_LABELS_CN,
    FACE_MODE_LABELS_CN,
    GOAL_LABELS_CN,
    PLATFORM_LABELS_CN,
    TONE_LABELS_CN,
    load_account_prefs,
    load_creative_brief,
    normalize_creative_brief,
    prefill_brief,
    save_creative_brief,
)
from export_hyperframes import export_hyperframes_draft
from export_jianying import export_jianying_draft
from generate_code_broll import (
    OPUS_PRESET_IDS,
    generate_demo_media_pack,
    normalize_opus_style,
    render_spec_scenes_batch,
    resolve_style_palette,
)
from inventory_media import (
    MEDIA_EXTS,
    build_shot_log_dict,
    inventory_directory,
    render_markdown_summary,
)
from knowledge_animator import (
    _semantic_trim as _ka_semantic_trim,
    _split_hero_lines as _ka_split_hero_lines,
    audit_animation_video,
    build_review_pack,
    init_animation_project,
    mix_animation_audio,
)
from independent_verifier import (
    verify_audio_blackbox,
    verify_compliance_and_license_blackbox,
    verify_exports_blackbox,
)
from plan_account_calendar import (
    run_entry_new_planning,
    run_single_episode_planning,
    validate_plain_cn,
)
from qa_inspector import _plain_cn_qa_text, inspect_video, scan_deliverable_leaks
from raw_intel_ingest import lint_script, render_lint_markdown
from render_mp4 import render_hook_sample, render_mp4
from source_review import import_sources, write_source_review
from storyboard_sheet import build_storyboard_sheet
from step1_normalize import run_step1
from step2_transcribe import run_step2
from step3_lock_audio import patch_locked_audio_sentences, run_step3
from step4_build_edl import detect_script_media_gaps, run_step4
from step5_subtitles import run_step5
from step6_packaging import run_step6
from step7_color_grade import run_step7
from step8_mix_audio import run_step8
from step9_title_cover import (
    _extract_fact_signals,
    _make_attribution_code,
    _semantic_phrase_trim,
    audit_three_track_complementarity,
    build_publish_copy_pack,
    measure_360px_thumb_contrast,
    render_dual_4k_code_covers,
    run_step9,
    write_publish_ops_doc,
)
from workflow_guard import (
    DEFAULT_INTERACTION_MODE,
    INTERACTION_MODES,
    LOCK_FILENAME,
    _load_lock_state,
    audit_stops,
    compute_plan_digest,
    confirm_plan,
    exclude_shot_window,
    generate_action_strips,
    generate_multimodal_audit_preview,
    is_plan_confirmed,
    record_milestone,
    record_stop_once,
    render_progress_card,
    set_dialogue_stage,
    set_interaction_mode,
    tidy_workspace,
    verify_lock,
    write_confirm_plan_doc,
    write_multimodal_audit_checklist,
)


def _run_script_prelint(
    script_path: Path,
    pipeline_dir: Path,
    raw_intel: Optional[Dict[str, Any]] = None,
) -> None:
    raw = read_json(script_path)
    items = raw.get("sentences") or raw.get("segments") or [] if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return
    intel = raw_intel or {"utterance_count": 0, "verified_by_real_users": False, "pain_keywords": [], "proof_assets": []}
    lint_res = lint_script(items, raw_intel=intel)
    (pipeline_dir / "00_script_lint.md").write_text(render_lint_markdown(lint_res, intel), encoding="utf-8")
    if lint_res["error_count"] > 0 or lint_res["warn_count"] > 0:
        print(
            f"[pre-lint] 口语脚本体检提示: Error={lint_res['error_count']}, "
            f"Warn={lint_res['warn_count']} -> {pipeline_dir / '00_script_lint.md'}"
        )


def _probe_keyframe_times(video_path: Path) -> List[float]:
    """用 ffprobe 获取视频流关键帧时间戳（秒），供零重渲染中后段切片吸附。"""
    ffprobe = find_bin("ffprobe")
    if not ffprobe or not video_path.is_file():
        return []
    res = run_cmd([
        ffprobe, "-v", "error",
        "-select_streams", "v:0",
        "-skip_frame", "nokey",
        "-show_entries", "frame=pts_time",
        "-of", "csv=p=0",
        str(video_path),
    ], check=False)
    if res.returncode != 0:
        return []
    out: List[float] = []
    for ln in (res.stdout or "").splitlines():
        s = ln.strip().strip(",")
        if not s:
            continue
        try:
            t = float(s)
            if t >= 0.0:
                out.append(t)
        except ValueError:
            continue
    return sorted(set(out))


def _select_hook_cut_sec(
    total_dur: float,
    audio_events: Dict[str, Any],
    edl: Dict[str, Any],
    keyframes: List[float],
) -> Tuple[float, bool]:
    """按句界/镜头界在 3.0–5.0s 选择模块化开篇切点，尽量吸附关键帧以实现零重渲染中后段复用。"""
    if total_dur <= 0.0:
        return 3.5, False
    if total_dur < 5.5:
        cut_short = round(min(max(1.0, total_dur * 0.45), max(0.8, total_dur - 0.8)), 3)
        near_kf = min(keyframes, key=lambda k: abs(k - cut_short)) if keyframes else -1.0
        if near_kf >= 0.8 and near_kf <= total_dur - 0.6 and abs(near_kf - cut_short) <= 0.25:
            return round(near_kf, 4), True
        return cut_short, False

    lo, hi = 3.0, min(5.0, max(3.2, total_dur - 1.2))
    boundary_cands: List[float] = []
    for s in (audio_events.get("sentences") or []):
        try:
            en = float(s.get("end_sec") or 0.0)
            if lo <= en <= hi:
                boundary_cands.append(en)
        except (TypeError, ValueError):
            pass
    for c in (edl.get("clips") or []):
        try:
            tout = float(c.get("timeline_out_sec") or 0.0)
            if lo <= tout <= hi:
                boundary_cands.append(tout)
        except (TypeError, ValueError):
            pass

    target = 3.8
    base_cut = min(boundary_cands, key=lambda t: abs(t - target)) if boundary_cands else 3.5
    kf_in_band = [k for k in keyframes if lo <= k <= hi]
    if kf_in_band:
        best_kf = min(kf_in_band, key=lambda k: abs(k - base_cut))
        if abs(best_kf - base_cut) <= 1.0:
            return round(best_kf, 4), True
    return round(max(lo, min(hi, base_cut)), 4), False


def _render_hook_overlay_png(
    angle: str,
    *,
    width: int,
    height: int,
    headline: str,
    subline: str,
    badge: str,
    big_number: str,
    font_path: Optional[str],
    base_frame: Optional[Image.Image] = None,
) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    """
    用 Pillow 离屏绘制各心理切角专属视觉开篇层（纯 PNG 透明叠层，100% 兼容 FFmpeg 9.0.2），
    按实际视频分辨率等比适配安全区，返回 (图像, 评估文字框 eval_box)。
    """
    sx = width / float(CANVAS_WIDTH)
    sy = height / float(CANVAS_HEIGHT)
    safe_x0 = max(16, int(round(SAFE_ZONE["x_min"] * sx)))
    safe_x1 = min(width - 16, int(round(SAFE_ZONE["x_max"] * sx)))
    safe_y0 = max(20, int(round(SAFE_ZONE["y_min"] * sy)))
    safe_y1 = min(height - 24, int(round(SAFE_ZONE["y_max"] * sy)))
    safe_w = max(120, safe_x1 - safe_x0)

    if angle == "result_reverse":
        if base_frame is not None:
            canvas = base_frame.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
        else:
            canvas = Image.new("RGBA", (width, height), (18, 22, 34, 255))
        scrim = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        sd = ImageDraw.Draw(scrim)
        # 顶部轻暗角 + 中下部高对比结果悬念深墨幕布
        top_band_h = max(48, int(height * 0.22))
        sd.rectangle([(0, 0), (width, top_band_h)], fill=(8, 12, 22, 165))
        card_y0 = max(safe_y0 + int(height * 0.42), int(height * 0.52))
        card_y1 = min(safe_y1 - int(height * 0.04), card_y0 + max(110, int(height * 0.22)))
        card_x0 = max(safe_x0, int(width * 0.06))
        card_x1 = min(safe_x1, int(width * 0.90))
        sd.rounded_rectangle(
            [(card_x0, card_y0), (card_x1, card_y1)],
            radius=max(10, int(22 * sx)),
            fill=(10, 14, 24, 232),
            outline=(245, 158, 11, 240),
            width=max(2, int(4 * sx)),
        )
        canvas = Image.alpha_composite(canvas, scrim)
        draw = ImageDraw.Draw(canvas)
        badge_y0 = safe_y0 + int(12 * sy)
        badge_h = max(28, int(62 * sy))
        f_badge, fit_badge = fit_text_line(
            draw, badge or "先看结果", font_path,
            max_width=max(100, int(safe_w * 0.55)),
            max_size=max(16, int(38 * sx)),
            min_size=12,
        )
        bb_b = draw.textbbox((0, 0), fit_badge, font=f_badge)
        bw = min(safe_w, max(80, int(bb_b[2] - bb_b[0]) + int(44 * sx)))
        bx0 = card_x0
        draw.rounded_rectangle(
            [(bx0, badge_y0), (bx0 + bw, badge_y0 + badge_h)],
            radius=max(6, int(14 * sx)),
            fill=(245, 158, 11, 245),
        )
        draw.text(
            (bx0 + bw // 2, badge_y0 + badge_h // 2),
            fit_badge, font=f_badge, fill=(14, 18, 28, 255), anchor="mm",
        )
        f_hl, fit_hl = fit_text_line(
            draw, headline, font_path,
            max_width=max(100, (card_x1 - card_x0) - int(48 * sx)),
            max_size=max(22, int(74 * sx)),
            min_size=14,
            stroke_width=max(1, int(4 * sx)),
        )
        hl_cy = card_y0 + int((card_y1 - card_y0) * 0.42)
        draw.text(
            ((card_x0 + card_x1) // 2, hl_cy),
            fit_hl, font=f_hl, fill=(255, 245, 214, 255), anchor="mm",
            stroke_width=max(1, int(4 * sx)), stroke_fill=(8, 10, 16, 255),
        )
        if subline:
            f_sub, fit_sub = fit_text_line(
                draw, subline, font_path,
                max_width=max(100, (card_x1 - card_x0) - int(56 * sx)),
                max_size=max(14, int(36 * sx)),
                min_size=12,
            )
            draw.text(
                ((card_x0 + card_x1) // 2, card_y0 + int((card_y1 - card_y0) * 0.78)),
                fit_sub, font=f_sub, fill=(250, 204, 21, 255), anchor="mm",
            )
        return canvas, (card_x0, card_y0, card_x1, card_y1)

    if angle == "contrarian_closeup":
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        # 置于安全区上部避开中段人脸（y 位于 10%..28%）
        box_y0 = safe_y0 + int(10 * sy)
        box_h = max(84, int(220 * sy))
        box_y1 = min(int(height * 0.34), box_y0 + box_h)
        box_x0 = max(safe_x0, int(width * 0.05))
        box_x1 = min(safe_x1, int(width * 0.90))
        draw.rounded_rectangle(
            [(box_x0, box_y0), (box_x1, box_y1)],
            radius=max(10, int(20 * sx)),
            fill=(24, 10, 14, 232),
            outline=(239, 68, 68, 245),
            width=max(2, int(4 * sx)),
        )
        # 左侧红色竖条视觉锚点
        bar_w = max(5, int(14 * sx))
        draw.rounded_rectangle(
            [(box_x0 + int(14 * sx), box_y0 + int(18 * sy)), (box_x0 + int(14 * sx) + bar_w, box_y1 - int(18 * sy))],
            radius=max(2, bar_w // 2),
            fill=(239, 68, 68, 255),
        )
        tx_left = box_x0 + int(42 * sx)
        tx_w = max(90, box_x1 - tx_left - int(24 * sx))
        f_tag, fit_tag = fit_text_line(
            draw, badge or "反常识实测", font_path,
            max_width=tx_w, max_size=max(14, int(34 * sx)), min_size=12,
        )
        draw.text(
            (tx_left, box_y0 + int((box_y1 - box_y0) * 0.24)),
            fit_tag, font=f_tag, fill=(252, 165, 165, 255), anchor="lm",
        )
        f_hl, fit_hl = fit_text_line(
            draw, headline, font_path,
            max_width=tx_w, max_size=max(20, int(68 * sx)), min_size=14,
            stroke_width=max(1, int(4 * sx)),
        )
        draw.text(
            (tx_left, box_y0 + int((box_y1 - box_y0) * 0.64)),
            fit_hl, font=f_hl, fill=(255, 255, 255, 255), anchor="lm",
            stroke_width=max(1, int(4 * sx)), stroke_fill=(12, 8, 10, 255),
        )
        return canvas, (box_x0, box_y0, box_x1, box_y1)

    # angle == "number_proof": 深墨玻璃态高对比数据物证卡
    canvas = Image.new("RGBA", (width, height), (8, 14, 26, 178))
    draw = ImageDraw.Draw(canvas)
    card_x0 = max(safe_x0, int(width * 0.06))
    card_x1 = min(safe_x1, int(width * 0.90))
    card_y0 = max(safe_y0 + int(height * 0.14), int(height * 0.22))
    card_y1 = min(safe_y1 - int(height * 0.18), card_y0 + max(160, int(height * 0.34)))
    draw.rounded_rectangle(
        [(card_x0, card_y0), (card_x1, card_y1)],
        radius=max(12, int(28 * sx)),
        fill=(12, 19, 36, 242),
        outline=(56, 189, 248, 245),
        width=max(2, int(5 * sx)),
    )
    inner_w = max(100, (card_x1 - card_x0) - int(56 * sx))
    card_cx = (card_x0 + card_x1) // 2
    f_b, fit_b = fit_text_line(
        draw, badge or "真实数据核对", font_path,
        max_width=inner_w, max_size=max(14, int(34 * sx)), min_size=12,
    )
    draw.text((card_cx, card_y0 + int((card_y1 - card_y0) * 0.16)), fit_b, font=f_b, fill=(125, 211, 252, 255), anchor="mm")

    num_display = big_number or headline
    sub_display = headline if headline != num_display else (subline or "一线实拍直接核对")
    f_num, fit_num = fit_text_line(
        draw, num_display, font_path,
        max_width=inner_w, max_size=max(32, int(136 * sx)), min_size=18,
        stroke_width=max(2, int(5 * sx)),
    )
    draw.text(
        (card_cx, card_y0 + int((card_y1 - card_y0) * 0.48)),
        fit_num, font=f_num, fill=(250, 204, 21, 255), anchor="mm",
        stroke_width=max(2, int(5 * sx)), stroke_fill=(6, 10, 18, 255),
    )

    f_hl, fit_hl = fit_text_line(
        draw, sub_display, font_path,
        max_width=inner_w, max_size=max(18, int(54 * sx)), min_size=13,
    )
    draw.text(
        (card_cx, card_y0 + int((card_y1 - card_y0) * 0.80)),
        fit_hl, font=f_hl, fill=(248, 250, 252, 255), anchor="mm",
    )
    return canvas, (card_x0, card_y0, card_x1, card_y1)


def _generate_hook_variants(pipeline_dir: Path, count: int) -> Optional[Path]:
    """
    真·模块化 3-Hook 视频赛马生成器（纯 Pillow 透明叠层 + 标准滤镜，严格兼容 FFmpeg 9.0.2）：
    1. 锁定并提取 output_final.mp4 中后段 [hook_cut_sec, end]（3.0–5.0s 句界/镜头界），零重渲染复用中后段；
    2. 按三大心理切角（result_reverse / contrarian_closeup / number_proof）构建 3 段实质不同的开篇画面；
    3. 每个变体均经黄金 3 秒三轨互补审计与 360px 缩略对比度实测，拼接产出 3 条完整可发布 MP4。
    """
    pipeline_dir = Path(pipeline_dir)
    n_var = max(2, min(3, int(count)))
    cov_p = pipeline_dir / "09_title_cover.json"
    final_mp4 = pipeline_dir / "output_final.mp4"
    if not final_mp4.is_file() and not cov_p.is_file():
        return None

    cov = read_json(cov_p) if cov_p.is_file() else {}
    ae = read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").is_file() else {}
    edl = read_json(pipeline_dir / "04_edl.json") if (pipeline_dir / "04_edl.json").is_file() else {}
    raw_intel = read_json(pipeline_dir / "00_raw_intel.json") if (pipeline_dir / "00_raw_intel.json").is_file() else {}
    manifest = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").is_file() else {}
    subs = read_json(pipeline_dir / "05_subtitles.json") if (pipeline_dir / "05_subtitles.json").is_file() else {}
    font_path = subs.get("font_path")
    ffmpeg = find_bin("ffmpeg")

    sentences = list(ae.get("sentences") or [])
    first_spoken = str(sentences[0].get("text") or "").strip() if sentences else ""
    signals = _extract_fact_signals(sentences, raw_intel=raw_intel)
    later_signals = _extract_fact_signals(sentences[1:] if len(sentences) > 1 else [], raw_intel=raw_intel)

    # 准备三大心理切角的初始文案锚点（随后全部走 audit_three_track_complementarity 护栏）
    cov_titles = [str(t).strip() for t in (cov.get("titles") or []) if str(t).strip()]
    top_num_tok = (
        (later_signals["intel_numbers"][0] if later_signals["intel_numbers"] else "")
        or (later_signals["script_numbers"][0][0] if later_signals["script_numbers"] else "")
        or (signals["intel_numbers"][0] if signals["intel_numbers"] else "")
        or (signals["script_numbers"][0][0] if signals["script_numbers"] else "")
    )
    top_num_clause = (
        (later_signals["evidence_items"][0] if later_signals["evidence_items"] else "")
        or (later_signals["script_numbers"][0][1] if later_signals["script_numbers"] else "")
        or (signals["script_numbers"][0][1] if signals["script_numbers"] else "")
    )
    result_seed = (
        (later_signals["evidence_items"][0] if later_signals["evidence_items"] else "")
        or (later_signals["contrast_clauses"][0] if later_signals["contrast_clauses"] else "")
        or (later_signals["event_clauses"][0] if later_signals["event_clauses"] else "")
        or (cov_titles[0] if cov_titles else "实测结果对比")
    )
    contrarian_seed = (
        (later_signals["contrast_clauses"][0] if later_signals["contrast_clauses"] else "")
        or (signals["contrast_clauses"][0] if signals["contrast_clauses"] else "")
        or (signals["customer_quotes"][0] if signals["customer_quotes"] else "")
        or (cov_titles[1] if len(cov_titles) > 1 else "真相和直觉相反")
    )
    number_seed = (
        _semantic_phrase_trim(top_num_clause, 10)
        if top_num_clause
        else (f"{top_num_tok}实测账" if top_num_tok else "现场实拍核对账")
    )

    angle_specs = [
        {
            "angle": "result_reverse",
            "badge": "先看实拍结果",
            "visual_cue": "中后段高光结果物证前置开场",
            "seed_headline": _semantic_phrase_trim(result_seed, 10) or "实测结果先看",
            "subline": _semantic_phrase_trim(top_num_clause or contrarian_seed, 14) or "先看结果再倒推过程",
            "big_number": "",
        },
        {
            "angle": "contrarian_closeup",
            "badge": "近景直说真相",
            "visual_cue": "主讲人1.18倍近景特写镜头",
            "seed_headline": _semantic_phrase_trim(contrarian_seed, 10) or "差价出在这步",
            "subline": "",
            "big_number": "",
        },
        {
            "angle": "number_proof",
            "badge": "一线物证数字卡",
            "visual_cue": "高对比数字物证数据卡舞台",
            "seed_headline": _semantic_phrase_trim(number_seed, 10) or "真实成本数据",
            "subline": _semantic_phrase_trim(signals["evidence_items"][0], 14) if signals["evidence_items"] else "",
            "big_number": top_num_tok or "实测账",
        },
    ][:n_var]

    # 探测主视频参数与切点
    total_dur = 0.0
    vid_w, vid_h = CANVAS_WIDTH, CANVAS_HEIGHT
    fps_int = DEFAULT_FPS
    orig_timescale = 90000
    has_audio = False
    pref_a_map: Optional[str] = "0:a:0"
    a_sr, a_ch = 48000, 2
    keyframes: List[float] = []

    if final_mp4.is_file() and ffmpeg:
        try:
            meta = ffprobe_media(final_mp4)
            total_dur = media_duration_sec(meta)
            v_stream = next((s for s in (meta.get("streams") or []) if s.get("codec_type") == "video"), {})
            a_stream, pref_a_map = pick_preferred_audio_stream(meta)
            vid_w = int(v_stream.get("width") or CANVAS_WIDTH)
            vid_h = int(v_stream.get("height") or CANVAS_HEIGHT)
            fps_f = parse_fps(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1"))
            if fps_f > 0:
                fps_int = max(15, min(60, int(round(fps_f))))
            tb_s = str(v_stream.get("time_base") or "1/90000")
            if "/" in tb_s:
                try:
                    tb_den = int(tb_s.split("/", 1)[1])
                    if tb_den > 0:
                        orig_timescale = tb_den
                except ValueError:
                    orig_timescale = 90000
            if isinstance(a_stream, dict):
                has_audio = True
                a_sr = int(a_stream.get("sample_rate") or 48000)
                a_ch = int(a_stream.get("channels") or 2)
            keyframes = _probe_keyframe_times(final_mp4)
        except Exception:
            total_dur = 0.0

    hook_cut_sec, snapped_kf = _select_hook_cut_sec(total_dur, ae, edl, keyframes)

    # 定位主讲人脸中心（供 contrarian_closeup 1.18x 推近）
    face_cx, face_cy = 0.5, 0.35
    for it in (manifest.get("items") or []):
        if it.get("role") == "a_roll" and it.get("faces"):
            f0 = it["faces"][0]
            bb0 = f0.get("bbox") if isinstance(f0, dict) and isinstance(f0.get("bbox"), dict) else f0
            if isinstance(bb0, dict):
                fx = float(bb0.get("x", 0.3))
                fy = float(bb0.get("y", 0.15))
                fw = float(bb0.get("w", 0.25))
                fh = float(bb0.get("h", 0.25))
                if max(fx, fy, fw, fh) > 1.5:
                    fx /= float(max(1, CANVAS_WIDTH))
                    fw /= float(max(1, CANVAS_WIDTH))
                    fy /= float(max(1, CANVAS_HEIGHT))
                    fh /= float(max(1, CANVAS_HEIGHT))
                face_cx = max(0.2, min(0.8, fx + fw * 0.5))
                face_cy = max(0.18, min(0.65, fy + fh * 0.5))
                break

    # 选出结果倒叙的高光/物证帧时间点（严格落在 hook_cut_sec 之后以保证首帧像素迥异）
    reverse_ts = round(
        min(max(hook_cut_sec + 0.5, total_dur * 0.65), max(0.4, total_dur - 0.4)),
        3,
    ) if total_dur > 1.2 else 0.2
    for c in (edl.get("clips") or []):
        if c.get("track_role") == "b_roll":
            tin = float(c.get("timeline_in_sec") or 0.0)
            tout = float(c.get("timeline_out_sec") or 0.0)
            if tin >= hook_cut_sec and tout - tin >= 0.4:
                reverse_ts = round(tin + (tout - tin) * 0.5, 3)
                break

    variants: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="svs_modular_hooks_") as td:
        td_p = Path(td)
        body_mp4 = td_p / "body_reused.mp4"
        body_ready = False
        body_timescale = orig_timescale
        body_expected = max(0.4, total_dur - hook_cut_sec) if total_dur > hook_cut_sec else 0.0

        # 一次性提取共享中后段 [hook_cut_sec, end]：优先零重渲染 -c copy，GOP 过长时单次切片后 3 变体共用 -c copy 拼接
        if ffmpeg and final_mp4.is_file() and body_expected >= 0.4:
            if snapped_kf:
                r_cp = run_cmd([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{hook_cut_sec:.4f}",
                    "-i", str(final_mp4),
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    str(body_mp4),
                ], check=False)
                if r_cp.returncode == 0 and body_mp4.is_file() and body_mp4.stat().st_size > 0:
                    try:
                        bd = media_duration_sec(ffprobe_media(body_mp4))
                        if abs(bd - body_expected) <= 0.45:
                            body_ready = True
                            body_timescale = orig_timescale
                    except Exception:
                        body_ready = False
            if not body_ready:
                body_timescale = 90000
                audio_args = (
                    ["-c:a", "aac", "-ar", str(a_sr), "-ac", str(a_ch), "-b:a", "128k"]
                    if has_audio else ["-an"]
                )
                r_re = run_cmd([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{hook_cut_sec:.4f}",
                    "-i", str(final_mp4),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                    "-pix_fmt", "yuv420p", "-r", str(fps_int),
                    "-video_track_timescale", str(body_timescale),
                    *audio_args,
                    str(body_mp4),
                ], check=False)
                body_ready = r_re.returncode == 0 and body_mp4.is_file() and body_mp4.stat().st_size > 0

        # 抽取结果倒叙高光底帧（来自中后段）
        rev_frame_img: Optional[Image.Image] = None
        if ffmpeg and final_mp4.is_file():
            rev_png = td_p / "rev_source_frame.png"
            r_rf = run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{reverse_ts:.3f}",
                "-i", str(final_mp4),
                "-frames:v", "1",
                str(rev_png),
            ], check=False)
            if r_rf.returncode == 0 and rev_png.is_file():
                with Image.open(rev_png) as rf_im:
                    rev_frame_img = rf_im.convert("RGB")

        enc_audio_args = (
            ["-c:a", "aac", "-ar", str(a_sr), "-ac", str(a_ch), "-b:a", "128k"]
            if has_audio else ["-an"]
        )

        for idx, spec in enumerate(angle_specs):
            angle = spec["angle"]
            audit_res = audit_three_track_complementarity(
                spec["visual_cue"],
                spec["seed_headline"],
                first_spoken,
                sentences=sentences,
                raw_intel=raw_intel,
            )
            final_headline = str(audit_res.get("final_opening_text") or spec["seed_headline"]).strip()
            out_img = pipeline_dir / f"09_cover_v{idx + 1}.jpg"
            out_vid = pipeline_dir / f"09_hook_v{idx + 1}.mp4"

            ov_img, eval_box = _render_hook_overlay_png(
                angle,
                width=vid_w,
                height=vid_h,
                headline=final_headline,
                subline=spec["subline"],
                badge=spec["badge"],
                big_number=spec["big_number"],
                font_path=font_path,
                base_frame=rev_frame_img if angle == "result_reverse" else None,
            )
            ov_png = td_p / f"ov_v{idx + 1}.png"
            (ov_img.convert("RGB") if angle == "result_reverse" else ov_img).save(ov_png)

            intro_mp4 = td_p / f"intro_v{idx + 1}.mp4"
            intro_ok = False
            vid_ok = False
            body_reused_flag = False
            full_dur = 0.0

            if ffmpeg and final_mp4.is_file() and total_dur > 0.5:
                if angle == "result_reverse":
                    cmd_intro = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-loop", "1", "-t", f"{hook_cut_sec:.4f}", "-i", str(ov_png),
                        "-t", f"{hook_cut_sec:.4f}", "-i", str(final_mp4),
                        "-filter_complex", f"[0:v]fps={fps_int},scale={vid_w}:{vid_h},format=yuv420p[v]",
                        "-map", "[v]",
                        *(["-map", "1:a:0"] if has_audio else []),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                        "-pix_fmt", "yuv420p", "-r", str(fps_int),
                        "-video_track_timescale", str(body_timescale),
                        *enc_audio_args,
                        "-t", f"{hook_cut_sec:.4f}",
                        str(intro_mp4),
                    ]
                elif angle == "contrarian_closeup":
                    zw = int(round(vid_w * 1.18))
                    zh = int(round(vid_h * 1.18))
                    zw += zw % 2
                    zh += zh % 2
                    cx_px = max(0, min(zw - vid_w, int(round(face_cx * zw - vid_w * 0.5))))
                    cy_px = max(0, min(zh - vid_h, int(round(face_cy * zh - vid_h * 0.38))))
                    cmd_intro = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-t", f"{hook_cut_sec:.4f}", "-i", str(final_mp4),
                        "-i", str(ov_png),
                        "-filter_complex",
                        f"[0:v]scale={zw}:{zh},crop={vid_w}:{vid_h}:{cx_px}:{cy_px},fps={fps_int},format=rgba[bg];"
                        f"[bg][1:v]overlay=0:0,format=yuv420p[v]",
                        "-map", "[v]",
                        *(["-map", pref_a_map or "0:a:0"] if has_audio else []),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                        "-pix_fmt", "yuv420p", "-r", str(fps_int),
                        "-video_track_timescale", str(body_timescale),
                        *enc_audio_args,
                        "-t", f"{hook_cut_sec:.4f}",
                        str(intro_mp4),
                    ]
                else:  # number_proof
                    blur_l = max(2, min(6, min(vid_w, vid_h) // 60))
                    blur_c = max(1, min(3, blur_l // 2))
                    cmd_intro = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-t", f"{hook_cut_sec:.4f}", "-i", str(final_mp4),
                        "-i", str(ov_png),
                        "-filter_complex",
                        f"[0:v]scale={vid_w}:{vid_h},boxblur=luma_radius={blur_l}:chroma_radius={blur_c},fps={fps_int},format=rgba[bg];"
                        f"[bg][1:v]overlay=0:0,format=yuv420p[v]",
                        "-map", "[v]",
                        *(["-map", pref_a_map or "0:a:0"] if has_audio else []),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                        "-pix_fmt", "yuv420p", "-r", str(fps_int),
                        "-video_track_timescale", str(body_timescale),
                        *enc_audio_args,
                        "-t", f"{hook_cut_sec:.4f}",
                        str(intro_mp4),
                    ]
                r_in = run_cmd(cmd_intro, check=False)
                intro_ok = r_in.returncode == 0 and intro_mp4.is_file() and intro_mp4.stat().st_size > 0

                if intro_ok and body_ready:
                    concat_list = td_p / f"concat_v{idx + 1}.txt"
                    def _esc_concat(p: Path) -> str:
                        return str(p.resolve()).replace("'", "'\\''")
                    concat_list.write_text(
                        f"file '{_esc_concat(intro_mp4)}'\nfile '{_esc_concat(body_mp4)}'\n",
                        encoding="utf-8",
                    )
                    r_cat = run_cmd([
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0",
                        "-i", str(concat_list),
                        "-c", "copy",
                        "-movflags", "+faststart",
                        str(out_vid),
                    ], check=False)
                    if r_cat.returncode == 0 and out_vid.is_file() and out_vid.stat().st_size > 0:
                        try:
                            full_dur = media_duration_sec(ffprobe_media(out_vid))
                            if abs(full_dur - total_dur) <= 0.9:
                                vid_ok = True
                                body_reused_flag = True
                        except Exception:
                            vid_ok = False
                    if not vid_ok:
                        # 安全兜底：滤镜拼接共享 body_mp4，保证输出完整可播
                        fc_cat = (
                            "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]"
                            if has_audio else
                            "[0:v][1:v]concat=n=2:v=1:a=0[v]"
                        )
                        r_fb = run_cmd([
                            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(intro_mp4),
                            "-i", str(body_mp4),
                            "-filter_complex", fc_cat,
                            "-map", "[v]",
                            *(["-map", "[a]"] if has_audio else []),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                            "-pix_fmt", "yuv420p", "-r", str(fps_int),
                            *enc_audio_args,
                            "-movflags", "+faststart",
                            str(out_vid),
                        ], check=False)
                        if r_fb.returncode == 0 and out_vid.is_file() and out_vid.stat().st_size > 0:
                            vid_ok = True
                            body_reused_flag = True
                            try:
                                full_dur = media_duration_sec(ffprobe_media(out_vid))
                            except Exception:
                                full_dur = total_dur
                elif intro_ok:
                    shutil.copy2(intro_mp4, out_vid)
                    vid_ok = True
                    full_dur = hook_cut_sec

            # 抽取真实首帧保存为 09_cover_v{i}.jpg，确保与视频首帧像素一致并实测 360px 缩略图对比度
            if vid_ok and ffmpeg:
                r_cov = run_cmd([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", "0.10",
                    "-i", str(out_vid),
                    "-frames:v", "1",
                    "-q:v", "2",
                    str(out_img),
                ], check=False)
                if r_cov.returncode != 0 or not out_img.is_file():
                    ov_img.convert("RGB").save(out_img, quality=92)
            else:
                base_jpg = Path(cov.get("cover_jpg") or (pipeline_dir / "09_cover.jpg"))
                if base_jpg.is_file():
                    with Image.open(base_jpg) as bim:
                        comp_cov = Image.alpha_composite(
                            bim.convert("RGBA").resize((vid_w, vid_h), Image.Resampling.LANCZOS),
                            ov_img,
                        ).convert("RGB")
                        comp_cov.save(out_img, quality=92)
                else:
                    ov_img.convert("RGB").save(out_img, quality=92)

            c360 = measure_360px_thumb_contrast(out_img, eval_box=eval_box) if out_img.is_file() else {
                "width_px": 360, "height_px": 640, "contrast_ratio": 0.0, "luma_std": 0.0, "legible_ok": False,
            }

            variants.append({
                "variant_id": f"hook_v{idx + 1}",
                "angle": angle,
                "changed_variable": f"modular_hook_{angle}",
                "headline": final_headline,
                "visual_cue": spec["visual_cue"],
                "cover_jpg": str(out_img.resolve()) if out_img.is_file() else None,
                "video_mp4": str(out_vid.resolve()) if vid_ok else None,
                "hook_cut_sec": round(hook_cut_sec, 3),
                "duration_sec": round(full_dur, 3) if vid_ok else 0.0,
                "full_duration_sec": round(full_dur, 3) if vid_ok else 0.0,
                "body_reused": body_reused_flag,
                "three_track_passed": bool(audit_res.get("passed")),
                "three_track_audit": audit_res,
                "thumb_360px_contrast": float(c360.get("contrast_ratio", 0.0)),
                "thumb_360px_metrics": c360,
            })

    out_json = pipeline_dir / "09_hook_variants.json"
    src_sha = sha256_file(final_mp4) if final_mp4.is_file() else ""
    write_json(out_json, {
        "kind": "modular_true_hook_variants",
        "source_video_sha256": src_sha,
        "hook_cut_sec": round(hook_cut_sec, 3),
        "source_duration_sec": round(total_dur, 3),
        "count": len(variants),
        "variants": variants,
    })
    return out_json


def write_decisions_made(pipeline_dir: Path, track: str) -> Path:
    """生成《我替你做的决定》（100% 大白话、零专业黑话，方便一句话直接修改；有创作沟通单时逐条对照兑现）。"""
    pipeline_dir = Path(pipeline_dir)
    mf = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").exists() else {}
    ae = read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").exists() else {}
    edl = read_json(pipeline_dir / "04_edl.json") if (pipeline_dir / "04_edl.json").exists() else {}
    sub = read_json(pipeline_dir / "05_subtitles.json") if (pipeline_dir / "05_subtitles.json").exists() else {}
    pkg = read_json(pipeline_dir / "06_packaging.json") if (pipeline_dir / "06_packaging.json").exists() else {}
    col = read_json(pipeline_dir / "07_color_plan.json") if (pipeline_dir / "07_color_plan.json").exists() else {}
    cov = read_json(pipeline_dir / "09_title_cover.json") if (pipeline_dir / "09_title_cover.json").exists() else {}
    qa = read_json(pipeline_dir / "10_qa_report.json") if (pipeline_dir / "10_qa_report.json").exists() else {}
    jy = qa.get("deliverables", {}).get("jianying", {})
    hf = qa.get("deliverables", {}).get("hyperframes", {})

    pkg_budget = pkg.get("budget") if isinstance(pkg.get("budget"), dict) else {}
    used_sfx = int(pkg_budget.get("used_sfx_cues", len(pkg.get("sfx_cues") or [])))
    used_visuals = int(pkg_budget.get("used_visual_elements", len(pkg.get("visual_elements") or [])))

    hdr_cnt = int(mf.get("hdr_tonemapped_count", 0))
    rt_src = "从原片里提取的真实环境底声" if ae.get("room_tone_source") == "extracted_real" else "轻微柔和的环境垫底声"
    p_range = ae.get("pause_range_sec", [ae.get("pause_duration_sec", 0.2), ae.get("pause_duration_sec", 0.2)])
    best_cov = cov.get("best_frame_meta", {})
    bgm_info = ae.get("bgm") or {}
    dual_bgm_used = bool(bgm_info.get("dual_bgm_applied"))
    dual_bgm_note = "（开场 4 秒用一段情绪铺垫，正文自动丝滑切入主旋律）" if dual_bgm_used else ""
    bgm_fname = Path(str(bgm_info.get("file") or "")).name if bgm_info.get("file") else ""
    if not bgm_fname or bgm_fname.startswith("_no_bgm"):
        bgm_desc = "本片保留纯人声与自然环境声，未铺额外背景音乐"
    else:
        bgm_desc = f"已配好与全片节奏相符的免费可商用背景音乐{dual_bgm_note}，开头第一句话正好落在重拍上"

    def _status_zh(st: str) -> str:
        mp = {
            "PASS": "已生成且检查通过",
            "APPROVED": "已通过全部检查并人工确认",
            "MACHINE_PASS_PENDING_HUMAN": "自动检查全过，等你确认一眼",
            "REVIEW_REQUIRED": "自动检查全过，等你核对人工项",
            "NOT_REQUESTED": "本次未要求导出",
            "SKIPPED_UNAVAILABLE": "环境缺依赖已跳过",
            "FAIL": "检查未通过（详见体检表）",
            "REJECTED": "有项未通过，建议改完再发",
        }
        return mp.get(str(st or ""), "待核对")

    sub_tpl_raw = str(sub.get("template_name") or "").strip()
    sub_tpl_clean = _sanitize_plain_cn_for_decisions(
        re.sub(r"(?:STYLE|style)[_-]?\d+\s*[·\-:：]?\s*", "", sub_tpl_raw).strip()
    ) or "精选居中字幕样式"

    lines = [
        "# 我替你做的决定（全程大白话说明 + 一句话修改指南）",
        "",
        "为了少打扰你，除了开头定选题、选素材和听一遍声音节奏外，剩下的画面、字幕、配乐、调色细节都已按成熟门店/账号成片标准帮你配齐：",
        "",
        "| 环节 | 我替你做的安排 | 想改的话直接对我说 |",
        "| :--- | :--- | :--- |",
        f"| **视频定位** | {'帮实体店拉本地客人（同城获客）' if track == 'store' else '帮个人账号涨粉引流'} | “改按同城门店风格 / 个人博主风格重出” |",
        f"| **手机高动态色彩还原** | 自动把 `{hdr_cnt}` 条偏灰或过亮的手机素材调回自然耐看的颜色 | “画面再通透一点 / 柔和一点” |",
        f"| **背景音乐与踩点** | {bgm_desc} | “换一首更轻快 / 更舒缓的背景音乐” |",
        f"| **气口停顿与不生硬衔接** | 句子之间留出 `{p_range[0]}秒–{p_range[1]}秒` 自然呼吸停顿，垫入{rt_src}，听不出硬剪痕迹 | “说话节奏再紧凑一点 / 慢一点” |",
        f"| **声画顺滑切换与景别变化** | 做了 `{edl.get('j_cut_applied_count', 0)}` 处“先听到声音再切画面”的顺滑转场，并在 `{edl.get('punch_in_count', 0)}` 处重点话时轻轻推近镜头 | “切镜头再干脆一点”或“关闭镜头轻轻推近” |",
        f"| **居中字幕与避让脸部** | 用了 `{sub_tpl_clean}` 样式，免费商用字体 `{Path(sub['font_path']).name if sub.get('font_path') else '默认字体'}`，所有字幕正中对齐、自动躲开人脸和点赞按钮 | “换一种字幕颜色 / 大小” |",
        f"| **花字提示与音效节奏** | 加了 {used_sfx} 处点睛小音效、{used_visuals} 处重点花字提醒（克制不吵眼） | “花字再少一点 / 再活泼一点” |",
        f"| **人物肤色保护调色** | 统一了不同镜头的亮度颜色，并护住人物自然气色（调色浓度 `{int(round(col.get('lut_strength', 0.62)*100))}%`） | “颜色再鲜亮一点 / 清淡一点” |",
        f"| **人声清晰与自动压低音乐** | 人声响度已调到平台最舒服的标准，说话时背景音乐自动变小让位，人声清晰不费耳 | “背景音乐再小声一点 / 大声一点” |",
        f"| **封面挑帧与主页适配** | 自动挑了最清晰、表情自然的一帧做封面（综合分 `{best_cov.get('score', 0)}`），同时配好竖版首帧和 3:4 主页小图 | “换一个画面做封面 / 改封面大字” |",
        f"| **出厂全套自动检查** | 通过 `{qa.get('pass_count', 0)}/{qa.get('total_checks', 0)}` 项（当前状态：{_status_zh(qa.get('approval_status', ''))}） | 打开 `10_qa_report.md` 或 `10_blind_review_pack.md` 查看 |",
        f"| **可二次编辑工程** | 高清成片 `output_final.mp4` + 剪映工程（{_status_zh(jy.get('status', ''))}） + 网页时间线工程（{_status_zh(hf.get('status', ''))}） | “帮我导出剪映工程 / 调整某一段” |",
        "",
    ]

    brief = load_creative_brief(pipeline_dir)
    if brief is not None:
        lines.extend(_build_brief_fulfillment_lines(brief, ae=ae, edl=edl, pkg=pkg))

    final_md = "\n".join(lines)
    validate_plain_cn(final_md, context="decisions_made.md")
    out_md = pipeline_dir / "decisions_made.md"
    out_md.write_text(final_md, encoding="utf-8")
    return out_md


_DECISIONS_PLAIN_REPLACEMENTS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])style[_-]?\d+(?![A-Za-z0-9_])", re.IGNORECASE), "所选样式"),
    (re.compile(r"(?<![A-Za-z0-9_])a-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "真人出镜"),
    (re.compile(r"(?<![A-Za-z0-9_])b-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "实拍特写"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:J-cut|L-cut)(?![A-Za-z0-9_])", re.IGNORECASE), "声画衔接"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:LUFS|LUT|OCR|Room\s*Tone|Micro-Hook|WCAG|IoU|dBTP)(?![A-Za-z0-9_])", re.IGNORECASE), "音画处理"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:5A|A[1-5])(?![A-Za-z0-9_])", re.IGNORECASE), "阶段"),
    (re.compile(r"(?<![A-Za-z0-9_])none(?![A-Za-z0-9_])", re.IGNORECASE), "无"),
    (re.compile(r"水桶流|漏斗流"), "推流方式"),
    (re.compile(r"爆点前置"), "开头抓重点"),
    (re.compile(r"完播率"), "看完的人数"),
    (re.compile(r"人设"), "个人形象"),
    (re.compile(r"钩子"), "开场看点"),
    (re.compile(r"风格谱|流派模板"), "画面样式"),
)

_DECISIONS_NO_FLOWER_KWS = (
    "不要花字", "别加花字", "不加花字", "别用花字", "禁用花字", "禁花字",
    "无花字", "去掉花字", "别放花字", "不要弹花字", "不要大字", "别加醒目大字", "不要贴纸",
)
_DECISIONS_CALM_KWS = (
    "别快切", "不要快切", "不快切", "禁止快切", "不要乱切", "别乱切",
    "别闪来闪去", "不要乱闪", "慢一点", "稳一点", "舒缓一点", "别太快", "节奏放慢", "不要太急",
)
_DECISIONS_BROLL_KWS = (
    "不露脸", "不想露脸", "少露脸", "别总拍脸", "少拍脸",
    "多拍实物", "多给特写", "多放特写", "多切空镜", "多看细节", "以实物为主", "多展示产品",
)
_DECISIONS_DURATION_CAP_RE = re.compile(
    r"(?:不超过|别超过|别超|不要超过|最多|控制在|限制在|以内不超|小于|短于)\s*(\d{1,3})\s*(?:秒|s|S)"
    r"|(\d{1,3})\s*(?:秒|s|S)\s*(?:以内|之内|以下|封顶)"
)


def _sanitize_plain_cn_for_decisions(text: Any) -> str:
    """将用户自定义输入中的潜在内部黑话或表格分隔符清洗为大白话，确保 decisions_made.md 100% 过检。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip().replace("|", "｜")
    if not s:
        return ""
    for pat, repl in _DECISIONS_PLAIN_REPLACEMENTS:
        s = pat.sub(repl, s)
    return s.strip()


def _build_brief_fulfillment_lines(
    brief: Dict[str, Any],
    *,
    ae: Dict[str, Any],
    edl: Dict[str, Any],
    pkg: Dict[str, Any],
) -> List[str]:
    """对照 00_creative_brief.json 生成《你提的要求 → 本次怎么兑现的》大白话逐条核对小节。"""
    norm = normalize_creative_brief(brief, strict=False)
    df = norm["duration_and_face"]
    pr = norm["platform_and_ref"]
    dc = norm["derived_constraints"]

    clips = [c for c in (edl.get("clips") or []) if isinstance(c, dict)]
    clip_durs: List[float] = []
    aroll_sec = 0.0
    broll_sec = 0.0
    for c in clips:
        d = float(c.get("duration_sec") or 0.0)
        if d <= 0.0:
            d = max(0.0, float(c.get("timeline_out_sec") or 0.0) - float(c.get("timeline_in_sec") or 0.0))
        if d > 0.0:
            clip_durs.append(d)
            if str(c.get("track_role") or "") == "a_roll":
                aroll_sec += d
            else:
                broll_sec += d

    clip_cnt = len(clip_durs)
    total_clip_dur = sum(clip_durs)
    avg_shot = (total_clip_dur / clip_cnt) if clip_cnt > 0 else 0.0
    min_shot = min(clip_durs) if clip_durs else 0.0
    aroll_pct = int(round(100.0 * aroll_sec / total_clip_dur)) if total_clip_dur > 0 else 0
    broll_pct = max(0, 100 - aroll_pct) if total_clip_dur > 0 else 0

    actual_dur = float(
        edl.get("total_duration_sec")
        or ae.get("locked_duration_sec")
        or ae.get("total_duration_sec")
        or total_clip_dur
        or 0.0
    )

    pkg_budget = pkg.get("budget") if isinstance(pkg.get("budget"), dict) else {}
    used_visuals = int(pkg_budget.get("used_visual_elements", len(pkg.get("visual_elements") or [])))

    goal_key = norm["goal"]
    goal_cn = GOAL_LABELS_CN.get(goal_key, "提升内容效果")
    goal_fulfill_map = {
        "store_leads": "按同城实体店拉客方向编排，开头直奔真实场景与实在信息，重点帮顾客建立到店信任",
        "creator_growth": "按个人账号涨粉与留住观众方向编排，强化开头抓人度、信息密度与口语记忆点",
        "direct_sales": "按促成交带单方向编排，把产品实拍细节与核心卖点放在更靠前、更直观的位置",
        "trust_edu": "按科普干货与建信任方向编排，逻辑清晰、实话实说，避免浮夸推销感",
    }
    goal_fulfill = goal_fulfill_map.get(goal_key, "已围绕你指定的成片目标完成全片编排")

    audience_cn = _sanitize_plain_cn_for_decisions(norm["audience"]) or "目标观众"
    tone_key = norm["tone"]
    tone_cn = TONE_LABELS_CN.get(tone_key, "自然平实")
    plat_cn = PLATFORM_LABELS_CN.get(pr.get("platform", "douyin"), "主流短视频平台")
    ref_vibe = _sanitize_plain_cn_for_decisions(pr.get("reference_vibe"))
    tone_expect = f"{tone_cn}（主发{plat_cn}" + (f"；想要感觉：{ref_vibe}）" if ref_vibe else "）")

    if clip_cnt > 0:
        if tone_key == "warm_story" or dc.get("calm_pacing"):
            tone_fulfill = f"切镜节奏温和舒缓：全片共 {clip_cnt} 个镜头、平均每镜停留约 {avg_shot:.1f} 秒（最短 {min_shot:.1f} 秒），不晃眼不急促"
        elif tone_key == "high_energy":
            tone_fulfill = f"整体节奏明快利落：全片共 {clip_cnt} 个镜头、平均每镜约 {avg_shot:.1f} 秒，搭配紧凑气口与重点高亮"
        elif tone_key == "sharp_insight":
            tone_fulfill = f"表达干练直奔重点：全片共 {clip_cnt} 个镜头、平均每镜约 {avg_shot:.1f} 秒，核心观点居中清晰呈现"
        else:
            tone_fulfill = f"像熟人面对面聊天般自然顺畅：全片共 {clip_cnt} 个镜头、平均每镜约 {avg_shot:.1f} 秒，停顿舒服不生硬"
    else:
        tone_fulfill = "已按你选定的说话语气与画面调性完成声音和字幕编排"

    dur_band = df.get("target_duration_band", "35-60s")
    dur_band_cn = DURATION_BAND_LABELS_CN.get(dur_band, "标准时长")
    max_dur = int(dc.get("max_duration_sec") or 60)
    if actual_dur > 0.0:
        if actual_dur <= max_dur + 0.5:
            dur_fulfill = f"已核对实际成片时长约 {actual_dur:.1f} 秒，稳稳落在 {max_dur} 秒目标范围内"
        else:
            over_s = actual_dur - max_dur
            dur_fulfill = f"已核对实际成片时长约 {actual_dur:.1f} 秒，比 {max_dur} 秒目标略多约 {over_s:.1f} 秒（如需更短可直接让我帮你精简一两句）"
    else:
        dur_fulfill = f"已按不超过 {max_dur} 秒的目标档位完成规划"

    face_mode = df.get("face_mode", "mixed_broll")
    face_mode_cn = FACE_MODE_LABELS_CN.get(face_mode, "真人与特写搭配")
    if total_clip_dur > 0.0:
        if face_mode == "faceless" and aroll_pct == 0:
            face_fulfill = "已核对全程零真人出镜，100% 采用实拍特写与画面展示"
        else:
            face_fulfill = f"已核对画面构成：真人出镜约占 {aroll_pct}%、实拍特写与空镜画面约占 {broll_pct}%"
    else:
        face_fulfill = f"已按「{face_mode_cn}」安排镜头画面比例"

    rows = [
        "",
        "## 你提的要求 → 本次怎么兑现的",
        "",
        "下面按你开剪前留下的创作沟通单，逐条核对本次成片的实际兑现情况：",
        "",
        "| 你提的要求 | 你的原始预期 | 本次怎么兑现的 |",
        "| :--- | :--- | :--- |",
        f"| **核心目的** | {goal_cn} | {goal_fulfill} |",
        f"| **主要拍给谁看** | {audience_cn} | 全片口播、字幕和画面例子均围绕「{audience_cn}」最关心的问题展开，大白话一看就懂 |",
        f"| **语气与画面调性** | {tone_expect} | {tone_fulfill} |",
        f"| **目标时长** | {dur_band_cn}（建议不超过 {max_dur} 秒） | {dur_fulfill} |",
        f"| **出镜方式** | {face_mode_cn} | {face_fulfill} |",
    ]

    taboos = list(norm.get("taboos") or [])
    spoken_joined = " ".join(str(s.get("text") or "") for s in (ae.get("sentences") or []) if isinstance(s, dict))
    if taboos:
        for raw_tb in taboos:
            tb_clean = _sanitize_plain_cn_for_decisions(raw_tb)
            if not tb_clean:
                continue
            cap_m = _DECISIONS_DURATION_CAP_RE.search(str(raw_tb))
            is_no_flower = any(k in str(raw_tb) for k in _DECISIONS_NO_FLOWER_KWS)
            is_calm = any(k in str(raw_tb) for k in _DECISIONS_CALM_KWS)
            is_broll_boost = any(k in str(raw_tb) for k in _DECISIONS_BROLL_KWS)

            if is_no_flower:
                if used_visuals == 0:
                    tb_fulfill = "已核对本次花字与贴纸数量为 0 处，画面干干净净，100% 兑现你的要求"
                else:
                    tb_fulfill = f"当前画面保留了 {used_visuals} 处重点提示字，如需彻底清零请直接回复「去掉全部花字」"
            elif is_calm:
                if clip_cnt > 0:
                    tb_fulfill = f"已核对切镜温和稳定：全片 {clip_cnt} 个镜头，平均每镜停留约 {avg_shot:.1f} 秒（最短 {min_shot:.1f} 秒），不快切不晃眼"
                else:
                    tb_fulfill = "已放缓切镜频率限制，保持画面停留温和稳定"
            elif cap_m is not None:
                cap_sec = int(cap_m.group(1) or cap_m.group(2))
                if actual_dur > 0.0 and actual_dur <= cap_sec + 0.5:
                    tb_fulfill = f"已核对实际成片时长约 {actual_dur:.1f} 秒，稳稳未超 {cap_sec} 秒上限"
                elif actual_dur > cap_sec + 0.5:
                    tb_fulfill = f"已核对实际成片时长约 {actual_dur:.1f} 秒，略超 {cap_sec} 秒上限（可随时让我帮你砍短）"
                else:
                    tb_fulfill = f"已按不超过 {cap_sec} 秒上限规划节奏"
            elif is_broll_boost:
                if total_clip_dur > 0.0:
                    tb_fulfill = f"已核对实拍特写与空镜占比约 {broll_pct}%（真人出镜约 {aroll_pct}%），优先把画面留给实物与细节"
                else:
                    tb_fulfill = "已优先提高实拍特写与实物细节画面占比"
            else:
                avoid_m = re.match(r"^(?:不要提|别提|不提|禁止提|别说|不要说)(.+)$", tb_clean)
                if avoid_m and spoken_joined:
                    kw = avoid_m.group(1).strip()
                    if kw and kw not in spoken_joined:
                        tb_fulfill = f"已核对全片口播字幕未出现「{kw}」，严格守住你的避讳"
                    elif kw:
                        tb_fulfill = f"口播原声里检测到涉及「{kw}」的表述，如需删掉请直接让我帮你改掉对应句子"
                    else:
                        tb_fulfill = f"已同步记入避讳清单并在文案与画面复核中避开「{tb_clean}」"
                else:
                    tb_fulfill = f"已同步记入避讳清单，并在文案、字幕与画面审核中重点避开「{tb_clean}」"

            rows.append(f"| **绝对雷区 · {tb_clean}** | 避免出现「{tb_clean}」 | {tb_fulfill} |")
    else:
        rows.append("| **绝对雷区** | 暂无特别避讳 | 已按自然清爽、克制耐看的成熟标准制作，未叠加多余干扰元素 |")

    rows.append("")
    return rows


def write_review_player_html(pipeline_dir: Path) -> Path:
    """生成纯静态零后端离线时间线打点审片器 review_player.html（M键暂停锁帧、回车提交、导出 annotations.json）。"""
    edl = read_json(pipeline_dir / "04_edl.json") if (pipeline_dir / "04_edl.json").exists() else {}
    fps = int(edl.get("fps") or DEFAULT_FPS)
    html_str = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>离线时间线打点审片器 · short-video-studio</title>
<style>
  body {{ font-family: -apple-system, sans-serif; background: #0b0f17; color: #f8fafc; margin: 20px; display: flex; gap: 24px; flex-wrap: wrap; }}
  video {{ width: 340px; border-radius: 14px; border: 1px solid #334155; background: #000; }}
  .panel {{ flex: 1; min-width: 320px; background: #121926; padding: 18px; border-radius: 14px; border: 1px solid #25344d; }}
  .controls {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
  .badge {{ font-family: ui-monospace, monospace; background: #1e293b; color: #38bdf8; padding: 6px 10px; border-radius: 8px; font-size: 13px; }}
  button {{ background: #facc15; color: #0f172a; border: none; padding: 8px 14px; border-radius: 8px; font-weight: 700; cursor: pointer; }}
  input, select {{ padding: 8px 10px; border-radius: 8px; border: 1px solid #334155; background: #0b0f17; color: #fff; }}
  input#note {{ flex: 1; min-width: 220px; }}
  ul {{ list-style: none; padding: 0; margin-top: 14px; }}
  li {{ padding: 8px 10px; background: #1e293b; border-radius: 8px; margin-bottom: 6px; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }}
</style>
</head>
<body>
  <video id="v" controls playsinline src="output_final.mp4"></video>
  <div class="panel">
    <h3>成片离线时间线批注（按 M 键暂停锁时间 · 回车提交 · {fps}fps）</h3>
    <div class="controls">
      <span id="timeBadge" class="badge">@0.00s</span>
      <select id="action">
        <option value="trim_adjust">局部微调</option>
        <option value="reshoot_window">标废重换/重拍此段</option>
        <option value="subtitle_fix">字幕/花字位置修订</option>
        <option value="keep_note">备注记录</option>
      </select>
      <input id="note" placeholder="输入修改意见，如：第4秒字幕挡脸 / 这一段重换镜头（按回车提交）" />
      <button type="button" onclick="addMark()">+ 在当前帧打点</button>
      <button type="button" onclick="exportJson()" style="background:#38bdf8;">导出 annotations.json</button>
    </div>
    <ul id="list"></ul>
  </div>
<script>
  const FPS = {fps};
  const v = document.getElementById('v');
  const noteEl = document.getElementById('note');
  const actionEl = document.getElementById('action');
  const timeBadge = document.getElementById('timeBadge');
  const marks = [];
  let lockedTime = null;
  function getTargetTime() {{
    const raw = lockedTime !== null ? lockedTime : (v.currentTime || 0);
    return Number(Number(raw).toFixed(2));
  }}
  v.addEventListener('timeupdate', () => {{
    if (lockedTime === null) {{
      timeBadge.textContent = '@' + Number(v.currentTime || 0).toFixed(2) + 's';
    }}
  }});
  function render() {{
    const ul = document.getElementById('list');
    ul.textContent = '';
    marks.forEach((m, idx) => {{
      const li = document.createElement('li');
      li.addEventListener('click', () => {{ v.currentTime = m.time_sec; lockedTime = m.time_sec; timeBadge.textContent = '@' + m.time_sec.toFixed(2) + 's'; }});
      const left = document.createElement('span');
      const b = document.createElement('b');
      b.textContent = '@' + m.time_sec.toFixed(2) + 's (f' + m.frame + ') [' + m.action + ']';
      left.appendChild(b);
      left.appendChild(document.createTextNode(' — ' + m.note));
      const del = document.createElement('button');
      del.type = 'button';
      del.textContent = '删除';
      del.style.background = '#334155';
      del.style.color = '#e2e8f0';
      del.style.padding = '4px 8px';
      del.addEventListener('click', (ev) => {{ ev.stopPropagation(); marks.splice(idx, 1); render(); }});
      li.appendChild(left);
      li.appendChild(del);
      ul.appendChild(li);
    }});
  }}
  function addMark() {{
    const t = getTargetTime();
    const note = noteEl.value.trim() || '此处需要微调';
    const action = actionEl.value || 'trim_adjust';
    marks.push({{ time_sec: t, frame: Math.round(t * FPS), action, note }});
    marks.sort((a, b) => a.time_sec - b.time_sec);
    noteEl.value = '';
    lockedTime = null;
    timeBadge.textContent = '@' + Number(v.currentTime || 0).toFixed(2) + 's';
    render();
  }}
  function exportJson() {{
    const payload = {{ version: 1, fps: FPS, exported_at: new Date().toISOString(), annotations: marks }};
    const blob = new Blob([JSON.stringify(payload, null, 2)], {{ type: 'application/json' }});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'annotations.json';
    a.click();
  }}
  noteEl.addEventListener('keydown', (e) => {{
    if (e.key === 'Enter' && !e.isComposing) {{
      e.preventDefault();
      addMark();
    }}
  }});
  window.addEventListener('keydown', (e) => {{
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if ((e.key === 'm' || e.key === 'M') && tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') {{
      e.preventDefault();
      try {{ v.pause(); }} catch (_) {{}}
      lockedTime = Number((v.currentTime || 0).toFixed(2));
      timeBadge.textContent = '@' + lockedTime.toFixed(2) + 's (已锁定)';
      noteEl.focus();
    }}
  }});
</script>
</body>
</html>
"""
    p = pipeline_dir / "review_player.html"
    p.write_text(html_str, encoding="utf-8")
    return p


def _extract_cov_4k_image_paths(cov_4k: Dict[str, Any], include_guides: bool = False) -> List[Path]:
    """从 render_dual_4k_code_covers 返回的 outputs（可能是 str 或 dict）提取真实图像路径，并默认过滤 is_guide 安全框图。"""
    out_paths: List[Path] = []
    for item in (cov_4k or {}).get("outputs") or []:
        if isinstance(item, dict):
            if not include_guides and item.get("is_guide"):
                continue
            raw_p = item.get("path") or item.get("file") or item.get("output")
        else:
            raw_p = str(item)
            if not include_guides and raw_p and ("_guide" in Path(raw_p).stem or "safe_check" in Path(raw_p).stem):
                continue
        if not raw_p:
            continue
        p_obj = Path(str(raw_p))
        if p_obj.is_file():
            out_paths.append(p_obj)
    return out_paths


def _resolve_annotations_path(
    explicit_path: Optional[str],
    pipeline_dir: Path,
    out_dir: Optional[Path] = None,
) -> Optional[Path]:
    """解析审片批注路径：显式参数 > pipeline/annotations.json > out/annotations.json。"""
    if explicit_path:
        return Path(explicit_path)
    candidates = [pipeline_dir / "annotations.json"]
    if out_dir is not None:
        candidates.append(Path(out_dir) / "annotations.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def load_review_annotations(ann_path: Path) -> List[Dict[str, Any]]:
    """读取审片批注 JSON（兼容根数组 [...] 与 {"annotations": [...]}）。"""
    if not ann_path or not Path(ann_path).is_file():
        return []
    raw = read_json(Path(ann_path))
    rows = raw.get("annotations") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for it in rows:
        if not isinstance(it, dict):
            continue
        try:
            t_sec = max(0.0, float(it.get("time_sec", it.get("time", 0.0))))
        except (TypeError, ValueError):
            t_sec = 0.0
        note = str(it.get("note") or it.get("comment") or "").strip()
        if not note:
            continue
        action = str(it.get("action") or "").strip().lower()
        if not action:
            if any(k in note for k in ("重拍", "换掉", "删掉", "换镜头", "穿帮", "黑屏", "糊了")):
                action = "reshoot_window"
            elif any(k in note for k in ("字幕", "花字", "遮挡", "挡脸", "错字", "大小")):
                action = "subtitle_fix"
            else:
                action = "trim_adjust"
        out.append({
            "time_sec": round(t_sec, 3),
            "frame": int(it.get("frame") or round(t_sec * DEFAULT_FPS)),
            "action": action,
            "note": note,
        })
    out.sort(key=lambda x: x["time_sec"])
    return out


def apply_review_annotations(
    pipeline_dir: Path,
    annotations: List[Dict[str, Any]],
    *,
    allow_edl_exclude: bool = True,
) -> Dict[str, Any]:
    """将 review_player.html 导出的审片批注映射回 EDL 镜头与音频句界，生成闭环执行回执并落地废镜头排除/微调任务。"""
    edl = read_json(pipeline_dir / "04_edl.json") if (pipeline_dir / "04_edl.json").is_file() else {}
    ae = read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").is_file() else {}
    clips = list(edl.get("clips") or [])
    sentences = list(ae.get("sentences") or [])

    applied_items: List[Dict[str, Any]] = []
    revision_tasks: List[Dict[str, Any]] = []
    excluded_windows = 0

    for idx, ann in enumerate(annotations, start=1):
        t = float(ann["time_sec"])
        action = str(ann.get("action") or "trim_adjust")
        note = str(ann.get("note") or "")
        matched_clip = None
        for c in clips:
            c_in = float(c.get("timeline_in_sec") or 0.0)
            c_out = float(c.get("timeline_out_sec") or 0.0)
            if c_in <= t <= c_out:
                matched_clip = c
                break
        if matched_clip is None and clips:
            matched_clip = min(
                clips,
                key=lambda c: min(abs(t - float(c.get("timeline_in_sec") or 0.0)), abs(t - float(c.get("timeline_out_sec") or 0.0))),
            )

        matched_sent = None
        for s in sentences:
            s_in = float(s.get("start_sec") or 0.0)
            s_out = float(s.get("end_sec") or 0.0)
            if s_in <= t <= s_out:
                matched_sent = s
                break

        item_rec: Dict[str, Any] = {
            "id": f"ann_{idx:02d}",
            "time_sec": t,
            "action": action,
            "note": note,
            "sentence_id": matched_sent.get("id") if matched_sent else None,
            "clip_id": matched_clip.get("clip_id") if matched_clip else None,
            "media_path": (matched_clip.get("media_path") or matched_clip.get("source_path")) if matched_clip else None,
            "applied_effect": "logged",
        }

        if action == "reshoot_window" and allow_edl_exclude and matched_clip is not None:
            src_name = Path(str(matched_clip.get("source_path") or matched_clip.get("media_path") or "")).name
            c_in_sec = float(matched_clip.get("timeline_in_sec") or 0.0)
            src_in = float(matched_clip.get("source_in_sec") or 0.0)
            rel_t = max(0.0, t - c_in_sec)
            win_s = round(max(0.0, src_in + rel_t - 0.75), 3)
            win_e = round(max(win_s + 1.0, src_in + rel_t + 0.75), 3)
            if src_name:
                exclude_shot_window(
                    pipeline_dir,
                    src_name,
                    start_sec=win_s,
                    end_sec=win_e,
                    reason=f"审片批注({t:.2f}s): {note}",
                )
                excluded_windows += 1
                item_rec["applied_effect"] = "excluded_shot_window"
                item_rec["excluded_window"] = {"filename": src_name, "start_sec": win_s, "end_sec": win_e}
        if item_rec["applied_effect"] == "logged":
            task_entry = {
                "id": item_rec["id"],
                "time_sec": t,
                "action": action,
                "note": note,
                "sentence_id": item_rec["sentence_id"],
                "clip_id": item_rec["clip_id"],
                "status": "pending_adjust" if action != "keep_note" else "acknowledged",
            }
            revision_tasks.append(task_entry)
            item_rec["applied_effect"] = "queued_revision_task"
        applied_items.append(item_rec)

    if revision_tasks:
        write_json(pipeline_dir / "03d_annotation_revisions.json", {
            "count": len(revision_tasks),
            "tasks": revision_tasks,
        })
    receipt = {
        "total_annotations": len(annotations),
        "applied_count": len(applied_items),
        "excluded_windows": excluded_windows,
        "revision_task_count": len(revision_tasks),
        "items": applied_items,
    }
    write_json(pipeline_dir / "10_annotation_apply_receipt.json", receipt)
    return receipt


def write_delivery_summary(
    pipeline_dir: Path,
    ws: Dict[str, Any],
    track: str,
    qa_report: Dict[str, Any],
) -> Path:
    """输出 11_delivery_summary.md（复用 09_title_cover.json 真实标题，绝不再造另一套）。"""
    cov = read_json(pipeline_dir / "09_title_cover.json") if (pipeline_dir / "09_title_cover.json").exists() else {}
    titles = list(cov.get("titles") or [])
    if not titles:
        ae = read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").exists() else {}
        sents = ae.get("sentences") or []
        core = str(sents[0].get("text", "核心分享"))[:16] if sents else "核心分享"
        titles = [core]

    hv_p = pipeline_dir / "09_hook_variants.json"
    hv_note = ""
    if hv_p.is_file():
        hv = read_json(hv_p)
        hv_note = f"\n- **多版本开场成片对比**：已生成 {hv.get('count', 0)} 条完整可发布成片（`09_hook_variants.json` / `09_hook_v1..mp4` / `09_cover_v1..jpg`）"

    pend_manual = list(qa_report.get("required_manual_checks") or [])
    _manual_cn_map = {
        "jianying_import": "剪映工程导入抽查",
        "source_claims": "原始报价或证明材料核对",
        "code_visual_review": "动态图解画面人眼核查",
        "compliance_context": "需凭证表述核验确认",
        "authorization_documents": "外置素材授权原件核对",
        "bb_ocr_av_loop": "画面字幕居中与同步抽查",
        "bb_pixel_readability": "字幕不挡脸与清晰度抽查",
        "bb_meta_leak_ocr": "画面无异常水印抽查",
        "bb_color_scope": "人物肤色与曝光自然度抽查",
        "bb_blind_asr_proxy": "整片闭眼盲听复核",
        "bb_cut_spot_verify": "镜头切换顺畅度抽查",
    }
    manual_note = (
        f"（顺带帮我看一眼：{'、'.join(_manual_cn_map.get(m, m) for m in pend_manual)}）"
        if pend_manual
        else ""
    )
    proj_label = Path(str(ws.get("project_dir") or pipeline_dir.parent)).name
    raw_label = Path(str(ws.get("raw_dir"))).name if ws.get("raw_dir") else "原始素材文件夹"
    status_label = {
        "APPROVED": "已通过全部检查并人工确认",
        "MACHINE_PASS_PENDING_HUMAN": "自动检查全部通过，等你确认一眼即可发布",
        "REVIEW_REQUIRED": "自动检查通过，请核对人工复查项后确认",
        "REJECTED": "存在未通过检查项，建议修完再发",
    }.get(str(qa_report.get("approval_status", "")), "待确认")

    _deliv_st_cn = {
        "PASS": "已导出并校验通过",
        "FAIL": "导出或校验未通过",
        "NOT_REQUESTED": "本次未选择导出",
        "SKIPPED_UNAVAILABLE": "环境未就绪已跳过",
        "PENDING_REVIEW": "待人工导入看一眼",
        "PENDING_VERIFICATION": "待在剪映里打开确认",
    }
    _target_cn = {"jianying": "剪映可编辑工程", "hyperframes": "网页可编辑工程 (HyperFrames)"}

    lines = [
        f"# 成品交付清单 · 账号 `{ws.get('account_slug', 'default')}` · 项目 `{ws.get('project_id', pipeline_dir.parent.name)}`",
        "",
        f"- **隔离加工项目**：`{proj_label}`（你的原始素材目录「`{raw_label}`」全程只读未改动）",
        f"- **出厂自动检查**：通过 `{qa_report.get('pass_count', 0)}/{qa_report.get('total_checks', 0)}` 项 · 状态：{status_label}{hv_note}",
        "",
        "## 一、 最终交付文件（已同步整理到 `out/` 目录）",
        "- 高清成片：`out/output_final.mp4`",
        "- 竖版、主页封面与手机小图预览：`out/09_cover.jpg` / `out/09_cover_3x4.jpg` / `out/09_cover_360px_feed.jpg`",
        *(["- 分平台发布文案包：`out/09_publish_copy_pack.md`（含抖音/视频号/小红书/B站独立标题与正文）"] if (pipeline_dir / "09_publish_copy_pack.md").is_file() else []),
        *(["- 纯净外挂字幕与节奏自检：`out/05_subtitles.srt` · `out/05_subtitle_check.txt`"] if (pipeline_dir / "05_subtitles.srt").is_file() else []),
        "- 一页盲审取证包：`out/10_blind_review_pack.md`（30 秒快速验片用）",
        "- 开头与切点连拍图：`out/10_action_strips.jpg`",
        "- 音画审片轻量版：`out/10_audit_preview.mp4`",
        "- 多模态看片审片清单：`out/10_multimodal_audit.md`",
        "- 纯声音盲听版：`out/03_blind_audio.m4a`",
        "- 素材缩略总览图：`out/00_contact_sheet.jpg`",
        "- 项目进度看板：`out/00_进度看板.md`",
        "- 广告法合规与商用授权清单：`out/00_compliance_report.md` · `out/asset_license_manifest.json`",
        "- 浏览器离线打点审片页：`out/review_player.html`",
        *[
            f"- {_target_cn.get(target, target)}：{_deliv_st_cn.get(str(result.get('status', '')), str(result.get('status', '')))}" +
            (f"（{_deliv_st_cn.get(str(result.get('host_import', '')), str(result.get('host_import', '')))}）" if "host_import" in result else "")
            for target, result in qa_report["deliverables"].items() if target != "mp4"
        ],
        *(
            ["- 图解动画规约与核验单：`out/00_code_spec.json` · `out/SPEC.md` · `out/STRUCTURE.md` · `out/VERIFY.md`"]
            if (pipeline_dir / "00_code_spec.json").is_file()
            else []
        ),
        "",
        "## 二、 推荐发布标题（与封面方案完全同步）",
        *[f"{i}. {t}" for i, t in enumerate(titles, start=1)],
        "",
        "## 三、 人工看片确认签字",
        "- 详细配置说明与修改口令见 `decisions_made.md`。",
        f"- 看完确认没问题，直接对我回一句「**确认可以发了**」即可完成最终归档{manual_note}。",
        "",
        "## 四、 发完 48 小时回来复盘",
        "- 把后台看到的播放量、前 3 秒留住人数、看完人数和私信/咨询数发给我，就能自动记入复盘账本并找出改进点。",
        "",
    ]
    out_md = pipeline_dir / "11_delivery_summary.md"
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return out_md


def _ensure_reedit_compliance_report(
    pipeline_dir: Path,
    whitelist_path: Optional[Path] = None,
) -> None:
    """reedit-visuals 模式下若存在 02_transcript.json 但缺少 00_compliance_report.json，执行真实合规复审并落盘。"""
    tr_p = pipeline_dir / "02_transcript.json"
    comp_p = pipeline_dir / "00_compliance_report.json"
    if not tr_p.is_file() or comp_p.is_file():
        return
    tr = read_json(tr_p)
    segs = [dict(s) for s in (tr.get("segments") or tr.get("sentences") or []) if isinstance(s, dict)]
    src_raw = str(tr.get("source_type") or "").strip().lower()
    comp_source = src_raw if src_raw in ("tts", "script") else "real_voice"
    eff_whitelist = whitelist_path
    if eff_whitelist is None and tr.get("compliance_whitelist_path"):
        eff_whitelist = Path(str(tr["compliance_whitelist_path"]))
    report = audit_script_compliance(
        segs,
        source_type=comp_source,
        pipeline_dir=pipeline_dir,
        whitelist_path=eff_whitelist,
        auto_action=False,
    )
    if not report.get("passed", False):
        raise RuntimeError(
            f"合规自动复审未通过（unresolved_must={report.get('unresolved_must_count', 0)}, "
            f"real_voice_collapse={report.get('real_voice_collapse_blocked', False)}），已阻断出片。"
        )
    print(f"[pipeline] 已补齐合规审校报告 -> {comp_p}")


def _ensure_reedit_dependencies(
    pipeline_dir: Path,
    track: str = "store",
    bgm_p: Optional[Path] = None,
    pause_sec: float = 0.20,
    account_profile: Optional[Dict[str, Any]] = None,
    preserve_locked_audio: bool = False,
    whitelist_path: Optional[Path] = None,
    audio_palette: Optional[str] = None,
) -> None:
    """在 tidy 清理过临时文件后若需二次改画或重渲染，自动检查并无损重建缺失依赖。"""
    man_p = pipeline_dir / "01_manifest.json"
    if man_p.is_file():
        man = read_json(man_p)
        items = man.get("items") or []
        missing = [it for it in items if it.get("normalized_mp4") and not Path(it["normalized_mp4"]).is_file()]
        if missing:
            src_paths: List[Path] = []
            seen: set[str] = set()
            for it in items:
                sp = str(it.get("source_path") or "")
                if sp and sp not in seen and Path(sp).is_file():
                    seen.add(sp)
                    src_paths.append(Path(sp))
            if not src_paths:
                is_code_proj = (pipeline_dir / "00_code_spec.json").is_file() or any(
                    bool(it.get("source_is_code_scene")) for it in items
                )
                if is_code_proj:
                    print("[pipeline] 检测到纯代码项目 01_code_scenes 已清理，正按 00_code_spec 与锁定音轨自愈重渲代码分幕...")
                    re_scenes_dir = _render_code_scenes_from_spec(
                        pipeline_dir=pipeline_dir,
                        track=track,
                        active_style_id=load_style_applied(pipeline_dir),
                        code_html_p=None,
                        code_backend="auto",
                    )
                    src_paths = [re_scenes_dir]
                else:
                    raise FileNotFoundError("01_normalized 已被清理且找不到原始 source_path 源文件，无法重建。")
            print(f"[pipeline] 检测到 {len(missing)} 条已清理的 01_normalized，正从源素材按需重建...")
            run_step1(src_paths, pipeline_dir)

    ae_p = pipeline_dir / "03_audio_events.json"
    if ae_p.is_file():
        ae = read_json(ae_p)
        lv = Path(str(ae.get("locked_voice_wav") or (pipeline_dir / "03_locked_voice.wav")))
        lb = Path(str(ae.get("locked_bgm_wav") or (pipeline_dir / "03_locked_bgm.wav")))
        if not lv.is_file() or not lb.is_file():
            if preserve_locked_audio:
                raise FileNotFoundError("锁定分轨缺失。请恢复锁轨文件或明确选择 relock-voice。")
            print("[pipeline] 检测到锁定音轨 WAV 缺失，正按 02_transcript 自动重建 Step 3 锁轨...")
            bgm_cand = bgm_p
            if bgm_cand is None and ae.get("bgm", {}).get("file") and Path(ae["bgm"]["file"]).is_file():
                bgm_cand = Path(ae["bgm"]["file"])
            run_step3(
                pipeline_dir,
                track=track,
                bgm_path=bgm_cand,
                pause_sec=float(ae.get("pause_duration_sec", pause_sec)),
                account_profile=account_profile,
                audio_palette=audio_palette,
            )
    _ensure_reedit_compliance_report(pipeline_dir, whitelist_path=whitelist_path)


def _compact_code_title(raw_t: str, limit: int = 12) -> str:
    cleaned = re.sub(r"[“”‘’\"'（）()]+", "", str(raw_t or "")).strip()
    out = _ka_semantic_trim(cleaned, max_chars=max(2, int(limit)), fallback="核心真相")
    return re.sub(r"[，。！？、；：,.!?;:\s]+", "", out).strip() or "核心真相"


def _extract_html_visible_clauses(html_path: Path, max_items: int = 4) -> List[str]:
    """从用户传入的 --code-html 文件中提取真实可见标题/短句，用于 exact_copy 核对。"""
    import html as _html_mod
    target = (html_path / "index.html") if html_path.is_dir() else html_path
    if not target.is_file():
        return []
    try:
        raw = target.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []
    stripped = re.sub(r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", " ", raw, flags=re.S | re.I)
    chunks: List[str] = []
    for pat in (r"<h[1-3][^>]*>(.*?)</h[1-3]>", r"<(?:p|li|div|span)[^>]*>(.*?)</(?:p|li|div|span)>"):
        for m in re.finditer(pat, stripped, flags=re.S | re.I):
            txt = _html_mod.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and len(txt) <= 36:
                chunks.append(txt)
    out: List[str] = []
    seen: set = set()
    for ch in chunks:
        cl = extract_scene_clause(ch, max_chars=12, min_chars=3)
        if not cl or len(cl) < 3 or re.fullmatch(r"[\d\W_]+", cl):
            continue
        norm = re.sub(r"\s+", "", cl).casefold()
        if norm not in seen:
            seen.add(norm)
            out.append(cl)
        if len(out) >= max_items:
            break
    return out


def _is_static_master_video(ffmpeg_bin: str, video_path: Path, dur_sec: float) -> bool:
    """实测 --code-html 捕获主视频是否几乎静止（用于决定是否交替插入语义卡片防零跳变切点）。"""
    if not ffmpeg_bin or not video_path.is_file() or dur_sec < 1.5:
        return False
    try:
        import numpy as np
        from PIL import Image
        sample_ts = [
            round(min(0.4, dur_sec * 0.12), 2),
            round(dur_sec * 0.50, 2),
            round(max(0.6, dur_sec - 0.6), 2),
        ]
        arrays: List[Any] = []
        with tempfile.TemporaryDirectory(prefix="svs_static_chk_") as td:
            tdp = Path(td)
            for idx, ts in enumerate(sample_ts):
                fp = tdp / f"f_{idx}.jpg"
                proc = subprocess.run([
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{ts:.3f}", "-i", str(video_path),
                    "-frames:v", "1", "-vf", "scale=180:320", "-q:v", "4", str(fp),
                ], capture_output=True)
                if proc.returncode == 0 and fp.is_file() and fp.stat().st_size > 0:
                    with Image.open(fp) as im:
                        arrays.append(np.asarray(im.convert("RGB"), dtype=np.float32))
        if len(arrays) < 2:
            return False
        max_mad = max(float(np.mean(np.abs(arrays[i] - arrays[0]))) for i in range(1, len(arrays)))
        return max_mad < 1.5
    except Exception:
        return False


def _resolve_ka_cover_copy(
    anim_title: str,
    anim_idea: str,
    spoken_sents: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """当用户显式传入 --anim-title 时锁定封面主标题为其本身，副签选用有实质内容的口播短句或核心观点。"""
    explicit_title = str(anim_title or "").strip()
    idea_clean = str(anim_idea or "").strip()
    is_explicit = bool(explicit_title and explicit_title != "知识讲解动画")

    cleaned_sents: List[str] = []
    for s in (spoken_sents or []):
        t = re.sub(r"[\[\]]", "", str(s.get("text") or "")).strip()
        if t:
            cleaned_sents.append(t)

    if is_explicit:
        hero_seed = explicit_title
        sub_cand = ""
        for t in cleaned_sents:
            if t == hero_seed or t == idea_clean or len(t) < 7:
                continue
            cand = extract_scene_clause(t, max_chars=14, min_chars=5)
            if cand and cand != hero_seed and cand != idea_clean and len(cand) >= 5:
                sub_cand = cand
                break
        if not sub_cand:
            for t in cleaned_sents:
                if t != hero_seed and t != idea_clean and len(t) >= 4:
                    sub_cand = extract_scene_clause(t, max_chars=14, min_chars=4) or t[:14]
                    break
        sub_badge = sub_cand or idea_clean or hero_seed
        return hero_seed, sub_badge

    first_line = cleaned_sents[0] if cleaned_sents else ""
    hero_seed = (
        first_line
        if (first_line and first_line != explicit_title)
        else (idea_clean if idea_clean != explicit_title else explicit_title)
    )
    return hero_seed, explicit_title or idea_clean


def _plan_code_html_slices(
    eff_style: str,
    locked_dur: float,
    sentences: List[Dict[str, Any]],
    *,
    has_excluded_shots: bool = False,
) -> Tuple[float, List[Dict[str, Any]]]:
    """根据风格剪辑刀法与 00_excluded_shots 冗余，先规划每段 --code-html 切片时长再反推捕获总长。"""
    style_max_shot = 6.5
    try:
        from edit_grammar import load_grammar
        gram_info = load_grammar(eff_style)
        p90_val = (gram_info.get("shot") or {}).get("p90")
        if p90_val is not None and float(p90_val) > 0:
            style_max_shot = max(5.5, min(12.0, float(p90_val) * 1.3 + 0.6))
    except Exception:
        style_max_shot = 6.5
    if has_excluded_shots:
        style_max_shot += 2.5
    min_safe_seg = max(6.0, style_max_shot + 0.8)

    planned: List[Dict[str, Any]] = []
    if sentences:
        groups: List[List[Dict[str, Any]]] = []
        if len(sentences) <= 8:
            groups = [[dict(s)] for s in sentences]
        else:
            step_sz = (len(sentences) + 7) // 8
            for gi in range(0, len(sentences), step_sz):
                groups.append([dict(s) for s in sentences[gi:gi + step_sz]])
        for grp in groups:
            g_start = max(0.0, float(grp[0].get("start_sec", 0.0)))
            g_end = max(g_start + 0.5, float(grp[-1].get("end_sec", g_start + 2.5)))
            seg_len = round(max(min_safe_seg, (g_end - g_start) + 2.2), 3)
            planned.append({
                "grp": grp,
                "t_clip": round(g_start, 3),
                "g_start": round(g_start, 3),
                "g_end": round(g_end, 3),
                "seg_len": seg_len,
            })
    else:
        n_slices = 4
        slice_span = max(2.5, (locked_dur + 2.0) / float(n_slices))
        for si in range(n_slices):
            t0 = round(max(0.0, si * slice_span), 3)
            seg_len = round(max(min_safe_seg, slice_span + 2.2), 3)
            planned.append({
                "grp": [],
                "t_clip": t0,
                "g_start": None,
                "g_end": None,
                "seg_len": seg_len,
            })

    max_reach = max((p["t_clip"] + p["seg_len"] for p in planned), default=locked_dur + 2.0)
    master_dur = round(max(locked_dur + 2.0, max_reach) + 0.05, 2)
    return master_dur, planned


def _render_code_scenes_from_spec(
    pipeline_dir: Path,
    track: str = "store",
    active_style_id: Optional[str] = None,
    code_html_p: Optional[Path] = None,
    code_backend: str = "auto",
    visual_preset: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
) -> Path:
    """根据已落盘的 00_code_spec.json 与锁定音轨批量渲染 01_code_scenes（支持自定义 sections 保留、Opuscar 连续材质舞台与 tidy 后自愈重渲）。"""
    import re
    import subprocess

    spec_p = pipeline_dir / "00_code_spec.json"
    spec = read_json(spec_p) if spec_p.is_file() else {}
    ae_p = pipeline_dir / "03_audio_events.json"
    tr_p = pipeline_dir / "02_transcript.json"
    ae = read_json(ae_p) if ae_p.is_file() else {}
    tr = read_json(tr_p) if tr_p.is_file() else {}

    eff_style = active_style_id or str(spec.get("style_id") or default_style_id(track))
    eff_visual_preset = normalize_opus_style(visual_preset or spec.get("visual_preset"))
    eff_opuscar_style = str(
        opuscar_style
        or spec.get("opuscar_style")
        or (spec.get("opuscar") or {}).get("style_slug")
        or ""
    ).strip() or None
    eff_visual_engine = str(visual_engine or spec.get("visual_engine") or "legacy").strip().lower()
    if eff_visual_engine != "opuscar" and eff_opuscar_style and str(visual_engine or "").strip().lower() != "legacy":
        eff_visual_engine = "opuscar"
    locked_dur = max(3.0, float(ae.get("total_duration_sec", ae.get("locked_duration_sec", (spec.get("format") or {}).get("target_duration_sec", 12.0)))))
    sentences = ae.get("sentences") or tr.get("segments") or tr.get("sentences") or []
    sections = spec.get("sections") or []
    has_custom_sections = bool(spec.get("_user_custom_sections"))

    valid_assets = [str(a.get("path")) for a in (spec.get("assets") or []) if a.get("exists") and a.get("path")]

    scenes_dir = pipeline_dir / "01_code_scenes"
    if scenes_dir.exists():
        shutil.rmtree(scenes_dir, ignore_errors=True)
    scenes_dir.mkdir(parents=True, exist_ok=True)
    scene_meta: Dict[str, Any] = {}
    modes_cycle = ["kinetic_text", "data_chart", "flow_diagram", "versus", "proportion", "day_night", "chips"]

    if not code_html_p and spec.get("code_html_path"):
        cand_ch = Path(str(spec["code_html_path"]))
        if cand_ch.exists():
            code_html_p = cand_ch

    if code_html_p and code_html_p.exists():
        html_dir = code_html_p.parent if code_html_p.is_file() else code_html_p
        entry_page = code_html_p.name if code_html_p.is_file() else "index.html"
        br = detect_browser_renderer()
        if not br.get("available"):
            raise RuntimeError("传入 --code-html 但当前未就绪无头浏览器桥接，请先运行 check_and_setup.py --init-browser")
        ffmpeg = find_bin("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("需要 ffmpeg 切分 --code-html 渲染结果")
        master_mp4 = scenes_dir / "_master_code.mp4"
        cap_fps = int((spec.get("format") or {}).get("fps", DEFAULT_FPS))
        excl_p = pipeline_dir / "00_excluded_shots.json"
        has_excl_shots = False
        if excl_p.is_file():
            try:
                excl_doc = read_json(excl_p)
                has_excl_shots = bool(
                    excl_doc.get("excluded") or excl_doc.get("shots") or excl_doc
                ) if isinstance(excl_doc, dict) else bool(excl_doc)
            except Exception:
                has_excl_shots = True
        master_dur, planned_slices = _plan_code_html_slices(
            eff_style,
            locked_dur,
            sentences,
            has_excluded_shots=has_excl_shots,
        )
        frames_tot = max(30, int(round(master_dur * cap_fps)))
        cap_env = dict(os.environ)
        cap_env["FFMPEG_BIN"] = ffmpeg
        res_cap = subprocess.run([
            str(br["node_bin"]),
            str(Path(__file__).resolve().parent / "capture_html_video.mjs"),
            str(html_dir),
            "--page", entry_page,
            "--fps", str(cap_fps),
            "--frames", str(frames_tot),
            "--size", f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
            "--query", f"dur={master_dur:.3f}",
            "--jpeg",
            "--out", str(master_mp4),
        ], capture_output=True, text=True, env=cap_env)
        if res_cap.returncode != 0 or not master_mp4.is_file():
            raise RuntimeError(f"--code-html 确定性捕获失败: {(res_cap.stderr or res_cap.stdout)[:300]}")

        # 按 03_audio_events.json 句界起止时间切分 --code-html 画面（若无句界才均分），消灭文不对图与倒带
        visual_index_entries: Dict[str, Any] = {}
        spec_title = str(spec.get("title") or "").strip()
        spec_idea = str(spec.get("one_idea") or "").strip()
        is_static_html = _is_static_master_video(ffmpeg, master_mp4, master_dur)
        odd_batch_tasks: List[Tuple[Dict[str, Any], Path]] = []
        odd_scene_titles: List[str] = []
        if sentences:
            for si, sl in enumerate(planned_slices):
                grp = sl["grp"]
                g_start = float(sl["g_start"])
                g_end = float(sl["g_end"])
                seg_len = float(sl["seg_len"])
                t_clip = float(sl["t_clip"])
                fn = f"code_scene_{si+1:02d}.mp4"
                out_s = scenes_dir / fn
                grp_texts = [str(x.get("text") or x.get("show") or "").strip() for x in grp if str(x.get("text") or x.get("show") or "").strip()]
                grp_sids = [str(x.get("id")) for x in grp if x.get("id")]
                grp_kws: List[str] = []
                for x in grp:
                    for kw in (x.get("keywords") or []):
                        ks = str(kw).strip()
                        if ks and ks not in grp_kws:
                            grp_kws.append(ks)
                joined_txt = "；".join(grp_texts)
                if len(grp_kws) < 2 and joined_txt:
                    for tok in re.findall(r"[\u4e00-\u9fff]{2,5}", joined_txt):
                        if tok not in grp_kws:
                            grp_kws.append(tok)
                        if len(grp_kws) >= 6:
                            break
                tags_zh = list(dict.fromkeys([*grp_kws, *([spec_title] if spec_title else [])]))
                desc_zh = f"{joined_txt} {' '.join(tags_zh)}".strip()
                if is_static_html and len(planned_slices) >= 2 and (si % 2 == 1):
                    # 静态 --code-html 在奇数分幕交替生成台词对应的动效视觉卡，确保相邻切点真像素跳变
                    st_alt = extract_scene_clause(grp_texts[0] if grp_texts else (spec_title or "核心要点"), max_chars=12) or "核心要点"
                    clauses_alt = [c.strip() for c in re.split(r"[，,。！？；;、]+", joined_txt) if c.strip()]
                    sub_alt = _ka_semantic_trim(clauses_alt[1] if len(clauses_alt) > 1 else joined_txt, 18)
                    items_alt = [{"label": st_alt, "subtitle": sub_alt}]
                    if len(clauses_alt) > 1 and grp_kws:
                        items_alt.append({"label": grp_kws[0], "subtitle": _ka_semantic_trim(joined_txt, 18)})
                    odd_batch_tasks.append(({
                        "mode": modes_cycle[si % len(modes_cycle)],
                        "on_screen_text": st_alt,
                        "items": items_alt,
                        "duration_sec": max(3.6, seg_len),
                        "prefer_dark": not bool(eff_visual_preset),
                        **({"visual_preset": eff_visual_preset} if eff_visual_preset else {}),
                    }, out_s))
                    odd_scene_titles.append(st_alt)
                else:
                    run_cmd([
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{t_clip:.3f}", "-i", str(master_mp4),
                        "-t", f"{seg_len:.3f}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                        str(out_s),
                    ])
                scene_meta[fn] = {
                    "role": "b_roll",
                    "source_is_code_scene": True,
                    "semantic_tags": tags_zh,
                    "scene_tags_zh": tags_zh,
                    "description": desc_zh,
                    "label_source": "code_scene",
                    "scene_group": f"code_html_sec_{si+1:02d}",
                    "aligned_start_sec": round(g_start, 3),
                    "aligned_end_sec": round(g_end, 3),
                    "sentence_ids": grp_sids,
                    "sharpness_score": 85.0,
                    "stability_score": 1.0,
                }
                visual_index_entries[fn] = {
                    "description": desc_zh,
                    "scene_tags_zh": tags_zh,
                    "semantic_tags": tags_zh,
                    "source_is_code_scene": True,
                    "label_source": "code_scene",
                    "aligned_start_sec": round(g_start, 3),
                    "aligned_end_sec": round(g_end, 3),
                    "sentence_ids": grp_sids,
                }
            if odd_batch_tasks:
                batch_kw = {"visual_preset": eff_visual_preset} if eff_visual_preset else {}
                render_spec_scenes_batch(
                    odd_batch_tasks,
                    style_id=eff_style,
                    track=track,
                    backend=code_backend,
                    prefer_dark=not bool(eff_visual_preset),
                    **batch_kw,
                )
        else:
            for si, sl in enumerate(planned_slices):
                seg_len = float(sl["seg_len"])
                t_clip = float(sl["t_clip"])
                fn = f"code_scene_{si+1:02d}.mp4"
                out_s = scenes_dir / fn
                run_cmd([
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{t_clip:.3f}", "-i", str(master_mp4),
                    "-t", f"{seg_len:.3f}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                    str(out_s),
                ])
                tags_zh = [t for t in (spec_title, spec_idea) if t] or ["核心拆解"]
                desc_zh = f"{spec_title} {spec_idea}".strip() or "核心内容展示"
                scene_meta[fn] = {
                    "role": "b_roll",
                    "source_is_code_scene": True,
                    "semantic_tags": tags_zh,
                    "scene_tags_zh": tags_zh,
                    "description": desc_zh,
                    "label_source": "code_scene",
                    "scene_group": f"code_html_sec_{si+1:02d}",
                    "sharpness_score": 85.0,
                    "stability_score": 1.0,
                }
                visual_index_entries[fn] = {
                    "description": desc_zh,
                    "scene_tags_zh": tags_zh,
                    "semantic_tags": tags_zh,
                    "source_is_code_scene": True,
                    "label_source": "code_scene",
                }
        master_mp4.unlink(missing_ok=True)
        if not has_custom_sections and spec_p.is_file():
            html_clauses = _extract_html_visible_clauses(code_html_p, max_items=3)
            merged_html_copy = list(dict.fromkeys([c for c in [*html_clauses, *odd_scene_titles] if c]))
            if merged_html_copy:
                spec["exact_copy"] = merged_html_copy[:6]
                write_json(spec_p, spec)
    else:
        visual_index_entries = {}
        spec_title = str(spec.get("title") or "").strip()
        spec_idea = str(spec.get("one_idea") or "").strip()
        unit_srcs: List[Dict[str, Any]] = []
        if has_custom_sections and sections:
            # 严格保留用户 --code-spec 中自定义的每一幕 items / mode / register / accent_hex / bg_hex / clip_asset
            for si, sec in enumerate(sections[:8]):
                s_ref = sentences[min(si, len(sentences) - 1)] if sentences else {}
                st_txt = _compact_code_title(sec.get("on_screen_text") or sec.get("title") or sec.get("name") or spec.get("title") or "", 12)
                kws = list(sec.get("keywords") or s_ref.get("keywords") or []) + [st_txt]
                clean_sub = _ka_semantic_trim(str(sec.get("subtitle") or s_ref.get("text") or spec_idea or ""), 18)
                unit_srcs.append({
                    "mode": str(sec.get("mode") or modes_cycle[si % len(modes_cycle)]),
                    "on_screen_text": st_txt,
                    "items": sec.get("items") or [{"label": st_txt, "subtitle": clean_sub}],
                    "duration_sec": max(3.6, float(sec.get("duration_sec", 3.2)) + 1.2),
                    "keywords": kws,
                    "description": f"{sec.get('on_screen_text') or sec.get('name') or ''} {s_ref.get('text') or ''} {' '.join(str(k) for k in kws)}".strip(),
                    "register": sec.get("register"),
                    "accent_hex": sec.get("accent_hex"),
                    "bg_hex": sec.get("bg_hex"),
                    "clip_asset": sec.get("clip_asset") or (valid_assets[si] if si < len(valid_assets) else None),
                    "bg_shift": (si % 2 == 1) and not sec.get("bg_hex"),
                })
            # 若用户自定义少于 4 幕，在不破坏原自定义幕的前提下追加衍生子幕以保障前 3s 快切与切点跳变
            while len(unit_srcs) < 4:
                idx_extra = len(unit_srcs)
                base_u = dict(unit_srcs[idx_extra % len(sections)])
                s_ref = sentences[min(idx_extra, len(sentences) - 1)] if sentences else {}
                base_u["mode"] = modes_cycle[idx_extra % len(modes_cycle)]
                if s_ref.get("text"):
                    base_u["on_screen_text"] = _compact_code_title(s_ref.get("text"), 10)
                    base_u["keywords"] = list(s_ref.get("keywords") or []) + [base_u["on_screen_text"]]
                    base_u["description"] = f"{s_ref.get('text')} {' '.join(str(k) for k in base_u['keywords'])}".strip()
                base_u["bg_shift"] = (idx_extra % 2 == 1)
                unit_srcs.append(base_u)
        elif len(sentences) >= 4:
            # 支持 >8 句均匀分组，避免丢弃后半段台词导致 Step 4 语义空窗
            max_scenes = 8
            if len(sentences) <= max_scenes:
                sent_groups = [[s] for s in sentences]
            else:
                chunk_n = int(math.ceil(len(sentences) / float(max_scenes)))
                sent_groups = [sentences[i:i + chunk_n] for i in range(0, len(sentences), chunk_n)]
            for si, grp in enumerate(sent_groups):
                sent = grp[0]
                sec_ref = sections[min(si * len(sections) // max(1, len(sent_groups)), len(sections) - 1)] if sections else {}
                grp_texts = [str(g.get("text") or "").strip() for g in grp if str(g.get("text") or "").strip()]
                sent_text = "；".join(grp_texts) if grp_texts else str(sent.get("text") or "").strip()
                st_txt = extract_scene_clause(
                    sent.get("show") or sent.get("text") or sec_ref.get("on_screen_text") or spec.get("title") or "",
                    max_chars=12,
                ) or _compact_code_title(
                    sent.get("show") or sent.get("text") or sec_ref.get("on_screen_text") or spec.get("title") or "",
                    10,
                )
                nums = [int(n) for n in re.findall(r"\b\d{1,3}\b", sent_text)][:3]
                kws: List[str] = []
                for g in grp:
                    for kw in (g.get("keywords") or []):
                        ks = str(kw).strip()
                        if ks and ks not in kws:
                            kws.append(ks)
                if len(kws) < 2 and sent_text:
                    for tok in re.findall(r"[\u4e00-\u9fff]{2,5}", sent_text):
                        if tok not in kws:
                            kws.append(tok)
                        if len(kws) >= 6:
                            break
                mode_pick = str(sec_ref.get("mode") or modes_cycle[si % len(modes_cycle)]) if si < len(sections) else modes_cycle[si % len(modes_cycle)]

                # 禁止编造 [68, 32] 与硬编码文案（如“常规误区”/“白昼现切备料”/“夜间炭火出炉”）或把 visual_state 当字幕
                if mode_pick in ("data_chart", "proportion") and len(nums) < 2:
                    mode_pick = "chips" if len(kws) >= 2 else "kinetic_text"

                clauses = [c.strip() for c in re.split(r"[，,。！？；;、]+", sent_text) if c.strip()]
                if mode_pick in ("data_chart", "proportion"):
                    items_s = [{"label": kws[k] if k < len(kws) else _ka_semantic_trim(clauses[k % max(1, len(clauses))] if clauses else st_txt, 8), "value": nums[k % len(nums)]} for k in range(min(3, len(nums)))]
                elif mode_pick == "versus":
                    if len(clauses) >= 2:
                        items_s = [
                            {"label": _ka_semantic_trim(clauses[0], 10), "subtitle": _ka_semantic_trim(kws[0] if kws else "", 12), "positive": False},
                            {"label": _ka_semantic_trim(clauses[1], 10), "subtitle": _ka_semantic_trim(kws[1] if len(kws) > 1 else "", 12), "positive": True},
                        ]
                    elif len(kws) >= 2:
                        items_s = [
                            {"label": kws[0], "subtitle": _ka_semantic_trim(sent_text, 16), "positive": True},
                            {"label": kws[1], "subtitle": _ka_semantic_trim(spec_idea, 16), "positive": False},
                        ]
                    else:
                        mode_pick = "kinetic_text"
                        items_s = [{"label": st_txt, "subtitle": _ka_semantic_trim(sent_text, 18)}]
                elif mode_pick == "day_night":
                    if any(w in sent_text for w in ("白天", "白昼", "早上", "晚上", "夜间", "凌晨", "对比")) and len(clauses) >= 2:
                        items_s = [
                            {"label": _ka_semantic_trim(clauses[0], 10), "subtitle": ""},
                            {"label": _ka_semantic_trim(clauses[1], 10), "subtitle": ""},
                        ]
                    else:
                        mode_pick = "chips" if len(kws) >= 2 else "kinetic_text"
                        items_s = (
                            [{"label": k, "subtitle": ""} for k in kws[:3]]
                            if mode_pick == "chips"
                            else [{"label": st_txt, "subtitle": _ka_semantic_trim(sent_text, 18)}]
                        )
                elif mode_pick == "chips":
                    chip_words = kws[:3] if len(kws) >= 2 else [_ka_semantic_trim(cl, 8) for cl in clauses[:3] if cl]
                    items_s = [{"label": w, "subtitle": ""} for w in (chip_words or [st_txt])]
                else:
                    sub_read = _ka_semantic_trim(clauses[1] if len(clauses) > 1 else sent_text, 18)
                    items_s = [{"label": st_txt, "subtitle": sub_read}]
                    if len(clauses) > 1 and kws:
                        items_s.append({"label": kws[0], "subtitle": _ka_semantic_trim(sent_text, 18)})

                al_start = float(grp[0].get("start_sec", 0.0))
                al_end = float(grp[-1].get("end_sec", al_start))
                sent_d = max(2.0, al_end - al_start)
                full_kws = list(dict.fromkeys([*kws, st_txt, *([spec_title] if spec_title else [])]))
                unit_srcs.append({
                    "mode": mode_pick,
                    "on_screen_text": st_txt,
                    "items": items_s,
                    "duration_sec": max(5.5, sent_d + 1.8),
                    "keywords": full_kws,
                    "description": f"{sent_text} {' '.join(full_kws)}".strip(),
                    "clip_asset": valid_assets[si] if si < len(valid_assets) else None,
                    "bg_shift": si % 2 == 1,
                    "aligned_start_sec": round(al_start, 3),
                    "aligned_end_sec": round(al_end, 3),
                    "sentence_ids": [str(g.get("id")) for g in grp if g.get("id")],
                })
        else:
            src_secs = list(sections)
            while len(src_secs) < 4:
                base_s = dict(src_secs[len(src_secs) % max(1, len(sections))] if sections else {"mode": "kinetic_text", "on_screen_text": spec.get("title", "要点"), "duration_sec": 3.5})
                base_s["mode"] = modes_cycle[len(src_secs) % len(modes_cycle)]
                src_secs.append(base_s)
            for si, sec in enumerate(src_secs[:8]):
                s_ref = sentences[min(si, len(sentences) - 1)] if sentences else {}
                st_txt = _compact_code_title(sec.get("on_screen_text") or sec.get("name") or spec.get("title") or "", 10)
                sub_clean = _ka_semantic_trim(str(sec.get("subtitle") or s_ref.get("text") or spec_idea or ""), 18)
                sec_kws = list(dict.fromkeys([*(sec.get("keywords") or []), *(s_ref.get("keywords") or []), st_txt, *([spec_title] if spec_title else [])]))
                unit_srcs.append({
                    "mode": str(sec.get("mode") or modes_cycle[si % len(modes_cycle)]),
                    "on_screen_text": st_txt,
                    "items": sec.get("items") or [{"label": st_txt, "subtitle": sub_clean}],
                    "duration_sec": max(3.6, float(sec.get("duration_sec", 3.2)) + 1.2),
                    "keywords": sec_kws,
                    "description": f"{s_ref.get('text') or ''} {st_txt} {' '.join(sec_kws)}".strip(),
                    "clip_asset": sec.get("clip_asset") or (valid_assets[si] if si < len(valid_assets) else None),
                    "bg_shift": si % 2 == 1,
                })

        per_net = lambda u: max(0.0, float(u["duration_sec"]) - 0.80)
        tot_net = sum(per_net(u) for u in unit_srcs)
        if tot_net < locked_dur * 1.28:
            add_each = (locked_dur * 1.32 - tot_net) / max(1, len(unit_srcs))
            for u in unit_srcs:
                u["duration_sec"] = round(u["duration_sec"] + add_each, 2)

        # 纯代码制片默认锁定深色主题一致性（除非用户显式指定 warm_food/craft_paper 浅色语域），
        # 避免 style_05/style_12/style_18 等亮底风格强插亮白/米白卡片砸穿暗色叙事。
        explicit_light_reg = any(
            str(u.get("register") or "") in ("warm_food", "craft_paper")
            for u in unit_srcs
        ) or str((spec.get("register") or "")) in ("warm_food", "craft_paper")
        code_prefer_dark = False if eff_visual_preset else (not explicit_light_reg)
        pal_base = resolve_style_palette(
            eff_style, track=track, prefer_dark=code_prefer_dark, visual_preset=eff_visual_preset
        )
        batch_tasks: List[Tuple[Dict[str, Any], Path]] = []
        for si, u in enumerate(unit_srcs):
            fn = f"code_scene_{si+1:02d}.mp4"
            out_mp4 = scenes_dir / fn
            scene_cfg = dict(u)
            if eff_visual_preset and not scene_cfg.get("visual_preset"):
                scene_cfg["visual_preset"] = eff_visual_preset
            if code_prefer_dark and not scene_cfg.get("register"):
                scene_cfg["prefer_dark"] = True
            if (not eff_visual_preset) and u.get("bg_shift") and not scene_cfg.get("bg_hex"):
                if pal_base.get("is_light"):
                    scene_cfg["bg_hex"] = str(pal_base.get("grid_hex") or "#ECE6DC")
                else:
                    scene_cfg["bg_hex"] = "#162032" if str(pal_base.get("bg_hex", "")).lower().startswith("#0") else "#1E293B"
            batch_tasks.append((scene_cfg, out_mp4))
            tags_zh = [str(k).strip() for k in (u.get("keywords") or []) if str(k).strip()]
            desc_zh = str(u.get("description") or f"{u.get('on_screen_text', '')} {' '.join(tags_zh)}").strip()
            scene_meta[fn] = {
                "role": "b_roll",
                "source_is_code_scene": True,
                "semantic_tags": tags_zh,
                "scene_tags_zh": tags_zh,
                "description": desc_zh,
                "label_source": "code_scene",
                "scene_group": f"code_sec_{si+1:02d}",
                "aligned_start_sec": u.get("aligned_start_sec"),
                "aligned_end_sec": u.get("aligned_end_sec"),
                "sentence_ids": list(u.get("sentence_ids") or []),
                "sharpness_score": 85.0,
                "stability_score": 1.0,
            }
            visual_index_entries[fn] = {
                "description": desc_zh,
                "scene_tags_zh": tags_zh,
                "semantic_tags": tags_zh,
                "source_is_code_scene": True,
                "label_source": "code_scene",
                "aligned_start_sec": u.get("aligned_start_sec"),
                "aligned_end_sec": u.get("aligned_end_sec"),
                "sentence_ids": list(u.get("sentence_ids") or []),
            }

        batch_kw: Dict[str, Any] = {}
        if eff_visual_preset:
            batch_kw["visual_preset"] = eff_visual_preset
        if eff_visual_engine == "opuscar":
            batch_kw["visual_engine"] = "opuscar"
            if eff_opuscar_style:
                batch_kw["opuscar_style"] = eff_opuscar_style
            batch_kw["continuous_stage"] = True
            batch_kw["events_out"] = scenes_dir / "opuscar_events.json"
        render_spec_scenes_batch(
            batch_tasks,
            style_id=eff_style,
            track=track,
            backend=code_backend,
            prefer_dark=code_prefer_dark,
            **batch_kw,
        )

    write_json(scenes_dir / "scene_meta.json", scene_meta)
    visual_idx_p = pipeline_dir / "00_visual_index.json"
    write_json(
        visual_idx_p,
        {
            "clips": [
                {"filename": fn, **entry, "tags": entry.get("scene_tags_zh") or [], "source": "agent_code_scene"}
                for fn, entry in visual_index_entries.items()
            ]
        },
    )
    # 同步生成 00_contact_sheet.jpg + 00_inventory.json（带真实语义描述），确保通过 Step 4 B-roll 语义门禁
    contact_jpg = pipeline_dir / "00_contact_sheet.jpg"
    try:
        inv = inventory_directory(
            scenes_dir,
            track,
            contact_sheet_path=contact_jpg,
            visual_index_path=visual_idx_p,
        )
        for _clip in inv.get("clips") or []:
            _fn = Path(str(_clip.get("filename") or _clip.get("source_path") or "")).name
            _meta = scene_meta.get(_fn) or visual_index_entries.get(_fn) or {}
            _clip["source_is_code_scene"] = True
            if _meta.get("description") and not _clip.get("description"):
                _clip["description"] = _meta["description"]
            if _meta.get("scene_tags_zh") and not _clip.get("scene_tags_zh"):
                _clip["scene_tags_zh"] = _meta["scene_tags_zh"]
            if _meta.get("semantic_tags") and not _clip.get("semantic_tags"):
                _clip["semantic_tags"] = _meta["semantic_tags"]
            if _meta.get("aligned_start_sec") is not None and _clip.get("aligned_start_sec") is None:
                _clip["aligned_start_sec"] = _meta["aligned_start_sec"]
            if _meta.get("aligned_end_sec") is not None and _clip.get("aligned_end_sec") is None:
                _clip["aligned_end_sec"] = _meta["aligned_end_sec"]
            if _meta.get("sentence_ids") and not _clip.get("sentence_ids"):
                _clip["sentence_ids"] = list(_meta["sentence_ids"])
            _clip.setdefault("label_source", "code_scene")
        write_json(pipeline_dir / "00_inventory.json", inv)
        write_json(pipeline_dir / "00_shot_log.json", build_shot_log_dict(inv))
    except Exception:
        pass
    print(f"[code-video] 已批量渲染 {len(scene_meta)} 幕程序场景 ({code_backend}) -> {scenes_dir}")
    return scenes_dir


def _render_style_frames_artifact(
    pipeline_dir: Path,
    treatment: Dict[str, Any],
    *,
    stage_parent_dir: Optional[Path] = None,
    ratio: str = "9x16",
    font_mode: str = "sans",
    style_slug: Optional[str] = None,
    out_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """为无实拍模式生成 00_treatment.json + 00_导演构想单.md + 00_style_frames_3up.png 三帧实码预审产物。"""
    from director_treatment import render_style_frames, render_treatment_markdown
    from knowledge_animator import scaffold_opuscar_animation

    pdir = Path(pipeline_dir).resolve()
    pdir.mkdir(parents=True, exist_ok=True)
    tr_json_p = pdir / "00_treatment.json"
    tr_md_p = pdir / "00_导演构想单.md"
    write_json(tr_json_p, treatment)
    tr_md_p.write_text(render_treatment_markdown(treatment), encoding="utf-8")

    dim_map = {"16x9": "1920x1080", "9x16": "1080x1920", "1x1": "1080x1080", "3x4": "1080x1440"}
    size_str = dim_map.get(ratio, "1080x1920")
    s_root = Path(stage_parent_dir).resolve() if stage_parent_dir is not None else (pdir / "_opuscar_style_frames")
    scaffold = scaffold_opuscar_animation(
        s_root,
        treatment=treatment,
        ratio=ratio,
        font_mode=font_mode,
        style_slug=style_slug or str(treatment.get("style_slug") or "ink-wash"),
    )
    sf_png = pdir / "00_style_frames_3up.png"
    sf_res = render_style_frames(s_root, treatment, sf_png, page="opuscar_stage.html", size=size_str)

    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        for fp in (tr_json_p, tr_md_p, sf_png):
            if fp.is_file():
                shutil.copy2(fp, od / fp.name)

    return {
        "ok": bool(sf_res.get("ok")),
        "treatment_json": str(tr_json_p),
        "treatment_md": str(tr_md_p),
        "style_frames_3up": str(sf_png),
        "style_frames": sf_res,
        "scaffold": scaffold,
    }


def _run_code_video_branch(
    pipeline_dir: Path,
    track: str,
    script_p: Optional[Path],
    code_spec_p: Optional[Path],
    code_html_p: Optional[Path],
    code_backend: str,
    active_style_id: Optional[str],
    bgm_p: Optional[Path],
    pause_sec: Optional[float],
    account_profile: Optional[Dict[str, Any]],
    whitelist_path: Optional[Path],
    store_anchor: Optional[str],
    dialect: str = "mandarin",
    whisper_model: Optional[str] = None,
    visual_preset: Optional[str] = None,
    audio_palette: Optional[str] = None,
    visual_engine: str = "legacy",
    opuscar_style: Optional[str] = None,
    style_frames_only: bool = False,
    creative_brief: Optional[Dict[str, Any]] = None,
    out_dir: Optional[Path] = None,
) -> Optional[Path]:
    """入口 3 纯代码制片工作流：可选导演构想与三帧预审 -> 00_code_spec 规约 -> 音轨先锁 -> 比例对齐与校验 -> 单浏览器批量渲染分场。"""
    eff_style = active_style_id or default_style_id(track)
    eff_visual_preset = normalize_opus_style(visual_preset) or (str(visual_preset).strip() if visual_preset else None)
    eff_opuscar_style = str(opuscar_style or "").strip() or None
    eff_visual_engine = str(visual_engine or "legacy").strip().lower()
    if eff_visual_engine not in ("legacy", "opuscar"):
        eff_visual_engine = "legacy"

    seed_items: List[Dict[str, Any]] = []
    if script_p and script_p.exists():
        raw_scr = read_json(script_p)
        seed_items = raw_scr.get("sentences") or raw_scr.get("segments") or [] if isinstance(raw_scr, dict) else list(raw_scr)

    # 0. Opuscar 引擎前置：先产出 8 要素 00_treatment.json 与大白话 00_导演构想单.md（支持 --style-frames-only 预审退出）
    treatment_path: Optional[Path] = None
    if eff_visual_engine == "opuscar":
        from director_treatment import build_treatment
        from opuscar_bridge import recommend_styles

        tr_topic = str(
            (creative_brief or {}).get("topic")
            or store_anchor
            or (seed_items[0].get("show") or seed_items[0].get("text") if seed_items else "")
            or "纯代码视觉拆解"
        ).strip()
        if code_spec_p and code_spec_p.exists():
            try:
                _pre_spec = read_json(code_spec_p)
                if _pre_spec.get("title"):
                    tr_topic = str(_pre_spec["title"]).strip()
                if not eff_opuscar_style and _pre_spec.get("opuscar_style"):
                    eff_opuscar_style = str(_pre_spec["opuscar_style"]).strip()
            except Exception:
                pass
        if not eff_opuscar_style:
            recs = recommend_styles(topic=tr_topic, tone=str((creative_brief or {}).get("tone") or ""), limit=1)
            eff_opuscar_style = str(recs[0]["slug"]) if recs else "blueprint"

        tr_segs = [
            {"id": str(it.get("id") or f"seg_{i+1:02d}"), "text": str(it.get("show") or it.get("text") or "").strip()}
            for i, it in enumerate(seed_items)
            if str(it.get("show") or it.get("text") or "").strip()
        ]
        tr_doc = build_treatment(
            topic=tr_topic,
            script_segments=tr_segs or None,
            style_slug=eff_opuscar_style,
            brief=creative_brief,
            out_dir=pipeline_dir,
        )
        treatment_path = pipeline_dir / "00_treatment.json"
        if style_frames_only:
            _render_style_frames_artifact(
                pipeline_dir,
                tr_doc,
                ratio="9x16",
                style_slug=eff_opuscar_style,
                out_dir=out_dir,
            )
            return None

    # 1. 准备初始 00_code_spec.json（如果传入 --code-spec 则保留用户全部自定义顶层字段）
    spec_out = pipeline_dir / "00_code_spec.json"
    user_custom_sections = False
    user_extra_fields: Dict[str, Any] = {}
    opuscar_spec_kw: Dict[str, Any] = (
        {
            "visual_engine": "opuscar",
            "opuscar_style": eff_opuscar_style,
            "treatment": treatment_path,
        }
        if eff_visual_engine == "opuscar"
        else {}
    )
    if code_spec_p and code_spec_p.exists():
        spec = read_json(code_spec_p)
        if not eff_visual_preset and spec.get("visual_preset"):
            eff_visual_preset = normalize_opus_style(spec.get("visual_preset")) or str(spec.get("visual_preset")).strip()
        if eff_visual_preset:
            spec["visual_preset"] = eff_visual_preset
        if eff_visual_engine == "opuscar":
            spec["visual_engine"] = "opuscar"
            if eff_opuscar_style:
                spec["opuscar_style"] = eff_opuscar_style
        user_custom_sections = bool(spec.get("sections"))
        known_spec_keys = {
            "version", "title", "one_idea", "format", "style_id", "visual_preset", "track", "palette",
            "sections", "exact_copy", "facts", "assets", "risks", "must_haves",
        }
        user_extra_fields = {k: v for k, v in spec.items() if k not in known_spec_keys}
        spec["_user_custom_sections"] = user_custom_sections
        write_json(spec_out, spec)
        if not (pipeline_dir / "SPEC.md").is_file() or not (pipeline_dir / "STRUCTURE.md").is_file():
            fmt = spec.get("format") or {}
            init_code_spec(
                title=str(spec.get("title") or store_anchor or "核心拆解"),
                one_idea=str(spec.get("one_idea") or "一句看懂核心对比真相"),
                out_dir=pipeline_dir,
                duration_sec=float(fmt.get("target_duration_sec", 15.0)),
                width=int(fmt.get("width", CANVAS_WIDTH)),
                height=int(fmt.get("height", CANVAS_HEIGHT)),
                fps=int(fmt.get("fps", DEFAULT_FPS)),
                style_id=str(spec.get("style_id") or eff_style),
                track=str(spec.get("track") or track),
                sections=spec.get("sections"),
                exact_copy=spec.get("exact_copy"),
                facts=spec.get("facts"),
                asset_paths=[Path(a["path"]) for a in spec.get("assets", []) if a.get("path")],
                risks=spec.get("risks"),
                must_haves=spec.get("must_haves"),
                visual_preset=eff_visual_preset,
                **opuscar_spec_kw,
            )
    else:
        t_seed = extract_scene_clause(store_anchor or (seed_items[0].get("show") or seed_items[0].get("text") if seed_items else "重点拆解"), max_chars=12) or "重点拆解"
        idea_parts = [str(it.get("show") or it.get("text") or "").strip() for it in seed_items[:2] if str(it.get("show") or it.get("text") or "").strip()]
        one_idea = " ".join(idea_parts)[:42] if idea_parts else f"{t_seed}核心原理与实测对比"
        copy_seed = build_clean_exact_copy(
            [str(it.get("show") or it.get("text") or "") for it in seed_items if str(it.get("show") or it.get("text") or "").strip()],
            title=t_seed,
            max_chars=12,
            max_items=6,
        )
        init_code_spec(
            title=t_seed,
            one_idea=one_idea,
            out_dir=pipeline_dir,
            duration_sec=15.0,
            style_id=eff_style,
            track=track,
            exact_copy=copy_seed,
            visual_preset=eff_visual_preset,
            **opuscar_spec_kw,
        )
        spec = read_json(spec_out)

    # 2. 先音后画：无 01_manifest 直接触发 TTS + WordBoundary 与 Step 3 音轨锁
    run_step2(
        pipeline_dir,
        track=track,
        script_json_path=script_p,
        force_tts=True,
        whisper_model=whisper_model,
        whitelist_path=whitelist_path,
        dialect=dialect,
        store_anchor=store_anchor,
    )
    record_milestone(pipeline_dir, "stop1_script", "Code2Video 脚本转写与语音对齐完成")
    run_step3(
        pipeline_dir,
        track=track,
        bgm_path=bgm_p,
        pause_sec=pause_sec,
        account_profile=account_profile,
        audio_palette=audio_palette,
    )
    record_milestone(pipeline_dir, "stop2_blind_audio", "Code2Video 音轨节拍与边界锁定完成")

    # 3. 用真实锁定音长校正并强校验 00_code_spec.json
    ae = read_json(pipeline_dir / "03_audio_events.json")
    locked_dur = max(3.0, float(ae.get("total_duration_sec", ae.get("locked_duration_sec", 12.0))))
    ae_sents = list(ae.get("sentences") or [])

    if not user_custom_sections and ae_sents:
        build_code_video_spec(
            title=str(spec.get("title") or "核心拆解"),
            one_idea=str(spec.get("one_idea") or "一句话看清核心事实"),
            out_dir=pipeline_dir,
            sentences=ae_sents,
            duration_sec=locked_dur,
            width=int((spec.get("format") or {}).get("width", CANVAS_WIDTH)),
            height=int((spec.get("format") or {}).get("height", CANVAS_HEIGHT)),
            fps=int((spec.get("format") or {}).get("fps", DEFAULT_FPS)),
            style_id=str(spec.get("style_id") or eff_style),
            track=str(spec.get("track") or track),
            facts=spec.get("facts"),
            asset_paths=[Path(a["path"]) for a in spec.get("assets", []) if a.get("path")],
            visual_preset=eff_visual_preset,
            **opuscar_spec_kw,
        )
        spec = read_json(spec_out)
    else:
        sections = spec.get("sections") or []
        if sections:
            raw_sum = sum(max(0.5, float(s.get("duration_sec", 1.0))) for s in sections)
            scale = locked_dur / max(0.5, raw_sum)
            cur_t = 0.0
            for si, sec in enumerate(sections):
                if si == len(sections) - 1:
                    sd = round(max(1.5, locked_dur - cur_t), 3)
                else:
                    sd = round(max(1.5, float(sec.get("duration_sec", 2.0)) * scale), 3)
                sec["start_sec"] = round(cur_t, 3)
                sec["end_sec"] = round(cur_t + sd, 3)
                sec["duration_sec"] = sd
                sec["hold_sec"] = sd
                cur_t += sd

        spec.setdefault("format", {})
        spec["format"]["target_duration_sec"] = round(locked_dur, 3)
        spec["format"]["frame_count"] = int(round(locked_dur * int(spec["format"].get("fps", DEFAULT_FPS))))
        init_code_spec(
            title=str(spec.get("title") or "核心拆解"),
            one_idea=str(spec.get("one_idea") or "一句话看清核心事实"),
            out_dir=pipeline_dir,
            duration_sec=locked_dur,
            width=int(spec["format"].get("width", CANVAS_WIDTH)),
            height=int(spec["format"].get("height", CANVAS_HEIGHT)),
            fps=int(spec["format"].get("fps", DEFAULT_FPS)),
            style_id=str(spec.get("style_id") or eff_style),
            track=str(spec.get("track") or track),
            sections=sections,
            exact_copy=spec.get("exact_copy"),
            facts=spec.get("facts"),
            asset_paths=[Path(a["path"]) for a in spec.get("assets", []) if a.get("path")],
            risks=spec.get("risks"),
            must_haves=spec.get("must_haves"),
            visual_preset=eff_visual_preset,
            **opuscar_spec_kw,
        )
        spec = read_json(spec_out)
    if user_extra_fields or user_custom_sections or (code_html_p and code_html_p.exists()):
        for k_ex, v_ex in user_extra_fields.items():
            spec.setdefault(k_ex, v_ex)
        if user_custom_sections:
            spec["_user_custom_sections"] = True
        if code_html_p and code_html_p.exists():
            spec["code_html_path"] = str(code_html_p.resolve())
        write_json(spec_out, spec)
    val = validate_code_spec(spec)
    if not val.get("passed"):
        raise RuntimeError(f"00_code_spec 校验失败，已阻断渲染: {'; '.join(val.get('errors', []))}")

    return _render_code_scenes_from_spec(
        pipeline_dir=pipeline_dir,
        track=track,
        active_style_id=eff_style,
        code_html_p=code_html_p,
        code_backend=code_backend,
        visual_preset=eff_visual_preset,
        visual_engine=eff_visual_engine,
        opuscar_style=eff_opuscar_style,
    )


def _ensure_polish_package(pipeline_dir: Path) -> Optional[Path]:
    """把「文案整理」变成流程的一步：ASR 只给逐字稿，上屏前必须由 Agent 整理一遍。

    2026-11-24 实测（19 条真实口播）：SenseVoice 转出 96 句，能直接用的只有 20 出头，
    其余是同一句的四个重拍版本、`用钱`、`点讲`、`系咪` 这类碎片，还有现场口令 `三二一组`。
    把这种东西摊在确认单上，等于让用户替我收拾残局。
    """
    final_p = pipeline_dir / "02c_script_final.json"
    if final_p.is_file():
        return None
    script = SCRIPTS_DIR / "script_polish.py"
    if not script.is_file():
        print(f"[polish] [WARN] 找不到 {script}，跳过文案整理")
        return None
    try:
        res = subprocess.run([sys.executable, str(script), "--pipeline-dir", str(pipeline_dir), "--tasks"],
                             capture_output=True, text=True)
    except Exception as exc:
        print(f"[polish] [WARN] 生成文案整理清单失败：{exc}")
        return None
    for line in (res.stdout or "").splitlines():
        if line.startswith("[polish]"):
            print(line)
    tasks = pipeline_dir / "02b_polish_tasks.json"
    if res.returncode == 0 and tasks.is_file():
        print("[polish] 下一步：Agent 按 02b_polish_tasks.json 里的规则整理一遍，"
              "判定写 02b_polish_labels.json，再跑 script_polish.py --apply --pipeline-dir <该目录>")
        print("[polish] 没整理之前，确认单列出来的就是 ASR 逐字稿（含口癖与重拍版本）")
        return tasks
    return None


def _ensure_vision_package(raw_dir: Path, pipeline_dir: Path) -> Optional[Path]:
    """把「抽密帧 → 交大模型判画面」变成流水线的一步，而不是靠人记得手动跑。

    2026-11-24 的实测教训：这条链的代码全通，但
      * SKILL.md 里一个字没写；
      * `run_pipeline` 从不发起它，只在盘点时打一行「请手动跑 tag_frames」；
      * 没判定也没任何门禁拦。
    换台机器、换个 Agent，这一步就等于不存在。所以这里做成幂等的一步：
    没判定且没任务包时，自己把帧抽出来、拼好判定拼版图，然后把活交给 Agent。

    不在这里调任何模型（也严禁用本地分类器冒充）：只准备材料。
    """
    for sub in (pipeline_dir / "vision", pipeline_dir):
        if (sub / "00_vision_labels.json").is_file():
            print(f"[vision] 已有 Agent 画面判定 -> {sub / '00_vision_labels.json'}")
            return None
    for sub in (pipeline_dir / "vision", pipeline_dir):
        if (sub / "00_vision_tasks.json").is_file():
            print(f"[vision] 任务包已在，等你/Agent 判定 -> {sub / '00_vision_tasks.json'}")
            return None

    script = SCRIPTS_DIR / "tag_frames.py"
    if not script.is_file():
        print(f"[vision] [WARN] 找不到 {script}，跳过抽帧")
        return None
    out_dir = pipeline_dir / "vision"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, str(script),
        "--input-dir", str(raw_dir),
        "--out", str(out_dir),
        "--engine", "agent",
        "--frames-per-clip", "4",
        "--exclude-dirs", "口播,音频,声音",
    ]
    print("[vision] 没判定过画面：现在抽密帧 + 拼判定拼版图（交给大模型看，本地不猜）")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:
        print(f"[vision] [WARN] 抽帧失败：{exc}")
        return None
    for line in (res.stdout or "").splitlines():
        if line.startswith("[tag-frames]"):
            print("[vision] " + line[len("[tag-frames] "):])
    if res.returncode != 0:
        print(f"[vision] [WARN] 抽帧退出码 {res.returncode}：{(res.stderr or '')[-400:]}")
        return None
    tasks = out_dir / "00_vision_tasks.json"
    if tasks.is_file():
        print("[vision] 下一步是「大模型看画面」：把 grids/ 里的拼版图逐张看图，"
              "按格子编号写 00_vision_labels.json，再跑 tag_frames.py --apply --out <该目录>")
        print("[vision] 没判定之前，配镜会明确标成『无画面依据』，不会假装看见过")
        return tasks
    return None


def _discover_agent_visual_index(pipeline_dir: Path) -> Optional[Path]:
    """找回 Agent（大模型）逐帧判过的画面语义，交给盘点当 visual index 用。

    为什么需要这一步：视觉识别的硬规定是「抽密帧 + 多模态走 Agent，严禁本地冒充」。
    但 `tag_frames --apply` 只写 `00_frame_semantics.json` 与《素材说明》草稿，
    而盘点只认 `--visual-index 00_visual_index.json` 和素材目录里的《素材说明》——
    `00_frame_semantics.json` 全仓没有消费者。不接这一根线，Agent 判完也白判，配镜还是按文件名盲配。

    顺序：有 labels 就先 merge（幂等），再从 semantics 生成 visual index；
    没有任何判定就返回 None，让下游按「无画面依据」处理，而不是假装看见过画面。
    """
    try:
        import vision_agent as VA
    except Exception as exc:  # 依赖缺失不该让主链挂掉，但要高声说出来
        print(f"[pipeline] [WARN] 画面判定模块不可用，跳过视觉索引：{exc}")
        return None
    for sub in (pipeline_dir, pipeline_dir / "vision"):
        if not sub.is_dir():
            continue
        labels_p = sub / VA.LABELS_NAME
        sem_p = sub / VA.SEMANTICS_NAME
        if labels_p.is_file():
            rep = VA.merge_labels(sub)
            print(f"[pipeline] 已并入 Agent 画面判定 {rep['clips']}/{rep['total']} 段"
                  + (f"，还有 {len(rep['missing'])} 段没判" if rep.get("missing") else ""))
        if not sem_p.is_file():
            continue
        dst = pipeline_dir / "00_visual_index.json"
        vi = VA.write_visual_index(sub, dest=dst)
        if vi:
            print(f"[pipeline] 画面语义索引 -> {vi}")
            return vi
    existing_vi = pipeline_dir / "00_visual_index.json"
    if existing_vi.is_file():
        print(f"[pipeline] 复用已有画面语义索引 -> {existing_vi}")
        return existing_vi
    print("[pipeline] 提示：没有 Agent 画面判定（没抽帧或没判），配镜会按『无画面依据』标出来")
    return None


def _record_cli_style_choices(
    pipeline_dir: Path,
    style_id: Optional[str],
    subtitle_template: Optional[str],
    lut_name: Optional[str],
) -> None:
    """用户自己在命令行点名换了字幕模板/调色，算用户同意，记进豁免，别被风格锁误判。

    「未经用户同意不得偏离风格」不等于「用户明确指定了也不许用」——命令行显式传参就是用户
    自己的决定。这里只是把它落成一条留痕，避免风格锁把用户的主动选择当成 Agent 擅自改动。
    """
    if not style_id:
        return
    try:
        from style_lock import write_waiver
        entry = load_style_spectrum_entry(style_id) or {}
        fields: List[str] = []
        reasons: List[str] = []
        if subtitle_template and subtitle_template != style_id:
            fields.append("subtitles.template_id")
            reasons.append(f"用户命令行指定 --subtitle-template {subtitle_template}")
        lut_expect = str((entry.get("color_and_lut") or {}).get("lut_file") or f"{style_id}.cube")
        if lut_name and Path(str(lut_name)).name != lut_expect:
            fields.append("applied.color_and_lut")
            reasons.append(f"用户命令行指定 --lut {lut_name}")
        if fields:
            write_waiver(pipeline_dir, style_id, fields, "；".join(reasons), approved_by="用户（命令行显式指定）")
            print(f"[pipeline] 已记录用户命令行显式指定：{'；'.join(reasons)}")
    except Exception as exc:
        print(f"[pipeline] [WARN] 命令行风格选择未记录为豁免：{exc}")


CREATIVE_MODES: Tuple[str, ...] = ("editorial", "replica")
PIPELINE_PRESETS: Tuple[str, ...] = ("quick", "editorial", "replica")


def _persist_applied_creative_mode(pipeline_dir: Path, creative_mode: str) -> None:
    """将当前 creative_mode 持久化写入 style_spectrum_applied.json，供下游 QA 与进度卡读取。"""
    applied_p = pipeline_dir / "style_spectrum_applied.json"
    if not applied_p.is_file():
        return
    eff_mode = "replica" if str(creative_mode or "editorial").strip().lower() == "replica" else "editorial"
    try:
        applied_obj = read_json(applied_p)
    except Exception:
        return
    if isinstance(applied_obj, dict) and applied_obj.get("creative_mode") != eff_mode:
        applied_obj["creative_mode"] = eff_mode
        write_json(applied_p, applied_obj)


def _audit_style_lock_compat(
    audit_fn: Callable[..., Dict[str, Any]],
    pipeline_dir: Path,
    creative_mode: str = "editorial",
) -> Dict[str, Any]:
    """通过签名探测安全透传 creative_mode，兼容新旧 style_lock.audit_pipeline。"""
    try:
        sig = inspect.signature(audit_fn)
        params = sig.parameters
        accepts_creative_mode = (
            "creative_mode" in params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
    except (TypeError, ValueError):
        accepts_creative_mode = False
    if accepts_creative_mode:
        return audit_fn(pipeline_dir, creative_mode=creative_mode)
    return audit_fn(pipeline_dir)


def _enforce_style_lock(
    pipeline_dir: Path,
    allow_deviation: bool = False,
    creative_mode: str = "editorial",
) -> None:
    """出片前最后一道闸：按创作模式（editorial 视觉 Design Tokens / replica 1:1 全硬锁）校验风格锁。

    用户实测过「Agent 会默认改风格的标准」——放大字号、换颜色、加转场、动 B-roll 比例，
    而且不说。这里在渲染前把「库里写的」和「管线里实际在用的」对撞一次，
    不一致就停下，把差异原样打印出来，让人先做决定，而不是先出一版片子再说。
    """
    from style_lock import audit_pipeline, render_report

    eff_mode = "replica" if str(creative_mode or "editorial").strip().lower() == "replica" else "editorial"
    rep = _audit_style_lock_compat(audit_pipeline, pipeline_dir, creative_mode=eff_mode)
    if rep.get("ok"):
        return
    print("\n" + render_report(rep))
    if allow_deviation:
        print("[GATE] 已按 --allow-style-deviation 放行；这一片不是 100% 套用风格，交付时必须说明。")
        return
    print("[GATE] 风格锁门禁已生效：改回库里的值，或先问用户；用户同意后再执行")
    print("       python3 scripts/style_lock.py --pipeline-dir <项目>/pipeline --waive <字段> --reason \"用户原话\"")
    print("       若确认要带着偏离出片，加 --allow-style-deviation，并在交付说明里写清改了哪几项。")
    sys.exit(3)


def _v6_style_active(
    style_id: Optional[str],
    v6_director: bool = False,
    no_v6_director: bool = False,
    director_plan: Optional[str] = None,
) -> bool:
    """判断本次运行是否启用 V6/V7 导演与动态花字：style_02 默认启用，其他受支持风格需显式开启。"""
    if no_v6_director:
        return False
    sid = str(style_id or "").strip()
    if sid == "style_02":
        return True
    if not (v6_director or director_plan):
        return False
    from kinetic_choreographer import DIRECTOR_ENABLED_STYLES

    return sid in DIRECTOR_ENABLED_STYLES


def _v6_director_enabled(pipeline_dir: Path, v6_director: bool, style_id: Optional[str] = None) -> bool:
    """V6 是否接管画面：显式开启、已落盘非原生模式导演总谱，或 style_02 的动态舞台已开启。"""
    if v6_director:
        return True
    dp_p = pipeline_dir / "03b_director_plan.json"
    if dp_p.is_file():
        if style_id is None or style_id == "style_02":
            return True
        try:
            if not bool(read_json(dp_p).get("native_style_mode")):
                return True
        except (OSError, ValueError):
            return True
    if style_id is not None and style_id != "style_02":
        return False
    pkg_path = pipeline_dir / "06_packaging.json"
    if not pkg_path.is_file():
        return False
    try:
        return bool((read_json(pkg_path).get("kinetic_stage") or {}).get("enabled"))
    except (OSError, ValueError):
        return False


def _prepare_v6_director(
    pipeline_dir: Path,
    style_id: Optional[str],
    director_plan_path: Optional[str],
    director_review_pause: bool,
    keep_edl: bool,
) -> Optional[Dict[str, Any]]:
    """V6 前置：构图画像 → 导演任务包 → 外部总谱校验或离线总谱。暂停时返回停止载荷。"""
    import composition_profile
    import director_plan

    pipeline_dir = Path(pipeline_dir)
    if (pipeline_dir / "01_manifest.json").is_file():
        composition_profile.build_composition_profile(pipeline_dir, overwrite=False)
    director_plan.build_director_tasks(pipeline_dir, style_id=style_id or "style_02")
    tasks_path = pipeline_dir / director_plan.TASKS_FILENAME
    plan_path = pipeline_dir / director_plan.PLAN_FILENAME
    audio = read_json(pipeline_dir / "03_audio_events.json")
    profile_path = pipeline_dir / composition_profile.PROFILE_FILENAME
    profile = read_json(profile_path) if profile_path.is_file() else None

    inventory = director_plan._optional_document(pipeline_dir, director_plan._INVENTORY_FILENAME)
    visual_index = director_plan._optional_document(pipeline_dir, "00_visual_index.json")
    valid_broll = {
        n
        for item in director_plan._broll_pool(inventory, visual_index)
        for n in (item.get("filename"), director_plan._media_name(item.get("filename"))) if n
    } or None

    if director_plan_path:
        try:
            raw = read_json(Path(director_plan_path))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"外部导演总谱 {director_plan_path} 读取失败：{exc}") from exc
        if director_plan.is_compact_director_plan(raw):
            try:
                expanded = director_plan.expand_compact_director_plan(
                    raw,
                    audio,
                    style_id=style_id or raw.get("style_id") or "style_02",
                    composition_profile=profile,
                    inventory=inventory,
                    visual_index=visual_index,
                    pipeline_dir=pipeline_dir,
                    valid_broll_names=valid_broll,
                )
            except ValueError as exc:
                raise RuntimeError(f"外部紧凑导演总谱 {director_plan_path} 展开校验失败，已停止出片：{exc}") from exc
            write_json(plan_path, expanded)
            print(f"[pipeline] 已展开校验并落盘紧凑导演总谱 -> {plan_path}")
            return {
                "source": expanded.get("source"),
                "plan_path": str(plan_path),
                "native_style_mode": bool(expanded.get("native_style_mode")),
            }
        checked = director_plan.validate_director_plan(
            raw, audio, profile,
            valid_broll_names=valid_broll,
        )
        if not checked["ok"]:
            raise RuntimeError(
                f"外部导演总谱 {director_plan_path} 校验失败，已停止出片：" + "；".join(checked["errors"])
            )
        write_json(plan_path, checked["sanitized_plan"])
        for warning in checked["warnings"]:
            print(f"[pipeline] [WARN] {warning}")
        print(f"[pipeline] 已校验并落盘外部导演总谱 -> {plan_path}")
        return {
            "source": checked["sanitized_plan"].get("source"),
            "plan_path": str(plan_path),
            "native_style_mode": bool(checked["sanitized_plan"].get("native_style_mode")),
        }

    if director_review_pause:
        print(f"[pipeline] V6 导演审稿暂停：构图与任务包已生成，请编写总谱后重跑 -> {tasks_path}")
        return {"paused_for_director": True, "tasks_path": str(tasks_path)}

    valid = director_plan.load_or_build_director_plan(
        pipeline_dir, style_id or "style_02", generate_fallback=False,
    )
    if valid is not None:
        print(f"[pipeline] 复用已有导演总谱 -> {plan_path}")
        return {
            "source": valid.get("source"),
            "plan_path": str(plan_path),
            "native_style_mode": bool(valid.get("native_style_mode")),
        }
    if keep_edl and plan_path.is_file():
        print(f"[pipeline] [WARN] --keep-edl 下保留已有 {plan_path.name}，不推翻重构")
        return {"source": None, "plan_path": str(plan_path), "native_style_mode": bool((style_id or "style_02") != "style_02")}

    generated = director_plan.generate_deterministic_director_plan(
        audio, style_id or "style_02", inventory, profile, visual_index,
        pipeline_dir=pipeline_dir,
    )
    checked = director_plan.validate_director_plan(generated, audio, profile, valid_broll_names=valid_broll)
    if not checked["ok"]:
        raise RuntimeError("离线导演总谱校验失败：" + "；".join(checked["errors"]))
    write_json(plan_path, checked["sanitized_plan"])
    print(f"[pipeline] 已生成离线导演总谱 -> {plan_path}")
    return {
        "source": checked["sanitized_plan"].get("source"),
        "plan_path": str(plan_path),
        "native_style_mode": bool(checked["sanitized_plan"].get("native_style_mode")),
    }


def _render_and_verify_only(
    pipeline_dir: Path,
    track: str,
    benchmark: Optional[Path],
    simulate_jy_fail: bool,
    simulate_hf_fail: bool,
    dialect: str,
    store_anchor: Optional[str],
    require_lock: bool,
    strict_asr: bool,
    hook_variants: int,
    ws: Optional[Dict[str, Any]],
    export_mode: str = "auto",
    sync_window: Optional[List[float]] = None,
    style_id: Optional[str] = None,
    v6_director: bool = False,
    v6_disabled: bool = False,
    include_jianying_native: bool = False,
    non_interactive: bool = False,
    code_redraw_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    if require_lock:
        code, msg, _ = verify_lock(pipeline_dir)
        if code != 0:
            raise RuntimeError(f"哈希锁校验失败，阻断正式渲染：{msg}")

    final_mp4 = render_mp4(pipeline_dir, preview=False)
    if hook_variants > 1:
        _generate_hook_variants(pipeline_dir, hook_variants)
    generate_action_strips(final_mp4, pipeline_dir / "04_edl.json", pipeline_dir / "10_action_strips.jpg")
    _audit_preview = generate_multimodal_audit_preview(final_mp4, pipeline_dir / "10_audit_preview.mp4")
    write_multimodal_audit_checklist(pipeline_dir, _audit_preview)

    code_spec_p = pipeline_dir / "00_code_spec.json"
    code_ev: Optional[Dict[str, Any]] = None
    if code_spec_p.is_file():
        code_spec_doc = read_json(code_spec_p)
        code_ev = verify_code_video_evidence(pipeline_dir, code_spec_doc, final_mp4)
        if not code_ev.get("sample_checks_passed") and code_redraw_cb is not None:
            print(
                f"[code-video] [RETRY] 像素取证未通过（{code_ev.get('failed_checks')}），触发 1 轮重绘闭环..."
            )
            try:
                code_redraw_cb(code_ev)
                final_mp4 = render_mp4(pipeline_dir, preview=False)
                generate_action_strips(final_mp4, pipeline_dir / "04_edl.json", pipeline_dir / "10_action_strips.jpg")
                _audit_preview = generate_multimodal_audit_preview(final_mp4, pipeline_dir / "10_audit_preview.mp4")
                write_multimodal_audit_checklist(pipeline_dir, _audit_preview)
                code_spec_doc = read_json(code_spec_p)
                code_ev = verify_code_video_evidence(pipeline_dir, code_spec_doc, final_mp4)
                code_ev["redraw_attempted"] = True
                write_json(pipeline_dir / "10_code_verify_evidence.json", code_ev)
            except Exception as _redraw_exc:
                print(f"[code-video] [WARN] 重绘闭环异常: {_redraw_exc}")

    targets, _ = export_selection(export_mode)
    jy_status = (export_jianying_draft(pipeline_dir, simulate_failure=simulate_jy_fail)
                 if "jianying" in targets else {"status": "not_requested"})
    hf_status = (export_hyperframes_draft(pipeline_dir, simulate_failure=simulate_hf_fail, prepared_segments=True)
                 if "hyperframes" in targets else {"status": "not_requested"})

    v6_on = False if v6_disabled else _v6_director_enabled(pipeline_dir, v6_director, style_id)
    native_status: Optional[Dict[str, Any]] = None
    if (v6_on or include_jianying_native) and "jianying" in targets and not simulate_jy_fail:
        try:
            from export_jianying_native import export_native_draft

            native_status = export_native_draft(pipeline_dir)
        except Exception as exc:  # noqa: BLE001 - 原生草稿失败不得阻断出片
            print(f"[pipeline] [WARN] 剪映原生草稿导出失败（{exc}）")
            native_status = {"status": "failed", "error": str(exc)}

    record_stop_once(
        pipeline_dir,
        "stop3_final",
        "成片渲染与导出完成，进入质检与终验复核",
        rehearsal=non_interactive,
    )
    qa_report = inspect_video(
        pipeline_dir,
        video_path=final_mp4,
        benchmark_path=benchmark,
        dialect=dialect,
        store_anchor=store_anchor,
        strict_asr=strict_asr,
        export_mode=export_mode,
        sync_window=sync_window,
    )
    if code_spec_p.is_file():
        generate_verify_template(
            pipeline_dir,
            spec_path=code_spec_p,
            video_path=final_mp4,
            evidence=code_ev,
        )
    decisions_md = write_decisions_made(pipeline_dir, track)
    write_review_player_html(pipeline_dir)
    delivery_md = write_delivery_summary(pipeline_dir, ws or {}, track, qa_report)

    result: Dict[str, Any] = {
        "final_mp4": str(final_mp4),
        "jianying": jy_status,
        "hyperframes": hf_status,
        "qa_report": qa_report,
        "decisions_made_md": str(decisions_md),
        "delivery_summary_md": str(delivery_md),
    }
    if native_status is not None:
        result["jianying_native"] = native_status

    # V6：审美审片在成片之后补跑，失败只记状态，绝不污染主交付。
    has_edit_docs = (pipeline_dir / "03b_director_plan.json").is_file() or (pipeline_dir / "06_packaging.json").is_file()
    if v6_on and has_edit_docs:
        try:
            import aesthetic_critic

            aesthetic_critic.build_aesthetic_review_package(pipeline_dir)
            result["aesthetic_review"] = aesthetic_critic.evaluate_review_heuristics(pipeline_dir)
        except Exception as exc:  # noqa: BLE001 - 审片失败不得阻断出片
            print(f"[pipeline] [WARN] 审美审片未完成（{exc}）")
            result["aesthetic_review"] = {"status": "failed", "error": str(exc)}
    return result


_OPUSCAR_CARD_PIP_MODES = frozenset({
    "concept_diagram_pip",
    "dark_typewriter_card_pip",
    "opuscar_overlay_card",
    "frameless_material_card",
})
_OPUSCAR_CARD_ELEMENT_KINDS = frozenset({
    "kinetic_callout",
    "quote_citation_card",
    "card_overlay",
    "callout_card",
    "opuscar_overlay_card",
    "frameless_material_card",
    "section_card",
    "stat_card",
})


def resolve_effective_card_renderer(
    card_renderer: Optional[str],
    *,
    creative_mode: str = "editorial",
    style_id: Optional[str] = None,
    opuscar_style: Optional[str] = None,
) -> Dict[str, Any]:
    """解析实拍无框物理材质卡片渲染策略，严守 replica 与 style_01、style_02、style_03、style_17 黄金风格零侵扰红线。"""
    from motion_html_renderer import (
        DEFAULT_STYLE_OPUS_MAP,
        PRESERVED_LEGACY_STYLES,
        normalize_opuscar_material,
    )

    raw_cr = str(card_renderer or "legacy").strip().lower()
    cmode = "replica" if str(creative_mode or "editorial").strip().lower() == "replica" else "editorial"
    sid = str(style_id or "").strip()

    if raw_cr != "opuscar":
        return {"enabled": False, "renderer": "legacy", "material": None, "reason": "default_legacy"}
    if cmode == "replica":
        return {"enabled": False, "renderer": "legacy", "material": None, "reason": "replica_mode_protected"}
    if sid in PRESERVED_LEGACY_STYLES:
        return {"enabled": False, "renderer": "legacy", "material": None, "reason": f"legacy_gold_style_protected:{sid}"}

    mat_id: Optional[str] = None
    if opuscar_style:
        mat_id = normalize_opuscar_material(opuscar_style)
        if not mat_id:
            try:
                from opuscar_bridge import resolve_style_contract

                mat_id = str(resolve_style_contract(opuscar_style).get("builtin_compositor") or "")
            except Exception:
                mat_id = None
    if not mat_id and sid and sid in DEFAULT_STYLE_OPUS_MAP:
        mat_id = normalize_opuscar_material(DEFAULT_STYLE_OPUS_MAP[sid])
    if not mat_id:
        mat_id = "ink_wash_paper"

    return {
        "enabled": True,
        "renderer": "opuscar",
        "material": mat_id,
        "opuscar_style": opuscar_style or mat_id,
        "reason": "editorial_opuscar_cards_active",
    }


def _apply_opuscar_card_directive_to_edl(pipeline_dir: Path, card_policy: Dict[str, Any]) -> int:
    """在允许的无框卡片策略下，将 card_renderer/opuscar_material 注入 04_edl.json 卡片类 pip_layout。"""
    if not card_policy.get("enabled"):
        return 0
    edl_p = Path(pipeline_dir) / "04_edl.json"
    if not edl_p.is_file():
        return 0
    edl = read_json(edl_p)
    mat_id = str(card_policy["material"])
    touched = 0
    for clip in edl.get("clips") or []:
        pl = clip.get("pip_layout")
        if not isinstance(pl, dict):
            continue
        if pl.get("secondary_media_path"):
            continue
        pmode = str(pl.get("mode") or "").strip().lower()
        is_card_pip = (
            pmode in _OPUSCAR_CARD_PIP_MODES
            or bool(pl.get("panel_title") or pl.get("diagram_mode") or pl.get("frameless_card"))
        )
        if not is_card_pip:
            continue
        pl["card_renderer"] = "opuscar"
        pl["opuscar_material"] = mat_id
        pl["frameless_card"] = True
        touched += 1
    if touched > 0:
        edl["card_renderer"] = "opuscar"
        edl["opuscar_material"] = mat_id
        write_json(edl_p, edl)
    return touched


def _apply_opuscar_card_directive_to_packaging(pipeline_dir: Path, card_policy: Dict[str, Any]) -> Dict[str, Any]:
    """在允许的无框卡片策略下，将 card_renderer/opuscar_material 注入 06_packaging.json 并补挂 0ms 物理拟音。"""
    if not card_policy.get("enabled"):
        return {"enabled": False, "touched_elements": 0, "foley": {"applied": False, "count": 0}}
    pdir = Path(pipeline_dir)
    pkg_p = pdir / "06_packaging.json"
    if not pkg_p.is_file():
        return {"enabled": True, "touched_elements": 0, "foley": {"applied": False, "count": 0}}
    pkg = read_json(pkg_p)
    mat_id = str(card_policy["material"])
    touched = 0
    for elem in pkg.get("visual_elements") or []:
        if not isinstance(elem, dict):
            continue
        kd = str(elem.get("kind") or elem.get("type") or "").strip().lower()
        if kd in _OPUSCAR_CARD_ELEMENT_KINDS or bool(elem.get("frameless_card")):
            elem["card_renderer"] = "opuscar"
            elem["opuscar_material"] = mat_id
            elem["frameless_card"] = True
            touched += 1
    pkg["card_renderer"] = "opuscar"
    pkg["opuscar_material"] = mat_id
    write_json(pkg_p, pkg)

    foley_res: Dict[str, Any] = {"applied": False, "count": 0}
    try:
        from step6_packaging import attach_opuscar_card_foley_to_packaging

        foley_res = attach_opuscar_card_foley_to_packaging(pdir)
    except Exception as exc:
        print(f"[pipeline] [WARN] 无框物理材质卡片 0ms 拟音挂接跳过（{exc}）")
    return {"enabled": True, "touched_elements": touched, "foley": foley_res}


def _run_opuscar_knowledge_animation(
    *,
    pipeline_dir: Path,
    anim_dir: Path,
    ws: Dict[str, Any],
    args: argparse.Namespace,
    active_style_id: Optional[str],
    lines_override: Optional[List[Dict[str, Any]]],
    anim_voice_path: Optional[Path],
    creative_brief_obj: Optional[Dict[str, Any]],
    whitelist_path: Optional[Path],
    licenses_path: Optional[Path],
    non_interactive: bool,
) -> Dict[str, Any]:
    """--mode knowledge-animation 启用 Opuscar 物理材质引擎的完整串联路径（含 --style-frames-only 预审退出）。"""
    from director_treatment import build_treatment
    from knowledge_animator import render_opuscar_animation
    from opuscar_bridge import recommend_styles

    topic_eff = str(args.topic or args.anim_title or "知识讲解动画").strip()
    eff_ostyle = str(getattr(args, "opuscar_style", "") or "").strip() or None
    if not eff_ostyle:
        recs = recommend_styles(
            topic=topic_eff,
            tone=str((creative_brief_obj or {}).get("tone") or ""),
            limit=1,
        )
        eff_ostyle = str(recs[0]["slug"]) if recs else "ink-wash"

    script_segs: List[Dict[str, Any]] = []
    if lines_override:
        for idx, item in enumerate(lines_override):
            if item.get("card"):
                continue
            txt = str(item.get("text") or "").strip()
            if txt:
                seg_obj: Dict[str, Any] = {"id": str(item.get("id") or f"seg_{idx+1:02d}"), "text": txt}
                if item.get("start") is not None and item.get("end") is not None:
                    seg_obj["start"] = float(item["start"])
                    seg_obj["end"] = float(item["end"])
                script_segs.append(seg_obj)
    if not script_segs and args.anim_idea:
        script_segs = [
            {"id": "seg_01", "text": topic_eff},
            {"id": "seg_02", "text": str(args.anim_idea).strip()},
            {"id": "seg_03", "text": f"看透{topic_eff}的关键底层逻辑"},
        ]

    target_dur: Optional[float] = None
    if anim_voice_path and anim_voice_path.is_file():
        try:
            target_dur = max(6.0, float(media_duration_sec(ffprobe_media(anim_voice_path))) + 0.6)
        except Exception:
            target_dur = None

    tr_brief: Dict[str, Any] = dict(creative_brief_obj) if isinstance(creative_brief_obj, dict) else {}
    if args.anim_title:
        tr_brief.setdefault("title", args.anim_title)
    if args.anim_idea:
        tr_brief.setdefault("core_claim", args.anim_idea)

    treatment = build_treatment(
        topic=topic_eff,
        script_segments=script_segs or None,
        style_slug=eff_ostyle,
        duration_sec=target_dur,
        brief=tr_brief or None,
        out_dir=pipeline_dir,
    )

    if bool(getattr(args, "style_frames_only", False)):
        sf_bundle = _render_style_frames_artifact(
            pipeline_dir,
            treatment,
            stage_parent_dir=anim_dir,
            ratio=args.anim_ratio,
            font_mode=args.anim_font_mode,
            style_slug=eff_ostyle,
            out_dir=ws.get("out_dir"),
        )
        record_stop_once(
            pipeline_dir,
            "stop1b_storyboard",
            "已生成导演构想单与 3 张实码定调预审图（待确认画风与构图）",
            rehearsal=non_interactive,
        )
        record_milestone(pipeline_dir, "stop1b_storyboard", "已完成无实拍三帧实码预审")
        set_dialogue_stage(pipeline_dir, "storyboard", "已生成导演构想单与三帧实码预审图，等待拍板")
        prog_card = render_progress_card(pipeline_dir, user_type="faceless_visual", track=args.track, write_files=True)
        print(
            f"[knowledge-animation/opuscar] 三帧实码预审已就绪 -> "
            f"{sf_bundle['treatment_md']} | {sf_bundle['style_frames_3up']}"
        )
        print("\n" + prog_card["markdown_card"])
        return {"style_frames_only": True, **sf_bundle}

    out_mp4 = pipeline_dir / "output_final.mp4"
    render_res = render_opuscar_animation(
        project_dir=anim_dir,
        treatment=treatment,
        script_segments=script_segs or None,
        ratio=args.anim_ratio,
        style_slug=eff_ostyle,
        voice_wav=anim_voice_path,
        out_mp4=out_mp4,
        export_editables=True,
    )

    # 同步 00_style_frames_3up.png、双端可编辑工程（HyperFrames + 剪映原生草稿）与质检报告至 pipeline_dir / out_dir
    sf_src = Path(str(render_res.get("style_frames_3up") or ""))
    if sf_src.is_file():
        sync_deliverable_or_tree_file(sf_src, pipeline_dir / "00_style_frames_3up.png")
    ed_res = render_res.get("editables") or {}
    hf_src = Path(str(((ed_res.get("hyperframes") or {}).get("draft_dir")) or ""))
    if hf_src.is_dir():
        hf_dst = pipeline_dir / "hyperframes_draft"
        if hf_dst.exists():
            shutil.rmtree(hf_dst)
        shutil.copytree(hf_src, hf_dst, copy_function=sync_deliverable_or_tree_file)
    jy_src = Path(str(((ed_res.get("jianying_native") or {}).get("draft_dir")) or ""))
    if jy_src.is_dir():
        jy_parent_dst = pipeline_dir / "jianying_native" / jy_src.name
        if jy_parent_dst.exists():
            shutil.rmtree(jy_parent_dst)
        jy_parent_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(jy_src, jy_parent_dst, copy_function=sync_deliverable_or_tree_file)

    audit_payload = {
        "engine": "opuscar",
        "ok": bool(render_res.get("ok")),
        "anti_ppt": render_res.get("anti_ppt"),
        "readcheck": render_res.get("readcheck"),
        "video_audit": render_res.get("video_audit"),
        "audio": render_res.get("audio"),
        "editables": ed_res,
    }
    write_json(pipeline_dir / "10_animation_audit.json", audit_payload)
    _build_anim_action_strips(out_mp4, pipeline_dir / "10_action_strips.jpg")
    _anim_audit_preview = generate_multimodal_audit_preview(out_mp4, pipeline_dir / "10_audit_preview.mp4")
    write_multimodal_audit_checklist(pipeline_dir, _anim_audit_preview)
    write_review_player_html(pipeline_dir)

    spoken_sents = [
        {"id": sh.get("shot_id", f"S{i+1:02d}"), "text": str(sh.get("subline") or sh.get("headline") or "")}
        for i, sh in enumerate(treatment.get("shots") or [])
    ]
    hero_seed, sub_badge = _resolve_ka_cover_copy(args.anim_title, args.anim_idea, spoken_sents)
    hero_cov = _ka_split_hero_lines(_ka_semantic_trim(hero_seed, 18), max_chars=9)
    cov_4k = render_dual_4k_code_covers(
        pipeline_dir,
        kicker=_ka_semantic_trim(args.anim_idea, 16),
        hero_lines=hero_cov,
        title=_ka_semantic_trim(sub_badge, 16),
        font_mode=args.anim_font_mode,
    )
    attr_code = _make_attribution_code(pipeline_dir, args.anim_title, active_style_id)
    copy_pack = build_publish_copy_pack(
        pipeline_dir,
        title_seed=args.anim_title,
        hook_text=args.anim_idea,
        sentences=spoken_sents,
        keywords=[_ka_semantic_trim(args.anim_title, 8)],
        track=args.track,
        cover_main=args.anim_title,
        cover_sub=_ka_semantic_trim(args.anim_idea, 12),
        has_4k_covers=bool(cov_4k.get("ok")),
        attribution_code=attr_code,
    )
    write_publish_ops_doc(
        pipeline_dir,
        attribution_code=attr_code,
        preferred_title=copy_pack["preferred_title"],
        style_id=active_style_id,
        track=args.track,
    )
    audit_script_compliance(
        spoken_sents,
        source_type="script",
        pipeline_dir=pipeline_dir,
        whitelist_path=whitelist_path,
        auto_action=False,
    )
    build_asset_license_manifest(pipeline_dir, out_dir=ws["out_dir"], licenses_path=licenses_path)
    record_stop_once(
        pipeline_dir,
        "stop3_final",
        f"Opuscar 物理材质知识动画出片完成({args.anim_ratio}, {treatment.get('duration_sec')}s)",
        rehearsal=non_interactive,
    )
    record_milestone(pipeline_dir, "stop3_final", f"Opuscar 物理材质知识动画出片完成({eff_ostyle})")
    prog_card = render_progress_card(pipeline_dir, user_type="faceless_visual", track=args.track, write_files=True)
    tidy_workspace(pipeline_dir, out_dir=ws["out_dir"], keep_temp=args.keep_temp)
    _sync_anim_out_deliverables(pipeline_dir, ws["out_dir"], cov_4k)

    out_dir_p = Path(ws["out_dir"])
    for extra_name in ("00_treatment.json", "00_导演构想单.md", "00_style_frames_3up.png"):
        ep = pipeline_dir / extra_name
        if ep.is_file():
            sync_deliverable_or_tree_file(ep, out_dir_p / extra_name)
    if (anim_dir / "out" / "editables").is_dir():
        ed_out_dst = out_dir_p / "editables"
        if ed_out_dst.exists():
            shutil.rmtree(ed_out_dst)
        shutil.copytree(anim_dir / "out" / "editables", ed_out_dst, copy_function=sync_deliverable_or_tree_file)
    _auto_gc_workspace_tail(ws, args)

    print(f"[knowledge-animation/opuscar] 完成 -> {out_dir_p / 'output_final.mp4'}")
    print("\n" + prog_card["markdown_card"])
    return render_res


def run_visual_to_delivery(
    pipeline_dir: Path,
    track: str,
    j_cut_frames: int,
    subtitle_template: Optional[str],
    lut_name: Optional[str],
    prefer_broll_only: bool,
    benchmark: Optional[Path],
    simulate_jy_fail: bool,
    simulate_hf_fail: bool = False,
    preview_only: bool = False,
    style_id: Optional[str] = None,
    account_profile: Optional[Dict[str, Any]] = None,
    dialect: str = "mandarin",
    store_anchor: Optional[str] = None,
    require_lock: bool = False,
    strict_asr: bool = False,
    licenses_path: Optional[Path] = None,
    hook_variants: int = 1,
    ws: Optional[Dict[str, Any]] = None,
    export_mode: str = "auto",
    edit_profile: str = "talking",
    sync_window: Optional[List[float]] = None,
    keep_edl: bool = False,
    no_flower_text: bool = False,
    agent: Optional[str] = None,
    allow_style_deviation: bool = False,
    allow_broll_mismatch: bool = False,
    v6_director: bool = False,
    no_v6_director: bool = False,
    pro_director: bool = False,
    director_plan: Optional[str] = None,
    director_review_pause: bool = False,
    auto_critic_revise: bool = False,
    whitelist_path: Optional[Path] = None,
    include_jianying_native: bool = False,
    non_interactive: bool = False,
    code_redraw_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    cover_photo: Optional[Path] = None,
    cover_group_photo: Optional[Path] = None,
    hero_photo: Optional[Path] = None,
    sfx_mode: Optional[str] = None,
    audio_palette: Optional[str] = None,
    mix_profile: Optional[str] = None,
    creative_mode: str = "editorial",
    card_renderer: str = "legacy",
    opuscar_style: Optional[str] = None,
) -> Dict[str, Any]:
    eff_creative_mode = "replica" if str(creative_mode or "editorial").strip().lower() == "replica" else "editorial"
    eff_sfx_mode = (
        str(sfx_mode).strip().lower()
        if sfx_mode is not None
        else ("legacy" if eff_creative_mode == "replica" else "editorial")
    )
    eff_mix_profile = str(mix_profile or "auto").strip().lower()
    card_policy = resolve_effective_card_renderer(
        card_renderer,
        creative_mode=eff_creative_mode,
        style_id=style_id,
        opuscar_style=opuscar_style,
    )
    if str(card_renderer or "legacy").strip().lower() == "opuscar" and not card_policy["enabled"]:
        print(f"[pipeline] 卡片隔离护栏生效（{card_policy['reason']}）：已安全忽略 --card-renderer opuscar。")
    _persist_applied_creative_mode(pipeline_dir, eff_creative_mode)
    _ensure_reedit_compliance_report(pipeline_dir, whitelist_path=whitelist_path)
    # 口播干净度：锁定人声再转写一遍，看还有多少秒对不上成稿（别人的话/废话）。
    # 用户实测过「16-19 秒、35-39 秒还有导演/摄影师的声音」——离线指标全绿也拦不住，
    # 所以这里每次出片前都拿 ASR 反过来验一遍，并把账本落盘，不信脚本自评。
    try:
        import audio_cleanliness as _AC
        _clean = _AC.audit(pipeline_dir)
        write_json(pipeline_dir / _AC.OUT_NAME, _clean)
        print(
            f"[pipeline] 口播干净度：对不上成稿 {_clean.get('junk_sec', 0):.2f}s，"
            f"其中别人的话 {_clean.get('foreign_sec', 0):.2f}s"
            f"（{_clean.get('speech_sec', 0):.1f}s 人声里）"
        )
        if not _clean.get("ok"):
            print("[pipeline] [WARN] 口播里还有别人的话，建议回 step3 收紧刀口："
                  f"{pipeline_dir / _AC.OUT_NAME}")
    except Exception as _ce:
        print(f"[pipeline] [WARN] 口播干净度复核未执行（{_ce}）")

    edl_p = pipeline_dir / "04_edl.json"
    v6_active = _v6_style_active(style_id, v6_director, no_v6_director, director_plan)
    v6_ready = False
    v6_info: Optional[Dict[str, Any]] = None
    if v6_active and (pipeline_dir / "03_audio_events.json").is_file():
        v6_info = _prepare_v6_director(
            pipeline_dir, style_id, director_plan, director_review_pause, keep_edl,
        )
        if v6_info and v6_info.get("paused_for_director"):
            return v6_info
        v6_ready = True
    elif director_plan:
        raise RuntimeError(
            "--director-plan 需要 style_01..style_24 且 03_audio_events.json 已锁定，并且没有加 --no-v6-director"
        )
    suppress_native_subtitles = v6_ready and (
        style_id == "style_02"
        or v6_director
        or not bool((v6_info or {}).get("native_style_mode"))
    )
    use_kinetic_stage = v6_ready and (
        style_id == "style_02"
        or v6_director
        or pro_director
        or not bool((v6_info or {}).get("native_style_mode"))
    )

    def _rebuild_visuals(keep_existing_edl: bool) -> None:
        if keep_existing_edl and edl_p.is_file():
            edl_existing = read_json(edl_p)
            if style_id:
                edl_existing["style_id"] = style_id
                st_e = load_style_spectrum_entry(style_id) or {}
                pip_sp = st_e.get("pip_composition_spec") or {"mode": "none"}
                pm = str(pip_sp.get("mode") or "none")
                edl_existing["pip_mode"] = pm
                for c_item in edl_existing.get("clips") or []:
                    if pm in ("", "none"):
                        c_item.pop("pip_layout", None)
                    elif pip_sp.get("single_source"):
                        c_item["pip_layout"] = {**pip_sp, "mode": pm, "single_source": True}
                write_json(edl_p, edl_existing)
            print("[pipeline] --keep-edl 已启用：保留已有分镜选镜，仅刷新字幕/花字/调色/封面视觉层。")
        else:
            step4_kwargs: Dict[str, Any] = dict(
                track=track,
                j_cut_frames=j_cut_frames,
                prefer_broll_only=prefer_broll_only,
                style_id=style_id,
                account_profile=account_profile,
                edit_profile=edit_profile,
                # 选片必须真按台词语义核过：命中率不够就停，不许静默出片
                enforce_broll_gate=True,
                allow_broll_mismatch=allow_broll_mismatch,
            )
            if use_kinetic_stage:
                step4_kwargs["enable_v6_director"] = True
            run_step4(pipeline_dir, **step4_kwargs)
        if card_policy.get("enabled"):
            _apply_opuscar_card_directive_to_edl(pipeline_dir, card_policy)
        _record_cli_style_choices(pipeline_dir, style_id, subtitle_template, lut_name)
        run_step5(pipeline_dir, track=track, template_id=subtitle_template, enable_v6_director=bool(suppress_native_subtitles))
        step6_kwargs: Dict[str, Any] = dict(
            style_id=style_id, no_flower_text=no_flower_text,
            keep_manual_texts=keep_existing_edl and keep_edl, no_v6_director=no_v6_director,
            sfx_mode=eff_sfx_mode, audio_palette=audio_palette,
        )
        if use_kinetic_stage:
            step6_kwargs["enable_v6_director"] = True
        run_step6(pipeline_dir, **step6_kwargs)
        if card_policy.get("enabled"):
            _apply_opuscar_card_directive_to_packaging(pipeline_dir, card_policy)
        write_source_review(pipeline_dir)
        run_step7(pipeline_dir, track=track, lut_name=lut_name, style_id=style_id)
        _enforce_style_lock(
            pipeline_dir,
            allow_deviation=allow_style_deviation,
            creative_mode=eff_creative_mode,
        )
        run_step8(
            pipeline_dir,
            licenses_path=licenses_path,
            out_dir=(ws or {}).get("out_dir"),
            mix_profile=eff_mix_profile,
        )
        run_step9(
            pipeline_dir,
            track=track,
            style_id=style_id,
            code_cover_4k=(pipeline_dir / "00_code_spec.json").is_file(),
            agent=agent,
            cover_photo=cover_photo,
            cover_group_photo=cover_group_photo,
            hero_photo=hero_photo,
        )

    _rebuild_visuals(keep_edl)

    if preview_only:
        preview_mp4 = render_mp4(pipeline_dir, preview=True)
        return {"preview_mp4": str(preview_mp4)}

    def _render_and_verify() -> Dict[str, Any]:
        return _render_and_verify_only(
            pipeline_dir=pipeline_dir,
            track=track,
            benchmark=benchmark,
            simulate_jy_fail=simulate_jy_fail,
            simulate_hf_fail=simulate_hf_fail,
            dialect=dialect,
            store_anchor=store_anchor,
            require_lock=require_lock,
            strict_asr=strict_asr,
            export_mode=export_mode,
            hook_variants=hook_variants,
            ws=ws,
            sync_window=sync_window,
            style_id=style_id,
            v6_director=v6_ready,
            v6_disabled=no_v6_director,
            include_jianying_native=include_jianying_native,
            non_interactive=non_interactive,
            code_redraw_cb=code_redraw_cb,
            # 风格锁已在上方 _enforce_style_lock() 一次性强制执行，这里不再重复传参
        )

    result = _render_and_verify()
    if not (auto_critic_revise and v6_active):
        return result
    return _revise_once_with_critic(pipeline_dir, result, _rebuild_visuals, _render_and_verify)


def _revise_once_with_critic(
    pipeline_dir: Path,
    first: Dict[str, Any],
    rebuild: Any,
    render_and_verify: Any,
) -> Dict[str, Any]:
    """审片不过就把建议回写总谱，从 step4 起完整重剪 1 轮；critic_revised 保证只修一次。"""
    import aesthetic_critic

    review_path = pipeline_dir / aesthetic_critic.REVIEW_RESULT_FILE
    plan_path = pipeline_dir / "03b_director_plan.json"
    if not review_path.is_file() or not plan_path.is_file():
        first["critic_revision"] = {"applied": False, "reason": "missing_review_or_plan"}
        return first
    review = read_json(review_path)
    plan = read_json(plan_path)
    if plan.get("critic_revised") is True:
        first["critic_revision"] = {"applied": False, "reason": "already_revised", "critic_revised": True}
        return first
    if review.get("passed") and not review.get("patch_suggestions"):
        first["critic_revision"] = {"applied": False, "reason": "review_already_passed"}
        return first

    before = review.get("mean_score")
    applied = aesthetic_critic.apply_critic_patches_to_director_plan(pipeline_dir, review)
    if not applied.get("applied"):
        first["critic_revision"] = {"applied": False, "reason": applied.get("reason"), "before_score": before}
        return first

    print(f"[pipeline] 审片未达标（{before}），已回写总谱并从 step4 重剪 1 轮。")
    rebuild(False)
    revised = render_and_verify()
    after_review = revised.get("aesthetic_review") or {}
    after = after_review.get("mean_score")
    delta = None
    if isinstance(after, (int, float)) and isinstance(before, (int, float)):
        delta = round(float(after) - float(before), 2)
    revised["critic_revision"] = {
        "applied": True, "before_score": before, "after_score": after, "score_delta": delta,
        "passed": after_review.get("passed"), "critic_revised": True,
    }
    return revised


def _maybe_prepare_pro_director_plan(
    pipeline_dir: Path,
    *,
    style_id: Optional[str],
    pro_director: bool,
    no_v6_director: bool,
    director_plan_path: Optional[str],
) -> Optional[str]:
    """显式 --pro-director 时以 native_style_mode 自动生成高阶导演总谱（不改变默认分支与非交互单测行为）。"""
    if director_plan_path or not pro_director or no_v6_director:
        return director_plan_path
    ae_p = pipeline_dir / "03_audio_events.json"
    if not ae_p.is_file():
        return None
    import composition_profile
    import director_plan as dp_mod

    sid = str(style_id or "style_01").strip()
    if (pipeline_dir / "01_manifest.json").is_file():
        composition_profile.build_composition_profile(pipeline_dir, overwrite=False)
    dp_mod.build_director_tasks(pipeline_dir, style_id=sid)
    audio = read_json(ae_p)
    profile_p = pipeline_dir / composition_profile.PROFILE_FILENAME
    profile = read_json(profile_p) if profile_p.is_file() else None
    inventory = dp_mod._optional_document(pipeline_dir, dp_mod._INVENTORY_FILENAME)
    visual_index = dp_mod._optional_document(pipeline_dir, "00_visual_index.json")
    valid_broll = {
        n
        for item in dp_mod._broll_pool(inventory, visual_index)
        for n in (item.get("filename"), dp_mod._media_name(item.get("filename"))) if n
    } or None
    generated = dp_mod.generate_deterministic_director_plan(
        audio, sid, inventory, profile, visual_index, pipeline_dir=pipeline_dir,
    )
    checked = dp_mod.validate_director_plan(generated, audio, profile, valid_broll_names=valid_broll)
    if not checked["ok"]:
        print(f"[pipeline] [WARN] --pro-director 总谱校验未通过，回退常规剪辑：{'；'.join(checked['errors'])}")
        return None
    plan_p = pipeline_dir / dp_mod.PLAN_FILENAME
    write_json(plan_p, checked["sanitized_plan"])
    print(f"[pipeline] --pro-director 已生成原生风格高阶总谱 (native_style_mode={checked['sanitized_plan'].get('native_style_mode')}) -> {plan_p}")
    return str(plan_p)


def _write_anim_blind_review_pack(
    pipeline_dir: Path,
    out_mp4: Path,
    *,
    anim_title: str,
    anim_idea: str,
    lines_cfg: Dict[str, Any],
    audit_res: Dict[str, Any],
    cov_4k: Dict[str, Any],
) -> Path:
    """为 knowledge-animation 生成兼容的一页式《独立盲审取证包》(10_blind_review_pack.md)。"""
    dur_s = float(audit_res.get("duration_sec") or 0.0)
    rows = [ln for ln in (lines_cfg.get("lines") or []) if str(ln.get("text") or "").strip()]
    cov_paths = _extract_cov_4k_image_paths(cov_4k, include_guides=False)
    cov_list = [f"`{p.name}`" for p in cov_paths]

    lines = [
        "# 成片出厂盲审取证包（知识讲解动画 · 30 秒一眼验片）",
        "",
        "## 1. 取证材料一览",
        f"- **片名与核心命题**：{anim_title} — {anim_idea}",
        f"- **最终成片**：`{out_mp4.name}`（总时长 {dur_s:.1f} 秒）",
        "- **动作/关键帧审片图**：`review_pack/01_contact_2s.png` · `review_pack/02_keyframes.png` · `review_pack/blind_review_guide.md`",
        f"- **双比例 4K 封面**：{' / '.join(cov_list) if cov_list else '`09_cover_land_4k.png` / `09_cover_port_4k.png`'}",
        "",
        "## 2. 逐幕文字与配音对照",
        "",
        "| 序号 | 幕次内容 | 类型 |",
        "| :---: | :--- | :---: |",
    ]
    for i, ln in enumerate(rows, start=1):
        kind = "片名卡" if ln.get("card") else ("金句强调" if ln.get("hook") else "场景讲解")
        txt = str(ln.get("text") or "").replace("|", "｜")
        lines.append(f"| {i} | {txt} | {kind} |")
    lines.extend([
        "",
        "## 3. 盲审人眼 5 问（全勾即可直接发布）",
        "- [ ] **静音盲看前 3 秒**：打开 `review_pack/01_contact_2s.png`，关掉声音能不能 1 秒看懂核心命题？",
        "- [ ] **字体与对比度**：正文与大字清晰无裁切、无重叠遮挡吗？",
        "- [ ] **配音与拟音**：播放成片外放试听，拟音切点顺滑、声音大小舒服不刺耳吗？",
        "- [ ] **封面小图清晰度**：横竖双比例封面主标题在手机小图下依然一眼看清吗？",
        "- [ ] **合规与商用授权**：所有字体和配乐均来自已核验可商用清单。",
        "",
    ])
    out_p = pipeline_dir / "10_blind_review_pack.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    return out_p


def _prepare_anim_audio_events(
    anim_audio_path: Path,
    anim_dir: Path,
    pipeline_dir: Path,
    *,
    title: str,
    one_idea: str,
    lines_override: Optional[List[Dict[str, Any]]] = None,
    dialect: str = "mandarin",
    store_anchor: Optional[str] = None,
    whisper_model: Optional[str] = None,
) -> Tuple[Path, Optional[List[Dict[str, Any]]], Path]:
    """先音后画：对 --anim-audio 执行重采样、转写/强制对齐与 VAD 边界提取，产出 03_audio_events.json。"""
    import tempfile
    from step2_transcribe import (
        align_script_to_existing_wav,
        asr_transcribe,
        extract_auto_keywords,
        get_wav_duration_sec,
        load_wav_16k_mono,
        vad_speech_intervals,
    )

    work_dir = anim_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    voice_16k = work_dir / "anim_voice_16k.wav"
    ffmpeg = find_bin("ffmpeg")
    if anim_audio_path.suffix.lower() == ".wav" and not ffmpeg:
        shutil.copy2(anim_audio_path, voice_16k)
    else:
        if not ffmpeg:
            raise RuntimeError("处理 --anim-audio 需要 ffmpeg。")
        run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(anim_audio_path), "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
            str(voice_16k),
        ])

    dur_sec = max(1.0, float(get_wav_duration_sec(voice_16k)))
    y16, sr16 = load_wav_16k_mono(voice_16k)
    vad_spans = vad_speech_intervals(y16, sr16) if len(y16) > 0 else []

    spoken_lines = [
        dict(ln) for ln in (lines_override or [])
        if not ln.get("card") and str(ln.get("text") or "").strip()
    ]
    aligned_sents: List[Dict[str, Any]] = []

    if spoken_lines:
        script_items = [
            {"id": str(ln.get("id") or f"s{i+1:02d}"), "text": str(ln["text"]).strip()}
            for i, ln in enumerate(spoken_lines)
        ]
        try:
            raw_align = align_script_to_existing_wav(
                voice_16k,
                script_items,
                source_media=str(anim_audio_path.resolve()),
                model_name=whisper_model,
                dialect=dialect,
                store_anchor=store_anchor,
            )
            if isinstance(raw_align, tuple):
                align_cand = raw_align[0]
            elif isinstance(raw_align, dict):
                align_cand = raw_align.get("segments") or raw_align.get("sentences")
            else:
                align_cand = raw_align
            aligned_sents = [dict(s) for s in (align_cand or []) if isinstance(s, dict)]
        except Exception as exc:
            print(f"[knowledge-animation] [WARN] 配音强对齐回退时间比例切分: {exc}")
            aligned_sents = []

        if not aligned_sents:
            # 结合 VAD 活动区间与字符数权重，按真实人声全长比例映射每句起止时间
            t_min = float(vad_spans[0][0]) if vad_spans else 0.15
            t_max = float(vad_spans[-1][1]) if vad_spans else max(t_min + 0.5, dur_sec - 0.15)
            t_max = max(t_min + 0.5, min(dur_sec, t_max))
            weights = [max(1, len(re.sub(r"[\[\]\s，。！？；：、]+", "", it["text"]))) for it in script_items]
            tot_w = max(1, sum(weights))
            cur = t_min
            span_tot = t_max - t_min
            for idx_s, (it, w) in enumerate(zip(script_items, weights)):
                seg_d = span_tot * (w / float(tot_w))
                st = round(cur, 3)
                en = round(t_max if idx_s == len(script_items) - 1 else min(t_max, cur + seg_d), 3)
                aligned_sents.append({
                    "id": it["id"],
                    "text": re.sub(r"[\[\]]", "", it["text"]),
                    "start_sec": st,
                    "end_sec": max(st + 0.4, en),
                    "keywords": extract_auto_keywords(it["text"])[:4],
                })
                cur = en
    else:
        try:
            asr_res = asr_transcribe(
                voice_16k,
                y16_cached=y16,
                dialect=dialect,
                store_anchor=store_anchor,
                whisper_model=whisper_model,
            )
            if isinstance(asr_res, tuple):
                raw_segs = asr_res[0]
            elif isinstance(asr_res, dict):
                raw_segs = asr_res.get("segments") or asr_res.get("sentences")
            else:
                raw_segs = asr_res
            for idx_r, seg in enumerate(raw_segs or [], start=1):
                if not isinstance(seg, dict):
                    continue
                txt = str(seg.get("text") or "").strip()
                if not txt:
                    continue
                aligned_sents.append({
                    "id": str(seg.get("id") or f"s{idx_r:02d}"),
                    "text": txt,
                    "start_sec": round(float(seg.get("start_sec", 0.0)), 3),
                    "end_sec": round(float(seg.get("end_sec", 0.0)), 3),
                    "keywords": list(seg.get("keywords") or extract_auto_keywords(txt)[:4]),
                })
        except Exception as exc:
            print(f"[knowledge-animation] [WARN] --anim-audio ASR 不可用，改按语音停顿分段对齐: {exc}")

        if not aligned_sents:
            # 无本地 Whisper 时按 VAD 停顿分段或默认 3-4 段均匀覆盖完整配音时长
            spans = list(vad_spans) if vad_spans else []
            if len(spans) < 2:
                n_def = 4 if dur_sec >= 8.0 else 3
                step_d = max(1.2, (dur_sec - 0.3) / float(n_def))
                spans = [(round(0.15 + i * step_d, 3), round(min(dur_sec - 0.1, 0.15 + (i + 1) * step_d - 0.12), 3)) for i in range(n_def)]
            seed_texts = [
                f"{_ka_semantic_trim(title, 12)}核心问题拆解",
                _ka_semantic_trim(one_idea, 16) or "先看现象与关键对比",
                "底层机制与核心判断依据",
                "把握边界条件与落地结论",
            ]
            for idx_v, (vs, ve) in enumerate(spans):
                txt = seed_texts[idx_v % len(seed_texts)]
                aligned_sents.append({
                    "id": f"s{idx_v + 1:02d}",
                    "text": txt,
                    "start_sec": round(float(vs), 3),
                    "end_sec": round(max(float(vs) + 0.5, float(ve)), 3),
                    "keywords": extract_auto_keywords(txt)[:4],
                })

        lines_override = []
        n_aligned = len(aligned_sents)
        for idx_a, s_it in enumerate(aligned_sents):
            if idx_a == 2:
                lines_override.append({"id": "title_card", "text": title, "card": True, "hold": min(2.4, max(1.2, dur_sec * 0.12))})
            is_hook = (idx_a == 0) or (
                idx_a == 1
                and float(s_it.get("end_sec", 99.0)) <= 5.0
                and n_aligned >= 5
            )
            lines_override.append({
                "id": s_it["id"],
                "text": s_it["text"],
                "hook": is_hook,
                "scene": not is_hook,
            })

    ae_out = pipeline_dir / "03_audio_events.json"
    write_json(ae_out, {
        "step": "03_audio_events",
        "source": str(anim_audio_path.resolve()),
        "locked_duration_sec": round(dur_sec, 3),
        "total_duration_sec": round(dur_sec, 3),
        "sentences": aligned_sents,
        "vad_speech_intervals": [[round(float(a), 3), round(float(b), 3)] for a, b in vad_spans],
        "events": [],
    })
    return ae_out, lines_override, anim_audio_path


def _build_anim_action_strips(video_path: Path, out_jpg: Path) -> Optional[Path]:
    """为 knowledge-animation 成片生成兼容 10_action_strips.jpg 连拍审片图。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or not video_path.is_file():
        return None
    import tempfile
    from common import ffprobe_media

    dur = 0.0
    try:
        info = ffprobe_media(video_path)
        dur = float(info.get("format", {}).get("duration") or 0.0)
    except Exception:
        dur = 0.0
    if dur <= 0.2:
        return None

    times = [round(max(0.05, min(dur - 0.05, dur * r)), 2) for r in (0.04, 0.14, 0.28, 0.48, 0.70, 0.90)]
    thumbs: List[Image.Image] = []
    with tempfile.TemporaryDirectory(prefix="svs_anim_strip_") as td:
        tdp = Path(td)
        for idx, ts in enumerate(times):
            fp = tdp / f"f_{idx}.jpg"
            proc = subprocess.run([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{ts:.3f}", "-i", str(video_path),
                "-frames:v", "1", "-q:v", "3", str(fp),
            ], capture_output=True)
            if proc.returncode == 0 and fp.is_file():
                with Image.open(fp) as im:
                    thumbs.append(im.convert("RGB").resize((420, 236), Image.Resampling.LANCZOS))
    if not thumbs:
        return None
    cols = 3
    rows = (len(thumbs) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * 420, rows * 236), (11, 15, 23))
    for i, th in enumerate(thumbs):
        canvas.paste(th, ((i % cols) * 420, (i // cols) * 236))
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_jpg, quality=90)
    return out_jpg


def _sync_anim_out_deliverables(pipeline_dir: Path, out_dir: Path, cov_4k: Dict[str, Any]) -> None:
    """补齐 knowledge-animation 交付到 out/：成片、封面、10_action_strips.jpg、review_player.html、QA 与交付报告。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    cov_paths = _extract_cov_4k_image_paths(cov_4k, include_guides=False)
    for cp in cov_paths:
        target = out_dir / cp.name
        if not target.exists():
            sync_deliverable_or_tree_file(cp, target)
    # 兼容生成 09_cover.jpg / 09_cover_3x4.jpg
    for cp in cov_paths:
        is_port = "port" in cp.stem.lower() or "3x4" in cp.stem.lower()
        jpg_name = "09_cover_3x4.jpg" if is_port else "09_cover.jpg"
        for dst_dir in (pipeline_dir, out_dir):
            jpg_p = dst_dir / jpg_name
            if not jpg_p.exists():
                try:
                    with Image.open(cp) as cim:
                        cim.convert("RGB").save(jpg_p, quality=92)
                except Exception:
                    pass

    rp_src = pipeline_dir / "review_pack"
    if rp_src.is_dir():
        rp_dst = out_dir / "review_pack"
        shutil.copytree(rp_src, rp_dst, dirs_exist_ok=True, copy_function=sync_deliverable_or_tree_file)

    for fname in (
        "output_final.mp4",
        "10_action_strips.jpg",
        "10_audit_preview.mp4",
        "10_multimodal_audit.md",
        "review_player.html",
        "10_qa_report.md",
        "11_delivery_summary.md",
        "10_blind_review_pack.md",
        "09_publish_copy_pack.md",
        "09_publish_ops.md",
        "09_cover_land_4k.png",
        "09_cover_port_4k.png",
        "09_cover.jpg",
        "09_cover_3x4.jpg",
    ):
        src_f = pipeline_dir / fname
        dst_f = out_dir / fname
        if src_f.is_file() and not dst_f.exists():
            sync_deliverable_or_tree_file(src_f, dst_f)


def _finalize_knowledge_animation_qa(
    pipeline_dir: Path,
    *,
    out_mp4: Path,
    anim_dir: Path,
    ws: Dict[str, Any],
    track: str,
    anim_title: str,
    anim_idea: str,
    anim_ratio: str,
    init_res: Dict[str, Any],
    audit_res: Dict[str, Any],
    audio_mix: Dict[str, Any],
    rp_res: Dict[str, Any],
    cov_4k: Dict[str, Any],
    copy_pack: Dict[str, Any],
    comp_rep: Dict[str, Any],
    lic_rep: Dict[str, Any],
    lines_cfg: Dict[str, Any],
    export_mode: str = "mp4",
) -> Dict[str, Any]:
    """生成 knowledge-animation 的完整 QA 报告（保留 5 项 anim_* + 黑盒声学/合规/打断上限 + 盲审包 + 交付清单）。"""
    lufs_v = audio_mix.get("integrated_lufs")
    tp_v = audio_mix.get("true_peak_dbtp")
    audio_ok = bool(
        audio_mix.get("has_audio")
        and (lufs_v is None or abs(float(lufs_v) - (-14.0)) <= 2.5)
        and (tp_v is None or float(tp_v) <= TP_MAX_DBTP)
    )
    fonts_ok = bool((init_res.get("fonts") or {}).get("injected"))
    anim_checks: List[Dict[str, Any]] = [
        {
            "id": "anim_pixel_audit",
            "name": "6x6死区/闪帧/暗底亮度指纹",
            "status": "PASS" if audit_res.get("passed") else "FAIL",
            "passed": bool(audit_res.get("passed")),
            "measured": f"死区={len(audit_res.get('dead_zones', []))}, 闪帧={len(audit_res.get('flash_frames', []))}, p99={audit_res.get('luminance_fingerprint', {}).get('p99')}",
            "threshold": "0死区, 0闪帧, 亮度指纹达标",
        },
        {
            "id": "anim_audio_mux",
            "name": "BGM+动效拟音/配音混音封装",
            "status": "PASS" if audio_ok else "FAIL",
            "passed": audio_ok,
            "measured": f"LUFS={lufs_v}, TP={tp_v} dBTP, 拟音={audio_mix.get('sfx_cue_count')}个",
            "threshold": f"含立体声音轨, -14 LUFS 附近且 TP <= {TP_MAX_DBTP:g} dBTP",
        },
    ]
    cov_main_paths = _extract_cov_4k_image_paths(cov_4k, include_guides=False)
    anim_checks.extend([
        {
            "id": "anim_commercial_fonts",
            "name": "随仓开源商用字体注入",
            "status": "PASS" if fonts_ok else "FAIL",
            "passed": fonts_ok,
            "measured": f"已注入 {len((init_res.get('fonts') or {}).get('injected', []))} 款字体",
            "threshold": ">=1 款已核验开源商用字体",
        },
        {
            "id": "anim_dual_4k_covers",
            "name": "横竖双比例4K代码封面",
            "status": "PASS" if cov_4k.get("ok") else "FAIL",
            "passed": bool(cov_4k.get("ok")),
            "measured": f"生成 {len(cov_main_paths)} 张主封面",
            "threshold": "横版16:9 + 竖版3:4均达标",
        },
        {
            "id": "anim_compliance",
            "name": "台词与多平台发布文案合规审查",
            "status": "PASS" if comp_rep.get("passed") else "FAIL",
            "passed": bool(comp_rep.get("passed")),
            "measured": f"红线={comp_rep.get('must_sentence_count', 0)}, 提醒={comp_rep.get('warn_hit_count', 0)}",
            "threshold": "0 条禁止红线",
        },
    ])

    # 追加独立黑盒声学裁判
    try:
        bb_aud = verify_audio_blackbox(out_mp4, anim_dir / "work", pipeline_dir=pipeline_dir)
        anim_checks.append({
            "id": "bb_audio_master",
            "name": "[黑盒] 声学播控 (LUFS/TP/LRA/相位/零爆音)",
            "status": bb_aud["status"],
            "passed": bb_aud["status"] in ("PASS", "WARN"),
            "measured": (
                f"LUFS={bb_aud['integrated_lufs']:.2f} | TP={bb_aud['true_peak_dbtp']}dBTP | "
                f"LRA={bb_aud['lra_lu']}LU | 相位={bb_aud['mono_phase_corr']:.2f} | 爆音={len(bb_aud['splice_clicks'])}处"
            ),
            "threshold": f"-14.0±1.5 LUFS, TP <= {TP_MAX_DBTP:g} dBTP, LRA<=11.5, 相位>=0.45, 0爆音",
        })
    except Exception as exc:
        anim_checks.append({
            "id": "bb_audio_master",
            "name": "[黑盒] 声学播控 (LUFS/TP/LRA/相位/零爆音)",
            "status": "FAIL",
            "passed": False,
            "measured": f"校验异常: {exc}",
            "threshold": f"-14.0±1.5 LUFS, TP <= {TP_MAX_DBTP:g} dBTP",
        })

    # 追加黑盒合规与商业授权核验
    bb_cl = verify_compliance_and_license_blackbox(pipeline_dir)
    anim_checks.append({
        "id": "bb_compliance_and_license",
        "name": "[黑盒] 广告法合规与商业字体授权清单",
        "status": bb_cl["status"],
        "passed": bb_cl["status"] in ("PASS", "WARN"),
        "measured": f"合规={'通过' if bb_cl['compliance_ok'] else '违规'} | 资产={bb_cl['assets_count']} | 未授权字体={len(bb_cl.get('unverified_fonts', []))}",
        "threshold": "合规=通过、零未登记资产且所有字体通过商用核验",
    })

    # 追加最多 3 次打断上限审计
    stop_aud = audit_stops(pipeline_dir, require_all=False)
    anim_checks.append({
        "id": "interrupt_budget",
        "name": "最多 3 次打断上限审计",
        "status": "PASS" if stop_aud["passed"] else "FAIL",
        "passed": bool(stop_aud["passed"]),
        "measured": f"已用 {stop_aud['count']}/{stop_aud['budget']} 次" + (f" ({', '.join(stop_aud['types'])})" if stop_aud["types"] else ""),
        "threshold": f"<= {stop_aud['budget']} 次且同停点不重复",
    })

    # 若用户显式选择 jianying|hyperframes|both，按需导出并核验工程包
    deliverables: Dict[str, Any] = {}
    eff_export_mode = export_mode if export_mode in ("jianying", "hyperframes", "both") else "mp4"
    if eff_export_mode != "mp4":
        targets, _ = export_selection(eff_export_mode)
        dur_s = max(1.0, float(audit_res.get("duration_sec") or 8.0))
        if not (pipeline_dir / "04_edl.json").is_file():
            tot_f = max(DEFAULT_FPS, int(round(dur_s * DEFAULT_FPS)))
            write_json(pipeline_dir / "04_edl.json", {
                "fps": DEFAULT_FPS,
                "style_id": default_style_id(track),
                "total_duration_sec": dur_s,
                "total_frames": tot_f,
                "clips": [{
                    "clip_id": "anim_01",
                    "track_role": "code_broll",
                    "media_path": str(out_mp4.resolve()),
                    "source_in_sec": 0.0,
                    "source_out_sec": dur_s,
                    "timeline_in_sec": 0.0,
                    "timeline_out_sec": dur_s,
                    "timeline_in_frame": 0,
                    "timeline_out_frame": tot_f,
                    "duration_sec": dur_s,
                    "duration_frames": tot_f,
                    "audio_locked": False,
                }],
            })
        if not (pipeline_dir / "05_subtitles.json").is_file():
            ae_for_sub = read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").is_file() else {}
            sub_entries = [
                {
                    "id": s.get("id", f"sub_{si+1:02d}"),
                    "text": re.sub(r"[\[\]]", "", str(s.get("text") or "")).strip(),
                    "start_sec": float(s.get("start_sec") or 0.0),
                    "end_sec": float(s.get("end_sec") or 0.0),
                }
                for si, s in enumerate(ae_for_sub.get("sentences") or [])
                if str(s.get("text") or "").strip()
            ]
            write_json(pipeline_dir / "05_subtitles.json", {"entries": sub_entries})
        if not (pipeline_dir / "06_packaging.json").is_file():
            write_json(pipeline_dir / "06_packaging.json", {"visual_elements": []})
        if not (pipeline_dir / "08_mix_metrics.json").is_file():
            mix_stems: Dict[str, str] = {}
            for _rk, _fn in (("voice", "08_voice_master.wav"), ("bgm", "08_bgm_ducked.wav"), ("sfx", "08_sfx_master.wav")):
                if (pipeline_dir / _fn).is_file():
                    mix_stems[_rk] = _fn
            write_json(pipeline_dir / "08_mix_metrics.json", {
                "step": "08_mix_audio",
                "integrated_lufs": audio_mix.get("integrated_lufs"),
                "true_peak_dbtp": audio_mix.get("true_peak_dbtp"),
                "ducking_applied": bool(audio_mix.get("ducking_applied")),
                "stems": mix_stems,
            })
        if "jianying" in targets:
            try:
                deliverables["jianying"] = export_jianying_draft(pipeline_dir)
            except Exception as exc:
                deliverables["jianying"] = {"status": "FAIL", "errors": [str(exc)]}
        if "hyperframes" in targets:
            try:
                deliverables["hyperframes"] = export_hyperframes_draft(pipeline_dir)
            except Exception as exc:
                deliverables["hyperframes"] = {"status": "FAIL", "errors": [str(exc)]}
        exp_bb = verify_exports_blackbox(pipeline_dir, eff_export_mode)
        deliverables.update(exp_bb.get("targets") or {})
        anim_checks.append({
            "id": "bb_export_contracts",
            "name": "[黑盒] 外部宿主工程契约",
            "status": exp_bb["status"],
            "passed": exp_bb["status"] in ("PASS", "SKIPPED_UNAVAILABLE"),
            "measured": " | ".join(f"{k}={v['status']}" for k, v in (exp_bb.get("targets") or {}).items()),
            "threshold": "所选导出工程结构完整",
        })

    def _clean_anim_md_text(raw: Any) -> str:
        s = _plain_cn_qa_text(raw)
        s = re.sub(r"(?i)dBTP", "峰值分贝", s)
        s = re.sub(r"(?i)LUFS", "音量响度标准", s)
        s = re.sub(r"(?i)\bLRA=", "音量起伏=", s)
        s = re.sub(r"(?i)\bTP=", "防破音峰值=", s)
        return s

    def _build_anim_qa_md(cur_checks: List[Dict[str, Any]], cur_all_ok: bool) -> str:
        voice_mode_raw = str(audio_mix.get("voice_mode") or "").strip()
        sfx_cnt = int(audio_mix.get("sfx_cue_count") or 0)
        if not audio_mix.get("has_audio"):
            mix_mode_cn = "未检测到有效音轨"
        elif voice_mode_raw == "voice_synced":
            mix_mode_cn = f"人声配音与背景音乐已同步调匀（含动效提示音 {sfx_cnt} 处）"
        elif voice_mode_raw == "subtitle_narration":
            mix_mode_cn = f"字幕旁白节奏与背景音乐已调匀（含动效提示音 {sfx_cnt} 处）"
        else:
            mix_mode_cn = f"纯背景音乐与动效提示音已调匀（含动效提示音 {sfx_cnt} 处）"

        loud_parts: List[str] = []
        if lufs_v is not None:
            lufs_ok = abs(float(lufs_v) - (-14.0)) <= 2.5
            loud_parts.append(f"整体音量 {float(lufs_v):.1f}（{'达标' if lufs_ok else '偏离标准'}）")
        if tp_v is not None:
            tp_ok = float(tp_v) <= TP_MAX_DBTP
            loud_parts.append(f"防破音峰值 {float(tp_v):.1f} 分贝（{'安全不破音' if tp_ok else '存在破音风险'}）")
        loud_suffix = f"；{'，'.join(loud_parts)}" if loud_parts else ""

        _status_cn = {
            "PASS": "✅ 通过",
            "WARN": "⚠️ 提醒留意",
            "FAIL": "❌ 未通过",
            "SKIPPED_UNAVAILABLE": "⏭️ 环境未装跳过",
            "NOT_REQUESTED": "➖ 本次未要求",
        }
        _anim_plain_names = {
            "anim_pixel_audit": "动态图解画面无黑屏、无闪烁、无穿帮",
            "anim_audio_mux": "图解配音、背景音乐与音效混音清晰不爆音",
            "anim_commercial_fonts": "图解画面所用字体全部可免费商用",
            "anim_dual_4k_covers": "横竖双版超清封面已生成且文字对齐",
            "anim_compliance": "图解台词和画面用词符合平台合规要求",
            "bb_audio_master": "成品声音饱满清晰、无爆音无穿帮",
            "bb_compliance_and_license": "台词文案合规、素材授权状态已核清",
            "interrupt_budget": "与你的交互确认控制在 3 次以内、没多打扰",
            "bb_export_contracts": "可编辑工程包完整不缺素材",
            "plain_cn_deliverables": "交付文档纯大白话、无开发术语或本机路径泄漏",
        }
        md_lines = [
            f"# 知识讲解动画体检报告（共 {len(cur_checks)} 项）",
            "",
            f"- **结论**：{'✅ 全部自动检查通过，请看审片包确认一眼即可发布' if cur_all_ok else '❌ 存在未通过项，请先修复再发'}",
            f"- **声音混音**：{_clean_anim_md_text(mix_mode_cn + loud_suffix)}",
            "- **审片包**：`review_pack/01_contact_2s.png` · `review_pack/02_keyframes.png` · `review_pack/blind_review_guide.md` · `10_blind_review_pack.md`",
            "- **封面与文案**：`09_cover_land_4k.png` · `09_cover_port_4k.png` · `09_publish_copy_pack.md` · `09_publish_ops.md`",
            "",
            "| 序号 | 体检项目 | 结果 | 实测情况 |",
            "| :---: | :--- | :---: | :--- |",
        ]
        for idx_c, chk in enumerate(cur_checks, start=1):
            item_cn = _anim_plain_names.get(chk["id"], _clean_anim_md_text(chk.get("name", "")))
            st_cn = _status_cn.get(str(chk.get("status") or ""), str(chk.get("status") or ""))
            meas_cn = _clean_anim_md_text(chk.get("measured", "")).replace("|", "｜")
            md_lines.append(f"| {idx_c} | {item_cn} | {st_cn} | {meas_cn} |")
        return "\n".join(md_lines) + "\n"

    def _build_qa_payload(cur_checks: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], bool]:
        cur_all_ok = all(c["passed"] for c in cur_checks)
        pass_cnt = sum(1 for c in cur_checks if c["passed"])
        fail_cnt = len(cur_checks) - pass_cnt
        skip_cnt = sum(1 for c in cur_checks if c["status"] == "SKIPPED_UNAVAILABLE")
        deliverables["mp4"] = {"status": "PASS" if cur_all_ok else "FAIL"}
        payload: Dict[str, Any] = {
            "step": "10_qa_inspector",
            "mode": "knowledge-animation",
            "video_path": str(out_mp4.resolve()),
            "plan_sha256": compute_plan_digest(pipeline_dir),
            "output_final_sha256": sha256_file(out_mp4),
            "all_passed": cur_all_ok,
            "machine_passed": cur_all_ok,
            "approval_status": "MACHINE_PASS_PENDING_HUMAN" if cur_all_ok else "REJECTED",
            "export_mode": eff_export_mode,
            "required_package_hashes": {},
            "required_manual_checks": [],
            "pending_manual_checks": [],
            "pass_count": pass_cnt,
            "fail_count": fail_cnt,
            "skipped_count": skip_cnt,
            "total_checks": len(cur_checks),
            "checks": cur_checks,
            "deliverables": deliverables,
            "animation_audit": audit_res,
            "review_pack": rp_res,
            "dual_4k_covers": cov_4k,
            "publish_copy_pack": copy_pack.get("preferred_title"),
            "license_passed": lic_rep.get("passed"),
        }
        return payload, cur_all_ok

    _write_anim_blind_review_pack(
        pipeline_dir,
        out_mp4,
        anim_title=anim_title,
        anim_idea=anim_idea,
        lines_cfg=lines_cfg,
        audit_res=audit_res,
        cov_4k=cov_4k,
    )
    qa_payload, all_ok = _build_qa_payload(anim_checks)
    (pipeline_dir / "10_qa_report.md").write_text(_build_anim_qa_md(anim_checks, all_ok), encoding="utf-8")
    write_delivery_summary(pipeline_dir, ws or {}, track, qa_payload)

    # 对全套用户交付物执行大白话黑话与路径泄漏门禁（含 10_qa_report.md / 11_delivery_summary.md / 09_publish_* / 10_blind_review_pack.md）
    deliv_leaks = list(scan_deliverable_leaks(pipeline_dir, include_qa_report_md=True))
    extra_p = pipeline_dir / "review_pack/blind_review_guide.md"
    if extra_p.is_file():
        try:
            for ln_no, ln_txt in enumerate(extra_p.read_text(encoding="utf-8").splitlines(), start=1):
                m = DELIVERABLE_META_RE.search(ln_txt)
                if m:
                    deliv_leaks.append(f"review_pack/blind_review_guide.md:{ln_no}: 命中 '{m.group(0)}' ({ln_txt.strip()[:28]})")
        except Exception:
            pass

    anim_checks.append({
        "id": "plain_cn_deliverables",
        "name": "交付文档纯大白话无黑话与路径泄漏",
        "status": "PASS" if not deliv_leaks else "FAIL",
        "passed": len(deliv_leaks) == 0,
        "measured": "0 处英文黑话、样式代号或本机路径泄漏" if not deliv_leaks else f"检出 {len(deliv_leaks)} 处 ({deliv_leaks[0]})",
        "threshold": "0 处英文黑话/代号/命令/本机路径泄漏",
    })
    qa_payload, all_ok = _build_qa_payload(anim_checks)
    write_json(pipeline_dir / "10_qa_report.json", qa_payload)
    (pipeline_dir / "10_qa_report.md").write_text(_build_anim_qa_md(anim_checks, all_ok), encoding="utf-8")
    write_delivery_summary(pipeline_dir, ws or {}, track, qa_payload)
    return qa_payload


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="short-video-studio 专业端到端流水线编排器 (支持三入口与多账号隔离)")

    g_entry = parser.add_argument_group("1. 核心入口与项目定位")
    g_entry.add_argument(
        "--entry",
        choices=["new", "edit", "review"],
        default=None,
        help="三条核心入口：new(新拍筹备/出确认单) / edit(现成素材开剪) / review(发布数据复盘)",
    )
    g_entry.add_argument(
        "--mode",
        choices=[
            "full", "plan-only", "storyboard", "hook-sample", "lock-preview",
            "reedit-visuals", "relock-voice", "patch-lines", "render-locked",
            "code-video", "knowledge-animation",
        ],
        default=None,
        help="精细执行动作（plan-only 出确认单与看图选风格卡 / storyboard 图文分镜故事板 / hook-sample 开头真效果微试样 / full 全流程 / patch-lines 改几句 / reedit-visuals 只改画面）",
    )
    g_entry.add_argument(
        "--interaction-mode",
        choices=list(INTERACTION_MODES),
        default=DEFAULT_INTERACTION_MODE,
        help="协作节奏模式：balanced（默认：关键里程碑最多 3 次打扰，兼容全部既有脚本）| guided（引导共创：不限讨论打磨轮次，自动开启开剪前确认单门禁）| autopilot（全自动直出：极简确认直出成片）",
    )
    g_entry.add_argument(
        "--creative-brief",
        default=None,
        help="可选：6 锚点创作目标沟通单 00_creative_brief.json 路径（未传时自动认领项目目录已有文件，或结合账号常驻偏好自动回填）",
    )
    g_entry.add_argument(
        "--hook-sample-sec",
        type=float,
        default=6.0,
        help="hook-sample 模式：开头 100%% 真效果微试样目标时长（秒，默认 6.0，安全夹紧至 3.0~12.0 秒）",
    )
    g_entry.add_argument(
        "--single-episode",
        action="store_true",
        default=False,
        help="入口 1 (new)：零素材单集聚焦共创（先出 3 个具体事件选题挑 1 个，避免一次砸出 40+ 文件）",
    )
    g_entry.add_argument(
        "--pick",
        default="",
        help="入口 1 (new) 配合 --single-episode：选定 A/B/C（或 1/2/3）直接产出该集自然口播稿与手机拍摄卡",
    )
    g_entry.add_argument(
        "--creative-mode",
        choices=list(CREATIVE_MODES),
        default=None,
        help="创作模式：editorial（默认：风格作视觉 Design Tokens + 元素因果软边界 + 减法混音）| replica（1:1 像素硬锁 + 原草稿 legacy 音效契约）",
    )
    g_entry.add_argument(
        "--preset",
        choices=list(PIPELINE_PRESETS),
        default=None,
        help="快捷高频预设：quick（默认 editorial 快速直出 MP4）| editorial（标准创作模式）| replica（1:1 像素复刻模式）",
    )
    g_entry.add_argument("--track", choices=["store", "creator"], default="store", help="账号轨道：store(门店) / creator(个人博主)")
    g_entry.add_argument("--style-id", help="可选：套用风格谱模板 ID (style_01 ~ style_24)")
    g_entry.add_argument("--account", help="账号标识，自动隔离该账号参数基因/合规白名单/复盘日志/项目目录")
    g_entry.add_argument("--project-id", help="项目标识")
    g_entry.add_argument("--raw-dir", help="原始素材目录（严格只读，绝不向此目录写入任何加工文件）")
    g_entry.add_argument("--project-dir", help="可选：自定义加工项目目录（未传时自动落在 --workspace-root 下隔离目录）")
    g_entry.add_argument("--workspace-root", help="专属加工工作区根目录")
    g_entry.add_argument("--account-name", default="", help="入口 1：建议或已有账号名称")
    g_entry.add_argument(
        "--industry",
        default="general",
        help="入口 1：行业标识（general / catering / coffee_bakery / home_furnishing / auto_repair / beauty_salon / retail_apparel / fitness_sports / pet_service / medical_clinic / education_art / local_lifestyle）",
    )
    g_entry.add_argument("--stage", type=int, choices=[1, 2, 3], default=1, help="入口 1：账号成长阶段（1冷启动/2稳态成长/3成熟复购）")
    g_entry.add_argument("--offer", default="", help="入口 1：主打产品或服务（客户要买什么）")
    g_entry.add_argument("--topic", default="", help="入口 1：首轮聚焦话题")

    g_audio = parser.add_argument_group("2. 口播文案与音频锁轨")
    g_audio.add_argument("--script-json", help="口播或配音台词 JSON 文件")
    g_audio.add_argument("--voiceover", help="可选：独立纯音频主配音文件路径（.mp3/.m4a/.wav 等，不传时也会自动扫描素材目录内的配音音频）")
    g_audio.add_argument("--force-tts", action="store_true", help="强制使用文案生成 TTS 配音")
    g_audio.add_argument("--bgm", help="自定义 BGM 文件路径")
    g_audio.add_argument("--audio-palette", help="指定 editorial 声学套系 palette_id（未传 --bgm 时使用 audio_editorial/bgm/<palette_id>）")
    g_audio.add_argument(
        "--sfx-mode",
        choices=["legacy", "editorial"],
        default=None,
        help="音效模式：未显式指定时 editorial 模式默认 editorial（克制物理拟音），replica 模式默认 legacy（原草稿音效）",
    )
    g_audio.add_argument(
        "--mix-profile",
        choices=["auto", "legacy", "editorial"],
        default="auto",
        help="混音曲线：auto（默认随 sfx_mode 自动切换 editorial 减法混音 / legacy）| legacy | editorial",
    )
    g_audio.add_argument("--pause-sec", type=float, help="基准句间停顿，显式值覆盖账号配置 (0.14-0.32s)")
    g_audio.add_argument("--patch-json", help="patch-lines 模式：增量改句 JSON 路径（仅替换指定 sentence_id，不动其余原声）")
    g_audio.add_argument("--dialect", choices=["mandarin", "cantonese", "dialect"], default="mandarin", help="口播语种，用于转写与盲听复核")
    g_audio.add_argument("--store-anchor", help="门店听觉锚点（如门店名），用于热词与盲听核验")
    g_audio.add_argument("--multi-speaker", action="store_true", help="多人访谈/双人对话模式（禁止抑制第二人声音）")
    g_audio.add_argument("--whisper-model", help="可选：显式指定本地 faster-whisper 模型名称")
    g_audio.add_argument(
        "--asr-engine", choices=["auto", "sensevoice", "whisper"], default="auto",
        help="ASR 引擎：auto（默认，SenseVoice 优先，方言自判）/ sensevoice / whisper",
    )
    g_audio.add_argument(
        "--no-polish", action="store_true",
        help="不生成文案整理任务清单（ASR 逐字稿会直接进确认单，含口癖与重拍版本）",
    )

    g_visual = parser.add_argument_group("3. 画面剪辑、包装与导出")
    g_visual.add_argument("--j-cut-frames", type=int, default=None, help="句间 J-cut 声先入帧数 (默认 3，或由 --style-id 决定)")
    g_visual.add_argument("--subtitle-template", help="字幕模板 ID")
    g_visual.add_argument("--lut", help="调色 LUT 文件名")
    g_visual.add_argument("--prefer-broll-only", action="store_true", help="改画模式：尽量切换为纯 B-roll/代码补镜")
    g_visual.add_argument("--keep-edl", action="store_true", help="换风格/微调时保留已有 04_edl.json 选镜与花字文案，只刷新视觉层")
    g_visual.add_argument("--no-flower-text", action="store_true", help="关闭全部自动花字/巨字，仅保留干净字幕与音效")
    g_visual.add_argument("--raw-intel", help="可选：一手原材萃取 00_raw_intel.json 路径")
    g_visual.add_argument("--visual-index", help="可选：外部高精度镜头语义索引 00_visual_index.json 路径")
    g_visual.add_argument("--opening-title-previews", "--hook-variants", dest="hook_variants", type=int, default=1, help="生成片头标题条对比预览")
    g_visual.add_argument("--edit-profile", choices=["auto", *EDIT_PROFILES], default="auto")
    g_visual.add_argument("--benchmark", help="可选：对标视频路径")
    g_visual.add_argument("--sources-json", help="主张与原始材料对应表")
    g_visual.add_argument("--platform", help="制作目标平台，用于选择已启用的实验参数")
    g_visual.add_argument("--account-profile", help="可选：账号参数基因 account_profile.json 路径")
    g_visual.add_argument("--whitelist", help="可选：账号合规白名单 compliance_whitelist.json 路径")
    g_visual.add_argument("--licenses-json", help="可选：外部资产商用授权清单 licenses.json 路径")
    g_visual.add_argument("--exports", choices=EXPORT_CHOICES, help="auto 尝试两种工程并允许 MP4 降级，显式选择的工程进入必检")
    g_visual.add_argument("--agent", help="可选：显式指定当前运行智能体标识（如 cola 自动联动内置封面技能）")
    g_visual.add_argument(
        "--v6-director", action="store_true",
        help="显式启用 V6/V7 先音后画导演与动态花字舞台（默认 style_02 开启，传此参数可解锁 style_01/03/17）",
    )
    g_visual.add_argument(
        "--no-v6-director", action="store_true",
        help="显式关闭 V6 构图/导演阶段，强制退回 V5 既有规则路径（仅影响 style_02）",
    )
    g_visual.add_argument(
        "--director-plan", help="可选：外部 Agent 编写的 03b_director_plan.json 路径，校验通过后落盘复用",
    )
    g_visual.add_argument(
        "--pro-director", action="store_true",
        help="显式为 style_01/style_11 等非 style_02 风格以 native_style_mode=True 自动生成高阶导演总谱（提升剪辑与花字密度，不破坏原生风格）",
    )
    g_visual.add_argument(
        "--director-review-pause", action="store_true",
        help="生成构图画像与导演任务包后停下，留给大模型编写高级总谱，改完重跑续剪",
    )
    g_visual.add_argument(
        "--auto-critic-revise", action="store_true",
        help="初版出片审片后若需要修订，自动回写总谱并从 step4 重剪 1 轮（幂等，只修一次）",
    )
    g_visual.add_argument(
        "--no-vision-package", action="store_true",
        help="不自动准备「抽密帧 + 大模型判定拼版图」（跳过会让配镜没有画面依据）",
    )
    g_visual.add_argument(
        "--cover-photo",
        help="可选：指定本条视频封面主角照（PNG/JPG/HEIC），优先于视频盲截帧",
    )
    g_visual.add_argument(
        "--cover-group-photo",
        help="可选：指定本条活动/现场合照（PNG/JPG/HEIC），与主角照拼双焦点封面或作图2参考",
    )
    g_visual.add_argument(
        "--hero-photo",
        help="可选：指定并保存为当前账号常驻主角形象照，跨条次自动生效",
    )

    g_adv = parser.add_argument_group("4. 高级门禁、入口3动画与调试开关")
    g_adv.add_argument(
        "--non-interactive", action="store_true",
        help="非交互批跑模式：停点记为演练（rehearsal=True，也可设环境变量 SVS_NON_INTERACTIVE=1），不占用 3 次人工打断上限",
    )
    g_adv.add_argument("--require-plan-confirm", action="store_true", help="严格门禁：未先确认 00_confirm_plan.md 时暂停并输出确认单")
    g_adv.add_argument("--require-lock", action="store_true", help="正式渲染前强制校验 approval_lock.json 指纹锁")
    g_adv.add_argument(
        "--allow-style-deviation",
        action="store_true",
        help="默认关闭：出片前会校验是否 100%% 套用了所选风格的库标准，发现偏离即停下。"
             "只有用户明确同意偏离时才加这个开关，并在交付说明里写清改了哪几项",
    )
    g_adv.add_argument(
        "--allow-broll-mismatch",
        action="store_true",
        help="默认关闭：B-roll 选片要与台词语义对上（命中率 ≥45%% 且无依据占比 ≤25%%），不够即停。"
             "只有用户明确接受「画面和台词对不上」时才加这个开关",
    )
    g_adv.add_argument("--strict-asr", action="store_true", help="无本地 Whisper 模型时阻止 #21 通过")
    g_adv.add_argument("--sync-window", type=float, nargs=2, metavar=("START", "END"), help="可选：实测闪帧/测试音同步检测窗")
    g_adv.add_argument("--keep-temp", action="store_true", help="调试用：完工后保留大体积中间临时文件")
    g_adv.add_argument("--seal-days", type=float, default=7.0, help="自动温封存超过该天数未活跃的已完结旧项目（默认 7 天）")
    g_adv.add_argument("--max-cache-gb", type=float, default=15.0, help="账号共享规整缓存物理上限 GB（默认 15 GB，超限按 LRU 清理无引用缓存）")
    g_adv.add_argument("--simulate-jy-fail", action="store_true", help="测试剪映草稿失效降级保护")
    g_adv.add_argument("--simulate-hf-fail", action="store_true", help="测试 HyperFrames 草稿失效降级保护")
    g_adv.add_argument("--anim-title", default="知识讲解动画", help="knowledge-animation 模式：片名")
    g_adv.add_argument("--anim-idea", default="用直观画面看穿一个反常识规律", help="knowledge-animation 模式：核心命题")
    g_adv.add_argument("--anim-ratio", choices=["16x9", "9x16", "1x1", "3x4"], default="16x9", help="knowledge-animation 模式：画幅")
    g_adv.add_argument("--anim-font-mode", choices=["sans", "serif"], default="sans", help="knowledge-animation 模式：字幕与封面字体气质")
    g_adv.add_argument("--anim-blur", type=int, default=1, help="knowledge-animation 模式：运动模糊子帧数 (1=关闭, 8=电影级模糊)")
    g_adv.add_argument("--anim-lines-json", help="knowledge-animation 模式：可选自定义 lines.json（含分句与金句标记）")
    g_adv.add_argument("--anim-audio", help="knowledge-animation 模式：可选配音 WAV/M4A（先音后画对齐时间轴并动态压低 BGM）")
    g_adv.add_argument("--annotations", help="可选：review_player.html 导出的 annotations.json 批注文件路径（未传时自动探测 pipeline/annotations.json 与 out/annotations.json）")
    g_adv.add_argument("--code-spec", help="入口 3 (code-video)：已有 00_code_spec.json 路径")
    g_adv.add_argument("--code-html", help="入口 3 (code-video)：自定义程序动画 HTML 目录或入口 HTML 文件路径")
    g_adv.add_argument(
        "--code-backend",
        choices=["auto", "html", "pillow"],
        default="auto",
        help="入口 3 / 代码补镜渲染后端",
    )
    g_adv.add_argument(
        "--visual-preset",
        choices=list(OPUS_PRESET_IDS),
        default=None,
        help="入口 3 (code-video)：7 大美学视觉预设",
    )
    g_adv.add_argument(
        "--visual-engine",
        choices=["legacy", "opuscar"],
        default="legacy",
        help="无实拍视觉引擎：legacy（默认保护旧流程）| opuscar（连续摄影机、6 套内置物理材质与物理建模音景）；传入 --opuscar-style 时自动升档为 opuscar",
    )
    g_adv.add_argument(
        "--opuscar-style",
        default=None,
        help="物理材质或 99 款美学契约 slug（如 ink-wash / blueprint / risograph / archive-lighttable / watercolor / ascii-crt 或自建风格）",
    )
    g_adv.add_argument(
        "--card-renderer",
        choices=["legacy", "opuscar"],
        default="legacy",
        help="实拍动效卡片渲染器：legacy（默认）| opuscar（仅 editorial 共创模式且非 style_01、style_02、style_03、style_17 黄金风格时启用无框物理材质透明卡片与 0ms 拟音；replica 模式强制忽略）",
    )
    g_adv.add_argument(
        "--style-frames-only",
        action="store_true",
        default=False,
        help="无实拍模式前置预审：生成 00_treatment.json + 00_导演构想单.md + 00_style_frames_3up.png 供确认后即刻退出，不触发耗时全片渲染",
    )
    return parser


def _clamp_hook_sample_sec(raw_sec: Any, default: float = 6.0) -> float:
    """将 --hook-sample-sec 安全夹紧至 [3.0, 12.0] 秒区间。"""
    try:
        val = float(raw_sec) if raw_sec is not None else float(default)
    except (TypeError, ValueError):
        val = float(default)
    if not math.isfinite(val):
        val = float(default)
    return round(max(3.0, min(12.0, val)), 2)


def _cli_flag_present(flag: str, argv: Optional[List[str]] = None) -> bool:
    """判断命令行参数列表是否显式传入了指定 flag（支持 --flag val 与 --flag=val）。"""
    tokens = sys.argv[1:] if argv is None else list(argv)
    return any(tok == flag or tok.startswith(f"{flag}=") for tok in tokens)


def _cli_flag_value(flag: str, argv: Optional[List[str]] = None) -> Optional[str]:
    """提取命令行参数列表中显式传入的指定 flag 取值（未传入返回 None）。"""
    tokens = sys.argv[1:] if argv is None else list(argv)
    for i, tok in enumerate(tokens):
        if tok.startswith(f"{flag}="):
            return tok.split("=", 1)[1].strip()
        if tok == flag and i + 1 < len(tokens):
            return str(tokens[i + 1]).strip()
    return None


def resolve_interaction_mode(
    pipeline_dir: Path,
    cli_mode: Optional[str] = None,
    *,
    explicit_cli: bool = False,
) -> str:
    """解析并按需持久化协作节奏模式（guided / balanced / autopilot）。

    - CLI 显式传入 `--interaction-mode` 时调用 `workflow_guard.set_interaction_mode()` 持久化；
    - CLI 未显式传参时，若 `approval_lock.json` 已存在且持久化了合法模式则安全继承，
      否则回退 `"balanced"` 保护全部老脚本与既有回归测试。
    """
    pdir = Path(pipeline_dir)
    if explicit_cli:
        target = str(cli_mode or DEFAULT_INTERACTION_MODE).strip().lower()
        if target not in INTERACTION_MODES:
            raise ValueError(f"不支持的 interaction_mode={cli_mode!r}，仅支持 {INTERACTION_MODES}")
        set_interaction_mode(pdir, target)
        return target

    lock_p = pdir / LOCK_FILENAME
    if lock_p.is_file():
        st = _load_lock_state(pdir)
        persisted = str(st.get("interaction_mode") or "").strip().lower()
        if persisted in INTERACTION_MODES:
            return persisted

    raw = str(cli_mode or DEFAULT_INTERACTION_MODE).strip().lower()
    return raw if raw in INTERACTION_MODES else DEFAULT_INTERACTION_MODE


def should_require_plan_confirm(
    interaction_mode: str,
    *,
    require_plan_confirm: bool = False,
    non_interactive: bool = False,
) -> bool:
    """判断本次运行是否自动激活开剪前确认单门禁：
    - 显式 `--require-plan-confirm` 始终启用；
    - `guided` 模式且未传 `--non-interactive` 时自动激活，避免未确认 `00_confirm_plan.md` 即盲目全片渲染；
    - `balanced` / `autopilot` 保持既有老默认行为不变。
    """
    if require_plan_confirm:
        return True
    return str(interaction_mode or "").strip().lower() == "guided" and not bool(non_interactive)


def _resolve_and_sync_creative_brief(
    pipeline_dir: Path,
    *,
    explicit_brief_path: Optional[Path] = None,
    account_dir: Optional[Path] = None,
    cli_overrides: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """解析并同步 00_creative_brief.json 至 pipeline_dir：
    1. 显式传入 `--creative-brief`：校验文件存在，缺失字段可温和参考账号常驻偏好回填，并同步落盘到 pipeline_dir；
    2. 未传参但 `pipeline_dir / 00_creative_brief.json` 已存在：自动认领；
    3. 二者均不存在，但账号目录存在 `account_creative_prefs.json`：自动 `prefill_brief()` 回填并落盘；
    4. 均不存在时返回 None（零影响无沟通单的老流程）。
    """
    pdir = Path(pipeline_dir)
    dst_json = pdir / "00_creative_brief.json"
    prefs = load_account_prefs(Path(account_dir)) if account_dir is not None else {}

    if explicit_brief_path is not None:
        src_p = Path(explicit_brief_path).expanduser().resolve()
        if not src_p.is_file():
            raise FileNotFoundError(f"指定的创作目标沟通单不存在：{src_p}")
        raw_doc = read_json(src_p)
        if not isinstance(raw_doc, dict):
            raise ValueError(f"创作目标沟通单格式错误（必须为 JSON 对象）：{src_p}")
        merged = dict(raw_doc)
        if prefs:
            for k in ("goal", "audience", "tone", "duration_and_face", "platform_and_ref", "taboos", "industry", "offer"):
                if k not in merged and k in prefs:
                    merged[k] = prefs[k]
        saved = save_creative_brief(pdir, merged, strict=False)
        print(f"[pipeline] 已载入创作目标沟通单 -> {saved['brief_md']}")
        return saved["brief"]

    existing = load_creative_brief(pdir)
    if existing is not None:
        print(f"[pipeline] 已自动认领项目创作沟通单 -> {dst_json.name}")
        return existing

    if prefs:
        filled = prefill_brief(Path(account_dir), overrides=cli_overrides)
        saved = save_creative_brief(pdir, filled, strict=False)
        print(f"[pipeline] 已按账号常驻偏好自动回填创作沟通单 -> {saved['brief_md']}")
        return saved["brief"]

    return None


def _maybe_render_style_menu_card(
    pipeline_dir: Path,
    track: str,
    *,
    has_aroll: Optional[bool] = None,
    brief: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """生成 2×2 看图选风格对比卡（00_style_menu_card.jpg），结合创作沟通单置顶最契合款，异常安全降级不阻塞。"""
    pdir = Path(pipeline_dir)
    try:
        brief_doc = brief if isinstance(brief, dict) else load_creative_brief(pdir)
        if has_aroll is None:
            brief_face = str(((brief_doc or {}).get("duration_and_face") or {}).get("face_mode") or "").strip().lower()
            if brief_face == "faceless":
                eff_has_aroll = False
            else:
                mf_p = pdir / "01_manifest.json"
                if mf_p.is_file():
                    items = (read_json(mf_p) or {}).get("items") or []
                    if items:
                        eff_has_aroll = any(
                            x.get("role") == "a_roll"
                            and x.get("video_grade", "usable") != "ng"
                            and x.get("usable", True) is not False
                            for x in items
                        )
                    else:
                        eff_has_aroll = True
                else:
                    eff_has_aroll = True
        else:
            eff_has_aroll = bool(has_aroll)

        lib_doc = load_library()
        out_jpg = pdir / "00_style_menu_card.jpg"
        render_style_menu_card(
            lib_doc,
            track,
            out_jpg,
            has_aroll=eff_has_aroll,
            brief=brief_doc,
        )
        return out_jpg if out_jpg.is_file() else None
    except Exception as exc:
        print(f"[plan-only] [WARN] 生成 2×2 风格对比卡失败（已安全降级不阻塞主流程）：{exc}")
        return None


def _has_valid_master_wav(pipeline_dir: Path) -> bool:
    """检查 08_mixed_master.wav（或 08_mix_metrics.json 指向的混音母带）是否已就绪。"""
    pdir = Path(pipeline_dir)
    if (pdir / "08_mixed_master.wav").is_file():
        return True
    mm_p = pdir / "08_mix_metrics.json"
    if mm_p.is_file():
        try:
            mm = read_json(mm_p) or {}
            mw = str(mm.get("master_wav") or "").strip()
            if mw and Path(mw).is_file():
                return True
        except Exception:
            pass
    return False


def _ensure_edl_ready_for_preview_mode(
    pipeline_dir: Path,
    *,
    ensure_raw_fn: Callable[[], Path],
    run_inventory_fn: Callable[[Path], None],
    ws: Dict[str, Any],
    project_dir: Path,
    raw_dir: Path,
    args: argparse.Namespace,
    active_style_id: Optional[str],
    j_cut_frames: int,
    eff_prefer_broll_only: bool,
    account_profile: Optional[Dict[str, Any]],
    edit_profile: str,
    bgm_p: Optional[Path],
    script_p: Optional[Path],
    voiceover_p: Optional[Path],
    whitelist_path: Optional[Path],
    non_interactive: bool,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """确保前置步骤就绪至 04_edl.json（已有合法 04_edl.json 直接复用），返回 (rebuilt_edl, v6_info)。"""
    edl_p = pipeline_dir / "04_edl.json"
    if edl_p.is_file():
        try:
            existing_edl = read_json(edl_p)
            if isinstance(existing_edl, dict) and isinstance(existing_edl.get("clips"), list):
                return False, None
        except Exception:
            pass

    if not (pipeline_dir / "03_audio_events.json").is_file():
        eff_raw: Optional[Path] = None
        if not (pipeline_dir / "01_manifest.json").is_file():
            eff_raw = ensure_raw_fn()
            run_inventory_fn(eff_raw)
            if not args.no_vision_package:
                _ensure_vision_package(eff_raw, pipeline_dir)
            run_step1([eff_raw], pipeline_dir, shared_cache_dir=ws.get("shared_cache_dir"), voiceover_path=voiceover_p)
        if not (pipeline_dir / "02_transcript.json").is_file():
            gloss_dirs = [eff_raw, project_dir] if eff_raw is not None else ([raw_dir, project_dir] if raw_dir.is_dir() else [project_dir])
            run_step2(
                pipeline_dir,
                track=args.track,
                script_json_path=script_p,
                force_tts=args.force_tts,
                whisper_model=args.whisper_model,
                asr_engine=args.asr_engine,
                whitelist_path=whitelist_path,
                dialect=args.dialect,
                store_anchor=args.store_anchor,
                multi_speaker=args.multi_speaker,
                glossary_dirs=gloss_dirs,
            )
            if not args.no_polish:
                _ensure_polish_package(pipeline_dir)
            record_milestone(pipeline_dir, "stop1_script", "Step 2 脚本转写与合规门禁完成")
        run_step3(
            pipeline_dir,
            track=args.track,
            bgm_path=bgm_p,
            pause_sec=args.pause_sec,
            account_profile=account_profile,
            audio_palette=args.audio_palette,
        )
        record_milestone(pipeline_dir, "stop2_blind_audio", "Step 3 盲听锁定音轨完成")
    elif (pipeline_dir / "01_manifest.json").is_file():
        _ensure_reedit_dependencies(
            pipeline_dir,
            track=args.track,
            bgm_p=bgm_p,
            pause_sec=args.pause_sec,
            account_profile=account_profile,
            preserve_locked_audio=True,
            whitelist_path=whitelist_path,
            audio_palette=args.audio_palette,
        )

    eff_director_plan = _maybe_prepare_pro_director_plan(
        pipeline_dir,
        style_id=active_style_id,
        pro_director=args.pro_director,
        no_v6_director=args.no_v6_director,
        director_plan_path=args.director_plan,
    )
    v6_active = _v6_style_active(active_style_id, args.v6_director, args.no_v6_director, eff_director_plan)
    v6_info: Optional[Dict[str, Any]] = None
    v6_ready = False
    if v6_active and (pipeline_dir / "03_audio_events.json").is_file():
        v6_info = _prepare_v6_director(
            pipeline_dir, active_style_id, eff_director_plan, False, False,
        )
        v6_ready = True
    use_kinetic_stage = v6_ready and (
        active_style_id == "style_02"
        or args.v6_director
        or args.pro_director
        or not bool((v6_info or {}).get("native_style_mode"))
    )
    step4_kwargs: Dict[str, Any] = dict(
        track=args.track,
        j_cut_frames=j_cut_frames,
        prefer_broll_only=eff_prefer_broll_only,
        style_id=active_style_id,
        account_profile=account_profile,
        edit_profile=edit_profile,
        enforce_broll_gate=True,
        allow_broll_mismatch=args.allow_broll_mismatch,
    )
    if use_kinetic_stage:
        step4_kwargs["enable_v6_director"] = True
    run_step4(pipeline_dir, **step4_kwargs)
    return True, v6_info


def _run_storyboard_mode(
    pipeline_dir: Path,
    *,
    ensure_raw_fn: Callable[[], Path],
    run_inventory_fn: Callable[[Path], None],
    ws: Dict[str, Any],
    project_dir: Path,
    raw_dir: Path,
    args: argparse.Namespace,
    active_style_id: Optional[str],
    j_cut_frames: int,
    eff_prefer_broll_only: bool,
    account_profile: Optional[Dict[str, Any]],
    edit_profile: str,
    bgm_p: Optional[Path],
    script_p: Optional[Path],
    voiceover_p: Optional[Path],
    whitelist_path: Optional[Path],
    non_interactive: bool,
) -> Dict[str, Any]:
    """--mode storyboard 闭环：就绪至 04_edl.json（已有则复用）-> 输出图文分镜故事板，绝不跑全片渲染。"""
    rebuilt_edl, _ = _ensure_edl_ready_for_preview_mode(
        pipeline_dir,
        ensure_raw_fn=ensure_raw_fn,
        run_inventory_fn=run_inventory_fn,
        ws=ws,
        project_dir=project_dir,
        raw_dir=raw_dir,
        args=args,
        active_style_id=active_style_id,
        j_cut_frames=j_cut_frames,
        eff_prefer_broll_only=eff_prefer_broll_only,
        account_profile=account_profile,
        edit_profile=edit_profile,
        bgm_p=bgm_p,
        script_p=script_p,
        voiceover_p=voiceover_p,
        whitelist_path=whitelist_path,
        non_interactive=non_interactive,
    )
    if not rebuilt_edl:
        print("[storyboard] 检测到已有 04_edl.json，直接复用并生成图文分镜故事板（跳过全片渲染）")
    sb_res = build_storyboard_sheet(pipeline_dir)
    record_stop_once(
        pipeline_dir,
        "stop1b_storyboard",
        f"已产出 {sb_res['panel_count']} 格图文分镜故事板（待逐格确认镜头搭配）",
        rehearsal=non_interactive,
    )
    record_milestone(pipeline_dir, "stop1b_storyboard", f"已产出 {sb_res['panel_count']} 格图文分镜故事板")
    set_dialogue_stage(
        pipeline_dir,
        "storyboard",
        f"已生成 {sb_res['panel_count']} 格图文分镜故事板，等待确认画面顺序",
    )
    prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
    print(f"[storyboard] 已生成图文分镜故事板 -> {sb_res['sheet_jpg']} & {sb_res['storyboard_md']}")
    print("\n" + prog_card["markdown_card"])
    return sb_res


def _run_hook_sample_mode(
    pipeline_dir: Path,
    *,
    ensure_raw_fn: Callable[[], Path],
    run_inventory_fn: Callable[[Path], None],
    ws: Dict[str, Any],
    project_dir: Path,
    raw_dir: Path,
    args: argparse.Namespace,
    active_style_id: Optional[str],
    j_cut_frames: int,
    subtitle_template: Optional[str],
    lut_name: Optional[str],
    eff_prefer_broll_only: bool,
    account_profile: Optional[Dict[str, Any]],
    edit_profile: str,
    bgm_p: Optional[Path],
    script_p: Optional[Path],
    voiceover_p: Optional[Path],
    whitelist_path: Optional[Path],
    licenses_path: Optional[Path],
    non_interactive: bool,
) -> Dict[str, Any]:
    """--mode hook-sample 闭环：确保 Step 4-8 就绪后快速渲染 100% 真效果 09_hook_sample.mp4 + .json。"""
    eff_sec = _clamp_hook_sample_sec(getattr(args, "hook_sample_sec", 6.0))
    rebuilt_edl, v6_info = _ensure_edl_ready_for_preview_mode(
        pipeline_dir,
        ensure_raw_fn=ensure_raw_fn,
        run_inventory_fn=run_inventory_fn,
        ws=ws,
        project_dir=project_dir,
        raw_dir=raw_dir,
        args=args,
        active_style_id=active_style_id,
        j_cut_frames=j_cut_frames,
        eff_prefer_broll_only=eff_prefer_broll_only,
        account_profile=account_profile,
        edit_profile=edit_profile,
        bgm_p=bgm_p,
        script_p=script_p,
        voiceover_p=voiceover_p,
        whitelist_path=whitelist_path,
        non_interactive=non_interactive,
    )

    card_policy = resolve_effective_card_renderer(
        getattr(args, "card_renderer", "legacy"),
        creative_mode=args.creative_mode,
        style_id=active_style_id,
        opuscar_style=getattr(args, "opuscar_style", None),
    )
    if str(getattr(args, "card_renderer", "legacy") or "legacy").strip().lower() == "opuscar" and not card_policy["enabled"]:
        print(f"[hook-sample] 卡片隔离护栏生效（{card_policy['reason']}）：已安全忽略 --card-renderer opuscar。")

    has_subs = (pipeline_dir / "05_subtitles.json").is_file()
    has_pkg = (pipeline_dir / "06_packaging.json").is_file()
    has_color = (pipeline_dir / "07_color_plan.json").is_file()
    has_master = _has_valid_master_wav(pipeline_dir)
    force_refresh_visual = bool(
        (
            _cli_flag_present("--style-id")
            or _cli_flag_present("--subtitle-template")
            or _cli_flag_present("--lut")
            or _cli_flag_present("--card-renderer")
            or bool(args.no_flower_text)
        )
        and (pipeline_dir / "03_audio_events.json").is_file()
    )

    need_subs = rebuilt_edl or (not has_subs) or force_refresh_visual
    need_pkg = rebuilt_edl or (not has_pkg) or force_refresh_visual
    need_color = rebuilt_edl or (not has_color) or force_refresh_visual
    need_master = not has_master

    if card_policy.get("enabled"):
        _apply_opuscar_card_directive_to_edl(pipeline_dir, card_policy)

    if need_subs or need_pkg or need_color or need_master:
        _persist_applied_creative_mode(pipeline_dir, args.creative_mode)
        _record_cli_style_choices(pipeline_dir, active_style_id, subtitle_template, lut_name)
        v6_ready = bool(v6_info) or _v6_director_enabled(pipeline_dir, args.v6_director, active_style_id)
        suppress_native_subtitles = v6_ready and (
            active_style_id == "style_02"
            or args.v6_director
            or not bool((v6_info or {}).get("native_style_mode"))
        )
        use_kinetic_stage = v6_ready and (
            active_style_id == "style_02"
            or args.v6_director
            or args.pro_director
            or not bool((v6_info or {}).get("native_style_mode"))
        )
        if need_subs:
            run_step5(
                pipeline_dir,
                track=args.track,
                template_id=subtitle_template,
                enable_v6_director=bool(suppress_native_subtitles),
            )
        if need_pkg:
            step6_kwargs: Dict[str, Any] = dict(
                style_id=active_style_id,
                no_flower_text=args.no_flower_text,
                keep_manual_texts=bool(args.keep_edl),
                no_v6_director=args.no_v6_director,
                sfx_mode=args.sfx_mode,
                audio_palette=args.audio_palette,
            )
            if use_kinetic_stage:
                step6_kwargs["enable_v6_director"] = True
            run_step6(pipeline_dir, **step6_kwargs)
            if card_policy.get("enabled"):
                _apply_opuscar_card_directive_to_packaging(pipeline_dir, card_policy)
        if need_color:
            run_step7(pipeline_dir, track=args.track, lut_name=lut_name, style_id=active_style_id)
        if need_master:
            run_step8(
                pipeline_dir,
                licenses_path=licenses_path,
                out_dir=(ws or {}).get("out_dir"),
                mix_profile=args.mix_profile,
            )

    sample_res = render_hook_sample(pipeline_dir, duration_sec=eff_sec)
    record_stop_once(
        pipeline_dir,
        "stop2b_hook_sample",
        f"已产出开头 {sample_res['duration_sec']} 秒 100% 真效果微试样（待看片确认）",
        rehearsal=non_interactive,
    )
    record_milestone(
        pipeline_dir,
        "stop2b_hook_sample",
        f"已产出开头 {sample_res['duration_sec']} 秒真效果微试样",
    )
    set_dialogue_stage(
        pipeline_dir,
        "hook_sample",
        f"已生成开头 {sample_res['duration_sec']} 秒真效果微试样，等待确认画面与风格效果",
    )
    prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
    print(
        f"[hook-sample] 已生成开头 {sample_res['duration_sec']} 秒 100% 真效果微试样 -> "
        f"{sample_res['output_mp4']} ({sample_res['metadata_json']})"
    )
    print("\n" + prog_card["markdown_card"])
    return sample_res


def resolve_runtime_modes(
    args: argparse.Namespace,
    argv: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """统一解析 --preset / --creative-mode / --sfx-mode / --mix-profile / --interaction-mode / --visual-engine / --card-renderer 的优先级与默认值。"""
    preset = getattr(args, "preset", None)
    explicit_creative = getattr(args, "creative_mode", None)
    if explicit_creative in CREATIVE_MODES:
        creative_mode = str(explicit_creative)
    elif preset == "replica":
        creative_mode = "replica"
    else:
        creative_mode = "editorial"

    explicit_sfx = getattr(args, "sfx_mode", None)
    if explicit_sfx in ("legacy", "editorial"):
        sfx_mode = str(explicit_sfx)
    elif creative_mode == "replica":
        sfx_mode = "legacy"
    else:
        sfx_mode = "editorial"

    mix_profile = str(getattr(args, "mix_profile", "auto") or "auto").strip().lower()
    if mix_profile not in ("auto", "legacy", "editorial"):
        mix_profile = "auto"
    resolved_mix_profile = sfx_mode if mix_profile == "auto" else mix_profile

    exports = getattr(args, "exports", None)
    if exports is None and preset == "quick":
        exports = "mp4"

    raw_im = str(getattr(args, "interaction_mode", DEFAULT_INTERACTION_MODE) or DEFAULT_INTERACTION_MODE).strip().lower()
    interaction_mode = raw_im if raw_im in INTERACTION_MODES else DEFAULT_INTERACTION_MODE
    hook_sample_sec = _clamp_hook_sample_sec(getattr(args, "hook_sample_sec", 6.0))

    opuscar_style = str(getattr(args, "opuscar_style", "") or "").strip() or None
    raw_ve = str(getattr(args, "visual_engine", "legacy") or "legacy").strip().lower()
    if raw_ve not in ("legacy", "opuscar"):
        raw_ve = "legacy"
    explicit_ve_val = _cli_flag_value("--visual-engine", argv)
    explicit_ve_legacy = str(explicit_ve_val or "").strip().lower() == "legacy"
    if opuscar_style and raw_ve != "opuscar" and not explicit_ve_legacy:
        visual_engine = "opuscar"
    else:
        visual_engine = raw_ve

    raw_cr = str(getattr(args, "card_renderer", "legacy") or "legacy").strip().lower()
    card_renderer = raw_cr if raw_cr in ("legacy", "opuscar") else "legacy"
    if creative_mode == "replica" and card_renderer == "opuscar":
        card_renderer = "legacy"
    style_frames_only = bool(getattr(args, "style_frames_only", False))

    return {
        "preset": preset,
        "creative_mode": creative_mode,
        "sfx_mode": sfx_mode,
        "mix_profile": mix_profile,
        "resolved_mix_profile": resolved_mix_profile,
        "exports": exports,
        "interaction_mode": interaction_mode,
        "hook_sample_sec": hook_sample_sec,
        "visual_engine": visual_engine,
        "opuscar_style": opuscar_style,
        "card_renderer": card_renderer,
        "style_frames_only": style_frames_only,
    }


def main() -> None:
    if os.environ.get("SVS_POLITE_MODE") == "1":
        apply_polite_process_priority()
    parser = build_argument_parser()
    args = parser.parse_args()
    runtime_modes = resolve_runtime_modes(args)
    args.creative_mode = runtime_modes["creative_mode"]
    args.sfx_mode = runtime_modes["sfx_mode"]
    args.mix_profile = runtime_modes["mix_profile"]
    args.visual_engine = runtime_modes["visual_engine"]
    args.opuscar_style = runtime_modes["opuscar_style"]
    args.card_renderer = runtime_modes["card_renderer"]
    args.style_frames_only = runtime_modes["style_frames_only"]
    if args.exports is None and runtime_modes["exports"] is not None:
        args.exports = runtime_modes["exports"]
    non_interactive = bool(args.non_interactive or os.environ.get("SVS_NON_INTERACTIVE") == "1")
    print(
        f"[pipeline] 创作模式={args.creative_mode}"
        + (f" (preset={runtime_modes['preset']})" if runtime_modes.get("preset") else "")
        + f" | 音效={args.sfx_mode} | 混音={args.mix_profile}->{runtime_modes['resolved_mix_profile']}"
        + (f" | 视觉引擎={args.visual_engine}" if args.visual_engine != "legacy" else "")
        + (f" ({args.opuscar_style})" if args.opuscar_style else "")
        + (f" | 卡片={args.card_renderer}" if args.card_renderer != "legacy" else "")
    )
    if args.mode is None:
        if args.entry == "new":
            args.mode = "plan-only"
        else:
            args.mode = "full"

    ws = resolve_workspace_paths(
        account=args.account,
        project_id=args.project_id,
        project_dir=Path(args.project_dir) if args.project_dir else None,
        raw_dir=Path(args.raw_dir) if args.raw_dir else None,
        workspace_root=Path(args.workspace_root) if args.workspace_root else None,
    )
    if args.entry == "review":
        from content_log_review import generate_weekly_review
        try:
            rev = generate_weekly_review(ws["content_log_dir"], track=args.track)
            print(f"[review] 周复盘已生成 -> {rev.get('weekly_review_md')}")
        except ValueError as exc:
            print(f"[review] {exc} 请先用 scripts/content_log_review.py --add-json 补录已发布视频数据（可附 09_publish_ops.md 的归因码）。")
        return
    project_dir = ws["project_dir"]
    raw_dir = ws["raw_dir"]
    pipeline_dir = ws["pipeline_dir"]
    pipeline_dir.mkdir(parents=True, exist_ok=True)

    # 三档协作节奏模式解析（CLI 显式传入持久化；未传时安全继承 approval_lock.json，默认 balanced）
    explicit_im = _cli_flag_present("--interaction-mode")
    interaction_mode = resolve_interaction_mode(
        pipeline_dir,
        args.interaction_mode,
        explicit_cli=explicit_im,
    )
    args.interaction_mode = interaction_mode
    args.hook_sample_sec = _clamp_hook_sample_sec(getattr(args, "hook_sample_sec", 6.0))
    eff_require_plan_confirm = should_require_plan_confirm(
        interaction_mode,
        require_plan_confirm=bool(args.require_plan_confirm),
        non_interactive=non_interactive,
    )

    # 6 锚点创作目标沟通单解析与自动认领/回填（无沟通单且无账号偏好时零影响）
    brief_cli_overrides: Dict[str, Any] = {}
    if args.topic:
        brief_cli_overrides["topic"] = args.topic
    if args.offer:
        brief_cli_overrides["offer"] = args.offer
    if args.industry and args.industry != "general":
        brief_cli_overrides["industry"] = args.industry
    if args.platform:
        brief_cli_overrides["platform_and_ref"] = {"platform": args.platform}
    creative_brief_obj = _resolve_and_sync_creative_brief(
        pipeline_dir,
        explicit_brief_path=Path(args.creative_brief) if args.creative_brief else None,
        account_dir=ws.get("account_dir"),
        cli_overrides=brief_cli_overrides,
    )

    cover_photo_p = Path(args.cover_photo).expanduser().resolve() if args.cover_photo else None
    cover_group_photo_p = Path(args.cover_group_photo).expanduser().resolve() if args.cover_group_photo else None
    hero_photo_p = Path(args.hero_photo).expanduser().resolve() if args.hero_photo else None
    for opt_lbl, opt_p in (
        ("--cover-photo", cover_photo_p),
        ("--cover-group-photo", cover_group_photo_p),
        ("--hero-photo", hero_photo_p),
    ):
        if opt_p is not None and not opt_p.is_file():
            raise FileNotFoundError(f"指定的 {opt_lbl} 文件不存在：{opt_p}")
    if hero_photo_p is not None and ws.get("account_dir"):
        acc_cov_cfg = Path(ws["account_dir"]) / "account_cover_config.json"
        write_json(acc_cov_cfg, {"hero_photo": str(hero_photo_p)})
    if any(x is not None for x in (cover_photo_p, cover_group_photo_p, hero_photo_p)):
        proj_cov_cfg_p = pipeline_dir / "00_cover_config.json"
        existing_cov = read_json(proj_cov_cfg_p) if proj_cov_cfg_p.is_file() else {}
        new_cov = dict(existing_cov) if isinstance(existing_cov, dict) else {}
        if cover_photo_p is not None:
            new_cov["cover_photo"] = str(cover_photo_p)
            if cover_group_photo_p is None:
                new_cov.pop("cover_group_photo", None)
        if cover_group_photo_p is not None:
            new_cov["cover_group_photo"] = str(cover_group_photo_p)
        if hero_photo_p is not None:
            new_cov["hero_photo"] = str(hero_photo_p)
        write_json(proj_cov_cfg_p, new_cov)
    previous_qa = pipeline_dir / "10_qa_report.json"
    previous_delivery = read_json(previous_qa) if previous_qa.is_file() else {}
    if args.exports is None:
        args.exports = previous_delivery.get("export_mode", "auto")
    if ws.get("workspace_fallback"):
        print(f"[workspace] {ws['workspace_fallback']}")
        print(f"[workspace] 所有过程文件都在这一个目录下 -> {project_dir.parent if project_dir.parent.name else project_dir}")
    if ws["redirected_from_raw"]:
        print(f"[workspace] 检测到加工目录与原素材目录重叠，已强制隔离至专属工作区 -> {project_dir}")
    else:
        print(f"[workspace] 账号={ws['account_slug']} | 加工目录={project_dir} | 原素材只读源={raw_dir}")

    account_profile: Optional[Dict[str, Any]] = None
    track_profile = ws["content_log_dir"] / f"account_profile_{args.track}.json"
    prof_path = Path(args.account_profile) if args.account_profile else (
        track_profile if track_profile.is_file() else ws["account_profile_path"]
    )
    if prof_path.exists():
        profile = read_json(prof_path)
        scope_matches = (
            not profile.get("platform")
            or args.platform is None
            or str(profile["platform"]).casefold() == str(args.platform).casefold()
        )
        if args.account_profile or (profile.get("track", "store") == args.track and scope_matches):
            account_profile = profile
            print(f"[pipeline] 已载入账号参数 ({ws['account_slug']}/{args.track}) -> {prof_path.name}")
    if args.pause_sec is None:
        args.pause_sec = 0.20
    elif account_profile:
        account_profile = {key: value for key, value in account_profile.items() if key != "pause_sec"}

    if args.sources_json:
        import_sources(Path(args.sources_json), pipeline_dir)
    previous_edl = pipeline_dir / "04_edl.json"
    edit_profile = args.edit_profile
    if edit_profile == "auto":
        edit_profile = ("explainer" if args.mode == "code-video" else
                        read_json(previous_edl).get("edit_profile", "talking") if
                        args.mode in ("reedit-visuals", "relock-voice", "storyboard", "hook-sample") and previous_edl.is_file() else "talking")
    lock_files = []
    locked_before = []
    if args.mode == "reedit-visuals":
        ae_check_p = pipeline_dir / "03_audio_events.json"
        if not ae_check_p.is_file():
            raise FileNotFoundError("reedit-visuals 模式要求 03_audio_events.json 已锁定存在。")
        audio_events = read_json(ae_check_p)
        lock_files = [Path(audio_events[key]) if audio_events.get(key) else pipeline_dir / fallback
                      for key, fallback in (("locked_voice_wav", "03_locked_voice.wav"), ("locked_bgm_wav", "03_locked_bgm.wav"))]
        missing_lf = [str(p) for p in lock_files if not p.is_file()]
        if missing_lf:
            raise FileNotFoundError(f"只改画面模式缺少已锁定音轨文件：{', '.join(missing_lf)}")
        locked_before = [sha256_file(path) for path in lock_files]

    whitelist_path = Path(args.whitelist) if args.whitelist else ws["compliance_whitelist_path"]
    licenses_path = Path(args.licenses_json) if args.licenses_json else None
    visual_index_path = Path(args.visual_index) if args.visual_index else None
    if visual_index_path is None:
        # 没显式指定就自动认领 Agent 的逐帧判定（tag_frames --apply 的产物）。
        # 没有这一步，Agent 判完画面也回不了配镜链：
        # `00_frame_semantics.json` 全仓无消费者，配镜只认 `--visual-index` 与《素材说明》。
        visual_index_path = _discover_agent_visual_index(pipeline_dir)

    raw_intel_obj: Optional[Dict[str, Any]] = None
    if args.raw_intel and Path(args.raw_intel).exists():
        dst_intel = pipeline_dir / "00_raw_intel.json"
        if Path(args.raw_intel).resolve() != dst_intel.resolve():
            shutil.copy2(args.raw_intel, dst_intel)
        raw_intel_obj = read_json(dst_intel)

    prof_pref_style = (
        account_profile.get("preferred_style_id")
        if (account_profile and account_profile.get("sample_sufficient") is True)
        else None
    )
    edl_existing_style: Optional[str] = None
    if args.mode in ("storyboard", "hook-sample", "reedit-visuals", "render-locked") and previous_edl.is_file():
        try:
            edl_existing_style = str((read_json(previous_edl) or {}).get("style_id") or "").strip() or None
        except Exception:
            edl_existing_style = None
    active_style_id = (
        args.style_id
        or load_style_applied(pipeline_dir)
        or edl_existing_style
        or prof_pref_style
        or ("style_01" if args.track == "store" else "style_11")
    )
    j_cut_frames = 3 if args.j_cut_frames is None else int(args.j_cut_frames)
    subtitle_template = args.subtitle_template
    lut_name = args.lut
    bgm_p = Path(args.bgm) if args.bgm else None
    active_style_entry: Optional[Dict[str, Any]] = None

    if active_style_id and args.mode != "knowledge-animation":
        lib_once = load_library()
        rt_cfg = resolve_style_runtime_config(active_style_id)
        active_style_entry = load_style_spectrum_entry(active_style_id)
        if not subtitle_template:
            subtitle_template = rt_cfg["subtitle_template"]
        if not lut_name:
            lut_name = rt_cfg["lut_file"]
        if args.j_cut_frames is None:
            j_cut_frames = int(rt_cfg["j_cut_frames"])  # 严格保留 0 帧直切，禁止 `or 3` 吞掉
        if args.mode != "render-locked":
            applied_p = apply_to_pipeline(lib_once, active_style_id, pipeline_dir)
            applied_obj = read_json(applied_p)
            applied_obj["creative_mode"] = args.creative_mode
            if args.j_cut_frames is not None or args.subtitle_template or args.lut:
                applied_obj["subtitle_template"] = subtitle_template
                applied_obj["lut_file"] = lut_name
                applied_obj["j_cut_frames"] = j_cut_frames
            write_json(applied_p, applied_obj)
        if bgm_p is None and not getattr(args, "audio_palette", None):
            try:
                from vibe_sound import get_style_sound_profile
                v_prof = get_style_sound_profile(active_style_id)
                if v_prof and v_prof.get("bgm_wav") and Path(v_prof["bgm_wav"]).exists():
                    bgm_p = Path(v_prof["bgm_wav"])
            except Exception:
                pass
        print(
            f"[pipeline] 已挂载风格 {active_style_id} ({rt_cfg['style_name_cn']}) -> "
            f"字幕={subtitle_template}, 调色={lut_name}, 声画错切={j_cut_frames}帧"
        )

    if args.edit_profile == "auto" and args.mode in ("full", "lock-preview") and active_style_entry:
        med_sec = float((active_style_entry.get("shot_distribution") or {}).get("median_sec") or 1.5)
        b_tgt = float(active_style_entry.get("broll_overlay_ratio_target") or 0.5)
        if med_sec >= 2.2 or b_tgt >= 0.90:
            edit_profile = "documentary"
    eff_prefer_broll_only = bool(
        args.prefer_broll_only
        or float((active_style_entry or {}).get("broll_overlay_ratio_target") or 0.5) >= 0.995
    )

    script_p = Path(args.script_json) if args.script_json else None
    if script_p and script_p.exists():
        _run_script_prelint(script_p, pipeline_dir, raw_intel=raw_intel_obj)
    voiceover_p = Path(args.voiceover) if getattr(args, "voiceover", None) else None
    if voiceover_p is not None and not voiceover_p.is_file():
        raise FileNotFoundError(f"指定的独立配音文件不存在：{voiceover_p}")
    bench_p = Path(args.benchmark) if args.benchmark else None

    def _ensure_effective_raw_dir() -> Path:
        has_media = raw_dir.is_dir() and any(
            p.is_file()
            and (p.suffix.lower() in MEDIA_EXTS or p.suffix.lower() in AUDIO_EXTS)
            and not any(part.startswith(".") for part in p.relative_to(raw_dir).parts)
            for p in raw_dir.rglob("*")
        )
        if has_media:
            return raw_dir
        if args.raw_dir:
            raise FileNotFoundError(f"指定的原素材目录没有可用视频或配音素材：{raw_dir}")
        demo_dir = project_dir / "_demo_raw_media"
        if not (demo_dir.is_dir() and any(p.is_file() and p.suffix.lower() in MEDIA_EXTS for p in demo_dir.rglob("*"))):
            print("[pipeline] 未检测到原始素材，正在专属工作区内生成演示素材包（零写入原目录）...")
            generate_demo_media_pack(demo_dir, style_id=active_style_id)
        return demo_dir

    def _run_inventory_if_needed(src_raw: Path) -> None:
        raw_intel_p = pipeline_dir / "00_raw_intel.json"
        raw_intel = read_json(raw_intel_p) if raw_intel_p.is_file() else None
        contact_jpg = pipeline_dir / "00_contact_sheet.jpg"
        inv = inventory_directory(
            src_raw, args.track,
            raw_intel=raw_intel,
            contact_sheet_path=contact_jpg,
            visual_index_path=visual_index_path,
            shared_cache_dir=ws.get("shared_cache_dir"),
            voiceover_path=voiceover_p,
        )
        write_json(pipeline_dir / "00_inventory.json", inv)
        write_json(pipeline_dir / "00_shot_log.json", build_shot_log_dict(inv))
        (pipeline_dir / "00_inventory.md").write_text(render_markdown_summary(inv), encoding="utf-8")

    # 按模式播报中文等待耗时预期，让用户全程有明确心理预期
    _eta_stage_map = {
        "plan-only": "inventory",
        "storyboard": "inventory",
        "hook-sample": "render_final",
        "full": "full_edit",
        "lock-preview": "full_edit",
        "reedit-visuals": "render_final",
        "patch-lines": "render_final",
        "knowledge-animation": "knowledge_animation",
        "code-video": "code_video",
        "render-locked": "render_final",
    }
    _eta_info = estimate_task_eta(_eta_stage_map.get(args.mode, "full_edit"), duration_sec=35.0, clip_count=6)
    print(f"[ETA] 当前模式={args.mode} | 预计完成耗时：{_eta_info['eta_cn']}（{_eta_info['note']}）")

    if args.mode == "render-locked":
        code_lk, msg_lk, _ = verify_lock(pipeline_dir)
        if code_lk != 0:
            raise RuntimeError(f"哈希锁校验失败，阻断正式渲染：{msg_lk}")
        _ensure_reedit_dependencies(pipeline_dir, track=args.track, bgm_p=bgm_p, pause_sec=args.pause_sec, account_profile=account_profile, preserve_locked_audio=True, whitelist_path=whitelist_path)
        res = _render_and_verify_only(
            pipeline_dir=pipeline_dir,
            track=args.track,
            benchmark=bench_p,
            simulate_jy_fail=args.simulate_jy_fail,
            simulate_hf_fail=args.simulate_hf_fail,
            dialect=args.dialect,
            store_anchor=args.store_anchor,
            require_lock=True,
            strict_asr=args.strict_asr,
            export_mode=args.exports,
            hook_variants=args.hook_variants,
            ws=ws,
            sync_window=args.sync_window,
            style_id=active_style_id,
            v6_director=_v6_style_active(active_style_id, args.v6_director, args.no_v6_director, args.director_plan),
            v6_disabled=args.no_v6_director,
            include_jianying_native=True,
            non_interactive=non_interactive,
        )
    elif args.mode == "knowledge-animation":
        anim_dir = project_dir / "animation"
        lines_override: Optional[List[Dict[str, Any]]] = None
        if args.anim_lines_json and Path(args.anim_lines_json).is_file():
            raw_al = read_json(Path(args.anim_lines_json))
            lines_override = list(raw_al.get("lines") if isinstance(raw_al, dict) else raw_al)
        elif script_p and script_p.is_file():
            raw_sc = read_json(script_p)
            sc_items = list(raw_sc.get("sentences") or raw_sc.get("segments") or [] if isinstance(raw_sc, dict) else raw_sc)
            sc_items_clean = [
                s_it for s_it in sc_items
                if not s_it.get("is_filler") and str(s_it.get("show") or s_it.get("text") or "").strip()
            ]
            lines_override = []
            for s_i, s_it in enumerate(sc_items_clean):
                s_txt = str(s_it.get("show") or s_it.get("text") or "").strip()
                if s_i == 2:
                    lines_override.append({"id": "title_card", "text": args.anim_title, "card": True, "hold": 3.0})
                if s_it.get("hook") is not None:
                    is_hook = bool(s_it.get("hook"))
                else:
                    is_hook = (s_i == 0) or (
                        s_i == 1
                        and float(s_it.get("end_sec", 99.0)) <= 5.0
                        and len(sc_items_clean) >= 5
                    )
                lines_override.append({
                    "id": str(s_it.get("id") or f"l{s_i + 1:02d}"),
                    "text": s_txt,
                    "hook": is_hook,
                    "scene": bool(s_it.get("scene")) if s_it.get("scene") is not None else (not is_hook),
                })
            if not any(x.get("card") for x in lines_override):
                lines_override.insert(min(2, len(lines_override)), {"id": "title_card", "text": args.anim_title, "card": True, "hold": 3.0})

        anim_audio_events_p: Optional[Path] = None
        anim_voice_path: Optional[Path] = Path(args.anim_audio) if args.anim_audio else None
        if anim_voice_path and anim_voice_path.is_file():
            anim_audio_events_p, lines_override, anim_voice_path = _prepare_anim_audio_events(
                anim_voice_path,
                anim_dir,
                pipeline_dir,
                title=args.anim_title,
                one_idea=args.anim_idea,
                lines_override=lines_override,
                dialect=args.dialect,
                store_anchor=args.store_anchor,
                whisper_model=args.whisper_model,
            )

        if args.visual_engine == "opuscar" or args.style_frames_only:
            op_res = _run_opuscar_knowledge_animation(
                pipeline_dir=pipeline_dir,
                anim_dir=anim_dir,
                ws=ws,
                args=args,
                active_style_id=active_style_id,
                lines_override=lines_override,
                anim_voice_path=anim_voice_path,
                creative_brief_obj=creative_brief_obj,
                whitelist_path=whitelist_path,
                licenses_path=licenses_path,
                non_interactive=non_interactive,
            )
            if not op_res.get("style_frames_only") and not op_res.get("ok"):
                sys.exit(2)
            return

        init_res = init_animation_project(
            anim_dir,
            title=args.anim_title,
            one_idea=args.anim_idea,
            ratio=args.anim_ratio,
            font_mode=args.anim_font_mode,
            lines_override=lines_override,
            audio_events_path=anim_audio_events_p,
        )
        br = detect_browser_renderer()
        if not br.get("available"):
            raise RuntimeError("knowledge-animation 模式需要可用 Chrome/playwright-core，请先运行 check_and_setup.py --init-browser。")
        dim_map = {"16x9": "1920x1080", "9x16": "1080x1920", "1x1": "1080x1080", "3x4": "1080x1440"}
        size_arg = dim_map.get(args.anim_ratio, "1920x1080")
        stage_dir = Path(init_res["stage_dir"])
        silent_mp4 = anim_dir / "work" / "anim_video_silent.mp4"
        out_mp4 = pipeline_dir / "output_final.mp4"
        cap_script = Path(__file__).resolve().parent / "capture_html_video.mjs"
        cap_env = dict(os.environ)
        ff_bin = find_bin("ffmpeg")
        if ff_bin:
            cap_env["FFMPEG_BIN"] = ff_bin

        subprocess.run([
            str(br["node_bin"]), str(cap_script), str(stage_dir),
            "--verify", "--page", "anim_starter.html", "--size", size_arg, "--query", f"ratio={args.anim_ratio}",
        ], check=True, env=cap_env)
        subprocess.run([
            str(br["node_bin"]), str(cap_script), str(stage_dir),
            "--page", "anim_starter.html", "--size", size_arg, "--fps", "30",
            "--blur", str(max(1, int(args.anim_blur))), "--query", f"ratio={args.anim_ratio}",
            "--out", str(silent_mp4.resolve()),
        ], check=True, env=cap_env)

        # 真正合成 BGM + 15 种程序化动效拟音 (+ 可选配音，绝不截断人声并随包络压低 BGM)
        audio_mix = mix_animation_audio(
            video_in=silent_mp4,
            video_out=out_mp4,
            compiled_timing=init_res["compiled_timing"],
            work_dir=anim_dir / "work",
            bgm_path=bgm_p,
            voice_wav=anim_voice_path,
        )
        # 同步分轨与 03/08 元数据到 pipeline_dir，确保 --exports jianying|hyperframes|both 完整出包
        stem_export_map = (
            ("voice", audio_mix.get("voice_master_wav"), "08_voice_master.wav"),
            ("bgm", audio_mix.get("bgm_ducked_wav"), "08_bgm_ducked.wav"),
            ("sfx", audio_mix.get("sfx_master_wav"), "08_sfx_master.wav"),
        )
        exported_stems: Dict[str, str] = {}
        for _sk, _src_wav, _dst_name in stem_export_map:
            if _src_wav and Path(_src_wav).is_file():
                _dst_p = pipeline_dir / _dst_name
                shutil.copy2(_src_wav, _dst_p)
                exported_stems[_sk] = _dst_name
        write_json(pipeline_dir / "08_mix_metrics.json", {
            "step": "08_mix_audio",
            "integrated_lufs": audio_mix.get("integrated_lufs"),
            "true_peak_dbtp": audio_mix.get("true_peak_dbtp"),
            "ducking_applied": bool(audio_mix.get("ducking_applied")),
            "voice_duration_sec": audio_mix.get("voice_duration_sec"),
            "total_duration_sec": audio_mix.get("total_duration_sec"),
            "stems": exported_stems,
        })
        if not (pipeline_dir / "03_audio_events.json").is_file():
            _ct_raw = init_res.get("compiled_timing")
            ct_doc = _ct_raw if isinstance(_ct_raw, dict) else (read_json(Path(_ct_raw)) if _ct_raw else {})
            ct_lines = [l for l in (ct_doc.get("lines") or []) if not l.get("card") and str(l.get("text") or "").strip()]
            ct_dur = max(1.0, float(audio_mix.get("total_duration_sec") or ct_doc.get("total_sec") or 8.0))
            write_json(pipeline_dir / "03_audio_events.json", {
                "step": "03_audio_events",
                "fps": DEFAULT_FPS,
                "locked_duration_sec": round(ct_dur, 4),
                "locked_duration_frames": int(round(ct_dur * DEFAULT_FPS)),
                "sentences": [
                    {
                        "id": str(l.get("id") or f"sent_{si+1:03d}"),
                        "text": re.sub(r"[\[\]]", "", str(l.get("text") or "")).strip(),
                        "start_sec": round(float(l.get("start") or 0.0), 4),
                        "end_sec": round(float(l.get("end") or 0.0), 4),
                    }
                    for si, l in enumerate(ct_lines)
                ],
                "events": [],
            })

        audit_res = audit_animation_video(out_mp4)
        audit_res["audio_mix"] = audio_mix
        audit_res["fonts"] = init_res.get("fonts")
        write_json(pipeline_dir / "10_animation_audit.json", audit_res)
        rp_res = build_review_pack(
            out_mp4,
            pipeline_dir / "review_pack",
            timing_js=Path(init_res["timing_js"]),
            storyboard_md=anim_dir / "work" / "storyboard.md",
        )
        _build_anim_action_strips(out_mp4, pipeline_dir / "10_action_strips.jpg")
        _anim_audit_preview = generate_multimodal_audit_preview(out_mp4, pipeline_dir / "10_audit_preview.mp4")
        write_multimodal_audit_checklist(pipeline_dir, _anim_audit_preview)
        write_review_player_html(pipeline_dir)
        ann_p = _resolve_annotations_path(getattr(args, "annotations", None), pipeline_dir, ws.get("out_dir"))
        if ann_p and ann_p.is_file():
            ann_items = load_review_annotations(ann_p)
            if ann_items:
                apply_review_annotations(pipeline_dir, ann_items, allow_edl_exclude=False)

        lines_cfg = read_json(Path(init_res["lines_json"]))
        spoken_sents = [{"id": l.get("id", f"l{i+1}"), "text": l["text"]} for i, l in enumerate(lines_cfg.get("lines", [])) if not l.get("card")]
        hero_seed, sub_badge = _resolve_ka_cover_copy(args.anim_title, args.anim_idea, spoken_sents)
        hero_cov = _ka_split_hero_lines(_ka_semantic_trim(hero_seed, 18), max_chars=9)
        cov_4k = render_dual_4k_code_covers(
            pipeline_dir,
            kicker=_ka_semantic_trim(args.anim_idea, 16),
            hero_lines=hero_cov,
            title=_ka_semantic_trim(sub_badge, 16),
            font_mode=args.anim_font_mode,
        )
        attr_code = _make_attribution_code(pipeline_dir, args.anim_title, active_style_id)
        copy_pack = build_publish_copy_pack(
            pipeline_dir,
            title_seed=args.anim_title,
            hook_text=args.anim_idea,
            sentences=spoken_sents,
            keywords=[_ka_semantic_trim(args.anim_title, 8)],
            track=args.track,
            cover_main=args.anim_title,
            cover_sub=_ka_semantic_trim(args.anim_idea, 12),
            has_4k_covers=bool(cov_4k.get("ok")),
            attribution_code=attr_code,
        )
        write_publish_ops_doc(
            pipeline_dir,
            attribution_code=attr_code,
            preferred_title=copy_pack["preferred_title"],
            style_id=active_style_id,
            track=args.track,
        )
        # 合规与商业授权核验
        comp_sents = list(spoken_sents)
        for plat_k, plat_v in (copy_pack.get("platforms") or {}).items():
            for ti, tt in enumerate(plat_v.get("titles") or [], 1):
                comp_sents.append({"id": f"copy_{plat_k}_t{ti}", "text": str(tt)})
            if plat_v.get("body"):
                comp_sents.append({"id": f"copy_{plat_k}_body", "text": str(plat_v["body"])})
        comp_rep = audit_script_compliance(
            comp_sents,
            source_type="script",
            pipeline_dir=pipeline_dir,
            whitelist_path=whitelist_path,
            auto_action=False,
        )
        lic_rep = build_asset_license_manifest(pipeline_dir, out_dir=ws["out_dir"], licenses_path=licenses_path)

        # 在 QA（含 audit_stops）之前完成 stop3_final 记账
        record_stop_once(
            pipeline_dir,
            "stop3_final",
            f"知识讲解动画出片完成({args.anim_ratio}, {audit_res.get('duration_sec')}s)",
            rehearsal=non_interactive,
        )
        qa_payload = _finalize_knowledge_animation_qa(
            pipeline_dir,
            out_mp4=out_mp4,
            anim_dir=anim_dir,
            ws=ws,
            track=args.track,
            anim_title=args.anim_title,
            anim_idea=args.anim_idea,
            anim_ratio=args.anim_ratio,
            init_res=init_res,
            audit_res=audit_res,
            audio_mix=audio_mix,
            rp_res=rp_res,
            cov_4k=cov_4k,
            copy_pack=copy_pack,
            comp_rep=comp_rep,
            lic_rep=lic_rep,
            lines_cfg=lines_cfg,
            export_mode=args.exports,
        )
        all_ok = bool(qa_payload["all_passed"])
        record_milestone(pipeline_dir, "stop3_final", f"知识讲解动画出片完成({args.anim_ratio}, {audit_res.get('duration_sec')}s)")
        prog_card = render_progress_card(pipeline_dir, user_type="faceless_visual", track=args.track, write_files=True)
        tidy_workspace(pipeline_dir, out_dir=ws["out_dir"], keep_temp=args.keep_temp)
        _sync_anim_out_deliverables(pipeline_dir, ws["out_dir"], cov_4k)
        _auto_gc_workspace_tail(ws, args)
        print(f"[knowledge-animation] 完成 -> {ws['out_dir'] / 'output_final.mp4'}")
        print("\n" + prog_card["markdown_card"])
        if not all_ok:
            sys.exit(2)
        return
    elif args.mode == "code-video":
        ann_p = _resolve_annotations_path(getattr(args, "annotations", None), pipeline_dir, ws.get("out_dir"))
        if ann_p and ann_p.is_file():
            ann_items = load_review_annotations(ann_p)
            if ann_items:
                apply_review_annotations(pipeline_dir, ann_items, allow_edl_exclude=True)

        eff_code_engine = "opuscar" if (args.visual_engine == "opuscar" or args.style_frames_only) else "legacy"
        scenes_dir = _run_code_video_branch(
            pipeline_dir=pipeline_dir,
            track=args.track,
            script_p=script_p,
            code_spec_p=Path(args.code_spec) if args.code_spec else None,
            code_html_p=Path(args.code_html) if args.code_html else None,
            code_backend=args.code_backend,
            active_style_id=active_style_id,
            bgm_p=bgm_p,
            pause_sec=args.pause_sec,
            account_profile=account_profile,
            whitelist_path=whitelist_path,
            store_anchor=args.store_anchor,
            dialect=args.dialect,
            whisper_model=args.whisper_model,
            visual_preset=getattr(args, "visual_preset", None),
            audio_palette=getattr(args, "audio_palette", None),
            visual_engine=eff_code_engine,
            opuscar_style=args.opuscar_style,
            style_frames_only=bool(args.style_frames_only),
            creative_brief=creative_brief_obj,
            out_dir=ws.get("out_dir"),
        )
        if args.style_frames_only and scenes_dir is None:
            record_stop_once(
                pipeline_dir,
                "stop1b_storyboard",
                "已生成代码制片导演构想单与 3 张实码定调预审图（待确认）",
                rehearsal=non_interactive,
            )
            record_milestone(pipeline_dir, "stop1b_storyboard", "已完成代码制片三帧实码预审")
            set_dialogue_stage(pipeline_dir, "storyboard", "已生成导演构想单与三帧实码预审图，等待拍板")
            prog_card = render_progress_card(pipeline_dir, user_type="faceless_visual", track=args.track, write_files=True)
            print(
                f"[code-video/opuscar] 三帧实码预审已就绪 -> "
                f"{pipeline_dir / '00_导演构想单.md'} | {pipeline_dir / '00_style_frames_3up.png'}"
            )
            print("\n" + prog_card["markdown_card"])
            return
        assert scenes_dir is not None
        run_step1([scenes_dir], pipeline_dir)
        eff_director_plan = _maybe_prepare_pro_director_plan(
            pipeline_dir,
            style_id=active_style_id,
            pro_director=args.pro_director,
            no_v6_director=args.no_v6_director,
            director_plan_path=args.director_plan,
        )

        def _code_redraw_on_evidence_fail(ev: Dict[str, Any]) -> None:
            spec_file = pipeline_dir / "00_code_spec.json"
            if not spec_file.is_file():
                return
            spec_obj = read_json(spec_file)
            secs = list(spec_obj.get("sections") or [])
            if secs:
                secs[0] = dict(secs[0])
                secs[0]["mode"] = "kinetic_text"
                if ev.get("unmatched_copy"):
                    secs[0]["on_screen_text"] = str(ev["unmatched_copy"][0])[:14]
                    secs[0]["items"] = [
                        {"label": str(c)[:14], "subtitle": str(spec_obj.get("title") or "")[:14]}
                        for c in ev["unmatched_copy"][:2]
                    ]
                spec_obj["sections"] = secs
                spec_obj["_user_custom_sections"] = True
                write_json(spec_file, spec_obj)
            new_scenes_dir = _render_code_scenes_from_spec(
                pipeline_dir=pipeline_dir,
                track=args.track,
                active_style_id=active_style_id,
                code_html_p=Path(args.code_html) if args.code_html else None,
                code_backend=args.code_backend,
                visual_preset=getattr(args, "visual_preset", None),
                visual_engine=eff_code_engine,
                opuscar_style=args.opuscar_style,
            )
            run_step1([new_scenes_dir], pipeline_dir)
            run_step4(
                pipeline_dir,
                track=args.track,
                j_cut_frames=j_cut_frames,
                prefer_broll_only=True,
                style_id=active_style_id,
                account_profile=account_profile,
                edit_profile=edit_profile,
                enforce_broll_gate=True,
                allow_broll_mismatch=args.allow_broll_mismatch,
            )
            run_step5(pipeline_dir, track=args.track, template_id=subtitle_template)
            run_step6(
                pipeline_dir,
                style_id=active_style_id,
                no_flower_text=args.no_flower_text,
                no_v6_director=args.no_v6_director,
                sfx_mode=args.sfx_mode,
                audio_palette=args.audio_palette,
            )
            run_step7(pipeline_dir, track=args.track, lut_name=lut_name, style_id=active_style_id)
            run_step8(pipeline_dir, licenses_path=licenses_path, out_dir=(ws or {}).get("out_dir"), mix_profile=args.mix_profile)
            run_step9(pipeline_dir, track=args.track, style_id=active_style_id, code_cover_4k=True, agent=args.agent)

        res = run_visual_to_delivery(
            pipeline_dir=pipeline_dir,
            track=args.track,
            j_cut_frames=j_cut_frames,
            subtitle_template=subtitle_template,
            lut_name=lut_name,
            prefer_broll_only=True,
            benchmark=bench_p,
            simulate_jy_fail=args.simulate_jy_fail,
            simulate_hf_fail=args.simulate_hf_fail,
            preview_only=False,
            style_id=active_style_id,
            account_profile=account_profile,
            dialect=args.dialect,
            store_anchor=args.store_anchor,
            require_lock=args.require_lock,
            allow_style_deviation=args.allow_style_deviation,
            allow_broll_mismatch=args.allow_broll_mismatch,
            strict_asr=args.strict_asr,
            export_mode=args.exports,
            edit_profile=edit_profile,
            licenses_path=licenses_path,
            hook_variants=args.hook_variants,
            ws=ws,
            sync_window=args.sync_window,
            keep_edl=args.keep_edl,
            no_flower_text=args.no_flower_text,
            agent=args.agent,
            v6_director=args.v6_director,
            no_v6_director=args.no_v6_director,
            pro_director=args.pro_director,
            director_plan=eff_director_plan,
            director_review_pause=args.director_review_pause,
            auto_critic_revise=args.auto_critic_revise,
            whitelist_path=whitelist_path,
            include_jianying_native=True,
            non_interactive=non_interactive,
            code_redraw_cb=_code_redraw_on_evidence_fail,
            sfx_mode=args.sfx_mode,
            audio_palette=args.audio_palette,
            mix_profile=args.mix_profile,
            creative_mode=args.creative_mode,
            card_renderer=args.card_renderer,
            opuscar_style=args.opuscar_style,
        )
    elif args.mode == "plan-only":
        if args.entry == "new" and not args.raw_dir:
            if args.single_episode:
                plan_res = run_single_episode_planning(
                    pipeline_dir,
                    brief=creative_brief_obj,
                    brief_path=Path(args.creative_brief) if args.creative_brief else None,
                    pick=getattr(args, "pick", "") or None,
                    track=args.track if _cli_flag_present("--track") else None,
                    style_id=active_style_id,
                    industry=args.industry,
                    offer=args.offer,
                    topic=args.topic,
                    platform=args.platform or "",
                    raw_intel_path=Path(args.raw_intel) if args.raw_intel else None,
                    script_json_path=script_p,
                )
                eff_track_plan = str(
                    (creative_brief_obj or {}).get("track")
                    if (not _cli_flag_present("--track") and (creative_brief_obj or {}).get("track") in ("store", "creator"))
                    else args.track
                )
                style_card_p = _maybe_render_style_menu_card(pipeline_dir, eff_track_plan, brief=creative_brief_obj)
                if plan_res.get("selected_option") is None:
                    set_dialogue_stage(pipeline_dir, "topic_pick", "已生成本集 3 个差异化具体事件选题（待三选一）")
                    record_stop_once(
                        pipeline_dir,
                        "stop1_script",
                        "已生成单集 3 个具体事件选题卡（待挑选 1 条）",
                        rehearsal=non_interactive,
                    )
                    record_milestone(pipeline_dir, "stop1_script", "已产出单集三选一选题卡（待用户挑 1 条）")
                    prog_card = render_progress_card(
                        pipeline_dir,
                        user_type="store_from_zero" if eff_track_plan == "store" else "creator_talking",
                        track=eff_track_plan,
                        write_files=True,
                    )
                    print(
                        f"[entry:new/single-episode] 已生成本集 3 个差异化选题 -> {plan_res['options_md']}"
                        + (f" | 风格对比卡 -> {style_card_p}" if style_card_p else "")
                    )
                    print("\n" + prog_card["markdown_card"])
                    return
                set_dialogue_stage(pipeline_dir, "scripting", "已围绕选定选题生成单集自然口播稿与手机拍摄卡")
                record_stop_once(
                    pipeline_dir,
                    "stop1_script",
                    "已围绕选定选题生成单集自然口播稿、手机拍摄卡与确认单（待确认）",
                    rehearsal=non_interactive,
                )
                record_milestone(pipeline_dir, "stop1_script", "已产出单集口播稿、拍摄卡与开拍前确认单（待用户确认）")
                prog_card = render_progress_card(
                    pipeline_dir,
                    user_type="store_from_zero" if eff_track_plan == "store" else "creator_talking",
                    track=eff_track_plan,
                    write_files=True,
                )
                print(
                    f"[entry:new/single-episode] 已围绕选项 {plan_res['selected_option']['option_id']} "
                    f"生成单集口播与拍摄卡 -> {plan_res['confirm_plan_md']}"
                    + (f" | 风格对比卡 -> {style_card_p}" if style_card_p else "")
                )
                print("\n" + prog_card["markdown_card"])
                return

            plan_res = run_entry_new_planning(
                pipeline_dir,
                track=args.track,
                style_id=active_style_id,
                account_name=args.account_name,
                industry=args.industry,
                stage=args.stage,
                offer=args.offer,
                topic=args.topic,
                platform=args.platform or "douyin",
                raw_intel_path=Path(args.raw_intel) if args.raw_intel else None,
                script_json_path=script_p,
            )
            style_card_p = _maybe_render_style_menu_card(pipeline_dir, args.track, brief=creative_brief_obj)
            record_stop_once(
                pipeline_dir,
                "stop1_script",
                "已生成账号定位、4周内容日历、首条口播稿与手机拍摄任务卡（待确认）",
                rehearsal=non_interactive,
            )
            record_milestone(pipeline_dir, "stop1_script", "已产出入口1策划包与开拍前确认单（待用户确认）")
            prog_card = render_progress_card(
                pipeline_dir,
                user_type="store_from_zero" if args.track == "store" else "creator_talking",
                track=args.track,
                write_files=True,
            )
            print(
                f"[entry:new] 已生成账号定位、4周日历、首条口播纯享稿与拍摄任务卡 -> {plan_res['confirm_plan_md']}"
                + (f" | 风格对比卡 -> {style_card_p}" if style_card_p else "")
            )
            print("\n" + prog_card["markdown_card"])
            return
        eff_raw = _ensure_effective_raw_dir()
        _run_inventory_if_needed(eff_raw)
        # 配置：没画面判定时自己把「抽密帧 + 判定拼版图」准备好（不调模型，纯备料）。
        if not args.no_vision_package:
            _ensure_vision_package(eff_raw, pipeline_dir)
        run_step1([eff_raw], pipeline_dir, shared_cache_dir=ws.get("shared_cache_dir"), voiceover_path=voiceover_p)
        run_step2(
            pipeline_dir,
            track=args.track,
            script_json_path=script_p,
            force_tts=args.force_tts,
            whisper_model=args.whisper_model,
            asr_engine=args.asr_engine,
            whitelist_path=whitelist_path,
            dialect=args.dialect,
            store_anchor=args.store_anchor,
            multi_speaker=args.multi_speaker,
            glossary_dirs=[eff_raw, project_dir],
        )
        if not args.no_polish:
            _ensure_polish_package(pipeline_dir)
        tr_data = read_json(pipeline_dir / "02_transcript.json") if (pipeline_dir / "02_transcript.json").is_file() else {}
        mf_data = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").is_file() else {}
        gaps = detect_script_media_gaps(
            tr_data.get("kept_segments") or tr_data.get("segments") or [],
            mf_data.get("items") or [],
        )
        plan_doc = write_confirm_plan_doc(
            pipeline_dir,
            style_id=active_style_id,
            eta_summary=estimate_task_eta("full_edit", duration_sec=35.0, clip_count=max(1, len(mf_data.get("items") or []))),
            media_gaps=gaps,
        )
        style_card_p = _maybe_render_style_menu_card(pipeline_dir, args.track, brief=creative_brief_obj)
        record_stop_once(
            pipeline_dir,
            "stop1_script",
            "已产出开剪前文案与剪辑方案确认单（待用户确认）",
            rehearsal=non_interactive,
        )
        record_milestone(pipeline_dir, "stop1_script", "已产出开剪前文案与剪辑方案确认单（待用户确认）")
        prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
        print(
            f"[plan-only] 已生成开剪前确认单（尚未执行正式剪辑）-> {plan_doc}"
            + (f" | 2×2 风格对比卡 -> {style_card_p}" if style_card_p else "")
        )
        print("\n" + prog_card["markdown_card"])
        return
    elif args.mode == "storyboard":
        _run_storyboard_mode(
            pipeline_dir,
            ensure_raw_fn=_ensure_effective_raw_dir,
            run_inventory_fn=_run_inventory_if_needed,
            ws=ws,
            project_dir=project_dir,
            raw_dir=raw_dir,
            args=args,
            active_style_id=active_style_id,
            j_cut_frames=j_cut_frames,
            eff_prefer_broll_only=eff_prefer_broll_only,
            account_profile=account_profile,
            edit_profile=edit_profile,
            bgm_p=bgm_p,
            script_p=script_p,
            voiceover_p=voiceover_p,
            whitelist_path=whitelist_path,
            non_interactive=non_interactive,
        )
        return
    elif args.mode == "hook-sample":
        _run_hook_sample_mode(
            pipeline_dir,
            ensure_raw_fn=_ensure_effective_raw_dir,
            run_inventory_fn=_run_inventory_if_needed,
            ws=ws,
            project_dir=project_dir,
            raw_dir=raw_dir,
            args=args,
            active_style_id=active_style_id,
            j_cut_frames=j_cut_frames,
            subtitle_template=subtitle_template,
            lut_name=lut_name,
            eff_prefer_broll_only=eff_prefer_broll_only,
            account_profile=account_profile,
            edit_profile=edit_profile,
            bgm_p=bgm_p,
            script_p=script_p,
            voiceover_p=voiceover_p,
            whitelist_path=whitelist_path,
            licenses_path=licenses_path,
            non_interactive=non_interactive,
        )
        return
    elif args.mode == "patch-lines":
        if not args.patch_json or not Path(args.patch_json).is_file():
            raise FileNotFoundError("patch-lines 模式需要通过 --patch-json 提供增量改句 JSON 文件。")
        raw_patches = read_json(Path(args.patch_json))
        patches_list = raw_patches if isinstance(raw_patches, list) else list(raw_patches.get("patches") or [])
        patch_locked_audio_sentences(pipeline_dir, patches_list, track=args.track)
        _ensure_reedit_dependencies(pipeline_dir, track=args.track, bgm_p=bgm_p, pause_sec=args.pause_sec, account_profile=account_profile, preserve_locked_audio=True, whitelist_path=whitelist_path, audio_palette=args.audio_palette)
        eff_director_plan = _maybe_prepare_pro_director_plan(
            pipeline_dir,
            style_id=active_style_id,
            pro_director=args.pro_director,
            no_v6_director=args.no_v6_director,
            director_plan_path=args.director_plan,
        )
        res = run_visual_to_delivery(
            pipeline_dir=pipeline_dir,
            track=args.track,
            j_cut_frames=j_cut_frames,
            subtitle_template=subtitle_template,
            lut_name=lut_name,
            prefer_broll_only=eff_prefer_broll_only,
            benchmark=bench_p,
            simulate_jy_fail=args.simulate_jy_fail,
            simulate_hf_fail=args.simulate_hf_fail,
            preview_only=False,
            style_id=active_style_id,
            account_profile=account_profile,
            dialect=args.dialect,
            store_anchor=args.store_anchor,
            require_lock=args.require_lock,
            allow_style_deviation=args.allow_style_deviation,
            allow_broll_mismatch=args.allow_broll_mismatch,
            strict_asr=args.strict_asr,
            export_mode=args.exports,
            edit_profile=edit_profile,
            licenses_path=licenses_path,
            hook_variants=args.hook_variants,
            ws=ws,
            sync_window=args.sync_window,
            keep_edl=args.keep_edl,
            no_flower_text=args.no_flower_text,
            agent=args.agent,
            v6_director=args.v6_director,
            no_v6_director=args.no_v6_director,
            pro_director=args.pro_director,
            director_plan=eff_director_plan,
            director_review_pause=args.director_review_pause,
            auto_critic_revise=args.auto_critic_revise,
            whitelist_path=whitelist_path,
            include_jianying_native=True,
            non_interactive=non_interactive,
            cover_photo=cover_photo_p,
            cover_group_photo=cover_group_photo_p,
            hero_photo=hero_photo_p,
            sfx_mode=args.sfx_mode,
            audio_palette=args.audio_palette,
            mix_profile=args.mix_profile,
            creative_mode=args.creative_mode,
            card_renderer=args.card_renderer,
            opuscar_style=args.opuscar_style,
        )
    else:
        if args.mode in ("full", "lock-preview"):
            eff_raw = _ensure_effective_raw_dir()
            _run_inventory_if_needed(eff_raw)
            if not args.no_vision_package:
                _ensure_vision_package(eff_raw, pipeline_dir)
            run_step1([eff_raw], pipeline_dir, shared_cache_dir=ws.get("shared_cache_dir"), voiceover_path=voiceover_p)
            run_step2(
                pipeline_dir,
                track=args.track,
                script_json_path=script_p,
                force_tts=args.force_tts,
                whisper_model=args.whisper_model,
                asr_engine=args.asr_engine,
                whitelist_path=whitelist_path,
                dialect=args.dialect,
                store_anchor=args.store_anchor,
                multi_speaker=args.multi_speaker,
                glossary_dirs=[eff_raw, project_dir],
            )
            if not args.no_polish:
                _ensure_polish_package(pipeline_dir)
            record_milestone(pipeline_dir, "stop1_script", "Step 2 脚本转写与合规门禁完成")
            if eff_require_plan_confirm and not is_plan_confirmed(pipeline_dir):
                tr_data = read_json(pipeline_dir / "02_transcript.json") if (pipeline_dir / "02_transcript.json").is_file() else {}
                mf_data = read_json(pipeline_dir / "01_manifest.json") if (pipeline_dir / "01_manifest.json").is_file() else {}
                gaps = detect_script_media_gaps(
                    tr_data.get("kept_segments") or tr_data.get("segments") or [],
                    mf_data.get("items") or [],
                )
                plan_doc = write_confirm_plan_doc(
                    pipeline_dir,
                    style_id=active_style_id,
                    eta_summary=estimate_task_eta("full_edit", duration_sec=35.0, clip_count=max(1, len(mf_data.get("items") or []))),
                    media_gaps=gaps,
                )
                _maybe_render_style_menu_card(pipeline_dir, args.track, brief=creative_brief_obj)
                record_stop_once(
                    pipeline_dir,
                    "stop1_script",
                    "引导共创方案确认门禁生效，待用户确认文案与方案" if interaction_mode == "guided" else "严格方案确认门禁生效，待用户确认文案与方案",
                    rehearsal=non_interactive,
                )
                if interaction_mode == "guided":
                    set_dialogue_stage(pipeline_dir, "scripting", "等待确认开剪前文案与方案确认单")
                prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
                gate_prefix = "引导共创模式自动激活确认单门禁" if (interaction_mode == "guided" and not args.require_plan_confirm) else "严格方案确认门禁已生效"
                print(f"[GATE] {gate_prefix}：请先审阅 {plan_doc} 并执行 workflow_guard.py confirm-plan 后再正式开剪。")
                print("\n" + prog_card["markdown_card"])
                sys.exit(3)
            run_step3(
                pipeline_dir,
                track=args.track,
                bgm_path=bgm_p,
                pause_sec=args.pause_sec,
                account_profile=account_profile,
                audio_palette=args.audio_palette,
            )
            record_milestone(pipeline_dir, "stop2_blind_audio", "Step 3 盲听锁定音轨完成")
        elif args.mode == "relock-voice":
            # eff_raw 必须在分支前绑定：下面的 run_step2 无论走哪条路都要用它做术语/背景资料目录
            eff_raw = _ensure_effective_raw_dir()
            if not (pipeline_dir / "01_manifest.json").exists():
                _run_inventory_if_needed(eff_raw)
                run_step1([eff_raw], pipeline_dir, shared_cache_dir=ws.get("shared_cache_dir"), voiceover_path=voiceover_p)
            else:
                _ensure_reedit_dependencies(pipeline_dir, track=args.track, bgm_p=bgm_p, pause_sec=args.pause_sec, account_profile=account_profile, whitelist_path=whitelist_path, audio_palette=args.audio_palette)
            run_step2(
                pipeline_dir,
                track=args.track,
                script_json_path=script_p,
                force_tts=True if script_p else args.force_tts,
                whisper_model=args.whisper_model,
                asr_engine=args.asr_engine,
                whitelist_path=whitelist_path,
                dialect=args.dialect,
                store_anchor=args.store_anchor,
                multi_speaker=args.multi_speaker,
                glossary_dirs=[eff_raw, project_dir],
            )
            record_milestone(pipeline_dir, "stop1_script", "relock-voice 脚本重建完成")
            run_step3(
                pipeline_dir,
                track=args.track,
                bgm_path=bgm_p,
                pause_sec=args.pause_sec,
                account_profile=account_profile,
                audio_palette=args.audio_palette,
            )
            record_milestone(pipeline_dir, "stop2_blind_audio", "relock-voice 音轨重新锁定完成")
        elif args.mode == "reedit-visuals":
            if not (pipeline_dir / "03_audio_events.json").exists():
                raise FileNotFoundError("reedit-visuals 模式要求 03_audio_events.json 已锁定存在。")
            _ensure_reedit_dependencies(pipeline_dir, track=args.track, bgm_p=bgm_p, pause_sec=args.pause_sec, account_profile=account_profile, preserve_locked_audio=True, whitelist_path=whitelist_path, audio_palette=args.audio_palette)
            print("[pipeline] 只改画面模式：Step 1–3 已锁定音轨保持原封不动，仅按音轨事件重排画面。")

        eff_director_plan = _maybe_prepare_pro_director_plan(
            pipeline_dir,
            style_id=active_style_id,
            pro_director=args.pro_director,
            no_v6_director=args.no_v6_director,
            director_plan_path=args.director_plan,
        )
        ann_p = _resolve_annotations_path(getattr(args, "annotations", None), pipeline_dir, ws.get("out_dir"))
        if ann_p and ann_p.is_file() and args.mode != "lock-preview":
            ann_items = load_review_annotations(ann_p)
            if ann_items:
                apply_review_annotations(pipeline_dir, ann_items, allow_edl_exclude=True)
        res = run_visual_to_delivery(
            pipeline_dir=pipeline_dir,
            track=args.track,
            j_cut_frames=j_cut_frames,
            subtitle_template=subtitle_template,
            lut_name=lut_name,
            prefer_broll_only=eff_prefer_broll_only,
            benchmark=bench_p,
            simulate_jy_fail=args.simulate_jy_fail,
            simulate_hf_fail=args.simulate_hf_fail,
            preview_only=(args.mode == "lock-preview"),
            style_id=active_style_id,
            account_profile=account_profile,
            dialect=args.dialect,
            store_anchor=args.store_anchor,
            require_lock=args.require_lock,
            allow_style_deviation=args.allow_style_deviation,
            allow_broll_mismatch=args.allow_broll_mismatch,
            strict_asr=args.strict_asr,
            export_mode=args.exports,
            edit_profile=edit_profile,
            licenses_path=licenses_path,
            hook_variants=args.hook_variants,
            ws=ws,
            sync_window=args.sync_window,
            keep_edl=args.keep_edl,
            no_flower_text=args.no_flower_text,
            agent=args.agent,
            v6_director=args.v6_director,
            no_v6_director=args.no_v6_director,
            pro_director=args.pro_director,
            director_plan=eff_director_plan,
            director_review_pause=args.director_review_pause,
            auto_critic_revise=args.auto_critic_revise,
            whitelist_path=whitelist_path,
            include_jianying_native=True,
            non_interactive=non_interactive,
            cover_photo=cover_photo_p,
            cover_group_photo=cover_group_photo_p,
            hero_photo=hero_photo_p,
            sfx_mode=args.sfx_mode,
            audio_palette=args.audio_palette,
            mix_profile=args.mix_profile,
            creative_mode=args.creative_mode,
            card_renderer=args.card_renderer,
            opuscar_style=args.opuscar_style,
        )

    if res.get("paused_for_director"):
        record_stop_once(
            pipeline_dir,
            "stop2_blind_audio",
            "导演审稿暂停：构图画像与任务包已生成，待编写或确认导演总谱",
            rehearsal=non_interactive,
        )
        prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
        print(f"[pipeline] 已在导演审稿点暂停 -> {res.get('tasks_path')}")
        print("\n" + prog_card["markdown_card"])
        return

    if lock_files:
        locked_after = [sha256_file(path) for path in lock_files]
        if locked_before != locked_after:
            raise RuntimeError("只改画面过程中锁定分轨指纹发生变化，已阻止归档。")
        write_json(pipeline_dir / "08_locked_audio_receipt.json", {
            "mode": args.mode,
            "tracks": [{"path": str(path), "before_sha256": digest, "after_sha256": digest}
                       for path, digest in zip(lock_files, locked_after)],
        })

    if args.mode == "lock-preview":
        record_stop_once(
            pipeline_dir,
            "stop2_blind_audio",
            "已产出锁定音轨与低清粗剪预览（待确认）",
            rehearsal=non_interactive,
        )
        prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
        print("\n[OK] 粗剪预览执行完毕。")
        print("\n" + prog_card["markdown_card"])
        return

    # 与 v6_on 解耦：全部风格在实拍/代码成片收尾均补跑原生可编辑剪映草稿（异常仅 warn 不阻断）
    exp_targets, _ = export_selection(args.exports)
    if "jianying" in exp_targets and "jianying_native" not in res and not args.simulate_jy_fail:
        try:
            from export_jianying_native import export_native_draft
            res["jianying_native"] = export_native_draft(pipeline_dir)
        except Exception as exc:  # noqa: BLE001 - 原生草稿失败不得阻断出片
            print(f"[pipeline] [WARN] 剪映原生草稿导出失败（{exc}）")
            res["jianying_native"] = {"status": "failed", "error": str(exc)}

    if not res["qa_report"]["all_passed"]:
        _cleanup_aborted_temp_dirs(pipeline_dir, keep_temp=args.keep_temp)
        print(f"[ERROR] 必检失败：{res['qa_report']['blocking_checks']}，详见 10_qa_report.md")
        sys.exit(2)

    record_stop_once(
        pipeline_dir,
        "stop3_final",
        f"成片与质检完成({res['qa_report']['approval_status']})",
        rehearsal=non_interactive,
    )
    record_milestone(pipeline_dir, "stop3_final", res["qa_report"]["approval_status"])
    prog_card = render_progress_card(pipeline_dir, track=args.track, write_files=True)
    tidy_workspace(pipeline_dir, out_dir=ws["out_dir"], keep_temp=args.keep_temp)
    _auto_gc_workspace_tail(ws, args)

    print("\n[OK] 流水线执行完毕。")
    print("\n" + prog_card["markdown_card"])


def _cleanup_aborted_temp_dirs(pipeline_dir: Path, keep_temp: bool = False) -> None:
    """质检失败提前退出前清理纯中间渲染帧临时目录，保留排障所需的 JSON/MD 与锁轨资产。"""
    if keep_temp:
        return
    for dname in ("_render_final", "_render_preview"):
        dp = pipeline_dir / dname
        if dp.is_dir():
            shutil.rmtree(dp, ignore_errors=True)
    for btmp in pipeline_dir.glob("_bb_tmp*"):
        if btmp.is_dir():
            shutil.rmtree(btmp, ignore_errors=True)


def _auto_gc_workspace_tail(ws: Dict[str, Any], args: Any) -> None:
    """仅当项目工作在受管工作区下时，执行轻量级非活跃项目封存与共享缓存水位线巡检。"""
    if getattr(args, "keep_temp", False) or os.environ.get("SVS_DISABLE_AUTO_GC") == "1":
        return
    ws_root = ws.get("workspace_root") if isinstance(ws, dict) else None
    proj_dir = ws.get("project_dir") if isinstance(ws, dict) else None
    if not ws_root or not proj_dir:
        return
    try:
        if not Path(proj_dir).resolve().is_relative_to(Path(ws_root).resolve()):
            return
        from storage_gc import gc_workspace  # noqa: E402
        rep = gc_workspace(
            Path(ws_root),
            seal_inactive_days=float(getattr(args, "seal_days", 7.0)),
            max_shared_cache_gb=float(getattr(args, "max_cache_gb", 15.0)),
            deduplicate=False,
        )
        freed_mb = float(rep.get("freed_physical_mb") or 0.0)
        if freed_mb >= 1.0:
            print(
                f"[storage-gc] 自动巡检释放 {freed_mb:.1f} MB"
                f"（保留 {float(getattr(args, 'seal_days', 7.0)):g} 天内项目，"
                f"共享缓存上限 {float(getattr(args, 'max_cache_gb', 15.0)):g} GB）"
            )
    except Exception as exc:  # noqa: BLE001 - 水位线巡检失败不得阻断出片
        print(f"[storage-gc] [WARN] 自动巡检跳过（{exc}）")


if __name__ == "__main__":
    main()
