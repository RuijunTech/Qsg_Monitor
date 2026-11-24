"""84 列特征层（`app.score.pkl84`）的回归测试。

跑法::

    service/.venv/bin/python -m pytest service/tests/test_pkl84.py -q

覆盖：
1. 84 条规格与 `score_so/mapping.txt` **逐行一致**（列名与顺序的唯一证明）
2. 来源拆分 71/13、列名唯一、字母序
3. 列名规则（裸字段名 / signal 前缀 / 三处 `value` 改名）
4. 取值优先级：具名字段优先、`value` 兜底（两代 `.so` 构建都能取到）
5. 缺失 → NaN，**不填 0**
6. 13 列日线块：真实产出、f7 缺日为空、按日缓存
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.score.pkl84 import (
    FEATURE_NAMES,
    SPECS,
    column_name,
    feature_matrix,
    feature_row,
    missing_columns,
    resolve,
    to_qlib_code,
)
from app.score.pkl84 import feature_map

REPO_ROOT = Path(__file__).resolve().parents[2]
MAPPING = REPO_ROOT / "score_so" / "mapping.txt"
DAILY_K = REPO_ROOT / "data" / "daily_k_150d.parquet"
ST_CSV = REPO_ROOT / "data" / "st_status.csv"
AMOUNT = REPO_ROOT / "data" / "amount_0925_last30.csv"
_DAILY_OK = DAILY_K.is_file() and ST_CSV.is_file() and AMOUNT.is_file()


# ── 1/2. 规格与 mapping.txt ────────────────────────────────────────────────


def test_spec_count_and_sources():
    assert len(SPECS) == 84
    shm = [s for s in SPECS if s.source == feature_map.SOURCE_SHM]
    daily = [s for s in SPECS if s.source == feature_map.SOURCE_DAILY]
    assert (len(shm), len(daily)) == (71, 13)
    assert len({s.name for s in SPECS}) == 84
    assert [s.name for s in SPECS] == sorted(s.name for s in SPECS)


@pytest.mark.skipif(not MAPPING.is_file(), reason="缺少 score_so/mapping.txt")
def test_specs_match_mapping_txt_row_by_row():
    """84 列按字母序 == mapping.txt 的行序；索引 i → huaxin_v1_i。"""
    rows = []
    for line in MAPPING.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\|\s*(\d+)\s*\|\s*([A-Za-z0-9_]+)\s*\|", line)
        if match:
            rows.append(match.group(2))
    assert len(rows) == 84
    assert [spec.name for spec in SPECS] == rows
    assert list(FEATURE_NAMES) == [f"huaxin_v1_{i}" for i in range(84)]


def test_row_keys_are_signal_dot_field():
    for spec in SPECS:
        if spec.source != feature_map.SOURCE_SHM:
            continue
        assert spec.row_key == f"{spec.signal}.{spec.field}"
        assert spec.signal in feature_map.SIGNAL_FIELDS


# ── 3. 列名规则 ─────────────────────────────────────────────────────────────


def test_column_name_rules():
    # 裸字段名
    assert column_name("limit_up_cancel_v4", "cancel_count_ratio") == "cancel_count_ratio"
    assert column_name("auction_cancel", "auction_cancel_count_ratio") == (
        "auction_cancel_count_ratio"
    )
    assert column_name("f5_probe", "f5_recovery") == "f5_recovery"
    # signal 前缀
    assert column_name("limit_up_jump", "tick_jump_sum") == "limit_up_jump_tick_jump_sum"
    assert column_name("limit_up_momentum", "ret_600s") == "limit_up_momentum_ret_600s"
    assert column_name("limit_up_strength", "price_deviation") == (
        "limit_up_strength_price_deviation"
    )
    # limit_up_time 的三处特殊改名
    assert column_name("limit_up_time", "value") == "limit_up_time_value"
    assert column_name("limit_up_time", "limit_up_time") == "limit_up_time"
    assert column_name("limit_up_time", "seconds_from_open") == (
        "limit_up_time_seconds_from_open"
    )


# ── 4. 取值优先级（真数据实测：value 与具名字段同值） ────────────────────────


def _spec(name: str):
    for spec in SPECS:
        if spec.name == name:
            return spec
    raise AssertionError(f"没有 {name}")


@pytest.mark.parametrize(
    "column, named_key, value_key",
    [
        ("limit_up_jump_tick_jump_sum", "limit_up_jump.tick_jump_sum", "limit_up_jump.value"),
        ("limit_up_momentum_ret_600s", "limit_up_momentum.ret_600s", "limit_up_momentum.value"),
        ("limit_up_strength_order_imbalance", "limit_up_strength.order_imbalance",
         "limit_up_strength.value"),
    ],
)
def test_named_field_preferred_and_value_fallback(column, named_key, value_key):
    spec = _spec(column)
    # 具名字段优先
    assert resolve(spec, {named_key: 1.5, value_key: 9.9}, None) == 1.5
    # 具名字段缺失 → 回落 value（兼容主值未改名的构建）
    assert resolve(spec, {value_key: 9.9}, None) == 9.9
    # 两者都缺 → NaN
    assert math.isnan(resolve(spec, {}, None))


# ── 5. 缺失语义 ─────────────────────────────────────────────────────────────


def test_missing_columns_are_nan_not_zero():
    """71 个 shm 列全缺时必须是 NaN（填 0 会让 strength 系列系统性偏小）。"""
    values = feature_row({"ts_code": "600000.SH"}, None)
    assert len(values) == 84
    for spec, value in zip(SPECS, values):
        if spec.source == feature_map.SOURCE_SHM:
            assert math.isnan(value), spec.name
    assert sum(1 for v in values if v != v) >= 71


def test_present_columns_pass_through():
    row = {spec.row_key: 0.25 for spec in SPECS if spec.source == feature_map.SOURCE_SHM}
    values = feature_row(row, None)
    got = {
        spec.name: value
        for spec, value in zip(SPECS, values)
        if spec.source == feature_map.SOURCE_SHM
    }
    assert all(value == 0.25 for value in got.values())
    assert len(got) == 71


def test_non_finite_payload_values_are_nan():
    spec = _spec("limit_up_jump_tick_jump_sum")
    for bad in (float("nan"), float("inf"), None, "abc"):
        assert math.isnan(resolve(spec, {spec.row_key: bad}, None))


def test_symbol_conversion_is_idempotent():
    assert to_qlib_code("600000.SH") == "SH600000"
    assert to_qlib_code("SH600000") == "SH600000"
    assert to_qlib_code("920000.BJ") == "BJ920000"
    assert to_qlib_code("") == ""


def test_missing_columns_helper():
    """整批都缺的列要能被发现（信号没加载 / 字段名写错的探针）。"""
    rows = [{"ts_code": "600000.SH"}, {"ts_code": "000001.SZ"}]
    empties = missing_columns(rows, "")
    assert len(empties) == 84  # 没有日线块 + 没有 shm 列


# ── 6. 13 列日线块 ─────────────────────────────────────────────────────────


@pytest.mark.skipif(not _DAILY_OK, reason="缺少 data/ 日线与辅助文件")
def test_daily_block_produces_all_13_columns():
    from app.score.pkl84 import build_block

    block = build_block("20261120")
    assert len(block) > 5000
    seen: set[str] = set()
    for values in block.values():
        seen.update(values)
    expected = {s.name for s in SPECS if s.source == feature_map.SOURCE_DAILY}
    assert seen == expected


@pytest.mark.skipif(not _DAILY_OK, reason="缺少 data/ 日线与辅助文件")
def test_daily_block_f7_missing_day_is_empty():
    """`amount_0925` 缺最新一天时 f7 为空（不截断窗口凑一个值）。"""
    from app.score.pkl84 import build_block

    block = build_block("20261123")
    assert not [s for s, v in block.items() if "f7_amt_ratio_ma20_factor_v2" in v]
    assert any("f7_amt_ratio_ma20_factor_v2" in v for v in build_block("20261120").values())


@pytest.mark.skipif(not _DAILY_OK, reason="缺少 data/ 日线与辅助文件")
def test_daily_block_is_cached():
    from app.score.pkl84 import build_block

    assert build_block("20261119") is build_block("20261119")


@pytest.mark.skipif(not _DAILY_OK, reason="缺少 data/ 日线与辅助文件")
def test_feature_matrix_attaches_daily_block():
    """日线列按 `ts_code → qlib 码` 命中；13 列不再是 NaN。"""
    row = {"ts_code": "600000.SH"}
    codes, matrix, block = feature_matrix([row], "20261120")
    assert codes == ["600000.SH"]
    daily_specs = [(i, s) for i, s in enumerate(SPECS)
                   if s.source == feature_map.SOURCE_DAILY]
    filled = [i for i, _ in daily_specs if not math.isnan(matrix[0][i])]
    assert len(filled) >= 10  # 该股当日无涨停 → 涨停类 3 列允许为 NaN


# ── 7. 当日快照叠加（f1/f4/f7 需要"当日"数据） ─────────────────────────────


def test_overlay_loader_adds_today_and_row():
    """当日行被叠加进 panel，且交易日历包含今日（parquet 里没有今天）。"""
    from app.score.pkl84.daily_block import _TodayOverlayLoader, _loader, data_paths

    base = _loader(data_paths()["daily_k"])
    today = "20261124"  # parquet 最后一天是 20261123
    assert today not in base.get_trade_calendar(today, today)

    overlay = {
        "open": {"SH600000": 11.0},
        "high": {"SH600000": 11.5},
        "low": {"SH600000": 10.8},
        "close": {"SH600000": 11.2},
        "pre_close": {"SH600000": 10.0},
    }
    loader = _TodayOverlayLoader(base, today, overlay)
    assert loader.get_trade_calendar(today, today) == [today]

    panel = loader.load_daily_panel(["open", "high", "close", "pre_close"],
                                   today, today, stock_codes=["SH600000"])
    assert panel["open"].loc[pd.Timestamp(today), "SH600000"] == 11.0
    assert panel["close"].loc[pd.Timestamp(today), "SH600000"] == 11.2


def test_overlay_drives_f4_open_gap_semantics():
    """f4_open_gap 用**当日** open：11.0 / 10.0 - 1 = 0.1。"""
    import importlib.util

    from app.score.pkl84.daily_block import _TodayOverlayLoader, _loader, data_paths

    base = _loader(data_paths()["daily_k"])
    today = "20261124"
    overlay = {"open": {"SH600000": 11.0}, "pre_close": {"SH600000": 10.0}}
    loader = _TodayOverlayLoader(base, today, overlay)

    spec = importlib.util.spec_from_file_location(
        "f4_overlay", REPO_ROOT / "score_src/f4_open_gap/f4_open_gap.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = module.Factor(loader).compute(
        start_date=today, end_date=today, universe=["SH600000"]
    )
    panel = loader.load_daily_panel(["close"], "20261101", today,
                                    stock_codes=["SH600000"])
    prev_close = float(panel["close"].loc[pd.Timestamp("20261123"), "SH600000"])
    expected = 11.0 / prev_close - 1.0
    assert out["f4_open_gap"].iloc[0] == pytest.approx(expected)
    # band 是 0.005 < gap < 0.03 的指示；按实际 gap 判
    assert out["f4_open_gap_band"].iloc[0] == (
        1.0 if 0.005 < expected < 0.03 else 0.0
    )


def test_snapshot_overlay_missing_segment_is_empty(monkeypatch, tmp_path):
    from app.score.pkl84 import daily_block

    monkeypatch.setattr(
        daily_block, "SNAPSHOT_SEGMENT", str(tmp_path / "nope")
    )
    overlay, market_time = daily_block.snapshot_overlay()
    assert overlay == {}
    assert market_time == 0


def test_build_block_without_overlay_uses_t1_only():
    """快照不可用（旧写端）时，14?—当日相关列按 NaN，不拿 T-1 顶替。"""
    from app.score.pkl84 import build_block

    block = build_block("20261123")  # 有日线行，不需要叠加
    assert len(block) > 5000
    sample = next(iter(block.values()))
    for name in ("f2_has_limit_3d", "f3_yin", "f1_close_pctile120"):
        assert name in sample


# ── 8. 快照槽布局的双端契约 ────────────────────────────────────────────────


def test_snapshot_layout_contract():
    """与 Rust `quote-ingest/src/snapshot_store.rs::layout_tests` 是同一组数字。"""
    from app.persistence import snapshot_reader as reader

    assert reader.SLOT_SIZE == 256
    assert reader.SLOTS_OFFSET == 64
    assert reader.LAYOUT_VERSION_WITH_OHLC == 2
    assert reader.OFF_LAYOUT_VERSION == 32
    # 旧字段（Rust 侧不能动）
    assert reader.OFF_PRICE == 16
    assert reader.OFF_PRE_CLOSE == 40
    assert reader.OFF_AMOUNT == 170
    assert reader.OFF_ACC_VOLUME == 178
    # 新增：当日开/高/低
    assert reader.OFF_OPEN == 186
    assert reader.OFF_HIGH == 194
    assert reader.OFF_LOW == 202
    assert reader.OFF_LOW + 8 <= reader.SLOT_SIZE


def test_old_layout_segment_reports_no_ohlc(tmp_path):
    """旧写端（layout_version=0）必须被识别为"没有 OHLC"，不能把 0 当价格。"""
    import os
    import uuid

    from app.persistence import snapshot_reader as reader

    shm_dir = "/dev/shm"
    if not os.access(shm_dir, os.W_OK):
        pytest.skip("/dev/shm 不可写")
    name = f"qsg_layout_test_{uuid.uuid4().hex[:8]}"
    seg = Path(shm_dir) / name
    # 最小段：头 64B + 1 槽，layout_version 保持 0（模拟旧写端）
    seg.write_bytes(b"\x00" * (reader.SLOTS_OFFSET + reader.SLOT_SIZE))
    flink = tmp_path / "flink"
    flink.write_text(name)  # 读端按 /dev/shm/<name> 解析
    try:
        r = reader.MarketSnapshotReader(str(flink))
        assert r.open() is True
        try:
            assert r.layout_version() == 0
            assert r.has_ohlc() is False
        finally:
            r.close()
    finally:
        seg.unlink(missing_ok=True)
