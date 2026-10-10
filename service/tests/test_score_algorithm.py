import importlib

import pandas as pd

from app.score.algorithm import LimitUpAlgorithm, _lock_for
from app.score.limit_up.preprocess import CROSS_FEATURE_NAMES
from app.score.types import STRATEGY_ID_LIMIT_UP_V1


class FakeModel:
    feature_names = [f"raw.{i}" for i in range(65)] + list(CROSS_FEATURE_NAMES)

    def predict(self, factors, skip_invalid=False):
        assert skip_invalid is True
        assert list(factors["symbol"]) == ["600000.SH", "000001.SZ"]
        return pd.DataFrame(
            {
                "symbol": factors["symbol"],
                "prob_limit_close": [0.8, 0.6],
                "next_open_to_limit_gain": [99.0, 20.0],
                "next_open_to_limit_rank": [75.0, 25.0],
            }
        )


def test_limit_up_algorithm_maps_outputs(monkeypatch):
    predict_module = importlib.import_module("app.score.limit_up.predict")
    model = FakeModel()
    monkeypatch.setattr(predict_module, "get_model", lambda model_dir=None: model)
    algorithm = LimitUpAlgorithm("/model")

    required = algorithm.required_factors()
    assert algorithm.strategy_id == STRATEGY_ID_LIMIT_UP_V1
    assert len(required) == 65
    assert algorithm.loaded is True

    predictions = algorithm.score(
        [{"date": 20261010, "symbol": "600000.SH"}, {"symbol": "000001.SZ"}],
        "20261010",
    )
    assert [(p.symbol, p.score, p.seal_prob) for p in predictions] == [
        ("600000.SH", 75.0, 0.8),
        ("000001.SZ", 25.0, 0.6),
    ]


def test_model_lock_is_shared_for_same_directory():
    one = LimitUpAlgorithm("/models/limit_up")
    two = LimitUpAlgorithm("/models/limit_up")
    three = LimitUpAlgorithm("/models/other")

    assert one._lock is two._lock
    assert one._lock is not three._lock
    assert one._lock is _lock_for("/models/limit_up")


def test_model_lock_is_shared_for_equivalent_paths(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()

    direct = LimitUpAlgorithm(model_dir)
    dotted = LimitUpAlgorithm(tmp_path / "." / "model")
    parent = LimitUpAlgorithm(tmp_path / "other" / ".." / "model")

    assert direct._lock is dotted._lock
    assert direct._lock is parent._lock
    assert direct.model_dir == model_dir.resolve()
