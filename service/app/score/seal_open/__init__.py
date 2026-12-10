"""12 列模型输入（`pkl/seal_open.pkl`，`score_so/1204/seal_open.so`）。

- `feature_map`：12 条规格（`FEATURE_ORDER` = 训练 CSV 列序 = 模型输入序）
- `assemble`：取值规则（`limitup_seal_break_feats.field` → 值）、缺失即 NaN

模型入口见 `app.models.seal_open`。与 249 列（`:mod:`app.score.pkl249`）并存，
互不影响。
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
    SHM_ROW_KEYS,
    SIGNAL,
    SPECS,
    FeatureSpec,
    load_bundle_map,
)

__all__ = [
    "FEATURE_NAMES",
    "FEATURE_ORDER",
    "MAP_FILENAME",
    "N_FEATURES",
    "SHM_ROW_KEYS",
    "SIGNAL",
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
