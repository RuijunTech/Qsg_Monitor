"""F3 前一日 K 线状态与回踩 —— **日线后端**（2 个字段，日频）。

与同目录 `f3_prev_bar.py`（tick 后端，仍是 factors.json 的 code_file）公式、
输出字段、缺省语义完全一致，**只换数据来源**：

| 项 | tick 后端 | 本文件（日线后端） |
|---|---|---|
| 收盘/开盘/最高 | 日频 open/high/close | 日频 open/high/close（同源） |
| 涨停收盘价 | 逐笔快照 `PreClose` 派生 | 日频 `pre_close` 派生（官方口径） |
| 主板 ST 涨跌幅 | 一律按 10%，无法区分 5% 时期 | **按日期分段：≤20260703 用 5%，之后用 10%** |

字段集合严格按 `factors.json` 的注册口径：**只有 `f3_pullback_ratio` 与
`f3_yin` 两个**（`factor_count = 2`）。

`f3_below_ma` **不由本包产出** —— 它属于独立包 `score_src/f3_below_ma/`，
口径是**比值** `High_{T-1} / MA5_{T-1}`（与 `mapping.txt` 第 18 行一致）。
同目录 tick 后端 `f3_prev_bar.py` 里还残留一个同名的 0/1 实现，与注册无关，
不要引用它，否则会得到语义完全不同的列。

**主板 ST 的 5% 限制已于 20260706 取消**（`20260703` 是最后一个 5% 交易日，
由数据实测确认，见 :data:`ST_MAIN_BOARD_5PCT_LAST_DAY`）。本文件按日期分段取
涨幅限制；ST 名单按各自交易日取，缺失时回落到 10% 并告警。
"""
from __future__ import annotations

import os
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

WINDOW_DAYS = 3
HISTORY_DAYS = 40

ST_STATUS_ENV = "QSG_ST_STATUS_PATH"
DEFAULT_ST_STATUS_PATH = Path(__file__).resolve().parents[2] / "data" / "st_status.csv"
#: 沪深主板 ST/*ST 的 5% 涨跌幅限制的**最后一个交易日**（含当日）。
#:
#: 该限制已取消：从下一交易日 ``20260706`` 起，主板 ST 与普通股同为 10%。
#: 证据（本仓库 data/daily_k_150d.parquet × data/st_status.csv 实测）::
#:
#:     20260703  主板ST 最大涨幅 5.30%，69 只收在 5% 涨停价，0 只 >5.5%
#:     20260706  主板ST 最大涨幅 10.08%，6 只收在 10% 涨停价，21 只 >5.5%
#:
#: 所以「ST → 5%」只在历史回补时成立，不能用于当前交易日。日期分段而非一刀切，
#: 否则 2026-07 之后的涨停状态会整段判错。创业板/科创板 ST 一直是 20%、北交所
#: 一直是 30%，不受此次调整影响（已用同口径数据验证：无一只越界）。
ST_MAIN_BOARD_5PCT_LAST_DAY = "20260703"
_ST_CACHE: dict[tuple[str, float], dict[str, frozenset[str]]] = {}


class STStatusWarning(UserWarning):
    """ST 名单缺失/未覆盖某些交易日：这些天的涨停判定回落到 10% 口径。"""


# ── ST 名单 ────────────────────────────────────────────────────────────────


