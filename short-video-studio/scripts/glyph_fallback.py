#!/usr/bin/env python3
"""逐字字形回退（PIL/FreeType 不做字体回退，缺字直接画成空白/豆腐块）。

用户实测（2026-11-24）：「阿里妈妈字体应该是不支持粤语文字的，很多字都显示不出来」。
fontTools 实测 `AlimamaShuHeiTi-Bold.otf` 的 cmap 缺 10 个粤语常用字：
`佢 冇 咗 哋 啲 喺 嘅 嘢 嚟 𠮶`（其中 `𠮶` 是 CJK 扩展 B 区 U+20BB6）；
思源宋体 Heavy 覆盖前 9 字、仅缺 `𠮶`，由随仓 SIL OFL 1.1 开源字体 `PlangothicP1-Regular.ttf` 合法兜底全量覆盖。

本模块是这条链的唯一真源：
- 回退链写在 `assets/fonts/font_aliases.json → glyph_fallback_chain`（全部为随仓免费可商用开源字体，严禁回退至无商用授权的系统私有字体）。
- `font_has_glyph()` 优先查 cmap（fontTools），环境里没有 fontTools 时退到像素探针（渲染对比 U+FFFE）。
- `coverage_report()` 是 step5 与 dev_tools/verify_glyph_coverage.py 共用的门禁口径：
  主字体 + 回退链都覆盖不了的字一律报出来（fail-closed：宁可不发片，也不发豆腐块）。
"""

from __future__ import annotations

import json
import posixpath
import re
import struct
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

_SCRIPTS_DIR = Path(__file__).resolve().parent
ASSETS_DIR = _SCRIPTS_DIR.parent / "assets"
ALIAS_PATH = ASSETS_DIR / "fonts" / "font_aliases.json"
CHAIN_KEY = "glyph_fallback_chain"
_TOFU_PROBE = "\ufffe"
_ALLOWED_FONT_EXTS = frozenset({".ttf", ".otf", ".ttc", ".otc"})
_ALLOWED_FONT_MAGIC = frozenset({b"\x00\x01\x00\x00", b"OTTO", b"ttcf", b"true"})
_DISALLOWED_JIANYING_RE = re.compile(r"(?:^|/)fonts/jianying(?:/|$)", re.IGNORECASE)
_LOCAL_ASSETS_SEG_RE = re.compile(r"(?:^|/)local_assets(?:/|$)", re.IGNORECASE)
_DISALLOWED_PRIVATE_FONT_RE = re.compile(
    r"(?:stheiti|pingfang|hiragino|applegothic|applesdgothic|songti|kaiti|"
    r"(?:^|[^a-z])heiti(?:\s*[-_]?\s*(?:sc|tc|light|medium))?(?:[^a-z]|$)|"
    r"msyh|simhei|simsun|simkai|dengxian)",
    re.IGNORECASE,
)
_DISALLOWED_FONT_METADATA_RE = re.compile(
    r"(?:stheiti|heiti\s*(?:sc|tc|light|medium)|(?:^|[^a-z])heiti(?:[^a-z]|$)|"
    r"pingfang|hiragino|songti|kaiti|stsong|stkaiti|stfangsong|stxihei|sinotype|"
    r"microsoft\s*yahei|msyh|simhei|simsun|nsimsun|simkai|dengxian|"
    r"arial\s*unicode|applegothic|applesdgothic|fangsong|"
    r"华文黑体|华文细黑|华文宋体|华文楷体|华文仿宋|"
    r"黑體-繁|黑体-繁|黑体-简|黑體-簡|苹方|蘋方|冬青黑体|微软雅黑|微軟正黑體|宋体-简|宋体-繁|楷体-简|楷体-繁|新宋体|等线)",
    re.IGNORECASE,
)
_DISALLOWED_COMPACT_META_TOKENS = (
    "stheiti", "heitisc", "heititc", "heitilight", "heitimedium",
    "pingfang", "hiragino", "songti", "kaiti", "stsong", "stkaiti", "stfangsong", "stxihei", "sinotype",
    "microsoftyahei", "msyh", "simhei", "simsun", "nsimsun", "simkai", "dengxian",
    "arialunicode", "applegothic", "applesdgothic", "fangsong",
)
_EXPECTED_OPEN_FONT_NAMES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("alimamashuheiti", ("alimamashuheiti", "阿里妈妈数黑体")),
    ("sourcehansans", ("sourcehansans", "notosans", "思源黑体")),
    ("sourcehanserif", ("sourcehanserif", "notoserif", "思源宋体")),
    ("notosanssc", ("notosans", "sourcehansans")),
    ("notosanscjk", ("notosans", "sourcehansans")),
    ("notoserifsc", ("notoserif", "sourcehanserif")),
    ("notoserifcjk", ("notoserif", "sourcehanserif")),
    ("smileysans", ("smileysans", "得意黑")),
    ("mashanzheng", ("mashanzheng", "马善政")),
    ("qingsongshouxieti", ("qingsongshouxieti", "清松手写体")),
    ("lxgw", ("lxgw", "霞鹜")),
    ("opposans", ("opposans",)),
    ("harmonyos", ("harmonyos",)),
    ("plangothic", ("plangothic", "遍黑体", "遍黑體")),
)


