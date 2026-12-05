#!/usr/bin/env python3
"""
[Step 1: 素材规整 + 标准 Camera CST 色彩空间还原 + 10-bit 中间管线 + 智能重构图 + 物理几何仿射映射]
v6 升级：
1. 彻底移除伪 Log 拍脑袋 eq 调参，接入 5 套白皮书数学自研标准 Camera CST 3D .cube LUT
   (Apple Log / S-Log3 / D-Log M / V-Log / HLG -> Rec.709，四面体插值 lut3d=interp=tetrahedral)
   与 HDR zscale + tonemap=bt2390（含 FFmpeg 9.0.2 安全分级降级）。
2. 全链路内部采用高位深处理（lut3d 段 gbrpf32le + 缩放裁切段 yuv420p10le）防止 8-bit 断层，
   末步默认优雅收口 8-bit yuv420p（可选 --bit-depth 10 直通 yuv420p10le）。
3. 基于 inventory 的 faces / saliency_bbox 智能计算横转竖重构图重心 (crop_x_frac / crop_y_frac)，彻底避免三分法人物裁出画面。
4. 音频流强制 `-af aresample=async=1:first_pts=0` 对齐 PTS 并自动拯救单边故障无线麦，杜绝 VFR/非零偏移引起的声画漂移。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from platform_probe import fps_mode_args
from common import (
    ASSETS_DIR,
    AUDIO_EXTS,
    BT709_FFMPEG_ARGS,
    BT709_VF_SUFFIX,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    MEDIA_EXTS,
    WORK_DIR_NAME,
    compute_centered_crop_frac,
    compute_crop_transform,
    detect_vfr_hdr,
    estimate_task_eta,
    fast_media_fingerprint,
    ffmpeg_has_filter,
    ffprobe_media,
    find_bin,
    is_voiceover_audio_file,
    link_or_copy,
    map_eye_anchor_to_crop,
    map_norm_bbox_to_crop,
    maybe_reexec_in_venv,
    parse_video_stream_geometry,
    pick_preferred_audio_stream,
    read_json,
    read_wav_as_48k_stereo,
    rescue_stereo_channels,
    run_cmd,
    write_json,
    write_wav_48k_stereo,
)

CST_LUT_DIR = ASSETS_DIR / "luts" / "cst"
AVF_DOVI_SWIFT_PATH = SCRIPTS_ROOT / "avf_dovi_to_sdr.swift"
_AVF_DOVI_COMPILE_LOCK = threading.Lock()
_AVF_DOVI_BIN_CACHE: Optional[Path] = None
_AVF_DOVI_TRIED = False

# 标准相机 Log / HLG -> 内置 CC0 Camera CST .cube 映射
CST_PROFILE_FILES: Dict[str, str] = {
    "apple_log": "apple_log_to_rec709.cube",
    "slog3": "slog3_to_rec709.cube",
    "dlog_m": "dlog_m_to_rec709.cube",
    "vlog": "vlog_to_rec709.cube",
    "hlg": "hlg_to_rec709.cube",
    # 其余常见通用相机 Log 映射至最接近的中性对数还原 LUT，避免退化为硬调 eq
    "clog": "dlog_m_to_rec709.cube",
    "flog": "vlog_to_rec709.cube",
    "nlog": "slog3_to_rec709.cube",
    "generic_log": "dlog_m_to_rec709.cube",
}

_LOG_PROFILE_ALIASES: Dict[str, str] = {
    "apple_log": "apple_log",
    "applelog": "apple_log",
    "slog3": "slog3",
    "slog2": "slog3",
    "slog": "slog3",
    "s_log3": "slog3",
    "s_log2": "slog3",
    "s_log": "slog3",
    "dlog_m": "dlog_m",
    "d_log_m": "dlog_m",
    "dlog": "dlog_m",
    "d_log": "dlog_m",
    "vlog": "vlog",
    "v_log": "vlog",
    "hlg": "hlg",
    "arib_std_b67": "hlg",
    "clog": "clog",
    "clog2": "clog",
    "clog3": "clog",
    "c_log": "clog",
    "flog": "flog",
    "flog2": "flog",
    "f_log": "flog",
    "nlog": "nlog",
    "n_log": "nlog",
    "generic_log": "generic_log",
}

_NON_HLG_CAMERA_LOGS = frozenset({"apple_log", "slog3", "dlog_m", "vlog", "clog", "flog", "nlog", "generic_log"})

_AROLL_DIR_HINTS = ("口播", "主讲", "人声", "说话", "aroll", "a_roll", "talk", "host", "speech")
_BROLL_DIR_HINTS = ("素材", "空镜", "特写", "环境", "补拍", "画面", "产品", "broll", "b_roll", "sucai", "cutaway")


def _detect_folder_role_hint(src: Path, root_dir: Optional[Path] = None) -> Optional[str]:
    parts: List[str] = []
    if root_dir is not None:
        try:
            parts = list(src.resolve().relative_to(root_dir.resolve()).parts[:-1])
        except Exception:
            parts = [src.parent.name]
    else:
        parts = [src.parent.name]
    joined = "/".join(parts).lower()
    if any(k in joined for k in _BROLL_DIR_HINTS):
        return "b_roll"
    if any(k in joined for k in _AROLL_DIR_HINTS):
        return "a_roll"
    return None


def _hardlink_or_symlink(src: Path, dst: Path) -> None:
    """优先使用同盘硬链接零空间占用复用素材，跨盘降级软链接，最后才回退拷贝。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        try:
            if dst.resolve() == src.resolve():
                return
        except Exception:
            pass
        dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
        return
    except OSError:
        pass
    try:
        os.symlink(src.resolve(), dst)
        return
    except OSError:
        link_or_copy(src, dst)


def canonical_log_profile(raw: Optional[str]) -> Optional[str]:
    """将各类相机 Log / HLG 名称规范化为标准路由键。"""
    if not raw:
        return None
    s = re.sub(r"[^a-z0-9]+", "_", str(raw).strip().lower()).strip("_")
    if not s:
        return None
    if s in _LOG_PROFILE_ALIASES:
        return _LOG_PROFILE_ALIASES[s]
    if "apple" in s and "log" in s:
        return "apple_log"
    if "slog" in s or "s_log" in s or "sgamut" in s:
        return "slog3"
    if "dlog" in s or "d_log" in s or "dgamut" in s:
        return "dlog_m"
    if "vlog" in s or "v_log" in s or "vgamut" in s:
        return "vlog"
    if "hlg" in s or "arib_std_b67" in s:
        return "hlg"
    if "clog" in s or "c_log" in s:
        return "clog"
    if "flog" in s or "f_log" in s:
        return "flog"
    if "nlog" in s or "n_log" in s:
        return "nlog"
    if "log" in s:
        return "generic_log"
    return None