def st_status_path() -> Path:
    raw = os.getenv(ST_STATUS_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_ST_STATUS_PATH


def _to_qlib_code(value) -> str:
    text = str(value)
    if "." not in text:
        return text
    left, right = text.split(".", 1)
    exchange = right.upper()
    if exchange in ("SH", "SS", "XSHG"):
        exchange = "SH"
    elif exchange in ("SZ", "XSHE"):
        exchange = "SZ"
    elif exchange in ("BJ", "BSE"):
        exchange = "BJ"
    return f"{exchange}{left.zfill(6)}"


def load_st_status() -> dict[str, frozenset[str]]:
    """读 ``{YYYYMMDD: {qlib 码}}``；文件不存在时返回空表（等价于旧 10% 口径）。"""
    path = st_status_path()
    try:
        marker = path.stat().st_mtime
    except OSError:
        return {}
    key = (str(path), marker)
    cached = _ST_CACHE.get(key)
    if cached is not None:
        return cached

    frame = pd.read_csv(path, dtype=str)
    if "date" not in frame.columns:
        return {}
    dates = frame["date"].astype(str).str.replace("-", "", regex=False)
    if "symbol" in frame.columns:
        symbols = frame["symbol"].astype(str)
    elif "ts_code" in frame.columns:
        symbols = frame["ts_code"].map(_to_qlib_code)
    else:
        return {}

    table: dict[str, set[str]] = {}
    for day, symbol in zip(dates, symbols):
        if day and symbol:
            table.setdefault(day, set()).add(symbol)
    frozen = {day: frozenset(codes) for day, codes in table.items()}
    _ST_CACHE.clear()
    _ST_CACHE[key] = frozen
    return frozen


# ── 涨停价（整数分，四舍五入）───────────────────────────────────────────────


def is_st_5pct_day(day: str) -> bool:
    """该交易日的主板 ST 是否仍适用 5% 涨跌幅限制（见 :data:`ST_MAIN_BOARD_5PCT_LAST_DAY`）。"""
    return str(day) <= ST_MAIN_BOARD_5PCT_LAST_DAY


def _startswith(codes: np.ndarray, prefixes: tuple[str, ...]) -> np.ndarray:
    text = np.asarray(codes, dtype=str)  # object 数组上 np.char.startswith 无 ufunc 循环
    mask = np.zeros(len(text), dtype=bool)
    for prefix in prefixes:
        mask |= np.char.startswith(text, prefix)
    return mask


def _rate_parts(codes: np.ndarray, is_st: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """每只股票的涨幅限制，返回 (分子 p, 分母 q)：限价 = round_half_up(pre_close · p/q)。"""
    p = np.full(len(codes), 11, dtype=np.int64)
    q = np.full(len(codes), 10, dtype=np.int64)
    growth = _startswith(codes, ("SZ300", "SZ301", "SH688", "SH689"))
    bj = _startswith(codes, ("BJ",))
    p[growth], q[growth] = 6, 5        # 1.2 = 6/5
    p[bj], q[bj] = 13, 10              # 1.3 = 13/10
    st_main = ~growth & ~bj & is_st
    p[st_main], q[st_main] = 21, 20    # 1.05 = 21/20
    return p, q


def _limit_price(pre_close: np.ndarray, p: np.ndarray, q: np.ndarray) -> np.ndarray:
    """涨停价（保留 2 位，四舍五入到分）。pre_close 非有限/非正 → NaN。"""
    valid = np.isfinite(pre_close) & (pre_close > 0.0)
    safe = np.where(valid, pre_close, 0.0)
    cents = np.rint(safe * 100.0).astype(np.int64)
    limit_cents = (2 * cents * p + q) // (2 * q)
    out = limit_cents.astype(np.float64) / 100.0
    return np.where(valid, out, np.nan)


class Factor:
    """F3 三个字段一次返回（日线后端）。"""

    def __init__(self, data_loader):
        self.dl = data_loader

    @staticmethod
    def _aligned(panel: dict, field: str, universe: list[str]) -> pd.DataFrame:
        frame = panel[field].copy()
        frame.index = pd.to_datetime(
            pd.Index(frame.index).astype(str), errors="coerce"
        )
        return frame.sort_index().reindex(columns=universe)

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        hist_start = (pd.Timestamp(start_date) - pd.Timedelta(days=HISTORY_DAYS)).strftime(
            "%Y%m%d"
        )
        panel = self.dl.load_daily_panel(
            ["open", "close", "pre_close"], hist_start, end_date,
            stock_codes=universe,
        )

        columns = ["date", "symbol", "f3_yin", "f3_pullback_ratio"]
        if not days:
            return pd.DataFrame(columns=columns)

        open_px = self._aligned(panel, "open", universe)
        close_px = self._aligned(panel, "close", universe)
        pre_close_px = self._aligned(panel, "pre_close", universe)

        prev_open = open_px.shift(1)
        prev_close = close_px.shift(1)

        yin_valid = prev_close.notna() & prev_open.notna()
        yin = (prev_close < prev_open).astype("float64").where(yin_valid)

        # 涨停判定需要 pre_close；全 NaN 说明 loader 不给该字段 → 直接失败，不静默。
        if pre_close_px.size and not pre_close_px.notna().to_numpy().any():
            raise ValueError(
                "日频面板的 pre_close 全为 NaN：涨停判定无法进行。"
                "请用 tools/daily_k_loader.py（读带 PreClose 的 daily_k_150d.parquet），"
                "标准 load_daily_panel 的默认 H5/tick 源不提供 pre_close。"
            )

        all_days = self.dl.get_trade_calendar(hist_start, end_date)
        index = pd.DatetimeIndex([pd.Timestamp(day) for day in all_days])
        close = close_px.reindex(index=index).to_numpy(dtype="float64")
        pre_close = pre_close_px.reindex(index=index).to_numpy(dtype="float64")
        position = {day: i for i, day in enumerate(all_days)}

        codes = np.asarray(universe, dtype=object)
        st_by_day = load_st_status()
        missing_st = sorted({d for d in all_days if d not in st_by_day})
        if missing_st:
            warnings.warn(
                f"ST 名单未覆盖 {len(missing_st)} 个交易日（最早 {missing_st[0]}，"
                f"最晚 {missing_st[-1]}），这些天主板 ST 按 10% 口径判涨停；"
                f"跑 tools/build_st_status.py 补齐",
                STStatusWarning,
                stacklevel=2,
            )

        def st_5pct_mask(day: str) -> np.ndarray:
            """仅历史区间（<= ST_MAIN_BOARD_5PCT_LAST_DAY）的主板 ST 才用 5%。"""
            if not is_st_5pct_day(day):
                return np.zeros(len(codes), dtype=bool)
            codes_st = st_by_day.get(day)
            if not codes_st:
                return np.zeros(len(codes), dtype=bool)
            return np.asarray(pd.Index(codes).isin(codes_st), dtype=bool)

        yin_np = yin.reindex(index=index).to_numpy(dtype="float64")

        frames: list[pd.DataFrame] = []
        for day in days:
            stamp = pd.Timestamp(day)
            idx = position.get(day)
            prior = list(range(idx - WINDOW_DAYS, idx)) if idx is not None else []

            pullback = np.full(len(codes), np.nan)
            if len(prior) == WINDOW_DAYS and np.isfinite(close[prior[2]]).any():
                # 最近一次涨停日只能落在 T-3(pos 0) 或 T-2(pos 1)，取较近的那个
                chosen = np.full(len(codes), -1, dtype=np.int64)
                for pos in (0, 1):
                    k = prior[pos]
                    p, q = _rate_parts(codes, st_5pct_mask(all_days[k]))
                    limit = _limit_price(pre_close[k], p, q)
                    hit = (
                        np.isfinite(limit)
                        & np.isfinite(close[k])
                        & (close[k] >= limit - 1e-6)
                    )
                    chosen = np.where(hit, pos, chosen)
                limit_close = np.where(
                    chosen >= 0,
                    np.where(chosen == 1, close[prior[1]], close[prior[0]]),
                    np.nan,
                )
                with np.errstate(divide="ignore", invalid="ignore"):
                    ratio = close[prior[2]] / limit_close
                pullback = np.where(
                    np.isfinite(close[prior[2]]) & np.isfinite(limit_close) & (limit_close != 0.0),
                    ratio,
                    np.nan,
                )

            frames.append(
                pd.DataFrame(
                    {
                        "date": stamp,
                        "symbol": codes,
                        "f3_yin": yin_np[idx] if idx is not None
                        else np.full(len(codes), np.nan),
                        "f3_pullback_ratio": pullback,
                    }
                )
            )

        if not frames:
            return pd.DataFrame(columns=columns)
        return pd.concat(frames, ignore_index=True)