def _has_disallowed_font_path(low_posix: str) -> bool:
    return bool(
        "/system/library/fonts" in low_posix
        or "/library/fonts/" in low_posix
        or low_posix.endswith("/library/fonts")
        or ":/windows/fonts" in low_posix
        or "/windows/fonts" in low_posix
        or _DISALLOWED_JIANYING_RE.search(low_posix)
        or _LOCAL_ASSETS_SEG_RE.search(low_posix)
    )


def _is_under_local_assets(resolved: Path) -> bool:
    from common import SVS_HOME_DIR, local_assets_dir  # noqa: PLC0415

    candidates: List[Path] = [SVS_HOME_DIR / "local_assets"]
    loc_root = local_assets_dir()
    if loc_root is not None:
        candidates.append(loc_root)
    for root in candidates:
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except OSError:
            pass
    return False


def _is_in_bundled_fonts(resolved: Path) -> bool:
    try:
        fonts_root = (ASSETS_DIR / "fonts").resolve()
        return resolved.is_relative_to(fonts_root) and not resolved.is_relative_to(fonts_root / "jianying")
    except OSError:
        return False


@lru_cache(maxsize=64)
def _validate_font_binary_cached(
    resolved_str: str,
    index: int,
    mtime_ns: int,
    size_bytes: int,
    claimed_stem: str,
) -> bool:
    """校验真实字体文件头魔数与 TTFont name 表，防音频/系统私有字体改名冒充。"""
    del mtime_ns
    if size_bytes < 12 or index < 0:
        return False
    p = Path(resolved_str)
    try:
        with p.open("rb") as fh:
            hdr = fh.read(12)
    except OSError:
        return False
    if len(hdr) < 4 or hdr[:4] not in _ALLOWED_FONT_MAGIC:
        return False

    face_indices: List[int] = [index]
    if hdr[:4] == b"ttcf":
        if len(hdr) < 12:
            return False
        num_fonts = struct.unpack(">I", hdr[8:12])[0]
        if num_fonts <= 0 or index >= num_fonts:
            return False
        face_indices = list(range(min(num_fonts, 32)))
    elif index != 0:
        return False

    try:
        from fontTools.ttLib import TTFont  # noqa: PLC0415
    except Exception:
        return False

    stem_norm = re.sub(r"[-_\s]+", "", (claimed_stem or p.stem).lower())
    expected_tokens: Optional[Tuple[str, ...]] = None
    for stem_key, aliases in _EXPECTED_OPEN_FONT_NAMES:
        if stem_key in stem_norm:
            expected_tokens = aliases
            break

    family_compact_parts: List[str] = []
    for face_idx in face_indices:
        tt = None
        try:
            tt = TTFont(resolved_str, fontNumber=face_idx, lazy=True)
            if "name" not in tt or "cmap" not in tt:
                return False
            name_vals: List[str] = []
            for rec in tt["name"].names:
                if rec.nameID not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 13, 14, 16, 17):
                    continue
                try:
                    val = rec.toUnicode()
                except Exception:
                    continue
                val_s = str(val or "").strip()
                if not val_s:
                    continue
                name_vals.append(val_s)
                if _DISALLOWED_FONT_METADATA_RE.search(val_s):
                    return False
                compact = re.sub(r"[-_\s]+", "", val_s.lower())
                if any(tok in compact for tok in _DISALLOWED_COMPACT_META_TOKENS):
                    return False
                if rec.nameID in (1, 4, 6, 16):
                    family_compact_parts.append(compact)
            if not name_vals:
                return False
        except Exception:
            return False
        finally:
            if tt is not None:
                try:
                    tt.close()
                except Exception:
                    pass

    if expected_tokens is not None:
        if not any(tok in fam for fam in family_compact_parts for tok in expected_tokens):
            return False
    return True


