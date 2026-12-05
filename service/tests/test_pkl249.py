"""249 特征 pkl 模型（`app.models.pkl249` + `app.score.pkl249`）的回归测试。

跑法::

    service/.venv/bin/python -m pytest service/tests/test_pkl249.py -q

依赖（缺失则跳过）：
- `service/models/limit_up_v3/v1/model/`（bundle：clf + feature_map.csv）
- `service/app/score/pkl249/factor_order_249.csv`（列序的唯一依据）
- `score_so/1130/model_param_factor_map.csv`（信号归属的依据，按名称对齐）
- 可选：真因子段（端到端用例；`QSG_TEST_FACTOR_SEGMENT` 或 /dev/shm 下的 249 段）
"""
from __future__ import annotations

import csv
import math
import os
import shutil
from pathlib import Path

import numpy as np
import pytest

from app.models.pkl249 import OUT_SEAL_PROB, Pkl249Error, load_model
from app.score.pkl249 import (
    FACTOR_ORDER_PATH,
    FEATURE_NAMES,
    FEATURE_ORDER,
    MAP_FILENAME,
    N_FEATURES,
    SPECS,
    SIGNAL_FIELDS,
    feature_matrix,
    load_factor_order,
    missing_columns,
    missing_signals,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = REPO_ROOT / "service" / "models" / "limit_up_v3" / "v1" / "model"
#: 信号归属依据（哪支 `.so` emit 哪个字段）；列序**不**看它。
SIGNAL_MAP = REPO_ROOT / "score_so" / "1130" / "model_param_factor_map.csv"
SEGMENT_CANDIDATES = (
    os.getenv("QSG_TEST_FACTOR_SEGMENT", ""),
    "/dev/shm/qsg_factors_249",
)

pytestmark = pytest.mark.skipif(
    not BUNDLE.is_dir(), reason="缺少 service/models/limit_up_v3/v1/model bundle"
)


def _signal_rows() -> list[dict]:
    with SIGNAL_MAP.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _row(code: str = "600000.SH", value: float = 0.5) -> dict:
    row = {"ts_code": code}
    for spec in SPECS:
        row[spec.row_key] = value
    return row


@pytest.fixture(scope="module")
def model():
    return load_model(BUNDLE)


# ── 列序（唯一依据：CSV 行序）────────────────────────────────────────────────


@pytest.mark.skipif(not FACTOR_ORDER_PATH.is_file(), reason="缺少 factor_order_249.csv")
def test_feature_order_matches_source_csv():
    """249 列顺序 == `factor_order_249.csv` 行序，逐行比对（防再次错位）。"""
    names = load_factor_order()
    assert len(names) == N_FEATURES
    assert list(names) == list(FEATURE_ORDER)


@pytest.mark.skipif(not FACTOR_ORDER_PATH.is_file(), reason="缺少 factor_order_249.csv")
def test_source_csv_names_are_unique_and_complete():
    """列序表的 249 个名称无重复、集合与 `SIGNAL_FIELDS` 完全一致（按名称对齐）。"""
    names = load_factor_order()
    assert len(set(names)) == N_FEATURES
    declared = {field for fields in SIGNAL_FIELDS.values() for field in fields}
    assert set(names) == declared


@pytest.mark.skipif(not SIGNAL_MAP.is_file(), reason="缺少 score_so/1130 映射表")
def test_signal_fields_match_source_csv():
    """名称 → 信号（哪支 `.so`）一一对应，与 `SIGNAL_FIELDS` 的分组一致。

    新版列序表**没有** `信号名` 列，所以信号归属只能按名称回查旧映射表；
    对齐一律按名称，不看因子 ID。
    """
    expected: dict[str, list[str]] = {}
    for row in _signal_rows():
        expected.setdefault(row["信号名"], []).append(row["对应因子名称"])
    assert {k: sorted(v) for k, v in SIGNAL_FIELDS.items()} == {
        k: sorted(v) for k, v in expected.items()
    }

    by_name: dict[str, set[str]] = {}
    for row in _signal_rows():
        by_name.setdefault(row["对应因子名称"], set()).add(row["信号名"])
    ambiguous = {name: sig for name, sig in by_name.items() if len(sig) > 1}
    assert not ambiguous, f"名称对应多个信号，无法按名称定信号：{ambiguous}"
    unresolved = [spec.name for spec in SPECS if spec.name not in by_name]
    assert not unresolved, f"这些列在信号映射表里找不到来源：{unresolved}"


def test_feature_specs_are_full_and_unique():
    assert len(SPECS) == N_FEATURES == 249
    assert len({spec.name for spec in SPECS}) == N_FEATURES
    assert len(FEATURE_NAMES) == N_FEATURES
    assert list(FEATURE_NAMES) == [f"huaxin_v1_{i}" for i in range(N_FEATURES)]
    assert tuple(spec.name for spec in SPECS) == FEATURE_ORDER
    # 所有列都必须有信号来源（249 列全来自 shm，没有日线列）
    assert all(spec.signal for spec in SPECS)
    assert sum(len(fields) for fields in SIGNAL_FIELDS.values()) == N_FEATURES
    assert len(SIGNAL_FIELDS) == 11


# ── 加载与契约 ──────────────────────────────────────────────────────────────


def test_loads_and_matches_249_features(model):
    assert tuple(model.booster.features) == FEATURE_NAMES
    contract = model.contract()
    assert contract["input"]["n_features"] == N_FEATURES
    assert contract["output"]["fields"] == [OUT_SEAL_PROB]
    # 249 列模型的回归权重未重训：不加载、不输出 score
    assert contract["output"]["score_model"] is None
    assert contract["map_verified"] is True


def test_missing_bundle_raises(tmp_path):
    with pytest.raises(Pkl249Error):
        load_model(tmp_path / "nope")


def test_wrong_feature_count_rejected(tmp_path):
    """权重与规格列数不符 → 加载期失败（不静默出错误分）。"""
    import app.models.pkl249 as pkl249_mod

    old = REPO_ROOT / "service" / "models" / "limit_up_v2" / "v1" / "model" / "limit_up_b0_clf.pkl"
    if not old.is_file():
        pytest.skip("缺少 84 特征旧权重，无法构造列数不符的场景")
    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(old, bundle / "limit_up_b0_clf.pkl")
    with pytest.raises(Pkl249Error, match="特征不匹配"):
        pkl249_mod.load_model(bundle)


def test_bundle_map_mismatch_rejected(tmp_path):
    """bundle 映射表与代码规格不一致 → 加载期失败（防"权重换了映射没同步"）。"""
    import app.models.pkl249 as pkl249_mod

    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(BUNDLE / "limit_up_b0_clf.pkl", bundle)
    lines = (BUNDLE / MAP_FILENAME).read_text(encoding="utf-8").splitlines()
    header, body = lines[0], lines[1:]
    body[0], body[1] = body[1], body[0]  # 交换前两行 → 列序错位
    (bundle / MAP_FILENAME).write_text("\n".join([header, *body]) + "\n", encoding="utf-8")
    with pytest.raises(Pkl249Error, match="与代码规格不一致"):
        pkl249_mod.load_model(bundle)


def test_bundle_map_optional(tmp_path):
    """没有映射表也允许加载（只跳过一致性校验），不阻断出分。"""
    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(BUNDLE / "limit_up_b0_clf.pkl", bundle)
    loaded = load_model(bundle)
    assert loaded.map_rows is None
    assert loaded.contract()["map_verified"] is False


# ── 推理语义 ────────────────────────────────────────────────────────────────


def test_output_shape_has_no_score(model):
    out = model.predict([_row()], trade_date=20261130)
    assert len(out) == 1
    assert set(out[0]) == {"ts_code", OUT_SEAL_PROB}
    assert out[0]["ts_code"] == "600000.SH"
    assert 0.0 <= out[0][OUT_SEAL_PROB] <= 1.0


def test_low_coverage_row_is_skipped(model):
    """整行全缺 → **不出分**（覆盖率闸门）。

    XGBoost 对全 NaN 行走 base_score 出**同一个常数**（本权重实测 0.869），
    看起来像"很确定的预测"，其实不含信息；真实成因是"因子段接错了/信号没加载"。
    这种情况宁可不出分（看板显示 `-`），也不把常数写进去。
    """
    assert model.predict([{"ts_code": "000001.SZ"}], trade_date=20261130) == []


def test_partial_coverage_row_still_scores(model):
    """缺一部分列（但超过覆盖率阈值）→ 仍然出分（NaN 由 XGBoost 原生处理，不补 0）。"""
    row = {"ts_code": "000001.SZ"}
    for spec in SPECS[: int(N_FEATURES * 0.6)]:  # 60% 有值
        row[spec.row_key] = 1.0
    out = model.predict([row], trade_date=20261130)
    assert len(out) == 1
    assert math.isfinite(out[0][OUT_SEAL_PROB])


def test_symbol_passthrough(model):
    codes = ["600000.SH", "000001.SZ", "920000.BJ"]
    out = model.predict([_row(code) for code in codes], trade_date=20261130)
    assert [item["ts_code"] for item in out] == codes


def test_empty_and_mapping_inputs(model):
    assert model.predict([], trade_date=20261130) == []
    assert model.predict(_row(), trade_date=20261130)
    pandas = pytest.importorskip("pandas")
    assert model.predict(pandas.DataFrame([_row()]), trade_date=20261130)


def test_distinct_inputs_give_distinct_scores(model):
    """同一批行喂上不同的真实量级取值 → 分数应有区分度。

    只改单列不可靠：249 列里有些位置在当前树里没被切到（如实测 `f121`），
    单列扰动可能一颗树都不过。所以每行整批取 lognormal 随机值（量级接近
    真实特征：比值类 ~1、金额/笔数类可达 1e3~1e8）。
    """
    rows = []
    for i in range(10):
        rng = np.random.default_rng(i)
        row = {"ts_code": f"{i + 1:06d}.SZ"}
        for spec in SPECS:
            row[spec.row_key] = float(rng.lognormal(mean=2.0, sigma=1.5))
        rows.append(row)
    probs = [item[OUT_SEAL_PROB] for item in model.predict(rows, trade_date=20261130)]
    assert len(probs) == len(rows)
    assert len(set(round(p, 8) for p in probs)) > 1, "分数没有区分度"
    assert min(probs) >= 0.0 and max(probs) <= 1.0


# ── 特征层缺失探针 ──────────────────────────────────────────────────────────


def test_missing_columns_and_signals_probes():
    full = _row()
    assert missing_columns([full]) == []
    assert missing_signals([full]) == []
    empty = {"ts_code": "600000.SH"}
    assert len(missing_columns([empty])) == N_FEATURES
    assert sorted(missing_signals([empty])) == sorted(SIGNAL_FIELDS)


def test_feature_matrix_reads_signal_field_keys():
    row = {"ts_code": "600000.SH", "snap_large_orders.x_count_large_ratio_w300s": 3.25}
    codes, matrix = feature_matrix([row])
    assert codes == ["600000.SH"]
    assert matrix[0][FEATURE_ORDER.index("x_count_large_ratio_w300s")] == pytest.approx(3.25)
    # 其余列 NaN（不是 0）
    others = [v for i, v in enumerate(matrix[0]) if i != FEATURE_ORDER.index("x_count_large_ratio_w300s")]
    assert all(math.isnan(v) for v in others)


# ── 端到端（真 249 因子段）────────────────────────────────────────────────────


@pytest.mark.skipif(
    not any(p and Path(p).is_file() for p in SEGMENT_CANDIDATES),
    reason="本机没有 249 特征的真因子段",
)
def test_real_segment_end_to_end(model):
    from app.runner.factor_snapshot import FactorSnapshot
    from app.runner.pipeline import _group_by_symbol

    segment = next(p for p in SEGMENT_CANDIDATES if p and Path(p).is_file())
    with FactorSnapshot(segment) as snapshot:
        reading = snapshot.read()
    grouped = _group_by_symbol(reading)
    rows = [grouped[code] for code in sorted(grouped)]
    assert rows, "段内没有 symbol"

    assert missing_signals(rows) == [], "有信号整段没加载"
    out = model.predict(rows, trade_date=20261130)
    assert out, "应当每只都出分"
    probs = np.array([item[OUT_SEAL_PROB] for item in out], dtype="float64")
    assert np.isfinite(probs).all()
    assert probs.min() >= 0.0 and probs.max() <= 1.0
    assert probs.std() > 0.0, "分数没有区分度"
