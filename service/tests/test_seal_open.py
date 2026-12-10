"""12 特征炸板模型（`app.models.seal_open` + `app.score.seal_open`）的回归测试。

跑法::

    service/.venv/bin/python -m pytest service/tests/test_seal_open.py -q

依赖（缺失则跳过）：
- `service/models/seal_open/v1/model/`（bundle：seal_open.pkl + feature_map.csv）
- `score_so/1204/seal_open.so`（字段名/信号名的来源 .so）
"""
from __future__ import annotations

import csv
import math
import shutil
from pathlib import Path

import numpy as np
import pytest

from app.models.seal_open import OUT_SEAL_OPEN, SealOpenError, load_model
from app.score.seal_open import (
    FEATURE_NAMES,
    FEATURE_ORDER,
    MAP_FILENAME,
    N_FEATURES,
    SIGNAL,
    SPECS,
    feature_matrix,
    missing_columns,
    missing_signals,
)
REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = REPO_ROOT / "service" / "models" / "seal_open" / "v1" / "model"
SIGNAL_SO = REPO_ROOT / "score_so" / "1204" / "seal_open.so"
# bundle 内的映射表与权重一起部署，作为列序/信号名的对照来源。
SOURCE_MAP = BUNDLE / MAP_FILENAME

BUNDLE_AVAILABLE = BUNDLE.is_dir()
needs_bundle = pytest.mark.skipif(
    not BUNDLE_AVAILABLE, reason="缺少 service/models/seal_open/v1/model bundle"
)


def _row(code: str = "600000.SH", value: float = 0.5) -> dict:
    row = {"ts_code": code}
    for spec in SPECS:
        row[spec.row_key] = value
    return row


@pytest.fixture(scope="module")
def model():
    return load_model(BUNDLE)


# ── 列序与字段名 ────────────────────────────────────────────────────────────


def test_feature_specs_are_full_and_unique():
    assert len(SPECS) == N_FEATURES == 12
    assert len(set(FEATURE_ORDER)) == N_FEATURES
    assert tuple(spec.name for spec in SPECS) == FEATURE_ORDER
    assert list(FEATURE_NAMES) == [f"huaxin_v1_{i}" for i in range(N_FEATURES)]
    assert all(spec.signal == SIGNAL for spec in SPECS)


def test_main_value_column_maps_to_value_key():
    """`f_seal_amt` 是信号主值：shm 键是 `value`（+ 裸信号名别名），不是列名。"""
    spec = next(spec for spec in SPECS if spec.name == "f_seal_amt")
    assert spec.field == "value"
    assert spec.row_keys == (f"{SIGNAL}.value", SIGNAL)
    assert FEATURE_ORDER.index("f_seal_amt") == 9


def _count_bare_literals(blob: bytes, name: bytes) -> int:
    """`name` 作为 rodata 字面量出现的次数（排除 Rust 符号表里的 crate/module 名）。

    `.so` 的符号表会带 crate/module 名（如 `limitup_break_feats_signal`、
    `19limitup_break_feats21...`），它们是 Rust name mangling 的长度前缀形式，
    与 ``Signal::name()`` 的返回值无关；只把「前面不是长度前缀」的出现算字面量。
    """
    count = 0
    start = 0
    while (i := blob.find(name, start)) != -1:
        head = blob[max(0, i - 3):i]
        is_mangled = head.endswith(b"19") or head.endswith(b"_26")
        is_crate_name = blob[i:i + len(name) + 7] == name + b"_signal"
        if not (is_mangled or is_crate_name):
            count += 1
        start = i + 1
    return count


@pytest.mark.skipif(not SIGNAL_SO.is_file(), reason="缺少 seal_open.so")
def test_so_emits_all_feature_fields():
    """每个特征的 shm 字段与信号名都必须出现在 `.so` 里（防规格抄错/抄漏）。"""
    blob = SIGNAL_SO.read_bytes()
    missing = [spec.field for spec in SPECS if spec.field.encode() not in blob]
    assert missing == []
    assert SIGNAL.encode() in blob
    # 换版后不能还挂着旧信号名（同一目录两份 .so 会出两套列）。
    # crate/module 名仍叫 limitup_break_feats_signal，符号表里的名字不算；
    # 只看是否有旧的 `Signal::name()` 字面量。
    assert _count_bare_literals(blob, b"limitup_break_feats") == 0


@pytest.mark.skipif(not SOURCE_MAP.is_file(), reason="缺少 feature_map.csv")
def test_feature_order_matches_source_csv():
    """12 列顺序 == bundle `feature_map.csv` 行序，逐行比对列名与 shm 字段。"""
    with SOURCE_MAP.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == N_FEATURES
    assert [row["模型列名"] for row in rows] == list(FEATURE_ORDER)
    assert [row["对应因子名称"] for row in rows] == [spec.field for spec in SPECS]
    assert {row["信号名"] for row in rows} == {SIGNAL}


# ── 加载与契约 ──────────────────────────────────────────────────────────────


@needs_bundle
def test_loads_and_matches_12_features(model):
    assert tuple(model.booster.features) == FEATURE_NAMES
    assert model.booster.transform == "raw"  # binary:logistic → predict 即概率
    contract = model.contract()
    assert contract["input"]["n_features"] == N_FEATURES
    assert contract["output"]["fields"] == [OUT_SEAL_OPEN]
    assert contract["output"]["label"] == "炸板率"
    assert contract["map_verified"] is True