def _validate_font_binary(resolved: Path, index: int = 0, claimed_stem: Optional[str] = None) -> bool:
    try:
        st = resolved.stat()
    except OSError:
        return False
    return _validate_font_binary_cached(
        str(resolved),
        int(index),
        int(st.st_mtime_ns),
        int(st.st_size),
        str(claimed_stem or resolved.stem),
    )


def _is_disallowed_private_font(name_or_path: str) -> bool:
    s = str(name_or_path or "").strip()
    if not s:
        return True
    low = s.lower().replace("\\", "/")
    norm_low = posixpath.normpath(low)
    if _has_disallowed_font_path(low) or _has_disallowed_font_path(norm_low):
        return True
    raw_name = Path(low).name
    raw_suffix = Path(low).suffix
    if raw_suffix and raw_suffix not in _ALLOWED_FONT_EXTS:
        return True
    if _DISALLOWED_PRIVATE_FONT_RE.search(raw_name):
        return True

    cand = Path(s).expanduser()
    if cand.exists() or cand.is_symlink():
        if cand.is_symlink() and not cand.is_file():
            return True
        if not cand.is_file():
            return True
        try:
            resolved = cand.resolve()
        except OSError:
            return True
        if resolved.suffix.lower() not in _ALLOWED_FONT_EXTS:
            return True
        resolved_low = resolved.as_posix().lower()
        if _has_disallowed_font_path(resolved_low) or _is_under_local_assets(resolved):
            return True
        if _DISALLOWED_PRIVATE_FONT_RE.search(resolved.name):
            return True
        if not _is_in_bundled_fonts(resolved):
            return True
        from common import is_verified_commercial_font  # noqa: PLC0415

        if not is_verified_commercial_font(resolved):
            return True
        if not _validate_font_binary(resolved, 0, claimed_stem=cand.stem):
            return True
    return False


class GlyphCoverageError(RuntimeError):
    """主字体 + 回退链都覆盖不到某个字，或回退链配置本身缺失/为空。"""


class FontRef(NamedTuple):
    path: str
    index: int
    label: str

    @property
    def filename(self) -> str:
        return Path(self.path).name


