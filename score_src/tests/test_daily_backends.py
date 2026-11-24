"""f2 / f3 日线后端的回归测试。

跑法（仓库根目录）::

    service/.venv/bin/python -m pytest score_src/tests/test_daily_backends.py -q

覆盖三件事：

1. **涨停价四舍五入**：整数分算法与 `Decimal(ROUND_HALF_UP)` 逐值一致
   （交易所口径是四舍五入到分，浮点 `round()` 会在 .5 边界分歧）。
2. **主板 ST 5% 的日期分段**：从 `data/daily_k_150d.parquet` ×
   `data/st_status.csv` **反推** 5% 限制的最后生效日，断言它等于代码里的常量
   `ST_MAIN_BOARD_5PCT_LAST_DAY`。规则再变时这个测试会先失败。
3. **f2 / f3 公式**：与一份独立写的 pandas 参考实现逐行对拍（含 NaN 位置）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import warnings
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from daily_k_loader import DailyKLoader  # noqa: E402

DATA = ROOT / "data" / "daily_k_150d.parquet"
ST_CSV = ROOT / "data" / "st_status.csv"

pytestmark = pytest.mark.skipif(
    not (DATA.is_file() and ST_CSV.is_file()),
    reason="需要 data/daily_k_150d.parquet 与 data/st_status.csv",
)


def _load(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


f2 = _load("f2_daily", "score_src/f2_limit_state/f2_limit_state_daily.py")
f3 = _load("f3_daily", "score_src/f3_prev_bar/f3_prev_bar_daily.py")


@pytest.fixture(scope="module")
def loader() -> DailyKLoader:
    return DailyKLoader(DATA)


@pytest.fixture(scope="module")
def universe(loader: DailyKLoader) -> list[str]:
    return loader.symbols


# ── 1. 涨停价四舍五入 ────────────────────────────────────────────────────────


def test_limit_price_matches_decimal_half_up():
    """整数分算法 == Decimal ROUND_HALF_UP，覆盖全部分母组合与低价股边界。"""
    prices = np.round(np.arange(0.01, 200.01, 0.01), 2)
    codes = np.array(["SH600000"] * len(prices), dtype=object)
    no_st = np.zeros(len(prices), dtype=bool)

    for rate in ("1.1", "1.05", "1.2", "1.3"):
        p, q = f2._rate_parts(codes, no_st)
        if rate == "1.05":
            p, q = np.full(len(prices), 21, dtype=np.int64), np.full(
                len(prices), 20, dtype=np.int64
            )
        elif rate == "1.2":
            p, q = np.full(len(prices), 6, dtype=np.int64), np.full(
                len(prices), 5, dtype=np.int64
            )
        elif rate == "1.3":
            p, q = np.full(len(prices), 13, dtype=np.int64), np.full(
                len(prices), 10, dtype=np.int64
            )

        got = f2._limit_price(prices, p, q)
        want = [
            float(
                (Decimal(str(round(float(pc), 2))) * Decimal(rate)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            )
            for pc in prices
        ]
        np.testing.assert_allclose(got, np.asarray(want), rtol=0, atol=1e-12,
                                   err_msg=f"rate={rate}")


def test_limit_price_invalid_input_is_nan():
    prices = np.array([0.0, -1.0, np.nan, np.inf, 10.0])
    p = np.full(5, 11, dtype=np.int64)
    q = np.full(5, 10, dtype=np.int64)
    got = f2._limit_price(prices, p, q)
    assert np.isnan(got[:4]).all()
    assert got[4] == pytest.approx(11.0)


# ── 2. 主板 ST 5% 的切换点 ───────────────────────────────────────────────────

_MAIN = ("SZ300", "SZ301", "SH688", "SH689", "BJ")


def _st_main_board_frame() -> pd.DataFrame:
    frame = pd.read_parquet(DATA)
    st = pd.read_csv(ST_CSV, dtype=str)
    st["date"] = st["date"].str.replace("-", "", regex=False)
    key = set(zip(st["date"], st["symbol"]))

    main = ~frame["Symbol"].str.startswith(_MAIN)
    frame = frame[main].copy()
    frame["is_st"] = [(d, s) in key for d, s in zip(frame["Date"], frame["Symbol"])]
    frame = frame[frame["is_st"]]
    frame["pct"] = frame["Close"] / frame["PreClose"] - 1.0
    return frame


def test_st_5pct_switch_date_is_last_day_without_over_5p5():
    """5% 限制生效期间，主板 ST 不可能涨过 5.5%；取消后当天就出现。"""
    frame = _st_main_board_frame()
    over = frame[frame["pct"] > 0.055].groupby("Date").size()
    assert not over.empty, "数据里找不到 >5.5% 的主板 ST 样本，无法反推切换点"

    first_over = over.index.min()
    days = sorted(frame["Date"].unique())
    before = [d for d in days if d < first_over]
    last_before = before[-1] if before else None

    assert last_before == f2.ST_MAIN_BOARD_5PCT_LAST_DAY, (
        f"数据反推的 5% 末位交易日是 {last_before}，"
        f"代码常量是 {f2.ST_MAIN_BOARD_5PCT_LAST_DAY}"
    )
    assert f3.ST_MAIN_BOARD_5PCT_LAST_DAY == f2.ST_MAIN_BOARD_5PCT_LAST_DAY


def test_st_5pct_period_caps_at_5pct():
    """5% 期间：主板 ST 的收盘价不应突破 5% 涨停价 + 1 分。"""
    frame = _st_main_board_frame()
    frame = frame[frame["Date"] <= f2.ST_MAIN_BOARD_5PCT_LAST_DAY]
    p = np.full(len(frame), 21, dtype=np.int64)
    q = np.full(len(frame), 20, dtype=np.int64)
    limit = f2._limit_price(frame["PreClose"].to_numpy(), p, q)
    assert (frame["Close"].to_numpy() <= limit + 1e-6).all()


def test_st_5pct_date_gate(loader):
    """日期闸门：5% 只对历史区间开，切换后 ST 走普通 10%。"""
    last = f2.ST_MAIN_BOARD_5PCT_LAST_DAY
    assert f2.is_st_5pct_day(last) is True
    assert f2.is_st_5pct_day(loader.days[-1]) is False
    # 切换日次一交易日必须已经关掉
    after = [d for d in loader.days if d > last]
    assert after and f2.is_st_5pct_day(after[0]) is False
    assert f3.is_st_5pct_day(last) is f2.is_st_5pct_day(last)
    assert f3.is_st_5pct_day(after[0]) is False


# ── 3. f2 / f3 公式对拍 ─────────────────────────────────────────────────────


def _arrays(panel: dict, fields, index: pd.DatetimeIndex, universe: list[str]):
    out = {}
    for field in fields:
        frame = panel[field].copy()
        frame.index = pd.to_datetime(frame.index.astype(str), errors="coerce")
        out[field] = frame.sort_index().reindex(index=index, columns=universe)
    return out


def _reference_f2(loader, start, end, universe):
    """独立实现（pandas + Decimal），只覆盖 10% 口径时段。"""
    hist = (pd.Timestamp(start) - pd.Timedelta(days=30)).strftime("%Y%m%d")
    all_days = loader.get_trade_calendar(hist, end)
    days = loader.get_trade_calendar(start, end)
    panel = loader.load_daily_panel(
        ["close", "high", "pre_close"], hist, end, stock_codes=universe
    )
    index = pd.DatetimeIndex([pd.Timestamp(d) for d in all_days])
    frames = _arrays(panel, ["close", "high", "pre_close"], index, universe)
    close, high, pre = frames["close"], frames["high"], frames["pre_close"]

    def limit(pre_close: float, code: str) -> float:
        if not np.isfinite(pre_close) or pre_close <= 0:
            return np.nan
        if code.startswith(("SZ300", "SZ301", "SH688", "SH689")):
            rate = Decimal("1.2")
        elif code.startswith("BJ"):
            rate = Decimal("1.3")
        else:
            rate = Decimal("1.1")
        pc = Decimal(str(round(float(pre_close), 2)))
        return float((pc * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    rows = []
    for day in days:
        stamp = pd.Timestamp(day)
        idx = all_days.index(day)
        prior = all_days[idx - 3 : idx]
        for code in universe:
            records = []
            for d in prior:
                ts = pd.Timestamp(d)
                records.append(
                    {
                        "close": close.at[ts, code],
                        "high": high.at[ts, code],
                        "pre_close": pre.at[ts, code],
                    }
                )
            complete = len(prior) == 3 and all(
                np.isfinite(r["close"]) for r in records
            )
            has = 0.0 if complete else np.nan
            days_ago = np.nan
            limit_pos = np.nan
            limit_closes: dict[int, float] = {}
            for pos, rec in enumerate(records):
                lim = limit(rec["pre_close"], code)
                if np.isfinite(lim) and np.isfinite(rec["close"]) and rec["close"] >= lim - 1e-6:
                    limit_closes[pos] = rec["close"]
            highs = [r["high"] for r in records]
            window_max_high = (
                float(np.nanmax(highs)) if any(np.isfinite(h) for h in highs) else np.nan
            )
            if complete and limit_closes:
                pos = max(limit_closes)
                has = 1.0
                days_ago = float(3 - pos)
                if window_max_high and np.isfinite(window_max_high):
                    limit_pos = limit_closes[pos] / window_max_high
            rows.append(
                {
                    "date": stamp,
                    "symbol": code,
                    "f2_limit_pos": limit_pos,
                    "f2_has_limit_3d": has,
                    "f2_limit_days_ago": days_ago,
                }
            )
    return pd.DataFrame(rows)


def test_f2_matches_reference_implementation(loader, universe):
    start, end = loader.days[-6], loader.days[-1]
    small = universe[:200]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got = f2.Factor(loader).compute(start_date=start, end_date=end, universe=small)
    want = _reference_f2(loader, start, end, small)
    pd.testing.assert_frame_equal(
        got.reset_index(drop=True), want.reset_index(drop=True), check_dtype=False,
        rtol=1e-12,
    )


def test_f3_fields_match_registration(loader, universe):
    """字段集合必须与 factors.json 的注册口径一致：只有 pullback + yin。"""
    factors = json.loads(
        (ROOT / "score_src/f3_prev_bar/factors.json").read_text(encoding="utf-8")
    )
    registered = [f["output_field"] for f in factors["factors"]]
    assert factors["factor_count"] == len(registered) == 2
    assert "f3_below_ma" not in registered

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got = f3.Factor(loader).compute(
            start_date=loader.days[-2], end_date=loader.days[-1], universe=universe[:50]
        )
    assert list(got.columns) == ["date", "symbol", *registered] or set(got.columns) == {
        "date", "symbol", *registered
    }


def test_f3_below_ma_ratio_lives_in_its_own_package(loader, universe):
    """比值版由独立包提供；语义锚点：集中在 1 附近，不是 0/1。"""
    pkg = _load("f3_below_ma_pkg", "score_src/f3_below_ma/f3_below_ma.py")
    start, end = loader.days[-6], loader.days[-1]
    out = pkg.Factor(loader).compute(
        start_date=start, end_date=end, universe=universe[:300]
    )
    assert "f3_below_ma" in out.columns
    values = out["f3_below_ma"].dropna()
    assert values.between(0.5, 2.0).mean() > 0.99, values.describe()
    assert not values.isin([0.0, 1.0]).all()


def test_f3_matches_reference_implementation(loader, universe):
    start, end = loader.days[-6], loader.days[-1]
    small = universe[:200]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got = f3.Factor(loader).compute(start_date=start, end_date=end, universe=small)

    hist = (pd.Timestamp(start) - pd.Timedelta(days=40)).strftime("%Y%m%d")
    all_days = loader.get_trade_calendar(hist, end)
    days = loader.get_trade_calendar(start, end)
    panel = loader.load_daily_panel(
        ["open", "close", "pre_close"], hist, end, stock_codes=small
    )
    index = pd.DatetimeIndex([pd.Timestamp(d) for d in all_days])
    fr = _arrays(panel, ["open", "close", "pre_close"], index, small)
    op, cl, pre = fr["open"], fr["close"], fr["pre_close"]

    rows = []
    for day in days:
        stamp = pd.Timestamp(day)
        idx = all_days.index(day)
        prior = list(range(idx - 3, idx))
        for code in small:
            prev_o = op.shift(1).at[stamp, code]
            prev_c = cl.shift(1).at[stamp, code]
            yin = (
                float(prev_c < prev_o)
                if (pd.notna(prev_c) and pd.notna(prev_o))
                else np.nan
            )
            pullback = np.nan
            closes = [cl.iloc[k][code] for k in prior] if len(prior) == 3 else []
            if len(prior) == 3 and np.isfinite(closes[2]):
                chosen = None
                for pos in (0, 1):
                    d = all_days[prior[pos]]
                    pc = pre.loc[pd.Timestamp(d), code]
                    c = cl.loc[pd.Timestamp(d), code]
                    if not (np.isfinite(pc) and pc > 0 and np.isfinite(c)):
                        continue
                    rate = (
                        Decimal("1.2")
                        if code.startswith(("SZ300", "SZ301", "SH688", "SH689"))
                        else Decimal("1.3") if code.startswith("BJ") else Decimal("1.1")
                    )
                    lim = float(
                        (Decimal(str(round(float(pc), 2))) * rate).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                    )
                    if c >= lim - 1e-6:
                        chosen = c
                if chosen is not None and chosen != 0:
                    pullback = closes[2] / chosen
            rows.append(
                {
                    "date": stamp,
                    "symbol": code,
                    "f3_yin": yin,
                    "f3_pullback_ratio": pullback,
                }
            )
    want = pd.DataFrame(rows)
    pd.testing.assert_frame_equal(
        got.reset_index(drop=True), want.reset_index(drop=True), check_dtype=False,
        rtol=1e-12,
    )