def test_missing_bundle_raises(tmp_path):
    with pytest.raises(SealOpenError):
        load_model(tmp_path / "nope")


def test_wrong_feature_count_rejected(tmp_path):
    """权重与规格列数不符 → 加载期失败（不静默出错误分）。"""
    legacy = (
        REPO_ROOT / "service" / "models" / "limit_up_v3" / "v1" / "model"
        / "limit_up_b0_clf.pkl"
    )
    if not legacy.is_file():
        pytest.skip("缺少 249 特征权重，无法构造列数不符的场景")
    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(legacy, bundle / "seal_open.pkl")
    with pytest.raises(SealOpenError, match="特征不匹配"):
        load_model(bundle)


@needs_bundle
def test_bundle_map_mismatch_rejected(tmp_path):
    """bundle 映射表与代码规格不一致 → 加载期失败（防“权重换了映射没同步”）。"""
    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(BUNDLE / "seal_open.pkl", bundle)
    lines = (BUNDLE / MAP_FILENAME).read_text(encoding="utf-8").splitlines()
    header, body = lines[0], lines[1:]
    body[0], body[1] = body[1], body[0]  # 交换前两行 → 列序错位
    (bundle / MAP_FILENAME).write_text("\n".join([header, *body]) + "\n", encoding="utf-8")
    with pytest.raises(SealOpenError, match="与代码规格不一致"):
        load_model(bundle)


@needs_bundle
def test_bundle_map_optional(tmp_path):
    """没有映射表也允许加载（只跳过一致性校验），不阻断出分。"""
    bundle = tmp_path / "model"
    bundle.mkdir()
    shutil.copy(BUNDLE / "seal_open.pkl", bundle)
    loaded = load_model(bundle)
    assert loaded.map_rows is None
    assert loaded.contract()["map_verified"] is False


# ── 推理语义 ────────────────────────────────────────────────────────────────


@needs_bundle
def test_output_shape(model):
    out = model.predict([_row()], trade_date=20261203)
    assert len(out) == 1
    assert set(out[0]) == {"ts_code", OUT_SEAL_OPEN}
    assert out[0]["ts_code"] == "600000.SH"
    assert 0.0 <= out[0][OUT_SEAL_OPEN] <= 1.0


@needs_bundle
def test_low_coverage_row_is_skipped(model):
    """整行全缺 → **不出分**（覆盖率闸门，避免写出 base_score 常数）。"""
    assert model.predict([{"ts_code": "000001.SZ"}], trade_date=20261203) == []


@needs_bundle
def test_partial_coverage_row_still_scores(model):
    """缺一部分列（但超过覆盖率阈值）→ 仍然出分（NaN 由 XGBoost 原生处理）。"""
    row = {"ts_code": "000001.SZ"}
    for spec in SPECS[: int(N_FEATURES * 0.6)]:
        row[spec.row_key] = 1.0
    out = model.predict([row], trade_date=20261203)
    assert len(out) == 1
    assert math.isfinite(out[0][OUT_SEAL_OPEN])


@needs_bundle
def test_symbol_passthrough(model):
    codes = ["600000.SH", "000001.SZ", "920000.BJ"]
    out = model.predict([_row(code) for code in codes], trade_date=20261203)
    assert [item["ts_code"] for item in out] == codes


@needs_bundle
def test_empty_and_mapping_inputs(model):
    assert model.predict([], trade_date=20261203) == []
    assert model.predict(_row(), trade_date=20261203)
    pandas = pytest.importorskip("pandas")
    assert model.predict(pandas.DataFrame([_row()]), trade_date=20261203)


@needs_bundle
def test_distinct_inputs_give_distinct_scores(model):
    """整批取随机量级 → 分数应有区分度（单列扰动可能不过树）。"""
    rows = []
    for i in range(10):
        rng = np.random.default_rng(i)
        row = {"ts_code": f"{i + 1:06d}.SZ"}
        for spec in SPECS:
            row[spec.row_key] = float(rng.lognormal(mean=2.0, sigma=1.5))
        rows.append(row)
    probs = [item[OUT_SEAL_OPEN] for item in model.predict(rows, trade_date=20261203)]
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
    assert missing_signals([empty]) == [SIGNAL]


def test_feature_matrix_reads_signal_field_keys():
    row = {"ts_code": "600000.SH", f"{SIGNAL}.f_vol_60s": 3.25}
    codes, matrix = feature_matrix([row])
    assert codes == ["600000.SH"]
    index = FEATURE_ORDER.index("f_vol_60s")
    assert matrix[0][index] == pytest.approx(3.25)
    others = [v for i, v in enumerate(matrix[0]) if i != index]
    assert all(math.isnan(v) for v in others)


def test_main_value_reads_signal_value_key():
    """主值列 `f_seal_amt` 从 `{SIGNAL}.value` 取；裸信号名也兼容。"""
    index = FEATURE_ORDER.index("f_seal_amt")
    _, matrix = feature_matrix([{"ts_code": "600000.SH", f"{SIGNAL}.value": 7.5}])
    assert matrix[0][index] == pytest.approx(7.5)
    _, matrix = feature_matrix([{"ts_code": "600000.SH", SIGNAL: 7.5}])
    assert matrix[0][index] == pytest.approx(7.5)
    assert all(
        math.isnan(v) for i, v in enumerate(matrix[0]) if i != index
    ), "裸信号名只应有主值列命中"
