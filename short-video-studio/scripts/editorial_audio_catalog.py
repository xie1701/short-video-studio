#!/usr/bin/env python3
"""
[影视级商用编辑音频目录管理]
管理 `ASSETS_DIR / "audio_editorial"` 下 6 套无循环原声配乐套系与 4 套物理材质拟音家族：
- 6 套声学套系：`warmgold_acoustic`, `teahouse_oriental`, `cinema_warm_piano`,
  `editorial_clarity`, `craft_workshop`, `home_lifestyle`
- 4 套物理拟音家族：`ink_organic`, `craft_blueprint`, `editorial_swiss`, `warm_sketch`
支持通过 `catalog.json` / `licenses.json` 解析真实路径；目录尚未产出实音时优雅降级返回空结果，
并可通过显式 `assets_dir` 或 patch `ASSETS_DIR` 在临时目录单测。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import ASSETS_DIR, read_json

AUDIO_EXTS: Tuple[str, ...] = (".m4a", ".wav", ".flac", ".aac", ".mp3", ".ogg")

AUDIO_PALETTES: Dict[str, Dict[str, Any]] = {
    "warmgold_acoustic": {
        "palette_id": "warmgold_acoustic",
        "label_cn": "暖金明快原声吉他",
        "default_foley_family": "ink_organic",
        "bpm_range": (96, 102),
    },
    "teahouse_oriental": {
        "palette_id": "teahouse_oriental",
        "label_cn": "东方茶室原木拨弦",
        "default_foley_family": "ink_organic",
        "bpm_range": (76, 82),
    },
    "cinema_warm_piano": {
        "palette_id": "cinema_warm_piano",
        "label_cn": "电影感毡音立式钢琴",
        "default_foley_family": "warm_sketch",
        "bpm_range": (80, 86),
    },
    "editorial_clarity": {
        "palette_id": "editorial_clarity",
        "label_cn": "现代编辑克制钢琴",
        "default_foley_family": "editorial_swiss",
        "bpm_range": (86, 92),
    },
    "craft_workshop": {
        "palette_id": "craft_workshop",
        "label_cn": "匠心工坊原木吉他",
        "default_foley_family": "craft_blueprint",
        "bpm_range": (84, 90),
    },
    "home_lifestyle": {
        "palette_id": "home_lifestyle",
        "label_cn": "温暖居家松弛木琴电钢",
        "default_foley_family": "warm_sketch",
        "bpm_range": (84, 88),
    },
}

FOLEY_FAMILIES: Dict[str, Dict[str, Any]] = {
    "ink_organic": {
        "family_id": "ink_organic",
        "label_cn": "宣纸原木自然拟音",
        "expected_files": ("paper_brush.wav", "wood_tap.wav", "silk_sweep.wav", "warm_chime.wav"),
        "role_files": {
            "primary_card": ("wood_tap.wav", "warm_chime.wav", "paper_brush.wav"),
            "brush_page": ("paper_brush.wav", "wood_tap.wav"),
            "air_transition": ("silk_sweep.wav", "warm_chime.wav", "paper_brush.wav"),
        },
    },
    "craft_blueprint": {
        "family_id": "craft_blueprint",
        "label_cn": "工程图纸铅笔快门拟音",
        "expected_files": ("blueprint_unfold.wav", "pencil_stroke.wav", "matte_card_set.wav", "soft_shutter.wav"),
        "role_files": {
            "primary_card": ("matte_card_set.wav", "soft_shutter.wav", "blueprint_unfold.wav"),
            "brush_page": ("blueprint_unfold.wav", "pencil_stroke.wav", "matte_card_set.wav"),
            "air_transition": ("soft_shutter.wav", "pencil_stroke.wav", "blueprint_unfold.wav"),
        },
    },
    "editorial_swiss": {
        "family_id": "editorial_swiss",
        "label_cn": "瑞士简报卡纸印章拟音",
        "expected_files": ("card_slide.wav", "soft_wood_tick.wav", "stamp_thump.wav", "air_shift.wav"),
        "role_files": {
            "primary_card": ("stamp_thump.wav", "soft_wood_tick.wav", "card_slide.wav"),
            "brush_page": ("card_slide.wav", "soft_wood_tick.wav"),
            "air_transition": ("air_shift.wav", "soft_wood_tick.wav", "card_slide.wav"),
        },
    },
    "warm_sketch": {
        "family_id": "warm_sketch",
        "label_cn": "手帐画册翻页毛毡拟音",
        "expected_files": ("book_page_turn.wav", "marker_glide.wav", "felt_pop.wav", "gentle_wood.wav"),
        "role_files": {
            "primary_card": ("felt_pop.wav", "gentle_wood.wav", "book_page_turn.wav"),
            "brush_page": ("book_page_turn.wav", "marker_glide.wav"),
            "air_transition": ("marker_glide.wav", "gentle_wood.wav", "book_page_turn.wav"),
        },
    },
}

OPUS_STYLE_TO_FOLEY_FAMILY: Dict[str, str] = {
    "ink_wash": "ink_organic",
    "warm_editorial": "ink_organic",
    "blueprint": "craft_blueprint",
    "archive_lighttable": "craft_blueprint",
    "swiss_motion": "editorial_swiss",
    "briefing_board": "editorial_swiss",
    "dataviz_card": "editorial_swiss",
    "sketchnote": "warm_sketch",
}

STYLE_DEFAULT_PALETTE: Dict[str, str] = {
    "style_01": "warmgold_acoustic",
    "style_02": "editorial_clarity",
    "style_03": "editorial_clarity",
    "style_04": "craft_workshop",
    "style_05": "home_lifestyle",
    "style_06": "teahouse_oriental",
    "style_07": "editorial_clarity",
    "style_08": "home_lifestyle",
    "style_09": "cinema_warm_piano",
    "style_10": "editorial_clarity",
    "style_11": "editorial_clarity",
    "style_12": "editorial_clarity",
    "style_13": "cinema_warm_piano",
    "style_14": "editorial_clarity",
    "style_15": "craft_workshop",
    "style_16": "craft_workshop",
    "style_17": "warmgold_acoustic",
    "style_18": "editorial_clarity",
    "style_19": "cinema_warm_piano",
    "style_20": "teahouse_oriental",
    "style_21": "warmgold_acoustic",
    "style_22": "editorial_clarity",
    "style_23": "craft_workshop",
    "style_24": "editorial_clarity",
}

EDITORIAL_ROLE_GAIN_DB: Dict[str, float] = {
    "primary_card": 0.0,
    "brush_page": -3.5,
    "air_transition": -5.0,
}


def editorial_root(assets_dir: Optional[Path] = None) -> Path:
    base = Path(assets_dir) if assets_dir is not None else ASSETS_DIR
    return base / "audio_editorial"


def _safe_read_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_catalog(assets_dir: Optional[Path] = None) -> Dict[str, Any]:
    return _safe_read_dict(editorial_root(assets_dir) / "catalog.json")


def load_licenses(assets_dir: Optional[Path] = None) -> Dict[str, Any]:
    return _safe_read_dict(editorial_root(assets_dir) / "licenses.json")


def _resolve_rel_path(raw: Any, root: Path, base_assets: Path) -> Optional[Path]:
    text = str(raw or "").strip()
    if not text:
        return None
    p = Path(text)
    if p.is_absolute():
        return p if p.is_file() else None
    for parent in (root, base_assets):
        cand = (parent / p).resolve()
        if cand.is_file():
            return cand
    return None


def _build_license_index(assets_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    root = editorial_root(assets_dir)
    base_assets = Path(assets_dir) if assets_dir is not None else ASSETS_DIR
    lic_doc = load_licenses(assets_dir)
    out: Dict[str, Dict[str, Any]] = {}

    raw_items: List[Dict[str, Any]] = []
    if isinstance(lic_doc.get("assets"), list):
        raw_items.extend(x for x in lic_doc["assets"] if isinstance(x, dict))
    for key in ("bgm", "sfx"):
        node = lic_doc.get(key)
        if isinstance(node, list):
            raw_items.extend(x for x in node if isinstance(x, dict))
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, dict):
                    raw_items.append({"id": k, **v})
    if isinstance(lic_doc.get("items"), dict):
        for k, v in lic_doc["items"].items():
            if isinstance(v, dict):
                raw_items.append({"id": k, **v})

    for item in raw_items:
        for pk in ("rel_path", "path", "file", "filename", "id"):
            val = str(item.get(pk) or "").strip()
            if val:
                out[val] = item
        resolved = _resolve_rel_path(item.get("rel_path") or item.get("path") or item.get("file"), root, base_assets)
        if resolved is not None:
            out[str(resolved)] = item
            out[resolved.name] = item
    return out


def lookup_license_for_path(file_path: Path, assets_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    idx = _build_license_index(assets_dir)
    p = Path(file_path)
    root = editorial_root(assets_dir)
    keys = [str(p)]
    try:
        rp = p.resolve()
        keys.append(str(rp))
        if rp.is_relative_to(root.resolve()):
            keys.append(str(rp.relative_to(root.resolve())))
    except Exception:
        pass
    keys.append(p.name)
    for k in keys:
        if k in idx:
            return idx[k]
    return None


def default_palette_for_style(style_id: Optional[str]) -> str:
    sid = str(style_id or "").strip()
    return STYLE_DEFAULT_PALETTE.get(sid, "editorial_clarity")


def foley_family_for_opus_style(
    opus_style: Optional[str],
    palette_id: Optional[str] = None,
) -> str:
    op = str(opus_style or "").strip().lower().replace("-", "_")
    if op in OPUS_STYLE_TO_FOLEY_FAMILY:
        return OPUS_STYLE_TO_FOLEY_FAMILY[op]
    pal = str(palette_id or "").strip()
    if pal in AUDIO_PALETTES:
        return str(AUDIO_PALETTES[pal]["default_foley_family"])
    return "editorial_swiss"


def resolve_palette_bgm(
    palette_id: str,
    assets_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """解析指定声学套系的 BGM 路径、节拍 JSON 与商用许可信息；目录缺失或未就绪时优雅降级。"""
    pid = str(palette_id or "").strip()
    root = editorial_root(assets_dir)
    base_assets = Path(assets_dir) if assets_dir is not None else ASSETS_DIR
    meta_tpl = dict(AUDIO_PALETTES.get(pid) or {"palette_id": pid})

    if not pid or pid not in AUDIO_PALETTES:
        return {
            "found": False,
            "palette_id": pid,
            "bgm_path": None,
            "beat_meta_path": None,
            "foley_family": "editorial_swiss",
            "license": None,
            "reason": f"未知声学套系 palette_id={pid!r}",
        }

    catalog = load_catalog(assets_dir)
    pal_node = ((catalog.get("palettes") or {}).get(pid) or (catalog.get("bgm") or {}).get(pid))
    bgm_path: Optional[Path] = None
    beat_meta_path: Optional[Path] = None

    if isinstance(pal_node, dict):
        bgm_path = _resolve_rel_path(
            pal_node.get("bgm") or pal_node.get("bgm_file") or pal_node.get("file") or pal_node.get("path"),
            root,
            base_assets,
        )
        beat_meta_path = _resolve_rel_path(
            pal_node.get("beat_meta") or pal_node.get("beats_json") or pal_node.get("meta"),
            root,
            base_assets,
        )
    elif isinstance(pal_node, str):
        bgm_path = _resolve_rel_path(pal_node, root, base_assets)

    if bgm_path is None:
        bgm_dir = root / "bgm"
        if bgm_dir.is_dir():
            for ext in AUDIO_EXTS:
                cand = bgm_dir / f"{pid}{ext}"
                if cand.is_file():
                    bgm_path = cand.resolve()
                    break

    if bgm_path is not None and beat_meta_path is None:
        cand_meta = bgm_path.with_suffix(".json")
        if cand_meta.is_file():
            beat_meta_path = cand_meta.resolve()

    lic_info = lookup_license_for_path(bgm_path, assets_dir) if bgm_path else None
    if lic_info is None:
        lic_doc = load_licenses(assets_dir)
        lic_node = ((lic_doc.get("palettes") or {}).get(pid) or (lic_doc.get("bgm") or {}).get(pid))
        if isinstance(lic_node, dict):
            lic_info = lic_node

    return {
        "found": bgm_path is not None and bgm_path.is_file(),
        "palette_id": pid,
        "label_cn": meta_tpl.get("label_cn", pid),
        "bgm_path": bgm_path,
        "beat_meta_path": beat_meta_path,
        "foley_family": str((pal_node or {}).get("foley_family") if isinstance(pal_node, dict) and (pal_node or {}).get("foley_family") else meta_tpl["default_foley_family"]),
        "license": lic_info,
        "reason": "" if bgm_path is not None else f"尚未在 {root / 'bgm'} 生成或放入 {pid}.m4a/.wav",
    }


def resolve_foley_family(
    family_id: str,
    assets_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """解析指定物理拟音家族的实音文件清单与按角色分类池；目录缺失时优雅返回空列表。"""
    fid = str(family_id or "").strip()
    root = editorial_root(assets_dir)
    base_assets = Path(assets_dir) if assets_dir is not None else ASSETS_DIR
    spec = FOLEY_FAMILIES.get(fid)
    if not spec:
        return {
            "found": False,
            "family_id": fid,
            "files": [],
            "by_role": {"primary_card": [], "brush_page": [], "air_transition": []},
            "reason": f"未知拟音家族 family_id={fid!r}",
        }

    catalog = load_catalog(assets_dir)
    fam_node = ((catalog.get("foley_families") or {}).get(fid) or (catalog.get("sfx") or {}).get(fid))

    found_by_name: Dict[str, Path] = {}
    if isinstance(fam_node, dict):
        files_node = fam_node.get("files") or fam_node.get("sounds") or {}
        if isinstance(files_node, dict):
            for k, v in files_node.items():
                p = _resolve_rel_path(v, root, base_assets)
                if p is not None:
                    found_by_name[p.name] = p
                    found_by_name[str(k)] = p
        elif isinstance(files_node, list):
            for v in files_node:
                p = _resolve_rel_path(v, root, base_assets)
                if p is not None:
                    found_by_name[p.name] = p

    fam_dir = root / "sfx" / fid
    if fam_dir.is_dir():
        for p in sorted(fam_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                found_by_name.setdefault(p.name, p.resolve())

    all_files = sorted({str(p): p for p in found_by_name.values()}.values(), key=lambda x: x.name)
    by_role: Dict[str, List[Path]] = {}
    for role, preferred_names in spec["role_files"].items():
        r_list: List[Path] = []
        for nm in preferred_names:
            stem = Path(nm).stem
            p = found_by_name.get(nm) or found_by_name.get(stem)
            if p is not None and p not in r_list:
                r_list.append(p)
        if not r_list and all_files:
            r_list = list(all_files)
        by_role[role] = r_list

    return {
        "found": bool(all_files),
        "family_id": fid,
        "label_cn": spec["label_cn"],
        "files": all_files,
        "by_role": by_role,
        "reason": "" if all_files else f"尚未在 {fam_dir} 生成或放入拟音文件",
    }


def resolve_palette_sfx(
    palette_id: Optional[str] = None,
    opus_style: Optional[str] = None,
    assets_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """根据卡片 opus_style 与套系 palette_id 解析最佳可用拟音家族池（不跨入私有目录）。"""
    fam_id = foley_family_for_opus_style(opus_style, palette_id=palette_id)
    res = resolve_foley_family(fam_id, assets_dir=assets_dir)
    if res["found"] or not palette_id:
        return res
    fallback_fam = foley_family_for_opus_style(None, palette_id=palette_id)
    if fallback_fam != fam_id:
        fb_res = resolve_foley_family(fallback_fam, assets_dir=assets_dir)
        if fb_res["found"]:
            return fb_res
    return res


def verify_editorial_catalog(assets_dir: Optional[Path] = None) -> Dict[str, Any]:
    """全面检查 6 套配乐 + 4 套拟音家族在指定目录中的就绪度。"""
    palettes = {pid: resolve_palette_bgm(pid, assets_dir=assets_dir) for pid in AUDIO_PALETTES}
    families = {fid: resolve_foley_family(fid, assets_dir=assets_dir) for fid in FOLEY_FAMILIES}
    ready_p = sum(1 for v in palettes.values() if v["found"])
    ready_f = sum(1 for v in families.values() if v["found"])
    return {
        "root": str(editorial_root(assets_dir)),
        "palettes_ready": ready_p,
        "palettes_total": len(AUDIO_PALETTES),
        "families_ready": ready_f,
        "families_total": len(FOLEY_FAMILIES),
        "all_ready": ready_p == len(AUDIO_PALETTES) and ready_f == len(FOLEY_FAMILIES),
        "palettes": palettes,
        "families": families,
    }
