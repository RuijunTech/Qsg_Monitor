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

# 行式/列式输出都保留的元数据列。
_ROW_META_COLUMNS = frozenset({"ts_code", "trade_date", "ts_event"})

# `signal.field` 列名缓存：一轮要拼 30~40 万次，组合数只有几十个。
_COLUMN_NAME_CACHE: dict[tuple[str, str], str] = {}


def _column_name(signal: str, field_name: str) -> str:
    """返回 `signal.field` 列名（带缓存）。"""
    key = (signal, field_name)
    name = _COLUMN_NAME_CACHE.get(key)
    if name is None:
        name = f"{signal}.{field_name}"
        _COLUMN_NAME_CACHE[key] = name
    return name


class PipelineError(RuntimeError):
    """管线不可恢复错误（模型/段不合法）。"""


@dataclass
class PipelineStats:
    rounds: int = 0
    input_rows: int = 0
    output_rows: int = 0
    skipped_unstable: int = 0
    skipped_unchanged: int = 0
    rebuilds: int = 0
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


def _payload_columns(signal: str, payload: dict[str, Any]) -> list[tuple[str, float]]:
    """把一条 SignalData 展开成 `[(列名, 数值), ...]`（与 `_group_by_symbol` 同规则）。"""
    out: list[tuple[str, float]] = []
    for field_name, raw in _payload_fields(payload):
        if not isinstance(raw, (int, float)) or isinstance(raw, bool):
            continue
        numeric = float(raw)
        if not math.isfinite(numeric):
            continue
        out.append((_column_name(signal, field_name), numeric))
        if field_name == "value":
            out.append((signal, numeric))
    return out


def _group_by_symbol(
    reading: FactorReading,
    signal_fields: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, dict[str, Any]]:
    """把因子值按 symbol 归并成 `{symbol: {列名: 数值}}`。

    模型的原始输入是 `factors_*.csv` schema（`signal.field` 列，例如
    `limit_up_amount.amount`），所以这里把 SignalData 的 `values` 逐字段展开；
    同时保留裸 `signal` 列（`value` 字段）以兼容只声明 8 因子的旧实现。
    """
    grouped: dict[str, dict[str, Any]] = {}
    for value in reading.values.values():
        row = grouped.get(value.symbol)
        if row is None:
            row = grouped[value.symbol] = {"ts_code": value.symbol}
        payload = value.payload if isinstance(value.payload, dict) else {}
        signal = value.signal
        # 顺手记下每个 signal 的字段集合（只对每个 signal 的第一条 payload 收集，
        # 之后每条 payload 只多一次 dict 查询）——增量路径清槽位时要用。
        names: list[str] | None = None
        if signal_fields is not None and signal not in signal_fields:
            names = []
        for field_name, raw in _payload_fields(payload):
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                continue
            numeric = float(raw)
            if not math.isfinite(numeric):
                continue
            column = _column_name(signal, field_name)
            row[column] = numeric
            if names is not None:
                names.append(column)
            if field_name == "value":
                row[signal] = numeric
                if names is not None:
                    names.append(signal)
        if names is not None:
            signal_fields[signal] = tuple(names)
        ts_event = payload.get("ts_event")
        if isinstance(ts_event, int) and ts_event > 0:
            previous = row.get("ts_event", 0)
            if ts_event > previous:
                row["ts_event"] = ts_event
    return grouped


def rows_from_reading(
    reading: FactorReading,
    *,
    columns: tuple[str, ...] | None = None,
    trade_date: int = 0,
) -> list[dict[str, Any]]:
    """把 `{(signal,symbol): value}` 宽表化成每个 symbol 一行（行序 = symbol 升序）。"""
    grouped = _group_by_symbol(reading)
    rows = []
    for symbol in sorted(grouped):
        source = grouped[symbol]
        if columns:
            # 显式列模式：只保留模型需要的列（字段名可能是裸名或点号名）。
            row = {
                key: value
                for key, value in source.items()
                if key in columns or key in _ROW_META_COLUMNS
            }
        else:
            row = dict(source)
        row["trade_date"] = trade_date or int(row.get("trade_date") or 0)
        rows.append(row)
    return rows


