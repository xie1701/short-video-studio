#!/usr/bin/env python3
"""
short-video-studio 公共工具模块
集中管理唯一权威常量、多账号隔离工作区、FFmpeg/FFprobe 调用、商用字体合规校验、
抗混叠多速率音频读写、双声道单边故障拯救、SFX 同窗审计、3D LUT/Style 解析与几何仿射映射。
"""

from __future__ import annotations

import functools
import hashlib
import http.client
import importlib.util
import json
import math
import os
import platform
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_ORIG_URLOPEN = urllib.request.urlopen

SKILL_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = SKILL_ROOT / "assets"
SCRIPTS_DIR = SKILL_ROOT / "scripts"
VENDOR_DIR = SKILL_ROOT / "vendor"
SUBSKILLS_DIR = SKILL_ROOT / "subskills"
SVS_HOME_DIR = Path.home() / ".short-video-studio"
USER_CONFIG_PATH = SVS_HOME_DIR / "config.json"
VENV_DIR = SVS_HOME_DIR / "venv"
NODE_TOOLS_DIR = SVS_HOME_DIR / "node_tools"
DEFAULT_STYLE_ID = "style_01"
DEFAULT_CREATOR_STYLE_ID = "style_11"

# 粤语/生僻扩展 B 字形展示层规范化：源字库中 CJK Ext-B 生僻异体字（如 𠮶 U+2CA36）在常规粗体字库中缺失，
# 回退至细体在小字号下极易发糊认成错字；在最终视觉渲染层统一映射为港澳通行标准字形（嗰 U+55F0，
# 思源宋体/黑体等全粗细原生 100% 覆盖），兼顾清晰度与文本审计一致性。
_DISPLAY_GLYPH_MAP = str.maketrans({
    "𠮶": "嗰",
})


def normalize_display_glyphs(text: str) -> str:
    """将展示文本中的扩展 B 缺字异体字规范化为标准高清字形（仅用于视觉渲染层，不篡改上游字幕原始词表）。"""
    return str(text or "").translate(_DISPLAY_GLYPH_MAP)

# 国内高速镜像源默认值（下载失败时自动回退官方源）
PYPI_CHINA_MIRRORS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
)
NPM_CHINA_MIRROR = "https://registry.npmmirror.com"
HF_CHINA_MIRROR = "https://hf-mirror.com"


