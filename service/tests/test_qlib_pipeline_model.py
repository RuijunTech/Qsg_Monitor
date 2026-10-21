"""Qlib pipeline 适配器（multi-model-pred.md + 实施决策 Q1/Q2/Q4/Q5）。

要点：因子列只从 YAML 提取、列级缺失整模型失败、行内缺值 NaN 不补零、
非有限输出行跳过、允许行子集。qlib 未安装——用 _qlib_hooks 打桩替代 pickle。
"""

import math
from pathlib import Path

import pytest

from app.models import _qlib_hooks
from app.models.qlib_pipeline import (
    QlibPipelineError,
    QlibPipelineModel,
    extract_fields,
    load_model,
)
from app.scoring.contracts import FACTOR_NAMES

DAY = 20261021


class FakeModel:
    """记录收到的 DataFrame，按 fn 返回预测。"""

    def __init__(self, fn):
        self.fn = fn
        self.seen = []

    def predict(self, dataset, segment="all"):
        df = dataset.prepare(segment)
        self.seen.append(df)
        return self.fn(df)


@pytest.fixture
def patch_pickle(monkeypatch):
    state = {"model": None}

    def fake_load(path):
        return state["model"]

    monkeypatch.setattr(_qlib_hooks, "load_pickle", fake_load)
    return state


