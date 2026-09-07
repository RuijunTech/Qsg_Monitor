"""Downloader for Tushare ths_hot (THS热榜)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class ThsHotDownloader(BaseDownloader):
    api_name = "ths_hot"
    doc_id = 320
    max_rows = 2000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = "trade_date,data_type,ts_code,ts_name,rank,pct_change,current_price,concept,rank_reason,hot,rank_time"
    unique_key = ["trade_date", "rank_time", "data_type", "ts_code", "market", "is_new"]
    DEFAULT_MARKETS = ("热股", "ETF", "可转债", "行业板块", "概念板块", "期货", "港股", "热基", "美股")
    DEFAULT_IS_NEW = ("Y", "N")
    _string_columns = ["trade_date", "data_type", "ts_code", "ts_name", "concept", "rank_reason", "rank_time"]
    _numeric_columns = ["rank", "pct_change", "current_price", "hot"]
    _integer_columns = ["rank"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, markets: Iterable[str] | None = None, is_new: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.markets = self._clean(markets) or list(self.DEFAULT_MARKETS)
        self.is_new = self._clean(is_new) or list(self.DEFAULT_IS_NEW)

    @staticmethod
    def _clean(values: Iterable[str] | None, sort: bool = False) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        out = list(dict.fromkeys(str(x).strip() for x in values if str(x).strip()))
        return sorted(out) if sort else out

    def iter_dates(self, start_date: str, end_date: str):
        path = self.state_root / "trade_dates.json"
        if path.exists():
            values = json.loads(path.read_text(encoding="utf-8"))
            yield from (x for x in values if start_date <= x <= end_date)
            return
        yield from super().iter_dates(start_date, end_date)

    def iter_requests(self, start_date: str, end_date: str):
        current, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        while current <= end:
            for market in self.markets:
                for newest in self.is_new:
                    base = {"trade_date": current.strftime("%Y%m%d"), "market": market, "is_new": newest}
                    if self.ts_codes:
                        for code in self.ts_codes:
                            yield {**base, "ts_code": code}
                    else:
                        yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        return [{**params, "ts_code": code} for code in self.ts_codes]

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover stock/asset codes from a capped hot-list response."""

        children = self.split_request(params, response_rows)
        if children:
            return children
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        try:
            position = columns.index("ts_code")
        except ValueError:
            return []
        found = sorted(
            {
                str(row[position]).strip()
                for row in rows
                if len(row) > position and row[position] not in (None, "")
            }
        )
        return [
            {**params, "ts_code": code}
            for code in found
            if code and code.lower() != "nan"
        ]

    def augment(self, frame: pd.DataFrame, params: dict) -> pd.DataFrame:
        frame = frame.copy()
        frame["market"] = params.get("market", pd.NA)
        frame["is_new"] = params.get("is_new", pd.NA)
        frame["market"] = frame["market"].astype("string")
        frame["is_new"] = frame["is_new"].astype("string")
        return frame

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
        for column in self._integer_columns:
            frame[column] = frame[column].astype("Int64")
        return frame