# 严格词边界正则：精确匹配专业相机 Log 曲线，杜绝误杀日常 Rec.709（如 daily_vlog / dialog / slogan / unclog / analog）
_RE_APPLE_LOG_EXPLICIT = re.compile(r"(?<![a-z])apple[-_ ]?log(?![a-z])")
_RE_APPLE_HINT = re.compile(r"(?<![a-z])apple(?![a-z])")
_RE_STANDALONE_LOG_TAG = re.compile(r"camera\.log|(?<![a-z])log(?:[-_]?profile|[-_]?gamma)?(?![a-z])")
_RE_SLOG = re.compile(r"(?<![a-z])s[-_]?log[23]?(?![a-z])|(?<![a-z])s[-_]?gamut3?(?:[-_.]?cine)?(?![a-z])")
_RE_DLOG = re.compile(r"(?<![a-z])d[-_]?log(?:[-_ ]?m)?(?![a-z])|(?<![a-z])d[-_]?gamut(?![a-z])")
_RE_VLOG_DASH = re.compile(r"(?<![a-z])v[-_]log(?![a-z])|(?<![a-z])v[-_]?gamut(?![a-z])")
_RE_VLOG_CAMEL = re.compile(r"(?<![A-Za-z])VLog(?![a-z])")
_RE_PANASONIC_HINT = re.compile(r"(?<![a-z])(?:panasonic|lumix)(?![a-z])")
_RE_CLOG = re.compile(r"(?<![a-z])c[-_]?log[23]?(?![a-z])")
_RE_FLOG = re.compile(r"(?<![a-z])f[-_]?log2?(?![a-z])")
_RE_NLOG = re.compile(r"(?<![a-z])n[-_]?log(?![a-z])")
_RE_HLG_WORD = re.compile(r"(?<![a-z])(?:arib[-_]?std[-_]?b67|hlg)(?![a-z])")
_RE_GENERIC_LOG_TAG = re.compile(r"(?<![a-z])log(?:[-_]?profile|[-_]?flat|[-_]?gamma|[-_]?c|[-_]?rec709)(?![a-z])")


