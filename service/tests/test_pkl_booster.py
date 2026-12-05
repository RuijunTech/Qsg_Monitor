"""裸 pkl 适配器（pkl_booster）：LightGBM / XGBoost 权重都能读。

权重是 QuantNext 导出的 user model：模块 ``qlib_user_models.u_*`` 不在本机，
加载靠 ``find_class`` 桩类兜底。

**用哪份权重做冒烟**：固定用**部署 bundle** 里的主链权重（249 特征，
`service/models/limit_up_v3/v1/model/`）。非 binary 路径（回归 → sigmoid）另用已退役的
84 特征 bundle 的 reg/rank 权重验证，那只存在时跑（权重不在 git 里）。
"""

from pathlib import Path

import pytest

from app.models.pkl_booster import PklBoosterError, load_model

REPO_ROOT = Path(__file__).resolve().parents[2]
PKL_DIR = REPO_ROOT / "service" / "models" / "limit_up_v3" / "v1" / "model"
CLF = PKL_DIR / "limit_up_b0_clf.pkl"
#: 主链模型的列数（`limit_up_v3` = 249 列）。
N_FEATURES = 249

#: 非 binary 路径（回归权重 → sigmoid）用的历史权重：84 特征链路已退役，
#: 权重不在 git 里，目录缺失时只跳过那一只测试。
LEGACY_DIR = REPO_ROOT / "service" / "models" / "limit_up_v2" / "v1" / "model"
RANK = next(
    (p for p in (LEGACY_DIR / "limit_up_b0_reg.pkl", LEGACY_DIR / "limit_up_b0_rank.pkl") if p.is_file()),
    LEGACY_DIR / "limit_up_b0_reg.pkl",
)

pytestmark = pytest.mark.skipif(
    not CLF.is_file(), reason="service/models/limit_up_v3/v1/model 下缺少 limit_up_b0_clf.pkl"
)
needs_rank = pytest.mark.skipif(
    not RANK.is_file(), reason="无历史回归权重（84 特征链路已退役，权重不入 git）"
)


def test_load_binary_classifier_without_source_module():
    model = load_model(CLF)
    assert len(model.features) == N_FEATURES
    assert model.features[0] == "huaxin_v1_0"
    # xgboost 给 `binary:logistic`，LightGBM 给 `binary`：两种都算二分类正类概率
    assert model.objective.startswith("binary")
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
        model.predict([[float("nan")] * N_FEATURES])[0]["prob"], nan_ok=True
    )


@needs_rank
def test_score_model_gets_sigmoid_unless_raw():
    model = load_model(RANK)    # 回归目标（xgboost 是 ``reg:squarederror``，LightGBM 是 ``regression``）：
    # 非 binary 的原始分要过 sigmoid 才落到 (0,1)，否则用 transform="raw"。
    assert not model.objective.startswith("binary")
    assert model.objective == "regression" or model.objective.startswith("reg:")
    assert model.transform == "sigmoid"
    out = model.predict([{}])[0]
    assert 0.0 < out["prob"] < 1.0
    assert out["prob"] != pytest.approx(out["raw"])
    raw = load_model(RANK, transform="raw").predict([{}])[0]
    assert raw["prob"] == pytest.approx(raw["raw"])


def test_named_and_positional_inputs_agree():
    model = load_model(CLF)
    named = model.predict([{feature: 1.0 for feature in model.features}])[0]["prob"]
    positional = model.predict([[1.0] * N_FEATURES])[0]["prob"]
    assert named == pytest.approx(positional)


def test_positional_length_mismatch_raises():
    model = load_model(CLF)
    with pytest.raises(PklBoosterError, match="数量不匹配"):
        model.predict([[0.0] * (N_FEATURES - 1)])


def test_ts_code_passthrough():
    model = load_model(CLF)
    out = model.predict([{"ts_code": "600001.SH"}, {"ts_code": "000002.SZ"}])
    assert [row["ts_code"] for row in out] == ["600001.SH", "000002.SZ"]
