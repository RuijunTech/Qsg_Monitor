"""把 Runner 传进来的 `rows` 组装成 12 维特征向量（`seal_open.pkl`）。

`rows` 来自 `runner/pipeline._group_by_symbol()`：每行一个 symbol，键是
`"{signal}.{field}"`（非有限值会被 pipeline 丢掉 → **缺键 = 缺失**）。

12 列全部来自同一支 `.so`（`limitup_seal_break_feats`）的共享内存因子段，
不查日线、不做除法、不做变换 —— 口径在 `.so` 内部已固化。这里只做两件事：
取键、NaN 兜底。第 9 列 `f_seal_amt` 是信号主值（键 `limitup_seal_break_feats.value`），
映射规则见 `feature_map.FIELD_OVERRIDES`。

**缺失语义**：取不到一律 `NaN`，**不填 0**。XGBoost 把 `NaN` 当作缺失走默认分支，
填 `0.0` 会被当成真实的零值。
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

from .feature_map import FEATURE_NAMES, SPECS, FeatureSpec

NAN = float("nan")


def symbol_of(row: Mapping[str, Any]) -> str:
    return str(row.get("ts_code") or row.get("symbol") or "").strip()


def _number(value: Any) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return NAN
    return numeric if math.isfinite(numeric) else NAN


def resolve(spec: FeatureSpec, row: Mapping[str, Any]) -> float:
    """取一列的值；取不到返回 NaN（不填 0）。"""
    for key in spec.row_keys:  # 主键优先，裸信号名次之
        if key in row:
            return _number(row[key])
    return NAN


def feature_row(row: Mapping[str, Any]) -> list[float]:
    """一行 → 12 维向量（顺序 = `FEATURE_NAMES`）。"""
    return [resolve(spec, row) for spec in SPECS]


def feature_matrix(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[list[str], list[list[float]]]:
    """一批 rows → `(原始 ts_code 列表, 12 维矩阵)`。"""
    records = [row for row in rows if isinstance(row, Mapping)]
    codes = [symbol_of(row) for row in records]
    return codes, [feature_row(row) for row in records]


def feature_named(row: Mapping[str, Any]) -> dict[str, float]:
    """调试用：`{huaxin_v1_i: 值}` 的有名映射。"""
    return dict(zip(FEATURE_NAMES, feature_row(row)))


def missing_columns(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """整批都取不到的列（信号没加载 / 字段名不对的早期探针）。"""
    _, matrix = feature_matrix(rows)
    if not matrix:
        return [spec.name for spec in SPECS]
    return [
        spec.name
        for index, spec in enumerate(SPECS)
        if all(math.isnan(row[index]) for row in matrix)
    ]


def missing_signals(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """整批一个字段都没有的信号（`.so` 没加载 / `Signal::name()` 对不上）。"""
    from .feature_map import SIGNAL

    keys = tuple(
        key for spec in SPECS for key in spec.row_keys
    )
    return [] if any(key in row for row in rows for key in keys) else [SIGNAL]
