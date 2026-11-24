"""裸 LightGBM pkl 适配器（pkl_booster）。

权重是 QuantNext 导出的 user model：模块 ``qlib_user_models.u_*`` 不在本机，
加载靠 ``find_class`` 桩类兜底；这里用仓库根 ``pkl/`` 下的真实权重做冒烟。
"""

from pathlib import Path

import pytest

from app.models.pkl_booster import PklBoosterError, load_model

PKL_DIR = Path(__file__).resolve().parents[2] / "pkl"
CLF = PKL_DIR / "limit_up_b0_clf.pkl"
RANK = PKL_DIR / "limit_up_b0_rank.pkl"

pytestmark = pytest.mark.skipif(
    not CLF.is_file() or not RANK.is_file(),
    reason="仓库根 pkl/ 下缺少 limit_up_b0_{clf,rank}.pkl",
)


def test_load_binary_classifier_without_source_module():
    model = load_model(CLF)
    assert len(model.features) == 84
    assert model.features[0] == "huaxin_v1_0"
    assert model.objective == "binary"
    assert model.transform == "raw"  # binary 的 predict 已经是概率


def test_binary_predict_is_probability():
    model = load_model(CLF)
    out = model.predict([{}], trade_date=20261102)
    assert len(out) == 1
    assert 0.0 < out[0]["prob"] < 1.0
    assert out[0]["raw"] == pytest.approx(out[0]["prob"])


def test_missing_keys_become_nan_not_zero():
    """缺的键按 NaN（不是 0 兜底）。"""
    import math

    model = load_model(CLF)
    values = model._row_values({})
    assert all(math.isnan(value) for value in values)
    assert model.predict([{}])[0]["prob"] == pytest.approx(
        model.predict([[float("nan")] * 84])[0]["prob"], nan_ok=True
    )


def test_lambdarank_gets_sigmoid_unless_raw():
    model = load_model(RANK)
    assert model.objective == "lambdarank"
    assert model.transform == "sigmoid"
    out = model.predict([{}])[0]
    assert 0.0 < out["prob"] < 1.0
    assert out["prob"] != pytest.approx(out["raw"])
    raw = load_model(RANK, transform="raw").predict([{}])[0]
    assert raw["prob"] == pytest.approx(raw["raw"])


def test_named_and_positional_inputs_agree():
    model = load_model(CLF)
    named = model.predict([{feature: 1.0 for feature in model.features}])[0]["prob"]
    positional = model.predict([[1.0] * 84])[0]["prob"]
    assert named == pytest.approx(positional)


def test_positional_length_mismatch_raises():
    model = load_model(CLF)
    with pytest.raises(PklBoosterError, match="数量不匹配"):
        model.predict([[0.0] * 83])


def test_ts_code_passthrough():
    model = load_model(CLF)
    out = model.predict([{"ts_code": "600001.SH"}, {"ts_code": "000002.SZ"}])
    assert [row["ts_code"] for row in out] == ["600001.SH", "000002.SZ"]
