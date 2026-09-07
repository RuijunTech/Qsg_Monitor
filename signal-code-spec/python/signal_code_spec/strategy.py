"""策略代码三段式接口。"""

from __future__ import annotations

from typing import List, Protocol, runtime_checkable

from .types import ScoreValue, SignalId, StrategyId, StrategyInput


@runtime_checkable
class StrategyCode(Protocol):
    """策略代码 = "多个信号 → 综合打分"。

    与信号代码对称，但数据提取接口固定为"读已计算好的信号数值"（而非原始数据）：
    ① 数据提取接口：``required_signals()`` 声明依赖哪些信号。
    ② 处理逻辑：``compute()`` 组合信号打分。
    ③ 输出接口由调度器决定，不属于本接口。
    """

    def strategy_id(self) -> StrategyId: ...

    def required_signals(self) -> List[SignalId]: ...

    def compute(self, input: StrategyInput) -> ScoreValue: ...
