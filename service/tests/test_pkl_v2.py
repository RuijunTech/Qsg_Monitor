"""84 特征 pkl 模型入口（`app.models.pkl_v2`）的回归测试。

跑法::

    service/.venv/bin/python -m pytest service/tests/test_pkl_v2.py -q

依赖（缺失则跳过）：
- `service/models/limit_up_v2/v1/model/`（bundle：pkl + feature_sources.json）
- `data/` 三个日线文件
- `/dev/shm/qsg_factors_step1`（真因子段；只有端到端用例需要）
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from app.models.pkl_v2 import (
    OUT_SCORE,
    OUT_SEAL_PROB,
    PklV2Error,
    load_model,
)
from app.score.pkl84 import FEATURE_NAMES, SPECS, feature_map

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = REPO_ROOT / "service" / "models" / "limit_up_v2" / "v1" / "model"
SEGMENT = Path("/dev/shm/qsg_factors_step1")
DAILY_K = REPO_ROOT / "data" / "daily_k_150d.parquet"

pytestmark = pytest.mark.skipif(
    not BUNDLE.is_dir(), reason="缺少 service/models/limit_up_v2/v1/model bundle"
)


def _row(code: str = "600000.SH") -> dict:
    row = {"ts_code": code}
    for spec in SPECS:
        if spec.source == feature_map.SOURCE_SHM:
            row[spec.row_key] = 0.5
    return row


@pytest.fixture(scope="module")
def model():
    return load_model(BUNDLE)


# ── 加载与契约 ──────────────────────────────────────────────────────────────


def test_loads_and_matches_84_features(model):
    assert tuple(model.booster.features) == FEATURE_NAMES
    contract = model.contract()
    assert contract["input"]["n_features"] == 84
    assert contract["output"]["fields"] == [OUT_SEAL_PROB, OUT_SCORE]
    assert contract["sources"]["daily_k"]


def test_missing_bundle_raises(tmp_path):
    with pytest.raises(PklV2Error):
        load_model(tmp_path / "nope")


# ── 推理语义 ────────────────────────────────────────────────────────────────


def test_output_shape_and_score_scale(model):
    out = model.predict([_row()], trade_date=20261120)
    assert len(out) == 1
    item = out[0]
    assert set(item) == {"ts_code", OUT_SEAL_PROB, OUT_SCORE}
    assert item["ts_code"] == "600000.SH"
    assert 0.0 <= item[OUT_SEAL_PROB] <= 1.0
    # score 直接取回归模型原值（不做截面分位/缩放），量级 ~1.0
    assert 0.5 < item[OUT_SCORE] < 1.5
    assert item[OUT_SCORE] != pytest.approx(item[OUT_SEAL_PROB] * 100.0)


def test_all_missing_row_still_scores(model):
    """D2：缺列 → NaN，仍然出分（LightGBM 原生吃 NaN），不补 0。"""
    out = model.predict([{"ts_code": "000001.SZ"}], trade_date=20261120)
    assert len(out) == 1
    assert math.isfinite(out[0][OUT_SEAL_PROB])


def test_symbol_passthrough(model):
    """`ts_code` 原样回传（Tushare 形式，不转 qlib 码）。"""
    codes = ["600000.SH", "000001.SZ", "920000.BJ"]
    out = model.predict([_row(code) for code in codes], trade_date=20261120)
    assert [item["ts_code"] for item in out] == codes


def test_empty_input(model):
    assert model.predict([], trade_date=20261120) == []
    assert model.predict([], trade_date=0) == []


def test_accepts_mapping_and_dataframe(model):
    pandas = pytest.importorskip("pandas")
    assert model.predict(_row(), trade_date=20261120)  # 单个 dict
    assert model.predict(pandas.DataFrame([_row()]), trade_date=20261120)


def test_daily_block_failure_degrades_to_nan(model, monkeypatch, tmp_path):
    """日线数据不可用 → 13 列 NaN，71 列照常出分（不让整个模型失效）。"""
    import app.score.pkl84.daily_block as daily_block

    def boom(*_args, **_kwargs):
        raise daily_block.DailyBlockError("模拟：日线文件缺失")

    monkeypatch.setattr("app.models.pkl_v2.feature_matrix", _patched(daily_block, boom))
    out = model.predict([_row()], trade_date=20261120)
    assert len(out) == 1
    assert math.isfinite(out[0][OUT_SEAL_PROB])


def _patched(daily_block, boom):
    """包一层：第一次调用抛错，之后按"无日线块"继续。"""
    from app.score.pkl84.assemble import feature_matrix as real

    def wrapper(rows, trade_date, sources=None):
        if trade_date:
            boom()
        return real(rows, "", sources)

    return wrapper


# ── 双模型（clf 出封板概率 / reg 或 rank 出得分值） ─────────────────────────

SCORE_PKL = next(
    (p for p in (BUNDLE / "limit_up_b0_reg.pkl", BUNDLE / "limit_up_b0_rank.pkl") if p.is_file()),
    BUNDLE / "limit_up_b0_reg.pkl",
)
HAS_SCORE = SCORE_PKL.is_file()
SCORE_FILENAME = SCORE_PKL.name


def _bundle_without_rank(tmp_path):
    """只放 clf 的 bundle：验证 score 权重缺失时的降级路径。"""
    import shutil

    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(BUNDLE / "limit_up_b0_clf.pkl", bundle)
    shutil.copy(BUNDLE / "feature_sources.json", bundle)
    return bundle


def test_contract_declares_both_weights(model):
    output = model.contract()["output"]
    assert output["seal_prob_model"] == "limit_up_b0_clf.pkl"
    if HAS_SCORE:
        assert output["score_model"] == SCORE_FILENAME
        assert output["score_mode"] is None
        assert "原值" in output["score_formula"]


@pytest.mark.skipif(not HAS_SCORE, reason="bundle 里没有 score 权重")
def _varying_rows(count: int = 20) -> list[dict]:
    """`_row()` 只按代码命名、特征全同 → 加一点行间差异，否则回归输出常数。"""
    rows = []
    for index in range(1, count + 1):
        row = _row(f"{index:06d}.SZ")
        for spec in SPECS:
            if spec.source == feature_map.SOURCE_SHM:
                row[spec.row_key] = 0.5 + index * 0.01
        rows.append(row)
    return rows


def test_score_is_independent_from_seal_prob(model):
    """两列来自两个模型：score 是回归原值，不等于 seal_prob*100。"""
    rows = _varying_rows()
    out = model.predict(rows, trade_date=20261120)
    assert len(out) == 20
    probs = [item[OUT_SEAL_PROB] for item in out]
    scores = [item[OUT_SCORE] for item in out]
    assert any(
        abs(score - prob * 100.0) > 1e-6 for score, prob in zip(scores, probs)
    ), "score 仍是 seal_prob*100，说明 score 模型没接上"
    assert len(set(round(v, 6) for v in scores)) > 1, "回归原值没有区分度"


def test_score_missing_degrades_to_seal_prob(tmp_path):
    degraded = load_model(_bundle_without_rank(tmp_path))
    assert degraded.rank_booster is None
    contract = degraded.contract()["output"]
    assert contract["score_model"] is None
    assert "降级" in contract["score_formula"]
    out = degraded.predict([_row()], trade_date=20261120)
    assert out[0][OUT_SCORE] == pytest.approx(out[0][OUT_SEAL_PROB])


# ── 端到端（真因子段） ──────────────────────────────────────────────────────


@pytest.mark.skipif(not SEGMENT.exists(), reason="本机没有真因子段")
@pytest.mark.skipif(not DAILY_K.is_file(), reason="缺少 data/daily_k_150d.parquet")
def test_real_segment_end_to_end(model):
    """真段 → Runner 同款 rows → 84 列 → 全市场出分。"""
    from app.runner.factor_snapshot import FactorSnapshot
    from app.runner.pipeline import _group_by_symbol

    with FactorSnapshot(str(SEGMENT)) as snapshot:
        reading = snapshot.read()
    grouped = _group_by_symbol(reading)
    rows = [grouped[code] for code in sorted(grouped)]
    assert len(rows) > 1000, "段内 symbol 太少，可能没在跑"

    out = model.predict(rows, trade_date=reading.values and 20261124 or 0)
    assert len(out) == len(rows), "应当每只都出分"
    probs = np.array([item[OUT_SEAL_PROB] for item in out], dtype="float64")
    assert np.isfinite(probs).all()
    assert probs.min() >= 0.0 and probs.max() <= 1.0
    assert probs.std() > 0.0, "分数没有区分度"
    codes = {item["ts_code"] for item in out}
    assert "600000.SH" in codes
