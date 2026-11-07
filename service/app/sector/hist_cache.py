"""盘前静态缓存：近5日日频行情 + 换手率 + 连板数据。

Provides:
    StockHist  — per-stock aggregated history dataclass
    HistCache  — dict-like container with classmethod .build()
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tushare_client import TushareClient


# ── StockHist ─────────────────────────────────────────────────────────────────


@dataclass
class StockHist:
    """近5日日频数据 + 派生快捷字段。

    pct_chg[0] = D-1（最近交易日），pct_chg[4] = D-5（最老）。
    """

    ts_code: str
    float_mv: float                  # 流通市值（万元，Tushare daily_basic.circ_mv），取最近有效值
    pct_chg: list[float]             # 近5日涨跌幅 %
    amount: list[float]              # 近5日成交金额（**千元**，Tushare daily.amount 原值）
    turnover_rate_f: list[float]     # 近5日流通换手率 %
    lu_days: int = 0                 # 昨日连板天数
    limit_type: str = ""             # 'U' / 'D' / 'Z' / ''
    prev_amount: float = 0.0         # 昨交易日成交额（**千元**，Tushare daily.amount 原值），按 limit_date 精确取
    float_share: float = 0.0         # 流通股本（万股），取最近有效值（供当日市值现算）

    # 派生快捷字段（__post_init__ 计算）
    pct_chg_1d: float = field(default=0.0, init=False)
    pct_chg_2d: float = field(default=0.0, init=False)
    pct_chg_3d: float = field(default=0.0, init=False)
    pct_chg_5d: float = field(default=0.0, init=False)
    amount_avg_5d: float = field(default=0.0, init=False)
    turnover_avg_5d: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.pct_chg_1d = self.pct_chg[0] if self.pct_chg else 0.0
        self.pct_chg_2d = self._cumulative(2)
        self.pct_chg_3d = self._cumulative(3)
        self.pct_chg_5d = self._cumulative(5)
        self.amount_avg_5d = _safe_avg(self.amount)
        self.turnover_avg_5d = _safe_avg(self.turnover_rate_f)

    def _cumulative(self, n: int) -> float:
        """近 n 日复利累计涨跌幅 %。

        Formula: ((1+r1/100) * (1+r2/100) * … - 1) * 100
        """
        cum = 1.0
        for p in self.pct_chg[:n]:
            cum *= 1.0 + p / 100.0
        return (cum - 1.0) * 100.0


# ── HistCache ─────────────────────────────────────────────────────────────────


@dataclass
class HistCache:
    """股票历史数据快照容器（盘前一次性构建，只读）。"""

    data: dict[str, StockHist] = field(default_factory=dict)

    # ── public API ────────────────────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        client: "TushareClient",
        trade_dates: list[str],
        limit_date: str,
    ) -> "HistCache":
        """从 Tushare 拉取近5日数据并构建缓存。

        Args:
            client:       已初始化的 TushareClient。
            trade_dates:  交易日列表（降序），至多取前5条。
            limit_date:   昨日日期（YYYYMMDD），用于拉 limit_list_d。

        Returns:
            HistCache 实例，包含全市场股票近5日快照。
        """
        dates = trade_dates[:5]
        daily_by_date = _fetch_daily(client, dates)
        basic_by_date = _fetch_basic(client, dates)
        limit_map = _fetch_limit(client, limit_date)
        cache = cls(data=_assemble(dates, daily_by_date, basic_by_date, limit_map, limit_date))
        # 流通市值/股本/昨成交额的来源已整体换新：清掉看板跨轮次缓存
        # （app/board/sources.py::_read_cached 缓存了 load_float_mv/shares/prev_amount）。
        try:
            from ..board.sources import invalidate_board_reads

            invalidate_board_reads()
        except Exception:  # noqa: BLE001 - 缓存失效失败不影响构建
            pass
        return cache

    def get(self, ts_code: str) -> StockHist | None:
        """按 ts_code 查询，不存在时返回 None。"""
        return self.data.get(ts_code)


# ── private helpers ───────────────────────────────────────────────────────────


def _fetch_daily(
    client: "TushareClient", dates: list[str]
) -> dict[str, dict[str, dict]]:
    """返回 {date: {ts_code: row}} 的 daily 数据。"""
    result: dict[str, dict[str, dict]] = {}
    for date in dates:
        rows = client.fetch(
            "daily",
            {"trade_date": date},
            "ts_code,trade_date,pct_chg,amount",
        )
        result[date] = {r["ts_code"]: r for r in rows}
    return result


def _fetch_basic(
    client: "TushareClient", dates: list[str]
) -> dict[str, dict[str, dict]]:
    """返回 {date: {ts_code: row}} 的 daily_basic 数据。"""
    result: dict[str, dict[str, dict]] = {}
    for date in dates:
        rows = client.fetch(
            "daily_basic",
            {"trade_date": date},
            "ts_code,trade_date,turnover_rate_f,circ_mv,float_share",
        )
        result[date] = {r["ts_code"]: r for r in rows}
    return result


def _fetch_limit(
    client: "TushareClient", limit_date: str
) -> dict[str, dict]:
    """返回 {ts_code: row} 的昨日涨停板数据；接口失败时返回空字典。"""
    try:
        rows = client.fetch(
            "limit_list_d",
            {"trade_date": limit_date},
            "ts_code,limit_times,limit",
        )
        return {r["ts_code"]: r for r in rows}
    except (RuntimeError, KeyError):
        return {}


def _assemble(
    dates: list[str],
    daily_by_date: dict[str, dict[str, dict]],
    basic_by_date: dict[str, dict[str, dict]],
    limit_map: dict[str, dict],
    limit_date: str,
) -> dict[str, StockHist]:
    """将各日数据合并为 {ts_code: StockHist}。"""
    all_codes: set[str] = set()
    for day_map in daily_by_date.values():
        all_codes.update(day_map.keys())

    prev_day = daily_by_date.get(limit_date, {})  # limit_date = 昨交易日（由调用方保证）
    result: dict[str, StockHist] = {}
    for ts in all_codes:
        pct_list, amt_list, turn_list, float_mv, float_share = _collect_series(
            ts, dates, daily_by_date, basic_by_date
        )
        lim = limit_map.get(ts, {})
        prev_row = prev_day.get(ts)
        # 注意：daily.amount 单位是**千元**（不是万元），元换算在 board/sources.py::load_prev_amount
        result[ts] = StockHist(
            ts_code=ts,
            float_mv=float_mv,
            float_share=float_share,
            pct_chg=pct_list,
            amount=amt_list,
            turnover_rate_f=turn_list,
            lu_days=int(lim.get("limit_times") or 0),
            limit_type=str(lim.get("limit") or ""),
            prev_amount=float((prev_row or {}).get("amount") or 0.0),
        )
    return result


def _collect_series(
    ts: str,
    dates: list[str],
    daily_by_date: dict[str, dict[str, dict]],
    basic_by_date: dict[str, dict[str, dict]],
) -> tuple[list[float], list[float], list[float], float, float]:
    """按 dates 顺序提取单只股票的时间序列，缺失日填 0。

    Returns:
        (pct_list, amt_list, turn_list, float_mv, float_share)
        ``amt_list`` 保留 Tushare ``daily.amount`` 原值（**千元**）；``float_mv`` 单位万元。
    """
    pct_list: list[float] = []
    amt_list: list[float] = []
    turn_list: list[float] = []
    float_mv = 0.0
    float_share = 0.0

    for date in dates:
        dr = daily_by_date.get(date, {}).get(ts)
        br = basic_by_date.get(date, {}).get(ts)
        pct_list.append(float(dr["pct_chg"] or 0.0) if dr else 0.0)
        amt_list.append(float(dr["amount"] or 0.0) if dr else 0.0)
        turn_list.append(float(br["turnover_rate_f"] or 0.0) if br else 0.0)
        if br and float_mv == 0.0:
            float_mv = float(br.get("circ_mv") or 0.0)
        if br and float_share == 0.0:
            float_share = float(br.get("float_share") or 0.0)

    return pct_list, amt_list, turn_list, float_mv, float_share


def _safe_avg(values: list[float]) -> float:
    """计算列表均值，空列表返回 0。"""
    return sum(values) / len(values) if values else 0.0
