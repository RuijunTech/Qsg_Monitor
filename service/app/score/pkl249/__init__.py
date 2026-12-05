"""249 列模型输入的组装（`limit_up_b0_clf.pkl`，11 支 `.so` 的共享内存因子）。

- `feature_map`：249 条规格（`FEATURE_ORDER` = `factor_order_249.csv` 行序；
  信号归属按名称查 `score_so/1130/model_param_factor_map.csv`）
- `assemble`：取值规则（`signal.field` → 值）、缺失即 NaN

模型入口见 `app.models.pkl249`；取证工具见 `tools/pkl249_dump.py`。

本包是线上唯一的主链特征层（249 列，服务 `limit_up_v3`）；旧的 84 列日线链路
（`pkl84` + `app.models.pkl_v2`）已整体退役。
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
    FACTOR_ORDER_FILENAME,
    FACTOR_ORDER_PATH,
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
    load_factor_order,
)

__all__ = [
    "FACTOR_ORDER_FILENAME",
    "FACTOR_ORDER_PATH",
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
    "load_factor_order",
    "missing_columns",
    "missing_signals",
    "resolve",
    "symbol_of",
]
