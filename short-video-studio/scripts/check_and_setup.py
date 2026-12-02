#!/usr/bin/env python3
"""
跨平台环境自检与一键安装脚本 (支持 macOS / Windows / Linux)：
1. 优先识别随离线分发包内置的 vendor/wheelhouse、vendor/bin、vendor/node_tools 与 vendor/whisper_models，零网络秒装。
2. 在线安装默认启用国内高速镜像源（清华/阿里 PyPI、淘宝 npmmirror、Homebrew 国内源、hf-mirror.com），失败自动回退官方源。
3. 一次性检查并安装：
   - ffmpeg & ffprobe
   - Python 隔离虚拟环境 (~/.short-video-studio/venv) 及核心/语音依赖 (pillow, numpy, scipy, edge-tts, fonttools, faster-whisper, librosa)
   - Node.js / playwright-core 无头渲染桥
   - 随仓开源免费可商用中文字体、CC0 音库、24 套剪映级视觉模板与 3D LUT 完整性
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    ASSETS_DIR,
    HF_CHINA_MIRROR,
    HYPERFRAMES_VERSION,
    NODE_TOOLS_DIR,
    NPM_CHINA_MIRROR,
    PYPI_CHINA_MIRRORS,
    SVS_HOME_DIR,
    VENDOR_DIR,
    VENV_DIR,
    detect_active_agent,
    detect_browser_renderer,
    find_bin,
    find_cached_whisper_model,
    find_commercial_font,
    is_verified_commercial_font,
    list_non_system_drives_windows,
    read_json,
    resolve_bundled_whisper_model,
    resolve_default_workspace_root,
)

CORE_PIP_PKGS = ["pillow", "numpy", "scipy", "edge-tts", "fonttools", "pypinyin"]
# 物理建模音频可选加速包（不改动 CORE_PIP_PKGS 既有契约；未安装时自动走纯 NumPy 降级内核）
AUDIO_PHYSICS_PKGS = ["numba"]
# Tier 2 真实乐器采样库可选 Python 依赖（按需通过 --install-sampler 安装）
SAMPLER_OPTIONAL_PKGS = ["soundfile", "soxr"]
THREE_JS_VERSION = "0.170.0"
# SenseVoice（sherpa-onnx）是主转写引擎：快 20 倍以上，自己判粤语/普通话。
# faster-whisper 留在附近当兜底，不再单独占一个「重装」开关。
HEAVY_ML_PKGS = ["sherpa-onnx", "faster-whisper", "librosa"]


def check_command(cmd: str) -> str:
    found = find_bin(cmd)
    return found if found else "MISSING"


def try_install_ffmpeg(sys_name: str) -> None:
    if find_bin("ffmpeg") and find_bin("ffprobe"):
        return
    print("[setup] 未检测到 ffmpeg，尝试通过国内高速源自动安装...")
    if sys_name == "Darwin" and find_bin("brew"):
        env = os.environ.copy()
        env.setdefault("HOMEBREW_API_DOMAIN", "https://mirrors.tuna.tsinghua.edu.cn/homebrew-bottles/api")
        env.setdefault("HOMEBREW_BOTTLE_DOMAIN", "https://mirrors.tuna.tsinghua.edu.cn/homebrew-bottles")
        subprocess.run(["brew", "install", "ffmpeg"], check=False, env=env)
    elif sys_name == "Windows" and find_bin("winget"):
        subprocess.run(
            ["winget", "install", "Gyan.FFmpeg", "--silent", "--accept-package-agreements", "--accept-source-agreements"],
            check=False,
        )
        # winget 装完不会刷新当前进程的 PATH，紧接着的探测仍然 MISSING，
        # 后面 exit(1) 把整个安装打回去。这里把 winget 的默认安装位置补进 PATH 再探一次。
        for extra in (
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"),
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps"),
        ):
            if os.path.isdir(extra):
                for root, _dirs, files in os.walk(extra):
                    if "ffmpeg.exe" in files:
                        os.environ["PATH"] = root + os.pathsep + os.environ.get("PATH", "")
                        break
    elif sys_name == "Linux" and find_bin("apt-get"):
        subprocess.run(["sudo", "apt-get", "update"], check=False)
        subprocess.run(["sudo", "apt-get", "install", "-y", "ffmpeg"], check=False)
        print("[setup] 注意：Ubuntu 22.04 自带的 ffmpeg 4.4 不认 -fps_mode，本工具会自动改用 -vsync；"
              "想要新版请装 ffmpeg>=5.1")


def _run_pip_install(
    py_in_venv: Path,
    pkgs: list[str],
    uv_bin: Optional[str],
    wheelhouse: Optional[Path],
    required: bool = True,
) -> bool:
    """优先使用离线 wheelhouse 秒装；无离线包或部分缺失时自动切清华/阿里国内 PyPI 镜像，最终回退官方源。"""
    if wheelhouse and wheelhouse.is_dir() and any(wheelhouse.glob("*.whl")):
        print(f"[setup] 检测到本地离线依赖包 ({wheelhouse})，优先离线极速安装: {', '.join(pkgs)} ...")
        cmd_off = (
            [uv_bin, "pip", "install", "--python", str(py_in_venv), "--no-index", "--find-links", str(wheelhouse), *pkgs]
            if uv_bin
            else [str(py_in_venv), "-m", "pip", "install", "--no-index", "--find-links", str(wheelhouse), *pkgs]
        )
        res_off = subprocess.run(cmd_off, check=False)
        if res_off.returncode == 0:
            return True
        print("[setup] 离线包未覆盖全部子依赖，自动切换国内镜像补齐...")

    index_candidates = [*PYPI_CHINA_MIRRORS, ""]  # 末尾空串代表官方 PyPI 兜底
    for idx_url in index_candidates:
        if uv_bin:
            cmd = [uv_bin, "pip", "install", "--python", str(py_in_venv)]
            if idx_url:
                cmd.extend(["--index-url", idx_url])
            cmd.extend(pkgs)
        else:
            cmd = [str(py_in_venv), "-m", "pip", "install", "--upgrade"]
            if idx_url:
                cmd.extend(["-i", idx_url])
            cmd.extend(pkgs)
        label = idx_url or "官方 PyPI"
        print(f"[setup] 正在从 {label} 安装: {', '.join(pkgs)} ...")
        res = subprocess.run(cmd, check=False)
        if res.returncode == 0:
            return True
    tag = "[ERROR]" if required else "[WARN]"
    print(f"{tag} 依赖安装失败: {pkgs}")
    return False


def ensure_venv_and_deps(
    install_deps: bool,
    install_heavy_ml: bool,
    *,
    offline: bool = False,
) -> tuple[str, bool]:
    py_in_venv = VENV_DIR / ("Scripts/python.exe" if platform.system() == "Windows" else "bin/python")
    install_ok = True
    wheelhouse = VENDOR_DIR / "wheelhouse"
    if install_deps or install_heavy_ml:
        if not py_in_venv.exists():
            uv = find_bin("uv")
            VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
            if uv:
                print(f"[setup] 使用 uv 创建隔离环境 ({VENV_DIR})...")
                res = subprocess.run([uv, "venv", "--python", "3.12", str(VENV_DIR)], check=False)
                if res.returncode != 0:
                    subprocess.run([uv, "venv", str(VENV_DIR)], check=True)
            else:
                print(f"[setup] 使用 python venv 创建隔离环境 ({VENV_DIR})...")
                subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)

        uv = find_bin("uv")
        if install_deps:
            if not _run_pip_install(py_in_venv, CORE_PIP_PKGS, uv, wheelhouse, required=True):
                install_ok = False
            elif not offline:
                if not _run_pip_install(py_in_venv, AUDIO_PHYSICS_PKGS, uv, wheelhouse, required=False):
                    print("[WARN] 可选物理音频加速包 numba 安装失败，将自动降级纯 NumPy 物理波形内核，不影响核心出片。")
        if install_heavy_ml:
            if not _run_pip_install(py_in_venv, HEAVY_ML_PKGS, uv, wheelhouse, required=False):
                print("[WARN] 语音转写/节拍扩展包安装失败，将由内置静音切分兜底，不影响核心导出。")

    active_py = str(py_in_venv) if py_in_venv.exists() else sys.executable
    return active_py, install_ok


SENSEVOICE_MODEL_SUBDIR = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"


def _venv_py_hint(sys_name: Optional[str] = None) -> str:
    name = sys_name or platform.system()
    if name == "Windows":
        return r"%USERPROFILE%\.short-video-studio\venv\Scripts\python.exe"
    return '"$HOME/.short-video-studio/venv/bin/python"'


def _download_sensevoice_model(target_dir: Path) -> bool:
    """按需从国内 HuggingFace 镜像或 GitHub 发布包拉取 SenseVoice int8 模型，无网/超时安全降级不阻塞。"""
    import tarfile
    import tempfile
    import urllib.request

    target_dir.mkdir(parents=True, exist_ok=True)
    onnx_dst = target_dir / "model.int8.onnx"
    tok_dst = target_dir / "tokens.txt"
    if onnx_dst.is_file() and onnx_dst.stat().st_size > 10_000_000 and tok_dst.is_file():
        return True

    hf_base = os.environ.get("HF_ENDPOINT", HF_CHINA_MIRROR).rstrip("/")
    repo_id = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
    direct_pairs = [
        (
            f"{hf_base}/{repo_id}/resolve/main/model.int8.onnx",
            f"{hf_base}/{repo_id}/resolve/main/tokens.txt",
        ),
    ]
    ua = {"User-Agent": "short-video-studio-setup/1.0"}
    for onnx_url, tok_url in direct_pairs:
        try:
            print(f"[setup] 正在按需拉取 SenseVoice 模型 ({hf_base}) ...")
            with tempfile.TemporaryDirectory(prefix="svs_sv_dl_", dir=target_dir.parent) as td:
                tmp_tok = Path(td) / "tokens.txt"
                tmp_onnx = Path(td) / "model.int8.onnx"
                for url, dst in ((tok_url, tmp_tok), (onnx_url, tmp_onnx)):
                    req = urllib.request.Request(url, headers=ua)
                    with urllib.request.urlopen(req, timeout=25) as resp, dst.open("wb") as fh:
                        shutil.copyfileobj(resp, fh)
                if tmp_onnx.stat().st_size > 10_000_000 and tmp_tok.stat().st_size > 100:
                    shutil.move(str(tmp_tok), str(tok_dst))
                    shutil.move(str(tmp_onnx), str(onnx_dst))
                    return True
        except Exception as exc:
            print(f"[setup] [WARN] SenseVoice 镜像拉取失败（可稍后离线手动放置，不影响基础使用）：{exc}")

    tbz_url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{SENSEVOICE_MODEL_SUBDIR}.tar.bz2"
    try:
        print("[setup] 尝试从 GitHub Releases 拉取 SenseVoice 压缩包...")
        with tempfile.TemporaryDirectory(prefix="svs_sv_tbz_", dir=target_dir.parent) as td:
            arc_p = Path(td) / "sv.tar.bz2"
            req = urllib.request.Request(tbz_url, headers=ua)
            with urllib.request.urlopen(req, timeout=30) as resp, arc_p.open("wb") as fh:
                shutil.copyfileobj(resp, fh)
            with tarfile.open(arc_p, "r:bz2") as tf:
                for member in tf.getmembers():
                    bn = Path(member.name).name
                    if bn in ("model.int8.onnx", "tokens.txt") and member.isfile():
                        src_f = tf.extractfile(member)
                        if src_f is not None:
                            with (target_dir / bn).open("wb") as out_f:
                                shutil.copyfileobj(src_f, out_f)
            if onnx_dst.is_file() and onnx_dst.stat().st_size > 10_000_000 and tok_dst.is_file():
                return True
    except Exception as exc:
        print(f"[setup] [WARN] SenseVoice 官方源拉取失败（不影响核心安装与 Whisper 兜底）：{exc}")
    return False


def ensure_sensevoice_ready(active_py: str, download: bool = False, offline: bool = False) -> bool:
    """确保 SenseVoice 模型就绪（离线包内置 > 用户级目录 > Cola 自带 > 可选按需拉取）。

    这个模型约 240 MB，`model.int8.onnx` + `tokens.txt` 两件就够。
    找不到就明说「会用 whisper 兜底」，不许静默当成功，也绝不在无网环境阻塞安装。
    """
    try:
        import asr_sensevoice
    except Exception as exc:
        print(f"[setup] [WARN] 读不到 asr_sensevoice 模块：{exc}")
        return False
    ok, why = asr_sensevoice.available()
    if ok:
        print(f"[setup] 主转写引擎 SenseVoice 就绪：{why}")
        return True
    if download and not offline:
        models_dir = Path.home() / ".short-video-studio" / "models" / SENSEVOICE_MODEL_SUBDIR
        if _download_sensevoice_model(models_dir):
            ok2, why2 = asr_sensevoice.available()
            if ok2:
                print(f"[setup] 主转写引擎 SenseVoice 已按需拉取就绪：{why2}")
                return True
    elif download and offline:
        print("[setup] 当前处于 --offline 离线模式，跳过联网拉取 SenseVoice 模型。")
    print(f"[setup] [WARN] SenseVoice 不可用：{why}")
    print("[setup] 影响：转写会回落到 faster-whisper（粤语素材会明显更差、且慢 20 倍以上）")
    return False


# 外置轻量级音频 ONNX 模型清单（零 PyTorch 依赖；无网/下载失败安全降级不阻塞安装）
AUDIO_ONNX_MODELS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "dpdfnet2_48khz_hr",
        "engine": "speech_enhance",
        "subdir": "speech_enhance",
        "filename": "dpdfnet2_48khz_hr.onnx",
        "min_bytes": 5_000_000,
        "label_cn": "48kHz 原生人声去噪去混响模型 (DPDFNet2)",
        "hf_repo": "csukuangfj/sherpa-onnx-speech-enhancement-models",
        "hf_path": "dpdfnet2_48khz_hr.onnx",
        "direct_urls": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speech-enhancement-models/dpdfnet2_48khz_hr.onnx",
        ),
    },
    {
        "id": "gtcrn_simple",
        "engine": "speech_enhance",
        "subdir": "speech_enhance",
        "filename": "gtcrn_simple.onnx",
        "min_bytes": 200_000,
        "label_cn": "轻量流式人声降噪模型 (GTCRN)",
        "hf_repo": "csukuangfj/sherpa-onnx-speech-enhancement-models",
        "hf_path": "gtcrn_simple.onnx",
        "direct_urls": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speech-enhancement-models/gtcrn_simple.onnx",
        ),
    },
    {
        "id": "sig_bak_ovr",
        "engine": "dnsmos",
        "subdir": "dnsmos",
        "filename": "sig_bak_ovr.onnx",
        "min_bytes": 500_000,
        "label_cn": "人声听感客观评分模型 (DNSMOS P.835)",
        "hf_repo": "microsoft/DNS-Challenge",
        "hf_path": "DNSMOS/DNSMOS/sig_bak_ovr.onnx",
        "direct_urls": (
            "https://raw.githubusercontent.com/microsoft/DNS-Challenge/master/DNSMOS/DNSMOS/sig_bak_ovr.onnx",
        ),
    },
)


def _audio_model_candidate_urls(spec: Dict[str, Any]) -> List[str]:
    hf_base = os.environ.get("HF_ENDPOINT", HF_CHINA_MIRROR).rstrip("/")
    urls: List[str] = []
    if spec.get("hf_repo") and spec.get("hf_path"):
        urls.append(f"{hf_base}/{spec['hf_repo']}/resolve/main/{spec['hf_path']}")
    for u in spec.get("direct_urls") or ():
        if u and u not in urls:
            urls.append(str(u))
    return urls


def _list_onnx_names(directories: List[Path], env_key: str = "") -> List[Path]:
    found: List[Path] = []
    seen: set[str] = set()
    if env_key:
        ev = str(os.environ.get(env_key, "") or "").strip()
        if ev:
            ep = Path(ev).expanduser()
            if ep.is_file() and ep.suffix.lower() == ".onnx":
                rp = str(ep.resolve())
                seen.add(rp)
                found.append(ep.resolve())
            elif ep.is_dir():
                for fp in sorted(ep.glob("*.onnx")):
                    if fp.is_file():
                        rp = str(fp.resolve())
                        if rp not in seen:
                            seen.add(rp)
                            found.append(fp.resolve())
    for d in directories:
        if not d.is_dir():
            continue
        for fp in sorted(d.glob("*.onnx")):
            if fp.is_file():
                rp = str(fp.resolve())
                if rp not in seen:
                    seen.add(rp)
                    found.append(fp.resolve())
    return found


def inspect_audio_onnx_status(
    models_root: Optional[Path] = None,
    *,
    pkg_status: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """探测双音频 ONNX 引擎（人声增强 + DNSMOS P.835 质检）的模型就绪态与发现的模型名。"""
    use_custom_root = models_root is not None
    base_models = Path(models_root).expanduser() if use_custom_root else (SVS_HOME_DIR / "models")

    se_dirs = [base_models / "speech_enhance"]
    dn_dirs = [base_models / "dnsmos"]
    if not use_custom_root:
        se_dirs.append(VENDOR_DIR / "models" / "speech_enhance")
        dn_dirs.append(VENDOR_DIR / "models" / "dnsmos")

    se_files = _list_onnx_names(se_dirs, env_key="" if use_custom_root else "SVS_SPEECH_ENHANCE_ONNX")
    dn_files = _list_onnx_names(dn_dirs, env_key="" if use_custom_root else "SVS_DNSMOS_ONNX")

    se_active_path: Optional[Path] = None
    se_family: Optional[str] = None
    dn_active_path: Optional[Path] = None

    if use_custom_root:
        for kw in ("deepfilter", "df3", "dfn3", "dpdfnet", "gtcrn"):
            hit = next((p for p in se_files if kw in p.name.lower()), None)
            if hit is not None:
                se_active_path = hit
                break
        if se_active_path is None and se_files:
            se_active_path = se_files[0]
        if se_active_path is not None:
            low = se_active_path.name.lower()
            se_family = (
                "dpdfnet" if "dpdfnet" in low
                else ("gtcrn" if "gtcrn" in low else ("deepfilternet3" if "deepfilter" in low else "onnx_generic"))
            )
        for kw in ("sig_bak_ovr", "dnsmos"):
            hit_d = next((p for p in dn_files if kw in p.name.lower()), None)
            if hit_d is not None:
                dn_active_path = hit_d
                break
        if dn_active_path is None and dn_files:
            dn_active_path = dn_files[0]
    else:
        try:
            import neural_speech_enhance as _nse
            info = _nse.discover_speech_enhance_model()
            if isinstance(info, dict) and info.get("path"):
                se_active_path = Path(info["path"])
                se_family = str(info.get("family") or "") or None
        except Exception:
            if se_files:
                se_active_path = se_files[0]
        try:
            import independent_verifier as _iv
            dn_found = _iv.discover_dnsmos_model()
            if dn_found is not None:
                dn_active_path = Path(dn_found)
        except Exception:
            if dn_files:
                dn_active_path = dn_files[0]

    if se_active_path is not None and se_active_path.name not in [p.name for p in se_files]:
        se_files.insert(0, se_active_path)
    if dn_active_path is not None and dn_active_path.name not in [p.name for p in dn_files]:
        dn_files.insert(0, dn_active_path)

    ort_ok = (
        bool(pkg_status.get("onnxruntime"))
        if isinstance(pkg_status, dict) and "onnxruntime" in pkg_status
        else (importlib.util.find_spec("onnxruntime") is not None)
    )
    sherpa_ok = (
        bool(pkg_status.get("sherpa_onnx"))
        if isinstance(pkg_status, dict) and "sherpa_onnx" in pkg_status
        else (importlib.util.find_spec("sherpa_onnx") is not None)
    )

    return {
        "speech_enhance": {
            "ready": se_active_path is not None,
            "active_model": se_active_path.name if se_active_path else None,
            "active_path": str(se_active_path) if se_active_path else None,
            "family": se_family,
            "discovered_models": [p.name for p in se_files],
            "runtime_ready": bool(ort_ok or sherpa_ok),
            "fallback": "STFT 维纳去噪去混响",
        },
        "dnsmos": {
            "ready": dn_active_path is not None,
            "active_model": dn_active_path.name if dn_active_path else None,
            "active_path": str(dn_active_path) if dn_active_path else None,
            "discovered_models": [p.name for p in dn_files],
            "runtime_ready": bool(ort_ok),
            "fallback": "声学物理信号代理",
        },
    }


def _download_audio_onnx_file(
    urls: List[str],
    dst: Path,
    *,
    min_bytes: int,
    label: str,
    timeout: int = 30,
) -> Tuple[bool, str]:
    """按需下载单个轻量音频 ONNX 模型（已存在且达体积下限跳过；网络失败温和降级不阻塞）。"""
    import tempfile
    import urllib.request

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and dst.stat().st_size >= int(min_bytes):
        print(f"[setup] 已存在跳过：{label} -> {dst.name} ({dst.stat().st_size / 1024:.0f} KB)")
        return True, "already_exists"

    ua = {"User-Agent": "short-video-studio-setup/1.0"}
    last_err = "no_candidate_urls"
    for url in urls:
        try:
            print(f"[setup] 正在按需拉取 {label} ({dst.name}) ...")
            with tempfile.TemporaryDirectory(prefix="svs_onnx_dl_", dir=dst.parent) as td:
                tmp_p = Path(td) / dst.name
                req = urllib.request.Request(url, headers=ua)
                with urllib.request.urlopen(req, timeout=timeout) as resp, tmp_p.open("wb") as fh:
                    shutil.copyfileobj(resp, fh)
                sz = tmp_p.stat().st_size if tmp_p.is_file() else 0
                if sz < int(min_bytes):
                    last_err = f"file_too_small ({sz} < {min_bytes} bytes)"
                    print(f"[setup] [WARN] {dst.name} 体积校验未通过（{sz} 字节 < {min_bytes} 字节），尝试下一源...")
                    continue
                shutil.move(str(tmp_p), str(dst))
                print(f"[setup] 下载完成：{dst.name} ({sz / 1024:.0f} KB)")
                return True, "downloaded"
        except Exception as exc:
            last_err = str(exc)
            print(f"[setup] [WARN] 拉取 {dst.name} 失败（不阻塞安装，继续回退下一源或默认算法）：{exc}")
    print(f"[setup] [WARN] {label} 未能拉取（{last_err}），将安全回退至内置算法，不影响使用。")
    return False, last_err


def ensure_audio_onnx_models_ready(
    *,
    download: bool = False,
    offline: bool = False,
    models_root: Optional[Path] = None,
    pkg_status: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """检查并可选按需拉取 3 套轻量音频 ONNX 模型（DPDFNet2 + GTCRN + DNSMOS P.835）。"""
    base_models = Path(models_root).expanduser() if models_root is not None else (SVS_HOME_DIR / "models")
    dl_results: Dict[str, Dict[str, Any]] = {}
    if download:
        if offline:
            print("[setup] 当前处于 --offline 离线模式，跳过联网拉取音频增强/质检 ONNX 模型。")
        else:
            for spec in AUDIO_ONNX_MODELS:
                dst = base_models / spec["subdir"] / spec["filename"]
                ok, status = _download_audio_onnx_file(
                    _audio_model_candidate_urls(spec),
                    dst,
                    min_bytes=int(spec["min_bytes"]),
                    label=str(spec["label_cn"]),
                )
                dl_results[str(spec["filename"])] = {"ok": ok, "status": status, "path": str(dst)}

    status_map = inspect_audio_onnx_status(models_root=models_root, pkg_status=pkg_status)
    status_map["downloads"] = dl_results

    se = status_map["speech_enhance"]
    dn = status_map["dnsmos"]
    if se["ready"]:
        se_list = ", ".join(se["discovered_models"]) if se["discovered_models"] else str(se["active_model"])
        print(f"人声增强ONNX: 就绪 (优先={se['active_model']}; 已发现: {se_list})")
    else:
        print(f"人声增强ONNX: 未就绪（自动回退 {se['fallback']}；可用 --download-audio-models 拉取）")

    if dn["ready"]:
        dn_list = ", ".join(dn["discovered_models"]) if dn["discovered_models"] else str(dn["active_model"])
        print(f"DNSMOS质检  : 就绪 (当前={dn['active_model']}; 已发现: {dn_list})")
    else:
        print(f"DNSMOS质检  : 未就绪（自动回退 {dn['fallback']}；可用 --download-audio-models 拉取）")

    return status_map


def ensure_whisper_model_ready(active_py: str, model_size: str = "small", offline: bool = False) -> bool:
    """确保至少有一份本地 Whisper 语音模型就绪（离线包内置 > 本机缓存 > hf-mirror 国内高速预拉取）。"""
    bundled = resolve_bundled_whisper_model(model_size)
    if bundled is not None:
        print(f"[setup] 已检测到离线内置 Whisper 模型 ({model_size}): {bundled}")
        return True
    cached = find_cached_whisper_model()
    if cached:
        print(f"[setup] 已检测到本机缓存 Whisper 模型: {cached}")
        return True
    if offline:
        print(f"[setup] 当前处于 --offline 离线模式，跳过在线拉取 faster-whisper-{model_size}。")
        return False
    print(f"[setup] 正在通过国内镜像 ({HF_CHINA_MIRROR}) 预下载语音识别模型 faster-whisper-{model_size} ...")
    env = os.environ.copy()
    env.setdefault("HF_ENDPOINT", HF_CHINA_MIRROR)
    dl_code = (
        f"from faster_whisper import WhisperModel; "
        f"WhisperModel({model_size!r}, device='cpu', compute_type='int8'); "
        f"print('WHISPER_READY')"
    )
    res = subprocess.run([active_py, "-c", dl_code], env=env, check=False)
    return res.returncode == 0


def check_and_sync_commercial_fonts(stage_into_assets: bool = False) -> tuple[Optional[str], bool]:
    """严格校验已核验的开源商用中文字体。"""
    verified = find_commercial_font(verified_only=True)
    if verified and stage_into_assets:
        fonts_dir = ASSETS_DIR / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        for cand_name in (
            "AlimamaShuHeiTi-Bold.otf",
            "SmileySans-Oblique.ttf",
            "SourceHanSerifCN-Bold.otf",
            "SourceHanSerifCN-Heavy.otf",
        ):
            cand = find_commercial_font([cand_name], verified_only=True, allow_fallback=False)
            if cand:
                dst = fonts_dir / Path(cand).name
                if not dst.exists():
                    try:
                        shutil.copy2(cand, dst)
                    except Exception:
                        pass
    return verified, bool(verified and is_verified_commercial_font(verified))


_SAMPLER_EXTS = frozenset({".sfz", ".wav", ".flac", ".ogg", ".mp3", ".aif", ".aiff", ".sf2"})


def _dir_has_sampler_files(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for p in directory.rglob("*"):
        if p.is_file() and p.suffix.lower() in _SAMPLER_EXTS:
            return True
    return False


def ensure_three_ready(
    npm_path: str,
    node_path: str,
    *,
    install: bool = False,
    offline: bool = False,
    node_tools_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """检测并按需在 ~/.short-video-studio/node_tools 安装 Tier 2 可选 3D 引擎（three@0.170.0）。"""
    nt_dir = Path(node_tools_dir).expanduser() if node_tools_dir is not None else NODE_TOOLS_DIR
    vendor_three = VENDOR_DIR / "node_tools" / "node_modules" / "three"
    local_three = nt_dir / "node_modules" / "three"
    installed_now = False

    if install:
        if node_tools_dir is None and vendor_three.is_dir():
            print(f"[setup] 已检测到离线内置 three: {vendor_three}")
        elif local_three.is_dir():
            print(f"[setup] 已检测到本机 three@{THREE_JS_VERSION}: {local_three}")
        elif offline:
            print("[setup] 当前处于 --offline 离线模式，跳过联网安装 three@0.170.0（不影响仓内 2D/WebGL2 材质引擎）。")
        elif npm_path == "MISSING" or node_path == "MISSING":
            print("[WARN] 缺少 node/npm，跳过 three@0.170.0 安装（3D 风格将自动平滑回退仓内 2D/WebGL2 物理材质）。")
        else:
            nt_dir.mkdir(parents=True, exist_ok=True)
            pkg_p = nt_dir / "package.json"
            if not pkg_p.exists():
                pkg_p.write_text('{"name":"svs-node-tools","private":true,"version":"1.0.0"}\n', encoding="utf-8")
            pkg_spec = f"three@{THREE_JS_VERSION}"
            print(f"[setup] 正在通过淘宝镜像 ({NPM_CHINA_MIRROR}) 按需安装 {pkg_spec} 到 {nt_dir} ...")
            res_3d = subprocess.run(
                [npm_path, "install", f"--registry={NPM_CHINA_MIRROR}", "--no-audit", "--no-fund", pkg_spec],
                cwd=str(nt_dir),
                check=False,
            )
            if res_3d.returncode != 0:
                res_3d = subprocess.run(
                    [npm_path, "install", "--no-audit", "--no-fund", pkg_spec],
                    cwd=str(nt_dir),
                    check=False,
                )
            installed_now = res_3d.returncode == 0 and local_three.is_dir()
            if not installed_now:
                print(f"[WARN] {pkg_spec} 安装未完成，不影响离线 2D/WebGL2 材质合成器运行。")

    found: Optional[Path] = None
    if local_three.is_dir():
        found = local_three
    elif node_tools_dir is None and vendor_three.is_dir():
        found = vendor_three

    return {
        "available": found is not None,
        "path": str(found.resolve()) if found is not None else None,
        "version": THREE_JS_VERSION,
        "installed_now": installed_now,
    }


def ensure_sampler_ready(
    active_py: str,
    *,
    install: bool = False,
    offline: bool = False,
    models_root: Optional[Path] = None,
    home_override: Optional[Path] = None,
    pkg_status: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """检测并按需初始化 Tier 2 真实乐器采样库目录与 soundfile/soxr 可选依赖（无采样库时 100% 离线物理建模兜底）。"""
    base_models = Path(models_root).expanduser() if models_root is not None else (SVS_HOME_DIR / "models")
    instruments_dir = base_models / "instruments"
    initialized = False

    if home_override is not None:
        byol_root = Path(home_override).expanduser()
    else:
        env_home = str(os.environ.get("LEMO_OPUSCAR_HOME") or "").strip()
        byol_root = Path(env_home).expanduser() if env_home else (Path.home() / "lemo-opuscar")
    byol_instruments = byol_root / "core" / "audio" / "instruments"

    sf_ok = (
        bool(pkg_status.get("soundfile"))
        if isinstance(pkg_status, dict) and "soundfile" in pkg_status
        else (importlib.util.find_spec("soundfile") is not None)
    )
    soxr_ok = (
        bool(pkg_status.get("soxr"))
        if isinstance(pkg_status, dict) and "soxr" in pkg_status
        else (importlib.util.find_spec("soxr") is not None)
    )

    if install:
        instruments_dir.mkdir(parents=True, exist_ok=True)
        guide_file = instruments_dir / "README.txt"
        if not guide_file.exists():
            guide_file.write_text(
                "short-video-studio Tier 2 可选真实乐器采样库放置目录\n"
                "- 将外部合法获取的 SFZ / WAV / FLAC 乐器采样包放置于本目录即可自动被识别。\n"
                "- 未放置任何外部采样包时，内置物理建模合成器（pluck.py + sfx.py）可 100% 离线工作。\n"
                "- 若使用外部 CC BY 采样包，请按各采样包自带的 CREDITS 履行署名义务。\n",
                encoding="utf-8",
            )
        initialized = True
        print(f"[setup] 已初始化 Tier 2 真实乐器采样库目录: {instruments_dir}")
        missing_sampler_pkgs = [
            p for p, ok in (("soundfile", sf_ok), ("soxr", soxr_ok)) if not ok
        ]
        if missing_sampler_pkgs:
            if offline:
                print(
                    f"[setup] 当前处于 --offline 离线模式，跳过安装可选采样解码包 ({', '.join(missing_sampler_pkgs)})。"
                )
            else:
                uv = find_bin("uv")
                wheelhouse = VENDOR_DIR / "wheelhouse"
                if _run_pip_install(Path(active_py), missing_sampler_pkgs, uv, wheelhouse, required=False):
                    sf_ok = True
                    soxr_ok = True
                else:
                    print("[WARN] soundfile/soxr 安装未完成，内置物理建模音频引擎不受影响。")

    active_path: Optional[Path] = None
    for cand in (byol_instruments, instruments_dir):
        if _dir_has_sampler_files(cand):
            active_path = cand
            break

    return {
        "available": active_path is not None,
        "path": str(active_path.resolve()) if active_path is not None else None,
        "instruments_dir": str(instruments_dir),
        "packages": {
            "soundfile": sf_ok,
            "soxr": soxr_ok,
        },
        "initialized": initialized,
    }


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="short-video-studio 环境检查与国内高速/离线依赖安装")
    parser.add_argument("--check-only", action="store_true", help="仅检查当前环境，不执行安装")
    parser.add_argument("--init-assets", action="store_true", help="校验随仓内置 CC0 真录音库、24 套视觉模板与 3D LUT 是否完整")
    parser.add_argument("--init-fonts", action="store_true", help="检测并归集已核验的免费商用中文字体到 assets/fonts/")
    parser.add_argument("--install-deps", action="store_true", help="创建 venv 并优先离线/国内镜像安装核心 Python 依赖")
    parser.add_argument("--install-ml", action="store_true", help="额外安装 faster-whisper 与 librosa")
    parser.add_argument("--download-sensevoice", action="store_true", help="可选：按需拉取 SenseVoice 主转写模型（无网失败不阻塞安装）")
    parser.add_argument("--download-audio-models", action="store_true", help="可选：按需拉取 3 套轻量音频 ONNX 模型（DPDFNet2/GTCRN 人声增强 + DNSMOS P.835 质检）")
    parser.add_argument("--download-whisper-model", default="", help="可选：通过 hf-mirror 预下载指定 Whisper 模型（如 small）")
    parser.add_argument("--offline", action="store_true", help="纯离线模式：跳过所有联网模型拉取")
    parser.add_argument("--install-node-tools", action="store_true", help="通过淘宝 npmmirror 检查并安装全局 HyperFrames CLI")
    parser.add_argument("--init-browser", action="store_true", help="准备轻量 playwright-core 无头渲染桥（优先离线包，否则走淘宝源）")
    parser.add_argument("--install-3d", action="store_true", help=f"可选 Tier 2：在 ~/.short-video-studio/node_tools 按需安装 three@{THREE_JS_VERSION}")
    parser.add_argument("--install-sampler", action="store_true", help="可选 Tier 2：初始化真实乐器采样库目录并检测/按需安装 soundfile 与 soxr")
    return parser


def main() -> None:
    parser = build_argument_parser()
    args = parser.parse_args()

    sys_name = platform.system()
    ag_info = detect_active_agent()
    print("=== short-video-studio 环境检查 ===")
    print(f"操作系统    : {sys_name} ({platform.machine()})")
    print(f"当前智能体  : {ag_info['agent']} ({ag_info['signal']})")
    print(f"默认工作区  : {resolve_default_workspace_root()}")
    if sys_name == "Windows":
        non_c = list_non_system_drives_windows()
        if non_c and str(resolve_default_workspace_root()).upper().startswith("C:"):
            _drives_txt = ", ".join(f"{d['drive']}({d['free_gb']}GB)" for d in non_c)
            print(f"[提示] 检测到可用非 C 盘: {_drives_txt}，建议将工作区设在非 C 盘（如 {non_c[0]['recommended_workspace']}）。")

    if not args.check_only and args.install_deps:
        try_install_ffmpeg(sys_name)

    ffmpeg_path = check_command("ffmpeg")
    ffprobe_path = check_command("ffprobe")
    node_path = check_command("node")
    npm_path = check_command("npm")
    uv_path = check_command("uv")
    hyperframes_path = check_command("hyperframes")
    font_path, font_verified = check_and_sync_commercial_fonts(
        stage_into_assets=(not args.check_only and args.init_fonts)
    )

    print(f"ffmpeg      : {ffmpeg_path}")
    try:
        from platform_probe import probe_platform
        _pp = probe_platform()
        _ff = _pp.get("ffmpeg") or {}
        if _ff.get("vendor_bin_broken"):
            print("[提示] 离线包自带的 ffmpeg 在本机跑不起来（架构/dylib 不匹配），已回落到系统 PATH")
        if _ff.get("major_minor") and not _ff.get("fps_mode"):
            print(f"[提示] ffmpeg {_ff.get('major_minor')} 太老，渲染会用 -vsync 兼容模式")
        for _k, _note in (_pp.get("degradations") or {}).items():
            print(f"[降级] {_k}：{_note}")
    except Exception as _exc:
        print(f"[提示] 平台体检未跑通：{_exc}")
    print(f"ffprobe     : {ffprobe_path}")
    print(f"node / npm  : {node_path} / {npm_path}")
    print(f"uv          : {uv_path}")
    print(f"hyperframes : {hyperframes_path} (未安装时可导出静态 HTML Studio 工程)")
    if font_path and font_verified:
        print(f"可商用字体  : {font_path} [已验证免费/OFL商用]")
    else:
        print("可商用字体  : MISSING (请运行 --init-fonts 或安装随仓开源商用字体)")

    active_py, install_ok = ensure_venv_and_deps(
        install_deps=(not args.check_only and args.install_deps),
        install_heavy_ml=(not args.check_only and args.install_ml),
        offline=args.offline,
    )
    print(f"Python 环境 : {active_py}")

    check_code = (
        "import importlib.util, json; "
        "pkgs=['PIL','numpy','scipy','edge_tts','fontTools','pypinyin','faster_whisper','librosa','onnxruntime','sherpa_onnx','numba','soundfile','soxr']; "
        "res={p: bool(importlib.util.find_spec(p)) for p in pkgs}; "
        "print(json.dumps(res))"
    )
    res = subprocess.run([active_py, "-c", check_code], stdout=subprocess.PIPE, text=True)
    pkg_status = {}
    try:
        pkg_status = json.loads(res.stdout.strip() or "{}")
    except Exception:
        pkg_status = {}
    print(
        "Python 依赖 : "
        + ", ".join(f"{k}:{'OK' if v else 'MISSING'}" for k, v in pkg_status.items())
    )
    if pkg_status.get("numba"):
        print("物理音频加速: OK (numba 已就绪)")
    else:
        print("物理音频加速: 未安装 numba（自动降级纯 NumPy 物理波形内核，零报错；可选安装 numba 提速）")

    if not args.check_only and args.download_whisper_model and pkg_status.get("faster_whisper"):
        ensure_whisper_model_ready(active_py, model_size=args.download_whisper_model, offline=args.offline)

    sv_ready = ensure_sensevoice_ready(
        active_py,
        download=(not args.check_only and args.download_sensevoice),
        offline=args.offline,
    )
    venv_py = _venv_py_hint(sys_name)
    if not sv_ready:
        print(
            "[setup] SenseVoice 模型放置/按需拉取方式（约 240 MB，含 model.int8.onnx + tokens.txt）：\n"
            f"        - 一键按需拉取：{venv_py} short-video-studio/scripts/check_and_setup.py --download-sensevoice\n"
            "        - 离线手动放置：~/.short-video-studio/models/ 或 ~/.coli/models/ 或 <skill>/vendor/models/"
        )
    cached_wm = find_cached_whisper_model()
    print(f"Whisper模型 : {cached_wm or '未预置（首次转写将走 hf-mirror 国内镜像自动拉取；可用 --download-whisper-model small 预装）'}")

    audio_onnx_status = ensure_audio_onnx_models_ready(
        download=(not args.check_only and args.download_audio_models),
        offline=args.offline,
        pkg_status=pkg_status,
    )
    if not (audio_onnx_status["speech_enhance"]["ready"] and audio_onnx_status["dnsmos"]["ready"]):
        print(
            "[setup] 音频增强/质检轻量 ONNX 按需拉取方式（约 12 MB 总计，含 dpdfnet2_48khz_hr + gtcrn_simple + sig_bak_ovr）：\n"
            f"        - 一键按需拉取：{venv_py} short-video-studio/scripts/check_and_setup.py --download-audio-models\n"
            "        - 离线手动放置：~/.short-video-studio/models/speech_enhance/ 与 ~/.short-video-studio/models/dnsmos/"
        )

    core_missing = [p for p in ("PIL", "numpy", "scipy", "edge_tts") if not pkg_status.get(p)]

    if not args.check_only and args.install_node_tools and npm_path != "MISSING":
        print(f"[setup] 通过淘宝镜像 ({NPM_CHINA_MIRROR}) 安装全局 hyperframes@{HYPERFRAMES_VERSION} ...")
        hf_res = subprocess.run(
            [npm_path, "install", "-g", f"--registry={NPM_CHINA_MIRROR}", f"hyperframes@{HYPERFRAMES_VERSION}"],
            check=False,
        )
        if hf_res.returncode != 0:
            print(f"[WARN] hyperframes@{HYPERFRAMES_VERSION} 安装失败（退出码 {hf_res.returncode}），稍后可用 npx 运行。")

    if not args.check_only and args.init_browser:
        vendor_pw = VENDOR_DIR / "node_tools" / "node_modules" / "playwright-core"
        if vendor_pw.is_dir():
            print(f"[setup] 已检测到离线内置 playwright-core: {vendor_pw}")
        elif npm_path == "MISSING" or node_path == "MISSING":
            print("[WARN] 缺少 node/npm，跳过 playwright-core 初始化（动态叠层将自动回退 Pillow）。")
        else:
            NODE_TOOLS_DIR.mkdir(parents=True, exist_ok=True)
            pkg_p = NODE_TOOLS_DIR / "package.json"
            if not pkg_p.exists():
                pkg_p.write_text('{"name":"svs-node-tools","private":true,"version":"1.0.0"}\n', encoding="utf-8")
            print(f"[setup] 正在通过淘宝镜像 ({NPM_CHINA_MIRROR}) 安装 playwright-core 到 {NODE_TOOLS_DIR} ...")
            res_pw = subprocess.run(
                [npm_path, "install", f"--registry={NPM_CHINA_MIRROR}", "--no-audit", "--no-fund", "playwright-core"],
                cwd=str(NODE_TOOLS_DIR),
                check=False,
            )
            if res_pw.returncode != 0:
                subprocess.run(
                    [npm_path, "install", "--no-audit", "--no-fund", "playwright-core"],
                    cwd=str(NODE_TOOLS_DIR),
                    check=False,
                )

    three_status = ensure_three_ready(
        npm_path,
        node_path,
        install=(not args.check_only and args.install_3d),
        offline=args.offline,
    )
    sampler_status = ensure_sampler_ready(
        active_py,
        install=(not args.check_only and args.install_sampler),
        offline=args.offline,
        pkg_status=pkg_status,
    )
    print(
        f"Tier2 3D组件: {'OK (' + str(three_status['path']) + ')' if three_status['available'] else '未安装（离线 2D/WebGL2 材质可用；按需运行 --install-3d）'}"
    )
    print(
        f"Tier2 采样库: {'OK (' + str(sampler_status['path']) + ')' if sampler_status['available'] else '未安装（离线物理建模乐器已可用；按需运行 --install-sampler）'}"
        + f" [soundfile:{'OK' if sampler_status['packages']['soundfile'] else 'MISSING'}, soxr:{'OK' if sampler_status['packages']['soxr'] else 'MISSING'}]"
    )

    br_info = detect_browser_renderer()
    print(
        f"HTML 渲染桥 : {'OK (' + Path(str(br_info['chrome_bin'])).name + ')' if br_info['available'] else '未就绪'}"
        + ("" if br_info["available"] else f" (node={bool(br_info['node_bin'])}, pw={bool(br_info['playwright_core'])}, chrome={bool(br_info['chrome_bin'])})")
    )
    if args.init_browser and not br_info["chrome_bin"] and br_info["playwright_core"]:
        print("[WARN] 未在本机发现 Chrome/Edge/Chromium，可手动执行 `npx playwright-core install chromium` 补全浏览器。")

    if args.init_assets and not args.check_only:
        vibe_mf = ASSETS_DIR / "sound_vibe" / "vibe_sound_manifest.json"
        if not vibe_mf.is_file():
            print(f"[ERROR] 缺少 CC0 真录音库清单: {vibe_mf}")
            sys.exit(1)
        lib_path = ASSETS_DIR / "style_spectrum" / "style_spectrum_library.json"
        tpl_path = ASSETS_DIR / "subtitle_templates" / "templates.json"
        if not lib_path.is_file() or not tpl_path.is_file():
            print(f"[ERROR] 缺少核心样式库或字幕模板: {lib_path} / {tpl_path}")
            sys.exit(1)
        lib_data = read_json(lib_path)
        styles = lib_data.get("styles") or []
        missing_luts = [
            f"{s['style_id']}.cube"
            for s in styles
            if not (ASSETS_DIR / "style_spectrum" / "luts" / f"{s['style_id']}.cube").is_file()
        ]
        if missing_luts:
            print(f"[ERROR] 缺少风格 LUT 文件: {missing_luts}")
            sys.exit(1)
        lut_cnt = len(list((ASSETS_DIR / "style_spectrum" / "luts").glob("*.cube")))
        print(f"[setup] 已校验 CC0 真录音库 ({vibe_mf.name})、{len(styles)} 套视觉模板配置与 {lut_cnt} 套 3D LUT 资产完整可用。")

    if ffmpeg_path == "MISSING" or ffprobe_path == "MISSING":
        print("\n[ERROR] 缺少 ffmpeg/ffprobe，请手动安装后重试。")
        sys.exit(1)
    if not install_ok or core_missing:
        print(f"\n[ERROR] 核心 Python 依赖缺失 ({core_missing})，请运行 `--install-deps` 修复。")
        sys.exit(1)

    print("\n=== 可选组件与跨平台能力引导 ===")
    if check_command("hyperframes") == "MISSING":
        print(
            "[引导] HyperFrames CLI 未安装（不影响基础静态网页工程导出）；"
            "如需官方运行时预览/校验可执行：\n"
            f"       {venv_py} short-video-studio/scripts/check_and_setup.py --install-node-tools"
        )
    if not three_status["available"]:
        print(
            f"[引导] 可选 Tier 2 3D 引擎（three@{THREE_JS_VERSION}）按需安装：\n"
            f"       {venv_py} short-video-studio/scripts/check_and_setup.py --install-3d"
        )
    if not sampler_status["available"]:
        print(
            "[引导] 可选 Tier 2 真实乐器采样库目录初始化（不安装亦可 100% 离线使用物理建模乐器）：\n"
            f"       {venv_py} short-video-studio/scripts/check_and_setup.py --install-sampler"
        )
    if sys_name != "Darwin":
        print(
            f"[引导] 当前为非 macOS 平台 ({sys_name})：\n"
            "       - 渲染、字幕、调色、混音与导出全链路正常可用；\n"
            "       - Apple Vision 相关能力（OCR 黑盒、人脸居中取景、人像抠像）将自动降级为居中构图与人工签字核对；\n"
            f"       - 运行 `{venv_py} short-video-studio/scripts/platform_probe.py` 可随时查看本机完整支持边界。"
        )

    print("\n[OK] 环境检查与初始化完成。")


if __name__ == "__main__":
    main()
