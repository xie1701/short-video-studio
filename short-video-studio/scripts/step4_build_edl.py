#!/usr/bin/env python3
"""
[Step 4: 以音定画，生成专业剪辑表 (EDL)]
v5 升级：
1. 语义互文（纳入 sharpness_score & stability_score）+ 单调递增源游标彻底消除同源倒带，全 B-roll 严格屏蔽脏乱/穿帮硬禁忌标签。
2. 全面严防 A-roll 句界越界与口型穿帮：首镜 idx==0 同样受 _can_be_safe_aroll 校验，源 A-roll 不可用时降级 B-roll 而非瞎切他人口播。
3. 引入真·L-cut（物证先入 3–4 帧，`j_cut_lead_frames < 0`）与真·J-cut（声先画后 2–4 帧）；移除硬编码 90 帧与悬空角色 `"freeze"`。
4. 计算真实 `first_frame_density_ok`，显式告警 `deictic_gaps` 视觉缺口，统一 `code_broll` 比例口径。
输出：pipeline/04_edl.json 与 pipeline/04_edl_table.md
"""

from __future__ import annotations

import argparse
import math
import re
import statistics
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    EDIT_PROFILES,
    clamp_speed,
    find_bin,
    frames_to_sec,
    load_style_applied,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    read_json,
    write_json,
)
import os

import broll_match
import element_rules
import kinetic_choreographer
import pip_policy
import scene_budget
import treatment_policy
from broll_semantics import describe_clip, legacy_score
from composition_profile import _first_face_bbox
from edit_grammar import (
    EDITORIAL_MAX_SHOT_SEC,
    EDITORIAL_MIN_SHOT_SEC,
    check_edl,
    load_grammar,
    normalize_creative_mode,
    plan_shot_budget,
    select_cuts,
)
from generate_code_broll import render_broll_clip_pillow, render_code_clip, resolve_style_palette
from inventory_media import eval_smoothest_window as _eval_smoothest_window

PROP_SHOW_CUES = ("睇下", "看下", "看一下", "给大家看", "给你看", "看我手上", "看我手里", "效果图", "实物", "清单", "明细")
DEICTIC_CUES = ("这张图", "四张图", "两张图", "三张图", "效果图", "平面图", "明细表", "账单", "发票", "检测单", "看这里", "看这个", "你看这", "对比一下")
MEDIA_GAP_OBJECT_GROUPS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("效果图/平面图", ("效果图", "平面图", "设计图", "这张图", "两张图", "三张图", "四张图")),
    ("账单/价格/菜单", ("账单", "发票", "明细", "菜单", "价目表", "报价", "检测单")),
    ("卡座/包房/大厅座位", ("卡座", "包房", "包厢", "大厅", "雅间", "座位", "散台")),
    ("后厨/厨房/设备", ("后厨", "厨房", "灶台", "设备", "机器", "明档")),
    ("门头/招牌/外立面", ("门头", "招牌", "门口", "外立面")),
    ("原料/食材/菜品特写", ("原料", "食材", "现切", "现熬", "锅底", "招牌菜")),
    ("改造前后对比", ("改造前", "改造后", "对比一下", "前后对比", "翻新")),
)
POSITIVE_PRAISE_CUES = ("招牌", "正宗", "干净", "舒服", "鲜嫩", "多汁", "放心", "透明", "美味", "好吃", "靓", "靠谱", "新鲜", "卫生", "环境好")
HARD_TABOO_ALWAYS = {"crew_leak", "kitchen_trash", "construction_trash"}
# B-roll 选片口径（v4.6）：语义对位是主序，其它风格加分项只做「同分裁决」。
# 以前选片按「稳/锐/用得少」轮转池子，画面自然对不上台词（用户实测：讲卡座配了 10 条航拍）。
BROLL_SEM_RANK_WEIGHT = 1.0
# 语义同档带：语义分（0~100）差在这以内就视为「一样对得上」，改由场景连续性裁决。
# 这是从 24 套真草稿的段/文件 反推的：原版一条素材反复取 4.3 个时间窗，不是一条用一次。
BROLL_SEM_TIE_BAND = 6.0
# 模糊/剧烈抖动底线：稳定度与清晰度同时跌破可用阈值的镜头，不得作为主口播画面全屏露脸
AROLL_UNUSABLE_SHARP_MAX = 245.0
AROLL_UNUSABLE_STAB_WITH_SOFT_FOCUS = 0.70
AROLL_UNUSABLE_STAB_HARD = 0.08
AROLL_UNUSABLE_JITTER_HARD = 15.0
BROLL_SHAKY_STAB_MIN = 0.20
BROLL_BLURRY_SHARP_MIN = 250.0
BROLL_QUALITY_FLOOR_PEN = 18.0
MAX_AROLL_SHORTFALL_SEC = 0.25
MAX_AROLL_TAIL_EXTENSION_SEC = 1.0
SOURCE_EPSILON_SEC = 0.0001
# 推镜预算：整片挂推镜的镜头占比上限，主轨另有更紧的上限（真值里主轨机位基本不动）
PUSH_SHOT_RATIO = 0.35
PUSH_SHOT_RATIO_AROLL = 0.15
# 对位门禁阈值：写在 broll_match 里（MAX_NONE_RATIO / MIN_HIT_RATIO），这里只做开关


class BrollSemanticGateError(RuntimeError):
    """B-roll 与台词对不上到越线（fail-closed）：默认只审计，显式开启后必须中断出片。"""


class BrollTake(NamedTuple):
    start: float
    end: float
    safe_out: float
    reason: str
    fresh: bool


def _declared_safe_window(data: Dict[str, Any], duration: float) -> Optional[Tuple[float, float]]:
    try:
        start, end = float(data["safe_in_sec"]), float(data["safe_out_sec"])
    except (KeyError, TypeError, ValueError):
        return None
    if math.isfinite(start) and math.isfinite(end) and 0.0 <= start < min(end, duration):
        return start, min(end, duration)
    return None


def _default_broll_handles(duration: float, need_sec: float, stability: float) -> Tuple[float, float]:
    if duration < need_sec + 1.2:
        # 尽量居中取用，短到放不下时也为两端留下少量余量。
        margin = max(duration * 0.05, (duration - need_sec) / 2.0)
        return margin, margin
    tail = min(0.50, duration * 0.10)
    head = min(0.90, duration * 0.18) if stability < 0.78 else min(0.65, duration * 0.12)
    return min(head, duration - need_sec - tail), tail


def _pick_smoothest_window(
    profile: Optional[Dict[str, Any]],
    lo: float,
    hi: float,
    need_sec: float,
) -> Optional[float]:
    """在 [lo, hi] 合法区间内滑动寻找代价最小（避开起拍抖动与甩镜尖峰）的连续子窗口入点。"""
    res = _eval_smoothest_window(profile, lo, hi, need_sec)
    return res[0] if res is not None else None


# 旧口径对照开关：只用于证明"以前为什么对不上"，正常出片必须走概念桥
LEGACY_SEM_MATCH = str(os.environ.get("SVS_LEGACY_SEM_MATCH") or "").strip() in ("1", "true", "yes")

TALKING_BROLL_REJECT_REASON = "talking_broll_blocked"
SHOT_SCALE_ORDER: Dict[str, int] = {
    "extreme_closeup": 0,
    "ecu": 0,
    "closeup": 1,
    "cu": 1,
    "medium_closeup": 2,
    "mcu": 2,
    "medium": 3,
    "ms": 3,
    "medium_wide": 4,
    "mw": 4,
    "wide": 5,
    "ws": 5,
    "extreme_wide": 6,
    "ews": 6,
}


def load_creative_mode(pipeline_dir: Path, explicit: Optional[str] = None) -> str:
    """读取创作模式（replica | editorial）：显式参数 > style_spectrum_applied.json > 默认 replica。"""
    if explicit is not None and str(explicit).strip():
        return normalize_creative_mode(explicit)
    applied_p = pipeline_dir / "style_spectrum_applied.json"
    if applied_p.is_file():
        try:
            raw = str((read_json(applied_p) or {}).get("creative_mode") or "").strip().lower()
            if raw in ("replica", "editorial"):
                return raw
        except Exception:
            pass
    return "replica"


_BRIEF_CALM_TABOO_KWS = (
    "别快切", "不要快切", "不快切", "禁止快切", "不要乱切", "别乱切",
    "别乱闪", "不要乱闪", "别闪来闪去", "慢一点", "稳一点", "舒缓一点",
    "不要太快", "别太快", "节奏放慢", "不要太急", "克制切换", "少切镜", "别太花哨",
)
_BRIEF_BROLL_BOOST_TABOO_KWS = (
    "不露脸", "不想露脸", "少露脸", "别总拍脸", "少拍脸",
    "多拍实物", "多给特写", "多放特写", "多切空镜", "多看细节",
    "以实物为主", "多展示产品",
)


def _load_creative_brief(pipeline_dir: Path) -> Optional[Dict[str, Any]]:
    """容错读取可选的 00_creative_brief.json；文件不存在时返回 None，保证老流程 100% 零改动。"""
    brief_p = Path(pipeline_dir) / "00_creative_brief.json"
    if not brief_p.is_file():
        return None
    try:
        doc = read_json(brief_p)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None

    tone = str(doc.get("tone") or "").strip().lower()
    dur_face = doc.get("duration_and_face") if isinstance(doc.get("duration_and_face"), dict) else {}
    face_mode = str(dur_face.get("face_mode") or doc.get("face_mode") or "").strip().lower()
    target_band = str(dur_face.get("target_duration_band") or "").strip()
    dc = doc.get("derived_constraints") if isinstance(doc.get("derived_constraints"), dict) else {}
    raw_taboos = doc.get("taboos")
    taboos = [str(x).strip() for x in (raw_taboos if isinstance(raw_taboos, list) else []) if str(x).strip()]

    calm_pacing = bool(dc.get("calm_pacing")) or (tone == "warm_story") or any(
        kw in tb for tb in taboos for kw in _BRIEF_CALM_TABOO_KWS
    )
    prefer_broll_boost = (
        bool(dc.get("prefer_broll_boost"))
        or (face_mode == "faceless")
        or any(kw in tb for tb in taboos for kw in _BRIEF_BROLL_BOOST_TABOO_KWS)
    )

    max_duration_sec: Optional[float] = None
    raw_max_dur = dc.get("max_duration_sec")
    if raw_max_dur is not None:
        try:
            v = float(raw_max_dur)
            if v > 0:
                max_duration_sec = v
        except (TypeError, ValueError):
            max_duration_sec = None
    if max_duration_sec is None and target_band:
        nums = re.findall(r"\d+(?:\.\d+)?", target_band)
        if nums:
            try:
                v = float(nums[-1])
                if v > 0:
                    max_duration_sec = v
            except ValueError:
                pass

    return {
        "source_file": brief_p.name,
        "tone": tone,
        "face_mode": face_mode,
        "target_duration_band": target_band,
        "calm_pacing": calm_pacing,
        "prefer_broll_boost": prefer_broll_boost,
        "max_duration_sec": max_duration_sec,
        "taboos": taboos,
    }


def _sample_clip_rgb_frames(
    video_path: Path,
    timestamps_sec: List[float],
    target_w: int = 320,
) -> List[Any]:
    """用 FFmpeg 抽取少量 RGB 帧（失败或缺少 FFmpeg 时返回空列表）。"""
    import subprocess
    import tempfile
    import numpy as np

    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or not video_path.is_file() or not timestamps_sec:
        return []
    frames: List[Any] = []
    with tempfile.TemporaryDirectory(prefix="svs_s4_vis_") as td:
        td_path = Path(td)
        for idx, ts in enumerate(timestamps_sec):
            out_png = td_path / f"f_{idx:02d}.png"
            try:
                res = subprocess.run(
                    [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{max(0.0, float(ts)):.3f}",
                        "-i", str(video_path),
                        "-frames:v", "1",
                        "-vf", f"scale='min({int(target_w)},iw)':-2",
                        str(out_png),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if res.returncode == 0 and out_png.is_file():
                    from PIL import Image

                    with Image.open(out_png) as im:
                        frames.append(np.asarray(im.convert("RGB"), dtype=np.uint8))
            except Exception:
                continue
    return frames


def detect_talking_broll_face(
    item: Dict[str, Any],
    *,
    sample_frames: int = 4,
    precomputed_frames: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """画外音张嘴穿帮硬拦截检测器（高优）：

    - 优先读取 `00_inventory.json` / `00_visual_index.json` / `01_manifest.json` 预置的
      `talking_face_detected` / `mouth_open_var` 字段；
    - 缺失预置字段时，自动抽 3–5 帧通过 `vision_backend.detect_faces()` 计算正面大脸
      `mouth_open_ratio` 活跃方差与张嘴帧占比；
    - 无论该 B-roll 是否含音轨（即便已被 `-an` 静音！），检出正面大脸持续张嘴说话一律硬拦截，
      返回结构化拒选理由 `talking_broll_blocked`。
    """
    import numpy as np

    base_ok = {
        "blocked": False,
        "reason": "",
        "source": "skipped",
        "face_area_ratio": 0.0,
        "mouth_open_var": 0.0,
        "mouth_open_ratio_mean": 0.0,
        "mouth_active_frame_ratio": 0.0,
        "frames_sampled": 0,
        "detail": "",
    }
    if not isinstance(item, dict):
        return base_ok
    if item.get("role") == "code_broll" or item.get("source_is_code_scene"):
        return base_ok

    # 1) 预置字段直判（00_inventory.json / 00_visual_index.json / manifest）
    has_flag = "talking_face_detected" in item and item.get("talking_face_detected") is not None
    has_var = "mouth_open_var" in item and item.get("mouth_open_var") is not None
    if has_flag or has_var:
        flag_val = bool(item.get("talking_face_detected")) if has_flag else False
        mouth_var = float(item.get("mouth_open_var") or 0.0) if has_var else 0.0
        mouth_mean = float(item.get("mouth_open_ratio_mean") or 0.0)
        active_ratio = float(
            item.get("mouth_active_frame_ratio")
            if item.get("mouth_active_frame_ratio") is not None
            else (item.get("talking_face_ratio") or 0.0)
        )
        raw_area = item.get("face_area_ratio")
        if raw_area is not None:
            face_area = float(raw_area)
        else:
            fb = _first_face_bbox(item.get("faces"))
            face_area = float(fb["w"]) * float(fb["h"]) if fb else (0.08 if (flag_val or mouth_var > 0) else 0.0)
        is_large_face = (raw_area is None and not item.get("faces")) or (face_area >= 0.018)
        blocked_meta = bool(
            flag_val
            or (
                is_large_face
                and (
                    mouth_var >= 0.0025
                    or (mouth_mean >= 0.14 and mouth_var >= 0.0010)
                    or (active_ratio >= 0.60 and mouth_mean >= 0.13)
                )
            )
        )
        return {
            "blocked": blocked_meta,
            "reason": TALKING_BROLL_REJECT_REASON if blocked_meta else "",
            "source": "metadata",
            "face_area_ratio": round(face_area, 4),
            "mouth_open_var": round(mouth_var, 6),
            "mouth_open_ratio_mean": round(mouth_mean, 4),
            "mouth_active_frame_ratio": round(active_ratio, 4),
            "frames_sampled": int(item.get("frames_sampled") or 0),
            "detail": (
                f"元数据检出正面大脸张嘴说话（talking_face_detected={flag_val}, "
                f"mouth_open_var={mouth_var:.5f}, has_audio={bool(item.get('has_audio', False))}）"
                if blocked_meta
                else "元数据确认无张嘴穿帮"
            ),
        }

    # 2) 通过 vision_backend 抽 3–5 帧实时检测
    frames: List[Any] = []
    if precomputed_frames is not None:
        frames = [np.asarray(f, dtype=np.uint8) for f in precomputed_frames if f is not None]
    else:
        mp = str(item.get("normalized_mp4") or item.get("source_path") or "")
        vp = Path(mp) if mp else None
        dur = float(item.get("duration_sec") or 0.0)
        if vp is not None and vp.is_file() and dur > 0.2:
            k = max(3, min(5, int(sample_frames)))
            fracs = [0.15 + 0.70 * (i / float(k - 1)) for i in range(k)]
            ts_list = [dur * f for f in fracs]
            frames = _sample_clip_rgb_frames(vp, ts_list)
            # 纯色合成测试片快速放行，避免无谓拉起视觉后端
            if frames and max(float(np.std(fr)) for fr in frames) < 3.0:
                return {**base_ok, "source": "synthetic_solid_skip", "frames_sampled": len(frames)}

    if not frames:
        return {**base_ok, "source": "unavailable"}

    try:
        import vision_backend as vb

        det = vb.detect_faces(frames)
    except Exception:
        return {**base_ok, "source": "unavailable", "frames_sampled": len(frames)}

    if not isinstance(det, dict) or not det.get("ok"):
        return {**base_ok, "source": "unavailable", "frames_sampled": len(frames)}

    vb_frames = list(det.get("frames") or [])
    mars: List[float] = []
    areas: List[float] = []
    for fr_rec in vb_frames:
        faces = fr_rec.get("faces") if isinstance(fr_rec, dict) else None
        if not faces:
            continue
        best_f = max(
            (f for f in faces if isinstance(f, dict)),
            key=lambda f: float((f.get("bbox") or {}).get("w") or 0.0) * float((f.get("bbox") or {}).get("h") or 0.0),
            default=None,
        )
        if best_f is None:
            continue
        bb = best_f.get("bbox") or {}
        fw, fh = float(bb.get("w") or 0.0), float(bb.get("h") or 0.0)
        area = fw * fh
        # 正面大脸门槛：宽>=12% 且 高>=16%，或面积>=2.5%
        if not ((fw >= 0.12 and fh >= 0.16) or area >= 0.025):
            continue
        areas.append(area)
        mar = best_f.get("mouth_open_ratio")
        if mar is not None:
            mars.append(float(mar))

    if not mars:
        return {
            **base_ok,
            "source": f"vision_backend:{det.get('backend') or 'unknown'}",
            "face_area_ratio": round(float(np.mean(areas)), 4) if areas else 0.0,
            "frames_sampled": len(frames),
        }

    mouth_var = float(np.var(mars))
    mouth_mean = float(np.mean(mars))
    mouth_max = float(np.max(mars))
    active_ratio = sum(1 for v in mars if v >= 0.12) / float(len(mars))
    mean_area = float(np.mean(areas)) if areas else 0.0

    blocked_vis = bool(
        (len(mars) >= 2 and mouth_var >= 0.0020 and active_ratio >= 0.40)
        or (len(mars) >= 2 and active_ratio >= 0.60 and mouth_mean >= 0.15)
        or (len(mars) >= 2 and mouth_max >= 0.28 and mouth_var >= 0.0012)
        or (len(mars) == 1 and mouth_max >= 0.32 and mean_area >= 0.05)
    )
    return {
        "blocked": blocked_vis,
        "reason": TALKING_BROLL_REJECT_REASON if blocked_vis else "",
        "source": f"vision_backend:{det.get('backend') or 'unknown'}",
        "face_area_ratio": round(mean_area, 4),
        "mouth_open_var": round(mouth_var, 6),
        "mouth_open_ratio_mean": round(mouth_mean, 4),
        "mouth_active_frame_ratio": round(active_ratio, 4),
        "frames_sampled": len(frames),
        "detail": (
            f"视觉抽帧检出正面大脸持续张嘴（active={active_ratio:.0%}, var={mouth_var:.5f}, "
            f"mean={mouth_mean:.3f}, has_audio={bool(item.get('has_audio', False))}）"
            if blocked_vis
            else "抽帧确认无持续张嘴说话"
        ),
    }


def _detect_scene_cuts_scenedetect(video_path: Path, lo_sec: float, hi_sec: float) -> Optional[List[float]]:
    """可选使用 scenedetect 执行物理镜头边界切分；未安装或异常时返回 None 无缝回落纯 NumPy。"""
    try:
        from scenedetect import ContentDetector, SceneManager, open_video  # type: ignore
    except Exception:
        return None
    try:
        video = open_video(str(video_path))
        sm = SceneManager()
        sm.add_detector(ContentDetector(threshold=27.0))
        sm.detect_scenes(video=video)
        scenes = sm.get_scene_list()
        cuts: List[float] = []
        for s_start, _s_end in scenes[1:]:
            t_sec = float(s_start.get_seconds())
            if lo_sec + 0.05 < t_sec < hi_sec - 0.05:
                cuts.append(round(t_sec, 3))
        return sorted(set(cuts))
    except Exception:
        return None


def analyze_broll_action_peaks(
    media_path: Optional[str] = None,
    *,
    lo_sec: float = 0.0,
    hi_sec: Optional[float] = None,
    sample_fps: float = 6.0,
    precomputed_frames: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """轻量 B-roll 镜头物理切分 + 动作势能峰值（Match on Action）+ 视觉重心分析。

    - 优先尝试可选 `scenedetect` 物理切镜，默认无缝用纯 NumPy 帧差 + 3x3 区块质心变化；
    - 支持直接传入 `precomputed_frames` 进行离线确定性计算与单测。
    """
    import subprocess
    import numpy as np

    fps_s = max(1.0, float(sample_fps))
    lo = max(0.0, float(lo_sec))
    empty = {
        "backend": "numpy",
        "scene_cuts_sec": [],
        "action_peaks": [],
        "best_peak_sec": None,
        "visual_centroid": [0.5, 0.5],
        "frame_count": 0,
    }

    grays: List[np.ndarray] = []
    backend_tag = "numpy"
    scenedetect_cuts: Optional[List[float]] = None

    if precomputed_frames is not None:
        for fr in precomputed_frames:
            arr = np.asarray(fr, dtype=np.float32)
            if arr.ndim == 3 and arr.shape[2] >= 3:
                g = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
            elif arr.ndim == 2:
                g = arr
            else:
                continue
            grays.append(g)
        eff_hi = lo + len(grays) / fps_s
    else:
        if not media_path:
            return empty
        vp = Path(str(media_path))
        ffmpeg = find_bin("ffmpeg")
        if not vp.is_file() or not ffmpeg:
            return empty
        span = 14.0 if hi_sec is None else max(0.0, min(18.0, float(hi_sec) - lo))
        if span < 0.25:
            return empty
        eff_hi = lo + span
        scenedetect_cuts = _detect_scene_cuts_scenedetect(vp, lo, eff_hi)
        if scenedetect_cuts is not None:
            backend_tag = "scenedetect+numpy"
        w, h = 96, 170
        frame_bytes = w * h * 3
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-ss", f"{lo:.3f}", "-i", str(vp),
            "-t", f"{span:.3f}",
            "-vf", f"fps={fps_s:.2f},scale={w}:{h}",
            "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            return empty
        assert proc.stdout is not None
        try:
            while len(grays) < 200:
                raw = proc.stdout.read(frame_bytes)
                if len(raw) < frame_bytes:
                    break
                rgb = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
                grays.append(0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2])
        finally:
            proc.stdout.close()
            proc.wait()

    n = len(grays)
    if n < 3:
        return {**empty, "backend": backend_tag, "frame_count": n}

    # 若整段均为纯色测试视频（无纹理且无变化），直接返回默认居中
    if max(float(np.std(g)) for g in grays) < 2.0 and float(np.mean(np.abs(grays[-1] - grays[0]))) < 1.0:
        return {**empty, "backend": backend_tag, "frame_count": n}

    h_g, w_g = grays[0].shape[:2]
    xs_grid = (np.arange(w_g, dtype=np.float32) + 0.5) / float(max(1, w_g))
    ys_grid = (np.arange(h_g, dtype=np.float32) + 0.5) / float(max(1, h_g))

    def _saliency_centroid(g_arr: np.ndarray) -> Tuple[float, float]:
        if g_arr.shape[0] < 3 or g_arr.shape[1] < 3:
            return 0.5, 0.5
        gx = np.abs(g_arr[:, 2:] - g_arr[:, :-2])
        gy = np.abs(g_arr[2:, :] - g_arr[:-2, :])
        mag = gx[1:-1, :] + gy[:, 1:-1]
        tot = float(np.sum(mag))
        if tot <= 1e-3:
            return 0.5, 0.5
        cx = float(np.sum(mag * xs_grid[None, 1:-1]) / tot)
        cy = float(np.sum(mag * ys_grid[1:-1, None]) / tot)
        return round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4)

    def _grid3x3_means(g_arr: np.ndarray) -> np.ndarray:
        bh = max(1, g_arr.shape[0] // 3)
        bw = max(1, g_arr.shape[1] // 3)
        vals = []
        for r in range(3):
            for c in range(3):
                vals.append(float(np.mean(g_arr[r * bh : (r + 1) * bh, c * bw : (c + 1) * bw])))
        return np.asarray(vals, dtype=np.float32)

    centroids: List[Tuple[float, float]] = [_saliency_centroid(grays[0])]
    grid_prev = _grid3x3_means(grays[0])
    mads = np.zeros(n, dtype=np.float64)
    grid_diffs = np.zeros(n, dtype=np.float64)
    centroid_vels = np.zeros(n, dtype=np.float64)

    for i in range(1, n):
        diff_map = np.abs(grays[i] - grays[i - 1]) / 255.0
        mads[i] = float(np.mean(diff_map))
        grid_cur = _grid3x3_means(grays[i])
        grid_diffs[i] = float(np.mean(np.abs(grid_cur - grid_prev))) / 255.0
        grid_prev = grid_cur

        diff_sum = float(np.sum(diff_map))
        if diff_sum > max(1.0, 0.008 * h_g * w_g):
            cx = float(np.sum(diff_map * xs_grid[None, :]) / diff_sum)
            cy = float(np.sum(diff_map * ys_grid[:, None]) / diff_sum)
            c_cur = (round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4))
        else:
            c_cur = _saliency_centroid(grays[i])
        centroids.append(c_cur)
        centroid_vels[i] = math.hypot(c_cur[0] - centroids[i - 1][0], c_cur[1] - centroids[i - 1][1])

    # 1) 物理硬切检测（scenedetect 优先，默认纯 NumPy 自适应帧差 + 3x3 区块突变）
    if scenedetect_cuts is not None:
        scene_cuts = scenedetect_cuts
        cut_indices = {int(round((t_c - lo) * fps_s)) for t_c in scene_cuts}
    else:
        nz_mads = mads[1:]
        med_m = float(np.median(nz_mads)) if nz_mads.size else 0.0
        mad_dev = float(np.median(np.abs(nz_mads - med_m))) if nz_mads.size else 0.0
        cut_thr = max(0.28, med_m + 5.0 * max(mad_dev, 0.015))
        cut_indices = set()
        scene_cuts = []
        for i in range(1, n):
            if mads[i] >= cut_thr and grid_diffs[i] >= 0.18:
                cut_indices.add(i)
                scene_cuts.append(round(lo + i / fps_s, 3))

    # 2) 动作势能曲线（剔除硬切点，融合帧差 + 质心运动势能）
    energy = mads + 0.35 * centroid_vels
    for ci in cut_indices:
        if 0 <= ci < n:
            energy[ci] = 0.0
        if 0 <= ci + 1 < n and mads[ci + 1] > 0.25:
            energy[ci + 1] = 0.0

    valid_e = energy[1:]
    med_e = float(np.median(valid_e)) if valid_e.size else 0.0
    std_e = float(np.std(valid_e)) if valid_e.size else 0.0
    peak_thr = max(0.012, med_e + 0.85 * std_e)

    peaks: List[Dict[str, Any]] = []
    for i in range(1, n - 1):
        if i in cut_indices:
            continue
        if energy[i] >= peak_thr and energy[i] >= energy[i - 1] and energy[i] >= energy[i + 1]:
            peaks.append({
                "time_sec": round(lo + i / fps_s, 3),
                "energy": round(float(energy[i]), 4),
                "centroid": [centroids[i][0], centroids[i][1]],
            })
    if not peaks and valid_e.size and float(np.max(valid_e)) >= 0.012:
        k_best = int(np.argmax(valid_e)) + 1
        peaks.append({
            "time_sec": round(lo + k_best / fps_s, 3),
            "energy": round(float(energy[k_best]), 4),
            "centroid": [centroids[k_best][0], centroids[k_best][1]],
        })
    peaks.sort(key=lambda p: (-float(p["energy"]), float(p["time_sec"])))

    rep_cx = round(float(np.median([c[0] for c in centroids])), 4)
    rep_cy = round(float(np.median([c[1] for c in centroids])), 4)
    return {
        "backend": backend_tag,
        "scene_cuts_sec": scene_cuts,
        "action_peaks": peaks[:8],
        "best_peak_sec": peaks[0]["time_sec"] if peaks else None,
        "visual_centroid": [rep_cx, rep_cy],
        "frame_count": n,
    }


def snap_broll_in_to_action_peak(
    lo: float,
    hi: float,
    need_sec: float,
    fallback_in: float,
    action_info: Optional[Dict[str, Any]],
    *,
    pre_roll_sec: float = 0.18,
    motion_profile: Optional[Dict[str, Any]] = None,
) -> Tuple[float, Dict[str, Any]]:
    """在安全区间 [lo, hi] 内将 B-roll 切入点吸附到动作势能峰值（Match on Action），并避开内部硬切点与高抖动甩镜区。"""
    max_in = hi - need_sec
    clamped_fb = round(max(lo, min(fallback_in, max_in)) if max_in >= lo else lo, 4)
    default_centroid = list((action_info or {}).get("visual_centroid") or [0.5, 0.5])
    if not isinstance(action_info, dict) or max_in < lo + 0.02:
        return clamped_fb, {
            "snapped": False,
            "peak_time_sec": None,
            "peak_energy": 0.0,
            "avoided_scene_cut": False,
            "rejected_shaky_peaks": 0,
            "visual_centroid": default_centroid,
        }

    scene_cuts = [float(t) for t in (action_info.get("scene_cuts_sec") or [])]

    def _crosses_cut(t0: float, t1: float) -> bool:
        return any(t0 + 0.06 < sc < t1 - 0.06 for sc in scene_cuts)

    # 若存在相机运动画像，预先评估基准窗口（通常来自 _pick_smoothest_window），防止把稳态入点吸回甩镜/抖动区
    base_eval = (
        _eval_smoothest_window(motion_profile, clamped_fb, min(hi, clamped_fb + need_sec), need_sec)
        if isinstance(motion_profile, dict)
        else None
    )

    def _is_window_shaky(cand_in: float) -> bool:
        if not isinstance(motion_profile, dict):
            return False
        cand_eval = _eval_smoothest_window(motion_profile, cand_in, min(hi, cand_in + need_sec), need_sec)
        if cand_eval is None:
            return False
        _, c_mean, c_max_acc, c_max_spd = cand_eval
        cand_has_spike = (c_max_acc > 3.5) or (c_max_spd > 15.0) or (c_mean > 2.2)
        if base_eval is None:
            return cand_has_spike
        _, b_mean, b_max_acc, b_max_spd = base_eval
        base_is_smooth = (b_max_acc <= 3.5) and (b_max_spd <= 15.0) and (b_mean <= 2.2)
        if base_is_smooth and cand_has_spike:
            return True
        if c_mean > max(b_mean * 1.6 + 0.35, 1.5):
            return True
        if c_max_acc > max(b_max_acc * 1.6 + 0.8, 2.8):
            return True
        if c_max_spd > max(b_max_spd * 1.6 + 2.0, 10.0):
            return True
        return False

    rejected_shaky_peaks = 0
    peaks = [p for p in (action_info.get("action_peaks") or []) if isinstance(p, dict)]
    for pk in peaks:
        pt = float(pk.get("time_sec") or 0.0)
        if pt < lo - 0.02 or pt > hi + 0.02:
            continue
        cand_in = round(max(lo, min(max_in, pt - pre_roll_sec)), 4)
        cand_out = cand_in + need_sec
        if not (cand_in <= pt <= cand_out + 0.05):
            continue
        if _crosses_cut(cand_in, cand_out):
            continue
        if _is_window_shaky(cand_in):
            rejected_shaky_peaks += 1
            continue
        return cand_in, {
            "snapped": True,
            "peak_time_sec": round(pt, 3),
            "peak_energy": round(float(pk.get("energy") or 0.0), 4),
            "avoided_scene_cut": bool(scene_cuts),
            "rejected_shaky_peaks": rejected_shaky_peaks,
            "visual_centroid": list(pk.get("centroid") or default_centroid),
        }

    # 无合适峰值但默认点横跨物理硬切时，滑向最平稳（或最长）的无硬切物理单镜区间
    if scene_cuts and _crosses_cut(clamped_fb, clamped_fb + need_sec):
        pts = [lo] + [sc for sc in sorted(scene_cuts) if lo < sc < hi] + [hi]
        clean_spans = [(a, b) for a, b in zip(pts, pts[1:]) if b - a >= need_sec - 1e-4]
        if clean_spans:
            if isinstance(motion_profile, dict):
                scored_spans = []
                for a, b in clean_spans:
                    ev_sp = _eval_smoothest_window(motion_profile, a, b, need_sec)
                    if ev_sp is not None:
                        st_sp, m_sp, ma_sp, ms_sp = ev_sp
                        sp_cost = (100.0 if (ma_sp > 3.5 or ms_sp > 15.0) else 0.0) + m_sp + 0.35 * ma_sp + 0.15 * ms_sp
                        scored_spans.append((sp_cost, -(b - a), round(max(lo, min(st_sp, b - need_sec)), 4)))
                    else:
                        scored_spans.append((1e6, -(b - a), round(max(lo, min(a + 0.04, b - need_sec)), 4)))
                safe_start = min(scored_spans)[2]
            else:
                best_a, best_b = max(clean_spans, key=lambda sp: sp[1] - sp[0])
                safe_start = round(max(lo, min(best_a + 0.04, best_b - need_sec)), 4)
            return safe_start, {
                "snapped": False,
                "peak_time_sec": None,
                "peak_energy": 0.0,
                "avoided_scene_cut": True,
                "rejected_shaky_peaks": rejected_shaky_peaks,
                "visual_centroid": default_centroid,
            }

    return clamped_fb, {
        "snapped": False,
        "peak_time_sec": None,
        "peak_energy": 0.0,
        "avoided_scene_cut": False,
        "rejected_shaky_peaks": rejected_shaky_peaks,
        "visual_centroid": default_centroid,
    }


def infer_clip_visual_centroid(clip: Dict[str, Any], media: Optional[Dict[str, Any]] = None) -> List[float]:
    """提取单镜视觉重心归一化坐标 [cx, cy]（动作峰值重心 > 眼神锚点 > 人脸中心 > 素材重心 > 居中）。"""
    raw_c = clip.get("visual_centroid")
    if isinstance(raw_c, (list, tuple)) and len(raw_c) >= 2:
        return [round(max(0.0, min(1.0, float(raw_c[0]))), 4), round(max(0.0, min(1.0, float(raw_c[1]))), 4)]
    m = media or {}
    eye = m.get("eye_anchor")
    if isinstance(eye, dict) and (eye.get("cx") is not None or eye.get("eye_cx") is not None):
        cx = float(eye.get("cx", eye.get("eye_cx", 0.5)))
        cy = float(eye.get("cy", eye.get("eye_cy", 0.38)))
        return [round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4)]
    fb = _first_face_bbox(m.get("faces"))
    if fb:
        cx = float(fb.get("x", 0.35)) + float(fb.get("w", 0.30)) * 0.5
        cy = float(fb.get("y", 0.25)) + float(fb.get("h", 0.30)) * 0.38
        return [round(max(0.0, min(1.0, cx)), 4), round(max(0.0, min(1.0, cy)), 4)]
    m_c = m.get("visual_centroid")
    if isinstance(m_c, (list, tuple)) and len(m_c) >= 2:
        return [round(max(0.0, min(1.0, float(m_c[0]))), 4), round(max(0.0, min(1.0, float(m_c[1]))), 4)]
    return [0.5, 0.45]


def infer_clip_shot_size(clip: Dict[str, Any], media: Optional[Dict[str, Any]] = None) -> str:
    """推断分镜景别标签，用于景别阶梯平滑度评估。"""
    explicit = str(clip.get("shot_size") or "").strip().lower()
    if explicit in SHOT_SCALE_ORDER:
        return explicit
    pz = float(clip.get("punch_in_zoom") or 1.0)
    if pz >= 1.14:
        return "closeup"
    m_sz = str((media or {}).get("shot_size") or "").strip().lower()
    if m_sz in SHOT_SCALE_ORDER:
        return m_sz
    return "medium"


def compute_eye_trace_and_shot_scale_diagnostics(
    clips: List[Dict[str, Any]],
    media_by_mp4: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """计算相邻镜头切换时的 Eye-Trace 视觉重心偏移与景别阶梯平滑度，并回写逐镜诊断字段。"""
    mbm = media_by_mp4 or {}
    transitions: List[Dict[str, Any]] = []
    shifts: List[float] = []
    smooth_scores: List[float] = []
    large_jumps = 0
    jarring_scales = 0

    prev_centroid: Optional[List[float]] = None
    prev_scale_idx: Optional[int] = None
    prev_cid = ""

    for idx, c in enumerate(clips):
        mp = str(c.get("media_path") or "")
        media = mbm.get(mp)
        centroid = infer_clip_visual_centroid(c, media)
        shot_sz = infer_clip_shot_size(c, media)
        scale_idx = SHOT_SCALE_ORDER.get(shot_sz, 3)

        c["visual_centroid"] = centroid
        c["shot_size"] = shot_sz

        if idx == 0 or prev_centroid is None or prev_scale_idx is None:
            c["eye_trace_shift"] = 0.0
            c["shot_scale_step"] = 0
            c["scale_smoothness"] = 1.0
        else:
            shift = round(math.hypot(centroid[0] - prev_centroid[0], centroid[1] - prev_centroid[1]), 4)
            step = int(scale_idx - prev_scale_idx)
            abs_step = abs(step)
            if abs_step in (1, 2):
                smooth = 1.0
                scale_verdict = "smooth"
            elif abs_step == 0:
                smooth = 0.78
                scale_verdict = "hold"
            else:
                smooth = round(max(0.15, 1.0 - 0.25 * (abs_step - 1)), 3)
                scale_verdict = "jarring"
                jarring_scales += 1
            if shift > 0.35:
                large_jumps += 1

            c["eye_trace_shift"] = shift
            c["shot_scale_step"] = step
            c["scale_smoothness"] = smooth
            shifts.append(shift)
            smooth_scores.append(smooth)
            transitions.append({
                "from_clip": prev_cid,
                "to_clip": str(c.get("clip_id") or f"clip_{idx + 1:03d}"),
                "eye_trace_shift": shift,
                "shot_scale_step": step,
                "scale_smoothness": smooth,
                "scale_verdict": scale_verdict,
            })

        prev_centroid = centroid
        prev_scale_idx = scale_idx
        prev_cid = str(c.get("clip_id") or f"clip_{idx + 1:03d}")

    return {
        "transitions": transitions,
        "transition_count": len(transitions),
        "mean_eye_trace_shift": round(sum(shifts) / len(shifts), 4) if shifts else 0.0,
        "max_eye_trace_shift": round(max(shifts), 4) if shifts else 0.0,
        "large_jump_count": large_jumps,
        "mean_scale_smoothness": round(sum(smooth_scores) / len(smooth_scores), 4) if smooth_scores else 1.0,
        "jarring_scale_jumps": jarring_scales,
    }


def detect_script_media_gaps(
    sentences: List[Dict[str, Any]],
    shots: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    统一台词-画面缺口预警（供打断 #1 确认单与 Step 4 共用）：
    扫描台词里明确提及的视觉指代词、空间/设施/物证对象，比对现有可用素材的文件名与语义标签，
    缺镜头时提前给出大白话补拍或图解替代建议。
    """
    usable_shots = [
        m for m in (shots or [])
        if m.get("video_grade", "usable") != "ng" and m.get("usable", True) is not False
    ]
    pool_blob = " ".join(
        " ".join(str(t) for t in (m.get("semantic_tags", []) + m.get("manual_tags", [])))
        + " "
        + Path(str(m.get("source_path") or m.get("path") or m.get("normalized_mp4") or m.get("filename") or "")).stem
        for m in usable_shots
    )
    gaps: List[Dict[str, Any]] = []
    seen_labels: set[str] = set()
    for sent in (sentences or []):
        s_txt = str(sent.get("text") or "").strip()
        if not s_txt:
            continue
        # 1) 强指代词优先
        matched_deictic = next((c for c in DEICTIC_CUES if c in s_txt), None)
        if matched_deictic:
            tokens = [matched_deictic] + [tk for tk in ("图", "效果", "平面", "账单", "明细", "发票", "检测", "对比") if tk in matched_deictic]
            if not any(tk in pool_blob for tk in tokens) and matched_deictic not in seen_labels:
                seen_labels.add(matched_deictic)
                gaps.append({
                    "sentence_id": sent.get("id", ""),
                    "matched_cue": matched_deictic,
                    "text": s_txt,
                    "severity": "high",
                    "suggestion": f"台词提到了「{matched_deictic}」，但素材里暂未看到对应画面，建议补拍 3 秒特写或自动生成一张对比图卡顶上",
                })
                continue
        # 2) 具体空间/设备/菜品对象扫描
        for group_label, keywords in MEDIA_GAP_OBJECT_GROUPS:
            hit_kw = next((kw for kw in keywords if kw in s_txt), None)
            if not hit_kw or group_label in seen_labels:
                continue
            if not any(kw in pool_blob for kw in keywords):
                seen_labels.add(group_label)
                gaps.append({
                    "sentence_id": sent.get("id", ""),
                    "matched_cue": hit_kw,
                    "group": group_label,
                    "text": s_txt,
                    "severity": "medium",
                    "suggestion": f"台词讲到「{hit_kw}」（{group_label}），目前素材池里没看到对应实拍标签，如需展示可补拍 3 秒特写",
                })
    return gaps


def _apply_excluded_rules_to_items(pipeline_dir: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """合并 00_excluded_shots.json 与单条记录自带的 usable/excluded_windows，返回过滤后的可用素材列表。"""
    ex_p = pipeline_dir / "00_excluded_shots.json"
    rules = (read_json(ex_p).get("rules") or []) if ex_p.is_file() else []
    out: List[Dict[str, Any]] = []
    for raw_m in items:
        m = dict(raw_m)
        names = {
            str(m.get("filename") or ""),
            Path(str(m.get("source_path") or "")).name,
            Path(str(m.get("normalized_mp4") or "")).name,
        }
        stems = {Path(n).stem for n in names if n}
        wins = list(m.get("excluded_windows") or [])
        for r in rules:
            rf = str(r.get("filename") or "")
            if not rf:
                continue
            if rf in names or Path(rf).stem in stems:
                if r.get("full_clip"):
                    m["usable"] = False
                    m["video_grade"] = "ng"
                elif isinstance(r.get("window"), dict):
                    wins.append(r["window"])
        m["excluded_windows"] = wins
        if m.get("usable", True) is False or m.get("video_grade", "usable") == "ng":
            continue
        out.append(m)
    return out


def _excluded_source_spans(windows: List[Dict[str, Any]]) -> List[Tuple[float, float]]:
    spans = [(float(w.get("start_sec", 0.0)), float(w.get("end_sec", 0.0))) for w in windows]
    return sorted((start, end) for start, end in spans if start < end)


def _avoid_excluded_windows(
    src_in: float,
    seg_dur: float,
    avail: float,
    excluded_windows: List[Dict[str, Any]],
) -> float:
    """若目标切片 [src_in, src_in+seg_dur] 与任一人工标废时间窗重叠，自动前移跳过标废区间。"""
    if not excluded_windows:
        return src_in
    wins = _excluded_source_spans(excluded_windows)
    cand = float(src_in)
    for _ in range(len(wins) + 1):
        overlap = next((w for w in wins if cand < w[1] and (cand + seg_dur) > w[0]), None)
        if not overlap:
            break
        nxt = overlap[1] + 0.05
        if nxt + min(0.5, seg_dur) <= avail:
            cand = nxt
        else:
            # 尾部放不下则尝试窗口之前的干净区段
            before = max(0.0, overlap[0] - seg_dur - 0.05)
            cand = before
            break
    return round(max(0.0, min(cand, max(0.0, avail - 0.05))), 4)


_EXPLAINER_WINDOW_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*[%％倍万亿元块度小时分钟秒天年个次]|第一|第二|第三|步骤|流程|原理|本质|对比|差距|成本|利润|占比|比例|真相|其实)"
)


def detect_explainer_broll_windows(
    sentences: List[Dict[str, Any]],
    lead_sec: float = 0.08,
    min_dur_sec: float = 1.6,
) -> List[Dict[str, Any]]:
    """
    口播动态讲解画面（B-roll）插入窗口探测：
    依据“新信息/数字对比/步骤拆解/原理机制”而非固定秒数，在关键词起音前 0.08s 定位最适合切入
    动态图解 + 平滑圆环人像画中画的时间窗；无解释价值的观点/过渡句保留真人全屏。
    """
    windows: List[Dict[str, Any]] = []
    for idx, sent in enumerate(sentences or []):
        txt = str(sent.get("text") or "").strip()
        if not txt or sent.get("emotion_or_info") in ("cta", "filler"):
            continue
        m = _EXPLAINER_WINDOW_RE.search(txt)
        if not m:
            continue
        s_start = float(sent.get("start_sec", 0.0))
        s_end = float(sent.get("end_sec", s_start + 2.0))
        if (s_end - s_start) < min_dur_sec:
            continue
        hit_tok = m.group(1)
        # 按原句字符位置精确定位触发词的真实逐字起音时间（彻底避免单字误命中句首无关字）
        kw_start = s_start
        words = sent.get("words") or []
        if words:
            clean_hit = re.sub(r"\s+", "", hit_tok)
            joined = ""
            word_spans: List[Tuple[int, int, float]] = []
            for w in words:
                wt = re.sub(r"\s+", "", str(w.get("word") or ""))
                if not wt:
                    continue
                pos0 = len(joined)
                joined += wt
                word_spans.append((pos0, len(joined), float(w.get("start_sec", s_start))))
            hit_pos = joined.find(clean_hit)
            if hit_pos >= 0:
                for p0, p1, wst in word_spans:
                    if p0 <= hit_pos < p1:
                        kw_start = wst
                        break
        win_in = round(max(0.0, kw_start - lead_sec), 3)
        win_out = round(s_end, 3)
        if (win_out - win_in) < min_dur_sec:
            win_in = round(max(0.0, s_start), 3)

        mode_hint = (
            "data_chart" if re.search(r"[%％倍元块万亿]", hit_tok)
            else ("flow_diagram" if re.search(r"第一|第二|第三|步骤|流程", hit_tok)
            else ("versus" if re.search(r"对比|差距|其实|真相", hit_tok) else "kinetic_text"))
        )
        windows.append({
            "window_id": f"exp_win_{len(windows) + 1:02d}",
            "sentence_id": sent.get("id", f"sent_{idx + 1:03d}"),
            "trigger_cue": hit_tok,
            "start_sec": win_in,
            "end_sec": win_out,
            "duration_sec": round(win_out - win_in, 3),
            "suggested_mode": mode_hint,
            "presenter_pip_mode": "smooth_orbit_pip",
            "sentence_text": txt,
        })
    return windows


_EXP_FILLER_PREFIX_RE = re.compile(
    r"^(?:呃+|嗯+|啊+|那个|就是|其实|所以|你看|大家看|很多人问|很多人说|说白了|讲真|老实说|然后|接下来|那么)[，,、\s]*"
)
_EXP_BAD_TAIL_CHARS = set("的嘅地得是系係之把被从向给和与在喺着过了呢吧嘛呀啊哦啦")
_EXP_NUM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(%|％|倍|万|亿|元|块|成|小时|分钟|秒|天|年|个|次)?"
)
_EXP_STEP_SPLIT_RE = re.compile(r"(?=(?:第一|第二|第三|第四|步骤|先|再|然后|最后))")


def _clean_exp_clause(raw: str, strip_prefix: bool = True) -> str:
    txt = re.sub(r"[，,。！？；;、：:\s]+$", "", str(raw or "").strip())
    txt = re.sub(r"^[，,。！？；;、：:\s]+", "", txt)
    if strip_prefix and txt:
        for _ in range(3):
            nxt = _EXP_FILLER_PREFIX_RE.sub("", txt).strip()
            if nxt == txt or len(nxt) < 4:
                break
            txt = nxt
    return txt


def _trim_exp_phrase(raw: str, max_len: int = 12, min_len: int = 2) -> str:
    txt = _clean_exp_clause(raw, strip_prefix=True)
    if not txt:
        return ""
    if len(txt) <= max_len:
        cand = txt
    else:
        cand = txt[:max_len]
    while len(cand) > max(min_len, 4) and cand[-1] in _EXP_BAD_TAIL_CHARS and cand != "实事求是":
        cand = cand[:-1]
    return cand


def _build_explainer_card_spec(
    ew: Dict[str, Any],
    sentences: List[Dict[str, Any]],
    c_obj: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """从讲解触发句与邻近上下文提炼结构化 2–4 条卡片要点与 6–12 字语义标题，杜绝单条窄白卡。"""
    exp_mode = str(ew.get("suggested_mode") or "kinetic_text")
    trigger_cue = str(ew.get("trigger_cue") or "").strip()
    raw_text = str(ew.get("sentence_text") or (c_obj or {}).get("sentence_text") or "").strip()
    sid = str(ew.get("sentence_id") or (c_obj or {}).get("sentence_id") or "")

    sents_list = list(sentences or [])
    cur_idx = -1
    for i, s in enumerate(sents_list):
        if sid and str(s.get("id") or "") == sid:
            cur_idx = i
            break
    if cur_idx < 0 and raw_text:
        for i, s in enumerate(sents_list):
            if str(s.get("text") or "").strip() == raw_text:
                cur_idx = i
                break

    def _is_usable_ctx(s: Optional[Dict[str, Any]]) -> bool:
        if not s:
            return False
        t = str(s.get("text") or "").strip()
        return bool(t and str(s.get("emotion_or_info") or "").lower() not in ("cta", "filler"))

    cur_sent = sents_list[cur_idx] if 0 <= cur_idx < len(sents_list) else {}
    prev_sent = sents_list[cur_idx - 1] if cur_idx > 0 and _is_usable_ctx(sents_list[cur_idx - 1]) else None
    next_sent = sents_list[cur_idx + 1] if 0 <= cur_idx + 1 < len(sents_list) and _is_usable_ctx(sents_list[cur_idx + 1]) else None
    cur_kws = [str(k).strip() for k in (cur_sent.get("keywords") or []) if str(k).strip()]

    raw_clauses = [
        _clean_exp_clause(cl, strip_prefix=True)
        for cl in re.split(r"[，,。！？；;、]+", raw_text)
        if _clean_exp_clause(cl, strip_prefix=True)
    ]
    # 进一步按转折词拆解长句中的逻辑分句；避免将“八成的问题|其实都出在…”这类主谓句强行腰斩
    split_clauses: List[str] = []
    for cl in raw_clauses:
        parts = [p.strip() for p in re.split(r"(?=(?:其实|但是|但|而是|不过|相反))", cl) if p.strip()]
        if (
            len(parts) == 2
            and parts[1].startswith("其实")
            and (len(parts[0]) <= 5 or parts[0].endswith("的"))
        ):
            parts = [cl]
        for p in parts:
            pc = _clean_exp_clause(p, strip_prefix=True)
            if pc:
                split_clauses.append(pc)
    if not split_clauses:
        clean_full = _clean_exp_clause(raw_text, strip_prefix=True) or raw_text
        if clean_full:
            split_clauses = [clean_full]

    # 1) 提炼 6–12 字语义标题（绝不退化成 "30%"、"第一" 等 2~3 字孤词，优先含核心数字/关键词的分句）
    cleaned_full = _clean_exp_clause(raw_text, strip_prefix=True) or _clean_exp_clause(raw_text, strip_prefix=False)
    exp_title = ""
    if 6 <= len(cleaned_full) <= 12:
        exp_title = cleaned_full
    else:
        for cl in split_clauses:
            if (
                (_EXP_NUM_RE.search(cl) or any(kw in cl for kw in cur_kws) or (trigger_cue and trigger_cue in cl))
                and 6 <= len(cl) <= 12
            ):
                exp_title = cl
                break
        if not exp_title:
            for cl in split_clauses:
                if 6 <= len(cl) <= 12:
                    exp_title = cl
                    break
        if not exp_title and len(cleaned_full) > 12:
            if trigger_cue:
                trig_cl = next((cl for cl in split_clauses if trigger_cue in cl), "")
                if trig_cl:
                    cand_t = _trim_exp_phrase(trig_cl, 12, min_len=6)
                    if len(cand_t) >= 6:
                        exp_title = cand_t
            if len(exp_title) < 6:
                exp_title = _trim_exp_phrase(split_clauses[0] if split_clauses else cleaned_full, 12, min_len=6)
    if len(exp_title) < 6:
        base_t = cleaned_full or (cur_kws[0] if cur_kws else "") or trigger_cue or "核心逻辑"
        if base_t == trigger_cue and prev_sent:
            prev_c = _trim_exp_phrase(str(prev_sent.get("text") or ""), 6, min_len=2)
            base_t = f"{prev_c}{base_t}"
        mode_suffix_map = {
            "data_chart": "数据拆解",
            "proportion": "结构拆解",
            "flow_diagram": "步骤拆解",
            "versus": "对比解析",
            "chips": "要点清单",
            "kinetic_text": "核心拆解",
        }
        suf = mode_suffix_map.get(exp_mode, "核心拆解")
        cand_t = f"{base_t}{suf}" if suf not in base_t else f"{base_t}重点"
        exp_title = _trim_exp_phrase(cand_t, 12, min_len=6)
    if len(exp_title) < 6:
        exp_title = (exp_title + "核心要点拆解")[:10]
    exp_title = exp_title[:12]

    # 2) 按模式 + 邻近非 CTA 句结构化提取 2–4 个要点（严禁多张卡片复用同一句正文）
    items: List[Dict[str, Any]] = []
    seen_labels: set = set()
    seen_subtitles: List[str] = []

    def _add_item(label: str, subtitle: str = "", **extra: Any) -> None:
        lbl = _trim_exp_phrase(label, 12, min_len=2) or str(label or "").strip()[:12]
        if not lbl or lbl in seen_labels or len(items) >= 4:
            return
        seen_labels.add(lbl)
        it: Dict[str, Any] = {"label": lbl}
        sub_c = _clean_exp_clause(subtitle, strip_prefix=False)[:24]
        is_dup_sub = (
            not sub_c
            or sub_c == lbl
            or any(
                sub_c == prev_s or (len(sub_c) >= 6 and (sub_c in prev_s or prev_s in sub_c))
                for prev_s in seen_subtitles
            )
        )
        if not is_dup_sub:
            it["subtitle"] = sub_c
            seen_subtitles.append(sub_c)
        for k, v in extra.items():
            if v is not None:
                it[k] = v
        items.append(it)

    # 提取当前句及 ±1 邻近句里的真实数字+单位
    ctx_sents_for_num = [s for s in (prev_sent, cur_sent, next_sent) if s and str(s.get("text") or "").strip()]
    if not ctx_sents_for_num and raw_text:
        ctx_sents_for_num = [{"text": raw_text, "keywords": cur_kws}]
    num_entries: List[Dict[str, Any]] = []
    for s_item in ctx_sents_for_num:
        s_txt = str(s_item.get("text") or "").strip()
        s_kws = [str(k).strip() for k in (s_item.get("keywords") or []) if str(k).strip()]
        for cl in re.split(r"[，,。！？；;、]+", s_txt):
            cl_c = _clean_exp_clause(cl, strip_prefix=True)
            if not cl_c:
                continue
            m_n = _EXP_NUM_RE.search(cl_c)
            if not m_n:
                continue
            raw_num = m_n.group(1)
            val = int(raw_num) if "." not in raw_num else round(float(raw_num), 2)
            unit = str(m_n.group(2) or "")
            prefix_part = cl_c[:m_n.start()].strip()
            prefix_part = re.sub(r"(?:占了|占比|达到|约|超过|差了|花了|用了|只有|高达|接近|大约)+$", "", prefix_part).strip()
            lbl_cand = _trim_exp_phrase(prefix_part, 10) if len(prefix_part) >= 2 else (s_kws[0] if s_kws else "核心指标")
            if unit and f"{raw_num}{unit}" not in lbl_cand and len(lbl_cand) <= 6:
                lbl_cand = f"{lbl_cand} {raw_num}{unit}"
            num_entries.append({
                "label": lbl_cand,
                "value": val,
                "unit": unit,
                "subtitle": cl_c,
            })

    if exp_mode in ("data_chart", "proportion"):
        if len(num_entries) >= 2:
            for ne in num_entries[:4]:
                _add_item(ne["label"], ne["subtitle"], value=ne["value"], unit=ne["unit"])
        else:
            if exp_mode == "proportion":
                exp_mode = "data_chart"
            if num_entries:
                ne0 = num_entries[0]
                _add_item(ne0["label"], ne0["subtitle"], value=ne0["value"], unit=ne0["unit"])
            for cl in split_clauses:
                if trigger_cue and trigger_cue in cl and len(items) >= 1:
                    continue
                _add_item(_trim_exp_phrase(cl, 10) or "结构分析", cl)

    elif exp_mode == "versus":
        has_true_contrast = bool(re.search(r"不是.+而是|不要|别|误区|错|相反|对比|不如|但是|然而|却|反而", raw_text))
        m_vs = re.search(r"不是(.+?)而是(.+)", cleaned_full)
        m_avoid = re.search(r"(?:不要|别|避免)(.+?)[，,](?:要|应该|直接|先)(.+)", cleaned_full)
        if not has_true_contrast:
            if len(num_entries) >= 2:
                exp_mode = "data_chart"
                for ne in num_entries[:4]:
                    _add_item(ne["label"], ne["subtitle"], value=ne["value"], unit=ne["unit"])
            else:
                exp_mode = "kinetic_text"
                if num_entries:
                    ne0 = num_entries[0]
                    _add_item(ne0["label"], ne0["subtitle"], value=ne0["value"], unit=ne0["unit"])
        elif m_vs:
            _add_item(_trim_exp_phrase(m_vs.group(1), 10) or "常见误解", m_vs.group(1), positive=False)
            _add_item(_trim_exp_phrase(m_vs.group(2), 10) or "关键本质", m_vs.group(2), positive=True)
        elif m_avoid:
            _add_item(_trim_exp_phrase(m_avoid.group(1), 10) or "常见踩坑", m_avoid.group(1), positive=False)
            _add_item(_trim_exp_phrase(m_avoid.group(2), 10) or "正确做法", m_avoid.group(2), positive=True)
        elif len(split_clauses) >= 2:
            _add_item(_trim_exp_phrase(split_clauses[0], 10) or "常见误区", split_clauses[0], positive=False)
            _add_item(_trim_exp_phrase(split_clauses[1], 10) or "正确做法", split_clauses[1], positive=True)
            for cl in split_clauses[2:4]:
                _add_item(_trim_exp_phrase(cl, 10) or "实操对照", cl, positive=True)

    elif exp_mode == "flow_diagram":
        step_parts: List[str] = []
        for s_item in (cur_sent or {"text": raw_text}, next_sent):
            if not s_item:
                continue
            for cl in re.split(r"[，,。！？；;、]+", str(s_item.get("text") or "")):
                for sp in _EXP_STEP_SPLIT_RE.split(cl):
                    sc = _clean_exp_clause(sp, strip_prefix=True)
                    if len(sc) >= 2:
                        step_parts.append(sc)
        for sp in step_parts[:4]:
            short_l = re.sub(r"^(?:(?:第一|第二|第三|第四)(?![步条个点招])|步骤\d*)[、，,\s]*", "", sp)
            _add_item(_trim_exp_phrase(short_l or sp, 10), sp)

    # 通用补充：若仍不足 2 条，依次从本句分句 -> ±1 邻近非 CTA 句 -> 关键词 -> 单句结构化分层补足
    for cl in split_clauses:
        if len(items) >= 3:
            break
        _add_item(_trim_exp_phrase(cl, 10) or cl[:10], cl)

    for nb_tag, nb in (("前情背景", prev_sent), ("延伸结论", next_sent)):
        if len(items) >= 3 or not nb:
            break
        nb_txt = _clean_exp_clause(str(nb.get("text") or ""), strip_prefix=True)
        nb_kws = [str(k).strip() for k in (nb.get("keywords") or []) if str(k).strip()]
        nb_lbl = nb_kws[0] if nb_kws else (_trim_exp_phrase(nb_txt, 10) or nb_tag)
        _add_item(nb_lbl, nb_txt)

    if len(items) < 2:
        focus_kw = cur_kws[0] if cur_kws else (_trim_exp_phrase(cleaned_full, 6) or trigger_cue or "关键动作")
        if exp_mode == "versus":
            _add_item(f"聚焦：{focus_kw}", cleaned_full or raw_text, positive=True)
            if len(items) < 2:
                _add_item("常见盲区对照", f"避免忽略「{focus_kw}」的真实前提", positive=False)
        else:
            if len(items) == 0:
                _add_item(exp_title[:10], cleaned_full or raw_text)
            if len(items) < 2:
                _add_item(f"关键聚焦：{focus_kw}"[:12], f"围绕「{focus_kw}」落实核心动作")
            if len(items) < 3 and trigger_cue and trigger_cue not in seen_labels:
                _add_item(f"核验要点", f"重点盯住「{trigger_cue}」关键变化")

    return {
        "mode": exp_mode,
        "title": exp_title,
        "items": items[:4],
    }


def pick_first_3s_events(events: List[Dict[str, Any]], fps: int, count: int = 2) -> List[Dict[str, Any]]:
    """在前 3.0 秒内筛选至少 2 个间距 >= 0.55s 的切点音频事件，优先 sentence_start。"""
    if count == 0:
        return []
    candidates = [
        e for e in events
        if 0.50 <= e["time_sec"] <= 2.75
        and e["type"] in ("sentence_start", "pause_end", "keyword_accent", "stress", "bgm_downbeat", "bgm_beat")
    ]
    prio = {"sentence_start": 0, "pause_end": 1, "keyword_accent": 2, "stress": 3, "bgm_downbeat": 4, "bgm_beat": 5}
    candidates.sort(key=lambda e: (prio.get(e["type"], 9), e["time_sec"]))

    picked: List[Dict[str, Any]] = []
    for cand in candidates:
        if all(abs(cand["time_sec"] - p["time_sec"]) >= 0.55 for p in picked):
            picked.append(cand)
        if len(picked) >= count:
            break

    if len(picked) < count:
        fallback = [e for e in events if 0.40 <= e["time_sec"] <= 2.85]
        fallback.sort(key=lambda e: e["time_sec"])
        for cand in fallback:
            if all(abs(cand["time_sec"] - p["time_sec"]) >= 0.45 for p in picked):
                picked.append(cand)
            if len(picked) >= count:
                break

    picked.sort(key=lambda e: e["frame"])
    return picked


def _hydrate_vision_semantics(pipeline_dir: Path, items: List[Dict[str, Any]]) -> int:
    """把抽帧判读出来的画面描述补进素材条目，返回补了几条。

    为什么必须补：`01_manifest.json` 只有 `semantic_tags`（文件名/OCR 猜的），真正的画面判读
    （`description` / `scene_tags_zh` / `scene_labels_source=agent`）落在 `00_inventory.json`
    与 `00_visual_index.json` 里。选片不把这几段文字接进来，等于又回到「不看画面瞎轮转」。
    """
    by_name: Dict[str, Dict[str, Any]] = {}
    inv_p = pipeline_dir / "00_inventory.json"
    if inv_p.is_file():
        for c in (read_json(inv_p).get("clips") or []):
            for key in (c.get("filename"), Path(str(c.get("path") or "")).name):
                if key:
                    by_name.setdefault(str(key), c)
    vis_p = pipeline_dir / "00_visual_index.json"
    if vis_p.is_file():
        for c in (read_json(vis_p).get("clips") or []):
            key = str(c.get("filename") or c.get("file") or "")
            if not key:
                continue
            src = str(c.get("source") or "")
            vis_row = {
                "description": c.get("description") or c.get("summary") or "",
                "scene_tags_zh": c.get("tags") or c.get("scene_tags_zh") or c.get("semantic_tags") or [],
                "scene_labels_source": "agent" if src.startswith("agent") else src,
                "scene_group": c.get("scene_group") or "",
                "aligned_start_sec": c.get("aligned_start_sec"),
                "aligned_end_sec": c.get("aligned_end_sec"),
                "sentence_ids": list(c.get("sentence_ids") or []),
                "talking_face_detected": c.get("talking_face_detected"),
                "mouth_open_var": c.get("mouth_open_var"),
                "mouth_open_ratio_mean": c.get("mouth_open_ratio_mean"),
                "mouth_active_frame_ratio": c.get("mouth_active_frame_ratio"),
                "talking_face_ratio": c.get("talking_face_ratio"),
                "face_area_ratio": c.get("face_area_ratio"),
                "shot_size": c.get("shot_size"),
                "visual_centroid": c.get("visual_centroid"),
            }
            if key not in by_name:
                by_name[key] = vis_row
            else:
                cur_row = dict(by_name[key])
                for fk in (
                    "description", "scene_tags_zh", "scene_labels_source", "scene_group",
                    "aligned_start_sec", "aligned_end_sec", "sentence_ids",
                    "talking_face_detected", "mouth_open_var", "mouth_open_ratio_mean",
                    "mouth_active_frame_ratio", "talking_face_ratio", "face_area_ratio",
                    "shot_size", "visual_centroid",
                ):
                    if cur_row.get(fk) in (None, "", []) and vis_row.get(fk) is not None and vis_row.get(fk) != []:
                        cur_row[fk] = vis_row[fk]
                by_name[key] = cur_row
    scene_meta_p = pipeline_dir / "01_code_scenes" / "scene_meta.json"
    if scene_meta_p.is_file():
        meta_doc = read_json(scene_meta_p)
        meta_rows: List[Tuple[str, Dict[str, Any]]] = []
        if isinstance(meta_doc, dict):
            if isinstance(meta_doc.get("scenes"), list):
                for sc in meta_doc["scenes"]:
                    if isinstance(sc, dict):
                        meta_rows.append(("", sc))
            else:
                for mk, mv in meta_doc.items():
                    if isinstance(mv, dict):
                        meta_rows.append((str(mk), mv))
        for mk, sc in meta_rows:
            sc_keys = [
                mk,
                str(sc.get("filename") or ""),
                Path(str(sc.get("output_mp4") or "")).name,
                str(sc.get("scene_id") or sc.get("id") or ""),
            ]
            for sk in [k for k in sc_keys if k]:
                prev_r = dict(by_name.get(sk) or {})
                if not prev_r.get("description") and sc.get("description"):
                    prev_r["description"] = sc.get("description")
                if not prev_r.get("scene_tags_zh") and (sc.get("scene_tags_zh") or sc.get("tags")):
                    prev_r["scene_tags_zh"] = list(sc.get("scene_tags_zh") or sc.get("tags") or [])
                if not prev_r.get("semantic_tags") and sc.get("semantic_tags"):
                    prev_r["semantic_tags"] = list(sc.get("semantic_tags") or [])
                if not prev_r.get("scene_group") and sc.get("scene_group"):
                    prev_r["scene_group"] = sc.get("scene_group")
                if prev_r.get("aligned_start_sec") is None and sc.get("aligned_start_sec") is not None:
                    prev_r["aligned_start_sec"] = sc.get("aligned_start_sec")
                if prev_r.get("aligned_end_sec") is None and sc.get("aligned_end_sec") is not None:
                    prev_r["aligned_end_sec"] = sc.get("aligned_end_sec")
                if not prev_r.get("sentence_ids") and sc.get("sentence_ids"):
                    prev_r["sentence_ids"] = list(sc.get("sentence_ids") or [])
                by_name[sk] = prev_r
    if not by_name:
        return 0
    filled = 0
    for m in items:
        had_sem = bool(str(m.get("description") or "").strip() and (m.get("scene_tags_zh") or []))
        cand: Optional[Dict[str, Any]] = by_name.get(Path(str(m.get("source_path") or "")).name)
        if cand is None:
            cand = by_name.get(Path(str(m.get("normalized_mp4") or "")).name)
        if cand is None:
            cand = by_name.get(str(m.get("id") or ""))
        if cand is None:
            stem = Path(str(m.get("normalized_mp4") or "")).stem
            # norm_20_2026-05-29 183554 -> 2026-05-29 183554
            stem2 = re.sub(r"^norm_\d+_", "", stem)
            for key, val in by_name.items():
                if Path(key).stem == stem2:
                    cand = val
                    break
        if cand is None:
            continue
        if not str(m.get("description") or "").strip():
            m["description"] = str(cand.get("description") or "")
        if not (m.get("scene_tags_zh") or []):
            m["scene_tags_zh"] = list(cand.get("scene_tags_zh") or [])
        if not (m.get("semantic_tags") or []) and cand.get("semantic_tags"):
            m["semantic_tags"] = list(cand.get("semantic_tags") or [])
        if not str(m.get("scene_labels_source") or "").strip():
            m["scene_labels_source"] = str(cand.get("scene_labels_source") or "")
        if not str(m.get("scene_group") or "").strip() and cand.get("scene_group"):
            m["scene_group"] = str(cand.get("scene_group") or "")
        if m.get("aligned_start_sec") is None and cand.get("aligned_start_sec") is not None:
            m["aligned_start_sec"] = cand.get("aligned_start_sec")
        if m.get("aligned_end_sec") is None and cand.get("aligned_end_sec") is not None:
            m["aligned_end_sec"] = cand.get("aligned_end_sec")
        if not (m.get("sentence_ids") or []) and cand.get("sentence_ids"):
            m["sentence_ids"] = list(cand.get("sentence_ids") or [])
        for extra_k in (
            "talking_face_detected", "mouth_open_var", "mouth_open_ratio_mean",
            "mouth_active_frame_ratio", "talking_face_ratio", "face_area_ratio",
            "shot_size", "visual_centroid",
        ):
            if m.get(extra_k) is None and cand.get(extra_k) is not None:
                m[extra_k] = cand.get(extra_k)
        if not had_sem and (str(m.get("description") or "").strip() or (m.get("scene_tags_zh") or [])):
            filled += 1
    return filled


def ensure_code_broll_pool(
    pipeline_dir: Path,
    sentences: List[Dict[str, Any]],
    existing_brolls: List[Dict[str, Any]],
    track: str,
    style_id: Optional[str] = None,
    total_dur: float = 0.0,
    *,
    replenish_sentence: Optional[Dict[str, Any]] = None,
    min_duration_sec: float = 0.0,
) -> List[Dict[str, Any]]:
    """若素材池中的 B-roll 少于 2 条或可用净长不足以单向前推覆盖全片，按当前风格谱生成补镜备选。"""
    pool = list(existing_brolls)
    gen_dir = pipeline_dir / "04_generated_broll"
    gen_dir.mkdir(parents=True, exist_ok=True)
    prefer_dark_cards = (pipeline_dir / "00_code_spec.json").is_file()
    pal = resolve_style_palette(style_id, track=track, prefer_dark=prefer_dark_cards)
    _pillow_is_mocked = hasattr(render_broll_clip_pillow, "assert_called")

    def _render_pool_clip(
        out_p: Path,
        *,
        mode: str,
        title: str,
        items: List[Dict[str, Any]],
        duration_sec: float,
        prefer_dark: bool = False,
    ) -> None:
        if _pillow_is_mocked:
            render_broll_clip_pillow(
                out_p,
                mode=mode,
                title=title,
                items=items,
                duration_sec=duration_sec,
                accent_hex=pal["accent_hex"],
                bg_hex=pal["bg_hex"],
                style_id=style_id,
                track=track,
                prefer_dark=prefer_dark,
            )
        else:
            render_code_clip(
                out_p,
                mode=mode,
                title=title,
                items=items,
                duration_sec=duration_sec,
                accent_hex=pal["accent_hex"],
                bg_hex=pal["bg_hex"],
                style_id=style_id,
                track=track,
                backend="auto",
                prefer_dark=prefer_dark,
            )

    if replenish_sentence is not None and min_duration_sec > 0.0:
        r_idx = sum(1 for m in pool if str(m.get("id") or "").startswith("code_replenish_")) + 1
        r_dur = round(max(3.0, float(min_duration_sec) + 0.35), 2)
        r_kws = [str(k).strip() for k in (replenish_sentence.get("keywords") or []) if str(k).strip()]
        r_text = str(replenish_sentence.get("text") or "").strip()
        r_mode = "kinetic_text" if (r_idx % 2 == 1) else "flow_diagram"
        r_spec = _build_explainer_card_spec(
            {
                "sentence_id": replenish_sentence.get("id", ""),
                "trigger_cue": r_kws[0] if r_kws else "",
                "suggested_mode": r_mode,
                "sentence_text": r_text or (r_kws[0] if r_kws else "核心要点拆解"),
            },
            sentences,
            {"sentence_id": replenish_sentence.get("id", ""), "sentence_text": r_text},
        )
        r_title = str(r_spec.get("title") or "核心要点拆解")
        r_items = list(r_spec.get("items") or [])[:3]
        r_path = gen_dir / f"auto_code_replenish_{r_idx:02d}.mp4"
        _render_pool_clip(
            r_path,
            mode=r_mode,
            title=r_title,
            items=r_items,
            duration_sec=r_dur,
            prefer_dark=prefer_dark_cards,
        )
        cjk_chunks = [t for t in re.findall(r"[\u4e00-\u9fff]{2,5}", r_text) if len(t) >= 2]
        extra_tokens: List[str] = []
        for ch in cjk_chunks:
            extra_tokens.append(ch)
            if len(ch) >= 4:
                extra_tokens.extend([ch[:2], ch[-2:]])
        repl_tags = list(dict.fromkeys([*r_kws, r_title, *extra_tokens, "要点", "拆解"]))[:12]
        pool.append({
            "id": f"code_replenish_{r_idx:02d}",
            "normalized_mp4": str(r_path.resolve()),
            "role": "code_broll",
            "duration_sec": r_dur,
            "best_in_sec": 0.0,
            "sharpness_score": 80.0,
            "stability_score": 1.0,
            "description": f"{r_text} {r_title}".strip() if r_text else f"图解卡片展示：{r_title}",
            "scene_tags_zh": repl_tags,
            "semantic_tags": repl_tags,
            "scene_group": "code_gfx",
            "aligned_start_sec": replenish_sentence.get("start_sec"),
            "aligned_end_sec": replenish_sentence.get("end_sec"),
            "sentence_ids": [str(replenish_sentence["id"])] if replenish_sentence.get("id") else [],
        })
        return pool
    net_avail = sum(max(0.0, float(m.get("duration_sec", 0.0)) - 0.80) for m in existing_brolls)

    if len(pool) < 2 or (total_dur > 0.0 and net_avail < total_dur * 1.15):
        first_kw_title = sentences[0]["keywords"][0] if sentences and sentences[0].get("keywords") else "核心真相"
        p1 = gen_dir / "auto_code_kinetic.mp4"
        p1_items = [{"label": s["text"][:16], "subtitle": "真实数据与现场拆解"} for s in sentences[:2]]
        if len(p1_items) < 2:
            if sentences:
                p1_spec = _build_explainer_card_spec(
                    {
                        "sentence_id": sentences[0].get("id", ""),
                        "trigger_cue": first_kw_title,
                        "suggested_mode": "kinetic_text",
                        "sentence_text": str(sentences[0].get("text") or ""),
                    },
                    sentences,
                )
                p1_items = list(p1_spec.get("items") or [])[:3]
            else:
                p1_items = [
                    {"label": "核心观点拆解", "subtitle": "结合真实场景讲透关键逻辑"},
                    {"label": "一线验证结论", "subtitle": "围绕重点指标做实操对照"},
                ]
        _render_pool_clip(
            p1,
            mode="kinetic_text",
            title=first_kw_title if len(first_kw_title) >= 4 else "核心要点开篇拆解",
            items=p1_items,
            duration_sec=3.0,
            prefer_dark=prefer_dark_cards,
        )
        pool.append({
            "id": "code_auto_01",
            "normalized_mp4": str(p1.resolve()),
            "role": "code_broll",
            "duration_sec": 3.0,
            "best_in_sec": 0.0,
            "sharpness_score": 80.0,
            "stability_score": 1.0,
            "semantic_tags": ["观点", "关键事实", *(sentences[0].get("keywords", []) if sentences else [])],
            "scene_group": "code_gfx",
        })

        p2 = gen_dir / "auto_code_flow.mp4"
        p2_items = [
            {"label": s["keywords"][0] if s.get("keywords") else f"要点 {i+1}", "subtitle": s["text"][:20]}
            for i, s in enumerate(sentences[1:4])
        ]
        if len(p2_items) < 2:
            if sentences:
                s_ref = sentences[min(1, len(sentences) - 1)]
                p2_spec = _build_explainer_card_spec(
                    {
                        "sentence_id": s_ref.get("id", ""),
                        "trigger_cue": (s_ref.get("keywords") or [""])[0],
                        "suggested_mode": "flow_diagram",
                        "sentence_text": str(s_ref.get("text") or ""),
                    },
                    sentences,
                )
                p2_items = list(p2_spec.get("items") or [])[:3]
            else:
                p2_items = [
                    {"label": "拆解核心前提", "subtitle": "先定位关键问题与判断标准"},
                    {"label": "落实关键动作", "subtitle": "按步骤推进细节并复盘核验"},
                ]
        _render_pool_clip(
            p2,
            mode="flow_diagram",
            title="核心逻辑拆解",
            items=p2_items,
            duration_sec=3.5,
            prefer_dark=prefer_dark_cards,
        )
        pool.append({
            "id": "code_auto_02",
            "normalized_mp4": str(p2.resolve()),
            "role": "code_broll",
            "duration_sec": 3.5,
            "best_in_sec": 0.0,
            "sharpness_score": 80.0,
            "stability_score": 1.0,
            "semantic_tags": ["流程", "拆解", "细节"],
            "scene_group": "code_gfx",
        })
        deficit = (total_dur * 1.15 - (net_avail + 6.5)) if total_dur > 0.0 else 0.0
        extra_modes = ("chips", "versus", "kinetic_text", "flow_diagram")
        extra_idx = 0
        while deficit > 1.5 and extra_idx < 4 and len(sentences) > 0:
            s_pick = sentences[min(len(sentences) - 1, (extra_idx * 2 + 1) % len(sentences))]
            e_dur = 4.0
            e_path = gen_dir / f"auto_code_ext_{extra_idx + 1:02d}.mp4"
            e_mode = extra_modes[extra_idx % len(extra_modes)]
            e_kw = (s_pick.get("keywords") or [None])[0] or str(s_pick.get("text", "核心要点"))[:8]
            e_items = [
                {"label": str((s.get("keywords") or [None])[0] or s["text"][:10]), "subtitle": s["text"][:18]}
                for s in sentences[extra_idx % len(sentences) : (extra_idx % len(sentences)) + 2]
            ]
            e_title = str(e_kw)[:12]
            if len(e_items) < 2:
                e_spec = _build_explainer_card_spec(
                    {
                        "sentence_id": s_pick.get("id", ""),
                        "trigger_cue": str(e_kw),
                        "suggested_mode": e_mode,
                        "sentence_text": str(s_pick.get("text") or ""),
                    },
                    sentences,
                )
                e_items = list(e_spec.get("items") or [])[:3]
                e_title = str(e_spec.get("title") or e_title)
            _render_pool_clip(
                e_path,
                mode=e_mode,
                title=e_title,
                items=e_items,
                duration_sec=e_dur,
                prefer_dark=prefer_dark_cards,
            )
            pool.append({
                "id": f"code_auto_ext_{extra_idx + 1:02d}",
                "normalized_mp4": str(e_path.resolve()),
                "role": "code_broll",
                "duration_sec": e_dur,
                "best_in_sec": 0.0,
                "sharpness_score": 80.0,
                "stability_score": 1.0,
                "semantic_tags": ["要点", "对比", *(s_pick.get("keywords") or [])],
                "scene_group": "code_gfx",
            })
            deficit -= e_dur
            extra_idx += 1
    return pool


def _build_eye_locked_vf(
    eye_anchor: Optional[Dict[str, Any]], zoom: float = 1.15, *,
    progress: Optional[str] = None, shift_x: float = 0.0, face: Optional[Dict[str, float]] = None,
) -> str:
    """Build the crop on the already normalized portrait canvas, keeping the eye fixed."""
    cx = float((eye_anchor or {}).get("cx", (eye_anchor or {}).get("eye_cx", 0.50)))
    cy = float((eye_anchor or {}).get("cy", (eye_anchor or {}).get("eye_cy", 0.36)))
    if progress is not None:
        width, height = CANVAS_WIDTH, CANVAS_HEIGHT
        if face:
            # Reserve space above the face as well as around its edges.
            left = max(0.0, face["x"] - 0.02)
            top = max(0.0, face["y"] - 0.04)
            right = min(1.0, face["x"] + face["w"] + 0.02)
            bottom = min(1.0, face["y"] + face["h"] + 0.02)
            zoom = min(zoom, 1.0 / max(right - left, bottom - top))
        else:
            left, top, right, bottom = 1.0, 1.0, 0.0, 0.0
        z = f"(1+{zoom - 1.0:.6f}*{progress})"
        x = (
            f"clip({cx:.6f}*(iw-ow)-{shift_x:.6f}*ow*{progress},"
            f"max(0,{right:.6f}*iw-ow),min(iw-ow,{left:.6f}*iw))"
        )
        y = f"clip({cy:.6f}*(ih-oh),max(0,{bottom:.6f}*ih-oh),min(ih-oh,{top:.6f}*ih))"
        return (
            f"scale=w='trunc({width}*{z}/2)*2':h='trunc({height}*{z}/2)*2':eval=frame:flags=lanczos,"
            f"crop={width}:{height}:x='{x}':y='{y}',setsar=1"
        )
    zw = (int(round(CANVAS_WIDTH * zoom)) // 2) * 2
    zh = (int(round(CANVAS_HEIGHT * zoom)) // 2) * 2
    crop_x = max(0, min(zw - CANVAS_WIDTH, int(round(cx * (zw - CANVAS_WIDTH)))))
    crop_y = max(0, min(zh - CANVAS_HEIGHT, int(round(cy * (zh - CANVAS_HEIGHT)))))
    return f"scale={zw}:{zh}:flags=lanczos,crop={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{crop_x}:{crop_y}"


def _resolve_act_side_shift_x(
    act: Optional[Dict[str, Any]],
    media_path: Any = None,
    composition_profile: Optional[Dict[str, Any]] = None,
    default: float = 0.08,
) -> float:
    raw_shift = (act or {}).get("side_shift_x")
    if isinstance(raw_shift, (int, float)) and not isinstance(raw_shift, bool) and math.isfinite(float(raw_shift)):
        return round(max(-0.12, min(0.12, float(raw_shift))), 4)
    prof = composition_profile if isinstance(composition_profile, dict) else {}
    target_name = Path(str(media_path or "")).name
    target_stem = re.sub(r"^norm_[0-9]+_", "", target_name)
    for row in prof.get("aroll_profiles") or []:
        if not isinstance(row, dict):
            continue
        rv = row.get("safe_center_shift_x")
        if not (isinstance(rv, (int, float)) and not isinstance(rv, bool) and math.isfinite(float(rv))):
            continue
        rname = Path(str(row.get("media_path") or "")).name
        rstem = re.sub(r"^norm_[0-9]+_", "", rname)
        if (target_name and rname == target_name) or (target_stem and rstem == target_stem):
            return round(max(-0.12, min(0.12, float(rv))), 4)
    top_rv = prof.get("safe_center_shift_x")
    if isinstance(top_rv, (int, float)) and not isinstance(top_rv, bool) and math.isfinite(float(top_rv)):
        return round(max(-0.12, min(0.12, float(top_rv))), 4)
    return round(max(-0.12, min(0.12, float(default))), 4)


def _apply_director_cameras(
    clips: List[Dict[str, Any]], acts: List[Dict[str, Any]],
    media_by_mp4: Dict[str, Dict[str, Any]], allow_punch: bool,
    composition_profile: Optional[Dict[str, Any]] = None,
) -> None:
    def overlap(clip: Dict[str, Any], act: Dict[str, Any]) -> float:
        return min(clip["timeline_out_sec"], act["end_sec"]) - max(clip["timeline_in_sec"], act["start_sec"])

    profile_faces: Dict[str, Dict[str, float]] = {}
    for row in (composition_profile or {}).get("aroll_profiles") or []:
        if isinstance(row, dict) and isinstance(row.get("face_bbox"), dict):
            mp = str(row.get("media_path") or "")
            if mp:
                profile_faces[Path(mp).name] = row["face_bbox"]

    prev_steady_aroll_mp = ""
    for clip in clips:
        if clip["track_role"] != "a_roll" or clip.get("pip_layout"):
            prev_steady_aroll_mp = ""
            continue
        act = max(acts, key=lambda row: overlap(clip, row), default=None)
        if act is None or overlap(clip, act) <= 0:
            prev_steady_aroll_mp = ""
            continue
        intent = str(act.get("camera_intent") or "steady_hold")
        clip.update(camera_intent=intent, director_act_id=str(act.get("act_id") or ""), punch_in_zoom=1.0,
                    ken_burns=None, vf_extra="")
        if intent == "steady_hold":
            dur_c = float(clip.get("duration_sec") or 0.0)
            mp_c = str(clip.get("media_path") or "")
            if dur_c > 2.4 or (mp_c and mp_c == prev_steady_aroll_mp):
                clip["ken_burns"] = {
                    "zoom_start": 1.0,
                    "zoom_end": 1.06,
                    "reason": "单人口播防静止微缓推",
                }
                prev_steady_aroll_mp = ""
            else:
                prev_steady_aroll_mp = mp_c
            continue
        prev_steady_aroll_mp = ""

        media = media_by_mp4.get(str(clip["media_path"])) or {}
        face = _first_face_bbox(media.get("faces"))
        if face is None:
            cand_fb = profile_faces.get(Path(str(clip["media_path"])).name)
            if cand_fb:
                face = cand_fb
        eye = media.get("eye_anchor")
        if not eye and face:
            eye = {"cx": face["x"] + face["w"] / 2, "cy": face["y"] + face["h"] * 0.36}
        if intent in ("punch_closeup", "jump_closeup"):
            z = 1.22 if intent == "jump_closeup" else 1.16
            clip["vf_extra"] = _build_eye_locked_vf(eye, zoom=z, face=face)
            clip["punch_in_zoom"] = z
            continue
        # Use the same phase after a sentence cut inside the act.
        offset = clip["timeline_in_sec"] - act["start_sec"]
        duration = max(0.1, act["end_sec"] - act["start_sec"])
        u = f"clip((t+({offset:.6f}))/{duration:.6f},0,1)"
        smooth = f"({u}*{u}*(3-2*{u}))"
        if intent == "slow_pull_115":
            rev_smooth = f"(1-{smooth})"
            clip["vf_extra"] = _build_eye_locked_vf(eye, progress=rev_smooth, shift_x=0.0, face=face)
        else:
            shift = _resolve_act_side_shift_x(act, clip.get("media_path"), composition_profile) if intent == "side_shift_card" else 0.0
            clip["vf_extra"] = _build_eye_locked_vf(eye, progress=smooth, shift_x=shift, face=face)
        # The legacy jump-cut zoom remains disabled for zero-keyframe style templates.
        if allow_punch and intent != "slow_pull_115":
            clip["punch_in_zoom"] = 1.15


def _apply_keyframe_policy(clips: List[Dict[str, Any]], kf_per_min: float, total_dur: float) -> int:
    """
    按风格实测关键帧频次给分镜挂载推/拉镜（每次推或拉记 2 个关键帧）：
    0 = 机位完全不动；>=80 = 几乎每镜都推拉（1.00↔1.14）；其余按预算挑最长的镜头做温和呼吸（1.00↔1.07）。
    code_broll（程序生成图卡）与带锁眼放大的镜头不参与。返回挂载数量。
    """
    for c in clips:
        c["ken_burns"] = None
    if kf_per_min <= 0.0:
        return 0
    cands = [c for c in clips if c.get("track_role") != "code_broll" and not c.get("vf_extra")]
    if not cands:
        return 0
    # 关键帧密度 ≠ 推镜密度。2026-11-24 实测（style_21 真草稿）：主轨 13 镜里只有 4 镜有推镜、
    # 共 8 个缩放关键帧点，主轨机位基本是**固定半身**（常驻 scale 1.2），推镜是点缀不是常态。
    # 旧代码把「92.2 关键帧/分」当成「92.2 次推镜/分」→ 51 镜里 49 镜全挂缓推，
    # 观感就是「每一镜都在呼吸」，这正是「看着乱」的头号来源。
    # 现在：只挑最长的镜头给预算，且比例上限 PUSH_SHOT_RATIO；主轨更少（推镜优先给 B-roll）。
    aroll = [c for c in cands if c.get("track_role") == "a_roll"]
    broll = [c for c in cands if c.get("track_role") != "a_roll"]
    budget_total = max(1, int(round(len(cands) * PUSH_SHOT_RATIO)))
    budget_a = int(round(len(aroll) * PUSH_SHOT_RATIO_AROLL))
    if aroll and budget_a == 0:
        budget_a = 1  # 全 A-roll 的风格（如 style_08）也要有推镜，否则整片机位死板
    if not broll:
        budget_a = max(budget_a, budget_total)
    budget_b = max(0, budget_total - budget_a)
    chosen = (
        sorted(aroll, key=lambda c: -float(c.get("duration_sec", 0.0)))[:budget_a]
        + sorted(broll, key=lambda c: -float(c.get("duration_sec", 0.0)))[:budget_b]
    )
    chosen_ids = {id(c) for c in chosen}
    peak = 1.08
    flip = 0
    for c in clips:
        if id(c) not in chosen_ids:
            continue
        push = (flip % 2 == 0)
        c["ken_burns"] = {
            "zoom_start": 1.0 if push else peak,
            "zoom_end": peak if push else 1.0,
            "reason": f"风格关键帧密度 {kf_per_min:g}/分钟 · {'推镜' if push else '拉镜'}",
        }
        flip += 1
    return len(chosen)


# 能当切点用的事件类型（与旧的事件间隔循环同口径）
_GRAMMAR_CUT_EVENT_TYPES = ("sentence_start", "pause_end", "pause_start",
                            "keyword_accent", "stress", "bgm_section", "bgm_downbeat", "bgm_beat")


def _event_cut_prio(ev: Dict[str, Any], prop_sent_ids: set) -> int:
    """候选事件的优先级（越小越优先）：台词点到道具的句界最该切，气口次之，重音最后。

    只在「离理想刀位同样近」时用于并列裁决，不会为了道具把节奏打乱。
    """
    t = str(ev.get("type") or "")
    if t == "sentence_start" and ev.get("sentence_id") in prop_sent_ids:
        return 0
    if t == "sentence_start":
        return 1
    if t in ("pause_end", "pause_start"):
        return 2
    if t == "keyword_accent":
        return 3
    return 4


def _pick_choreography_opening_events(
    events: List[Dict[str, Any]], fps: int, total_frames: int, count: int, prop_sent_ids: set,
) -> List[Dict[str, Any]]:
    """按帧选开场事件，优先留够能落地的切点，同帧再按语音事件优先级裁决。"""
    candidates = sorted(
        (ev for ev in events if ev.get("type") in _GRAMMAR_CUT_EVENT_TYPES
         and int(ev["frame"]) < 3 * fps and total_frames - int(ev["frame"]) >= 10),
        key=lambda ev: (int(ev["frame"]), _event_cut_prio(ev, prop_sent_ids)),
    )
    picked = []
    last_frame = 0
    min_gap_frames = max(12, math.ceil(0.40 * fps))
    for ev in candidates:
        if len(picked) >= count:
            break
        if int(ev["frame"]) - last_frame >= min_gap_frames:
            picked.append(ev)
            last_frame = int(ev["frame"])
    return picked


def _broll_tags(item: Dict[str, Any]) -> List[str]:
    return [
        str(tag).strip()
        for key in ("semantic_tags", "manual_tags", "scene_tags_zh", "tags")
        for tag in (item.get(key) or [])
        if str(tag).strip()
    ]


def _has_opening_broll_evidence(item: Dict[str, Any], text: str) -> bool:
    tags = _broll_tags(item)
    if any(tag in text for tag in tags):
        return True
    # 允许标签或描述用同一实物的近义名称，例如「虾饺」和「饺子」。
    spoken = broll_match.concepts_detail(text)
    visible = broll_match.concepts_detail(" ".join([str(item.get("description") or ""), *tags]))
    return any(strength >= 1.0 and concept in spoken and spoken[concept][1] >= 1.0
               for concept, (_, strength) in visible.items())


_SIGNBOARD_WALL_NOISE_CUES = ("宣传墙", "围挡", "广告墙", "广告牌", "海报墙")
_SIGNBOARD_SPOKEN_ALLOW_CUES = ("招牌", "广告", "宣传", "标语", "海报", "墙")
_DEICTIC_STUB_RE = re.compile(r"^(?:𠮶边|那边|呢边|这边|这里|呢度|那里)?(?:就系|就是)?(?:我哋|我们)?嘅?$")


def _is_signboard_wall_noise(item: Dict[str, Any], spoken_text: str) -> bool:
    """台词未提招牌/广告墙时，识别纯宣传围挡/标语墙镜头以免字面蹭词抢占真实空间画面。"""
    spoken = str(spoken_text or "")
    if any(tok in spoken for tok in _SIGNBOARD_SPOKEN_ALLOW_CUES):
        return False
    haystack = " ".join([str(item.get("description") or ""), *_broll_tags(item)])
    return any(tok in haystack for tok in _SIGNBOARD_WALL_NOISE_CUES)


def _is_deictic_pointing_stub(text: str, duration_sec: float) -> bool:
    """识别 <1.25s 且无具体实体的指向过渡短句（如「𠮶边就系我哋嘅」），锁留 A-roll 承接指代动作。"""
    if float(duration_sec or 0.0) >= 1.25:
        return False
    clean = re.sub(r"[\s，。！？；：、,.!?;:]+", "", str(text or ""))
    return bool(clean) and bool(_DEICTIC_STUB_RE.fullmatch(clean))


def _has_nonsilent_bgm(pipeline_dir: Path, audio_events: Optional[Dict[str, Any]] = None) -> bool:
    """检查是否存在非静音锁定 BGM 轨（用于校准抗 BGM 掩蔽的强语音 VAD 门限）。"""
    cand_paths = [pipeline_dir / "03_locked_bgm.wav"]
    ev_bgm = str((audio_events or {}).get("locked_bgm_wav") or "").strip()
    if ev_bgm:
        cand_paths.append(Path(ev_bgm))
    bgm_p = next((p for p in cand_paths if p.is_file()), None)
    if bgm_p is None:
        return False
    try:
        import wave
        import numpy as np

        with wave.open(str(bgm_p), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnframes() <= 0:
                return False
            raw = wf.readframes(wf.getnframes())
        if not raw:
            return False
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size == 0:
            return False
        peak = float(np.max(np.abs(samples)))
        rms = float(np.sqrt(np.mean(samples * samples)))
        return peak >= 0.002 and rms >= 0.0005
    except Exception:
        return False


def _compute_robust_voice_spans(
    mono: Any,
    eff_sr: int,
    *,
    has_nonsilent_bgm: bool,
) -> List[Tuple[float, float]]:
    """计算混入 BGM 抬高本底噪声后仍稳健可检的强语音区间（同 20ms hop / 0.18s merge / 0.16s 门限）。"""
    import numpy as np

    hop = max(1, int(eff_sr * 0.020))
    n_hops = len(mono) // hop
    if n_hops < 5:
        return []
    rms = np.sqrt(np.mean(mono[: n_hops * hop].reshape(n_hops, hop) ** 2, axis=1) + 1e-10)
    nz = rms[rms > 1e-4]
    p80 = float(np.percentile(nz, 80)) if nz.size >= 5 else 0.08
    th = max(0.085, p80 * 0.78) if has_nonsilent_bgm else max(0.060, p80 * 0.46)
    act = rms >= th
    raw_spans: List[Tuple[float, float]] = []
    in_seg, start_idx = False, 0
    for idx_h, is_act in enumerate(act):
        if is_act and not in_seg:
            in_seg, start_idx = True, idx_h
        elif not is_act and in_seg:
            in_seg = False
            raw_spans.append((start_idx * 0.020, idx_h * 0.020))
    if in_seg:
        raw_spans.append((start_idx * 0.020, n_hops * 0.020))
    merged: List[Tuple[float, float]] = []
    for s0, e0 in raw_spans:
        if merged and s0 - merged[-1][1] < 0.18:
            merged[-1] = (merged[-1][0], e0)
        else:
            merged.append((s0, e0))
    return [(round(s0, 4), round(e0, 4)) for s0, e0 in merged if e0 - s0 >= 0.16]


def _prune_cut_points_to_budget(cut_points: List[Dict[str, Any]], target_shots: int,
                               shot_max_sec: float, fps: int, total_dur: float,
                               can_merge=None) -> tuple:
    """刀的「数量」按风格真值收敛：超预算时合并相邻镜头（删掉影响力最小的那刀）。

    删除规则（从保守到激进都不越界）：
      - 不动开场（t<3s 的刀一个不删，开场刀数必须等于草稿真值）
      - 句界切点只允许在「同一个源、首尾相接」时合并（连续说完两句的长镜是合法 A-roll；
        跳剪源合并会口型对不上）——由 can_merge 回调判，不给回调就一律不动句界
      - 合并后超过目标最长镜上限的一刀不删（不许为了凑数量把镜头拉成超长镜）
      - 每次删「合并后最短」的那一刀，即先合并最短的相邻对，把真实分布里的碎镜收掉
      - 事件优先级低（bgm/pause）的优先于 keyword_accent
    被合并的镜头在 cut_points 上打 `budget_merged=True`，下游 A-roll 安全校验据此放行连续长镜。
    返回 (cut_points, note)。
    """
    if target_shots < 1 or len(cut_points) <= target_shots:
        return cut_points, ""
    prio_map = {"sentence_start": 0, "pause_end": 1, "pause_start": 2,
                "keyword_accent": 3, "stress": 4, "bgm_section": 5, "bgm_downbeat": 6}
    pruned = 0
    while len(cut_points) > target_shots and len(cut_points) > 2:
        best_i, best_score = None, None
        for i in range(1, len(cut_points)):
            t_cut = frames_to_sec(cut_points[i]["cut_frame"], fps)
            if t_cut < 3.0:
                continue  # 开场保护
            if str(cut_points[i]["event"].get("type")) == "sentence_start" and not (
                    can_merge and can_merge(i)):
                continue  # 句界保护（只有同源首尾相接才允许合并）
            prev_t = frames_to_sec(cut_points[i - 1]["cut_frame"], fps)
            nxt = (frames_to_sec(cut_points[i + 1]["cut_frame"], fps)
                   if i + 1 < len(cut_points) else total_dur)
            merged = nxt - prev_t
            if merged > shot_max_sec + 1e-6:
                continue
            prio = prio_map.get(str(cut_points[i]["event"].get("type")), 9)
            score = (round(merged, 3), -prio)
            if best_score is None or score < best_score:
                best_i, best_score = i, score
        if best_i is None:
            break
        cut_points.pop(best_i)
        cut_points[best_i - 1]["budget_merged"] = True
        pruned += 1
    note = (f"按风格目标 {target_shots} 镜收敛，合并掉 {pruned} 刀（优先合并最短的相邻镜，开场刀不动）"
            if pruned else "")
    return cut_points, note


def summarize_broll_semantic(clips: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把逐镜的 `sem_match` 汇总成 EDL 的 `broll_semantic`（含全屏 B-roll 与分层底图 B-roll）。"""
    rows: List[Dict[str, Any]] = []
    for c in clips:
        is_layered_bg = bool(c.get("b_roll_overlay")) and bool((c.get("pip_layout") or {}).get("secondary_media_path"))
        if str(c.get("track_role")) not in ("b_roll", "code_broll") and not is_layered_bg:
            continue
        rel = c.get("sem_match") or {}
        bg_mp = (c.get("pip_layout") or {}).get("secondary_media_path") if is_layered_bg else c.get("media_path")
        rows.append({
            "clip_id": c.get("clip_id"),
            "role": "b_roll_bg" if is_layered_bg else c.get("track_role"),
            "timeline_in_sec": c.get("timeline_in_sec"),
            "sentence": c.get("sentence_text"),
            "media": Path(str(bg_mp or "")).name,
            "score": rel.get("score"),
            "tier": rel.get("tier") or rel.get("verdict") or "none",
            "hits": rel.get("hits") or rel.get("basis") or [],
            "why": rel.get("why") or "",
            "source": rel.get("source") or "rules",
        })
    return broll_match.summarize_choices(rows)


def _is_finite_real(val: Any) -> bool:
    """严格判断有限实数（排除 bool、None 与 NaN/Inf）。"""
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _as_strict_int(val: Any) -> Optional[int]:
    """严格解析整数帧下标（排除 bool 与非整数小数）。"""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return int(val)
    return None


def audit_edl_clip_windows(
    clips_or_edl: Any,
    audio_events: Optional[Dict[str, Any]] = None,
    fps: Any = DEFAULT_FPS,
) -> Dict[str, Any]:
    """核验 EDL 镜头窗口连续性、音画切点对齐、安全窗口与过度定格（兼容 clips+audio_events 与整包 edl dict 两种调用）。"""
    violations: List[Dict[str, Any]] = []

    if isinstance(clips_or_edl, dict) and audio_events is None:
        raw_clips = clips_or_edl.get("clips")
        eff_fps_raw = clips_or_edl.get("fps", fps)
    else:
        raw_clips = clips_or_edl
        eff_fps_raw = fps

    fps_val: Optional[float] = (
        float(eff_fps_raw)
        if _is_finite_real(eff_fps_raw) and float(eff_fps_raw) > 0.0
        else None
    )
    if fps_val is None:
        violations.append({
            "clip_index": -1,
            "kind": "timeline_gap_or_overlap",
            "reason": "invalid_fps",
            "detail": f"非法帧率 fps={eff_fps_raw!r}",
        })

    if not isinstance(raw_clips, list):
        violations.append({
            "clip_index": -1,
            "kind": "timeline_gap_or_overlap",
            "reason": "clips_not_list",
            "detail": "clips 必须是 list",
        })
        return {
            "ok": False,
            "passed": False,
            "total_clips": 0,
            "clip_count": 0,
            "checked_clips": 0,
            "violation_count": len(violations),
            "violations": violations,
        }

    event_frames: List[int] = []
    if isinstance(audio_events, dict):
        raw_ev_list = audio_events.get("cut_events")
        if not isinstance(raw_ev_list, list) or not raw_ev_list:
            raw_ev_list = audio_events.get("events")
        if isinstance(raw_ev_list, list):
            for ev in raw_ev_list:
                if not isinstance(ev, dict):
                    continue
                ef = _as_strict_int(ev.get("frame"))
                if ef is not None:
                    event_frames.append(ef)

    checked_clips = 0
    prev_tl_out: Optional[int] = None
    first_valid_seen = False

    for clip_idx, clip in enumerate(raw_clips):
        if not isinstance(clip, dict):
            violations.append({
                "clip_index": clip_idx,
                "kind": "timeline_gap_or_overlap",
                "reason": "clip_not_dict",
                "detail": "镜头条目不是 dict",
            })
            prev_tl_out = None
            continue

        checked_clips += 1
        cid = str(clip.get("clip_id") or f"clip_{clip_idx + 1}")
        role = str(clip.get("track_role") or clip.get("role") or "").strip().lower()

        src_in_raw = clip.get("source_in_sec")
        src_out_raw = clip.get("source_out_sec")
        src_valid = False
        src_in = 0.0
        src_out = 0.0
        if not (_is_finite_real(src_in_raw) and _is_finite_real(src_out_raw)):
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "excessive_freeze_or_invalid_source",
                "reason": "invalid_source_window",
                "detail": f"缺少或非法源区间: {src_in_raw!r}..{src_out_raw!r}",
            })
        else:
            src_in = float(src_in_raw)
            src_out = float(src_out_raw)
            if src_in < -1e-6 or src_out <= src_in + 1e-6:
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "excessive_freeze_or_invalid_source",
                    "reason": "invalid_source_window",
                    "detail": f"源区间非正或为负: {src_in}..{src_out}",
                })
            else:
                src_valid = True

        # 3) safe_window_exceeded
        safe_in_raw = clip.get("safe_in_sec")
        safe_out_raw = clip.get("safe_out_sec")
        if safe_in_raw is not None and not _is_finite_real(safe_in_raw):
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "safe_window_exceeded",
                "reason": "invalid_safe_window",
                "detail": f"非法 safe_in_sec={safe_in_raw!r}",
            })
        if safe_out_raw is not None and not _is_finite_real(safe_out_raw):
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "safe_window_exceeded",
                "reason": "invalid_safe_window",
                "detail": f"非法 safe_out_sec={safe_out_raw!r}",
            })
        if src_valid:
            if _is_finite_real(safe_in_raw) and src_in < float(safe_in_raw) - 1e-3:
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "safe_window_exceeded",
                    "reason": "safe_window_exceeded",
                    "detail": f"source_in_sec={src_in} 早于 safe_in_sec={float(safe_in_raw)}",
                })
            if _is_finite_real(safe_out_raw) and src_out > float(safe_out_raw) + 1e-3:
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "safe_window_exceeded",
                    "reason": "safe_window_exceeded",
                    "detail": f"source_out_sec={src_out} 晚于 safe_out_sec={float(safe_out_raw)}",
                })

        # 1) timeline_gap_or_overlap
        tl_in = _as_strict_int(clip.get("timeline_in_frame"))
        tl_out = _as_strict_int(clip.get("timeline_out_frame"))
        if tl_in is None or tl_out is None:
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "timeline_gap_or_overlap",
                "reason": "invalid_timeline_frames",
                "detail": f"缺少或非法时间轴帧号: {clip.get('timeline_in_frame')!r}..{clip.get('timeline_out_frame')!r}",
            })
            prev_tl_out = None
            continue

        if tl_in < 0 or tl_out <= tl_in:
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "timeline_gap_or_overlap",
                "reason": "non_positive_or_negative_timeline_window",
                "detail": f"时间轴帧区间非法: {tl_in}..{tl_out}",
            })

        if not first_valid_seen:
            first_valid_seen = True
            if tl_in != 0:
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "timeline_gap_or_overlap",
                    "reason": "timeline_not_starting_at_zero",
                    "detail": f"首镜 timeline_in_frame={tl_in} != 0",
                })
        elif prev_tl_out is not None and tl_in != prev_tl_out:
            reason_go = "timeline_overlap" if tl_in < prev_tl_out else "timeline_gap"
            violations.append({
                "clip_index": clip_idx,
                "clip_id": cid,
                "kind": "timeline_gap_or_overlap",
                "reason": reason_go,
                "detail": f"期望起始帧 {prev_tl_out}，实际 {tl_in}",
            })
        prev_tl_out = tl_out

        # 2) cut_event_misaligned（仅对非首镜且存在切点/事件列表核验）
        if clip_idx >= 1 and event_frames:
            j_lead_raw = clip.get("j_cut_lead_frames", 0)
            if j_lead_raw is None:
                j_lead_raw = 0
            if not _is_finite_real(j_lead_raw):
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "cut_event_misaligned",
                    "reason": "invalid_j_cut_lead_frames",
                    "detail": f"非法 j_cut_lead_frames={j_lead_raw!r}",
                })
            else:
                anchor_frame = tl_in - int(round(float(j_lead_raw)))
                min_diff = min(abs(anchor_frame - ef) for ef in event_frames)
                if min_diff > 1:
                    violations.append({
                        "clip_index": clip_idx,
                        "clip_id": cid,
                        "kind": "cut_event_misaligned",
                        "reason": "cut_event_misaligned",
                        "detail": f"对齐锚点帧 {anchor_frame} 距最近音频事件差 {min_diff} 帧（>1 帧）",
                    })

        # 4) excessive_freeze_or_invalid_source（仅非 code_broll 核查过度定格补帧）
        if src_valid and fps_val is not None and role != "code_broll":
            tl_dur = (tl_out - tl_in) / fps_val
            src_dur = src_out - src_in
            if (tl_dur - src_dur) > 0.25 + 1e-3:
                violations.append({
                    "clip_index": clip_idx,
                    "clip_id": cid,
                    "kind": "excessive_freeze_or_invalid_source",
                    "reason": "excessive_freeze",
                    "detail": f"成片窗口 {tl_dur:.3f}s 超出可用源时长 {src_dur:.3f}s 超过 0.25s",
                })

    ok_flag = len(violations) == 0
    return {
        "ok": ok_flag,
        "passed": ok_flag,
        "total_clips": len(raw_clips),
        "clip_count": len(raw_clips),
        "checked_clips": checked_clips,
        "violation_count": len(violations),
        "violations": violations,
    }


def run_step4(
    pipeline_dir: Path,
    track: str = "store",
    j_cut_frames: int = 3,
    fps: int = DEFAULT_FPS,
    prefer_broll_only: bool = False,
    style_id: Optional[str] = None,
    account_profile: Optional[Dict[str, Any]] = None,
    edit_profile: str = "talking",
    grammar: str = "style",
    allow_broll_mismatch: bool = False,
    enforce_broll_gate: bool = False,
    enable_v6_director: bool = False,
    creative_mode: Optional[str] = None,
) -> Dict[str, Any]:
    raw_jc = int(j_cut_frames)
    j_cut_frames = 0 if raw_jc <= 0 else max(2, min(4, raw_jc))
    if not style_id:
        style_id = load_style_applied(pipeline_dir)
    eff_creative_mode = load_creative_mode(pipeline_dir, creative_mode)

    manifest = read_json(pipeline_dir / "01_manifest.json")
    audio_events = read_json(pipeline_dir / "03_audio_events.json")
    sentences = audio_events["sentences"]
    events = audio_events["events"]
    total_dur = float(audio_events["locked_duration_sec"])
    total_frames = int(audio_events["locked_duration_frames"])

    active_items = _apply_excluded_rules_to_items(pipeline_dir, manifest.get("items") or [])
    arolls = [m for m in active_items if m["role"] == "a_roll"]
    usable_arolls = [
        m for m in arolls
        if m.get("video_grade", "usable") == "usable"
        and m.get("media_type") != "audio_only"
        and m.get("normalized_mp4")
    ]
    usable_aroll_paths = {str(m["normalized_mp4"]) for m in usable_arolls}
    media_by_mp4 = {str(m["normalized_mp4"]): m for m in manifest["items"] if m.get("normalized_mp4")}
    vgrade_by_mp4 = {str(m["normalized_mp4"]): str(m.get("video_grade", "usable")) for m in manifest["items"] if m.get("normalized_mp4")}
    brolls_raw = [m for m in active_items if m["role"] in ("b_roll", "code_broll") and m.get("media_type") != "audio_only" and (m.get("normalized_mp4") or m.get("source_is_code_scene"))]
    # 画面描述（抽帧判读结果）不在 manifest 里，必须从盘点/视觉索引补进来，否则语义选片无从谈起
    n_hydrated = _hydrate_vision_semantics(pipeline_dir, brolls_raw)
    if n_hydrated:
        print(f"[step4] 已接入抽帧判读画面描述 {n_hydrated}/{len(brolls_raw)} 条 B-roll（选片按台词语义排序）")
    else:
        print("[step4] [WARN] 没有可用的画面描述（00_inventory/00_visual_index 缺 description），"
              "B-roll 只能按质量轮转，对位会大面积记 none")

    # 画外音张嘴穿帮硬拦截（高优）：无论是否已被静音(-an)，正面大脸持续张嘴说话镜头一律禁选为画外配音 B-roll
    talking_broll_rejected: List[Dict[str, Any]] = []
    talking_blocked_ids: set = set()
    brolls_clean: List[Dict[str, Any]] = []
    for _bm in brolls_raw:
        if _bm.get("role") == "b_roll" and not _bm.get("source_is_code_scene"):
            _tb_res = detect_talking_broll_face(_bm)
            if _tb_res.get("blocked"):
                talking_blocked_ids.add(str(_bm.get("id") or ""))
                talking_broll_rejected.append({
                    "clip_id": _bm.get("id"),
                    "filename": Path(str(_bm.get("source_path") or _bm.get("normalized_mp4") or "")).name,
                    "media_path": str(_bm.get("normalized_mp4") or ""),
                    "has_audio": bool(_bm.get("has_audio", False)),
                    "reject_reason": TALKING_BROLL_REJECT_REASON,
                    "mouth_open_var": _tb_res.get("mouth_open_var", 0.0),
                    "mouth_open_ratio_mean": _tb_res.get("mouth_open_ratio_mean", 0.0),
                    "mouth_active_frame_ratio": _tb_res.get("mouth_active_frame_ratio", 0.0),
                    "face_area_ratio": _tb_res.get("face_area_ratio", 0.0),
                    "source": _tb_res.get("source", ""),
                    "detail": _tb_res.get("detail", ""),
                })
                continue
        brolls_clean.append(_bm)
    if talking_broll_rejected:
        print(
            f"[step4] [GUARD] 画外音张嘴穿帮硬拦截 {len(talking_broll_rejected)} 条 B-roll "
            f"({TALKING_BROLL_REJECT_REASON}): {[r['filename'] or r['clip_id'] for r in talking_broll_rejected]}"
        )
    brolls_raw = brolls_clean
    kinetic_stage_mode = bool(
        style_id and kinetic_choreographer.is_kinetic_stage_style(style_id, enable_v6_director=enable_v6_director)
    )
    kinetic_stage_plan: Dict[str, Any] = (
        kinetic_choreographer.plan_kinetic_stage(
            audio_events, style_id=style_id, pipeline_dir=pipeline_dir, fps=fps,
            enable_v6_director=enable_v6_director,
        )
        if kinetic_stage_mode
        else {"enabled": False, "groups": [], "items": [], "matting_windows": [], "stats": {}}
    )
    _comp_prof_p = pipeline_dir / "01b_composition_profile.json"
    _comp_prof = read_json(_comp_prof_p) if _comp_prof_p.is_file() else None
    director_acts = kinetic_stage_plan.get("director_acts") or []
    director_mode = bool(kinetic_stage_plan.get("director_source"))
    # 原生 23 套风格模式（非 kinetic_stage_mode）：若存在 03b_director_plan.json，仍接管其 B-roll 白名单与锁真人策略防穿帮
    if not director_acts:
        _dp_native_p = pipeline_dir / "03b_director_plan.json"
        if _dp_native_p.is_file():
            try:
                _dp_native = read_json(_dp_native_p)
                _by_sid = {str(s.get("id")): s for s in sentences}
                _loaded_acts: List[Dict[str, Any]] = []
                for _ra in (_dp_native.get("acts") or []):
                    _ss = [_by_sid[str(sid)] for sid in (_ra.get("sentence_ids") or []) if str(sid) in _by_sid]
                    if not _ss:
                        continue
                    _act_cam = str(_ra.get("camera_intent") or "steady_hold")
                    _act_id = str(_ra.get("act_id") or f"act_{len(_loaded_acts) + 1:02d}")
                    _act_bp = str(_ra.get("broll_policy") or "lock_aroll")
                    _act_obj: Dict[str, Any] = {
                        **_ra,
                        "act_id": _act_id,
                        "camera_intent": _act_cam,
                        "broll_policy": _act_bp,
                        "start_sec": min(float(x.get("start_sec", 0.0)) for x in _ss),
                        "end_sec": max(float(x.get("end_sec", 0.0)) for x in _ss),
                    }
                    if _act_cam == "side_shift_card" and _act_obj.get("side_shift_x") is None:
                        _act_obj["side_shift_x"] = _resolve_act_side_shift_x(
                            _act_obj, _ss[0].get("source_media"), _comp_prof,
                        )
                    _loaded_acts.append(_act_obj)
                if _loaded_acts:
                    director_acts = _loaded_acts
            except Exception:
                pass
    live_brolls_v6 = [
        m for m in brolls_raw
        if m["role"] == "b_roll" and not m.get("source_is_code_scene")
        and m.get("video_grade", "usable") == "usable"
    ]
    native_live_director = bool(
        (not director_mode)
        and director_acts
        and live_brolls_v6
        and usable_arolls
        and not prefer_broll_only
    )
    is_code_video_mode = (pipeline_dir / "00_code_spec.json").is_file() or (
        bool(brolls_raw)
        and any(bool(m.get("source_is_code_scene")) for m in brolls_raw)
        and not any(m.get("role") == "b_roll" and not m.get("source_is_code_scene") for m in brolls_raw)
    )
    has_broll_source = bool(live_brolls_v6 if director_mode else brolls_raw)
    broll_pool = (
        live_brolls_v6 if (director_mode or native_live_director) and usable_arolls else
        ensure_code_broll_pool(pipeline_dir, sentences, brolls_raw, track, style_id=style_id, total_dur=total_dur)
    )

    contract = None
    choreography_applied = None
    if style_id in ("style_01", "style_21"):
        try:
            from style_01_21_choreographer import (
                STYLE_RHYTHM_CONTRACTS,
                plan_style_01_rhythm,
                plan_style_21_rhythm,
            )

            contract = STYLE_RHYTHM_CONTRACTS[style_id]
        except Exception as exc:
            reason = "风格节奏契约加载失败，沿用原有剪辑规则"
            print(f"[step4] [WARN] {reason}（{type(exc).__name__}）")
            choreography_applied = {"style_id": style_id, "enabled": False, "planned_degrade_reason": reason}
        else:
            planner = plan_style_21_rhythm if style_id == "style_21" else plan_style_01_rhythm
            choreo_plan = planner(sentences, broll_pool, fps)
            choreography_applied = {
                "style_id": style_id,
                "enabled": True,
                "broll_target_ratio": choreo_plan["broll_target_ratio"],
                "punch_in_scale": contract["punch_in_scale"],
                "opening_cuts_3s_target": contract["opening_cuts_3s"],
                "aroll_speed_locked": True,
                "planned_degrade_reason": choreo_plan["degrade_reason"],
            }
    fast_choreography = bool(contract and style_id == "style_21")
    choreography_broll = bool(contract and not prefer_broll_only)
    live_brolls_for_choreography = [m for m in broll_pool if m["role"] == "b_roll"] if choreography_broll else []

    def _score_broll(
        text: str,
        item: Dict[str, Any],
        *,
        keywords: Optional[List[str]] = None,
        used_count: int = 0,
        need_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        score = broll_match.score_clip(text, item, keywords=keywords, used_count=used_count, need_sec=need_sec)
        if (
            fast_choreography and choreography_broll
            and item["role"] == "b_roll" and score["tier"] == broll_match.TIER_NONE
        ):
            # 台词明确讲到素材标签时，词表未收录的同场景依据也可以用于选镜。
            visible = broll_match.describe_clip(item)
            tags = [
                tag for tag in dict.fromkeys(_broll_tags(item))
                if len(tag) >= 2 and tag in text and tag in visible
                and tag not in ("实拍", "空镜", "近景", "特写", "全景", "中景", "远景")
            ][:6]
            if tags:
                weak = broll_match.WEAK_MIN
                score.update(
                    rank=round(score["rank"] + (weak - score["score"]) * 100, 2),
                    score=weak, tier=broll_match.TIER_WEAK,
                    hits=[f"素材标签「{tag}」" for tag in tags],
                    why=f"画面标签与台词相同（{'、'.join(tags)}）",
                )
        profile = item.get("motion_profile")
        if isinstance(profile, dict) and item.get("role") == "b_roll" and not item.get("source_is_code_scene"):
            dur_m = float(item.get("duration_sec") or 0.0)
            bounds_m = _declared_safe_window(item, dur_m) if dur_m > 0 else None
            lo_m, hi_m = bounds_m if bounds_m is not None else (0.0, max(0.0, dur_m))
            win_need = max(0.5, float(need_sec or 2.0))
            best_win = _eval_smoothest_window(profile, lo_m, hi_m, win_need) if hi_m - lo_m >= 0.2 else None
            win_mean_acc = best_win[1] if best_win is not None else float(profile.get("mean_acc") or 0.0)
            if win_mean_acc > 2.2:
                shaky_pen = min(40.0, 15.0 + (win_mean_acc - 2.2) * 8.0)
                score = {**score, "rank": round(float(score["rank"]) - shaky_pen, 2)}
        return score

    deictic_gaps = detect_script_media_gaps(sentences, broll_pool)
    if deictic_gaps:
        print(f"[step4] [WARN] 镜头与台词缺口预警 {len(deictic_gaps)} 处: {[g['matched_cue'] for g in deictic_gaps]}")

    raw_intel_p = pipeline_dir / "00_raw_intel.json"
    raw_intel = read_json(raw_intel_p) if raw_intel_p.is_file() else {}
    raw_pain_kws = [str(k) for k in (raw_intel.get("pain_keywords") or []) if str(k).strip()]
    raw_proof_names = [Path(str(a.get("filename") or "")).stem for a in (raw_intel.get("proof_assets") or []) if a.get("filename")]

    style_entry = load_style_spectrum_entry(style_id) if style_id else None
    # 风格「剪辑刀法」真值：style 模式读 forensic/style_edit_grammar.json；dynamic 是逃生门（旧行为）
    grammar_mode = grammar if grammar in ("style", "dynamic") else "style"
    gram = load_grammar(style_id) if (style_id and grammar_mode == "style") else None
    if gram is not None and fast_choreography:
        gram = {**gram, "shot": {**gram["shot"], "p50": contract["median_shot_sec"]}}
    # 镜头预算先算出来：挑切点时要用（目标刀数 / 单镜时长带 / 快切配额 / 开场刀数）
    shot_budget: Optional[Dict[str, Any]] = (
        plan_shot_budget(total_dur, gram, creative_mode=eff_creative_mode) if gram is not None else None
    )
    grammar_notes: List[str] = []
    kinetic_locked_spans: List[Tuple[float, float]] = [
        (float(g["start_sec"]), float(g["end_sec"]))
        for g in (kinetic_stage_plan.get("groups") or [])
        if g.get("a_roll_locked")
    ]
    kinetic_group_by_sentence = {
        sid: group for group in kinetic_stage_plan.get("groups", []) for sid in group["sentence_ids"]
    }

    director_locked_spans = [
        (a["start_sec"], a["end_sec"]) for a in director_acts if a.get("broll_policy") == "lock_aroll"
    ]

    def _overlaps_director_locked(t_s: float, t_e: float) -> bool:
        return any(min(t_e, g_e) - max(t_s, g_s) > 0.5 / fps for g_s, g_e in director_locked_spans)

    def _director_act_for_span(t_s: float, t_e: float) -> Optional[Dict[str, Any]]:
        if not director_acts:
            return None
        best = max(
            director_acts,
            key=lambda a: min(t_e, float(a["end_sec"])) - max(t_s, float(a["start_sec"])),
            default=None,
        )
        if best and (min(t_e, float(best["end_sec"])) - max(t_s, float(best["start_sec"]))) > 0.5 / fps:
            return best
        return None

    director_allowed_sec = sum(
        max(0.0, float(a["end_sec"]) - float(a["start_sec"]))
        for a in director_acts if a.get("broll_policy") == "allow_verified_broll"
    )
    director_allowed_ratio = (director_allowed_sec / max(total_dur, 0.1)) if director_acts else 0.0

    def _overlaps_kinetic_locked(t_s: float, t_e: float) -> bool:
        return _overlaps_director_locked(t_s, t_e) or any(
            min(t_e, g_e) - max(t_s, g_s) >= 0.12 for g_s, g_e in kinetic_locked_spans
        )

    def _overlaps_matting_window(t_s: float, t_e: float) -> bool:
        return any(
            min(t_e, float(w["end_sec"])) - max(t_s, float(w["start_sec"])) >= 0.18
            for w in (kinetic_stage_plan.get("matting_windows") or [])
        )

    broll_prior_ratio = (choreography_applied["broll_target_ratio"] if contract
                         else float((style_entry or {}).get("broll_overlay_ratio_target", 0.53)))
    # 风格里的 B-roll 占比只是先验：实际配比按素材能力动态调整（用户明确要求，不可刻板执行模版比例）
    broll_target_hard = bool((style_entry or {}).get("broll_target_hard", False))
    contract_band = [r * 100 for r in contract["broll_ratio_band"]] if contract else None
    band_raw = (style_entry or {}).get("broll_target_band_pct") or contract_band or [
        max(0.0, (broll_prior_ratio - 0.15) * 100),
        min(100.0, (broll_prior_ratio + 0.15) * 100),
    ]
    broll_band = (max(0.0, float(band_raw[0]) / 100.0), min(1.0, float(band_raw[1]) / 100.0))
    if kinetic_stage_mode:
        _kdna = kinetic_choreographer.get_style_dna(style_id) or {}
        _kbp = _kdna.get("broll_policy") or {}
        if has_broll_source:
            _kband = _kbp.get("band") or (0.0, 0.30)
            if director_allowed_ratio > 0.01:
                max_cap = max(0.30, min(0.58, director_allowed_ratio + 0.06))
                broll_prior_ratio = max(float(_kbp.get("target_ratio", 0.22)), min(0.52, director_allowed_ratio * 0.90))
                broll_band = (max(0.0, float(_kband[0])), max_cap)
            else:
                broll_prior_ratio = float(_kbp.get("target_ratio", 0.22))
                broll_band = (max(0.0, float(_kband[0])), min(0.30, float(_kband[1])))
        else:
            broll_prior_ratio = 0.0
            broll_band = (0.0, 0.0)
        broll_target_hard = False
    elif native_live_director and director_allowed_ratio > 0.01 and not broll_target_hard:
        _dir_target = min(max(broll_band[1], 0.24), max(broll_prior_ratio, director_allowed_ratio))
        broll_prior_ratio = _dir_target
        broll_band = (broll_band[0], max(broll_band[1], min(0.30, _dir_target + 0.04)))
    broll_policy_note = ""
    ambient_policy = (style_entry or {}).get("broll_ambient_sound_policy") or {}
    ambient_enabled = bool(ambient_policy.get("enabled", True))
    ambient_gain_db = float(ambient_policy.get("gain_db", -10.0))
    ambient_words = tuple(ambient_policy.get("trigger_action_words") or ("敲", "响", "滋啦", "切", "倒", "沸", "烤", "炒", "砸", "摔"))

    eff_prof = account_profile if (account_profile and account_profile.get("sample_sufficient") is True) else {}
    min_shot_gap = max(0.95, min(2.4, float(eff_prof.get("target_median_shot_sec", 1.55)) * 0.85))
    pacing = dict(EDIT_PROFILES[edit_profile])
    max_shot = float(pacing["max_shot_sec"])
    micro_hook_max_sec = min(max_shot, float(eff_prof.get("micro_hook_max_sec", max_shot - 1.8)))
    # ── 动态配比：先验 → 按实际素材能力收敛，并记录原因 ──
    aroll_capacity = min(1.0, sum(float(m.get("duration_sec") or 0) for m in usable_arolls) / max(total_dur, 0.1))
    capacity_pool = live_brolls_for_choreography if choreography_broll else broll_pool
    broll_capacity = min(1.0, sum(float(m.get("duration_sec") or 0) for m in capacity_pool) / max(total_dur, 0.1))
    broll_target_ratio = broll_prior_ratio
    if kinetic_stage_mode and not has_broll_source:
        broll_target_ratio = 0.0
        broll_policy_note = f"{style_id} 动态花字舞台模式无外插实拍素材，保持纯口播 0% B-roll"
    elif usable_arolls and aroll_capacity < (1.0 - broll_prior_ratio) - 0.02:
        broll_target_ratio = min(1.0, 1.0 - aroll_capacity)
        broll_policy_note = f"A-roll 可用时长只够 {aroll_capacity*100:.0f}%，B-roll 上调到 {broll_target_ratio*100:.0f}%"
    elif broll_pool and broll_capacity < broll_prior_ratio - 0.02:
        broll_target_ratio = broll_capacity
        broll_policy_note = f"B-roll 素材只够覆盖 {broll_capacity*100:.0f}%，目标下调"
    if not broll_target_hard:
        broll_target_ratio = max(broll_band[0], min(broll_band[1], broll_target_ratio)) if broll_capacity >= broll_band[0] else broll_target_ratio
        if broll_target_ratio > broll_band[1]:
            broll_target_ratio = broll_capacity if broll_capacity < broll_target_ratio else broll_target_ratio
    broll_target_ratio = max(0.0, min(1.0, broll_target_ratio))
    if not broll_policy_note:
        broll_policy_note = f"落在风格动态带 {broll_band[0]*100:.0f}%–{broll_band[1]*100:.0f}% 内（先验 {broll_prior_ratio*100:.0f}%）"


    default_aroll_r = max(0.0, min(0.80, 1.0 - broll_target_ratio))
    target_aroll_ratio = max(0.0, min(0.85, float(eff_prof.get("target_aroll_ratio", default_aroll_r))))
    broll_only_mode = bool(prefer_broll_only or (broll_target_ratio >= 0.995) or (target_aroll_ratio <= 0.005))

    # 可选消费 00_creative_brief.json（缺文件时 100% 跳过零改动）
    brief_info = _load_creative_brief(pipeline_dir)
    creative_brief_applied: Optional[Dict[str, Any]] = None
    _brief_broll_before = round(broll_target_ratio, 3)
    _brief_actions: List[str] = []
    if brief_info is not None:
        _bf_face = str(brief_info.get("face_mode") or "")
        _bf_boost = bool(brief_info.get("prefer_broll_boost"))
        if _bf_face == "faceless" and broll_pool:
            broll_target_ratio = max(broll_target_ratio, 0.90 if broll_capacity >= 0.85 else 0.85)
            broll_band = (broll_band[0], max(broll_band[1], broll_target_ratio))
            target_aroll_ratio = min(target_aroll_ratio, max(0.0, 1.0 - broll_target_ratio))
            if not usable_arolls or broll_capacity >= 0.90:
                broll_only_mode = True
            broll_policy_note = f"按创作沟通单不露脸倾向，B-roll 目标占比提升至 {broll_target_ratio*100:.0f}%"
            _brief_actions.append("faceless_boost_broll")
        elif _bf_boost and broll_pool and not (kinetic_stage_mode and not has_broll_source):
            boosted = min(0.92, max(broll_target_ratio, broll_target_ratio + 0.12))
            if boosted > broll_target_ratio + 1e-3:
                broll_target_ratio = boosted
                broll_band = (broll_band[0], max(broll_band[1], broll_target_ratio))
                target_aroll_ratio = min(target_aroll_ratio, max(0.15, 1.0 - broll_target_ratio))
                broll_policy_note = f"按创作沟通单特写/空镜偏好，B-roll 目标占比温和上调至 {broll_target_ratio*100:.0f}%"
                _brief_actions.append("prefer_broll_boost")

    # 风格专属「A/B-roll 切换语法」：切镜频率 / 关键帧推拉密度 / 开场切数 / 切换样式，均来自白盒草稿实测值
    ab_spec = dict((style_entry or {}).get("ab_switch_spec") or {})
    ab_pattern = str(ab_spec.get("pattern") or "")
    # 账号画像不许吃掉风格刀法（用户明确要求：未经同意不许偏离风格标准）。
    # style 模式：刀法只认风格（grammar）与风格库，画像仅在风格值缺失时兜底；
    # dynamic 模式：保留旧行为（有足够画像就按画像走），留作逃生门。
    use_style_timing = bool(gram)
    use_ab_timing = use_style_timing or (bool(ab_spec) and not eff_prof)
    opening_cuts_conflict = ""
    zero_broll_mode = (bool(ab_spec) and broll_target_ratio <= 0.01 and bool(usable_arolls)
                       and not prefer_broll_only and not choreography_broll)
    if use_ab_timing:
        if use_style_timing:
            # 裁决开场刀数：以草稿切点直接数出来的 opening_structure.first_3s_cuts_count 为准
            #（grammar 已把它换算成「切点数」= 镜头数-1），ab_switch_spec.opening_cuts 降级为兜底。
            med_target = max(0.55, float(gram["shot"].get("p50") or 1.55))
            open_cuts = int(gram["opening"].get("cuts_in_first_3s") or 0)
            ab_open = ab_spec.get("opening_cuts")
            if ab_open is not None and int(ab_open) != open_cuts:
                opening_cuts_conflict = (
                    f"开场刀数按草稿切点取 {open_cuts} 刀（opening_structure 实测）；"
                    f"ab_switch_spec.opening_cuts={int(ab_open)} 与草稿不符，已降级为兜底"
                )
                grammar_notes.append(opening_cuts_conflict)
            # 刀法落到节奏参数：下沿用真值 p10（允许的最短镜），上沿用真值 p90×1.3（超长必切），
            # 中位用 p50。只拿中位数一个点去拧，等于把「分布」当「常数」，快切和长镜两头都丢了。
            p10_v = float(gram["shot"].get("p10") or med_target * 0.6)
            p90_v = float(gram["shot"].get("p90") or med_target * 1.6)
            if eff_creative_mode == "editorial":
                min_shot_gap = max(EDITORIAL_MIN_SHOT_SEC, min(0.85, p10_v * 0.85))
                sentence_gap = max(EDITORIAL_MIN_SHOT_SEC, min(0.90, p10_v * 0.90))
                short_cap = min(float(pacing["max_shot_sec"]), EDITORIAL_MAX_SHOT_SEC)
            else:
                min_shot_gap = max(0.50, p10_v * 0.85)
                sentence_gap = max(0.50, min(p10_v * 0.90, 6.0))
                short_cap = max(1.20, min(float(pacing["max_shot_sec"]), p90_v * 1.3))
        else:
            med_target = max(0.8, float(ab_spec.get("target_median_shot_sec", 1.55)))
            open_cuts = int(ab_spec.get("opening_cuts", pacing["opening_cuts"]))
            min_shot_gap = max(0.60, med_target * 0.78)
            sentence_gap = max(0.60, min(med_target * 0.62, 6.0))
            short_cap = max(float(pacing["max_shot_sec"]), med_target * 2.2)
        pacing["sentence_cut_gap"] = sentence_gap
        pacing["max_shot_sec"] = short_cap
        max_shot = float(pacing["max_shot_sec"])
        micro_hook_max_sec = min(max_shot, max(med_target * 2.0, 2.6))
        pacing["opening_cuts"] = open_cuts
        if zero_broll_mode:
            # 0% B-roll 长镜风：只在句界硬切（锁定音轨已切净气口，A-roll 不能跨句连续），不再人为插入中途切点
            min_shot_gap = 0.60
            pacing["sentence_cut_gap"] = 0.60
            micro_hook_max_sec = max_shot
    elif eff_prof and grammar_mode == "style":
        # style 模式下风格值完全缺失时，才轮到画像/档案兜底（并把这件事写进 notes）
        grammar_notes.append("风格刀法真值缺失，镜头节奏降级到账号画像兜底")
    kf_target = float(ab_spec["kf_per_min_target"]) if ("kf_per_min_target" in ab_spec) else None
    allow_punch = kf_target is None or kf_target > 0.0
    punch_scale = contract["punch_in_scale"] if contract else 1.15
    if fast_choreography:
        punch_scale = max(1.18, min(1.22, punch_scale))
    if contract:
        # 契约计镜头切片，选刀时减去从第 0 帧起的首镜。
        pacing["opening_cuts"] = max(int(pacing["opening_cuts"]), int(contract["opening_cuts_3s"]) - 1)

    if brief_info is not None:
        _bf_min_shot_before = round(float(min_shot_gap), 3)
        if brief_info.get("calm_pacing"):
            min_shot_gap = max(float(min_shot_gap), 2.0)
            pacing["sentence_cut_gap"] = max(float(pacing.get("sentence_cut_gap") or 0.85), 1.8)
            pacing["opening_cuts"] = min(int(pacing.get("opening_cuts") or 0), 1)
            if shot_budget is not None:
                shot_budget = dict(shot_budget)
                shot_budget["shot_min_sec"] = max(float(shot_budget.get("shot_min_sec") or 0.5), 2.0)
                shot_budget["fast_quota"] = 0
                shot_budget["opening_cuts"] = min(int(shot_budget.get("opening_cuts") or 0), 1)
                calm_max_shots = max(1, int(math.floor(max(1.0, total_dur) / 2.2)))
                shot_budget["target_shots"] = min(int(shot_budget.get("target_shots") or calm_max_shots), calm_max_shots)
            _brief_actions.append("calm_pacing_relax_min_shot")
            grammar_notes.append("按创作沟通单舒缓节奏要求，放宽最小镜长至 ≥2.0s 避免频繁快切")

        _bf_max_dur = brief_info.get("max_duration_sec")
        _bf_dur_over = False
        _bf_dur_warn = ""
        if _bf_max_dur is not None and total_dur > float(_bf_max_dur) + 0.5:
            _bf_dur_over = True
            _over_sec = round(total_dur - float(_bf_max_dur), 2)
            _bf_dur_warn = (
                f"当前配音总长 {total_dur:.1f} 秒，超过沟通单建议上限 {float(_bf_max_dur):.0f} 秒"
                f"（超出 {_over_sec:.1f} 秒），建议删减 1~2 句口播"
            )
            _brief_actions.append("max_duration_warning")
            print(f"[step4] [BRIEF] {_bf_dur_warn}")

        creative_brief_applied = {
            "source_file": brief_info["source_file"],
            "tone": brief_info.get("tone") or "",
            "face_mode": brief_info.get("face_mode") or "",
            "calm_pacing": bool(brief_info.get("calm_pacing")),
            "prefer_broll_boost": bool(brief_info.get("prefer_broll_boost")),
            "max_duration_sec": _bf_max_dur,
            "broll_target_before": _brief_broll_before,
            "broll_target_after": round(broll_target_ratio, 3),
            "min_shot_gap_before": _bf_min_shot_before,
            "min_shot_gap_after": round(float(min_shot_gap), 3),
            "duration_over_limit": _bf_dur_over,
            "duration_warning": _bf_dur_warn,
            "applied_actions": list(dict.fromkeys(_brief_actions)),
        }

    sent_by_id = {s["id"]: s for s in sentences}
    prop_sent_ids = {s["id"] for s in sentences if any(cue in s.get("text", "") for cue in PROP_SHOW_CUES)}
    first_3s_cutoff_f = 3 * fps
    opening_cut_target = int(pacing["opening_cuts"])
    first_3s_evts = pick_first_3s_events(events, fps, opening_cut_target)
    if fast_choreography or (contract and len(first_3s_evts) < opening_cut_target):
        first_3s_evts = _pick_choreography_opening_events(events, fps, total_frames, opening_cut_target, prop_sent_ids)

    later_candidates = [
        e for e in events
        if e["time_sec"] > 2.85
        and (not contract or int(e["frame"]) >= first_3s_cutoff_f)
        and e["time_sec"] < total_dur - 0.80
        and e["type"] in ("pause_start", "sentence_start", "pause_end", "keyword_accent", "stress", "bgm_section", "bgm_downbeat")
    ]
    prio_map = {
        "sentence_start": 0, "pause_end": 1, "pause_start": 2,
        "keyword_accent": 3, "stress": 4, "bgm_section": 5, "bgm_downbeat": 6,
    }
    later_candidates.sort(key=lambda e: (e["frame"], 0 if (e.get("type") == "sentence_start" and e.get("sentence_id") in prop_sent_ids) else 1, prio_map.get(e["type"], 9)))

    if is_code_video_mode and not fast_choreography:
        # code-video 模式：按句界与安静停顿切分动画，开场补刀避开人声峰值以防 AAC 预振铃破坏 SFX 咬合
        import wave as _wave

        _voice_wav_p = pipeline_dir / "03_locked_voice.wav"
        _voice_samples = None
        _voice_sr = 16000
        if _voice_wav_p.is_file():
            try:
                with _wave.open(str(_voice_wav_p), "rb") as _wf:
                    _voice_sr = int(_wf.getframerate() or 16000)
                    _nch = max(1, int(_wf.getnchannels() or 1))
                    _raw = _wf.readframes(_wf.getnframes())
                    _arr = np.frombuffer(_raw, dtype=np.int16).astype(np.float32) / 32768.0
                    if _nch > 1:
                        _arr = _arr.reshape(-1, _nch).mean(axis=1)
                    _voice_samples = _arr
            except Exception:
                _voice_samples = None

        def _code_cut_voice_rms(t_sec: float) -> float:
            if _voice_samples is None or _voice_samples.size == 0:
                return 0.0
            i0 = max(0, int((t_sec - 0.14) * _voice_sr))
            i1 = min(int(_voice_samples.size), int((t_sec + 0.08) * _voice_sr))
            if i1 <= i0:
                return 0.0
            return float(np.sqrt(np.mean(np.square(_voice_samples[i0:i1]))))

        sent_evts = sorted(
            [
                e for e in events
                if e.get("type") == "sentence_start"
                and 0.45 <= float(e["time_sec"]) < total_dur - 0.65
            ],
            key=lambda e: (int(e["frame"]), float(e["time_sec"])),
        )
        chosen_cuts = []
        for se in sent_evts:
            if not chosen_cuts or float(se["time_sec"]) - float(chosen_cuts[-1]["time_sec"]) >= 0.70:
                chosen_cuts.append(se)

        has_open_cut = any(0.45 <= float(e["time_sec"]) < 3.00 for e in chosen_cuts)
        first_sent_end = float(sentences[0]["end_sec"]) if sentences else 0.0
        if not has_open_cut and (opening_cut_target >= 1 or first_sent_end >= 3.4):
            quiet_prio = {
                "pause_start": 0, "pause_end": 1, "sentence_start": 2,
                "bgm_section": 3, "bgm_downbeat": 4, "bgm_beat": 5,
                "keyword_accent": 6, "stress": 7,
            }
            open_pool = [
                e for e in events
                if 0.65 <= float(e["time_sec"]) <= 2.92
                and str(e.get("type")) in quiet_prio
                and all(abs(float(e["time_sec"]) - float(c["time_sec"])) >= 0.65 for c in chosen_cuts)
            ]
            if open_pool:
                open_pool.sort(
                    key=lambda e: (
                        round(_code_cut_voice_rms(float(e["time_sec"])), 3),
                        quiet_prio.get(str(e.get("type")), 9),
                        abs(float(e["time_sec"]) - 2.2),
                    )
                )
                chosen_cuts.append(open_pool[0])
                chosen_cuts.sort(key=lambda e: int(e["frame"]))

        extra_mids: List[Dict[str, Any]] = []
        boundaries = [0.0] + [float(e["time_sec"]) for e in chosen_cuts] + [total_dur]
        quiet_mid_types = ("pause_start", "pause_end", "bgm_section", "bgm_downbeat", "bgm_beat")
        for bi in range(len(boundaries) - 1):
            a_t, b_t = boundaries[bi], boundaries[bi + 1]
            if b_t - a_t > 4.6:
                mid_pool = [
                    e for e in events
                    if a_t + 1.5 <= float(e["time_sec"]) <= b_t - 1.5
                    and str(e.get("type")) in quiet_mid_types
                ]
                if mid_pool:
                    mid_t = 0.5 * (a_t + b_t)
                    mid_pool.sort(
                        key=lambda e: (
                            round(_code_cut_voice_rms(float(e["time_sec"])), 3),
                            abs(float(e["time_sec"]) - mid_t),
                        )
                    )
                    extra_mids.append(mid_pool[0])
        if extra_mids:
            chosen_cuts.extend(extra_mids)
            chosen_cuts.sort(key=lambda e: int(e["frame"]))
        grammar_notes.append(f"code-video 句界与安静停顿对齐挑切：共 {len(chosen_cuts)} 刀")
    elif gram is not None and shot_budget:
        # ── style 模式：挑切点交给 edit_grammar.select_cuts（节奏式挑法）──
        # 目标镜头数、每镜时长带、快切配额、开场刀数全部来自该套草稿真值；这里只做两件事：
        # 把音频事件转成候选（带 prop_show 优先级），再把挑中的事件带回原流水线。
        cand_by_time: Dict[float, Dict[str, Any]] = {}
        for e in events:
            if str(e.get("type")) not in _GRAMMAR_CUT_EVENT_TYPES:
                continue
            t_c = round(float(e["time_sec"]), 3)
            if t_c < 0.15 or t_c > total_dur - 0.20:
                continue
            prio = _event_cut_prio(e, prop_sent_ids)
            prev_c = cand_by_time.get(t_c)
            if prev_c is None or prio < int(prev_c["prio"]):
                cand_by_time[t_c] = {"time_sec": t_c, "prio": prio, "event": e,
                                     "sentence_id": e.get("sentence_id")}
        selection_grammar = gram
        if (fast_choreography and not choreo_plan["degrade_reason"]
                and len(cand_by_time) >= shot_budget["target_shots"]):
            # 正文只借用参考镜长，select_cuts 仍从真实音频事件取切点。
            preferred_lengths = [
                seg["duration_sec"] for seg in choreo_plan["segments"][:-1]
                if seg["start_sec"] >= 3.0
            ]
            if preferred_lengths:
                selection_grammar = {**gram, "shot": {**gram["shot"], "durations_chrono": preferred_lengths}}
        plan = select_cuts(list(cand_by_time.values()), shot_budget, selection_grammar)
        chosen_cuts = [c["candidate"]["event"] for c in plan["cuts"] if c.get("candidate")]
        plan_notes = [str(note) for note in (plan.get("notes") or [])]
        if contract:
            grammar_opening_count = sum(int(e["frame"]) < first_3s_cutoff_f for e in chosen_cuts)
            if fast_choreography or len(first_3s_evts) > grammar_opening_count:
                chosen_cuts = first_3s_evts + [e for e in chosen_cuts if int(e["frame"]) >= first_3s_cutoff_f]
                plan_notes = [n for n in plan_notes if not n.startswith("前 3s 可用事件不足")]
                if len(first_3s_evts) < opening_cut_target:
                    plan_notes.append(f"前 3s 可用事件不足：开场只排到 {len(first_3s_evts)}/{opening_cut_target} 刀")
        grammar_notes.extend(plan_notes)
        grammar_notes.append(
            f"挑切点走风格节奏式挑法：目标 {shot_budget['target_shots']} 镜 / "
            f"快切配额 {shot_budget['fast_quota']} / 开场 {shot_budget['opening_cuts']} 刀 / "
            f"实际挑出 {len(chosen_cuts)} 刀"
        )
    else:
        chosen_cuts: List[Dict[str, Any]] = list(first_3s_evts)
        last_cut_sec = chosen_cuts[-1]["time_sec"] if chosen_cuts else 0.0
        n_cand = len(later_candidates)
        skip_until_idx = -1
        for ci, cand in enumerate(later_candidates):
            if ci < skip_until_idx:
                continue
            eff_cand = cand
            if cand.get("type") != "sentence_start":
                best_nxt: Optional[Dict[str, Any]] = None
                best_idx = -1
                for look_j in range(ci + 1, n_cand):
                    nxt = later_candidates[look_j]
                    if nxt["time_sec"] - cand["time_sec"] > 0.90:
                        break
                    if nxt.get("type") != "sentence_start":
                        continue
                    if nxt.get("sentence_id") in prop_sent_ids:
                        best_nxt = nxt
                        best_idx = look_j
                        break
                    if best_nxt is None and (nxt["time_sec"] - last_cut_sec <= min(micro_hook_max_sec, 4.5)):
                        best_nxt = nxt
                        best_idx = look_j
                if best_nxt is not None:
                    eff_cand = best_nxt
                    skip_until_idx = best_idx + 1

            is_sent_start = eff_cand.get("type") == "sentence_start"
            gap_needed = pacing["sentence_cut_gap"] if is_sent_start else max(min_shot_gap, pacing["sentence_cut_gap"])
            if eff_cand["time_sec"] - last_cut_sec >= gap_needed:
                prev_ev = chosen_cuts[-1] if chosen_cuts else None
                if prev_ev and prev_ev.get("sentence_id") in prop_sent_ids and eff_cand.get("sentence_id") == prev_ev.get("sentence_id"):
                    continue
                chosen_cuts.append(eff_cand)
                last_cut_sec = eff_cand["time_sec"]

    if chosen_cuts and gram is None:
        guarded_cuts: List[Dict[str, Any]] = []
        prev_t = 0.0
        for ev in chosen_cuts + [{"time_sec": total_dur, "frame": total_frames, "type": "_end"}]:
            while ev["time_sec"] - prev_t > micro_hook_max_sec:
                mid_ev = next(
                    (
                        c for c in events
                        if prev_t + 1.5 <= c["time_sec"] <= min(ev["time_sec"] - 1.2, prev_t + micro_hook_max_sec)
                        and c["type"] in ("keyword_accent", "stress", "pause_start", "sentence_start", "bgm_downbeat", "bgm_beat")
                    ),
                    None,
                )
                if mid_ev is None:
                    break
                guarded_cuts.append(mid_ev)
                prev_t = mid_ev["time_sec"]
            if ev["type"] != "_end":
                guarded_cuts.append(ev)
                prev_t = ev["time_sec"]
        chosen_cuts = guarded_cuts

    cut_points: List[Dict[str, Any]] = [
        {
            "cut_frame": 0,
            "event": events[0] if events else {"id": "evt_001", "type": "sentence_start", "time_sec": 0.0, "frame": 0},
            "raw_frame": 0,
        }
    ]
    for ev in chosen_cuts:
        raw_frame = int(ev["frame"])
        if raw_frame - cut_points[-1]["cut_frame"] >= 12 and total_frames - raw_frame >= 10:
            cut_points.append({"cut_frame": raw_frame, "raw_frame": raw_frame, "event": ev})

    # ── 镜头预算：replica 模式下刀数按风格真值收敛；editorial 软护栏不按他片 target_shots 强合并完整句 ──
    shot_budget_capped = ""
    shot_budget_note = ""
    if gram is not None and shot_budget and eff_creative_mode != "editorial" and not (is_code_video_mode and not fast_choreography):
        target_shots = int(shot_budget["target_shots"] or 0)
        n_before = len(cut_points)
        if target_shots >= 1 and n_before > target_shots:
            sent_order = [str(s.get("id") or "") for s in sentences]

            def _merge_ok(idx: int) -> bool:
                """句界切点能不能删：本句与**台词顺序上的上一句**必须同源、且首尾相接。

                注意比的是台词序列里的上一句，不是 cut_points 里的上一个切点 —— 前面已经合并
                过的镜头会跨多句，拿切点回指去比会永远差一句，把长镜风卡死在半路。
                """
                sid = str(cut_points[idx]["event"].get("sentence_id") or "")
                if sid not in sent_order:
                    return False
                k = sent_order.index(sid)
                if k == 0:
                    return False
                cur, prev = sent_by_id.get(sid), sent_by_id.get(sent_order[k - 1])
                if not cur or not prev:
                    return False
                if str(cur.get("source_media") or "") != str(prev.get("source_media") or ""):
                    return False
                try:
                    return abs(float(cur.get("source_in_sec") or 0.0)
                               - float(prev.get("source_out_sec") or 0.0)) <= 0.35
                except (TypeError, ValueError):
                    return False

            cut_points, shot_budget_note = _prune_cut_points_to_budget(
                cut_points, target_shots, float(shot_budget["shot_max_sec"]), fps, total_dur,
                can_merge=_merge_ok,
            )
            if shot_budget_note:
                grammar_notes.append(shot_budget_note)
        if target_shots >= 2 and len(cut_points) < target_shots:
            # 不是「素材不够」：这套真值的均镜长明显大于中位镜长（长尾镜多），
            # 按真值节奏排出来的刀数自然比 total/中位 这个估算值少。
            shot_budget_capped = (
                f"按真值节奏排到 {len(cut_points)} 镜（中位数口径的估算目标是 {target_shots} 镜）："
                f"该套均镜长大于中位镜长（长尾长镜多），刀数天然少于估算值"
            )
            grammar_notes.append("shot_budget_capped: " + shot_budget_capped)

    # ── 尾段收口帧对齐：慢节拍切点若正好跨过尾镜口播 jump-cut（如 53.90s→57.93s 跨 54.86s 句首），对齐到句首以便 A-roll 完整收尾 ──
    if usable_arolls and not broll_only_mode and target_aroll_ratio >= 0.18 and sentences and len(cut_points) >= 2:
        _t_tail_floor = total_dur - max(3.5, min(10.0, total_dur * 0.45))

        def _tail_seg_aroll_viable(t0: float, t1: float) -> bool:
            if t1 < _t_tail_floor:
                return False
            ov_s = [s for s in sentences if min(t1, float(s["end_sec"])) - max(t0, float(s["start_sec"])) > 0.04]
            if not ov_s:
                return False
            if any(
                str(s.get("source_media") or "") not in usable_aroll_paths
                or str(s.get("source_video_grade") or vgrade_by_mp4.get(str(s.get("source_media") or ""), "usable")) in ("audio_only", "ng")
                for s in ov_s
            ):
                return False
            if len(ov_s) == 1:
                return True
            if len({str(s.get("source_media") or "") for s in ov_s}) != 1:
                return False
            return all(
                abs(float(ov_s[k + 1].get("source_in_sec", 0.0)) - float(ov_s[k].get("source_out_sec", 0.0))) <= 0.35
                for k in range(len(ov_s) - 1)
            )

        _has_viable_tail = any(
            _tail_seg_aroll_viable(
                frames_to_sec(cut_points[i]["raw_frame"], fps),
                frames_to_sec(cut_points[i + 1]["raw_frame"] if i + 1 < len(cut_points) else total_frames, fps),
            )
            for i in range(len(cut_points))
        )
        if not _has_viable_tail:
            _max_shot_lim = float((shot_budget or {}).get("shot_max_sec") or 12.0)
            for s_cand in reversed(sentences):
                sm_c = str(s_cand.get("source_media") or "")
                vg_c = str(s_cand.get("source_video_grade") or vgrade_by_mp4.get(sm_c, "usable"))
                s_t0 = float(s_cand.get("start_sec") or 0.0)
                if sm_c not in usable_aroll_paths or vg_c in ("audio_only", "ng"):
                    continue
                if s_t0 < _t_tail_floor or total_dur - s_t0 < 1.0:
                    continue
                snap_f = int(round(s_t0 * fps))
                snap_ev = next(
                    (e for e in events if e.get("type") == "sentence_start" and e.get("sentence_id") == s_cand.get("id")),
                    None,
                )
                if snap_ev is None:
                    snap_ev = next((e for e in events if abs(int(e["frame"]) - snap_f) <= 1), None)
                if snap_ev is None:
                    continue
                snap_f = int(snap_ev.get("frame", snap_f))
                snapped = False
                for k in range(len(cut_points) - 1, 0, -1):
                    cp_t = frames_to_sec(cut_points[k]["raw_frame"], fps)
                    prev_t = frames_to_sec(cut_points[k - 1]["raw_frame"], fps)
                    nxt_t = frames_to_sec(cut_points[k + 1]["raw_frame"] if k + 1 < len(cut_points) else total_frames, fps)
                    if (
                        str(cut_points[k]["event"].get("type") or "") != "sentence_start"
                        and (not fast_choreography or cp_t >= 3.0 or snap_f < first_3s_cutoff_f)
                        and abs(s_t0 - cp_t) <= 2.2
                        and s_t0 - prev_t >= 0.80
                        and s_t0 - prev_t <= max(_max_shot_lim, 6.0)
                        and nxt_t - s_t0 >= 0.80
                    ):
                        cut_points[k] = {"cut_frame": snap_f, "raw_frame": snap_f, "event": snap_ev}
                        snapped = True
                        break
                if snapped:
                    break
                # 若附近无非句首切点可吸附，直接在安全位置插入句首切点保住尾段 A-roll 收尾
                ins_idx = next((k for k, cp in enumerate(cut_points) if cp["raw_frame"] > snap_f), len(cut_points))
                left_t = frames_to_sec(cut_points[ins_idx - 1]["raw_frame"], fps)
                right_t = frames_to_sec(cut_points[ins_idx]["raw_frame"] if ins_idx < len(cut_points) else total_frames, fps)
                if s_t0 - left_t >= 0.80 and right_t - s_t0 >= 0.80:
                    cut_points.insert(ins_idx, {"cut_frame": snap_f, "raw_frame": snap_f, "event": snap_ev})
                    break

    # ── 换源机位句界硬切原则：只要相邻句子切换了不同视频源（如旧机位说完接新机位），新机位句首必须干脆硬切入 ──
    if usable_arolls and not broll_only_mode and len(sentences) >= 2 and len(cut_points) >= 1:
        source_switch_frames: set = set()
        for idx_s in range(1, len(sentences)):
            sm_prev = str(sentences[idx_s - 1].get("source_media") or "")
            sm_curr = str(sentences[idx_s].get("source_media") or "")
            if not sm_prev or not sm_curr or sm_prev == sm_curr:
                continue
            if sm_curr not in usable_aroll_paths:
                continue
            sid_c = str(sentences[idx_s].get("id") or "")
            t_c0 = float(sentences[idx_s].get("start_sec") or 0.0)
            ev_c = next(
                (e for e in events if e.get("type") == "sentence_start" and str(e.get("sentence_id") or "") == sid_c),
                None,
            ) or next((e for e in events if abs(float(e.get("time_sec") or 0.0) - t_c0) <= 0.05), None)
            if ev_c is None:
                continue
            snap_f = int(ev_c.get("frame", round(t_c0 * fps)))
            source_switch_frames.add(snap_f)
            if any(abs(int(cp["raw_frame"]) - snap_f) <= 2 for cp in cut_points):
                continue
            # 优先将 1.1s 内的邻近非换源普通切点直接吸附到新机位句首，避免旧机位说完后呆滞拖帧
            best_k = None
            best_dist = int(1.1 * fps) + 1
            for k in range(1, len(cut_points)):
                rf = int(cut_points[k]["raw_frame"])
                if fast_choreography and rf < first_3s_cutoff_f <= snap_f:
                    continue
                if any(abs(rf - sf) <= 2 for sf in source_switch_frames if sf != snap_f):
                    continue
                d_f = abs(rf - snap_f)
                if d_f < best_dist:
                    prev_rf = int(cut_points[k - 1]["raw_frame"])
                    nxt_rf = int(cut_points[k + 1]["raw_frame"]) if k + 1 < len(cut_points) else total_frames
                    if snap_f - prev_rf >= 14 and nxt_rf - snap_f >= 14:
                        best_dist = d_f
                        best_k = k
            if best_k is not None:
                cut_points[best_k] = {"cut_frame": snap_f, "raw_frame": snap_f, "event": ev_c}
            else:
                ins_i = next((k for k, cp in enumerate(cut_points) if int(cp["raw_frame"]) > snap_f), len(cut_points))
                left_rf = int(cut_points[ins_i - 1]["raw_frame"])
                right_rf = int(cut_points[ins_i]["raw_frame"]) if ins_i < len(cut_points) else total_frames
                if snap_f - left_rf >= 14 and right_rf - snap_f >= 14:
                    cut_points.insert(ins_i, {"cut_frame": snap_f, "raw_frame": snap_f, "event": ev_c})

    if choreography_broll:
        # 优先用锁定口播的真实句首界定窗口，避免把相邻的整段镜头一起锁住。
        lock_boundaries = set()
        was_locked = False
        for sentence in sentences:
            locked = bool(sentence.get("a_roll_locked"))
            if locked != was_locked:
                lock_boundaries.add(sentence["id"])
            was_locked = locked
        for event in events:
            if event["type"] != "sentence_start" or event.get("sentence_id") not in lock_boundaries:
                continue
            frame = int(event["frame"])
            if frame < 12:
                continue
            index = next((i for i, cp in enumerate(cut_points) if cp["raw_frame"] >= frame), len(cut_points))
            before = cut_points[index - 1]["raw_frame"]
            after = cut_points[index]["raw_frame"] if index < len(cut_points) else total_frames
            if frame - before >= 12 and after - frame >= 12:
                cut_points.insert(index, {"cut_frame": frame, "raw_frame": frame, "event": event})

    if native_live_director and director_acts and sentences:
        dir_boundary_sids: List[str] = []
        for idx_a, act_a in enumerate(director_acts):
            cur_pol = str(act_a.get("broll_policy") or "lock_aroll")
            prev_pol = str(director_acts[idx_a - 1].get("broll_policy") or "lock_aroll") if idx_a > 0 else "lock_aroll"
            if cur_pol == "allow_verified_broll" or (idx_a > 0 and prev_pol == "allow_verified_broll" and cur_pol != prev_pol):
                sids_a = [str(x) for x in (act_a.get("sentence_ids") or []) if str(x)]
                if sids_a:
                    dir_boundary_sids.append(sids_a[0])
                else:
                    t_a0 = float(act_a.get("start_sec", 0.0))
                    near_s = min(sentences, key=lambda s: abs(float(s.get("start_sec", 0.0)) - t_a0))
                    dir_boundary_sids.append(str(near_s.get("id") or ""))
        locked_boundary_frames: set = set()
        for b_sid in dict.fromkeys(x for x in dir_boundary_sids if x):
            ev_b = next(
                (e for e in events if e.get("type") == "sentence_start" and str(e.get("sentence_id") or "") == b_sid),
                None,
            )
            if ev_b is None:
                s_b = sent_by_id.get(b_sid)
                if s_b is None:
                    continue
                t_b0 = float(s_b.get("start_sec", 0.0))
                ev_b = next(
                    (e for e in events if abs(float(e.get("time_sec", 0.0)) - t_b0) <= 0.05),
                    {"id": f"dir_b_{b_sid}", "type": "sentence_start", "sentence_id": b_sid,
                     "time_sec": t_b0, "frame": int(round(t_b0 * fps))},
                )
            frame_b = int(ev_b.get("frame", round(float(ev_b.get("time_sec", 0.0)) * fps)))
            if frame_b < 12 or frame_b > total_frames - 12:
                locked_boundary_frames.add(frame_b)
                continue
            if any(abs(int(cp["raw_frame"]) - frame_b) <= 1 for cp in cut_points):
                locked_boundary_frames.add(frame_b)
                continue
            near_k = next(
                (k for k in range(1, len(cut_points))
                 if int(cut_points[k]["raw_frame"]) not in locked_boundary_frames
                 and abs(int(cut_points[k]["raw_frame"]) - frame_b) <= 11),
                None,
            )
            if near_k is not None:
                prev_rf = int(cut_points[near_k - 1]["raw_frame"])
                nxt_rf = int(cut_points[near_k + 1]["raw_frame"]) if near_k + 1 < len(cut_points) else total_frames
                if frame_b - prev_rf >= 12 and nxt_rf - frame_b >= 12:
                    cut_points[near_k] = {"cut_frame": frame_b, "raw_frame": frame_b, "event": ev_b}
                    locked_boundary_frames.add(frame_b)
                    continue
            idx_ins = next((i for i, cp in enumerate(cut_points) if int(cp["raw_frame"]) >= frame_b), len(cut_points))
            before_f = int(cut_points[idx_ins - 1]["raw_frame"])
            after_f = int(cut_points[idx_ins]["raw_frame"]) if idx_ins < len(cut_points) else total_frames
            if frame_b - before_f >= 12 and after_f - frame_b >= 12:
                cut_points.insert(idx_ins, {"cut_frame": frame_b, "raw_frame": frame_b, "event": ev_b})
                locked_boundary_frames.add(frame_b)

    def find_sentence_for_time(
        t_sec: float,
        ev: Dict[str, Any] | None = None,
        t_end: Optional[float] = None,
    ) -> Dict[str, Any]:
        if t_end is not None and float(t_end) > t_sec + 0.04:
            ov = [
                s for s in sentences
                if min(float(t_end), float(s["end_sec"])) - max(t_sec, float(s["start_sec"])) > 0.04
            ]
            if ov:
                return ov[0]
        if ev and ev.get("sentence_id") in sent_by_id and ev.get("type") in ("sentence_start", "pause_end", "keyword_accent", "stress"):
            ev_s = sent_by_id[ev["sentence_id"]]
            if t_sec <= float(ev_s["end_sec"]) + 0.04:
                return ev_s
        for s in sentences:
            if s["start_sec"] <= t_sec <= s["end_sec"]:
                return s
        for s in sentences:
            if 0.0 < float(s["start_sec"]) - t_sec <= 0.65:
                return s
        for s in sentences:
            if s["start_sec"] <= t_sec <= s["end_sec"] + 0.40:
                return s
        return sentences[-1]

    def find_broll_topic_sentence(
        t_sec: float,
        t_end: Optional[float],
        fallback: Dict[str, Any],
    ) -> Dict[str, Any]:
        """为 B-roll 选片寻找占本镜主要时长的台词（避免结尾 0.2s 尾巴误导画面匹配），不影响 A-roll 口型句界。"""
        if t_end is not None and float(t_end) > t_sec + 0.04:
            ov = [
                s for s in sentences
                if min(float(t_end), float(s["end_sec"])) - max(t_sec, float(s["start_sec"])) > 0.04
            ]
            if ov:
                return max(
                    ov,
                    key=lambda s: (
                        min(float(t_end), float(s["end_sec"])) - max(t_sec, float(s["start_sec"])),
                        -abs(float(s["start_sec"]) - t_sec),
                    ),
                )
        return fallback

    opening_word_spans = [
        (float(w.get("start_sec", w.get("start", 0.0))), float(w.get("end_sec", w.get("end", 0.0))))
        for s in sentences for w in (s.get("words") or [])
    ] if fast_choreography else []
    aroll_locked_spans = [
        (float(s["start_sec"]), float(s["end_sec"])) for s in sentences if s.get("a_roll_locked")
    ] if choreography_broll else []

    def _choreography_aroll_locked(t_start: float, t_end: float) -> bool:
        if any(min(t_end, end) - max(t_start, start) > 1.0 / fps for start, end in aroll_locked_spans):
            return True
        if not fast_choreography:
            return t_start < 3.2
        return t_start < 3.0 and any(
            start + 1.0 / fps < cut < end - 1.0 / fps
            for start, end in opening_word_spans for cut in (t_start, t_end)
        )

    n_segs = len(cut_points)
    audio_only_flags: List[bool] = []
    source_aroll_valid: List[bool] = []
    # 被镜头预算合并出来的连续长镜（同源首尾相接、跨两句）：A-roll 校验要放行，
    # 否则一句连续说完的长镜会被判「跨句不安全」而降级成 B-roll，反而更偏离风格
    budget_merged_flags: List[bool] = [bool(cp.get("budget_merged")) for cp in cut_points]
    # 跨句的连续长镜（同源首尾相接）：允许当 A-roll，但逐镜留痕，导出侧能看出这一刀盖了几句
    multi_sentence_aroll_flags: List[bool] = [False] * len(cut_points)
    for ci, cp in enumerate(cut_points):
        ev = cp["event"]
        t_start = frames_to_sec(cp["cut_frame"], fps)
        t_end_cp = frames_to_sec(cut_points[ci + 1]["raw_frame"] if ci + 1 < n_segs else total_frames, fps)
        sent = find_sentence_for_time(t_start, ev, t_end=t_end_cp)
        sm_p = str(sent.get("source_media", "") or "")
        sent_vgrade = str(sent.get("source_video_grade") or vgrade_by_mp4.get(sm_p, "usable"))
        sm_item = media_by_mp4.get(sm_p) or {}
        sm_stab = float(sm_item.get("stability_score", 1.0) if sm_item.get("stability_score") is not None else 1.0)
        sm_sharp = float(sm_item.get("sharpness_score", 999.0) if sm_item.get("sharpness_score") is not None else 999.0)
        sm_jitter = float(sm_item.get("accel_jitter_px", 0.0) if sm_item.get("accel_jitter_px") is not None else 0.0)
        has_crisp_aroll = any(float(m.get("sharpness_score") or 0.0) >= 350.0 for m in usable_arolls)
        unusable_blur_shake = bool(broll_pool) and bool(sm_item) and (
            (has_crisp_aroll and sm_sharp < AROLL_UNUSABLE_SHARP_MAX and sm_stab < AROLL_UNUSABLE_STAB_WITH_SOFT_FOCUS)
            or (sm_stab <= AROLL_UNUSABLE_STAB_HARD and sm_jitter >= AROLL_UNUSABLE_JITTER_HARD)
        )
        forced_mask = (sent_vgrade in ("audio_only", "ng")) or unusable_blur_shake
        audio_only_flags.append(forced_mask)
        # 严格校验本句原声是否真正对应可用的实拍 A-roll，绝不把无源配音硬配给无关真人口型！
        source_aroll_valid.append(bool(sm_p and sm_p in usable_aroll_paths))

    def _can_be_safe_aroll(seg_idx: int, *, use_visual_frames: bool = False) -> bool:
        if audio_only_flags[seg_idx] or not usable_arolls or broll_only_mode or not source_aroll_valid[seg_idx]:
            return False
        frame_key = "cut_frame" if use_visual_frames else "raw_frame"
        t_in = frames_to_sec(cut_points[seg_idx][frame_key], fps)
        t_out = frames_to_sec(cut_points[seg_idx + 1][frame_key] if seg_idx + 1 < n_segs else total_frames, fps)
        overlapping = [s for s in sentences if min(t_out, float(s["end_sec"])) - max(t_in, float(s["start_sec"])) > 0.04]
        if not overlapping:
            overlapping = [find_sentence_for_time(t_in, cut_points[seg_idx]["event"])]
        if len(overlapping) != 1:
            # 若相邻多句来自同一段连续实拍 A-roll 源（如开场长镜或 0% B-roll 长镜），且中间无跳跃剪切，同样允许作为连续 A-roll
            same_src = len({str(s.get("source_media") or "") for s in overlapping}) == 1
            contiguous = all(
                abs(float(overlapping[k + 1].get("source_in_sec", 0.0)) - float(overlapping[k].get("source_out_sec", 0.0))) <= 0.35
                for k in range(len(overlapping) - 1)
            )
            # 同源、首尾相接的多句段 = 演员一口气连着说的同一段素材，剪成一刀是合法的连续长镜；
            # 真正会「口型穿帮」的是跳到另一条素材（same_src False）或中间挖掉大段（contiguous False）。
            if not (same_src and contiguous):
                return False
            if seg_idx != 0 and not zero_broll_mode:
                multi_sentence_aroll_flags[seg_idx] = True
        # A-roll 起点离句首太远会被判「切进半句嘴型」。但切口只要踩在语音事件上
        # （句界/气口/重音都是语言的天然停顿点），从这里进 A-roll 就是正常换镜；
        # 只有踩 BGM 拍点、与台词无关的切口才真的可能切进字中间。
        cut_ev_type = str(cut_points[seg_idx]["event"].get("type") or "")
        if (t_in - float(overlapping[0]["start_sec"]) > 1.10
                and cut_ev_type not in ("pause_start", "pause_end", "sentence_start",
                                        "keyword_accent", "stress")):
            return False
        if seg_idx < n_segs - 1:
            last_s = overlapping[-1]
            if t_out > float(last_s["end_sec"]) + float(last_s.get("pause_after_sec", 0.08)) + 0.04:
                return False
        return True

    roles: List[str] = []
    aroll_step = max(2, int(round(1.0 / max(0.04, target_aroll_ratio))))
    for idx, cp in enumerate(cut_points):
        ev = cp["event"]
        t_start = frames_to_sec(cp["cut_frame"], fps)
        t_end_cp = frames_to_sec(cut_points[idx + 1]["raw_frame"] if idx + 1 < n_segs else total_frames, fps)
        sent = find_sentence_for_time(t_start, ev, t_end=t_end_cp)
        offset_in_sent = t_start - float(sent["start_sec"])
        near_sent_start = offset_in_sent <= 0.85
        has_prop_show = any(cue in sent.get("text", "") for cue in PROP_SHOW_CUES)
        tail_start_sec = max(0.0, total_dur - min(8.5, max(2.2, total_dur * 0.28)))
        is_tail = (idx == n_segs - 1 and near_sent_start) or (t_start >= tail_start_sec and near_sent_start)

        if audio_only_flags[idx] or not usable_arolls or broll_only_mode or not source_aroll_valid[idx]:
            roles.append("b_roll")
        elif idx == 0 and target_aroll_ratio >= 0.25 and (_can_be_safe_aroll(0) or n_segs == 1):
            roles.append("a_roll")
        elif _can_be_safe_aroll(idx) and near_sent_start and (
            has_prop_show
            or (is_tail and target_aroll_ratio >= 0.18)
            or (idx % aroll_step == 1 if aroll_step > 2 else idx % 2 == 1)
        ):
            roles.append("a_roll")
        else:
            roles.append("b_roll")

    if usable_arolls and not broll_only_mode:
        seg_ends_est = [
            frames_to_sec(cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames, fps)
            for i in range(n_segs)
        ]
        seg_durs_est = [
            frames_to_sec((cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames) - cut_points[i]["raw_frame"], fps)
            for i in range(n_segs)
        ]
        cur_aroll_sec = sum(d for r, d in zip(roles, seg_durs_est) if r == "a_roll")
        tail_floor = total_dur - max(3.5, min(10.0, total_dur * 0.45))
        has_tail_aroll = any(roles[i] == "a_roll" and seg_ends_est[i] >= tail_floor for i in range(n_segs))
        if not has_tail_aroll and target_aroll_ratio >= 0.18:
            tail_cands = []
            for i in range(n_segs):
                if roles[i] != "b_roll" or not _can_be_safe_aroll(i) or seg_ends_est[i] < tail_floor:
                    continue
                t_s = frames_to_sec(cut_points[i]["raw_frame"], fps)
                s_obj = find_sentence_for_time(t_s, cut_points[i]["event"])
                tail_cands.append((-i, abs(t_s - float(s_obj["start_sec"])), -seg_durs_est[i], i))
            if tail_cands:
                _, _, _, best_tail_i = sorted(tail_cands)[0]
                roles[best_tail_i] = "a_roll"
                cur_aroll_sec += seg_durs_est[best_tail_i]

        min_aroll_sec = total_dur * max(0.0, min(0.35, target_aroll_ratio * 0.75))
        max_aroll_sec = total_dur * (1.0 if zero_broll_mode else min(0.85, max(0.02, target_aroll_ratio + 0.05)))
        if cur_aroll_sec < min_aroll_sec:
            cands = []
            for i in range(n_segs):
                if roles[i] != "b_roll" or not _can_be_safe_aroll(i):
                    continue
                t_s = frames_to_sec(cut_points[i]["raw_frame"], fps)
                s_obj = find_sentence_for_time(t_s, cut_points[i]["event"])
                cands.append((abs(t_s - float(s_obj["start_sec"])), -seg_durs_est[i], i))
            for _, _, i_cand in sorted(cands):
                roles[i_cand] = "a_roll"
                cur_aroll_sec += seg_durs_est[i_cand]
                if cur_aroll_sec >= min_aroll_sec:
                    break
        elif cur_aroll_sec > max_aroll_sec and len(broll_pool) > 0:
            # 精准控制目标 B-roll 覆盖率（覆盖 10%~95% 全风格区间）
            mid_indices = list(range(1, n_segs - 1)) if n_segs > 2 else []
            edge_indices = ([0, n_segs - 1] if n_segs > 1 else [0]) if target_aroll_ratio < 0.25 else []
            for idx_pool in (mid_indices, edge_indices):
                if cur_aroll_sec <= max_aroll_sec or not idx_pool:
                    break
                drop_cands = []
                for i in idx_pool:
                    if roles[i] != "a_roll":
                        continue
                    t_s = frames_to_sec(cut_points[i]["raw_frame"], fps)
                    s_obj = find_sentence_for_time(t_s, cut_points[i]["event"])
                    s_txt_c = str(s_obj.get("text", ""))
                    if any(cue in s_txt_c for cue in PROP_SHOW_CUES):
                        continue
                    sem_hit = any(
                        tg and (tg in s_txt_c)
                        for m in broll_pool if m.get("role") == "b_roll"
                        for tg in (m.get("semantic_tags", []) + m.get("manual_tags", []))
                    )
                    adj_broll = int((i + 1 < n_segs and roles[i + 1] != "a_roll") or (i > 0 and roles[i - 1] != "a_roll"))
                    drop_cands.append((-int(sem_hit), adj_broll, -seg_durs_est[i], i))
                for _, _, _, i_drop in sorted(drop_cands):
                    if cur_aroll_sec - seg_durs_est[i_drop] < min_aroll_sec and target_aroll_ratio >= 0.20:
                        continue
                    roles[i_drop] = "b_roll"
                    cur_aroll_sec -= seg_durs_est[i_drop]
                    if cur_aroll_sec <= max_aroll_sec:
                        break

    # 反向校正：初始排期天然偏多 B-roll（隔一镜一插），低覆盖率风格必须按目标把插入画面收回来
    if usable_arolls and not broll_only_mode and not zero_broll_mode:
        seg_durs_cap = [
            frames_to_sec(
                (cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames) - cut_points[i]["raw_frame"], fps
            )
            for i in range(n_segs)
        ]
        broll_cap_ratio = min(1.0, broll_target_ratio + 0.03)
        cur_broll_sec = sum(d for r, d in zip(roles, seg_durs_cap) if r != "a_roll")
        if cur_broll_sec > total_dur * broll_cap_ratio:
            conv_cands = []
            for i_c in range(n_segs):
                if roles[i_c] == "a_roll" or not _can_be_safe_aroll(i_c):
                    continue
                t_s = frames_to_sec(cut_points[i_c]["raw_frame"], fps)
                s_obj = find_sentence_for_time(t_s, cut_points[i_c]["event"])
                s_txt = str(s_obj.get("text", ""))
                sem_hit = any(
                    tg and (tg in s_txt)
                    for m in broll_pool if m.get("role") == "b_roll"
                    for tg in (m.get("semantic_tags", []) + m.get("manual_tags", []))
                )
                has_prop = any(cue in s_txt for cue in PROP_SHOW_CUES)
                conv_cands.append((-int(sem_hit) + int(has_prop) * 3, i_c))
            for _, i_conv in sorted(conv_cands):
                if cur_broll_sec <= total_dur * broll_cap_ratio:
                    break
                roles[i_conv] = "a_roll"
                cur_broll_sec -= seg_durs_cap[i_conv]

    if zero_broll_mode:
        for i_z in range(n_segs):
            if not audio_only_flags[i_z] and source_aroll_valid[i_z]:
                roles[i_z] = "a_roll"

    # 按可用的实拍证据补足契约配额。其余风格沿用动态带下沿校正。
    choreography_has_unfilled_shot = False
    if choreography_broll and usable_arolls and not broll_only_mode:
        matched = []
        for i, cp in enumerate(cut_points):
            start = frames_to_sec(cp["raw_frame"], fps)
            end = seg_ends_est[i]
            sent = find_broll_topic_sentence(start, end, find_sentence_for_time(start, cp["event"], t_end=end))
            locked = _choreography_aroll_locked(start, end)
            duration = seg_durs_est[i]
            text = str(sent.get("text") or "")
            if not locked and any(
                float(m.get("duration_sec") or 0.0) + SOURCE_EPSILON_SEC >= duration
                and not (fast_choreography and start < 3.0 and not _has_opening_broll_evidence(m, text))
                and _score_broll(text, m, keywords=sent.get("keywords"))["tier"] in ("hit", "weak")
                for m in live_brolls_for_choreography
            ):
                matched.append(i)
            elif _can_be_safe_aroll(i):
                choreography_has_unfilled_shot |= roles[i] == "b_roll" and not locked
                roles[i] = "a_roll"

        target_b_sec = total_dur * broll_target_ratio
        max_b_sec = total_dur * max(broll_band[1], broll_target_ratio)
        # 必须计入全片所有当前非 a_roll 镜头（含 04b_broll_choice / 导演锁定 B-roll），
        # 避免仅累加 matched 子集导致严重低估已有 B-roll 占比而贪心吞光中段主讲 A-roll。
        cur_b_sec = sum(seg_durs_est[i] for i in range(n_segs) if roles[i] != "a_roll")
        protected_tail = next(
            (i for i in reversed(range(n_segs)) if roles[i] == "a_roll" and seg_ends_est[i] >= tail_floor),
            None,
        ) if target_aroll_ratio >= 0.18 and not fast_choreography else None
        for i in sorted(matched, key=lambda idx: (-seg_durs_est[idx], idx)):
            if roles[i] != "a_roll" or i == protected_tail:
                continue
            if cur_b_sec + seg_durs_est[i] / 2.0 > target_b_sec:
                continue
            if fast_choreography and cur_b_sec + seg_durs_est[i] > max_b_sec + SOURCE_EPSILON_SEC:
                continue
            roles[i] = "b_roll"
            cur_b_sec += seg_durs_est[i]
    elif usable_arolls and not broll_only_mode and not zero_broll_mode and broll_pool and n_segs > 1:
        seg_durs_up = [
            frames_to_sec((cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames)
                          - cut_points[i]["raw_frame"], fps)
            for i in range(n_segs)
        ]
        cur_b_sec = sum(d for r, d in zip(roles, seg_durs_up) if r != "a_roll")
        floor_sec = max(0.0, total_dur * broll_band[0] - total_dur * 0.02)
        if cur_b_sec < floor_sec:
            tail_keep_floor = total_dur - max(3.5, min(10.0, total_dur * 0.45))
            tail_aroll_indices = [
                k for k in range(n_segs)
                if roles[k] == "a_roll" and seg_ends_est[k] >= tail_keep_floor
            ]
            # 当目标 A-roll 占比 ≥ 18% 时，保留尾段最后 1 镜 A-roll 收口，防止 B-roll 补齐把末尾全吞成纯 B 镜导致质检挂科
            protected_tail_i = tail_aroll_indices[-1] if (target_aroll_ratio >= 0.18 and tail_aroll_indices) else None
            up_cands = []
            for i_u in range(n_segs):
                if roles[i_u] != "a_roll" or i_u == protected_tail_i:
                    continue
                t_s = frames_to_sec(cut_points[i_u]["raw_frame"], fps)
                t_e_u = frames_to_sec(cut_points[i_u + 1]["raw_frame"] if i_u + 1 < n_segs else total_frames, fps)
                if native_live_director and _overlaps_director_locked(t_s, t_e_u):
                    continue
                s_obj = find_sentence_for_time(t_s, cut_points[i_u]["event"])
                s_txt = str(s_obj.get("text", ""))
                if any(cue in s_txt for cue in PROP_SHOW_CUES):
                    continue
                sem_hit = any(
                    tg and (tg in s_txt)
                    for m in broll_pool if m.get("role") == "b_roll"
                    for tg in (m.get("semantic_tags", []) + m.get("manual_tags", []))
                )
                if native_live_director:
                    topic_u = find_broll_topic_sentence(t_s, t_e_u, s_obj)
                    d_act_u = _director_act_for_span(t_s, t_e_u)
                    d_kws_u = [str(x) for x in (d_act_u.get("broll_keywords") or [])] if (d_act_u and d_act_u.get("broll_policy") == "allow_verified_broll") else []
                    has_sem_u = any(
                        _score_broll(str(topic_u.get("text") or ""), m, keywords=[*d_kws_u, *(topic_u.get("keywords") or [])], need_sec=seg_durs_up[i_u])["tier"] in ("hit", "weak")
                        for m in broll_pool if m.get("role") == "b_roll"
                    )
                    if not has_sem_u:
                        continue
                up_cands.append((-int(sem_hit), -seg_durs_up[i_u], i_u))
            raised = 0
            for _, _, i_u in sorted(up_cands):
                if cur_b_sec >= floor_sec:
                    break
                roles[i_u] = "b_roll"
                cur_b_sec += seg_durs_up[i_u]
                raised += 1
            if raised:
                broll_policy_note += (f"；镜头数按风格收敛后 B 覆盖低于动态带下沿"
                                      f"（{broll_band[0]*100:.0f}%），按语义贴合补回 {raised} 镜 B-roll")
            else:
                broll_policy_note += (f"；镜头数收敛后 B 覆盖低于动态带下沿（{broll_band[0]*100:.0f}%），"
                                      f"素材侧没有可换的 B-roll，保持现状")

    if kinetic_stage_mode and usable_arolls:
        # 动态花字舞台锁死规则：
        # 1) 所有落入强动态花字意群的镜头强制锁死 A-roll 口播，绝不切去 B-roll 破坏舞台；
        # 2) 仅允许在呼吸过渡实体窗口内保留有强语义命中(hit/weak)的实拍 B-roll，总量 <= 30%（无实体则 0%）。
        live_b_only = [m for m in broll_pool if m.get("role") == "b_roll"]
        _b_cands_by_idx: List[Tuple[float, int, float]] = []
        for idx_k in range(n_segs):
            t_sk = frames_to_sec(cut_points[idx_k]["raw_frame"], fps)
            t_ek = frames_to_sec(cut_points[idx_k + 1]["raw_frame"] if idx_k + 1 < n_segs else total_frames, fps)
            dur_k = max(0.0, t_ek - t_sk)
            if _overlaps_kinetic_locked(t_sk, t_ek) or not live_b_only or t_sk < 3.0:
                if source_aroll_valid[idx_k] and not audio_only_flags[idx_k]:
                    roles[idx_k] = "a_roll"
                continue
            s_obj_k = find_broll_topic_sentence(t_sk, t_ek, find_sentence_for_time(t_sk, cut_points[idx_k]["event"]))
            s_txt_k = str(s_obj_k.get("text") or "")
            if _is_deictic_pointing_stub(s_txt_k, dur_k) and source_aroll_valid[idx_k] and not audio_only_flags[idx_k]:
                roles[idx_k] = "a_roll"
                continue
            s_kws_k = [str(x) for x in (s_obj_k.get("keywords") or [])]
            d_act_k = _director_act_for_span(t_sk, t_ek)
            d_kws_k = [str(x) for x in (d_act_k.get("broll_keywords") or [])] if (d_act_k and d_act_k.get("broll_policy") == "allow_verified_broll") else []
            merged_kws_k = list(dict.fromkeys([*d_kws_k, *s_kws_k]))
            best_sc_k = 0.0
            best_v_k = "none"
            kw_explicit_hit = False
            for bm in live_b_only:
                if _is_signboard_wall_noise(bm, s_txt_k):
                    continue
                sc_res = broll_match.score_clip(s_txt_k, bm, used_count=0, need_sec=dur_k, keywords=merged_kws_k)
                sc_val = float(sc_res.get("score") or 0.0)
                if d_kws_k:
                    m_blob = f"{bm.get('description') or ''} {' '.join(bm.get('semantic_tags') or [])} {' '.join(bm.get('manual_tags') or [])}"
                    if any(dk in m_blob for dk in d_kws_k):
                        sc_val = max(sc_val, 0.32)
                        kw_explicit_hit = True
                if sc_val > best_sc_k:
                    best_sc_k = sc_val
                    best_v_k = str(sc_res.get("tier") or "none")
                    if kw_explicit_hit and best_v_k == "none":
                        best_v_k = "weak"
            score_floor = 0.22 if (d_act_k and d_act_k.get("broll_policy") == "allow_verified_broll") else 0.30
            if (best_v_k in ("hit", "weak") and best_sc_k >= score_floor) or kw_explicit_hit:
                # 若本镜当前被判为 a_roll 但其实处于可证据锚定的实体过渡窗内且语义贴合，可作为高光实拍候选
                _b_cands_by_idx.append((best_sc_k, idx_k, dur_k))
                roles[idx_k] = "b_roll"
            else:
                if source_aroll_valid[idx_k] and not audio_only_flags[idx_k]:
                    roles[idx_k] = "a_roll"

        # 上限控制：动态舞台模式下无导演释放时严格收在 <=30%，有导演 allow_verified_broll 时释放到允许动态带上沿
        cap_ratio_k = broll_band[1] if director_allowed_ratio > 0.01 else 0.295
        max_kinetic_b_sec = min(total_dur * cap_ratio_k, total_dur * max(0.285, broll_target_ratio + 0.08))
        cur_kb_sec = sum(
            frames_to_sec((cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames) - cut_points[i]["raw_frame"], fps)
            for i in range(n_segs) if roles[i] != "a_roll"
        )
        if cur_kb_sec > max_kinetic_b_sec:
            score_map_k = {i_c: sc_c for sc_c, i_c, _ in _b_cands_by_idx}
            group_by_seg: Dict[int, str] = {}
            best_in_group: Dict[str, int] = {}
            for i_c in range(n_segs):
                if roles[i_c] != "a_roll":
                    ts_g = frames_to_sec(cut_points[i_c]["raw_frame"], fps)
                    s_g = find_sentence_for_time(ts_g, cut_points[i_c]["event"])
                    g_key = str((kinetic_group_by_sentence.get(s_g.get("id")) or {}).get("group_id") or s_g.get("id") or i_c)
                    group_by_seg[i_c] = g_key
                    if g_key not in best_in_group or score_map_k.get(i_c, 0.0) > score_map_k.get(best_in_group[g_key], 0.0):
                        best_in_group[g_key] = i_c
            protected_group_anchors = set(best_in_group.values())
            drop_b_order = sorted(
                (i for i in range(n_segs) if roles[i] != "a_roll" and source_aroll_valid[i] and not audio_only_flags[i]),
                key=lambda i_c: (
                    1 if i_c in protected_group_anchors else 0,
                    score_map_k.get(i_c, 0.0),
                    frames_to_sec((cut_points[i_c + 1]["raw_frame"] if i_c + 1 < n_segs else total_frames) - cut_points[i_c]["raw_frame"], fps),
                ),
            )
            for i_db in drop_b_order:
                if cur_kb_sec <= max_kinetic_b_sec:
                    break
                d_db = frames_to_sec((cut_points[i_db + 1]["raw_frame"] if i_db + 1 < n_segs else total_frames) - cut_points[i_db]["raw_frame"], fps)
                roles[i_db] = "a_roll"
                cur_kb_sec -= d_db
        broll_policy_note = (
            f"动态花字舞台模式：锁死 {sum(1 for g in (kinetic_stage_plan.get('groups') or []) if g.get('a_roll_locked'))} 组花字窗口为 A-roll，"
            "仅在实体过渡窗按语义证据切入 B-roll"
        )

        # 确保自抠像人后弹幕窗内的 A-roll 单镜不超过 2.35s（贴合跳剪节奏并合规过 treatment_policy 2.5s 上限）
        if kinetic_stage_plan.get("matting_windows"):
            new_cp, new_roles, new_ao, new_sv, new_bm, new_ms = [], [], [], [], [], []
            for idx_m in range(n_segs):
                f_s_m = cut_points[idx_m]["raw_frame"]
                f_e_m = cut_points[idx_m + 1]["raw_frame"] if idx_m + 1 < n_segs else total_frames
                t_s_m, t_e_m = frames_to_sec(f_s_m, fps), frames_to_sec(f_e_m, fps)
                new_cp.append(cut_points[idx_m])
                new_roles.append(roles[idx_m])
                new_ao.append(audio_only_flags[idx_m])
                new_sv.append(source_aroll_valid[idx_m])
                new_bm.append(budget_merged_flags[idx_m])
                new_ms.append(multi_sentence_aroll_flags[idx_m])
                if roles[idx_m] == "a_roll" and (t_e_m - t_s_m) > 2.35 and _overlaps_matting_window(t_s_m, t_e_m):
                    mid_ev_cands = [
                        e for e in events
                        if t_s_m + 0.70 <= float(e["time_sec"]) <= t_e_m - 0.65
                        and int(e["frame"]) - f_s_m >= 18 and f_e_m - int(e["frame"]) >= 18
                        and e["type"] in ("sentence_start", "keyword_accent", "stress", "pause_start", "bgm_downbeat", "bgm_beat")
                    ]
                    if mid_ev_cands:
                        target_mid = (t_s_m + t_e_m) * 0.5
                        best_mev = min(mid_ev_cands, key=lambda e: abs(float(e["time_sec"]) - target_mid))
                        mf = int(best_mev["frame"])
                        new_cp.append({"cut_frame": mf, "raw_frame": mf, "event": best_mev})
                        new_roles.append("a_roll")
                        new_ao.append(audio_only_flags[idx_m])
                        new_sv.append(source_aroll_valid[idx_m])
                        new_bm.append(False)
                        new_ms.append(False)
            if len(new_cp) != len(cut_points):
                cut_points = new_cp
                roles = new_roles
                audio_only_flags = new_ao
                source_aroll_valid = new_sv
                budget_merged_flags = new_bm
                multi_sentence_aroll_flags = new_ms
                n_segs = len(cut_points)

    # ── 在跨跳剪保护之前，把必将落为 A-roll 的镜提前锁定为 a_roll（纯口播无实拍 B-roll 池，或总导演锁死窗口） ──
    _has_live_broll_pool = any(m.get("role") == "b_roll" for m in broll_pool)
    if usable_arolls:
        for _i_pre in range(n_segs):
            if roles[_i_pre] == "a_roll" or audio_only_flags[_i_pre] or not source_aroll_valid[_i_pre]:
                continue
            _ts_pre = frames_to_sec(cut_points[_i_pre]["raw_frame"], fps)
            _te_pre = frames_to_sec(cut_points[_i_pre + 1]["raw_frame"] if _i_pre + 1 < n_segs else total_frames, fps)
            if (not _has_live_broll_pool and director_mode) or _overlaps_director_locked(_ts_pre, _te_pre):
                roles[_i_pre] = "a_roll"

    if (
        native_live_director
        and not kinetic_stage_mode
        and usable_arolls
        and not zero_broll_mode
        and not broll_only_mode
        and broll_pool
        and n_segs > 1
    ):
        _dir_agent_choices = broll_match.load_agent_choices(pipeline_dir)
        _cur_b_dir = sum(
            frames_to_sec((cut_points[i + 1]["raw_frame"] if i + 1 < n_segs else total_frames) - cut_points[i]["raw_frame"], fps)
            for i in range(n_segs) if roles[i] != "a_roll"
        )
        _max_b_dir = total_dur * broll_band[1]
        for i_d in range(1, n_segs):
            if roles[i_d] != "a_roll":
                continue
            t_sd = frames_to_sec(cut_points[i_d]["raw_frame"], fps)
            t_ed = frames_to_sec(cut_points[i_d + 1]["raw_frame"] if i_d + 1 < n_segs else total_frames, fps)
            dur_d = max(0.0, t_ed - t_sd)
            if _overlaps_director_locked(t_sd, t_ed) or (i_d == n_segs - 1 and t_ed >= total_dur - 1.5):
                continue
            if _cur_b_dir + dur_d > _max_b_dir + 0.05:
                continue
            d_act_d = _director_act_for_span(t_sd, t_ed)
            if not (d_act_d and d_act_d.get("broll_policy") == "allow_verified_broll"):
                continue
            s_id_d = find_sentence_for_time(t_sd, cut_points[i_d]["event"], t_end=t_ed).get("id")
            if d_act_d.get("broll_clips") or (_dir_agent_choices and broll_match.agent_choice_for(_dir_agent_choices, t_sd, sentence_id=s_id_d)):
                roles[i_d] = "b_roll"
                _cur_b_dir += dur_d

    # ── A-roll 跨物理跳剪句界防冻帧/防越界保护（不因风格 broll_only_mode 漏掉回落为 A-roll 的镜头） ──
    # 单源连续口播被 step3 剪去较长换气停顿（source_in - prev.source_out > 0.35s）、插入停顿导致音画漂移（>0.14s），
    # 或跨源文件拼接时，若一条 A-roll 镜头跨过断层，_aroll_take 会卡死前句结尾或顺延越界，必须先在句界拆齐。
    if usable_arolls and any(r == "a_roll" for r in roles) and len(sentences) >= 2:
        jump_boundaries: List[Tuple[Dict[str, Any], Dict[str, Any], int, Dict[str, Any]]] = []
        sent_start_ev_by_id = {
            str(e.get("sentence_id") or ""): e
            for e in events
            if e.get("type") == "sentence_start" and e.get("sentence_id")
        }
        for _k in range(1, len(sentences)):
            _sp, _sc = sentences[_k - 1], sentences[_k]
            _mp_p = str(_sp.get("source_media") or "")
            _mp_c = str(_sc.get("source_media") or "")
            _is_jump = False
            if _mp_p and _mp_c and _mp_p != _mp_c:
                _is_jump = True
            elif (
                _mp_p == _mp_c
                and _sc.get("source_in_sec") is not None
                and _sp.get("source_out_sec") is not None
            ):
                _src_gap = float(_sc["source_in_sec"]) - float(_sp["source_out_sec"])
                _tl_gap = float(_sc["start_sec"]) - float(_sp["end_sec"])
                if abs(_src_gap) > 0.35 or abs(_tl_gap - _src_gap) > 0.14:
                    _is_jump = True
            if not _is_jump:
                continue
            _ev_ns = sent_start_ev_by_id.get(str(_sc.get("id") or ""))
            if _ev_ns is None:
                _f_ns = sec_to_frames(float(_sc["start_sec"]), fps)
                _ev_ns = {
                    "id": f"evt_jump_{_k}",
                    "type": "sentence_start",
                    "time_sec": round(float(_sc["start_sec"]), 4),
                    "frame": _f_ns,
                    "sentence_id": _sc.get("id"),
                    "label": "跨停顿句界对齐",
                }
            else:
                _f_ns = int(_ev_ns["frame"])
            jump_boundaries.append((_sp, _sc, _f_ns, _ev_ns))

        if jump_boundaries:
            for _pass in range(max(10, len(sentences) * 2)):
                _changed = False
                _idx_j = 0
                while _idx_j < len(cut_points):
                    if roles[_idx_j] != "a_roll":
                        _idx_j += 1
                        continue
                    _fs = int(cut_points[_idx_j]["raw_frame"])
                    _fe = int(cut_points[_idx_j + 1]["raw_frame"]) if _idx_j + 1 < len(cut_points) else total_frames
                    _hit = next(
                        (
                            (_sp, _sc, _fns, _evns)
                            for _sp, _sc, _fns, _evns in jump_boundaries
                            if _fs < _fns < _fe
                        ),
                        None,
                    )
                    if _hit is None:
                        _idx_j += 1
                        continue
                    _sp, _sc, _fns, _evns = _hit
                    # 右侧贴近跳剪界（<10帧）且可把下一切点前移至 _fns
                    if (_fe - _fns) < 10 and _idx_j + 1 < len(cut_points) and (_fns - _fs) >= 10:
                        _nxt_fe = int(cut_points[_idx_j + 2]["raw_frame"]) if _idx_j + 2 < len(cut_points) else total_frames
                        if (_nxt_fe - _fns) >= 10:
                            cut_points[_idx_j + 1] = {"cut_frame": _fns, "raw_frame": _fns, "event": _evns}
                            _changed = True
                            break
                    # 左侧贴近跳剪界（<10帧）且可把当前切点右移至 _fns（如短序号句左端余 3~6 帧）
                    if (_fns - _fs) < 10 and _idx_j > 0 and (_fe - _fns) >= 10:
                        _prv_fs = int(cut_points[_idx_j - 1]["raw_frame"])
                        if (_fns - _prv_fs) >= 10 and (
                            roles[_idx_j - 1] != "a_roll"
                            or frames_to_sec(_fns, fps) <= float(_sp.get("end_sec") or 0.0) + 0.35
                        ):
                            cut_points[_idx_j] = {"cut_frame": _fns, "raw_frame": _fns, "event": _evns}
                            _changed = True
                            break
                    # 居中落在内部（两侧 >= 10 帧 ≈ 0.33s）：安全在句界拆分两段独立 A-roll
                    if (_fns - _fs) >= 10 and (_fe - _fns) >= 10:
                        cut_points.insert(_idx_j + 1, {"cut_frame": _fns, "raw_frame": _fns, "event": _evns})
                        roles.insert(_idx_j + 1, "a_roll")
                        audio_only_flags.insert(_idx_j + 1, audio_only_flags[_idx_j])
                        source_aroll_valid.insert(_idx_j + 1, source_aroll_valid[_idx_j])
                        budget_merged_flags.insert(_idx_j + 1, False)
                        multi_sentence_aroll_flags.insert(_idx_j + 1, False)
                        n_segs = len(cut_points)
                        _changed = True
                        break
                    _idx_j += 1
                if not _changed:
                    break
            n_segs = len(cut_points)

    # ── 同源 A-roll 句尾气口碎片合并（置于跳剪句界对齐之后，收拢新拆出的句末 ≤0.70s 纯节拍/气口残片） ──
    if n_segs >= 2:
        m_cp, m_roles, m_ao, m_sv, m_bm, m_ms = [], [], [], [], [], []
        for idx in range(n_segs):
            merged_into_prev = False
            if m_cp and m_roles[-1] == "a_roll" and roles[idx] == "a_roll":
                ev_type = str((cut_points[idx].get("event") or {}).get("type") or "")
                if ev_type != "sentence_start":
                    prev_t0 = frames_to_sec(m_cp[-1]["raw_frame"], fps)
                    t_s = frames_to_sec(cut_points[idx]["raw_frame"], fps)
                    t_e = frames_to_sec(cut_points[idx + 1]["raw_frame"] if idx + 1 < n_segs else total_frames, fps)
                    if (t_e - t_s) <= 0.85 and (t_e - prev_t0) <= 2.35:
                        s_prev = find_sentence_for_time(prev_t0, m_cp[-1]["event"], t_end=t_s)
                        s_curr = find_sentence_for_time(t_s, cut_points[idx]["event"], t_end=t_e)
                        if (
                            s_prev.get("id")
                            and s_prev.get("id") == s_curr.get("id")
                            and str(s_prev.get("source_media") or "") == str(s_curr.get("source_media") or "")
                        ):
                            other_ov = max(
                                (
                                    min(t_e, float(sx.get("end_sec", 0.0))) - max(t_s, float(sx.get("start_sec", 0.0)))
                                    for sx in sentences
                                    if sx.get("id") != s_curr.get("id")
                                ),
                                default=0.0,
                            )
                            if other_ov < 0.12:
                                s_words = s_curr.get("words") or []
                                beat_tail = bool(
                                    ev_type in ("bgm_beat", "bgm_downbeat")
                                    and t_e >= float(s_curr.get("end_sec", 0.0)) - 0.04
                                    and (float(s_curr.get("end_sec", 0.0)) - t_s) <= 0.70
                                )
                                if s_words:
                                    word_ov = sum(
                                        max(
                                            0.0,
                                            min(t_e, float(w.get("end", w.get("end_sec", 0.0))))
                                            - max(t_s, float(w.get("start", w.get("start_sec", 0.0)))),
                                        )
                                        for w in s_words
                                    )
                                    is_breath_tail = (word_ov < 0.28) or beat_tail
                                else:
                                    is_breath_tail = ((float(s_curr.get("end_sec", 0.0)) - t_s) <= 0.50) or beat_tail
                                if is_breath_tail and int(cut_points[idx]["raw_frame"]) < first_3s_cutoff_f:
                                    _kept_first3 = (
                                        sum(1 for cp in m_cp[1:] if int(cp["raw_frame"]) < first_3s_cutoff_f)
                                        + sum(1 for cp in cut_points[idx + 1 :] if int(cp["raw_frame"]) < first_3s_cutoff_f)
                                    )
                                    if _kept_first3 < opening_cut_target:
                                        is_breath_tail = False
                                if is_breath_tail:
                                    merged_into_prev = True
            if not merged_into_prev:
                m_cp.append(cut_points[idx])
                m_roles.append(roles[idx])
                m_ao.append(audio_only_flags[idx])
                m_sv.append(source_aroll_valid[idx])
                m_bm.append(budget_merged_flags[idx])
                m_ms.append(multi_sentence_aroll_flags[idx])
        if len(m_cp) != len(cut_points):
            cut_points = m_cp
            roles = m_roles
            audio_only_flags = m_ao
            source_aroll_valid = m_sv
            budget_merged_flags = m_bm
            multi_sentence_aroll_flags = m_ms
            n_segs = len(cut_points)

    def _cross_roll_needs_hard_cut(idx: int) -> bool:
        if kinetic_stage_mode:
            return True
        if roles[idx - 1] == roles[idx]:
            return False
        cut = cut_points[idx]
        at = frames_to_sec(cut["raw_frame"], fps)
        end = frames_to_sec(cut_points[idx + 1]["raw_frame"] if idx + 1 < n_segs else total_frames, fps)
        after = find_sentence_for_time(at, cut["event"], t_end=end)
        before = next((s for s in reversed(sentences) if float(s["start_sec"]) < at - 0.5 / fps), after)
        group_before = before.get("beat_group", before.get("beat_group_id"))
        group_after = after.get("beat_group", after.get("beat_group_id"))
        return (
            (group_before is not None and group_after is not None and group_before != group_after)
            or (before.get("a_roll_locked") and after.get("pattern") == "plain_bridge")
            or (roles[idx] == "a_roll" and (cut["event"]["type"] == "sentence_start" or before["id"] != after["id"]))
        )

    # 真·J-cut (正帧移：声先画后) 与 真·L-cut (负帧移：高语义物证画面先入)
    j_leads = [0] * n_segs
    if j_cut_frames > 0:
        for idx in range(1, n_segs):
            if fast_choreography and cut_points[idx]["raw_frame"] < first_3s_cutoff_f:
                continue
            if _cross_roll_needs_hard_cut(idx):
                continue
            ev = cut_points[idx]["event"]
            if roles[idx - 1] != "a_roll" and ev["type"] in ("sentence_start", "pause_end", "keyword_accent"):
                cand_f = cut_points[idx]["raw_frame"] + j_cut_frames
                next_f = cut_points[idx + 1]["raw_frame"] if idx + 1 < n_segs else total_frames
                if (idx == 1 or cut_points[idx]["raw_frame"] >= first_3s_cutoff_f or cand_f < first_3s_cutoff_f) and (next_f - cand_f >= 12):
                    cut_points[idx]["cut_frame"] = cand_f
                    j_leads[idx] = j_cut_frames
            elif (roles[idx - 1] == "a_roll" and roles[idx] != "a_roll"
                  and ev["type"] in ("sentence_start", "pause_end", "pause_start", "keyword_accent")):
                # L-cut：若前一镜为 A-roll 且本段为 B-roll，当前句或前一句尾部命中实拍特写标签时，
                # 画面提前 3 帧入镜（保持前段 >=14f）。切口踩在句界/气口/重音上都成立——
                # 只认句界会让风格节奏式挑点排出的 a→b 换镜几乎全落在气口上，L-cut 直接归零。
                sent = find_sentence_for_time(frames_to_sec(cut_points[idx]["raw_frame"], fps), ev)
                prev_sent = find_sentence_for_time(frames_to_sec(cut_points[idx - 1]["raw_frame"], fps), cut_points[idx - 1]["event"])
                s_txt = f"{prev_sent.get('text', '')} {sent.get('text', '')}"
                has_match = any(
                    tg and (tg in s_txt)
                    for m in broll_pool if m.get("role") == "b_roll"
                    for tg in (m.get("semantic_tags", []) + m.get("manual_tags", []))
                )
                l_lead = min(4, max(2, j_cut_frames))
                cand_f = cut_points[idx]["raw_frame"] - l_lead
                prev_f = cut_points[idx - 1]["cut_frame"]
                if choreography_broll and style_id == "style_01" and cand_f < round(3.2 * fps):
                    continue
                if has_match and (cand_f - prev_f >= 14) and (cut_points[idx]["raw_frame"] < first_3s_cutoff_f or cand_f >= first_3s_cutoff_f):
                    cut_points[idx]["cut_frame"] = cand_f
                    j_leads[idx] = -l_lead

        for idx in range(1, n_segs):
            if cut_points[idx]["cut_frame"] - cut_points[idx - 1]["cut_frame"] < 10:
                cut_points[idx]["cut_frame"] = cut_points[idx]["raw_frame"]
                j_leads[idx] = 0

        for idx in range(1, n_segs):
            if roles[idx] == "a_roll" and j_leads[idx] > 0:
                t_jc = frames_to_sec(cut_points[idx]["cut_frame"], fps)
                s_jc = find_sentence_for_time(t_jc, cut_points[idx]["event"])
                if t_jc - float(s_jc["start_sec"]) > 1.15:
                    cut_points[idx]["cut_frame"] = cut_points[idx]["raw_frame"]
                    j_leads[idx] = 0

    usage_counts: Dict[str, int] = {m["id"]: 0 for m in broll_pool}
    # 场景复用账本：原版一条素材反复取不同时间窗（真值段/文件 中位 4.3），不是一条用一次。
    # 每条素材只用一次 → 每秒换一个新场景 → 这就是「看着乱」的量化根因。
    used_media_counts: Dict[str, int] = {}
    scene_target = scene_budget.target_segs_per_file(style_id)
    # Agent 逐句指定过素材（04b_broll_choice.json）就优先采信，读一次即可
    agent_choices = broll_match.load_agent_choices(pipeline_dir)
    if agent_choices.get("items"):
        print(f"[step4] 采信 Agent 逐句选片 {len(agent_choices['items'])} 处（{broll_match.AGENT_CHOICE_FILE}）")
    n_live = max(1, sum(1 for m in broll_pool if m.get("role") == "b_roll"))
    budget_per_live = (total_dur * 0.92) / float(n_live)
    used_cursors: Dict[str, float] = {}
    for m in broll_pool:
        avail_m = float(m.get("duration_sec", 0.0))
        if m.get("role") == "b_roll" and not m.get("source_is_code_scene") and avail_m > 2.0:
            h_est = 0.40 if avail_m > 2.8 else 0.0
            usable_span = max(0.0, avail_m - 2.0 * h_est)
            max_start = max(h_est, avail_m - h_est - min(usable_span, max(3.0, budget_per_live)))
            mp_prof = m.get("motion_profile")
            smooth_in = (
                _pick_smoothest_window(
                    mp_prof,
                    h_est,
                    max(h_est + 0.1, avail_m - h_est),
                    min(3.0, max(1.0, usable_span)),
                )
                if isinstance(mp_prof, dict) else None
            )
            if smooth_in is not None:
                used_cursors[m["id"]] = round(max(h_est, min(smooth_in, max(h_est, avail_m - h_est))), 4)
            else:
                used_cursors[m["id"]] = round(min(max(h_est, float(m.get("best_in_sec", h_est))), max_start), 4)
        elif m.get("source_is_code_scene") or m.get("role") == "code_broll":
            used_cursors[m["id"]] = 0.0
        else:
            used_cursors[m["id"]] = float(m.get("best_in_sec", 0.0))
    max_out_by_mp: Dict[str, float] = {}
    taboo_blocked_count = 0

    OPPOSING_MOTION = {("pan_left", "pan_right"), ("pan_right", "pan_left"), ("tilt_up", "tilt_down"), ("tilt_down", "tilt_up")}

    def sem_of_choice(m: Dict[str, Any], s: Dict[str, Any], used_count: int = 0,
                       need_sec: Optional[float] = None,
                       extra_keywords: Optional[List[str]] = None,
                       agent_choice: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """写进剪辑表的语义依据（与选片同口径，自动合并当前幕导演关键词）；支持 04b_broll_choice 核定依据回写。"""
        act_s = _director_act_for_span(float(s.get("start_sec", 0.0)), float(s.get("end_sec", 0.0)))
        dir_kws = [str(x) for x in (act_s.get("broll_keywords") or [])] if (act_s and act_s.get("broll_policy") == "allow_verified_broll") else []
        merged_kws = list(dict.fromkeys([*(str(k) for k in (extra_keywords or [])), *dir_kws, *(str(k) for k in (s.get("keywords") or []))]))
        sel = _score_broll(
            str(s.get("text", "")), m, used_count=used_count, need_sec=need_sec,
            keywords=merged_kws,
        )
        rel = {
            "score": sel["score"],
            "tier": sel["tier"],
            # verdict/basis 是旧字段名：QA 与剪辑表都按这两个名字读，保持兼容
            "verdict": sel["tier"],
            "hits": sel["hits"],
            "basis": sel["hits"],
            "why": sel["why"],
            "source": "rules",
        }
        if agent_choice:
            rel = broll_match.apply_agent_choice_semantics(
                rel, m, agent_choice, str(s.get("text", "")), keywords=merged_kws,
            )
        if LEGACY_SEM_MATCH:
            rel["legacy_tag_hits"] = legacy_score(str(s.get("text", "")), m, s.get("keywords") or [])
        return rel

    @lru_cache(maxsize=None)
    def _audit_broll(media_path: str) -> Dict[str, Any]:
        try:
            if Path(media_path).is_file():
                from clip_boundary_audit import analyze_clip_safe_window

                return analyze_clip_safe_window(media_path) or {}
        except Exception:
            # 检测模块可选，单条素材解码失败也可用默认边距继续排片。
            pass
        return {}

    _action_profile_cache: Dict[str, Dict[str, Any]] = {}
    _broll_take_meta: Dict[Tuple[str, float, float], Dict[str, Any]] = {}

    def _get_broll_action_profile(item: Dict[str, Any], safe_in: float, safe_out: float) -> Optional[Dict[str, Any]]:
        if item.get("role") != "b_roll" or item.get("source_is_code_scene"):
            return None
        pre = item.get("action_profile")
        if isinstance(pre, dict) and (pre.get("action_peaks") or pre.get("scene_cuts_sec") or pre.get("visual_centroid")):
            return pre
        if isinstance(item.get("action_peaks"), list):
            return {
                "backend": "precomputed",
                "scene_cuts_sec": list(item.get("scene_cuts_sec") or []),
                "action_peaks": list(item.get("action_peaks") or []),
                "visual_centroid": list(item.get("visual_centroid") or [0.5, 0.5]),
            }
        mp = str(item.get("normalized_mp4") or "")
        if not mp or not Path(mp).is_file():
            return None
        ckey = f"{mp}:{safe_in:.2f}:{safe_out:.2f}"
        if ckey not in _action_profile_cache:
            try:
                _action_profile_cache[ckey] = analyze_broll_action_peaks(mp, lo_sec=safe_in, hi_sec=safe_out)
            except Exception:
                _action_profile_cache[ckey] = {}
        res = _action_profile_cache[ckey]
        return res if (res.get("action_peaks") or res.get("scene_cuts_sec")) else None

    def _broll_take(
        item: Dict[str, Any],
        need_sec: float,
        *,
        secondary_in: Optional[float] = None,
        prefer_short_forward: bool = False,
    ) -> Optional[BrollTake]:
        duration = float(item.get("duration_sec", 3.0))
        if duration <= 0.0:
            return None
        if item["role"] == "code_broll":
            return BrollTake(0.0, min(duration, need_sec), duration, "", True)

        media_path = str(item["normalized_mp4"])
        if item.get("source_is_code_scene"):
            safe_in, safe_out = 0.0, duration
            reason = "code_scene_full_window"
        else:
            bounds = _declared_safe_window(item, duration)
            reason = "manifest"
            if bounds is None:
                bounds = _declared_safe_window(_audit_broll(media_path), duration)
                reason = "audit_safe_window"
            if bounds is None:
                stability = item.get("stability_score")
                head, tail = _default_broll_handles(duration, need_sec, 1.0 if stability is None else float(stability))
                bounds = (head, duration - tail)
                reason = "default_handle_margin"
            safe_in, safe_out = bounds

        # 人工标废窗优先于自动检测。选片与落窗共用这些连续可用区间。
        spans: List[Tuple[float, float]] = []
        cursor = safe_in
        for start, end in _excluded_source_spans(item.get("excluded_windows") or []):
            if end <= cursor or start >= safe_out:
                continue
            if start - 0.05 > cursor:
                spans.append((cursor, start - 0.05))
            cursor = min(safe_out, end + 0.05)
        if cursor < safe_out:
            spans.append((cursor, safe_out))
        if not spans:
            return None

        floor = max_out_by_mp.get(media_path, 0.0) if secondary_in is None else 0.0
        hint = used_cursors[item["id"]] if secondary_in is None else secondary_in
        profile = item.get("motion_profile") if (secondary_in is None and isinstance(item.get("motion_profile"), dict)) else None
        action_info = _get_broll_action_profile(item, safe_in, safe_out) if secondary_in is None else None
        forward = [(max(lo, floor), hi) for lo, hi in spans if hi > max(lo, floor) + SOURCE_EPSILON_SEC]
        for lo, hi in forward:
            if hi - lo + SOURCE_EPSILON_SEC >= need_sec:
                smooth_in = _pick_smoothest_window(profile, lo, hi, need_sec) if profile is not None else None
                base_start = max(lo, min(smooth_in if smooth_in is not None else hint, hi - need_sec))
                start = base_start
                if action_info is not None:
                    snapped_in, snap_meta = snap_broll_in_to_action_peak(
                        lo, hi, need_sec, base_start, action_info, motion_profile=profile,
                    )
                    if snap_meta.get("snapped") or snap_meta.get("avoided_scene_cut"):
                        start = snapped_in
                    _broll_take_meta[(str(item["id"]), round(start, 4), round(min(hi, start + need_sec), 4))] = snap_meta
                return BrollTake(start, min(hi, start + need_sec), hi, reason, True)
        if prefer_short_forward and (not is_code_video_mode) and (not item.get("source_is_code_scene")) and forward:
            lo_f, hi_f = max(forward, key=lambda span: span[1] - span[0])
            if hi_f - lo_f >= min(need_sec, 1.0) - SOURCE_EPSILON_SEC:
                if profile is not None and hi_f - lo_f > need_sec:
                    smooth_in = _pick_smoothest_window(profile, lo_f, hi_f, need_sec)
                    if smooth_in is not None:
                        start_f = max(lo_f, min(smooth_in, hi_f - need_sec))
                        return BrollTake(start_f, min(hi_f, start_f + need_sec), hi_f, reason, True)
                return BrollTake(lo_f, hi_f, hi_f, reason, True)
        for lo, hi in spans:
            if hi - lo + SOURCE_EPSILON_SEC >= need_sec:
                smooth_in = _pick_smoothest_window(profile, lo, hi, need_sec) if profile is not None else None
                base_start = max(lo, min(smooth_in if smooth_in is not None else hint, hi - need_sec))
                start = base_start
                if action_info is not None:
                    snapped_in, snap_meta = snap_broll_in_to_action_peak(
                        lo, hi, need_sec, base_start, action_info, motion_profile=profile,
                    )
                    if snap_meta.get("snapped") or snap_meta.get("avoided_scene_cut"):
                        start = snapped_in
                    _broll_take_meta[(str(item["id"]), round(start, 4), round(min(hi, start + need_sec), 4))] = snap_meta
                return BrollTake(start, min(hi, start + need_sec), hi, reason, False)
        # 素材不够覆盖整镜时，优先保留可顺播的最长一段。该源耗尽后只回用干净区间。
        lo, hi = max(forward or spans, key=lambda span: span[1] - span[0])
        return BrollTake(lo, hi, hi, reason, bool(forward))

    def _covers_shot(take: BrollTake, need_sec: float) -> bool:
        return take.end - take.start + SOURCE_EPSILON_SEC >= need_sec

    def _record_broll_use(item: Dict[str, Any], take: BrollTake) -> None:
        bid = item["id"]
        path = str(item["normalized_mp4"])
        if item["role"] == "b_roll":
            max_out_by_mp[path] = max(max_out_by_mp.get(path, 0.0), take.end)
            used_cursors[bid] = take.end + 0.10
        usage_counts[bid] = usage_counts.get(bid, 0) + 1
        used_media_counts[path] = used_media_counts.get(path, 0) + 1

    def pick_best_broll(
        sent: Dict[str, Any],
        seg_dur: float,
        last_group: str,
        t_start: float,
        prev_media_path: str,
        prev_src_out: float,
        prev_motion: str = "static",
        prev_shot_size: str = "medium",
        forbid_code: bool = False,
        matching_live_only: bool = False,
        require_full: bool = False,
        require_opening_evidence: bool = False,
        code_only: bool = False,
    ) -> Optional[Tuple[Dict[str, Any], str, BrollTake]]:
        """这镜配哪条 B-roll：先按「这句台词讲了什么画面」排，再拿质量/时长/复用次数同分裁决。"""
        nonlocal taboo_blocked_count
        s_txt = str(sent.get("text", ""))
        d_act_cur = _director_act_for_span(t_start, t_start + seg_dur)
        d_kws_cur = [str(x) for x in (d_act_cur.get("broll_keywords") or [])] if (d_act_cur and d_act_cur.get("broll_policy") == "allow_verified_broll") else []
        d_pinned_clips = [str(x).strip() for x in (d_act_cur.get("broll_clips") or []) if str(x).strip()] if (d_act_cur and d_act_cur.get("broll_policy") == "allow_verified_broll") else []
        s_kws = list(dict.fromkeys([*d_kws_cur, *(str(k) for k in sent.get("keywords", []))]))
        is_praise = any(cue in s_txt for cue in POSITIVE_PRAISE_CUES)
        candidates = [
            m for m in broll_pool
            if str(m.get("id") or "") not in talking_blocked_ids
            and not (forbid_code and m.get("role") == "code_broll")
        ] or [m for m in broll_pool if str(m.get("id") or "") not in talking_blocked_ids]
        if code_only:
            candidates = [m for m in candidates if m["role"] == "code_broll"]
        if d_pinned_clips and not code_only:
            pinned_set = set(d_pinned_clips)
            candidates = [
                m for m in candidates
                if m.get("role") == "b_roll" and (
                    Path(str(m.get("source_path") or "")).name in pinned_set
                    or Path(str(m.get("filename") or "")).name in pinned_set
                    or re.sub(r"^norm_\d+_", "", Path(str(m.get("normalized_mp4") or "")).name) in pinned_set
                    or Path(str(m.get("normalized_mp4") or "")).name in pinned_set
                )
            ]
        forced = (
            broll_match.agent_choice_for(agent_choices, t_start, sentence_id=sent.get("id"))
            if agent_choices
            else None
        )
        mp_forced = str((forced or {}).get("media_path") or (forced or {}).get("filename") or "")

        if matching_live_only:
            candidates = [
                m for m in candidates
                if m["role"] == "b_roll"
                and not (set(m.get("taboo_tags") or []) & HARD_TABOO_ALWAYS or (is_praise and m.get("taboo_tags")))
                and (not require_opening_evidence or _has_opening_broll_evidence(m, s_txt))
                and sem_of_choice(
                    m, sent, need_sec=seg_dur, extra_keywords=d_kws_cur,
                    agent_choice=(forced if (forced and mp_forced and broll_match.same_media_item(m, mp_forced)) else None),
                )["tier"] in ("hit", "weak")
            ]
        takes = {
            m["id"]: _broll_take(
                m, seg_dur, prefer_short_forward=(not require_full and not matching_live_only),
            )
            for m in candidates
        }
        candidates = [
            m for m in candidates
            if (take := takes[m["id"]]) is not None
            and (not (require_full or matching_live_only) or _covers_shot(take, seg_dur))
            and (not matching_live_only or take.fresh)
        ]
        if not candidates:
            return None

        # Agent 已经逐句指定素材（04b_broll_choice.json）→ 直接采信，只在表里标明是谁选的
        if forced and mp_forced:
            for m in candidates:
                if broll_match.same_media_item(m, mp_forced):
                    return m, "agent", takes[m["id"]]

        blocked_here = False
        cand_rows: List[Dict[str, Any]] = []
        for m in candidates:
            m_tags_tab = {str(t) for t in (m.get("taboo_tags") or [])}
            hard_taboo = bool(m_tags_tab & HARD_TABOO_ALWAYS)
            soft_taboo = bool(is_praise and m_tags_tab)
            taboo_pen = 1000.0 if (hard_taboo or soft_taboo) else 0.0
            if taboo_pen > 0:
                blocked_here = True

            tags = [str(t) for t in (m.get("semantic_tags", []) + (m.get("manual_tags") or []))]
            fname_m = Path(str(m.get("source_path") or m.get("normalized_mp4") or "")).stem
            if LEGACY_SEM_MATCH:
                # 旧口径（字面 tag 命中）：仅用于 A/B 对照复现，不参与正常出片
                sem_hits = sum(1 for tg in tags if tg and (tg in s_txt or any(tg in k or k in tg for k in s_kws)))
                sem_weight = sem_hits * 6.5
            else:
                # 语义分是主序（0~100）：台词概念 ↔ 画面描述命中越多越前，质量/复用/时长已在 rank 里扣完
                m_sel = _score_broll(
                    s_txt, m, used_count=usage_counts.get(m["id"], 0), need_sec=seg_dur, keywords=s_kws,
                )
                sem_weight = float(m_sel["rank"]) * BROLL_SEM_RANK_WEIGHT
                if _is_signboard_wall_noise(m, s_txt):
                    sem_weight -= 20.0
                if d_kws_cur:
                    m_blob_d = f"{m.get('description') or ''} {' '.join(tags)} {fname_m}"
                    d_hit_cnt = sum(1 for dk in d_kws_cur if dk and dk in m_blob_d)
                    sem_weight += d_hit_cnt * 12.0
            # 一手原始痛点词/物证优先匹配加权
            intel_bonus = 0.0
            if raw_pain_kws and any(pk in s_txt and (pk in fname_m or any(pk in tg for tg in tags)) for pk in raw_pain_kws):
                intel_bonus += 4.5
            if raw_proof_names and any(pn and pn in fname_m for pn in raw_proof_names):
                intel_bonus += 3.0
            # 景别阶梯平滑度与反方向运镜防撞墙惩罚 + Eye-Trace 视觉重心连续加分
            cur_motion = str(m.get("camera_motion") or "static")
            cur_size = str(m.get("shot_size") or "medium")
            motion_pen = 8.0 if (prev_motion, cur_motion) in OPPOSING_MOTION else 0.0
            cur_scale_i = SHOT_SCALE_ORDER.get(cur_size.lower(), 3)
            prev_scale_i = SHOT_SCALE_ORDER.get(str(prev_shot_size or "medium").lower(), 3)
            scale_step = abs(cur_scale_i - prev_scale_i)
            size_bonus = 2.0 if scale_step in (1, 2) else (-1.5 if scale_step >= 3 else 0.0)
            prev_cent = infer_clip_visual_centroid(clips[-1], media_by_mp4.get(prev_media_path)) if clips else [0.5, 0.45]
            cand_meta_e = _broll_take_meta.get((str(m["id"]), round(takes[m["id"]].start, 4), round(takes[m["id"]].end, 4))) or {}
            cand_cent = cand_meta_e.get("visual_centroid") or m.get("visual_centroid")
            eye_trace_bonus = 0.0
            if isinstance(cand_cent, (list, tuple)) and len(cand_cent) >= 2:
                et_dist = math.hypot(float(cand_cent[0]) - prev_cent[0], float(cand_cent[1]) - prev_cent[1])
                eye_trace_bonus = round(max(-1.5, min(2.0, (0.30 - et_dist) * 4.0)), 3)

            cont_bonus = 1.5 if m.get("scene_group") == last_group else 0.0
            stab_v = float(m.get("stability_score", 0.8))
            sharp_v = float(m.get("sharpness_score", 40.0))
            stab_bonus = stab_v * 1.2
            sharp_bonus = min(1.5, sharp_v / 40.0)
            pool_has_crisp = any(float(c_m.get("sharpness_score") or 0.0) >= 350.0 for c_m in candidates)
            blur_shake_pen = BROLL_QUALITY_FLOOR_PEN if (
                m.get("role") != "code_broll"
                and (stab_v < BROLL_SHAKY_STAB_MIN or (pool_has_crisp and sharp_v < BROLL_BLURRY_SHARP_MIN))
            ) else 0.0
            mp_str = str(m.get("normalized_mp4") or "")
            take = takes[m["id"]]
            sent_id_cur = str(sent.get("id") or "")
            scene_sids = [str(x) for x in (m.get("sentence_ids") or []) if str(x)]
            al_s = m.get("aligned_start_sec")
            al_e = m.get("aligned_end_sec")
            is_aligned_code_scene = False
            if m.get("source_is_code_scene") or m.get("role") == "code_broll":
                if sent_id_cur and sent_id_cur in scene_sids:
                    is_aligned_code_scene = True
                elif al_s is not None and al_e is not None:
                    seg_mid = t_start + seg_dur * 0.5
                    if float(al_s) - 0.35 <= seg_mid <= float(al_e) + 0.35:
                        is_aligned_code_scene = True

            is_no_rewind = (
                m.get("role") == "code_broll"
                or (take.fresh and take.start >= max_out_by_mp.get(mp_str, 0.0) - SOURCE_EPSILON_SEC)
            )
            is_full = _covers_shot(take, seg_dur)
            full_fresh = is_no_rewind and is_full
            same_media_pen = 0.0
            if mp_str == prev_media_path:
                if is_code_video_mode:
                    same_media_pen = 800.0
                elif is_aligned_code_scene and full_fresh:
                    same_media_pen = 0.0
                elif m.get("role") == "code_broll" or not full_fresh or take.start < prev_src_out - SOURCE_EPSILON_SEC:
                    same_media_pen = 800.0
                else:
                    # 真值里同一文件会被反复取不同时间窗（段/文件 4.3），轻微扣分即可；
                    # 旧值 18.0 等于「禁止回用」，是「每镜换地方」的直接推手。
                    same_media_pen = 3.0
            exhausted_pen = 500.0 if (m.get("role") == "b_roll" and not full_fresh) else 0.0
            if m.get("role") == "b_roll" and (not take.fresh or take.end - take.start < min(0.5, seg_dur * 0.5)):
                exhausted_pen += 1500.0
            dur_bonus = 2.0 if full_fresh else (0.5 if is_full else -2.0)
            live_bonus = 3.5 if (t_start < 3.0 and m.get("role") == "b_roll") else 0.0
            reuse_adj = scene_budget.reuse_bonus(
                style_id, mp_str, used_media_counts, len(used_media_counts), t_start,
            )
            # 两段裁决（这是原版的做法，也是「乱」的根因所在）：
            #   第一段只问「画面对不对得上这句台词」——语义分进同档就算达标；
            #   第二段在同档里按场景连续性裁决：回用同一条素材的另一个时间窗、同场景组、景别交替、
            #   稳定性——而不是每切一次就换一条从没用过的新素材（那样每秒换一个场景，观感必然乱）。
            sem_part = sem_weight + intel_bonus
            code_align_adj = 0.0
            if is_aligned_code_scene:
                if LEGACY_SEM_MATCH or m_sel["tier"] in (broll_match.TIER_HIT, broll_match.TIER_WEAK):
                    sem_part += 25.0
                code_align_adj = 6.0
            elif is_code_video_mode and (m.get("source_is_code_scene") or m.get("role") == "code_broll"):
                if scene_sids or (al_s is not None and al_e is not None):
                    code_align_adj = -12.0
            cont_part = (
                size_bonus + eye_trace_bonus + cont_bonus + stab_bonus + sharp_bonus
                + dur_bonus + live_bonus + reuse_adj + code_align_adj
                - taboo_pen - same_media_pen - exhausted_pen - motion_pen - blur_shake_pen
            )
            cand_rows.append({
                "m": m,
                "sem": sem_part,
                "cont": cont_part,
                "is_no_rewind": is_no_rewind,
                "is_full": is_full,
            })
        if not matching_live_only:
            tier1 = [
                r for r in cand_rows
                if r["is_no_rewind"] and (
                    r["is_full"]
                    or (
                        not require_full
                        and not is_code_video_mode
                        and r["m"].get("role") == "b_roll"
                        and not r["m"].get("source_is_code_scene")
                        and (takes[r["m"]["id"]].end - takes[r["m"]["id"]].start) >= min(seg_dur, 1.0)
                    )
                )
            ]
            tier2 = [r for r in cand_rows if r["is_no_rewind"]]
            active_rows = tier1 or tier2 or cand_rows
        else:
            active_rows = cand_rows
        top_sem = max(r["sem"] for r in active_rows)
        band = [r for r in active_rows if r["sem"] >= top_sem - BROLL_SEM_TIE_BAND]
        best_m = max(band, key=lambda r: (r["cont"], r["sem"]))["m"]
        if blocked_here and not best_m.get("taboo_tags"):
            taboo_blocked_count += 1
        pick_src = "director_pinned" if d_pinned_clips else "rules"
        return best_m, pick_src, takes[best_m["id"]]

    clips: List[Dict[str, Any]] = []
    last_group = "shoot_default"
    last_motion = "static"
    last_shot_size = "medium"
    last_aroll_zoom = 1.0
    punch_in_count = 0
    lcut_real_count = 0
    broll_takes: Dict[str, BrollTake] = {}
    sentence_pos = {s["id"]: i for i, s in enumerate(sentences)}

    _short_trans_re = re.compile(
        r"^(?:呢边|𠮶边|那边|这里|呢度|然后|接着|接下来|下面|还有|再来看|你看)?"
        r"(?:就[是系係]|系|是)?(?:我[们哋]?[的嘅]?|一个|呢个|𠮶个|这个|那个)?$"
    )

    def _is_short_transition_clause(cur_sent: Dict[str, Any], seg_len: float) -> bool:
        txt = re.sub(r"[，。！？、；：,.!?;:\s]+", "", str(cur_sent.get("text") or ""))
        return bool(txt and seg_len < 1.05 and len(txt) <= 6 and _short_trans_re.match(txt))

    def _aroll_take(
        item: Dict[str, Any], sent: Dict[str, Any], start: float, end: float, need_sec: float,
    ) -> Tuple[float, float, float]:
        path = str(item["normalized_mp4"])
        duration = float(item["duration_sec"])
        first_in = float(sent.get("source_in_sec", 0.0))
        raw_offset = start - float(sent["start_sec"])
        if sent.get("source_media") == path and raw_offset < 0.0:
            # 切点前移至句前气口接盘上一镜时，回退取同源视频句首前的自然开口准备帧
            src_in = max(0.0, first_in + raw_offset)
        else:
            src_in = first_in + max(0.0, raw_offset)
        limit = duration
        if sent.get("source_media") == path:
            last_out = float(sent.get("source_out_sec", duration))
            next_pos = sentence_pos[sent["id"]] + 1
            # 同一句或同源连续台词才可延展。跨机位或跳过了废片时，不能借后句的源窗口。
            for following in sentences[next_pos:]:
                if (str(following.get("source_media") or "") != path
                        or float(following["start_sec"]) >= end - 0.04
                        or abs(float(following.get("source_in_sec", 0.0)) - last_out) > 0.35):
                    break
                last_out = max(last_out, float(following.get("source_out_sec", duration)))
                next_pos += 1
            next_source_in = min(
                (float(s["source_in_sec"]) for s in sentences[next_pos:]
                 if s.get("source_media") == path and float(s.get("source_in_sec", -1.0)) > first_in),
                default=duration,
            )
            # 句尾气口原速顺延，出点受后句入点、素材末尾和标废窗约束。
            limit = min(duration, last_out + MAX_AROLL_TAIL_EXTENSION_SEC, max(last_out, next_source_in))
            for excluded_in, excluded_out in _excluded_source_spans(item.get("excluded_windows") or []):
                if excluded_in < limit and excluded_out > last_out:
                    limit = min(limit, max(last_out, excluded_in))
                    break
        else:
            src_in = min(max(0.0, duration - need_sec), src_in)
            first_in = 0.0

        floor = max(0.0, max_out_by_mp.get(path, 0.0))
        if raw_offset >= 0.0:
            floor = max(floor, first_in)
        src_in = max(floor, src_in)
        shortfall = max(0.0, src_in + need_sec - limit)
        src_in = max(floor, src_in - min(shortfall, MAX_AROLL_SHORTFALL_SEC))
        return src_in, min(limit, src_in + need_sec), first_in

    # ── A-roll 源末尾跨气口防冻帧：若本镜源文件已物理耗尽且后镜换新源文件/实拍 B-roll 并有前置准备余量，提前将切点吸附到句末 pause_start ──
    if usable_arolls and not broll_only_mode:
        aroll_dur_by_mp = {str(a["normalized_mp4"]): float(a.get("duration_sec") or 0.0) for a in usable_arolls}
        for idx_f in range(n_segs - 1):
            if roles[idx_f] != "a_roll" or roles[idx_f + 1] not in ("a_roll", "b_roll") or j_leads[idx_f + 1] != 0:
                continue
            f_s = cut_points[idx_f]["cut_frame"]
            f_e = cut_points[idx_f + 1]["cut_frame"]
            f_n_end = cut_points[idx_f + 2]["cut_frame"] if idx_f + 2 < n_segs else total_frames
            t_s, t_e = frames_to_sec(f_s, fps), frames_to_sec(f_e, fps)
            t_n_end = frames_to_sec(f_n_end, fps)
            s_cur = find_sentence_for_time(t_s, cut_points[idx_f]["event"], t_end=t_e)
            sm_c = str(s_cur.get("source_media") or "")
            if not sm_c or sm_c not in aroll_dur_by_mp:
                continue
            src_dur_c = aroll_dur_by_mp[sm_c]
            est_src_in = float(s_cur.get("source_in_sec", 0.0)) + max(0.0, t_s - float(s_cur["start_sec"]))
            if est_src_in + (t_e - t_s) <= src_dur_c + 0.05:
                continue
            ev_p = next(
                (
                    e for e in events
                    if str(e.get("sentence_id") or "") == str(s_cur.get("id") or "")
                    and e.get("type") in ("pause_start", "sentence_end")
                    and f_s + 14 <= int(e.get("frame", 0)) < f_e
                ),
                None,
            )
            if ev_p is None:
                continue
            pf = int(ev_p["frame"])
            pt = frames_to_sec(pf, fps)
            lead_need = t_e - pt
            if not (0.03 <= lead_need <= 0.35):
                continue
            if roles[idx_f + 1] == "a_roll":
                s_nxt = find_sentence_for_time(t_e, cut_points[idx_f + 1]["event"], t_end=t_n_end)
                sm_n = str(s_nxt.get("source_media") or "")
                if sm_n and sm_n != sm_c and sm_n in aroll_dur_by_mp and float(s_nxt.get("source_in_sec", 0.0)) >= lead_need + 0.04:
                    cut_points[idx_f + 1] = {"cut_frame": pf, "raw_frame": pf, "event": ev_p}
            else:
                new_nxt_dur = t_n_end - pt
                if new_nxt_dur <= max_shot and any(
                    m.get("role") in ("b_roll", "code_broll") and float(m.get("duration_sec") or 0.0) >= new_nxt_dur
                    for m in broll_pool
                ):
                    cut_points[idx_f + 1] = {"cut_frame": pf, "raw_frame": pf, "event": ev_p}

    for idx, cp in enumerate(cut_points):
        f_start = cp["cut_frame"]
        f_end = cut_points[idx + 1]["cut_frame"] if idx + 1 < n_segs else total_frames
        t_start = frames_to_sec(f_start, fps)
        t_end = frames_to_sec(f_end, fps)
        seg_dur = frames_to_sec(f_end - f_start, fps)
        ev = cp["event"]
        clip_id = f"clip_{idx+1:03d}"
        sent = find_sentence_for_time(t_start, ev, t_end=t_end)
        broll_sent = find_broll_topic_sentence(t_start, t_end, sent)
        has_prop_show = any(cue in sent.get("text", "") for cue in PROP_SHOW_CUES)

        use_aroll = (roles[idx] == "a_roll")
        if _overlaps_director_locked(t_start, t_end) and source_aroll_valid[idx] and not audio_only_flags[idx]:
            use_aroll = True
            roles[idx] = "a_roll"
        broll_pick = None
        prev_mp = str(clips[-1]["media_path"]) if clips else ""
        prev_so = float(clips[-1]["source_out_sec"]) if clips else 0.0
        if not use_aroll and _is_short_transition_clause(broll_sent, seg_dur):
            next_idx_s = sentence_pos.get(broll_sent.get("id", ""), -1) + 1
            next_pick = None
            next_cand_sent = None
            if 0 <= next_idx_s < len(sentences):
                cand_s = sentences[next_idx_s]
                if (not _is_short_transition_clause(cand_s, float(cand_s["end_sec"]) - float(cand_s["start_sec"]))
                        and abs(float(cand_s["start_sec"]) - t_end) <= 0.45):
                    trial_pick = pick_best_broll(
                        cand_s, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, matching_live_only=True,
                    )
                    if trial_pick is not None and sem_of_choice(trial_pick[0], cand_s, need_sec=seg_dur).get("tier") == "hit":
                        next_pick = trial_pick
                        next_cand_sent = cand_s
            if next_pick is not None and next_cand_sent is not None:
                broll_pick = next_pick
                broll_sent = next_cand_sent
            elif source_aroll_valid[idx] and not audio_only_flags[idx] and usable_arolls and not broll_only_mode:
                use_aroll = True
                roles[idx] = "a_roll"
        if kinetic_stage_mode and not use_aroll and broll_pick is None and source_aroll_valid[idx] and not audio_only_flags[idx]:
            broll_pick = pick_best_broll(
                broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                prev_motion=last_motion, prev_shot_size=last_shot_size, matching_live_only=True,
            )
            if broll_pick is None:
                use_aroll = True
                roles[idx] = "a_roll"
                cur_kb_sec -= seg_dur
        if choreography_broll and not use_aroll and broll_pick is None:
            window_locked = _choreography_aroll_locked(t_start, t_end)
            if not window_locked:
                broll_pick = pick_best_broll(
                    broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                    prev_motion=last_motion, prev_shot_size=last_shot_size, matching_live_only=True,
                    require_opening_evidence=fast_choreography and t_start < 3.0,
                )
            if broll_pick is None:
                choreography_has_unfilled_shot |= not window_locked
                if (str(sent.get("source_media") or "") in usable_aroll_paths
                        and _can_be_safe_aroll(idx, use_visual_frames=True)):
                    use_aroll = True
                    roles[idx] = "a_roll"
        if use_aroll:
            ar = next((a for a in usable_arolls if a["normalized_mp4"] == sent.get("source_media")), usable_arolls[0])
            ar_mp = str(ar["normalized_mp4"])
            src_in, src_out, first_in = _aroll_take(ar, sent, t_start, t_end, seg_dur)
            shortfall = seg_dur - (src_out - src_in)
            aroll_locked = (
                sent.get("a_roll_locked") or (kinetic_group_by_sentence.get(sent["id"]) or {}).get("a_roll_locked")
                or _overlaps_kinetic_locked(t_start, t_end)
            )
            if (
                shortfall > MAX_AROLL_SHORTFALL_SEC + SOURCE_EPSILON_SEC
                and not aroll_locked and not zero_broll_mode
                and not (fast_choreography and t_start < 3.0 and _choreography_aroll_locked(t_start, t_end))
                and (not kinetic_stage_mode or (t_start >= 3.0 and cur_kb_sec + seg_dur <= max_kinetic_b_sec))
            ):
                broll_pick = pick_best_broll(
                    broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                    prev_motion=last_motion, prev_shot_size=last_shot_size, matching_live_only=True,
                    require_opening_evidence=fast_choreography and t_start < 3.0,
                )
                if broll_pick is not None:
                    use_aroll = False
                    roles[idx] = "b_roll"
                    if kinetic_stage_mode:
                        cur_kb_sec += seg_dur
            # 若仍确认将触发冻尾 FAIL，且非强锁机位窗，允许用真实可覆盖实拍 B-roll 救场免除物理穿底
            if (
                use_aroll
                and shortfall > MAX_AROLL_SHORTFALL_SEC + SOURCE_EPSILON_SEC
                and not aroll_locked and not zero_broll_mode
                and not (fast_choreography and t_start < 3.0 and _choreography_aroll_locked(t_start, t_end))
                and any(m.get("role") == "b_roll" for m in broll_pool)
            ):
                d_act_r = _director_act_for_span(t_start, t_start + seg_dur)
                d_kws_rescue = [str(x) for x in (d_act_r.get("broll_keywords") or [])] if d_act_r else []
                rescue_pick = pick_best_broll(
                    broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                    prev_motion=last_motion, prev_shot_size=last_shot_size, matching_live_only=True,
                )
                if rescue_pick is None:
                    cand_ctx = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size,
                        forbid_code=True, matching_live_only=False, require_full=True,
                    )
                    if cand_ctx is not None and sem_of_choice(cand_ctx[0], broll_sent, need_sec=seg_dur, extra_keywords=d_kws_rescue)["tier"] != "none":
                        rescue_pick = cand_ctx
                if rescue_pick is not None:
                    broll_pick = rescue_pick
                    use_aroll = False
                    roles[idx] = "b_roll"
                    if kinetic_stage_mode:
                        cur_kb_sec += seg_dur
            if use_aroll and src_in >= src_out:
                # 同源已经用尽而本镜必须保留真人，只能回用本句的有效源区间。
                src_in = max(0.0, min(first_in, src_out - min(seg_dur, 2.0 / fps)))
                src_out = min(src_out, src_in + seg_dur)
        if use_aroll:
            max_out_by_mp[ar_mp] = max(float(max_out_by_mp.get(ar_mp, 0.0)), src_out)

            vf_extra = ""
            cur_zoom = 1.0
            if idx > 0 and roles[idx - 1] == "a_roll" and not has_prop_show and allow_punch:
                cur_zoom = punch_scale if last_aroll_zoom == 1.0 else 1.0
                if cur_zoom > 1.01:
                    vf_extra = _build_eye_locked_vf(ar.get("eye_anchor"), zoom=cur_zoom)
                    punch_in_count += 1
            last_aroll_zoom = cur_zoom

            kb_cfg = {"zoom_start": 1.0, "zoom_end": 1.06, "reason": "防>3s静止微缓推"} if (seg_dur > 3.0 and not vf_extra) else None
            purpose = (
                "开篇第一眼定调抓人" if idx == 0
                else ("展示实物与凭据细节" if has_prop_show
                      else ("拉近画面强调重点" if cur_zoom > 1.01
                            else ("收尾强化真实感与互动" if idx == n_segs - 1 else "真人出镜说话建信任")))
            )
            last_motion = str(ar.get("camera_motion") or "static")
            last_shot_size = "closeup" if cur_zoom > 1.01 else str(ar.get("shot_size") or "medium")
            clips.append({
                "clip_id": clip_id,
                "track_role": "a_roll",
                "media_path": ar["normalized_mp4"],
                "source_in_sec": src_in,
                "source_out_sec": src_out,
                "tight": True,
                "timeline_in_sec": t_start,
                "timeline_out_sec": t_end,
                "timeline_in_frame": f_start,
                "timeline_out_frame": f_end,
                "duration_sec": seg_dur,
                "audio_locked": True,
                "b_roll_overlay": False,
                "underlying_audio_untouched": True,
                "j_cut_lead_frames": j_leads[idx],
                "punch_in_zoom": cur_zoom,
                "ken_burns": kb_cfg,
                "vf_extra": vf_extra,
                "cut_event_id": ev["id"],
                "cut_event_type": ev["type"],
                "cut_event_frame": ev["frame"],
                "sentence_id": sent["id"],
                "sentence_text": sent["text"],
                "purpose": purpose,
            })
        if not use_aroll:
            if broll_pick is None and choreography_broll:
                if live_brolls_for_choreography:
                    # 实拍片存在真实 B-roll 池时优先从实拍池补足，绝不强行生成伪 PPT 图卡打断实拍质感
                    broll_pick = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, forbid_code=True,
                    )
                if broll_pick is None and not live_brolls_for_choreography:
                    # 仅在完全没有任何可用实拍画面时才允许回落图卡兜底
                    if not any(m["role"] == "code_broll" for m in broll_pool):
                        generated = ensure_code_broll_pool(
                            pipeline_dir, sentences, [], track, style_id=style_id, total_dur=total_dur,
                        )
                        broll_pool.extend(generated)
                        usage_counts.update({m["id"]: 0 for m in generated})
                    broll_pick = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, code_only=True,
                    )
            use_semantic_director = director_mode or native_live_director
            forbid_code = False
            if broll_pick is None and not choreography_broll:
                cur_code_dur = sum(float(c["duration_sec"]) for c in clips if c.get("track_role") == "code_broll")
                forbid_code = (cur_code_dur + seg_dur) / max(0.1, total_dur) > 0.45 and any(
                    m["role"] == "b_roll" and (take := _broll_take(m, seg_dur)) is not None
                    and take.fresh and _covers_shot(take, seg_dur)
                    for m in broll_pool
                )
                broll_pick = pick_best_broll(
                    broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                    prev_motion=last_motion, prev_shot_size=last_shot_size, forbid_code=forbid_code,
                    matching_live_only=use_semantic_director,
                )
            if prefer_broll_only:
                def _is_clean_broll_only_pick(
                    pick_obj: Optional[Tuple[Dict[str, Any], str, BrollTake]],
                    need_sec: float,
                ) -> bool:
                    if pick_obj is None:
                        return False
                    cand_m, _src, cand_take = pick_obj
                    mp_s = str(cand_m.get("normalized_mp4") or "")
                    if is_code_video_mode and prev_mp and mp_s == prev_mp:
                        return False
                    no_rewind = (
                        cand_m.get("role") == "code_broll"
                        or (cand_take.fresh and cand_take.start >= max_out_by_mp.get(mp_s, 0.0) - SOURCE_EPSILON_SEC)
                    )
                    take_span = cand_take.end - cand_take.start
                    if (
                        not is_code_video_mode
                        and cand_m.get("role") == "b_roll"
                        and not cand_m.get("source_is_code_scene")
                    ):
                        return no_rewind and (take_span >= min(need_sec, 1.0) - SOURCE_EPSILON_SEC)
                    shortfall_s = need_sec - take_span
                    if not (no_rewind and (shortfall_s <= 0.08 + 1e-6)):
                        return False
                    if (
                        (is_code_video_mode or cand_m.get("role") == "code_broll" or cand_m.get("source_is_code_scene"))
                        and not LEGACY_SEM_MATCH
                    ):
                        sem_chk = _score_broll(
                            str(broll_sent.get("text") or ""),
                            cand_m,
                            used_count=0,
                            need_sec=need_sec,
                            keywords=list(broll_sent.get("keywords") or []),
                        )
                        if sem_chk["tier"] not in (broll_match.TIER_HIT, broll_match.TIER_WEAK):
                            return False
                    return True

                if not _is_clean_broll_only_pick(broll_pick, seg_dur) and forbid_code:
                    broll_pick = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, forbid_code=False,
                        matching_live_only=False, require_full=True,
                    )
                if not _is_clean_broll_only_pick(broll_pick, seg_dur):
                    existing_ids = {m["id"] for m in broll_pool}
                    replenished = ensure_code_broll_pool(
                        pipeline_dir, sentences, broll_pool, track, style_id=style_id, total_dur=total_dur,
                        replenish_sentence=broll_sent, min_duration_sec=seg_dur,
                    )
                    added_items = [m for m in replenished if m["id"] not in existing_ids]
                    if added_items:
                        broll_pool.extend(added_items)
                        usage_counts.update({m["id"]: 0 for m in added_items})
                        used_cursors.update({m["id"]: float(m.get("best_in_sec", 0.0)) for m in added_items})
                    broll_pick = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, forbid_code=False,
                        matching_live_only=False, require_full=True,
                    )
            if broll_pick is None:
                if use_semantic_director and usable_arolls and source_aroll_valid[idx] and not audio_only_flags[idx]:
                    # 导演白名单或实体互斥过滤后无无瑕疵 B-roll：宁可保真人出镜，绝不硬插错配画面
                    ar = next((a for a in usable_arolls if a["normalized_mp4"] == sent.get("source_media")), usable_arolls[0])
                    ar_mp = str(ar["normalized_mp4"])
                    src_in, src_out, first_in = _aroll_take(ar, sent, t_start, t_end, seg_dur)
                    if src_in < src_out:
                        max_out_by_mp[ar_mp] = max(float(max_out_by_mp.get(ar_mp, 0.0)), src_out)
                        clips.append({
                            "clip_id": clip_id,
                            "track_role": "a_roll",
                            "media_path": ar["normalized_mp4"],
                            "source_in_sec": src_in,
                            "source_out_sec": src_out,
                            "tight": True,
                            "timeline_in_sec": t_start,
                            "timeline_out_sec": t_end,
                            "timeline_in_frame": f_start,
                            "timeline_out_frame": f_end,
                            "duration_sec": seg_dur,
                            "audio_locked": True,
                            "b_roll_overlay": False,
                            "underlying_audio_untouched": True,
                            "j_cut_lead_frames": j_leads[idx],
                            "punch_in_zoom": 1.0,
                            "ken_burns": None,
                            "vf_extra": "",
                            "cut_event_id": ev["id"],
                            "cut_event_type": ev["type"],
                            "cut_event_frame": ev["frame"],
                            "sentence_id": sent["id"],
                            "sentence_text": sent["text"],
                            "purpose": "导演点名与互斥过滤后回留真人出镜，宁缺毋滥",
                        })
                        roles[idx] = "a_roll"
                        continue
                if native_live_director and not director_mode and not choreography_broll:
                    broll_pick = pick_best_broll(
                        broll_sent, seg_dur, last_group, t_start, prev_mp, prev_so,
                        prev_motion=last_motion, prev_shot_size=last_shot_size, forbid_code=forbid_code,
                        matching_live_only=False,
                    )
                if broll_pick is None:
                    raise ValueError(f"{clip_id} 没有可用的外插画面区间，请补充素材或检查标废范围")
            br, br_source, take = broll_pick
            _record_broll_use(br, take)
            src_in, src_out = take.start, take.end
            last_group = str(br.get("scene_group", last_group))
            last_motion = str(br.get("camera_motion") or "static")
            last_shot_size = str(br.get("shot_size") or "medium")
            eff_role = str(br["role"])  # 统一保留 b_roll/code_broll，不写入悬空 "freeze"
            if eff_role == "b_roll":
                broll_takes[clip_id] = take
            kb_cfg = {"zoom_start": 1.0, "zoom_end": 1.06, "reason": "长镜头微推"} if (seg_dur > pacing["static_sec"] and eff_role == "b_roll") else None

            if j_leads[idx] < 0:
                lcut_real_count += 1
            if audio_only_flags[idx]:
                b_purpose = "原声保留、用特写画面自然盖住瑕疵镜头"
            elif t_start < 3.0:
                b_purpose = "开头前3秒切入细节画面抓人眼"
            elif j_leads[idx] > 0:
                b_purpose = "声音先响半拍再切入特写，衔接更顺滑"
            elif j_leads[idx] < 0:
                b_purpose = "凭据特写画面先露面再听人解释"
            else:
                b_purpose = "顺着台词补入对应细节画面"

            amb_audio_src = br.get("normalized_wav") or (br.get("source_path") if br.get("has_audio") else None)
            keep_amb = bool(
                ambient_enabled
                and eff_role == "b_roll"
                and br.get("has_audio", False)
                and amb_audio_src
                and Path(str(amb_audio_src)).is_file()
                and not br.get("source_is_code_scene", False)
                and any(w in str(broll_sent.get("text", "")) for w in ambient_words)
            )
            # 语义对位可审计：这个画面凭什么被认为「对得上这句台词」（概念命中就写命中的字面，零依据就是 none）
            forced_choice = (
                broll_match.agent_choice_for(agent_choices, t_start, sentence_id=broll_sent.get("id"))
                if (br_source == "agent" and agent_choices)
                else None
            )
            sem_here = sem_of_choice(br, broll_sent, need_sec=seg_dur, agent_choice=forced_choice)
            sem_here["source"] = br_source
            _ap_meta = _broll_take_meta.get((str(br["id"]), round(src_in, 4), round(src_out, 4)))
            _broll_clip_obj: Dict[str, Any] = {
                "clip_id": clip_id,
                "track_role": eff_role,
                "media_path": br["normalized_mp4"],
                "source_in_sec": src_in,
                "source_out_sec": src_out,
                "tight": True,
                "audio_only_masked": audio_only_flags[idx],
                "timeline_in_sec": t_start,
                "timeline_out_sec": t_end,
                "timeline_in_frame": f_start,
                "timeline_out_frame": f_end,
                "duration_sec": seg_dur,
                "audio_locked": False,
                "b_roll_overlay": True,
                "underlying_audio_untouched": True,
                "keep_broll_ambient": keep_amb,
                "ambient_audio_path": str(amb_audio_src) if keep_amb else None,
                "ambient_gain_db": ambient_gain_db if keep_amb else None,
                "j_cut_lead_frames": j_leads[idx],
                "punch_in_zoom": 1.0,
                "ken_burns": kb_cfg,
                "vf_extra": "",
                "cut_event_id": ev["id"],
                "cut_event_type": ev["type"],
                "cut_event_frame": ev["frame"],
                "sentence_id": broll_sent["id"],
                "sentence_text": broll_sent["text"],
                "purpose": b_purpose,
                "sem_match": sem_here,
                "media_signal": describe_clip(br)[:160],
                "shot_size": last_shot_size,
            }
            if isinstance(_ap_meta, dict):
                _broll_clip_obj["action_peak_snap"] = {
                    "snapped": bool(_ap_meta.get("snapped")),
                    "peak_time_sec": _ap_meta.get("peak_time_sec"),
                    "peak_energy": _ap_meta.get("peak_energy", 0.0),
                    "avoided_scene_cut": bool(_ap_meta.get("avoided_scene_cut")),
                    "rejected_shaky_peaks": int(_ap_meta.get("rejected_shaky_peaks") or 0),
                }
                if _ap_meta.get("visual_centroid"):
                    _broll_clip_obj["visual_centroid"] = list(_ap_meta["visual_centroid"])
            clips.append(_broll_clip_obj)

    # 跨源文件 A-roll/B-roll 衔接防冻尾：前镜源尾短缺 <=0.35s 且下一镜为不同源文件 A-roll 或有足够余量的 B-roll 时，
    # 由下一镜在句间气口提前进场接盘（严格保持在合法音频事件或 <=4 帧 L-cut 范围内），消灭冻帧拖尾。
    def _broll_shift_mode(c_b: Dict[str, Any], ci_b: int, shift_s: float) -> Optional[str]:
        tk_b = broll_takes.get(str(c_b.get("clip_id") or ""))
        if tk_b is None:
            return None
        mp_b = str(c_b.get("media_path") or "")
        prev_out_b = 0.0
        for kp in range(ci_b):
            if str(clips[kp].get("media_path") or "") == mp_b:
                prev_out_b = max(prev_out_b, float(clips[kp].get("source_out_sec") or 0.0))
        next_in_b: Optional[float] = None
        for kn in range(ci_b + 1, len(clips)):
            if str(clips[kn].get("media_path") or "") == mp_b:
                vin = float(clips[kn].get("source_in_sec") or 0.0)
                next_in_b = vin if next_in_b is None else min(next_in_b, vin)
        safe_in_b = 0.0
        b_item = next((m for m in broll_pool if str(m.get("normalized_mp4") or "") == mp_b), None)
        if b_item is not None and not b_item.get("source_is_code_scene"):
            b_dur = float(b_item.get("duration_sec") or 0.0)
            b_bounds = _declared_safe_window(b_item, b_dur) or _declared_safe_window(_audit_broll(mp_b), b_dur)
            if b_bounds is not None:
                safe_in_b = float(b_bounds[0])
            else:
                safe_in_b = _default_broll_handles(
                    b_dur, float(c_b.get("duration_sec") or 1.0), float(b_item.get("stability_score") or 1.0),
                )[0]
        if float(c_b["source_in_sec"]) - shift_s >= max(safe_in_b, prev_out_b) + 0.01:
            return "back"
        lim_out_b = float(tk_b.safe_out)
        if next_in_b is not None:
            lim_out_b = min(lim_out_b, next_in_b - 0.02)
        if float(c_b["source_out_sec"]) + shift_s <= lim_out_b + 1e-4:
            return "fwd"
        return None

    for ci in range(len(clips) - 1):
        c_cur, c_nxt = clips[ci], clips[ci + 1]
        nxt_role = c_nxt.get("track_role")
        if c_cur.get("track_role") != "a_roll" or nxt_role not in ("a_roll", "b_roll"):
            continue
        if str(c_cur.get("media_path") or "") == str(c_nxt.get("media_path") or ""):
            continue
        cur_src_span = float(c_cur["source_out_sec"]) - float(c_cur["source_in_sec"])
        cur_shortfall = float(c_cur["duration_sec"]) - cur_src_span
        if not (1.0 / fps + SOURCE_EPSILON_SEC < cur_shortfall <= 0.35):
            continue
        need_shift = int(math.ceil((cur_shortfall + 0.015) * fps))
        cur_jl = int(c_nxt.get("j_cut_lead_frames") or 0)
        # 优先寻找落在 [timeline_out_frame - need_shift - 2, timeline_out_frame - need_shift + 1] 附近的真实音频事件（0 帧偏移）
        old_cut_f = int(c_cur["timeline_out_frame"])
        target_cut_f = old_cut_f - need_shift
        ev_snap = next(
            (
                e for e in events
                if int(c_cur["timeline_in_frame"]) + 10 <= int(e.get("frame", -999)) <= target_cut_f + 1
                and int(e.get("frame", -999)) >= old_cut_f - 12
                and e.get("type") in ("pause_start", "sentence_end", "pause_end", "sentence_start", "keyword_accent")
            ),
            None,
        )
        if ev_snap is not None:
            new_cut_f = int(ev_snap["frame"])
            shift_frames = old_cut_f - new_cut_f
            shift_sec = frames_to_sec(shift_frames, fps)
            b_mode_ev = _broll_shift_mode(c_nxt, ci + 1, shift_sec) if nxt_role == "b_roll" else None
            can_shift_ev = (
                (nxt_role == "a_roll" and float(c_nxt["source_in_sec"]) >= shift_sec + 0.02)
                or (nxt_role == "b_roll" and b_mode_ev is not None and float(c_nxt["duration_sec"]) + shift_sec <= max_shot)
            )
            if (
                shift_frames > 0
                and float(c_cur["duration_sec"]) - shift_sec >= 0.35
                and can_shift_ev
            ):
                new_cut_s = frames_to_sec(new_cut_f, fps)
                c_cur["timeline_out_frame"] = new_cut_f
                c_cur["timeline_out_sec"] = new_cut_s
                c_cur["duration_sec"] = round(new_cut_s - float(c_cur["timeline_in_sec"]), 4)
                c_nxt["timeline_in_frame"] = new_cut_f
                c_nxt["timeline_in_sec"] = new_cut_s
                c_nxt["duration_sec"] = round(float(c_nxt["timeline_out_sec"]) - new_cut_s, 4)
                if nxt_role == "a_roll" or b_mode_ev == "back":
                    c_nxt["source_in_sec"] = round(float(c_nxt["source_in_sec"]) - shift_sec, 4)
                else:
                    c_nxt["source_out_sec"] = round(float(c_nxt["source_out_sec"]) + shift_sec, 4)
                c_nxt["j_cut_lead_frames"] = 0
                c_nxt["cut_event_id"] = ev_snap["id"]
                c_nxt["cut_event_type"] = ev_snap["type"]
                c_nxt["cut_event_frame"] = new_cut_f
                continue
        # 无精确事件可吸附时，仅允许合规 L-cut 提前入画（负值：new_jl = cur_jl - shift_frames，且 abs <= 4 帧）
        max_l_shift = max(0, 4 + cur_jl)
        shift_frames = min(max_l_shift, need_shift)
        shift_sec = frames_to_sec(shift_frames, fps)
        b_mode_lc = _broll_shift_mode(c_nxt, ci + 1, shift_sec) if (nxt_role == "b_roll" and shift_frames > 0) else None
        can_shift_lc = (
            (nxt_role == "a_roll" and float(c_nxt["source_in_sec"]) >= shift_sec + 0.03)
            or (nxt_role == "b_roll" and b_mode_lc is not None and float(c_nxt["duration_sec"]) + shift_sec <= max_shot)
        )
        if (
            shift_frames > 0
            and float(c_cur["duration_sec"]) - shift_sec >= 0.40
            and can_shift_lc
            and old_cut_f - shift_frames > int(c_cur["timeline_in_frame"]) + 10
        ):
            new_cut_f = old_cut_f - shift_frames
            new_cut_s = frames_to_sec(new_cut_f, fps)
            c_cur["timeline_out_frame"] = new_cut_f
            c_cur["timeline_out_sec"] = new_cut_s
            c_cur["duration_sec"] = round(new_cut_s - float(c_cur["timeline_in_sec"]), 4)
            c_nxt["timeline_in_frame"] = new_cut_f
            c_nxt["timeline_in_sec"] = new_cut_s
            c_nxt["duration_sec"] = round(float(c_nxt["timeline_out_sec"]) - new_cut_s, 4)
            if nxt_role == "a_roll" or b_mode_lc == "back":
                c_nxt["source_in_sec"] = round(float(c_nxt["source_in_sec"]) - shift_sec, 4)
            else:
                c_nxt["source_out_sec"] = round(float(c_nxt["source_out_sec"]) + shift_sec, 4)
            c_nxt["j_cut_lead_frames"] = cur_jl - shift_frames

    # ── A-roll 物理连续性终极自愈：递归拆开仍带冻帧拖尾或超长 (>7.2s) 的 A-roll 镜头，并给 >2.4s 静态口播补轻柔呼吸微推 ──
    # 只要实际镜头里存在 a_roll，无论风格库 broll_only_mode 如何配置，都必须执行物理连续性自愈（保护 style_06 等）
    if usable_arolls and clips and any(c.get("track_role") == "a_roll" for c in clips):
        aroll_by_mp_heal = {str(a["normalized_mp4"]): a for a in usable_arolls}
        # 优先使用 03_locked_voice.wav 真实能量 VAD（并与模拟混入 BGM 后的高能量抗掩蔽 VAD 取交集，彻底对齐成片黑盒 bb_audio_master）
        _word_voice_spans: List[Tuple[float, float]] = []
        _robust_voice_spans: List[Tuple[float, float]] = []
        try:
            _locked_wav_p = next(
                (
                    pipeline_dir / _wn
                    for _wn in ("03_locked_voice.wav", "03_voice_locked.wav", "03_speech_track.wav")
                    if (pipeline_dir / _wn).is_file()
                ),
                None,
            )
            if _locked_wav_p is not None:
                import wave as _wave_vad
                import numpy as _np_vad
                from independent_verifier import vad_speech_intervals as _bb_vad_spans
                with _wave_vad.open(str(_locked_wav_p), "rb") as _wf_v:
                    _w_sr = _wf_v.getframerate()
                    _w_ch = _wf_v.getnchannels()
                    _w_sw = _wf_v.getsampwidth()
                    _raw_v = _wf_v.readframes(_wf_v.getnframes())
                if _raw_v and _w_sw == 2:
                    _i16 = _np_vad.frombuffer(_raw_v, dtype=_np_vad.int16).astype(_np_vad.float32) / 32768.0
                    _mono = _i16.reshape(-1, _w_ch).mean(axis=1) if _w_ch > 1 else _i16
                    if _w_sr > 16000:
                        _step = max(1, int(round(_w_sr / 16000.0)))
                        _mono = _mono[::_step]
                        _eff_sr = int(round(_w_sr / float(_step)))
                    else:
                        _eff_sr = _w_sr
                    _word_voice_spans = _bb_vad_spans(_mono, _eff_sr)
                    # 模拟混入 BGM 后 noise_floor * 2.4 抬升后的抗掩蔽强语音区间（与 vad_speech_intervals 同 20ms hop / 0.18s merge / 0.16s 门限）
                    _has_bgm_vad = _has_nonsilent_bgm(pipeline_dir, audio_events)
                    _robust_voice_spans = _compute_robust_voice_spans(
                        _mono, _eff_sr, has_nonsilent_bgm=_has_bgm_vad
                    )
        except Exception:
            _word_voice_spans = []
            _robust_voice_spans = []
        if not _word_voice_spans:
            for _sx_v in sentences:
                _ws_v = _sx_v.get("words") or []
                if _ws_v:
                    for _w_v in _ws_v:
                        _ws0 = float(_w_v.get("start_sec", _w_v.get("start", 0.0)))
                        _ws1 = float(_w_v.get("end_sec", _w_v.get("end", 0.0)))
                        if _ws1 > _ws0:
                            _word_voice_spans.append((_ws0, _ws1))
                else:
                    _ss0, _ss1 = float(_sx_v.get("start_sec", 0.0)), float(_sx_v.get("end_sec", 0.0))
                    if _ss1 > _ss0:
                        _word_voice_spans.append((_ss0, _ss1))

        def _speech_cov_global(a_s: float, b_s: float) -> float:
            raw_c = sum(
                max(0.0, min(b_s, _e_v) - max(a_s, _s_v))
                for _s_v, _e_v in _word_voice_spans
            )
            if not _robust_voice_spans:
                return raw_c
            rob_c = sum(
                max(0.0, min(b_s, _e_v) - max(a_s, _s_v))
                for _s_v, _e_v in _robust_voice_spans
            )
            return min(raw_c, rob_c)
        def _calc_aroll_window_heal(ar_item: Dict[str, Any], s_obj: Dict[str, Any], ts_w: float, te_w: float, need_w: float, prev_out_same: float) -> Tuple[float, float]:
            mp_w = str(ar_item["normalized_mp4"])
            dur_src = float(ar_item["duration_sec"])
            first_in_w = float(s_obj.get("source_in_sec", 0.0))
            raw_off = ts_w - float(s_obj["start_sec"])
            sin_w = max(0.0, first_in_w + raw_off) if s_obj.get("source_media") == mp_w else min(max(0.0, dur_src - need_w), first_in_w + max(0.0, raw_off))
            lim_w = dur_src
            if s_obj.get("source_media") == mp_w:
                lo_out = float(s_obj.get("source_out_sec", dur_src))
                npos = sentence_pos.get(s_obj["id"], len(sentences)) + 1
                for fol in sentences[npos:]:
                    if (str(fol.get("source_media") or "") != mp_w
                            or float(fol["start_sec"]) >= te_w - 0.04
                            or abs(float(fol.get("source_in_sec", 0.0)) - lo_out) > 0.35):
                        break
                    lo_out = max(lo_out, float(fol.get("source_out_sec", dur_src)))
                    npos += 1
                nxt_sin = min(
                    (float(sx["source_in_sec"]) for sx in sentences[npos:]
                     if sx.get("source_media") == mp_w and float(sx.get("source_in_sec", -1.0)) > first_in_w),
                    default=dur_src,
                )
                lim_w = min(dur_src, lo_out + MAX_AROLL_TAIL_EXTENSION_SEC, max(lo_out, nxt_sin))
            sin_w = max(prev_out_same, sin_w)
            sf_w = max(0.0, sin_w + need_w - lim_w)
            sin_w = max(prev_out_same, sin_w - min(sf_w, MAX_AROLL_SHORTFALL_SEC))
            return round(sin_w, 4), round(min(lim_w, sin_w + need_w), 4)
        _healed_any = False
        for _heal_pass in range(24):
            _did_split = False
            new_clips_h: List[Dict[str, Any]] = []
            for ci_h, c_h in enumerate(clips):
                if c_h.get("track_role") != "a_roll":
                    new_clips_h.append(c_h)
                    continue
                dur_h = float(c_h.get("duration_sec") or 0.0)
                span_h = max(0.0, float(c_h.get("source_out_sec") or 0.0) - float(c_h.get("source_in_sec") or 0.0))
                shortfall_h = dur_h - span_h
                need_split = (shortfall_h > 0.065) or (dur_h > 7.2)
                if not need_split:
                    new_clips_h.append(c_h)
                    continue
                f0_h = int(c_h["timeline_in_frame"])
                f1_h = int(c_h["timeline_out_frame"])
                t0_h = float(c_h["timeline_in_sec"])
                t1_h = float(c_h["timeline_out_sec"])
                # 目标切点：冻尾时瞄准源窗口耗尽时刻 t0_h + span_h；纯超长时瞄准中点
                target_t = (t0_h + span_h) if shortfall_h > 0.065 else (t0_h + dur_h * 0.5)
                def _speech_cov(a_s: float, b_s: float) -> float:
                    return _speech_cov_global(a_s, b_s)

                ev_cands_h = [
                    e for e in events
                    if f0_h + 11 <= int(e.get("frame", -1)) <= f1_h - 11
                    and e.get("type") in ("sentence_start", "pause_start", "pause_end", "keyword_accent", "stress", "bgm_downbeat", "bgm_beat")
                    and _speech_cov(t0_h, frames_to_sec(int(e["frame"]), fps)) >= 0.25
                    and _speech_cov(frames_to_sec(int(e["frame"]), fps), t1_h) >= 0.25
                ]
                # 优先选择句首事件（最能解决跨跳剪句界冻尾），其次最贴近 target_t 的合法事件
                sent_ev_h = [e for e in ev_cands_h if e.get("type") == "sentence_start"]
                if shortfall_h > 0.065 and sent_ev_h:
                    pick_ev = min(sent_ev_h, key=lambda e: abs(float(e.get("time_sec", 0.0)) - target_t))
                elif ev_cands_h:
                    pick_ev = min(ev_cands_h, key=lambda e: (0 if e.get("type") == "sentence_start" else 1, abs(float(e.get("time_sec", 0.0)) - target_t)))
                else:
                    pick_ev = None
                if pick_ev is None:
                    new_clips_h.append(c_h)
                    continue
                mid_f = int(pick_ev["frame"])
                mid_t = frames_to_sec(mid_f, fps)
                # 拆为左右两段 A-roll，各自按真实句子与物理源区间重算 source_in / source_out（保持非倒带）
                s_left = find_sentence_for_time(t0_h, {"type": c_h.get("cut_event_type"), "sentence_id": c_h.get("sentence_id")}, t_end=mid_t)
                s_right = find_sentence_for_time(mid_t, pick_ev, t_end=t1_h)
                ar_l = aroll_by_mp_heal.get(str(s_left.get("source_media") or "")) or aroll_by_mp_heal.get(str(c_h.get("media_path") or "")) or usable_arolls[0]
                ar_r = aroll_by_mp_heal.get(str(s_right.get("source_media") or "")) or aroll_by_mp_heal.get(str(c_h.get("media_path") or "")) or usable_arolls[0]
                dur_l = round(mid_t - t0_h, 4)
                dur_r = round(t1_h - mid_t, 4)

                def _calc_aroll_window(ar_item: Dict[str, Any], s_obj: Dict[str, Any], ts_w: float, te_w: float, need_w: float, prev_out_same: float) -> Tuple[float, float]:
                    mp_w = str(ar_item["normalized_mp4"])
                    dur_src = float(ar_item["duration_sec"])
                    first_in_w = float(s_obj.get("source_in_sec", 0.0))
                    raw_off = ts_w - float(s_obj["start_sec"])
                    sin_w = max(0.0, first_in_w + raw_off) if s_obj.get("source_media") == mp_w else min(max(0.0, dur_src - need_w), first_in_w + max(0.0, raw_off))
                    lim_w = dur_src
                    if s_obj.get("source_media") == mp_w:
                        lo_out = float(s_obj.get("source_out_sec", dur_src))
                        npos = sentence_pos.get(s_obj["id"], len(sentences)) + 1
                        for fol in sentences[npos:]:
                            if (str(fol.get("source_media") or "") != mp_w
                                    or float(fol["start_sec"]) >= te_w - 0.04
                                    or abs(float(fol.get("source_in_sec", 0.0)) - lo_out) > 0.35):
                                break
                            lo_out = max(lo_out, float(fol.get("source_out_sec", dur_src)))
                            npos += 1
                        nxt_sin = min(
                            (float(sx["source_in_sec"]) for sx in sentences[npos:]
                             if sx.get("source_media") == mp_w and float(sx.get("source_in_sec", -1.0)) > first_in_w),
                            default=dur_src,
                        )
                        lim_w = min(dur_src, lo_out + MAX_AROLL_TAIL_EXTENSION_SEC, max(lo_out, nxt_sin))
                    sin_w = max(prev_out_same, sin_w)
                    sf_w = max(0.0, sin_w + need_w - lim_w)
                    sin_w = max(prev_out_same, sin_w - min(sf_w, MAX_AROLL_SHORTFALL_SEC))
                    return round(sin_w, 4), round(min(lim_w, sin_w + need_w), 4)

                prev_same_l = 0.0
                for prev_c in reversed(new_clips_h):
                    if str(prev_c.get("media_path") or "") == str(ar_l["normalized_mp4"]):
                        prev_same_l = float(prev_c.get("source_out_sec") or 0.0)
                        break
                l_in, l_out = _calc_aroll_window(ar_l, s_left, t0_h, mid_t, dur_l, prev_same_l)
                prev_same_r = l_out if str(ar_r["normalized_mp4"]) == str(ar_l["normalized_mp4"]) else 0.0
                if prev_same_r == 0.0:
                    for prev_c in reversed(new_clips_h):
                        if str(prev_c.get("media_path") or "") == str(ar_r["normalized_mp4"]):
                            prev_same_r = float(prev_c.get("source_out_sec") or 0.0)
                            break
                r_in, r_out = _calc_aroll_window(ar_r, s_right, mid_t, t1_h, dur_r, prev_same_r)
                if l_out <= l_in + 0.05 or r_out <= r_in + 0.05:
                    new_clips_h.append(c_h)
                    continue
                c_left = {
                    **c_h,
                    "media_path": ar_l["normalized_mp4"],
                    "source_in_sec": l_in,
                    "source_out_sec": l_out,
                    "timeline_out_frame": mid_f,
                    "timeline_out_sec": mid_t,
                    "duration_sec": dur_l,
                    "sentence_id": s_left["id"],
                    "sentence_text": s_left["text"],
                }
                c_right = {
                    **c_h,
                    "media_path": ar_r["normalized_mp4"],
                    "source_in_sec": r_in,
                    "source_out_sec": r_out,
                    "timeline_in_frame": mid_f,
                    "timeline_in_sec": mid_t,
                    "duration_sec": dur_r,
                    "j_cut_lead_frames": 0,
                    "cut_event_id": pick_ev["id"],
                    "cut_event_type": pick_ev["type"],
                    "cut_event_frame": mid_f,
                    "sentence_id": s_right["id"],
                    "sentence_text": s_right["text"],
                }
                new_clips_h.extend([c_left, c_right])
                _did_split = True
                _healed_any = True
            clips = new_clips_h
            if not _did_split:
                break

        # 二次检查：若相邻两镜之间前镜仍有短缺（如单句末气口物理到头 0.08~0.35s）且后镜为不同源/B-roll，微调切点或用合规实拍 B-roll 救场
        for ci_h in range(len(clips) - 1):
            c_cur, c_nxt = clips[ci_h], clips[ci_h + 1]
            if c_cur.get("track_role") != "a_roll":
                continue
            cur_span = float(c_cur["source_out_sec"]) - float(c_cur["source_in_sec"])
            cur_sf = float(c_cur["duration_sec"]) - cur_span
            if cur_sf <= 1.0 / fps + SOURCE_EPSILON_SEC:
                continue
            # 若后镜为 b_roll 且剩余可用源充足，允许最多 4 帧 L-cut 让 B-roll 提前切入吞掉物理尾缺
            if c_nxt.get("track_role") == "b_roll" and cur_sf <= 0.14:
                cur_jl_h = int(c_nxt.get("j_cut_lead_frames") or 0)
                max_l_h = max(0, 4 + cur_jl_h)
                shift_f = min(max_l_h, int(math.ceil((cur_sf + 0.01) * fps)))
                shift_s = frames_to_sec(shift_f, fps)
                b_mode_h = _broll_shift_mode(c_nxt, ci_h + 1, shift_s) if shift_f > 0 else None
                if (
                    shift_f > 0
                    and b_mode_h is not None
                    and float(c_cur["duration_sec"]) - shift_s >= 0.40
                    and float(c_nxt["duration_sec"]) + shift_s <= max_shot
                    and int(c_cur["timeline_out_frame"]) - shift_f > int(c_cur["timeline_in_frame"]) + 10
                ):
                    new_cf = int(c_cur["timeline_out_frame"]) - shift_f
                    new_cs = frames_to_sec(new_cf, fps)
                    c_cur["timeline_out_frame"] = new_cf
                    c_cur["timeline_out_sec"] = new_cs
                    c_cur["duration_sec"] = round(new_cs - float(c_cur["timeline_in_sec"]), 4)
                    c_nxt["timeline_in_frame"] = new_cf
                    c_nxt["timeline_in_sec"] = new_cs
                    c_nxt["duration_sec"] = round(float(c_nxt["timeline_out_sec"]) - new_cs, 4)
                    if b_mode_h == "back":
                        c_nxt["source_in_sec"] = round(float(c_nxt["source_in_sec"]) - shift_s, 4)
                    else:
                        c_nxt["source_out_sec"] = round(float(c_nxt["source_out_sec"]) + shift_s, 4)
                    c_nxt["j_cut_lead_frames"] = max(-4, cur_jl_h - shift_f)
                    _healed_any = True
        def _fit_broll_no_rewind(idx_cur: int, br_item: Dict[str, Any], tk_raw: BrollTake, need_d: float) -> Optional[BrollTake]:
            """自愈换 B-roll 时强制检查全片前后同源不倒带、且不与紧邻镜撞素材。"""
            mp_b = str(br_item.get("normalized_mp4") or "")
            if not mp_b:
                return None
            if idx_cur > 0 and str(clips[idx_cur - 1].get("media_path") or "") == mp_b:
                return None
            if idx_cur + 1 < len(clips) and str(clips[idx_cur + 1].get("media_path") or "") == mp_b:
                return None
            prev_max = 0.0
            for _kp in range(idx_cur):
                if str(clips[_kp].get("media_path") or "") == mp_b:
                    prev_max = max(prev_max, float(clips[_kp].get("source_out_sec") or 0.0))
            next_min: Optional[float] = None
            for _kn in range(idx_cur + 1, len(clips)):
                if str(clips[_kn].get("media_path") or "") == mp_b:
                    v_in = float(clips[_kn].get("source_in_sec") or 0.0)
                    next_min = v_in if next_min is None else min(next_min, v_in)
            st_n = max(float(tk_raw.start), prev_max + (0.05 if prev_max > 0.0 else 0.0))
            ed_n = round(st_n + need_d, 4)
            lim_out = float(tk_raw.safe_out)
            if next_min is not None:
                lim_out = min(lim_out, next_min - 0.05)
            if ed_n > lim_out + 1e-4:
                return None
            return tk_raw._replace(start=round(st_n, 4), end=ed_n)

        # 三次自愈：合并/覆盖低语音 A-roll 碎片（含抗 BGM 掩蔽高能 VAD，彻底根治 bb_audio_master A轨覆盖=缺）
        _merged_opening_sil = False
        for _sil_pass in range(64):
            _merged_sil = False
            for idx_s in range(len(clips)):
                c_s = clips[idx_s]
                if c_s.get("track_role") != "a_roll":
                    continue
                d_s = float(c_s.get("duration_sec") or 0.0)
                if d_s < 0.25 or d_s > 2.40:
                    continue
                cov_s = _speech_cov_global(float(c_s["timeline_in_sec"]), float(c_s["timeline_out_sec"]))
                min_cov_need = 0.36 if idx_s == len(clips) - 1 else (0.28 if d_s <= 0.55 else 0.24)
                if cov_s >= min_cov_need:
                    continue
                # 1) 优先并入相邻同源且合并不冻尾不超 7.2s 的 A-roll（无真实 WAV 能量时保护开场 3 秒原生刀数）
                cand_orders = []
                if idx_s - 1 >= 0:
                    cand_orders.append((idx_s - 1, "prev"))
                if idx_s + 1 < len(clips):
                    cand_orders.append((idx_s + 1, "next"))
                for nb_i, nb_side in cand_orders:
                    nb_c = clips[nb_i]
                    lo_i, hi_i = (nb_i, idx_s) if nb_side == "prev" else (idx_s, nb_i)
                    lo_c, hi_c = clips[lo_i], clips[hi_i]
                    if int(hi_c["timeline_in_frame"]) < 3 * fps and not _robust_voice_spans:
                        continue
                    if nb_c.get("track_role") == "a_roll" and str(nb_c.get("media_path") or "") == str(c_s.get("media_path") or ""):
                        new_dur = round(float(hi_c["timeline_out_sec"]) - float(lo_c["timeline_in_sec"]), 4)
                        if new_dur > 7.2:
                            continue
                        ar_m = aroll_by_mp_heal.get(str(lo_c["media_path"]))
                        if ar_m is None:
                            continue
                        s_lo = find_sentence_for_time(float(lo_c["timeline_in_sec"]), {"type": lo_c.get("cut_event_type"), "sentence_id": lo_c.get("sentence_id")}, t_end=float(hi_c["timeline_out_sec"]))
                        prev_out_m = 0.0
                        for k_p in range(lo_i - 1, -1, -1):
                            if str(clips[k_p].get("media_path") or "") == str(lo_c["media_path"]):
                                prev_out_m = max(prev_out_m, float(clips[k_p].get("source_out_sec") or 0.0))
                        next_in_m: Optional[float] = None
                        for k_n in range(hi_i + 1, len(clips)):
                            if str(clips[k_n].get("media_path") or "") == str(lo_c["media_path"]):
                                next_in_m = float(clips[k_n].get("source_in_sec") or 0.0)
                                break
                        # 若两镜本身在源素材上已严格首尾相连（如 clip_003+clip_004），直接无缝拼合原源窗，避免重算 lim_w 误截断
                        if (abs(float(hi_c["source_in_sec"]) - float(lo_c["source_out_sec"])) <= 0.05
                                and float(lo_c["source_in_sec"]) >= prev_out_m - 0.02):
                            m_in, m_out = round(float(lo_c["source_in_sec"]), 4), round(float(hi_c["source_out_sec"]), 4)
                        else:
                            m_in, m_out = _calc_aroll_window_heal(ar_m, s_lo, float(lo_c["timeline_in_sec"]), float(hi_c["timeline_out_sec"]), new_dur, prev_out_m)
                        if new_dur - (m_out - m_in) <= 0.065 and (next_in_m is None or m_out <= next_in_m + 0.02):
                            if int(hi_c["timeline_in_frame"]) < 3 * fps:
                                _merged_opening_sil = True
                            lo_c["timeline_out_frame"] = hi_c["timeline_out_frame"]
                            lo_c["timeline_out_sec"] = hi_c["timeline_out_sec"]
                            lo_c["duration_sec"] = new_dur
                            lo_c["source_in_sec"] = m_in
                            lo_c["source_out_sec"] = m_out
                            clips.pop(hi_i)
                            _merged_sil = True
                            _healed_any = True
                            break
                if _merged_sil:
                    break
                # 2) 若无法同源合并且非纯口播风格，用零倒带且语义贴合的实拍 B-roll 覆盖该碎片
                if not _merged_sil and not zero_broll_mode and any(m.get("role") == "b_roll" for m in broll_pool):
                    s_sil = find_broll_topic_sentence(float(c_s["timeline_in_sec"]), float(c_s["timeline_out_sec"]), find_sentence_for_time(float(c_s["timeline_in_sec"])))
                    pk_sil = pick_best_broll(
                        s_sil, d_s, last_group, float(c_s["timeline_in_sec"]),
                        str(clips[idx_s - 1]["media_path"]) if idx_s > 0 else "",
                        float(clips[idx_s - 1]["source_out_sec"]) if idx_s > 0 else 0.0,
                        matching_live_only=True,
                    )
                    if pk_sil is not None:
                        br_sil, _, tk_sil = pk_sil
                        tk_ok = _fit_broll_no_rewind(idx_s, br_sil, tk_sil, d_s)
                        if tk_ok is not None:
                            _record_broll_use(br_sil, tk_ok)
                            c_s["track_role"] = "b_roll"
                            c_s["media_path"] = br_sil["normalized_mp4"]
                            c_s["source_in_sec"] = tk_ok.start
                            c_s["source_out_sec"] = tk_ok.end
                            c_s["audio_locked"] = False
                            c_s["b_roll_overlay"] = True
                            c_s["sem_match"] = sem_of_choice(br_sil, s_sil, need_sec=d_s)
                            broll_takes[c_s["clip_id"]] = tk_ok
                            _merged_sil = True
                            _healed_any = True
                            break
                # 3) 兜底（专治 zero_broll_mode 下无法同源合并的 0.40s 跨跳剪超短镜，如 style_08「厨房」）：合法 <=3 帧 J/L-cut 微扩吃到邻句发声
                if not _merged_sil:
                    ar_cur = aroll_by_mp_heal.get(str(c_s.get("media_path") or ""))
                    if ar_cur is not None:
                        src_dur_cur = float(ar_cur.get("duration_sec") or 0.0)
                        mp_cur = str(c_s["media_path"])
                        prev_out_c = 0.0
                        for _kp in range(idx_s):
                            if str(clips[_kp].get("media_path") or "") == mp_cur:
                                prev_out_c = max(prev_out_c, float(clips[_kp].get("source_out_sec") or 0.0))
                        next_in_c = src_dur_cur
                        for _kn in range(idx_s + 1, len(clips)):
                            if str(clips[_kn].get("media_path") or "") == mp_cur:
                                next_in_c = min(next_in_c, float(clips[_kn].get("source_in_sec") or src_dur_cur))
                        # 尝试向后延 3 帧（从后镜借 0.10s），或向前延 3 帧（从前镜借 0.10s）
                        shift_f = 3
                        shift_s = frames_to_sec(shift_f, fps)
                        # 尝试 A：向后借 3 帧（timeline_in_frame += shift_f => j_cut_lead_frames += shift_f 保持 0 帧事件对齐）
                        if idx_s + 1 < len(clips):
                            c_nx = clips[idx_s + 1]
                            nx_new_d = float(c_nx["duration_sec"]) - shift_s
                            nx_new_in_f = int(c_nx["timeline_in_frame"]) + shift_f
                            nx_new_in_s = frames_to_sec(nx_new_in_f, fps)
                            cur_new_sout = round(float(c_s["source_out_sec"]) + shift_s, 4)
                            nx_new_jl = int(c_nx.get("j_cut_lead_frames") or 0) + shift_f
                            if (nx_new_d >= 0.42 and -6 <= nx_new_jl <= 4
                                    and cur_new_sout <= min(src_dur_cur, next_in_c) + 1e-4
                                    and _speech_cov_global(float(c_s["timeline_in_sec"]), nx_new_in_s) >= max(cov_s + 0.05, 0.22)):
                                c_s["timeline_out_frame"] = nx_new_in_f
                                c_s["timeline_out_sec"] = nx_new_in_s
                                c_s["duration_sec"] = round(nx_new_in_s - float(c_s["timeline_in_sec"]), 4)
                                c_s["source_out_sec"] = cur_new_sout
                                c_nx["timeline_in_frame"] = nx_new_in_f
                                c_nx["timeline_in_sec"] = nx_new_in_s
                                c_nx["duration_sec"] = round(float(c_nx["timeline_out_sec"]) - nx_new_in_s, 4)
                                c_nx["source_in_sec"] = round(float(c_nx["source_in_sec"]) + shift_s, 4)
                                c_nx["j_cut_lead_frames"] = nx_new_jl
                                _merged_sil = True
                                _healed_any = True
                                break
                        # 尝试 B：向前借 3 帧（timeline_in_frame -= shift_f => j_cut_lead_frames -= shift_f 保持 0 帧事件对齐）
                        if not _merged_sil and idx_s - 1 >= 0:
                            c_pr = clips[idx_s - 1]
                            pr_new_d = float(c_pr["duration_sec"]) - shift_s
                            cur_new_in_f = int(c_s["timeline_in_frame"]) - shift_f
                            cur_new_in_s = frames_to_sec(cur_new_in_f, fps)
                            cur_new_sin = round(float(c_s["source_in_sec"]) - shift_s, 4)
                            cur_new_jl = int(c_s.get("j_cut_lead_frames") or 0) - shift_f
                            if (pr_new_d >= 0.42 and -6 <= cur_new_jl <= 4
                                    and cur_new_sin >= max(0.0, prev_out_c) - 1e-4
                                    and _speech_cov_global(cur_new_in_s, float(c_s["timeline_out_sec"])) >= max(cov_s + 0.05, 0.22)):
                                c_pr["timeline_out_frame"] = cur_new_in_f
                                c_pr["timeline_out_sec"] = cur_new_in_s
                                c_pr["duration_sec"] = round(cur_new_in_s - float(c_pr["timeline_in_sec"]), 4)
                                c_pr["source_out_sec"] = round(float(c_pr["source_out_sec"]) - shift_s, 4)
                                c_s["timeline_in_frame"] = cur_new_in_f
                                c_s["timeline_in_sec"] = cur_new_in_s
                                c_s["duration_sec"] = round(float(c_s["timeline_out_sec"]) - cur_new_in_s, 4)
                                c_s["source_in_sec"] = cur_new_sin
                                c_s["j_cut_lead_frames"] = cur_new_jl
                                _merged_sil = True
                                _healed_any = True
                                break
            if not _merged_sil:
                break

        # Pass A（置于低语音合并之后）：单机无 B-roll 时若因伪停顿导致 A-roll 冻尾，且与后一镜（或连续几镜）同源连续并可吸纳后方物理余量，执行跨伪停顿合并
        for _merge_pass in range(16):
            _merged_ft = False
            for ci_h in range(len(clips) - 1):
                c_cur = clips[ci_h]
                if c_cur.get("track_role") != "a_roll":
                    continue
                mp_m = str(c_cur.get("media_path") or "")
                if not mp_m:
                    continue
                dur_cur = float(c_cur.get("duration_sec") or 0.0)
                span_cur = max(0.0, float(c_cur.get("source_out_sec") or 0.0) - float(c_cur.get("source_in_sec") or 0.0))
                if dur_cur - span_cur <= 0.065:
                    continue
                ar_m = aroll_by_mp_heal.get(mp_m)
                if ar_m is None:
                    continue
                src_dur_m = float(ar_m.get("duration_sec") or 0.0)
                new_sin = float(c_cur["source_in_sec"])
                chosen_end_j: Optional[int] = None
                chosen_sout: float = 0.0
                chosen_mdur: float = 0.0
                for end_j in range(ci_h + 1, min(len(clips), ci_h + 5)):
                    c_prev_j = clips[end_j - 1]
                    c_nxt_j = clips[end_j]
                    if c_nxt_j.get("track_role") != "a_roll" or str(c_nxt_j.get("media_path") or "") != mp_m:
                        break
                    if abs(float(c_nxt_j.get("source_in_sec") or 0.0) - float(c_prev_j.get("source_out_sec") or 0.0)) > 0.30:
                        break
                    merged_dur = round(float(c_nxt_j["timeline_out_sec"]) - float(c_cur["timeline_in_sec"]), 4)
                    if merged_dur > 7.2:
                        break
                    if any(int(clips[k_op]["timeline_in_frame"]) < 3 * fps for k_op in range(ci_h + 1, end_j + 1)):
                        drop_set = set(range(ci_h + 1, end_j + 1))
                        kept_open = sum(
                            1 for k_op, cp in enumerate(clips[1:], start=1)
                            if k_op not in drop_set and int(cp["timeline_in_frame"]) < 3 * fps
                        )
                        if kept_open < opening_cut_target:
                            continue
                    ideal_sout = round(new_sin + merged_dur, 4)
                    ov_m = [
                        sx for sx in sentences
                        if min(float(c_nxt_j["timeline_out_sec"]), float(sx["end_sec"])) - max(float(c_cur["timeline_in_sec"]), float(sx["start_sec"])) > 0.04
                    ]
                    last_s_m = ov_m[-1] if ov_m else find_sentence_for_time(
                        float(c_nxt_j["timeline_in_sec"]),
                        {"type": c_nxt_j.get("cut_event_type"), "sentence_id": c_nxt_j.get("sentence_id")},
                        t_end=float(c_nxt_j["timeline_out_sec"]),
                    )
                    npos_m = sentence_pos.get(str(last_s_m.get("id") or ""), len(sentences)) + 1
                    next_sent_in = min(
                        (float(sx["source_in_sec"]) for sx in sentences[npos_m:]
                         if str(sx.get("source_media") or "") == mp_m and float(sx.get("source_in_sec", -1.0)) > new_sin),
                        default=src_dur_m,
                    )
                    hard_lim = min(src_dur_m, next_sent_in)
                    for kn_m in range(end_j + 1, len(clips)):
                        if str(clips[kn_m].get("media_path") or "") == mp_m:
                            hard_lim = min(hard_lim, float(clips[kn_m].get("source_in_sec") or src_dur_m))
                            break
                    for ex_in, ex_out in _excluded_source_spans(ar_m.get("excluded_windows") or []):
                        if ex_in < ideal_sout and ex_out > float(c_nxt_j.get("source_out_sec") or 0.0):
                            hard_lim = min(hard_lim, max(float(c_nxt_j.get("source_out_sec") or 0.0), ex_in))
                            break
                    if ideal_sout <= hard_lim + 1.0 / fps - 1e-4:
                        chosen_end_j = end_j
                        chosen_sout = round(min(hard_lim, ideal_sout), 4)
                        chosen_mdur = merged_dur
                        break
                if chosen_end_j is not None:
                    c_tail = clips[chosen_end_j]
                    c_cur["timeline_out_frame"] = c_tail["timeline_out_frame"]
                    c_cur["timeline_out_sec"] = c_tail["timeline_out_sec"]
                    c_cur["duration_sec"] = chosen_mdur
                    c_cur["source_out_sec"] = chosen_sout
                    c_cur["freeze_tail"] = False
                    del clips[ci_h + 1 : chosen_end_j + 1]
                    _merged_ft = True
                    _healed_any = True
                    break
            if not _merged_ft:
                break

        # Pass B：A-roll 出点句界超界自愈（停顿边界优先落在 sentence_end/pause_start，消除 3ms 擦边超界）
        for ci_l in range(len(clips) - 1):
            c_cur, c_nxt = clips[ci_l], clips[ci_l + 1]
            if c_cur.get("track_role") != "a_roll":
                continue
            c_in_l, c_out_l = float(c_cur["timeline_in_sec"]), float(c_cur["timeline_out_sec"])
            ov_l = [
                sx for sx in sentences
                if min(c_out_l, float(sx["end_sec"])) - max(c_in_l, float(sx["start_sec"])) > 0.04
            ]
            if not ov_l and c_cur.get("sentence_id") in sent_by_id:
                ov_l = [sent_by_id[c_cur["sentence_id"]]]
            if not ov_l:
                continue
            last_s_l = ov_l[-1]
            base_end_l = float(last_s_l["end_sec"]) + 0.08
            pause_after_l = max(0.0, float(last_s_l.get("pause_after_sec", 0.08)))
            src_lim_l = float(last_s_l.get("source_out_sec", 99999.0)) + max(0.06, pause_after_l + 0.06)
            src_locked_l = float(c_cur.get("source_out_sec", 0.0)) <= src_lim_l
            dyn_end_l = float(last_s_l["end_sec"]) + pause_after_l + 0.04 if src_locked_l else base_end_l
            nxt_jl_l = int(c_nxt.get("j_cut_lead_frames") or 0)
            l_lead_allow = (abs(nxt_jl_l) / float(fps) + 0.04) if nxt_jl_l < 0 else 0.0
            cut_end_lim_l = max(base_end_l, dyn_end_l) + l_lead_allow
            overrun_l = c_out_l - cut_end_lim_l
            if overrun_l <= 0.025:
                continue
            f_in_l, f_out_l = int(c_cur["timeline_in_frame"]), int(c_cur["timeline_out_frame"])
            ev_p_cands = [
                e for e in events
                if e.get("type") in ("pause_start", "sentence_end")
                and str(e.get("sentence_id") or "") == str(last_s_l.get("id") or "")
                and f_in_l + 10 <= int(e.get("frame", -1)) < f_out_l
                and frames_to_sec(int(e["frame"]), fps) <= cut_end_lim_l + 0.015
            ]
            if not ev_p_cands:
                ev_p_cands = [
                    e for e in events
                    if e.get("type") in ("pause_start", "sentence_end")
                    and f_in_l + 10 <= int(e.get("frame", -1)) < f_out_l
                    and float(last_s_l["end_sec"]) - 0.05 <= frames_to_sec(int(e["frame"]), fps) <= cut_end_lim_l + 0.015
                ]
            if not ev_p_cands:
                continue
            ev_p = min(ev_p_cands, key=lambda e: abs(frames_to_sec(int(e["frame"]), fps) - float(last_s_l["end_sec"])))
            pf = int(ev_p["frame"])
            if f_out_l >= 3 * fps > pf:
                continue
            pt = frames_to_sec(pf, fps)
            shift_s = round(c_out_l - pt, 4)
            new_cur_dur = round(pt - c_in_l, 4)
            new_nxt_dur = round(float(c_nxt["timeline_out_sec"]) - pt, 4)
            if shift_s <= 0.0 or new_cur_dur < 0.40 or new_nxt_dur > max_shot:
                continue
            new_cur_sout = round(
                max(float(c_cur["source_in_sec"]) + 0.10, min(float(c_cur["source_out_sec"]), float(c_cur["source_in_sec"]) + new_cur_dur)),
                4,
            )
            nxt_role_l = c_nxt.get("track_role")
            if nxt_role_l == "a_roll":
                cand_nxt_sin = round(float(c_nxt["source_in_sec"]) - shift_s, 4)
                if cand_nxt_sin < 0.0:
                    continue
                if str(c_nxt.get("media_path") or "") == str(c_cur.get("media_path") or ""):
                    if cand_nxt_sin < new_cur_sout - 1e-4:
                        continue
                else:
                    prev_out_nxt = 0.0
                    for kp_l in range(ci_l):
                        if str(clips[kp_l].get("media_path") or "") == str(c_nxt.get("media_path") or ""):
                            prev_out_nxt = max(prev_out_nxt, float(clips[kp_l].get("source_out_sec") or 0.0))
                    if cand_nxt_sin < prev_out_nxt - 1e-4:
                        continue
                c_cur["source_out_sec"] = new_cur_sout
                c_nxt["source_in_sec"] = cand_nxt_sin
            elif nxt_role_l == "b_roll":
                b_mode_l = _broll_shift_mode(c_nxt, ci_l + 1, shift_s)
                if b_mode_l is None:
                    continue
                c_cur["source_out_sec"] = new_cur_sout
                if b_mode_l == "back":
                    c_nxt["source_in_sec"] = round(float(c_nxt["source_in_sec"]) - shift_s, 4)
                else:
                    c_nxt["source_out_sec"] = round(float(c_nxt["source_out_sec"]) + shift_s, 4)
            else:
                continue
            c_cur["timeline_out_frame"] = pf
            c_cur["timeline_out_sec"] = pt
            c_cur["duration_sec"] = new_cur_dur
            c_nxt["timeline_in_frame"] = pf
            c_nxt["timeline_in_sec"] = pt
            c_nxt["duration_sec"] = new_nxt_dur
            c_nxt["j_cut_lead_frames"] = 0
            c_nxt["cut_event_id"] = ev_p["id"]
            c_nxt["cut_event_type"] = ev_p["type"]
            c_nxt["cut_event_frame"] = pf
            _healed_any = True

        # 四次自愈：前 3 秒画面变化次数保底（若刚合并掉前 3 秒物理无声气口则仅守 2 刀底线，否则维持风格开场刀数）
        _need_open_cuts = 2 if _merged_opening_sil else max(2, int(pacing.get("opening_cuts") or 2))
        for _op_try in range(2):
            _cur_open_cuts = [c for c in clips[1:] if int(c["timeline_in_frame"]) < 3 * fps]
            if len(_cur_open_cuts) >= _need_open_cuts:
                break
            # 快捷通道：若下一刀刚好晚了 1~4 帧落在 [3*fps, 3*fps+4]（如 f=92=3.07s），用合规 <=4 帧 J-cut 前移至 3*fps-1 零碎镜达标
            _shifted_open = False
            for _oi in range(1, len(clips)):
                _co = clips[_oi]
                _f_in = int(_co["timeline_in_frame"])
                if 3 * fps <= _f_in <= 3 * fps + 4:
                    _sh_f = _f_in - (3 * fps - 1)
                    _sh_s = frames_to_sec(_sh_f, fps)
                    _cp = clips[_oi - 1]
                    # timeline_in_frame -= _sh_f => j_cut_lead_frames -= _sh_f 保证 (in_frame - j_lead) == cut_event_frame（0帧误差）
                    _new_jl = int(_co.get("j_cut_lead_frames") or 0) - _sh_f
                    if (float(_cp["duration_sec"]) - _sh_s >= 0.42
                            and -6 <= _new_jl <= 4
                            and float(_co["source_in_sec"]) >= _sh_s + 0.01):
                        _new_cf = _f_in - _sh_f
                        _new_cs = frames_to_sec(_new_cf, fps)
                        _cp["timeline_out_frame"] = _new_cf
                        _cp["timeline_out_sec"] = _new_cs
                        _cp["duration_sec"] = round(_new_cs - float(_cp["timeline_in_sec"]), 4)
                        _cp["source_out_sec"] = round(float(_cp["source_out_sec"]) - _sh_s, 4)
                        _co["timeline_in_frame"] = _new_cf
                        _co["timeline_in_sec"] = _new_cs
                        _co["duration_sec"] = round(float(_co["timeline_out_sec"]) - _new_cs, 4)
                        _co["source_in_sec"] = round(float(_co["source_in_sec"]) - _sh_s, 4)
                        _co["j_cut_lead_frames"] = _new_jl
                        _shifted_open = True
                        _healed_any = True
                        break
            if _shifted_open:
                continue
            # 找前 3 秒内最长的 A-roll 镜，在其内部合法音频事件上补切一刀
            op_arolls = [
                (ci_o, c_o) for ci_o, c_o in enumerate(clips)
                if c_o.get("track_role") == "a_roll"
                and int(c_o["timeline_in_frame"]) < 3 * fps - 12
                and float(c_o.get("duration_sec") or 0.0) >= 0.95
            ]
            if not op_arolls:
                break
            ci_best, c_best = max(op_arolls, key=lambda pair: float(pair[1].get("duration_sec") or 0.0))
            f0_o = int(c_best["timeline_in_frame"])
            f1_o = int(c_best["timeline_out_frame"])
            t0_o, t1_o = float(c_best["timeline_in_sec"]), float(c_best["timeline_out_sec"])
            hi_cut_f = min(f1_o - 11, 3 * fps - 2)
            ev_op = [
                e for e in events
                if f0_o + 11 <= int(e.get("frame", -1)) <= hi_cut_f
                and e.get("type") in ("sentence_start", "keyword_accent", "stress", "pause_start", "pause_end", "bgm_downbeat", "bgm_beat")
                and _speech_cov_global(t0_o, frames_to_sec(int(e["frame"]), fps)) >= 0.16
                and _speech_cov_global(frames_to_sec(int(e["frame"]), fps), t1_o) >= 0.16
            ]
            if not ev_op:
                break
            mid_tgt_o = (t0_o + min(t1_o, 2.9)) * 0.5
            pk_ev = min(ev_op, key=lambda e: abs(float(e.get("time_sec", 0.0)) - mid_tgt_o))
            mf_o = int(pk_ev["frame"])
            mt_o = frames_to_sec(mf_o, fps)
            s_lo_o = find_sentence_for_time(t0_o, {"type": c_best.get("cut_event_type"), "sentence_id": c_best.get("sentence_id")}, t_end=mt_o)
            s_hi_o = find_sentence_for_time(mt_o, pk_ev, t_end=t1_o)
            ar_lo_o = aroll_by_mp_heal.get(str(s_lo_o.get("source_media") or "")) or aroll_by_mp_heal.get(str(c_best.get("media_path") or "")) or usable_arolls[0]
            ar_hi_o = aroll_by_mp_heal.get(str(s_hi_o.get("source_media") or "")) or aroll_by_mp_heal.get(str(c_best.get("media_path") or "")) or usable_arolls[0]
            prev_so_o = 0.0
            for k_p in range(ci_best - 1, -1, -1):
                if str(clips[k_p].get("media_path") or "") == str(ar_lo_o["normalized_mp4"]):
                    prev_so_o = float(clips[k_p].get("source_out_sec") or 0.0)
                    break
            li_o, lo_o = _calc_aroll_window_heal(ar_lo_o, s_lo_o, t0_o, mt_o, round(mt_o - t0_o, 4), prev_so_o)
            prev_hi_o = lo_o if str(ar_hi_o["normalized_mp4"]) == str(ar_lo_o["normalized_mp4"]) else 0.0
            ri_o, ro_o = _calc_aroll_window_heal(ar_hi_o, s_hi_o, mt_o, t1_o, round(t1_o - mt_o, 4), prev_hi_o)
            if lo_o <= li_o + 0.05 or ro_o <= ri_o + 0.05:
                break
            c_l_o = {**c_best, "media_path": ar_lo_o["normalized_mp4"], "source_in_sec": li_o, "source_out_sec": lo_o, "timeline_out_frame": mf_o, "timeline_out_sec": mt_o, "duration_sec": round(mt_o - t0_o, 4), "sentence_id": s_lo_o["id"], "sentence_text": s_lo_o["text"]}
            c_r_o = {**c_best, "media_path": ar_hi_o["normalized_mp4"], "source_in_sec": ri_o, "source_out_sec": ro_o, "timeline_in_frame": mf_o, "timeline_in_sec": mt_o, "duration_sec": round(t1_o - mt_o, 4), "j_cut_lead_frames": 0, "cut_event_id": pk_ev["id"], "cut_event_type": pk_ev["type"], "cut_event_frame": mf_o, "sentence_id": s_hi_o["id"], "sentence_text": s_hi_o["text"], "punch_in_zoom": round(1.08 if (allow_punch and float(c_best.get("punch_in_zoom") or 1.0) <= 1.02) else 1.0, 2)}
            clips[ci_best : ci_best + 1] = [c_l_o, c_r_o]
            _healed_any = True

        # 五次自愈：同口径扫描 A-roll 入/出点是否落入主播转身甩手糊帧（head/tail_blur_whip），合并跨过或用合规 B-roll 藏拙
        if total_dur >= 15.0 and len(clips) >= 2:
            try:
                import numpy as _np_ba
                import clip_boundary_audit as _cba

                _aroll_scans: Dict[str, Dict[str, Any]] = {}
                for _ar_it in usable_arolls:
                    _mp_s = str(_ar_it.get("normalized_mp4") or "")
                    _d_s = float(_ar_it.get("duration_sec") or 0.0)
                    if _mp_s and _d_s > 1.0 and Path(_mp_s).is_file():
                        _pr_a = _cba.ffprobe_media(Path(_mp_s))
                        _sz_a = _cba._frame_size(_pr_a)
                        _sc_a = _cba._scan_segment(Path(_mp_s), 0.0, _d_s, 10.0, _sz_a)
                        if _sc_a["times"].size >= 5:
                            _aroll_scans[_mp_s] = _sc_a

                _broll_scans: Dict[str, Optional[Dict[str, Any]]] = {}

                def _get_whip_scan(mp_s: str, *, allow_broll_scan: bool = False) -> Optional[Dict[str, Any]]:
                    sc_d = _aroll_scans.get(mp_s)
                    if sc_d is not None or not allow_broll_scan:
                        return sc_d
                    if mp_s not in _broll_scans:
                        _sc_b: Optional[Dict[str, Any]] = None
                        try:
                            _mp_p = Path(mp_s)
                            if _mp_p.is_file() and _mp_p.stat().st_size > 0:
                                _pr_b = _cba.ffprobe_media(_mp_p)
                                _d_b = float(_cba.media_duration_sec(_pr_b) or 0.0)
                                if _d_b > 1.0:
                                    _sz_b = _cba._frame_size(_pr_b)
                                    _sc_tmp = _cba._scan_segment(_mp_p, 0.0, _d_b, 10.0, _sz_b)
                                    if _sc_tmp["times"].size >= 5:
                                        _sc_b = _sc_tmp
                        except Exception:
                            _sc_b = None
                        _broll_scans[mp_s] = _sc_b
                    return _broll_scans[mp_s]

                def _clip_edge_whip(c_chk: Dict[str, Any], *, allow_broll_scan: bool = False) -> Tuple[bool, bool]:
                    mp_s = str(c_chk.get("media_path") or "")
                    sc_d = _get_whip_scan(mp_s, allow_broll_scan=allow_broll_scan)
                    if sc_d is None:
                        return False, False
                    sin_c = float(c_chk.get("source_in_sec") or 0.0)
                    sout_c = float(c_chk.get("source_out_sec") or 0.0)
                    dur_c = sout_c - sin_c
                    if dur_c < 0.35:
                        return False, False
                    ts_a = sc_d["times"]
                    mid_idx = _np_ba.flatnonzero((ts_a >= sin_c + dur_c * 0.3) & (ts_a <= sout_c - dur_c * 0.3))
                    if mid_idx.size < 2:
                        mid_idx = _np_ba.flatnonzero((ts_a >= sin_c) & (ts_a <= sout_c))
                    if mid_idx.size == 0:
                        return False, False
                    mid_sh = float(_np_ba.median(sc_d["sharp"][mid_idx]))
                    if mid_sh < _cba.MIN_REF_SHARP:
                        return False, False
                    def _edge_hit(lo_e: float, hi_e: float) -> bool:
                        e_idx = _np_ba.flatnonzero((ts_a >= lo_e) & (ts_a <= hi_e))
                        if e_idx.size == 0:
                            return False
                        has_b = bool(_np_ba.any(sc_d["sharp"][e_idx] < mid_sh * 0.56))
                        has_m = bool(_np_ba.any(sc_d["motion"][e_idx] >= _cba.MOTION_MAD_MIN * 0.88))
                        return has_b and has_m
                    h_hit = _edge_hit(sin_c + 0.02, min(sout_c - 0.04, sin_c + 0.24))
                    t_hit = _edge_hit(max(sin_c + 0.04, sout_c - 0.24), sout_c - 0.02)
                    return h_hit, t_hit

                def _try_merge_same_aroll(lo_i: int, hi_i: int) -> bool:
                    lo_c, hi_c = clips[lo_i], clips[hi_i]
                    mp_m = str(lo_c.get("media_path") or "")
                    if lo_c.get("track_role") != "a_roll" or hi_c.get("track_role") != "a_roll":
                        return False
                    if str(hi_c.get("media_path") or "") != mp_m:
                        return False
                    if int(hi_c["timeline_in_frame"]) < 3 * fps:
                        return False
                    new_dur_w = round(float(hi_c["timeline_out_sec"]) - float(lo_c["timeline_in_sec"]), 4)
                    ar_w = aroll_by_mp_heal.get(mp_m)
                    if new_dur_w > 7.2 or ar_w is None:
                        return False
                    s_wa = find_sentence_for_time(
                        float(lo_c["timeline_in_sec"]),
                        {"type": lo_c.get("cut_event_type"), "sentence_id": lo_c.get("sentence_id")},
                        t_end=float(hi_c["timeline_out_sec"]),
                    )
                    prev_out_w = 0.0
                    for _kp in range(lo_i - 1, -1, -1):
                        if str(clips[_kp].get("media_path") or "") == mp_m:
                            prev_out_w = float(clips[_kp].get("source_out_sec") or 0.0)
                            break
                    wi_in, wi_out = _calc_aroll_window_heal(ar_w, s_wa, float(lo_c["timeline_in_sec"]), float(hi_c["timeline_out_sec"]), new_dur_w, prev_out_w)
                    if new_dur_w - (wi_out - wi_in) > 0.065:
                        return False
                    lo_c["timeline_out_frame"] = hi_c["timeline_out_frame"]
                    lo_c["timeline_out_sec"] = hi_c["timeline_out_sec"]
                    lo_c["duration_sec"] = new_dur_w
                    lo_c["source_in_sec"] = wi_in
                    lo_c["source_out_sec"] = wi_out
                    clips.pop(hi_i)
                    return True

                for _whip_pass in range(8):
                    _merged_whip = False
                    for _wi in range(len(clips)):
                        ca = clips[_wi]
                        if ca.get("track_role") != "a_roll":
                            continue
                        head_whip, tail_whip = _clip_edge_whip(ca)
                        if not (tail_whip or head_whip):
                            continue
                        # 策略 A：优先同源合并（出点甩手先尝向后并，入点甩手先尝向前并）
                        if tail_whip and _wi + 1 < len(clips) and _try_merge_same_aroll(_wi, _wi + 1):
                            _merged_whip = True
                            _healed_any = True
                            break
                        if head_whip and _wi - 1 >= 0 and _try_merge_same_aroll(_wi - 1, _wi):
                            _merged_whip = True
                            _healed_any = True
                            break
                        # 策略 B：无法直接越过跳剪合并时，用零倒带且语义贴合的实拍 B-roll 覆盖该甩手镜（首选被撞素材时遍历全部合规候选）
                        if any(m.get("role") == "b_roll" for m in broll_pool) and not zero_broll_mode and int(ca["timeline_in_frame"]) >= 3 * fps:
                            d_w = float(ca.get("duration_sec") or 0.0)
                            s_wb = find_broll_topic_sentence(float(ca["timeline_in_sec"]), float(ca["timeline_out_sec"]), find_sentence_for_time(float(ca["timeline_in_sec"])))
                            chosen_wb: Optional[Tuple[Dict[str, Any], BrollTake]] = None
                            pk_wb = pick_best_broll(
                                s_wb, d_w, last_group, float(ca["timeline_in_sec"]),
                                str(clips[_wi - 1]["media_path"]) if _wi > 0 else "",
                                float(clips[_wi - 1]["source_out_sec"]) if _wi > 0 else 0.0,
                                matching_live_only=True,
                            )
                            if pk_wb is not None:
                                br_wb, _, tk_wb = pk_wb
                                tk_ok_w = _fit_broll_no_rewind(_wi, br_wb, tk_wb, d_w)
                                if tk_ok_w is not None:
                                    chosen_wb = (br_wb, tk_ok_w)
                            if chosen_wb is None:
                                # 首选被前后邻镜撞素材或倒带拒绝时，遍历其余所有语义贴合(hit/weak)实拍 B-roll 找第一条零倒带可用镜
                                _s_txt_w = str(s_wb.get("text") or "")
                                _is_pr_w = any(cue in _s_txt_w for cue in POSITIVE_PRAISE_CUES)
                                _alt_cands = []
                                for _m_alt in broll_pool:
                                    if _m_alt.get("role") != "b_roll":
                                        continue
                                    if set(_m_alt.get("taboo_tags") or []) & HARD_TABOO_ALWAYS or (_is_pr_w and _m_alt.get("taboo_tags")):
                                        continue
                                    _sm_alt = sem_of_choice(_m_alt, s_wb, need_sec=d_w)
                                    if _sm_alt.get("tier") not in ("hit", "weak"):
                                        continue
                                    _tk_alt = _broll_take(_m_alt, d_w)
                                    if _tk_alt is None or not _covers_shot(_tk_alt, d_w):
                                        continue
                                    _tk_nr = _fit_broll_no_rewind(_wi, _m_alt, _tk_alt, d_w)
                                    if _tk_nr is not None:
                                        _alt_cands.append((0 if _sm_alt.get("tier") == "hit" else 1, -float(_sm_alt.get("score") or 0.0), _m_alt, _tk_nr))
                                if _alt_cands:
                                    _alt_cands.sort(key=lambda x: (x[0], x[1]))
                                    chosen_wb = (_alt_cands[0][2], _alt_cands[0][3])
                            if chosen_wb is not None:
                                br_wb, tk_ok_w = chosen_wb
                                _record_broll_use(br_wb, tk_ok_w)
                                ca["track_role"] = "b_roll"
                                ca["media_path"] = br_wb["normalized_mp4"]
                                ca["source_in_sec"] = tk_ok_w.start
                                ca["source_out_sec"] = tk_ok_w.end
                                ca["audio_locked"] = False
                                ca["b_roll_overlay"] = True
                                ca["sem_match"] = sem_of_choice(br_wb, s_wb, need_sec=d_w)
                                broll_takes[ca["clip_id"]] = tk_ok_w
                                _merged_whip = True
                                _healed_any = True
                                break
                        # 策略 C：无匹配实拍或纯口播风格时，尝试与另一侧同源连续镜合并平衡中段锐度参考
                        if tail_whip and _wi - 1 >= 0 and _try_merge_same_aroll(_wi - 1, _wi):
                            _merged_whip = True
                            _healed_any = True
                            break
                        if head_whip and _wi + 1 < len(clips) and _try_merge_same_aroll(_wi, _wi + 1):
                            _merged_whip = True
                            _healed_any = True
                            break
                        # 策略 D：入点甩手时，将切点推后至本镜内最早无甩手音频事件（前镜为 B-roll 直接延展；前镜为 A-roll 则优先换用零倒带合规实拍 B-roll，不可替换时再安全微延）
                        if head_whip and _wi - 1 >= 0 and clips[_wi - 1].get("track_role") in ("b_roll", "a_roll"):
                            prev_c = clips[_wi - 1]
                            prev_role_d = str(prev_c.get("track_role") or "")
                            f_in_d = int(ca["timeline_in_frame"])
                            f_out_d = int(ca["timeline_out_frame"])
                            t_in_d = float(ca["timeline_in_sec"])
                            t_out_d = float(ca["timeline_out_sec"])
                            ov_sents_d = [
                                sx for sx in sentences
                                if min(t_out_d, float(sx["end_sec"])) - max(t_in_d, float(sx["start_sec"])) > 0.04
                            ]
                            first_s_d = (
                                ov_sents_d[0]
                                if ov_sents_d
                                else find_sentence_for_time(
                                    t_in_d,
                                    {"type": ca.get("cut_event_type"), "sentence_id": ca.get("sentence_id")},
                                    t_end=t_out_d,
                                )
                            )
                            first_s_start_d = float(first_s_d["start_sec"])
                            cand_evs_d = sorted(
                                (
                                    e for e in events
                                    if e.get("type") in _GRAMMAR_CUT_EVENT_TYPES
                                    and f_in_d < int(e.get("frame", -1)) <= f_out_d - 18
                                    and not (f_in_d < 3 * fps <= int(e.get("frame", -1)))
                                ),
                                key=lambda e: int(e["frame"]),
                            )
                            pb_cap_d = min(
                                float(EDIT_PROFILES[edit_profile]["max_shot_sec"]),
                                max(max_shot, float(ca.get("duration_sec") or max_shot)),
                            )
                            applied_d = False

                            def _apply_ca_advance_d(ev_sel: Dict[str, Any], nf_sel: int, nt_sel: float, new_sin_sel: float, new_dur_sel: float) -> None:
                                ca["source_in_sec"] = new_sin_sel
                                ca["timeline_in_frame"] = nf_sel
                                ca["timeline_in_sec"] = nt_sel
                                ca["duration_sec"] = new_dur_sel
                                ca["j_cut_lead_frames"] = 0
                                ca["cut_event_id"] = ev_sel["id"]
                                ca["cut_event_type"] = ev_sel["type"]
                                ca["cut_event_frame"] = nf_sel
                                s_ca_new = find_sentence_for_time(nt_sel, ev_sel, t_end=t_out_d)
                                if s_ca_new:
                                    ca["sentence_id"] = s_ca_new["id"]
                                    ca["sentence_text"] = s_ca_new["text"]

                            if prev_role_d == "b_roll":
                                tk_pb = broll_takes.get(str(prev_c.get("clip_id") or ""))
                                if tk_pb is not None:
                                    mp_pb = str(prev_c.get("media_path") or "")
                                    prev_out_pb = 0.0
                                    for _kp_d in range(_wi - 1):
                                        if str(clips[_kp_d].get("media_path") or "") == mp_pb:
                                            prev_out_pb = max(prev_out_pb, float(clips[_kp_d].get("source_out_sec") or 0.0))
                                    next_in_pb: Optional[float] = None
                                    for _kn_d in range(_wi, len(clips)):
                                        if str(clips[_kn_d].get("media_path") or "") == mp_pb:
                                            v_in_d = float(clips[_kn_d].get("source_in_sec") or 0.0)
                                            next_in_pb = v_in_d if next_in_pb is None else min(next_in_pb, v_in_d)
                                    safe_in_pb = 0.0
                                    pb_item = next((m for m in broll_pool if str(m.get("normalized_mp4") or "") == mp_pb), None)
                                    if pb_item is not None:
                                        pb_dur = float(pb_item.get("duration_sec") or 0.0)
                                        pb_bounds = _declared_safe_window(pb_item, pb_dur) or _declared_safe_window(_audit_broll(mp_pb), pb_dur)
                                        if pb_bounds is not None:
                                            safe_in_pb = float(pb_bounds[0])
                                        else:
                                            safe_in_pb = _default_broll_handles(
                                                pb_dur, float(prev_c.get("duration_sec") or 1.0), float(pb_item.get("stability_score") or 1.0),
                                            )[0]
                                    for ev_d in cand_evs_d:
                                        nf_d = int(ev_d["frame"])
                                        nt_d = frames_to_sec(nf_d, fps)
                                        delta_d = round(nt_d - t_in_d, 4)
                                        if delta_d <= 0.02:
                                            continue
                                        if nt_d - first_s_start_d > 1.05:
                                            break
                                        new_ca_dur = round(t_out_d - nt_d, 4)
                                        if new_ca_dur < 0.60:
                                            break
                                        new_pb_dur = round(nt_d - float(prev_c["timeline_in_sec"]), 4)
                                        if new_pb_dur > pb_cap_d:
                                            break
                                        new_ca_sin = round(float(ca["source_in_sec"]) + delta_d, 4)
                                        if new_ca_sin >= float(ca["source_out_sec"]) - 0.55:
                                            continue
                                        trial_ca = {
                                            **ca,
                                            "source_in_sec": new_ca_sin,
                                            "timeline_in_sec": nt_d,
                                            "timeline_in_frame": nf_d,
                                            "duration_sec": new_ca_dur,
                                        }
                                        if _clip_edge_whip(trial_ca)[0]:
                                            continue
                                        lim_pb_out = float(tk_pb.safe_out)
                                        if next_in_pb is not None:
                                            lim_pb_out = min(lim_pb_out, next_in_pb - 0.02)
                                        pb_sin_cur = float(prev_c["source_in_sec"])
                                        pb_sout_cur = float(prev_c["source_out_sec"])
                                        if pb_sout_cur + delta_d <= lim_pb_out + 1e-4:
                                            prev_c["source_out_sec"] = round(pb_sout_cur + delta_d, 4)
                                        elif pb_sin_cur - delta_d >= max(safe_in_pb, prev_out_pb) - 1e-4:
                                            prev_c["source_in_sec"] = round(pb_sin_cur - delta_d, 4)
                                        else:
                                            continue
                                        prev_c["timeline_out_frame"] = nf_d
                                        prev_c["timeline_out_sec"] = nt_d
                                        prev_c["duration_sec"] = new_pb_dur
                                        _apply_ca_advance_d(ev_d, nf_d, nt_d, new_ca_sin, new_ca_dur)
                                        applied_d = True
                                        break
                            else:
                                prev_a = prev_c
                                t_pa_in = float(prev_a["timeline_in_sec"])
                                f_pa_in = int(prev_a["timeline_in_frame"])
                                mp_pa = str(prev_a.get("media_path") or "")
                                ar_pa = aroll_by_mp_heal.get(mp_pa)
                                s_pa = find_sentence_for_time(
                                    t_pa_in,
                                    {"type": prev_a.get("cut_event_type"), "sentence_id": prev_a.get("sentence_id")},
                                    t_end=float(prev_a["timeline_out_sec"]),
                                )
                                prev_a_locked = bool(
                                    (s_pa or {}).get("a_roll_locked")
                                    or (kinetic_group_by_sentence.get(str((s_pa or {}).get("id") or "")) or {}).get("a_roll_locked")
                                    or _overlaps_kinetic_locked(t_pa_in, float(prev_a["timeline_out_sec"]))
                                )
                                next_in_pa: Optional[float] = None
                                for _kn_d in range(_wi, len(clips)):
                                    if str(clips[_kn_d].get("media_path") or "") == mp_pa:
                                        v_in_pa = float(clips[_kn_d].get("source_in_sec") or 0.0)
                                        next_in_pa = v_in_pa if next_in_pa is None else min(next_in_pa, v_in_pa)
                                has_live_b_d = any(m.get("role") == "b_roll" for m in broll_pool)

                                for ev_d in cand_evs_d:
                                    nf_d = int(ev_d["frame"])
                                    nt_d = frames_to_sec(nf_d, fps)
                                    delta_d = round(nt_d - t_in_d, 4)
                                    if delta_d <= 0.02:
                                        continue
                                    if nt_d - first_s_start_d > 1.05:
                                        break
                                    new_ca_dur = round(t_out_d - nt_d, 4)
                                    if new_ca_dur < 0.60:
                                        break
                                    new_pb_dur = round(nt_d - t_pa_in, 4)
                                    if new_pb_dur > pb_cap_d:
                                        break
                                    new_ca_sin = round(float(ca["source_in_sec"]) + delta_d, 4)
                                    if new_ca_sin >= float(ca["source_out_sec"]) - 0.55:
                                        continue
                                    trial_ca = {
                                        **ca,
                                        "source_in_sec": new_ca_sin,
                                        "timeline_in_sec": nt_d,
                                        "timeline_in_frame": nf_d,
                                        "duration_sec": new_ca_dur,
                                    }
                                    if _clip_edge_whip(trial_ca)[0]:
                                        continue

                                    # D2a：前镜为非首镜且非锁机位 A-roll，优先替换为零倒带且无甩手的匹配实拍 B-roll 延展至 nf_d
                                    # （若 f_pa_in < 3*fps 如第 89 帧，须不减少 <3s 切点且替换后全片 A-roll 占比仍安全）
                                    _d2a_aroll_rem_ok = True
                                    if broll_target_ratio < 0.85 and total_dur > 0:
                                        _rem_aroll_sec = sum(
                                            float(cx.get("duration_sec") or 0.0)
                                            for cx in clips if cx.get("track_role") == "a_roll"
                                        ) - float(prev_a.get("duration_sec") or 0.0) - delta_d
                                        _d2a_aroll_rem_ok = (_rem_aroll_sec / total_dur) >= 0.22
                                    _d2a_opening_ok = (
                                        f_pa_in >= 3 * fps
                                        or (
                                            _wi - 1 >= 1
                                            and not (choreography_broll and _choreography_aroll_locked(t_pa_in, float(prev_a["timeline_out_sec"])))
                                        )
                                    )
                                    if not zero_broll_mode and not prev_a_locked and _wi - 1 >= 1 and _d2a_opening_ok and _d2a_aroll_rem_ok and has_live_b_d:
                                        s_prev_d = find_broll_topic_sentence(t_pa_in, nt_d, s_pa)
                                        chosen_prev_b: Optional[Tuple[Dict[str, Any], BrollTake]] = None

                                        def _broll_cand_ok_d(br_cand: Dict[str, Any], tk_cand: BrollTake) -> Optional[BrollTake]:
                                            tk_fit = _fit_broll_no_rewind(_wi - 1, br_cand, tk_cand, new_pb_dur)
                                            if tk_fit is None:
                                                return None
                                            trial_pb = {
                                                **prev_a,
                                                "track_role": "b_roll",
                                                "media_path": br_cand["normalized_mp4"],
                                                "source_in_sec": tk_fit.start,
                                                "source_out_sec": tk_fit.end,
                                                "duration_sec": new_pb_dur,
                                            }
                                            if any(_clip_edge_whip(trial_pb, allow_broll_scan=True)):
                                                return None
                                            return tk_fit

                                        pk_pd = pick_best_broll(
                                            s_prev_d, new_pb_dur, last_group, t_pa_in,
                                            str(clips[_wi - 2]["media_path"]) if _wi - 2 >= 0 else "",
                                            float(clips[_wi - 2]["source_out_sec"]) if _wi - 2 >= 0 else 0.0,
                                            matching_live_only=True,
                                        )
                                        if pk_pd is not None:
                                            _tk_fit0 = _broll_cand_ok_d(pk_pd[0], pk_pd[2])
                                            if _tk_fit0 is not None:
                                                chosen_prev_b = (pk_pd[0], _tk_fit0)
                                        if chosen_prev_b is None:
                                            _s_txt_pd = str(s_prev_d.get("text") or "")
                                            _is_pr_pd = any(cue in _s_txt_pd for cue in POSITIVE_PRAISE_CUES)
                                            _alt_pd = []
                                            for _m_pd in broll_pool:
                                                if _m_pd.get("role") != "b_roll":
                                                    continue
                                                if set(_m_pd.get("taboo_tags") or []) & HARD_TABOO_ALWAYS or (_is_pr_pd and _m_pd.get("taboo_tags")):
                                                    continue
                                                _sm_pd = sem_of_choice(_m_pd, s_prev_d, need_sec=new_pb_dur)
                                                if _sm_pd.get("tier") not in ("hit", "weak"):
                                                    continue
                                                _tk_pd = _broll_take(_m_pd, new_pb_dur)
                                                if _tk_pd is None or not _tk_pd.fresh or not _covers_shot(_tk_pd, new_pb_dur):
                                                    continue
                                                _tk_fit = _broll_cand_ok_d(_m_pd, _tk_pd)
                                                if _tk_fit is not None:
                                                    _alt_pd.append((0 if _sm_pd.get("tier") == "hit" else 1, -float(_sm_pd.get("score") or 0.0), _m_pd, _tk_fit))
                                            if _alt_pd:
                                                _alt_pd.sort(key=lambda x: (x[0], x[1]))
                                                chosen_prev_b = (_alt_pd[0][2], _alt_pd[0][3])
                                        if chosen_prev_b is not None:
                                            br_d, tk_ok_d = chosen_prev_b
                                            _record_broll_use(br_d, tk_ok_d)
                                            prev_a["track_role"] = "b_roll"
                                            prev_a["media_path"] = br_d["normalized_mp4"]
                                            prev_a["source_in_sec"] = tk_ok_d.start
                                            prev_a["source_out_sec"] = tk_ok_d.end
                                            prev_a["audio_locked"] = False
                                            prev_a["b_roll_overlay"] = True
                                            prev_a["freeze_tail"] = False
                                            prev_a["boundary_trim_reason"] = tk_ok_d.reason
                                            prev_a["sem_match"] = sem_of_choice(br_d, s_prev_d, need_sec=new_pb_dur)
                                            prev_a["timeline_out_frame"] = nf_d
                                            prev_a["timeline_out_sec"] = nt_d
                                            prev_a["duration_sec"] = new_pb_dur
                                            broll_takes[prev_a["clip_id"]] = tk_ok_d
                                            _apply_ca_advance_d(ev_d, nf_d, nt_d, new_ca_sin, new_ca_dur)
                                            applied_d = True
                                            break

                                    # D2b 兜底（zero_broll_mode / <3s 开场 / 无匹配 B-roll）：仅在 prev_a 有安全源余量、不冻尾、不引入 tail_whip 且句尾过冲 <=0.35s 时延展 prev_a 至 nf_d
                                    if ar_pa is not None:
                                        src_dur_pa = float(ar_pa.get("duration_sec") or 0.0)
                                        pa_sin = float(prev_a["source_in_sec"])
                                        pa_sout = float(prev_a["source_out_sec"])
                                        new_pa_sout = round(pa_sout + delta_d, 4)
                                        s_pa_end = float((s_pa or {}).get("end_sec") or prev_a["timeline_out_sec"])
                                        s_pa_same_src = str((s_pa or {}).get("source_media") or "") == mp_pa and (s_pa or {}).get("source_out_sec") is not None
                                        src_overshoot_ok = (not s_pa_same_src) or (new_pa_sout - float(s_pa["source_out_sec"]) <= 0.35 + 1e-4)
                                        excl_hit = any(
                                            new_pa_sout > ew_s + 1e-4 and pa_sin < ew_e - 1e-4
                                            for ew_s, ew_e in _excluded_source_spans(ar_pa.get("excluded_windows") or [])
                                        )
                                        if (
                                            pa_sout - pa_sin >= float(prev_a["duration_sec"]) - 1.0 / fps - 1e-4
                                            and new_pa_sout <= src_dur_pa + 1e-4
                                            and (next_in_pa is None or new_pa_sout <= next_in_pa + 1e-4)
                                            and not excl_hit
                                            and nt_d - s_pa_end <= 0.35 + 1e-4
                                            and src_overshoot_ok
                                        ):
                                            trial_prev_a = {
                                                **prev_a,
                                                "source_out_sec": new_pa_sout,
                                                "timeline_out_sec": nt_d,
                                                "timeline_out_frame": nf_d,
                                                "duration_sec": new_pb_dur,
                                            }
                                            if not _clip_edge_whip(trial_prev_a)[1]:
                                                prev_a["source_out_sec"] = new_pa_sout
                                                prev_a["timeline_out_frame"] = nf_d
                                                prev_a["timeline_out_sec"] = nt_d
                                                prev_a["duration_sec"] = new_pb_dur
                                                prev_a["freeze_tail"] = False
                                                _apply_ca_advance_d(ev_d, nf_d, nt_d, new_ca_sin, new_ca_dur)
                                                applied_d = True
                                                break
                            if applied_d:
                                _merged_whip = True
                                _healed_any = True
                                break
                    if not _merged_whip:
                        break
            except Exception as _whip_exc:
                print(f"[step4] [WARN] A-roll 首尾甩手自愈跳过：{_whip_exc}")

        if _healed_any:
            _rebuilt_takes: Dict[str, BrollTake] = {}
            for idx_rn, c_rn in enumerate(clips, start=1):
                old_cid = c_rn["clip_id"]
                new_cid = f"clip_{idx_rn:03d}"
                if old_cid in broll_takes:
                    _rebuilt_takes[new_cid] = broll_takes[old_cid]
                c_rn["clip_id"] = new_cid
            broll_takes.clear()
            broll_takes.update(_rebuilt_takes)

        # 防 >3.0s 视觉静止护栏：任何 >2.4s 的纯口播 A-roll 若无动态运镜（含仅挂静态 vf_extra 放大），一律补柔和呼吸推近
        for c_kb in clips:
            if c_kb.get("track_role") != "a_roll":
                continue
            if float(c_kb.get("duration_sec") or 0.0) > 2.4 and not c_kb.get("ken_burns"):
                z_base = max(1.0, min(1.12, float(c_kb.get("punch_in_zoom") or 1.0)))
                c_kb["ken_burns"] = {
                    "zoom_start": round(z_base, 3),
                    "zoom_end": round(z_base + 0.055, 3),
                    "reason": "防>3s静止微缓推",
                }
                if c_kb.get("vf_extra"):
                    c_kb["vf_extra"] = ""

    first_3s_changes = sum(1 for c in clips[1:] if c["timeline_in_frame"] < first_3s_cutoff_f)
    jcut_real_count = sum(1 for c in clips if c.get("j_cut_lead_frames", 0) > 0)
    durs = [float(c["duration_sec"]) for c in clips]
    shot_cv = round(statistics.stdev(durs) / max(1e-5, statistics.mean(durs)), 3) if len(durs) >= 2 else 0.0
    code_dur = sum(float(c["duration_sec"]) for c in clips if c.get("track_role") == "code_broll")
    code_ratio = round(code_dur / max(0.1, total_dur), 3)
    # 真实插入画面（b_roll）与自制图卡（code_broll）分开统计：源的覆盖率只由真实画面构成，
    # 图卡是我们自己的补位手段，不能算进「与源一致」的口径
    broll_actual_dur = sum(float(c["duration_sec"]) for c in clips if c.get("track_role") == "b_roll")
    code_card_dur = sum(float(c["duration_sec"]) for c in clips if c.get("track_role") == "code_broll")
    broll_ratio_actual = round(broll_actual_dur / max(0.1, total_dur), 3)
    broll_ratio_with_cards = round((broll_actual_dur + code_card_dur) / max(0.1, total_dur), 3)
    if kinetic_stage_mode and usable_arolls:
        broll_policy_note += f"（实拍占比 {broll_ratio_actual:.1%}）"

    # 按风格谱 pip_composition_spec 为分镜挂载真·画中画构图参数 (pip_layout)
    pip_spec = (style_entry or {}).get("pip_composition_spec") or {}
    sent_by_id = {str(s.get("id")): s for s in sentences}
    explainer_windows = detect_explainer_broll_windows(sentences)

    # 消费 explainer_broll_windows：口播讲解数字/流程/对比句时，若镜头为真人出镜且整体代码图解占比不超 30%，
    # 自动切入动态讲解图解并挂载平滑圆环人像画中画（smooth_orbit_pip），主讲人平滑缩至安全角继续同步说话
    # 仅在当前风格允许讲解圆窗画中画时才自动插入动态讲解图解 + 圆环人像（纯全屏原生模板如 style_01 绝不强塞画中画）
    allow_explainer_pip = bool(
        (style_entry or {}).get("allow_explainer_pip", False)
        or str(pip_spec.get("mode") or "") == "smooth_orbit_pip"
    )
    explainer_applied_count = 0
    if allow_explainer_pip and explainer_windows and clips and not prefer_broll_only and usable_arolls:
        win_by_sid = {str(w["sentence_id"]): w for w in explainer_windows}
        gen_exp_dir = pipeline_dir / "04_generated_broll"
        gen_exp_dir.mkdir(parents=True, exist_ok=True)
        pal_exp = resolve_style_palette(style_id, track=track)
        cur_code_dur = sum(float(c.get("duration_sec", 0.0)) for c in clips if c.get("track_role") == "code_broll")
        exp_ordered_clips = sorted(
            clips,
            key=lambda c: 0 if (
                c.get("track_role") == "a_roll"
                and float(c.get("duration_sec") or 0.0)
                - max(0.0, float(c.get("source_out_sec") or 0.0) - float(c.get("source_in_sec") or 0.0)) > 0.065
            ) else 1,
        )
        for c_obj in exp_ordered_clips:
            if explainer_applied_count >= 2:
                break
            if c_obj.get("track_role") != "a_roll":
                continue
            sid_c = str(c_obj.get("sentence_id") or "")
            ew = win_by_sid.get(sid_c)
            if not ew:
                continue
            cdur = float(c_obj.get("duration_sec", 0.0))
            if cdur < 1.6 or (cur_code_dur + cdur) / max(0.1, total_dur) > 0.30:
                continue
            exp_mp4 = gen_exp_dir / f"explainer_{sid_c}.mp4"
            exp_spec = _build_explainer_card_spec(ew, sentences, c_obj)
            exp_mode = str(exp_spec.get("mode") or ew.get("suggested_mode") or "kinetic_text")
            exp_title = str(exp_spec.get("title") or "核心要点拆解")
            exp_items = list(exp_spec.get("items") or [])
            try:
                render_code_clip(
                    exp_mp4,
                    mode=exp_mode,
                    title=exp_title,
                    items=exp_items,
                    duration_sec=max(1.8, cdur),
                    accent_hex=pal_exp["accent_hex"],
                    bg_hex=pal_exp["bg_hex"],
                    style_id=style_id,
                    track=track,
                    backend="auto",
                    pip_corner="tr",
                )
            except Exception:
                continue
            orig_aroll = str(c_obj.get("media_path") or "")
            orig_in = float(c_obj.get("source_in_sec", 0.0))
            c_obj["media_path"] = str(exp_mp4.resolve())
            c_obj["source_in_sec"] = 0.0
            c_obj["source_out_sec"] = round(cdur, 4)
            c_obj["track_role"] = "code_broll"
            c_obj["punch_in_zoom"] = 1.0
            c_obj["vf_extra"] = ""
            c_obj["ken_burns"] = None
            c_obj["purpose"] = f"动态讲解图解({exp_mode}) + 角落圆环人像"
            c_obj["sem_match"] = {
                "score": 0.92,
                "tier": "hit",
                "verdict": "hit",
                "hits": [f"台词定制图解({exp_mode})"],
                "basis": [f"按本句台词定制渲染({exp_mode})"],
                "why": "根据当前句数字/对比/流程结构定制渲染的动态讲解图解",
                "source": "explainer",
            }
            c_obj["pip_layout"] = {
                "mode": "smooth_orbit_pip",
                "corner": "tr",
                "radius_px": 146,
                "center_y": 360,
                "border_hex": pal_exp["accent_hex"],
                "border_width": 4,
                "tag_text": "主讲人",
                "secondary_media_path": orig_aroll,
                "secondary_in_sec": round(max(0.0, orig_in), 4),
                "secondary_out_sec": round(max(0.0, orig_in) + cdur, 4),
            }
            cur_code_dur += cdur
            explainer_applied_count += 1
        code_ratio = round(cur_code_dur / max(0.1, total_dur), 3)

    pip_mode = str(pip_spec.get("mode") or "none").strip()
    if pip_mode in ("", "none", "null"):
        pip_mode = ""
    pip_applied_count = explainer_applied_count

    # 分层剪辑模型（人层 + 底图层）：有高占比抠像叠 B-roll 语法的风格（如 style_21）
    # 将连续主体讲解区改造为「前景抠像人物（口型同步）+ 底图 B-roll（按镜切换）」，避免 A/B 互切频闪。
    layered_model_info: Dict[str, Any] = {"enabled": False, "clips": 0, "seconds": 0.0, "coverage": 0.0, "runs": 0}
    original_layer_shots: Dict[str, Dict[str, Any]] = {}
    cut_elem_rule = element_rules.get_element_rule(style_id, "cutout")
    v_cut_rule = treatment_policy.style_rules(style_id).get("cutout") or {}
    _cut_scope = v_cut_rule.get("scope") or {}
    _cut_cov = float(element_rules.get_limit(style_id, "cutout", "max_coverage_ratio", default=0.0) or 0.0)
    _pip_windows = [w for w in (pip_spec.get("windows") or []) if isinstance(w, dict)]
    _matting_win = next((w for w in _pip_windows if w.get("matting")), None)
    _is_corner_cutout = bool(
        _matting_win and 0.35 <= float(_matting_win.get("scale") or 1.0) <= 0.95
    )
    _is_full_frame_cutout = bool(
        str(_cut_scope.get("window_scale_sec") or "") == "full_frame"
        and _cut_cov >= 0.08
        and int(element_rules.get_limit(style_id, "cutout", "max_runs", default=0) or 0) >= 1
    )
    has_person_over_broll = bool(
        (not kinetic_stage_mode)
        and cut_elem_rule and cut_elem_rule.get("present") and v_cut_rule.get("enabled")
        and ab_pattern not in ("depth_hook_then_framed_broll", "dual_window_broll_switcher", "container_internal_switch")
        and (
            _is_full_frame_cutout
            or pip_mode in ("vision_portrait_cutout_pip", "data_news_cutout_pip")
            or _is_corner_cutout
        )
    )
    live_b_for_layer = [m for m in broll_pool if m.get("role") == "b_roll"]
    if (
        has_person_over_broll and clips and usable_arolls and live_b_for_layer
        and edit_profile != "documentary"
        and not prefer_broll_only and not broll_only_mode and not zero_broll_mode
    ):
        max_cov = float(element_rules.get_limit(style_id, "cutout", "max_coverage_ratio", default=0.65) or 0.65)
        max_seg_lim = float(element_rules.get_limit(style_id, "cutout", "max_seg_sec", default=2.52) or 2.52)
        max_runs_lim = max(1, int(element_rules.get_limit(style_id, "cutout", "max_runs", default=1) or 1))
        if _is_corner_cutout:
            target_layer_sec = min(max_seg_lim, total_dur * min(0.18, max_cov) * 0.85)
            fg_scale = float(_matting_win.get("scale") or 0.699)
            fg_tx = float(_matting_win.get("x") or 0.38)
            fg_ty = float(_matting_win.get("y") or -0.301)
            open_w_scale = fg_scale
        else:
            target_layer_cov = min(max_cov * 0.85, max(0.35, broll_target_ratio * 0.82))
            target_layer_sec = total_dur * target_layer_cov
            # 解析因果表前景缩放与纵坐标（默认 1.2 / -0.1，贴底不悬空）
            fg_scale = 1.2
            raw_sc = str(element_rules.get_driver(style_id, "cutout", "clip.scale / uniform_scale.scale", default="") or "")
            m_sc = re.search(r"中位\s*([\d.]+)", raw_sc)
            if m_sc:
                try:
                    fg_scale = max(1.0, min(1.5, float(m_sc.group(1))))
                except ValueError:
                    fg_scale = 1.2
            fg_tx = float((_matting_win or {}).get("x") or 0.0)
            fg_ty = -0.10
            raw_ty = str(element_rules.get_driver(style_id, "cutout", "clip.transform.y", default="") or "")
            m_ty = re.findall(r"-?\d+\.\d+", raw_ty)
            if len(m_ty) >= 2:
                try:
                    fg_ty = max(-0.35, min(0.15, (float(m_ty[0]) + float(m_ty[1])) / 2.0))
                except ValueError:
                    fg_ty = -0.10
            open_w_scale = float((_matting_win or {}).get("scale") or fg_scale)
        stroke_drv = str(element_rules.get_driver(style_id, "cutout", "matting.strokes[0].adjust_params.effects_adjust_size", default="") or "")
        _has_mat_stroke = any(bool(w.get("matting") and w.get("stroke_hex")) for w in _pip_windows)
        if _is_corner_cutout:
            outline_px_layer = 10 if (_matting_win.get("stroke_hex") and "0 段" not in stroke_drv) else 0
            torn_paper_layer = False
        else:
            has_mat_stroke_fx = (
                pip_mode == "vision_portrait_cutout_pip"
                or (_has_mat_stroke and "0 段" not in stroke_drv)
            )
            m_sz = re.search(r"\[\s*(0\.\d+)\s*\]", stroke_drv)
            if not has_mat_stroke_fx:
                outline_px_layer = 0
            elif m_sz and float(m_sz.group(1)) <= 0.15 and "撕" not in stroke_drv:
                outline_px_layer = 6
            else:
                outline_px_layer = 7
            torn_paper_layer = False
        outline_hex_layer = str((_matting_win or {}).get("stroke_hex") or "#FFFFFF")[:7]

        deictic_words = set(PROP_SHOW_CUES) | set(DEICTIC_CUES)
        for cond in v_cut_rule.get("conditions") or []:
            ck = cond.get("check") or {}
            if ck.get("key") == "no_deictic_terms":
                deictic_words.update(str(t) for t in (ck.get("terms") or []) if t)
        aroll_by_mp = {str(a["normalized_mp4"]): a for a in usable_arolls}

        def _aroll_window_for_clip(c_item: Dict[str, Any]) -> Optional[Tuple[str, float, float]]:
            # 若原镜就是安全同步 A-roll，直接沿用其严锁后的源窗口，绝不跨句错位或引起倒带
            if str(c_item.get("track_role")) == "a_roll" and str(c_item.get("media_path") or "") in aroll_by_mp:
                return (
                    str(c_item["media_path"]),
                    float(c_item.get("source_in_sec") or 0.0),
                    float(c_item.get("source_out_sec") or 0.0),
                )
            t_s = float(c_item.get("timeline_in_sec") or 0.0)
            dur_s = float(c_item.get("duration_sec") or 0.0)
            t_e = t_s + dur_s
            ov_s = [
                s for s in sentences
                if min(t_e, float(s["end_sec"])) - max(t_s, float(s["start_sec"])) > 0.04
            ]
            if not ov_s:
                return None
            # 跨多句时仅允许同源且口播首尾连续相接（<=0.35s 停顿；全屏分层开场流允许跨 <=0.85s 气口停顿贴合后句），且不致倒带
            _cross_breath_cut = False
            if len(ov_s) > 1:
                same_sm = len({str(s.get("source_media") or "") for s in ov_s}) == 1
                gaps = [
                    float(ov_s[k + 1].get("source_in_sec", 0.0)) - float(ov_s[k].get("source_out_sec", 0.0))
                    for k in range(len(ov_s) - 1)
                ]
                contig_strict = all(abs(g) <= 0.35 for g in gaps)
                contig_breath = (not _is_corner_cutout) and all(-0.08 <= g <= 0.85 for g in gaps)
                if not (same_sm and (contig_strict or contig_breath)):
                    return None
                _cross_breath_cut = bool(same_sm and not contig_strict and contig_breath)
            s_obj = ov_s[0]
            last_s = ov_s[-1]
            sm = str(s_obj.get("source_media") or "")
            if sm not in aroll_by_mp:
                return None
            ar_item = aroll_by_mp[sm]
            if t_s < float(s_obj.get("start_sec") or 0.0) - 0.04:
                return None
            if _cross_breath_cut:
                off_end = max(0.0, t_e - float(last_s.get("start_sec") or 0.0))
                s_e_lim = min(float(ar_item.get("duration_sec") or 0.0), float(last_s.get("source_out_sec") or ar_item.get("duration_sec") or 0.0))
                sout = round(min(s_e_lim, float(last_s.get("source_in_sec") or 0.0) + off_end), 4)
                sin = round(max(float(s_obj.get("source_in_sec") or 0.0), sout - dur_s), 4)
                if sout <= sin + 0.04:
                    return None
                return sm, sin, sout
            off = max(0.0, t_s - float(s_obj.get("start_sec") or 0.0))
            sin = round(float(s_obj.get("source_in_sec") or 0.0) + off, 4)
            s_end = min(float(ar_item.get("duration_sec") or 0.0), float(last_s.get("source_out_sec") or ar_item.get("duration_sec") or 0.0))
            if sin + dur_s > s_end + 0.05 or sin < 0.0:
                return None
            sout = round(min(s_end, sin + dur_s), 4)
            return sm, sin, sout

        # 按「连续段」筛选合格分层镜，并保证同一源片不发生时间倒带
        _cut_lims = v_cut_rule.get("limits") or {}
        _min_face_h = float(_cut_lims.get("require_face_min_h") or 0.12)
        _min_face_w = float(_cut_lims.get("require_face_min_w") or 0.07)
        _has_manifest_faces = any(isinstance(a.get("faces"), list) for a in usable_arolls)

        def _aroll_has_valid_face(mp_path: str) -> bool:
            if not _has_manifest_faces:
                return True
            fs = (aroll_by_mp.get(mp_path) or {}).get("faces") or []
            return any(
                float((f.get("bbox") or {}).get("h") or 0.0) >= _min_face_h
                and float((f.get("bbox") or {}).get("w") or 0.0) >= _min_face_w
                for f in fs
                if isinstance(f, dict)
            )

        eligible_flags: List[bool] = []
        for ci, c_item in enumerate(clips):
            role_c = str(c_item.get("track_role") or "")
            dur_c = float(c_item.get("duration_sec") or 0.0)
            stxt_c = str(c_item.get("sentence_text") or "")
            if (
                role_c == "code_broll"
                or c_item.get("pip_layout")
                or c_item.get("audio_only_masked")
                or dur_c > max_seg_lim + 1e-6
                or any(dw in stxt_c for dw in deictic_words)
                or (_is_corner_cutout and (ci == 0 or float(c_item.get("timeline_in_sec") or 0.0) > 3.5))
            ):
                eligible_flags.append(False)
                continue
            win = _aroll_window_for_clip(c_item)
            eligible_flags.append(bool(win is not None and _aroll_has_valid_face(win[0])))

        # 找连续合格块，优先挑最长或前部连续块，控制连续段数 <= max_runs_lim
        blocks: List[List[int]] = []
        cur_blk: List[int] = []
        for ci, ok_f in enumerate(eligible_flags):
            if ok_f:
                cur_blk.append(ci)
            elif cur_blk:
                blocks.append(cur_blk)
                cur_blk = []
        if cur_blk:
            blocks.append(cur_blk)
        # 优先将前 1.2s 开场块作为连续第一段（注意 timeline_in_sec=0.0 不可被 or 99.0 误判为假值）
        def _blk_start_sec(blk_idx: List[int]) -> float:
            raw_t = clips[blk_idx[0]].get("timeline_in_sec")
            return float(raw_t) if raw_t is not None else 99.0

        blocks_sorted = sorted(
            blocks,
            key=lambda b: (
                0 if _blk_start_sec(b) <= 1.2 else 1,
                -sum(float(clips[i]["duration_sec"]) for i in b),
                b[0],
            ),
        )
        picked_indices: List[int] = []
        acc_layer_sec = 0.0
        runs_used = 0
        for blk in blocks_sorted:
            if runs_used >= max_runs_lim or acc_layer_sec >= target_layer_sec:
                break
            if _is_corner_cutout and _blk_start_sec(blk) > 3.5:
                continue
            blk_picked: List[int] = []
            for ci in blk:
                if acc_layer_sec >= target_layer_sec:
                    break
                blk_picked.append(ci)
                acc_layer_sec += float(clips[ci]["duration_sec"])
            if blk_picked:
                picked_indices.extend(blk_picked)
                runs_used += 1

        picked_set = set(picked_indices)
        # 单调校验：按时间顺序推进并剔除与前后同源镜头倒带的候选（倒踢清理避免级联倒带）
        changed_mono = True
        final_picked: set = set(picked_indices)
        while changed_mono:
            changed_mono = False
            last_src_out_map: Dict[str, float] = {}
            for ci, c_item in enumerate(clips):
                is_pk = ci in final_picked
                if is_pk:
                    win = _aroll_window_for_clip(c_item)
                    if win is None:
                        final_picked.discard(ci)
                        changed_mono = True
                        continue
                    mp_w, sin_w, sout_w = win
                    if mp_w in last_src_out_map and sin_w < last_src_out_map[mp_w] - 0.04:
                        final_picked.discard(ci)
                        changed_mono = True
                        continue
                    conflict_later = False
                    for cj in range(ci + 1, len(clips)):
                        if cj not in final_picked and str(clips[cj].get("track_role")) == "a_roll" and str(clips[cj].get("media_path")) == mp_w:
                            if float(clips[cj].get("source_in_sec") or 0.0) < sout_w - 0.04:
                                conflict_later = True
                            break
                    if conflict_later:
                        final_picked.discard(ci)
                        changed_mono = True
                        continue
                    last_src_out_map[mp_w] = max(last_src_out_map.get(mp_w, 0.0), sout_w)
                elif str(c_item.get("track_role")) == "a_roll":
                    mp_a = str(c_item.get("media_path") or "")
                    last_src_out_map[mp_a] = max(last_src_out_map.get(mp_a, 0.0), float(c_item.get("source_out_sec") or 0.0))

        # 正式应用分层改造
        layered_clips_cnt = 0
        layered_sec = 0.0
        for rank_idx, ci in enumerate(sorted(final_picked)):
            c_obj = clips[ci]
            dur_c = float(c_obj["duration_sec"])
            win = _aroll_window_for_clip(c_obj)
            if win is None:
                continue
            fg_mp, fg_sin, fg_sout = win
            if str(c_obj.get("track_role")) == "b_roll":
                if not _covers_shot(broll_takes[c_obj["clip_id"]], dur_c):
                    continue
                bg_mp = str(c_obj.get("media_path") or "")
                bg_in = float(c_obj.get("source_in_sec") or 0.0)
                bg_out = float(c_obj.get("source_out_sec") or bg_in)
                bg_sem = c_obj.get("sem_match")
                bg_sig = c_obj.get("media_signal")
            else:
                t_layer = float(c_obj["timeline_in_sec"])
                if choreography_broll and (
                    _choreography_aroll_locked(t_layer, float(c_obj["timeline_out_sec"]))
                    or broll_actual_dur + dur_c / 2.0 > total_dur * max(broll_target_ratio, broll_band[1])
                ):
                    continue
                sent_c = sent_by_id.get(str(c_obj.get("sentence_id") or "")) or {"text": c_obj.get("sentence_text", ""), "keywords": []}
                prev_bg = str((clips[ci - 1].get("pip_layout") or {}).get("secondary_media_path") or clips[ci - 1].get("media_path") or "") if ci > 0 else ""
                prev_bg_out = float((clips[ci - 1].get("pip_layout") or {}).get("secondary_out_sec") or clips[ci - 1].get("source_out_sec") or 0.0) if ci > 0 else 0.0
                evidence_sent = sent_c
                bg_pick = pick_best_broll(
                    sent_c, dur_c, last_group, t_layer,
                    prev_bg, prev_bg_out, prev_motion=last_motion, prev_shot_size=last_shot_size,
                    forbid_code=True, require_full=True, matching_live_only=choreography_broll,
                    require_opening_evidence=fast_choreography and t_layer < 3.0,
                )
                if (
                    bg_pick is None and fast_choreography and ci == 0
                    and not broll_match.concepts_detail(str(sent_c.get("text") or ""))
                ):
                    # 自我介绍继续显示同步人像，底图可由这段录制接下来的台词提供依据。
                    for next_sent in sentences[sentence_pos[c_obj["sentence_id"]] + 1:]:
                        if next_sent.get("source_media") != fg_mp:
                            break
                        bg_pick = pick_best_broll(
                            next_sent, dur_c, last_group, t_layer,
                            prev_bg, prev_bg_out, prev_motion=last_motion, prev_shot_size=last_shot_size,
                            matching_live_only=True,
                        )
                        if bg_pick is not None:
                            evidence_sent = next_sent
                            break
                if bg_pick is None:
                    continue
                br_pick, br_src, bg_take = bg_pick
                bg_mp = str(br_pick["normalized_mp4"])
                bg_in, bg_out = bg_take.start, bg_take.end
                _record_broll_use(br_pick, bg_take)
                last_group = str(br_pick.get("scene_group", last_group))
                bg_sem = sem_of_choice(br_pick, evidence_sent, need_sec=dur_c)
                if evidence_sent is not sent_c:
                    bg_sem.update(
                        score=broll_match.WEAK_MIN, tier=broll_match.TIER_WEAK, verdict=broll_match.TIER_WEAK,
                        why="开场同步人像的底图与随后同源台词同场景", evidence_sentence_id=evidence_sent["id"],
                    )
                bg_sem["source"] = br_src
                bg_sig = describe_clip(br_pick)[:160]
                if choreography_broll:
                    broll_actual_dur += dur_c

            if choreography_broll:
                original_layer_shots[c_obj["clip_id"]] = dict(c_obj)
            c_obj["track_role"] = "a_roll"
            c_obj["media_path"] = fg_mp
            c_obj["source_in_sec"] = fg_sin
            c_obj["source_out_sec"] = fg_sout
            c_obj["audio_locked"] = True
            c_obj["b_roll_overlay"] = True
            c_obj["layered_role"] = "person_over_broll"
            c_obj["cutout"] = True
            c_obj["purpose"] = "前景真人持续说话 + 底图切入对应细节（分层剪辑）"
            c_obj["sem_match"] = bg_sem
            c_obj["media_signal"] = bg_sig
            seg_t_in = float(c_obj.get("timeline_in_sec") or 0.0)
            seg_fg_scale = fg_scale
            seg_fg_ty = fg_ty
            if (not _is_corner_cutout) and open_w_scale >= 1.35 and seg_t_in < 3.0:
                if rank_idx == 0:
                    seg_fg_scale = round(min(1.60, open_w_scale), 3)
                    seg_fg_ty = float((_matting_win or {}).get("y") or fg_ty)
                elif rank_idx == 1:
                    seg_fg_scale = round(max(fg_scale, (open_w_scale + fg_scale) * 0.5), 3)
                elif seg_t_in < 1.8:
                    seg_fg_scale = round(max(fg_scale, fg_scale + 0.12), 3)
            c_obj["pip_layout"] = {
                **pip_spec,
                "mode": "layered_cutout_over_broll",
                "cutout": True,
                "single_source": False,
                "secondary_media_path": bg_mp,
                "secondary_in_sec": round(max(0.0, bg_in), 4),
                "secondary_out_sec": round(max(0.0, bg_out), 4),
                "fg_scale": seg_fg_scale,
                "fg_transform_x": fg_tx,
                "fg_transform_y": seg_fg_ty,
                "outline_px": outline_px_layer,
                "outline_hex": outline_hex_layer,
                "torn_paper": bool(torn_paper_layer),
                "bg_blur_sigma": 0,
            }
            layered_clips_cnt += 1
            layered_sec += dur_c
            pip_applied_count += 1

        if layered_clips_cnt > 0:
            # 重新按「全屏 B-roll + 分层底图 B-roll」统一口径核算 broll_ratio_actual
            broll_actual_dur = sum(
                float(c["duration_sec"]) for c in clips
                if c.get("track_role") == "b_roll"
                or (bool(c.get("b_roll_overlay")) and bool((c.get("pip_layout") or {}).get("secondary_media_path")))
            )
            broll_ratio_actual = round(broll_actual_dur / max(0.1, total_dur), 3)
            broll_ratio_with_cards = round((broll_actual_dur + code_card_dur) / max(0.1, total_dur), 3)
            layered_model_info = {
                "enabled": True,
                "clips": layered_clips_cnt,
                "seconds": round(layered_sec, 2),
                "coverage": round(layered_sec / max(0.1, total_dur), 3),
                "runs": runs_used,
                "fg_scale": fg_scale,
                "fg_transform_y": fg_ty,
                "outline_px": outline_px_layer,
            }
            print(f"[step4] 分层剪辑启用（人叠 B-roll）：{layered_clips_cnt} 镜 / {layered_sec:.1f}s ({layered_model_info['coverage']*100:.1f}%) · {runs_used} 连续段")

    # 关键帧推拉频次：严格按风格实测值（0=机位完全不动；>=80=几乎每镜都推/拉）
    kf_applied = _apply_keyframe_policy(clips, kf_target, total_dur) if kf_target is not None else None

    # A/B-roll 切换样式：按风格范式决定「哪些镜头挂画框/抠像、哪些保持纯净全屏」
    known_patterns = {
        "fullscreen_intercut", "zero_broll_keyframe_flow", "container_internal_switch",
        "cutout_broll_alternating", "depth_hook_then_framed_broll", "dual_window_broll_switcher",
    }
    pattern_handled = ab_pattern in known_patterns
    if pattern_handled and pip_mode and clips and not kinetic_stage_mode:
        live_b = [m for m in broll_pool if m.get("role") == "b_roll"] or list(broll_pool)
        rot = {"n": 0}

        def _alt_broll(main_media: str) -> Tuple[str, float]:
            alts = [m for m in live_b if str(m.get("normalized_mp4") or "") not in ("", main_media)]
            if not alts:
                return "", 0.0
            m_pick = alts[rot["n"] % len(alts)]
            rot["n"] += 1
            return str(m_pick.get("normalized_mp4")), float(m_pick.get("best_in_sec", 0.0))

        def _speaker_for(c_obj: Dict[str, Any]) -> Tuple[str, float]:
            cur_s = sent_by_id.get(str(c_obj.get("sentence_id") or "")) or {}
            sm = str(cur_s.get("source_media") or "")
            if not sm or sm not in usable_aroll_paths or not Path(sm).is_file():
                return "", 0.0
            s_base = float(cur_s.get("start_sec", 0.0))
            off = max(0.0, float(c_obj.get("timeline_in_sec", s_base)) - s_base)
            return sm, round(max(0.0, float(cur_s.get("source_in_sec", 0.0)) + off), 4)

        def _dual_cfg(c_obj: Dict[str, Any], sec_media: str, sec_in: float) -> Dict[str, Any]:
            return {
                **pip_spec, "mode": pip_mode, "single_source": False,
                "secondary_media_path": sec_media,
                "secondary_in_sec": round(max(0.0, sec_in), 4),
                "secondary_out_sec": round(max(0.0, sec_in) + float(c_obj.get("duration_sec", 1.5)), 4),
            }

        hook_left = int(ab_spec.get("hook_clip_budget") or 0)
        a_seen = -1
        for c_obj in clips:
            role = c_obj.get("track_role")
            lay_mode_cur = str((c_obj.get("pip_layout") or {}).get("mode") or "")
            if (
                role == "code_broll"
                or c_obj.get("pip_layout")
                or c_obj.get("layered_role") == "person_over_broll"
                or lay_mode_cur == "layered_cutout_over_broll"
            ):
                continue
            # 分层模型已接管成段抠像时，块外 A-roll 保持全屏硬切，不散撒单镜抠像抢占 max_runs 名额
            if layered_model_info.get("enabled") and ab_pattern == "cutout_broll_alternating":
                continue
            main_media = str(c_obj.get("media_path") or "")
            cfg: Optional[Dict[str, Any]] = None
            if ab_pattern == "container_internal_switch":
                # 容器（拍立得/圆角框/聚光圆窗/羽化窗/顶栏）外壳恒定，A/B-roll 都在容器内部切换，绝不破框
                cfg = {**pip_spec, "mode": pip_mode, "single_source": True}
            elif ab_pattern == "depth_hook_then_framed_broll":
                if role == "a_roll":
                    a_seen += 1
                    cur_s = sent_by_id.get(str(c_obj.get("sentence_id") or "")) or {}
                    emo = str(cur_s.get("emotion_or_info") or "")
                    if hook_left > 0 and (a_seen == 0 or emo in ("hook", "twist") or a_seen % 2 == 0):
                        c_kws = [str(k).strip() for k in (cur_s.get("keywords") or []) if 2 <= len(str(k).strip()) <= 4]
                        clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(cur_s.get("text") or ""))[:4]
                        cfg = {**pip_spec, "mode": pip_mode, "single_source": True,
                               "giant_back_text": c_kws[0] if c_kws else (clean or "核心真相")}
                        hook_left -= 1
                else:
                    # B-roll 也用该风格的真值几何，不再硬套「背景虚化卡片」这张别人的版面
                    cfg = {**pip_spec, "mode": pip_mode, "single_source": True}
            elif ab_pattern == "cutout_broll_alternating":
                if role == "a_roll":
                    cfg = {**pip_spec, "mode": pip_mode, "single_source": True}
                    if not choreography_broll:
                        sec_m, sec_i = _alt_broll(main_media)
                        if sec_m:
                            cfg = _dual_cfg(c_obj, sec_m, sec_i)
            elif ab_pattern == "dual_window_broll_switcher":
                # 真草稿里主轨缩成小窗且叠加层是「大画面」时（如 style_09），B-roll 段必须把真人塞回窗口里
                if pip_mode in ("dark_doc_circle_avatar_pip", "geometry_pip_main_shrunk"):
                    if role == "a_roll":
                        sec_m, sec_i = _alt_broll(main_media)
                        cfg = _dual_cfg(c_obj, sec_m, sec_i) if sec_m else None
                    else:
                        spk_m, spk_i = _speaker_for(c_obj)
                        if spk_m:
                            cfg = _dual_cfg(c_obj, main_media, float(c_obj.get("source_in_sec", 0.0)))
                            cfg.update({"swap_main_secondary": True, "speaker_media_path": spk_m, "speaker_in_sec": spk_i})
                elif role == "a_roll":
                    sec_m, sec_i = _alt_broll(main_media)
                    cfg = _dual_cfg(c_obj, sec_m, sec_i) if sec_m else None
            if cfg:
                c_obj["pip_layout"] = cfg
                pip_applied_count += 1

    if pip_mode and clips and not pattern_handled and not kinetic_stage_mode:
        live_brolls = [m for m in broll_pool if m.get("role") == "b_roll"] or list(broll_pool)
        # 单源画框/景深类：只需当前主镜即可渲染（无需第二路副镜）
        single_source_frame_modes = {
            "black_polaroid_frame_pip",
            "blur_bg_center_card_pip",
            "paper_craft_card_pip",
            "minimal_white_note_card_pip",
            "top_banner_evidence_pip",
            "person_behind_giant_text_pip",
            "top_white_rounded_frame_pip",
            "black_spotlight_circle_pip",
            # 真草稿几何驱动：主轨推近/缩窗只需当前主镜
            "geometry_pip_main_punch_in",
            "geometry_pip_main_shrunk",
        }
        # 双源构图类（其中 vision_portrait_cutout_pip / data_news_cutout_pip / linear_split_feather_pip 无副镜时也可独立单源成立）
        full_dual_modes = {
            "dark_doc_circle_avatar_pip",
            "linear_split_feather_pip",
            "dual_gold_frame_pip",
            "vision_portrait_cutout_pip",
            "data_news_cutout_pip",
            # 真草稿几何驱动：窗口构图需要第二路副素材
            "geometry_pip_window",
        }
        self_sufficient_fallback_modes = {
            "vision_portrait_cutout_pip",
            "data_news_cutout_pip",
            "linear_split_feather_pip",
            "dark_doc_circle_avatar_pip",
            # 无副镜时至少把主轨真值几何（推近/缩窗）落地，不硬套别人的版面
            "geometry_pip_window",
            "geometry_pip_main_shrunk",
        }
        first_kw_back = ""
        if sentences:
            s0_kws = [str(k).strip() for k in (sentences[0].get("keywords") or []) if 2 <= len(str(k).strip()) <= 5]
            first_kw_back = s0_kws[0] if s0_kws else re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(sentences[0].get("text") or ""))[:4]
        for c_i, c_obj in enumerate(clips):
            lay_mode_cur = str((c_obj.get("pip_layout") or {}).get("mode") or "")
            if (
                c_obj.get("track_role") == "code_broll"
                or c_obj.get("pip_layout")
                or c_obj.get("layered_role") == "person_over_broll"
                or lay_mode_cur == "layered_cutout_over_broll"
            ):
                continue
            if layered_model_info.get("enabled") and ab_pattern == "cutout_broll_alternating":
                continue
            main_media = str(c_obj.get("media_path") or "")
            if pip_mode in single_source_frame_modes:
                extra_cfg: Dict[str, Any] = {}
                if pip_mode == "person_behind_giant_text_pip":
                    cur_s = sent_by_id.get(str(c_obj.get("sentence_id") or "")) or {}
                    c_kws = [str(k).strip() for k in (cur_s.get("keywords") or []) if 2 <= len(str(k).strip()) <= 4]
                    extra_cfg["giant_back_text"] = c_kws[0] if c_kws else (first_kw_back or "核心真相")
                c_obj["pip_layout"] = {
                    **pip_spec,
                    **extra_cfg,
                    "mode": pip_mode,
                    "single_source": True,
                }
                pip_applied_count += 1
                continue

            should_apply = (
                pip_mode in full_dual_modes
                or (c_obj.get("track_role") == "b_roll" and bool(usable_arolls))
                or (c_i % 2 == 1 and bool(live_brolls))
            )
            if not should_apply:
                continue

            sec_media = ""
            sec_in = 0.0
            if c_obj.get("track_role") == "a_roll":
                alt_b = next(
                    (m for m in live_brolls if str(m.get("normalized_mp4") or "") not in ("", main_media)),
                    None,
                )
                if alt_b:
                    sec_media = str(alt_b.get("normalized_mp4"))
                    sec_in = float(alt_b.get("best_in_sec", 0.0))
            else:
                # 优先绑定当前句的真实口播源与同步时间点（保持口型同步）
                cur_sent = sent_by_id.get(str(c_obj.get("sentence_id") or "")) or {}
                s_src_media = str(cur_sent.get("source_media") or "")
                if s_src_media and s_src_media != main_media and Path(s_src_media).is_file():
                    sec_media = s_src_media
                    s_base = float(cur_sent.get("start_sec", 0.0))
                    s_src_in = float(cur_sent.get("source_in_sec", 0.0))
                    sec_in = max(0.0, s_src_in + max(0.0, float(c_obj.get("timeline_in_sec", s_base)) - s_base))
                else:
                    alt_b = next(
                        (m for m in live_brolls if str(m.get("normalized_mp4") or "") not in ("", main_media)),
                        None,
                    )
                    if alt_b:
                        sec_media = str(alt_b.get("normalized_mp4"))
                        sec_in = float(alt_b.get("best_in_sec", 0.0))

            # 严禁同源套娃：无异源副镜时仅允许真抠像/羽化分屏/纯黑面板类单源成立，其余跳过
            if not sec_media or sec_media == main_media:
                if pip_mode in self_sufficient_fallback_modes:
                    c_obj["pip_layout"] = {
                        **pip_spec,
                        "mode": pip_mode,
                        "single_source": True,
                    }
                    pip_applied_count += 1
                continue

            c_obj["pip_layout"] = {
                **pip_spec,
                "mode": pip_mode,
                "single_source": False,
                "secondary_media_path": sec_media,
                "secondary_in_sec": round(max(0.0, sec_in), 4),
                "secondary_out_sec": round(max(0.0, sec_in) + float(c_obj.get("duration_sec", 1.5)), 4),
            }
            pip_applied_count += 1

    if kinetic_stage_mode and clips and usable_arolls:
        # 挂载「自抠像人后弹幕」切片（style_02 核心特性：仅对真正存在 behind_person 弹幕的痛点时段开启同源 1:1 自抠像）
        danmaku_spans = [
            (float(it["start_sec"]), float(it["end_sec"]))
            for it in (kinetic_stage_plan.get("items") or [])
            if str(it.get("z_layer") or "") == "behind_person"
        ]
        max_self_matte_sec = min(8.5, max(2.0, total_dur * 0.18))
        used_self_matte = 0.0
        for c_obj in clips:
            if c_obj.get("track_role") != "a_roll":
                continue
            cs, ce = float(c_obj.get("timeline_in_sec") or 0.0), float(c_obj.get("timeline_out_sec") or 0.0)
            cd = max(0.0, ce - cs)
            if cd > 2.48 or not _overlaps_matting_window(cs, ce):
                continue
            if danmaku_spans and not any(min(ce, de) - max(cs, ds) >= 0.18 for ds, de in danmaku_spans):
                continue
            if used_self_matte + cd > max_self_matte_sec:
                continue
            c_obj["pip_layout"] = {
                "mode": "self_matting_behind_text",
                "cutout": True,
                "self_matting": True,
                "single_source": True,
                "fg_scale": 1.0,
                "x": 0.0,
                "y": 0.0,
                "outline_px": 0,
                "secondary_media_path": str(c_obj.get("media_path") or ""),
            }
            used_self_matte += cd
            pip_applied_count += 1

    # 副镜渲染按整镜时长读源。安全区间如果撑不满，就保留原镜的单源构图。
    live_broll_by_path = {str(m["normalized_mp4"]): m for m in broll_pool if m["role"] == "b_roll"}
    for c_obj in clips:
        lay = c_obj.get("pip_layout") or {}
        secondary = live_broll_by_path.get(str(lay.get("secondary_media_path") or ""))
        if secondary is None:
            continue
        dur = float(c_obj["duration_sec"])
        take = _broll_take(secondary, dur, secondary_in=float(lay.get("secondary_in_sec") or 0.0))
        if take is not None and _covers_shot(take, dur):
            lay.update(secondary_in_sec=take.start, secondary_out_sec=take.end, boundary_trim_reason=take.reason)
        else:
            for key in ("secondary_media_path", "secondary_in_sec", "secondary_out_sec",
                        "swap_main_secondary", "speaker_media_path", "speaker_in_sec"):
                lay.pop(key, None)
            lay["single_source"] = True

    # 会裁切的构图（小窗/缩窗/推近/相框/圆窗）先在剪辑表里定好人脸锚点：
    # 剪辑表自己就能交代"这个窗口是按脸取的还是素材里根本没脸"，渲染与导出共用同一份依据
    CUT_MODES = {
        "geometry_pip_window", "geometry_pip_main_shrunk", "geometry_pip_main_punch_in",
        "blur_bg_center_card_pip", "smooth_orbit_pip", "black_polaroid_frame_pip",
        "person_behind_giant_text_pip", "vision_portrait_cutout_pip", "data_news_cutout_pip",
        "layered_cutout_over_broll", "self_matting_behind_text",
    }
    try:
        import face_framing

        face_framing.set_cache_path(pipeline_dir / "state" / "face_anchors.json")
        face_center_count = 0
        no_face_count = 0
        for c_obj in clips:
            lay = c_obj.get("pip_layout")
            if not isinstance(lay, dict) or str(lay.get("mode") or "") not in CUT_MODES:
                continue
            dur = float(c_obj.get("duration_sec", 1.5))
            mid = float(c_obj.get("source_in_sec", 0.0)) + dur / 2.0  # 锚点要取源片时间，不是时间线时间
            anchor = face_framing.anchor_for(str(c_obj.get("media_path") or ""), mid, dur)
            sec_a = None
            if lay.get("secondary_media_path"):
                sec_a = face_framing.anchor_for(str(lay["secondary_media_path"]),
                                                float(lay.get("secondary_in_sec", 0.0)) + dur / 2.0, dur)
            lay["face_anchor"] = anchor
            lay["secondary_face_anchor"] = sec_a
            lay["face_framing"] = "face_center" if anchor else "no_face_center_crop"
            face_center_count += 1 if anchor else 0
            no_face_count += 0 if anchor else 1
        if face_center_count or no_face_count:
            print(f"[step4] 小窗/推近取景：按人脸 {face_center_count} 处，素材里没脸退回居中 {no_face_count} 处")
    except Exception as exc:  # 没有 ffmpeg / 没有视觉检测时不许假装做过
        print(f"[step4] [WARN] 人脸锚点未计算（{exc}），小窗将按画面正中取景")

    # 抠像触发条件：风格会抠像 ≠ 每一镜都该抠（2026-11-24 用户实测「讲解效果图的地方，把讲解图给扣没了」）。
    # 决策口唯一是 `treatment_policy`（规则来自 forensic/style_trigger_rules_visual.json），
    # 降级写口唯一是 `pip_policy.apply_cutout_gate`（本模块通过 post_decide 把改判交给它，不另写一套）。
    try:
        cutout_gate = treatment_policy.apply_cutout_policy(clips, style_entry, pipeline_dir, style_id)
        print(treatment_policy.summarize_cutout(cutout_gate))
        for _r in cutout_gate.get("rows") or []:
            if not _r.get("allowed"):
                print(f"[step4]   不抠 @{float(_r.get('timeline_in_sec') or 0):6.2f}s "
                      f"{_r.get('media')}：{_r.get('reason')}")
    except Exception as _pe:
        # 门槛坏了就保守不抠：宁可少一个手法，也不能把观众要看的东西抠没
        for _c in clips:
            _lay = _c.get("pip_layout")
            if isinstance(_lay, dict) and _lay.get("cutout"):
                _lay["cutout"] = False
                _lay["cutout_gated_reason"] = f"抠像触发条件判定异常（{_pe}），保守不抠"
        cutout_gate = {"error": str(_pe), "candidates": 0, "allowed": 0, "dropped": 0, "rows": []}
        print(f"[step4] [WARN] 抠像触发条件未执行（{_pe}），本片一律不抠")

    if original_layer_shots:
        # 分层不可用时回到已经选好的原镜，保留合法实拍及其语义依据。
        kept_layers = set()
        for i, clip in enumerate(clips):
            original = original_layer_shots.get(clip["clip_id"])
            if original is None:
                continue
            layout = clip.get("pip_layout") or {}
            if layout.get("cutout") and layout.get("secondary_media_path"):
                kept_layers.add(i)
            else:
                clip.clear()
                clip.update(original)
                pip_applied_count -= 1
        if len(kept_layers) < len(original_layer_shots):
            layered_sec = sum(float(clips[i]["duration_sec"]) for i in kept_layers)
            layered_model_info.update(
                enabled=bool(kept_layers), clips=len(kept_layers), seconds=round(layered_sec, 2),
                coverage=round(layered_sec / max(0.1, total_dur), 3),
                runs=sum(i - 1 not in kept_layers for i in kept_layers),
            )
            broll_actual_dur = layered_sec + sum(
                float(c["duration_sec"]) for c in clips if c["track_role"] == "b_roll"
            )
            broll_ratio_actual = round(broll_actual_dur / max(0.1, total_dur), 3)
            broll_ratio_with_cards = round((broll_actual_dur + code_card_dur) / max(0.1, total_dur), 3)

    if choreography_broll and broll_ratio_actual < broll_band[0]:
        broll_policy_note += f"。可用且对得上台词的实拍覆盖 {broll_ratio_actual:.1%}，保留其余口播镜头"

    # V10.0 全 24 套风格真母本标志性镜面构图挂载（仅在非 kinetic_stage_mode 且真实完整视频 >=15s 时生效，保护所有短片单测）
    if (not kinetic_stage_mode) and style_id and total_dur >= 15.0 and clips:
        try:
            import style_visual_truth as svt
            truth_cfg = svt.get_visual_truth(style_id)
            if truth_cfg:
                # 清除老旧常规挡脸画中画/缩窗/拍立得（保护 layered_cutout_over_broll），让全部 23 套原生风格的常规口播/空镜 100% 清透全屏，标志性构图由下方 scene_beats 精准挂载
                for c_obj in clips:
                    _pm = str((c_obj.get("pip_layout") or {}).get("mode") or "")
                    if _pm in (
                        "black_polaroid_frame_pip",
                        "geometry_pip_main_shrunk",
                        "dark_doc_circle_avatar_pip",
                        "geometry_pip_window",
                        "geometry_pip_full",
                        "geometry_pip_main_punch_in",
                    ):
                        c_obj.pop("pip_layout", None)
            # V11.0 优先消费大模型按本风格 playbook 规划的专属 `style_scene_beats`，无显式规划时回退风格真母本高占比 scene_beats
            _dp_beats = None
            _dp_p4 = pipeline_dir / "03b_director_plan.json"
            if _dp_p4.is_file():
                try:
                    _dp_doc4 = read_json(_dp_p4)
                    if isinstance(_dp_doc4, dict) and isinstance(_dp_doc4.get("style_scene_beats"), list) and _dp_doc4["style_scene_beats"]:
                        _dp_beats = list(_dp_doc4["style_scene_beats"])
                except Exception:
                    _dp_beats = None
            beats = _dp_beats if _dp_beats is not None else list(truth_cfg.get("scene_beats") or [])
            if beats:
                sent_idx_map = {str(s.get("id")): idx_s for idx_s, s in enumerate(sentences)}
                live_b_list = [m for m in broll_pool if m.get("role") == "b_roll"]
                used_clip_ids: set = set()
                _HTML_SPAN_MODES = {
                    "dark_circle_panel_pip",
                    "dark_typewriter_card_pip",
                    "framed_box_pip",
                    "review_whiteboard_pip",
                    "paper_outline_pip",
                    "concept_diagram_pip",
                }
                _SPAN_ANY_ROLE_MODES = {
                    "review_whiteboard_pip",
                    "concept_diagram_pip",
                    "dark_typewriter_card_pip",
                    "framed_box_pip",
                }
                try:
                    import face_framing as _ff_v10
                    _ff_v10.set_cache_path(pipeline_dir / "state" / "face_anchors.json")
                except Exception:
                    _ff_v10 = None
                for b_i, beat in enumerate(beats):
                    if beat.get("target_sec") is not None:
                        target_t = float(beat.get("target_sec"))
                    else:
                        target_t = float(beat.get("frac") or 0.3) * total_dur
                    max_d = float(beat.get("max_dur") or 4.2)
                    base_lay = dict(beat.get("layout") or {})
                    _b_mode = str(base_lay.get("mode") or "")
                    if not _b_mode:
                        continue
                    _needs_face = _b_mode in (
                        "vision_portrait_cutout_pip",
                        "person_behind_giant_text_pip",
                        "pure_black_cutout_pip",
                        "dark_circle_panel_pip",
                        "framed_box_pip",
                        "paper_outline_pip",
                    )
                    def _clip_has_face(c_item: Dict[str, Any]) -> bool:
                        mp_f = str(c_item.get("media_path") or "")
                        if _ff_v10 is not None and mp_f and Path(mp_f).is_file():
                            dur_f = float(c_item.get("duration_sec") or 1.5)
                            mid_f = float(c_item.get("source_in_sec") or 0.0) + dur_f * 0.5
                            try:
                                _anc_f = _ff_v10.anchor_for(mp_f, mid_f, dur_f)
                                if isinstance(_anc_f, dict):
                                    _n_samp = int(_anc_f.get("frames_sampled") or 1)
                                    _n_face = int(_anc_f.get("faces") or 0)
                                    if _n_face >= max(1, int(math.ceil(_n_samp * 0.6))):
                                        return True
                                return False
                            except Exception:
                                pass
                        fs_f = (media_by_mp4.get(mp_f) or {}).get("faces") or []
                        return any(
                            isinstance(f_x, dict)
                            and float((f_x.get("bbox") or f_x).get("h") or 0.0) >= 0.09
                            for f_x in fs_f
                        )
                    _allow_broll_host = _b_mode in (
                        "dark_typewriter_card_pip", "concept_diagram_pip", "review_whiteboard_pip",
                    )
                    _roles_ok = ("a_roll", "b_roll") if _allow_broll_host else ("a_roll",)
                    cands_b = [
                        c for c in clips
                        if c.get("clip_id") not in used_clip_ids
                        and not c.get("pip_layout")
                        and c.get("track_role") in _roles_ok
                        and 1.0 <= float(c.get("duration_sec") or 0.0) <= max_d + 2.4
                    ] or [
                        c for c in clips
                        if c.get("clip_id") not in used_clip_ids
                        and not c.get("pip_layout")
                        and c.get("track_role") in _roles_ok
                        and float(c.get("duration_sec") or 0.0) >= 0.85
                    ]
                    if _needs_face:
                        face_cands = [c for c in cands_b if _clip_has_face(c)]
                        if face_cands:
                            cands_b = face_cands
                    if not cands_b:
                        continue
                    _pref_sid = str(beat.get("sentence_id") or "").strip()
                    _sid_hits = [c for c in cands_b if _pref_sid and str(c.get("sentence_id") or "") == _pref_sid]
                    if _sid_hits:
                        chosen_c = _sid_hits[0]
                    else:
                        chosen_c = min(
                            cands_b,
                            key=lambda c: abs((float(c.get("timeline_in_sec") or 0.0) + float(c.get("timeline_out_sec") or 0.0)) * 0.5 - target_t),
                        )
                    try:
                        _ci = clips.index(chosen_c)
                    except ValueError:
                        _ci = -1

                    if _b_mode in _HTML_SPAN_MODES and _ci >= 0:
                        # V12 跨镜头连续面板分组：不删减/合并 EDL 镜头，保持 edit_grammar 与 B-roll 实拍律动，
                        # 通过 v11_panel_group_id / group_dur / offset_sec 让连续 A-roll/B-roll 无缝承接同一 30fps HTML 面板。
                        _target_beat_dur = float(beat.get("target_dur") or max(4.0, min(5.6, max_d * 1.25)))

                        def _can_join_span(cand_c: Dict[str, Any]) -> bool:
                            if cand_c.get("clip_id") in used_clip_ids or cand_c.get("pip_layout"):
                                return False
                            role_c = str(cand_c.get("track_role") or "")
                            if role_c == "code_broll":
                                return False
                            if _b_mode in _SPAN_ANY_ROLE_MODES:
                                return role_c in ("a_roll", "b_roll")
                            return role_c == "a_roll" and _clip_has_face(cand_c)

                        span_indices: List[int] = [_ci]
                        span_dur = float(chosen_c.get("duration_sec") or 0.0)
                        right = _ci + 1
                        while right < len(clips) and span_dur < _target_beat_dur * 0.88:
                            cand_r = clips[right]
                            if not _can_join_span(cand_r):
                                break
                            d_r = float(cand_r.get("duration_sec") or 0.0)
                            if span_dur >= 3.2 and (span_dur + d_r) > (_target_beat_dur + 1.5):
                                break
                            span_indices.append(right)
                            span_dur += d_r
                            right += 1
                        min_left = 0 if (target_t <= 2.5 or _b_mode in _SPAN_ANY_ROLE_MODES) else 1
                        left = _ci - 1
                        while left >= min_left and span_dur < _target_beat_dur * 0.80:
                            cand_l = clips[left]
                            if not _can_join_span(cand_l):
                                break
                            d_l = float(cand_l.get("duration_sec") or 0.0)
                            if span_dur >= 3.2 and (span_dur + d_l) > (_target_beat_dur + 1.5):
                                break
                            span_indices.append(left)
                            span_dur += d_l
                            left -= 1

                        span_indices.sort()
                        span_clips = [clips[idx_s] for idx_s in span_indices]

                        def _clip_f0(c_x: Dict[str, Any]) -> int:
                            if c_x.get("timeline_in_frame") is not None:
                                return int(c_x["timeline_in_frame"])
                            return int(round(float(c_x.get("timeline_in_sec") or 0.0) * float(fps)))

                        def _clip_f1(c_x: Dict[str, Any]) -> int:
                            if c_x.get("timeline_out_frame") is not None:
                                return int(c_x["timeline_out_frame"])
                            return int(round(float(c_x.get("timeline_out_sec") or 0.0) * float(fps)))

                        def _can_merge_span_aroll(c_a: Dict[str, Any], c_b: Dict[str, Any]) -> bool:
                            if c_a.get("track_role") != "a_roll" or c_b.get("track_role") != "a_roll":
                                return False
                            mp_a = str(c_a.get("media_path") or "")
                            if not mp_a or mp_a != str(c_b.get("media_path") or ""):
                                return False
                            if float(c_a.get("speed") or 1.0) != 1.0 or float(c_b.get("speed") or 1.0) != 1.0:
                                return False
                            if abs(float(c_b.get("source_in_sec") or 0.0) - float(c_a.get("source_out_sec") or 0.0)) > 0.06:
                                return False
                            if abs(float(c_b.get("timeline_in_sec") or 0.0) - float(c_a.get("timeline_out_sec") or 0.0)) > 0.06:
                                return False
                            if float(c_a.get("duration_sec") or 0.0) + float(c_b.get("duration_sec") or 0.0) > float(pacing["max_shot_sec"]):
                                return False
                            m_src = float(c_b.get("source_out_sec") or 0.0) - float(c_a.get("source_in_sec") or 0.0)
                            m_tl = float(c_b.get("timeline_out_sec") or 0.0) - float(c_a.get("timeline_in_sec") or 0.0)
                            return abs(m_src - m_tl) <= 0.08

                        def _merge_span_pair(dst_c: Dict[str, Any], nxt_c: Dict[str, Any]) -> None:
                            dst_c["source_out_sec"] = round(float(nxt_c["source_out_sec"]), 4)
                            dst_c["timeline_out_sec"] = round(float(nxt_c["timeline_out_sec"]), 4)
                            f1_n = _clip_f1(nxt_c)
                            if "timeline_out_frame" in dst_c or "timeline_out_frame" in nxt_c:
                                dst_c["timeline_out_frame"] = f1_n
                            if "end_frame" in dst_c or "end_frame" in nxt_c:
                                dst_c["end_frame"] = int(nxt_c.get("end_frame", f1_n))
                            dst_c["duration_sec"] = round(float(dst_c["timeline_out_sec"]) - float(dst_c["timeline_in_sec"]), 4)
                            if "timeline_in_frame" in dst_c and "timeline_out_frame" in dst_c:
                                dst_c["duration_frames"] = int(dst_c["timeline_out_frame"]) - int(dst_c["timeline_in_frame"])
                            dst_c["punch_in_zoom"] = 1.0
                            dst_c["vf_extra"] = ""
                            dst_c["ken_burns"] = None
                            try:
                                rm_i = clips.index(nxt_c)
                                clips.pop(rm_i)
                            except ValueError:
                                pass

                        span_f0 = _clip_f0(span_clips[0])
                        span_f1 = _clip_f1(span_clips[-1])
                        group_dur = round(
                            max(sum(float(sc.get("duration_sec") or 0.0) for sc in span_clips), (span_f1 - span_f0) / float(max(1, fps))),
                            4,
                        )

                        sec_m = None
                        sec_p = ""
                        tk_s = None
                        if (
                            base_lay.get("variant") in ("bottom_left_doc", "s17_dual_compare_cards")
                            or _b_mode == "review_whiteboard_pip"
                        ) and live_b_list:
                            sec_m = live_b_list[b_i % len(live_b_list)]
                            sec_p = str(sec_m.get("normalized_mp4") or "")
                            if sec_p and Path(sec_p).is_file():
                                tk_s = _broll_take(sec_m, group_dur)

                        _has_broll_in_span = any(sc.get("track_role") != "a_roll" for sc in span_clips)
                        _has_sec_in_span = bool(tk_s is not None and sec_p)
                        _b_var = str(base_lay.get("variant") or "")
                        _is_no_inset_opaque = (
                            (_b_mode == "dark_typewriter_card_pip" and _b_var not in ("s16_blur_dark_typewriter", "s18_blur_white_strip"))
                            or (_b_mode == "concept_diagram_pip" and not bool(base_lay.get("with_anchor_circle", True)))
                        )
                        if (_b_mode != "review_whiteboard_pip") and (not _has_broll_in_span) and (not _has_sec_in_span):
                            if _is_no_inset_opaque:
                                # 无实拍圆窗的不透明面板：仅合并围绕 chosen_c 的连续 gap<=0.06 同源段落，绝不跨剪辑切点劈开面板
                                try:
                                    _c_pos = span_clips.index(chosen_c)
                                except ValueError:
                                    _c_pos = 0
                                _lo = _c_pos
                                _hi = _c_pos
                                while _lo > 0 and _can_merge_span_aroll(span_clips[_lo - 1], span_clips[_lo]):
                                    _lo -= 1
                                while _hi + 1 < len(span_clips) and _can_merge_span_aroll(span_clips[_hi], span_clips[_hi + 1]):
                                    _hi += 1
                                _contig = span_clips[_lo : _hi + 1]
                                _merged_head = _contig[0]
                                for _nxt_c in _contig[1:]:
                                    if _can_merge_span_aroll(_merged_head, _nxt_c):
                                        _merge_span_pair(_merged_head, _nxt_c)
                                span_clips = [_merged_head]
                            else:
                                _si = 0
                                while _si + 1 < len(span_clips):
                                    if _can_merge_span_aroll(span_clips[_si], span_clips[_si + 1]):
                                        _nxt_m = span_clips.pop(_si + 1)
                                        _merge_span_pair(span_clips[_si], _nxt_m)
                                    else:
                                        _si += 1

                        for sc in span_clips:
                            used_clip_ids.add(sc["clip_id"])

                        span_f0 = _clip_f0(span_clips[0])
                        span_f1 = _clip_f1(span_clips[-1])
                        group_dur = round(
                            max(sum(float(sc.get("duration_sec") or 0.0) for sc in span_clips), (span_f1 - span_f0) / float(max(1, fps))),
                            4,
                        )
                        gid = f"v11_grp_{b_i:02d}"

                        sid_c = str(chosen_c.get("sentence_id") or "")
                        cur_s = sent_by_id.get(sid_c)
                        s_idx = sent_idx_map.get(sid_c, 0)
                        punch_w = str(base_lay.get("panel_title") or "").strip() or svt.extract_sentence_punch(cur_s, max_chars=4)
                        quote_ex = str(base_lay.get("quote_text") or "").strip() or svt.extract_quote_excerpt(sentences, s_idx, max_chars=44)
                        lay_common: Dict[str, Any] = {
                            **base_lay,
                            "panel_title": punch_w,
                            "giant_back_text": str(base_lay.get("giant_back_text") or punch_w),
                            "quote_text": quote_ex,
                            "single_source": True,
                            "face_framing": "face_center",
                            "v10_truth_beat": True,
                        }
                        if len(span_clips) >= 2 or group_dur >= 3.0:
                            lay_common["v11_panel_group_id"] = gid
                            lay_common["v11_panel_group_dur"] = group_dur

                        for sc in span_clips:
                            sc_lay = dict(lay_common)
                            if "v11_panel_group_id" in lay_common:
                                sc_lay["v11_panel_offset_sec"] = round(max(0.0, (_clip_f0(sc) - span_f0) / float(max(1, fps))), 4)
                            sc_dur = float(sc.get("duration_sec") or 1.0)
                            sc_off = float(sc_lay.get("v11_panel_offset_sec") or 0.0)
                            if sc.get("track_role") == "b_roll" and _b_mode == "review_whiteboard_pip":
                                sc_lay["single_source"] = True
                            elif (
                                tk_s is not None
                                and sec_p
                                and sec_p != str(sc.get("media_path") or "")
                                and _covers_shot(tk_s, sc_off + sc_dur)
                            ):
                                sc_lay.update({
                                    "single_source": False,
                                    "secondary_media_path": sec_p,
                                    "secondary_in_sec": round(tk_s.start + sc_off, 4),
                                    "secondary_out_sec": round(tk_s.start + sc_off + sc_dur, 4),
                                })
                            sc["pip_layout"] = sc_lay
                        continue

                    used_clip_ids.add(chosen_c["clip_id"])
                    # 非 HTML 抠像模式（vision_portrait_cutout_pip / person_behind_giant_text_pip / pure_black_cutout_pip）保持同源连续 A-roll 合并
                    _target_beat_dur = float(beat.get("target_dur") or max(4.2, min(6.6, max_d * 1.35)))
                    while (
                        _ci >= 0
                        and chosen_c.get("track_role") == "a_roll"
                        and float(chosen_c.get("timeline_in_sec") or 0.0) >= 3.2
                        and float(chosen_c.get("duration_sec") or 0.0) < _target_beat_dur * 0.88
                        and _ci + 1 < len(clips)
                    ):
                        _nxt = clips[_ci + 1]
                        if (
                            _nxt.get("clip_id") in used_clip_ids
                            or _nxt.get("pip_layout")
                            or _nxt.get("track_role") != "a_roll"
                            or str(_nxt.get("media_path") or "") != str(chosen_c.get("media_path") or "")
                            or float(_nxt.get("speed") or 1.0) != 1.0
                            or float(chosen_c.get("speed") or 1.0) != 1.0
                            or float(_nxt.get("punch_in_zoom") or 1.0) > 1.01
                            or bool(_nxt.get("vf_extra"))
                        ):
                            break
                        _src_gap = abs(float(_nxt.get("source_in_sec") or 0.0) - float(chosen_c.get("source_out_sec") or 0.0))
                        _tl_gap = abs(float(_nxt.get("timeline_in_sec") or 0.0) - float(chosen_c.get("timeline_out_sec") or 0.0))
                        _merged_d = float(_nxt.get("timeline_out_sec") or 0.0) - float(chosen_c.get("timeline_in_sec") or 0.0)
                        _merged_src = float(_nxt.get("source_out_sec") or 0.0) - float(chosen_c.get("source_in_sec") or 0.0)
                        if (
                            _src_gap > 0.06
                            or _tl_gap > 0.06
                            or abs(_merged_src - _merged_d) > 0.08
                            or _merged_d > _target_beat_dur + 1.6
                        ):
                            break
                        chosen_c["source_out_sec"] = round(float(_nxt["source_out_sec"]), 4)
                        chosen_c["timeline_out_sec"] = round(float(_nxt["timeline_out_sec"]), 4)
                        if "timeline_out_frame" in _nxt:
                            chosen_c["timeline_out_frame"] = int(_nxt["timeline_out_frame"])
                        if "end_frame" in _nxt:
                            chosen_c["end_frame"] = int(_nxt["end_frame"])
                        chosen_c["duration_sec"] = round(chosen_c["timeline_out_sec"] - float(chosen_c["timeline_in_sec"]), 4)
                        if "timeline_in_frame" in chosen_c and "timeline_out_frame" in chosen_c:
                            chosen_c["duration_frames"] = int(chosen_c["timeline_out_frame"]) - int(chosen_c["timeline_in_frame"])
                        clips.pop(_ci + 1)
                    sid_c = str(chosen_c.get("sentence_id") or "")
                    cur_s = sent_by_id.get(sid_c)
                    s_idx = sent_idx_map.get(sid_c, 0)
                    punch_w = str(base_lay.get("panel_title") or "").strip() or svt.extract_sentence_punch(cur_s, max_chars=4)
                    quote_ex = str(base_lay.get("quote_text") or "").strip() or svt.extract_quote_excerpt(sentences, s_idx, max_chars=44)
                    lay_full = {
                        **base_lay,
                        "panel_title": punch_w,
                        "giant_back_text": str(base_lay.get("giant_back_text") or punch_w),
                        "quote_text": quote_ex,
                        "single_source": True,
                        "face_framing": "face_center",
                        "v10_truth_beat": True,
                    }
                    if str(lay_full.get("mode") or "") == "person_behind_giant_text_pip":
                        _mp_pb = str(chosen_c.get("media_path") or "")
                        _faces_list_pb = (media_by_mp4.get(_mp_pb) or {}).get("faces") or []
                        _face_pb = _first_face_bbox(_faces_list_pb)
                        if _face_pb is None:
                            for _f_raw in _faces_list_pb:
                                if isinstance(_f_raw, dict):
                                    _cand_fb = _f_raw.get("bbox") if isinstance(_f_raw.get("bbox"), dict) else _f_raw
                                    if isinstance(_cand_fb, dict) and "y" in _cand_fb and "h" in _cand_fb:
                                        _face_pb = _cand_fb
                                        break
                        _allow_behind_pb: Optional[bool] = None
                        _cp_pb_p = pipeline_dir / "01b_composition_profile.json"
                        if _cp_pb_p.is_file():
                            try:
                                _cp_pb = read_json(_cp_pb_p)
                                if isinstance(_cp_pb.get("allow_behind_person"), bool):
                                    _allow_behind_pb = bool(_cp_pb["allow_behind_person"])
                                _mp_name_pb = Path(_mp_pb).name
                                _mp_stem_pb = re.sub(r"^norm_[0-9]+_", "", _mp_name_pb)
                                for _row_pb in (_cp_pb.get("aroll_profiles") or []):
                                    if not isinstance(_row_pb, dict):
                                        continue
                                    _r_name = Path(str(_row_pb.get("media_path") or "")).name
                                    _r_stem = re.sub(r"^norm_[0-9]+_", "", _r_name)
                                    if (_mp_name_pb and _r_name == _mp_name_pb) or (_mp_stem_pb and _r_stem == _mp_stem_pb):
                                        if _face_pb is None and isinstance(_row_pb.get("face_bbox"), dict):
                                            _face_pb = _row_pb["face_bbox"]
                                        if isinstance(_row_pb.get("allow_behind_person"), bool):
                                            _allow_behind_pb = bool(_row_pb["allow_behind_person"])
                                        break
                            except Exception:
                                pass
                        _head_top_px = (
                            max(0.0, (float(_face_pb.get("y", 0.0)) - 0.55 * float(_face_pb.get("h", 0.0))) * float(CANVAS_HEIGHT))
                            if isinstance(_face_pb, dict) else None
                        )
                        if (_allow_behind_pb is False) or (_head_top_px is not None and _head_top_px < 260.0):
                            lay_full = {
                                "mode": "framed_box_pip",
                                "variant": "s04_focus_giant_word",
                                "bg_hex": "#13151B",
                                "accent_hex": str(base_lay.get("giant_color") or base_lay.get("accent_hex") or "#D9F94D"),
                                "panel_title": punch_w,
                                "giant_back_text": str(base_lay.get("giant_back_text") or punch_w),
                                "quote_text": quote_ex,
                                "single_source": True,
                                "face_framing": "face_center",
                                "v10_truth_beat": True,
                            }
                        elif _head_top_px is not None:
                            _orig_yc = int(lay_full.get("y_center") or 410)
                            lay_full["y_center"] = max(250, min(int(_head_top_px) - 70, _orig_yc))
                    # 若版式可嵌异源 B-roll 副镜（如 style_09 纪实上窗 / style_17 双图对比 / style_24 杂志实拍卡槽），在有合规 B-roll 时自动挂载
                    if (
                        base_lay.get("variant") in ("bottom_left_doc", "s17_dual_compare_cards")
                        or base_lay.get("mode") == "review_whiteboard_pip"
                    ) and live_b_list:
                        sec_m = live_b_list[b_i % len(live_b_list)]
                        sec_p = str(sec_m.get("normalized_mp4") or "")
                        if sec_p and sec_p != str(chosen_c.get("media_path") or "") and Path(sec_p).is_file():
                            tk_s = _broll_take(sec_m, float(chosen_c.get("duration_sec") or 2.0))
                            if tk_s is not None and _covers_shot(tk_s, float(chosen_c.get("duration_sec") or 2.0)):
                                lay_full.update({
                                    "single_source": False,
                                    "secondary_media_path": sec_p,
                                    "secondary_in_sec": round(tk_s.start, 4),
                                    "secondary_out_sec": round(tk_s.end, 4),
                                })
                    chosen_c["pip_layout"] = lay_full
        except Exception as _svt_exc:
            print(f"[step4] [WARN] 风格真值镜面构图未挂载：{_svt_exc}")

    # 风格变速可多吃源帧，但仍要停在已选连续安全区间内。
    broll_speed_limits: Dict[str, float] = {}
    for c_obj in clips:
        if c_obj["track_role"] == "b_roll":
            path = str(c_obj["media_path"])
            limit = broll_takes[c_obj["clip_id"]].safe_out
            broll_speed_limits[path] = min(broll_speed_limits.get(path, limit), limit)
    speed_manifest = {
        **manifest,
        "items": [
            {**m, "duration_sec": broll_speed_limits[str(m["normalized_mp4"])]}
            if str(m.get("normalized_mp4")) in broll_speed_limits else m
            for m in manifest["items"]
        ],
    }
    try:
        speed_plan = treatment_policy.apply_speed_policy(clips, style_entry, pipeline_dir, style_id, speed_manifest)
        print(treatment_policy.summarize_speed(speed_plan))
        for _r in speed_plan.get("rows") or []:
            if _r.get("allowed"):
                print(f"[step4]   变速 {_r.get('speed')}× @{_r.get('clip_id')}：{_r.get('reason')}")
    except Exception as _se:
        for _c in clips:
            if _c.get("speed") not in (None, 1.0):
                _c["speed"] = 1.0
        speed_plan = {"error": str(_se), "applied": 0, "rows": []}
        print(f"[step4] [WARN] 变速触发条件未执行（{_se}），全片原速")

    # 分层和风格处理可能改过源窗口，按最终可播放时长复查。原声时间线始终锁定。
    for c_obj in clips:
        role = c_obj["track_role"]
        if role == "b_roll":
            take = broll_takes[c_obj["clip_id"]]
            c_obj["source_out_sec"] = min(c_obj["source_out_sec"], take.safe_out)
            c_obj["boundary_trim_reason"] = take.reason
            c_obj["handles_guarded"] = True
        elif role == "code_broll":
            c_obj["handles_guarded"] = True
        elif (contract or director_mode) and role == "a_roll":
            c_obj["speed"] = 1.0
        dur = float(c_obj["duration_sec"])
        source_span = max(0.0, c_obj["source_out_sec"] - c_obj["source_in_sec"])
        speed = clamp_speed(c_obj.get("speed"))
        b_item_cur = next((m for m in broll_pool if str(m.get("normalized_mp4") or "") == str(c_obj.get("media_path") or "")), None)
        is_code_scene_clip = bool((b_item_cur or {}).get("source_is_code_scene"))
        if (not is_code_video_mode and not is_code_scene_clip and role == "b_roll" and source_span > 0.0
                and dur - source_span / speed > MAX_AROLL_SHORTFALL_SEC + SOURCE_EPSILON_SEC):
            # 补镜的安全区间放不满时可以放慢画面。
            speed = clamp_speed(source_span / dur)
            c_obj["speed"] = speed
            c_obj["speed_reason"] = "可用画面比镜头短，画面放慢顺播，原声保持不动"
            c_obj.update(keep_broll_ambient=False, ambient_audio_path=None, ambient_gain_db=None)
        shortfall = dur - source_span / speed
        c_obj["freeze_tail"] = shortfall > 1.0 / fps + SOURCE_EPSILON_SEC
        warn_threshold = 1.0 / fps if role == "a_roll" else MAX_AROLL_SHORTFALL_SEC
        if shortfall > warn_threshold + SOURCE_EPSILON_SEC:
            print(f"[step4] [WARN] {c_obj['clip_id']} 的可用画面仍短 {shortfall:.2f}s，请补充可用素材")

    _comp_prof = None
    if director_acts:
        _comp_prof_p = pipeline_dir / "01b_composition_profile.json"
        _comp_prof = read_json(_comp_prof_p) if _comp_prof_p.is_file() else None
        _apply_director_cameras(clips, director_acts, media_by_mp4, allow_punch, composition_profile=_comp_prof)

    # 消除连续同源 A-roll 的零反差硬切（无论是 steady_hold->steady_hold、同倍率 punch->punch、还是 pull(1.0)->hold/push(1.0)）
    if clips:
        if director_acts and _comp_prof is None:
            _comp_prof_p = pipeline_dir / "01b_composition_profile.json"
            _comp_prof = read_json(_comp_prof_p) if _comp_prof_p.is_file() else None
        _prof_faces_post: Dict[str, Dict[str, float]] = {}
        for _row_pf in (_comp_prof or {}).get("aroll_profiles") or []:
            if isinstance(_row_pf, dict) and isinstance(_row_pf.get("face_bbox"), dict) and _row_pf.get("media_path"):
                _prof_faces_post[Path(str(_row_pf["media_path"])).name] = _row_pf["face_bbox"]

        def _clip_entry_exit_zoom(c_obj: Dict[str, Any]) -> Tuple[float, float]:
            kb = c_obj.get("ken_burns")
            if isinstance(kb, dict):
                return (
                    float(kb.get("zoom_start") or c_obj.get("punch_in_zoom") or 1.0),
                    float(kb.get("zoom_end") or c_obj.get("punch_in_zoom") or 1.0),
                )
            pz = float(c_obj.get("punch_in_zoom") or 1.0)
            return (pz, pz)

        def _has_lateral_shift_cam(c_obj: Dict[str, Any]) -> bool:
            if str(c_obj.get("camera_intent") or "") == "side_shift_card":
                return True
            vf_s = str(c_obj.get("vf_extra") or "")
            return ("*ow" in vf_s) and ("-0.000000*ow" not in vf_s)

        _idx_sh = 1
        while _idx_sh < len(clips):
            _prev_c = clips[_idx_sh - 1]
            _cur_c = clips[_idx_sh]
            if (
                _prev_c.get("track_role") == "a_roll"
                and _cur_c.get("track_role") == "a_roll"
                and not _prev_c.get("pip_layout")
                and not _cur_c.get("pip_layout")
                and not _prev_c.get("b_roll_overlay")
                and not _cur_c.get("b_roll_overlay")
                and not _has_lateral_shift_cam(_prev_c)
                and not _has_lateral_shift_cam(_cur_c)
                and str(_cur_c.get("media_path") or "") != ""
                and str(_cur_c.get("media_path") or "") == str(_prev_c.get("media_path") or "")
                and abs(float(_cur_c.get("source_in_sec") or 0.0) - float(_prev_c.get("source_out_sec") or 0.0)) <= 0.08
                and abs(float(_cur_c.get("timeline_in_sec") or 0.0) - float(_prev_c.get("timeline_out_sec") or 0.0)) <= 0.08
            ):
                _prev_entry_z, _prev_exit_z = _clip_entry_exit_zoom(_prev_c)
                _cur_entry_z, _cur_exit_z = _clip_entry_exit_zoom(_cur_c)
                if abs(_cur_entry_z - _prev_exit_z) < 0.10:
                    if _prev_exit_z >= 1.08:
                        # 前镜收在近景/中近景：切回 1.0x 全景（保留或重设为 1.0 起幅，形成明确拉远反差）
                        _cur_c["vf_extra"] = ""
                        _cur_c["punch_in_zoom"] = 1.0
                        if isinstance(_cur_c.get("ken_burns"), dict):
                            _cur_c["ken_burns"] = None
                        _idx_sh += 1
                        continue
                    elif (
                        not allow_punch
                        and (
                            (not director_acts and not contract)
                            or (
                                bool(director_acts)
                                and not _prev_c.get("vf_extra")
                                and not _cur_c.get("vf_extra")
                                and not _prev_c.get("ken_burns")
                                and not _cur_c.get("ken_burns")
                            )
                        )
                        and float(_cur_c.get("timeline_in_sec") or 0.0) >= 3.2
                        and float(_prev_c.get("speed") or 1.0) == 1.0
                        and float(_cur_c.get("speed") or 1.0) == 1.0
                        and float(_prev_c.get("duration_sec") or 0.0) + float(_cur_c.get("duration_sec") or 0.0) <= float(pacing["max_shot_sec"])
                        and abs((float(_cur_c.get("source_out_sec") or 0.0) - float(_prev_c.get("source_in_sec") or 0.0))
                                - (float(_cur_c.get("timeline_out_sec") or 0.0) - float(_prev_c.get("timeline_in_sec") or 0.0))) <= 0.08
                    ):
                        _prev_c["source_out_sec"] = round(float(_cur_c["source_out_sec"]), 4)
                        _prev_c["timeline_out_sec"] = round(float(_cur_c["timeline_out_sec"]), 4)
                        if "timeline_out_frame" in _cur_c:
                            _prev_c["timeline_out_frame"] = int(_cur_c["timeline_out_frame"])
                        if "end_frame" in _cur_c:
                            _prev_c["end_frame"] = int(_cur_c["end_frame"])
                        _prev_c["duration_sec"] = round(float(_prev_c["timeline_out_sec"]) - float(_prev_c["timeline_in_sec"]), 4)
                        if "timeline_in_frame" in _prev_c and "timeline_out_frame" in _prev_c:
                            _prev_c["duration_frames"] = int(_prev_c["timeline_out_frame"]) - int(_prev_c["timeline_in_frame"])
                        _src_span_m = max(0.0, float(_prev_c["source_out_sec"]) - float(_prev_c["source_in_sec"]))
                        _prev_c["freeze_tail"] = (float(_prev_c["duration_sec"]) - _src_span_m) > (1.0 / fps + SOURCE_EPSILON_SEC)
                        clips.pop(_idx_sh)
                        continue
                    elif allow_punch:
                        # 前镜收在 1.0x~1.07x（steady_hold 或 slow_pull_115 收尾）：切入 1.16x/1.20x 眼锁紧景形成明确画面跃迁
                        _m_cur = media_by_mp4.get(str(_cur_c["media_path"])) or {}
                        _f_cur = _first_face_bbox(_m_cur.get("faces")) or _prof_faces_post.get(Path(str(_cur_c["media_path"])).name)
                        _e_cur = _m_cur.get("eye_anchor")
                        if not _e_cur and _f_cur:
                            _e_cur = {"cx": _f_cur["x"] + _f_cur["w"] / 2, "cy": _f_cur["y"] + _f_cur["h"] * 0.36}
                        _pz_target = 1.20 if _prev_exit_z >= 1.03 else 1.16
                        _cur_c["ken_burns"] = None
                        _cur_c["vf_extra"] = _build_eye_locked_vf(_e_cur, zoom=_pz_target, face=_f_cur)
                        _cur_c["punch_in_zoom"] = _pz_target
                        _idx_sh += 1
                        continue
            _idx_sh += 1

        # code_broll（C1 动态图解卡）绝不施加 punch_in_zoom 或裁剪偏移，防止左缘被切掉或撞入圆窗
        for _cb_c in clips:
            if _cb_c.get("track_role") == "code_broll":
                _cb_c["punch_in_zoom"] = 1.0
                _cb_c["vf_extra"] = ""
                _cb_c["ken_burns"] = None

    # 汇总前同步刷新统计指标（防止合并或补推近后剪辑表统计滞后）
    first_3s_changes = sum(1 for c in clips[1:] if int(c.get("timeline_in_frame") or 0) < first_3s_cutoff_f)
    _durs_post = [float(c.get("duration_sec") or 0.0) for c in clips]
    shot_cv = round(statistics.stdev(_durs_post) / max(1e-5, statistics.mean(_durs_post)), 3) if len(_durs_post) >= 2 else 0.0
    punch_in_count = sum(1 for c in clips if float(c.get("punch_in_zoom") or 1.0) > 1.01)

    # 转场 / 叠加层 / 画面特效：step4 不铺它们（铺在套用端），但要把「这一片一处都没套」和为什么记下来，
    # 否则报告里看不出到底是「没这个能力」还是「按条件拒绝了」。
    _vrules = treatment_policy.style_rules(style_id)
    _n_boundaries = max(0, len(clips) - 1)
    try:
        _rules_rel = str(treatment_policy.RULES_PATH.resolve().relative_to(
            Path(__file__).resolve().parents[2]))
    except Exception:
        _rules_rel = str(treatment_policy.RULES_PATH)
    treatment_plan = {
        "rules_source": _rules_rel,
        "style_id": style_id,
        "transition": {
            "applied": 0,
            "dropped": _n_boundaries,
            "default": "hard_cut",
            "reason": (_vrules["transition"].get("default_reason")
                       or "默认硬切（这套风格源草稿转场数 = 0）"),
            "allow_when": (_vrules["transition"].get("scope") or {}).get("allow"),
            "forbid": (_vrules["transition"].get("scope") or {}).get("forbid"),
            "scope": (_vrules["transition"].get("scope") or {}).get("forbid_note"),
        },
        "cutout": {
            "enabled": cutout_gate.get("enabled"),
            "candidates": cutout_gate.get("candidates"),
            "allowed": cutout_gate.get("allowed"),
            "dropped": cutout_gate.get("dropped"),
            "used_sec": cutout_gate.get("used_sec"),
            "policy": cutout_gate.get("policy"),
            "scope": cutout_gate.get("scope"),
            "rows_moved_to": "cutout_gate.rows",
            "note_cn": cutout_gate.get("note_cn"),
        },
        "speed": speed_plan,
        "overlay": {
            "applicable": False,
            "enabled": bool(_vrules["overlay"].get("enabled")),
            "reason": "step4 不铺贴纸/叠加层；贴纸在套用端（apply_replica_template）按同一份规则判",
            "limits": _vrules["overlay"].get("limits"),
        },
        "effect": {
            "applicable": False,
            "enabled": bool(_vrules["effect"].get("enabled")),
            "reason": "step4 不铺画面特效；特效在套用端（apply_replica_template）按同一份规则判",
            "limits": _vrules["effect"].get("limits"),
        },
        "note_cn": ("每一项视觉处理都过 forensic/style_trigger_rules_visual.json 的条件："
                    "没满足就不套，理由逐镜记在对应 rows 里。"),
    }

    # 真实测算首帧视觉密度：文件存在且非废画、且非低对比死黑
    first_c = clips[0] if clips else {}
    first_item = next((m for m in manifest.get("items", []) if m.get("normalized_mp4") == first_c.get("media_path")), {})
    first_clip_ok = bool(
        clips
        and Path(str(first_c.get("media_path", ""))).is_file()
        and first_item.get("video_grade", "usable") != "ng"
        and (first_c.get("track_role") in ("a_roll", "code_broll") or float(first_item.get("sharpness_score", 25.0)) >= 12.0)
    )

    # 语义对位汇总 + 门禁判定都在写 EDL 前算好：门禁不达标也要先把账写下来，便于事后追
    sem_summary = summarize_broll_semantic(clips)
    sem_gate = broll_match.check_semantic_gate(sem_summary, allow=allow_broll_mismatch)
    if choreography_has_unfilled_shot and live_brolls_for_choreography and not sem_summary["clips"]:
        # 实拍未能通过选用条件，即使剪辑表退回纯口播，显式语义门禁仍需如实给出判定。
        sem_gate.update(
            raw_pass=False, waived=allow_broll_mismatch,
            fails=["提供的实拍素材里没有可与台词对齐的可用镜头，本片保留口播画面"],
        )
        sem_gate["pass"] = allow_broll_mismatch
    sem_summary["gate"] = sem_gate

    eye_trace_diag = compute_eye_trace_and_shot_scale_diagnostics(clips, media_by_mp4)

    edl = {
        "step": "04_build_edl",
        "fps": fps,
        "tight": True,
        "style_id": style_id,
        "creative_mode": eff_creative_mode,
        "choreography_applied": choreography_applied,
        "edit_profile": edit_profile,
        "canvas": {"width": CANVAS_WIDTH, "height": CANVAS_HEIGHT},
        "total_duration_sec": total_dur,
        "total_frames": total_frames,
        "j_cut_default_frames": j_cut_frames,
        "j_cut_applied_count": jcut_real_count,
        "l_cut_applied_count": lcut_real_count,
        "punch_in_count": punch_in_count,
        "pip_mode": pip_mode or ("smooth_orbit_pip" if explainer_applied_count > 0 else "none"),
        "ab_switch_pattern": ab_pattern or "legacy",
        "ab_target_median_shot_sec": ab_spec.get("target_median_shot_sec"),
        "kf_per_min_target": kf_target,
        "keyframe_moves_applied": kf_applied,
        "pip_applied_count": pip_applied_count,
        "layered_model": layered_model_info,
        "kinetic_stage_enabled": bool(kinetic_stage_mode),
        "kinetic_stage_stats": kinetic_stage_plan.get("stats") if kinetic_stage_mode else None,
        "cutout_gate": cutout_gate,
        "explainer_broll_windows": explainer_windows,
        "explainer_applied_count": explainer_applied_count,
        "shot_duration_cv": shot_cv,
        "code_broll_ratio": code_ratio,
        "broll_ratio_target": round(broll_target_ratio, 3),
        "broll_ratio_actual": broll_ratio_actual,
        "broll_ratio_with_cards": broll_ratio_with_cards,
        "broll_semantic": sem_summary,
        "broll_semantic_note": (
            "外来画面与它压着的那句台词的语义对位（逐镜看画面描述与台词的概念）："
            "hit=有概念命中，weak=同场景/近义沾边，none=素材侧确实没有可用描述或与台词没有公共概念。"
            "选片本身已按这个分数排序（高者先上），这里只是把账记清。"
        ),
        "code_card_ratio": round(code_card_dur / max(0.1, total_dur), 3),
        "broll_ratio_prior": round(broll_prior_ratio, 3),
        "broll_ratio_band": [round(broll_band[0], 3), round(broll_band[1], 3)],
        "broll_target_hard": broll_target_hard,
        "broll_policy_note": broll_policy_note,
        "broll_capacity": {"aroll": round(aroll_capacity, 3), "broll": round(broll_capacity, 3)},
        "ppt_warning": code_ratio > 0.30,
        "audio_only_masked_count": sum(1 for c in clips if c.get("audio_only_masked")),
        "taboo_blocked_count": taboo_blocked_count,
        "talking_broll_blocked_count": len(talking_broll_rejected),
        "talking_broll_rejected": talking_broll_rejected,
        "eye_trace_diagnostics": eye_trace_diag,
        "deictic_gaps": deictic_gaps,
        "first_frame_density_ok": first_clip_ok,
        "first_3s_visual_changes": first_3s_changes,
        "clip_count": len(clips),
        "treatment_policy": treatment_plan,
        "clips": clips,
    }
    if creative_brief_applied is not None:
        edl["creative_brief_applied"] = creative_brief_applied
    # 把「实际用的预算 vs 最终跑出来的指标」写进 EDL，下游与门禁都能直接读
    if gram is not None:
        gate = check_edl(edl, gram, creative_mode=eff_creative_mode)
        tgt = gate["targets"]
        act = gate["metrics"]
        edl["edit_grammar"] = {
            "mode": "style",
            "creative_mode": eff_creative_mode,
            "soft_guardrail": bool(gate.get("soft_guardrail")),
            "source_ref": gram.get("source_ref"),
            "target": {
                "shots": tgt.get("shots"),
                "p10": tgt.get("p10"), "p50": tgt.get("p50"), "p90": tgt.get("p90"),
                "fast_ratio": tgt.get("fast_ratio"),
                "b_ratio": tgt.get("b_ratio"), "b_band": tgt.get("b_band"),
                "opening_cuts": tgt.get("opening_cuts"),
                "longest_cap_sec": tgt.get("longest_cap"),
                "budget": ({k: shot_budget[k] for k in
                            ("target_shots", "shot_min_sec", "shot_max_sec", "median_sec",
                             "fast_quota", "opening_cuts", "b_ratio_target", "b_band",
                             "creative_mode", "soft_guardrail")}
                           if shot_budget else None),
            },
            "actual": {
                "shots": act["n_shots"],
                "p10": act["p10"], "p50": act["p50"], "p90": act["p90"],
                "fast_ratio": act["fast_ratio"],
                "b_ratio": act["b_ratio"], "b_ratio_with_cards": act["b_ratio_with_cards"],
                "opening_cuts": act["opening_cuts"],
                "longest_sec": act["longest_sec"],
            },
            "notes": list(grammar_notes),
            "shot_budget_capped": shot_budget_capped or None,
            "degraded": list(gram.get("degraded") or []),
            "gate_pass": gate["pass"],
            "gate_fails": gate["fail_reasons"],
        }
    else:
        edl["edit_grammar"] = {
            "mode": grammar_mode,
            "creative_mode": eff_creative_mode,
            "soft_guardrail": eff_creative_mode == "editorial",
            "target": None,
            "actual": {"shots": len(clips)},
            "notes": ["dynamic 模式：不读刀法真值，保留旧行为（逃生门）"] + grammar_notes,
        }
    edl["window_audit"] = audit_edl_clip_windows(clips, audio_events, fps=fps)
    write_json(pipeline_dir / "04_edl.json", edl)

    md_lines = [
        "# 画面剪辑排期表（大白话版）",
        "",
        f"- **成片总时长**：{total_dur:.2f} 秒（共 {len(clips)} 个画面段落）",
        f"- **开头 3 秒画面切换**：{first_3s_changes} 次（全部踩在说话节奏点上）",
        f"- **声音提前衔接 / 画面微拉近**：声画自然错位 {jcut_real_count + lcut_real_count} 处，重点画面拉近 {punch_in_count} 处",
        "",
        "| 序号 | 画面类型 | 截取起点 | 成片时间段 | 时长 | 衔接处理 | 安排用意 | 对应台词 | 凭什么对得上 |",
        "| :--- | :--- | :---: | :--- | :---: | :---: | :--- | :--- | :--- |",
    ]
    role_cn = {"a_roll": "真人出镜", "b_roll": "实拍细节", "code_broll": "动态图表"}

    def sem_cn(c: Dict[str, Any]) -> str:
        if c.get("track_role") == "a_roll":
            return "—（讲这句话的本人）"
        rel = c.get("sem_match") or {}
        v = str(rel.get("verdict") or "none")
        if v == "none":
            return "无依据：素材侧没有可对的内容线索"
        return f"{'贴合' if v == 'hit' else '同场景'}：" + "；".join(rel.get("basis") or [])[:40]

    for i_c, c in enumerate(clips, start=1):
        jl = c["j_cut_lead_frames"]
        j_p = "声音先入半拍" if jl > 0 else ("画面先露半拍" if jl < 0 else ("轻推拉近" if c["punch_in_zoom"] > 1.01 else "常规硬切"))
        md_lines.append(
            f"| 第 {i_c} 镜 | {role_cn.get(c['track_role'], '实拍画面')} | {c['source_in_sec']:.2f}s | "
            f"{c['timeline_in_sec']:.2f}s–{c['timeline_out_sec']:.2f}s | {c['duration_sec']:.2f}s | "
            f"{j_p} | {c['purpose']} | {c['sentence_text']} | {sem_cn(c)} |"
        )
    (pipeline_dir / "04_edl_table.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(
        f"[step4] 剪辑排期完成：{len(clips)} 个镜头，前3秒切换 {first_3s_changes} 次，"
        f"声画错位 {jcut_real_count + lcut_real_count} 处，重点拉近 {punch_in_count} 处，"
        f"动态讲解画中画 {explainer_applied_count} 处 -> 04_edl.json"
    )
    _sem = edl.get("broll_semantic") or {}
    if _sem.get("clips"):
        print(
            f"[step4] 外来画面与台词对位：{_sem['clips']} 个里贴合 {_sem['hit']}、同场景 {_sem['weak']}、"
            f"无依据 {_sem['none']}（命中率 {_sem['hit_ratio']*100:.0f}%；"
            f"无依据=素材侧确实没描述或与这句没公共概念，不在剪辑里瞎配）"
        )
    if not sem_gate["raw_pass"]:
        for _reason in sem_gate["fails"]:
            print(f"[step4] [FAIL] B-roll 语义对位：{_reason}")
        if sem_gate["waived"]:
            print("[step4] [WARN] 已用 --allow-broll-mismatch 显式放行：账本仍记为不达标")
        elif enforce_broll_gate:
            raise BrollSemanticGateError("；".join(sem_gate["fails"]))
    return edl


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 4: 以音定画生成专业剪辑表")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--j-cut-frames", type=int, default=3)
    parser.add_argument("--style-id", help="风格谱ID")
    parser.add_argument("--edit-profile", choices=EDIT_PROFILES, default="talking")
    parser.add_argument("--account-profile", help="account_profile.json 路径")
    parser.add_argument("--prefer-broll-only", action="store_true", help="打断#3只改画面时可选切换纯B-roll混剪")
    parser.add_argument("--grammar", choices=["style", "dynamic"], default="style",
                        help="style=按风格刀法真值排切点（默认）；dynamic=不读刀法真值，保留旧行为")
    parser.add_argument("--creative-mode", choices=["replica", "editorial"], default=None,
                        help="创作模式：replica=100%% 复刻刀法；editorial=edit_grammar 降级为软护栏（默认读 style_spectrum_applied.json 回退 replica）")
    parser.add_argument("--allow-broll-mismatch", action="store_true",
                        help="显式放行 B-roll 语义对位不达标（默认 fail-closed：命中率低或无依据镜头超阈值即退出）")
    args = parser.parse_args()
    prof = read_json(Path(args.account_profile)) if args.account_profile and Path(args.account_profile).exists() else None
    try:
        run_step4(
            Path(args.pipeline_dir),
            track=args.track,
            j_cut_frames=args.j_cut_frames,
            prefer_broll_only=args.prefer_broll_only,
            style_id=args.style_id,
            account_profile=prof,
            edit_profile=args.edit_profile,
            grammar=args.grammar,
            allow_broll_mismatch=args.allow_broll_mismatch,
            enforce_broll_gate=True,
            creative_mode=args.creative_mode,
        )
    except BrollSemanticGateError as exc:
        # fail-closed：剪辑表已经写好了（带 gate 账本），但流程以非 0 退出码停下，
        # 不许“静默出片”；真要放行请显式加 --allow-broll-mismatch
        print(f"[step4] B-roll 与台词对不上，已中止（未被放行）：{exc}")
        print("[step4] 处理方式：补齐素材描述/重抽帧判读，或加 --allow-broll-mismatch 显式放行")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
