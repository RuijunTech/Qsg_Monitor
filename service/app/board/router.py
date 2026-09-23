from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ..auth.deps import get_current_user
from . import sources
from .capacity_mode import build_panels as build_capacity_mode_panels
from .consecutive_auction import build_panels as build_consecutive_auction_panels
from .consecutive_intraday import build_panels as build_consecutive_intraday_panels
from .first_board_auction import build_panels as build_auction_panels
from .first_board_intraday import build_panels as build_intraday_panels
from .panels import build_panels
from .tipping_mode import build_panels as build_tipping_mode_panels

router = APIRouter(prefix="/board", tags=["board"])


@router.get("/panels")
def panels(date: str | None = Query(default=None, pattern=r"^\d{8}$"), _user=Depends(get_current_user)) -> dict:
    return build_panels(date)


def _merge_panels(trade_date: str, payloads: list[dict]) -> dict:
    """把多份同构 `{date, groups}` 合并成一份（各 builder 只填自己那张表）。

    以第一份 payload 的分组/表顺序为准，按 `table.id` 取"有 rows 的那份"。
    响应不含 `market_time/session`（新端点不返回这两个字段）。
    """
    chosen: dict[str, dict] = {}
    for payload in payloads:
        for group in payload["groups"]:
            for table in group["tables"]:
                current = chosen.get(table["id"])
                if current is None or (table["rows"] and not current.get("rows")):
                    chosen[table["id"]] = table
    base = payloads[0]
    groups = [
        {**group, "tables": [chosen.get(table["id"], table) for table in group["tables"]]}
        for group in base["groups"]
    ]
    return {"date": trade_date, "groups": groups}


@router.get("/first-board-auction")
def first_board_auction(
    date: str | None = Query(default=None, pattern=r"^\d{8}$"), _user=Depends(get_current_user)
) -> dict:
    """策略表取数（首板/连板竞价·盘中 + 翘板 + 容量 六张表合并返回；只读各自快照表）。"""
    trade_date = date or sources.latest_trade_date()
    payloads = [
        build_auction_panels(trade_date),
        build_intraday_panels(trade_date),
        build_consecutive_auction_panels(trade_date),
        build_consecutive_intraday_panels(trade_date),
        build_tipping_mode_panels(trade_date),
        build_capacity_mode_panels(trade_date),
    ]
    return _merge_panels(trade_date, payloads)
