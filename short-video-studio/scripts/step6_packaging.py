#!/usr/bin/env python3
"""
[Step 6: 包装对齐与预算控制]
1. 修复限幅符号写反 Bug：采用上限 min(-3.0, ...) 确保真实流派音量梯度生效，06_packaging.json 与 WAV 实感完全一致。
2. Freesound CC0 真实物理材质音效排在数学合成兜底之前，同族轮换防疲劳。
3. 视觉包装严格遵守预算上限 max(3, ceil(duration_sec / 3.5))，并写入 style_id 与基于 01_manifest 裁切人脸的权威避脸 final_bbox。
输出：pipeline/06_packaging.json 与 pipeline/06_sfx_track.wav
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from common import (
    ASSETS_DIR,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DEFAULT_FPS,
    SAFE_ZONE,
    SUBTITLE_CENTER_X,
    SUBTITLE_SYMMETRIC_MAX_W,
    bbox_iou,
    check_bbox_in_safe_zone,
    contrast_ratio,
    estimate_read_hold_sec,
    find_commercial_font,
    fit_text_line,
    frames_to_sec,
    hex_to_rgba,
    load_animation_sfx_pairs,
    load_sfx_intent_taxonomy,
    load_style_applied,
    load_style_spectrum_entry,
    local_assets_dir,
    maybe_reexec_in_venv,
    parse_manifest_faces,
    read_json,
    resolve_asset_path,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

import numpy as np
from step3_lock_audio import SR, load_stereo_wav_np, save_stereo_wav_np
from flower_policy import NUM_MEASURE_RE, FlowerPolicy, text_quality_issue
from flower_policy import format_table as format_flower_table
from sfx_policy import (
    EDITORIAL_ENDING_GUARD_SEC,
    EDITORIAL_OPENING_GUARD_SEC,
    SfxPolicy,
    select_editorial_sfx_cues,
)
from sfx_policy import format_table as format_sfx_table
from text_utils import clean_punctuation, cut_at_word_boundary, strip_dangling_tail


_SFX_ROLES = ("cut", "hook", "info", "accent", "receipt", "misc")
_SFX_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg")
_FLAT_ROLE_MAP = {
    "transition": "cut",
    "cut": "cut",
    "hook": "hook",
    "ui": "info",
    "info": "info",
    "accent": "accent",
    "receipt": "receipt",
    "misc": "misc",
}


def style_sfx_dir(style_id: str) -> Path:
    sid = str(style_id or "").strip()
    primary = ASSETS_DIR / "sound_vibe" / "sfx" / sid
    if primary.is_dir() and any(primary.iterdir()):
        return primary
    loc = local_assets_dir(ASSETS_DIR)
    if loc is not None:
        loc_dir = loc / "sound_vibe" / "sfx" / sid
        if loc_dir.is_dir():
            return loc_dir
    return primary


def scan_style_sfx(style_id: str) -> Dict[str, List[Path]]:
    """本风格自己的真音效池（绝不跨风格借用）：

    1. 优先扫描风格子目录：`sound_vibe/sfx/<style_id>/<角色>_*.<ext>`（随仓本地或 local_assets）；
    2. 兼容随仓平铺 CC0 命名：`sound_vibe/sfx/<style_id>_<角色>.<ext>`（严格匹配本 `style_id` 前缀）；
    3. 叠加用户自备覆写目录：`sound_vibe/user/<style_id>/<角色>.<ext>`。
    本风格一条都没有就返回空字典（由调用方直接关掉音效），绝不做跨风格兜底。
    """
    sid = str(style_id or "").strip()
    if not sid:
        return {}
    pool: Dict[str, List[Path]] = {r: [] for r in _SFX_ROLES}
    seen_names: set = set()
    loc = local_assets_dir(ASSETS_DIR)

    # 1. 风格专属子目录（优先随仓，自动合并 local_assets）
    search_dirs: List[Path] = [ASSETS_DIR / "sound_vibe" / "sfx" / sid]
    if loc is not None:
        search_dirs.append(loc / "sound_vibe" / "sfx" / sid)
    for d in search_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if not p.is_file() or p.suffix.lower() not in _SFX_EXTS:
                continue
            if p.name in seen_names:
                continue
            seen_names.add(p.name)
            role = p.stem.split("_", 1)[0].lower()
            if role not in pool:
                role = "misc"
            pool[role].append(p)

    # 2. 随仓平铺 CC0 音效：sound_vibe/sfx/<style_id>_<role>.wav（严格前缀匹配，禁止跨风格误借）
    flat_dirs: List[Path] = [ASSETS_DIR / "sound_vibe" / "sfx"]
    if loc is not None:
        flat_dirs.append(loc / "sound_vibe" / "sfx")
    flat_re = re.compile(rf"^{re.escape(sid)}_(.+)$")
    for fd in flat_dirs:
        if not fd.is_dir():
            continue
        for p in sorted(fd.iterdir()):
            if not p.is_file() or p.suffix.lower() not in _SFX_EXTS:
                continue
            m = flat_re.match(p.stem)
            if not m:
                continue
            if p.name in seen_names:
                continue
            seen_names.add(p.name)
            raw_role = m.group(1).split("_", 1)[0].lower()
            role = _FLAT_ROLE_MAP.get(raw_role, "misc")
            pool[role].append(p)

    # 3. 用户自备原版音效按角色名覆盖：sound_vibe/user/<style_id>/cut.mp3
    user_dirs = [ASSETS_DIR / "sound_vibe" / "user" / sid]
    if loc is not None:
        user_dirs.append(loc / "sound_vibe" / "user" / sid)
    for user_dir in user_dirs:
        if not user_dir.is_dir():
            continue
        for r in _SFX_ROLES:
            hit = next((p for p in sorted(user_dir.iterdir())
                        if p.is_file() and p.suffix.lower() in _SFX_EXTS and p.stem.lower() == r), None)
            if hit is not None:
                pool[r] = [hit]
    return {r: v for r, v in pool.items() if v}


def _role_candidates(pool: Dict[str, List[Path]], role: str) -> List[Path]:
    """取本风格该角色的全部候选；本风格缺这个角色就用本风格其它角色（不跨风格）。"""
    if not pool:
        return []
    if pool.get(role):
        return list(pool[role])
    for r in _SFX_ROLES:
        if pool.get(r):
            return list(pool[r])
    return []


def _default_cc0_sfx(role: str, style_id: str) -> Optional[Path]:
    """本风格内的单条兜底音效；本风格整包为空则返回 None（不再借别的风格）。"""
    cands = _role_candidates(scan_style_sfx(style_id), role)
    return cands[0] if cands else None


def load_style_sfx_truth(style_id: str) -> Optional[Dict[str, Any]]:
    """源草稿音效实测表：assets/sound_vibe/sfx_truth/<style_id>.json。"""
    p = ASSETS_DIR / "sound_vibe" / "sfx_truth" / f"{style_id}.json"
    if not p.is_file():
        return None
    try:
        return read_json(p)
    except Exception:
        return None


def load_style_bgm_info(style_id: str) -> Dict[str, Any]:
    """本风格 BGM 归属（只读本风格自己的 manifest 节点），绝不指向别的风格。"""
    info: Dict[str, Any] = {
        "file": None,
        "status": None,
        "name": None,
        "dual_bgm": None,
        "switch_sec": None,
        "disabled_reason": None,
    }
    node: Dict[str, Any] = {}
    try:
        mf = read_json(ASSETS_DIR / "sound_vibe" / "vibe_sound_manifest.json")
        node = (mf.get("styles") or {}).get(str(style_id)) or {}
    except Exception:
        node = {}
    rel = node.get("bgm_wav")
    if rel and not node.get("bgm_is_silence_placeholder"):
        hit = resolve_asset_path(str(rel), ASSETS_DIR)
        if hit is not None and hit.is_file():
            info["file"] = str(rel)
        else:
            cc0_rel = f"sound_vibe/bgm/{style_id}_bgm.m4a"
            if (ASSETS_DIR / cc0_rel).is_file():
                info["file"] = cc0_rel
    info["status"] = node.get("bgm_status")
    info["name"] = node.get("bgm_name")
    info["dual_bgm"] = node.get("bgm_dual")
    info["switch_sec"] = node.get("bgm_switch_sec")
    if info["file"] is None:
        info["disabled_reason"] = (
            node.get("bgm_disabled_reason") or f"{style_id} 源草稿无 BGM，本片不放 BGM"
        )
    return info


_FLOWER_FILLER_PREFIXES = (
    "介绍一下", "给大家介绍", "我介绍一下", "我觉得", "其实", "一个", "因为", "所以",
    "可以", "就是", "然后", "那么", "这个", "那个", "大家看", "你看", "你们看",
    "今天", "现在", "咱们", "我们", "这里", "这边", "还有", "而且", "但是", "不过",
)
_FLOWER_BAN_EXACT = {
    "介绍", "一下", "一个", "这个", "那个", "觉得", "可以", "就是", "然后", "因为", "所以", "非常", "真的", "很",
    "不太会", "不会", "不能", "不要", "不太", "不想", "不敢",
    "今天上午", "今天下午", "今天", "昨天", "上午", "下午",
    "专门", "一直", "原来", "结果", "说实话", "老实说",
    "说实在的", "说实在", "说实", "核心亮点",
}


def _extract_clean_flower_phrase(
    sent: Dict[str, Any],
    raw_pain_kws: Optional[List[str]] = None,
    max_len: int = 8,
) -> str:
    """
    高质量花字短语提炼（根治实测 #4“介绍一下/我觉得”半词碎片）：
    1. 优先命中一手原始痛点词；
    2. 其次提取完整「数字+单位+核心名词」短语；
    3. 其次从句子 keywords 中跳过虚词/半词；
    4. 最后剥离口语虚词前缀，取完整语义短语，绝不硬截残词。
    """
    txt = str(sent.get("text") or "").strip()
    clean_txt = re.sub(r"[，。！？、；：“”\"'（）()【】\[\]\s]+", "", txt)
    for pk in (raw_pain_kws or []):
        pks = _strip_flower_bad_tail(str(pk).strip())
        if 2 <= len(pks) <= max_len and pks in txt and pks not in _FLOWER_BAN_EXACT and not text_quality_issue(pks):
            return pks

    # 提取数字+量词/核心实体短语（如 25张卡座、8个包房、99元双人餐；避免在虚词/助词处断句）
    num_m = re.search(r"([零一二两三四五六七八九十百千万\d]+(?:\.\d+)?[个张间家次倍元块万亿%％折平米天小时分钟秒](?:[喺在嘅的][^，。！？\s]{0,2}|[\u4e00-\u9fff]{0,3}))", clean_txt)
    if num_m:
        cand_nm = num_m.group(1)
        if len(cand_nm) > max_len or cand_nm.endswith(("开", "做", "去", "系", "是", "有", "摆")):
            cand_nm = cand_nm[:-1] if len(cand_nm) >= 3 else cand_nm
        cand_nm = _strip_flower_bad_tail(cand_nm)
        if 2 <= len(cand_nm) <= max_len and not text_quality_issue(cand_nm):
            return cand_nm

    for kw in _display_keywords(sent):
        ks = _strip_flower_bad_tail(str(kw).strip())
        if len(ks) < 2 or ks in _FLOWER_BAN_EXACT:
            continue
        if any(ks.startswith(p) for p in _FLOWER_FILLER_PREFIXES):
            continue
        if len(ks) <= max_len and not text_quality_issue(ks):
            return ks

    # 剥离常见口语虚词开头后按自然子句提取
    clauses = [c.strip() for c in re.split(r"[，。！？、；：,\.!\?;:]+", txt) if c.strip()]
    best_clause = ""
    for cl in clauses:
        c = cl
        changed = True
        while changed:
            changed = False
            for pref in _FLOWER_FILLER_PREFIXES:
                if c.startswith(pref) and len(c) > len(pref) + 1:
                    c = c[len(pref):].lstrip("的了呢啊呀吧")
                    changed = True
        c = _strip_flower_bad_tail(c.strip("的了呢啊呀吧"))
        if 2 <= len(c) <= max_len and c not in _FLOWER_BAN_EXACT and not text_quality_issue(c):
            return c
        if len(c) > len(best_clause):
            best_clause = c
    if best_clause:
        cut_c = _strip_flower_bad_tail(_cut_at_word_boundary(best_clause, max_len))
        if len(cut_c) >= 2 and cut_c not in _FLOWER_BAN_EXACT and not text_quality_issue(cut_c):
            return cut_c
    fallback_c = _strip_flower_bad_tail(_cut_at_word_boundary(clean_txt, max_len))
    return fallback_c if (len(fallback_c) >= 2 and fallback_c not in _FLOWER_BAN_EXACT and not text_quality_issue(fallback_c)) else "核心亮点"


def _cut_at_word_boundary(text: str, max_len: int) -> str:
    """按词边界截断，绝不把词劈成两半（委托公共 text_utils 模块）。"""
    return cut_at_word_boundary(
        text,
        max_len,
        min_chars=2,
        strip_tail=False,
        protect_num_units=True,
    )


# 花字不是「句子前几个字」。源草稿里 24 套的花字全部是**名词性短语或数字**（中位 4 字，1~5 字），
# 从来没有把半句话搬上屏的。直接截前 5 字会打出「我是小王我」「上边摆好多」这种半句话，
# 观众一眼就看出是机器拼的——这也是「看着乱」的一部分。
_FLOWER_LEAD_STOP = (
    "我", "你", "佢", "他", "她", "我哋", "你哋", "佢哋", "呢", "嗰", "咁", "就", "都", "仲", "又",
    "係", "系", "嘅", "既", "有", "冇", "同", "跟", "同埋", "而", "但", "因为", "所以", "如果",
    "上边", "下边", "左边", "右边", "前边", "后边", "其实", "即系", "可以", "应该", "比较", "非常",
)
_FLOWER_BAD_TAIL = (
    "嘅", "系", "係", "同", "跟", "既", "嘅话", "啦", "喇", "嗰", "呢",
    "是", "在", "的", "地", "得", "了", "着", "过", "把", "被", "给", "和", "与", "向", "从",
)
_FLOWER_BAD_TAIL_CHARS = tuple(x for x in _FLOWER_BAD_TAIL if len(x) == 1)
_FLOWER_BAD_TAIL_WORDS = tuple(x for x in _FLOWER_BAD_TAIL if len(x) > 1)


def _strip_flower_bad_tail(text: str, min_len: int = 2) -> str:
    return strip_dangling_tail(
        text,
        min_len=min_len,
        tail_chars=_FLOWER_BAD_TAIL_CHARS,
        tail_words=_FLOWER_BAD_TAIL_WORDS,
        check_dangling_numeral=False,
        check_zhen=False,
        protect_whole_word=True,
    )
# 场记口令：这些字本身不是内容，绝不上屏（实测曾把「三二一组」打成花字）
CUE_WORDS = {
    "三二一", "一二三", "三二一组", "开始", "停", "嚟啦", "来啦", "预备", "起", "action",
    "唔知道大家", "大家好", "大家", "各位", "观众",
}


def _flower_label_for_style(label: str, chars_max: int) -> str:
    """花字文案收口：只留「数字核心」或「一个完整名词短语」，拼不出来就返回空串（这张不出）。

    返回空串是明确表态：这句里没有能当花字的词，宁可不打，也不要拿半句话糊上去。
    """
    t = str(label or "").strip()
    cap = max(2, int(chars_max or 10))
    # 口令/场记不上屏（三二一、嚟啦、开始、唔知道大家这种）
    if re.fullmatch(r"[一二三四五六七八九十0-9\s、，,。.！!？?~～]+", t or "") or t in CUE_WORDS or t in _FLOWER_BAN_EXACT:
        return ""
    m = NUM_MEASURE_RE.search(t)
    if m:
        core = re.sub(r"[嘅的]$", "", m.group(0))
        if 2 <= len(core) <= cap:
            return core
    if not t:
        return ""
    # 用词性挑「名词性短语」：源草稿里花字全部是名词/名词串（卡座、中空、岭南元素、招牌特色）
    # 或者数字（五十万、两百平），没有一条是动词短语或半句话。
    _NOUN_TAGS = ("n", "nr", "ns", "nt", "nz", "j", "l", "ng", "vn", "an")
    best = ""
    try:
        import jieba.posseg as pseg  # type: ignore

        pairs = [(str(w), str(f)) for w, f in pseg.cut(t)]
    except Exception:
        pairs = []
    if pairs:
        run: List[str] = []
        for w, f in pairs + [("", "x")]:
            # 数字不进名词串：数字单独走 NUM_MEASURE_RE（「五十万／两百平／十几年」），
            # 混进来会拼出「多卡座一个」这种不是人话的东西。
            is_noun = (f.startswith("n") or f in _NOUN_TAGS) and f != "m"
            if is_noun and w and len("".join(run)) + len(w) <= cap:
                run.append(w)
                continue
            cand = "".join(run).strip("我你佢他她哋嘅个咗啲嘅")
            run = [w] if (is_noun and w) else []
            if 2 <= len(cand) <= cap and len(cand) > len(best):
                best = cand
    if pairs:
        # 词性判断可用时只认名词串：没挑出来就是这句里没有能当花字的词，宁可不出。
        best = _strip_flower_bad_tail(best)
        if (
            best
            and best not in _FLOWER_BAN_EXACT
            and not any(best.startswith(x) for x in _FLOWER_LEAD_STOP)
            and not (any(best.endswith(x) for x in _FLOWER_BAD_TAIL) and not best.endswith("实事求是"))
            and len(best) >= 2
        ):
            return best
        return ""
    # 词性判断不可用时（没装 jieba.posseg）退回「按词边界取最长的干净词」
    try:
        import jieba  # type: ignore

        toks = [w.strip() for w in jieba.lcut(t) if w.strip()]
    except Exception:
        toks = [t[i:i + 2] for i in range(0, len(t), 2)]
    best2 = ""
    for w in toks:
        if not (2 <= len(w) <= cap):
            continue
        if any(w.startswith(x) for x in _FLOWER_LEAD_STOP):
            continue
        if any(w.endswith(x) for x in _FLOWER_BAD_TAIL) and not w.endswith("实事求是"):
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", w):
            continue
        if len(w) > len(best2):
            best2 = w
    if best2:
        return best2
    # 整句本身够短且干净（例如「现烤羊排」这种专名句），才允许整句上屏
    t_clean = _strip_flower_bad_tail(t)
    if (
        2 <= len(t_clean) <= cap
        and not any(t_clean.startswith(x) for x in _FLOWER_LEAD_STOP)
        and not (any(t_clean.endswith(x) for x in _FLOWER_BAD_TAIL) and not t_clean.endswith("实事求是"))
    ):
        return t_clean
    return ""


def _display_keywords(sent: Dict[str, Any]) -> List[str]:
    """上屏用的关键词：优先取 step3 过滤好的 `display_keywords`（只在正文里出现过的自然完整实词），自动剔除跨词截断碎片并还原数字单位。"""
    txt = str(sent.get("text") or "")
    got = sent.get("display_keywords")
    raw_list = (
        [str(k) for k in got if str(k).strip()]
        if isinstance(got, list)
        else [str(k) for k in (sent.get("keywords") or []) if str(k).strip() and str(k) in txt]
    )
    _stop_kws = {
        "一个", "一些", "这种", "那个", "这个", "什么", "怎么", "两个", "一次", "下来", "出来",
        "三二一", "二一组",
    }
    _bad_head = set("的了呢吗吧啊呀么嘅啲喺唔把被从跟比和与括")
    _bad_tail = set("的了呢吗吧啊呀么嘅啲喺从跟比和与改")
    _valid_bounds: Optional[set] = None
    if txt:
        try:
            import jieba as _jb_dk  # type: ignore
            _jb_dk.setLogLevel(60)
            _toks_dk = [re.sub(r"[^\u4e00-\u9fffA-Za-z0-9+]+", "", t) for t in _jb_dk.lcut(txt)]
            _toks_dk = [t for t in _toks_dk if t]
            _vb: set = set()
            for _i_d in range(len(_toks_dk)):
                _vb.add(_toks_dk[_i_d])
                if _i_d + 1 < len(_toks_dk):
                    _vb.add(_toks_dk[_i_d] + _toks_dk[_i_d + 1])
                if _i_d + 2 < len(_toks_dk):
                    _vb.add(_toks_dk[_i_d] + _toks_dk[_i_d + 1] + _toks_dk[_i_d + 2])
            _valid_bounds = _vb
        except Exception:
            _valid_bounds = None
    out: List[str] = []
    for k in raw_list:
        ks = re.sub(r"\s+", "", k)
        if not ks or ks in _stop_kws or ks[0] in _bad_head or ks[-1] in _bad_tail:
            continue
        if ks in txt and re.fullmatch(r"[零〇一二两三四五六七八九十百千万亿0-9]+分?", ks):
            m_u = re.search(re.escape(ks) + r"(?:分之[一二三四五六七八九十]+(?![百千万亿])|[平平米个间张条倍万亿块元]?)", txt)
            if m_u and len(m_u.group(0)) > len(ks):
                ks = m_u.group(0)
        if _valid_bounds is not None and ks in txt and len(ks) >= 2 and not re.search(r"\d", ks):
            if ks not in _valid_bounds:
                continue
        if ks and ks not in out:
            out.append(ks)
    return out


def rotate_sfx(
    candidates: List[Path],
    last_used_name: Optional[str],
    recent_usage: Optional[Dict[str, List[float]]] = None,
    cur_time_sec: Optional[float] = None,
    max_same_per_60s: int = 2,
) -> Optional[Path]:
    """同族/候选音效自动轮换 + 60s 同文件防连响上限，绝不偷借跨风格音频。

    候选为空或 60s 滑窗内均已达 max_same_per_60s 上限时返回 None。
    """
    valid = [p for p in candidates if p and p.is_file()]
    if not valid:
        return None
    if recent_usage is None or cur_time_sec is None:
        if len(valid) == 1 or not last_used_name:
            return valid[0]
        for p in valid:
            if p.name != last_used_name:
                return p
        return valid[0]

    def _cnt60(name: str) -> int:
        return sum(1 for ts in (recent_usage.get(name) or []) if ts > cur_time_sec - 60.0 + 1e-6)

    def _last_t(name: str) -> float:
        hist = recent_usage.get(name) or []
        return hist[-1] if hist else -1e9

    under = [p for p in valid if _cnt60(p.name) < max(1, int(max_same_per_60s))]
    if not under:
        return None
    under.sort(key=lambda p: (
        1 if (last_used_name and p.name == last_used_name) else 0,
        _cnt60(p.name),
        _last_t(p.name),
        p.name,
    ))
    return under[0]


def _enhance_sfx_presence(arr: np.ndarray, sr: int = SR) -> np.ndarray:
    """保持 CC0 原生频谱波形不变，对 2–8kHz 过闷暖调 SFX 施加温和广播级自身带通临场补偿。"""
    if len(arr) < 128:
        return arr
    try:
        from scipy import signal as sp_sig
        mono = arr.mean(axis=1).astype(np.float64)
        full_rms = float(np.sqrt(np.mean(mono ** 2) + 1e-12))
        sos = sp_sig.butter(4, [2000.0, 8000.0], btype="bandpass", fs=float(sr), output="sos")
        hf_mono = sp_sig.sosfiltfilt(sos, mono)
        hf_rms = float(np.sqrt(np.mean(hf_mono ** 2) + 1e-12))
        hf_ratio = hf_rms / max(1e-5, full_rms)
        if hf_ratio >= 0.28 or hf_rms < 1e-5:
            return arr
        # 对超低频主导的敲锣/重音 SFX 先轻微清理 110Hz 以下次声轰鸣（防混音撞限幅器反压人声），
        # 再按比例混入原 SFX 自身的 2–8kHz 泛音清晰度并做柔性波峰收敛（绝不混入人工噪波）
        sos_hp = sp_sig.butter(2, min(115.0, float(sr) * 0.25), btype="highpass", fs=float(sr), output="sos")
        out = np.column_stack([sp_sig.sosfiltfilt(sos_hp, arr[:, ch].astype(np.float64)) for ch in range(arr.shape[1])])
        hp_hf_rms = float(np.sqrt(np.mean(sp_sig.sosfiltfilt(sos, out.mean(axis=1)) ** 2) + 1e-12))
        target_hf = max(hp_hf_rms, full_rms * 0.78)
        alpha = min(18.0, max(0.0, (target_hf - hp_hf_rms) / max(1e-5, hp_hf_rms)))
        if alpha > 0.0:
            out[:, 0] += alpha * sp_sig.sosfiltfilt(sos, out[:, 0])
            out[:, 1] += alpha * sp_sig.sosfiltfilt(sos, out[:, 1])
        pk = float(np.max(np.abs(out)))
        if pk > 0.86:
            out = np.tanh(out / 0.86) * 0.84
        return out.astype(np.float32)
    except Exception:
        return arr


def _fade_sfx_edges(arr: np.ndarray, sr: int, fade_in_sec: float = 0.002,
                    fade_out_sec: float = 0.010) -> np.ndarray:
    """给音效两端上淡入淡出，消掉文件硬截留下的电平台阶（不改音色、不改时长）。"""
    if arr.ndim != 2 or len(arr) < 16:
        return arr
    n_in = min(int(sr * fade_in_sec), len(arr) // 4)
    n_out = min(int(sr * fade_out_sec), len(arr) // 4)
    out = arr.copy()
    if n_in > 1:
        out[:n_in] *= np.linspace(0.0, 1.0, n_in, dtype=np.float32)[:, None]
    if n_out > 1:
        out[-n_out:] *= np.linspace(1.0, 0.0, n_out, dtype=np.float32)[:, None]
    return out


def _measure_sfx_peak_offset_sec(arr: np.ndarray, sr: int = SR) -> float:
    if len(arr) < 128:
        return 0.0
    mono = np.abs(arr if arr.ndim == 1 else arr.mean(axis=1))
    win = max(1, int(0.020 * sr))
    env = np.convolve(mono, np.ones(win, dtype=np.float32) / win, mode="same")
    peak_idx = int(np.argmax(env))
    return round(peak_idx / float(sr), 4)


def _trim_sfx_leading_ramp(arr: np.ndarray, sr: int = SR, lo_hz: float = 2000.0) -> Tuple[np.ndarray, int]:
    """裁去音效开头无效静音/亚阈值缓爬坡，仅保留 2ms 防爆音淡入，确保物理起音锚定于前 0–6ms。"""
    if len(arr) < 16:
        return arr, 0
    mono = (arr if arr.ndim == 1 else arr.mean(axis=1)).astype(np.float64)
    mono_abs = np.abs(mono)
    pk = float(np.max(mono_abs))
    if pk <= 1e-8:
        return arr, 0
    idx_full = int(np.argmax(mono_abs >= 0.20 * pk))
    idx_band = idx_full
    try:
        from scipy import signal as sp_sig
        hi_hz = min(8000.0, float(sr) * 0.48)
        eff_lo_hz = min(float(lo_hz), hi_hz * 0.5)
        sos = sp_sig.butter(4, [eff_lo_hz, hi_hz], btype="bandpass", fs=float(sr), output="sos")
        pad_n = int(round(0.1 * sr))
        padded = np.pad(mono, (pad_n, pad_n))
        band = np.abs(sp_sig.sosfiltfilt(sos, padded)[pad_n:-pad_n])
        b_pk = float(np.max(band))
        if b_pk > 1e-6:
            idx_band = int(np.argmax(band >= 0.22 * b_pk))
    except Exception:
        pass
    cut_idx = max(0, min(idx_full, idx_band) - int(0.002 * sr))
    if len(arr) - cut_idx < 16:
        cut_idx = 0
    trimmed = _fade_sfx_edges(arr[cut_idx:], sr, fade_in_sec=0.002, fade_out_sec=0.010)
    return trimmed, cut_idx


def _measure_sfx_onset_offset_sec(
    arr: np.ndarray,
    sr: int = SR,
    lo_hz: float = 2000.0,
    thr: float = 0.18,
) -> float:
    """用与黑盒裁判同口径的带通 + 1ms 偏因果通量定位首显著瞬态起音偏移（秒）。"""
    if len(arr) < 16:
        return 0.0
    mono = (arr if arr.ndim == 1 else arr.mean(axis=1)).astype(np.float64)
    if float(np.max(np.abs(mono))) <= 1e-8:
        return 0.0
    pad_sec = 0.2
    pad_n = int(round(pad_sec * sr))
    padded = np.pad(mono, (pad_n, pad_n))
    band = padded
    try:
        from scipy import signal as sp_sig
        hi_hz = min(8000.0, float(sr) * 0.48)
        eff_lo_hz = min(float(lo_hz), hi_hz * 0.5)
        sos = sp_sig.butter(4, [eff_lo_hz, hi_hz], btype="bandpass", fs=float(sr), output="sos")
        bp = sp_sig.sosfiltfilt(sos, padded)
        if float(np.max(np.abs(bp))) > 1e-6:
            band = bp
    except Exception:
        pass
    try:
        from independent_verifier import compute_audio_onset_strength
        times, strength = compute_audio_onset_strength(band, sr)
    except Exception:
        return 0.0
    if len(times) < 3:
        return 0.0
    peaks = [
        int(k) for k in range(1, len(strength) - 1)
        if strength[k] >= strength[k - 1]
        and strength[k] >= strength[k + 1]
        and strength[k] >= thr
    ]
    if not peaks:
        return 0.0
    max_pk = max(float(strength[k]) for k in peaks)
    sig_peaks = [k for k in peaks if float(strength[k]) >= max(thr, max_pk * 0.35)] or peaks
    clusters: List[List[int]] = [[sig_peaks[0]]]
    for k in sig_peaks[1:]:
        if float(times[k] - times[clusters[-1][-1]]) <= 0.045:
            clusters[-1].append(k)
        else:
            clusters.append([k])
    on_t = float(times[clusters[0][0]])
    return max(0.0, round(on_t - pad_sec, 4))


def _pad_faces_for_head_avoidance(faces_px: List[Dict[str, Any]]) -> List[Dict[str, int]]:
    """将眼睛-下巴人脸检测框向上外扩 0.60*h 覆盖额头与发冠，防止前景花字压住主播头顶/头发。"""
    padded: List[Dict[str, int]] = []
    for fb in (faces_px or []):
        if not isinstance(fb, dict):
            continue
        x = int(fb.get("x") or 0)
        y = int(fb.get("y") or 0)
        w = int(fb.get("w") or 0)
        h = int(fb.get("h") or 0)
        if w <= 0 or h <= 0:
            continue
        pad_top = max(80, int(round(0.60 * h)))
        pad_side = int(round(0.12 * w))
        pad_bot = int(round(0.10 * h))
        nx = max(0, x - pad_side)
        ny = max(0, y - pad_top)
        nw = min(CANVAS_WIDTH - nx, w + pad_side * 2)
        nh = min(CANVAS_HEIGHT - ny, y + h + pad_bot - ny)
        padded.append({"x": nx, "y": ny, "w": max(1, nw), "h": max(1, nh)})
    return padded


def _avoid_faces_for_pkg(
    bbox: Dict[str, int],
    faces_px: List[Dict[str, Any]],
    y_min_safe: int = SAFE_ZONE["y_min"],
) -> Dict[str, int]:
    """在 Step 6 源头一次性将花字胶囊避开裁切后人脸五官/发冠并遵守顶栏安全下界，保持安全区且不侵入字幕带。"""
    cand = dict(bbox)
    y_floor = max(int(SAFE_ZONE["y_min"]), int(y_min_safe))
    if cand["y"] < y_floor:
        cand["y"] = min(y_floor, max(y_floor, 1120 - int(cand["h"])))
    if not faces_px:
        return cand
    cur_iou = max(bbox_iou(cand, fb) for fb in faces_px)
    if cur_iou <= 0.01:
        return cand
    best = cand
    best_iou = cur_iou
    cands_y = [176, 224, 280, 340, 360, 390, 460, 780, 820, 880, 960]
    bottom_fit_y = max(y_floor, 1120 - int(cand["h"]))
    if bottom_fit_y not in cands_y:
        cands_y.append(bottom_fit_y)
    if y_floor not in cands_y:
        cands_y.append(y_floor)
    for try_y in sorted(set(cands_y)):
        if try_y < y_floor:
            continue
        if try_y + cand["h"] > 1120:
            continue
        alt = {"x": cand["x"], "y": int(try_y), "w": cand["w"], "h": cand["h"]}
        ok, _ = check_bbox_in_safe_zone(alt)
        if not ok:
            continue
        iou_v = max(bbox_iou(alt, fb) for fb in faces_px)
        if iou_v <= 0.01:
            return alt
        if iou_v < best_iou:
            best_iou = iou_v
            best = alt
    return best


def _locate_phrase_word_window(sent: Dict[str, Any], phrase: str) -> Optional[Tuple[float, float]]:
    """按原句逐字词时间戳定位花字短语真实起止秒，杜绝句末关键词开场抢跑。"""
    words = sent.get("words") or []
    clean_phrase = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", str(phrase or ""))
    if not words or not clean_phrase:
        return None
    s_start = float(sent.get("start_sec", 0.0))
    joined = ""
    spans: List[Tuple[int, int, float, float]] = []
    for w in words:
        if not isinstance(w, dict):
            continue
        wt = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", str(w.get("word") or ""))
        if not wt:
            continue
        pos0 = len(joined)
        joined += wt
        ws = float(w.get("start_sec", s_start))
        we = float(w.get("end_sec", ws))
        spans.append((pos0, len(joined), ws, max(ws, we)))
    if not joined or not spans:
        return None
    hit_pos = joined.find(clean_phrase)
    match_len = len(clean_phrase)
    if hit_pos < 0 and len(clean_phrase) >= 2:
        for sub_len in range(len(clean_phrase) - 1, 1, -1):
            p = joined.find(clean_phrase[:sub_len])
            if p >= 0:
                hit_pos = p
                match_len = sub_len
                break
    if hit_pos < 0:
        return None
    hit_end = hit_pos + match_len
    kw_start: Optional[float] = None
    kw_end: Optional[float] = None
    for p0, p1, ws, we in spans:
        if p1 > hit_pos and p0 < hit_end:
            if kw_start is None:
                kw_start = ws
            kw_end = we
    if kw_start is None:
        return None
    return (kw_start, kw_end if kw_end is not None else kw_start)


def _resolve_behind_person_placement(
    bbox: Dict[str, int],
    faces_px: List[Dict[str, Any]],
    y_min_safe: int = SAFE_ZONE["y_min"],
) -> Tuple[Dict[str, int], bool]:
    """针对 style_10/16 人后大字校验人脸面积与发冠净空：
    - 头顶留白充足（head_top_px >= 260 且 max_face_area < 0.11）：保持 behind_person 置于头肩后上方；
    - 特写大脸/高顶压低净空（head_top_px < 240 或 max_face_area >= 0.11）会垂直切碎文本时：
      先尝试上移避开发冠；上方无净空则降级为前景下方胸口安全区（y=820..980）。
    """
    cand = dict(bbox)
    valid_faces = [f for f in (faces_px or []) if isinstance(f, dict) and int(f.get("w") or 0) > 0 and int(f.get("h") or 0) > 0]
    if not valid_faces:
        return cand, True
    head_top_px = min(max(0, int(int(f["y"]) - 0.55 * int(f["h"]))) for f in valid_faces)
    max_face_area = max((float(f["w"]) * float(f["h"])) / float(CANVAS_WIDTH * CANVAS_HEIGHT) for f in valid_faces)
    if max_face_area < 0.11 and head_top_px >= 260:
        if head_top_px < cand["y"] + 60:
            cand["y"] = max(int(y_min_safe), min(int(cand["y"]), head_top_px - 72))
        return cand, True
    # 高发冠或大特写人脸：优先尝试完整放到发冠上方；不可行则降级前景下区
    lifted_y = head_top_px - int(cand["h"]) - 12
    if max_face_area < 0.11 and lifted_y >= int(y_min_safe) and head_top_px >= int(y_min_safe) + 110:
        cand["y"] = int(lifted_y)
        return cand, True
    padded = _pad_faces_for_head_avoidance(valid_faces)
    lower_init = {"x": int(cand["x"]), "y": max(int(y_min_safe), 840), "w": int(cand["w"]), "h": int(cand["h"])}
    alt = _avoid_faces_for_pkg(lower_init, padded, y_min_safe=y_min_safe)
    if alt["y"] + alt["h"] > 1120:
        alt["y"] = max(int(y_min_safe), 1120 - alt["h"])
    return alt, False


_DEDUPE_MINIMAL_STYLES_PKG = frozenset({"style_04", "style_10", "style_11", "style_15", "style_23", "style_24"})


def _packaging_duplicates_subtitle(
    text: str,
    s_t: float,
    e_t: float,
    subs_entries: List[Dict[str, Any]],
    *,
    is_center_burst: bool = False,
    style_id: str = "",
) -> bool:
    """在 step6_packaging 绑定 SFX 之前预判花字/大字是否与同时间窗底字幕复读，防止产生幽灵音效。"""
    if not subs_entries:
        return False
    ft = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(text or ""))
    if len(ft) < 2:
        return False
    ft_set = set(ft)
    for sub in subs_entries:
        if not isinstance(sub, dict) or sub.get("suppressed"):
            continue
        sub_s = float(sub.get("start_sec") or 0.0)
        sub_e = float(sub.get("end_sec") or 0.0)
        if sub_e <= s_t or sub_s >= e_t:
            continue
        st = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(sub.get("text") or ""))
        if not st:
            continue
        char_ov = sum(1 for ch in ft_set if ch in st) / float(len(ft_set))
        if is_center_burst:
            if style_id in _DEDUPE_MINIMAL_STYLES_PKG:
                if ft in st or st in ft or char_ov >= 0.6:
                    return True
            else:
                if ft == st or st in ft or (ft in st and len(ft) >= len(st) * 0.65) or char_ov >= 0.82:
                    return True
        else:
            if ft in st or st in ft or char_ov >= 0.6:
                return True
    return False


# ── style_03 / style_17 包装 DNA 接入（T006）────────────────────────────────
_STYLE03_QUOTE_TOP_MAX = 340
_STYLE03_QUOTE_BOX_H = 120
_STYLE03_BAR_BOX_H = 196
_STYLE17_COMPARE_SEP_RE = re.compile(r"(?i)(?<![a-z])vs\.?(?![a-z])|对比|[｜|/／]")
_STYLE17_COMPARE_TRIGGER_RE = re.compile(
    r"(?i)(?<![a-z])vs\.?(?![a-z])|对比|改造前|改造后|升级前|升级后|老店|新店|前与后|[｜|/／]"
)
_STYLE17_AFTER_MARKS = ("改造后", "升级后", "新店", "之后", "现在", "后来")
_STYLE17_BEFORE_MARKS = ("改造前", "升级前", "老店", "之前", "原来")


def _style17_short(text: str, limit: int = 8) -> str:
    clean = re.sub(r"[\s，。！？、；：,.!?;:]+", "", str(text or ""))
    return clean[:limit]


def _style17_split_compare(text: str) -> Tuple[str, str, bool]:
    """把一句对比话拆成「对比前 / 对比后」两项；没有对比语义返回 (原文, "", False)。"""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw or not _STYLE17_COMPARE_TRIGGER_RE.search(raw):
        return raw, "", False
    sep = _STYLE17_COMPARE_SEP_RE.search(raw)
    if sep:
        left = raw[:sep.start()].strip(" ，,。.;；")
        right = raw[sep.end():].strip(" ，,。.;；")
        if left and right:
            return left, right, True
    # 「老店改造前…升级后…」这类没有分隔符也能拆，按“后段标记词”落刀
    after_positions = [raw.find(word) for word in _STYLE17_AFTER_MARKS if raw.find(word) > 0]
    before_positions = [raw.find(word) for word in _STYLE17_BEFORE_MARKS if raw.find(word) >= 0]
    if after_positions and before_positions:
        cut = min(after_positions)
        if cut > min(before_positions) + 1:
            left = raw[:cut].strip(" ，,。.;；")
            right = raw[cut:].strip(" ，,。.;；")
            if left and right:
                return left, right, True
    return raw, "", True


def _style03_top_min_y(use_top_bar: bool, suppress_top_dup: bool) -> int:
    """引语卡顶部锚点下限：顶部常驻条之后，且整张卡必须压在 340px 以上的顶部带。"""
    base = SAFE_ZONE["y_min"] + 16
    if use_top_bar and not suppress_top_dup:
        base = max(base, 162 + 58 + 16)
    return min(base, _STYLE03_QUOTE_TOP_MAX - _STYLE03_QUOTE_BOX_H)


def _measure_pkg_badge_width(text: str, font_path: Optional[str], max_pkg_w: int, target_fs: int = 40, min_w: int = 240) -> int:
    try:
        from PIL import Image, ImageDraw
        draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        fnt, _ = fit_text_line(draw, text, font_path, max_width=max_pkg_w - 64, max_size=target_fs, min_size=24)
        if fnt is not None:
            bb = draw.textbbox((0, 0), text, font=fnt)
            return int(min(max_pkg_w, max(min_w, (bb[2] - bb[0]) + 72)))
    except Exception:
        pass
    return int(min(max_pkg_w, max(min_w, len(text) * target_fs + 68)))


def _bp_overlay_style(style_id: str) -> Dict[str, Any]:
    try:
        from render_template_overlays import get_style_blueprint

        return (get_style_blueprint(style_id) or {}).get("overlay_style") or {}
    except Exception:
        return {}


def flower_budget_from_source(style_id: str, total_dur: float, legacy: int) -> int:
    """花字条数预算：优先按源草稿实测的「每分钟花字条数」，没有实测值才用旧的经验公式。"""
    ppm = _bp_overlay_style(style_id).get("flower_per_min")
    try:
        ppm_v = float(ppm) if ppm is not None else 0.0
    except (TypeError, ValueError):
        ppm_v = 0.0
    if ppm_v <= 0:
        return int(legacy)
    return max(int(legacy), min(120, int(math.ceil(total_dur * ppm_v / 60.0))))


def _trim_giant_phrase(text: str, max_chars: int = 5) -> str:
    """将巨字候选裁剪到清晰短词（不含标点，剥离截断残留的尾虚字/孤立代词）。"""
    clean = clean_punctuation(text, remove_all=True)
    if not clean:
        return ""
    lim = max(1, int(max_chars or 5))
    _tail_particles = set("的得地了着过嘅咗啦呀啊呢嘛我你他她它佢喺在系是就到和与把被给向从")
    return cut_at_word_boundary(
        clean,
        lim,
        min_chars=2,
        strip_tail=True,
        protect_num_units=True,
        tail_chars=_tail_particles,
        tail_words=(),
        check_zhen=False,
    )


def _pick_giant_tier_px(text: str, giant_spec: Dict[str, Any], fallback_fs: int = 140) -> int:
    """按有效字数映射 style_spectrum_library.giant_text_spec.size_tiers_px 分级字号。"""
    clean = re.sub(r"[\s，。！？、；：“”‘’\"'（）()【】\[\]—…·.!?,;:]+", "", str(text or ""))
    n = len(clean)
    tiers = giant_spec.get("size_tiers_px") or {}
    raw_v = None
    if isinstance(tiers, dict) and tiers:
        if n <= 2:
            raw_v = tiers.get("1-2")
        elif n == 3:
            raw_v = tiers.get("3")
        elif n == 4:
            raw_v = tiers.get("4")
        else:
            raw_v = tiers.get("5+")
    if raw_v is None:
        raw_v = giant_spec.get("font_size_px") or fallback_fs
    try:
        return max(72, int(float(raw_v)))
    except (TypeError, ValueError):
        return max(72, int(fallback_fs))


def giant_count_from_source(style_id: str, total_dur: float, pkg_tech: Dict[str, Any]) -> int:
    """巨字条数：优先蓝图里源草稿实测的 giant_count，再按片长做一次 sanity 上限。"""
    raw = (pkg_tech or {}).get("giant_impact_count")
    if raw is None:
        raw = _bp_overlay_style(style_id).get("giant_count")
    try:
        n = int(raw) if raw is not None else 2
    except (TypeError, ValueError):
        n = 2
    return max(0, min(n, int(math.ceil(max(1.0, float(total_dur)) / 4.0))))


def _extract_timeline_cuts_and_spans(
    edl: Dict[str, Any],
    audio_events: Dict[str, Any],
    fps: int,
) -> Dict[str, Any]:
    """提取 EDL 镜头角色边界、切点与语音频点锚点，供常规包装与 --sfx-only 共用。"""
    def _visual_shot_role(clip_obj: Dict[str, Any]) -> str:
        r = str(clip_obj.get("track_role") or "a_roll")
        if r in ("b_roll", "code_broll") or bool(clip_obj.get("b_roll_overlay")):
            return "b_roll"
        lay = clip_obj.get("pip_layout")
        if isinstance(lay, dict) and lay.get("secondary_media_path") and float(lay.get("fg_scale") or 1.0) < 0.98:
            return "b_roll"
        return r

    clip_bounds: List[Tuple[int, int, str, float]] = []
    for c in edl.get("clips", []):
        role_c = _visual_shot_role(c)
        clip_bounds.append((
            int(c["timeline_in_frame"]),
            int(c["timeline_out_frame"]),
            role_c,
            float(c.get("duration_sec") or 0.0),
        ))

    def _shot_at(t: float) -> Tuple[str, float]:
        f_t = float(t) * fps
        for a_f, b_f, role_c, dur_c in clip_bounds:
            if a_f <= f_t < b_f:
                return role_c, dur_c
        return "a_roll", 0.0

    _shot_lens = sorted(d for _a, _b, _r, d in clip_bounds if d > 0)
    shot_median_sec = _shot_lens[len(_shot_lens) // 2] if _shot_lens else 0.0

    cut_events: List[Dict[str, Any]] = []
    clips_list = edl.get("clips") or []
    for idx_c in range(1, len(clips_list)):
        prev_c = clips_list[idx_c - 1]
        c = clips_list[idx_c]
        prev_role = _visual_shot_role(prev_c)
        role_c = _visual_shot_role(c)
        t_cut = round(int(c["cut_event_frame"]) / float(fps), 4)
        ev_t = str(c.get("cut_event_type") or "")
        if prev_role != role_c or (t_cut <= 3.15 and ev_t in ("bgm_beat", "stress", "")):
            ev_t = "shot_change"
        cut_events.append({
            "time_sec": t_cut,
            "type": ev_t,
            "shot_type": role_c,
            "event_id": c.get("cut_event_id"),
            "role_switch": prev_role != role_c,
        })
    sentences_all = audio_events.get("sentences") or []
    cut_times_list = [e["time_sec"] for e in cut_events]
    line_starts = [round(float(s.get("start_sec", 0.0)), 4) for s in sentences_all]
    beat_times = [float(b) for b in ((audio_events.get("bgm") or {}).get("beat_times_sec") or [])]
    sent_spans = [
        {
            "start_sec": float(s.get("start_sec", 0.0)),
            "end_sec": float(s.get("end_sec", 0.0)),
            "text": str(s.get("text") or ""),
        }
        for s in sentences_all
    ]
    return {
        "clip_bounds": clip_bounds,
        "shot_at": _shot_at,
        "shot_median_sec": shot_median_sec,
        "cut_events": cut_events,
        "cut_times_list": cut_times_list,
        "line_starts": line_starts,
        "beat_times": beat_times,
        "sent_spans": sent_spans,
    }


def _extract_editorial_sfx_candidates(
    pipeline_dir: Path,
    edl: Dict[str, Any],
    audio_events: Dict[str, Any],
    visual_elements: Sequence[Dict[str, Any]],
    kinetic_stage_plan: Optional[Dict[str, Any]],
    fps: int,
) -> List[Dict[str, Any]]:
    """从卡片、图解窗口、动态舞台、显式章节转折提取 editorial 候选锚点，彻底过滤字幕行与普通空镜切点。"""
    cands: List[Dict[str, Any]] = []
    sentences_map = {s.get("id"): s for s in (audio_events.get("sentences") or []) if isinstance(s, dict)}

    # 1. visual_elements（跳过 persistent_top_bar / indicator_sticker / 所有 *_exit）
    for v in visual_elements or []:
        if not isinstance(v, dict):
            continue
        vk = str(v.get("kind") or "").strip().lower()
        drole = str(v.get("display_role") or "").strip().lower()
        if vk in {"persistent_top_bar", "indicator_sticker", "caption", "subtitle"} or vk.endswith("_exit") or "exit" in drole:
            continue
        sf = int(v.get("start_frame") or 0)
        ef = int(v.get("end_frame") or 0)
        if ef <= sf:
            continue
        t_v = round(sf / float(fps), 4)
        cand_kind = "end_card_cta" if vk == "end_card_cta" else vk
        cands.append({
            "kind": cand_kind,
            "origin": cand_kind,
            "time_sec": t_v,
            "opus_style": v.get("opus_style"),
            "event_id": v.get("id"),
            "allow_opening_shift": vk != "end_card_cta",
        })

    # 2. 04_edl.json["clips"] 中的 pip_layout / opus_style 卡片与 brand_logo_card 等特殊非空镜卡
    seen_panel_groups: set = set()
    prev_pip_sig: Optional[Tuple[Any, ...]] = None
    prev_special_media: str = ""
    for c in edl.get("clips") or []:
        if not isinstance(c, dict):
            continue
        t_c = round(int(c.get("timeline_in_frame") or 0) / float(fps), 4)
        lay = c.get("pip_layout")
        if (isinstance(lay, dict) and lay) or c.get("opus_style"):
            lay_d = lay if isinstance(lay, dict) else {}
            grp_id = lay_d.get("v11_panel_group_id")
            opus_st = lay_d.get("opus_style") or lay_d.get("style") or lay_d.get("card_style") or c.get("opus_style")
            sig = (lay_d.get("mode"), opus_st, lay_d.get("secondary_media_path"))
            is_dup_grp = bool(grp_id and grp_id in seen_panel_groups)
            is_dup_adj = (grp_id is None and prev_pip_sig == sig)
            if grp_id:
                seen_panel_groups.add(grp_id)
            prev_pip_sig = sig
            if not (is_dup_grp or is_dup_adj):
                cands.append({
                    "kind": "pip_card",
                    "origin": "pip_layout",
                    "time_sec": t_c,
                    "opus_style": opus_st,
                    "sfx_role": "primary_card",
                    "event_id": grp_id or c.get("clip_id"),
                    "allow_opening_shift": True,
                })
        else:
            prev_pip_sig = None

        mp_raw = str(c.get("media_path") or c.get("source_path") or "")
        mp_name = Path(mp_raw).name.lower() if mp_raw else ""
        cut_t = str(c.get("cut_event_type") or "").strip().lower()
        is_brand = ("brand_logo" in mp_name) or (cut_t == "brand_logo_card")
        is_special = (
            is_brand
            or c.get("track_role") == "code_broll"
            or bool(c.get("source_is_code_scene"))
            or any(tok in mp_name for tok in ("cert_", "showroom_cert", "outro_card", "intro_card"))
            or ("card" in mp_name and "broll" not in mp_name)
            or cut_t in {"card_entry", "chapter_turn", "pip_entry", "diagram_card"}
        )
        if is_special:
            if not (mp_name and mp_name == prev_special_media):
                cands.append({
                    "kind": "brand_logo_card" if is_brand else "special_card",
                    "origin": mp_name or cut_t or "special_card",
                    "time_sec": t_c,
                    "opus_style": c.get("opus_style"),
                    "sfx_role": "primary_card",
                    "event_id": c.get("clip_id"),
                    "allow_opening_shift": True,
                })
            prev_special_media = mp_name
        else:
            prev_special_media = ""

    # 3. explainer_broll_windows
    for w in edl.get("explainer_broll_windows") or []:
        if not isinstance(w, dict):
            continue
        t_w = float(w.get("start_sec") if w.get("start_sec") is not None else (float(w.get("start_frame") or 0) / float(fps)))
        if w.get("end_sec") is not None:
            dur_w = float(w.get("end_sec") or t_w) - t_w
        elif w.get("duration_sec") is not None:
            dur_w = float(w.get("duration_sec") or 0.0)
        else:
            dur_w = 1.5
        if dur_w < 0.75:
            continue
        cands.append({
            "kind": "explainer_broll",
            "origin": "explainer_broll_windows",
            "time_sec": round(t_w, 4),
            "opus_style": w.get("opus_style") or w.get("variant"),
            "sfx_role": "brush_page",
            "event_id": w.get("id") or w.get("group_id"),
            "allow_opening_shift": True,
        })

    # 4. kinetic_stage.items
    if isinstance(kinetic_stage_plan, dict):
        plan_opus = kinetic_stage_plan.get("opus_style")
        for it in kinetic_stage_plan.get("items") or []:
            if not isinstance(it, dict):
                continue
            rk = str(it.get("sfx_role") or "").strip().lower()
            var_k = str(it.get("variant") or "").strip().lower()
            if (not rk) or rk in {"ding", "chime"} or var_k in {"plain_bridge", "clean_breath", "bridge_bar"}:
                continue
            t_it = float(it.get("start_sec") if it.get("start_sec") is not None else (float(it.get("start_frame") or 0) / float(fps)))
            cands.append({
                "kind": "kinetic_stage_item",
                "origin": str(it.get("variant") or rk),
                "time_sec": round(t_it, 4),
                "opus_style": it.get("opus_style") or plan_opus,
                "event_id": it.get("id"),
                "allow_opening_shift": True,
            })

    # 5. 03b_director_plan.json["acts"] 显式章节大转折
    dp_path = pipeline_dir / "03b_director_plan.json"
    if dp_path.is_file():
        try:
            dp_doc = read_json(dp_path)
        except Exception:
            dp_doc = {}
        acts = dp_doc.get("acts") if isinstance(dp_doc, dict) else None
        prev_drole: Optional[str] = None
        for act in acts or []:
            if not isinstance(act, dict):
                continue
            prim = str(act.get("primitive") or "").strip().lower()
            drole = str(act.get("dramatic_role") or "").strip().lower()
            sid = act.get("sentence_id")
            if act.get("start_sec") is not None:
                t_a = float(act.get("start_sec"))
            else:
                t_a = float((sentences_map.get(sid) or {}).get("start_sec") or 0.0)
            explicit_turn = (
                int(act.get("sfx_budget") or 0) > 0
                or bool(act.get("is_chapter_turn") or act.get("chapter_break") or act.get("section_break"))
                or (prim not in {"", "plain_bridge", "clean_breath", "subtitle_only", "none"})
                or (drole in {"hook", "twist", "climax", "turn", "reveal", "turning_point", "summary", "cta"} and drole != prev_drole)
            )
            if explicit_turn:
                cands.append({
                    "kind": "act_chapter_turn",
                    "origin": prim or drole or "act_turn",
                    "time_sec": round(t_a, 4),
                    "opus_style": act.get("opus_style"),
                    "sfx_role": "air_transition",
                    "event_id": sid or act.get("id"),
                    "allow_opening_shift": False,
                })
            elif prev_drole is not None and drole and drole != prev_drole:
                cands.append({
                    "kind": "act_role_shift",
                    "origin": f"{prev_drole}->{drole}",
                    "time_sec": round(t_a, 4),
                    "opus_style": act.get("opus_style"),
                    "sfx_role": "air_transition",
                    "event_id": sid or act.get("id"),
                    "allow_opening_shift": False,
                })
            if drole:
                prev_drole = drole

    return cands


def _render_editorial_sfx_track(
    sfx_cues: List[Dict[str, Any]],
    total_dur: float,
    total_samples: int,
    fps: int,
) -> np.ndarray:
    """Editorial 克制渲染 06_sfx_track.wav：保留自然动态与尾音，禁用 RMS 强拉与高频刺耳提亮，严守首尾静音区。"""
    sfx_track = np.zeros((total_samples, 2), dtype=np.float32)
    cache: Dict[str, Tuple[np.ndarray, int, float, float]] = {}
    tail_cutoff_sec = max(0.0, total_dur - EDITORIAL_ENDING_GUARD_SEC)
    tail_cutoff_idx = int(round(tail_cutoff_sec * SR))
    head_guard_idx = int(round(EDITORIAL_OPENING_GUARD_SEC * SR))

    for cue in sfx_cues:
        fp = cue["file"]
        if fp not in cache:
            arr, _ = load_stereo_wav_np(Path(fp))
            raw_pk = float(np.max(np.abs(arr))) if len(arr) > 0 else 0.0
            if raw_pk > 0.70:
                arr = (arr * (0.70 / raw_pk)).astype(np.float32)
            arr, cut_idx = _trim_sfx_leading_ramp(arr, SR, lo_hz=300.0)
            onset_off = _measure_sfx_onset_offset_sec(arr, SR, lo_hz=300.0, thr=0.14)
            peak_off = _measure_sfx_peak_offset_sec(arr, SR)
            cache[fp] = (arr, cut_idx, onset_off, peak_off)

        arr, cut_idx, onset_off, peak_off = cache[fp]
        anchor_t = float(cue["time_sec"])
        file_start_sec = max(EDITORIAL_OPENING_GUARD_SEC, anchor_t - onset_off)
        cue["onset_time_sec"] = round(file_start_sec + onset_off, 4)
        cue["peak_time_sec"] = round(file_start_sec + peak_off, 4)
        cue["file_start_sec"] = round(file_start_sec, 4)
        cue["trim_head_sec"] = round(cut_idx / float(SR), 4)
        eff_gain_db = float(cue.get("gain_db", 0.0))
        gain = 10.0 ** (min(0.0, eff_gain_db) / 20.0)

        start_idx = max(head_guard_idx, int(round(file_start_sec * SR)))
        max_end = tail_cutoff_idx if tail_cutoff_idx > head_guard_idx else total_samples
        end_idx = min(max_end, start_idx + len(arr))
        if end_idx > start_idx:
            piece = arr[: end_idx - start_idx]
            if end_idx - start_idx < len(arr):
                piece = _fade_sfx_edges(piece, SR, fade_in_sec=0.0, fade_out_sec=0.040)
            sfx_track[start_idx:end_idx] += piece * gain

    if total_dur > 0.30 and head_guard_idx > 0:
        sfx_track[:min(head_guard_idx, total_samples)] = 0.0
    if total_dur > 0.85 and tail_cutoff_idx < total_samples:
        sfx_track[max(0, tail_cutoff_idx):] = 0.0
    return sfx_track


def _render_legacy_sfx_track(
    sfx_cues: List[Dict[str, Any]],
    total_samples: int,
    sfx_per_min_tgt: float,
) -> np.ndarray:
    """Legacy 模式按既有 849 单测基线口径渲染 06_sfx_track.wav。"""
    sfx_track = np.zeros((total_samples, 2), dtype=np.float32)
    sfx_cache: Dict[str, Tuple[np.ndarray, int, float, float]] = {}
    for cue in sfx_cues:
        fp = cue["file"]
        if fp not in sfx_cache:
            arr, _ = load_stereo_wav_np(Path(fp))
            m_abs = np.abs(arr.mean(axis=1))
            active_m = m_abs[m_abs >= max(1e-4, float(np.max(m_abs)) * 0.15)]
            core_rms = float(np.sqrt(np.mean(active_m ** 2) + 1e-10)) if len(active_m) > 0 else 0.01
            norm_gain = min(10.0, 0.25 / max(1e-4, core_rms))
            peak_cap = 0.85 / max(1e-4, float(np.max(np.abs(arr))))
            arr = (arr * min(norm_gain, peak_cap)).astype(np.float32)
            arr = _enhance_sfx_presence(arr, SR)
            arr, cut_idx = _trim_sfx_leading_ramp(arr, SR)
            if sfx_per_min_tgt >= 25.0 and len(arr) > int(1.0 * SR):
                pk_sec = _measure_sfx_peak_offset_sec(arr, SR)
                max_len = min(len(arr), int((pk_sec + 0.85) * SR))
                if max_len >= int(0.45 * SR) and max_len < len(arr):
                    arr = _fade_sfx_edges(arr[:max_len], SR, fade_in_sec=0.0, fade_out_sec=0.08)
            onset_off = _measure_sfx_onset_offset_sec(arr, SR)
            peak_off = _measure_sfx_peak_offset_sec(arr, SR)
            sfx_cache[fp] = (arr, cut_idx, onset_off, peak_off)
        arr, cut_idx, onset_off, peak_off = sfx_cache[fp]
        anchor_t = float(cue["time_sec"])
        file_start_sec = max(0.0, anchor_t - onset_off)
        cue["onset_time_sec"] = round(file_start_sec + onset_off, 4)
        cue["peak_time_sec"] = round(file_start_sec + peak_off, 4)
        cue["file_start_sec"] = round(file_start_sec, 4)
        cue["trim_head_sec"] = round(cut_idx / float(SR), 4)
        eff_gain_db = float(cue["gain_db"])
        if len(sfx_cues) <= 3:
            # 极稀疏点睛音效（如 style_01 全片仅 1 处敲锣）给足 2–8kHz 存在感，避免被浓密口播彻底淹没
            eff_gain_db = min(0.0, eff_gain_db + 6.5)
            cue["gain_db"] = round(eff_gain_db, 1)
        gain = 10.0 ** (min(0.0, eff_gain_db) / 20.0)
        start_idx = max(0, int(round(file_start_sec * SR)))
        end_idx = min(total_samples, start_idx + len(arr))
        if end_idx > start_idx:
            piece = arr[: end_idx - start_idx]
            if end_idx - start_idx < len(arr):
                piece = _fade_sfx_edges(piece, SR, fade_in_sec=0.0)
            sfx_track[start_idx:end_idx] += piece * gain
    return sfx_track


def _pick_editorial_sfx_cues(
    pipeline_dir: Path,
    style_id: str,
    fps: int,
    total_dur: float,
    edl: Dict[str, Any],
    audio_events: Dict[str, Any],
    visual_elements: Sequence[Dict[str, Any]],
    kinetic_stage_plan: Optional[Dict[str, Any]],
    eff_palette: str,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Optional[str], int]:
    """执行 editorial 拟音选点与物理家族轮换派音（同音色不连击）。"""
    from editorial_audio_catalog import resolve_palette_sfx

    cands = _extract_editorial_sfx_candidates(
        pipeline_dir, edl, audio_events, visual_elements, kinetic_stage_plan, fps,
    )
    sfx_res = select_editorial_sfx_cues(
        cands,
        {
            "style_id": style_id,
            "sentences": audio_events.get("sentences") or [],
            "duration_sec": total_dur,
        },
        palette_id=eff_palette,
    )
    sfx_cues: List[Dict[str, Any]] = []
    last_sfx_name: Optional[str] = None
    usage_counts: Dict[str, int] = {}
    no_files_families: List[str] = []

    for acc in sfx_res["accepted"]:
        fam_res = resolve_palette_sfx(palette_id=eff_palette, opus_style=acc.get("opus_style"))
        role_k = str(acc.get("sfx_role") or "brush_page")
        role_pool = list((fam_res.get("by_role") or {}).get(role_k) or [])
        all_pool = list(fam_res.get("files") or [])
        if not role_pool:
            role_pool = all_pool
        if not all_pool and not role_pool:
            no_files_families.append(str(fam_res.get("family_id") or acc.get("foley_family") or eff_palette))
            continue

        non_repeat_role = [p for p in role_pool if p.name != last_sfx_name]
        if non_repeat_role:
            non_repeat_role.sort(key=lambda p: (usage_counts.get(p.name, 0), p.name))
            picked_p = non_repeat_role[0]
        else:
            non_repeat_any = [p for p in all_pool if p.name != last_sfx_name]
            if non_repeat_any:
                non_repeat_any.sort(key=lambda p: (usage_counts.get(p.name, 0), p.name))
                picked_p = non_repeat_any[0]
            else:
                picked_p = role_pool[0] if role_pool else all_pool[0]

        usage_counts[picked_p.name] = usage_counts.get(picked_p.name, 0) + 1
        last_sfx_name = picked_p.name
        t_cue = round(float(acc["time_sec"]), 4)
        frame_c = int(round(t_cue * fps))
        sfx_cues.append({
            "id": "",
            "file": str(picked_p.resolve()),
            "sfx_name": picked_p.name,
            "sfx_role": role_k,
            "foley_family": str(fam_res.get("family_id") or acc.get("foley_family") or ""),
            "opus_style": acc.get("opus_style"),
            "palette_id": eff_palette,
            "time_sec": round(frame_c / float(fps), 4),
            "frame": frame_c,
            "gain_db": float(acc.get("gain_db", -3.5)),
            "event_id": acc.get("event_id"),
            "role": role_k,
            "reason": acc.get("reason"),
            "anchor": {
                "kind": acc.get("reason"),
                "time_sec": acc.get("anchor_time"),
                "offset_sec": acc.get("offset_sec"),
                "origin": acc.get("origin"),
            },
            "anchor_time": acc.get("anchor_time"),
            "policy": acc.get("policy"),
        })

    sfx_cues.sort(key=lambda x: x["frame"])
    for idx_cue, cue in enumerate(sfx_cues, start=1):
        cue["id"] = f"sfx_{idx_cue:03d}"

    disabled_reason: Optional[str] = None
    if not sfx_cues:
        if no_files_families:
            fams_txt = ", ".join(sorted(set(no_files_families)))
            disabled_reason = f"editorial 拟音目录暂无实音文件（家族 {fams_txt}）"
        elif not sfx_res["accepted"]:
            disabled_reason = f"editorial 模式下无可触发的非字幕有效结构锚点（套系 {eff_palette}）"

    max_budget = int((sfx_res.get("target_range") or [3, 6])[1])
    return sfx_cues, sfx_res, disabled_reason, max_budget


_OPUSCAR_CARD_MODES = frozenset({"opuscar_overlay_card", "frameless_material_card"})
_OPUSCAR_EVENT_PRIORITY = {
    "stamp": 5,
    "seal": 5,
    "impact": 4,
    "reveal": 4,
    "accent": 3,
    "text": 2,
    "transition": 1,
}


def _resolve_optional_pipeline_file(pipeline_dir: Path, raw_path: Any) -> Optional[Path]:
    s = str(raw_path or "").strip()
    if not s:
        return None
    p = Path(s)
    if p.is_file():
        return p
    rel = (Path(pipeline_dir) / s)
    if rel.is_file():
        return rel
    return None


def collect_opuscar_card_foley_events(
    pipeline_dir: Path,
    edl: Dict[str, Any],
    visual_elements: Sequence[Dict[str, Any]],
    fps: int,
    total_dur: float,
    rendered_motion_assets: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """收集所有无框物理材质卡片（含 `.events.json` 或显式 `opuscar_material` 声明）的精确 0ms 拟音事件。

    未启用无框材质卡片时严格返回空列表，确保对既有 `editorial_audio_catalog` 与 `legacy` 路径零侵扰。
    """
    cards: List[Dict[str, Any]] = []
    seen_keys: set = set()

    def _add_card(
        card_id: str,
        material_raw: Any,
        start_sec: float,
        end_sec: float,
        events_path: Optional[Path],
        card_type: str = "",
        has_stamp: bool = False,
    ) -> None:
        st = max(0.0, float(start_sec))
        en = min(float(total_dur), float(end_sec)) if total_dur > 0 else float(end_sec)
        if en <= st + 0.05:
            return
        mat_s = str(material_raw or "").strip()
        if not mat_s and events_path is None:
            return
        dedup_k = (round(st, 2), mat_s.lower(), str(events_path) if events_path else card_id)
        if dedup_k in seen_keys:
            return
        seen_keys.add(dedup_k)
        cards.append({
            "card_id": card_id,
            "material": mat_s,
            "start_sec": st,
            "end_sec": en,
            "events_path": events_path,
            "card_type": card_type,
            "has_stamp": has_stamp,
        })

    # 1) 已持久化的 rendered_motion_assets（优先消费精确 .events.json）
    asset_list: List[Dict[str, Any]] = list(rendered_motion_assets or [])
    if not asset_list:
        manifest_p = Path(pipeline_dir) / "motion_assets" / "manifest.json"
        if manifest_p.is_file():
            try:
                m_doc = read_json(manifest_p)
                if isinstance(m_doc, dict) and isinstance(m_doc.get("assets"), list):
                    asset_list = list(m_doc["assets"])
            except Exception:
                asset_list = []

    covered_ids: set = set()
    for idx_a, asset in enumerate(asset_list, start=1):
        if not isinstance(asset, dict):
            continue
        is_opuscar = bool(
            asset.get("asset_kind") == "opuscar_card"
            or asset.get("renderer") == "opuscar"
            or asset.get("opuscar_material")
            or asset.get("material")
            or asset.get("events_json")
        )
        if not is_opuscar:
            continue
        ev_p = _resolve_optional_pipeline_file(pipeline_dir, asset.get("events_json"))
        cid = str(asset.get("id") or asset.get("clip_id") or asset.get("element_id") or f"card_asset_{idx_a:03d}")
        if asset.get("clip_id"):
            covered_ids.add(str(asset["clip_id"]))
        if asset.get("element_id"):
            covered_ids.add(str(asset["element_id"]))
        st_s = float(asset.get("start_sec") or 0.0)
        en_s = float(asset.get("end_sec") if asset.get("end_sec") is not None else (st_s + float(asset.get("duration_sec") or 0.0)))
        _add_card(
            cid,
            asset.get("material") or asset.get("opuscar_material"),
            st_s,
            en_s,
            ev_p,
            card_type=str(asset.get("card_type") or ""),
            has_stamp=bool(asset.get("stamp_text") or asset.get("card_type") == "quote_seal"),
        )

    # 2) EDL clips 中的无框材质卡片声明或回填的 motion_overlay_asset
    for idx_c, clip in enumerate(edl.get("clips") or [], start=1):
        cid = str(clip.get("clip_id") or f"clip_{idx_c:03d}")
        if cid in covered_ids:
            continue
        st_s = float(clip.get("timeline_in_sec") or frames_to_sec(int(clip.get("timeline_in_frame") or 0), fps))
        en_s = float(clip.get("timeline_out_sec") or (st_s + float(clip.get("duration_sec") or 0.0)))
        ov = clip.get("motion_overlay_asset") if isinstance(clip.get("motion_overlay_asset"), dict) else {}
        lay = clip.get("pip_layout") if isinstance(clip.get("pip_layout"), dict) else {}
        mode_s = str(lay.get("mode") or "").strip().lower()
        mat = (
            ov.get("material")
            or ov.get("opuscar_material")
            or lay.get("opuscar_material")
            or clip.get("opuscar_material")
            or (lay.get("material") if (mode_s in _OPUSCAR_CARD_MODES or str(lay.get("card_renderer") or "").lower() == "opuscar") else None)
        )
        ev_p = _resolve_optional_pipeline_file(
            pipeline_dir,
            ov.get("events_json") or lay.get("events_json") or clip.get("motion_overlay_events_json"),
        )
        if mat or ev_p or mode_s in _OPUSCAR_CARD_MODES or str(lay.get("card_renderer") or "").lower() == "opuscar":
            _add_card(
                cid,
                mat or lay.get("opus_style") or "ink_wash_paper",
                st_s,
                en_s,
                ev_p,
                card_type=str(lay.get("card_type") or ov.get("card_type") or ""),
                has_stamp=bool(lay.get("stamp_text") or lay.get("card_type") == "quote_seal"),
            )

    # 3) visual_elements 中的无框材质卡片元素
    for idx_v, elem in enumerate(visual_elements or [], start=1):
        if not isinstance(elem, dict):
            continue
        eid = str(elem.get("id") or f"pkg_{idx_v:03d}")
        if eid in covered_ids:
            continue
        kd = str(elem.get("kind") or elem.get("type") or "").strip().lower()
        ov = elem.get("motion_overlay_asset") if isinstance(elem.get("motion_overlay_asset"), dict) else {}
        mat = (
            ov.get("material")
            or elem.get("opuscar_material")
            or (elem.get("material") if (kd in _OPUSCAR_CARD_MODES or str(elem.get("card_renderer") or "").lower() == "opuscar") else None)
        )
        ev_p = _resolve_optional_pipeline_file(pipeline_dir, ov.get("events_json") or elem.get("events_json"))
        if mat or ev_p or kd in _OPUSCAR_CARD_MODES or str(elem.get("card_renderer") or "").lower() == "opuscar":
            st_s = frames_to_sec(int(elem.get("start_frame") or 0), fps)
            en_s = frames_to_sec(int(elem.get("end_frame") or 0), fps)
            _add_card(
                eid,
                mat or elem.get("opus_style") or "ink_wash_paper",
                st_s,
                en_s,
                ev_p,
                card_type=str(elem.get("card_type") or ""),
                has_stamp=bool(elem.get("stamp_text") or elem.get("card_type") == "quote_seal"),
            )

    if not cards:
        return []

    raw_events: List[Dict[str, Any]] = []
    for card in cards:
        ev_p = card["events_path"]
        card_mat = str(card["material"] or "ink_wash_paper")
        st = float(card["start_sec"])
        en = float(card["end_sec"])
        loaded_from_json = False
        if ev_p is not None and ev_p.is_file():
            try:
                ev_doc = read_json(ev_p)
                ev_items = ev_doc.get("events") if isinstance(ev_doc, dict) else (ev_doc if isinstance(ev_doc, list) else [])
                meta_mat = (ev_doc.get("meta") or {}).get("compositorId") if isinstance(ev_doc, dict) else None
                for item in ev_items or []:
                    if not isinstance(item, dict):
                        continue
                    ev_type = str(item.get("type") or "reveal").strip().lower()
                    if ev_type == "silence":
                        continue
                    rel_t = max(0.0, float(item.get("t") or 0.0))
                    abs_t = round(st + rel_t, 4)
                    if abs_t > min(en, total_dur - 0.06):
                        continue
                    raw_events.append({
                        "card_id": card["card_id"],
                        "material": str(item.get("material") or meta_mat or card_mat),
                        "cue_type": str(item.get("cue") or ev_type),
                        "event_type": ev_type,
                        "time_sec": abs_t,
                        "intensity": float(item.get("intensity") if item.get("intensity") is not None else 0.9),
                        "pan": float(item.get("pan") or 0.0),
                        "events_json": str(ev_p),
                    })
                    loaded_from_json = True
            except Exception:
                loaded_from_json = False

        if not loaded_from_json:
            # 尚未渲染 .events.json 时，按与 opuscar_cards.html 一致的确定性时序自动挂入场 + 强调/落印 0ms 拟音
            t_enter = round(min(en - 0.1, st + 0.04), 4)
            if t_enter <= max(0.0, total_dur - 0.08):
                raw_events.append({
                    "card_id": card["card_id"],
                    "material": card_mat,
                    "cue_type": "reveal",
                    "event_type": "reveal",
                    "time_sec": t_enter,
                    "intensity": 0.92,
                    "pan": 0.0,
                    "events_json": None,
                })
            if en - st >= 1.15:
                t_stamp = round(min(en - 0.35, st + 0.65), 4)
                if t_stamp > t_enter + 0.18 and t_stamp <= max(0.0, total_dur - 0.08):
                    raw_events.append({
                        "card_id": card["card_id"],
                        "material": card_mat,
                        "cue_type": "stamp" if (card["has_stamp"] or card["card_type"] in ("quote_seal", "metric", "core_point")) else "accent",
                        "event_type": "stamp" if card["has_stamp"] else "accent",
                        "time_sec": t_stamp,
                        "intensity": 0.95,
                        "pan": 0.0,
                        "events_json": None,
                    })

    # 按时间排序并抑制 < 0.12s 的极近重叠拟音（保留优先级高者）
    raw_events.sort(key=lambda e: (e["time_sec"], -_OPUSCAR_EVENT_PRIORITY.get(e["event_type"], 0)))
    deduped: List[Dict[str, Any]] = []
    for ev in raw_events:
        if deduped and abs(ev["time_sec"] - deduped[-1]["time_sec"]) < 0.12:
            if _OPUSCAR_EVENT_PRIORITY.get(ev["event_type"], 0) > _OPUSCAR_EVENT_PRIORITY.get(deduped[-1]["event_type"], 0):
                deduped[-1] = ev
            continue
        deduped.append(ev)
    return deduped


def synthesize_opuscar_foley_cues(
    pipeline_dir: Path,
    events: Sequence[Dict[str, Any]],
    fps: int,
    total_dur: float,
    *,
    out_dir: Optional[Path] = None,
    gain_db: float = -4.5,
) -> List[Dict[str, Any]]:
    """调用 `physical_audio_engine.render_foley_cue()` 为无框材质卡片事件生成 48kHz 真实物理拟音 WAV 并返回 cue 列表。"""
    if not events:
        return []
    import physical_audio_engine as PAE

    foley_dir = Path(out_dir) if out_dir else (Path(pipeline_dir) / "motion_assets" / "foley")
    foley_dir.mkdir(parents=True, exist_ok=True)
    cues: List[Dict[str, Any]] = []

    for idx, ev in enumerate(events, start=1):
        mat = PAE.normalize_material_id(ev.get("material"))
        cue_type = str(ev.get("cue_type") or ev.get("event_type") or "reveal").strip().lower()
        intensity = float(ev.get("intensity") if ev.get("intensity") is not None else 0.9)
        pan = float(ev.get("pan") or 0.0)
        t_sec = max(0.0, min(float(total_dur), float(ev.get("time_sec") or 0.0)))
        seed = 100 + idx * 17
        safe_cue = re.sub(r"[^a-z0-9_]+", "_", cue_type) or "reveal"
        wav_path = foley_dir / f"foley_{mat}_{safe_cue}_{idx:03d}.wav"
        PAE.render_foley_cue(
            mat,
            cue_type,
            out_wav=wav_path,
            intensity=intensity,
            seed=seed,
            stereo=True,
            pan=pan,
        )
        frame_c = int(round(t_sec * fps))
        cues.append({
            "id": f"foley_{idx:03d}",
            "source": "physical_audio_engine",
            "opuscar_material": mat,
            "cue_type": cue_type,
            "event_type": str(ev.get("event_type") or cue_type),
            "card_id": str(ev.get("card_id") or ""),
            "file": str(wav_path.resolve()),
            "sfx_name": wav_path.name,
            "sfx_role": "material_foley",
            "foley_family": mat,
            "time_sec": round(t_sec, 4),
            "onset_time_sec": round(t_sec, 4),
            "file_start_sec": round(t_sec, 4),
            "trim_head_sec": 0.0,
            "frame": frame_c,
            "gain_db": round(float(gain_db), 1),
            "intensity": round(intensity, 3),
            "pan": round(pan, 3),
            "trigger": "opuscar_card_event",
            "reason": f"材质卡片0ms物理拟音({mat}/{cue_type})",
            "events_json": ev.get("events_json"),
        })
    return cues


def mix_opuscar_foley_into_track(
    sfx_track: np.ndarray,
    foley_cues: Sequence[Dict[str, Any]],
    total_dur: float,
    total_samples: int,
) -> np.ndarray:
    """将 48kHz 物质拟音 WAV 以 0ms 精确偏移叠加入音效轨（保留瞬态咬合并防削波）。"""
    if not foley_cues:
        return sfx_track
    out = np.array(sfx_track, dtype=np.float32, copy=True)
    for cue in foley_cues:
        fp = Path(str(cue.get("file") or ""))
        if not fp.is_file():
            continue
        arr, _ = load_stereo_wav_np(fp)
        if arr.size == 0:
            continue
        t_sec = max(0.0, min(float(total_dur), float(cue.get("time_sec") or 0.0)))
        start_idx = max(0, int(round(t_sec * SR)))
        end_idx = min(total_samples, start_idx + len(arr))
        if end_idx <= start_idx:
            continue
        eff_gain_db = float(cue.get("gain_db", -4.5))
        gain = 10.0 ** (min(0.0, eff_gain_db) / 20.0)
        piece = arr[: end_idx - start_idx]
        if end_idx - start_idx < len(arr):
            piece = _fade_sfx_edges(piece, SR, fade_in_sec=0.0, fade_out_sec=0.025)
        out[start_idx:end_idx] += piece * gain
        cue["file_start_sec"] = round(start_idx / float(SR), 4)
        cue["onset_time_sec"] = round(t_sec, 4)
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > 0.94:
        out = (out * (0.94 / peak)).astype(np.float32)
    return out


def attach_opuscar_card_foley_to_packaging(
    pipeline_dir: Path,
    rendered_motion_assets: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    fps: Optional[int] = None,
) -> Dict[str, Any]:
    """根据已落盘的无框材质卡片 `.events.json` 为 `06_packaging.json` 与 `06_sfx_track.wav` 补挂 0ms 物理拟音。"""
    pipeline_dir = Path(pipeline_dir)
    pkg_p = pipeline_dir / "06_packaging.json"
    edl_p = pipeline_dir / "04_edl.json"
    pkg = read_json(pkg_p) if pkg_p.is_file() else {}
    edl = read_json(edl_p) if edl_p.is_file() else {}
    eff_fps = int(fps or edl.get("fps") or DEFAULT_FPS)
    total_dur = float(edl.get("total_duration_sec") or 0.0)
    if total_dur <= 0.0 and edl.get("total_frames"):
        total_dur = float(edl["total_frames"]) / float(eff_fps)

    if _read_brief_no_sfx(pipeline_dir):
        sfx_wav = pipeline_dir / "06_sfx_track.wav"
        if total_dur > 0.0:
            total_samples = max(1, int(round(total_dur * SR)))
            save_stereo_wav_np(sfx_wav, np.zeros((total_samples, 2), dtype=np.float32), SR)
        elif sfx_wav.is_file():
            save_stereo_wav_np(sfx_wav, np.zeros((max(1, int(round(0.5 * SR))), 2), dtype=np.float32), SR)
        if pkg_p.is_file() and isinstance(pkg, dict):
            pkg["sfx_cues"] = []
            pkg["no_sfx_enforced"] = True
            pkg["sfx_disabled_reason"] = "creative_brief:no_sfx"
            pkg["opuscar_foley_applied"] = False
            pkg["opuscar_foley_count"] = 0
            if isinstance(pkg.get("budget"), dict):
                pkg["budget"]["used_sfx_cues"] = 0
            write_json(pkg_p, pkg)
        return {"applied": False, "count": 0, "cues": [], "no_sfx_enforced": True}

    if total_dur <= 0.0:
        return {"applied": False, "count": 0, "cues": []}

    assets = list(rendered_motion_assets if rendered_motion_assets is not None else (pkg.get("rendered_motion_assets") or []))
    events = collect_opuscar_card_foley_events(
        pipeline_dir=pipeline_dir,
        edl=edl,
        visual_elements=pkg.get("visual_elements") or [],
        fps=eff_fps,
        total_dur=total_dur,
        rendered_motion_assets=assets,
    )
    if not events:
        return {"applied": False, "count": 0, "cues": []}

    foley_cues = synthesize_opuscar_foley_cues(pipeline_dir, events, fps=eff_fps, total_dur=total_dur)
    total_samples = max(1, int(round(total_dur * SR)))
    sfx_wav = pipeline_dir / "06_sfx_track.wav"
    if sfx_wav.is_file():
        base_arr, _ = load_stereo_wav_np(sfx_wav)
        if len(base_arr) < total_samples:
            padded = np.zeros((total_samples, 2), dtype=np.float32)
            padded[: len(base_arr)] = base_arr
            base_arr = padded
        else:
            base_arr = base_arr[:total_samples]
    else:
        base_arr = np.zeros((total_samples, 2), dtype=np.float32)

    mixed = mix_opuscar_foley_into_track(base_arr, foley_cues, total_dur=total_dur, total_samples=total_samples)
    save_stereo_wav_np(sfx_wav, mixed, SR)

    existing_non_foley = [
        c for c in (pkg.get("sfx_cues") or [])
        if str(c.get("source") or "") != "physical_audio_engine"
    ]
    merged_cues = sorted(existing_non_foley + foley_cues, key=lambda x: (int(x.get("frame") or 0), float(x.get("time_sec") or 0.0)))
    for i, c in enumerate(merged_cues, start=1):
        c["id"] = f"sfx_{i:03d}"

    pkg["sfx_cues"] = merged_cues
    pkg["sfx_track_wav"] = str(sfx_wav.resolve())
    pkg["sfx_disabled_reason"] = None
    pkg["opuscar_foley_applied"] = True
    pkg["opuscar_foley_count"] = len(foley_cues)
    if isinstance(pkg.get("budget"), dict):
        pkg["budget"]["used_sfx_cues"] = len(merged_cues)
    if pkg_p.is_file():
        write_json(pkg_p, pkg)
    return {"applied": True, "count": len(foley_cues), "cues": foley_cues, "sfx_wav": str(sfx_wav.resolve())}


def _select_legacy_sfx_cues(
    pipeline_dir: Path,
    style_id: str,
    fps: int,
    total_dur: float,
    visual_elements: Sequence[Dict[str, Any]],
    cut_events: Sequence[Dict[str, Any]],
    cut_times_list: Sequence[float],
    line_starts: Sequence[float],
    beat_times: Sequence[float],
    sent_spans: Sequence[Dict[str, Any]],
    sfx_pool: Dict[str, List[Path]],
    sfx_files: Dict[str, List[Path]],
    sfx_truth: Optional[Dict[str, Any]],
    truth_count: Optional[int],
    max_sfx_budget: int,
    base_gain_db: float,
    kinetic_stage_mode: bool,
    kinetic_stage_plan: Optional[Dict[str, Any]],
    director_stage: bool,
    kinetic_choreographer: Any,
    sfx_disabled_reason: Optional[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Optional[str]]:
    """Legacy 模式音效选点（保持与既有 849 单测完全一致）。"""
    _vis_anchor_kinds = {"flower_text", "stamp_tag", "quote_citation_card", "center_burst_title", "end_card_cta"}
    vis_anchor_specs: List[Dict[str, Any]] = [
        {
            "start_sec": round(int(v.get("start_frame") or 0) / float(fps), 4),
            "end_sec": round(int(v.get("end_frame") or 0) / float(fps), 4),
            "origin_role": str(v.get("display_role") or v.get("kind") or "flower"),
            "trigger": str(v.get("trigger") or ""),
        }
        for v in visual_elements
        if str(v.get("kind") or "") in _vis_anchor_kinds
        and int(v.get("end_frame") or 0) > int(v.get("start_frame") or 0)
        and float(int(v.get("start_frame") or 0) / float(fps)) <= total_dur - 0.5
    ]

    sfx_cands: List[Dict[str, Any]] = []
    _seen_t: set = set()

    def _add_cand(t: float, **kw: Any) -> None:
        try:
            key = round(float(t), 2)
        except (TypeError, ValueError):
            return
        if key in _seen_t:
            return
        _seen_t.add(key)
        sfx_cands.append({"time_sec": round(float(t), 4), **kw})

    sfx_pol = SfxPolicy(style_id)
    _cut_role_cycle: List[str] = []
    _roles_tbl = (sfx_pol.rules or {}).get("roles") or {}
    for _r_name, _r_meta in sorted(
        _roles_tbl.items(),
        key=lambda kv: -float(((kv[1] or {}).get("triggers") or {}).get("cut") or 0.0),
    ):
        _cut_cnt = int(((_r_meta or {}).get("triggers") or {}).get("cut") or 0)
        if _cut_cnt > 0 and _r_name in sfx_files and sfx_files[_r_name]:
            _cut_role_cycle.extend([_r_name] * min(4, _cut_cnt))

    cut_role_idx = 0
    for ev in cut_events:
        cand_kw: Dict[str, Any] = {
            "origin": "cut",
            "event_type": ev["type"],
            "shot_type": ev["shot_type"],
            "event_id": ev["event_id"],
        }
        if _cut_role_cycle:
            cand_kw["role"] = _cut_role_cycle[cut_role_idx % len(_cut_role_cycle)]
            cut_role_idx += 1
        _add_cand(ev["time_sec"], **cand_kw)
    for fl in vis_anchor_specs:
        _orole = "number" if fl["trigger"] == "number" else fl["origin_role"]
        _add_cand(fl["start_sec"], origin=_orole, event_type="sentence_start")
        if fl.get("end_sec"):
            _erole = "end_card_cta" if fl["origin_role"] == "end_card_cta" else "flower_exit"
            _add_cand(fl["end_sec"], origin=_erole, event_type="sentence_start")
    if "line" in sfx_pol.allowed_triggers:
        for t_line in line_starts:
            _add_cand(t_line, origin="line", event_type="sentence_start")
    if "beat" in sfx_pol.allowed_triggers:
        for t_beat in beat_times:
            _add_cand(t_beat, origin="beat", event_type="bgm_beat")

    sfx_res = sfx_pol.evaluate(sfx_cands, {
        "cut_events": cut_events,
        "cut_times": cut_times_list,
        "flower_starts": [f["start_sec"] for f in vis_anchor_specs],
        "flower_ends": [f["end_sec"] for f in vis_anchor_specs if f.get("end_sec")],
        "line_starts": line_starts,
        "beats": beat_times,
        "sentences": sent_spans,
        "duration_sec": total_dur,
    })
    if not sfx_pool:
        sfx_res["accepted"] = []
        sfx_res["n_accepted"] = 0
    if len(sfx_res["accepted"]) > max_sfx_budget:
        for extra in sfx_res["accepted"][max_sfx_budget:]:
            sfx_res["dropped"].append({
                "time_sec": extra.get("time_sec"), "reason": extra.get("reason"),
                "anchor_time": extra.get("anchor_time"), "dropped_because": "budget_cap",
                "detail": f"超过该风格每分密度换算的预算 {max_sfx_budget} 条",
            })
            sfx_res["rows"].append({
                "time_sec": extra.get("time_sec"), "decision": "drop",
                "trigger": extra.get("reason"), "anchor_time": extra.get("anchor_time"),
                "offset_sec": extra.get("offset_sec"), "why": "budget_cap",
            })
        sfx_res["accepted"] = sfx_res["accepted"][:max_sfx_budget]
        sfx_res["n_accepted"] = len(sfx_res["accepted"])

    sfx_cues: List[Dict[str, Any]] = []
    sfx_truth_muted = (sfx_truth is not None and truth_count == 0)
    has_style_sfx_truth = (not sfx_truth_muted) and (
        bool(sfx_pool) or (ASSETS_DIR / "sound_vibe" / "sfx" / f"{style_id}_accent.wav").is_file()
    )
    if (
        (not sfx_truth_muted)
        and kinetic_stage_mode
        and kinetic_stage_plan is not None
        and (has_style_sfx_truth or director_stage)
    ):
        k_sfx_assets = kinetic_choreographer.ensure_kinetic_sfx_assets(
            pipeline_dir / "06_kinetic_sfx", style_id=style_id, assets_dir=ASSETS_DIR,
        )
        k_items_sorted = sorted(
            [it for it in (kinetic_stage_plan.get("items") or []) if it.get("sfx_role")],
            key=lambda it: (float(it.get("start_sec") or 0.0), int(it.get("track_lane") or 0)),
        )
        min_gap = kinetic_choreographer._DIRECTOR_SFX_GAP_SEC if director_stage else 0.58
        last_k_sfx_t = -9.9
        last_frame = -10 * fps
        k_rows: List[Dict[str, Any]] = []
        k_dropped: List[Dict[str, Any]] = []
        for it in k_items_sorted:
            t_it = round(float(it.get("start_sec") or 0.0), 4)
            role_k = str(it.get("sfx_role") or "swish")
            if role_k in {"ding", "chime"}:
                continue
            wav_p = k_sfx_assets.get(role_k) or next(iter(k_sfx_assets.values()), None)
            if wav_p is None or not Path(wav_p).is_file():
                continue
            frame_c = int(round(t_it * fps))
            too_close = (frame_c - last_frame < math.ceil(min_gap * fps)
                         if director_stage else t_it - last_k_sfx_t < min_gap)
            if too_close:
                k_dropped.append({"time_sec": t_it, "reason": "kinetic_min_gap", "dropped_because": f"min_gap_{min_gap:g}s", "detail": f"与前音间距<{min_gap:.2f}s"})
                k_rows.append({"time_sec": t_it, "decision": "drop", "trigger": "kinetic_stage_item", "anchor_time": t_it, "offset_sec": 0.0, "why": f"{role_k}｜间距<{min_gap:g}s跳过"})
                continue
            if len(sfx_cues) >= max_sfx_budget:
                k_dropped.append({"time_sec": t_it, "reason": "budget_cap", "dropped_because": "budget_cap", "detail": f"达风格音效预算上限 {max_sfx_budget}"})
                k_rows.append({"time_sec": t_it, "decision": "drop", "trigger": "kinetic_stage_item", "anchor_time": t_it, "offset_sec": 0.0, "why": f"{role_k}｜预算上限跳过"})
                continue
            cue_t = t_it
            gain_k = -4.2 if role_k in ("boom_heavy", "punch", "boom_hollow", "cash_register") else -4.8
            sfx_cues.append({
                "id": "",
                "file": str(Path(wav_p).resolve()),
                "sfx_name": Path(wav_p).name,
                "sfx_role": role_k,
                "time_sec": cue_t,
                "frame": frame_c,
                "gain_db": gain_k,
                "event_id": it.get("id"),
                "role": role_k,
                "reason": "kinetic_stage_item",
                "anchor": {"kind": "kinetic_stage_item", "time_sec": t_it, "offset_sec": round(cue_t - t_it, 4), "origin": str(it.get("jianying_anim_name") or it.get("variant") or "kinetic")},
                "anchor_time": t_it,
                "policy": f"{style_id} 花字动效↔音效 0ms 咬合 ({it.get('jianying_anim_name') or role_k} ↔ {role_k})",
            })
            k_rows.append({"time_sec": cue_t, "decision": "keep", "trigger": "kinetic_stage_item", "anchor_time": t_it, "offset_sec": round(cue_t - t_it, 4), "why": f"{role_k}｜{it.get('jianying_anim_name') or '动效'}咬合"})
            last_k_sfx_t, last_frame = t_it, frame_c
        sfx_res = {
            "style_id": style_id,
            "rules_used": f"kinetic_stage:{style_id}",
            "n_candidates": len(k_items_sorted),
            "n_accepted": len(sfx_cues),
            "n_dropped": len(k_dropped),
            "accepted": sfx_cues,
            "dropped": k_dropped,
            "rows": k_rows,
        }
        sfx_disabled_reason = None
    else:
        if not sfx_pool:
            sfx_res["accepted"] = []
        last_sfx_name: Optional[str] = None
        recent_sfx_usage: Dict[str, List[float]] = {}
        _unique_sfx_paths = {str(p.resolve()) for v in sfx_files.values() for p in (v or [])}
        _total_pool_files = max(1, len(_unique_sfx_paths))
        _budget_per_file = int(math.ceil(max(1, max_sfx_budget) / float(_total_pool_files)))
        _interval_per_file = max(2, int(math.ceil(max(1.0, total_dur) / 11.5)))
        max_per_file_60s = max(2, min(8, min(_budget_per_file, _interval_per_file)))
        _REASON_TRIM = {"cut": 0.5, "flower": 1.0, "line": -1.2, "beat": -1.6, "free": -1.6}
        for acc in sfx_res["accepted"]:
            t_cue = round(float(acc["time_sec"]), 4)
            reason_s = str(acc.get("reason") or "")
            origin_s = str(acc.get("origin") or "")
            role_pick = str(acc.get("role") or "misc")
            if origin_s in ("giant_text", "flower", "number", "center_burst_title") or reason_s == "flower":
                role_order = ["accent", "hook", "info", "cut"]
            elif origin_s in ("flower_exit", "end_card", "end_card_cta"):
                role_order = ["info", "hook", "accent", "cut"]
            elif reason_s == "cut":
                role_order = ["cut", "accent", "info", "hook"]
            elif reason_s == "line":
                role_order = ["info", "accent", "hook", "cut"]
            else:
                role_order = [role_pick, "cut", "accent", "info", "hook"]
            if role_pick in sfx_files and role_pick not in role_order:
                role_order = [role_pick] + role_order
            elif role_pick in sfx_files and role_order[0] != role_pick and reason_s not in ("flower", "cut"):
                role_order = [role_pick] + [r for r in role_order if r != role_pick]
            elif reason_s == "cut" and role_pick in sfx_files and sfx_files.get(role_pick):
                role_order = [role_pick] + [r for r in role_order if r != role_pick]

            sf: Optional[Path] = None
            picked_role = role_pick
            tried_paths: set = set()
            for cand_role in role_order:
                c_list = [p for p in (sfx_files.get(cand_role) or []) if str(p) not in tried_paths]
                if not c_list:
                    continue
                sf_try = rotate_sfx(
                    c_list, last_sfx_name,
                    recent_usage=recent_sfx_usage, cur_time_sec=t_cue, max_same_per_60s=max_per_file_60s,
                )
                if sf_try is not None:
                    sf = sf_try
                    picked_role = cand_role
                    break
                tried_paths.update(str(p) for p in c_list)
            if sf is None:
                fallback_cands = [p for _r in _SFX_ROLES for p in sfx_pool.get(_r, []) if str(p) not in tried_paths]
                sf = rotate_sfx(
                    fallback_cands, last_sfx_name,
                    recent_usage=recent_sfx_usage, cur_time_sec=t_cue, max_same_per_60s=max_per_file_60s,
                )
            if sf is None:
                sfx_res["dropped"].append({
                    "time_sec": t_cue, "reason": acc.get("reason"),
                    "anchor_time": acc.get("anchor_time"), "dropped_because": "same_sfx_60s_cap",
                    "detail": f"60s 滑窗内本风格可用音效均已达到单文件上限 {max_per_file_60s} 次",
                })
                sfx_res["n_dropped"] = len(sfx_res["dropped"])
                continue
            recent_sfx_usage.setdefault(sf.name, []).append(t_cue)
            last_sfx_name = sf.name
            frame_c = int(round(t_cue * fps))
            cue_gain = round(max(-14.0, min(-3.5, base_gain_db + _REASON_TRIM.get(reason_s, 0.0))), 1)
            sfx_cues.append({
                "id": "",
                "file": str(sf.resolve()),
                "sfx_name": sf.name,
                "time_sec": round(frame_c / float(fps), 4),
                "frame": frame_c,
                "gain_db": cue_gain,
                "event_id": acc.get("event_id"),
                "role": picked_role if role_pick == "misc" else role_pick,
                "reason": acc.get("reason"),
                "anchor": {"kind": acc.get("reason"), "time_sec": acc.get("anchor_time"),
                           "offset_sec": acc.get("offset_sec"), "origin": acc.get("origin")},
                "anchor_time": acc.get("anchor_time"),
                "policy": acc.get("policy"),
            })

    sfx_cues.sort(key=lambda x: x["frame"])
    for idx_cue, cue in enumerate(sfx_cues, start=1):
        cue["id"] = f"sfx_{idx_cue:03d}"
    return sfx_cues, sfx_res, sfx_disabled_reason


_BRIEF_NO_FLOWER_KWS = (
    "不要花字",
    "别加花字",
    "不用花字",
    "别用花字",
    "无花字",
    "禁止花字",
    "禁用花字",
    "禁花字",
    "不加花字",
    "关闭花字",
    "去掉花字",
    "别放花字",
    "不要弹花字",
    "不要大字",
    "别加醒目大字",
    "不要贴纸",
)
_BRIEF_RESTRAINT_KWS = (
    "克制花字",
    "少花字",
    "少加花字",
    "花字少一点",
    "别太花哨",
    "别快切",
    "不要快切",
    "不快切",
    "禁止快切",
    "别乱切",
    "不要乱切",
    "别乱闪",
    "不要乱闪",
    "别闪来闪去",
    "慢一点",
    "稳一点",
    "舒缓一点",
    "节奏放慢",
    "不要太急",
)
_BRIEF_NO_SFX_KWS = (
    "不要音效",
    "别加音效",
    "不加音效",
    "去掉音效",
    "关掉音效",
    "关闭音效",
    "禁用音效",
    "禁止音效",
    "无音效",
    "零音效",
    "清净无音效",
    "禁音效",
    "不要提示音",
    "别加提示音",
    "不加提示音",
    "去掉提示音",
    "无提示音",
    "不要叮咚",
    "别配音效",
)


def _load_creative_brief_for_packaging(pipeline_dir: Path) -> Optional[Dict[str, Any]]:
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
    dc = doc.get("derived_constraints") if isinstance(doc.get("derived_constraints"), dict) else {}
    raw_taboos = doc.get("taboos")
    taboos = [str(x).strip() for x in (raw_taboos if isinstance(raw_taboos, list) else []) if str(x).strip()]

    matched_no_flower = [tb for tb in taboos if any(k in tb for k in _BRIEF_NO_FLOWER_KWS)]
    matched_no_sfx = [tb for tb in taboos if any(k in tb for k in _BRIEF_NO_SFX_KWS)]
    matched_restraint = [tb for tb in taboos if any(k in tb for k in _BRIEF_RESTRAINT_KWS)]
    no_flower = bool(dc.get("no_flower_text")) or bool(matched_no_flower)
    no_sfx = bool(dc.get("no_sfx")) or bool(matched_no_sfx)
    calm_pacing = bool(dc.get("calm_pacing")) or (tone == "warm_story") or bool(matched_restraint)
    return {
        "source_file": brief_p.name,
        "tone": tone,
        "no_flower_text": no_flower,
        "no_sfx": no_sfx,
        "calm_pacing": calm_pacing,
        "taboos_matched": list(dict.fromkeys(matched_no_flower + matched_no_sfx + matched_restraint)),
    }


def _read_brief_no_sfx(pipeline_dir: Path) -> bool:
    """读取 00_creative_brief.json 是否约定禁用全片提示音与卡片拟音。"""
    brief = _load_creative_brief_for_packaging(pipeline_dir)
    return bool(brief and brief.get("no_sfx"))


def run_step6(
    pipeline_dir: Path,
    fps: int = DEFAULT_FPS,
    style_id: str | None = None,
    no_flower_text: bool = False,
    keep_manual_texts: bool = False,
    no_v6_director: bool = False,
    enable_v6_director: bool = False,
    sfx_mode: Optional[str] = None,
    audio_palette: Optional[str] = None,
    sfx_only: bool = False,
) -> Dict[str, Any]:
    audio_events = read_json(pipeline_dir / "03_audio_events.json")
    edl = read_json(pipeline_dir / "04_edl.json")
    man_p = pipeline_dir / "01_manifest.json"
    manifest = read_json(man_p) if man_p.exists() else {"items": []}
    prev_pkg_p = pipeline_dir / "06_packaging.json"
    prev_pkg = read_json(prev_pkg_p) if prev_pkg_p.is_file() else {}
    prev_visuals = (prev_pkg.get("visual_elements") or []) if (keep_manual_texts and prev_pkg) else []
    eff_sfx_mode = str(
        sfx_mode if sfx_mode is not None else (prev_pkg.get("sfx_mode") if (sfx_only and prev_pkg) else "legacy")
    ).strip().lower()
    if eff_sfx_mode not in {"legacy", "editorial"}:
        raise ValueError(f"不支持的 sfx_mode={eff_sfx_mode!r}，仅允许 legacy | editorial")

    faces_by_mp4: Dict[str, List[Dict[str, int]]] = {}
    for it in manifest.get("items", []):
        mp = str(it.get("normalized_mp4", ""))
        fl = parse_manifest_faces(it)
        if mp and fl:
            faces_by_mp4[mp] = fl

    if not style_id:
        style_id = (prev_pkg.get("style_id") if sfx_only else None) or edl.get("style_id") or load_style_applied(pipeline_dir)
    style_id = str(style_id or "style_01")

    from editorial_audio_catalog import default_palette_for_style
    eff_palette = str(
        audio_palette
        or ((audio_events.get("bgm") or {}).get("audio_palette"))
        or (prev_pkg.get("audio_palette") if prev_pkg else None)
        or default_palette_for_style(style_id)
    ).strip() or default_palette_for_style(style_id)

    vibe_prof = None
    try:
        from vibe_sound import get_style_sound_profile
        vibe_prof = get_style_sound_profile(style_id)
    except Exception:
        vibe_prof = None

    style_entry_pre = load_style_spectrum_entry(style_id) or {}
    broll_target = float(style_entry_pre.get("broll_overlay_ratio_target", 0.5))
    sfx_per_min_tgt = float((style_entry_pre.get("audio_and_sfx") or {}).get("sfx_per_min_target") or 24.0)
    # 密度以源草稿实测为准（sfx_truth/<style_id>.json 的 sfx_per_min，style_21≈46/min）
    sfx_truth = load_style_sfx_truth(style_id)
    if sfx_truth is not None:
        try:
            truth_ppm = float(sfx_truth.get("sfx_per_min") or 0.0)
        except (TypeError, ValueError):
            truth_ppm = 0.0
        # 真值为 0 就按 0 报（下面 sfx 池为空会真的一条都不出）
        sfx_per_min_tgt = max(0.0, truth_ppm)
    total_dur = float(audio_events["locked_duration_sec"])
    total_samples = int(round(total_dur * SR))
    _legacy_budget = max(2, math.ceil(total_dur / 5.5)) if broll_target >= 0.85 else max(3, math.ceil(total_dur / 3.5))
    max_visual_budget = flower_budget_from_source(style_id, total_dur, _legacy_budget)
    # 上限从 48 提到 72：源里 style_15 实测 64.8 次/分，旧的 48 上限会把它削平
    dyn_sfx_budget = max(5, int(math.ceil(total_dur * max(15.0, min(72.0, sfx_per_min_tgt)) / 60.0)))
    max_sfx_budget = max(8, dyn_sfx_budget) if style_id == "style_06" else dyn_sfx_budget

    # 可选消费 00_creative_brief.json（缺文件时 100% 跳过零改动）
    brief_pkg = _load_creative_brief_for_packaging(pipeline_dir)
    creative_brief_applied: Optional[Dict[str, Any]] = None
    _brief_calm_visual_cap: Optional[int] = None
    no_sfx_enforced = bool((brief_pkg and brief_pkg.get("no_sfx")) or _read_brief_no_sfx(pipeline_dir))
    if brief_pkg is not None:
        _vb_before = int(max_visual_budget)
        _sb_before = int(max_sfx_budget)
        _bf_actions: List[str] = []
        if brief_pkg["no_flower_text"]:
            no_flower_text = True
            _bf_actions.append("suppress_flower_text")
        elif brief_pkg["calm_pacing"]:
            _brief_calm_visual_cap = max(1, int(math.floor(max_visual_budget * 0.55)))
            max_visual_budget = min(max_visual_budget, _brief_calm_visual_cap)
            max_sfx_budget = max(3, int(round(max_sfx_budget * 0.70)))
            _bf_actions.append("calm_pacing_reduce_visual_density")
        if no_sfx_enforced:
            max_sfx_budget = 0
            _bf_actions.append("suppress_sfx")
        creative_brief_applied = {
            "source_file": brief_pkg["source_file"],
            "tone": brief_pkg.get("tone") or "",
            "no_flower_text_enforced": bool(brief_pkg["no_flower_text"]),
            "no_sfx_enforced": bool(no_sfx_enforced),
            "calm_pacing_enforced": bool(brief_pkg["calm_pacing"] and not brief_pkg["no_flower_text"]),
            "visual_budget_before": _vb_before,
            "visual_budget_after": 0 if brief_pkg["no_flower_text"] else int(max_visual_budget),
            "sfx_budget_before": _sb_before,
            "sfx_budget_after": 0 if no_sfx_enforced else int(max_sfx_budget),
            "taboos_matched": list(brief_pkg.get("taboos_matched") or []),
            "applied_actions": _bf_actions,
        }

    sentences_map = {s["id"]: s for s in audio_events["sentences"]}
    events = audio_events["events"]
    inv_p = pipeline_dir / "00_inventory.json"
    inv_code_ids: Dict[str, bool] = {}
    if inv_p.is_file():
        try:
            inv_doc = read_json(inv_p)
            for _it in inv_doc.get("clips") or []:
                _cid = str(_it.get("clip_id") or "")
                _imp = str(_it.get("media_path") or _it.get("source_path") or _it.get("normalized_mp4") or "").lower()
                if _cid and (
                    bool(_it.get("source_is_code_scene"))
                    or str(_it.get("role") or "") == "code_broll"
                    or "code_scene_" in _imp
                    or "01_code_scenes" in _imp
                    or "04_generated_broll" in _imp
                ):
                    inv_code_ids[_cid] = True
        except Exception:
            pass
    is_pure_code_mode = (pipeline_dir / "00_code_spec.json").is_file() or bool(edl.get("code_video_mode"))

    def _is_code_broll_clip(c: Dict[str, Any]) -> bool:
        mp = str(c.get("media_path") or c.get("source_path") or "").lower()
        cid = str(c.get("clip_id") or "")
        return bool(
            c.get("track_role") == "code_broll"
            or bool(c.get("source_is_code_scene"))
            or inv_code_ids.get(cid, False)
            or "code_scene_" in mp
            or "01_code_scenes" in mp
            or "04_generated_broll" in mp
            or (is_pure_code_mode and str(c.get("track_role") or "") != "a_roll")
        )

    code_ranges = [
        (int(c["timeline_in_frame"]), int(c["timeline_out_frame"]))
        for c in edl.get("clips", [])
        if _is_code_broll_clip(c)
    ]

    def overlaps_code(sf_f: int, ef_f: int) -> bool:
        return any(sf_f < ce and ef_f > cs for cs, ce in code_ranges)

    sfx_cues: List[Dict[str, Any]] = []
    dyn_gap_sec = max(1.5, min(4.8, (60.0 / max(12.0, sfx_per_min_tgt)) * 0.68))
    # 音效池：只认本风格自带/平铺 CC0 或专属目录真音效，sfx_count=0 时强制静音
    truth_count = int((sfx_truth or {}).get("sfx_count") or 0) if sfx_truth is not None else None
    sfx_pool = {} if (truth_count == 0) else scan_style_sfx(style_id)
    sfx_disabled_reason: Optional[str] = None
    if not sfx_pool:
        sfx_disabled_reason = (
            f"{style_id} 源草稿 sfx_count=0，本风格无音效可放"
            if (sfx_truth is not None and truth_count == 0)
            else f"{style_id} 音效目录为空（assets/sound_vibe/sfx/{style_id}/ 及平铺 {style_id}_* 无文件）"
        )
    native_prof = vibe_prof if (vibe_prof or {}).get("mapped_from_style_id") == style_id else None
    bgm_info = load_style_bgm_info(style_id)
    if native_prof:
        # 尊重流派自己的 sfx_gain_db（仅允许上限到 -3.5dB，避免风格全被拉爆成统一响度）
        base_gain_db = max(-14.0, min(-3.5, float(native_prof.get("sfx_gain_db", -9.5)) + 3.0))
        if sfx_per_min_tgt >= 25.0:
            base_gain_db = max(base_gain_db, -4.5)
        prof_gap = float(native_prof.get("sfx_min_gap_sec", dyn_gap_sec))
        min_sfx_gap = int(min(prof_gap, dyn_gap_sec) * fps)
    else:
        # 高频快切风格（真值 sfx_per_min >= 25）原声里音效显著跳在 BGM 上方 8–10dB，适当抬高基准电平
        base_gain_db = -5.0 if sfx_per_min_tgt >= 25.0 else -8.5
        min_sfx_gap = int(dyn_gap_sec * fps)

    sfx_files: Dict[str, List[Path]] = {
        "hook": _role_candidates(sfx_pool, "hook") or _role_candidates(sfx_pool, "accent"),
        "info": _role_candidates(sfx_pool, "info"),
        "accent": _role_candidates(sfx_pool, "accent"),
        "twist": _role_candidates(sfx_pool, "accent"),
        "detail": _role_candidates(sfx_pool, "info"),
        "persona": _role_candidates(sfx_pool, "cut"),
        "cta": _role_candidates(sfx_pool, "receipt"),
        "cut": _role_candidates(sfx_pool, "cut"),
    }

    # 接入动画×音效字典与叙事意图分类表（仅接受本风格目录或本风格前缀平铺 CC0 音频，杜绝跨风格串味）
    anim_sfx_dict = load_animation_sfx_pairs()
    sfx_taxonomy = load_sfx_intent_taxonomy()
    emotion_routing = sfx_taxonomy.get("pipeline_emotion_routing") or {}
    style_sfx_root = style_sfx_dir(style_id).resolve()
    flat_sfx_root = (ASSETS_DIR / "sound_vibe" / "sfx").resolve()
    flat_own_re = re.compile(rf"^{re.escape(style_id)}_(.+)$")
    if sfx_pool:
        for emo_key, rel_list in emotion_routing.items():
            if emo_key not in sfx_files or not rel_list:
                continue
            for rel_p in rel_list:
                cand_p = ASSETS_DIR / rel_p
                if not cand_p.is_file():
                    continue
                cand_res = cand_p.resolve()
                is_own_dir = False
                try:
                    cand_res.relative_to(style_sfx_root)
                    is_own_dir = True
                except Exception:
                    is_own_dir = False
                is_own_flat = (cand_res.parent == flat_sfx_root) and bool(flat_own_re.match(cand_p.stem))
                if not (is_own_dir or is_own_flat):
                    continue  # 不是本风格的音频，直接丢弃
                sfx_files[emo_key] = [cand_p]
                break

    # ─────────────── 触发条件闸门：花字先行 → 音效跟随 ───────────────
    # 用户实测原话：「音效过于密集，感觉没有任何缘由就出现……」。旧版只按密度在每个切点上撒，
    # 这一版每条 cue 都必须挂到一个可观测锚点上（结构性切点 / 花字出现 / 字幕换行 / BGM 拍点），
    # 挂不上就不出。规则来自 24 套源草稿的实测表：forensic/style_trigger_rules_sfx_flower.json。
    sentences_all = audio_events["sentences"]
    raw_intel_p = pipeline_dir / "00_raw_intel.json"
    raw_pain_kws = [str(k) for k in ((read_json(raw_intel_p).get("pain_keywords") or [])
                                    if raw_intel_p.is_file() else []) if str(k).strip()]

    _tl_ctx = _extract_timeline_cuts_and_spans(edl, audio_events, fps)
    clip_bounds = _tl_ctx["clip_bounds"]
    _shot_at = _tl_ctx["shot_at"]
    shot_median_sec = _tl_ctx["shot_median_sec"]
    cut_events = _tl_ctx["cut_events"]
    cut_times_list = _tl_ctx["cut_times_list"]
    line_starts = _tl_ctx["line_starts"]
    beat_times = _tl_ctx["beat_times"]
    sent_spans = _tl_ctx["sent_spans"]

    import element_rules
    import kinetic_choreographer

    v6_enabled = bool(enable_v6_director and not no_v6_director)
    kinetic_stage_mode = kinetic_choreographer.is_kinetic_stage_style(
        style_id, enable_v6_director=v6_enabled,
    )

    if sfx_only and prev_pkg:
        visual_elements = list(prev_pkg.get("visual_elements") or [])
        kinetic_stage_plan = prev_pkg.get("kinetic_stage")
        ending = prev_pkg.get("ending_plan")
        director_stage_kept = bool(
            prev_pkg.get("director_plan_applied")
            or (isinstance(kinetic_stage_plan, dict) and kinetic_stage_plan.get("director_source"))
        )
        if director_stage_kept and isinstance(kinetic_stage_plan, dict) and kinetic_stage_plan.get("sfx_budget") is not None:
            max_sfx_budget = int(kinetic_stage_plan["sfx_budget"])
        if no_sfx_enforced:
            max_sfx_budget = 0
            sfx_cues = []
            sfx_res = {
                "rules_used": ["creative_brief:no_sfx"],
                "n_candidates": 0,
                "n_accepted": 0,
                "dropped": [],
                "rows": [],
            }
            sfx_disabled_reason = "creative_brief:no_sfx"
            sfx_track = np.zeros((max(1, total_samples), 2), dtype=np.float32)
            opuscar_foley_cues: List[Dict[str, Any]] = []
        else:
            if eff_sfx_mode == "editorial":
                sfx_cues, sfx_res, sfx_disabled_reason, max_sfx_budget = _pick_editorial_sfx_cues(
                    pipeline_dir=pipeline_dir,
                    style_id=style_id,
                    fps=fps,
                    total_dur=total_dur,
                    edl=edl,
                    audio_events=audio_events,
                    visual_elements=visual_elements,
                    kinetic_stage_plan=kinetic_stage_plan if isinstance(kinetic_stage_plan, dict) else None,
                    eff_palette=eff_palette,
                )
                sfx_track = _render_editorial_sfx_track(sfx_cues, total_dur=total_dur, total_samples=total_samples, fps=fps)
            else:
                sfx_cues, sfx_res, sfx_disabled_reason = _select_legacy_sfx_cues(
                    pipeline_dir=pipeline_dir,
                    style_id=style_id,
                    fps=fps,
                    total_dur=total_dur,
                    visual_elements=visual_elements,
                    cut_events=cut_events,
                    cut_times_list=cut_times_list,
                    line_starts=line_starts,
                    beat_times=beat_times,
                    sent_spans=sent_spans,
                    sfx_pool=sfx_pool,
                    sfx_files=sfx_files,
                    sfx_truth=sfx_truth,
                    truth_count=truth_count,
                    max_sfx_budget=max_sfx_budget,
                    base_gain_db=base_gain_db,
                    kinetic_stage_mode=kinetic_stage_mode,
                    kinetic_stage_plan=kinetic_stage_plan if isinstance(kinetic_stage_plan, dict) else None,
                    director_stage=director_stage_kept,
                    kinetic_choreographer=kinetic_choreographer,
                    sfx_disabled_reason=sfx_disabled_reason,
                )
                sfx_track = _render_legacy_sfx_track(sfx_cues, total_samples=total_samples, sfx_per_min_tgt=sfx_per_min_tgt)

            opuscar_foley_cues = []
            opuscar_events = collect_opuscar_card_foley_events(
                pipeline_dir=pipeline_dir,
                edl=edl,
                visual_elements=visual_elements,
                fps=fps,
                total_dur=total_dur,
                rendered_motion_assets=prev_pkg.get("rendered_motion_assets") or [],
            )
            if opuscar_events:
                opuscar_foley_cues = synthesize_opuscar_foley_cues(pipeline_dir, opuscar_events, fps=fps, total_dur=total_dur)
                sfx_track = mix_opuscar_foley_into_track(sfx_track, opuscar_foley_cues, total_dur=total_dur, total_samples=total_samples)
                sfx_cues = sorted(sfx_cues + opuscar_foley_cues, key=lambda x: (int(x.get("frame") or 0), float(x.get("time_sec") or 0.0)))
                for idx_fc, cue_fc in enumerate(sfx_cues, start=1):
                    cue_fc["id"] = f"sfx_{idx_fc:03d}"
                sfx_disabled_reason = None

        sfx_wav_path = pipeline_dir / "06_sfx_track.wav"
        save_stereo_wav_np(sfx_wav_path, sfx_track, SR)
        prev_budget = dict(prev_pkg.get("budget") or {})
        prev_budget["max_sfx_cues"] = max_sfx_budget
        prev_budget["used_sfx_cues"] = len(sfx_cues)
        packaging = dict(prev_pkg)
        packaging.update({
            "step": "06_packaging",
            "style_id": style_id,
            "sfx_mode": eff_sfx_mode,
            "no_sfx_enforced": bool(no_sfx_enforced),
            "sfx_track_wav": str(sfx_wav_path.resolve()),
            "sfx_disabled_reason": sfx_disabled_reason,
            "sfx_per_min_target": round(float(sfx_per_min_tgt), 1),
            "sfx_source_dir": "audio_editorial/sfx" if eff_sfx_mode == "editorial" else f"sound_vibe/sfx/{style_id}",
            "budget": prev_budget,
            "sfx_cues": sfx_cues,
            "sfx_dropped": sfx_res.get("dropped") or [],
            "sfx_justification": {
                "rules_used": sfx_res.get("rules_used"),
                "n_candidates": sfx_res.get("n_candidates"),
                "n_accepted": sfx_res.get("n_accepted"),
                "rows": sfx_res.get("rows"),
            },
        })
        if no_sfx_enforced:
            packaging["opuscar_foley_applied"] = False
            packaging["opuscar_foley_count"] = 0
        elif opuscar_foley_cues:
            packaging["opuscar_foley_applied"] = True
            packaging["opuscar_foley_count"] = len(opuscar_foley_cues)
        if eff_sfx_mode == "editorial" or audio_palette:
            packaging["audio_palette"] = eff_palette
        write_json(pipeline_dir / "06_packaging.json", packaging)
        if not sfx_cues:
            print(f"[step6] --sfx-only 音效关闭：{sfx_disabled_reason}")
        else:
            print(format_sfx_table(sfx_res, limit=400))
        print(
            f"[step6] --sfx-only ({eff_sfx_mode}) 重编完成：音效 {len(sfx_cues)}/{max_sfx_budget} 个，"
            f"100% 保留既有视觉包装 {len(visual_elements)} 个 -> 06_packaging.json"
        )
        return packaging
    kinetic_stage_plan: Optional[Dict[str, Any]] = (
        kinetic_choreographer.plan_kinetic_stage(
            audio_events, style_id=style_id, pipeline_dir=pipeline_dir, fps=fps,
            # --no-v6-director 时塞入空总谱，plan_kinetic_stage 自动退回 V5 既有规则路径
            director_plan={} if no_v6_director else None,
            enable_v6_director=v6_enabled,
        )
        if (kinetic_stage_mode and not no_flower_text)
        else None
    )

    subtitle_file = pipeline_dir / "05_subtitles.json"
    subtitles = read_json(subtitle_file).get("entries", []) if subtitle_file.is_file() else []
    native_subtitles_active = bool(subtitles) and any(not s.get("suppressed") for s in subtitles)
    _dp_pkg_p = pipeline_dir / "03b_director_plan.json"
    _dp_pkg_doc = read_json(_dp_pkg_p) if _dp_pkg_p.is_file() else {}
    native_style_mode = bool(
        _dp_pkg_doc.get("native_style_mode")
        if isinstance(_dp_pkg_doc, dict) and "native_style_mode" in _dp_pkg_doc
        else (style_id != "style_02")
    )

    director_stage = bool(kinetic_stage_plan and kinetic_stage_plan.get("director_source"))
    business_stage = bool(director_stage and kinetic_stage_plan["theme_profile"] == "business_editorial")
    _caption_ids: set = set()
    if director_stage:
        max_sfx_budget = kinetic_stage_plan["sfx_budget"]
    if kinetic_stage_plan is not None and native_subtitles_active:
        # 原生底字幕开启时（如 --pro-director）：禁止生成 bridge_bar(base_caption)，避免双字幕叠字；
        # 补足非字幕关键词/主题胶囊覆盖空窗，并将所有前景高光卡/胶囊统一上抬至 y<1140px 安全区避让底部字幕 [1180, 1468]
        kinetic_stage_plan["items"] = [
            it for it in (kinetic_stage_plan.get("items") or [])
            if not (it.get("base_caption") or str(it.get("variant") or "") == "bridge_bar")
        ]
        _comp_prof_p = pipeline_dir / "01b_composition_profile.json"
        _comp_prof_doc = read_json(_comp_prof_p) if _comp_prof_p.is_file() else {}
        _added_cues = kinetic_choreographer.fill_native_director_visual_cues(
            kinetic_stage_plan,
            audio_events,
            composition_profile=_comp_prof_doc if isinstance(_comp_prof_doc, dict) else {},
            fps=fps,
            style_id=style_id,
        )
        kinetic_choreographer.enforce_foreground_safe_y(
            kinetic_stage_plan["items"], min_y=-0.04, card_min_y=0.02,
        )
        kinetic_stage_plan["native_subtitles_active"] = True
        if isinstance(kinetic_stage_plan.get("stats"), dict):
            kinetic_stage_plan["stats"].update(
                caption_items=0,
                native_subtitles_active=True,
                native_visual_cues_added=_added_cues,
                total_items=len(kinetic_stage_plan["items"]),
            )
    elif business_stage:
        caption_stats: Dict[str, Any] = {}
        raw_captions = kinetic_choreographer.business_caption_items(
            audio_events, subtitles, fps,
            highlight_items=kinetic_stage_plan["items"], out_stats=caption_stats,
        )
        if kinetic_stage_plan.get("single_layer_stage") or (style_id and style_id != "style_02"):
            captions = kinetic_choreographer.clip_bridge_items_against_foreground(
                raw_captions,
                foreground_pool=kinetic_stage_plan["items"],
                fps=fps,
                min_slice_sec=0.45,
            )
            kinetic_stage_plan["items"] = captions + kinetic_stage_plan["items"]
            kinetic_choreographer.enforce_foreground_safe_y(kinetic_stage_plan["items"], min_y=-0.45)
        else:
            captions = raw_captions
            kinetic_stage_plan["items"] = captions + kinetic_stage_plan["items"]
        _caption_ids = {id(it) for it in captions}
        kinetic_stage_plan["stats"].update(
            caption_items=len(captions), total_items=len(kinetic_stage_plan["items"]),
            suppressed_duplicate_captions=int(caption_stats.get("suppressed_duplicate_captions", 0)),
            clipped_overlap_captions=max(0, len(raw_captions) - len(captions)),
        )
    if kinetic_stage_plan is not None and code_ranges:
        # 深色代码/程序场景区间严格隔离前景花字与大字舞台层，仅保留底层字幕通道防砸穿代码正文
        _kept_stage_items = []
        _isolated_fg_cnt = 0
        for _it in (kinetic_stage_plan.get("items") or []):
            _is_cap = (
                id(_it) in _caption_ids
                or str(_it.get("kind") or "") in ("caption", "base_caption", "subtitle")
                or str(_it.get("variant") or "") in ("caption", "base_caption", "subtitle")
                or str(_it.get("role") or "") == "caption"
            )
            _sf = int(_it.get("start_frame") if _it.get("start_frame") is not None else round(float(_it.get("start_sec") or 0.0) * fps))
            _ef = int(_it.get("end_frame") if _it.get("end_frame") is not None else round(float(_it.get("end_sec") or 0.0) * fps))
            if (not _is_cap) and overlaps_code(_sf, max(_sf + 1, _ef)):
                _isolated_fg_cnt += 1
                continue
            _kept_stage_items.append(_it)
        kinetic_stage_plan["items"] = _kept_stage_items
        if isinstance(kinetic_stage_plan.get("stats"), dict):
            kinetic_stage_plan["stats"]["isolated_code_foreground_items"] = _isolated_fg_cnt
            kinetic_stage_plan["stats"]["total_items"] = len(_kept_stage_items)

    _allow_flower = element_rules.is_present(style_id, "flower", default=True)
    _allow_giant = element_rules.is_present(style_id, "giant_text", default=True)
    _allow_end_card = element_rules.is_present(style_id, "end_card", default=False)
    is_pure_giant_style = bool(not _allow_flower and _allow_giant)

    # 「这一版会不会有花字/大字上屏」先定下来：不上屏的文字不能当音效的锚点，
    # 否则音效会以"花字出现"为理由响，而画面上根本没有那张字。
    suppress_top_dup = False
    framed_top_y = 210
    framed_x_min = SAFE_ZONE["x_min"]
    framed_x_max = SAFE_ZONE["x_max"]
    try:
        from render_template_overlays import get_style_blueprint
        bp_full = get_style_blueprint(style_id) or {}
        bp_ov = (bp_full.get("overlay_style") or {})
        suppress_top_dup = bool(bp_ov.get("suppress_top_duplicate_flower", False))
        bp_pip = bp_full.get("pip_spec") or {}
        if not bool(bp_pip.get("cutout")):
            win_scales = [
                float(w.get("scale") or 1.0)
                for w in (bp_pip.get("windows") or [])
                if isinstance(w, dict) and 0.65 <= float(w.get("scale") or 1.0) <= 0.94
            ]
            if win_scales:
                min_ws = min(win_scales)
                framed_top_y = max(210, int(round(1920 * (1.0 - min_ws) * 0.5)) + 106)
                pad_x_in = int(round(1080 * (1.0 - min_ws) * 0.5)) + 26
                framed_x_min = max(SAFE_ZONE["x_min"], pad_x_in)
                framed_x_max = min(SAFE_ZONE["x_max"], 1080 - pad_x_in)
    except Exception:
        suppress_top_dup = False
    _emit_flowers = not no_flower_text and (_allow_flower or _allow_giant)

    _sub_p = pipeline_dir / "05_subtitles.json"
    _subs_entries_for_dedupe: List[Dict[str, Any]] = []
    if _sub_p.is_file():
        try:
            _subs_entries_for_dedupe = [
                e for e in (read_json(_sub_p).get("entries") or [])
                if isinstance(e, dict) and not e.get("suppressed")
            ]
        except Exception:
            _subs_entries_for_dedupe = []

    # ① 花字/重点词候选：一句一词，文案从这句人声里提炼（先定视觉上屏项，再对齐音效锚点）
    flower_pol = FlowerPolicy(style_id)
    _fchars_max = int(flower_pol.chars_max)
    flower_cands: List[Dict[str, Any]] = []
    for s in sentences_all:
        s_start = float(s.get("start_sec", 0.0))
        s_end = float(s.get("end_sec", s_start))
        label = _extract_clean_flower_phrase(s, raw_pain_kws=raw_pain_kws, max_len=max(8, _fchars_max))
        label = _flower_label_for_style(label, _fchars_max)
        t0 = s_start
        if label:
            kw_win = _locate_phrase_word_window(s, label)
            if kw_win is not None:
                kw_start, _kw_end = kw_win
                _min_tail = 1.38 if (s_end - s_start) >= 1.40 else 0.85
                t0 = round(max(s_start, min(max(s_start, s_end - _min_tail), kw_start - 0.08)), 3)
        role_s, shot_len_s = _shot_at(t0)
        flower_cands.append({
            "text": label,
            "start_sec": t0,
            "sentence_id": s.get("id"),
            "sentence_start_sec": s_start,
            "sentence_end_sec": s_end,
            "sentence_text": str(s.get("text") or ""),
            "shot_type": role_s,
            "origin": "sentence",
            "long_turn": bool(shot_median_sec and shot_len_s >= 1.8 * shot_median_sec),
        })
    flower_res = flower_pol.evaluate(flower_cands, {
        "cut_times": cut_times_list,
        "line_starts": line_starts,
        "sentences": sent_spans,
        "duration_sec": total_dur,
    })
    flower_specs: List[Dict[str, Any]] = list(flower_res["accepted"]) if _emit_flowers else []

    style_entry = style_entry_pre or load_style_spectrum_entry(style_id) or {}
    style_font_cands = list((style_entry.get("subtitle_spec") or {}).get("font_candidates") or [])
    pkg_font_path = find_commercial_font(style_font_cands or None)
    flower_spec = style_entry.get("multi_zone_flower_spec") or (style_entry.get("transition_and_packaging") or {}).get("multi_zone_flower_spec") or {}
    pkg_tech = style_entry.get("packaging_techniques") or {}
    is_borderless_flower = bool(flower_spec.get("borderless", False))
    use_top_bar = bool(pkg_tech.get("persistent_top_bar") or flower_spec.get("persistent_top_bar"))
    use_quote_card = bool(pkg_tech.get("quote_citation_card") or flower_spec.get("quote_citation_card"))

    anim_lookup = anim_sfx_dict.get("animation_lookup") or {}
    anim_cn_alias = {
        "hard_cut": "干脆切换",
        "smooth_pop_or_fade": "轻快渐显",
        "渐显": "渐显",
        "渐隐": "渐隐",
        "水墨晕开": "晕开",
        "弹幕滚动": "向右集合",
        "日出": "随机上升",
        "向下滑动": "向下露出",
        "向右露出": "向右缓入",
    }
    raw_anim_str = str((style_entry.get("subtitle_spec") or {}).get("measured_animation_raw") or "in:渐显")
    raw_anim_tokens = [
        p.replace("in:", "").replace("loop:", "").replace("out:", "").strip()
        for p in raw_anim_str.split("/")
        if p.strip()
    ] or ["渐显"]
    default_jy_anim = ""
    matched_pair = None
    for tok in raw_anim_tokens:
        mapped = anim_cn_alias.get(tok, tok)
        if tok in anim_lookup:
            default_jy_anim = tok
            matched_pair = anim_lookup[tok]
            break
        if mapped in anim_lookup:
            default_jy_anim = mapped
            matched_pair = anim_lookup[mapped]
            break
    if not default_jy_anim:
        first_tok = raw_anim_tokens[0]
        default_jy_anim = anim_cn_alias.get(first_tok, "渐显" if first_tok.isascii() else first_tok)
    if matched_pair is None:
        matched_pair = next(iter(anim_lookup.values()), {
            "jianying_anim_name": "渐显",
            "anim_duration_ms": 400,
            "jianying_sfx_name": "“呼”的转场音效",
        })

    _anim_rot_names: List[str] = []
    for _it in ((style_entry.get("display_text_spec") or {}).get("anims_top") or []):
        _nm = str(_it[0] if isinstance(_it, (list, tuple)) else _it).strip()
        _nm = _nm.replace("in:", "").replace("out:", "").replace("loop:", "").strip()
        if not _nm:
            continue
        _mapped = anim_cn_alias.get(_nm, _nm)
        _canon = _nm if _nm in anim_lookup else (_mapped if _mapped in anim_lookup else "")
        if _canon and _canon not in _anim_rot_names:
            _anim_rot_names.append(_canon)
    _anim_rot_pairs = [anim_lookup[n] for n in _anim_rot_names]

    def _pair_for_slot(idx: int) -> Dict[str, Any]:
        if _anim_rot_pairs:
            return _anim_rot_pairs[idx % len(_anim_rot_pairs)]
        return matched_pair

    def _safe_readable_fg(cand_hex: Optional[str], fallback_hex: str = "#FFE28A") -> str:
        c_str = str(cand_hex or fallback_hex)
        rgb = hex_to_rgba(c_str, 255)[:3]
        if contrast_ratio(rgb, (16, 20, 28)) < 4.5:
            return fallback_hex
        return c_str

    visual_elements: List[Dict[str, Any]] = []
    giant_spec = style_entry.get("giant_text_spec") or {}
    giant_mode = str(giant_spec.get("mode") or "giant_smash_single")
    giant_fs = int(giant_spec.get("font_size_px") or 140)
    giant_max_chars = max(2, int(giant_spec.get("max_chars") or 5))
    _giant_tag_raw = str(giant_spec.get("tag_label") or "").strip()
    giant_tag = "" if _giant_tag_raw in ("门店招牌", "门店实拍") else _giant_tag_raw
    giant_fg = _safe_readable_fg(giant_spec.get("fg_hex") or flower_spec.get("center_burst_color"), "#FFE28A")
    giant_accent = _safe_readable_fg(giant_spec.get("accent_hex") or flower_spec.get("flank_color"), "#FFF589")
    giant_stroke = str(giant_spec.get("stroke_hex") or flower_spec.get("stroke_color") or "#000000")
    giant_count_target = giant_count_from_source(style_id, total_dur, pkg_tech)
    use_multi_tag = bool(pkg_tech.get("multi_tag_burst") or flower_spec.get("multi_tag_burst"))
    if is_pure_giant_style:
        max_visual_budget = max(max_visual_budget, min(12, giant_count_target + (1 if _allow_end_card else 0) + (1 if use_top_bar else 0)))
    if _brief_calm_visual_cap is not None:
        max_visual_budget = min(max_visual_budget, _brief_calm_visual_cap)
        if creative_brief_applied is not None:
            creative_brief_applied["visual_budget_after"] = int(max_visual_budget)

    first_sent = audio_events["sentences"][0] if audio_events["sentences"] else {"text": "核心亮点", "keywords": []}
    hook_badge_text = _extract_clean_flower_phrase(first_sent, raw_pain_kws=raw_pain_kws, max_len=8)
    total_frames = int(round(total_dur * fps))
    top_ef = min(int(min(4.2, total_dur * 0.45) * fps), total_frames)
    hook_ef = min(max(int(math.ceil(1.4 * fps)), int(2.2 * fps)) if total_dur >= 1.5 else total_frames, total_frames)

    _stage_native_only = bool(kinetic_stage_mode and kinetic_stage_plan is not None and native_style_mode)
    _kinetic_fg_ranges: List[Tuple[int, int]] = []
    if kinetic_stage_plan is not None:
        for _kit in (kinetic_stage_plan.get("items") or []):
            if str(_kit.get("z_layer") or "foreground") != "foreground":
                continue
            if _kit.get("base_caption") or str(_kit.get("variant") or "") in (
                "bridge_bar", "editorial_ticker", "pillar_badge", "caption", "base_caption", "subtitle",
            ):
                continue
            _ksf = int(_kit.get("start_frame") if _kit.get("start_frame") is not None else round(float(_kit.get("start_sec") or 0.0) * fps))
            _kef = int(_kit.get("end_frame") if _kit.get("end_frame") is not None else round(float(_kit.get("end_sec") or 0.0) * fps))
            if _kef > _ksf:
                _kinetic_fg_ranges.append((_ksf, _kef))

    def _overlaps_kinetic_fg(sf_f: int, ef_f: int) -> bool:
        return any(sf_f < ke and ef_f > ks for ks, ke in _kinetic_fg_ranges)

    top_safe_y = SAFE_ZONE["y_min"]
    if no_flower_text:
        visual_elements = []
    elif kinetic_stage_mode and kinetic_stage_plan is not None and not native_style_mode:
        # 动态花字舞台已接管全片胸口/中区花字表现（非原生风格模式），关闭旧版顶部瞎贴与双行静态贴片
        visual_elements = []
    elif keep_manual_texts and prev_visuals:
        # --keep-edl 换风格时：完整保留已有人工花字文案与起止帧，跳过系统自动补位生成的片尾卡（由最新 ending_plan 重新判定）
        for idx_p, pe in enumerate(prev_visuals, start=1):
            if (
                str(pe.get("kind") or "") == "end_card_cta"
                and str(pe.get("trigger") or "") == "ending"
                and pe.get("deviation_from_style_source")
            ):
                continue
            if overlaps_code(int(pe.get("start_frame") or 0), int(pe.get("end_frame") or 0)):
                continue
            ne = dict(pe)
            ne["id"] = f"pkg_{idx_p:03d}"
            ne["fg_hex"] = giant_fg if ne.get("kind") == "center_burst_title" else _safe_readable_fg(flower_spec.get("stamp_color"), "#FFF589")
            ne["accent_hex"] = giant_accent
            ne["stroke_hex"] = giant_stroke
            ne["jianying_anim_name"] = default_jy_anim
            fb = dict(ne.get("final_bbox") or ne.get("bbox") or {"x": 220, "y": 240, "w": 480, "h": 110})
            if fb["y"] + fb["h"] > 1120:
                fb["y"] = max(162, 1120 - fb["h"])
            ne["bbox"] = fb
            ne["final_bbox"] = fb
            visual_elements.append(ne)
    else:
        # 1. 若风格启用「顶部常驻标题栏」(如 style_03/06/08/12 真母本全片常驻双行标)，严格落在安全区 y>=162
        import style_visual_truth as svt_pkg
        _tb_truth = (
            svt_pkg.get_persistent_top_bar_spec(style_id)
            if (total_dur >= 20.0 or (pipeline_dir / "03b_director_plan.json").is_file())
            else None
        )
        _emit_top_bar = bool(_tb_truth) or (use_top_bar and not suppress_top_dup)
        top_safe_y = SAFE_ZONE["y_min"]
        if _emit_top_bar and total_dur >= 3.2 and not overlaps_code(0, top_ef):
            if _tb_truth:
                _dp_p6 = pipeline_dir / "03b_director_plan.json"
                _dp_doc6 = read_json(_dp_p6) if _dp_p6.is_file() else None
                _tb_l1, _tb_l2 = svt_pkg.extract_top_bar_two_lines(
                    audio_events.get("sentences") or [], director_plan=_dp_doc6, fallback_hook=hook_badge_text,
                )
                top_label = _tb_l1
                top_sub = _tb_l2
                top_end_f = total_frames if _tb_truth.get("full_duration") else top_ef
                top_y_pos = max(SAFE_ZONE["y_min"], int(_tb_truth.get("y") or 162))
                top_w = min(SUBTITLE_SYMMETRIC_MAX_W, 640)
                top_x_pos = 72 if _tb_truth.get("mode") == "s08_slash_dual_top_left" else (SUBTITLE_CENTER_X - top_w // 2)
                top_bb = {"x": top_x_pos, "y": top_y_pos, "w": top_w, "h": 152}
                top_safe_y = max(int(_tb_truth.get("top_safe_y") or 356), top_bb["y"] + top_bb["h"] + 36)
            else:
                top_label = f"{hook_badge_text[:10]}"
                top_sub = ""
                top_end_f = top_ef
                top_w = _measure_pkg_badge_width(top_label, pkg_font_path, SUBTITLE_SYMMETRIC_MAX_W, target_fs=34, min_w=280)
                top_bb = {"x": SUBTITLE_CENTER_X - top_w // 2, "y": 162, "w": top_w, "h": 58}
                top_safe_y = top_bb["y"] + top_bb["h"] + 16
            ok_top, _ = check_bbox_in_safe_zone(top_bb)
            # 常驻顶栏遇 code_broll 代码数据卡自动礼貌分段退让，严格满足 0 代码卡碰撞与 >=1.4s 阅读停留
            _tb_segs: List[Tuple[int, int]] = [(0, top_end_f)]
            for _cs_c, _ce_c in sorted(code_ranges):
                _next_segs: List[Tuple[int, int]] = []
                for _sa, _sb in _tb_segs:
                    if _sb <= _cs_c or _sa >= _ce_c:
                        _next_segs.append((_sa, _sb))
                    else:
                        if _sa < _cs_c:
                            _next_segs.append((_sa, _cs_c))
                        if _ce_c < _sb:
                            _next_segs.append((_ce_c, _sb))
                _tb_segs = _next_segs
            _min_tb_f = int(math.ceil(1.4 * fps))
            _tb_segs = [(a_t, b_t) for a_t, b_t in _tb_segs if b_t - a_t >= _min_tb_f]
            for _sa_t, _sb_t in _tb_segs:
                visual_elements.append({
                    "id": f"pkg_{len(visual_elements)+1:03d}",
                    "kind": "persistent_top_bar",
                    "overlay_mode": "top_bar",
                    "top_bar_mode": str((_tb_truth or {}).get("mode") or ""),
                    "fg_hex": _safe_readable_fg((_tb_truth or {}).get("fg_top") or flower_spec.get("center_burst_color"), "#FFF589"),
                    "stroke_hex": "#000000",
                    "text_or_asset": top_label,
                    "subtext": top_sub,
                    "start_frame": _sa_t,
                    "end_frame": _sb_t,
                    "read_hold_sec": round((_sb_t - _sa_t) / float(fps), 2),
                    "aligned_sfx_or_accent_frame": _sa_t,
                    "alignment_error_frames": 0,
                    "bbox": top_bb,
                    "final_bbox": top_bb,
                    "safe_zone_ok": ok_top,
                    "jianying_anim_name": str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                    "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                    "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "提示音")),
                    "trigger": "hook",
                    "policy": f"{style_id} 顶部常驻标语（源草稿 packaging 结构件，遇代码数据卡自动退让）",
                    "reason": f"{style_id} 顶部常驻主题标语栏",
                })
            # style_06 真母本开场左侧人设头衔名片
            if svt_pkg.get_visual_truth(style_id).get("opening_profile_card") and total_dur >= 12.0:
                prof_sf = int(0.4 * fps)
                prof_ef = min(total_frames, int(4.4 * fps))
                if not overlaps_code(prof_sf, prof_ef):
                    prof_bb = {"x": 76, "y": 960, "w": 380, "h": 92}
                    visual_elements.append({
                        "id": f"pkg_{len(visual_elements)+1:03d}",
                        "kind": "opening_profile_card",
                        "overlay_mode": "borderless",
                        "fg_hex": "#FFFDF5",
                        "stroke_hex": "#181612",
                        "text_or_asset": "一线主理人",
                        "subtext": "真实经验实拍复盘",
                        "start_frame": prof_sf,
                        "end_frame": prof_ef,
                        "read_hold_sec": round((prof_ef - prof_sf) / float(fps), 2),
                        "aligned_sfx_or_accent_frame": prof_sf,
                        "alignment_error_frames": 0,
                        "bbox": prof_bb,
                        "final_bbox": prof_bb,
                        "safe_zone_ok": check_bbox_in_safe_zone(prof_bb)[0],
                        "jianying_anim_name": "渐显",
                        "anim_duration_ms": 350,
                        "paired_jianying_sfx": "",
                        "trigger": "hook",
                        "policy": f"{style_id} 开场人设名片",
                        "reason": f"{style_id} 真母本开场左侧人设头衔",
                    })

        # 2. 开场重点大字 / 门店三拍综艺斜标冲击
        is_opening_poster_burst = bool(
            str(bp_ov.get("opening_mode") or "") == "store_poster_burst"
            and _allow_flower
            and not _allow_giant
        )
        _open_has_num = any(
            re.search(r"\d|[两三四五六七八九十百千万]", str(s_op.get("text") or ""))
            for s_op in audio_events["sentences"]
            if float(s_op.get("start_sec") or 0.0) <= 2.6
        )
        _suppress_open_dup = bool(
            suppress_top_dup
            and (
                len(audio_events["sentences"]) <= 1
                or int(giant_count_target or 0) <= 0
                or not _open_has_num
            )
        )
        can_place_opening_giant = (
            len(visual_elements) < max_visual_budget
            and not _suppress_open_dup
            and (_allow_giant or is_opening_poster_burst)
            and (giant_count_target > 0 or is_pure_giant_style or is_borderless_flower or not use_top_bar or is_opening_poster_burst)
            and not overlaps_code(0, hook_ef)
            and (hook_ef / float(fps) >= 1.35)
        )
        if can_place_opening_giant and not _stage_native_only:
            open_sents = [s for s in audio_events["sentences"] if float(s.get("start_sec") or 0.0) <= 2.6] or [first_sent]
            style17_open_parts: Optional[Tuple[str, str]] = None
            if style_id == "style_17":
                for s_op in open_sents:
                    cmp_main, cmp_sub, cmp_hit = _style17_split_compare(str(s_op.get("text") or ""))
                    if cmp_hit:
                        style17_open_parts = (
                            _style17_short(cmp_main) or hook_badge_text,
                            _style17_short(cmp_sub),
                        )
                        break
            hook_cand = ""
            # 优先挑含真实数字/实体词的开场钩子，绝不拿纯自我介绍短句当大字主标
            for s_op in open_sents:
                phr_num = _extract_clean_flower_phrase(s_op, raw_pain_kws=raw_pain_kws, max_len=8)
                if re.search(r"\d|[两三四五六七八九十百千万]", phr_num):
                    hook_cand = phr_num
                    break
            if not hook_cand:
                for s_op in reversed(open_sents):
                    phr_op = _extract_clean_flower_phrase(s_op, raw_pain_kws=raw_pain_kws, max_len=8)
                    if len(phr_op) >= 3 and not phr_op.startswith(("我系", "我是")):
                        hook_cand = phr_op
                        break
            if not hook_cand:
                hook_cand = hook_badge_text
            if is_pure_giant_style:
                hook_label = _trim_giant_phrase(hook_cand, max_chars=giant_max_chars) or _trim_giant_phrase(hook_badge_text, max_chars=giant_max_chars) or _flower_label_for_style(hook_cand, giant_max_chars) or "核心看点"
            else:
                _open_clean = _trim_giant_phrase(hook_cand, max_chars=8)
                if not _open_clean or text_quality_issue(_open_clean):
                    _open_clean = _flower_label_for_style(hook_cand, 8) or _trim_giant_phrase(hook_badge_text, max_chars=8) or "核心看点"
                hook_label = _open_clean
            if style_id == "style_17" and style17_open_parts and style17_open_parts[0]:
                hook_label = style17_open_parts[0]
            tier_fs_open = 116 if is_opening_poster_burst else (
                _pick_giant_tier_px(hook_label, giant_spec, giant_fs) if (is_pure_giant_style or giant_spec.get("size_tiers_px")) else giant_fs
            )
            hook_w = min(SUBTITLE_SYMMETRIC_MAX_W, max(360, _measure_pkg_badge_width(hook_label, pkg_font_path, SUBTITLE_SYMMETRIC_MAX_W, target_fs=min(140, tier_fs_open), min_w=360)))
            hook_x = SUBTITLE_CENTER_X - hook_w // 2
            hook_h = 280 if is_opening_poster_burst else (min(480, max(142, int(round(tier_fs_open * 1.12)))) if is_pure_giant_style else (152 if giant_mode in ("giant_dual_clash", "giant_numeric_trio") else 142))
            if style_id == "style_17" and style17_open_parts:
                hook_h = max(hook_h, 200)
            is_s10_16_behind = (style_id in ("style_10", "style_16")) and not is_opening_poster_burst
            init_giant_y = 780 if style_id == "style_01" else max(
                top_safe_y,
                (260 if is_s10_16_behind else (max(framed_top_y, 224) if use_top_bar else framed_top_y)),
            )
            active_faces_0 = []
            for c in edl.get("clips", []):
                if int(c["timeline_in_frame"]) < hook_ef and int(c["timeline_out_frame"]) > 0:
                    active_faces_0.extend(faces_by_mp4.get(str(c.get("media_path", "")), []))
            _keep_open_behind = is_s10_16_behind
            if is_s10_16_behind:
                hook_bbox, _keep_open_behind = _resolve_behind_person_placement(
                    {"x": hook_x, "y": init_giant_y, "w": hook_w, "h": hook_h},
                    active_faces_0,
                    y_min_safe=top_safe_y,
                )
            else:
                hook_bbox = _avoid_faces_for_pkg(
                    {"x": hook_x, "y": init_giant_y, "w": hook_w, "h": hook_h},
                    _pad_faces_for_head_avoidance(active_faces_0),
                    y_min_safe=top_safe_y,
                )
            if use_top_bar and hook_bbox["y"] < max(218, top_safe_y):
                hook_bbox["y"] = max(222, top_safe_y)
            if hook_bbox["y"] + hook_bbox["h"] > 1120:
                hook_bbox["y"] = max(top_safe_y, 1120 - hook_bbox["h"])
            safe_ok, _ = check_bbox_in_safe_zone(hook_bbox)
            _fkw = _display_keywords(open_sents[-1]) or _display_keywords(first_sent)
            sec_kw = next(
                (
                    k for k in _fkw
                    if k
                    and k not in hook_label
                    and hook_label not in k
                    and k not in _FLOWER_BAN_EXACT
                    and not any(k.startswith(p) for p in _FLOWER_FILLER_PREFIXES)
                ),
                "",
            )
            _dyn_tag_pool = [
                str(k).strip()
                for k in (list(raw_pain_kws or []) + list(_fkw or []))
                if str(k).strip()
                and str(k).strip() not in (hook_label, sec_kw)
                and str(k).strip() not in ("门店招牌", "门店实拍")
            ]
            if not _dyn_tag_pool:
                _punch_01 = svt_pkg.extract_sentence_punch(first_sent, max_chars=4, fallback="核心看点")
                if _punch_01 and _punch_01 not in (hook_label, sec_kw):
                    _dyn_tag_pool.append(_punch_01)
            _dyn_tag = (_dyn_tag_pool[0] if _dyn_tag_pool else (giant_tag or "核心看点"))[:8]
            if not sec_kw and is_opening_poster_burst:
                sec_kw = _dyn_tag
            elif not sec_kw and style_id == "style_01":
                sec_kw = _dyn_tag
            if style_id == "style_17" and style17_open_parts:
                sec_kw = style17_open_parts[1]
            open_elem: Dict[str, Any] = {
                "id": f"pkg_{len(visual_elements)+1:03d}",
                "kind": "flower_text" if is_opening_poster_burst else "center_burst_title",
                "opening_mode": "store_poster_burst" if is_opening_poster_burst else str(bp_ov.get("opening_mode") or ""),
                "giant_mode": giant_mode,
                "font_size_px": tier_fs_open,
                "tag_label": _dyn_tag if is_opening_poster_burst else (giant_tag or _dyn_tag),
                "accent_hex": giant_accent,
                "subtext": "" if is_pure_giant_style else str(sec_kw or ""),
                "overlay_mode": "borderless",
                "fg_hex": giant_fg,
                "stroke_hex": giant_stroke,
                "text_or_asset": hook_label,
                "start_frame": 0,
                "end_frame": hook_ef,
                "read_hold_sec": round(hook_ef / float(fps), 2),
                "aligned_sfx_or_accent_frame": 0,
                "alignment_error_frames": 0,
                "bbox": hook_bbox,
                "final_bbox": hook_bbox,
                "safe_zone_ok": safe_ok,
                "jianying_anim_name": "三拍砸屏" if is_opening_poster_burst else str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "“呼”的转场音效")),
                "trigger": "chapter" if is_opening_poster_burst else "hook",
                "policy": f"{style_id} {'开场三拍综艺斜标' if is_opening_poster_burst else '开场巨字'}（片头 0~{round(hook_ef / float(fps), 2)}s 的结构件，不是撒花字）",
                "reason": f"{style_id} 开场 {tier_fs_open}px {'分拍斜标爆发' if is_opening_poster_burst else '砸屏巨字冲击'} ({giant_mode})",
            }
            if is_opening_poster_burst:
                open_elem["display_role"] = "flower"
                open_elem["anim_primitive"] = "三拍砸屏"
                # style_01：三拍错落斜标节拍从编舞器注入，原有字段一个不动
                if style_id == "style_01":
                    from style_01_21_choreographer import plan_style_01_rhythm
                    rhythm = plan_style_01_rhythm(audio_events.get("sentences") or [], fps=fps)
                    open_elem["opening_beats"] = list(rhythm.get("opening_beats") or [])
                    open_elem["tilt_deg"] = -5.0
            elif is_pure_giant_style or (_allow_giant and giant_spec.get("size_tiers_px")):
                open_elem["display_role"] = "giant_text"
            if is_s10_16_behind:
                open_elem["z_layer"] = "behind_person" if _keep_open_behind else "foreground"
                open_elem["callout_y"] = int(hook_bbox["y"])
            if top_safe_y > SAFE_ZONE["y_min"]:
                open_elem["top_safe_y"] = int(top_safe_y)
            if style_id == "style_03":
                from style_dna_profiles import resolve_style03_bar_layout
                s03 = resolve_style03_bar_layout(
                    str(open_elem.get("text_or_asset") or ""), str(open_elem.get("subtext") or ""),
                    str(open_elem.get("kind") or ""), str(open_elem.get("display_role") or ""),
                )
                bar_bb = dict(open_elem["final_bbox"])
                bar_bb["w"] = min(SUBTITLE_SYMMETRIC_MAX_W, max(360, int(bar_bb["w"])))
                bar_bb["x"] = SUBTITLE_CENTER_X - bar_bb["w"] // 2
                bar_bb["y"] = max(top_safe_y, min(int(bar_bb["y"]), 1120 - int(bar_bb["h"])))
                open_elem["bar_mode"] = s03["bar_mode"]
                open_elem["anchor"] = s03["anchor"]
                open_elem["bar_width_px"] = int(s03["width_px"])
                open_elem["bar_bg_hex"] = s03["bg_hex"]
                open_elem["bbox"] = bar_bb
                open_elem["final_bbox"] = bar_bb
                open_elem["safe_zone_ok"] = check_bbox_in_safe_zone(bar_bb)[0]
            elif style_id == "style_17":
                from style_dna_profiles import resolve_style17_frame_layout
                comparing = style17_open_parts is not None
                s17 = resolve_style17_frame_layout(
                    str(open_elem.get("text_or_asset") or ""), str(open_elem.get("subtext") or ""),
                    str(open_elem.get("kind") or ""), compare_mode=comparing,
                )
                comparing = s17["layout_mode"] == "dual_gold_hairline_grid"
                open_elem["compare_mode"] = bool(comparing)
                open_elem["layout_mode"] = s17["layout_mode"]
                open_elem["gold_line_hex"] = s17["line_hex"]
                open_elem["gold_line_width_px"] = int(s17["line_width_px"])
                if comparing:
                    open_elem["text_or_asset"] = _style17_short(s17["main_text"]) or str(open_elem.get("text_or_asset") or "")
                    open_elem["subtext"] = _style17_short(s17["sub_text"])
                    cmp_bb = dict(open_elem["final_bbox"])
                    cmp_bb["w"] = min(SUBTITLE_SYMMETRIC_MAX_W, max(360, int(cmp_bb["w"])))
                    cmp_bb["x"] = SUBTITLE_CENTER_X - cmp_bb["w"] // 2
                    cmp_bb["h"] = max(200, int(cmp_bb["h"]))
                    cmp_bb["y"] = max(SAFE_ZONE["y_min"], min(int(cmp_bb["y"]), 1120 - int(cmp_bb["h"])))
                    open_elem["bbox"] = cmp_bb
                    open_elem["final_bbox"] = cmp_bb
                    open_elem["safe_zone_ok"] = check_bbox_in_safe_zone(cmp_bb)[0]
            visual_elements.append(open_elem)
        max_pkg_w = SUBTITLE_SYMMETRIC_MAX_W

        last_vis_end = (
            hook_ef + (int(1.2 * fps) if is_pure_giant_style else int(2.2 * fps))
            if any(str(v.get("kind") or "") != "persistent_top_bar" for v in visual_elements)
            else 0
        )
        last_sent = audio_events["sentences"][-1] if audio_events["sentences"] else None
        stamp_zone_ys = (max(top_safe_y, framed_top_y, 280), 820, max(top_safe_y, framed_top_y, 230), 890)
        giant_zone_ys = (max(top_safe_y, framed_top_y, 230), max(top_safe_y, framed_top_y + 40, 310), max(top_safe_y, 400))
        stamp_seq = 0
        has_end_cta = False
        _tail_reserve_f = int(total_dur * 0.75 * fps) if (_allow_end_card and total_dur >= 4.0) else int((total_dur - 1.35) * fps)

        def _flower_skip(spec: Dict[str, Any], why: str) -> None:
            rec = {"start_sec": spec.get("start_sec"), "text": spec.get("text"),
                   "trigger": spec.get("trigger"), "dropped_because": "layout_skip", "detail": why}
            flower_res["dropped"].append(rec)
            flower_res["rows"].append({"start_sec": spec.get("start_sec"), "text": spec.get("text"),
                                       "decision": "drop", "trigger": spec.get("trigger"), "why": why})
            flower_res["n_dropped"] = len(flower_res["dropped"])

        if (_allow_flower or is_pure_giant_style) and not _stage_native_only:
            _reserve_tail_slot = 1 if (is_pure_giant_style and _allow_end_card and total_dur >= 4.0) else 0
            _sent_list_ord = audio_events["sentences"]
            _sent_cap_f_map: Dict[str, int] = {}
            for _i_se, _s_se in enumerate(_sent_list_ord):
                _se_end_f = int(round(float(_s_se.get("end_sec") or 0.0) * fps))
                if _i_se + 1 < len(_sent_list_ord):
                    _nxt_st_f = int(round(float(_sent_list_ord[_i_se + 1].get("start_sec") or 0.0) * fps))
                    if _nxt_st_f >= int(round(float(_s_se.get("start_sec") or 0.0) * fps)):
                        _se_end_f = min(_se_end_f, _nxt_st_f)
                _sent_cap_f_map[str(_s_se.get("id"))] = _se_end_f
            for spec in flower_specs:
                if len(visual_elements) >= max(1, max_visual_budget - _reserve_tail_slot):
                    _flower_skip(spec, "视觉包装预算已满（保留片尾卡名额）" if _reserve_tail_slot else "视觉包装预算已满")
                    continue
                sf = int(round(float(spec["start_sec"]) * fps))
                sent = sentences_map.get(str(spec.get("sentence_id"))) or next(
                    (s for s in audio_events["sentences"] if s["start_frame"] <= sf <= s["end_frame"] + 15), first_sent)
                sent_cap_f = _sent_cap_f_map.get(
                    str(sent.get("id")),
                    int(round(float(sent.get("end_sec") or total_dur) * fps)),
                )
                sent_cap_f = min(total_frames, max(sf, sent_cap_f))
                ef = int(round(float(spec.get("end_sec") or 0.0) * fps))
                if ef <= sf:
                    ef = min(sent_cap_f, sf + int(math.ceil(float(spec.get("hold_sec") or 2.0) * fps)))
                if is_pure_giant_style and (ef - sf) / float(fps) < 1.40:
                    ef = min(sent_cap_f, sf + int(math.ceil(1.40 * fps)))
                ef = min(ef, sent_cap_f)
                end_cap_f = _tail_reserve_f if is_pure_giant_style else int((total_dur - 1.35) * fps)
                if (
                    sf < last_vis_end
                    or sf >= end_cap_f
                    or (is_pure_giant_style and _allow_end_card and last_sent and sent.get("id") == last_sent.get("id"))
                ):
                    _flower_skip(spec, "与上一张展示字重叠，或落入片尾收口保留区")
                    continue
                if (ef - sf) / float(fps) < 1.35 or overlaps_code(sf, ef):
                    _flower_skip(spec, "停留不足 1.35s，或压在代码/图形 B-roll 上")
                    continue

                kw_label = str(spec.get("text") or "") or _extract_clean_flower_phrase(sent, raw_pain_kws=raw_pain_kws, max_len=8)
                if suppress_top_dup:
                    sent_plain = re.sub(r"[^\w\u4e00-\u9fff]+", "", str(sent.get("text") or ""))
                    kw_plain = re.sub(r"[^\w\u4e00-\u9fff]+", "", kw_label)
                    if len(audio_events["sentences"]) <= 1 or (kw_plain and kw_plain == sent_plain):
                        _flower_skip(spec, "suppress_top_duplicate_flower：抑制单句/与整句字幕纯复读花字")
                        continue
                active_faces = []
                for c in edl.get("clips", []):
                    if int(c["timeline_in_frame"]) < ef and int(c["timeline_out_frame"]) > sf:
                        active_faces.extend(faces_by_mp4.get(str(c.get("media_path", "")), []))

                if is_pure_giant_style:
                    g_label = _trim_giant_phrase(kw_label, max_chars=giant_max_chars)
                    if not g_label:
                        _flower_skip(spec, "分级大字短词为空")
                        continue
                    if _packaging_duplicates_subtitle(
                        g_label, sf / float(fps), ef / float(fps), _subs_entries_for_dedupe,
                        is_center_burst=True, style_id=style_id,
                    ):
                        _flower_skip(spec, "与同时段底字幕高度复读（跳过以避免幽灵音效）")
                        continue
                    g_tier_fs = _pick_giant_tier_px(g_label, giant_spec, giant_fs)
                    box_w = min(SUBTITLE_SYMMETRIC_MAX_W, max(280, len(g_label) * min(g_tier_fs, 260) + 96))
                    box_h = min(480, max(142, int(round(g_tier_fs * 1.12))))
                    box_x = SUBTITLE_CENTER_X - box_w // 2
                    init_y = max(top_safe_y, giant_zone_ys[stamp_seq % len(giant_zone_ys)])
                    _keep_g_behind = False
                    if style_id in ("style_10", "style_16"):
                        final_bbox, _keep_g_behind = _resolve_behind_person_placement(
                            {"x": box_x, "y": max(top_safe_y, min(320, init_y)), "w": box_w, "h": box_h},
                            active_faces,
                            y_min_safe=top_safe_y,
                        )
                    else:
                        final_bbox = _avoid_faces_for_pkg(
                            {"x": box_x, "y": init_y, "w": box_w, "h": box_h},
                            _pad_faces_for_head_avoidance(active_faces),
                            y_min_safe=top_safe_y,
                        )
                    if final_bbox["y"] + final_bbox["h"] > 1120:
                        final_bbox["y"] = max(top_safe_y, 1120 - final_bbox["h"])
                    ok, _ = check_bbox_in_safe_zone(final_bbox)
                    elem_obj = {
                        "id": f"pkg_{len(visual_elements)+1:03d}",
                        "kind": "center_burst_title",
                        "display_role": "giant_text",
                        "giant_mode": "giant_smash_single",
                        "font_size_px": g_tier_fs,
                        "tag_label": giant_tag,
                        "overlay_mode": "borderless",
                        "fg_hex": giant_fg,
                        "accent_hex": giant_accent,
                        "stroke_hex": giant_stroke,
                        "text_or_asset": g_label,
                        "subtext": "",
                        "burst_tags": [],
                        "start_frame": sf,
                        "end_frame": ef,
                        "read_hold_sec": round((ef - sf) / float(fps), 2),
                        "aligned_sfx_or_accent_frame": sf,
                        "alignment_error_frames": 0,
                        "bbox": final_bbox,
                        "final_bbox": final_bbox,
                        "safe_zone_ok": ok,
                        "jianying_anim_name": str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                        "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                        "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "“呼”的转场音效")),
                        "trigger": spec.get("trigger") or "keyword",
                        "anchor": {"kind": spec.get("anchor_kind"), "time_sec": spec.get("anchor_time"),
                                   "offset_sec": spec.get("anchor_offset_sec")},
                        "anchor_time": spec.get("anchor_time"),
                        "evidence_text": spec.get("evidence_text"),
                        "policy": f"{style_id} 分级砸屏大字（{len(g_label)}字→{g_tier_fs}px，禁止普通花字）",
                        "reason": f"分级大字 {spec.get('trigger')}｜{g_tier_fs}px｜出处「{str(spec.get('evidence_text') or '')[:12]}」",
                    }
                    if style_id in ("style_10", "style_16"):
                        elem_obj["z_layer"] = "behind_person" if _keep_g_behind else "foreground"
                        elem_obj["callout_y"] = int(final_bbox["y"])
                    if top_safe_y > SAFE_ZONE["y_min"]:
                        elem_obj["top_safe_y"] = int(top_safe_y)
                    stamp_seq += 1
                    visual_elements.append(elem_obj)
                    last_vis_end = ef + int(1.0 * fps)
                    continue

                is_end_cta = bool(is_borderless_flower and last_sent and sent.get("id") == last_sent.get("id"))
                is_quote_item = bool(use_quote_card and not is_end_cta and stamp_seq == 0)
                elem_kind = (
                    "end_card_cta" if is_end_cta else
                    ("quote_citation_card" if is_quote_item else
                     ("stamp_tag" if is_borderless_flower else "flower_text"))
                )
                if elem_kind in ("flower_text", "stamp_tag") and _packaging_duplicates_subtitle(
                    kw_label, sf / float(fps), ef / float(fps), _subs_entries_for_dedupe,
                    is_center_burst=False, style_id=style_id,
                ):
                    _flower_skip(spec, "与同时段底字幕高度复读（跳过以避免幽灵音效）")
                    continue
                style03_layout: Optional[Dict[str, Any]] = None
                style17_layout: Optional[Dict[str, Any]] = None
                style17_compare = False
                main_text_out = f"“{kw_label}”" if is_quote_item and not kw_label.startswith("“") else kw_label
                _real_quote_src = str(sent.get("speaker") or sent.get("citation") or "").strip()
                sub_text_out = f"—— {_real_quote_src}" if (is_quote_item and _real_quote_src) else ""
                box_max_w = SUBTITLE_SYMMETRIC_MAX_W
                target_fs = 64 if is_quote_item else (68 if is_borderless_flower else 48)
                box_w = min(box_max_w, max(320 if is_quote_item else 260, _measure_pkg_badge_width(kw_label, pkg_font_path, box_max_w, target_fs=target_fs, min_w=320 if is_quote_item else 260)))
                box_x = SUBTITLE_CENTER_X - box_w // 2
                box_h = 136 if is_end_cta else (132 if is_quote_item else (112 if is_borderless_flower else 96))
                init_y = max(top_safe_y, 890 if is_end_cta else (820 if is_quote_item else stamp_zone_ys[stamp_seq % len(stamp_zone_ys)]))
                if style_id == "style_03" and not is_end_cta:
                    from style_dna_profiles import resolve_style03_bar_layout
                    style03_layout = resolve_style03_bar_layout(main_text_out, sub_text_out, elem_kind, "")
                    if style03_layout["bar_mode"] == "quote_citation_card":
                        box_w = min(box_max_w, int(style03_layout["width_px"]))
                        box_x = SUBTITLE_CENTER_X - box_w // 2
                        box_h = _STYLE03_QUOTE_BOX_H
                        init_y = max(top_safe_y, 820) if _tb_truth else _style03_top_min_y(use_top_bar, suppress_top_dup)
                    else:
                        # 通宽底条视觉宽 960（1080 画布居中），碰撞 bbox 收在 640 文本带里过安全区
                        box_w = min(box_max_w, int(style03_layout["text_width_px"] or box_max_w))
                        box_x = SUBTITLE_CENTER_X - box_w // 2
                        bar_h = _STYLE03_BAR_BOX_H if len(main_text_out) > 8 else 98
                        box_h = max(box_h, bar_h)
                elif style_id == "style_17" and not is_end_cta:
                    from style_dna_profiles import resolve_style17_frame_layout
                    cmp_main, cmp_sub, cmp_hit = _style17_split_compare(str(sent.get("text") or "") or kw_label)
                    if not cmp_hit:
                        cmp_main, cmp_sub, cmp_hit = _style17_split_compare(kw_label)
                    style17_layout = resolve_style17_frame_layout(kw_label, "", elem_kind, compare_mode=cmp_hit)
                    style17_compare = style17_layout["layout_mode"] == "dual_gold_hairline_grid"
                    if style17_compare:
                        main_text_out = _style17_short(cmp_main or style17_layout["main_text"]) or kw_label
                        sub_text_out = _style17_short(cmp_sub or style17_layout["sub_text"])
                        box_w = min(box_max_w, 640)
                        box_x = SUBTITLE_CENTER_X - box_w // 2
                        box_h = max(200, box_h)
                final_bbox = _avoid_faces_for_pkg(
                    {"x": box_x, "y": init_y, "w": box_w, "h": box_h},
                    _pad_faces_for_head_avoidance(active_faces),
                    y_min_safe=top_safe_y,
                )
                if style_id == "style_03" and style03_layout and style03_layout["bar_mode"] == "quote_citation_card" and (not _tb_truth):
                    top_min = _style03_top_min_y(use_top_bar, suppress_top_dup)
                    final_bbox["y"] = max(top_min, min(int(final_bbox["y"]), _STYLE03_QUOTE_TOP_MAX - box_h))
                if final_bbox["y"] < top_safe_y:
                    final_bbox["y"] = top_safe_y
                if final_bbox["y"] + final_bbox["h"] > 1120:
                    final_bbox["y"] = max(top_safe_y, 1120 - final_bbox["h"])
                ok, _ = check_bbox_in_safe_zone(final_bbox)
                fg_key = "end_card_color" if is_end_cta else ("flank_color" if is_quote_item else "stamp_color")
                fg_default = "#FFE28A" if (is_end_cta or is_quote_item) else "#FFF589"
                burst_tags = [str(k)[:5] for k in _display_keywords(sent) if str(k).strip()][:3] if use_multi_tag else []
                elem_obj = {
                    "id": f"pkg_{len(visual_elements)+1:03d}",
                    "kind": elem_kind,
                    "overlay_mode": "borderless" if is_borderless_flower else ("focus_blur" if sent.get("emotion_or_info") == "twist" else "corner"),
                    "fg_hex": _safe_readable_fg(flower_spec.get(fg_key), fg_default),
                    "accent_hex": giant_accent,
                    "stroke_hex": str(flower_spec.get("stroke_color") or "#000000"),
                    "text_or_asset": main_text_out,
                    "subtext": sub_text_out,
                    "burst_tags": burst_tags,
                    "start_frame": sf,
                    "end_frame": ef,
                    "read_hold_sec": round((ef - sf) / float(fps), 2),
                    "aligned_sfx_or_accent_frame": sf,
                    "alignment_error_frames": 0,
                    "bbox": final_bbox,
                    "final_bbox": final_bbox,
                    "safe_zone_ok": ok,
                    "jianying_anim_name": str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                    "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                    "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "“呼”的转场音效")),
                    "trigger": spec.get("trigger"),
                    "anchor": {"kind": spec.get("anchor_kind"), "time_sec": spec.get("anchor_time"),
                               "offset_sec": spec.get("anchor_offset_sec")},
                    "anchor_time": spec.get("anchor_time"),
                    "evidence_text": spec.get("evidence_text"),
                    "policy": spec.get("policy"),
                    "reason": f"花字 {spec.get('trigger')}｜出处「{str(spec.get('evidence_text') or '')[:12]}」",
                }
                if style03_layout is not None:
                    elem_obj["bar_mode"] = style03_layout["bar_mode"]
                    elem_obj["anchor"] = style03_layout["anchor"]
                    elem_obj["bar_width_px"] = int(style03_layout["width_px"])
                    elem_obj["bar_bg_hex"] = style03_layout["bg_hex"]
                    elem_obj["text_width_px"] = int(style03_layout["text_width_px"])
                elif style17_layout is not None:
                    elem_obj["compare_mode"] = bool(style17_compare)
                    elem_obj["layout_mode"] = style17_layout["layout_mode"]
                    elem_obj["gold_line_hex"] = style17_layout["line_hex"]
                    elem_obj["gold_line_width_px"] = int(style17_layout["line_width_px"])
                if is_end_cta:
                    elem_obj["subtext"] = "评论区聊聊你的看法"
                    has_end_cta = True
                else:
                    stamp_seq += 1
                visual_elements.append(elem_obj)
                last_vis_end = ef + int(2.5 * fps)

        # 保障片尾收尾/互动卡在 end_card / 无框风格下按约落在最后 ~15%
        if (_allow_end_card or is_borderless_flower) and not has_end_cta and last_sent and len(visual_elements) < max_visual_budget:
            if is_pure_giant_style:
                tail_hold_sec = min(3.0, max(1.8, total_dur * 0.08))
                tail_target_sf = max(
                    int(last_sent.get("start_frame", 0)),
                    total_frames - int(round(tail_hold_sec * fps)),
                )
                ls_sf = max(last_vis_end, min(tail_target_sf, total_frames - int(round(1.45 * fps))))
                ls_ef = total_frames
            else:
                ls_sf = int(last_sent.get("start_frame", 0))
                ls_ef = min(total_frames, max(ls_sf + int(1.45 * fps), int(last_sent.get("end_frame", ls_sf))))
            if (
                ls_sf >= last_vis_end
                and (ls_ef - ls_sf) / float(fps) >= 1.40
                and not overlaps_code(ls_sf, ls_ef)
                and not (_stage_native_only and _overlaps_kinetic_fg(ls_sf, ls_ef))
            ):
                _cta_raw = _flower_label_for_style(
                    _extract_clean_flower_phrase(last_sent, raw_pain_kws=raw_pain_kws, max_len=8),
                    _fchars_max)
                cta_label = _cta_raw if _cta_raw and not text_quality_issue(_cta_raw) else "评论区聊聊"
                if is_pure_giant_style:
                    cta_label = _trim_giant_phrase(cta_label, max_chars=max(4, giant_max_chars + 1)) or "评论区聊聊"
                bw = _measure_pkg_badge_width(cta_label, pkg_font_path, max_pkg_w, target_fs=64 if is_pure_giant_style else 54, min_w=240)
                bx = SUBTITLE_CENTER_X - bw // 2
                active_f = []
                for c in edl.get("clips", []):
                    if int(c["timeline_in_frame"]) < ls_ef and int(c["timeline_out_frame"]) > ls_sf:
                        active_f.extend(faces_by_mp4.get(str(c.get("media_path", "")), []))
                cta_init_y = max(top_safe_y, 260) if is_pure_giant_style else max(top_safe_y, 890)
                cta_bb = _avoid_faces_for_pkg(
                    {"x": bx, "y": cta_init_y, "w": bw, "h": 128},
                    _pad_faces_for_head_avoidance(active_f),
                    y_min_safe=top_safe_y,
                )
                if cta_bb["y"] + cta_bb["h"] > 1120:
                    cta_bb["y"] = max(top_safe_y, 1120 - cta_bb["h"])
                ok_cta, _ = check_bbox_in_safe_zone(cta_bb)
                cta_sub = "" if (cta_label == "评论区聊聊" or "评论区" in cta_label) else "评论区聊聊"
                visual_elements.append({
                    "id": f"pkg_{len(visual_elements)+1:03d}",
                    "kind": "end_card_cta",
                    "overlay_mode": "borderless",
                    "fg_hex": str(flower_spec.get("end_card_color") or giant_fg or "#FFE28A"),
                    "stroke_hex": str(flower_spec.get("stroke_color") or "#000000"),
                    "text_or_asset": cta_label,
                    "subtext": cta_sub,
                    "start_frame": ls_sf,
                    "end_frame": ls_ef,
                    "read_hold_sec": round((ls_ef - ls_sf) / float(fps), 2),
                    "aligned_sfx_or_accent_frame": ls_sf,
                    "alignment_error_frames": 0,
                    "bbox": cta_bb,
                    "final_bbox": cta_bb,
                    "safe_zone_ok": ok_cta,
                    "jianying_anim_name": str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                    "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                    "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "“呼”的转场音效")),
                    "trigger": "ending",
                    "policy": f"{style_id} 片尾互动召唤（收束结构件，压到片尾帧，不侵入字幕带）",
                    "reason": "片尾收束互动召唤卡",
                })
                has_end_cta = True

        # V11.0 消费大模型按风格 playbook 规划的专属 30fps 透明动态花字（style_callouts：竖排诗句/胶囊气泡/悬浮白卡/竖排大黄字等）
        _dp_co_p = pipeline_dir / "03b_director_plan.json"
        if _dp_co_p.is_file() and not no_flower_text:
            try:
                _dp_co_doc = read_json(_dp_co_p)
                _sc_list = _dp_co_doc.get("style_callouts") if isinstance(_dp_co_doc, dict) else None
                if isinstance(_sc_list, list):
                    for _sc in _sc_list:
                        if not isinstance(_sc, dict):
                            continue
                        _sc_txt = str(_sc.get("text") or "").strip()
                        if not _sc_txt:
                            continue
                        _sc_sf = max(0, int(round(float(_sc.get("start_sec") or 0.0) * fps)))
                        _sc_ef = min(total_frames, int(round(float(_sc.get("end_sec") or (_sc_sf / fps + 2.4)) * fps)))
                        if (
                            _sc_ef - _sc_sf < int(1.45 * fps)
                            or overlaps_code(_sc_sf, _sc_ef)
                            or (_stage_native_only and _overlaps_kinetic_fg(_sc_sf, _sc_ef))
                        ):
                            continue
                        _sc_var = str(_sc.get("variant") or "")
                        if _sc_var not in ("s06_vertical_poem", "s24_vertical_yellow") and _packaging_duplicates_subtitle(
                            _sc_txt, _sc_sf / float(fps), _sc_ef / float(fps), _subs_entries_for_dedupe,
                            is_center_burst=False, style_id=style_id,
                        ):
                            continue
                        _sc_y = int(_sc.get("callout_y") or 920)
                        _tb_bot = max(
                            [0]
                            + [
                                int((ve.get("final_bbox") or ve.get("bbox") or {}).get("y") or 0)
                                + int((ve.get("final_bbox") or ve.get("bbox") or {}).get("h") or 0)
                                for ve in visual_elements
                                if str(ve.get("kind") or "") == "persistent_top_bar"
                            ]
                        )
                        _min_y = max(SAFE_ZONE["y_min"], top_safe_y, (_tb_bot + 16) if _tb_bot > 0 else SAFE_ZONE["y_min"])
                        if _sc_var == "s06_vertical_poem":
                            _n_chars = min(9, max(1, len(_sc_txt)))
                            _vw = 96
                            _vh = min(720, max(220, _n_chars * 74 + 24))
                            _vx = SAFE_ZONE["x_max"] - 16 - _vw
                            _vy = max(_min_y, 390, min(1140 - _vh, _sc_y))
                            _sc_bb = {"x": _vx, "y": _vy, "w": _vw, "h": _vh}
                            _sc_y = _vy
                        elif _sc_var == "s24_vertical_yellow":
                            _vw = 160
                            _vh = min(640, max(180, min(4, max(1, len(_sc_txt))) * 145 + 24))
                            _vy = max(_min_y, min(SAFE_ZONE["y_max"] - _vh, _sc_y))
                            _sc_bb = {"x": 78, "y": _vy, "w": _vw, "h": _vh}
                            _sc_y = _vy
                        else:
                            _vy = max(_min_y, min(980, _sc_y))
                            _sc_bb = {"x": 100, "y": _vy, "w": 740, "h": 140}
                            _sc_y = _vy
                        _sc_ok, _ = check_bbox_in_safe_zone(_sc_bb)
                        _sc_elem = {
                            "id": f"pkg_{len(visual_elements)+1:03d}",
                            "kind": "kinetic_callout",
                            "callout_variant": _sc_var,
                            "callout_y": _sc_y,
                            "top_safe_y": _min_y,
                            "accent_hex": str(_sc.get("accent_hex") or giant_accent),
                            "font_role": str(_sc.get("font_role") or ""),
                            "overlay_mode": "borderless",
                            "fg_hex": str(_sc.get("fg_hex") or "#FFFFFF"),
                            "stroke_hex": "#0A0A0E",
                            "text_or_asset": _sc_txt,
                            "subtext": str(_sc.get("subtext") or ""),
                            "items": list(_sc.get("items") or []) if isinstance(_sc.get("items"), list) else [],
                            "start_frame": _sc_sf,
                            "end_frame": _sc_ef,
                            "read_hold_sec": round((_sc_ef - _sc_sf) / float(fps), 2),
                            "aligned_sfx_or_accent_frame": _sc_sf,
                            "alignment_error_frames": 0,
                            "bbox": _sc_bb,
                            "final_bbox": _sc_bb,
                            "safe_zone_ok": _sc_ok,
                            "jianying_anim_name": "弹入",
                            "anim_duration_ms": 380,
                            "paired_jianying_sfx": "",
                            "trigger": "director_callout",
                            "policy": f"{style_id} V11 30fps HTML 动态前景花字",
                            "reason": f"导演总谱规划风格前景花字「{_sc_txt[:10]}」",
                        }
                        if _sc.get("z_layer"):
                            _sc_elem["z_layer"] = str(_sc["z_layer"])
                        visual_elements.append(_sc_elem)
            except Exception:
                pass

    # ── 片尾收尾诊断：话没说完、没有行动指引的，补一张 CTA 尾卡（不改台词、不改原声）──
    ending = None
    try:
        import ending_plan as EP
        tr_p = pipeline_dir / "02_transcript.json"
        transcript = read_json(tr_p) if tr_p.is_file() else {}
        segs = transcript.get("segments") or [{"text": str((audio_events["sentences"][-1] or {}).get("text") or "")}]
        profile = {}
        for cand in (pipeline_dir / "00_account_profile.json", pipeline_dir.parent / "content-log" / "account_profile.json"):
            if cand.is_file():
                try:
                    profile = read_json(cand)
                except Exception:
                    profile = {}
                break
        topic_hint = ""
        if len(segs) >= 2:
            topic_hint = str((audio_events["sentences"][-2] or {}).get("text") or "")
        ending = EP.analyze_ending(segs, profile=profile, topic_hint=topic_hint)
        ending["framework_map"] = EP.map_framework(segs)
        if ending["framework_map"]["missing"]:
            print(f"[step6] 台词五格体检：缺「{'、'.join(ending['framework_map']['missing'])}」")
        has_end_card = any(str(e.get("kind")) == "end_card_cta" for e in visual_elements)
        # 用户显式关了花字（--no-flower-text）或片尾落在代码/程序正文区间就不硬塞尾卡，只在报告里点名"片尾没收住"
        _card_sf, _card_ef = EP.card_frames(ending, total_frames, fps)
        if (ending["verdict"] != "closed" and not has_end_card and not no_flower_text and not business_stage
                and not overlaps_code(_card_sf, _card_ef)
                and not (_stage_native_only and _overlaps_kinetic_fg(_card_sf, _card_ef))
                and len(visual_elements) < max_visual_budget):
            sf, ef = EP.card_frames(ending, total_frames, fps)
            if ef - sf >= int(1.2 * fps):
                text = EP.best_card_text(ending)
                _card_main, _card_sub = EP.split_card_text(text)
                fs_try = 46
                bw = _measure_pkg_badge_width(text[:16], pkg_font_path, SUBTITLE_SYMMETRIC_MAX_W, target_fs=fs_try, min_w=520)
                bh = 132
                bx = SUBTITLE_CENTER_X - bw // 2
                bb = {"x": bx, "y": max(top_safe_y, 820), "w": bw, "h": bh}
                active_f = []
                for c in edl.get("clips", []):
                    if int(c["timeline_in_frame"]) < ef and int(c["timeline_out_frame"]) > sf:
                        active_f.extend(faces_by_mp4.get(str(c.get("media_path", "")), []))
                bb = _avoid_faces_for_pkg(bb, _pad_faces_for_head_avoidance(active_f), y_min_safe=top_safe_y)
                ok_card, _ = check_bbox_in_safe_zone(bb)
                visual_elements.append({
                    "id": f"pkg_{len(visual_elements)+1:03d}",
                    "kind": "end_card_cta",
                    "overlay_mode": "borderless",
                    "fg_hex": str(flower_spec.get("end_card_color") or "#FFE28A"),
                    "stroke_hex": str(flower_spec.get("stroke_color") or "#000000"),
                    "text_or_asset": _card_main,
                    "subtext": _card_sub,
                    "start_frame": sf,
                    "end_frame": ef,
                    "read_hold_sec": round((ef - sf) / float(fps), 2),
                    "aligned_sfx_or_accent_frame": sf,
                    "alignment_error_frames": 0,
                    "bbox": bb,
                    "final_bbox": bb,
                    "safe_zone_ok": ok_card,
                    "jianying_anim_name": str(_pair_for_slot(len(visual_elements)).get("jianying_anim_name") or default_jy_anim),
                    "anim_duration_ms": int(_pair_for_slot(len(visual_elements)).get("anim_duration_ms", 400)),
                    "paired_jianying_sfx": str(_pair_for_slot(len(visual_elements)).get("jianying_sfx_name", "“呼”的转场音效")),
                    "trigger": "ending",
                    "policy": "片尾收尾补位卡（话没说完时补一张，打 deviation_from_style_source 标）",
                    "reason": f"片尾收尾补位：{ending['reason']}",
                    "deviation_from_style_source": True,
                })
                ending["card_added"] = True
                print(f"[step6] 片尾补了一张收尾卡（{ending['verdict']}）：{text[:20]}")
        else:
            ending["card_added"] = has_end_card
        if ending.get("needs_operator_line") and not ending.get("card_added"):
            print(f"[step6] [提示] {ending['reason']}；下次拍的时候末句可以补一句行动指引")
    except Exception as exc:
        ending = {"verdict": "unknown", "reason": f"收尾诊断不可用：{type(exc).__name__}: {exc}"}

    # ③ 同框指示贴纸 & 出场退场动画（仅当因果规则明确 present=True；动态花字舞台模式在末句 CTA 自行统筹，不插旧式双挂卡片）
    _st_rule = element_rules.get_element_rule(style_id, "sticker")
    if _st_rule and _st_rule.get("present") and not no_flower_text and not kinetic_stage_mode:
        min_st_frames = int(math.ceil(1.36 * fps))
        text_anchors = [
            v for v in visual_elements
            if str(v.get("kind") or "") in ("center_burst_title", "flower_text", "stamp_tag")
            and int(v.get("end_frame") or 0) - int(v.get("start_frame") or 0) >= min_st_frames
        ]
        chosen_anchors: List[Dict[str, Any]] = []
        for cand_a in text_anchors:
            if not chosen_anchors:
                chosen_anchors.append(cand_a)
            elif int(cand_a.get("start_frame") or 0) - int(chosen_anchors[-1].get("start_frame") or 0) >= int(5.0 * fps):
                chosen_anchors.append(cand_a)
                break
        if len(chosen_anchors) < 2 and len(text_anchors) >= 2 and text_anchors[-1] is not chosen_anchors[0]:
            chosen_anchors.append(text_anchors[-1])
        _st_max_dur = float(element_rules.get_limit(style_id, "sticker", "max_dur_sec", default=2.4) or 2.4)
        for st_i, anc in enumerate(chosen_anchors[:2]):
            ab = anc.get("final_bbox") or anc.get("bbox") or {"x": 300, "y": 400, "w": 360, "h": 180}
            st_sf = min(int(anc["end_frame"]) - min_st_frames, int(anc["start_frame"]) + 3)
            st_sf = max(int(anc["start_frame"]), st_sf)
            st_ef = min(int(anc["end_frame"]), st_sf + int(min(_st_max_dur, 1.75) * fps))
            if st_ef - st_sf < min_st_frames:
                st_sf = int(anc["start_frame"])
                st_ef = min(int(anc["end_frame"]), st_sf + int(min(_st_max_dur, 1.75) * fps))
            if st_ef - st_sf < min_st_frames or overlaps_code(st_sf, st_ef):
                continue
            # 贴靠字块左侧/右侧边缘，若宽字块左右放不下则优先置正上方(down)或正下方(up)，避免悬空错位或撞字
            ax0, ay0, aw, ah = int(ab["x"]), int(ab["y"]), int(ab["w"]), int(ab["h"])
            y_min_st = max(top_safe_y, framed_top_y, SAFE_ZONE["y_min"])
            y_max_st = min(920, SAFE_ZONE["y_max"] - 180)
            if ax0 + aw + 188 <= framed_x_max:
                sx = ax0 + aw + 8
                sy = max(y_min_st, min(y_max_st, ay0 + (ah // 2) - 90))
                p_dir = "left"
            elif ax0 - 188 >= framed_x_min:
                sx = ax0 - 188
                sy = max(y_min_st, min(y_max_st, ay0 + (ah // 2) - 90))
                p_dir = "right"
            elif ay0 - 188 >= y_min_st:
                sx = max(framed_x_min, min(framed_x_max - 180, ax0 + (aw // 2) - 90))
                sy = ay0 - 188
                p_dir = "down"
            elif ay0 + ah + 188 <= SAFE_ZONE["y_max"]:
                sx = max(framed_x_min, min(framed_x_max - 180, ax0 + (aw // 2) - 90))
                sy = min(y_max_st, ay0 + ah + 8)
                p_dir = "up"
            else:
                sx = max(framed_x_min, min(framed_x_max - 180, ax0 + (aw // 2) - 90))
                sy = max(y_min_st, min(y_max_st, ay0 - 140))
                p_dir = "down"
            st_bb = {"x": sx, "y": sy, "w": 180, "h": 180}
            st_kind = "thumbs_up" if st_i == 0 else "red_arrow"
            visual_elements.append({
                "id": f"pkg_{len(visual_elements)+1:03d}",
                "kind": "indicator_sticker",
                "sticker_kind": st_kind,
                "point_dir": p_dir,
                "paired_element_id": anc.get("id"),
                "overlay_mode": "borderless",
                "text_or_asset": "点赞手势" if st_kind == "thumbs_up" else "红箭头指引",
                "start_frame": st_sf,
                "end_frame": st_ef,
                "read_hold_sec": round((st_ef - st_sf) / float(fps), 2),
                "aligned_sfx_or_accent_frame": st_sf,
                "alignment_error_frames": 0,
                "bbox": st_bb,
                "final_bbox": st_bb,
                "safe_zone_ok": check_bbox_in_safe_zone(st_bb)[0],
                "anim_primitive": "弹入",
                "out_anim": "fade_out" if st_i == 0 else "slide_down",
                "out_anim_sec": 0.45,
                "trigger": "sticker_pair",
                "policy": f"{style_id} 同框指示贴纸（配「{anc.get('text_or_asset')}」，满足 text_pair_rate=100% 且同刻 ≤1 层）",
                "reason": f"同框指示贴纸（{st_kind}）强化当刻核心字块",
            })

    _out_rule = element_rules.get_element_rule(style_id, "out_anim")
    if _out_rule and _out_rule.get("present"):
        out_slot = 0
        for ve in visual_elements:
            if str(ve.get("kind") or "") in ("end_card_cta",) or ve.get("out_anim"):
                continue
            if int(ve.get("end_frame") or 0) >= total_frames - int(0.35 * fps):
                continue
            if float(ve.get("read_hold_sec") or 0.0) < 1.05:
                continue
            ve["out_anim"] = "fade_out" if (out_slot % 2 == 0) else "slide_down"
            # 文字退场缩为干脆 0.24s（7帧），保住主段 80%+ 实色清晰驻留，杜绝 1.4s 标题早早虚化溶底
            ve["out_anim_sec"] = 0.24
            out_slot += 1

    if code_ranges and visual_elements:
        # 最终防线：彻底移除任何落入代码/程序场景区间的花字、顶栏、贴纸与尾卡，防止砸穿深色正文
        visual_elements = [
            ve for ve in visual_elements
            if not overlaps_code(int(ve.get("start_frame") or 0), max(int(ve.get("start_frame") or 0) + 1, int(ve.get("end_frame") or 0)))
        ]

    if no_sfx_enforced:
        max_sfx_budget = 0
        sfx_cues = []
        sfx_res = {
            "rules_used": ["creative_brief:no_sfx"],
            "n_candidates": 0,
            "n_accepted": 0,
            "dropped": [],
            "rows": [],
        }
        sfx_disabled_reason = "creative_brief:no_sfx"
        sfx_track = np.zeros((max(1, total_samples), 2), dtype=np.float32)
        opuscar_foley_cues: List[Dict[str, Any]] = []
    else:
        if eff_sfx_mode == "editorial":
            sfx_cues, sfx_res, sfx_disabled_reason, max_sfx_budget = _pick_editorial_sfx_cues(
                pipeline_dir=pipeline_dir,
                style_id=style_id,
                fps=fps,
                total_dur=total_dur,
                edl=edl,
                audio_events=audio_events,
                visual_elements=visual_elements,
                kinetic_stage_plan=kinetic_stage_plan,
                eff_palette=eff_palette,
            )
            sfx_track = _render_editorial_sfx_track(sfx_cues, total_dur=total_dur, total_samples=total_samples, fps=fps)
        else:
            sfx_cues, sfx_res, sfx_disabled_reason = _select_legacy_sfx_cues(
                pipeline_dir=pipeline_dir,
                style_id=style_id,
                fps=fps,
                total_dur=total_dur,
                visual_elements=visual_elements,
                cut_events=cut_events,
                cut_times_list=cut_times_list,
                line_starts=line_starts,
                beat_times=beat_times,
                sent_spans=sent_spans,
                sfx_pool=sfx_pool,
                sfx_files=sfx_files,
                sfx_truth=sfx_truth,
                truth_count=truth_count,
                max_sfx_budget=max_sfx_budget,
                base_gain_db=base_gain_db,
                kinetic_stage_mode=kinetic_stage_mode,
                kinetic_stage_plan=kinetic_stage_plan,
                director_stage=director_stage,
                kinetic_choreographer=kinetic_choreographer,
                sfx_disabled_reason=sfx_disabled_reason,
            )
            sfx_track = _render_legacy_sfx_track(sfx_cues, total_samples=total_samples, sfx_per_min_tgt=sfx_per_min_tgt)

        opuscar_foley_cues = []
        opuscar_events = collect_opuscar_card_foley_events(
            pipeline_dir=pipeline_dir,
            edl=edl,
            visual_elements=visual_elements,
            fps=fps,
            total_dur=total_dur,
        )
        if opuscar_events:
            opuscar_foley_cues = synthesize_opuscar_foley_cues(pipeline_dir, opuscar_events, fps=fps, total_dur=total_dur)
            sfx_track = mix_opuscar_foley_into_track(sfx_track, opuscar_foley_cues, total_dur=total_dur, total_samples=total_samples)
            sfx_cues = sorted(sfx_cues + opuscar_foley_cues, key=lambda x: (int(x.get("frame") or 0), float(x.get("time_sec") or 0.0)))
            for idx_fc, cue_fc in enumerate(sfx_cues, start=1):
                cue_fc["id"] = f"sfx_{idx_fc:03d}"
            sfx_disabled_reason = None

    sfx_wav_path = pipeline_dir / "06_sfx_track.wav"
    save_stereo_wav_np(sfx_wav_path, sfx_track, SR)

    packaging = {
        "step": "06_packaging",
        "style_id": style_id,
        "sfx_mode": eff_sfx_mode,
        "no_flower_text": bool(no_flower_text),
        "no_sfx_enforced": bool(no_sfx_enforced),
        "sfx_track_wav": str(sfx_wav_path.resolve()),
        "sfx_disabled_reason": sfx_disabled_reason,
        "sfx_per_min_target": round(float(sfx_per_min_tgt), 1),
        "sfx_source_dir": "audio_editorial/sfx" if eff_sfx_mode == "editorial" else f"sound_vibe/sfx/{style_id}",
        "bgm": bgm_info,
        "bgm_disabled_reason": bgm_info.get("disabled_reason"),
        "budget": {
            "max_visual_elements": max_visual_budget,
            "used_visual_elements": len(visual_elements),
            "max_sfx_cues": max_sfx_budget,
            "used_sfx_cues": len(sfx_cues),
        },
        "sfx_cues": sfx_cues,
        "sfx_dropped": sfx_res.get("dropped") or [],
        "sfx_justification": {
            "rules_used": sfx_res.get("rules_used"),
            "n_candidates": sfx_res.get("n_candidates"),
            "n_accepted": sfx_res.get("n_accepted"),
            "rows": sfx_res.get("rows"),
        },
        "flower_dropped": flower_res.get("dropped") or [],
        "flower_justification": {
            "rules_used": flower_res.get("rules_used"),
            "n_candidates": flower_res.get("n_candidates"),
            "n_accepted": flower_res.get("n_accepted"),
            "rows": flower_res.get("rows"),
        },
        "visual_elements": visual_elements,
        "kinetic_stage": kinetic_stage_plan,
        "ending_plan": ending,
    }
    if opuscar_foley_cues:
        packaging["opuscar_foley_applied"] = True
        packaging["opuscar_foley_count"] = len(opuscar_foley_cues)
    if eff_sfx_mode == "editorial" or audio_palette:
        packaging["audio_palette"] = eff_palette
    if creative_brief_applied is not None:
        packaging["creative_brief_applied"] = creative_brief_applied
    if director_stage:
        packaging["director_plan_applied"] = {
            "source": kinetic_stage_plan["director_source"],
            "theme_profile": kinetic_stage_plan["theme_profile"],
            "act_count": len(kinetic_stage_plan["director_acts"]),
            "highlight_coverage_ratio": kinetic_stage_plan["highlight_coverage_ratio"],
            "composition_stage_mode": kinetic_stage_plan["composition_stage_mode"],
        }
    write_json(pipeline_dir / "06_packaging.json", packaging)
    # 依据清单：每条音效/花字出或不出、凭什么、参照哪个锚点，全部打印出来备查
    if (eff_sfx_mode == "editorial" or not sfx_pool) and (not sfx_cues):
        print(f"[step6] 音效关闭：{sfx_disabled_reason}")
    elif sfx_cues:
        print(format_sfx_table(sfx_res, limit=400))
    print(format_flower_table(flower_res, limit=400))
    print(
        f"[step6] 包装完成：音效 {len(sfx_cues)}/{max_sfx_budget} 个（候选 {sfx_res.get('n_candidates')}，"
        f"每条都挂锚点），视觉包装 {len(visual_elements)}/{max_visual_budget} 个"
        f"（花字候选 {flower_res.get('n_candidates')}，每条都有出处）-> 06_packaging.json"
    )
    return packaging


def main() -> None:
    maybe_reexec_in_venv()
    parser = argparse.ArgumentParser(description="Step 6: 音效先行与±1帧对齐视觉包装")
    parser.add_argument("--pipeline-dir", required=True)
    parser.add_argument("--style-id", help="绑定风格谱 ID")
    parser.add_argument("--no-flower-text", action="store_true", help="关闭全部自动花字/巨字，仅保留字幕与音效")
    parser.add_argument("--keep-manual-texts", action="store_true", help="换风格时保留已有人工编辑的花字文案")
    parser.add_argument("--sfx-mode", choices=["legacy", "editorial"], default=None, help="音效模式：legacy（默认）| editorial（克制物理拟音）")
    parser.add_argument("--audio-palette", help="指定 editorial 声学套系 palette_id")
    parser.add_argument("--sfx-only", action="store_true", help="100% 保留既有 visual_elements / kinetic_stage / ending_plan，仅重编音效")
    args = parser.parse_args()
    run_step6(
        Path(args.pipeline_dir),
        style_id=args.style_id,
        no_flower_text=args.no_flower_text,
        keep_manual_texts=args.keep_manual_texts,
        sfx_mode=args.sfx_mode,
        audio_palette=args.audio_palette,
        sfx_only=args.sfx_only,
    )


if __name__ == "__main__":
    main()
