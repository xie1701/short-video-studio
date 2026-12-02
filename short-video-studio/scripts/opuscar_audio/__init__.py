"""Opuscar MIT 物理音频内核（程序化物质拟音 + 数字波导物理建模乐器）。

导出：
- ``sfx``：15 个程序化物理拟音原语与滤波/混音工具（纯 NumPy + SciPy）
- ``pluck``：11 种物理建模弹拨/模态乐器内核（含无 ``numba`` 离线优雅降级）
- ``HAS_NUMBA``：当前环境是否启用 Numba JIT 加速
"""

from __future__ import annotations

from . import pluck, sfx
from .pluck import HAS_NUMBA

__all__ = ["sfx", "pluck", "HAS_NUMBA"]
