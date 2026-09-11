"""Sector 模块状态：SectorEngine 单例，由 main.py lifespan 初始化后注入。"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine import SectorEngine

# 由 main.py 的 build_sector_engine() 初始化后赋值
sector_engine: "SectorEngine | None" = None
