#!/usr/bin/env python3
"""
[音效采集、标准化、刺耳度体检与商用许可清单工具]
整合 Sound-Skills `sfx-sources`（Freesound 默认 CC0 / Mixkit / Kenney / Pixabay）检索筛选理念：
1. 搜索与商用许可过滤（Freesound 默认限定 CC0，拒绝 BY-NC / Sampling+ 等非商用条款）。
2. 统一标准化为 48kHz Stereo WAV，裁剪首尾静音并施加微淡入淡出防爆音。
3. 测量 5–9kHz 刺耳度（Harshness）指标并支持温和柔化，淘汰尖锐电子刺耳毛刺。
4. 生成与校验标准商用授权清单记录（含 SHA-256、来源、ID/URL 与商用标识）。
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import (
    ASSETS_DIR,
    maybe_reexec_in_venv,
    read_json,
    read_wav_as_48k_stereo,
    sha256_file,
    write_json,
    write_wav_48k_stereo,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np

SR = 48000
DEFAULT_SOURCE_ORDER: Tuple[str, ...] = ("freesound", "mixkit", "kenney", "pixabay")
_HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) svs-sfx-curator"}
_FS_LICENSE_FILTERS = {
    "cc0": '"Creative Commons 0"',
    "by": '("Attribution" OR "Creative Commons 0")',
    "any": None,
}
_FS_LIC_SHORT = {
    "Creative Commons 0": "CC0-1.0",
    "Attribution": "CC-BY",
    "Attribution NonCommercial": "CC-BY-NC",
    "Sampling+": "Sampling+",
}
_COMMERCIAL_SAFE_LICENSES = frozenset({
    "cc0", "cc0-1.0", "mixkit", "pixabay", "kenney", "cc-by",
    "cc-by-4.0", "cc-by-3.0", "elevenlabs-creator-commercial",
    "surgext-cc0", "vsco2-ce-cc0", "vcsl-cc0", "public-domain",
})
_NON_COMMERCIAL_TOKENS = ("noncommercial", "by-nc", "-nc", "sampling+", "local_private", "unknown")


def _default_fetch(url: str, timeout: int = 30) -> bytes:
    if "pixabay.com" in url:
        try:
            from curl_cffi import requests as curl_requests  # type: ignore
            resp = curl_requests.get(
                url,
                impersonate="chrome",
                timeout=timeout,
                headers={"Referer": "https://pixabay.com/"},
            )
            if resp.status_code != 200:
                raise OSError(f"HTTP {resp.status_code}: {url}")
            return resp.content
        except ImportError:
            pass
    req = urllib.request.Request(url, headers=_HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def is_commercial_license(license_name: str, commercial_ok_flag: Optional[bool] = None) -> bool:
    """判断许可标识是否允许公开商用（严格拦截 NC / Sampling+ / 私有自用）。"""
    if commercial_ok_flag is False:
        return False
    low = str(license_name or "").strip().lower().replace("_", "-")
    if not low:
        return False
    if any(tok in low for tok in _NON_COMMERCIAL_TOKENS):
        return False
    if low in _COMMERCIAL_SAFE_LICENSES or low.startswith(("cc0", "cc-by", "pixabay", "mixkit", "kenney")):
        return True
    return bool(commercial_ok_flag is True)


def filter_commercial_candidates(
    records: Sequence[Dict[str, Any]],
    *,
    require_cc0_for_freesound: bool = True,
) -> List[Dict[str, Any]]:
    """过滤出可商用的候选音效条目（Freesound 默认仅保留 CC0）。"""
    kept: List[Dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        src = str(rec.get("source") or "").lower()
        lic = str(rec.get("license") or "")
        if not is_commercial_license(lic, rec.get("commercial_ok")):
            continue
        if src == "freesound" and require_cc0_for_freesound:
            if "cc0" not in lic.lower():
                continue
        kept.append(dict(rec))
    return kept


def parse_freesound_search_html(html_text: str) -> List[Dict[str, Any]]:
    """解析 Freesound 搜索页结果，提取 downloads / rating / license 与描述供排序筛选。"""
    rows: List[Dict[str, Any]] = []
    for blk in html_text.split('class="bw-search__result"')[1:]:
        def _data(attr: str) -> str:
            m = re.search(rf'data-{attr}="([^"]*)"', blk)
            return html.unescape(m.group(1)) if m else ""

        lic_m = re.search(r'title="License:\s*([^"]+)"', blk)
        rt_m = re.search(r'aria-label="Average rating of ([\d.]+)"', blk)
        rn_m = re.search(r'bw-rating__count[^>]*>\((\d+)\)', blk)
        desc_m = re.search(r'<div class="max-h-60px[^"]*"\s*>\s*(.*?)\s*</div>', blk, re.S)
        sid = _data("sound-id")
        if not sid:
            continue
        raw_lic = lic_m.group(1).strip() if lic_m else "?"
        lic_short = _FS_LIC_SHORT.get(raw_lic, raw_lic)
        dl = int(_data("num-downloads") or 0)
        dur = float(_data("duration") or 0.0)
        preview = _data("mp3").replace("-lq.mp3", "-hq.mp3")
        desc = html.unescape(re.sub(r"<[^>]+>|\s+", " ", desc_m.group(1))).strip()[:120] if desc_m else ""
        rows.append({
            "key": f"fs:{sid}",
            "source": "freesound",
            "source_id": sid,
            "title": _data("title"),
            "duration_sec": round(dur, 3),
            "author": _data("username"),
            "license": lic_short,
            "commercial_ok": is_commercial_license(lic_short),
            "downloads": dl,
            "rating": float(rt_m.group(1)) if rt_m else 0.0,
            "rating_count": int(rn_m.group(1)) if rn_m else 0,
            "preview_url": preview,
            "download_url": preview,
            "page_url": f"https://freesound.org/s/{sid}/",
            "description": desc,
        })
    return rows


def parse_mixkit_search_html(html_text: str) -> List[Dict[str, Any]]:
    """解析 Mixkit 搜索页结果。"""
    rows: List[Dict[str, Any]] = []
    for blk in html_text.split('data-audio-player-item-id-value="')[1:]:
        sid = blk.split('"', 1)[0].strip()
        if not sid:
            continue
        title_m = re.search(r'item-grid-card__title">\s*(.*?)\s*</h2>', blk, re.S)
        dur_m = re.search(r'data-test-id="duration">\s*([\d:]+)', blk)
        rows.append({
            "key": f"mk:{sid}",
            "source": "mixkit",
            "source_id": sid,
            "title": html.unescape(title_m.group(1)).strip() if title_m else f"mixkit_{sid}",
            "duration_str": dur_m.group(1) if dur_m else "",
            "license": "Mixkit",
            "commercial_ok": True,
            "preview_url": f"https://assets.mixkit.co/active_storage/sfx/{sid}/{sid}-preview.mp3",
            "download_url": f"https://assets.mixkit.co/active_storage/sfx/{sid}/{sid}.wav",
            "page_url": f"https://mixkit.co/free-sound-effects/{sid}/",
        })
    return rows


def search_sfx_sources(
    query: str,
    *,
    source: str = "freesound",
    license_mode: str = "cc0",
    limit: int = 8,
    pages: int = 2,
    fetch_fn: Optional[Callable[[str], bytes]] = None,
) -> List[Dict[str, Any]]:
    """按 Sound-Skills `sfx-sources` 策略搜索音效，Freesound 默认限定 CC0 并按下载量重排。"""
    fetcher = fetch_fn or _default_fetch
    src = str(source or "freesound").strip().lower()
    if src == "freesound":
        q_base: Dict[str, Any] = {"q": query, "s": "Automatic by relevance"}
        lic_expr = _FS_LICENSE_FILTERS.get(license_mode, _FS_LICENSE_FILTERS["cc0"])
        if lic_expr:
            q_base["f"] = f"license:{lic_expr}"
        rows: List[Dict[str, Any]] = []
        for p_idx in range(1, max(1, int(pages)) + 1):
            url = "https://freesound.org/search/?" + urllib.parse.urlencode({**q_base, "page": p_idx})
            raw = fetcher(url).decode("utf-8", errors="replace")
            rows.extend(parse_freesound_search_html(raw))
        rows.sort(key=lambda r: (-int(r.get("downloads") or 0), -float(r.get("rating") or 0.0)))
        if license_mode == "cc0":
            rows = filter_commercial_candidates(rows, require_cc0_for_freesound=True)
        return rows[:limit]
    if src == "mixkit":
        kw = re.sub(r"\s+", "-", str(query or "").strip().lower())
        url = f"https://mixkit.co/free-sound-effects/discover/{urllib.parse.quote(kw)}/"
        raw = fetcher(url).decode("utf-8", errors="replace")
        return parse_mixkit_search_html(raw)[:limit]
    raise ValueError(f"暂不支持的在线检索源：{source}（支持 freesound / mixkit）")


def _to_nx2(arr: np.ndarray) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == 1:
        return np.column_stack([a, a]).astype(np.float32)
    if a.ndim == 2 and a.shape[0] == 2 and a.shape[1] != 2:
        return a.T.copy().astype(np.float32)
    if a.ndim == 2 and a.shape[1] == 1:
        return np.repeat(a, 2, axis=1).astype(np.float32)
    return a[:, :2].astype(np.float32)


def trim_silence(
    arr: np.ndarray,
    sr: int = SR,
    *,
    thresh_db: float = -52.0,
    pad_head_ms: float = 2.0,
    pad_tail_ms: float = 12.0,
    fade_in_ms: float = 2.0,
    fade_out_ms: float = 10.0,
) -> np.ndarray:
    """裁剪首尾死静音并施加极短平滑淡入淡出，消除电平阶跃与无效前置延迟。"""
    stereo = _to_nx2(arr)
    if len(stereo) < 16:
        return stereo
    pk = float(np.max(np.abs(stereo)))
    if pk <= 1e-7:
        return stereo
    abs_thr = max(pk * 1e-4, 10.0 ** (float(thresh_db) / 20.0))
    mono_abs = np.max(np.abs(stereo), axis=1)
    active = np.flatnonzero(mono_abs >= abs_thr)
    if len(active) == 0:
        return stereo
    pad_h = max(0, int(round((pad_head_ms / 1000.0) * sr)))
    pad_t = max(0, int(round((pad_tail_ms / 1000.0) * sr)))
    i0 = max(0, int(active[0]) - pad_h)
    i1 = min(len(stereo), int(active[-1]) + 1 + pad_t)
    out = stereo[i0:i1].copy()
    n_in = min(len(out) // 4, max(0, int(round((fade_in_ms / 1000.0) * sr))))
    n_out = min(len(out) // 4, max(0, int(round((fade_out_ms / 1000.0) * sr))))
    if n_in > 1:
        out[:n_in] *= np.linspace(0.0, 1.0, n_in, dtype=np.float32)[:, None]
    if n_out > 1:
        out[-n_out:] *= (np.linspace(1.0, 0.0, n_out, dtype=np.float32) ** 2)[:, None]
    return out


def normalize_to_48k_stereo(
    src_path: Path,
    dst_path: Optional[Path] = None,
    *,
    target_sr: int = SR,
    peak_dbfs: float = -1.5,
    trim: bool = True,
    thresh_db: float = -52.0,
) -> Dict[str, Any]:
    """将任意源音频统一重采样为 48kHz Stereo WAV，可选静音裁剪与温和峰值收敛。"""
    src_p = Path(src_path)
    arr, _ = read_wav_as_48k_stereo(src_p, target_sr=target_sr)
    if trim:
        arr = trim_silence(arr, sr=target_sr, thresh_db=thresh_db)
    pk = float(np.max(np.abs(arr))) if len(arr) else 0.0
    target_lin = 10.0 ** (float(peak_dbfs) / 20.0)
    if pk > 1e-6 and pk > target_lin:
        arr = (arr * (target_lin / pk)).astype(np.float32)
    elif pk > 1e-6 and pk < 0.15:
        gain = min(4.0, target_lin / pk)
        arr = (arr * gain).astype(np.float32)
    harsh = measure_harshness_5_9k(arr, sr=target_sr)
    out_p = Path(dst_path) if dst_path else None
    if out_p is not None:
        write_wav_48k_stereo(out_p, arr, sr=target_sr, clip_limit=0.985)
    return {
        "source_path": str(src_p),
        "output_path": str(out_p) if out_p else None,
        "sample_rate": target_sr,
        "channels": 2,
        "samples": int(len(arr)),
        "duration_sec": round(len(arr) / float(target_sr), 4),
        "peak_dbfs": round(20.0 * math.log10(max(1e-7, float(np.max(np.abs(arr))) if len(arr) else 1e-7)), 2),
        "harsh_5_9k": harsh,
    }


def _bandpass_energy(mono: np.ndarray, sr: int, lo_hz: float, hi_hz: float) -> float:
    if len(mono) < 32:
        return 0.0
    hi = min(float(hi_hz), float(sr) * 0.48)
    lo = min(float(lo_hz), hi * 0.85)
    if hi <= lo + 10.0:
        return 0.0
    try:
        from scipy.signal import butter, sosfiltfilt
        pad_n = min(4096, max(128, len(mono) // 2))
        padded = np.pad(mono.astype(np.float64), (pad_n, pad_n))
        sos = butter(4, [lo, hi], btype="bandpass", fs=float(sr), output="sos")
        bp = sosfiltfilt(sos, padded)[pad_n:-pad_n]
        return float(np.sqrt(np.mean(bp ** 2) + 1e-16))
    except Exception:
        spec = np.fft.rfft(mono.astype(np.float64) * np.hanning(len(mono)))
        freqs = np.fft.rfftfreq(len(mono), 1.0 / float(sr))
        mask = (freqs >= lo) & (freqs <= hi)
        if not np.any(mask):
            return 0.0
        pow_band = float(np.sum(np.abs(spec[mask]) ** 2))
        pow_all = float(np.sum(np.abs(spec) ** 2)) + 1e-16
        full_rms = float(np.sqrt(np.mean(mono ** 2) + 1e-16))
        return full_rms * math.sqrt(pow_band / pow_all)


def measure_harshness_5_9k(audio_or_path: Any, sr: int = SR) -> Dict[str, Any]:
    """
    测量 5–9kHz 刺耳度（Harshness）：
    计算 5–9kHz 频带 RMS、全频 RMS、占比以及相对 300–3500Hz 中频的 dB 差值，
    并给出频段内最尖锐的峰值频率与是否刺耳判定。
    """
    if isinstance(audio_or_path, (str, Path)):
        arr, sr_read = read_wav_as_48k_stereo(Path(audio_or_path), target_sr=sr)
        sr_eff = sr_read
    else:
        arr = _to_nx2(np.asarray(audio_or_path, dtype=np.float32))
        sr_eff = int(sr)

    if len(arr) < 64:
        return {
            "harsh_5_9k_db": -99.0,
            "mid_300_3500_db": -99.0,
            "full_rms_db": -99.0,
            "harsh_ratio": 0.0,
            "harsh_energy_share": 0.0,
            "harsh_to_mid_db": 0.0,
            "peak_5_9k_hz": 0.0,
            "is_harsh": False,
        }

    mono = arr.mean(axis=1).astype(np.float64)
    # 只在有效发声片段内衡量，避免长尾静音稀释刺耳度
    pk = float(np.max(np.abs(mono)))
    if pk > 1e-6:
        idx = np.flatnonzero(np.abs(mono) >= pk * 0.04)
        if len(idx) >= 64:
            mono_act = mono[max(0, int(idx[0])): min(len(mono), int(idx[-1]) + 1)]
        else:
            mono_act = mono
    else:
        mono_act = mono

    full_rms = float(np.sqrt(np.mean(mono_act ** 2) + 1e-16))
    harsh_rms = _bandpass_energy(mono_act, sr_eff, 5000.0, 9000.0)
    mid_rms = _bandpass_energy(mono_act, sr_eff, 300.0, 3500.0)

    full_db = 20.0 * math.log10(max(1e-7, full_rms))
    harsh_db = 20.0 * math.log10(max(1e-7, harsh_rms))
    mid_db = 20.0 * math.log10(max(1e-7, mid_rms))
    ratio = harsh_rms / max(1e-7, full_rms)
    energy_share = (harsh_rms ** 2) / max(1e-14, full_rms ** 2)
    harsh_to_mid_db = harsh_db - mid_db

    # 寻找 5-9kHz 最强能量频峰
    win = np.hanning(len(mono_act))
    spec = np.abs(np.fft.rfft(mono_act * win))
    freqs = np.fft.rfftfreq(len(mono_act), 1.0 / float(sr_eff))
    band_idx = np.flatnonzero((freqs >= 5000.0) & (freqs <= 9000.0))
    peak_hz = float(freqs[band_idx[int(np.argmax(spec[band_idx]))]]) if len(band_idx) > 0 else 0.0

    is_harsh = bool(full_rms > 1e-5 and (ratio >= 0.42 or (harsh_to_mid_db >= 4.0 and harsh_db > -34.0)))
    return {
        "harsh_5_9k_db": round(harsh_db, 2),
        "mid_300_3500_db": round(mid_db, 2),
        "full_rms_db": round(full_db, 2),
        "harsh_ratio": round(ratio, 4),
        "harsh_energy_share": round(energy_share, 4),
        "harsh_to_mid_db": round(harsh_to_mid_db, 2),
        "peak_5_9k_hz": round(peak_hz, 1),
        "is_harsh": is_harsh,
    }


def tame_harshness_5_9k(arr: np.ndarray, sr: int = SR, cut_db: float = -4.5) -> np.ndarray:
    """对 5–9kHz 尖锐刺耳能量做温和减法柔化，同时保持真实材质瞬态质感。"""
    stereo = _to_nx2(arr)
    if len(stereo) < 64 or cut_db >= 0.0:
        return stereo
    try:
        from scipy.signal import butter, sosfiltfilt
        hi = min(9000.0, float(sr) * 0.48)
        lo = min(5000.0, hi * 0.75)
        sos = butter(4, [lo, hi], btype="bandpass", fs=float(sr), output="sos")
        pad_n = min(2048, max(64, len(stereo) // 2))
        padded = np.pad(stereo.astype(np.float64), ((pad_n, pad_n), (0, 0)))
        band = sosfiltfilt(sos, padded, axis=0)[pad_n:-pad_n]
        atten = 1.0 - (10.0 ** (float(cut_db) / 20.0))
        out = stereo.astype(np.float64) - atten * band
        return out.astype(np.float32)
    except Exception:
        return stereo


def build_license_record(
    file_path: Path,
    *,
    source: str,
    source_id: str = "",
    license_name: str = "CC0-1.0",
    author: str = "",
    url: str = "",
    notes: str = "",
    commercial_ok: Optional[bool] = None,
    root_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """构造单条商用音频资产许可记录（含 SHA-256、时长、声道与 5–9kHz 体检摘要）。"""
    p = Path(file_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"音频资产不存在：{p}")
    rel = str(p.relative_to(Path(root_dir).resolve())) if root_dir is not None else p.name
    arr, sr_eff = read_wav_as_48k_stereo(p, target_sr=SR)
    harsh = measure_harshness_5_9k(arr, sr=sr_eff)
    comm_ok = is_commercial_license(license_name, commercial_ok)
    return {
        "filename": p.name,
        "rel_path": rel,
        "sha256": sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "source": str(source or "").strip(),
        "source_id": str(source_id or "").strip(),
        "author": str(author or "").strip(),
        "url": str(url or "").strip(),
        "license": str(license_name or "").strip(),
        "commercial_ok": bool(comm_ok),
        "sample_rate": int(sr_eff),
        "channels": 2,
        "duration_sec": round(len(arr) / float(sr_eff), 4),
        "harsh_5_9k_db": harsh["harsh_5_9k_db"],
        "is_harsh": harsh["is_harsh"],
        "notes": str(notes or "").strip(),
    }


def validate_commercial_license_entry(entry: Dict[str, Any]) -> Tuple[bool, str]:
    """校验单条资产许可记录是否符合商用准入标准。"""
    if not isinstance(entry, dict):
        return False, "entry_not_dict"
    if entry.get("commercial_ok") is not True:
        return False, "commercial_ok_not_true"
    lic = str(entry.get("license") or "").strip()
    if not is_commercial_license(lic, entry.get("commercial_ok")):
        return False, f"disallowed_license:{lic}"
    if not str(entry.get("source") or "").strip():
        return False, "missing_source"
    return True, "OK"


def main() -> None:
    parser = argparse.ArgumentParser(description="音效采集、48kHz 立体声标准化、5–9kHz 刺耳度测量与商用许可工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_norm = sub.add_parser("normalize", help="标准化为 48kHz Stereo WAV 并裁剪首尾静音")
    p_norm.add_argument("input_audio")
    p_norm.add_argument("output_wav")
    p_norm.add_argument("--no-trim", action="store_true")
    p_norm.add_argument("--peak-dbfs", type=float, default=-1.5)

    p_meas = sub.add_parser("measure", help="测量 5–9kHz 刺耳度指标")
    p_meas.add_argument("input_audio")

    p_val = sub.add_parser("validate-licenses", help="校验 licenses.json 全量商用合规")
    p_val.add_argument("licenses_json")

    args = parser.parse_args()
    if args.cmd == "normalize":
        res = normalize_to_48k_stereo(
            Path(args.input_audio),
            Path(args.output_wav),
            peak_dbfs=args.peak_dbfs,
            trim=not args.no_trim,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "measure":
        res = measure_harshness_5_9k(Path(args.input_audio))
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "validate-licenses":
        doc = read_json(Path(args.licenses_json))
        items = doc.get("assets") if isinstance(doc, dict) else doc
        bad = []
        for idx, it in enumerate(items or []):
            ok, msg = validate_commercial_license_entry(it)
            if not ok:
                bad.append({"index": idx, "item": it.get("filename") or it.get("rel_path"), "reason": msg})
        print(json.dumps({"total": len(items or []), "invalid": bad, "passed": len(bad) == 0}, ensure_ascii=False, indent=2))
        if bad:
            raise SystemExit(2)


if __name__ == "__main__":
    main()
