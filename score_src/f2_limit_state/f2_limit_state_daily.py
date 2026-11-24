"""F2 近 3 个已完成交易日涨停状态 —— **日线后端**（3 个字段，日频）。

与同目录 `f2_limit_state.py`（tick 后端，仍是 factors.json 的 code_file）公式、
输出字段、缺省语义完全一致，**只换数据来源**：

| 项 | tick 后端 | 本文件（日线后端） |
|---|---|---|
| 收盘价 | 当日最后一条 `Price>0` 快照 | 日频 `close`（含收盘集合竞价） |
| 最高价 | 当日快照 `High` 的最大值 | 日频 `high` |
| 昨收 | 当日最后一条 `PreClose>0` 快照 | 日频 `pre_close`（官方口径，已含除权调整） |
| 主板 ST 涨跌幅 | 一律按 10%，无法区分 5% 时期 | **按日期分段：≤20260703 用 5%，之后用 10%** |

为什么不再需要 tick：tick 后端绕道逐笔，只是因为当时的日频 loader 服务不到
`pre_close`；`data/daily_k_150d.parquet` 自带官方 `PreClose`，日线即可完成。
换源后仍可对拍：同一套公式、同一套 `complete` 门槛，只差数据来源。

**主板 ST 的 5% 限制已取消**：它只适用于历史区间（截至 20260703），
20260706 起主板 ST 与普通股同为 10%（切换点由数据实测确认，见
:data:`ST_MAIN_BOARD_5PCT_LAST_DAY` 的注释与 `score_src/tests/` 的回归测试）。
所以本文件按日期分段取涨幅限制，而不是给 ST 一刀切。
`ST_STATUS_PATH` 指向 `tools/build_st_status.py` 产出的 `date × symbol` 长表；
名单按**各自交易日**取（不能用今日名单回推 T-3）。文件缺失或某天不在表里 →
该天回落到 10% 口径，并通过 `STStatusWarning` 暴露，不静默。

涨停价用整数分做四舍五入（`round_half_up`），与交易所口径逐分一致：
`limit_cents = (2·cents·p + q) // 2q`，`rate = p/q`
（1.1=11/10、1.05=21/20、1.2=6/5、1.3=13/10）。
"""
from __future__ import annotations

import os
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

WINDOW_DAYS = 3
HISTORY_DAYS = 30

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
    """每只股票的涨幅限制，返回 (分子 p, 分母 q)：限价 = round_half_up(pre_close · p/q)。

    创业板/科创板 20%（ST 也是 20%）、北交所 30%、主板 10%、主板 ST 5%（仅历史：
    由调用方保证传入的 ``is_st`` 已按 :data:`ST_MAIN_BOARD_5PCT_LAST_DAY` 过滤）。
    """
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
    """F2 三个字段一次返回（日线后端）。"""

    def __init__(self, data_loader):
        self.dl = data_loader

    # ---- 面板对齐 ----

    @staticmethod
    def _aligned(panel: dict, field: str, index: pd.DatetimeIndex,
                 universe: list[str]) -> pd.DataFrame:
        frame = panel[field].copy()
        frame.index = pd.to_datetime(
            pd.Index(frame.index).astype(str), errors="coerce"
        )
        return frame.sort_index().reindex(index=index, columns=universe)

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        hist_start = (pd.Timestamp(start_date) - pd.Timedelta(days=HISTORY_DAYS)).strftime(
            "%Y%m%d"
        )
        all_days = self.dl.get_trade_calendar(hist_start, end_date)
        panel = self.dl.load_daily_panel(
            ["close", "high", "pre_close"], hist_start, end_date, stock_codes=universe
        )

        if not days:
            return pd.DataFrame(
                columns=["date", "symbol", "f2_limit_pos", "f2_has_limit_3d",
                         "f2_limit_days_ago"]
            )

        index = pd.DatetimeIndex([pd.Timestamp(day) for day in all_days])
        close = self._aligned(panel, "close", index, universe).to_numpy(dtype="float64")
        high = self._aligned(panel, "high", index, universe).to_numpy(dtype="float64")
        pre_close = self._aligned(panel, "pre_close", index, universe).to_numpy(
            dtype="float64"
        )
        if pre_close.size and not np.isfinite(pre_close).any():
            raise ValueError(
                "日频面板的 pre_close 全为 NaN：涨停判定无法进行。"
                "请用 tools/daily_k_loader.py（读带 PreClose 的 daily_k_150d.parquet），"
                "标准 load_daily_panel 的默认 H5/tick 源不提供 pre_close。"
            )

        codes = np.asarray(universe, dtype=object)
        position = {day: i for i, day in enumerate(all_days)}

        # ST 名单：按各自的交易日取；未覆盖的日期记下来一次性告警。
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

        frames: list[pd.DataFrame] = []
        for day in days:
            stamp = pd.Timestamp(day)
            idx = position.get(day)
            prior = list(range(idx - WINDOW_DAYS, idx)) if idx is not None else []
            if len(prior) != WINDOW_DAYS:
                prior = []

            if prior:
                c = [close[k] for k in prior]
                pc = [pre_close[k] for k in prior]
                complete = np.isfinite(c[0]) & np.isfinite(c[1]) & np.isfinite(c[2])

                pos_max = np.full(len(codes), -1, dtype=np.int64)
                for pos, k in enumerate(prior):
                    p, q = _rate_parts(codes, st_5pct_mask(all_days[k]))
                    limit = _limit_price(pc[pos], p, q)
                    hit = np.isfinite(limit) & np.isfinite(c[pos]) & (c[pos] >= limit - 1e-6)
                    pos_max = np.where(hit, pos, pos_max)

                stacked_close = np.vstack(c)
                stacked_high = np.vstack([high[k] for k in prior])
                # np.fmax 忽略 NaN，且全 NaN 时返回 NaN 而不发 RuntimeWarning
                window_max_high = np.fmax.reduce(stacked_high, axis=0)
                picked = np.take_along_axis(
                    stacked_close, np.clip(pos_max, 0, WINDOW_DAYS - 1)[None, :], axis=0
                )[0]
                limit_close = np.where(pos_max >= 0, picked, np.nan)

                hit_any = pos_max >= 0
                f2_has = np.where(complete, hit_any.astype("float64"), np.nan)
                f2_days_ago = np.where(
                    complete & hit_any,
                    (WINDOW_DAYS - pos_max).astype("float64"),
                    np.nan,
                )
                with np.errstate(divide="ignore", invalid="ignore"):
                    ratio = limit_close / window_max_high
                f2_limit_pos = np.where(
                    complete & hit_any & np.isfinite(window_max_high) & (window_max_high > 0),
                    ratio,
                    np.nan,
                )
            else:
                nan = np.full(len(codes), np.nan)
                f2_has = f2_days_ago = f2_limit_pos = nan

            frames.append(
                pd.DataFrame(
                    {
                        "date": stamp,
                        "symbol": codes,
                        "f2_limit_pos": f2_limit_pos,
                        "f2_has_limit_3d": f2_has,
                        "f2_limit_days_ago": f2_days_ago,
                    }
                )
            )

        if not frames:
            return pd.DataFrame(
                columns=["date", "symbol", "f2_limit_pos", "f2_has_limit_3d",
                         "f2_limit_days_ago"]
            )
        return pd.concat(frames, ignore_index=True)
