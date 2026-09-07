"""信号代码三段式接口。"""

from __future__ import annotations

from typing import List, Protocol, runtime_checkable

from .types import FieldSpec, ScoreValue, SignalId, SignalInput


@runtime_checkable
class SignalCode(Protocol):
    """信号代码 = "原始数据 → 单项打分"。

    三段式：
    ① 数据提取接口：``required_fields()`` 声明需要哪些原始字段。
    ② 处理逻辑：``compute()`` 按声明字段计算打分。
    ③ 输出接口由调度器根据场景决定（实时 → 共享内存 / 回放 → 本地硬盘），不属于本接口。
    """

    def signal_id(self) -> SignalId: ...

    def required_fields(self) -> List[FieldSpec]: ...

    def compute(self, input: SignalInput) -> ScoreValue: ...