def columns_from_reading(
    reading: FactorReading,
    *,
    columns: tuple[str, ...] | None = None,
    trade_date: int = 0,
) -> dict[str, list[Any]]:
    """`rows_from_reading` 的列式等价物：`{列名: [值, ...]}`（行序 = symbol 升序）。

    行式输出要建 5000 个几十键的 dict，模型侧再把它们转成 DataFrame；列式输出让
    `ModelRuntime._build_frame_columns` 直接 `pandas.DataFrame(字段字典)`，
    省掉“逐行 dict + DataFrame(from_records)”这一大块纯拷贝开销。某 symbol 缺该
    字段时该行填 `None`（与行式缺键等价，模型侧按 D1 填 0）。
    """
    grouped = _group_by_symbol(reading)
    symbols = sorted(grouped)
    count = len(symbols)
    out: dict[str, list[Any]] = {}
    for index, symbol in enumerate(symbols):
        source = grouped[symbol]
        if columns:
            source = {
                key: value
                for key, value in source.items()
                if key in columns or key in _ROW_META_COLUMNS
            }
        source["trade_date"] = trade_date or int(source.get("trade_date") or 0)
        for key, value in source.items():
            column = out.get(key)
            if column is None:
                column = out[key] = [None] * count
            column[index] = value
    return out


