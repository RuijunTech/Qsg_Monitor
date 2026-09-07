"""契约 smoke test：读取共享 fixture，跑参考实现，断言产出与 fixture 期望一致。

与 ``rust/tests/contract_smoke.rs`` 读取同一份 fixture，两端产出必须相同。
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from signal_code_spec import (  # noqa: E402
    DataSource,
    FieldSpec,
    FieldType,
    ScoreValue,
    SignalId,
    SignalInput,
    StrategyId,
    StrategyInput,
    Timeframe,
)

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "smoke.json"


def load_fixture():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def field_value(v):
    from signal_code_spec import FieldValue

    if isinstance(v, bool):
        return FieldValue.bool_(v)
    if isinstance(v, int):
        return FieldValue.i64(v)
    if isinstance(v, float):
        return FieldValue.f64(v)
    if isinstance(v, str):
        return FieldValue.string(v)
    return FieldValue.null()


def to_signal_input(fx):
    return SignalInput(
        symbol=fx["symbol"],
        timestamp=fx["timestamp"],
        fields={k: field_value(v) for k, v in fx["fields"].items()},
    )


class PctChangeSignal:
    def signal_id(self) -> SignalId:
        return SignalId("pct_change")

    def required_fields(self):
        return [
            FieldSpec("close", DataSource.HLIB, FieldType.F64, Timeframe.DAILY),
            FieldSpec("prev_close", DataSource.HLIB, FieldType.F64, Timeframe.DAILY),
        ]

    def compute(self, input: SignalInput) -> ScoreValue:
        close = input.get_f64("close")
        prev = input.get_f64("prev_close")
        return ScoreValue(score=(close - prev) / prev)


class TurnoverNormSignal:
    def signal_id(self) -> SignalId:
        return SignalId("turnover_norm")

    def required_fields(self):
        return [FieldSpec("turnover_rate", DataSource.TUSHARE, FieldType.F64, Timeframe.DAILY)]

    def compute(self, input: SignalInput) -> ScoreValue:
        return ScoreValue(score=input.get_f64("turnover_rate") / 100.0)


class FirstBoardStrategy:
    def strategy_id(self) -> StrategyId:
        return StrategyId("first_board")

    def required_signals(self):
        return [SignalId("pct_change"), SignalId("turnover_norm")]

    def compute(self, input: StrategyInput) -> ScoreValue:
        pct = input.signals[SignalId("pct_change")].score
        turnover = input.signals[SignalId("turnover_norm")].score
        return ScoreValue(score=0.6 * pct + 0.4 * turnover)


class ContractSmokeTest(unittest.TestCase):
    def test_matches_fixture(self):
        fx = load_fixture()
        sinput = to_signal_input(fx)

        pct = PctChangeSignal().compute(sinput)
        turnover = TurnoverNormSignal().compute(sinput)
        self.assertAlmostEqual(pct.score, fx["expected"]["signals"]["pct_change"], places=9)
        self.assertAlmostEqual(turnover.score, fx["expected"]["signals"]["turnover_norm"], places=9)

        st_input = StrategyInput(
            symbol=sinput.symbol,
            timestamp=sinput.timestamp,
            signals={
                SignalId("pct_change"): pct,
                SignalId("turnover_norm"): turnover,
            },
        )
        strat = FirstBoardStrategy().compute(st_input)
        self.assertAlmostEqual(strat.score, fx["expected"]["strategy"]["first_board"], places=9)


if __name__ == "__main__":
    unittest.main()
