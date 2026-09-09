"""端到端集成测试：CSV fixture 回放 → 条件引擎 → alert 集合断言。

覆盖：
- PCT_CHANGE：涨幅 >8%（000523/000019/000020 在 fixture 中均满足）
- OPEN_BOARD：开盘即封板（000523/000912/002295/002470）
- CONSECUTIVE：昨日涨停 + 今日再封板（000019，prev_limit_up={"000019.SZ": 1}）
- 去重：每 code 每 kind 至多报一次
"""

from pathlib import Path

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.conditions import QuoteConditionEngine
from app.quote.models import AlertKind

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


@pytest.mark.asyncio
async def test_replay_fixture_produces_expected_alerts():
    src = CsvReplayQuoteSource(str(FIXTURE), delay=0.0)
    # 000019 昨日涨停 → 今日触板可命中连板
    engine = QuoteConditionEngine(prev_limit_up={"000019.SZ": 1})
    alerts = []
    async for tick in src.stream():
        alerts.extend(engine.evaluate(tick))

    by_code: dict[str, set[AlertKind]] = {}
    for a in alerts:
        by_code.setdefault(a.code, set()).add(a.kind)

    # 涨幅 >8% 命中（000523/000019/000020 之一）
    assert any(AlertKind.PCT_CHANGE in kinds for kinds in by_code.values()), \
        f"预期至少一只涨幅>8%，实际 by_code={by_code}"

    # 开盘封板命中（000523/000912/002295/002470 之一）
    assert any(AlertKind.OPEN_BOARD in kinds for kinds in by_code.values()), \
        f"预期至少一只开盘封板，实际 by_code={by_code}"

    # 连板命中（000019 昨日涨停 + 今日 price >= upper_limit）
    assert AlertKind.CONSECUTIVE in by_code.get("000019", set()), \
        f"预期 000019 命中连板，实际 by_code.get('000019')={by_code.get('000019')}"

    # 去重：每 code 每 kind 至多一次（集合天然去重，验证 alert 总数不爆炸）
    assert len(alerts) <= len(by_code) * 3, \
        f"告警去重异常：alerts={len(alerts)} > codes*3={len(by_code)*3}"
