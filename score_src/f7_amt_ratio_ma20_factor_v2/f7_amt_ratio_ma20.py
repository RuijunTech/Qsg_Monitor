"""F7 9:25 集合竞价成交额 / 前 20 个已完成交易日均值（1 个字段，日频）。

对应 `composite_factor.json` 的表达式::

    (amount / Mean(Ref(amount, 1), 20))

即 ``amount[T] / mean(amount[T-1] .. amount[T-20])``。`amount` 是**已登记因子
`amount_0925` 的保存日频值**（9:25 集合竞价成交额，元），本文件只做读取 + 均线，
**不使用逐笔数据重算**。

为什么单列一个实现：平台侧只登记了 composite spec（`code_content: null`），
本地装配 84 列时需要可执行版本。

缺日口径（2026-11-24 修订）：**窗口内缺日不插值**；历史不足 20 天时按**实际可得天数**
求均值（`min_periods=1`），使 f7 在数据刚接入/缺日时仍可用。仍"不含当日"
（先 rolling 再 shift(1)）。分子/分母都取不到才为 NaN。
`amount_0925_last30.csv` 是滚动 30 天快照，若某天未更新，用它的那 20 天窗口
自然为 NaN。

输入文件：`QSG_AMOUNT_0925_PATH`，默认 `<repo>/data/amount_0925_last30.csv`，
列 ``date,symbol,code,amount``（`date` 兼容 ``2026-11-20`` 与 ``20261120``，
`symbol` 为 qlib 码 ``SH600000``）。

注意：本因子**不需要**日频 OHLC，只用 `data_loader` 的交易日历对齐窗口 ——
csv 里缺失的交易日必须显式 reindex 成 NaN，否则 `rolling(20)` 会跨过缺口、
把 21 个自然交易日当成 20 个交易日。
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd

LOOKBACK_DAYS = 20
AMOUNT_PATH_ENV = "QSG_AMOUNT_0925_PATH"
DEFAULT_AMOUNT_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "amount_0925_last30.csv"
)


def amount_0925_path() -> Path:
    raw = os.getenv(AMOUNT_PATH_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_AMOUNT_PATH


class Factor:
    """F7 单字段。用法与其它因子包一致：``Factor(dl).compute(...)``。"""

    def __init__(self, data_loader, path: str | Path | None = None) -> None:
        self.dl = data_loader
        self.path = Path(path) if path is not None else amount_0925_path()

    def _load_amount(self) -> pd.DataFrame:
        if not self.path.is_file():
            raise FileNotFoundError(
                f"amount_0925 数据不存在：{self.path}"
                f"（env {AMOUNT_PATH_ENV} 可覆盖）"
            )
        frame = pd.read_csv(self.path, dtype={"date": str, "symbol": str})
        missing = {"date", "symbol", "amount"} - set(frame.columns)
        if missing:
            raise ValueError(f"{self.path} 缺少列：{sorted(missing)}")
        frame = frame.assign(
            date=frame["date"].astype(str).str.replace("-", "", regex=False)
        )
        wide = frame.pivot_table(
            index="date", columns="symbol", values="amount", aggfunc="last"
        )
        wide.index = pd.to_datetime(
            pd.Index(wide.index.astype(str)), format="%Y%m%d", errors="coerce"
        )
        return wide.sort_index()

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        if not days:
            return pd.DataFrame(columns=["date", "symbol", "value"])

        amount = self._load_amount()
        hist_start = (
            pd.Timestamp(start_date) - pd.Timedelta(days=LOOKBACK_DAYS * 3)
        ).strftime("%Y%m%d")
        calendar = self.dl.get_trade_calendar(hist_start, end_date)
        # 按交易日历对齐：csv 缺的交易日显式变成 NaN 行，rolling 才会正确作废窗口
        index = pd.DatetimeIndex([pd.Timestamp(d) for d in calendar])
        aligned = amount.reindex(index=index, columns=list(universe))

        # 截面缩尾：单日 9:25 竞价额可能是均值的几百倍（一字板/大单），
        # 实测 max=251、p99≈6 → 按当日实际分布的 p99 封顶，避免极端值主导模型。
        # mean(T-1 .. T-20)：先 20 日滚动均值再整体后移 1 日。
        # `min_periods=1`：历史不足 20 个交易日时（数据刚接入/缺日），
        # **分母也用实际可得的天数**（如 19 天），不再整列作废成 NaN。
        # 注意仍是「不含当日」：先 rolling 再 shift(1)，当日 amount 只作分子。
        base = aligned.rolling(LOOKBACK_DAYS, min_periods=1).mean().shift(1)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = aligned / base
        ratio = ratio.where(base > 0.0)
        # 逐列（按 date 轴）取当日 p99 作上界做缩尾；有效值太少（<20 个）时跳过
        frame = ratio.dropna(how="all")
        if len(frame.index):
            frame = frame.where(frame.notna(), np.nan)
        for ts in ratio.index:
            row = ratio.loc[ts]
            valid = row[np.isfinite(row)]
            if valid.size >= 20:
                cap = float(valid.quantile(0.99))
                ratio.loc[ts] = row.clip(upper=cap)

        wanted = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
        # pandas 3.x：stack() 默认保留 NaN 行（不再有 dropna 参数）
        values = ratio.reindex(index=wanted).stack()
        values.index.names = ["date", "symbol"]
        return values.reset_index(name="value")
