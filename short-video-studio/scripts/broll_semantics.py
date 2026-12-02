#!/usr/bin/env python3
"""[B-roll 语义匹配薄兼容转发层]

核心实现已统一归并至 `broll_match.py`，消除双份概念表与重复逻辑。
本模块仅作为向后兼容导出层保留，避免破坏任何历史 import。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from broll_match import (  # noqa: E402, F401
    HIT,
    HIT_MIN,
    KIND_CN,
    TIER_HIT,
    TIER_NONE,
    TIER_WEAK,
    WEAK,
    WEAK_MIN,
    _CONCEPTS,
    concepts_detail,
    concepts_of,
    describe_clip,
    evaluate_edl,
    legacy_score,
    relate,
    score_clip,
    summarize,
)

__all__ = [
    "HIT",
    "HIT_MIN",
    "KIND_CN",
    "TIER_HIT",
    "TIER_NONE",
    "TIER_WEAK",
    "WEAK",
    "WEAK_MIN",
    "_CONCEPTS",
    "concepts_detail",
    "concepts_of",
    "describe_clip",
    "evaluate_edl",
    "legacy_score",
    "relate",
    "score_clip",
    "summarize",
]
