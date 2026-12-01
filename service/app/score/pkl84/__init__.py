"""84 列模型输入的组装：`rows` + 日线块 → 84 维向量。

- `assemble`：取值规则（具名优先 / `value` 兜底）、缺失即 NaN
- `feature_map`：84 条规格（`FEATURE_ORDER` = 训练 CSV 列序 = `score_so/mapping.txt` 行序）
- `daily_block`：13 列日线因子的计算与按日缓存

模型入口见 `app.models.pkl_v2`；取证工具见 `tools/pkl84_dump.py`。
"""
from __future__ import annotations

from .assemble import (
    feature_matrix,
    feature_named,
    feature_row,
    missing_columns,
    resolve,
    symbol_of,
    to_qlib_code,
)
from .daily_block import DailyBlockError, build_block, data_paths
from .feature_map import (
    DAILY_FIELDS,
    FEATURE_NAMES,
    FEATURE_ORDER,
    SIGNALS,
    SIGNAL_FIELDS,
    SPECS,
    FeatureSpec,
    column_name,
)

__all__ = [
    "DAILY_FIELDS",
    "DailyBlockError",
    "FEATURE_NAMES",
    "FEATURE_ORDER",
    "SIGNALS",
    "SIGNAL_FIELDS",
    "SPECS",
    "FeatureSpec",
    "build_block",
    "column_name",
    "data_paths",
    "feature_matrix",
    "feature_named",
    "feature_row",
    "missing_columns",
    "resolve",
    "symbol_of",
    "to_qlib_code",
]
