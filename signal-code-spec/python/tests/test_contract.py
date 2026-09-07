"""契约 smoke test：读取共享 fixture，跑参考实现，断言产出与 fixture 期望一致。

与 ``rust/tests/contract_smoke.rs`` 读取同一份 fixture，两端产出必须相同。
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from signal_code_spec import (  # noqa: E402
    CONTRACT_VERSION,
    DataSource,
    FieldSpec,
    FieldType,
    ScoreValue,
    SignalId,
    SignalInput,
    SpecError,
    SpecErrorKind,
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


def to_signal_input(symbol, timestamp, fields_dict):
    return SignalInput(
        symbol=symbol,
        timestamp=timestamp,
        fields={k: field_value(v) for k, v in fields_dict.items()},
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
    def setUp(self):
        self.fx = load_fixture()

    # ---- original smoke test ----

    def test_matches_fixture(self):
        fx = self.fx
        sinput = to_signal_input(fx["symbol"], fx["timestamp"], fx["fields"])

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

    # ---- C3: contract_version ----

    def test_contract_version_matches_fixture(self):
        self.assertEqual(CONTRACT_VERSION, self.fx["contract_version"])

    # ---- C3: metadata consistency ----

    def test_signals_metadata_match_impl(self):
        fx = self.fx

        # pct_change
        pct_meta = fx["signals_metadata"]["pct_change"]
        self.assertEqual(PctChangeSignal().signal_id(), pct_meta["signal_id"])
        actual_fields = PctChangeSignal().required_fields()
        meta_fields = pct_meta["required_fields"]
        self.assertEqual(len(actual_fields), len(meta_fields))
        for af, mf in zip(actual_fields, meta_fields):
            self.assertEqual(af.name, mf["name"])
            self.assertEqual(af.source.value, mf["source"])
            self.assertEqual(af.dtype.value, mf["dtype"])
            self.assertEqual(af.timeframe.value, mf["timeframe"])
            self.assertEqual(af.required, mf["required"])

        # turnover_norm
        tn_meta = fx["signals_metadata"]["turnover_norm"]
        self.assertEqual(TurnoverNormSignal().signal_id(), tn_meta["signal_id"])
        actual_tn = TurnoverNormSignal().required_fields()
        meta_tn = tn_meta["required_fields"]
        self.assertEqual(len(actual_tn), len(meta_tn))
        for af, mf in zip(actual_tn, meta_tn):
            self.assertEqual(af.name, mf["name"])
            self.assertEqual(af.source.value, mf["source"])
            self.assertEqual(af.dtype.value, mf["dtype"])
            self.assertEqual(af.timeframe.value, mf["timeframe"])
            self.assertEqual(af.required, mf["required"])

    def test_strategies_metadata_match_impl(self):
        fx = self.fx
        fb_meta = fx["strategies_metadata"]["first_board"]
        self.assertEqual(FirstBoardStrategy().strategy_id(), fb_meta["strategy_id"])
        actual_sigs = [s for s in FirstBoardStrategy().required_signals()]
        self.assertEqual(actual_sigs, fb_meta["required_signals"])

    # ---- C3: error_cases ----

    def test_error_cases(self):
        fx = self.fx
        for case in fx["error_cases"]:
            sinput = to_signal_input(fx["symbol"], fx["timestamp"], case["fields"])
            with self.assertRaises(SpecError, msg=f"case {case['id']} should raise SpecError") as ctx:
                PctChangeSignal().compute(sinput)
            self.assertEqual(
                ctx.exception.kind.value,
                case["expected_error"],
                f"case {case['id']}: expected kind {case['expected_error']}, got {ctx.exception.kind.value}",
            )

    # ---- C2+C3: ScoreValue rejects NaN / Infinity ----

    def test_score_value_rejects_nan(self):
        with self.assertRaises(SpecError) as ctx:
            ScoreValue(score=float("nan"))
        self.assertEqual(ctx.exception.kind, SpecErrorKind.score_out_of_range)

    def test_score_value_rejects_inf(self):
        with self.assertRaises(SpecError) as ctx:
            ScoreValue(score=float("inf"))
        self.assertEqual(ctx.exception.kind, SpecErrorKind.score_out_of_range)

    def test_score_value_rejects_neg_inf(self):
        with self.assertRaises(SpecError) as ctx:
            ScoreValue(score=float("-inf"))
        self.assertEqual(ctx.exception.kind, SpecErrorKind.score_out_of_range)

    def test_score_value_accepts_finite(self):
        sv = ScoreValue(score=0.0)
        self.assertEqual(sv.score, 0.0)
        sv2 = ScoreValue(score=-1.5)
        self.assertEqual(sv2.score, -1.5)


if __name__ == "__main__":
    unittest.main()
