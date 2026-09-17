"""看板响应模型：策略表 + 行（行字段见 columns.py）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class StrategyTable:
    """一张策略表：表 id 即策略 id（策略计算任务产出同名打分）。"""

    id: str
    name: str
    sealed: int = 0
    subtitle: str = "封板率"
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        rows = [dict(candidate) for candidate in self.candidates]
        visible = [row for row in rows if not row.get("hidden")]
        # 封板率口径：已封板标的 / 可见标的（聚合层 stock_status.is_sealed 产出）
        return {
            "id": self.id,
            "name": self.name,
            "subtitle": self.subtitle,
            "seal_rate": round(self.sealed / len(visible) * 100, 1) if visible else None,
            "count": len(visible),
            "rows": rows,
        }
