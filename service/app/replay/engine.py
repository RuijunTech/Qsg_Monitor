"""历史回放引擎：把历史快照喂给信号代码，产出打分序列（供验证）。"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from signal_code_spec import FieldValue, SignalInput


@dataclass
class HistoricalSnapshot:
    """某标的某交易日的历史快照。"""

    symbol: str
    date: str  # YYYY-MM-DD
    fields: Dict[str, float]  # 字段名 -> 数值
    next_day_return: Optional[float] = None  # 次日涨跌幅（用于验证打分有效性）


@dataclass
class ReplayRecord:
    symbol: str
    date: str
    signal_id: str
    score: float
    next_day_return: Optional[float] = None


class ReplayEngine:
    """把历史快照按时间顺序喂给信号代码，产出打分序列。

    与实时调度共用同一份 SignalCode（三段式），调用方式一致——
    这正是"历史回放需覆盖预置信号"得以成立的基础。
    """

    def replay(self, signals: List, snapshots: List[HistoricalSnapshot]) -> List[ReplayRecord]:
        records: List[ReplayRecord] = []
        for snap in snapshots:
            fields = {k: FieldValue.f64(v) for k, v in snap.fields.items()}
            sinput = SignalInput(symbol=snap.symbol, timestamp=0, fields=fields)
            for sig in signals:
                try:
                    score = sig.compute(sinput).score
                except Exception:
                    # 缺字段等跳过该信号，不中断整批回放
                    continue
                records.append(
                    ReplayRecord(
                        symbol=snap.symbol,
                        date=snap.date,
                        signal_id=str(sig.signal_id()),
                        score=score,
                        next_day_return=snap.next_day_return,
                    )
                )
        return records
