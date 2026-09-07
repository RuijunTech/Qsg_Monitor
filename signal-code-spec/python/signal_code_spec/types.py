"""跨语言共享的类型定义（Python 端）。

与 ``rust/src/types.rs`` 一一对应，两端必须保持一致。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, NewType, Optional

CONTRACT_VERSION = "0.1.0"

# 标的代码，如 "600000.SH"
Symbol = NewType("Symbol", str)

# 毫秒级 epoch 时间戳
TimestampMs = int

SignalId = NewType("SignalId", str)
StrategyId = NewType("StrategyId", str)


class FieldType(str, Enum):
    F64 = "f64"
    I64 = "i64"
    BOOL = "bool"
    STR = "str"


class Timeframe(str, Enum):
    TICK = "tick"
    MINUTE = "minute"
    DAILY = "daily"
    WEEKLY = "weekly"


class DataSource(str, Enum):
    """原始数据来源。策略输入是信号值，不使用本枚举。"""

    HLIB = "hlib"
    TUSHARE = "tushare"
    DATAYES = "datayes"
    LEVEL2 = "level2"


# ---- C4: SpecErrorKind ----

class SpecErrorKind(str, Enum):
    """契约错误类型（与 Rust SpecError 变体一一对应）。"""

    missing_field = "missing_field"
    missing_signal = "missing_signal"
    type_mismatch = "type_mismatch"
    expression = "expression"
    score_out_of_range = "score_out_of_range"


# ---- C4: SpecError 类型化 ----

class SpecError(Exception):
    """契约错误。"""

    def __init__(self, kind: "SpecErrorKind", message: str) -> None:
        super().__init__(message)
        self.kind: SpecErrorKind = kind
        self.message: str = message

    @classmethod
    def missing_field(cls, name: str) -> "SpecError":
        return cls(SpecErrorKind.missing_field, f"missing required field `{name}`")

    @classmethod
    def missing_signal(cls, name: str) -> "SpecError":
        return cls(SpecErrorKind.missing_signal, f"missing required signal `{name}`")

    @classmethod
    def type_mismatch(cls, fld: str, expected: str, got: str) -> "SpecError":
        return cls(SpecErrorKind.type_mismatch, f"type mismatch for field `{fld}`: expected {expected}, got {got}")

    @classmethod
    def expression(cls, e: str) -> "SpecError":
        return cls(SpecErrorKind.expression, f"expression error: {e}")

    @classmethod
    def score_out_of_range(cls, id: str, score: float) -> "SpecError":
        return cls(SpecErrorKind.score_out_of_range, f"score out of range for `{id}`: {score}")


@dataclass(frozen=True)
class FieldValue:
    """跨语言字段值，对应 Rust 的 FieldValue 枚举。

    ``kind`` 取值：``"f64" | "i64" | "bool" | "str" | "null"``。
    """

    kind: str
    value: Any

    @classmethod
    def f64(cls, v: float) -> "FieldValue":
        return cls("f64", float(v))

    @classmethod
    def i64(cls, v: int) -> "FieldValue":
        return cls("i64", int(v))

    @classmethod
    def bool_(cls, v: bool) -> "FieldValue":
        return cls("bool", bool(v))

    @classmethod
    def string(cls, v: str) -> "FieldValue":
        return cls("str", str(v))

    @classmethod
    def null(cls) -> "FieldValue":
        return cls("null", None)

    def type_name(self) -> str:
        return self.kind

    def as_f64(self) -> Optional[float]:
        if self.kind in ("f64", "i64"):
            return float(self.value)
        return None

    def as_i64(self) -> Optional[int]:
        if self.kind == "i64":
            return int(self.value)
        return None


@dataclass(frozen=True)
class FieldSpec:
    """信号代码数据提取接口声明的单个字段需求。"""

    name: str
    source: DataSource
    dtype: FieldType
    timeframe: Timeframe
    required: bool = True


# ---- C2: ScoreValue 自动校验 ----

@dataclass(frozen=True)
class ScoreValue:
    """打分结果。score 为有限 float（越大越强），meta 为可选附加信息。

    构造时通过 __post_init__ 自动校验 score 有限性；
    Rust 端使用 ScoreValue::new，Python 端构造自动校验。
    frozen=True 确保构造后无法绕过校验直接修改字段。
    """

    score: float
    meta: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.score):
            raise SpecError.score_out_of_range("score", self.score)


@dataclass
class SignalInput:
    """信号代码的输入：某标的某时刻的原始数据快照 + 可选历史窗口。"""

    symbol: Symbol
    timestamp: TimestampMs
    fields: Dict[str, FieldValue] = field(default_factory=dict)
    history: Dict[str, List[FieldValue]] = field(default_factory=dict)

    def get_f64(self, name: str) -> float:
        v = self.fields.get(name)
        if v is None:
            raise SpecError.missing_field(name)
        out = v.as_f64()
        if out is None:
            raise SpecError.type_mismatch(name, "f64", v.type_name())
        return out

    def get_i64(self, name: str) -> int:
        v = self.fields.get(name)
        if v is None:
            raise SpecError.missing_field(name)
        out = v.as_i64()
        if out is None:
            raise SpecError.type_mismatch(name, "i64", v.type_name())
        return out


@dataclass
class StrategyInput:
    """策略代码的输入：某标的某时刻的已计算信号打分。"""

    symbol: Symbol
    timestamp: TimestampMs
    signals: Dict[SignalId, ScoreValue] = field(default_factory=dict)
