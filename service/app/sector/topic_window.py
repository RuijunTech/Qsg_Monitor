"""题材窗口：近 N 天开盘啦题材去重，维护成分股集合与倒排索引。

Usage::

    from app.sector.topic_window import TopicWindow
    from app.sector.tushare_client import TushareClient

    with TushareClient(token) as client:
        tw = TopicWindow.build(client, today="20260910", window_days=10)
        members = tw.get_members("000025.KP")
        topics  = tw.get_topics_for_stock("000001.SZ")
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tushare_client import TushareClient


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
        window_days: int = 10,
    ) -> "TopicWindow":
        """拉取近 window_days 个交易日的题材数据，去重后构建窗口。

        ``get_trade_dates`` 返回降序列表，fetch 按该顺序调用，
        today（列表第一项）的数据用于设置 active 标志。
        成分股跨日取并集，题材元数据以最近一次出现为准。
        """
        tw = cls()
        dates: list[str] = client.get_trade_dates(
            start="20260101", end=today, n=window_days
        )
        today_topics: set[str] = set()

        for date in dates:  # 降序：最新日期优先
            rows: list[dict] = client.fetch(
                "kpl_concept_cons",
                {"trade_date": date},
                "ts_code,name,con_code,hot_num,desc",
            )
            _process_rows(tw.topics, rows, date, today, today_topics)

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
        """返回当日活跃题材的 ts_code 列表（已排序）。"""
        return sorted(ts for ts, m in self.topics.items() if m["active"])


# ------------------------------------------------------------------
# 私有辅助函数（保持每个函数 <50 行）
# ------------------------------------------------------------------


def _process_rows(
    topics: dict[str, dict],
    rows: list[dict],
    date: str,
    today: str,
    today_topics: set[str],
) -> None:
    """将单日 rows 合并进 topics，并记录 today_topics。"""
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

        if date == today:
            today_topics.add(ts)

    # 标记活跃状态（每次处理今日数据后刷新）
    if date == today:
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
