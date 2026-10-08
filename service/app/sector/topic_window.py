"""题材窗口：近 N 天开盘啦题材去重，维护成分股集合与倒排索引。

Usage::

    from app.sector.topic_window import TopicWindow
    from app.sector.tushare_client import TushareClient

    with TushareClient(token) as client:
        tw = TopicWindow.build(client, today="20260910", window_days=3)
        members = tw.get_members("000025.KP")
        topics  = tw.get_topics_for_stock("000001.SZ")
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tushare_client import TushareClient


#: kpl_concept_cons 单次请求上限（Tushare 硬限制 3000，传更大的 limit 也无效）
KPL_PAGE_SIZE = 3000

#: 翻页安全上限（防上游异常一直返回满页导致死循环）
KPL_MAX_PAGES = 200


@dataclass
class TopicWindow:
    """题材窗口快照。

    Attributes:
        topics: ts_code → {name, members(set[str]), member_meta, active}
        stock_topics: con_code → [ts_code, ...]（倒排索引，已排序）
    """

    topics: dict[str, dict] = field(default_factory=dict)
    stock_topics: dict[str, list[str]] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        client: "TushareClient",
        today: str,
        window_days: int = 3,
    ) -> "TopicWindow":
        """拉取近 window_days 个交易日的题材数据，去重后构建窗口。

        ``get_trade_dates`` 返回降序列表，fetch 按该顺序调用。active 以
        「窗口内最近一个**真的有数据**的交易日」为准：当日 ``kpl_concept_cons``
        要 18:30 后才发布（节假日/非交易日同理无数据），直接用 ``today`` 会让
        全部题材 active=False，题材列与题材指数随之全空。
        单日按 ``limit/offset`` 翻页取全（见 `_fetch_kpl_day`）；
        成分股跨日取并集，题材元数据以最近一次出现为准。
        """
        tw = cls()
        dates: list[str] = client.get_trade_dates(
            start="20260101", end=today, n=window_days
        )
        today_topics: set[str] = set()
        active_date: str | None = None

        for date in dates:  # 降序：最新日期优先
            rows = _fetch_kpl_day(client, date)
            if active_date is None and rows:
                active_date = date  # 首个非空交易日即活跃判定日
            _process_rows(tw.topics, rows, date, active_date or today, today_topics)

        tw.stock_topics = _build_inverted_index(tw.topics)
        return tw

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def get_members(self, ts_code: str) -> list[str]:
        """返回题材成分股列表（已排序）。未知题材返回空列表。"""
        meta = self.topics.get(ts_code)
        return sorted(meta["members"]) if meta else []

    def get_topics_for_stock(self, con_code: str) -> list[str]:
        """返回股票所属的题材 ts_code 列表（已排序）。未知股票返回空列表。"""
        return self.stock_topics.get(con_code, [])

    def active_topics(self) -> list[str]:
        """返回活跃题材的 ts_code 列表（已排序；活跃日见 ``build()``）。"""
        return sorted(ts for ts, m in self.topics.items() if m["active"])


# ------------------------------------------------------------------
# 私有辅助函数（保持每个函数 <50 行）
# ------------------------------------------------------------------


def _fetch_kpl_day(client: "TushareClient", date: str) -> list[dict]:
    """分页拉取单个交易日的全部 ``kpl_concept_cons`` 行。

    单次请求上限 :data:`KPL_PAGE_SIZE` 行；用 ``limit/offset`` 逐页取全，
    否则每天只能拿到前 3000 行（约 56/250 个概念），后续概念被静默丢弃。
    """
    rows: list[dict] = []
    for page in range(KPL_MAX_PAGES):
        chunk: list[dict] = client.fetch(
            "kpl_concept_cons",
            {"trade_date": date, "limit": KPL_PAGE_SIZE, "offset": page * KPL_PAGE_SIZE},
            "ts_code,name,con_code,hot_num,desc",
        )
        rows.extend(chunk)
        if len(chunk) < KPL_PAGE_SIZE:
            break
    return rows


def _process_rows(
    topics: dict[str, dict],
    rows: list[dict],
    date: str,
    active_date: str,
    today_topics: set[str],
) -> None:
    """将单日 rows 合并进 topics，并记录 active_date 当天的题材。"""
    for r in rows:
        ts = r["ts_code"]
        con = r["con_code"]

        if ts not in topics:
            topics[ts] = {
                "name":        r["name"],
                "members":     set(),
                "member_meta": {},
                "active":      False,
            }

        topics[ts]["members"].add(con)

        # member_meta 以最新日期为准（降序遍历，第一次写入即最新）
        if con not in topics[ts]["member_meta"]:
            topics[ts]["member_meta"][con] = {
                "hot_num": r.get("hot_num") or 0,
                "desc":    r.get("desc") or "",
            }

        if date == active_date:
            today_topics.add(ts)

    # 标记活跃状态（处理活跃日数据时刷新）
    if date == active_date:
        for ts in today_topics:
            if ts in topics:
                topics[ts]["active"] = True


def _build_inverted_index(topics: dict[str, dict]) -> dict[str, list[str]]:
    """从 topics 构建 con_code → [ts_code, ...] 倒排索引（已排序）。"""
    inv: dict[str, set[str]] = defaultdict(set)
    for ts, meta in topics.items():
        for con in meta["members"]:
            inv[con].add(ts)
    return {k: sorted(v) for k, v in inv.items()}
