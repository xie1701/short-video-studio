#!/usr/bin/env python3
"""
99 套美学契约离线索引与 BYOL（Bring Your Own Library）动态发现桥接器。

设计原则：
1. 离线零依赖：全部 99 套美学元数据与路由契约均保存在随仓 MIT 索引
   `assets/opuscar_catalog/styles_index.json` 中，无外部风格库时可平滑映射到
   仓内 6 套物理材质 WebGL2 合成器，零报错、零降级崩溃。
2. 零上游文档拷贝：仅在运行期动态探测本机 `$LEMO_OPUSCAR_HOME`（默认 `~/lemo-opuscar`）
   与用户自建风格目录 `$LEMO_MY_STYLES_DIR`（默认 `~/lemo-my-styles`），
   仅返回本地真实存在的 `STYLE.md` 路径指针，绝不内嵌或复制上游文档内容。
3. Tier 2 按需扩展探测：检测 `three`（3D 渲染）与真实乐器采样库（`sampler`）就绪状态，
   返回一键安装命令与降级说明。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

SKILL_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = SKILL_ROOT / "assets"
VENDOR_DIR = SKILL_ROOT / "vendor"
CATALOG_INDEX_PATH = ASSETS_DIR / "opuscar_catalog" / "styles_index.json"
SVS_HOME_DIR = Path.home() / ".short-video-studio"
DEFAULT_NODE_TOOLS_DIR = SVS_HOME_DIR / "node_tools"
DEFAULT_MODELS_DIR = SVS_HOME_DIR / "models"

BUILTIN_COMPOSITORS: Tuple[str, ...] = (
    "ink_wash_paper",
    "risograph_print",
    "blueprint_draft",
    "archive_lighttable",
    "watercolor_journal",
    "crt_phosphor",
)

# 6 套仓内物理材质合成器 → 帧率节律、物理声音家族、默认底色与中文标签（与 Wave 1 运行时及音景引擎严格对齐）
COMPOSITOR_PROFILES: Dict[str, Dict[str, Any]] = {
    "ink_wash_paper": {
        "flagship_slug": "ink-wash",
        "label_cn": "宣纸水墨",
        "cadence_fps": 12,
        "surface_tone": "paper",
        "sound_family": "ink_wash_paper",
        "summary_cn": "宣纸纤维与湿墨洇散质感，12fps 手工留白节律，配古琴与琵琶原声",
    },
    "risograph_print": {
        "flagship_slug": "risograph",
        "label_cn": "孔版印刷",
        "cadence_fps": 12,
        "surface_tone": "paper",
        "sound_family": "risograph_print",
        "summary_cn": "复古套印错版与纸纹颗粒，12fps 弹跳节拍，配木吉他与卡林巴琴",
    },
    "blueprint_draft": {
        "flagship_slug": "blueprint",
        "label_cn": "工程蓝图",
        "cadence_fps": 30,
        "surface_tone": "dark",
        "sound_family": "blueprint_draft",
        "summary_cn": "深蓝晒图网格与精密线稿，30fps 顺滑镜头，配八音盒与拨弦低音",
    },
    "archive_lighttable": {
        "flagship_slug": "archive-lighttable",
        "label_cn": "档案看片台",
        "cadence_fps": 30,
        "surface_tone": "light",
        "sound_family": "archive_lighttable",
        "summary_cn": "纪实灯箱与胶片底片排布，30fps 稳健推镜，配低音提琴与竖琴",
    },
    "watercolor_journal": {
        "flagship_slug": "watercolor",
        "label_cn": "水彩手账",
        "cadence_fps": 12,
        "surface_tone": "paper",
        "sound_family": "watercolor_journal",
        "summary_cn": "温润冷压水彩纸与笔刷晕染，12fps 绘本节律，配尼龙吉他与竖琴",
    },
    "crt_phosphor": {
        "flagship_slug": "ascii-crt",
        "label_cn": "CRT 荧光屏",
        "cadence_fps": 30,
        "surface_tone": "dark",
        "sound_family": "crt_phosphor",
        "summary_cn": "荧光扫描线与复古光晕，30fps 电子信号质感，配三味线与卡林巴琴",
    },
}

FLAGSHIP_SLUGS: Tuple[str, ...] = tuple(
    COMPOSITOR_PROFILES[cid]["flagship_slug"] for cid in BUILTIN_COMPOSITORS
)

# 话题 / 语气关键词 → 仓内 6 大物理材质合成器偏好权重
_TOPIC_COMPOSITOR_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "ink_wash_paper": (
        "水墨", "国风", "武侠", "茶", "非遗", "古风", "诗词", "东方", "剪纸", "木刻",
        "浮世绘", "禅", "传统", "文化", "书法", "中式", "ink", "wuxia", "poetry", "heritage",
    ),
    "risograph_print": (
        "独立品牌", "探店", "咖啡", "潮牌", "海报", "印刷", "孔版", "生活方式", "趣味",
        "创意", "轻快", "街区", "杂志", "设计", "平面", "漫画", "卡通", "波普",
        "riso", "zine", "indie", "poster", "lifestyle", "pop", "comic",
    ),
    "blueprint_draft": (
        "工程", "架构", "原理", "拆解", "机械", "硬件", "代码", "算法", "数学", "电路",
        "科技", "蓝图", "硬核", "科普", "结构", "制造", "工业", "图解", "芯片",
        "blueprint", "engineering", "architecture", "hardware", "math", "circuit", "system",
    ),
    "archive_lighttable": (
        "纪录片", "档案", "历史", "商业", "复盘", "案例", "调查", "新闻", "数据", "财报",
        "经济", "访谈", "品牌故事", "真相", "时间线", "纪实", "报告", "门店",
        "archive", "documentary", "history", "investigation", "news", "data", "report", "case",
    ),
    "watercolor_journal": (
        "水彩", "手账", "旅行", "美食", "绘本", "治愈", "自然", "植物", "生活", "温暖",
        "故事", "成长", "日常", "速写", "儿童", "笔记", "温柔", "慢节奏",
        "watercolor", "travel", "food", "journal", "nature", "warm", "sketch", "story",
    ),
    "crt_phosphor": (
        "复古", "赛博", "终端", "黑客", "游戏", "像素", "霓虹", "夜景", "暗黑", "AI",
        "数码", "发布", "电子", "动画", "80年代", "录像带", "科幻", "震撼",
        "crt", "retro", "pixel", "game", "neon", "cyber", "keynote", "anime", "dark", "tech",
    ),
}

_SAMPLE_AUDIO_EXTS = frozenset({".sfz", ".wav", ".flac", ".ogg", ".mp3", ".aif", ".aiff", ".sf2"})


def _venv_python_hint() -> str:
    if platform.system() == "Windows":
        return r"%USERPROFILE%\.short-video-studio\venv\Scripts\python.exe"
    return '"$HOME/.short-video-studio/venv/bin/python"'


def load_styles_index(index_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """读取随仓 MIT 99 套美学离线索引 JSON。"""
    p = Path(index_path).expanduser() if index_path is not None else CATALOG_INDEX_PATH
    if not p.is_file():
        raise FileNotFoundError(f"缺少 99 套美学离线索引文件: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("styles"), list):
        raise ValueError(f"美学索引格式非法: {p}")
    return data


def _resolve_byol_root_candidate(home_override: Optional[Union[str, Path]] = None) -> Path:
    if home_override is not None:
        return Path(home_override).expanduser()
    env_home = str(os.environ.get("LEMO_OPUSCAR_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / "lemo-opuscar"


def _resolve_my_styles_candidate(my_styles_override: Optional[Union[str, Path]] = None) -> Path:
    if my_styles_override is not None:
        return Path(my_styles_override).expanduser()
    env_dir = str(os.environ.get("LEMO_MY_STYLES_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "lemo-my-styles"


def _iter_custom_style_dirs(my_styles_dir: Path) -> List[Path]:
    if not my_styles_dir.is_dir():
        return []
    found: List[Path] = []
    for child in sorted(my_styles_dir.iterdir()):
        if not child.is_dir() or child.name.startswith(("_", ".")):
            continue
        if (child / "style.json").is_file() or (child / "STYLE.md").is_file():
            found.append(child)
    return found


def _infer_compositor_for_custom(raw: Dict[str, Any]) -> Tuple[str, str]:
    """为用户自建风格推导最契合的内置合成器与底色基调。"""
    explicit_comp = str(raw.get("builtin_compositor") or "").strip()
    explicit_tone = str(raw.get("surface_tone") or "").strip().lower()
    if explicit_comp in COMPOSITOR_PROFILES:
        tone = explicit_tone if explicit_tone in ("dark", "light", "paper") else COMPOSITOR_PROFILES[explicit_comp]["surface_tone"]
        return explicit_comp, tone

    blob = " ".join(
        str(raw.get(k) or "")
        for k in ("slug", "en", "cn", "category_en", "category_cn", "line", "line_cn")
    ).lower()
    best_comp = "watercolor_journal"
    best_hits = 0
    for cid, kws in _TOPIC_COMPOSITOR_KEYWORDS.items():
        hits = sum(1 for kw in kws if kw.lower() in blob)
        if hits > best_hits:
            best_hits = hits
            best_comp = cid

    tone = explicit_tone if explicit_tone in ("dark", "light", "paper") else COMPOSITOR_PROFILES[best_comp]["surface_tone"]
    return best_comp, tone


def _load_my_styles(my_styles_override: Optional[Union[str, Path]] = None) -> List[Dict[str, Any]]:
    my_dir = _resolve_my_styles_candidate(my_styles_override)
    items: List[Dict[str, Any]] = []
    for sdir in _iter_custom_style_dirs(my_dir):
        slug = sdir.name
        raw: Dict[str, Any] = {}
        sj = sdir / "style.json"
        if sj.is_file():
            try:
                loaded = json.loads(sj.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:
                raw = {}
        comp_id, surface_tone = _infer_compositor_for_custom(raw)
        tier = str(raw.get("engine_tier") or "").strip()
        if tier not in ("builtin_2d_webgl", "byol_2d_webgl", "tier2_3d", "tier2_image"):
            needs = raw.get("needs") or []
            tier = "tier2_image" if "image-generation" in needs else "byol_2d_webgl"
        rec: Dict[str, Any] = {
            "slug": str(raw.get("slug") or slug),
            "num": str(raw.get("num") or "my"),
            "en": str(raw.get("en") or slug.replace("-", " ").title()),
            "cn": str(raw.get("cn") or slug),
            "category_en": str(raw.get("category_en") or "My Styles"),
            "category_cn": str(raw.get("category_cn") or "我的自建风格"),
            "film": str(raw.get("film") or ""),
            "film_cn": str(raw.get("film_cn") or ""),
            "line": str(raw.get("line") or ""),
            "line_cn": str(raw.get("line_cn") or ""),
            "uses": list(raw.get("uses") or []),
            "frame_sec": raw.get("frame_sec"),
            "dur": raw.get("dur"),
            "engine_tier": tier,
            "surface_tone": surface_tone,
            "builtin_compositor": comp_id,
            "source": "my_styles",
            "_style_dir": str(sdir.resolve()),
        }
        if raw.get("aka"):
            rec["aka"] = list(raw["aka"])
        if raw.get("needs"):
            rec["needs"] = list(raw["needs"])
        if raw.get("by"):
            rec["by"] = dict(raw["by"])
        items.append(rec)
    return items


def detect_byol_library(
    home_override: Optional[Union[str, Path]] = None,
    my_styles_override: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """动态探测本机 BYOL 风格库与用户自建风格目录（零硬编码绝对路径）。"""
    byol_root = _resolve_byol_root_candidate(home_override)
    styles_dir = byol_root / "styles"
    style_md_count = 0
    if styles_dir.is_dir():
        for md in styles_dir.glob("*/STYLE.md"):
            if not md.parent.name.startswith(("_", ".")):
                style_md_count += 1
    available = style_md_count > 0

    my_dir = _resolve_my_styles_candidate(my_styles_override)
    my_dirs = _iter_custom_style_dirs(my_dir)
    return {
        "available": available,
        "root": str(byol_root.resolve()) if available else None,
        "my_styles_dir": str(my_dir.resolve()) if my_dir.is_dir() else None,
        "my_styles_count": len(my_dirs),
        "style_md_count": style_md_count,
    }


def list_styles(
    tier: Optional[str] = None,
    surface_tone: Optional[str] = None,
    include_my_styles: bool = True,
    my_styles_override: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """列出 99 套离线美学索引（可选合并用户自建风格），支持按 tier 与 surface_tone 过滤。"""
    catalog = load_styles_index()
    styles: List[Dict[str, Any]] = [
        {**item, "source": "catalog"} for item in catalog.get("styles", [])
    ]
    if include_my_styles:
        existing_slugs = {s["slug"] for s in styles}
        for custom in _load_my_styles(my_styles_override=my_styles_override):
            clean = {k: v for k, v in custom.items() if not k.startswith("_")}
            if clean["slug"] in existing_slugs:
                styles = [clean if s["slug"] == clean["slug"] else s for s in styles]
            else:
                styles.append(clean)

    if tier:
        t_norm = str(tier).strip().lower()
        styles = [s for s in styles if str(s.get("engine_tier") or "").lower() == t_norm]
    if surface_tone:
        st_norm = str(surface_tone).strip().lower()
        styles = [s for s in styles if str(s.get("surface_tone") or "").lower() == st_norm]
    return styles


def _split_query_tokens(text: str) -> List[str]:
    raw = str(text or "").strip().lower()
    if not raw:
        return []
    parts = [p for p in re.split(r"[\s,，、/|;；:：+]+", raw) if p]
    tokens: List[str] = []
    for p in parts:
        if p not in tokens:
            tokens.append(p)
        # 对纯中文长词同时保留 2 字滑窗以增强自然语言召回
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", p):
            for i in range(len(p) - 1):
                bi = p[i : i + 2]
                if bi not in tokens:
                    tokens.append(bi)
    return tokens


def search_styles(
    query: str,
    surface_tone: Optional[str] = None,
    tier: Optional[str] = None,
    limit: int = 10,
    include_my_styles: bool = True,
    my_styles_override: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """按中英文名称、slug、分类、用途或描述检索风格，按相关度降序返回。"""
    candidates = list_styles(
        tier=tier,
        surface_tone=surface_tone,
        include_my_styles=include_my_styles,
        my_styles_override=my_styles_override,
    )
    q = str(query or "").strip().lower()
    if not q:
        return candidates[: max(1, int(limit))]

    tokens = _split_query_tokens(q)
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for item in candidates:
        slug = str(item.get("slug") or "").lower()
        en = str(item.get("en") or "").lower()
        cn = str(item.get("cn") or "").lower()
        aka = " ".join(str(x) for x in (item.get("aka") or [])).lower()
        cat = f"{item.get('category_en', '')} {item.get('category_cn', '')}".lower()
        uses = " ".join(str(x) for x in (item.get("uses") or [])).lower()
        desc = f"{item.get('line', '')} {item.get('line_cn', '')} {item.get('film', '')} {item.get('film_cn', '')}".lower()
        comp = str(item.get("builtin_compositor") or "").lower()

        score = 0.0
        if q == slug or q == cn or q == en or q == str(item.get("num") or "").lower():
            score += 100.0
        elif q in slug or q in cn or q in en or q in aka:
            score += 50.0
        elif q in cat or q in comp:
            score += 25.0
        elif q in uses or q in desc:
            score += 15.0

        for tok in tokens:
            if tok in slug or tok in cn or tok in en or tok in aka:
                score += 14.0
            elif tok in cat or tok in comp:
                score += 8.0
            elif tok in uses:
                score += 6.0
            elif tok in desc:
                score += 3.0

        if score > 0:
            if item.get("engine_tier") == "builtin_2d_webgl":
                score += 2.0
            if slug in FLAGSHIP_SLUGS:
                score += 1.5
            scored.append((score, item))

    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("num") or "999"), str(pair[1].get("slug") or "")))
    return [item for _, item in scored[: max(1, int(limit))]]


def recommend_styles(
    topic: str = "",
    tone: str = "",
    surface_tone: Optional[str] = None,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """
    按话题与语气推荐差异化风格（默认 4 款），优先覆盖仓内 6 套真 WebGL2 物理材质合成器，
    保证每款推荐视觉区分度鲜明且无 BYOL 也能离线直接渲染。
    """
    n_want = max(1, int(limit))
    candidates = list_styles(surface_tone=surface_tone, include_my_styles=False)
    if not candidates:
        return []

    combined_text = f"{topic} {tone}".strip().lower()
    tokens = _split_query_tokens(combined_text)

    # 先给 6 套内置合成器按话题/语气关键词打偏好分
    comp_bonus: Dict[str, float] = {cid: 0.0 for cid in BUILTIN_COMPOSITORS}
    for cid, kws in _TOPIC_COMPOSITOR_KEYWORDS.items():
        hits = 0
        for kw in kws:
            if kw.lower() in combined_text:
                hits += 1
        comp_bonus[cid] = hits * 12.0

    scored: List[Tuple[float, Dict[str, Any]]] = []
    for item in candidates:
        slug = str(item.get("slug") or "")
        comp = str(item.get("builtin_compositor") or "")
        tier = str(item.get("engine_tier") or "")

        score = 0.0
        # 优先仓内 6 套真 WebGL2 物理材质旗舰款与内置高频款
        if slug in FLAGSHIP_SLUGS:
            score += 24.0
        elif tier == "builtin_2d_webgl":
            score += 15.0
        elif tier == "byol_2d_webgl":
            score += 6.0
        else:
            score += 2.0

        score += comp_bonus.get(comp, 0.0)

        haystack_title = f"{slug} {item.get('cn', '')} {item.get('en', '')} {' '.join(item.get('aka') or [])}".lower()
        haystack_meta = (
            f"{item.get('category_cn', '')} {item.get('category_en', '')} "
            f"{' '.join(item.get('uses') or [])} {item.get('line_cn', '')} {item.get('line', '')}"
        ).lower()

        for tok in tokens:
            if tok in haystack_title:
                score += 20.0
            elif tok in haystack_meta:
                score += 7.0

        scored.append((score, item))

    scored.sort(
        key=lambda pair: (
            -pair[0],
            0 if pair[1]["slug"] in FLAGSHIP_SLUGS else 1,
            str(pair[1].get("num") or "999"),
        )
    )

    # 差异化选款：优先挑选不同 builtin_compositor 的代表款，凑齐后再按高分补足
    picked: List[Dict[str, Any]] = []
    used_compositors: set[str] = set()
    used_slugs: set[str] = set()

    def _enrich(item: Dict[str, Any], score_val: float) -> Dict[str, Any]:
        comp_id = str(item.get("builtin_compositor") or "archive_lighttable")
        prof = COMPOSITOR_PROFILES.get(comp_id, COMPOSITOR_PROFILES["archive_lighttable"])
        return {
            **item,
            "cadence_fps": int(prof["cadence_fps"]),
            "sound_family": str(prof["sound_family"]),
            "compositor_label_cn": str(prof["label_cn"]),
            "reason_cn": f"内置「{prof['label_cn']}」物理材质直出：{prof['summary_cn']}",
            "match_score": round(float(score_val), 2),
        }

    for sc, item in scored:
        comp = str(item.get("builtin_compositor") or "")
        if comp not in used_compositors:
            picked.append(_enrich(item, sc))
            used_compositors.add(comp)
            used_slugs.add(item["slug"])
            if len(picked) >= n_want:
                return picked

    for sc, item in scored:
        if item["slug"] not in used_slugs:
            picked.append(_enrich(item, sc))
            used_slugs.add(item["slug"])
            if len(picked) >= n_want:
                break

    return picked


def _has_real_sampler_files(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for entry in directory.rglob("*"):
        if entry.is_file() and entry.suffix.lower() in _SAMPLE_AUDIO_EXTS:
            return True
    return False


def get_tier2_status(
    node_tools_dir: Optional[Union[str, Path]] = None,
    home_override: Optional[Union[str, Path]] = None,
    models_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """检测 Tier 2 按需扩展（Three.js 3D 渲染与真实乐器采样库）及 numba 加速状态。"""
    venv_py = _venv_python_hint()
    nt_dir = Path(node_tools_dir).expanduser() if node_tools_dir is not None else DEFAULT_NODE_TOOLS_DIR
    three_candidates = [nt_dir / "node_modules" / "three"]
    if node_tools_dir is None:
        three_candidates.append(VENDOR_DIR / "node_tools" / "node_modules" / "three")
    three_path = next((p for p in three_candidates if p.is_dir()), None)

    byol_root = _resolve_byol_root_candidate(home_override)
    mod_root = Path(models_dir).expanduser() if models_dir is not None else DEFAULT_MODELS_DIR
    sampler_candidates = [
        byol_root / "core" / "audio" / "instruments",
        mod_root / "instruments",
    ]
    sampler_path = next((p for p in sampler_candidates if _has_real_sampler_files(p)), None)

    soundfile_ok = importlib.util.find_spec("soundfile") is not None
    soxr_ok = importlib.util.find_spec("soxr") is not None
    numba_ok = importlib.util.find_spec("numba") is not None

    return {
        "three": {
            "available": three_path is not None,
            "path": str(three_path.resolve()) if three_path is not None else None,
            "install_cmd": f"{venv_py} short-video-studio/scripts/check_and_setup.py --install-3d",
            "fallback": "自动平滑回退仓内 6 套 2D/WebGL2 物理材质合成器离线直出",
        },
        "sampler": {
            "available": sampler_path is not None,
            "path": str(sampler_path.resolve()) if sampler_path is not None else None,
            "packages": {
                "soundfile": soundfile_ok,
                "soxr": soxr_ok,
            },
            "install_cmd": f"{venv_py} short-video-studio/scripts/check_and_setup.py --install-sampler",
            "fallback": "100% 离线使用物理建模乐器（pluck.py + sfx.py），零外部采样依赖",
        },
        "numba": {
            "available": numba_ok,
            "fallback": "未装 numba 时自动走纯 NumPy 物理波形内核，零报错",
        },
    }


def _find_style_entry(
    slug: str,
    my_styles_override: Optional[Union[str, Path]] = None,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """按 slug / 编号 / 别名 / 内置合成器名查找风格条目；同时返回自定义风格目录（若来自 my-styles）。"""
    key = str(slug or "").strip()
    if not key:
        raise KeyError("风格标识 slug 不能为空")
    low = key.lower()

    # 若直接传入 6 套内置合成器 ID，自动解析到对应旗舰风格
    if low in COMPOSITOR_PROFILES:
        low = str(COMPOSITOR_PROFILES[low]["flagship_slug"])

    # 先查用户自建风格（支持覆盖同名或扩展新风格）
    for custom in _load_my_styles(my_styles_override=my_styles_override):
        if str(custom.get("slug") or "").lower() == low or str(custom.get("cn") or "").lower() == low:
            sdir = Path(custom["_style_dir"])
            clean = {k: v for k, v in custom.items() if not k.startswith("_")}
            return clean, sdir

    catalog = load_styles_index()
    styles = catalog.get("styles") or []
    for item in styles:
        if str(item.get("slug") or "").lower() == low:
            return {**item, "source": "catalog"}, None
    # 次级匹配：数字编号（如 "21" / "021"）或中英文名/别名
    num_key = low.lstrip("0") or "0"
    for item in styles:
        item_num = str(item.get("num") or "").lstrip("0") or "0"
        if low.isdigit() and item_num == num_key:
            return {**item, "source": "catalog"}, None
        if str(item.get("cn") or "").lower() == low or str(item.get("en") or "").lower() == low:
            return {**item, "source": "catalog"}, None
        for alias in item.get("aka") or ():
            if str(alias).lower() == low:
                return {**item, "source": "catalog"}, None

    raise KeyError(f"未找到风格契约: {slug!r}（可运行 --list 或 --search 查看全部 99 套美学风格）")


def resolve_style_contract(
    slug: str,
    home_override: Optional[Union[str, Path]] = None,
    my_styles_override: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    解析任意风格的完整运行契约（无论本机是否装有 BYOL 外部库，永不因缺库报错）。

    返回字段：
      slug, cn, en, surface_tone, builtin_compositor, engine_tier,
      byol_available, byol_style_md_path, cadence_fps, sound_family, fallback_notice
    """
    entry, custom_dir = _find_style_entry(slug, my_styles_override=my_styles_override)
    resolved_slug = str(entry["slug"])
    comp_id = str(entry["builtin_compositor"])
    if comp_id not in COMPOSITOR_PROFILES:
        comp_id = "archive_lighttable"
    profile = COMPOSITOR_PROFILES[comp_id]

    surface_tone = str(entry.get("surface_tone") or profile["surface_tone"])
    if surface_tone not in ("dark", "light", "paper"):
        surface_tone = str(profile["surface_tone"])
    engine_tier = str(entry.get("engine_tier") or "byol_2d_webgl")
    cadence_fps = int(profile["cadence_fps"])
    sound_family = str(profile["sound_family"])

    # 动态检测本地真实存在的 STYLE.md（绝不内嵌/拷贝其内容）
    md_path: Optional[Path] = None
    if custom_dir is not None and (custom_dir / "STYLE.md").is_file():
        md_path = (custom_dir / "STYLE.md").resolve()
    else:
        byol_root = _resolve_byol_root_candidate(home_override)
        cand_md = byol_root / "styles" / resolved_slug / "STYLE.md"
        if cand_md.is_file():
            md_path = cand_md.resolve()

    byol_available = md_path is not None
    tier2 = get_tier2_status(home_override=home_override)

    notices: List[str] = []
    if not byol_available:
        notices.append(
            f"本机未检测到外部扩展风格文档，已自动采用仓内「{profile['label_cn']}」"
            f"（{comp_id}）物理材质引擎离线渲染，不影响正常出片。"
        )
    if engine_tier == "tier2_3d" and not tier2["three"]["available"]:
        notices.append(
            "当前风格偏向立体 3D 表现，本机尚未安装可选 3D 组件（three），"
            "已先用仓内 2D/WebGL2 物理材质平滑呈现；如需 3D 可运行 --install-3d。"
        )
    elif engine_tier == "tier2_image":
        notices.append(
            "当前风格偏重多图绘本/漫画分镜，无外部生图工具时将自动由仓内矢量与物理材质合成呈现。"
        )

    fallback_notice: Optional[str] = " ".join(notices) if notices else None

    return {
        "slug": resolved_slug,
        "num": str(entry.get("num") or ""),
        "cn": str(entry.get("cn") or resolved_slug),
        "en": str(entry.get("en") or resolved_slug),
        "category_cn": str(entry.get("category_cn") or ""),
        "category_en": str(entry.get("category_en") or ""),
        "source": str(entry.get("source") or "catalog"),
        "surface_tone": surface_tone,
        "builtin_compositor": comp_id,
        "compositor_label_cn": str(profile["label_cn"]),
        "engine_tier": engine_tier,
        "byol_available": byol_available,
        "byol_style_md_path": str(md_path) if md_path is not None else None,
        "cadence_fps": cadence_fps,
        "sound_family": sound_family,
        "fallback_notice": fallback_notice,
    }


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="99 套美学离线索引与 BYOL 动态发现桥接器"
    )
    mode = parser.add_mutually_exclusive_group(required=False)
    mode.add_argument("--list", action="store_true", help="列出美学风格目录")
    mode.add_argument("--search", default=None, metavar="QUERY", help="按关键词检索风格")
    mode.add_argument("--recommend", action="store_true", help="按话题与语气推荐差异化风格")
    mode.add_argument("--resolve", default=None, metavar="SLUG", help="解析指定风格的完整渲染与声音契约")
    mode.add_argument("--status", action="store_true", help="检查离线索引、BYOL 外部库与 Tier 2 扩展状态")

    parser.add_argument("--tier", default=None, help="按 engine_tier 过滤（builtin_2d_webgl / byol_2d_webgl / tier2_3d / tier2_image）")
    parser.add_argument("--surface-tone", default=None, choices=("dark", "light", "paper"), help="按底色基调过滤")
    parser.add_argument("--no-my-styles", action="store_true", help="列表/检索时不包含用户自建风格目录")
    parser.add_argument("--topic", default="", help="推荐时的视频主题关键词")
    parser.add_argument("--tone", default="", help="推荐时的语气/氛围关键词")
    parser.add_argument("--limit", type=int, default=10, help="返回条目上限（--recommend 默认 4）")
    parser.add_argument("--home", default=None, help="覆盖 BYOL 外部风格库根目录")
    parser.add_argument("--my-styles", default=None, help="覆盖用户自建风格目录")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出标准 JSON")
    return parser


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    if args.resolve is not None:
        try:
            contract = resolve_style_contract(
                args.resolve,
                home_override=args.home,
                my_styles_override=args.my_styles,
            )
        except KeyError as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            _print_json(contract)
        else:
            print(f"风格契约 : {contract['cn']} ({contract['slug']} / {contract['en']})")
            print(f"内置材质 : {contract['compositor_label_cn']} ({contract['builtin_compositor']})")
            print(f"底色基调 : {contract['surface_tone']} | 节律: {contract['cadence_fps']}fps | 音景: {contract['sound_family']}")
            print(f"引擎层级 : {contract['engine_tier']}")
            print(f"BYOL 文档: {'已就绪 -> ' + str(contract['byol_style_md_path']) if contract['byol_available'] else '未安装（离线仓内合成器兜底）'}")
            if contract["fallback_notice"]:
                print(f"温和提示 : {contract['fallback_notice']}")
        return 0

    if args.search is not None:
        results = search_styles(
            args.search,
            surface_tone=args.surface_tone,
            tier=args.tier,
            limit=args.limit,
            include_my_styles=not args.no_my_styles,
            my_styles_override=args.my_styles,
        )
        if args.as_json:
            _print_json({"query": args.search, "count": len(results), "styles": results})
        else:
            print(f"检索 {args.search!r} 命中 {len(results)} 款风格：")
            for s in results:
                print(f"  [{s['num']}] {s['slug']:24} {s['cn']:12} ({s['engine_tier']} / {s['surface_tone']} -> {s['builtin_compositor']})")
        return 0

    if args.recommend:
        rec_limit = args.limit if "--limit" in (argv if argv is not None else sys.argv[1:]) else 4
        recs = recommend_styles(
            topic=args.topic,
            tone=args.tone,
            surface_tone=args.surface_tone,
            limit=rec_limit,
        )
        if args.as_json:
            _print_json({"topic": args.topic, "tone": args.tone, "count": len(recs), "recommendations": recs})
        else:
            print(f"为你挑选了 {len(recs)} 款差异化视觉风格：")
            for idx, r in enumerate(recs, 1):
                print(f"  {idx}. {r['cn']} ({r['slug']}) [{r['surface_tone']}, {r['cadence_fps']}fps] — {r['reason_cn']}")
        return 0

    if args.list:
        items = list_styles(
            tier=args.tier,
            surface_tone=args.surface_tone,
            include_my_styles=not args.no_my_styles,
            my_styles_override=args.my_styles,
        )
        if args.as_json:
            _print_json({"count": len(items), "styles": items})
        else:
            print(f"共 {len(items)} 款风格：")
            for s in items:
                print(f"  [{s['num']}] {s['slug']:24} {s['cn']:12} | {s['engine_tier']:16} | {s['surface_tone']:5} | {s['builtin_compositor']}")
        return 0

    # 默认行为或 --status：汇报完整状态
    catalog = load_styles_index()
    byol = detect_byol_library(home_override=args.home, my_styles_override=args.my_styles)
    tier2 = get_tier2_status(home_override=args.home)
    payload = {
        "catalog": {
            "schema_version": catalog.get("schema_version"),
            "total_styles": catalog.get("total_styles"),
            "builtin_compositors": catalog.get("builtin_compositors"),
        },
        "byol": byol,
        "tier2": tier2,
    }
    if args.as_json:
        _print_json(payload)
    else:
        print("=== 美学引擎与 BYOL 桥接状态 ===")
        print(f"离线索引   : {catalog.get('total_styles')} 套美学契约 / {len(catalog.get('builtin_compositors') or [])} 套内置物理材质合成器")
        print(f"BYOL 外部库: {'已连接 (' + str(byol['style_md_count']) + ' 份本地风格文档)' if byol['available'] else '未安装（全部 99 套均已映射仓内物理材质离线兜底）'}")
        print(f"自建风格   : {byol['my_styles_count']} 套" + (f" ({byol['my_styles_dir']})" if byol["my_styles_dir"] else ""))
        print(f"Tier2 3D   : {'已就绪' if tier2['three']['available'] else '未安装（可选：' + tier2['three']['install_cmd'] + '）'}")
        print(f"Tier2 采样 : {'已就绪' if tier2['sampler']['available'] else '未安装（离线物理建模乐器已可用；可选：' + tier2['sampler']['install_cmd'] + '）'}")
        print(f"Numba 加速 : {'已就绪' if tier2['numba']['available'] else '未安装（自动纯 NumPy 物理波形内核，零报错）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
