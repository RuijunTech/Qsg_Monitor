"""Downloader for Tushare dc_hot (DC热榜)."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class DcHotDownloader(BaseDownloader):
    api_name = "dc_hot"
    doc_id = 321
    max_rows = 2000
    actual_start = None
    # Keep a modest serial delay: fast enough for a year backfill while
    # staying below Tushare's rolling request window.
    sleep_seconds = 0.2
    rpm_limit = None
    daily_limit = None
    fields = "trade_date,data_type,ts_code,ts_name,rank,pct_change,current_price,rank_time"
    unique_key = ["trade_date", "rank_time", "data_type", "ts_code", "market", "hot_type", "is_new"]
    DEFAULT_MARKETS = ("A股市场", "ETF基金", "港股市场", "美股市场")
    DEFAULT_HOT_TYPES = ("人气榜", "飙升榜")
    # Y is the documented default (22:30 snapshot). N returns every intraday
    # and after-close snapshot and can be roughly 20x larger; request it
    # explicitly with ``--is-new N`` when that full history is required.
    DEFAULT_IS_NEW = ("Y",)
    _string_columns = ["trade_date", "data_type", "ts_code", "ts_name", "rank_time"]
    _numeric_columns = ["rank", "pct_change", "current_price"]
    _integer_columns = ["rank"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, markets: Iterable[str] | None = None, hot_types: Iterable[str] | None = None, is_new: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.markets = self._clean(markets) or list(self.DEFAULT_MARKETS)
        self.hot_types = self._clean(hot_types) or list(self.DEFAULT_HOT_TYPES)
        self.is_new = self._clean(is_new) or list(self.DEFAULT_IS_NEW)
        # A state entry for Y must not make a later N (intraday) run appear
        # complete.  Include all request dimensions in the state/schema scope.
        scope = json.dumps(
            {
                "markets": self.markets,
                "hot_types": self.hot_types,
                "is_new": self.is_new,
                "ts_codes": self.ts_codes,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self.schema_version = "v2-" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]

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
                for hot_type in self.hot_types:
                    for newest in self.is_new:
                        base = {"trade_date": current.strftime("%Y%m%d"), "market": market, "hot_type": hot_type, "is_new": newest}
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
        """Discover stock codes from a capped hot-list response."""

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
        frame["hot_type"] = params.get("hot_type", pd.NA)
        frame["is_new"] = params.get("is_new", pd.NA)
        frame["market"] = frame["market"].astype("string")
        frame["hot_type"] = frame["hot_type"].astype("string")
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