def _bundle(tmp_path, fields, name="m1"):
    d = tmp_path / name / "v1" / "model"
    d.mkdir(parents=True, exist_ok=True)
    lines = ["stages:", "  factors:", "    - name: published_factor", "      fields:"]
    lines += [f'        - "${f}"' for f in fields]
    (d / "pipeline.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "model.pkl").write_bytes(b"stub")
    return d


def _model(tmp_path, fields, fn, patch_pickle):
    d = _bundle(tmp_path, fields)
    patch_pickle["model"] = FakeModel(fn)
    return load_model(str(d)), patch_pickle["model"]


# ── YAML 解析 ────────────────────────────────────────────────────────────────

def test_fields_extracted_from_yaml_in_order_dedup_and_skip_expressions():
    cfg = {"stages": {"factors": [
        {"fields": ["$factor_a", "$factor_b.price", "$factor_a", "Ref($close, -1)"]},
        {"fields": ["$factor_c"]},
    ]}}
    assert extract_fields(cfg) == ["factor_a", "factor_b.price", "factor_c"]


def test_yaml_without_factors_is_rejected():
    with pytest.raises(QlibPipelineError):
        extract_fields({"stages": {"factors": [{"fields": ["$close"]}]}} if False else {})


def test_changing_yaml_changes_columns_without_code_change(tmp_path, patch_pickle):
    def fn(df):
        return [1.0] * len(df)

    m1, fake1 = _model(tmp_path, ["factor_a"], fn, patch_pickle)
    m2, fake2 = _model(tmp_path, ["factor_x", "factor_y"], fn, patch_pickle)
    assert m1.columns == ["factor_a"]
    assert m2.columns == ["factor_x", "factor_y"]


# ── DataFrame 构造 ───────────────────────────────────────────────────────────

def test_dataframe_index_columns_and_order(tmp_path, patch_pickle):
    m, fake = _model(tmp_path, ["factor_b.price", "factor_a"], lambda df: [0.1] * len(df), patch_pickle)
    rows = [
        {"ts_code": "600001.SH", "factor_a": 1.0, "factor_b.price": 2.0},
        {"ts_code": "600002.SH", "factor_a": 3.0},  # 行内缺值 → NaN，不补零
    ]
    m.predict(rows, DAY)
    df = fake.seen[0]
    assert list(df.columns) == ["factor_b.price", "factor_a"]  # 严格 YAML 顺序
    assert list(df.index.names) == ["datetime", "instrument"]
    assert [str(x) for x in df.index.get_level_values("instrument")] == ["600001.SH", "600002.SH"]
    assert str(df.index.get_level_values("datetime")[0].date()) == "2026-10-21"
    assert math.isnan(df.loc[("2026-10-21", "600002.SH"), "factor_b.price"])


def test_column_level_missing_fails_round(tmp_path, patch_pickle):
    m, _ = _model(tmp_path, ["factor_zz"], lambda df: [1.0], patch_pickle)
    with pytest.raises(QlibPipelineError, match="缺少因子列"):
        m.predict([{"ts_code": "600001.SH", "factor_a": 1.0}], DAY)


# ── 输出清洗（Q5① / Q5④）──────────────────────────────────────────────────

def test_non_finite_outputs_are_skipped(tmp_path, patch_pickle):
    m, _ = _model(tmp_path, ["factor_a"],
                  lambda df: [1.5, float("nan"), float("inf"), -0.2], patch_pickle)
    rows = [{"ts_code": f"60000{i}.SH", "factor_a": float(i)} for i in range(4)]
    out = m.predict(rows, DAY)
    assert [r["ts_code"] for r in out] == ["600000.SH", "600003.SH"]
    assert [r["score"] for r in out] == [1.5, -0.2]


def test_row_subset_is_allowed(tmp_path, patch_pickle):
    import pandas as pd

    def fn(df):
        idx = pd.MultiIndex.from_tuples(
            [(df.index[0][0], "600001.SH")], names=["datetime", "instrument"],
        )
        return pd.Series([0.7], index=idx)

    m, _ = _model(tmp_path, ["factor_a"], fn, patch_pickle)
    rows = [{"ts_code": "600001.SH", "factor_a": 1.0},
            {"ts_code": "600002.SH", "factor_a": 2.0}]
    assert m.predict(rows, DAY) == [{"ts_code": "600001.SH", "score": 0.7}]


def test_empty_rows_returns_empty(tmp_path, patch_pickle):
    m, fake = _model(tmp_path, ["factor_a"], lambda df: [], patch_pickle)
    assert m.predict([], DAY) == []
    assert fake.seen == []


# ── 加载校验 ─────────────────────────────────────────────────────────────────

def test_missing_weight_rejected(tmp_path, patch_pickle):
    d = _bundle(tmp_path, ["factor_a"])
    (d / "model.pkl").unlink()
    with pytest.raises(QlibPipelineError, match="权重缺失"):
        load_model(str(d))


def test_object_without_predict_rejected(tmp_path, patch_pickle):
    d = _bundle(tmp_path, ["factor_a"])
    patch_pickle["model"] = object()
    with pytest.raises(QlibPipelineError, match="predict"):
        load_model(str(d))


def test_model_dir_must_exist(tmp_path):
    with pytest.raises(QlibPipelineError, match="目录不存在"):
        load_model(str(tmp_path / "nope"))


# ── 注册脚本（Q2 闸门 / Q5③ / 看板列）────────────────────────────────────

def _run_register(tmp_path, capsys, *extra, fields=("limit_up_time",)):
    from scripts import register_qlib_model as reg

    bundle = tmp_path / "models" / "qlib_a" / "v1"
    d = bundle / "model"
    d.mkdir(parents=True)
    lines = ["stages:", "  factors:", "    - fields:"]
    lines += [f'        - "${f}"' for f in fields]
    (d / "pipeline.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "model.pkl").write_bytes(b"stub")
    db = str(tmp_path / "immutable.db")
    argv = ["--db", db, "--bundle", str(bundle), "--model-id", "qlib_a",
            "--model-version", "v1", "--display-name", "模型 A", "--skip-load-check", *extra]
    code = reg.main(argv)
    return code, db, bundle


def test_register_writes_registry_and_board_column(tmp_path):
    code, db, bundle = _run_register(tmp_path, None)
    assert code == 0
    import sqlite3
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT model_version, enabled, admission_output, entry, input_factors "
        "FROM model_registry WHERE model_id='qlib_a'").fetchone()
    assert row[0] == "v1" and row[1] == 1
    assert row[2] is None  # Q5③：原始预测值不得作准入门槛
    assert row[3] == "app.models.qlib_pipeline:load_model"
    assert row[4] == '["limit_up_time"]'
    col = conn.execute(
        "SELECT model_id, output_name, label, format FROM board_model_column "
        "WHERE column_key='qlib_a.score'").fetchone()
    assert col == ("qlib_a", "score", "模型 A 原始预测值", "float:6")
    conn.close()


def test_register_rejects_factor_outside_current_eight(tmp_path):
    from scripts import register_qlib_model as reg
    with pytest.raises(SystemExit):
        _run_register(tmp_path, None, fields=("brand_new_factor",))


def test_register_accepts_dotted_field_of_known_signal(tmp_path):
    code, db, _ = _run_register(tmp_path, None, fields=("limit_up_amount.amount",))
    assert code == 0
    import sqlite3
    conn = sqlite3.connect(db)
    assert conn.execute(
        "SELECT input_factors FROM model_registry WHERE model_id='qlib_a'"
    ).fetchone()[0] == '["limit_up_amount.amount"]'
    conn.close()


def test_register_accepts_all_eight(tmp_path):
    code, _, _ = _run_register(tmp_path, None, fields=FACTOR_NAMES)
    assert code == 0
