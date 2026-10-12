"""Build raw model rows from the latest factor frames."""

from __future__ import annotations

import os
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

FactorTable = Mapping[tuple[str, str], dict[str, Any]]
FactorsLike = FactorTable | Iterable[dict[str, Any]]


BUILTIN_DEFAULT_MISSING_FIELDS: dict[str, float] = {
    "tw_active_order_flow_decay10m.value": 0.0,
    "tw_active_order_flow_decay10m.tw_buy": 0.0,
    "tw_active_order_flow_decay10m.tw_sell": 0.0,
    "auction_metrics_0920.value": 0.0,
    "auction_metrics_0920.matched_amount": 0.0,
    "auction_metrics_0920.unmatched_amount": 0.0,
}

# 全局兜底：凡**未在上表列出**的必需列缺失，统一用这个值补齐（内置默认 0.0）。
# 语义：把「信号尚未产出 / 当天没产出」视同中性 0，让打分链路继续跑。若没有它，
# 竞价段（09:15–09:25）6 个 `limit_up_*` 信号一帧未出时 59 列全缺 → 全市场
# `可打分=0`、得分/封板概率恒空。可用 env `QSG_DEFAULT_MISSING_FALLBACK` 覆盖，
# 传空串 / `none` / `off` 关闭全局兜底（回到“缺列即 incomplete”）。
BUILTIN_DEFAULT_MISSING_FALLBACK: float | None = 0.0


def parse_default_missing(raw: str | None) -> dict[str, float]:
    """Parse ``column=value,column=value``; invalid fragments are ignored."""
    out: dict[str, float] = {}
    for item in (raw or "").split(","):
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        try:
            out[name] = float(value)
        except ValueError:
            continue
    return out


def parse_fallback_missing(raw: str | None, *, default: float | None) -> float | None:
    """解析全局兜底值：未设置（None）用 `default`；空串 / none / off → 关闭。"""
    if raw is None:
        return default
    text = raw.strip()
    if not text or text.lower() in {"none", "off", "disable"}:
        return None
    try:
        return float(text)
    except ValueError:
        return default


def parse_placeholder_zero(raw: str | None) -> frozenset[str]:
    """Parse columns whose exact zero means "not computed"."""
    return frozenset(
        item.strip()
        for item in (raw or "").split(",")
        if item.strip()
    )


def is_placeholder(
    column: str,
    value: float | None,
    placeholder_zero: Container[str] = frozenset(),
) -> bool:
    """Return whether a value is a configured zero placeholder."""
    return value == 0.0 and column in placeholder_zero


def _field(frame: dict[str, Any] | None, field_name: str) -> float | None:
    if not frame:
        return None
    for key, value in frame.get("values", []):
        if key != field_name:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def normalize_factors(factors: FactorsLike) -> dict[tuple[str, str], dict[str, Any]]:
    """Normalize list frames to ``{(signal, symbol): frame}``."""
    if isinstance(factors, Mapping):
        return dict(factors)

    table: dict[tuple[str, str], dict[str, Any]] = {}
    for frame in factors:
        name = frame.get("name")
        symbol = frame.get("symbol")
        if name and symbol:
            table[(str(name), str(symbol))] = frame
    return table


@dataclass(frozen=True)
class FeatureBuilder:
    """Build complete rows declared by a scoring algorithm."""

    required_cols: tuple[str, ...]
    default_missing: Mapping[str, float] = field(default_factory=dict)
    placeholder_zero: Container[str] = field(default_factory=frozenset)
    # 逐列默认值未命中时的全局兜底；None = 不做全局兜底（缺列即 incomplete）。
    fallback_missing: float | None = None

    @classmethod
    def from_env(cls, required_cols: Iterable[str]) -> FeatureBuilder:
        raw_default = os.getenv("QSG_DEFAULT_MISSING_FIELDS")
        return cls(
            required_cols=tuple(required_cols),
            default_missing=(
                parse_default_missing(raw_default)
                if raw_default is not None
                else dict(BUILTIN_DEFAULT_MISSING_FIELDS)
            ),
            placeholder_zero=parse_placeholder_zero(
                os.getenv("QSG_PLACEHOLDER_ZERO_FIELDS")
            ),
            fallback_missing=parse_fallback_missing(
                os.getenv("QSG_DEFAULT_MISSING_FALLBACK"),
                default=BUILTIN_DEFAULT_MISSING_FALLBACK,
            ),
        )

    def build_rows(
        self,
        factors: FactorsLike,
        trade_date: str,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return complete model rows and the number of incomplete symbols."""
        latest = normalize_factors(factors)
        per_symbol: dict[str, dict[str, dict[str, Any]]] = {}
        for (name, symbol), frame in latest.items():
            per_symbol.setdefault(symbol, {})[name] = frame

        parsed = [(col, *col.split(".", 1)) for col in self.required_cols]
        rows: list[dict[str, Any]] = []
        incomplete = 0

        for symbol, signals in per_symbol.items():
            row: dict[str, Any] = {"date": int(trade_date), "symbol": symbol}
            complete = True
            for col, signal_name, field_name in parsed:
                value = _field(signals.get(signal_name), field_name)
                if value is None:
                    value = self.default_missing.get(col, self.fallback_missing)
                if value is None or is_placeholder(col, value, self.placeholder_zero):
                    complete = False
                    break
                row[col] = value

            if complete:
                rows.append(row)
            else:
                incomplete += 1

        return rows, incomplete


def build_rows(
    factors: FactorsLike,
    trade_date: str,
    required_cols: Iterable[str],
    *,
    default_missing: Mapping[str, float] | None = None,
    placeholder_zero: Container[str] | None = None,
    fallback_missing: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Function form for callers that do not need a reusable builder."""
    builder = FeatureBuilder(
        required_cols=tuple(required_cols),
        default_missing=(
            {}
            if default_missing is None
            else default_missing
        ),
        placeholder_zero=frozenset() if placeholder_zero is None else placeholder_zero,
        fallback_missing=fallback_missing,
    )
    return builder.build_rows(factors, trade_date)
