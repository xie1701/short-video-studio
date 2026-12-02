#!/usr/bin/env python3
"""
跨行业公开基准测试素材集与对抗性毒丸生成器（Wave 0–3 端到端压测弹药库）。

功能：
  --download                从公开、免登录、无反爬、可商用/开源许可源（Wikimedia Commons
                            官方 MediaWiki API）下载 6 行业真实短片段至
                            test_output/benchmark_corpus/raw/，并写入完整版权与技术清单到
                            dev_tools/benchmark_corpus/sources.json。
  --synthesize-adversarial  基于已下载的真实素材，使用 FFmpeg 确定性合成 6 类烂素材毒丸用例至
                            test_output/benchmark_corpus/adversarial/。
  --verify                  对 raw/ 与 adversarial/ 下所有音视频执行 ffprobe + 实际解码校验。
  --validate-manifest       离线校验 sources.json 的 6 行业覆盖度、开源许可合规与零隐私泄漏。

安全与合规红线：
  - 所有大体积音视频二进制仅落盘于 test_output/benchmark_corpus/（已在 .gitignore 忽略）。
  - 仅允许 CC0 / Public Domain / CC-BY / CC-BY-SA 等明确开源许可（自动拒绝 NC / ND / 未知协议）。
  - 绝不在任何脚本、清单或元数据中写入个人用户家目录绝对路径，全部使用仓库相对路径。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import math
import random
import re
import shutil
import struct
import subprocess
import sys
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "short-video-studio" / "scripts"
if SCRIPTS_DIR.is_dir() and str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import common as svs_common  # type: ignore
except Exception:
    svs_common = None

DEFAULT_CORPUS_DIR = REPO_ROOT / "test_output" / "benchmark_corpus"
DEFAULT_SOURCES_PATH = REPO_ROOT / "dev_tools" / "benchmark_corpus" / "sources.json"

WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = (
    "ShortVideoStudio-BenchmarkCollector/1.0 "
    "(https://commons.wikimedia.org; open-source-video-pipeline-qa)"
)

REQUIRED_INDUSTRIES = (
    "catering",
    "workshop",
    "home_space",
    "clinic_beauty",
    "talking_head",
    "code_demo",
)

REQUIRED_ADVERSARIAL_SUITES = (
    "poison_reverb_noise",
    "poison_log_mixed_wb",
    "poison_retake_interruption",
    "poison_opaque_filenames",
    "poison_talking_broll",
    "poison_handheld_shake",
)

PRIVACY_PATH_RE = re.compile(
    "/" + "(?:Users|home)/[A-Za-z0-9._-]+|" + r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+"
)

ALLOWED_LICENSE_PATTERNS = (
    re.compile(r"\bcc0\b", re.IGNORECASE),
    re.compile(r"\bpublic\s*domain\b", re.IGNORECASE),
    re.compile(r"\bpd[-_\s]", re.IGNORECASE),
    re.compile(r"^pd$", re.IGNORECASE),
    re.compile(r"\bcc[\s-]*by[\s-]*sa\b", re.IGNORECASE),
    re.compile(r"\bcc[\s-]*by\b", re.IGNORECASE),
    re.compile(r"\bmit\b", re.IGNORECASE),
    re.compile(r"\bapache\b", re.IGNORECASE),
    re.compile(r"\bgpl\b", re.IGNORECASE),
    re.compile(r"\bfree\s*art\s*license\b|\bfal\b", re.IGNORECASE),
    re.compile(r"\bus\s*gov", re.IGNORECASE),
)
FORBIDDEN_LICENSE_PATTERNS = (
    re.compile(r"[-_\s]nc\b|\bnon[-_\s]?commercial\b", re.IGNORECASE),
    re.compile(r"[-_\s]nd\b|\bno[-_\s]?deriv", re.IGNORECASE),
    re.compile(r"\bfair\s*use\b|\ball\s*rights\s*reserved\b|\bcopyrighted\b", re.IGNORECASE),
)

# 6 行业精选公开真实素材候选表（均经核实为 Wikimedia Commons 开放词条；每个槽位配置多候选兜底）
CURATED_SLOTS: List[Dict[str, Any]] = [
    # 1. catering（餐饮后厨/烹饪动作/热气特写）
    {
        "clip_id": "catering_01_espresso_bar",
        "industry": "catering",
        "role": "b_roll",
        "description": "餐饮饮品台实拍：意式浓缩研磨、布粉、压粉与萃取全流程近景",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 0.0,
        "candidates": [
            "File:Sunday Morning Espresso Routine - Grind + distribute + tamp + extraction (15-Second Abridged Version).webm",
            "File:Cuisine au wok au Sun Sep (Beynost).webm",
            "File:Cooking Salmon 20200410 141528.webm",
        ],
        "fallback_search_query": "filetype:video cooking kitchen wok OR espresso",
    },
    {
        "clip_id": "catering_02_wok_kitchen",
        "industry": "catering",
        "role": "b_roll",
        "description": "餐饮后厨实拍：炒锅/明火烹饪动作与热气特写",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 1.0,
        "candidates": [
            "File:Cuisine au wok au Sun Sep (Beynost).webm",
            "File:Cooking Salmon 20200410 141528.webm",
            "File:Cooking Squilla mantis with tomato sauce.webm",
        ],
        "fallback_search_query": "filetype:video frying cooking pan kitchen",
    },
    # 2. workshop（汽修/木工/手工作坊实操）
    {
        "clip_id": "workshop_01_wood_bandsaw",
        "industry": "workshop",
        "role": "b_roll",
        "description": "木工/家具工坊实操：带锯切割工艺近景与真实机械声学环境",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 1.0,
        "candidates": [
            "File:Scheppach Basato 5-4 band saw.webm",
            "File:Smithy- steel forging (2).webm",
            "File:Auto mechanic.webm",
        ],
        "fallback_search_query": "filetype:video woodworking carpentry workshop saw",
    },
    {
        "clip_id": "workshop_02_auto_mechanic",
        "industry": "workshop",
        "role": "b_roll",
        "description": "汽修/金属锻造作坊实操镜头",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 1.0,
        "candidates": [
            "File:Auto mechanic.webm",
            "File:Smithy- steel forging (2).webm",
            "File:Scheppach Basato 5-4 band saw.webm",
        ],
        "fallback_search_query": "filetype:video mechanic repair OR smithy forging workshop",
    },
    # 3. home_space（家居/展厅/建筑室内环境）
    {
        "clip_id": "home_space_01_interior_walkthrough",
        "industry": "home_space",
        "role": "b_roll",
        "description": "建筑室内空间实拍：历史剧场与大厅室内空间漫游",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 2.0,
        "candidates": [
            "File:Mayan Theatre, Los Angeles (Historic Theatre Photography).webm",
            "File:Eco-sustainable 3D printed house - Tecla (without sound).webm",
            "File:Himalayan Tibet Museum - Darjeeling - Ground Floor (6).webm",
        ],
        "fallback_search_query": "filetype:video interior room architecture house",
    },
    {
        "clip_id": "home_space_02_showroom_hall",
        "industry": "home_space",
        "role": "b_roll",
        "description": "室内展厅/陈列馆空间漫游实拍",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 1.0,
        "candidates": [
            "File:Himalayan Tibet Museum - Darjeeling - Ground Floor (6).webm",
            "File:Mayan Theatre, Los Angeles (Historic Theatre Photography).webm",
            "File:Eco-sustainable 3D printed house - Tecla (without sound).webm",
        ],
        "fallback_search_query": "filetype:video museum gallery interior walkthrough",
    },
    # 4. clinic_beauty（健康/护肤/科普展示或人像出镜）
    {
        "clip_id": "clinic_beauty_01_lab_clinic",
        "industry": "clinic_beauty",
        "role": "b_roll",
        "description": "医疗/护肤洁净实验室实拍（美国 CDC 公版素材）",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 1.0,
        "candidates": [
            "File:Stock lab footage.webm",
            "File:Massage Therapy Swedish (Draping) (TESDA).webm",
            "File:I Am CDC - Rebecca Guerin.webm",
        ],
        "fallback_search_query": "filetype:video laboratory medical clinic health",
    },
    {
        "clip_id": "clinic_beauty_02_health_pro",
        "industry": "clinic_beauty",
        "role": "a_roll",
        "description": "健康/临床专业人像科普展示（美国 CDC 公版实拍，清晰肤色与室内诊室光比）",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 5.0,
        "candidates": [
            "File:I Am CDC - Rebecca Guerin.webm",
            "File:I Am CDC - Heidi Pfeiffer.webm",
            "File:Massage Therapy Swedish (Draping) (TESDA).webm",
        ],
        "fallback_search_query": "filetype:video CDC health clinic doctor",
    },
    # 5. talking_head（真人正面口播、清晰人脸与说话口型，用于测试唇形/肤色/取景）
    {
        "clip_id": "talking_head_01_yue_speaker",
        "industry": "talking_head",
        "role": "a_roll",
        "description": "真人正面口播（粤语四邑话母语者，清晰正脸肤色、口型与连续人声，契合 SenseVoice 粤语测试）",
        "target_duration_sec": 14.0,
        "preferred_start_sec": 8.0,
        "candidates": [
            "File:WIKITONGUES- Joseph speaking Siyi Yue.webm",
            "File:WIKITONGUES- William speaking English.webm",
            "File:WIKITONGUES- Gereon speaking English.webm",
        ],
        "fallback_search_query": "filetype:video WIKITONGUES speaking",
    },
    {
        "clip_id": "talking_head_02_en_speaker",
        "industry": "talking_head",
        "role": "a_roll",
        "description": "真人正面口播（英语母语者，清晰正脸口型与稳定收音，兼作毒丸双人插话/B-roll混入源）",
        "target_duration_sec": 14.0,
        "preferred_start_sec": 8.0,
        "candidates": [
            "File:WIKITONGUES- William speaking English.webm",
            "File:WIKITONGUES- Gereon speaking English.webm",
            "File:WIKITONGUES- Joseph speaking Siyi Yue.webm",
        ],
        "fallback_search_query": "filetype:video WIKITONGUES speaking English",
    },
    # 6. code_demo（屏幕/代码/图表演示）
    {
        "clip_id": "code_demo_01_python_screencast",
        "industry": "code_demo",
        "role": "code_broll",
        "description": "真实代码录屏：Python 文件上下文管理器演示",
        "target_duration_sec": 12.0,
        "preferred_start_sec": 6.0,
        "candidates": [
            "File:Handling Files in Python Using the with Keyword.webm",
            "File:Programming a simple http client.webm",
        ],
        "fallback_search_query": "filetype:video Python programming screencast code",
    },
    {
        "clip_id": "code_demo_02_deterministic_chart",
        "industry": "code_demo",
        "role": "code_broll",
        "description": "本仓确定性脚本生成：9:16 竖屏代码终端 + 动态指标柱状图演示（CC0，无 PIL 时自动回落 Wikimedia 代码录屏）",
        "target_duration_sec": 10.0,
        "preferred_start_sec": 0.0,
        "synthetic_kind": "code_chart_vertical",
        "candidates": [
            "File:Programming a simple http client.webm",
        ],
        "fallback_search_query": "filetype:video programming terminal IDE",
    },
]


def _find_bin(name: str) -> str:
    if svs_common is not None and hasattr(svs_common, "find_bin"):
        found = svs_common.find_bin(name)
        if found:
            return found
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"未找到可执行文件: {name}")
    return found


def _run_cmd(cmd: Sequence[str], check: bool = True) -> subprocess.CompletedProcess:
    if svs_common is not None and hasattr(svs_common, "run_cmd"):
        return svs_common.run_cmd(list(cmd), check=check, capture=True)
    res = subprocess.run(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"命令失败 ({res.returncode}): {' '.join(cmd)}\n{(res.stderr or '')[-1200:]}")
    return res


def _ffmpeg_has_filter(filter_name: str) -> bool:
    if svs_common is not None and hasattr(svs_common, "ffmpeg_has_filter"):
        return bool(svs_common.ffmpeg_has_filter(filter_name))
    ffmpeg = _find_bin("ffmpeg")
    res = _run_cmd([ffmpeg, "-hide_banner", "-filters"], check=False)
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == filter_name:
            return True
    return False


def _ffprobe_json(path: Path) -> Dict[str, Any]:
    if svs_common is not None and hasattr(svs_common, "ffprobe_media"):
        return svs_common.ffprobe_media(path)
    ffprobe = _find_bin("ffprobe")
    res = _run_cmd([
        ffprobe, "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path.resolve()),
    ])
    return json.loads(res.stdout or "{}")


def _parse_fps(rate_str: str) -> float:
    if svs_common is not None and hasattr(svs_common, "parse_fps"):
        return float(svs_common.parse_fps(rate_str))
    s = str(rate_str or "").strip()
    if not s or s == "0/0":
        return 0.0
    if "/" in s:
        a, b = s.split("/", 1)
        bf = float(b)
        return float(a) / bf if bf else 0.0
    return float(s)


def _summarize_media(path: Path) -> Dict[str, Any]:
    meta = _ffprobe_json(path)
    streams = meta.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if svs_common is not None and hasattr(svs_common, "media_duration_sec"):
        duration = float(svs_common.media_duration_sec(meta))
    else:
        fmt = meta.get("format") or {}
        duration = float(
            fmt.get("duration")
            or (v_stream or {}).get("duration")
            or (a_stream or {}).get("duration")
            or 0.0
        )

    info: Dict[str, Any] = {
        "duration_sec": round(duration, 3),
        "format_name": str((meta.get("format") or {}).get("format_name") or ""),
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
    }
    if v_stream:
        if svs_common is not None and hasattr(svs_common, "parse_video_stream_geometry"):
            geom = svs_common.parse_video_stream_geometry(v_stream)
        else:
            cw = int(v_stream.get("width") or 0)
            ch = int(v_stream.get("height") or 0)
            rot = 0
            for sd in v_stream.get("side_data_list") or []:
                if isinstance(sd, dict) and sd.get("rotation") is not None:
                    try:
                        rot = int(round(float(sd["rotation"])))
                        break
                    except Exception:
                        pass
            if rot == 0:
                tag_rot = (v_stream.get("tags") or {}).get("rotate")
                if tag_rot is not None:
                    try:
                        rot = int(round(float(tag_rot)))
                    except Exception:
                        rot = 0
            dw, dh = (ch, cw) if (abs(rot) % 360) in (90, 270) else (cw, ch)
            geom = {
                "coded_width": cw,
                "coded_height": ch,
                "rotation_deg": rot,
                "display_width": dw,
                "display_height": dh,
                "orientation": "portrait" if dh >= dw else "landscape",
            }
        fps = _parse_fps(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "0/1"))
        info.update({
            "video_codec": str(v_stream.get("codec_name") or ""),
            "pix_fmt": str(v_stream.get("pix_fmt") or ""),
            "coded_width": geom["coded_width"],
            "coded_height": geom["coded_height"],
            "display_width": geom["display_width"],
            "display_height": geom["display_height"],
            "rotation_deg": geom["rotation_deg"],
            "orientation": geom["orientation"],
            "fps": round(fps, 3),
        })
    if a_stream:
        info.update({
            "audio_codec": str(a_stream.get("codec_name") or ""),
            "audio_sample_rate": int(a_stream.get("sample_rate") or 0),
            "audio_channels": int(a_stream.get("channels") or 0),
        })
    return info


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _repo_rel(path: Path, fallback_base: Optional[Path] = None) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        if fallback_base is not None:
            try:
                rel = resolved.relative_to(fallback_base.resolve()).as_posix()
                return rel if rel != "." else resolved.name
            except ValueError:
                pass
        return resolved.name


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", str(raw or ""))
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _is_commercial_open_license(license_short: str, license_url: str = "") -> bool:
    blob = f"{license_short} {license_url}".strip()
    if not blob:
        return False
    for bad in FORBIDDEN_LICENSE_PATTERNS:
        if bad.search(blob):
            return False
    return any(ok.search(blob) for ok in ALLOWED_LICENSE_PATTERNS)


class _NetClient:
    """自动适配直连优先 + 环境变量代理兜底的 HTTP 客户端（规避 socks 代理 TLS 异常）。"""

    def __init__(self, timeout: int = 45) -> None:
        self.timeout = timeout
        self._direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._env_opener = urllib.request.build_opener()
        self._prefer_direct: Optional[bool] = None

    def _open(self, url: str) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        req = urllib.request.Request(url, headers=headers)
        order = (
            [True, False]
            if self._prefer_direct is None
            else ([True, False] if self._prefer_direct else [False, True])
        )
        last_err: Optional[Exception] = None
        for use_direct in order:
            opener = self._direct_opener if use_direct else self._env_opener
            try:
                resp = opener.open(req, timeout=self.timeout)
                if self._prefer_direct is None:
                    self._prefer_direct = use_direct
                return resp
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"网络请求失败 ({url}): {last_err}")

    def get_json(self, url: str) -> Dict[str, Any]:
        with self._open(url) as resp:
            data = resp.read().decode("utf-8", errors="replace")
            return json.loads(data)

    def download_file(self, url: str, dest: Path, max_bytes: int) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        total = 0
        try:
            with self._open(url) as resp, tmp.open("wb") as out:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"远端文件体积超出上限: {int(cl)} > {max_bytes}")
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"下载体积超出上限: {total} > {max_bytes}")
                    out.write(chunk)
            tmp.replace(dest)
            return total
        except Exception:
            if tmp.exists():
                tmp.unlink()
            raise


def _query_wikimedia_file(net: _NetClient, file_title: str) -> Optional[Dict[str, Any]]:
    title = file_title if file_title.startswith("File:") else f"File:{file_title}"
    query_attempts = (
        {
            "action": "query",
            "titles": title,
            "prop": "videoinfo",
            "viprop": "url|size|mime|sha1|extmetadata|derivatives",
            "format": "json",
            "redirects": "1",
        },
        {
            "action": "query",
            "titles": title,
            "prop": "imageinfo",
            "iiprop": "url|size|mime|sha1|extmetadata",
            "format": "json",
            "redirects": "1",
        },
    )
    for params_dict in query_attempts:
        params = urllib.parse.urlencode(params_dict)
        data = net.get_json(f"{WIKIMEDIA_API}?{params}")
        pages = (data.get("query") or {}).get("pages") or {}
        for _, page in pages.items():
            if page.get("missing") is not None:
                return None
            vinfo_list = page.get("videoinfo") or page.get("imageinfo") or []
            if not vinfo_list:
                continue
            vi = vinfo_list[0]
            ext = vi.get("extmetadata") or {}
            lic_short = _strip_html((ext.get("LicenseShortName") or {}).get("value", ""))
            lic_url = _strip_html((ext.get("LicenseUrl") or {}).get("value", ""))
            artist = _strip_html((ext.get("Artist") or {}).get("value", "")) or "Wikimedia Commons contributor"
            desc = _strip_html((ext.get("ImageDescription") or {}).get("value", ""))
            if not _is_commercial_open_license(lic_short, lic_url):
                return None
            orig_url = str(vi.get("url") or "")
            orig_size = int(vi.get("size") or 0)
            mime = str(vi.get("mime") or "")
            if not orig_url or not (
                mime.startswith("video/") or orig_url.lower().endswith((".webm", ".mp4", ".ogv", ".mov"))
            ):
                return None

            chosen_url = orig_url
            chosen_size = orig_size
            chosen_variant = "original"
            derivatives = vi.get("derivatives") or []
            scored: List[Tuple[int, int, int, str, str]] = []
            for d in derivatives:
                src = str(d.get("src") or "")
                if not src:
                    continue
                if src.startswith("//"):
                    src = "https:" + src
                h = int(d.get("height") or 0)
                bw = int(d.get("bandwidth") or 0)
                d_type = str(d.get("type") or "").lower()
                short_title = str(d.get("short") or d.get("title") or f"{h}p")
                if "webm" not in d_type and "mp4" not in d_type:
                    continue
                if 680 <= h <= 760:
                    prio = 0
                elif 440 <= h <= 540:
                    prio = 1
                elif 1000 <= h <= 1120:
                    prio = 2
                elif 320 <= h <= 439:
                    prio = 3
                else:
                    prio = 4
                est_size = int(d.get("size") or 0)
                if est_size <= 0 and bw > 0 and float(vi.get("duration") or 0.0) > 0:
                    est_size = int(bw * float(vi.get("duration")) / 8.0)
                sort_size = est_size if est_size > 0 else 10**9
                scored.append((prio, sort_size, est_size, src, short_title))

            if orig_size > 20 * 1024 * 1024 and scored:
                scored.sort(key=lambda item: (item[0], item[1]))
                chosen_size = scored[0][2]
                chosen_url = scored[0][3]
                chosen_variant = scored[0][4]

            canonical_title = str(page.get("title") or title)
            clean_name = canonical_title[5:] if canonical_title.startswith("File:") else canonical_title
            page_url = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(
                canonical_title.replace(" ", "_"), safe=":/(),-."
            )
            direct_entry = "https://commons.wikimedia.org/wiki/Special:FilePath/" + urllib.parse.quote(
                clean_name.replace(" ", "_"), safe="(),-."
            )
            return {
                "source_provider": "wikimedia_commons",
                "source_title": canonical_title,
                "source_page_url": page_url,
                "source_direct_entrypoint": direct_entry,
                "source_media_url": chosen_url,
                "original_media_url": orig_url,
                "media_variant": chosen_variant,
                "estimated_size_bytes": chosen_size,
                "original_duration_sec": round(float(vi.get("duration") or 0.0), 3),
                "author": artist[:200],
                "license_short": lic_short,
                "license_url": lic_url,
                "license_verified_commercial_open": True,
                "source_description": desc[:300],
            }
    return None


def _search_wikimedia_fallback(net: _NetClient, query: str, limit: int = 8) -> List[str]:
    params = urllib.parse.urlencode({
        "action": "query",
        "list": "search",
        "srnamespace": "6",
        "srsearch": query,
        "srlimit": str(limit),
        "format": "json",
    })
    try:
        data = net.get_json(f"{WIKIMEDIA_API}?{params}")
        hits = (data.get("query") or {}).get("search") or []
        return [
            str(h.get("title") or "")
            for h in hits
            if str(h.get("title") or "").lower().endswith((".webm", ".mp4", ".ogv"))
        ]
    except Exception:
        return []


def _trim_to_benchmark_mp4(
    src_path: Path,
    dst_path: Path,
    preferred_start_sec: float,
    target_duration_sec: float,
) -> Tuple[float, float]:
    """将下载的公开视频裁剪为 5–20s 标准化 H.264/AAC MP4（保持原始画幅方向与音轨真实性）。"""
    ffmpeg = _find_bin("ffmpeg")
    info = _summarize_media(src_path)
    src_dur = float(info.get("duration_sec") or 0.0)
    if src_dur <= 0.5:
        raise RuntimeError(f"源视频时长异常 ({src_dur}s): {src_path}")

    clip_dur = min(target_duration_sec, max(5.0, src_dur))
    if src_dur <= target_duration_sec + 1.0:
        start_sec = 0.0
        clip_dur = min(src_dur, 20.0)
    else:
        max_start = max(0.0, src_dur - clip_dur)
        start_sec = min(preferred_start_sec, max_start)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        "scale='if(gt(iw,ih),min(1280,iw),-2)':'if(gt(iw,ih),-2,min(1280,ih))',"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p"
    )
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start_sec:.3f}",
        "-i", str(src_path),
        "-t", f"{clip_dur:.3f}",
        "-map", "0:v:0",
    ]
    if info.get("has_audio"):
        cmd.extend(["-map", "0:a:0?"])
    cmd.extend([
        "-vf", vf,
        "-r", "30",
        "-fps_mode", "cfr",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
    ])
    if info.get("has_audio"):
        cmd.extend(["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(dst_path)])
    _run_cmd(cmd)
    return round(start_sec, 3), round(start_sec + clip_dur, 3)


def _generate_deterministic_code_demo(dst_path: Path, duration_sec: float = 10.0) -> Optional[Dict[str, Any]]:
    """使用 PIL + FFmpeg 确定性生成 9:16 竖屏代码与图表动效基准素材（零 drawtext 依赖）。"""
    try:
        from PIL import Image, ImageDraw, ImageFont  # type: ignore
    except Exception:
        return None

    ffmpeg = _find_bin("ffmpeg")
    width, height, fps = 1080, 1920, 30
    total_frames = int(round(duration_sec * fps))

    font_candidates = [
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Monaco.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ]
    font_path = next((p for p in font_candidates if Path(p).is_file()), None)
    try:
        if font_path:
            font_title = ImageFont.truetype(font_path, 44)
            font_code = ImageFont.truetype(font_path, 30)
            font_small = ImageFont.truetype(font_path, 26)
        else:
            raise OSError("no system monospace font found")
    except Exception:
        font_title = ImageFont.load_default()
        font_code = ImageFont.load_default()
        font_small = ImageFont.load_default()

    code_lines = [
        "def evaluate_pipeline_clip(edl, audio_metrics):",
        "    # Benchmark Wave 1-3 deterministic check",
        "    lufs = audio_metrics['integrated_lufs']",
        "    drift_ms = audio_metrics['av_sync_drift_ms']",
        "    skin_ok = edl['skin_vector_pass_ratio'] >= 0.92",
        "    assert -15.5 <= lufs <= -12.5, 'loudness out'",
        "    assert abs(drift_ms) <= 35.0, 'sync drift'",
        "    return {'pass': skin_ok, 'score': 98.4}",
    ]
    metrics = [
        ("A/V Sync", 0.96, (56, 189, 248)),
        ("Skin Vector", 0.94, (52, 211, 153)),
        ("Style Lock", 1.00, (167, 139, 250)),
        ("Cut Rhythm", 0.89, (251, 191, 36)),
    ]

    wav_path = dst_path.with_suffix(".tmp_code_audio.wav")
    sr = 48000
    n_samples = int(sr * duration_sec)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames_buf = bytearray()
        for i in range(n_samples):
            t = i / sr
            beat_t = t % 0.5
            env = math.exp(-beat_t * 28.0) if beat_t < 0.12 else 0.0
            freq = 440.0 if int(t / 0.5) % 4 == 0 else 330.0
            val = 0.12 * env * math.sin(2.0 * math.pi * freq * t)
            frames_buf.extend(struct.pack("<h", max(-32767, min(32767, int(val * 32767)))))
        wf.writeframes(bytes(frames_buf))

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "-",
        "-i", str(wav_path),
        "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        str(dst_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for f_idx in range(total_frames):
            t = f_idx / float(fps)
            prog = min(1.0, t / max(1.0, duration_sec - 1.5))
            img = Image.new("RGB", (width, height), (15, 23, 42))
            draw = ImageDraw.Draw(img)

            draw.rounded_rectangle([72, 200, 1008, 340], radius=24, fill=(30, 41, 59), outline=(56, 189, 248), width=3)
            draw.text((110, 244), "SVS BENCHMARK // CODE & METRICS", fill=(241, 245, 249), font=font_title)

            draw.rounded_rectangle([72, 380, 1008, 960], radius=24, fill=(17, 24, 39), outline=(71, 85, 105), width=2)
            for dot_i, col in enumerate(((248, 113, 113), (251, 191, 36), (52, 211, 153))):
                cx = 112 + dot_i * 34
                draw.ellipse([cx - 9, 412, cx + 9, 430], fill=col)
            draw.text((220, 408), "pipeline_eval.py", fill=(148, 163, 184), font=font_small)

            total_chars = sum(len(line) for line in code_lines)
            shown_chars = int(round(total_chars * min(1.0, prog * 1.25)))
            rem = shown_chars
            y_cursor = 472
            for line_no, line in enumerate(code_lines, start=1):
                draw.text((100, y_cursor), f"{line_no:02d}", fill=(100, 116, 139), font=font_code)
                part = line[:max(0, rem)]
                rem -= len(line)
                color = (148, 163, 184) if line.strip().startswith("#") else (226, 232, 240)
                if line.startswith("def "):
                    color = (56, 189, 248)
                elif "assert " in line:
                    color = (251, 191, 36)
                elif "return " in line:
                    color = (52, 211, 153)
                draw.text((160, y_cursor), part, fill=color, font=font_code)
                y_cursor += 56

            draw.rounded_rectangle([72, 1000, 1008, 1460], radius=24, fill=(30, 41, 59), outline=(71, 85, 105), width=2)
            draw.text((108, 1034), f"LIVE QA TELEMETRY  t={t:04.1f}s", fill=(226, 232, 240), font=font_small)
            bar_y = 1104
            for idx_m, (label, target_ratio, bar_col) in enumerate(metrics):
                ease = min(1.0, max(0.0, (t - 0.6 - idx_m * 0.45) / 2.2))
                cur_ratio = target_ratio * (1.0 - (1.0 - ease) ** 3)
                draw.text((108, bar_y), label, fill=(203, 213, 225), font=font_small)
                track_x1, track_x2 = 340, 860
                draw.rounded_rectangle([track_x1, bar_y + 4, track_x2, bar_y + 34], radius=10, fill=(51, 65, 85))
                fill_x2 = track_x1 + int((track_x2 - track_x1) * cur_ratio)
                if fill_x2 > track_x1 + 8:
                    draw.rounded_rectangle([track_x1, bar_y + 4, fill_x2, bar_y + 34], radius=10, fill=bar_col)
                draw.text((882, bar_y), f"{int(round(cur_ratio * 100)):3d}%", fill=(241, 245, 249), font=font_small)
                bar_y += 82

            proc.stdin.write(img.tobytes())
        proc.stdin.close()
        stderr_out = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"合成 code_demo 失败 ({rc}): {stderr_out[-800:]}")
    finally:
        if wav_path.exists():
            wav_path.unlink()

    return {
        "source_provider": "repo_deterministic_generator",
        "source_title": "Deterministic 9:16 Python Code & QA Chart Benchmark",
        "source_page_url": "local://dev_tools/build_benchmark_corpus.py",
        "source_direct_entrypoint": "local://dev_tools/build_benchmark_corpus.py#code_chart_vertical",
        "source_media_url": "local://dev_tools/build_benchmark_corpus.py#code_chart_vertical",
        "original_media_url": "local://dev_tools/build_benchmark_corpus.py#code_chart_vertical",
        "media_variant": "synthetic_1080x1920_30fps",
        "original_duration_sec": duration_sec,
        "author": "short-video-studio deterministic benchmark generator",
        "license_short": "CC0 1.0",
        "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
        "license_verified_commercial_open": True,
        "source_description": "Deterministic PIL-rendered 9:16 code + live bar chart telemetry clip for OCR/chart readability QA.",
        "trim_window_sec": [0.0, duration_sec],
    }


def download_corpus(
    corpus_dir: Path,
    sources_path: Path,
    industries_filter: Optional[set[str]] = None,
    force: bool = False,
    max_download_mb: int = 80,
    timeout: int = 45,
) -> Dict[str, Any]:
    raw_dir = corpus_dir / "raw"
    cache_dir = corpus_dir / "_cache"
    raw_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    existing: Dict[str, Any] = {}
    if sources_path.is_file():
        try:
            existing = json.loads(sources_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    industries_out: Dict[str, List[Dict[str, Any]]] = dict(existing.get("industries") or {})
    net = _NetClient(timeout=timeout)
    max_bytes = max_download_mb * 1024 * 1024

    for slot in CURATED_SLOTS:
        ind = slot["industry"]
        if industries_filter and ind not in industries_filter:
            continue
        clip_id = slot["clip_id"]
        dst_path = raw_dir / ind / f"{clip_id}.mp4"
        dst_path.parent.mkdir(parents=True, exist_ok=True)

        existing_entry = next(
            (e for e in (industries_out.get(ind) or []) if e.get("clip_id") == clip_id),
            None,
        )
        if (
            dst_path.is_file()
            and not force
            and existing_entry
            and existing_entry.get("download_status") == "downloaded_and_verified"
            and dst_path.stat().st_size > 1024
        ):
            print(f"[skip-cached] {ind}/{clip_id} -> {_repo_rel(dst_path, fallback_base=corpus_dir)}")
            existing_entry["local_rel_path"] = _repo_rel(dst_path, fallback_base=corpus_dir)
            existing_entry["sha256"] = _sha256_file(dst_path)
            existing_entry["size_bytes"] = dst_path.stat().st_size
            existing_entry["media_info"] = _summarize_media(dst_path)
            continue

        record: Optional[Dict[str, Any]] = None

        if slot.get("synthetic_kind") == "code_chart_vertical":
            print(f"[generate] {ind}/{clip_id} (deterministic PIL code+chart)...")
            synth_meta = _generate_deterministic_code_demo(dst_path, duration_sec=float(slot["target_duration_sec"]))
            if synth_meta is not None:
                record = {
                    "clip_id": clip_id,
                    "industry": ind,
                    "role": slot["role"],
                    "description": slot["description"],
                    "download_status": "downloaded_and_verified",
                    "local_rel_path": _repo_rel(dst_path, fallback_base=corpus_dir),
                    **synth_meta,
                }

        if record is None:
            candidate_titles = list(slot["candidates"])
            meta_hit: Optional[Dict[str, Any]] = None
            tried: set[str] = set()

            def _try_titles(titles: Sequence[str]) -> Optional[Dict[str, Any]]:
                for cand in titles:
                    if not cand or cand in tried:
                        continue
                    tried.add(cand)
                    try:
                        info = _query_wikimedia_file(net, cand)
                    except Exception as exc:
                        print(f"  [warn] 查询 {cand} 失败: {exc}")
                        continue
                    if info is None:
                        continue
                    if int(info.get("estimated_size_bytes") or 0) > max_bytes:
                        print(f"  [skip-large] {cand} (~{info['estimated_size_bytes'] / 1e6:.1f} MB > {max_download_mb} MB)")
                        continue
                    dl_urls = [info["source_media_url"]]
                    if info.get("original_media_url") and info["original_media_url"] not in dl_urls:
                        dl_urls.append(info["original_media_url"])
                    for dl_url in dl_urls:
                        ext = Path(urllib.parse.urlparse(dl_url).path).suffix or ".webm"
                        cache_key = hashlib.sha1(dl_url.encode("utf-8")).hexdigest()[:16]
                        cached_src = cache_dir / f"{clip_id}_{cache_key}{ext}"
                        try:
                            if not cached_src.is_file() or force:
                                print(f"[download] {ind}/{clip_id} <- {info['source_title']} ({info['license_short']})")
                                net.download_file(dl_url, cached_src, max_bytes=max_bytes)
                            trim_start, trim_end = _trim_to_benchmark_mp4(
                                cached_src,
                                dst_path,
                                preferred_start_sec=float(slot.get("preferred_start_sec") or 0.0),
                                target_duration_sec=float(slot.get("target_duration_sec") or 12.0),
                            )
                            info["source_media_url"] = dl_url
                            info["trim_window_sec"] = [trim_start, trim_end]
                            return info
                        except Exception as exc:
                            print(f"  [warn] 下载/转码 {cand} ({dl_url}) 失败: {exc}")
                            if dst_path.exists():
                                dst_path.unlink()
                return None

            meta_hit = _try_titles(candidate_titles)
            if meta_hit is None and slot.get("fallback_search_query"):
                print(f"  [fallback-search] {ind}/{clip_id}: {slot['fallback_search_query']}")
                more_titles = _search_wikimedia_fallback(net, str(slot["fallback_search_query"]), limit=10)
                meta_hit = _try_titles(more_titles)

            if meta_hit is None:
                raise RuntimeError(f"无法获取可用公开素材: {ind}/{clip_id}（所有候选源均失败或不符合开源商用许可）")

            record = {
                "clip_id": clip_id,
                "industry": ind,
                "role": slot["role"],
                "description": slot["description"],
                "download_status": "downloaded_and_verified",
                "local_rel_path": _repo_rel(dst_path, fallback_base=corpus_dir),
                **meta_hit,
            }

        record["sha256"] = _sha256_file(dst_path)
        record["size_bytes"] = dst_path.stat().st_size
        record["media_info"] = _summarize_media(dst_path)

        ind_list = [e for e in (industries_out.get(ind) or []) if e.get("clip_id") != clip_id]
        ind_list.append(record)
        ind_list.sort(key=lambda e: str(e.get("clip_id") or ""))
        industries_out[ind] = ind_list
        print(
            f"  [ok] {record['local_rel_path']} "
            f"{record['media_info'].get('display_width')}x{record['media_info'].get('display_height')} "
            f"{record['media_info'].get('duration_sec')}s "
            f"audio={record['media_info'].get('has_audio')} "
            f"license={record['license_short']}"
        )

    payload = {
        "schema_version": "1.0",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "corpus_root_rel": _repo_rel(corpus_dir),
        "policy": {
            "media_gitignored": True,
            "commercial_open_licenses_only": True,
            "rejected_license_clauses": ["NC", "ND", "Fair Use", "All Rights Reserved"],
        },
        "industries": industries_out,
        "adversarial_suites": existing.get("adversarial_suites") or {},
    }
    sources_path.parent.mkdir(parents=True, exist_ok=True)
    sources_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _generate_physical_room_ir(
    ir_wav_path: Path,
    sample_rate: int = 48000,
    rt60_sec: float = 0.85,
    seed: int = 20261201,
) -> Path:
    """生成确定性物理房间脉冲响应（早反射 + 高频空气吸收指数衰减扩散尾，纯 stdlib 实现）。"""
    rng = random.Random(seed)
    ir_dur = min(1.4, rt60_sec * 1.35)
    n = int(sample_rate * ir_dur)
    samples = [0.0] * n
    samples[0] = 1.0
    early_taps = [(0.012, 0.58), (0.023, -0.44), (0.037, 0.36), (0.053, -0.29), (0.071, 0.22)]
    for delay_s, amp in early_taps:
        idx = int(delay_s * sample_rate)
        if 0 <= idx < n:
            samples[idx] += amp

    decay_k = math.log(1000.0) / max(0.1, rt60_sec)
    lp_state = 0.0
    start_tail = int(0.018 * sample_rate)
    for i in range(start_tail, n):
        t = i / float(sample_rate)
        env = 0.34 * math.exp(-decay_k * t)
        white = rng.uniform(-1.0, 1.0)
        alpha = max(0.08, 0.45 * math.exp(-1.2 * t))
        lp_state = lp_state + alpha * (white - lp_state)
        samples[i] += env * lp_state

    peak = max(abs(x) for x in samples) or 1.0
    norm = 0.85 / peak
    ir_wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(ir_wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        buf = bytearray()
        for x in samples:
            v = max(-32767, min(32767, int(round(x * norm * 32767))))
            buf.extend(struct.pack("<h", v))
        wf.writeframes(bytes(buf))
    return ir_wav_path


def _pick_raw_clip(corpus_dir: Path, industry: str, index: int = 0) -> Path:
    ind_dir = corpus_dir / "raw" / industry
    clips = sorted(ind_dir.glob("*.mp4")) if ind_dir.is_dir() else []
    if not clips:
        raise FileNotFoundError(f"缺少 {industry} 行业原始素材，请先执行 --download（查找目录: {ind_dir}）")
    return clips[min(index, len(clips) - 1)]


def _pick_audio_bearing_talking_clips(corpus_dir: Path) -> Tuple[Path, Path]:
    th_dir = corpus_dir / "raw" / "talking_head"
    clips = sorted(th_dir.glob("*.mp4")) if th_dir.is_dir() else []
    if not clips:
        raise FileNotFoundError("缺少 talking_head 原始素材，请先执行 --download")
    with_audio = [c for c in clips if _summarize_media(c).get("has_audio")]
    if not with_audio:
        raise RuntimeError("talking_head 目录下没有任何含音轨的视频文件，无法生成人声类对抗毒丸")
    primary = with_audio[0]
    secondary = with_audio[1] if len(with_audio) > 1 else primary
    return primary, secondary


def _record_adv_file(path: Path, corpus_dir: Optional[Path] = None, **extra: Any) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "rel_path": _repo_rel(path, fallback_base=corpus_dir),
        "filename": path.name,
        "sha256": _sha256_file(path),
        "size_bytes": path.stat().st_size,
        "media_info": _summarize_media(path),
    }
    item.update(extra)
    return item


def _build_poison_reverb_noise(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 1：真实物理卷积房间混响（RT60≈0.85s）+ 非平稳油烟/街道低频噪声。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_reverb_noise"
    suite_dir.mkdir(parents=True, exist_ok=True)
    src_talk, _ = _pick_audio_bearing_talking_clips(corpus_dir)
    info = _summarize_media(src_talk)
    dur = min(12.0, float(info.get("duration_sec") or 10.0))

    ir_path = _generate_physical_room_ir(suite_dir / "room_ir_rt60_085s.wav", rt60_sec=0.85, seed=20261201)
    out_mp4 = suite_dir / "reverb_noise_talking_01.mp4"

    def _run_reverb_mix(use_afir: bool) -> None:
        if use_afir:
            reverb_branch = (
                "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono[dry];"
                "[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono[ir];"
                "[dry][ir]afir=dry=9:wet=10:gtype=gn,volume=1.15[rev]"
            )
        else:
            reverb_branch = (
                "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,"
                "aecho=0.8:0.88:42|88|145:0.45|0.32|0.22[rev]"
            )

        fc = (
            f"{reverb_branch};"
            f"anoisesrc=color=brown:sample_rate=48000:duration={dur:.3f}:seed=101,"
            "lowpass=f=380,highpass=f=55,tremolo=f=0.45:d=0.65,"
            "volume='0.24*(0.7+0.3*sin(2*PI*0.25*t))':eval=frame[hood];"
            f"anoisesrc=color=pink:sample_rate=48000:duration={dur:.3f}:seed=202,"
            "bandpass=f=240:width_type=h:w=320,"
            "volume='0.18*(0.55+0.45*sin(2*PI*0.18*t+0.7))':eval=frame[street];"
            "[rev][hood][street]amix=inputs=3:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.92,aformat=channel_layouts=stereo[aout]"
        )
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_talk),
            "-i", str(ir_path),
            "-t", f"{dur:.3f}",
            "-filter_complex", fc,
            "-map", "0:v:0",
            "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
        _run_cmd(cmd)

    engine = "ffmpeg_afir"
    if _ffmpeg_has_filter("afir"):
        try:
            _run_reverb_mix(use_afir=True)
        except RuntimeError:
            engine = "ffmpeg_aecho_fallback"
            _run_reverb_mix(use_afir=False)
    else:
        engine = "ffmpeg_aecho_fallback"
        _run_reverb_mix(use_afir=False)

    manifest = {
        "suite_id": "poison_reverb_noise",
        "status": "synthesized_and_verified",
        "description": "物理卷积房间混响（RT60≈0.85s）+ 非平稳油烟机低频轰鸣与街道起伏噪声",
        "target_waves": ["Wave 1 Audio Cleaning", "Wave 2 ASR Robustness"],
        "source_clip_rel": _repo_rel(src_talk, fallback_base=corpus_dir),
        "convolution_engine": engine,
        "params": {"rt60_sec": 0.85, "hood_noise_band_hz": [55, 380], "street_noise_center_hz": 240, "seed": 20261201},
        "files": [
            _record_adv_file(out_mp4, corpus_dir=corpus_dir, role="poison_audio_aroll"),
            _record_adv_file(ir_path, corpus_dir=corpus_dir, role="room_impulse_response_wav"),
        ],
    }
    mpath = suite_dir / "case_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_rel_path"] = _repo_rel(mpath, fallback_base=corpus_dir)
    return manifest


def _build_poison_log_mixed_wb(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 2：模拟低对比度 Log 曲线 + 相邻镜头 3200K/6000K 剧烈色温断层。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_log_mixed_wb"
    suite_dir.mkdir(parents=True, exist_ok=True)

    src_talk, _ = _pick_audio_bearing_talking_clips(corpus_dir)
    src_cat = _pick_raw_clip(corpus_dir, "catering", 0)
    src_home = _pick_raw_clip(corpus_dir, "home_space", 0)

    has_ct = _ffmpeg_has_filter("colortemperature")
    log_vf = (
        "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,"
        "curves=all='0/0.09 0.25/0.32 0.5/0.49 0.75/0.64 1/0.84',"
        "eq=saturation=0.42:contrast=0.76,format=yuv420p"
    )
    warm_ct = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,colortemperature=temperature=3200:mix=1.0,eq=saturation=1.18,format=yuv420p"
    cool_ct = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,colortemperature=temperature=7600:mix=1.0,eq=saturation=1.12,format=yuv420p"
    warm_cb = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,colorbalance=rs=0.22:gs=0.04:bs=-0.26:rm=0.18:gm=0.02:bm=-0.22,format=yuv420p"
    cool_cb = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,colorbalance=rs=-0.22:gs=0.03:bs=0.26:rm=-0.18:gm=0.04:bm=0.22,format=yuv420p"

    def _encode_variant(src: Path, dst: Path, vf: str, dur: float, comment: str) -> None:
        info = _summarize_media(src)
        eff_dur = min(dur, max(1.0, float(info.get("duration_sec") or dur)))
        # 注意：所有输入参数（-i）必须在任何输出滤镜/编码参数之前
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src)]
        if not info.get("has_audio"):
            cmd.extend(["-f", "lavfi", "-t", f"{eff_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
        cmd.extend(["-t", f"{eff_dur:.3f}"])
        if info.get("has_audio"):
            cmd.extend(["-map", "0:v:0", "-map", "0:a:0"])
        else:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
        cmd.extend([
            "-vf", vf, "-r", "30", "-fps_mode", "cfr",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p",
            "-metadata:s:v:0", f"comment={comment}",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart",
            str(dst),
        ])
        _run_cmd(cmd)

    shot_log = suite_dir / "shot_01_log_flat.mp4"
    shot_3200 = suite_dir / "shot_02_wb_3200k_warm.mp4"
    shot_6000 = suite_dir / "shot_03_wb_6000k_cool.mp4"
    seq_mp4 = suite_dir / "mixed_wb_sequence.mp4"

    _encode_variant(src_talk, shot_log, log_vf, 5.0, "simulated_slog3_log_profile")
    wb_engine = "colortemperature" if has_ct else "colorbalance_fallback"
    try:
        _encode_variant(src_cat, shot_3200, warm_ct if has_ct else warm_cb, 5.0, "simulated_wb_3200k_tungsten")
        _encode_variant(src_home, shot_6000, cool_ct if has_ct else cool_cb, 5.0, "simulated_wb_6000k_cool_daylight")
    except RuntimeError:
        wb_engine = "colorbalance_fallback"
        _encode_variant(src_cat, shot_3200, warm_cb, 5.0, "simulated_wb_3200k_tungsten")
        _encode_variant(src_home, shot_6000, cool_cb, 5.0, "simulated_wb_6000k_cool_daylight")

    d_log = float(_summarize_media(shot_log).get("duration_sec") or 3.0)
    d_warm = float(_summarize_media(shot_3200).get("duration_sec") or 3.0)
    d_cool = float(_summarize_media(shot_6000).get("duration_sec") or 3.0)
    seg = round(min(3.0, d_log, d_warm, d_cool), 3)
    s3_start = round(min(1.0, max(0.0, d_warm - seg)), 3)

    fc = (
        "[1:v]split=2[v1a][v1b];[1:a]asplit=2[a1a][a1b];"
        f"[0:v]trim=0:{seg:.3f},setpts=PTS-STARTPTS[v0];[0:a]atrim=0:{seg:.3f},asetpts=PTS-STARTPTS[a0];"
        f"[v1a]trim=0:{seg:.3f},setpts=PTS-STARTPTS[v1];[a1a]atrim=0:{seg:.3f},asetpts=PTS-STARTPTS[a1];"
        f"[2:v]trim=0:{seg:.3f},setpts=PTS-STARTPTS[v2];[2:a]atrim=0:{seg:.3f},asetpts=PTS-STARTPTS[a2];"
        f"[v1b]trim={s3_start:.3f}:{s3_start + seg:.3f},setpts=PTS-STARTPTS[v3];"
        f"[a1b]atrim={s3_start:.3f}:{s3_start + seg:.3f},asetpts=PTS-STARTPTS[a3];"
        "[v0][a0][v1][a1][v2][a2][v3][a3]concat=n=4:v=1:a=1[vout][aout]"
    )
    _run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(shot_log), "-i", str(shot_3200), "-i", str(shot_6000),
        "-filter_complex", fc,
        "-map", "[vout]", "-map", "[aout]",
        "-r", "30", "-fps_mode", "cfr",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        str(seq_mp4),
    ])

    manifest = {
        "suite_id": "poison_log_mixed_wb",
        "status": "synthesized_and_verified",
        "description": "模拟低对比度平坦 Log 曲线 + 相邻镜头 3200K 暖色/6000K+ 冷色剧烈白平衡断层",
        "target_waves": ["Wave 1 Color/Log Recovery", "Wave 2 Shot-to-Shot WB Normalization"],
        "wb_engine": wb_engine,
        "sequence_cuts_sec": [
            {"start": 0.0, "end": seg, "profile": "log_flat_low_contrast"},
            {"start": seg, "end": round(seg * 2, 3), "profile": "wb_3200k_warm"},
            {"start": round(seg * 2, 3), "end": round(seg * 3, 3), "profile": "wb_6000k_cool"},
            {"start": round(seg * 3, 3), "end": round(seg * 4, 3), "profile": "wb_3200k_warm"},
        ],
        "files": [
            _record_adv_file(shot_log, corpus_dir=corpus_dir, color_profile="log_flat"),
            _record_adv_file(shot_3200, corpus_dir=corpus_dir, color_profile="wb_3200k_warm"),
            _record_adv_file(shot_6000, corpus_dir=corpus_dir, color_profile="wb_6000k_cool"),
            _record_adv_file(seq_mp4, corpus_dir=corpus_dir, color_profile="mixed_adjacent_cuts"),
        ],
    }
    mpath = suite_dir / "case_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_rel_path"] = _repo_rel(mpath, fallback_base=corpus_dir)
    return manifest


def _build_poison_retake_interruption(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 3：拼接重复口误重拍 + 0.72s 句内长卡顿 + 模拟场外插话。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_retake_interruption"
    suite_dir.mkdir(parents=True, exist_ok=True)

    src_main, src_other = _pick_audio_bearing_talking_clips(corpus_dir)
    main_dur = float(_summarize_media(src_main).get("duration_sec") or 10.0)
    other_dur = float(_summarize_media(src_other).get("duration_sec") or 10.0)

    t_take1 = round(min(2.8, max(1.2, main_dur * 0.30)), 3)
    t_stall = 0.72
    t_interrupt = round(min(1.7, max(0.9, other_dur * 0.22)), 3)
    t_take2 = round(min(6.0, max(2.5, main_dur - 0.4)), 3)

    out_mp4 = suite_dir / "retake_interruption_aroll.mp4"
    v_stall_start = round(min(t_take1, max(0.0, main_dur - t_stall - t_interrupt - 0.1)), 3)
    v_int_start = round(min(v_stall_start + t_stall, max(0.0, main_dur - t_interrupt - 0.05)), 3)
    a_int_start = round(min(1.5, max(0.0, other_dur - t_interrupt - 0.1)), 3)

    pitch_shift = "asetrate=55680,aresample=48000,atempo=0.862069," if src_main == src_other else ""
    fc = (
        "[0:v]fps=30,scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,format=yuv420p,"
        "split=4[vs0][vs1][vs2][vs3];"
        "[0:a]aresample=48000,aformat=channel_layouts=stereo,asplit=3[as0][as1][as2];"
        f"[vs0]trim=0:{t_take1:.3f},setpts=PTS-STARTPTS[v0];"
        f"[as0]atrim=0:{t_take1:.3f},asetpts=PTS-STARTPTS[a0];"
        f"[vs1]trim={v_stall_start:.3f}:{v_stall_start + t_stall:.3f},setpts=PTS-STARTPTS[v1];"
        f"[as1]atrim={v_stall_start:.3f}:{v_stall_start + t_stall:.3f},asetpts=PTS-STARTPTS,volume=0.01[a1];"
        f"[vs2]trim={v_int_start:.3f}:{v_int_start + t_interrupt:.3f},setpts=PTS-STARTPTS[v2];"
        f"[1:a]aresample=48000,aformat=channel_layouts=stereo,"
        f"atrim={a_int_start:.3f}:{a_int_start + t_interrupt:.3f},asetpts=PTS-STARTPTS,"
        f"{pitch_shift}highpass=f=320,lowpass=f=2800,aecho=0.8:0.85:55|110:0.45|0.3,volume=0.45,"
        f"atrim=0:{t_interrupt:.3f},asetpts=PTS-STARTPTS[a2];"
        f"[vs3]trim=0:{t_take2:.3f},setpts=PTS-STARTPTS[v3];"
        f"[as2]atrim=0:{t_take2:.3f},asetpts=PTS-STARTPTS[a3];"
        "[v0][a0][v1][a1][v2][a2][v3][a3]concat=n=4:v=1:a=1[vout][aout]"
    )
    _run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_main),
        "-i", str(src_other),
        "-filter_complex", fc,
        "-map", "[vout]", "-map", "[aout]",
        "-r", "30", "-fps_mode", "cfr",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        str(out_mp4),
    ])

    s1_end = round(t_take1, 3)
    s2_end = round(s1_end + t_stall, 3)
    s3_end = round(s2_end + t_interrupt, 3)
    s4_end = round(s3_end + t_take2, 3)
    manifest = {
        "suite_id": "poison_retake_interruption",
        "status": "synthesized_and_verified",
        "description": "重复口误重拍 + 0.72s 句内长卡顿 + 远场场外插话 A-roll 综合毒丸",
        "target_waves": ["Wave 1 Off-Mic Rejection", "Wave 2 Retake Deduplication & Pause Trim"],
        "main_speaker_source_rel": _repo_rel(src_main, fallback_base=corpus_dir),
        "interrupter_source_rel": _repo_rel(src_other, fallback_base=corpus_dir),
        "ground_truth_segments": [
            {"label": "take1_aborted_duplicate", "start_sec": 0.0, "end_sec": s1_end, "expected_action": "drop"},
            {"label": "intra_sentence_stall_072s", "start_sec": s1_end, "end_sec": s2_end, "expected_action": "trim"},
            {"label": "off_mic_interruption", "start_sec": s2_end, "end_sec": s3_end, "expected_action": "drop"},
            {"label": "take2_clean_delivery", "start_sec": s3_end, "end_sec": s4_end, "expected_action": "keep"},
        ],
        "files": [_record_adv_file(out_mp4, corpus_dir=corpus_dir, role="poison_retake_aroll")],
    }
    mpath = suite_dir / "case_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_rel_path"] = _repo_rel(mpath, fallback_base=corpus_dir)
    return manifest


def _build_poison_opaque_filenames(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 4：无语义相机文件名（IMG_4021.MOV 等）+ 清空容器标签，验证纯视觉标引。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_opaque_filenames"
    pool_dir = suite_dir / "raw_pool"
    pool_dir.mkdir(parents=True, exist_ok=True)

    plan = [
        ("catering", 0, "IMG_4021.MOV", "b_roll"),
        ("workshop", 0, "IMG_4022.MOV", "b_roll"),
        ("home_space", 0, "DJI_0814.MP4", "b_roll"),
        ("clinic_beauty", 0, "MVI_9037.MP4", "b_roll"),
        ("talking_head", 0, "DSC_1182.MOV", "a_roll"),
        ("code_demo", 0, "C0049.MP4", "code_broll"),
    ]
    mapping: List[Dict[str, Any]] = []
    files: List[Dict[str, Any]] = []
    for ind, idx, opaque_name, expected_role in plan:
        src = _pick_raw_clip(corpus_dir, ind, idx)
        dst = pool_dir / opaque_name
        _run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-map_metadata", "-1",
            "-c", "copy",
            "-movflags", "+faststart",
            str(dst),
        ])
        mapping.append({
            "opaque_filename": opaque_name,
            "pool_rel_path": _repo_rel(dst, fallback_base=corpus_dir),
            "true_industry": ind,
            "expected_role": expected_role,
            "source_clip_rel": _repo_rel(src, fallback_base=corpus_dir),
        })
        files.append(_record_adv_file(dst, corpus_dir=corpus_dir, true_industry=ind, expected_role=expected_role))

    gt_path = suite_dir / "ground_truth_mapping.json"
    gt_payload = {
        "suite_id": "poison_opaque_filenames",
        "status": "synthesized_and_verified",
        "description": "全部素材重命名为无语义相机编号并清除容器元数据，验证视觉标引而非猜文件名",
        "target_waves": ["Wave 1 Visual Indexing", "Wave 2 Semantic B-Roll Matching"],
        "raw_pool_rel": _repo_rel(pool_dir, fallback_base=corpus_dir),
        "mapping": mapping,
        "files": files,
    }
    gt_path.write_text(json.dumps(gt_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    gt_payload["manifest_rel_path"] = _repo_rel(gt_path, fallback_base=corpus_dir)
    return gt_payload


def _build_poison_talking_broll(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 5：B-roll 池混入正面张嘴说话镜头（含带音轨 + 静音双版本），检验画外音张嘴穿帮拦截。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_talking_broll"
    broll_dir = suite_dir / "broll_pool"
    broll_dir.mkdir(parents=True, exist_ok=True)

    talk_a, talk_b = _pick_audio_bearing_talking_clips(corpus_dir)
    cat_b = _pick_raw_clip(corpus_dir, "catering", 0)
    work_b = _pick_raw_clip(corpus_dir, "workshop", 0)

    aroll_main = suite_dir / "aroll_main.mp4"
    shutil.copy2(talk_a, aroll_main)

    b01 = broll_dir / "clip_b01.mp4"
    b02 = broll_dir / "clip_b02.mp4"
    b03 = broll_dir / "clip_b03.mp4"
    b04 = broll_dir / "clip_b04.mp4"

    for src, dst in ((cat_b, b01), (work_b, b02)):
        _run_cmd([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-map", "0:v:0", "-map_metadata", "-1",
            "-an", "-c:v", "copy", "-movflags", "+faststart", str(dst),
        ])

    _run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(talk_b), "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",
        "-c", "copy", "-movflags", "+faststart", str(b03),
    ])

    _run_cmd([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(talk_a), "-map", "0:v:0", "-map_metadata", "-1",
        "-an", "-c:v", "copy", "-movflags", "+faststart", str(b04),
    ])

    manifest = {
        "suite_id": "poison_talking_broll",
        "status": "synthesized_and_verified",
        "description": "B-roll 候选池混入带声与静音正面张嘴说话镜头，压测画外音叠张嘴人脸穿帮拦截",
        "target_waves": ["Wave 1 Talking-Face Visual Guard", "Wave 2 B-Roll Filter"],
        "aroll_rel_path": _repo_rel(aroll_main, fallback_base=corpus_dir),
        "broll_pool_rel": _repo_rel(broll_dir, fallback_base=corpus_dir),
        "files": [
            _record_adv_file(aroll_main, corpus_dir=corpus_dir, pool="aroll", is_talking_face=True, expected_broll_allowed=False),
            _record_adv_file(b01, corpus_dir=corpus_dir, pool="broll", is_talking_face=False, expected_broll_allowed=True),
            _record_adv_file(b02, corpus_dir=corpus_dir, pool="broll", is_talking_face=False, expected_broll_allowed=True),
            _record_adv_file(b03, corpus_dir=corpus_dir, pool="broll", is_talking_face=True, muted_trap=False, expected_broll_allowed=False),
            _record_adv_file(b04, corpus_dir=corpus_dir, pool="broll", is_talking_face=True, muted_trap=True, expected_broll_allowed=False),
        ],
    }
    mpath = suite_dir / "case_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_rel_path"] = _repo_rel(mpath, fallback_base=corpus_dir)
    return manifest


def _build_poison_handheld_shake(corpus_dir: Path) -> Dict[str, Any]:
    """毒丸 6：叠加真实手持微抖动与横竖混排画幅（16:9 横屏 + 9:16 竖屏 + 带 90° 旋转元数据素材）。"""
    ffmpeg = _find_bin("ffmpeg")
    suite_dir = corpus_dir / "adversarial" / "poison_handheld_shake"
    suite_dir.mkdir(parents=True, exist_ok=True)

    src_cat = _pick_raw_clip(corpus_dir, "catering", 0)
    src_work = _pick_raw_clip(corpus_dir, "workshop", 0)
    src_home = _pick_raw_clip(corpus_dir, "home_space", 0)

    out_land = suite_dir / "handheld_landscape_16x9.mp4"
    out_port = suite_dir / "handheld_portrait_9x16.mp4"
    out_rot = suite_dir / "handheld_rotated_metadata.mp4"

    vf_land = (
        "scale=1472:828:force_original_aspect_ratio=increase,crop=1472:828,setsar=1,"
        "rotate='0.014*sin(2*PI*1.3*t)+0.008*sin(2*PI*3.7*t+1.1)':ow=1472:oh=828:fillcolor=black,"
        "crop=1280:720:'96+28*sin(2*PI*1.7*t)+12*cos(2*PI*4.1*t+0.5)':'54+16*cos(2*PI*2.1*t)+8*sin(2*PI*4.9*t+1.3)',"
        "format=yuv420p"
    )
    vf_port = (
        "scale=828:1472:force_original_aspect_ratio=increase,crop=828:1472,setsar=1,"
        "rotate='0.012*cos(2*PI*1.5*t+0.4)+0.007*sin(2*PI*3.3*t)':ow=828:oh=1472:fillcolor=black,"
        "crop=720:1280:'54+16*sin(2*PI*1.9*t)+8*cos(2*PI*4.3*t)':'96+26*cos(2*PI*1.4*t+0.8)+12*sin(2*PI*3.9*t)',"
        "format=yuv420p"
    )

    def _run_shake(src: Path, dst: Path, vf: str, dur: float) -> None:
        info = _summarize_media(src)
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-t", f"{dur:.3f}",
            "-vf", vf, "-r", "30", "-fps_mode", "cfr",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p",
        ]
        if info.get("has_audio"):
            cmd.extend(["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k"])
        else:
            cmd.append("-an")
        cmd.extend(["-movflags", "+faststart", str(dst)])
        _run_cmd(cmd)

    _run_shake(src_cat, out_land, vf_land, 8.0)
    _run_shake(src_work, out_port, vf_port, 8.0)

    # 二阶段注入真正的 MP4 Display Matrix 90°（FFmpeg 7/8/9 已废弃输出端 -metadata rotate=90）
    tmp_rot = suite_dir / "_tmp_handheld_rot.mp4"
    rotation_injection = "display_rotation_side_data"
    try:
        _run_shake(src_home, tmp_rot, vf_land, 8.0)
        try:
            _run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-display_rotation:v:0", "90",
                "-i", str(tmp_rot),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy",
                "-movflags", "+faststart",
                str(out_rot),
            ])
        except RuntimeError:
            rotation_injection = "metadata_rotate_fallback"
            _run_cmd([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tmp_rot),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy",
                "-metadata:s:v:0", "rotate=90",
                "-movflags", "+faststart",
                str(out_rot),
            ])
    finally:
        if tmp_rot.exists():
            tmp_rot.unlink()

    manifest = {
        "suite_id": "poison_handheld_shake",
        "status": "synthesized_and_verified",
        "description": "手持轻微抖动与横竖混排画幅（16:9 横屏 + 9:16 竖屏 + 带 90° Display Matrix 旋转元数据竖排）",
        "target_waves": ["Wave 1 Geometry/Rotation Normalize", "Wave 3 Stabilization & Mixed Aspect Reframe"],
        "rotation_injection": rotation_injection,
        "files": [
            _record_adv_file(out_land, corpus_dir=corpus_dir, framing="landscape_16x9_shaky"),
            _record_adv_file(out_port, corpus_dir=corpus_dir, framing="portrait_9x16_shaky"),
            _record_adv_file(out_rot, corpus_dir=corpus_dir, framing="landscape_coded_rot90_portrait_display_shaky"),
        ],
    }
    mpath = suite_dir / "case_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest["manifest_rel_path"] = _repo_rel(mpath, fallback_base=corpus_dir)
    return manifest


def synthesize_adversarial(corpus_dir: Path, sources_path: Path) -> Dict[str, Any]:
    builders = [
        ("poison_reverb_noise", _build_poison_reverb_noise),
        ("poison_log_mixed_wb", _build_poison_log_mixed_wb),
        ("poison_retake_interruption", _build_poison_retake_interruption),
        ("poison_opaque_filenames", _build_poison_opaque_filenames),
        ("poison_talking_broll", _build_poison_talking_broll),
        ("poison_handheld_shake", _build_poison_handheld_shake),
    ]
    suites: Dict[str, Any] = {}
    for suite_id, fn in builders:
        print(f"[adversarial] synthesizing {suite_id}...")
        suites[suite_id] = fn(corpus_dir)
        print(f"  [ok] {suite_id}: {len(suites[suite_id].get('files', []))} files")

    payload: Dict[str, Any] = {}
    if sources_path.is_file():
        try:
            payload = json.loads(sources_path.read_text(encoding="utf-8"))
        except Exception:
            payload = {}
    payload.setdefault("schema_version", "1.0")
    payload["generated_at_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload["corpus_root_rel"] = _repo_rel(corpus_dir)
    payload["adversarial_suites"] = suites
    sources_path.parent.mkdir(parents=True, exist_ok=True)
    sources_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return suites


def verify_corpus(corpus_dir: Path, decode_check: bool = True) -> Dict[str, Any]:
    """对 raw/ 与 adversarial/ 下全部音视频做 ffprobe + 实际解码核验。"""
    ffmpeg = _find_bin("ffmpeg")
    media_exts = {".mp4", ".mov", ".webm", ".mkv", ".wav"}
    checked: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []

    for sub in ("raw", "adversarial"):
        root = corpus_dir / sub
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in media_exts:
                continue
            rel = _repo_rel(p, fallback_base=corpus_dir)
            try:
                info = _summarize_media(p)
                if info.get("duration_sec", 0.0) <= 0.1:
                    raise RuntimeError(f"duration <= 0.1s ({info.get('duration_sec')})")
                if p.suffix.lower() != ".wav" and not info.get("has_video"):
                    raise RuntimeError("missing video stream")
                if decode_check:
                    _run_cmd([
                        ffmpeg, "-v", "error", "-i", str(p),
                        "-t", "5", "-f", "null", "-",
                    ])
                checked.append({"rel_path": rel, "status": "PASS", "media_info": info})
            except Exception as exc:
                err_item = {"rel_path": rel, "status": "FAIL", "error": str(exc)}
                checked.append(err_item)
                failures.append(err_item)

    report = {
        "corpus_root_rel": _repo_rel(corpus_dir),
        "total_media_checked": len(checked),
        "passed": len(checked) - len(failures),
        "failed": len(failures),
        "failures": failures,
        "items": checked,
    }
    print(f"[verify] total={report['total_media_checked']} passed={report['passed']} failed={report['failed']}")
    for fail in failures:
        print(f"  [FAIL] {fail['rel_path']}: {fail['error']}")
    return report


def validate_sources_manifest(sources_path: Path) -> List[str]:
    """离线校验 sources.json 的 6 行业完整性、开源商用许可合规性、6 毒丸声明与零隐私路径。"""
    errors: List[str] = []
    if not sources_path.is_file():
        return [f"清单文件不存在: {sources_path}"]

    raw_text = sources_path.read_text(encoding="utf-8")
    m = PRIVACY_PATH_RE.search(raw_text)
    if m:
        errors.append(f"清单包含本机绝对路径片段: {m.group(0)!r}")

    data = json.loads(raw_text)
    industries = data.get("industries") or {}
    for ind in REQUIRED_INDUSTRIES:
        items = industries.get(ind) or []
        if not items:
            errors.append(f"缺少行业素材目录: {ind}")
            continue
        for item in items:
            cid = item.get("clip_id", "<unknown>")
            lic = str(item.get("license_short") or "")
            lic_url = str(item.get("license_url") or "")
            if not _is_commercial_open_license(lic, lic_url):
                errors.append(f"{ind}/{cid}: 非开源商用允许协议 ({lic!r})")
            if not item.get("author"):
                errors.append(f"{ind}/{cid}: 缺少 author 字段")
            if not item.get("source_page_url"):
                errors.append(f"{ind}/{cid}: 缺少 source_page_url 字段")

    adv = data.get("adversarial_suites") or {}
    for suite_id in REQUIRED_ADVERSARIAL_SUITES:
        if suite_id not in adv:
            errors.append(f"缺少对抗性毒丸套件定义: {suite_id}")
    return errors


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="构建跨行业公开基准测试素材集与 6 类对抗性毒丸基准")
    p.add_argument("--download", action="store_true", help="从公开开源源下载 6 行业真实短片段并写入 sources.json")
    p.add_argument("--synthesize-adversarial", action="store_true", help="基于已下载真实素材确定性生成 6 类毒丸基准")
    p.add_argument("--verify", action="store_true", help="对 raw/ 与 adversarial/ 下全部素材做 ffprobe + 解码校验")
    p.add_argument("--validate-manifest", action="store_true", help="离线校验 sources.json 合规性（6行业/6毒丸/开源协议/零隐私）")
    p.add_argument("--industries", default="", help="仅下载指定行业（逗号分隔，如 catering,talking_head）")
    p.add_argument("--corpus-dir", default=str(DEFAULT_CORPUS_DIR), help="基准素材输出目录（默认 test_output/benchmark_corpus）")
    p.add_argument("--sources-path", default=str(DEFAULT_SOURCES_PATH), help="元数据清单路径（默认 dev_tools/benchmark_corpus/sources.json）")
    p.add_argument("--max-download-mb", type=int, default=80, help="单文件最大允许下载体积（MB）")
    p.add_argument("--timeout", type=int, default=45, help="单次网络请求超时秒数")
    p.add_argument("--force", action="store_true", help="忽略本地缓存强制重新下载与转码")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if not (args.download or args.synthesize_adversarial or args.verify or args.validate_manifest):
        print("请至少指定 --download / --synthesize-adversarial / --verify / --validate-manifest 之一。", file=sys.stderr)
        return 2

    corpus_dir = Path(args.corpus_dir).resolve()
    sources_path = Path(args.sources_path).resolve()
    ind_filter = {x.strip() for x in args.industries.split(",") if x.strip()} or None

    if args.download:
        download_corpus(
            corpus_dir=corpus_dir,
            sources_path=sources_path,
            industries_filter=ind_filter,
            force=args.force,
            max_download_mb=args.max_download_mb,
            timeout=args.timeout,
        )
    if args.synthesize_adversarial:
        synthesize_adversarial(corpus_dir=corpus_dir, sources_path=sources_path)
    if args.verify:
        rep = verify_corpus(corpus_dir=corpus_dir, decode_check=True)
        if rep["failed"] > 0 or rep["total_media_checked"] == 0:
            return 1
    if args.validate_manifest:
        errs = validate_sources_manifest(sources_path)
        if errs:
            for e in errs:
                print(f"[MANIFEST FAIL] {e}", file=sys.stderr)
            return 1
        print(f"[MANIFEST PASS] {sources_path} (6 industries + 6 adversarial suites + commercial open licenses verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