def _aliases_doc() -> Dict[str, Any]:
    try:
        return json.loads(ALIAS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _search_dirs() -> List[Path]:
    # 回退链仅允许解析随仓开源字体目录 ASSETS_DIR/fonts（严禁回退至 local_assets 或系统字体目录）
    return [ASSETS_DIR / "fonts"]


def _validate_resolved_font_ref(path: Path, index: int) -> Optional[FontRef]:
    if _is_disallowed_private_font(str(path)):
        return None
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if not resolved.is_file() or resolved.suffix.lower() not in _ALLOWED_FONT_EXTS:
        return None
    if _is_disallowed_private_font(str(resolved)):
        return None
    if not _is_in_bundled_fonts(resolved):
        return None
    if not _validate_font_binary(resolved, int(index), claimed_stem=path.stem):
        return None
    return FontRef(str(resolved), int(index), resolved.name)


def resolve_font_ref(entry: Any) -> Optional[FontRef]:
    """把回退链里的一项（字符串文件名，或 {"file","index"}）解析成可用的绝对路径。

    严禁解析或返回无商用授权的系统私有字体（如 macOS/Windows 系统预装字体）、
    `fonts/jianying/` 私有目录、非随仓外部目录或非字体扩展名文件；
    解析不到返回 None，由调用方跳过，最终由门禁 fail-closed 兜住。
    """
    if isinstance(entry, str):
        name, index = entry.strip(), 0
    elif isinstance(entry, dict):
        name = str(entry.get("file") or "").strip()
        try:
            index = int(entry.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
    else:
        return None
    if not name or _is_disallowed_private_font(name):
        return None
    cand = Path(name).expanduser()
    if cand.exists() or cand.is_symlink():
        return _validate_resolved_font_ref(cand, index)
    for d in _search_dirs():
        if not d.exists():
            continue
        direct = d / name
        if direct.exists() or direct.is_symlink():
            ref = _validate_resolved_font_ref(direct, index)
            if ref is not None:
                return ref
    if "/" not in name and "\\" not in name:
        for d in _search_dirs():
            if not d.exists():
                continue
            try:
                for p in sorted(d.glob(f"**/{name}")):
                    if p.is_file():
                        ref = _validate_resolved_font_ref(p, index)
                        if ref is not None:
                            return ref
            except OSError:
                pass
    return None


@lru_cache(maxsize=1)
def glyph_fallback_chain(strict: bool = False) -> Tuple[FontRef, ...]:
    """有序回退链（仅随仓/合法开源商用字体）。strict=True 时配置缺失或无有效商用字体直接抛错（fail-closed）。"""
    raw = _aliases_doc().get(CHAIN_KEY)
    if not isinstance(raw, list) or not raw:
        if strict:
            raise GlyphCoverageError(
                "assets/fonts/font_aliases.json 缺少有效的 glyph_fallback_chain（有序回退链），"
                "缺字将无处回落，按 fail-closed 拒绝继续"
            )
        return ()
    refs: List[FontRef] = []
    seen: set = set()
    for item in raw:
        ref = resolve_font_ref(item)
        if ref is None or _is_disallowed_private_font(ref.path):
            continue
        key = (ref.path, ref.index)
        if key in seen:
            continue
        seen.add(key)
        refs.append(ref)
    if strict and not refs:
        raise GlyphCoverageError(
            "assets/fonts/font_aliases.json 的 glyph_fallback_chain 无任何合法可商用兜底字体，按 fail-closed 拒绝继续"
        )
    return tuple(refs)


@lru_cache(maxsize=64)
def _cmap_codepoints(path: str, index: int) -> Optional[frozenset]:
    """字体 cmap 码点集合；没有 fontTools 或解析失败返回 None（调用方退到像素探针）。"""
    try:
        from fontTools.ttLib import TTFont  # noqa: PLC0415
    except Exception:
        return None
    font = None
    try:
        font = TTFont(path, fontNumber=index, lazy=True)
        cmap = font.getBestCmap() or {}
        return frozenset(int(cp) for cp in cmap.keys())
    except Exception:
        return None
    finally:
        if font is not None:
            try:
                font.close()
            except Exception:
                pass


@lru_cache(maxsize=4096)
def _glyph_probe_bytes(path: str, index: int, ch: str, size: int = 48) -> bytes:
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415

    font = ImageFont.truetype(path, size, index=index) if index else ImageFont.truetype(path, size)
    img = Image.new("L", (size * 2, size * 2), 0)
    ImageDraw.Draw(img).text((size // 4, size // 4), ch, font=font, fill=255)
    return img.tobytes()


def _probe_has_glyph(path: str, index: int, ch: str) -> bool:
    try:
        sig = _glyph_probe_bytes(path, index, ch)
        if not any(sig):
            return False
        return sig != _glyph_probe_bytes(path, index, _TOFU_PROBE)
    except Exception:
        return False


@lru_cache(maxsize=512)
def load_font_ref(path: str, index: int, size: int) -> Any:
    """按（字体文件, 字面 index, 字号）载入 Pillow 字体：严禁加载系统私有或非法外部字体。"""
    from PIL import ImageFont  # noqa: PLC0415

    raw = str(path or "").strip()
    try:
        idx = int(index)
    except (TypeError, ValueError) as exc:
        raise GlyphCoverageError(f"非法字体索引: {index}") from exc
    if not raw or _is_disallowed_private_font(raw):
        raise GlyphCoverageError(f"禁止加载系统私有或非随仓授权字体: {path}")
    ref = _validate_resolved_font_ref(Path(raw).expanduser(), idx)
    if ref is None:
        raise GlyphCoverageError(f"字体未通过随仓开源合规校验: {path}")
    sz = max(12, int(size))
    if ref.index:
        return ImageFont.truetype(ref.path, sz, index=int(ref.index))
    return ImageFont.truetype(ref.path, sz)


@lru_cache(maxsize=8192)
def glyph_font_for(ch: str, primary_font_path: Optional[str], size: int) -> Any:
    """逐字字形回退：主字体缺这个字或主字体非法/私有时按 glyph_fallback_chain 逐级找，绝不加载私有字体。

    只换字体、**不改字号**；整条链都覆盖不了时返回合法主字体（由覆盖门禁 fail-closed 拦下）。
    """
    sz = max(12, int(size))
    primary = primary_ref(primary_font_path)
    if primary is None:
        refs = glyph_fallback_chain()
        ref, _via = font_for_char(ch, None, refs)
        if ref is not None:
            try:
                return load_font_ref(ref.path, ref.index, sz)
            except Exception:
                pass
        for cand in refs:
            try:
                return load_font_ref(cand.path, cand.index, sz)
            except Exception:
                continue
        from common import get_cached_font  # noqa: PLC0415

        return get_cached_font(None, sz)
    if font_has_glyph(primary.path, primary.index, ch):
        return load_font_ref(primary.path, primary.index, sz)
    ref, _via = font_for_char(ch, primary.path, glyph_fallback_chain())
    if ref is None:
        return load_font_ref(primary.path, primary.index, sz)
    try:
        return load_font_ref(ref.path, ref.index, sz)
    except Exception:
        return load_font_ref(primary.path, primary.index, sz)


@lru_cache(maxsize=65536)
def font_has_glyph(path: str, index: int, ch: str) -> bool:
    """字体是否真有这个字形：先查 cmap，没有 fontTools 时退到像素探针。"""
    if not ch or ch.isspace() or ch == "\n":
        return True
    if ord(ch) < 32:
        return True
    if _is_disallowed_private_font(str(path or "")):
        return False
    cps = _cmap_codepoints(str(path), int(index))
    if cps is not None:
        return ord(ch) in cps
    return _probe_has_glyph(str(path), int(index), ch)


def primary_ref(primary_font_path: Optional[str]) -> Optional[FontRef]:
    """主字体的 FontRef（仅放行随仓合法开源商用字体；拿不到或命中私有/非法/符号链接返回 None）。"""
    if not primary_font_path:
        return None
    raw = str(primary_font_path).strip()
    if not raw or _is_disallowed_private_font(raw):
        return None
    p = Path(raw).expanduser()
    if p.is_symlink() and not p.is_file():
        return None
    if not p.is_file():
        return None
    return _validate_resolved_font_ref(p, 0)


def font_for_char(
    ch: str,
    primary_font_path: Optional[str],
    chain: Optional[Sequence[FontRef]] = None,
) -> Tuple[Optional[FontRef], Optional[str]]:
    """逐字找字体：主字体命中返回 (FontRef, None)；回落返回 (FontRef, 回退字体名)；都覆盖不了 (None, None)。"""
    primary = primary_ref(primary_font_path)
    if primary is not None and font_has_glyph(primary.path, primary.index, ch):
        return primary, None
    refs = tuple(chain) if chain is not None else glyph_fallback_chain()
    for ref in refs:
        if primary is not None and (Path(ref.path) == Path(primary.path)) and ref.index == primary.index:
            continue
        if font_has_glyph(ref.path, ref.index, ch):
            return ref, ref.filename
    return None, None


def coverage_report(
    rows: Iterable[Tuple[str, str]],
    primary_font_path: Optional[str],
    chain: Optional[Sequence[FontRef]] = None,
    strict_chain: bool = True,
) -> Dict[str, Any]:
    """门禁口径：逐字核对「主字体 + 回退链」覆盖情况。

    rows: [(行 id, 文本), ...]（15_subtitles 里就是 (entry["id"], entry["text"])）
    返回 {"chars": 去重字数, "total_chars": 总字数, "missing": [缺字...],
          "fallback_used": {回退字体名: 出现次数}, "fallback_chars": {回退字体名: [字...]},
          "missing_lines": [{"id","text","chars"}], "primary": 主字体名, "chain": [回退链]}
    """
    refs = tuple(chain) if chain is not None else glyph_fallback_chain(strict=strict_chain)
    primary = primary_ref(primary_font_path)
    uniq: List[str] = []
    seen: set = set()
    total = 0
    fallback_used: Dict[str, int] = {}
    fallback_chars: Dict[str, List[str]] = {}
    missing: Dict[str, int] = {}
    missing_lines: List[Dict[str, Any]] = []

    for row_id, text in rows:
        line_missing: List[str] = []
        for ch in str(text or ""):
            if not ch or ch.isspace():
                continue
            total += 1
            if ch not in seen:
                seen.add(ch)
                uniq.append(ch)
            ref, via = font_for_char(ch, primary_font_path, refs)
            if ref is None:
                missing[ch] = missing.get(ch, 0) + 1
                if ch not in line_missing:
                    line_missing.append(ch)
                continue
            if via:
                fallback_used[via] = fallback_used.get(via, 0) + 1
                chars = fallback_chars.setdefault(via, [])
                if ch not in chars:
                    chars.append(ch)
        if line_missing:
            missing_lines.append({"id": str(row_id), "text": str(text or ""), "chars": line_missing})

    return {
        "chars": len(uniq),
        "total_chars": total,
        "missing": sorted(missing),
        "missing_counts": dict(sorted(missing.items())),
        "missing_lines": missing_lines,
        "fallback_used": dict(sorted(fallback_used.items())),
        "fallback_chars": {k: sorted(v) for k, v in sorted(fallback_chars.items())},
        "primary": primary.filename if primary else (Path(primary_font_path).name if primary_font_path else "default"),
        "chain": [f"{r.filename}" + (f"#{r.index}" if r.index else "") for r in refs],
    }


def require_coverage(
    rows: Iterable[Tuple[str, str]],
    primary_font_path: Optional[str],
    chain: Optional[Sequence[FontRef]] = None,
) -> Dict[str, Any]:
    """coverage_report + fail-closed：有缺字就抛 GlyphCoverageError（消息里带缺字与所在行）。"""
    report = coverage_report(rows, primary_font_path, chain=chain)
    if report["missing"]:
        detail = "；".join(
            f"{ln['id']}「{ln['text']}」缺 {''.join(ln['chars'])}" for ln in report["missing_lines"]
        )
        raise GlyphCoverageError(
            f"字体覆盖不足：主字体 {report['primary']} + 回退链 {report['chain']} 仍缺 "
            f"{len(report['missing'])} 个字（{''.join(report['missing'])}）——{detail}"
        )
    return report


def format_report(report: Dict[str, Any]) -> str:
    """人读报告（step5 打印 / verify 脚本共用）。"""
    lines = [
        f"字形覆盖：去重 {report['chars']} 字 / 共 {report['total_chars']} 字，"
        f"主字体 {report['primary']}，回退链 {' → '.join(report['chain']) or '（空）'}",
        f"缺字：{len(report['missing'])}" + (f"（{''.join(report['missing'])}）" if report["missing"] else ""),
    ]
    for font, n in (report.get("fallback_used") or {}).items():
        lines.append(f"回退 {font}：{n} 字次，字面 {''.join((report.get('fallback_chars') or {}).get(font) or [])}")
    for ln in report.get("missing_lines") or []:
        lines.append(f"  ✗ {ln['id']}「{ln['text']}」缺 {''.join(ln['chars'])}")
    return "\n".join(lines)
