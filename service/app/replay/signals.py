"""历史回放用的 Python 信号实现（与 qsg-aggregation 的 Rust 预置信号对齐）。

遵循 signal-code-spec 的三段式 SignalCode，保证"实时计算"与"历史回放"用同一份逻辑。
"""

from signal_code_spec import (
    DataSource,
    FieldSpec,
    FieldType,
    ScoreValue,
    SignalId,
    SignalInput,
    Timeframe,
)


class PctChangeSignal:
    """涨幅信号：(close - prev_close) / prev_close。"""

    def signal_id(self) -> SignalId:
        return SignalId("pct_change")

    def required_fields(self) -> list[FieldSpec]:
        return [
            FieldSpec("close", DataSource.HLIB, FieldType.F64, Timeframe.DAILY),
            FieldSpec("prev_close", DataSource.HLIB, FieldType.F64, Timeframe.DAILY),
        ]

    def compute(self, input: SignalInput) -> ScoreValue:
        close = input.get_f64("close")
        prev = input.get_f64("prev_close")
        return ScoreValue(score=(close - prev) / prev)


class TurnoverNormSignal:
    """换手率归一化信号：turnover_rate / 100。"""

    def signal_id(self) -> SignalId:
        return SignalId("turnover_norm")

    def required_fields(self) -> list[FieldSpec]:
        return [
            FieldSpec("turnover_rate", DataSource.TUSHARE, FieldType.F64, Timeframe.DAILY),
        ]

    def compute(self, input: SignalInput) -> ScoreValue:
        return ScoreValue(score=input.get_f64("turnover_rate") / 100.0)


def default_signals() -> list:
    return [PctChangeSignal(), TurnoverNormSignal()]
