"""Stable output contracts for in-process scoring."""

from __future__ import annotations

from dataclasses import dataclass

STRATEGY_ID_LIMIT_UP_V1 = "limit_up_v1"
@dataclass(frozen=True)
class ScorePrediction:
    """One symbol's strategy output."""

    symbol: str
    score: float
    seal_prob: float


@dataclass(frozen=True)
class ScoreCycleResult:
    """Statistics and outputs for one scoring cycle."""

    rows: int
    incomplete: int
    written: int
    predictions: tuple[ScorePrediction, ...]
    elapsed_ms: float
