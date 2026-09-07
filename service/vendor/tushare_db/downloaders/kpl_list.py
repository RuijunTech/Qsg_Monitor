"""Downloader for Tushare ``kpl_list`` (开盘啦榜单数据)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class KplListDownloader(BaseDownloader):
    api_name = "kpl_list"
    doc_id = 347
    max_rows = 8000
    actual_start = None
    rpm_limit = 200
    daily_limit = 10000
    fields = (
        "ts_code,name,trade_date,lu_time,ld_time,open_time,last_time,lu_desc,"
        "tag,theme,net_change,bid_amount,status,bid_change,bid_turnover,"
        "lu_bid_vol,pct_chg,bid_pct_chg,rt_pct_chg,limit_order,amount,"
        "turnover_rate,free_float,lu_limit_order"
    )
    unique_key = ["trade_date", "ts_code", "tag"]

    DEFAULT_TAGS = ("涨停",)
    _string_columns = [
        "ts_code",
        "name",
        "trade_date",
        "lu_time",
        "ld_time",
        "open_time",
        "last_time",
        "lu_desc",
        "tag",
        "theme",
        "status",
    ]
    _numeric_columns = [
        "net_change",
        "bid_amount",
        "bid_change",
        "bid_turnover",
        "lu_bid_vol",
        "pct_chg",
        "bid_pct_chg",
        "rt_pct_chg",
        "limit_order",
        "amount",
        "turnover_rate",
        "free_float",
        "lu_limit_order",
    ]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        tags: Iterable[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.tags = self._clean(tags) or list(self.DEFAULT_TAGS)

    @staticmethod
    def _clean(values: Iterable[str] | None, sort: bool = False) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        result = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
        return sorted(result) if sort else result

    def iter_dates(self, start_date: str, end_date: str):
        calendar_path = self.state_root / "trade_dates.json"
        if calendar_path.exists():
            values = json.loads(calendar_path.read_text(encoding="utf-8"))
            yield from (value for value in values if start_date <= value <= end_date)
            return
        yield from super().iter_dates(start_date, end_date)

    def iter_requests(self, start_date: str, end_date: str):
        current, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        while current <= end:
            base = {"trade_date": current.strftime("%Y%m%d")}
            for tag in self.tags:
                scoped = {**base, "tag": tag}
                if self.ts_codes:
                    for ts_code in self.ts_codes:
                        yield {**scoped, "ts_code": ts_code}
                else:
                    yield scoped
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        return [{**params, "ts_code": ts_code} for ts_code in self.ts_codes]

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = self.fields.split(",")
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in self._string_columns:
            frame[column] = frame[column].astype("string")
        for column in self._numeric_columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame
