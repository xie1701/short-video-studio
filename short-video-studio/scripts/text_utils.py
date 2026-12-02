#!/usr/bin/env python3
"""公共中文词界截断、尾虚词剥离与标点清理模块。

集中维护数字/量词原子保护分词、尾虚词剥离、标点清理、词界截断与双行均衡拆分，
避免 step6_packaging / step9_title_cover / knowledge_animator / code_video_spec 重复实现。
"""

from __future__ import annotations

import re
from typing import Collection, List, Optional, Pattern, Sequence

TRAILING_PUNCT_RE = re.compile(r"[。，、；：！？…—～.,;:!?]+$")
BRACKET_QUOTE_RE = re.compile(r"[\[\]【】（）()《》<>\"'“”‘’]+")
EDGE_PUNCT_CHARS = " ，,。！？!?、；;：:.,~-|…—～·｜\t\r\n"
ALL_PUNCT_RE = re.compile(r"[\s，。！？、；：“”‘’\"'（）()【】\[\]—…·.!?,;:~～｜|]+")

# 整体保护“3步 / 3倍 / 78% / 600平 / 2.4G / 60fps”等数字+量词/英文单位不被拆散
NUM_UNIT_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?(?:[A-Za-z][A-Za-z0-9]*|[%％]|"
    r"分钟|分鐘|小时|小時|块钱|塊錢|平方米|平米|"
    r"[个個步倍次招条條点點天年元块塊折层層家套项項款批组組版万萬亿億平秒分张張间間]?))"
)

DANGLING_TAIL_CHARS = frozenset(
    "的得地了着过和与及并在是有把被给就只都而且但比让从对向将更很最太挺超才这那每某"
    "嘅咗喺系係同跟既啦喇嗰呢嘛呀啊哦"
)

DANGLING_TAIL_WORDS: tuple[str, ...] = (
    "来了一", "挂了一", "铺了一", "坐了一", "买了一", "做了一", "说了一", "问了一", "拍了一", "换了一",
    "了一个", "有一个", "是一个", "了一", "有一", "是一", "这一", "那一", "一个", "一些", "一种", "一番", "一下",
    "真的", "非常", "十分", "比较", "更加", "特别", "相当", "极其",
    "已经", "正在", "能够", "可以", "关于", "对于", "通过",
    "由于", "因为", "所以", "而且", "但是", "如果", "只要",
    "虽然", "为什么",
    "就能", "就会", "才能", "才会", "不能", "不会", "不要",
    "还要", "也要", "都要", "把人", "让人", "不是", "而是",
    "才是", "就是", "只是", "还是", "也是", "都是", "嘅话",
)

ZHEN_PROTECT_PREV = frozenset("保逼传纯天失认写当较求仿修返本童清归率")
SAFE_TAIL_EXCEPTIONS: tuple[str, ...] = ("实事求是",)
_DANGLING_NUMERAL_TAIL_CHARS = frozenset("一二两三四五六七八九十几")
_DANGLING_NUMERAL_PREV_CHARS = frozenset("了有是来去挂铺坐买做说问拍换给打放摆拿")

_JIEBA = None
_JIEBA_TRIED = False


def _get_jieba():
    """懒加载 jieba 并关闭初始化日志噪声；缺失时返回 None 走纯正则兜底。"""
    global _JIEBA, _JIEBA_TRIED
    if not _JIEBA_TRIED:
        _JIEBA_TRIED = True
        try:  # pragma: no cover - 依赖环境决定
            import jieba as _jb  # type: ignore

            try:
                _jb.setLogLevel(60)
            except Exception:
                pass
            _JIEBA = _jb
        except Exception:
            _JIEBA = None
    return _JIEBA


def clean_punctuation(
    text: str,
    *,
    strip_brackets: bool = True,
    collapse_spaces: bool = True,
    remove_all: bool = False,
    edge_chars: str = EDGE_PUNCT_CHARS,
) -> str:
    """统一清理括号/引号、多余空白与首尾（或全部）标点。"""
    s = str(text or "")
    if remove_all:
        return ALL_PUNCT_RE.sub("", s)
    if collapse_spaces:
        s = re.sub(r"\s+", " ", s)
    if strip_brackets:
        s = BRACKET_QUOTE_RE.sub("", s)
    return s.strip(edge_chars)


def strip_trailing_punct(text: str, *, preserve_brackets: bool = True) -> str:
    """剥离句末冗余标点，默认保留成对关键词高亮方括号 [...] 并在其内部去尾标点。"""
    s = str(text or "").strip()
    if not s:
        return ""
    if preserve_brackets and s.endswith("]"):
        inner_pos = s.rfind("[")
        if inner_pos >= 0:
            head = s[:inner_pos]
            body = TRAILING_PUNCT_RE.sub("", s[inner_pos + 1 : -1])
            return f"{head}[{body}]"
    return TRAILING_PUNCT_RE.sub("", s).strip()


def tokenize_zh(
    text: str,
    *,
    protect_num_units: bool = True,
    hmm: bool = True,
) -> List[str]:
    """中文分词并默认整体保护数字+量词/字母单位组合不被拆散。"""
    raw = str(text or "")
    if not raw:
        return []
    jb = _get_jieba()
    if not protect_num_units:
        if jb is not None:
            try:
                return [w for w in jb.lcut(raw, HMM=hmm) if w and w.strip()]
            except Exception:
                pass
        return [t for t in re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]{1,2}", raw) if t]

    toks: List[str] = []
    for part in NUM_UNIT_TOKEN_RE.split(raw):
        if not part:
            continue
        if NUM_UNIT_TOKEN_RE.fullmatch(part):
            toks.append(part)
            continue
        if jb is not None:
            try:
                toks.extend(t for t in jb.lcut(part, HMM=hmm) if t.strip())
                continue
            except Exception:
                pass
        toks.extend(re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]{1,2}", part))
    return toks


def strip_dangling_tail(
    text: str,
    *,
    min_len: int = 2,
    tail_chars: Optional[Collection[str]] = None,
    extra_chars: Optional[Collection[str]] = None,
    tail_words: Optional[Sequence[str]] = None,
    check_dangling_numeral: bool = False,
    check_zhen: bool = True,
    protect_whole_word: bool = False,
    safe_exceptions: Sequence[str] = SAFE_TAIL_EXCEPTIONS,
) -> str:
    """剥离行尾残余虚字、介词、粤语助词与悬空副词，同时保护合法整词与成词'真'。"""
    out = str(text or "").strip()
    chars_set = set(DANGLING_TAIL_CHARS) if tail_chars is None else set(tail_chars)
    if extra_chars:
        chars_set.update(extra_chars)
    words_seq = tuple(DANGLING_TAIL_WORDS) if tail_words is None else tuple(tail_words)
    floor = max(1, int(min_len))

    while len(out) > floor:
        if safe_exceptions and any(out.endswith(ex) for ex in safe_exceptions):
            break

        matched_w = next(
            (w for w in words_seq if w and out.endswith(w) and len(out) - len(w) >= floor),
            None,
        )
        if matched_w:
            if protect_whole_word:
                toks = tokenize_zh(out, protect_num_units=False)
                if toks and len(toks[-1]) > len(matched_w):
                    break
            out = out[: -len(matched_w)].strip()
            continue

        if (
            check_dangling_numeral
            and len(out) >= floor + 2
            and out[-1] in _DANGLING_NUMERAL_TAIL_CHARS
            and out[-2] in _DANGLING_NUMERAL_PREV_CHARS
        ):
            out = out[:-1].strip()
            continue

        if out[-1] in chars_set:
            if protect_whole_word:
                toks = tokenize_zh(out, protect_num_units=False)
                if toks and len(toks[-1]) > 1:
                    break
            out = out[:-1].strip()
            continue

        if check_zhen and out[-1] == "真" and len(out) >= 2 and out[-2] not in ZHEN_PROTECT_PREV:
            toks = tokenize_zh(out, hmm=False)
            if not toks or toks[-1] in ("真", "果真"):
                out = out[:-1].strip()
                continue

        break

    return out


def cut_at_word_boundary(
    text: str,
    max_chars: int,
    *,
    min_chars: int = 2,
    strip_tail: bool = False,
    protect_num_units: bool = True,
    fallback: str = "",
    tail_chars: Optional[Collection[str]] = None,
    tail_words: Optional[Sequence[str]] = None,
    check_dangling_numeral: bool = False,
    check_zhen: bool = True,
    protect_whole_word: bool = False,
) -> str:
    """按中文词边界截断文本，绝不劈词或拆散数字+量词；可选剥离截断后的尾虚词。"""
    t = str(text or "").strip()
    if not t:
        return fallback
    lim = max(1, int(max_chars))
    floor = max(1, min(int(min_chars), lim))
    if len(t) <= lim:
        res = t
    else:
        toks = tokenize_zh(t, protect_num_units=protect_num_units)
        buf = ""
        for w in toks:
            if len(buf) + len(w) > lim:
                break
            buf += w
        res = buf if len(buf) >= floor else t[:lim]

    if strip_tail:
        res = strip_dangling_tail(
            res,
            min_len=floor,
            tail_chars=tail_chars,
            tail_words=tail_words,
            check_dangling_numeral=check_dangling_numeral,
            check_zhen=check_zhen,
            protect_whole_word=protect_whole_word,
        )
    return res or fallback


def semantic_trim(
    text: str,
    max_chars: int = 12,
    *,
    min_chars: int = 2,
    fallback: str = "",
    clause_joiner: str = "，",
    clause_split_re: str = r"[，,、；;：:！？!?·｜|\n]+",
    leading_prefix_re: Optional[Pattern[str]] = None,
    tail_chars: Optional[Collection[str]] = None,
    tail_words: Optional[Sequence[str]] = None,
    check_dangling_numeral: bool = False,
    check_zhen: bool = True,
) -> str:
    """按标点分句与中文词界裁剪短语，避免机械切片造成半截词或结尾悬空虚词。"""
    raw = clean_punctuation(text, strip_brackets=True, collapse_spaces=True)
    if not raw or not ALL_PUNCT_RE.sub("", raw):
        return fallback
    lim = max(2, int(max_chars))
    floor = max(1, min(int(min_chars), lim))
    if len(raw) <= lim:
        return raw

    if leading_prefix_re is not None:
        stripped_lead = clean_punctuation(leading_prefix_re.sub("", raw), strip_brackets=False, collapse_spaces=True)
        if stripped_lead and max(floor, 4) <= len(stripped_lead) <= lim:
            return strip_dangling_tail(
                stripped_lead,
                min_len=floor,
                tail_chars=tail_chars,
                tail_words=tail_words,
                check_dangling_numeral=check_dangling_numeral,
                check_zhen=check_zhen,
            )

    clauses = [c.strip() for c in re.split(clause_split_re, raw) if c.strip()]
    if clauses:
        acc = ""
        for cl in clauses:
            cand = f"{acc}{clause_joiner}{cl}" if acc else cl
            if len(cand) <= lim:
                acc = cand
            elif not acc:
                acc = cl
                break
            else:
                break
        if floor <= len(acc) <= lim:
            return strip_dangling_tail(
                acc,
                min_len=floor,
                tail_chars=tail_chars,
                tail_words=tail_words,
                check_dangling_numeral=check_dangling_numeral,
                check_zhen=check_zhen,
            )
        target = acc if acc else raw
    else:
        target = raw

    out = cut_at_word_boundary(
        target,
        lim,
        min_chars=floor,
        strip_tail=True,
        protect_num_units=True,
        fallback=fallback,
        tail_chars=tail_chars,
        tail_words=tail_words,
        check_dangling_numeral=check_dangling_numeral,
        check_zhen=check_zhen,
    )
    return out or fallback


def split_balanced_lines(
    text: str,
    max_chars: int = 8,
    *,
    fallback_line: str = "核心拆解",
    min_chars: int = 2,
    extra_tolerance: int = 2,
    tail_chars: Optional[Collection[str]] = None,
    tail_words: Optional[Sequence[str]] = None,
    check_dangling_numeral: bool = False,
) -> List[str]:
    """将短标题按标点与词界拆分为 1-2 行均衡短语，保护数字+量词且不在虚词处换行。"""
    clean = clean_punctuation(text, strip_brackets=True, collapse_spaces=True)
    if not clean or not ALL_PUNCT_RE.sub("", clean):
        return [fallback_line]

    lim = max(2, int(max_chars))
    chars_set = set(DANGLING_TAIL_CHARS) if tail_chars is None else set(tail_chars)
    words_set = set(DANGLING_TAIL_WORDS) if tail_words is None else set(tail_words)

    clauses = [c.strip() for c in re.split(r"[，,。！？!?；;：:、·｜|\s]+", clean) if c.strip()]
    if len(clauses) >= 2:
        l1 = semantic_trim(
            clauses[0],
            lim,
            min_chars=min_chars,
            tail_chars=chars_set,
            tail_words=tuple(words_set),
            check_dangling_numeral=check_dangling_numeral,
        )
        l2 = semantic_trim(
            clauses[1],
            lim,
            min_chars=min_chars,
            tail_chars=chars_set,
            tail_words=tuple(words_set),
            check_dangling_numeral=check_dangling_numeral,
        )
        res = [x for x in (l1, l2) if x]
        return res or [fallback_line]

    if len(clean) <= lim:
        return [clean]

    toks = tokenize_zh(clean, protect_num_units=True)
    if len(toks) >= 2:
        best_split = -1
        best_diff = 9999
        cur_len = 0
        tot_len = sum(len(t) for t in toks)
        cap = lim + max(0, int(extra_tolerance))
        for idx_t in range(1, len(toks)):
            cur_len += len(toks[idx_t - 1])
            rem_len = tot_len - cur_len
            if cur_len > cap:
                continue
            diff = abs(cur_len - rem_len)
            if rem_len > cap:
                diff += (rem_len - cap) * 2
            prev_t = toks[idx_t - 1]
            if prev_t in chars_set or prev_t in words_set or len(prev_t) == 1:
                diff += 3
            if cur_len < min_chars or rem_len < min_chars:
                diff += 4
            if diff < best_diff:
                best_diff = diff
                best_split = idx_t
        if best_split > 0:
            l1 = semantic_trim(
                "".join(toks[:best_split]),
                cap,
                min_chars=min_chars,
                tail_chars=chars_set,
                tail_words=tuple(words_set),
                check_dangling_numeral=check_dangling_numeral,
            )
            l2 = semantic_trim(
                "".join(toks[best_split:]),
                cap,
                min_chars=min_chars,
                tail_chars=chars_set,
                tail_words=tuple(words_set),
                check_dangling_numeral=check_dangling_numeral,
            )
            if l1 and l2:
                return [l1, l2]

    mid = max(min_chars, len(clean) // 2)
    l1 = semantic_trim(clean[:mid], lim + extra_tolerance, min_chars=min_chars, tail_chars=chars_set)
    l2 = semantic_trim(clean[mid:], lim + extra_tolerance, min_chars=min_chars, tail_chars=chars_set)
    res = [x for x in (l1, l2) if x]
    return res or [fallback_line]