class _ColumnCache:
    """因子段 → 模型输入列的增量缓存。

    每轮只有 20~25% 的槽会变（宿主原地覆盖），但全量「展开 + 转置」要遍历 30~40
    万个字段（实测 ~180ms/轮）。这里按 `FactorReading.changed` 增量维护列数组：

    * 变了的 `(signal, symbol)` 只重写它自己的几个字段；
    * 新 symbol 在所有列尾部追加一行；
    * 槽被清空则把该 signal 给这一行贡献的列清空；
    * 任何一个前提不成立（无变更清单 / 某 signal 字段集变了 / 需要 `ts_event`
      这种跨 signal 聚合列）就返回 `None`，由调用方全量重建 —— 永远正确优先。
    """

    def __init__(self, columns: tuple[str, ...], trade_date: int) -> None:
        self._tracked = tuple(columns)
        self._trade_date = trade_date
        # `ts_event` 是行内多个 signal 取 max，增量不好维护：直接不用增量。
        self._usable = bool(self._tracked) and "ts_event" not in self._tracked
        self._signal_fields: dict[str, tuple[str, ...]] = {}
        # symbol → 当前有哪些 signal 的值（一个 symbol 的值全没了，这一行必须消失）
        self._row_signals: dict[str, set[str]] = {}
        self._symbols: list[str] = []
        self._index: dict[str, int] = {}
        self._columns: dict[str, list[Any]] = {}
        self._ready = False

    def rebuild(self, reading: FactorReading) -> dict[str, list[Any]]:
        signal_fields: dict[str, tuple[str, ...]] = {}
        grouped = _group_by_symbol(reading, signal_fields)
        symbols = sorted(grouped)
        count = len(symbols)
        columns: dict[str, list[Any]] = {
            name: [None] * count for name in self._tracked
        }
        columns["ts_code"] = list(symbols)
        columns["trade_date"] = [self._trade_date] * count
        for index, symbol in enumerate(symbols):
            row = grouped[symbol]
            for name in self._tracked:
                value = row.get(name)
                if value is not None:
                    columns[name][index] = value
        row_signals: dict[str, set[str]] = {}
        for value in reading.values.values():
            row_signals.setdefault(value.symbol, set()).add(value.signal)
        self._signal_fields = signal_fields
        self._symbols = symbols
        self._index = {symbol: index for index, symbol in enumerate(symbols)}
        self._row_signals = row_signals
        self._columns = columns
        self._ready = self._usable
        return columns

    def apply(self, reading: FactorReading) -> Optional[dict[str, list[Any]]]:
        """按变更清单更新列缓存；返回 `None` 表示需要全量重建。"""
        changed = reading.changed
        if changed is None or not self._ready:
            return None
        columns = self._columns
        for key in changed:
            value = reading.values.get(key)
            if value is None:
                # 槽被清空：该 signal 给这一行贡献的列全部清空。
                fields = self._signal_fields.get(key[0])
                index = self._index.get(key[1])
                signals = self._row_signals.get(key[1])
                if fields is None or index is None or signals is None:
                    return None
                for name in fields:
                    column = columns.get(name)
                    if column is not None:
                        column[index] = None
                signals.discard(key[0])
                if not signals:
                    # 这个 symbol 一条因子值都不剩了：全量展开里它不再有行，
                    # 增量维护没法在中间删行 —— 交给全量重建。
                    return None
                continue
            index = self._index.get(value.symbol)
            if index is None:
                # 新 symbol：每一列尾部补一行（None）。
                index = len(self._symbols)
                self._symbols.append(value.symbol)
                self._index[value.symbol] = index
                for column in columns.values():
                    column.append(None)
                columns["ts_code"][index] = value.symbol
                columns["trade_date"][index] = self._trade_date
            signals = self._row_signals.get(value.symbol)
            if signals is None:
                signals = self._row_signals[value.symbol] = set()
            signals.add(value.signal)
            payload = value.payload if isinstance(value.payload, dict) else {}
            fields = _payload_columns(value.signal, payload)
            names = tuple(name for name, _ in fields)
            known = self._signal_fields.get(value.signal)
            if known is None:
                self._signal_fields[value.signal] = names
            elif known != names:
                # 该 signal 的字段集合变了（升级/换实现）：记下新 schema 后重建一次。
                self._signal_fields[value.signal] = names
                return None
            for name, numeric in fields:
                column = columns.get(name)
                if column is not None:
                    column[index] = numeric
        return columns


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
        # 上一轮因子段的签名：ver 向量未变 ⇒ 分数必然相同，可整轮跳过。
        self._last_signature: Optional[bytes] = None
        self.stats = PipelineStats()
        try:
            self.model.load()
        except ModelRuntimeError as exc:
            raise PipelineError(f"模型加载失败：{exc}") from exc
        # 模型列在 `load()` 里由 contract 定下，缓存必须在 load 之后建。
        self._column_cache = _ColumnCache(self.model.columns, config.trade_date)

    def step(self) -> BatchResult:
        reading = self.snapshot.read()
        if not reading.stable:
            self.stats.skipped_unstable += 1
            return BatchResult([], 0, 0, 0.0, 0.0)
        if self._last_signature is not None and reading.signature == self._last_signature:
            # 因子段 ver 向量与上一轮完全一致 ⇒ 输入值没变 ⇒ 分数必然相同。
            # 停盘/暂停时宿主不再写段，这里跳过 30~40 万字段的宽表重建与模型推理，
            # 只把分数段 mtime 推新（下游按段新鲜度判活）。
            self.stats.skipped_unchanged += 1
            self._keep_fresh()
            return BatchResult([], 0, 0, 0.0, 0.0)
        columns = self._column_cache.apply(reading)
        if columns is None:
            columns = self._column_cache.rebuild(reading)
            self.stats.rebuilds += 1
        if not columns.get("ts_code"):
            self._last_signature = reading.signature
            self.stats.rounds += 1
            return BatchResult([], 0, 0, 0.0, 0.0)
        result = self.model.score_columns(columns)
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
        self._last_signature = reading.signature
        return result

    def _keep_fresh(self) -> None:
        """输入未变时只刷新分数段 mtime，避免被当成“写者卡死”。"""
        try:
            self.writer.touch()
        except (ScoreWriterError, ValueError, OSError) as exc:  # 只影响观测
            logger.debug("分数段 touch 失败：%s", exc)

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
        # 新段是空的：签名缓存必须失效，否则会因为“输入没变”而一轮都不写。
        self._last_signature = None
        logger.info("分数段已切换：%s", segment)

    def close(self) -> None:
        try:
            self.snapshot.close()
        finally:
            self.writer.close()
            self.model.close()
