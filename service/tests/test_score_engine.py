from app.score.engine import ScoreEngine
from app.score.features import FeatureBuilder
from app.score.types import ScorePrediction

REQ = ["limit_up_amount.value", "limit_up_cancel.value"]


class FakeAlgorithm:
    strategy_id = "limit_up_v1"
    version = "1"

    def __init__(self):
        self.rows = []

    def required_factors(self):
        return list(REQ)

    def score(self, rows, trade_date):
        self.rows.extend(rows)
        return [ScorePrediction(str(row["symbol"]), 50.0, 0.5) for row in rows]


class FakeRepository:
    def __init__(self):
        self.written = []

    def upsert_scores(self, trade_date, strategy_id, predictions):
        self.written.append((trade_date, strategy_id, tuple(predictions)))
        return len(predictions)

    def board_pool(self, trade_date):
        raise AssertionError("ScoreEngine does not query board_pool")


def _frame(name, symbol, values):
    return {
        "name": name,
        "symbol": symbol,
        "values": [[key, value] for key, value in values],
    }


def _engine():
    algorithm = FakeAlgorithm()
    repository = FakeRepository()
    features = FeatureBuilder(REQ, default_missing={}, placeholder_zero=frozenset())
    return ScoreEngine(algorithm, repository, features=features)


def test_engine_builds_rows_and_persists_predictions():
    engine = _engine()
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        _frame("limit_up_cancel", "600000.SH", [("value", 3.0)]),
        _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
    ]

    result = engine.run_cycle(frames, "20261010")

    assert result.rows == 1
    assert result.incomplete == 1
    assert result.written == 1
    assert [(p.symbol, p.score, p.seal_prob) for p in result.predictions] == [
        ("600000.SH", 50.0, 0.5)
    ]
    assert repository_written(engine) == [
        ("20261010", "limit_up_v1", result.predictions)
    ]


def repository_written(engine):
    return engine.repository.written


def test_engine_ranks_full_universe_then_filters_pool():
    engine = _engine()
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        _frame("limit_up_cancel", "600000.SH", [("value", 3.0)]),
        _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
        _frame("limit_up_cancel", "000001.SZ", [("value", 3.0)]),
    ]

    result = engine.run_cycle(frames, "20261010", pool={"000001.SZ"})

    assert [row["symbol"] for row in engine.algorithm.rows] == [
        "600000.SH",
        "000001.SZ",
    ]
    assert [p.symbol for p in result.predictions] == ["000001.SZ"]


def test_engine_empty_pool_skips_algorithm_and_repository():
    engine = _engine()
    result = engine.run_cycle(
        [_frame("limit_up_amount", "600000.SH", [("value", 1.0)])],
        "20261010",
        pool=set(),
    )

    assert result.rows == 0
    assert result.predictions == ()
    assert result.written == 0
    assert engine.algorithm.rows == []
    assert engine.repository.written == []


def test_engine_can_return_without_persistence():
    engine = _engine()
    engine.repository = None
    result = engine.run_cycle(
        [
            _frame("limit_up_amount", "600000.SH", [("value", 1.0)]),
            _frame("limit_up_cancel", "600000.SH", [("value", 2.0)]),
        ],
        "20261010",
        persist=False,
    )

    assert result.rows == 1
    assert result.written == 0
    assert len(result.predictions) == 1
