"""订阅过滤：判断一条记录是否匹配某个订阅。"""

from ..ingress.records import Record, SignalRecord, StrategyRecord
from .models import Subscription


def match(record: Record, sub: Subscription) -> bool:
    f = sub.filter

    if isinstance(record, SignalRecord):
        if "signal" not in f.record_kinds:
            return False
        if f.signal_ids is not None and record.signal_id not in f.signal_ids:
            return False
    else:
        if "strategy" not in f.record_kinds:
            return False
        if f.strategy_ids is not None and record.strategy_id not in f.strategy_ids:
            return False

    if f.symbols is not None and record.symbol not in f.symbols:
        return False

    if f.min_score is not None and record.score < f.min_score:
        return False

    return True
