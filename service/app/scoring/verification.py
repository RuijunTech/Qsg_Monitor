"""候选验证区与阈值判定（P4-04 / P4-05）。

候选链路只把指标聚合在内存里：**不写** `strategy_score`，候选帧与正式数据完全隔离。
判定规则见设计 §7.3 / §7.5：

- `missing_ratio` 为主判据（D1，缺失因子填 0 但仍统计比例）；
- 输出无效比例、p95 延迟、CPU/内存、新鲜度（盘后不适用）；
- 存在性检查：连续 3 轮 `output_count > 0`（D2，不做统计比较）；
- 验证窗口 ≤ 30 分钟。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
import math
from typing import Iterable, Optional

from .contracts import (
    CONFIRM_TIMEOUT_S,
    FRESHNESS_MAX_MS,
    INVALID_OUTPUT_RATIO_MAX,
    MIN_CONSECUTIVE_NONEMPTY_ROUNDS,
    MISSING_RATIO_MAX,
    P95_LATENCY_MAX_MS,
    RESOURCE_USAGE_MAX,
    VALIDATION_WINDOW_MAX_S,
)

PASS = "PASS"
FAIL = "FAIL"


@dataclass
class RoundMetrics:
    input_count: int = 0
    output_count: int = 0
    missing_ratio: float = 0.0
    invalid_output_ratio: float = 0.0
    latencies_ms: list[float] = field(default_factory=list)
    freshness_ms: float = 0.0
    cpu_ratio: float = 0.0
    memory_ratio: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0

    def max_latency_ms(self) -> float:
        return max(self.latencies_ms, default=0.0)


class VerificationError(ValueError):
    """指标非法（负值/空窗口）。"""


class CandidateVerifier:
    """候选指标聚合器；`round` 为一轮 Runner 输出。"""

    def __init__(self, *, window_max_s: float = VALIDATION_WINDOW_MAX_S) -> None:
        self.rounds: list[RoundMetrics] = []
        self.window_max_s = window_max_s
        self._opened_at: Optional[float] = None

    def add_round(self, metrics: RoundMetrics) -> RoundMetrics:
        for name in ("missing_ratio", "invalid_output_ratio", "freshness_ms"):
            if getattr(metrics, name) < 0:
                raise VerificationError(f"{name} 不能为负")
        if metrics.input_count < 0 or metrics.output_count < 0:
            raise VerificationError("input/output 数量不能为负")
        if self._opened_at is None:
            self._opened_at = metrics.started_at or 0.0
        self.rounds.append(metrics)
        return metrics

    @property
    def round_count(self) -> int:
        return len(self.rounds)

    @property
    def window_exceeded(self) -> bool:
        if self._opened_at is None or not self.rounds:
            return False
        last = self.rounds[-1].finished_at or self.rounds[-1].started_at
        return (last - self._opened_at) > self.window_max_s

    def consecutive_nonempty(self) -> int:
        count = 0
        for round_ in reversed(self.rounds):
            if round_.output_count <= 0:
                break
            count += 1
        return count

    def p95_latency_ms(self) -> float:
        values = sorted(v for r in self.rounds for v in r.latencies_ms)
        if not values:
            return 0.0
        index = max(0, math.ceil(0.95 * len(values)) - 1)
        return float(values[index])

    def missing_ratio(self) -> float:
        return max((r.missing_ratio for r in self.rounds), default=0.0)

    def invalid_output_ratio(self) -> float:
        return max((r.invalid_output_ratio for r in self.rounds), default=0.0)

    def freshness_ms(self) -> float:
        return max((r.freshness_ms for r in self.rounds), default=0.0)

    def cpu_ratio(self) -> float:
        return max((r.cpu_ratio for r in self.rounds), default=0.0)

    def memory_ratio(self) -> float:
        return max((r.memory_ratio for r in self.rounds), default=0.0)

    def output_counts(self) -> list[int]:
        return [r.output_count for r in self.rounds]


@dataclass
class MetricCheck:
    name: str
    actual: float
    threshold: float
    status: str


@dataclass
class ValidationOutcome:
    passed: bool
    checks: list[MetricCheck]
    after_hours: bool
    window_exceeded: bool = False

    @property
    def failures(self) -> list[str]:
        return [c.name for c in self.checks if c.status == FAIL]

    def as_dict(self) -> dict:
        return {
            "passed": self.passed,
            "after_hours": self.after_hours,
            "window_exceeded": self.window_exceeded,
            "checks": [
                {
                    "name": c.name,
                    "actual": c.actual,
                    "threshold": c.threshold,
                    "status": c.status,
                }
                for c in self.checks
            ],
            "failures": self.failures,
        }


def _check(name: str, actual: float, threshold: float) -> MetricCheck:
    return MetricCheck(
        name=name,
        actual=float(actual),
        threshold=float(threshold),
        status=PASS if actual <= threshold else FAIL,
    )


def evaluate(
    verifier: CandidateVerifier,
    *,
    after_hours: bool = False,
    require_freshness: Optional[bool] = None,
) -> ValidationOutcome:
    """按 §7.3/§7.5 判定；`after_hours=True` 时跳过新鲜度（D8）。"""
    if not verifier.rounds:
        raise VerificationError("没有验证数据")
    require_freshness = (not after_hours) if require_freshness is None else require_freshness

    checks = [
        _check("missing_ratio", verifier.missing_ratio(), MISSING_RATIO_MAX),
        _check(
            "invalid_output_ratio",
            verifier.invalid_output_ratio(),
            INVALID_OUTPUT_RATIO_MAX,
        ),
        _check("p95_latency_ms", verifier.p95_latency_ms(), P95_LATENCY_MAX_MS),
        _check("cpu_ratio", verifier.cpu_ratio(), RESOURCE_USAGE_MAX),
        _check("memory_ratio", verifier.memory_ratio(), RESOURCE_USAGE_MAX),
        MetricCheck(
            name="consecutive_nonempty",
            actual=float(verifier.consecutive_nonempty()),
            threshold=float(MIN_CONSECUTIVE_NONEMPTY_ROUNDS),
            status=PASS
            if verifier.consecutive_nonempty() >= MIN_CONSECUTIVE_NONEMPTY_ROUNDS
            else FAIL,
        ),
    ]
    if require_freshness:
        checks.append(_check("freshness_ms", verifier.freshness_ms(), FRESHNESS_MAX_MS))

    outcome = ValidationOutcome(
        passed=all(c.status == PASS for c in checks),
        checks=checks,
        after_hours=after_hours,
        window_exceeded=verifier.window_exceeded,
    )
    if outcome.window_exceeded:
        outcome.passed = False
    return outcome


def record_outcome(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    release_id: str,
    outcome: ValidationOutcome,
    observed_at: str,
) -> int:
    """只把**实际参与判定**的指标写 `validation_results`。"""
    rows = [
        (
            task_id,
            release_id,
            check.name,
            check.actual,
            check.threshold,
            check.status,
            observed_at,
        )
        for check in outcome.checks
    ]
    conn.executemany(
        "INSERT INTO validation_results "
        "(task_id, release_id, metric_name, actual_value, threshold_value, status, observed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def metrics_from_frames(
    frames: Iterable,
    *,
    input_count: int,
    latencies_ms: Optional[Iterable[float]] = None,
    started_at: float = 0.0,
    finished_at: float = 0.0,
    freshness_ms: float = 0.0,
    cpu_ratio: float = 0.0,
    memory_ratio: float = 0.0,
    invalid_outputs: int = 0,
    missing_values: int = 0,
    expected_values: int = 0,
) -> RoundMetrics:
    """把一轮候选帧转换成指标（候选专用，不落正式库）。"""
    frames = list(frames)
    missing_ratio = (
        float(missing_values) / float(expected_values) if expected_values else 0.0
    )
    invalid_ratio = float(invalid_outputs) / float(len(frames)) if frames else 0.0
    return RoundMetrics(
        input_count=input_count,
        output_count=len(frames),
        missing_ratio=missing_ratio,
        invalid_output_ratio=invalid_ratio,
        latencies_ms=list(latencies_ms or []),
        freshness_ms=freshness_ms,
        cpu_ratio=cpu_ratio,
        memory_ratio=memory_ratio,
        started_at=started_at,
        finished_at=finished_at,
    )


__all__ = [
    "CandidateVerifier",
    "MetricCheck",
    "RoundMetrics",
    "ValidationOutcome",
    "CONFIRM_TIMEOUT_S",
    "evaluate",
    "metrics_from_frames",
    "record_outcome",
]
