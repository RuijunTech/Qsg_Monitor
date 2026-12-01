"""把 Runner 传进来的 `rows` 组装成 84 维特征向量。

`rows` 来自 `runner/pipeline._group_by_symbol()`：每行一个 symbol，键是
`"{signal}.{field}"`（非有限值会被 pipeline 丢掉 → **缺键 = 缺失**）。13 列日线
因子不在 `rows` 里，按 `trade_date` 从 `daily_block` 取。

**缺失语义**：取不到一律 `NaN`，**不填 0**。LightGBM 把 `NaN` 当"缺失"走默认分支，
填 `0.0` 会被当成真实的零值（`limit_up_strength` 那 27 列会系统性偏小）。
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

from .daily_block import build_block
from .feature_map import FEATURE_NAMES, SPECS, SOURCE_SHM, FeatureSpec

NAN = float("nan")

_EXCHANGE_ALIASES = {
    "SH": "SH", "SS": "SH", "XSHG": "SH",
    "SZ": "SZ", "XSHE": "SZ",
    "BJ": "BJ", "BSE": "BJ",
}


def to_qlib_code(value: Any) -> str:
    """`600000.SH` → `SH600000`（幂等；已是 qlib 码则原样）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if "." not in text:
        return text
    body, _, exchange = text.partition(".")
    alias = _EXCHANGE_ALIASES.get(exchange.upper(), exchange.upper())
    return f"{alias}{body.zfill(6)}"


def symbol_of(row: Mapping[str, Any]) -> str:
    return str(row.get("ts_code") or row.get("symbol") or "").strip()


def _number(value: Any) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return NAN
    return numeric if math.isfinite(numeric) else NAN


def resolve(spec: FeatureSpec, row: Mapping[str, Any],
            daily: Mapping[str, float] | None) -> float:
    """取一列的值；取不到返回 NaN（不填 0）。

    `spec.divisor` 非空时先取分（shm）再除以日线分母（如 `prev_day_volume`）：
    分母缺失/非有限/<=0 → NaN。口径上等价于「训练侧那一列 = 分子 / T-1 成交量」，
    不依赖是否回放过上一交易日。
    """
    if spec.source == SOURCE_SHM:
        for key in spec.row_keys:  # 具名字段优先，`value` 兜底
            if key in row:
                numerator = _number(row[key])
                break
        else:
            return NAN
        if spec.divisor is None:
            return numerator
        denominator = _number(daily.get(spec.divisor)) if daily else NAN
        if (not math.isfinite(numerator) or not math.isfinite(denominator)
                or denominator <= 0.0):
            return NAN
        return numerator / denominator
    if not daily:
        return NAN
    if spec.name not in daily:
        return NAN
    return _number(daily[spec.name])


def feature_row(
    row: Mapping[str, Any], daily: Mapping[str, float] | None
) -> list[float]:
    """一行 → 84 维向量（顺序 = `FEATURE_NAMES`）。"""
    return [resolve(spec, row, daily) for spec in SPECS]


#: 需要按**当日截面 p99** 缩尾的列（分子/分母都是"量"的比值，长尾极端）。
# `f5_unmatched_sell_ratio` = 9:20 未匹配卖量 ÷ T-1 累计成交量：低量/次新票能把
# 比值顶到几百倍（实测 p99=6.6、max=1356），不缩尾会让个别票主导这一维。
# 缩尾是**单调**变换，不改变同一列内的排序，只压掉尾部幅度。
CLIP_P99_COLUMNS: frozenset[str] = frozenset({"f5_unmatched_sell_ratio"})
CLIP_P99_MIN_SAMPLES = 20


def _winsorize_p99(matrix: list[list[float]]) -> None:
    """就地把 `CLIP_P99_COLUMNS` 里各列的 99 分位以上压到分位值（NaN 保持 NaN）。"""
    if not matrix:
        return
    try:
        import numpy as np
    except ImportError:  # pragma: no cover - 无 numpy 时跳过缩尾
        return
    indices = [
        index for index, spec in enumerate(SPECS)
        if spec.name in CLIP_P99_COLUMNS
    ]
    if not indices:
        return
    array = np.asarray(matrix, dtype="float64")
    for index in indices:
        column = array[:, index]
        finite = column[np.isfinite(column)]
        if finite.size < CLIP_P99_MIN_SAMPLES:
            continue
        cap = float(np.quantile(finite, 0.99))
        array[:, index] = np.where(np.isfinite(column), np.minimum(column, cap), column)
    for row_index, row_values in enumerate(array.tolist()):
        matrix[row_index] = row_values


def feature_matrix(
    rows: Iterable[Mapping[str, Any]],
    trade_date: str,
    sources: Mapping[str, str] | None = None,
    block_codes: Iterable[str] | None = None,
) -> tuple[list[str], list[list[float]], dict[str, Mapping[str, float]]]:
    """一批 rows → `(原始 ts_code 列表, 84 维矩阵, 日线块)`。

    ``block_codes`` 透传给 :func:`build_block`：只算这些标的的 13 列日线因子
    （默认就是本批 rows 对应的票，避免每轮都按全市场 5500+ 只重算）。
    """
    records = [row for row in rows if isinstance(row, Mapping)]
    codes = [symbol_of(row) for row in records]
    block = (
        build_block(str(trade_date), sources, codes=block_codes or codes)
        if trade_date else {}
    )
    matrix = [
        feature_row(row, block.get(to_qlib_code(code)))
        for row, code in zip(records, codes)
    ]
    _winsorize_p99(matrix)
    return codes, matrix, block


def feature_named(
    row: Mapping[str, Any], daily: Mapping[str, float] | None
) -> dict[str, float]:
    """调试用：`{huaxin_v1_i: 值}` 的有名映射。"""
    return dict(zip(FEATURE_NAMES, feature_row(row, daily)))


def missing_columns(
    rows: Sequence[Mapping[str, Any]], trade_date: str,
    sources: Mapping[str, str] | None = None,
) -> list[str]:
    """整批都取不到的列（信号没加载 / 字段名不对的早期探针）。"""
    _, matrix, _ = feature_matrix(rows, trade_date, sources)
    if not matrix:
        return [spec.name for spec in SPECS]
    out: list[str] = []
    for index, spec in enumerate(SPECS):
        if all(math.isnan(row[index]) for row in matrix):
            out.append(spec.name)
    return out