def detect_camera_log_profile(
    meta: Dict[str, Any],
    vh: Optional[Dict[str, Any]] = None,
    src: Optional[Path] = None,
    shot_meta: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """综合 ffprobe 元数据、shot_meta 与文件名线索精确识别相机 Log / HLG 曲线（严防误杀普通 Rec.709）。"""
    if isinstance(shot_meta, dict):
        for k in ("log_profile", "source_log_profile", "color_profile"):
            canon = canonical_log_profile(shot_meta.get(k))
            if canon:
                return canon

    vh_info = vh if isinstance(vh, dict) else (detect_vfr_hdr(meta) if meta else {})
    v_stream = vh_info.get("v_stream") or next(
        (s for s in (meta.get("streams") or []) if s.get("codec_type") == "video"), {}
    )
    trc = str(vh_info.get("color_transfer") or v_stream.get("color_transfer") or "").lower()
    primaries = str(vh_info.get("color_primaries") or v_stream.get("color_primaries") or "").lower()
    c_space = str(vh_info.get("color_space") or v_stream.get("color_space") or "").lower()

    raw_tags_parts: List[str] = []
    for d in ((meta.get("format") or {}).get("tags") or {}, v_stream.get("tags") or {}):
        if isinstance(d, dict):
            for k, v in d.items():
                raw_tags_parts.append(f"{k}:{v}")
    raw_tags_blob = " ".join(raw_tags_parts) + f" {trc} {primaries} {c_space}"
    tags_blob = raw_tags_blob.lower()
    raw_fname = src.name if src is not None else ""
    raw_combined = f"{raw_tags_blob} {raw_fname}"
    combined = raw_combined.lower()

    # 1) 优先识别显式相机 Log（严格英文字母词边界，防止带 bt2020 的 Apple Log / S-Log3 误走 PQ，也绝不误杀日常 vlog/dialog/slogan）
    if _RE_APPLE_LOG_EXPLICIT.search(combined) or (
        _RE_APPLE_HINT.search(combined) and _RE_STANDALONE_LOG_TAG.search(combined)
    ):
        return "apple_log"
    if _RE_SLOG.search(combined):
        return "slog3"
    if _RE_DLOG.search(combined):
        return "dlog_m"
    if (
        _RE_VLOG_DASH.search(combined)
        or _RE_VLOG_CAMEL.search(raw_combined)
        or (_RE_PANASONIC_HINT.search(combined) and _RE_STANDALONE_LOG_TAG.search(combined))
    ):
        return "vlog"
    if _RE_CLOG.search(combined):
        return "clog"
    if _RE_FLOG.search(combined):
        return "flog"
    if _RE_NLOG.search(combined):
        return "nlog"

    # 2) 仅当 meta 为空而调用方显式透传 vh["log_profile"] 时才采纳（避免 common.detect_vfr_hdr 的裸子串规则误杀）
    if not meta and isinstance(vh, dict):
        canon_vh = canonical_log_profile(vh.get("log_profile"))
        if canon_vh:
            return canon_vh

    # 3) 识别 HLG（与 PQ smpte2084 明确分离）
    if ("arib-std-b67" in trc or "hlg" in trc or _RE_HLG_WORD.search(tags_blob)) and "smpte2084" not in trc:
        return "hlg"

    # 4) 兜底检测元数据中显式通用 Log 标记（如 log_profile / log_flat / log_gamma）
    if _RE_GENERIC_LOG_TAG.search(tags_blob):
        return "generic_log"
    return None


def resolve_cst_lut_path(
    log_profile: Optional[str],
    *,
    cst_dir: Optional[Path] = None,
    must_exist: bool = True,
    auto_generate: bool = False,
) -> Optional[Path]:
    """按 log_profile 路由至内置标准 Camera CST .cube LUT（assets/luts/cst/<profile>_to_rec709.cube）。"""
    canon = canonical_log_profile(log_profile)
    if not canon:
        return None
    filename = CST_PROFILE_FILES.get(canon)
    if not filename:
        return None
    base_dir = Path(cst_dir) if cst_dir is not None else CST_LUT_DIR
    candidate = base_dir / filename
    if candidate.is_file() and candidate.stat().st_size > 128:
        return candidate
    if auto_generate:
        try:
            dev_dir = Path(__file__).resolve().parents[2] / "dev_tools"
            if dev_dir.is_dir() and str(dev_dir) not in sys.path:
                sys.path.insert(0, str(dev_dir))
            from generate_camera_cst_luts import ensure_cst_lut  # type: ignore

            # 映射通用别名至 5 套核心标准名
            gen_key = Path(filename).stem.replace("_to_rec709", "")
            generated = ensure_cst_lut(gen_key, cst_dir=base_dir, size=33)
            if generated.is_file() and generated.stat().st_size > 128:
                return generated
        except Exception:
            pass
    return None if must_exist else candidate


def _escape_ffmpeg_filter_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/").replace("'", "\\'").replace(":", "\\:")


def _build_hdr_prefix(prefer_bt2390: bool = True) -> str:
    """HDR (PQ / 无 LUT 时的 HLG) -> Rec.709 色彩管理前缀，默认优先 zscale + tonemap=bt2390。"""
    if ffmpeg_has_filter("zscale") and ffmpeg_has_filter("tonemap"):
        tm = "bt2390" if prefer_bt2390 else "hable"
        return (
            f"zscale=t=linear:npl=100,format=gbrpf32le,"
            f"zscale=p=bt709,tonemap=tonemap={tm}:desat=0,"
            f"zscale=t=bt709:m=bt709:r=tv,format=yuv420p10le,"
        )
    if ffmpeg_has_filter("zscale"):
        return "zscale=t=bt709:m=bt709:p=bt709:r=tv,format=yuv420p10le,"
    return "colorspace=all=bt709:iall=bt2020:fast=1,format=yuv420p10le,"


def _build_log_fallback_prefix() -> str:
    """当 .cube 文件尚未生成或 ffmpeg 缺少 lut3d 时的安全单调曲线兜底（零拍脑袋 eq 调参）。"""
    if ffmpeg_has_filter("curves"):
        return "format=yuv420p10le,curves=all='0/0 0.10/0.02 0.42/0.43 0.75/0.84 1/1':interp=pchip,"
    return "format=yuv420p10le,"


def _bt709_vf_tail(bit_depth: int = 8) -> str:
    """末步色彩封装链：默认 8-bit yuv420p（保持全平台兼容），bit_depth=10 直通 yuv420p10le。"""
    if int(bit_depth) == 10:
        return (
            "setsar=1,scale=out_color_matrix=bt709:out_range=tv,"
            "format=yuv420p10le,"
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        )
    return ",".join(BT709_VF_SUFFIX)


def _bt709_encode_args(bit_depth: int = 8) -> List[str]:
    """与 _bt709_vf_tail 匹配的 FFmpeg 输出像素格式与色彩空间标签参数。"""
    if int(bit_depth) == 10:
        return [
            "-pix_fmt", "yuv420p10le",
            "-color_range", "tv",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
        ]
    return list(BT709_FFMPEG_ARGS)


def detect_dolby_vision(meta: Dict[str, Any]) -> bool:
    """识别视频流是否携带 Dolby Vision (Profile 8.4/5/8.1 等) 或 Apple HLG HDR 元数据/标签。"""
    if not isinstance(meta, dict):
        return False
    v_stream = next(
        (s for s in (meta.get("streams") or []) if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if not isinstance(v_stream, dict):
        return False
    tag = str(v_stream.get("codec_tag_string") or "").strip().lower()
    if tag in {"dvh1", "dvhe", "dva1", "dvav"}:
        return True
    has_amve = False
    for sd in (v_stream.get("side_data_list") or []):
        if not isinstance(sd, dict):
            continue
        sd_type = str(sd.get("side_data_type") or "").strip().lower()
        if "dovi" in sd_type or "dolby vision" in sd_type or "dv_profile" in sd:
            return True
        if "ambient viewing environment" in sd_type:
            has_amve = True
    # 兜底覆盖被 ffmpeg -c copy 预切剥离 DOVI side_data、但保留 Apple HLG(arib-std-b67 + amve/Apple make) 的素材
    trc = str(v_stream.get("color_transfer") or "").strip().lower()
    if "arib-std-b67" in trc:
        fmt_tags = (meta.get("format") or {}).get("tags") or {}
        make_val = str(fmt_tags.get("com.apple.quicktime.make") or fmt_tags.get("make") or "").strip().lower()
        if has_amve or make_val == "apple":
            return True
    return False


def _ensure_avf_dovi_binary() -> Optional[Path]:
    """macOS 下按源码哈希按需编译原生 AVFoundation 杜比视界解码器到用户缓存目录；非 macOS 返回 None。"""
    global _AVF_DOVI_BIN_CACHE, _AVF_DOVI_TRIED
    if sys.platform != "darwin" or os.environ.get("SVS_DISABLE_AVF_DOVI", "").strip().lower() in ("1", "true", "yes"):
        return None
    if _AVF_DOVI_BIN_CACHE is not None and _AVF_DOVI_BIN_CACHE.is_file():
        return _AVF_DOVI_BIN_CACHE
    with _AVF_DOVI_COMPILE_LOCK:
        if _AVF_DOVI_BIN_CACHE is not None and _AVF_DOVI_BIN_CACHE.is_file():
            return _AVF_DOVI_BIN_CACHE
        if _AVF_DOVI_TRIED:
            return None
        _AVF_DOVI_TRIED = True
        if not AVF_DOVI_SWIFT_PATH.is_file():
            return None
        swiftc = find_bin("swiftc")
        if not swiftc:
            return None
        try:
            src_hash = hashlib.sha256(AVF_DOVI_SWIFT_PATH.read_bytes()).hexdigest()[:12]
        except Exception:
            return None
        cache_dirs = [
            Path.home() / ".short-video-studio" / "bin",
            Path(tempfile.gettempdir()) / "svs_bin",
        ]
        for cdir in cache_dirs:
            try:
                cdir.mkdir(parents=True, exist_ok=True)
                target = cdir / f"avf_dovi_to_sdr_{src_hash}"
                if target.is_file() and os.access(target, os.X_OK):
                    _AVF_DOVI_BIN_CACHE = target
                    return target
                tmp_out = cdir / f".avf_dovi_to_sdr_{src_hash}.{os.getpid()}.{threading.get_ident()}.tmp"
                res = run_cmd([swiftc, "-O", str(AVF_DOVI_SWIFT_PATH), "-o", str(tmp_out)], check=False)
                if res.returncode == 0 and tmp_out.is_file():
                    os.replace(tmp_out, target)
                    _AVF_DOVI_BIN_CACHE = target
                    return target
                try:
                    tmp_out.unlink(missing_ok=True)
                except Exception:
                    pass
            except Exception:
                continue
        return None


def build_normalize_vf_chain(
    crop_tx: Dict[str, Any],
    *,
    was_hdr: bool = False,
    log_profile: Optional[str] = None,
    bit_depth: int = 8,
    cst_dir: Optional[Path] = None,
    prefer_bt2390: bool = True,
    is_dolby_vision: bool = False,
    use_avf_dovi: bool = False,
) -> Dict[str, Any]:
    """构建 Step 1 完整色彩管理 + 高位深中间管线 + 缩放裁切 + 封装滤镜链。"""
    eff_bit_depth = 10 if int(bit_depth) == 10 else 8
    canon_log = canonical_log_profile(log_profile)
    cst_lut = resolve_cst_lut_path(canon_log, cst_dir=cst_dir, must_exist=True) if canon_log else None
    has_lut3d = ffmpeg_has_filter("lut3d")

    cst_lut_applied: Optional[str] = None
    cst_method = "none"
    hdr_tonemapped = False
    intermediate_bit_depth = 10
    color_prefix = "format=yuv420p10le,"

    if is_dolby_vision and use_avf_dovi:
        # macOS 原生 AVFoundation 已解析 Dolby Vision RPU -> 10-bit SDR BT.709，滤镜链仅保持 10-bit 直通
        color_prefix = "format=yuv420p10le,"
        cst_method = "avf_dovi_sdr"
        hdr_tonemapped = True
    elif is_dolby_vision:
        # 非 macOS 或 AVF 不可用降级：避开静态 3.60x HLG LUT 吹爆人物肤色，优先走 zscale + tonemap=bt2390
        color_prefix = _build_hdr_prefix(prefer_bt2390=prefer_bt2390)
        cst_method = "dovi_zscale_tonemap" if ffmpeg_has_filter("zscale") else "dovi_colorspace_fallback"
        hdr_tonemapped = bool(ffmpeg_has_filter("zscale"))
    elif canon_log in _NON_HLG_CAMERA_LOGS:
        # 显式相机 Log 优先走内置白皮书 Camera CST .cube（32-bit 浮点 RGB 喂给四面体 lut3d，按 BT.709 矩阵回 10-bit YUV）
        if cst_lut is not None and has_lut3d:
            esc = _escape_ffmpeg_filter_path(cst_lut)
            color_prefix = (
                f"format=gbrpf32le,lut3d=file='{esc}':interp=tetrahedral,"
                f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le,"
            )
            cst_lut_applied = cst_lut.name
            cst_method = "camera_cst_lut3d"
        else:
            color_prefix = _build_log_fallback_prefix()
            cst_method = "log_curve_fallback"
    elif canon_log == "hlg":
        if cst_lut is not None and has_lut3d:
            esc = _escape_ffmpeg_filter_path(cst_lut)
            color_prefix = (
                f"format=gbrpf32le,lut3d=file='{esc}':interp=tetrahedral,"
                f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le,"
            )
            cst_lut_applied = cst_lut.name
            cst_method = "camera_cst_lut3d"
            hdr_tonemapped = True
        else:
            color_prefix = _build_hdr_prefix(prefer_bt2390=prefer_bt2390)
            cst_method = "hdr_zscale_tonemap" if ffmpeg_has_filter("zscale") else "hdr_colorspace_fallback"
            hdr_tonemapped = bool(ffmpeg_has_filter("zscale"))
    elif was_hdr:
        color_prefix = _build_hdr_prefix(prefer_bt2390=prefer_bt2390)
        cst_method = "hdr_zscale_tonemap" if ffmpeg_has_filter("zscale") else "hdr_colorspace_fallback"
        hdr_tonemapped = bool(ffmpeg_has_filter("zscale"))

    bt709_tail = _bt709_vf_tail(eff_bit_depth)
    vf_chain = (
        f"{color_prefix}"
        f"scale={crop_tx['scaled_w']}:{crop_tx['scaled_h']}:flags=lanczos,"
        f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{crop_tx['crop_x']}:{crop_tx['crop_y']},"
        f"fps={DEFAULT_FPS},{bt709_tail}"
    )
    return {
        "vf_chain": vf_chain,
        "color_prefix": color_prefix,
        "bt709_tail": bt709_tail,
        "canonical_log_profile": canon_log,
        "cst_lut_path": cst_lut,
        "cst_lut_applied": cst_lut_applied,
        "cst_method": cst_method,
        "hdr_tonemapped": hdr_tonemapped,
        "is_dolby_vision": bool(is_dolby_vision),
        "intermediate_bit_depth": intermediate_bit_depth,
        "output_bit_depth": eff_bit_depth,
    }


def _smart_crop_fractions(shot_meta: Optional[Dict[str, Any]], disp_w: int, disp_h: int) -> Tuple[float, float]:
    """根据旋转前人脸/显著性中心计算智能重构图裁切比例，确保横转竖后主体真正落在 540px 正中。"""
    if not shot_meta or disp_w <= 0 or disp_h <= 0:
        return 0.5, 0.5
    faces = shot_meta.get("faces") or []
    cx, cy = 0.5, 0.5
    is_face = False
    found = False
    if faces and isinstance(faces[0], dict):
        bb = faces[0].get("bbox")
        if isinstance(bb, dict) and bb.get("w", 0) > 0:
            cx = float(bb.get("x", 0.5)) + float(bb.get("w", 0.0)) * 0.5
            cy = float(bb.get("y", 0.5)) + float(bb.get("h", 0.0)) * 0.5
            is_face = True
            found = True
    if not found:
        sal = shot_meta.get("saliency_bbox")
        if isinstance(sal, dict) and sal.get("w", 0) > 0:
            cx = float(sal.get("x", 0.5)) + float(sal.get("w", 0.0)) * 0.5
            cy = float(sal.get("y", 0.5)) + float(sal.get("h", 0.0)) * 0.5
            found = True
    if not found:
        return 0.5, 0.5
    base_tx = compute_crop_transform(disp_w, disp_h, CANVAS_WIDTH, CANVAS_HEIGHT, 0.5, 0.5)
    fx = compute_centered_crop_frac(cx, base_tx["scaled_w"], CANVAS_WIDTH, target_norm_pos=0.5)
    fy = compute_centered_crop_frac(cy, base_tx["scaled_h"], CANVAS_HEIGHT, target_norm_pos=0.40 if is_face else 0.5)
    return fx, fy


def normalize_single_media(
    src: Path,
    out_dir: Path,
    idx: int,
    role_hint: str = "auto",
    shot_meta: Optional[Dict[str, Any]] = None,
    shared_norm_cache: Optional[Path] = None,
    input_root: Optional[Path] = None,
    bit_depth: int = 8,
    cst_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg。")

    eff_bit_depth = 10 if int(bit_depth) == 10 else 8
    meta = ffprobe_media(src)
    streams = meta.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream, audio_map = pick_preferred_audio_stream(meta)
    if not v_stream:
        raise ValueError(f"文件不含视频流: {src}")

    geom = parse_video_stream_geometry(v_stream)
    disp_w = geom["display_width"] or CANVAS_WIDTH
    disp_h = geom["display_height"] or CANVAS_HEIGHT
    cx_frac, cy_frac = _smart_crop_fractions(shot_meta, disp_w, disp_h)
    crop_tx = compute_crop_transform(
        disp_w, disp_h, CANVAS_WIDTH, CANVAS_HEIGHT,
        crop_x_frac=cx_frac, crop_y_frac=cy_frac,
    )

    vh = detect_vfr_hdr(meta)
    r_fps, is_vfr, was_hdr = vh["r_fps"], vh["is_vfr"], vh["was_hdr"]
    is_dolby_vision = detect_dolby_vision(meta)
    log_profile = detect_camera_log_profile(meta, vh=vh, src=src, shot_meta=shot_meta)
    color_transfer = vh["color_transfer"] or "unknown"
    color_primaries = vh["color_primaries"] or "unknown"

    stem = f"norm_{idx:02d}_{src.stem}"
    out_mp4 = out_dir / f"{stem}.mp4"
    out_wav = out_dir / f"{stem}.wav"
    has_audio = a_stream is not None
    avf_dovi_bin = _ensure_avf_dovi_binary() if is_dolby_vision else None
    use_avf_dovi = bool(is_dolby_vision and avf_dovi_bin is not None)

    vf_plan = build_normalize_vf_chain(
        crop_tx,
        was_hdr=was_hdr,
        log_profile=log_profile,
        bit_depth=eff_bit_depth,
        cst_dir=cst_dir,
        prefer_bt2390=True,
        is_dolby_vision=is_dolby_vision,
        use_avf_dovi=use_avf_dovi,
    )
    vf_chain = vf_plan["vf_chain"]
    bt709_tail = vf_plan["bt709_tail"]
    encode_color_args = _bt709_encode_args(eff_bit_depth)

    # 跨项目共享缓存硬链接复用：相同原素材+相同裁切/色彩/位深/音轨方案零重复转码、零额外占盘
    fp_sig: Optional[str] = None
    cache_mp4: Optional[Path] = None
    cache_wav: Optional[Path] = None
    reused_from_cache = False
    if shared_norm_cache is not None:
        dovi_tag = f"avf" if use_avf_dovi else ("dovi" if is_dolby_vision else "std")
        aud_tag = audio_map or "none"
        fp_sig = fast_media_fingerprint(src, salt=f"v5|{dovi_tag}|{aud_tag}|{eff_bit_depth}bit|{vf_chain}|{int(has_audio)}")
        cache_mp4 = shared_norm_cache / f"{fp_sig}.mp4"
        cache_wav = shared_norm_cache / f"{fp_sig}.wav"
        if cache_mp4.is_file() and (not has_audio or cache_wav.is_file()):
            _hardlink_or_symlink(cache_mp4, out_mp4)
            if has_audio and cache_wav.is_file():
                _hardlink_or_symlink(cache_wav, out_wav)
            reused_from_cache = True

    def _build_norm_cmd(
        vf_str: str,
        include_wav: bool,
        color_args: Optional[List[str]] = None,
        video_src: Optional[Path] = None,
    ) -> List[str]:
        v_in = video_src if video_src is not None else src
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(v_in),
        ]
        separate_audio_input = include_wav and (video_src is not None)
        if separate_audio_input:
            cmd.extend(["-i", str(src)])
        cmd.extend([
            "-map", "0:v:0",
            "-vf", vf_str,
            "-an",
            *fps_mode_args("cfr"),
            "-r", str(DEFAULT_FPS),
            "-c:v", "libx264", *(color_args if color_args is not None else encode_color_args), "-preset", "fast", "-crf", "18",
            str(out_mp4),
        ])
        if include_wav:
            a_spec = audio_map or "0:a:0"
            if separate_audio_input and a_spec.startswith("0:"):
                a_spec = "1:" + a_spec[2:]
            cmd.extend([
                "-map", a_spec,
                "-vn", "-af", "aresample=async=1:first_pts=0",
                "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2",
                str(out_wav),
            ])
        return cmd

    hdr_tonemapped = bool(vf_plan["hdr_tonemapped"])
    cst_lut_applied: Optional[str] = vf_plan["cst_lut_applied"]
    cst_method: str = str(vf_plan["cst_method"])
    intermediate_bit_depth = int(vf_plan["intermediate_bit_depth"])
    stereo_diag = "ok"

    if not reused_from_cache:
        res = None
        if use_avf_dovi and avf_dovi_bin is not None:
            with tempfile.TemporaryDirectory(prefix="svs_avf_dovi_") as avf_td:
                avf_sdr_mov = Path(avf_td) / "dovi_sdr.mov"
                avf_res = run_cmd([str(avf_dovi_bin), str(src), str(avf_sdr_mov)], check=False)
                if avf_res.returncode == 0 and avf_sdr_mov.is_file() and avf_sdr_mov.stat().st_size > 0:
                    res = run_cmd(_build_norm_cmd(vf_chain, has_audio, video_src=avf_sdr_mov), check=False)
                else:
                    # AVF 失败时立即自动切回跨平台杜比视界 zscale/tonemap 链路
                    fb_dovi_plan = build_normalize_vf_chain(
                        crop_tx,
                        was_hdr=was_hdr,
                        log_profile=log_profile,
                        bit_depth=eff_bit_depth,
                        cst_dir=cst_dir,
                        prefer_bt2390=True,
                        is_dolby_vision=True,
                        use_avf_dovi=False,
                    )
                    vf_chain = fb_dovi_plan["vf_chain"]
                    cst_method = str(fb_dovi_plan["cst_method"])
                    hdr_tonemapped = bool(fb_dovi_plan["hdr_tonemapped"])
                    res = run_cmd(_build_norm_cmd(vf_chain, has_audio), check=False)
        else:
            res = run_cmd(_build_norm_cmd(vf_chain, has_audio), check=False)
        if res.returncode != 0:
            # 分级安全降级（兼容 FFmpeg 9.0.2 不同 tonemap/zscale/lut3d 编译组合），绝不崩溃
            plain_10_vf = (
                f"format=yuv420p10le,"
                f"scale={crop_tx['scaled_w']}:{crop_tx['scaled_h']}:flags=lanczos,"
                f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{crop_tx['crop_x']}:{crop_tx['crop_y']},"
                f"fps={DEFAULT_FPS},{bt709_tail}"
            )
            plain_8_vf = (
                f"scale={crop_tx['scaled_w']}:{crop_tx['scaled_h']}:flags=lanczos,"
                f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{crop_tx['crop_x']}:{crop_tx['crop_y']},"
                f"fps={DEFAULT_FPS},{','.join(BT709_VF_SUFFIX)}"
            )
            fallbacks: List[Tuple[str, List[str], Optional[str], str, bool, int, int]] = []
            if was_hdr or log_profile == "hlg":
                if ffmpeg_has_filter("zscale") and ffmpeg_has_filter("tonemap"):
                    hable_plan = build_normalize_vf_chain(
                        crop_tx, was_hdr=True, log_profile=None, bit_depth=eff_bit_depth, prefer_bt2390=False,
                    )
                    fallbacks.append((
                        hable_plan["vf_chain"], encode_color_args, None,
                        "hdr_zscale_hable_fallback", True, 10, eff_bit_depth,
                    ))
                fallbacks.append((
                    f"colorspace=all=bt709:iall=bt2020:fast=1,{plain_10_vf}", encode_color_args, None,
                    "hdr_colorspace_fallback", False, 10, eff_bit_depth,
                ))
            elif log_profile:
                fallbacks.append((
                    f"{_build_log_fallback_prefix()}scale={crop_tx['scaled_w']}:{crop_tx['scaled_h']}:flags=lanczos,"
                    f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT}:{crop_tx['crop_x']}:{crop_tx['crop_y']},"
                    f"fps={DEFAULT_FPS},{bt709_tail}",
                    encode_color_args, None, "log_curve_fallback", False, 10, eff_bit_depth,
                ))
            fallbacks.append((plain_10_vf, encode_color_args, None, "plain_10bit_fallback", False, 10, eff_bit_depth))
            fallbacks.append((plain_8_vf, list(BT709_FFMPEG_ARGS), None, "plain_8bit_fallback", False, 8, 8))

            recovered = False
            last_err = res.stderr or ""
            for fb_vf, fb_args, fb_lut, fb_method, fb_hdr, fb_mid_bd, fb_out_bd in fallbacks:
                fb_res = run_cmd(_build_norm_cmd(fb_vf, has_audio, color_args=fb_args), check=False)
                if fb_res.returncode == 0:
                    cst_lut_applied = fb_lut
                    cst_method = fb_method
                    hdr_tonemapped = fb_hdr
                    intermediate_bit_depth = fb_mid_bd
                    eff_bit_depth = fb_out_bd
                    recovered = True
                    break
                last_err = fb_res.stderr or last_err
            if not recovered:
                raise RuntimeError(f"素材规整失败 ({src.name}): {last_err[-800:]}")

        if has_audio and out_wav.is_file():
            try:
                arr_w, _ = read_wav_as_48k_stereo(out_wav, target_sr=48000)
                arr_fixed, stereo_diag = rescue_stereo_channels(arr_w, imbalance_db=8.0)
                if stereo_diag != "ok":
                    write_wav_48k_stereo(out_wav, arr_fixed, sr=48000)
            except Exception:
                pass

        if cache_mp4 is not None and out_mp4.is_file():
            try:
                cache_mp4.parent.mkdir(parents=True, exist_ok=True)
                _hardlink_or_symlink(out_mp4, cache_mp4)
                if has_audio and cache_wav is not None and out_wav.is_file():
                    _hardlink_or_symlink(out_wav, cache_wav)
            except Exception:
                pass

    norm_meta = ffprobe_media(out_mp4)
    nv = next(s for s in norm_meta["streams"] if s["codec_type"] == "video")
    norm_dur = float(norm_meta.get("format", {}).get("duration") or nv.get("duration") or 0.0)

    # 判定素材角色（与 inventory_media 保持一致）：纯代码保护 > 显式传入 > 人工 visual_index > 无音频 > 音频缺陷/文件名 > 建议角色
    name_low = src.name.lower()
    is_code_scene = (src.parent.name == "01_code_scenes") or name_low.startswith("code_scene_")
    shot_role = (shot_meta or {}).get("role")
    shot_ag = (shot_meta or {}).get("audio_grade")
    vis_indexed = bool((shot_meta or {}).get("visual_indexed"))
    folder_hint = _detect_folder_role_hint(src, input_root)
    if role_hint != "auto":
        role = role_hint
    elif is_code_scene:
        role = "b_roll"
    elif "code_broll" in name_low:
        role = "code_broll"
    elif vis_indexed and shot_role in ("a_roll_candidate", "b_roll_candidate"):
        role = "a_roll" if (shot_role == "a_roll_candidate" and has_audio) else "b_roll"
    elif not has_audio or shot_ag in ("silent", "noisy"):
        role = "b_roll"
    elif "broll" in name_low or "b_roll" in name_low or "sucai" in name_low or "空镜" in name_low or "素材" in name_low:
        role = "b_roll"
    elif "aroll" in name_low or "a_roll" in name_low or "talk" in name_low or "main" in name_low or "口播" in name_low:
        role = "a_roll"
    elif folder_hint in ("a_roll", "b_roll"):
        role = folder_hint if (folder_hint != "a_roll" or has_audio) else "b_roll"
    elif shot_role == "b_roll_candidate":
        role = "b_roll"
    elif shot_role == "a_roll_candidate":
        role = "a_roll"
    else:
        role = "a_roll" if has_audio else "b_roll"

    item: Dict[str, Any] = {
        "id": f"media_{idx:02d}",
        "source_path": str(src.resolve()),
        "normalized_mp4": str(out_mp4.resolve()),
        "normalized_wav": str(out_wav.resolve()) if has_audio else None,
        "role": role,
        "source_is_code_scene": is_code_scene,
        "original_size": f"{disp_w}x{disp_h}",
        "coded_size": f"{geom['coded_width']}x{geom['coded_height']}",
        "rotation_deg": geom["rotation_deg"],
        "crop_transform": crop_tx,
        "was_vfr": is_vfr,
        "was_hdr": was_hdr,
        "is_dolby_vision": is_dolby_vision,
        "hdr_tonemapped": hdr_tonemapped,
        "source_log_profile": log_profile,
        "cst_lut_applied": cst_lut_applied,
        "cst_method": cst_method,
        "intermediate_bit_depth": intermediate_bit_depth,
        "output_bit_depth": eff_bit_depth,
        "stereo_diag": stereo_diag,
        "audio_stream_map": audio_map,
        "source_color_transfer": color_transfer,
        "source_color_primaries": color_primaries,
        "original_r_fps": round(r_fps, 2),
        "normalized_fps": DEFAULT_FPS,
        "duration_sec": round(norm_dur, 4),
        "has_audio": has_audio,
        "reused_from_shared_cache": reused_from_cache,
    }
    if shot_meta:
        for k in (
            "best_in_sec", "sharpness_score", "stability_score",
            "motion_speed_px", "accel_jitter_px", "motion_profile", "camera_motion", "shot_size", "action_apex_sec",
            "audio_grade", "video_grade", "taboo_tags", "usable", "excluded_windows", "visual_indexed",
            "semantic_tags", "manual_tags", "scene_group", "description",
        ):
            if k in shot_meta:
                item[k] = shot_meta[k]
        if shot_meta.get("usable") is False and item.get("video_grade", "usable") == "usable":
            item["video_grade"] = "ng"

        mapped_faces: List[Dict[str, Any]] = []
        for f_obj in shot_meta.get("faces") or []:
            nb = map_norm_bbox_to_crop(f_obj.get("bbox"), crop_tx)
            if nb is None:
                continue
            nf = dict(f_obj)
            nf["bbox"] = nb
            ea_tmp = map_eye_anchor_to_crop({"eye_cx": f_obj.get("eye_cx", 0.5), "eye_cy": f_obj.get("eye_cy", 0.35)}, crop_tx)
            if ea_tmp:
                nf["eye_cx"] = ea_tmp["eye_cx"]
                nf["eye_cy"] = ea_tmp["eye_cy"]
            mapped_faces.append(nf)
        item["faces"] = mapped_faces

        ea = shot_meta.get("eye_anchor")
        if isinstance(ea, dict):
            mapped_ea = map_eye_anchor_to_crop(
                {"eye_cx": ea.get("cx", ea.get("eye_cx", 0.5)), "eye_cy": ea.get("cy", ea.get("eye_cy", 0.36)), **{k: v for k, v in ea.items()}},
                crop_tx,
            )
            if mapped_ea:
                mapped_ea["cx"] = mapped_ea["eye_cx"]
                mapped_ea["cy"] = mapped_ea["eye_cy"]
            item["eye_anchor"] = mapped_ea
        else:
            item["eye_anchor"] = None

        item["saliency_bbox"] = map_norm_bbox_to_crop(shot_meta.get("saliency_bbox"), crop_tx)

    # 非代码 B-roll 自动计算并持久化运动曲线、稳度与黄金起剪入点，供 Step 4 避开起拍抖动与甩镜
    if item.get("role") == "b_roll" and not item.get("source_is_code_scene") and not item.get("motion_profile") and out_mp4.is_file():
        mp_data: Optional[Dict[str, Any]] = None
        motion_cache = (shared_norm_cache / f"{fp_sig}.motion.json") if (shared_norm_cache is not None and fp_sig) else None
        if motion_cache is not None and motion_cache.is_file():
            try:
                cached_mp = read_json(motion_cache)
                if isinstance(cached_mp, dict) and cached_mp.get("acc"):
                    mp_data = cached_mp
            except Exception:
                mp_data = None
        if mp_data is None:
            try:
                from inventory_media import compute_motion_profile

                mp_data = compute_motion_profile(str(out_mp4))
                if motion_cache is not None and isinstance(mp_data, dict) and mp_data.get("acc"):
                    try:
                        motion_cache.parent.mkdir(parents=True, exist_ok=True)
                        write_json(motion_cache, mp_data)
                    except Exception:
                        pass
            except Exception:
                mp_data = None
        if isinstance(mp_data, dict) and mp_data.get("acc"):
            item["motion_profile"] = mp_data
            mean_acc = float(mp_data.get("mean_acc") or 0.0)
            stab_v = round(max(0.0, min(1.0, 1.0 - (max(0.0, mean_acc - 0.6) / 10.0))), 3)
            best_in_v = round(float(mp_data.get("best_window_3s_sec") or 0.0), 3)
            accel_v = round(mean_acc, 3)
            if not (shot_meta and shot_meta.get("visual_indexed")):
                item["stability_score"] = stab_v
                item["accel_jitter_px"] = accel_v
                item["best_in_sec"] = best_in_v
            else:
                item.setdefault("stability_score", stab_v)
                item.setdefault("accel_jitter_px", accel_v)
                item.setdefault("best_in_sec", best_in_v)

    # 盘点走大模型判定时本地不出人脸框，于是 a_roll 镜全都没有脸锚点 →
    # 小窗人脸取景、花字/贴纸避脸、竖屏重构重心全部没依据（实测 89 条素材里 31 条空，占满 12 个 A-roll 镜）。
    # 这里对「没有脸锚点」的素材补一次 Apple Vision 三点采样，写回归一化后的坐标。
    if not item.get("faces") and item.get("normalized_mp4"):
        norm_p = Path(str(item["normalized_mp4"]))
        if norm_p.is_file():
            try:
                import face_framing

                dur_s = float(item.get("duration_sec") or 3.0)
                anc = face_framing.anchor_for(str(norm_p), max(0.0, dur_s / 2.0), dur_s)
            except Exception:
                anc = None
            if isinstance(anc, dict) and float(anc.get("w") or 0.0) > 0.0:
                item["faces"] = [{
                    "bbox": {
                        "x": round(float(anc["cx"]) - float(anc["w"]) / 2.0, 4),
                        "y": round(float(anc["cy"]) - float(anc["h"]) / 2.0, 4),
                        "w": round(float(anc["w"]), 4),
                        "h": round(float(anc["h"]), 4),
                    },
                    "source": anc.get("source") or "apple_vision",
                    "frames_sampled": anc.get("frames_sampled"),
                    "backfilled": True,
                }]
    return item


def normalize_audio_only(
    src: Path,
    out_dir: Path,
    idx: int,
    shared_norm_cache: Optional[Path] = None,
) -> Dict[str, Any]:
    """将独立纯音频主配音规整为 48kHz stereo PCM WAV，并自动拯救单边故障麦克风。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg。")

    meta = ffprobe_media(src)
    a_stream, audio_map = pick_preferred_audio_stream(meta)
    if not a_stream:
        raise ValueError(f"独立音频文件不含有效音轨: {src}")

    stem = f"norm_{idx:02d}_{src.stem}"
    out_wav = out_dir / f"{stem}.wav"

    cache_wav: Optional[Path] = None
    reused_from_cache = False
    if shared_norm_cache is not None:
        fp_sig = fast_media_fingerprint(src, salt=f"audio_v2|48k_stereo|{audio_map or '0:a:0'}")
        cache_wav = shared_norm_cache / f"{fp_sig}.wav"
        if cache_wav.is_file():
            _hardlink_or_symlink(cache_wav, out_wav)
            reused_from_cache = True

    stereo_diag = "ok"
    if not reused_from_cache:
        run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-map", audio_map or "0:a:0",
            "-vn", "-af", "aresample=async=1:first_pts=0",
            "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2",
            str(out_wav),
        ], check=True)
        if out_wav.is_file():
            try:
                arr_w, _ = read_wav_as_48k_stereo(out_wav, target_sr=48000)
                arr_fixed, stereo_diag = rescue_stereo_channels(arr_w, imbalance_db=8.0)
                if stereo_diag != "ok":
                    write_wav_48k_stereo(out_wav, arr_fixed, sr=48000)
            except Exception:
                pass
        if cache_wav is not None and out_wav.is_file():
            try:
                cache_wav.parent.mkdir(parents=True, exist_ok=True)
                _hardlink_or_symlink(out_wav, cache_wav)
            except Exception:
                pass

    wav_meta = ffprobe_media(out_wav)
    norm_dur = float(wav_meta.get("format", {}).get("duration") or 0.0)
    return {
        "id": f"media_{idx:02d}",
        "source_path": str(src.resolve()),
        "media_type": "audio_only",
        "normalized_mp4": None,
        "normalized_wav": str(out_wav.resolve()),
        "role": "a_roll",
        "source_is_code_scene": False,
        "original_size": "0x0",
        "coded_size": "0x0",
        "rotation_deg": 0,
        "crop_transform": None,
        "was_vfr": False,
        "was_hdr": False,
        "hdr_tonemapped": False,
        "source_log_profile": None,
        "cst_lut_applied": None,
        "cst_method": "none",
        "intermediate_bit_depth": 0,
        "output_bit_depth": 0,
        "stereo_diag": stereo_diag,
        "source_color_transfer": "none",
        "source_color_primaries": "none",
        "original_r_fps": 0.0,
        "normalized_fps": DEFAULT_FPS,
        "duration_sec": round(norm_dur, 4),
        "has_audio": True,
        "audio_grade": "usable",
        "video_grade": "audio_only",
        "usable": True,
        "faces": [],
        "eye_anchor": None,
        "saliency_bbox": None,
        "reused_from_shared_cache": reused_from_cache,
    }


def run_step1(
    input_paths: List[Path],
    pipeline_dir: Path,
    shared_cache_dir: Optional[Path] = None,
    voiceover_path: Optional[Path] = None,
    bit_depth: int = 8,
    cst_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    eff_bit_depth = 10 if int(bit_depth) == 10 else 8
    norm_dir = pipeline_dir / "01_normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)
    # 若未显式传入 shared_cache_dir，自动向上探测所属账号的 shared_cache/normalized 复用池
    if shared_cache_dir is None:
        cand_acc = pipeline_dir.resolve().parents[2] if len(pipeline_dir.resolve().parents) >= 3 and pipeline_dir.resolve().parents[1].name == "projects" else None
        if cand_acc is not None:
            shared_cache_dir = cand_acc / "shared_cache"
    shared_norm_cache = (shared_cache_dir / "normalized") if shared_cache_dir else None

    shot_by_path: Dict[str, Dict[str, Any]] = {}
    shot_by_name: Dict[str, Dict[str, Any]] = {}
    shot_log_p = pipeline_dir / "00_shot_log.json"
    if shot_log_p.exists():
        sl = read_json(shot_log_p)
        for s in sl.get("shots", []):
            if s.get("path"):
                shot_by_path[str(Path(s["path"]).resolve())] = s
            if s.get("filename"):
                shot_by_name[str(s["filename"])] = s

    vis_explicit_aroll: set[str] = set()
    vis_p = pipeline_dir / "00_visual_index.json"
    if vis_p.exists():
        try:
            vis_raw = read_json(vis_p)
            vis_list = vis_raw.get("clips") or vis_raw.get("shots") or [] if isinstance(vis_raw, dict) else (vis_raw if isinstance(vis_raw, list) else [])
            for vc in vis_list:
                if isinstance(vc, dict) and vc.get("role") == "a_roll_candidate" and vc.get("filename"):
                    vis_explicit_aroll.add(str(vc["filename"]))
        except Exception:
            pass

    scene_meta_by_name: Dict[str, Dict[str, Any]] = {}
    media_entries: List[Tuple[Path, Optional[Path]]] = []
    audio_entries: List[Path] = []
    seen_media: set[str] = set()
    seen_audio: set[str] = set()
    if voiceover_path is not None and voiceover_path.is_file() and voiceover_path.suffix.lower() in AUDIO_EXTS:
        key_v = str(voiceover_path.resolve())
        seen_audio.add(key_v)
        audio_entries.append(voiceover_path)

    for p in input_paths:
        if p.is_dir():
            sm_file = p / "scene_meta.json"
            if sm_file.is_file():
                try:
                    sm_raw = read_json(sm_file)
                    if isinstance(sm_raw, dict):
                        for fn, m_obj in sm_raw.items():
                            if isinstance(m_obj, dict):
                                scene_meta_by_name[str(fn)] = m_obj
                except Exception:
                    pass
            # 递归扫描多级子目录（如 口播/ + 素材/ + 独立配音音频），忽略隐藏目录与工作目录并去重
            for child in sorted(p.rglob("*")):
                if not child.is_file():
                    continue
                rel_parts = child.relative_to(p).parts
                if any(part.startswith(".") or part in ("__pycache__", WORK_DIR_NAME) for part in rel_parts):
                    continue
                if "benchmark" in child.name.lower():
                    continue
                if child.suffix.lower() in MEDIA_EXTS:
                    key = str(child.resolve())
                    if key not in seen_media:
                        seen_media.add(key)
                        media_entries.append((child, p))
                elif is_voiceover_audio_file(child):
                    key = str(child.resolve())
                    if key not in seen_audio:
                        seen_audio.add(key)
                        audio_entries.append(child)
        elif p.is_file() and "benchmark" not in p.name.lower():
            if p.suffix.lower() in MEDIA_EXTS:
                key = str(p.resolve())
                if key not in seen_media:
                    seen_media.add(key)
                    media_entries.append((p, p.parent))
            elif p.suffix.lower() in AUDIO_EXTS:
                key = str(p.resolve())
                if key not in seen_audio:
                    seen_audio.add(key)
                    audio_entries.append(p)

    if not media_entries and not audio_entries:
        raise FileNotFoundError("未找到任何可用的原始视频或配音音频素材文件。")

    has_voiceover = bool(audio_entries)
    eta = estimate_task_eta("normalize", clip_count=len(media_entries) + len(audio_entries))
    vo_desc = f" + {len(audio_entries)} 条独立纯音频配音" if audio_entries else ""
    print(f"[step1] 准备规整 {len(media_entries)} 条视频素材{vo_desc}（优先硬链接复用账号缓存），预计耗时 {eta['label_cn']} ...")

    def _merge_shot_meta(f: Path) -> Optional[Dict[str, Any]]:
        base = dict(shot_by_path.get(str(f.resolve())) or shot_by_name.get(f.name) or {})
        extra = scene_meta_by_name.get(f.name)
        if extra:
            base.update(extra)
        return base or None

    def _video_role_hint(f: Path, root_p: Optional[Path]) -> str:
        if not has_voiceover:
            return "auto"
        name_low = f.name.lower()
        folder_hint = _detect_folder_role_hint(f, root_p)
        explicit_aroll = bool(
            folder_hint == "a_roll"
            or any(k in name_low for k in ("aroll", "a_roll", "talk", "main", "口播"))
            or f.name in vis_explicit_aroll
        )
        return "auto" if explicit_aroll else "b_roll"

    tasks = [
        (f, idx, _merge_shot_meta(f), root_p, _video_role_hint(f, root_p))
        for idx, (f, root_p) in enumerate(media_entries, start=1)
    ]
    items: List[Dict[str, Any]] = []
    if len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
            items = list(pool.map(
                lambda args: normalize_single_media(
                    args[0], norm_dir, args[1], role_hint=args[4], shot_meta=args[2],
                    shared_norm_cache=shared_norm_cache, input_root=args[3],
                    bit_depth=eff_bit_depth, cst_dir=cst_dir,
                ),
                tasks,
            ))
    elif len(tasks) == 1:
        items = [normalize_single_media(
            tasks[0][0], norm_dir, tasks[0][1], role_hint=tasks[0][4], shot_meta=tasks[0][2],
            shared_norm_cache=shared_norm_cache, input_root=tasks[0][3],
            bit_depth=eff_bit_depth, cst_dir=cst_dir,
        )]

    for a_offset, af in enumerate(audio_entries, start=len(media_entries) + 1):
        items.append(normalize_audio_only(af, norm_dir, a_offset, shared_norm_cache=shared_norm_cache))

    hdr_cnt = sum(1 for it in items if it.get("hdr_tonemapped"))
    cst_cnt = sum(1 for it in items if it.get("cst_lut_applied"))
    reused_cnt = sum(1 for it in items if it.get("reused_from_shared_cache"))
    audio_only_cnt = sum(1 for it in items if it.get("media_type") == "audio_only")
    video_mid_depths = [int(it.get("intermediate_bit_depth") or 0) for it in items if it.get("media_type") != "audio_only"]
    manifest_mid_bd = max(video_mid_depths) if video_mid_depths else 10
    manifest = {
        "step": "01_normalize",
        "fps": DEFAULT_FPS,
        "resolution": f"{CANVAS_WIDTH}x{CANVAS_HEIGHT}",
        "sample_rate": 48000,
        "intermediate_bit_depth": manifest_mid_bd,
        "output_bit_depth": eff_bit_depth,
        "media_count": len(items),
        "audio_only_count": audio_only_cnt,
        "hdr_tonemapped_count": hdr_cnt,
        "cst_lut_applied_count": cst_cnt,
        "reused_from_shared_cache_count": reused_cnt,
        "items": items,
    }
    write_json(pipeline_dir / "01_manifest.json", manifest)
    print(
        f"[step1] 素材规整完成：{len(items)} 条素材（含独立配音 {audio_only_cnt} 条）已统一为 "
        f"{DEFAULT_FPS}fps/48kHz/{eff_bit_depth}-bit（内部 {manifest_mid_bd}-bit 高位深，"
        f"Camera CST 还原 {cst_cnt} 条，HDR 还原 {hdr_cnt} 条，共享缓存复用 {reused_cnt} 条）-> 01_manifest.json"
    )
    return manifest


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 1: 素材规整 (Camera CST + 10-bit 管线 + 旋转解算 + 智能重构图 + HDR + CFR)")
    parser.add_argument("--input", required=True, nargs="+", help="原始素材目录或视频/配音文件路径列表")
    parser.add_argument("--pipeline-dir", required=True, help="pipeline 输出目录")
    parser.add_argument("--voiceover", help="可选：独立纯音频主配音文件路径")
    parser.add_argument("--bit-depth", type=int, choices=[8, 10], default=8, help="输出封装位深（默认 8-bit yuv420p，可选 10 输出 yuv420p10le 供高阶调色直通）")
    args = parser.parse_args()
    run_step1(
        [Path(x) for x in args.input],
        Path(args.pipeline_dir),
        voiceover_path=Path(args.voiceover) if args.voiceover else None,
        bit_depth=args.bit_depth,
    )


if __name__ == "__main__":
    main()
