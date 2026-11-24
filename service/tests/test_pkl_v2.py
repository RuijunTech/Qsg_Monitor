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
    assert item[OUT_SCORE] == pytest.approx(item[OUT_SEAL_PROB] * 100.0)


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
