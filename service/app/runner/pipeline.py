"""Runner 推理管线（P3-06/P3-07/P3-08 的进程内接线）。

每轮：读因子段稳定快照 → 按 symbol 把 SignalData 展开成 `signal.field` 原始因子行 →
模型 predict（算法内部构造交叉特征）→ 写分数段。缺失列按 0 填充（D1），
不因单只股票缺失中断整轮。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .config import RunnerConfig
from .factor_snapshot import FactorReading, FactorSnapshot, FactorSnapshotError
from .model_runtime import BatchResult, ModelRuntime, ModelRuntimeError
from .score_writer import ScoreWriter, ScoreWriterError
from ..scoring.contracts import FACTOR_NAMES

logger = logging.getLogger("qsg.runner.pipeline")


class PipelineError(RuntimeError):
    """管线不可恢复错误（模型/段不合法）。"""


@dataclass
class PipelineStats:
    rounds: int = 0
    input_rows: int = 0
    output_rows: int = 0
    skipped_unstable: int = 0
    errors: int = 0
    last_error: Optional[str] = None
    last_missing_ratio: float = 0.0


def _payload_value(payload: dict[str, Any], column: str) -> Optional[float]:
    """兼容 SignalData JSON：values 为 [[name, value], ...] 或 {name: value}。"""
    values = payload.get("values")
    if isinstance(values, dict):
        raw = values.get(column, values.get("value"))
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return None
    if isinstance(values, list):
        fallback: Optional[float] = None
        for item in values:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            name, raw = item
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                continue
            if name == column or name == "value":
                if name == column:
                    return float(raw)
                fallback = float(raw)
        return fallback
    raw = payload.get(column, payload.get("value"))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _payload_fields(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    """展开 SignalData JSON 的 `values`，返回 `[(字段名, 原始值), ...]`。"""
    values = payload.get("values")
    if isinstance(values, dict):
        return list(values.items())
    if isinstance(values, list):
        return [
            (str(item[0]), item[1])
            for item in values
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
    return []


def rows_from_reading(
    reading: FactorReading,
    *,
    columns: tuple[str, ...] | None = None,
    trade_date: int = 0,
) -> list[dict[str, Any]]:
    """把 `{(signal,symbol): value}` 宽表化成每个 symbol 一行。

    模型的原始输入是 `factors_*.csv` schema（`signal.field` 列，例如
    `limit_up_amount.amount`），所以这里把 SignalData 的 `values` 逐字段展开；
    同时保留裸 `signal` 列（`value` 字段）以兼容只声明 8 因子的旧实现。
    """
    grouped: dict[str, dict[str, Any]] = {}
    for value in reading.values.values():
        row = grouped.setdefault(value.symbol, {"ts_code": value.symbol})
        payload = value.payload if isinstance(value.payload, dict) else {}
        for field_name, raw in _payload_fields(payload):
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                continue
            numeric = float(raw)
            if not math.isfinite(numeric):
                continue
            row[f"{value.signal}.{field_name}"] = numeric
            if field_name == "value":
                row[value.signal] = numeric
        ts_event = payload.get("ts_event")
        if isinstance(ts_event, int) and ts_event > 0:
            row["ts_event"] = max(row.get("ts_event", 0), ts_event)
    rows = []
    for symbol in sorted(grouped):
        row = grouped[symbol]
        if columns:
            # 显式列模式：只保留模型需要的列（字段名可能是裸名或点号名）。
            row = {
                key: value
                for key, value in row.items()
                if key in columns or key in {"ts_code", "trade_date", "ts_event"}
            }
        row["trade_date"] = trade_date or int(row.get("trade_date") or 0)
        rows.append(row)
    return rows


class InferencePipeline:
    def __init__(
        self,
        config: RunnerConfig,
        *,
        factor_snapshot: Optional[FactorSnapshot] = None,
        model: Optional[ModelRuntime] = None,
        writer: Optional[ScoreWriter] = None,
        now_ms=lambda: int(time.time() * 1000),
    ) -> None:
        self.config = config
        self.snapshot = factor_snapshot or FactorSnapshot(config.factor_shared_memory)
        self.model = model or ModelRuntime(config.expanded_path)
        self.writer = writer or ScoreWriter(
            config.score_shared_memory,
            release_id=config.release_id,
            task_id=config.task_id,
            strategy_id=config.strategy_id,
        )
        self._now_ms = now_ms
        self.stats = PipelineStats()
        try:
            self.model.load()
        except ModelRuntimeError as exc:
            raise PipelineError(f"模型加载失败：{exc}") from exc

    def step(self) -> BatchResult:
        reading = self.snapshot.read()
        if not reading.stable:
            self.stats.skipped_unstable += 1
            return BatchResult([], 0, 0, 0.0, 0.0)
        rows = rows_from_reading(
            reading, trade_date=self.config.trade_date
        )
        if not rows:
            self.stats.rounds += 1
            return BatchResult([], 0, 0, 0.0, 0.0)
        result = self.model.score(rows)
        self.stats.rounds += 1
        self.stats.input_rows += result.input_count
        self.stats.last_missing_ratio = result.missing_ratio
        if result.errors:
            self.stats.errors += 1
            self.stats.last_error = "；".join(result.errors)
            logger.warning("推理输出异常：%s", self.stats.last_error)
        now = self._now_ms()
        # 一轮几千行：批量写（恒定字段预编码 + 槽位缓存 + mtime 只 touch 一次），
        # 逐条 append 的语义完全一致。
        self.writer.append_many(
            [
                {
                    "trade_date": row.trade_date or self.config.trade_date
                    or int(time.strftime("%Y%m%d")),
                    "ts_code": row.ts_code,
                    "score": row.score,
                    "seal_prob": row.seal_prob,
                    "input_ts": 0,
                    "produced_at": now,
                }
                for row in result.rows
            ]
        )
        self.stats.output_rows += len(result.rows)
        return result

    def should_rotate(self, ratio: float = 0.8) -> bool:
        """槽位布局永不轮转（段大小恒定）；追加布局仍按 80% 切段。"""
        return self.writer.rotation_needed(ratio)

    def rotate(self, segment: str) -> None:
        """切到 supervisor 新建的下一分数段（因子段/模型不变）。"""
        from .score_writer import resolve_score_path

        path = resolve_score_path(segment)
        old = self.writer
        self.writer = ScoreWriter(
            path,
            release_id=self.config.release_id,
            task_id=self.config.task_id,
            strategy_id=self.config.strategy_id,
        )
        old.close()
        logger.info("分数段已切换：%s", segment)

    def close(self) -> None:
        try:
            self.snapshot.close()
        finally:
            self.writer.close()
            self.model.close()