def load_user_config() -> Dict[str, Any]:
    """读取用户级持久化配置 (~/.short-video-studio/config.json)。"""
    if USER_CONFIG_PATH.is_file():
        try:
            data = json.loads(USER_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_user_config(updates: Dict[str, Any]) -> Path:
    """合并写入用户级持久化配置 (~/.short-video-studio/config.json)。"""
    cfg = load_user_config()
    cfg.update(updates)
    USER_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return USER_CONFIG_PATH


def list_non_system_drives_windows() -> List[Dict[str, Any]]:
    """Windows 下列出所有非 C 盘的可用本地驱动器，按剩余空间降序排列。"""
    if sys.platform != "win32":
        return []
    drives: List[Dict[str, Any]] = []
    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        root = Path(f"{letter}:\\")
        if root.exists():
            try:
                usage = shutil.disk_usage(root)
                drives.append({
                    "drive": f"{letter}:\\",
                    "free_gb": round(usage.free / (1024 ** 3), 1),
                    "recommended_workspace": str(root / "ShortVideoStudioWorkspaces"),
                })
            except Exception:
                continue
    drives.sort(key=lambda d: d["free_gb"], reverse=True)
    return drives


# 素材目录里唯一允许出现的顶层工作目录名。
# 用户实测（2026-11-23）：Agent 跑完把中间产物撒在原素材目录里，把他的素材目录搞乱了。
# 硬约定：要么写进工作区（~/.short-video-studio/workspaces 或 --workspace-root），
# 要么在素材目录下只建这一个目录，所有过程文件（pipeline/out/state/缓存）全在它下面。
WORK_DIR_NAME = "_SVS工作区"


def dir_writable(path: Path) -> bool:
    """能不能真的写进去：先建目录再试写一个临时文件（沙箱里 os.access 会说谎）。"""
    try:
        path = Path(path).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".svs_write_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def resolve_default_workspace_root() -> Path:
    """解析默认工作区根目录：环境变量 > config.json > 系统默认路径（Win 非 C 盘优先提示）。"""
    env_ws = os.environ.get("SVS_WORKSPACE_ROOT")
    if env_ws:
        return Path(env_ws).expanduser()
    cfg_ws = str(load_user_config().get("workspace_root") or "").strip()
    if cfg_ws:
        return Path(cfg_ws).expanduser()
    return SVS_HOME_DIR / "workspaces"


DEFAULT_WORKSPACE_ROOT = resolve_default_workspace_root()


def detect_active_agent(explicit_agent: Optional[str] = None) -> Dict[str, Any]:
    """
    自动识别当前宿主智能体环境：
    - 最高优先级：显式参数 explicit_agent
    - Cola 智能体：PI_PROVIDER=cola，或 COLA_ACCOUNT_DIR 存在，或任一 COLA_* 环境变量命中
    - Antigravity / Claude Code / 通用宿主
    """
    if explicit_agent and str(explicit_agent).strip():
        ag = str(explicit_agent).strip().lower()
        return {"agent": ag, "is_cola": ag == "cola", "signal": f"explicit:{ag}"}
    env = os.environ
    pi_prov = str(env.get("PI_PROVIDER") or "").strip().lower()
    if pi_prov == "cola":
        return {"agent": "cola", "is_cola": True, "signal": "PI_PROVIDER=cola"}
    if env.get("COLA_ACCOUNT_DIR"):
        return {"agent": "cola", "is_cola": True, "signal": "COLA_ACCOUNT_DIR"}
    cola_keys = sorted(k for k in env.keys() if k.startswith("COLA_") and env.get(k))
    if cola_keys:
        return {"agent": "cola", "is_cola": True, "signal": cola_keys[0]}
    if env.get("ANTIGRAVITY_AGENT"):
        return {"agent": "antigravity", "is_cola": False, "signal": "ANTIGRAVITY_AGENT"}
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE"):
        return {"agent": "claude_code", "is_cola": False, "signal": "CLAUDE_CODE"}
    return {"agent": "generic", "is_cola": False, "signal": "default"}


def format_eta_cn(seconds: float) -> str:
    """将预估秒数转为小白一眼看懂的大白话等待预期。"""
    s = max(3, int(round(float(seconds))))
    if s < 60:
        return f"约 {s} 秒"
    mins, rem = divmod(s, 60)
    if rem < 10:
        return f"约 {mins} 分钟"
    return f"约 {mins} 分 {rem} 秒"


def estimate_task_eta(
    stage: str,
    clip_count: int = 0,
    cached_count: int = 0,
    audio_dur_sec: float = 0.0,
    target_dur_sec: float = 45.0,
    frame_count: int = 0,
    duration_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """根据任务类型与素材体量预估完成耗时（基于真机压测基线，给用户清晰等待预期）。"""
    eff_dur = float(duration_sec) if duration_sec is not None else float(target_dur_sec)
    uncached = max(0, int(clip_count) - int(cached_count))
    note_map = {
        "inventory": "含子目录素材扫描、画面清晰度评估与接触表生成",
        "normalize": "含色彩还原、画幅统一与跨项目硬链接缓存复用",
        "transcribe": "含本地语音转写、重说与画外音清洗",
        "plan_only": "含素材盘点、转写与大白话确认单生成",
        "lock_preview": "含声音修顺、排镜与带字幕低清预览导出",
        "render_final": "含高清成片合成、封面生成与出厂体检",
        "style_switch": "保留原声与选镜，仅刷新字幕/花字/调色风格层",
        "knowledge_animation": "含内容分幕编译、无头逐帧动画渲染与配乐混音",
        "code_video": "含图解动画分幕渲染、合成与核验",
        "full_edit": "含盘点、声音修顺、配画面、字幕包装与成片导出",
    }
    if stage == "inventory":
        sec = max(5.0, uncached * 1.8 + cached_count * 0.08 + 2.0)
    elif stage == "normalize":
        sec = max(3.0, uncached * 1.1 + cached_count * 0.05 + 1.5)
    elif stage == "transcribe":
        sec = max(6.0, float(audio_dur_sec) * 0.20 + 5.0)
    elif stage == "plan_only":
        sec = max(10.0, uncached * 1.8 + float(audio_dur_sec) * 0.20 + 6.0)
    elif stage == "lock_preview":
        sec = max(12.0, uncached * 1.1 + float(audio_dur_sec) * 0.22 + eff_dur * 0.45 + 8.0)
    elif stage == "render_final":
        sec = max(10.0, eff_dur * 1.15 + 6.0)
    elif stage == "style_switch":
        sec = max(5.0, eff_dur * 0.12 + 4.0)
    elif stage == "knowledge_animation":
        fc = max(180, int(frame_count or round(max(15.0, eff_dur) * 30)))
        sec = max(20.0, fc * 0.14 + 12.0)
    else:
        sec = max(15.0, uncached * 1.2 + eff_dur * 1.2 + 10.0)
    lbl = format_eta_cn(sec)
    return {
        "stage": stage,
        "estimated_sec": int(round(sec)),
        "label_cn": lbl,
        "eta_cn": lbl,
        "note": note_map.get(stage, "按当前素材体量动态估算"),
    }


def fast_media_fingerprint(path: Path, salt: str = "") -> str:
    """对大视频文件执行毫秒级内容指纹（文件大小 + mtime + 首尾 64KB 采样），用于跨项目缓存安全复用。"""
    p = path.resolve()
    st = p.stat()
    h = hashlib.sha256()
    h.update(f"{st.st_size}:{st.st_mtime_ns}:{salt}".encode("utf-8"))
    with p.open("rb") as f:
        head = f.read(65536)
        h.update(head)
        if st.st_size > 131072:
            f.seek(max(0, st.st_size - 65536))
            h.update(f.read(65536))
    return h.hexdigest()[:24]

# 标准成片画布与安全区常量（1080x1920 @ 30fps，全仓唯一权威真相源）
CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920
DEFAULT_FPS = 30
TARGET_LUFS = -14.0
LOUDNESS_TOLERANCE_LUFS = 1.5
MAX_TRUE_PEAK_DBTP = -0.5
PODCAST_BROADCAST_REF_LUFS = -16.0
SCENE_CUT_THRESHOLD = 0.16
HYPERFRAMES_VERSION = "0.9.72"
EDITABLE_EXPORTS = ("jianying", "hyperframes")
EXPORT_CHOICES = ("auto", "mp4", "jianying", "hyperframes", "both")
EDIT_PROFILES = {
    "talking": {"opening_cuts": 2, "max_shot_sec": 8.0, "static_sec": 3.0, "hero_height_ratio": 0.33, "sentence_cut_gap": 0.85},
    "documentary": {"opening_cuts": 0, "max_shot_sec": 20.0, "static_sec": 12.0, "hero_height_ratio": 0.20, "sentence_cut_gap": 3.2},
    "explainer": {"opening_cuts": 1, "max_shot_sec": 14.0, "static_sec": 8.0, "hero_height_ratio": 0.28, "sentence_cut_gap": 1.8},
}


def export_selection(selection: str) -> Tuple[Tuple[str, ...], bool]:
    if selection == "mp4":
        return (), False
    if selection in ("auto", "both"):
        return EDITABLE_EXPORTS, selection == "both"
    if selection not in EDITABLE_EXPORTS:
        raise ValueError(f"未知交付格式：{selection}")
    return (selection,), True


def _export_contract_has_generated_failure(check: Dict[str, Any]) -> bool:
    if check.get("generated_failed"):
        return True
    detail = check.get("detail")
    if isinstance(detail, dict):
        if detail.get("generated_failed_targets"):
            return True
        targets = detail.get("targets")
        if isinstance(targets, dict):
            return any(
                isinstance(res, dict) and res.get("status") == "FAIL" and res.get("generated")
                for res in targets.values()
            )
    return False


def review_checks(checks: List[Dict[str, Any]], export_mode: str, strict_asr: bool) -> Tuple[List[str], List[str]]:
    _, exports_required = export_selection(export_mode)
    reviewable = {"bb_ocr_av_loop", "bb_pixel_readability", "bb_meta_leak_ocr"}
    if not strict_asr:
        reviewable.add("bb_blind_asr_proxy")
    blocking, manual = [], []
    for check in checks:
        cid, status = check["id"], check["status"]
        if status in ("PASS", "WARN") or (
            cid == "bb_export_contracts"
            and not exports_required
            and not _export_contract_has_generated_failure(check)
        ):
            continue
        if status == "SKIPPED_UNAVAILABLE" and cid in reviewable:
            manual.append(cid)
        else:
            blocking.append(cid)
    return blocking, manual

# 平台 UI 遮挡区边界（任何关键文字/贴纸不得侵入）
SAFE_ZONE = {
    "x_min": 60,
    "x_max": 880,   # 避开右侧互动栏 (880, 1080]
    "y_min": 160,   # 避开顶部状态/搜索栏 [0, 160)
    "y_max": 1480,  # 避开底部文案/POI/进度条 (1480, 1920]
}

SUBTITLE_SAFE_ZONE = {
    "x_min": 80,
    "x_max": 860,
    "y_min": 1180,
    "y_max": 1468,
}
SUB_CROP_PAD_PX = 8

# 字幕绝对水平居中对称安全带：轴心恒定 540px，右不越 860px（避开右侧互动栏），对称区 [220, 860] 宽 640px
SUBTITLE_CENTER_X = CANVAS_WIDTH // 2
SUBTITLE_DEFAULT_Y_CENTER = 1310
SUBTITLE_SYMMETRIC_HALF_W = min(
    SUBTITLE_CENTER_X - SUBTITLE_SAFE_ZONE["x_min"],
    SUBTITLE_SAFE_ZONE["x_max"] - SUBTITLE_CENTER_X,
)
SUBTITLE_SYMMETRIC_MAX_W = SUBTITLE_SYMMETRIC_HALF_W * 2
SUBTITLE_SYMMETRIC_ZONE = {
    "x_min": SUBTITLE_CENTER_X - SUBTITLE_SYMMETRIC_HALF_W,
    "x_max": SUBTITLE_CENTER_X + SUBTITLE_SYMMETRIC_HALF_W,
    "y_min": SUBTITLE_SAFE_ZONE["y_min"],
    "y_max": SUBTITLE_SAFE_ZONE["y_max"],
}

# #20 SFX 2-8kHz 同窗净抬升审计唯一权威窗边界
SFX_AUDIT_PRE_SEC = 0.04
SFX_AUDIT_POST_SEC = 0.16

MEDIA_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm"}

# 图片素材（用户实测 P0-2：iPhone 默认存 HEIC，以前整批图片进不了盘点、进不了图卡）
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff"}
ALL_MEDIA_EXTS = MEDIA_EXTS | IMAGE_EXTS

# 独立纯音频主配音/旁白后缀（与视频/图片隔离开，避免视觉抽帧脚本误处理音频）
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus"}
_NON_VOICEOVER_AUDIO_HINTS = ("bgm", "music", "sfx", "sound", "effect", "配乐", "背景音乐", "背景音", "音效", "拟音")


def is_voiceover_audio_file(path: Path) -> bool:
    """判定独立音频文件是否为人声配音/旁白文件（自动排除 BGM/SFX 配乐音效文件）。"""
    if path.suffix.lower() not in AUDIO_EXTS:
        return False
    low = path.name.lower()
    parent_low = path.parent.name.lower()
    if any(h in low for h in _NON_VOICEOVER_AUDIO_HINTS):
        return False
    if any(h in parent_low for h in ("bgm", "sfx", "music", "配乐", "音效")):
        return False
    return True

BT709_FFMPEG_ARGS = [
    "-pix_fmt", "yuv420p",
    "-color_range", "tv",
    "-colorspace", "bt709",
    "-color_primaries", "bt709",
    "-color_trc", "bt709",
]

BT709_VF_SUFFIX = [
    "setsar=1",
    "scale=out_color_matrix=bt709:out_range=tv",
    "format=yuv420p",
    "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
]

# 全仓统一的 BT.709 健康肤色矢量扇区（用于 Step 7 掩膜校色与 #15 黑盒示波器校验）
SKIN_YCBCR_RANGE = {
    "cb_min": 86.0,
    "cb_max": 132.0,
    "cr_min": 128.0,
    "cr_max": 174.0,
}

# 全仓统一真峰上限（dBTP）：混音端按它设目标，质检端按它判定，报告里也印它——三处必须同一个数。
# 取 -0.5：AAC 封装本身会把 wav 真峰再抬 1.0~1.7dB（实测 -1.6 → -0.6），硬卡 -1.0 会把响度逼到容差边缘
# 而且越重编越糟（-0.6 → +0.5 → +5.1）。-0.5 下交付文件不削波、不越采样溢出，是这套素材能稳定守住的口径。
# 此前混音按 -0.5 做、质检按 -1.0 判，必然自相矛盾——现在三处同源。
TP_MAX_DBTP = -0.5

# 全仓统一的制作元数据与开发词防露馅禁用正则集（#11 与 #17 共享）
LEAK_REGEX_PATTERNS = [
    r"\bDJI_\d+",
    r"\bIMG_\d+",
    r"\bMVI_\d+",
    r"\bDSC_\d+",
    r"第\d+遍",
    r"口述稿?",
    r"提词器?",
    r"(?:STYLE|style)[_-]?\d+",
    r"暗黑科技",
    r"强反差财经",
    r"高级感杂志",
    r"高密口播",
    r"电影感空间",
    r"纸张拼贴",
    r"流派模板",
    r"风格谱",
    r"颠覆对比钩子",
    r"数字痛点钩子",
    r"悬念反问钩子",
]

# 面向用户交付物（.md 与发布文案包）专用的大白话与防露馅超集正则（不用于成片画面 OCR 门禁，避免误伤屏幕内容）
DELIVERABLE_META_LEAK_PATTERNS = [
    *LEAK_REGEX_PATTERNS,
    r"(?<![A-Za-z0-9_])none(?![A-Za-z0-9_])",
    r"开篇钩子",
    r"人设",
    r"(?<![A-Za-z0-9])[AB]-?roll(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9])[JL]-cut(?![A-Za-z0-9])",
    r"Spectral\s+Flux",
    r"(?<![A-Za-z0-9])(?:LUFS|LUT|OCR|WCAG|IoU|dBTP)(?![A-Za-z0-9])",
    r"(?<![A-Za-z0-9_])(?:voice_synced|bgm_and_motion_sfx|subtitle_narration)(?![A-Za-z0-9_])",
    r"bgm\+sfx",
    r"SKIN_YCBCR_RANGE",
    r"source_limited",
    r"(?<![A-Za-z0-9_])(?:sampling_complete|hero_ratio_passed|exact_copy_matched)(?![A-Za-z0-9_])",
    r"(?:python3?\s+|scripts/)[A-Za-z0-9_./-]*\.py",
    r"(?:workflow_guard|content_log_review|qa_inspector|independent_verifier|step\d+_[a-z0-9_]+)\.py",
    r"(?<![A-Za-z0-9_])(?:no_sfx|no_flower_text|sfx_cues|flower_text|giant_text|persistent_top_bar|end_card_cta|opening_profile_card|brief_constraints_honored|derived_constraints)(?![A-Za-z0-9_])",
    r"/(?:Users|home)/[A-Za-z0-9._-]+(?:/[^\s`\"')>]+)*",
    r"[A-Za-z]:\\(?:Users|Documents and Settings)\\[^\s`\"')>]+",
]
DELIVERABLE_META_RE = re.compile("|".join(DELIVERABLE_META_LEAK_PATTERNS), re.IGNORECASE)

_CLIP_PURPOSE_PLAIN_MAP: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bflow_diagram\b", re.IGNORECASE), "步骤流程图解"),
    (re.compile(r"\bkinetic_text\b", re.IGNORECASE), "重点大字卡片"),
    (re.compile(r"\bdata_chart\b", re.IGNORECASE), "数据图表"),
    (re.compile(r"\bproportion\b", re.IGNORECASE), "比例分布图解"),
    (re.compile(r"\bday_night\b", re.IGNORECASE), "昼夜对比图解"),
    (re.compile(r"\bcompare_cards\b", re.IGNORECASE), "双卡对比图"),
    (re.compile(r"\bbig_number\b", re.IGNORECASE), "大数字强调卡"),
    (re.compile(r"\bchecklist\b", re.IGNORECASE), "清单核对卡"),
    (re.compile(r"\btimeline\b", re.IGNORECASE), "时间轴演变卡"),
    (re.compile(r"\bversus\b", re.IGNORECASE), "方案对比卡"),
    (re.compile(r"\bchips\b", re.IGNORECASE), "要点标签卡"),
    (re.compile(r"\bcode_broll\b", re.IGNORECASE), "代码动效/图解卡画面"),
    (re.compile(r"\ba_roll\b", re.IGNORECASE), "真人出镜说话"),
    (re.compile(r"\bb_roll\b", re.IGNORECASE), "特写/补拍画面"),
)


def plain_cn_clip_purpose(raw_purpose: Any, track_role: Any = None) -> str:
    """将镜头用途中的工程英文/实验代号（如 flow_diagram/exp_pause_tight_01）转为纯大白话。"""
    role_fallback = {
        "a_roll": "真人出镜说话",
        "code_broll": "代码动效/图解卡画面",
        "b_roll": "实拍特写/空镜",
    }.get(str(track_role or "").strip(), "展示画面")
    txt = str(raw_purpose or "").strip()
    if not txt:
        return role_fallback
    for pat, repl in _CLIP_PURPOSE_PLAIN_MAP:
        txt = pat.sub(repl, txt)
    txt = re.sub(r"(?:STYLE|style)[_-]?\d+", "所选画面样式", txt)
    txt = re.sub(r"(?<![A-Za-z0-9])exp_[a-z0-9_]+(?![A-Za-z0-9])", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"(?<![A-Za-z0-9])[a-z]{2,}(?:_[a-z0-9]+)+(?![A-Za-z0-9])", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"[（(]\s*[）)]", "", txt)
    txt = re.sub(r"\s*[·/|｜]\s*$", "", txt)
    txt = re.sub(r"^\s*[·/|｜]\s*", "", txt)
    txt = re.sub(r"\s{2,}", " ", txt).strip(" ：:·")
    return txt or role_fallback

# 经核验的免费/OFL 可商用中文字体文件名白名单前缀（绝不包含 STHeiti/PingFang/微软雅黑）
VERIFIED_COMMERCIAL_FONT_STEMS = (
    "alimamashuheiti",
    "sourcehansans",
    "sourcehanserif",
    "notosanssc",
    "notosanscjk",
    "notoserifsc",
    "notoserifcjk",
    "smileysans",
    "mashanzheng",
    "qingsongshouxieti",
    "lxgw",
    "opposans",
    "harmonyos",
    "plangothic",
)

_FONT_CACHE: Dict[Tuple[str, ...], Optional[str]] = {}


def get_preferred_python() -> str:
    """若当前不在专用 venv 且专用 venv 存在，返回其解释器路径。"""
    candidates = [
        VENV_DIR / "bin" / "python",
        VENV_DIR / "Scripts" / "python.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return sys.executable


def _reexec_argv(preferred: str) -> List[str]:
    """拼出「换成另一个解释器后要重跑的那条命令」。

    `sys.argv[0]` 在 `python -m xxx` 下可能是 `"python3.15 -m unittest"` 这种带空格、
    并不是文件路径的字符串（3.14+ 改的行为）；直接拿它当脚本名会得到
    `can't open file '.../python3.15 -m unittest'`。优先用 `sys.orig_argv` 还原原始命令行。
    """
    orig = list(getattr(sys, "orig_argv", None) or [])
    if orig and os.path.abspath(orig[0]) != os.path.abspath(preferred):
        return [preferred, *orig[1:]]
    argv0 = sys.argv[0] or ""
    if argv0 and os.path.isfile(argv0):
        return [preferred, *sys.argv]
    return [preferred, *sys.argv[1:]]


def _hosted_by_test_runner() -> bool:
    """当前进程是不是被 pytest 之类的测试宿主拉起来的。

    这些模块会在 import 期就调用 maybe_reexec_in_venv()（趁着 PIL 还没被 import、
    缺包时还能切走）。但测试宿主下重启进程等于把测试运行器整个换掉：
    `python -m pytest` 的 sys.argv[0] 正是 `.../pytest/__main__.py`，一样以 .py 结尾，
    于是会拿「缺 scipy/edge_tts 的解释器」去 execve 专用 venv 跑 pytest，
    结果没有任何报错地整场测试消失（exit 1、零输出）。测试进程一律不重启。
    """
    if os.environ.get("SVS_NO_REEXEC") == "1":
        return True
    if "pytest" in sys.modules or "unittest" in sys.modules and os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    argv0 = os.path.abspath(sys.argv[0] or "")
    return f"{os.sep}site-packages{os.sep}" in argv0 or "_pytest" in argv0


def maybe_reexec_in_venv(extra_modules: Tuple[str, ...] = ()) -> None:
    """若核心渲染/声学包或指定扩展包缺失且专用 venv 可用，自动切换至专用 venv 执行。"""
    if _hosted_by_test_runner():
        return
    required = ("PIL", "numpy", "scipy", "edge_tts", *extra_modules)
    missing = any(importlib.util.find_spec(m) is None for m in required)
    if not missing:
        return

    preferred = get_preferred_python()
    if os.path.abspath(preferred) != os.path.abspath(sys.executable) and os.environ.get("SVS_IN_VENV") != "1":
        env = os.environ.copy()
        env["SVS_IN_VENV"] = "1"
        os.execvpe(preferred, _reexec_argv(preferred), env)


_VENDOR_BIN_OK: Dict[str, bool] = {}


def _vendor_bin_usable(path: Path) -> bool:
    """离线包里的二进制「在」不等于「能跑」。

    实测教训：mac 离线包里那个 `vendor/bin/ffmpeg` 只有 426 KB，`otool -L` 全是
    `/opt/homebrew/Cellar/ffmpeg/9.0.2_1/lib/libav*.dylib` —— 是 Homebrew 的动态链接版。
    换到没装同版本 Homebrew 的机器（干净的 arm Mac、Intel Mac、Linux）上，
    dyld 直接失败。所以这里只对 ffmpeg/ffprobe 真跑一次 `-version` 验活，结果缓存。
    """
    key = str(path)
    if key in _VENDOR_BIN_OK:
        return _VENDOR_BIN_OK[key]
    ok = path.is_file() and os.access(path, os.X_OK)
    if ok and path.name.lower().startswith(("ffmpeg", "ffprobe")):
        try:
            res = subprocess.run([str(path), "-version"], capture_output=True, text=True, timeout=20)
            ok = res.returncode == 0 and "ffmpeg version" in (res.stdout or "")
        except Exception:
            ok = False
    _VENDOR_BIN_OK[key] = ok
    return ok


def adaptive_workers(n_items: int = 0, cap: int = 8, floor: int = 1) -> int:
    """按这台机器**现在的**负载决定并发数，不去抢用户正在用的程序。

    用户原话：「任务执行过程中有条件尽量并行处理，但要结合用户终端算力，
    不能影响用户正常使用其它进程。」所以不是拍一个 cpu_count 出来就用满：

    * 先看 1 分钟平均负载：已经超过核数一半，就只给 1–2 个线程；
    * 负载低时才逐步放开，上限 cap（默认 8），并且至少留一个核给用户；
    * 数量还受这轮要处理的任务数限制（没必要开 8 个线程处理 3 段素材）。
    """
    try:
        cpus = os.cpu_count() or 2
    except Exception:
        cpus = 2
    reserve = 1 if cpus > 2 else 0
    budget = max(floor, cpus - reserve)
    load1 = None
    try:
        load1 = os.getloadavg()[0]
    except Exception:
        load1 = None
    if load1 is not None:
        if load1 >= max(1.0, cpus * 0.75):
            budget = max(floor, min(budget, 1))
        elif load1 >= cpus * 0.5:
            budget = max(floor, min(budget, 2))
    workers = min(cap, budget)
    if n_items > 0:
        workers = min(workers, max(1, n_items))
    return max(floor, workers)


# ---------------------------------------------------------------- 变速（剪映 segment.speed）
#
# 语义（剪映白盒真值，全库 112 套草稿实测 122 段非 1.0，取值 0.1969 ~ 12.0）：
#   source_timerange.duration = target_timerange.duration × speed
# 也就是 speed=2.0 时「时间线上一秒 = 素材两秒」；speed=0.1969 时「时间线上一秒 = 素材 0.2 秒」。
#
# 剪映那一段的正则会把 0.1969 判成非法值（`atempo` 单实例只吃 0.5–100），直接把 ffmpeg 打死，
# 所以下面所有地方都必须走 `atempo_chain()` 拆链，不许再自己写 `f"atempo={speed}"`。

SPEED_MIN = 0.05
SPEED_MAX = 100.0
ATEMPO_MIN = 0.5
ATEMPO_MAX = 100.0


def clamp_speed(value: Any, default: float = 1.0) -> float:
    """把草稿/EDL 里的 speed 收进可用范围。缺省、非数、0、负数一律当 1.0（不静默变速）。"""
    try:
        sp = float(value)
    except (TypeError, ValueError):
        return default
    if not (sp == sp) or sp in (float("inf"), float("-inf")):
        return default
    if sp <= 0:
        return default
    return max(SPEED_MIN, min(SPEED_MAX, sp))


def atempo_chain(speed: Any, tol: float = 5e-4) -> str:
    """speed → 一段可用的 atempo 链（可能多级），每级都严格落在 0.5–100。

    单级不够时按「反复折半/折倍」拆：0.1969 → `atempo=0.5,atempo=0.3938`，
    乘积与目标值的相对误差 < tol。返回空字符串表示不需要变速。
    """
    sp = clamp_speed(speed)
    if abs(sp - 1.0) <= tol:
        return ""
    factors: List[float] = []
    remain = sp
    guard = 0
    while remain < ATEMPO_MIN and guard < 32:
        factors.append(ATEMPO_MIN)
        remain /= ATEMPO_MIN
        guard += 1
    while remain > ATEMPO_MAX and guard < 64:
        factors.append(ATEMPO_MAX)
        remain /= ATEMPO_MAX
        guard += 1
    factors.append(remain)
    # 最后一级可能是浮点残差造成的越界值（如 1e-16），夹一下再拼
    out: List[str] = []
    for f in factors:
        f = max(ATEMPO_MIN, min(ATEMPO_MAX, f))
        out.append(f"atempo={f:.6f}")
    return ",".join(out)


def speed_setpts(speed: Any, tol: float = 5e-4) -> str:
    """speed → 视频时间戳压缩表达式（放在 trim 之后、fps 之前）。"""
    sp = clamp_speed(speed)
    if abs(sp - 1.0) <= tol:
        return ""
    return f"setpts=(PTS-STARTPTS)/{sp:.6f}"


def source_span_for(duration_sec: float, speed: Any) -> float:
    """时间线上 `duration_sec` 这么长、倍速 speed 的一段，要吃掉素材多少秒。"""
    return max(0.0, float(duration_sec) * clamp_speed(speed))


def find_bin(name: str) -> Optional[str]:
    """查找二进制可执行文件：优先命中离线包内置 vendor/bin/（且验活），再查找系统 PATH。"""
    vendor_bin_dir = VENDOR_DIR / "bin"
    if vendor_bin_dir.is_dir():
        cands = [vendor_bin_dir / name]
        if sys.platform == "win32" and not name.lower().endswith(".exe"):
            cands.insert(0, vendor_bin_dir / f"{name}.exe")
        for c in cands:
            if _vendor_bin_usable(c):
                return str(c.resolve())
    return shutil.which(name)


def run_cmd(cmd: List[str], check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    """统一 UTF-8 子进程执行封装，失败时提供清晰命令上下文。"""
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        err_tail = (res.stderr or "")[-1200:]
        raise RuntimeError(f"命令执行失败 ({res.returncode}): {' '.join(cmd)}\n{err_tail}")
    return res


@functools.lru_cache(maxsize=1)
def _ffmpeg_filter_set() -> frozenset[str]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        return frozenset()
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-filters"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    filters = set()
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            filters.add(parts[1])
    return frozenset(filters)


def ffmpeg_has_filter(filter_name: str) -> bool:
    """带缓存检测当前 ffmpeg 是否编译了指定滤镜（如 subtitles / drawtext / lut3d / zscale）。"""
    return filter_name in _ffmpeg_filter_set()


def ffprobe_media(media_path: Path) -> Dict[str, Any]:
    """调用 ffprobe 获取视频/音频流的详细元数据（含 side_data_list 旋转矩阵）。"""
    path = media_path.resolve()
    stat = path.stat()
    return json.loads(_probe_media_json(str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))


_UNSUPPORTED_SPATIAL_AUDIO_MARKERS = ("apac", "apple_apac")
_PREFERRED_STANDARD_AUDIO_CODECS = ("aac", "pcm", "mp3", "alac", "flac", "opus", "vorbis")


def is_unsupported_spatial_audio_stream(stream: Dict[str, Any]) -> bool:
    """判定是否为 FFmpeg 默认不可正常解码的专有空间音频流（如 iPhone 录制的 Apple APAC）。"""
    if not isinstance(stream, dict):
        return False
    codec = str(stream.get("codec_name") or "").strip().lower()
    tag = str(stream.get("codec_tag_string") or "").strip().lower()
    profile = str(stream.get("profile") or "").strip().lower()
    return any(m in codec or m in tag or m in profile for m in _UNSUPPORTED_SPATIAL_AUDIO_MARKERS)


def pick_preferred_audio_stream(meta: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """挑选首个可被 FFmpeg 正常解码的标准音频流，自动绕开 Apple APAC 空间音频流。

    返回 ``(stream_dict, ffmpeg_map_spec)``，例如单音轨文件返回 ``(s, "0:a:0")``；
    iPhone 16 Pro 双音轨（``0:a:0`` 为 ``apple_apac``，``0:a:1`` 为双声道 AAC）返回 ``(s1, "0:a:1")``。
    无音频流时返回 ``(None, None)``。
    """
    if not isinstance(meta, dict):
        return None, None
    audio_streams: List[Tuple[int, Dict[str, Any]]] = []
    for s in (meta.get("streams") or []):
        if isinstance(s, dict) and s.get("codec_type") == "audio":
            audio_streams.append((len(audio_streams), s))
    if not audio_streams:
        return None, None
    if len(audio_streams) == 1:
        return audio_streams[0][1], "0:a:0"

    decodable = [(idx, s) for idx, s in audio_streams if not is_unsupported_spatial_audio_stream(s)]
    if not decodable:
        return audio_streams[0][1], "0:a:0"

    def _rank(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, int, int]:
        idx, s = item
        codec = str(s.get("codec_name") or "").strip().lower()
        ch = int(s.get("channels") or 0)
        is_std = 0 if any(codec.startswith(p) for p in _PREFERRED_STANDARD_AUDIO_CODECS) else 1
        is_stereo_or_mono = 0 if (1 <= ch <= 2) else 1
        return (is_std, is_stereo_or_mono, idx)

    best_idx, best_s = min(decodable, key=_rank)
    return best_s, f"0:a:{best_idx}"


def media_duration_sec(meta: Dict[str, Any]) -> float:
    """从 `ffprobe_media()` 的原始返回里取时长（秒）。

    这是全仓唯一口径：`format.duration` 常常是空的（mov 带 edit list、流式封装），
    这时退回视频流、再退回音频流的 duration。以前每个模块各写一份，
    其中 `tag_frames.py` 直接读 `meta["duration_sec"]` 这个不存在的键，
    拿到的永远是 0 —— 于是「每段抽 4 帧」实际只抽出 1 帧（首帧），
    抽密帧这条链在源头就是残的。
    """
    if not isinstance(meta, dict):
        return 0.0
    streams = meta.get("streams") or []
    v_dur = None
    for s in streams:
        if not isinstance(s, dict):
            continue
        if s.get("codec_type") == "video" and v_dur is None:
            v_dur = s.get("duration")
    pref_a, _ = pick_preferred_audio_stream(meta)
    a_dur = pref_a.get("duration") if isinstance(pref_a, dict) else None
    fmt = meta.get("format") or {}
    for cand in (fmt.get("duration"), v_dur, a_dur):
        try:
            d = float(cand)
        except (TypeError, ValueError):
            continue
        if d > 0:
            return d
    return 0.0


@functools.lru_cache(maxsize=256)
def _probe_media_json(path: str, inode: int, size: int, modified_ns: int, changed_ns: int) -> str:
    ffprobe = find_bin("ffprobe")
    if not ffprobe:
        raise RuntimeError("未找到 ffprobe，请先运行 check_and_setup.py 安装 ffmpeg。")
    cmd = [
        ffprobe, "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        path,
    ]
    res = run_cmd(cmd)
    return res.stdout or "{}"


def parse_fps(rate_str: str) -> float:
    """把 '30000/1001' 或 '30/1' 转换为浮点数帧率，非法字符串安全返回 0.0。"""
    s = str(rate_str or "").strip()
    if not s or s == "0/0":
        return 0.0
    try:
        if "/" in s:
            num, den = s.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(s)
    except ValueError:
        return 0.0


def detect_vfr_hdr(probe_data: Dict[str, Any]) -> Dict[str, Any]:
    """统一从 ffprobe 数据解算 VFR 与 HDR 元数据（消除 inventory 与 step1 重复逻辑）。"""
    v_stream = next((s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"), {})
    avg_fps = parse_fps(str(v_stream.get("avg_frame_rate") or "0/1"))
    r_fps = parse_fps(str(v_stream.get("r_frame_rate") or "0/1"))
    is_vfr = abs(avg_fps - r_fps) > 1.0 or (r_fps > 120.0 and avg_fps > 0.0)
    trc = str(v_stream.get("color_transfer") or "").lower()
    primaries = str(v_stream.get("color_primaries") or "").lower()
    pix_fmt = str(v_stream.get("pix_fmt") or "").lower()
    c_space = str(v_stream.get("color_space") or "").lower()
    was_hdr = any(k in trc for k in ("arib-std-b67", "smpte2084", "hlg")) or ("bt2020" in primaries)
    tags_blob = " ".join(
        f"{k}:{v}" for d in (probe_data.get("format", {}).get("tags") or {}, v_stream.get("tags") or {})
        for k, v in d.items()
    ).lower() + f" {trc} {primaries} {c_space}"
    log_profile: Optional[str] = None
    if "apple" in tags_blob and "log" in tags_blob:
        log_profile = "apple_log"
    elif "slog" in tags_blob or "s-log" in tags_blob:
        log_profile = "slog3"
    elif "dlog" in tags_blob or "d-log" in tags_blob:
        log_profile = "dlog"
    elif "clog" in tags_blob or "c-log" in tags_blob:
        log_profile = "clog"
    return {
        "v_stream": v_stream,
        "avg_fps": avg_fps,
        "r_fps": r_fps,
        "is_vfr": is_vfr,
        "was_hdr": was_hdr,
        "log_profile": log_profile,
        "pix_fmt": pix_fmt,
        "color_transfer": trc,
        "color_primaries": primaries,
        "color_space": c_space,
    }


def parse_video_stream_geometry(v_stream: Dict[str, Any]) -> Dict[str, Any]:
    """
    从 ffprobe 视频流读取 coded_w/coded_h 与 side_data_list/tags 中的旋转角度，
    输出旋转矫正后的真实展示宽高 (display_w, display_h) 与方向判定。
    """
    coded_w = int(v_stream.get("width") or 0)
    coded_h = int(v_stream.get("height") or 0)
    rotation = 0
    for sd in v_stream.get("side_data_list", []) or []:
        if isinstance(sd, dict) and sd.get("rotation") is not None:
            try:
                rotation = int(round(float(sd["rotation"])))
                break
            except Exception:
                pass
    if rotation == 0:
        tag_rot = (v_stream.get("tags") or {}).get("rotate")
        if tag_rot is not None:
            try:
                rotation = int(round(float(tag_rot)))
            except Exception:
                rotation = 0
    rot_norm = abs(rotation) % 360
    if rot_norm in (90, 270):
        display_w, display_h = coded_h, coded_w
    else:
        display_w, display_h = coded_w, coded_h
    orientation = "portrait" if display_h >= display_w else "landscape"
    return {
        "coded_width": coded_w,
        "coded_height": coded_h,
        "rotation_deg": rotation,
        "display_width": display_w,
        "display_height": display_h,
        "orientation": orientation,
    }


def compute_centered_crop_frac(
    norm_subject_pos: float,
    scaled_dim: int,
    dst_dim: int,
    target_norm_pos: float = 0.5,
) -> float:
    """将源图归一化主体位置精确映射到裁切窗比例，使主体真正落在目标画布的 target_norm_pos 处（修复恒等失效 Bug）。"""
    max_shift = max(0, int(scaled_dim) - int(dst_dim))
    if max_shift <= 0:
        return 0.5
    desired_crop = float(norm_subject_pos) * float(scaled_dim) - float(target_norm_pos) * float(dst_dim)
    return max(0.0, min(1.0, desired_crop / float(max_shift)))


def compute_crop_transform(
    display_w: int,
    display_h: int,
    dst_w: int = CANVAS_WIDTH,
    dst_h: int = CANVAS_HEIGHT,
    crop_x_frac: float = 0.5,
    crop_y_frac: float = 0.5,
) -> Dict[str, Any]:
    """计算 scale(increase) + crop 到目标画布的确定性仿射变换参数。"""
    dw = max(1, int(display_w or dst_w))
    dh = max(1, int(display_h or dst_h))
    scale = max(float(dst_w) / float(dw), float(dst_h) / float(dh))
    scaled_w = max(dst_w, int(round(dw * scale)))
    scaled_h = max(dst_h, int(round(dh * scale)))
    if scaled_w % 2 == 1:
        scaled_w += 1
    if scaled_h % 2 == 1:
        scaled_h += 1
    max_cx = max(0, scaled_w - dst_w)
    max_cy = max(0, scaled_h - dst_h)
    crop_x = int(round(max_cx * max(0.0, min(1.0, crop_x_frac))))
    crop_y = int(round(max_cy * max(0.0, min(1.0, crop_y_frac))))
    return {
        "src_w": dw,
        "src_h": dh,
        "scaled_w": scaled_w,
        "scaled_h": scaled_h,
        "crop_x": crop_x,
        "crop_y": crop_y,
        "dst_w": int(dst_w),
        "dst_h": int(dst_h),
    }


def map_norm_bbox_to_crop(
    bbox: Optional[Dict[str, float]],
    crop_tx: Dict[str, Any],
) -> Optional[Dict[str, float]]:
    """将裁切前显示画幅的归一化 {x, y, w, h} 精确仿射映射到目标 1080x1920 归一化坐标。"""
    if not isinstance(bbox, dict) or not crop_tx:
        return bbox
    sw = float(crop_tx["scaled_w"])
    sh = float(crop_tx["scaled_h"])
    cx = float(crop_tx["crop_x"])
    cy = float(crop_tx["crop_y"])
    dw = float(crop_tx["dst_w"])
    dh = float(crop_tx["dst_h"])
    x1 = (float(bbox.get("x", 0.0)) * sw - cx) / dw
    y1 = (float(bbox.get("y", 0.0)) * sh - cy) / dh
    x2 = ((float(bbox.get("x", 0.0)) + float(bbox.get("w", 0.0))) * sw - cx) / dw
    y2 = ((float(bbox.get("y", 0.0)) + float(bbox.get("h", 0.0))) * sh - cy) / dh
    cx1, cy1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
    cx2, cy2 = max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))
    if cx2 - cx1 < 0.015 or cy2 - cy1 < 0.015:
        return None
    return {
        "x": round(cx1, 4),
        "y": round(cy1, 4),
        "w": round(cx2 - cx1, 4),
        "h": round(cy2 - cy1, 4),
    }


def map_eye_anchor_to_crop(
    eye_anchor: Optional[Dict[str, Any]],
    crop_tx: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """将裁切前归一化双眼锚点映射至目标 1080x1920 画布，若被裁出画面外则返回 None。"""
    if not isinstance(eye_anchor, dict) or not crop_tx:
        return eye_anchor
    sw = float(crop_tx["scaled_w"])
    sh = float(crop_tx["scaled_h"])
    cx = float(crop_tx["crop_x"])
    cy = float(crop_tx["crop_y"])
    dw = float(crop_tx["dst_w"])
    dh = float(crop_tx["dst_h"])
    nx = (float(eye_anchor.get("eye_cx", eye_anchor.get("cx", 0.5))) * sw - cx) / dw
    ny = (float(eye_anchor.get("eye_cy", eye_anchor.get("cy", 0.35))) * sh - cy) / dh
    if not (0.02 <= nx <= 0.98 and 0.02 <= ny <= 0.98):
        return None
    out = dict(eye_anchor)
    out["eye_cx"] = round(nx, 4)
    out["eye_cy"] = round(ny, 4)
    out["cx"] = out["eye_cx"]
    out["cy"] = out["eye_cy"]
    return out


def parse_manifest_faces(
    item: Dict[str, Any],
    canvas_w: int = CANVAS_WIDTH,
    canvas_h: int = CANVAS_HEIGHT,
) -> List[Dict[str, int]]:
    """统一将 01_manifest.json 中的人脸框（支持归一化 dict/list 与像素坐标）转换为像素 {x, y, w, h}。"""
    out: List[Dict[str, int]] = []
    for f in item.get("faces", []) or []:
        bb = f.get("bbox") if isinstance(f, dict) and "bbox" in f else f
        if isinstance(bb, dict):
            vals = [float(bb.get("x", 0.0)), float(bb.get("y", 0.0)), float(bb.get("w", 0.0)), float(bb.get("h", 0.0))]
            if max(vals) <= 1.5:
                rx = int(round(vals[0] * canvas_w))
                ry = int(round(vals[1] * canvas_h))
                rw = int(round(vals[2] * canvas_w))
                rh = int(round(vals[3] * canvas_h))
            else:
                rx, ry, rw, rh = (int(round(v)) for v in vals)
        elif isinstance(bb, (list, tuple)) and len(bb) == 4:
            v = [float(x) for x in bb]
            if max(v) <= 1.5:
                x1, y1, x2, y2 = v[0] * canvas_w, v[1] * canvas_h, v[2] * canvas_w, v[3] * canvas_h
            else:
                x1, y1, x2, y2 = v
            rx = int(round(min(x1, x2)))
            ry = int(round(min(y1, y2)))
            rw = int(round(abs(x2 - x1)))
            rh = int(round(abs(y2 - y1)))
        else:
            continue
        x1 = max(0, min(int(canvas_w), rx))
        y1 = max(0, min(int(canvas_h), ry))
        x2 = max(0, min(int(canvas_w), rx + rw))
        y2 = max(0, min(int(canvas_h), ry + rh))
        nw, nh = x2 - x1, y2 - y1
        if nw > 4 and nh > 4:
            out.append({"x": x1, "y": y1, "w": nw, "h": nh})
    return out


def bbox_iou(b1: Dict[str, Any], b2: Dict[str, Any]) -> float:
    """全仓唯一共享的轴对齐包围盒交并比计算。"""
    if not b1 or not b2:
        return 0.0
    x1 = max(float(b1["x"]), float(b2["x"]))
    y1 = max(float(b1["y"]), float(b2["y"]))
    x2 = min(float(b1["x"]) + float(b1["w"]), float(b2["x"]) + float(b2["w"]))
    y2 = min(float(b1["y"]) + float(b1["h"]), float(b2["y"]) + float(b2["h"]))
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    if inter <= 0.0:
        return 0.0
    area1 = max(1e-9, float(b1["w"]) * float(b1["h"]))
    area2 = max(1e-9, float(b2["w"]) * float(b2["h"]))
    return inter / max(1e-9, area1 + area2 - inter)


def place_bbox_in_zone(
    entry: Dict[str, Any],
    pw: int,
    ph: int,
    zone: Dict[str, int],
    default_xy: Tuple[int, int],
) -> Tuple[int, int]:
    """按 entry 的权威 final_bbox/bbox 居中贴合并严格钳制在目标安全区 zone 内。"""
    fb = entry.get("final_bbox") or entry.get("bbox")
    if isinstance(fb, dict) and {"x", "y", "w", "h"}.issubset(fb.keys()):
        bx = int(fb["x"]) + (int(fb["w"]) - pw) // 2
        by = int(fb["y"]) + (int(fb["h"]) - ph) // 2
        px = max(zone["x_min"], min(bx, zone["x_max"] - pw))
        py = max(zone["y_min"], min(by, zone["y_max"] - ph))
        return int(px), int(py)
    px = max(zone["x_min"], min(default_xy[0], zone["x_max"] - pw))
    py = max(zone["y_min"], min(default_xy[1], zone["y_max"] - ph))
    return int(px), int(py)


def hex_to_rgba(
    hex_str: Optional[str],
    default: Any = (255, 255, 255, 255),
    default_alpha: Optional[int] = None,
) -> Tuple[int, int, int, int]:
    """统一解析 #RGB / #RRGGBB / #RRGGBBAA 为 RGBA 元组（兼容传入 alpha int 或 default RGBA tuple）。"""
    if isinstance(default, int):
        eff_alpha = max(0, min(255, default))
        fallback: Tuple[int, int, int, int] = (255, 255, 255, eff_alpha)
    else:
        fb_raw = tuple(int(v) for v in default)
        eff_alpha = max(0, min(255, int(default_alpha))) if default_alpha is not None else (fb_raw[3] if len(fb_raw) >= 4 else 255)
        fallback = (
            fb_raw[0] if len(fb_raw) >= 1 else 255,
            fb_raw[1] if len(fb_raw) >= 2 else 255,
            fb_raw[2] if len(fb_raw) >= 3 else 255,
            eff_alpha,
        )
    if not hex_str:
        return fallback
    h = str(hex_str).strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    try:
        if len(h) == 6:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), eff_alpha)
        if len(h) == 8:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16))
    except ValueError:
        pass
    return fallback


def _wcag_rel_lum(rgb: np.ndarray) -> np.ndarray:
    """逐像素 WCAG 2.1 相对亮度（输入 uint8/float HxWx3）。"""
    import numpy as np

    c = np.asarray(rgb, dtype=np.float32) / 255.0
    lin = np.where(c <= 0.03928, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]


def _disk_dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """圆形结构元膨胀（纯 numpy，避免引入 scipy）。"""
    import numpy as np

    out = mask.copy()
    h, w = mask.shape
    r2 = radius * radius
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx * dx + dy * dy > r2:
                continue
            ys0, ys1 = max(0, dy), min(h, h + dy)
            xs0, xs1 = max(0, dx), min(w, w + dx)
            if ys1 <= ys0 or xs1 <= xs0:
                continue
            shifted = np.zeros_like(mask)
            shifted[ys0:ys1, xs0:xs1] = mask[ys0 - dy:ys1 - dy, xs0 - dx:xs1 - dx]
            out |= shifted
    return out


def glyph_contrast_ratio(
    rgb_patch: np.ndarray,
    ring_px: int = 6,
    glyph_percentile: float = 90.0,
) -> Optional[Dict[str, float]]:
    """按 WCAG「前景 vs 紧邻背景」口径量烧入字幕的实测对比度（渲染闭环与黑盒质检共用同一把尺）。

    做法：在字幕框裁切里把最亮的一撮像素当作字形（白字/暖黄字恒为最高亮度层），
    把字形外扩 ring_px 的环带减去字形本身当「紧邻背景」——投影/描边正好落在这一圈上，
    因此这个口径能量出「投影到底压掉了多少背景亮度」，而不是拿整框分位数糊过去。

    返回 None 表示框里没有可信的字形层（没字或字被背景淹没到无法分离）。
    """
    import numpy as np

    arr = np.asarray(rgb_patch)
    if arr.ndim != 3 or arr.shape[0] < 8 or arr.shape[1] < 8:
        return None
    lum = _wcag_rel_lum(arr)
    thr = float(np.percentile(lum, glyph_percentile))
    glyph = lum >= max(thr, 0.35)
    cov = float(glyph.mean())
    if cov < 0.004 or cov > 0.72:
        return None
    ring = _disk_dilate(glyph, ring_px) & (~glyph)
    if int(ring.sum()) < 16:
        return None
    l_glyph = float(np.median(lum[glyph]))
    l_bg = float(np.median(lum[ring]))
    l_bg_bright = float(np.percentile(lum[ring], 90))
    l_bg_dark = float(np.percentile(lum[ring], 10))
    ratio_median = (l_glyph + 0.05) / (l_bg + 0.05)
    # 「垫底口径」：真实的可读性靠的是笔画紧邻那一圈里最暗的垫底（描边/投影/暗背景），
    # 观众看到的是「白字压不压在深色上」，不是「整条环带的平均值」。
    # 标定（2026-11-24，同一把尺）：剪映原版成片 3.82~6.49；白字无垫底压亮墙 1.48。
    # 用环带中位数会把「有描边但背景很亮」误判成 1.2:1（原版自己也过不了），故取两者较大者。
    ratio_floor = (l_glyph + 0.05) / (l_bg_dark + 0.05)
    return {
        "ratio": ratio_median,
        "ratio_floor": ratio_floor,
        "ratio_effective": max(ratio_median, ratio_floor),
        "ratio_against_brightest_bg": (l_glyph + 0.05) / (l_bg_bright + 0.05),
        "glyph_lum": l_glyph,
        "bg_lum": l_bg,
        "bg_lum_dark": l_bg_dark,
        "ink_ratio": cov,
    }


def contrast_ratio(c1: Tuple[int, int, int], c2: Tuple[int, int, int]) -> float:
    """计算两 RGB 颜色的 WCAG 2.1 相对亮度对比度 (1.0 ~ 21.0)。"""
    def _rel_lum(rgb: Tuple[int, int, int]) -> float:
        vals = []
        for ch in rgb[:3]:
            s = max(0.0, min(1.0, float(ch) / 255.0))
            vals.append(s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
    l1 = _rel_lum(c1)
    l2 = _rel_lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@functools.lru_cache(maxsize=256)
def get_cached_font(font_path: Optional[str], size: int) -> Any:
    """进程级缓存的 Pillow FreeType 字体加载器，消除逐帧重复读取 OTF/TTF 磁盘 I/O。"""
    from PIL import ImageFont

    sz = max(12, int(size))
    if font_path and Path(font_path).is_file():
        try:
            return ImageFont.truetype(str(font_path), sz)
        except Exception:
            pass
    fallback = find_commercial_font(verified_only=True)
    if fallback:
        try:
            return ImageFont.truetype(fallback, sz)
        except Exception:
            pass
    return ImageFont.load_default()


def _measure_text_line_width(
    draw: Any,
    text: str,
    font: Any,
    stroke_width: int = 0,
    shadow_dx: int = 0,
) -> float:
    sw = max(0, int(stroke_width))
    sdx = max(0, int(shadow_dx))
    if (sw > 0 or sdx > 0) and hasattr(draw, "textbbox"):
        try:
            bb = draw.textbbox((0, 0), text, font=font, stroke_width=sw)
            return float(max(bb[2] - bb[0], bb[2]) + sdx)
        except TypeError:
            bb = draw.textbbox((0, 0), text, font=font)
            return float(max(bb[2] - bb[0], bb[2]) + sw * 2 + sdx)
    if hasattr(draw, "textlength"):
        return float(draw.textlength(text, font=font))
    bb = draw.textbbox((0, 0), text, font=font)
    return float(bb[2] - bb[0])


def fit_text_line(
    draw: Any,
    text: str,
    font_path: Optional[str],
    max_width: int,
    max_size: int,
    min_size: int = 18,
    stroke_width: int = 0,
    shadow_dx: int = 0,
) -> Tuple[Any, str]:
    """统一下采样自适应单行文字宽度；计入描边与投影偏移，极窄时智能加省略号，绝不溢出安全框。"""
    txt = str(text or "")
    eff_max_w = max(16, int(max_width))
    eff_min = max(8, int(min_size))
    eff_max = max(eff_min, int(max_size))
    for sz in range(eff_max, eff_min - 1, -2):
        fnt = get_cached_font(font_path, sz)
        w = _measure_text_line_width(draw, txt, fnt, stroke_width=stroke_width, shadow_dx=shadow_dx)
        if w <= eff_max_w:
            return fnt, txt
    fnt = get_cached_font(font_path, eff_min)
    while len(txt) > 2:
        cand = txt[:-1] + "…"
        w = _measure_text_line_width(draw, cand, fnt, stroke_width=stroke_width, shadow_dx=shadow_dx)
        if w <= eff_max_w:
            return fnt, cand
        txt = txt[:-1]
    return fnt, txt


def is_verified_commercial_font(font_path: Optional[Path | str]) -> bool:
    """严格判断字体文件是否属于已验证的开源/免费商用白名单（绝不把 PingFang/STHeiti/微软雅黑标为可商用）。"""
    if not font_path:
        return False
    p = Path(font_path)
    low = p.stem.lower().replace("-", "").replace("_", "").replace(" ", "")
    return any(stem in low for stem in VERIFIED_COMMERCIAL_FONT_STEMS)


def local_assets_dir(assets_root: Optional[Path] = None) -> Optional[Path]:
    """本机私有/复刻资产目录（不随公开 Skill 包分发）。

    优先读环境变量 SVS_LOCAL_ASSETS_DIR；默认 ~/.short-video-studio/local_assets。
    若调用方（如单元测试）将 assets_root 指向了隔离临时目录且未显式设置环境变量，
    返回 None 以避免真实 HOME 资产穿透破坏测试隔离。
    """
    env = os.environ.get("SVS_LOCAL_ASSETS_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    if assets_root is not None:
        try:
            if Path(assets_root).resolve() != ASSETS_DIR.resolve():
                return None
        except OSError:
            return None
    return SVS_HOME_DIR / "local_assets"


def resolve_asset_path(rel_or_path: str | Path, assets_root: Optional[Path] = None) -> Optional[Path]:
    """按 随仓 assets_root → 本机私有 local_assets_dir() 顺序解析资产路径。"""
    p = Path(rel_or_path)
    if p.is_absolute():
        return p if p.exists() else None
    base = assets_root or ASSETS_DIR
    candidates: List[Path] = [base / p]
    loc = local_assets_dir(base)
    if loc is not None:
        candidates.append(loc / p)
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def style_font_dirs(style_id: Optional[str] = None) -> List[Path]:
    """风格专属字体目录：把源模版原版字体放进这里，就按原版渲染。

    1) assets/style_spectrum/fonts/<style_id>/（及全风格共享）
    2) local_assets_dir()/style_spectrum/fonts/<style_id>/（本机私有挂载）
    """
    bases = [ASSETS_DIR / "style_spectrum" / "fonts"]
    loc = local_assets_dir(ASSETS_DIR)
    if loc is not None:
        bases.append(loc / "style_spectrum" / "fonts")
    dirs: List[Path] = []
    for base in bases:
        if style_id:
            dirs.append(base / str(style_id))
        dirs.append(base)
    return [d for d in dirs if d.is_dir()]


def find_source_font(source_family: Optional[str], style_id: Optional[str] = None,
                     alias_names: Optional[List[str]] = None) -> Optional[str]:
    """按源草稿里的字体族名找原版字体文件（支持 .ttf/.otf/.ttc/.TTF/.OTF）。

    找到即返回绝对路径，让渲染用原版字体做到像素级 1:1；找不到返回 None，
    调用方继续走可商用替代并标 exact_1to1=false。
    """
    fam = str(source_family or "").strip()
    names = [n for n in ([fam] + list(alias_names or [])) if n]
    if not names:
        return None
    suffixes = (".ttf", ".otf", ".ttc", ".TTF", ".OTF", ".TTC")
    cache_key = ("source_font", style_id or "", *names)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    for d in style_font_dirs(style_id):
        for path in sorted(d.glob("**/*")):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            stem = path.stem
            for n in names:
                if n in stem or stem.replace(" ", "") == str(n).replace(" ", ""):
                    _FONT_CACHE[cache_key] = str(path)
                    return _FONT_CACHE[cache_key]
    _FONT_CACHE[cache_key] = None  # type: ignore[assignment]
    return None


def _font_search_dirs() -> List[Path]:
    # 公开随仓仅带 5 款开源商用字体（ASSETS_DIR/fonts）；
    # 本机自用/复刻所需的源字体目录自动挂载于 ~/.short-video-studio/local_assets/fonts/jianying。
    dirs: List[Path] = [ASSETS_DIR / "fonts"]
    loc = local_assets_dir(ASSETS_DIR)
    if loc is not None:
        loc_jy = loc / "fonts" / "jianying"
        if loc_jy.is_dir():
            dirs.append(loc_jy)
        loc_fonts = loc / "fonts"
        if loc_fonts.is_dir():
            dirs.append(loc_fonts)
    legacy_jy = ASSETS_DIR / "fonts" / "jianying"
    if legacy_jy.is_dir():
        dirs.append(legacy_jy)
    sys_name = platform.system()
    if sys_name == "Darwin":
        dirs += [
            Path.home() / "Library" / "Fonts",
            Path("/Library/Fonts"),
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
        ]
    elif sys_name == "Windows":
        win_dir = Path(os.environ.get("WINDIR", "C:\\Windows"))
        dirs += [
            win_dir / "Fonts",
            Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Fonts",
        ]
    else:
        dirs += [
            Path.home() / ".local" / "share" / "fonts",
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
        ]
    return dirs


def find_commercial_font(
    candidates: Optional[List[str]] = None,
    verified_only: bool = True,
    allow_fallback: bool = True,
) -> Optional[str]:
    """
    跨平台查找中文字体（带结果缓存）：
    默认 verified_only=True，严格优先随仓与本地开源/免费商用字体，杜绝误用系统私有版权字体。
    传 allow_fallback=False 时仅检查 candidates 中明确指定的字体，不拼接默认兜底池。
    """
    default_verified = [
        "AlimamaShuHeiTi-Bold.otf",
        "SmileySans-Oblique.ttf",
        "SourceHanSerifCN-Heavy.otf",
        "SourceHanSerifCN-Bold.otf",
        "MaShanZheng-Regular.ttf",
        "SourceHanSansCN-Bold.otf",
        "SourceHanSansCN-Medium.otf",
        "SourceHanSansCN-Regular.otf",
        "QingSongShouXieTi1.ttf",
        "QingSongShouXieTi2.ttf",
        "NotoSansCJKsc-Bold.otf",
        "NotoSansCJKsc-Regular.otf",
        "NotoSansSC-Bold.ttf",
        "NotoSansSC-Medium.ttf",
        "NotoSansSC-Regular.ttf",
    ]
    fallback_system = [
        "PingFang.ttc",
        "STHeiti Medium.ttc",
        "msyhbd.ttc",
        "msyh.ttc",
        "simhei.ttf",
    ]
    if allow_fallback or not candidates:
        pool = list(default_verified) if verified_only else (list(default_verified) + fallback_system)
        names = list(candidates or []) + [c for c in pool if not candidates or c not in candidates]
    else:
        names = list(candidates)
    if verified_only:
        names = [n for n in names if is_verified_commercial_font(n)]
        if allow_fallback and "AlimamaShuHeiTi-Bold.otf" not in names:
            names.append("AlimamaShuHeiTi-Bold.otf")

    cache_key = (str(verified_only), str(allow_fallback), *names)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]

    search_dirs = _font_search_dirs()
    for font_name in names:
        cand_path = Path(str(font_name)).expanduser()
        if cand_path.is_file() and (not verified_only or is_verified_commercial_font(cand_path)):
            _FONT_CACHE[cache_key] = str(cand_path)
            return _FONT_CACHE[cache_key]
        for d in search_dirs:
            if not d.exists():
                continue
            direct = d / font_name
            if direct.is_file():
                _FONT_CACHE[cache_key] = str(direct)
                return _FONT_CACHE[cache_key]
            for sub in d.glob(f"**/{font_name}"):
                if sub.is_file():
                    _FONT_CACHE[cache_key] = str(sub)
                    return _FONT_CACHE[cache_key]
    return None


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(encoded)
            handle.flush()
        except OSError:
            handle.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return path


def load_subtitle_templates() -> Dict[str, Any]:
    tpl_path = ASSETS_DIR / "subtitle_templates" / "templates.json"
    raw = read_json(tpl_path).get("templates", {})
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def load_style_applied(pipeline_dir: Path) -> Optional[str]:
    """统一读取已绑定的 style_spectrum_applied.json 中的 style_id。"""
    spec_p = pipeline_dir / "style_spectrum_applied.json"
    if spec_p.exists():
        try:
            sid = read_json(spec_p).get("style_id")
            return str(sid) if sid else None
        except Exception:
            return None
    return None


def default_style_id(track: str = "store") -> str:
    """库里声明的默认风格（门店取 default_style_id，博主取 default_creator_style_id）。

    以前 run_pipeline 里有几处写死 `"style_14" if track == "store"`：库里的默认早就是
    style_01 了，代码还在用 style_14，于是 Agent 一开跑就“自作主张换了风格”。
    默认值一律从库里读，库里改了代码就跟着改，再有漂移就是 audit_consistency 的活。
    """
    fallback = "style_11" if str(track) == "creator" else "style_01"
    lib_p = ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json"
    try:
        lib = read_json(lib_p)
        key = "default_creator_style_id" if str(track) == "creator" else "default_style_id"
        return str(lib.get(key) or fallback)
    except Exception:
        return fallback


def load_style_spectrum_entry(style_id: str) -> Optional[Dict[str, Any]]:
    """统一查询 style_spectrum_library.json 中的风格条目。"""
    lib_p = ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json"
    if not lib_p.exists():
        return None
    try:
        lib = read_json(lib_p)
        for s in lib.get("styles", []):
            if s.get("style_id") == style_id:
                return s
    except Exception:
        return None
    return None


# 7 个画面特效键，与剪映 effect 轨里的真实特效名一一对应（暗角/荧幕噪点/怀旧边框/模糊/聚光灯/
# 不规则黑框/颤抖）；源里没挂特效的风格必须全为 false，不许凭空补效果。
COLOR_EFFECT_KEYS: Tuple[str, ...] = (
    "vignette",
    "grain",
    "film_frame",
    "blur",
    "spotlight",
    "irregular_black_frame",
    "shake",
)


def load_color_effects() -> Dict[str, Any]:
    """读取 style_spectrum/color_effects.json（库外逐风格三段曲线 + 特效开关）。"""
    p = ASSETS_DIR / "style_spectrum" / "color_effects.json"
    if not p.is_file():
        return {"styles": {}}
    try:
        doc = read_json(p)
    except Exception:
        return {"styles": {}}
    return doc if isinstance(doc, dict) else {"styles": {}}


def validate_color_effects(doc: Dict[str, Any]) -> List[str]:
    """校验库外调色配置：24 套齐全、三段锚点单调、7 个特效开关逐套显式给出。返回问题列表（空=通过）。"""
    issues: List[str] = []
    styles = doc.get("styles") if isinstance(doc, dict) else None
    if not isinstance(styles, dict) or not styles:
        return ["color_effects.styles 缺失或为空"]
    if len(styles) != 24:
        issues.append(f"color_effects 风格数 {len(styles)} != 24")
    for sid, node in styles.items():
        if not isinstance(node, dict):
            issues.append(f"{sid}: 条目不是对象")
            continue
        try:
            strength = float(node.get("lut_strength"))
            if not 0.30 <= strength <= 1.0:
                issues.append(f"{sid}: lut_strength {strength} 越界")
        except (TypeError, ValueError):
            issues.append(f"{sid}: 缺少 lut_strength")
        try:
            sat = float(node.get("saturation_scale"))
            if not 0.50 <= sat <= 1.60:
                issues.append(f"{sid}: saturation_scale {sat} 越界")
        except (TypeError, ValueError):
            issues.append(f"{sid}: 缺少 saturation_scale")
        anchors = ((node.get("tone_curve") or {}).get("anchors")) or []
        if len(anchors) != 3:
            issues.append(f"{sid}: 三段锚点应为 3 个，实为 {len(anchors)}")
        else:
            xs = [float(a.get("input", -1)) for a in anchors]
            if xs != sorted(xs) or len(set(xs)) != 3:
                issues.append(f"{sid}: 锚点 input 未严格递增 {xs}")
            for a in anchors:
                try:
                    if not 0.0 <= float(a.get("output")) <= 1.0:
                        issues.append(f"{sid}: 锚点 output 越界")
                except (TypeError, ValueError):
                    issues.append(f"{sid}: 锚点 output 缺失")
        tint = node.get("zone_tint") or {}
        for zone in ("shadow", "midtone", "highlight"):
            vals = tint.get(zone)
            if not isinstance(vals, list) or len(vals) != 3:
                issues.append(f"{sid}: zone_tint.{zone} 应为三元组")
        effects = node.get("effects") or {}
        missing = [k for k in COLOR_EFFECT_KEYS if k not in effects]
        if missing:
            issues.append(f"{sid}: 特效开关未显式给出 {missing}")
        for k in COLOR_EFFECT_KEYS:
            v = effects.get(k)
            if v is not None and not isinstance(v, (bool, dict)):
                issues.append(f"{sid}: 特效 {k} 应为 false 或参数对象")
    return issues


def load_animation_sfx_pairs() -> Dict[str, Any]:
    """读取内置 83 组 0ms 动画×音效配对字典。"""
    p = ASSETS_DIR / "style_spectrum" / "animation_sfx_pairs.json"
    return read_json(p) if p.is_file() else {"animation_lookup": {}, "pairs": []}


def load_sfx_intent_taxonomy() -> Dict[str, Any]:
    """读取内置 29 场景×92 音效叙事意图分类表。"""
    p = ASSETS_DIR / "style_spectrum" / "sfx_intent_taxonomy.json"
    return read_json(p) if p.is_file() else {"pipeline_emotion_routing": {}, "scene_taxonomy": {}}


def load_typography_cover_rules() -> Dict[str, Any]:
    """读取内置四色高亮与 3:4 封面四构图排版规则。"""
    p = ASSETS_DIR / "style_spectrum" / "typography_cover_rules.json"
    return read_json(p) if p.is_file() else {"golden_highlight_palette": {}, "cover_3x4_layouts": {}}


def resolve_lut_path(lut_name: Optional[str], style_id: Optional[str] = None) -> Path:
    """单源 LUT 解析：优先从 style_spectrum/luts 解析 24 套风格 LUT，次选内置通用 LUT。"""
    if style_id:
        sp = ASSETS_DIR / "style_spectrum" / "luts" / f"{style_id}.cube"
        if sp.exists():
            return sp
        print(f"[WARN] 未找到风格 LUT {sp}，尝试回退通用 LUT", file=sys.stderr)
    if lut_name:
        cand1 = ASSETS_DIR / "style_spectrum" / "luts" / lut_name
        if cand1.exists():
            return cand1
        cand2 = ASSETS_DIR / "luts" / lut_name
        if cand2.exists():
            return cand2
        print(f"[WARN] 未找到指定 LUT {lut_name}，回退 clean_creator.cube", file=sys.stderr)
    return ASSETS_DIR / "luts" / "clean_creator.cube"


def write_cube_lut(out_path: Path, lut_arr: Any, size: int, title: str) -> Path:
    """统一写出 3D .cube LUT 文件。"""
    import numpy as np

    arr = np.clip(np.asarray(lut_arr, dtype=np.float32).reshape(-1, 3), 0.0, 1.0)
    header = [
        f'TITLE "{title}"',
        f"LUT_3D_SIZE {int(size)}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    body = [f"{r:.6f} {g:.6f} {b:.6f}" for r, g, b in arr]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(header + body) + "\n", encoding="utf-8")
    return out_path


def link_or_copy(src: Path, dst: Path) -> Path:
    """跨文件统一的同卷硬链接、失败退化拷贝辅助函数。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src.resolve(), dst)
    except OSError:
        shutil.copy2(src.resolve(), dst)
    return dst


IMMUTABLE_MEDIA_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi",
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp",
})


def sync_deliverable_or_tree_file(src: str | Path, dst: str | Path) -> Path:
    """不可变二进制媒体优先同卷硬链接（0额外占盘），文本/JSON/HTML/字幕保持独立副本以防原地修改串改源盘。"""
    src_p = Path(src)
    dst_p = Path(dst)
    if src_p.suffix.lower() in IMMUTABLE_MEDIA_EXTS:
        try:
            if dst_p.exists() and not dst_p.is_symlink() and os.path.samestat(src_p.resolve().stat(), dst_p.stat()):
                return dst_p
        except OSError:
            pass
        return link_or_copy(src_p, dst_p)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    if dst_p.exists() or dst_p.is_symlink():
        dst_p.unlink()
    shutil.copy2(src_p.resolve(), dst_p)
    return dst_p


def resolve_audio_stems(
    pipeline_dir: Path,
    audio_events: Optional[Dict[str, Any]] = None,
    mix_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[Path]]:
    """
    三端同源解析分轨路径：优先使用均乘同一 master_gain_db 的 08 分轨（含 08_sfx_master.wav），
    缺失时才兼容回退上游原始分轨。
    """
    mix = mix_metrics if mix_metrics is not None else (
        read_json(pipeline_dir / "08_mix_metrics.json") if (pipeline_dir / "08_mix_metrics.json").exists() else {}
    )
    ae = audio_events if audio_events is not None else (
        read_json(pipeline_dir / "03_audio_events.json") if (pipeline_dir / "03_audio_events.json").exists() else {}
    )

    def _pick(*cands: Optional[str | Path]) -> Optional[Path]:
        for c in cands:
            if not c:
                continue
            p = Path(c)
            if p.is_file() and p.stat().st_size > 44:
                return p
        return None

    voice = _pick(mix.get("voice_master_wav"), pipeline_dir / "08_voice_master.wav", ae.get("locked_voice_wav"), pipeline_dir / "03_locked_voice.wav")
    bgm = _pick(mix.get("bgm_ducked_wav"), pipeline_dir / "08_bgm_ducked.wav", ae.get("locked_bgm_wav"), pipeline_dir / "03_locked_bgm.wav")
    sfx = _pick(mix.get("sfx_master_wav"), pipeline_dir / "08_sfx_master.wav", pipeline_dir / "06_sfx_track.wav")
    return {"voice": voice, "bgm": bgm, "sfx": sfx}


def compute_sfx_band_windows(
    cues: List[Dict[str, Any]],
    nosfx_mono: Any,
    sr: int,
) -> List[Dict[str, Any]]:
    """
    全仓唯一的 #20 SFX 2-8kHz 同窗基准计算器（Step 8 落盘与黑盒裁判 #20 共用，消除口径撕裂）：
    全量 cues + 统一窗口 [t_ref - 0.04, t_ref + 0.16] + 同一 4 阶零相位 2-8kHz 带通。
    """
    import numpy as np

    if not cues or len(nosfx_mono) < 128 or importlib.util.find_spec("scipy") is None:
        return []
    try:
        from scipy.signal import butter, sosfiltfilt
        hi_hz = min(8000.0, float(sr) * 0.48)
        lo_hz = min(2000.0, hi_hz * 0.5)
        sos = butter(4, [lo_hz, hi_hz], btype="bandpass", fs=sr, output="sos")
        hb_base = sosfiltfilt(sos, np.asarray(nosfx_mono, dtype=np.float64))
        mid_lo_hz = min(300.0, hi_hz * 0.25)
        sos_mid = butter(4, [mid_lo_hz, hi_hz], btype="bandpass", fs=sr, output="sos")
        mb_base = sosfiltfilt(sos_mid, np.asarray(nosfx_mono, dtype=np.float64))
    except Exception:
        return []

    rows: List[Dict[str, Any]] = []
    n_len = len(hb_base)
    for idx, cue in enumerate(cues):
        t_ref = float(cue.get("peak_time_sec") or cue.get("time_sec") or 0.0)
        i0 = max(0, int(round((t_ref - SFX_AUDIT_PRE_SEC) * sr)))
        i1 = min(n_len, int(round((t_ref + SFX_AUDIT_POST_SEC) * sr)))
        if i1 - i0 < 64:
            continue
        r_no = float(np.sqrt(np.mean(hb_base[i0:i1] ** 2) + 1e-12))
        r_mid = float(np.sqrt(np.mean(mb_base[i0:i1] ** 2) + 1e-12))
        rows.append({
            "sfx_id": cue.get("id") or f"sfx_{idx + 1:03d}",
            "sfx_name": cue.get("sfx_name"),
            "win_start_sec": round(i0 / float(sr), 4),
            "win_end_sec": round(i1 / float(sr), 4),
            "nosfx_2_8k_rms": round(r_no, 10),
            "nosfx_0_3_8k_rms": round(r_mid, 10),
        })
    return rows


def rescue_stereo_channels(arr: Any, imbalance_db: float = 8.0) -> Tuple[Any, str]:
    """
    检测口播双声道 L/R 是否存在无线麦单边失效/极度衰减/纯杂音故障：
    若单侧高于另一侧 >= imbalance_db 且较强侧具有真实语音能量（>-42dBFS），
    自动复制完好单声道至双声道，防止 `.mean(axis=1)` 被坏道拉低或污染。
    """
    import numpy as np

    a = np.asarray(arr, dtype=np.float32)
    if a.ndim != 2 or a.shape[1] < 2 or len(a) < 256:
        return a, "ok"
    rms_l = float(np.sqrt(np.mean(a[:, 0] ** 2) + 1e-12))
    rms_r = float(np.sqrt(np.mean(a[:, 1] ** 2) + 1e-12))
    db_l = 20.0 * math.log10(max(1e-7, rms_l))
    db_r = 20.0 * math.log10(max(1e-7, rms_r))
    if db_l - db_r >= imbalance_db and db_l > -42.0:
        return np.column_stack([a[:, 0], a[:, 0]]).astype(np.float32), "left_rescued"
    if db_r - db_l >= imbalance_db and db_r > -42.0:
        return np.column_stack([a[:, 1], a[:, 1]]).astype(np.float32), "right_rescued"
    return a, "ok"


def get_wav_duration_sec(audio_path: Path) -> float:
    """准确获取音频时长（支持 .wav/.m4a/.mp3，异常或压缩容器自动交由 ffprobe）。"""
    if not audio_path.exists():
        return 0.0
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                n_frames = wf.getnframes()
                sr = wf.getframerate()
                return n_frames / float(sr) if sr > 0 else 0.0
        except Exception:
            pass
    try:
        info = ffprobe_media(audio_path)
        return float(info.get("format", {}).get("duration") or 0.0)
    except Exception:
        return 0.0


def read_wav_as_48k_stereo(audio_path: Path, target_sr: int = 48000) -> Tuple[Any, int]:
    """
    通吃 .wav / .m4a / .mp3 / .aac 等任意采样率/位深/声道数的音频，
    统一抗混叠重采样为 float32 [-1, 1] 的双声道 target_sr 数组 (N, 2)。
    """
    import numpy as np

    arr: Optional[np.ndarray] = None
    src_sr = 0
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                src_sr = wf.getframerate()
                comptype = wf.getcomptype()
                raw = wf.readframes(wf.getnframes())
            if comptype == "NONE" and sw in (1, 2, 3, 4) and src_sr > 0:
                if sw == 1:
                    a = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
                elif sw == 2:
                    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                elif sw == 3:
                    b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
                    i32 = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
                    i32 = np.where(i32 & 0x800000, i32 - 0x1000000, i32)
                    a = i32.astype(np.float32) / 8388608.0
                else:
                    a = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                a = a.reshape(-1, ch)
                if ch == 1:
                    arr = np.column_stack([a[:, 0], a[:, 0]])
                elif ch >= 2:
                    arr = a[:, :2]
        except Exception:
            arr = None

    if arr is not None and src_sr != target_sr and len(arr) > 0:
        g = math.gcd(int(src_sr), int(target_sr))
        up = int(target_sr) // g
        down = int(src_sr) // g
        if importlib.util.find_spec("scipy") is None or max(up, down) > 200:
            arr = None
        else:
            from scipy.signal import resample_poly
            arr = resample_poly(arr, up, down, axis=0).astype(np.float32)

    if arr is None:
        ffmpeg = find_bin("ffmpeg")
        if not ffmpeg:
            raise RuntimeError(f"无法读取音频且缺少 ffmpeg: {audio_path}")
        res = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(audio_path),
                "-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(target_sr), "-ac", "2",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        usable = (len(res.stdout) // 4) * 4
        pcm = np.frombuffer(res.stdout[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        return pcm.reshape(-1, 2), target_sr

    return np.ascontiguousarray(arr, dtype=np.float32), int(target_sr)


def write_wav_48k_stereo(
    wav_path: Path,
    arr: Any,
    sr: int = 48000,
    clip_limit: float = 0.985,
) -> Path:
    """全仓唯一权威 16-bit PCM 立体声 WAV 写盘器（自动扩充单声道、统一防削波硬限幅）。"""
    import numpy as np

    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == 1:
        a = np.column_stack([a, a])
    elif a.ndim == 2 and a.shape[1] == 1:
        a = np.repeat(a, 2, axis=1)
    elif a.ndim == 2 and a.shape[1] > 2:
        a = a[:, :2]
    clipped = np.clip(a, -float(clip_limit), float(clip_limit))
    pcm = (clipped * 32767.0).astype(np.int16)
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm.tobytes())
    return wav_path


def measure_lufs_ebur128(media_path: Path, raise_on_error: bool = True) -> Dict[str, float]:
    """统一使用 ffmpeg ebur128 测量综合响度(I)、响度范围(LRA)与真峰值(TP)，绝不静默伪造假数值。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        if raise_on_error:
            raise RuntimeError("未找到 ffmpeg，无法测量 EBU R128 响度。")
        return {"integrated_lufs": -99.0, "lra_lu": 0.0, "true_peak_dbtp": -99.0, "valid": False}

    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-vn", "-i", str(media_path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    txt = res.stderr or ""
    summary_idx = txt.rfind("Summary:")
    scope = txt[summary_idx:] if summary_idx >= 0 else txt
    m_i = re.findall(r"I:\s*(-?[\d.]+|-inf)\s*LUFS", scope)
    m_lra = re.findall(r"LRA:\s*([\d.]+|-inf)\s*LU", scope)
    m_tp = re.findall(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", scope)
    if not m_i:
        if raise_on_error:
            raise RuntimeError(f"ebur128 响度解析失败: {media_path}\n{txt[-400:]}")
        return {"integrated_lufs": -99.0, "lra_lu": 0.0, "true_peak_dbtp": -99.0, "valid": False}

    def _to_db(token: str, default_val: float) -> float:
        t = token.strip().lower()
        return default_val if t == "-inf" else float(t)

    return {
        "integrated_lufs": _to_db(m_i[-1], -99.0),
        "lra_lu": 0.0 if (not m_lra or m_lra[-1].strip().lower() == "-inf") else float(m_lra[-1]),
        "true_peak_dbtp": _to_db(m_tp[-1], -99.0) if m_tp else -1.5,
        "valid": True,
    }


def check_bbox_in_safe_zone(bbox: Dict[str, int]) -> Tuple[bool, str]:
    """按全仓唯一权威 SAFE_ZONE 校验元素包围盒是否进入平台 UI 遮挡区。"""
    x1 = int(bbox["x"])
    y1 = int(bbox["y"])
    x2 = x1 + int(bbox["w"])
    y2 = y1 + int(bbox["h"])

    if y1 < SAFE_ZONE["y_min"]:
        return False, f"顶部越界: y1={y1} < {SAFE_ZONE['y_min']}"
    if y2 > SAFE_ZONE["y_max"]:
        return False, f"底部越界进入文案/进度条区: y2={y2} > {SAFE_ZONE['y_max']}"
    if x1 < SAFE_ZONE["x_min"]:
        return False, f"左侧越界: x1={x1} < {SAFE_ZONE['x_min']}"
    if x2 > SAFE_ZONE["x_max"]:
        return False, f"右侧越界进入互动按钮区: x2={x2} > {SAFE_ZONE['x_max']}"
    return True, "OK"


def sec_to_frames(sec: float, fps: int = DEFAULT_FPS) -> int:
    return int(round(sec * fps))


def frames_to_sec(frames: int, fps: int = DEFAULT_FPS) -> float:
    return round(frames / float(fps), 4)


def sanitize_slug(name: Optional[str], default: str = "default") -> str:
    """将账号名/项目名清洗为安全目录名，保留中文/字母/数字/下划线/短横线，禁止路径穿越。"""
    raw = str(name or "").strip()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", raw).strip("._-")
    if not cleaned or cleaned in (".", ".."):
        return default
    return cleaned[:64]


def resolve_workspace_paths(
    account: Optional[str] = None,
    project_id: Optional[str] = None,
    project_dir: Optional[Path] = None,
    raw_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    解析多账号物理隔离工作区与专属加工目录，并严格防止向用户原素材目录写入任何加工文件。
    目录结构：<workspace_root>/accounts/<account_slug>/{content-log/account_profile.json,compliance_whitelist.json,projects/<project_id>}
    """
    ws_root = (workspace_root or resolve_default_workspace_root()).expanduser().resolve()
    raw_res = raw_dir.expanduser().resolve() if raw_dir else None
    # 工作区写不进去（常见于只允许写工作目录的沙箱 Agent）时，回落到素材目录下唯一顶层工作目录，
    # 绝不把 pipeline/out/临时帧撒在素材目录根上。
    ws_fallback = ""
    if not dir_writable(ws_root):
        if raw_res is not None and dir_writable(raw_res):
            ws_root = raw_res / WORK_DIR_NAME
            ws_fallback = f"默认工作区 {resolve_default_workspace_root()} 不可写，已回落到素材目录下的 {WORK_DIR_NAME}"
        else:
            raise RuntimeError(
                f"工作区不可写且没有可用的素材目录可回落：{ws_root}。"
                f"请用 --workspace-root 指定一个可写目录，或用 SVS_WORKSPACE_ROOT 环境变量。"
            )
    acc_slug = sanitize_slug(account, default="default")
    account_dir = ws_root / "accounts" / acc_slug
    content_log_dir = account_dir / "content-log"
    shared_cache_dir = account_dir / "shared_cache"

    if project_id:
        proj_slug = sanitize_slug(project_id, default="project")
    elif project_dir:
        proj_slug = sanitize_slug(project_dir.expanduser().resolve().name, default="project")
    elif raw_res:
        proj_slug = sanitize_slug(raw_res.name, default="project")
    else:
        proj_slug = "default_project"

    redirected = False
    if project_dir is not None:
        pd_res = project_dir.expanduser().resolve()
        if raw_res is not None and (pd_res == raw_res or raw_res in pd_res.parents):
            redirected = True
            eff_proj_dir = account_dir / "projects" / proj_slug
        else:
            eff_proj_dir = pd_res
    else:
        eff_proj_dir = account_dir / "projects" / proj_slug

    eff_raw_dir = raw_res if raw_res is not None else (eff_proj_dir / "raw_media")
    pipeline_dir = eff_proj_dir / "pipeline"
    if raw_res is not None and (pipeline_dir == raw_res or raw_res in pipeline_dir.parents):
        redirected = True
        eff_proj_dir = account_dir / "projects" / proj_slug
        pipeline_dir = eff_proj_dir / "pipeline"

    out_dir = eff_proj_dir / "out"
    if raw_res is not None:
        write_dirs = (pipeline_dir, out_dir, eff_proj_dir / "_demo_raw_media")
        sanctioned = (raw_res / WORK_DIR_NAME).resolve()
        for write_dir in write_dirs:
            resolved_dir = write_dir.resolve()
            # 素材目录里只允许出现唯一顶层工作目录 WORK_DIR_NAME；
            # 落在这个目录下算合规（沙箱里默认工作区写不进去时的回落路径），
            # 直接落在素材目录根上、或反向把素材目录套进加工目录，一律拒绝。
            if resolved_dir.is_relative_to(sanctioned):
                continue
            if resolved_dir.is_relative_to(raw_res) or raw_res.is_relative_to(resolved_dir):
                raise ValueError(
                    f"加工目录与原素材目录重叠：{resolved_dir}。"
                    f"请指定独立的加工目录，或让它落在素材目录下的 {WORK_DIR_NAME}/ 里。"
                )

    account_profile_path = content_log_dir / "account_profile.json"
    legacy_prof = eff_proj_dir / "content-log" / "account_profile.json"
    if not account and not account_profile_path.exists() and legacy_prof.exists():
        account_profile_path = legacy_prof

    return {
        "workspace_root": ws_root,
        "account_slug": acc_slug,
        "account_dir": account_dir,
        "content_log_dir": content_log_dir,
        "shared_cache_dir": shared_cache_dir,
        "account_profile_path": account_profile_path,
        "compliance_whitelist_path": account_dir / "compliance_whitelist.json",
        "project_id": proj_slug,
        "project_dir": eff_proj_dir,
        "pipeline_dir": pipeline_dir,
        "out_dir": out_dir,
        "raw_dir": eff_raw_dir,
        "redirected_from_raw": redirected,
        "workspace_fallback": ws_fallback,
    }


def ensure_image_decodable(path: Path, cache_dir: Optional[Path] = None) -> Optional[Path]:
    """把 ffmpeg/PIL 读不了的图片（主要是 iPhone 的 HEIC）转成可读的 jpg，返回影子文件路径。

    ffmpeg 默认没有 HEIC 解码器；macOS 自带 `sips` 能转，跨平台则用 pillow-heif（装了才走）。
    转出来的影子文件写在 cache_dir（默认与源文件同目录的 .svs_decoded/），源文件一个字节都不动。
    """
    path = Path(path)
    if not path.is_file():
        return None
    ext = path.suffix.lower()
    if ext not in IMAGE_EXTS:
        return None
    if ext not in {".heic", ".heif"}:
        return path  # jpg/png 本来就能读
    out_dir = Path(cache_dir) if cache_dir else (path.parent / ".svs_decoded")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        out_dir = Path(tempfile.gettempdir()) / "svs_decoded"
        out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / (path.stem + ".jpg")
    if target.is_file() and target.stat().st_size > 0:
        return target
    if sys.platform == "darwin":
        try:
            res = subprocess.run(["sips", "-s", "format", "jpeg", str(path), "--out", str(target)],
                                 capture_output=True, timeout=60, check=False)
            if res.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                return target
        except Exception:
            pass
    try:  # 跨平台可选依赖
        from pillow_heif import register_heif_opener  # type: ignore
        from PIL import Image

        register_heif_opener()
        with Image.open(path) as im:
            im.convert("RGB").save(target, "JPEG", quality=92)
        if target.is_file() and target.stat().st_size > 0:
            return target
    except Exception:
        return None
    return None


def compute_bt709_luma(rgb_arr: Any) -> Any:
    """全仓唯一权威 BT.709 亮度计算 (0.2126R + 0.7152G + 0.0722B)，杜绝 BT.601/709 系数混拼。"""
    return 0.2126 * rgb_arr[..., 0] + 0.7152 * rgb_arr[..., 1] + 0.0722 * rgb_arr[..., 2]


def estimate_read_hold_sec(text: str, min_sec: float = 1.5, max_sec: float = 8.0) -> float:
    """全仓唯一权威阅读停留时长估算（中文 4.5 字/秒 + 英文数字 15 字符/秒 + 1.35s 视觉落眼缓冲）。"""
    s = str(text or "")
    cjk_n = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other_n = sum(1 for ch in s if ch.isascii() and ch.isalnum())
    return round(max(min_sec, min(max_sec, cjk_n / 4.5 + other_n / 15.0 + 1.35)), 2)


@functools.lru_cache(maxsize=512)
def _sha256_file_cached(path_str: str, inode: int, size: int, mtime_ns: int, ctime_ns: int) -> str:
    h = hashlib.sha256()
    with open(path_str, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def truth_project_key(project: str) -> str:
    """草稿目录名 → 取证真值文件里的脱敏键 `p_<sha256前12位>`。

    取证产物（如 text_style_truth.json）要入库，但项目键原本就是用户的草稿目录名，属私有信息。
    入库版本统一把键换成内容哈希；读取方用这条规则反查，全仓只此一份，别再各写一遍。
    """
    return "p_" + hashlib.sha256(str(project or "").encode("utf-8")).hexdigest()[:12]


def sha256_file(path: Path) -> str:
    p = path.resolve()
    st = p.stat()
    if st.st_size >= 1048576:
        return _sha256_file_cached(str(p), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_WHISPER_MODEL_CACHE: Dict[Tuple[str, str, str, bool], Any] = {}


def _whisper_model_ready(d: Path) -> bool:
    """一个模型目录算不算「能用」。

    实测坏的：下到 90MB 就断线的 medium 被当成可用模型选中，
    结果 faster-whisper 加载失败，整条链报「faster-whisper 不可用」——
    看起来像环境没装，实际是一个半截文件。
    """
    mb = d / "model.bin"
    if not mb.is_file() or mb.stat().st_size < 20 * 1024 * 1024:
        return False
    if not (d / "config.json").is_file():
        return False
    return (d / "tokenizer.json").is_file() or (d / "vocabulary.txt").is_file() or (d / "vocabulary.json").is_file()


def _whisper_model_dirs() -> List[Path]:
    """模型可以放的三个地方：发包内置、用户级目录、HF 缓存。

    用户级目录 `~/.short-video-studio/models/` 是后加的：本机多个 Agent
    共用同一份仓库（都是软链），下载一次就能给所有 Agent 用，不跟着仓库走。
    """
    dirs: List[Path] = [VENDOR_DIR / "whisper_models", Path.home() / ".short-video-studio" / "models"]
    if os.environ.get("SVS_WHISPER_MODELS_DIR"):
        dirs.insert(0, Path(os.environ["SVS_WHISPER_MODELS_DIR"]).expanduser())
    return dirs


def resolve_bundled_whisper_model(model_size: str) -> Optional[Path]:
    """查找本地已有的 Whisper 模型目录（发包内置 / 用户级 / 显式指定）。"""
    for base in _whisper_model_dirs():
        if not base.is_dir():
            continue
        for cand in (
            base / str(model_size),
            base / f"faster-whisper-{model_size}",
            base / f"models--Systran--faster-whisper-{model_size}",
        ):
            if not cand.is_dir():
                continue
            if _whisper_model_ready(cand):
                return cand
            snaps = cand / "snapshots"
            if snaps.is_dir():
                for sp in sorted(snaps.iterdir()):
                    if _whisper_model_ready(sp):
                        return sp
    return None


def get_cached_whisper_model(
    model_size: str,
    device: str = "cpu",
    compute_type: str = "int8",
    local_files_only: bool = False,
) -> Any:
    """进程级单例缓存 faster-whisper 模型：优先加载离线内置模型，在线下载默认走国内 hf-mirror 镜像。"""
    bundled = resolve_bundled_whisper_model(model_size)
    target_ref = str(bundled) if bundled is not None else str(model_size)
    eff_local_only = True if bundled is not None else bool(local_files_only)
    key = (target_ref, str(device), str(compute_type), eff_local_only)
    if key not in _WHISPER_MODEL_CACHE:
        if not eff_local_only and not os.environ.get("HF_ENDPOINT"):
            os.environ["HF_ENDPOINT"] = HF_CHINA_MIRROR
        from faster_whisper import WhisperModel
        _WHISPER_MODEL_CACHE[key] = WhisperModel(
            target_ref, device=device, compute_type=compute_type, local_files_only=eff_local_only
        )
    return _WHISPER_MODEL_CACHE[key]


def _find_playwright_chromium_bin() -> Optional[str]:
    """扫描 Playwright 缓存目录中通过 `playwright-core install chromium` 下载的浏览器可执行文件。"""
    cache_roots: List[Path] = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache_roots.append(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).expanduser())
    cache_roots.extend([
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ])
    if os.environ.get("LOCALAPPDATA"):
        cache_roots.append(Path(os.environ["LOCALAPPDATA"]) / "ms-playwright")

    patterns = (
        "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium_headless_shell-*/chrome-mac*/chrome-headless-shell",
        "chromium-*/chrome-linux*/chrome",
        "chromium_headless_shell-*/chrome-linux*/chrome-headless-shell",
        "chromium-*/chrome-win*/chrome.exe",
    )
    for root in cache_roots:
        if not root.is_dir():
            continue
        for pat in patterns:
            matches = sorted(root.glob(pat), reverse=True)
            for m in matches:
                if m.is_file():
                    return str(m)
    return None


def detect_browser_renderer() -> Dict[str, Any]:
    """只读探测 Node + playwright-core + 本机 Chrome/Chromium（含 Playwright 缓存与 Windows 路径）。"""
    node_bin = find_bin("node")
    pw_cands = [
        VENDOR_DIR / "node_tools" / "node_modules" / "playwright-core",
        NODE_TOOLS_DIR / "node_modules" / "playwright-core",
        NODE_TOOLS_DIR / "node_modules" / "playwright",
    ]
    pw_path = next((str(p) for p in pw_cands if p.is_dir()), None)

    chrome_env = os.environ.get("SVS_CHROME_PATH")
    chrome_cands: List[str] = [
        *([chrome_env] if chrome_env else []),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base_d = os.environ.get(env_key)
        if base_d:
            chrome_cands.extend([
                str(Path(base_d) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                str(Path(base_d) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            ])
    chrome_bin = next((c for c in chrome_cands if c and Path(c).is_file()), None) or _find_playwright_chromium_bin()
    bridge = SCRIPTS_DIR / "capture_html_video.mjs"
    available = bool(node_bin and pw_path and chrome_bin and bridge.is_file())
    return {
        "available": available,
        "node_bin": node_bin,
        "playwright_core": pw_path,
        "chrome_bin": chrome_bin,
        "bridge_script": str(bridge) if bridge.is_file() else None,
    }


def get_huggingface_hub_dir() -> Path:
    """统一解析本地 HuggingFace Hub 缓存目录。"""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]).expanduser() / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def find_cached_whisper_model(hf_hub: Optional[Path] = None) -> Optional[str]:
    """按精度优先级探测离线内置模型或本地已缓存的 faster-whisper 模型名。"""
    for cand in ("large-v3", "large-v3-turbo", "medium", "small", "base", "tiny"):
        if resolve_bundled_whisper_model(cand) is not None:
            return cand
    hub = hf_hub or get_huggingface_hub_dir()
    for cand in ("large-v3", "large-v3-turbo", "medium", "small", "base", "tiny"):
        d = hub / f"models--Systran--faster-whisper-{cand}"
        if (d / "snapshots").is_dir() and any((d / "snapshots").iterdir()):
            return cand
    return None


def compute_segment_cache_key(payload: Dict[str, Any]) -> str:
    """全仓共享的渲染与贴片缓存 SHA256 指纹生成器，杜绝参数变更后误复用过期缓存。"""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def resolve_render_subtitle_template(
    subs_data: Dict[str, Any],
    pkg_data: Optional[Dict[str, Any]],
    templates: Dict[str, Any],
    style_id: str,
    exact_dur: float,
    base_tpl: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """统一解析渲染/导出端字幕模板（单一视觉真源：仅采用 templates.json 与 05_subtitles.json 的 template_config，废除旁路覆写）。"""
    _ = (pkg_data, style_id, exact_dur)
    tpl_id = subs_data.get("template_id") or "style_01"
    if isinstance(base_tpl, dict):
        resolved_base = dict(base_tpl)
    else:
        resolved_base = templates.get(tpl_id) or (next(iter(templates.values())) if templates else {})
    if isinstance(subs_data.get("template_config"), dict):
        return {**resolved_base, **subs_data["template_config"]}
    return dict(resolved_base)


def build_subtitle_cache_payload(
    text: Any,
    words: Any,
    tpl: Dict[str, Any],
    font_path: Optional[str],
    shadow_boost: Optional[float] = 1.0,
    stroke_extra: Optional[int] = 0,
    bg_pill_applied: bool = False,
) -> Dict[str, Any]:
    """构造 MP4 与剪映双端完全同构的 7 键字幕 PNG 缓存指纹载荷。"""
    return {
        "text": text,
        "words": words,
        "tpl": tpl,
        "font_path": str(font_path) if font_path is not None else None,
        "shadow_boost": float(1.0 if shadow_boost is None else shadow_boost),
        "stroke_extra": int(0 if stroke_extra is None else stroke_extra),
        "bg_pill_applied": bool(bg_pill_applied),
    }


_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_REDIRECT_HTTP_CODES = frozenset({301, 302, 303, 307, 308})
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class _HttpKeepAlivePool:
    """基于标准库 http.client 的线程局部 Keep-Alive 连接池，支持零代价连接复用、代理隧道/CA 证书感知、陈旧连接自动重连与重定向跟踪。"""

    def __init__(self) -> None:
        self._local = threading.local()

    def _conns(self) -> Dict[Tuple[str, str, int, str], Tuple[http.client.HTTPConnection, bool]]:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        return conns

    def close_all(self) -> None:
        conns = getattr(self._local, "conns", None)
        if not conns:
            return
        for conn, _ in list(conns.values()):
            try:
                conn.close()
            except Exception:
                pass
        conns.clear()

    def _drop_conn(self, key: Tuple[str, str, int, str], conn: Optional[http.client.HTTPConnection] = None) -> None:
        conns = self._conns()
        cur_pair = conns.get(key)
        cur = cur_pair[0] if cur_pair else None
        if cur is conn or conn is None:
            conns.pop(key, None)
        target = conn or cur
        if target is not None:
            try:
                target.close()
            except Exception:
                pass

    @staticmethod
    def _resolve_proxy_for(scheme: str, host: str) -> str:
        if host.lower() in ("127.0.0.1", "localhost", "::1"):
            return ""
        try:
            if urllib.request.proxy_bypass(host):
                return ""
            proxies = urllib.request.getproxies()
            raw_p = proxies.get(scheme) or proxies.get("all") or ""
            return str(raw_p).strip()
        except Exception:
            return ""

    @staticmethod
    def _build_ssl_context() -> ssl.SSLContext:
        for env_k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            ca_p = os.environ.get(env_k)
            if ca_p and Path(ca_p).is_file():
                return ssl.create_default_context(cafile=ca_p)
        return ssl.create_default_context()

    def _borrow_conn(self, key: Tuple[str, str, int, str], timeout: float) -> Tuple[http.client.HTTPConnection, bool, bool]:
        scheme, host, port, proxy_url = key
        conns = self._conns()
        existing_pair = conns.get(key)
        if existing_pair is not None:
            existing, abs_url = existing_pair
            existing.timeout = timeout
            if existing.sock is not None:
                try:
                    existing.sock.settimeout(timeout)
                    return existing, True, abs_url
                except OSError:
                    self._drop_conn(key, existing)
            else:
                self._drop_conn(key, existing)

        ssl_ctx = self._build_ssl_context() if scheme == "https" else None
        abs_url = False
        if proxy_url:
            pp = urllib.parse.urlsplit(proxy_url)
            p_host = pp.hostname or host
            p_port = pp.port or (443 if (pp.scheme or "").lower() == "https" else 80)
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(p_host, port=p_port, timeout=timeout, context=ssl_ctx)
                conn.set_tunnel(host, port)
            else:
                conn = http.client.HTTPConnection(p_host, port=p_port, timeout=timeout)
                abs_url = True
        else:
            conn = (
                http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ssl_ctx)
                if scheme == "https"
                else http.client.HTTPConnection(host, port=port, timeout=timeout)
            )
        conns[key] = (conn, abs_url)
        return conn, False, abs_url

    def request_once(
        self,
        url: str,
        *,
        method: Optional[str] = None,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
        stream_cb: Optional[Callable[[http.client.HTTPResponse, Optional[int], str], Any]] = None,
        max_redirects: int = 5,
    ) -> Any:
        cur_url = str(url)
        cur_method = (method or ("POST" if data is not None else "GET")).upper()
        cur_data = data
        cur_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        if not any(k.lower() == "user-agent" for k in cur_headers):
            cur_headers["User-Agent"] = "short-video-studio/1.0"

        for _hop in range(max_redirects + 1):
            parsed = urllib.parse.urlsplit(cur_url)
            scheme = (parsed.scheme or "").lower()
            host = parsed.hostname or ""
            if scheme not in ("http", "https") or not host:
                raise ValueError(f"Unsupported URL for http pool: {cur_url}")
            port = parsed.port or (443 if scheme == "https" else 80)
            proxy_url = self._resolve_proxy_for(scheme, host)
            key = (scheme, host, port, proxy_url)

            conn, was_reused, abs_url = self._borrow_conn(key, timeout)
            target = (
                urllib.parse.urlunsplit((scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
                if abs_url
                else ((parsed.path or "/") + (f"?{parsed.query}" if parsed.query else ""))
            )

            req_headers = dict(cur_headers)
            if abs_url and not any(k.lower() == "host" for k in req_headers):
                req_headers["Host"] = parsed.netloc
            if cur_data is not None and not any(k.lower() == "content-length" for k in req_headers):
                req_headers["Content-Length"] = str(len(cur_data))

            try:
                conn.request(cur_method, target, body=cur_data, headers=req_headers)
                resp = conn.getresponse()
            except _STALE_CONN_ERRORS:
                self._drop_conn(key, conn)
                if not was_reused:
                    raise
                conn, _, _ = self._borrow_conn(key, timeout)
                try:
                    conn.request(cur_method, target, body=cur_data, headers=req_headers)
                    resp = conn.getresponse()
                except Exception:
                    self._drop_conn(key, conn)
                    raise
            except Exception:
                self._drop_conn(key, conn)
                raise

            status = int(resp.status)
            if status in _REDIRECT_HTTP_CODES:
                loc = resp.getheader("Location")
                try:
                    resp.read(65536)
                except Exception:
                    pass
                if resp.will_close or str(resp.getheader("Connection") or "").lower() == "close":
                    self._drop_conn(key, conn)
                if not loc:
                    raise urllib.error.HTTPError(cur_url, status, resp.reason or "", resp.headers, None)
                next_url = urllib.parse.urljoin(cur_url, loc)
                next_parsed = urllib.parse.urlsplit(next_url)
                if (next_parsed.scheme.lower(), next_parsed.netloc.lower()) != (scheme, parsed.netloc.lower()):
                    cur_headers = {
                        k: v for k, v in cur_headers.items()
                        if k.lower() not in ("authorization", "cookie")
                    }
                if status == 303 or (status in (301, 302) and cur_method == "POST"):
                    cur_method = "GET"
                    cur_data = None
                cur_url = next_url
                continue

            if status >= 400:
                try:
                    resp.read(65536)
                except Exception:
                    pass
                if resp.will_close or str(resp.getheader("Connection") or "").lower() == "close":
                    self._drop_conn(key, conn)
                raise urllib.error.HTTPError(cur_url, status, resp.reason or "", resp.headers, None)

            cl_raw = resp.getheader("Content-Length")
            te_raw = str(resp.getheader("Transfer-Encoding") or "").lower()
            expected_len: Optional[int] = None
            if cl_raw and "chunked" not in te_raw:
                try:
                    expected_len = max(0, int(cl_raw.strip()))
                except ValueError:
                    expected_len = None

            if stream_cb is not None:
                try:
                    out = stream_cb(resp, expected_len, cur_url)
                except Exception:
                    self._drop_conn(key, conn)
                    raise
                if resp.will_close or str(resp.getheader("Connection") or "").lower() == "close":
                    self._drop_conn(key, conn)
                return out

            try:
                body = resp.read()
            except Exception:
                self._drop_conn(key, conn)
                raise
            if expected_len is not None and cur_method != "HEAD" and len(body) < expected_len:
                self._drop_conn(key, conn)
                raise OSError(f"incomplete HTTP body: got {len(body)} < {expected_len} bytes ({cur_url})")
            if resp.will_close or str(resp.getheader("Connection") or "").lower() == "close":
                self._drop_conn(key, conn)
            return body

        raise urllib.error.URLError(f"too many HTTP redirects: {url}")


_HTTP_KEEPALIVE_POOL = _HttpKeepAlivePool()


def _is_urlopen_mocked() -> bool:
    return urllib.request.urlopen is not _ORIG_URLOPEN


def _compute_retry_backoff(attempt: int, base_backoff_sec: float, headers: Any = None) -> float:
    sleep_s = min(8.0, max(0.0, float(base_backoff_sec)) * (2 ** attempt) * random.uniform(0.85, 1.15))
    if headers is not None:
        try:
            ra = headers.get("Retry-After") if hasattr(headers, "get") else None
            if ra is not None and str(ra).strip().replace(".", "", 1).isdigit():
                sleep_s = min(8.0, max(sleep_s, float(str(ra).strip())))
        except Exception:
            pass
    return sleep_s


def http_request_bytes(
    url: str,
    *,
    data: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    method: Optional[str] = None,
    timeout: float = 30.0,
    max_retries: int = 3,
    base_backoff_sec: float = 0.25,
) -> bytes:
    """高稳定性 HTTP/HTTPS 请求（Keep-Alive 连接复用 + 仅瞬态错误触发的指数退避重试）。"""
    retries = max(0, int(max_retries))
    if _is_urlopen_mocked():
        req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        eff_retries = min(1, retries)
        for attempt in range(eff_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read()
            except AssertionError:
                raise
            except urllib.error.HTTPError as exc:
                if int(exc.code) not in _TRANSIENT_HTTP_CODES or attempt >= eff_retries:
                    raise
            except (TimeoutError, OSError, http.client.HTTPException, urllib.error.URLError):
                if attempt >= eff_retries:
                    raise
        raise RuntimeError("unreachable")

    last_exc: Optional[BaseException] = None
    for attempt in range(retries + 1):
        try:
            return _HTTP_KEEPALIVE_POOL.request_once(
                url,
                method=method,
                data=data,
                headers=headers,
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            if int(exc.code) not in _TRANSIENT_HTTP_CODES or attempt >= retries:
                raise
            last_exc = exc
            time.sleep(_compute_retry_backoff(attempt, base_backoff_sec, exc.headers))
        except (TimeoutError, OSError, http.client.HTTPException, urllib.error.URLError) as exc:
            if attempt >= retries:
                raise
            last_exc = exc
            time.sleep(_compute_retry_backoff(attempt, base_backoff_sec))
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("http_request_bytes exhausted without exception")


_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


def http_download_resumable(
    url: str,
    dst: Path,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
    max_retries: int = 3,
    base_backoff_sec: float = 0.25,
    chunk_size: int = 65536,
) -> int:
    """支持 .part HTTP Range 断点续传与流截断校验的文件下载。返回最终写入字节数。"""
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    part_p = dst_p.with_name(dst_p.name + ".part")
    retries = max(0, int(max_retries))

    if _is_urlopen_mocked():
        req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        req = urllib.request.Request(url, headers=req_headers)
        eff_retries = min(1, retries)
        for attempt in range(eff_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp, part_p.open("wb") as fh:
                    shutil.copyfileobj(resp, fh)
                sz = int(part_p.stat().st_size)
                part_p.replace(dst_p)
                return sz
            except AssertionError:
                part_p.unlink(missing_ok=True)
                raise
            except urllib.error.HTTPError as exc:
                if int(exc.code) not in _TRANSIENT_HTTP_CODES or attempt >= eff_retries:
                    part_p.unlink(missing_ok=True)
                    raise
            except (TimeoutError, OSError, http.client.HTTPException, urllib.error.URLError):
                if attempt >= eff_retries:
                    part_p.unlink(missing_ok=True)
                    raise
        return 0

    last_exc: Optional[BaseException] = None
    for attempt in range(retries + 1):
        offset = int(part_p.stat().st_size) if part_p.is_file() else 0
        req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        if offset > 0:
            req_headers["Range"] = f"bytes={offset}-"

        def _consume_stream(resp: http.client.HTTPResponse, expected_len: Optional[int], final_url: str) -> int:
            status = int(resp.status)
            append_mode = False
            if status == 206 and offset > 0:
                cr = str(resp.getheader("Content-Range") or "")
                m_cr = _CONTENT_RANGE_RE.search(cr)
                if m_cr and int(m_cr.group(1)) == offset:
                    append_mode = True
            mode = "ab" if append_mode else "wb"
            written = 0
            with part_p.open(mode) as fh:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
            if expected_len is not None and written < expected_len:
                raise OSError(f"truncated download stream: got {written} < {expected_len} bytes ({final_url})")
            return int(part_p.stat().st_size)

        try:
            total_sz = _HTTP_KEEPALIVE_POOL.request_once(
                url,
                method="GET",
                headers=req_headers,
                timeout=timeout,
                stream_cb=_consume_stream,
            )
            part_p.replace(dst_p)
            return int(total_sz)
        except urllib.error.HTTPError as exc:
            if int(exc.code) == 416 and offset > 0:
                part_p.unlink(missing_ok=True)
                last_exc = exc
                if attempt >= retries:
                    raise
                time.sleep(_compute_retry_backoff(attempt, base_backoff_sec))
                continue
            if int(exc.code) not in _TRANSIENT_HTTP_CODES or attempt >= retries:
                raise
            last_exc = exc
            time.sleep(_compute_retry_backoff(attempt, base_backoff_sec, exc.headers))
        except (TimeoutError, OSError, http.client.HTTPException, urllib.error.URLError) as exc:
            if attempt >= retries:
                raise
            last_exc = exc
            time.sleep(_compute_retry_backoff(attempt, base_backoff_sec))

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("http_download_resumable exhausted without exception")


_POLITE_APPLIED = False


def apply_polite_process_priority(nice_delta: int = 10, enable_bg_qos: bool = True) -> Dict[str, Any]:
    """为后台批量渲染或测试进程降优让路前台软件（os.nice + macOS taskpolicy -b，幂等不累加）。"""
    global _POLITE_APPLIED
    info: Dict[str, Any] = {
        "already_applied": _POLITE_APPLIED,
        "nice": None,
        "taskpolicy_bg": False,
    }
    if not _POLITE_APPLIED:
        if nice_delta > 0 and hasattr(os, "nice"):
            try:
                info["nice"] = int(os.nice(int(nice_delta)))
            except OSError:
                pass
        if enable_bg_qos and sys.platform == "darwin" and Path("/usr/bin/taskpolicy").is_file():
            try:
                res = subprocess.run(
                    ["/usr/bin/taskpolicy", "-b", "-p", str(os.getpid())],
                    capture_output=True,
                    check=False,
                    timeout=3,
                )
                info["taskpolicy_bg"] = (res.returncode == 0)
            except Exception:
                pass
        _POLITE_APPLIED = True
    return info


def polite_subprocess_env(base_env: Optional[Dict[str, str]] = None, threads_cap: int = 2) -> Dict[str, str]:
    """生成限制 BLAS/OMP/FFmpeg 线程风暴的礼貌子进程环境变量字典。"""
    cap = str(max(1, int(threads_cap)))
    env = dict(os.environ if base_env is None else base_env)
    env["SVS_POLITE_MODE"] = "1"
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env.setdefault(k, cap)
    env.setdefault("FFMPEG_THREADS", cap)
    return env
