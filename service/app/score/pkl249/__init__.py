"""249 列模型输入的组装（`limit_up_b0_clf.pkl`，11 支 `.so` 的共享内存因子）。

- `feature_map`：249 条规格（`FEATURE_ORDER` = `score_so/1130/model_param_factor_map.csv` 行序）
- `assemble`：取值规则（`signal.field` → 值）、缺失即 NaN

模型入口见 `app.models.pkl249`；取证工具见 `tools/pkl249_dump.py`。

与 84 列（`:mod:`app.score.pkl84`）并存，互不影响：84 列那套仍供
`limit_up_v2` 用（71 列 shm + 13 列日线），本包只服务 249 列模型。
"""
from __future__ import annotations

from .assemble import (
    feature_matrix,
    feature_named,
    feature_row,
    missing_columns,
    missing_signals,
    resolve,
    symbol_of,
)
from .feature_map import (
    FEATURE_NAMES,
    FEATURE_ORDER,
    MAP_FILENAME,
    N_FEATURES,
    SIGNAL_ALIASES,
    SIGNAL_FIELDS,
    SIGNALS,
    SPECS,
    FeatureSpec,
    load_bundle_map,
)

__all__ = [
    "FEATURE_NAMES",
    "FEATURE_ORDER",
    "MAP_FILENAME",
    "N_FEATURES",
    "SIGNAL_ALIASES",
    "SIGNAL_FIELDS",
    "SIGNALS",
    "SPECS",
    "FeatureSpec",
    "feature_matrix",
    "feature_named",
    "feature_row",
    "load_bundle_map",
    "missing_columns",
    "missing_signals",
    "resolve",
    "symbol_of",
]
