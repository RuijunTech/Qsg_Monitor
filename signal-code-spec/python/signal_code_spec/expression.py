"""表达式形式：起步阶段的轻量级表达方式。

信号与策略都可用"表达式"表达（简单场景停留在此层，复杂场景才写三段式代码）。
具体表达式引擎（evalexpr / rhai 等）留待实施阶段技术选型，这里只定义接口与数据模型。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Mapping, Protocol, runtime_checkable

from .types import ScoreValue, SignalId, SpecError, StrategyId, StrategyInput


@runtime_checkable
class ExpressionEngine(Protocol):
    """表达式引擎接口：在给定变量绑定下求值表达式，返回数值结果。"""

    def eval(self, expr: str, vars: Mapping[str, float]) -> float: ...


@dataclass
class ExpressionStrategy:
    """表达式策略：把"多个信号 → 综合打分"写成一条表达式文本。"""

    strategy_id: StrategyId
    expr: str
    var_map: Dict[str, SignalId] = field(default_factory=dict)

    def evaluate(self, engine: ExpressionEngine, input: StrategyInput) -> ScoreValue:
        vars: Dict[str, float] = {}
        for var, sig in self.var_map.items():
            if sig not in input.signals:
                raise SpecError.missing_signal(sig)
            vars[var] = input.signals[sig].score
        return ScoreValue(score=engine.eval(self.expr, vars))


@dataclass
class ExpressionSignal:
    """表达式信号：简单场景的规则表达式，如 ``"close / prev_close - 1 >= 0.08"``。"""

    signal_id: SignalId
    expr: str
    var_map: Dict[str, str] = field(default_factory=dict)
