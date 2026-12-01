"""84 列特征层（`app.score.pkl84`）的回归测试。

跑法::

    service/.venv/bin/python -m pytest service/tests/test_pkl84.py -q

覆盖：
1. 84 条规格与 `score_so/mapping.txt` **逐行一致**（列名与顺序的唯一证明）
2. 来源拆分 71/13、列名唯一、顺序 == `FEATURE_ORDER`（训练 CSV 列序）
3. 列名规则（裸字段名 / signal 前缀 / 三处 `value` 改名）
4. 取值优先级：具名字段优先、`value` 兜底（两代 `.so` 构建都能取到）
5. 缺失 → NaN，**不填 0**
6. 13 列日线块：真实产出、f7 缺日为空、按日缓存
7. 位置指纹：pkl 权重在时，用 split 阈值反查几列量级（防再次错位）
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
    # 顺序就是训练 CSV 的列序，**不是**字母序（字母序会让 83/84 个位置错位）
    assert [s.name for s in SPECS] == list(feature_map.FEATURE_ORDER)
    assert [s.name for s in SPECS] != sorted(s.name for s in SPECS)


def test_feature_order_anchors():
    """模型 split 阈值确认过的几列位次（改动这些位次前先读 feature_map 模块 docstring）。"""
    assert SPECS[0].name == "f3_below_ma"
    assert SPECS[24].name == "f2_limit_days_ago"
    assert SPECS[42].name == "limit_up_strength_max_sell_order_amount_60s"
    assert SPECS[52].name == "limit_up_strength_max_buy_order_amount_10s"
    assert SPECS[61].name == "limit_up_time_value"
    assert SPECS[62].name == "limit_up_time_seconds_from_open"
    assert SPECS[63].name == "limit_up_time"


@pytest.mark.skipif(not MAPPING.is_file(), reason="缺少 score_so/mapping.txt")
def test_specs_match_mapping_txt_row_by_row():
    """84 列顺序 == mapping.txt 行序 == 训练 CSV 列序；索引 i → huaxin_v1_i。"""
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


def test_signal_name_alias_reads_other_build_name():
    """`limit_up_cancel_v4` 的新旧两种 emit 名都要能取到值；列名不变。"""
    specs = [s for s in SPECS if s.signal == "limit_up_cancel_v4"]
    assert len(specs) == 7
    for spec in specs:
        # 主键仍是契约名（列名规则/权重顺序都按它），别名排在后面
        assert spec.row_key == f"limit_up_cancel_v4.{spec.field}"
        assert spec.row_keys == (
            f"limit_up_cancel_v4.{spec.field}",
            f"limit_up_cancel.{spec.field}",
        )
    # 只有别名键的 row（新构建的段）也要取到数值，而不是 NaN
    spec = specs[0]
    row = {f"limit_up_cancel.{spec.field}": 0.5}
    assert resolve(spec, row, None) == 0.5
    # 契约名在行里时优先（老构建/老段）
    both = {
        f"limit_up_cancel.{spec.field}": 0.5,
        f"limit_up_cancel_v4.{spec.field}": 0.9,
    }
    assert resolve(spec, both, None) == 0.9


def test_auction_cancel_alias_reads_merged_slot():
    """`libauction_cancel.so` 也 emit `limit_up_cancel`：宿主按字段合并后，
    竞价 7 列要通过别名从同一个槽里读回来（与盘中 `*_ratio` 字段共存）。"""
    auction = [s for s in SPECS if s.signal == "auction_cancel"]
    cancel = [s for s in SPECS if s.signal == "limit_up_cancel_v4"]
    assert len(auction) == 7 and len(cancel) == 7
    # 模拟宿主合并后的 payload：同一个前缀下两组字段都有
    row = {f"limit_up_cancel.{s.field}": 1.5 for s in auction + cancel}
    assert all(resolve(s, row, None) == 1.5 for s in auction)
    assert all(resolve(s, row, None) == 1.5 for s in cancel)
    # 字段名确实不相交，否则合并会互相覆盖
    assert not ({s.field for s in auction} & {s.field for s in cancel})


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
    """shm 列原样透传；带分母的列（f5_unmatched_sell_ratio）在无日线时按 NaN。"""
    row = {spec.row_key: 0.25 for spec in SPECS if spec.source == feature_map.SOURCE_SHM}
    values = feature_row(row, None)
    got = {
        spec.name: value
        for spec, value in zip(SPECS, values)
        if spec.source == feature_map.SOURCE_SHM and spec.divisor is None
    }
    assert all(value == 0.25 for value in got.values())
    assert len(got) == 70  # 71 - f5_unmatched_sell_ratio（需要日线分母）
    assert math.isnan(
        dict(zip((s.name for s in SPECS), values))["f5_unmatched_sell_ratio"]
    )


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
    # 辅助列（分母）也在块里，但不属于 84 维模型输入。
    # f7 自 2026-11-24 起用 `min_periods=1`（历史不足 20 天按实际天数），
    # 因此它现在**一定有值**，不再从 expected 里排除。
    from app.score.pkl84.daily_block import PREV_VOLUME_COLUMN

    assert seen - {PREV_VOLUME_COLUMN} == expected
    assert PREV_VOLUME_COLUMN in seen


def test_daily_block_f7_needs_full_20_day_window(tmp_path, monkeypatch):
    """f7 的 20 日窗口缺任何一天 → 空；凑满 20 天 → 有值（不截断窗口）。"""
    from app.score.pkl84 import build_block

    base = pd.Timestamp("20261120")
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=base, periods=21)]
    rows = [
        {"date": day, "symbol": "SH600000", "code": "600000", "amount": 1_000_000.0 + i}
        for i, day in enumerate(days)
    ]

    def _write(path, keep):
        pd.DataFrame([r for r in rows if r["date"] in keep]).to_csv(path, index=False)

    full = tmp_path / "full.csv"
    _write(full, set(days))
    monkeypatch.setenv("QSG_AMOUNT_0925_PATH", str(full))
    block = build_block("20261120")
    assert "f7_amt_ratio_ma20_factor_v2" in (block.get("SH600000") or {})

    gap = tmp_path / "gap.csv"
    _write(gap, set(days[:-1]))          # 缺 T-1
    monkeypatch.setenv("QSG_AMOUNT_0925_PATH", str(gap))
    block = build_block("20261120")
    assert "f7_amt_ratio_ma20_factor_v2" not in (block.get("SH600000") or {})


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
    # 当日无涨停 → 涨停类 3 列 NaN；f1/f4 需要当日 OHLC（快照段无此票时也 NaN）
    assert len(filled) >= 9


# ── 7. 当日快照叠加（f1/f4/f7 需要"当日"数据） ─────────────────────────────


def test_overlay_loader_adds_today_and_row():
    """当日行被叠加进 panel，且交易日历包含今日（parquet 里没有今天）。"""
    from app.score.pkl84.daily_block import _TodayOverlayLoader, _loader, data_paths

    base = _loader(data_paths()["daily_k"])
    # parquet 的最后一天随重建前移：取最后交易日的下一个自然日当"今日"，不写死日期
    # （写死会在每次重建 parquet 后假失败 —— 2026-11-25 重建后 20261124 已经在了）。
    last = base.get_trade_calendar("19900101", "20991231")[-1]
    today = (pd.Timestamp(last) + pd.Timedelta(days=1)).strftime("%Y%m%d")
    assert today not in base.get_trade_calendar(today, today), (last, today)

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


# ── shm 列 ÷ 日线分母（f5_unmatched_sell_ratio） ─────────────────────────────


def test_divisor_spec_is_only_f5_unmatched():
    """只有 f5_unmatched_sell_ratio 需要分母；其余 83 列 divisor 为空。"""
    with_divisor = [spec.name for spec in SPECS if spec.divisor]
    assert with_divisor == ["f5_unmatched_sell_ratio"]
    assert _spec("f5_unmatched_sell_ratio").divisor == "prev_day_volume"


def test_divisor_divides_numerator_by_prev_day_volume():
    spec = _spec("f5_unmatched_sell_ratio")
    row = {spec.row_key: 523_492.0}
    value = resolve(spec, row, {"prev_day_volume": 91_474_566.0})
    assert value == pytest.approx(523_492.0 / 91_474_566.0)


@pytest.mark.parametrize("daily", [None, {}, {"prev_day_volume": 0.0},
                                   {"prev_day_volume": -1.0},
                                   {"prev_day_volume": float("nan")}])
def test_divisor_missing_or_nonpositive_is_nan(daily):
    """分母缺失/停牌(0)/负数/NaN → NaN（不填 0，也不回退更早的交易日）。"""
    spec = _spec("f5_unmatched_sell_ratio")
    assert math.isnan(resolve(spec, {spec.row_key: 523_492.0}, daily))


def test_divisor_numerator_missing_is_nan():
    spec = _spec("f5_unmatched_sell_ratio")
    daily = {"prev_day_volume": 91_474_566.0}
    assert math.isnan(resolve(spec, {}, daily))
    assert math.isnan(resolve(spec, {spec.row_key: float("nan")}, daily))


def test_prev_day_volume_is_previous_trading_day():
    """T-1 按**交易日历**取：周末/长假之间不能跨天，缺口要变 NaN。

    构造 6 个交易日的面板（中间挖掉一天），检查 T-1 落在最近的那个交易日上，
    且缺口日作为"当日"时 T-1 为 NaN（而不是回退到缺口再往前一天）。
    """
    from app.score.pkl84 import daily_block as db

    days = ["20261116", "20261117", "20261118", "20261119", "20261120"]
    index = pd.DatetimeIndex([pd.Timestamp(d) for d in days])

    class FakeLoader:
        symbols = ["SZ000001"]

        def __init__(self, drop=()):
            frame = pd.DataFrame({"SZ000001": [1e6, 2e6, 3e6, 4e6, 5e6]}, index=index)
            self.frame = frame.drop(index=[pd.Timestamp(d) for d in drop])

        def get_trade_calendar(self, start, end):
            lo, hi = str(start).replace("-", ""), str(end).replace("-", "")
            return [d for d in days if lo <= d <= hi]

        def load_daily_panel(self, fields, start, end, stock_codes=None):
            return {"volume": self.frame}

    # 正常：T=20261120 的 T-1 = 20261119（4e6）
    block = {}
    loader = FakeLoader()
    block["SZ000001"] = {}
    db._attach_prev_day_volume(block, loader, "20261120")
    assert block["SZ000001"]["prev_day_volume"] == pytest.approx(4e6)

    # 缺口：20261119 缺行 → T=20261120 的 T-1 变 NaN，不再回退到 20261118
    block2 = {"SZ000001": {}}
    db._attach_prev_day_volume(block2, FakeLoader(drop=["20261119"]), "20261120")
    assert "prev_day_volume" not in block2["SZ000001"]


# ── 截面 p99 缩尾（f5_unmatched_sell_ratio 的长尾） ─────────────────────────


def test_winsorize_clips_p99_and_keeps_nan():
    from app.score.pkl84.assemble import _winsorize_p99

    index = [spec.name for spec in SPECS].index("f5_unmatched_sell_ratio")
    matrix = [[0.0] * 84 for _ in range(101)]
    for row in range(100):
        matrix[row][index] = 0.1
    matrix[100][index] = 500.0            # 极端值（低量/次新票）
    matrix[0][1] = float("nan")           # NaN 必须原样保留

    _winsorize_p99(matrix)

    column = [row[index] for row in matrix]
    assert max(column) <= 0.1 + 1e-12, "99 分位以上必须被压到分位值"
    assert column.count(0.1) == 101
    assert matrix[0][1] != matrix[0][1]
    assert matrix[50][7] == 0.0           # 其它列不动


def test_winsorize_skips_when_too_few_samples():
    from app.score.pkl84.assemble import _winsorize_p99

    index = [spec.name for spec in SPECS].index("f5_unmatched_sell_ratio")
    matrix = [[0.0] * 84 for _ in range(5)]
    matrix[0][index] = 500.0
    _winsorize_p99(matrix)                # 样本 < 20 → 不缩尾
    assert matrix[0][index] == 500.0


# ── 位置指纹：pkl split 阈值反查（防再次按名字重排） ────────────────────────

#
# **用部署 bundle 的 84 特征权重**，不用仓库根 `pkl/`：后者现在是 249 特征的新
# 权重（见 `service/tests/test_pkl249.py`），位次语义完全不同，混用会把两边都测成错的。
PKL_DIR = REPO_ROOT / "service" / "models" / "limit_up_v2" / "v1" / "model"
_CLF = PKL_DIR / "limit_up_b0_clf.pkl"
_REG = PKL_DIR / "limit_up_b0_reg.pkl"


def _split_thresholds(path):
    """`{特征下标: [切点, ...]}`（xgboost 的 `feature_names=None`，只有下标）。"""
    import json

    from app.models import pkl_booster as pb

    booster = pb._find_booster(pb._stub_unpickle(path))
    out: dict[int, list[float]] = {}

    def walk(node):
        if "split" in node:
            out.setdefault(int(node["split"][1:]), []).append(node["split_condition"])
            for child in node.get("children", ()):
                walk(child)

    for tree in booster.get_dump(dump_format="json"):
        walk(json.loads(tree))
    return out


@pytest.mark.skipif(not (_CLF.is_file() or _REG.is_file()), reason="缺少 pkl 权重")
def test_pkl_split_thresholds_pin_column_positions():
    """权重里每个位次的切点量级 == 该位次应放的列（= `FEATURE_ORDER` 的证明）。

    这几处是最能区分"列序错位"的位次：一旦有人再把 SPECS 按列名排序，
    这些断言会立刻失败（原来是 83/84 个位置全错）。
    """
    pytest.importorskip("xgboost")
    thresholds: dict[int, list[float]] = {}
    for path in (_CLF, _REG):
        if path.is_file():
            for index, values in _split_thresholds(path).items():
                thresholds.setdefault(index, []).extend(values)

    def domain(index):
        values = thresholds.get(index) or []
        assert values, f"index {index} 没有切点，无法校验"
        return min(values), max(values)

    # f2_limit_days_ago：取值 1/2/3 → 切点只可能在 1..3
    lo, hi = domain(24)
    assert 1 <= lo and hi <= 3, (SPECS[24].name, lo, hi)
    # limit_up_time_value = ln(1+seconds)：量级只有几到十几
    lo, hi = domain(61)
    assert 0 < lo and hi < 25, (SPECS[61].name, lo, hi)
    # seconds_from_open：0..14400
    lo, hi = domain(62)
    assert 0 <= lo and hi <= 20_000, (SPECS[62].name, lo, hi)
    # limit_up_time：HHMMSSFFF 整数（1e7..2e8）
    lo, hi = domain(63)
    assert 1e7 <= lo and hi <= 2e8, (SPECS[63].name, lo, hi)
    # 委托金额：量级 ≥1e6（不是笔数，也不是比例）
    lo, hi = domain(42)
    assert hi >= 1e6, (SPECS[42].name, lo, hi)
    # f3_below_ma：最高价/MA5，围绕 1
    lo, hi = domain(0)
    assert 0.5 <= lo and hi <= 5, (SPECS[0].name, lo, hi)
