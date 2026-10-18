"""P3-07：Runner 模型运行时（D1 缺失填 0、skip_invalid、输出映射）。"""

import pytest

from app.runner.model_runtime import ModelRuntime, ModelRuntimeError, ScoreRow
from app.scoring import pyz
from app.scoring.contracts import FACTOR_NAMES
from fixtures.scoring.build_fixtures import build_score_pyz


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _expanded(tmp_path, mode="ok"):
    path = build_score_pyz(tmp_path / "limit_up.pyz", mode=mode)
    return pyz.extract_pyz(path, "a" * 64)


def _row(**overrides):
    row = {name: 0.5 for name in FACTOR_NAMES}
    row.update({"ts_code": "000001.SZ", "trade_date": 20261018})
    row.update(overrides)
    return row


def test_load_ok_and_contract(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    contract = runtime.load()
    assert runtime.loaded
    assert contract["input_schema_version"] == 4


def test_score_maps_columns(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    result = runtime.score([_row(), _row(ts_code="000002.SZ")])
    assert result.ok, result.errors
    assert result.input_count == 2
    assert result.output_count == 2
    assert result.missing_ratio == 0.0
    assert [r.ts_code for r in result.rows] == ["000001.SZ", "000002.SZ"]
    assert result.rows[0].seal_prob == pytest.approx(0.5)
    assert result.rows[0].score == pytest.approx(1.0)


def test_missing_factor_filled_with_zero(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    row = _row()
    del row[FACTOR_NAMES[0]]
    result = runtime.score([row])
    assert result.missing_ratio == pytest.approx(1 / len(FACTOR_NAMES))
    assert result.rows


def test_empty_input_short_circuits(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    result = runtime.score([])
    assert result.rows == [] and result.input_count == 0
    assert runtime.loaded is False


def test_empty_output_reported(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path, mode="empty"))
    result = runtime.score([_row()])
    assert result.output_count == 0
    assert result.rows == []
    assert any("输出为空" in e for e in result.errors)


def test_predict_crash_raises(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path, mode="crash"))
    with pytest.raises(ModelRuntimeError) as exc:
        runtime.score([_row()])
    assert "predict()" in str(exc.value)


def test_bad_entry_raises(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path, mode="bad_entry"))
    with pytest.raises(ModelRuntimeError):
        runtime.load()


def test_missing_expanded_raises(tmp_path):
    with pytest.raises(ModelRuntimeError):
        ModelRuntime(tmp_path / "nope").load()


def test_contract_version_mismatch_rejected(tmp_path, monkeypatch):
    runtime = ModelRuntime(_expanded(tmp_path))
    runtime.contract = {"input_schema_version": 3}
    with pytest.raises(ModelRuntimeError):
        runtime._check_contract({"input_schema_version": 3})


def test_close_clears_model(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    runtime.load()
    runtime.close()
    assert runtime.loaded is False
    assert isinstance(ScoreRow("x", 1.0, 0.5), ScoreRow)


def test_score_columns_matches_score(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    rows = [_row(ts_code="000001.SZ"), _row(ts_code="000002.SZ")]
    by_rows = runtime.score(rows)
    columns_map = {
        "ts_code": [row["ts_code"] for row in rows],
        "trade_date": [row["trade_date"] for row in rows],
    }
    for name in FACTOR_NAMES:
        columns_map[name] = [row[name] for row in rows]
    by_columns = runtime.score_columns(columns_map)
    assert by_columns.ok, by_columns.errors
    assert by_columns.input_count == by_rows.input_count
    assert by_columns.missing_ratio == by_rows.missing_ratio == 0.0
    assert by_columns.rows == by_rows.rows


def test_score_columns_fills_missing_factor_with_zero(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    columns_map = {
        "ts_code": ["000001.SZ"],
        "trade_date": [20261018],
        FACTOR_NAMES[1]: [0.5],
    }
    result = runtime.score_columns(columns_map)
    assert result.ok, result.errors
    # 其余因子列整体缺失 → 每列都算缺失（D1 填 0）
    assert result.missing_ratio == pytest.approx(
        (len(FACTOR_NAMES) - 1) / len(FACTOR_NAMES)
    )


def test_score_columns_empty_short_circuits(tmp_path):
    runtime = ModelRuntime(_expanded(tmp_path))
    result = runtime.score_columns({})
    assert result.rows == [] and result.input_count == 0
    assert runtime.loaded is False
