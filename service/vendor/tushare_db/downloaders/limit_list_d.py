"""Downloader for Tushare ``limit_list_d`` (涨跌停和炸板数据)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class LimitListDDownloader(BaseDownloader):
    """Download the daily limit-up, limit-down, and failed-limit lists."""

    api_name = "limit_list_d"
    doc_id = 298
    max_rows = 2500
    actual_start = "2020-01-01"
    # Conservative quota for the lowest documented permission tier.
    rpm_limit = 200
    daily_limit = 10000
    fields = (
        "trade_date,ts_code,industry,name,close,pct_chg,amount,limit_amount,"
        "float_mv,total_mv,turnover_ratio,fd_amount,first_time,last_time,"
        "open_times,up_stat,limit_times,limit"
    )
    unique_key = ["trade_date", "ts_code", "limit"]

    # Documented values used both for the default request loop and safe
    # overflow splitting of a broad request (SH=上交所, SZ=深交所,
    # BJ=北交所).
    DEFAULT_LIMIT_TYPES = ("U", "D", "Z")
    DEFAULT_EXCHANGES = ("SH", "SZ", "BJ")

    _string_columns = (
        "trade_date",
        "ts_code",
        "industry",
        "name",
        "first_time",
        "last_time",
        "up_stat",
        "limit",
    )
    _numeric_columns = (
        "close",
        "pct_chg",
        "amount",
        "limit_amount",
        "float_mv",
        "total_mv",
        "turnover_ratio",
        "fd_amount",
        "open_times",
        "limit_times",
    )
    _integer_columns = ("open_times", "limit_times")

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        limit_types: Iterable[str] | None = None,
        exchanges: Iterable[str] | None = None,
        exchange: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean_values(ts_codes, sort=True)
        self.limit_types = self._clean_values(limit_types) or list(self.DEFAULT_LIMIT_TYPES)
        # ``exchange`` is accepted as a convenience alias for the singular
        # API parameter; ``exchanges`` is useful for repeatable CLI filters.
        if exchanges is None and exchange is not None:
            exchanges = [exchange]
        self.exchanges = self._clean_values(exchanges)

    @staticmethod
    def _clean_values(values: Iterable[str] | None, *, sort: bool = False) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            cleaned = str(value).strip()
            if cleaned and cleaned not in seen:
                result.append(cleaned)
                seen.add(cleaned)
        if sort:
            result.sort()
        return result

    def iter_dates(self, start_date: str, end_date: str):
        calendar_path = self.state_root / "trade_dates.json"
        if calendar_path.exists():
            with calendar_path.open("r", encoding="utf-8") as handle:
                values = json.load(handle)
            for value in values:
                if start_date <= value <= end_date:
                    yield value
            return
        yield from super().iter_dates(start_date, end_date)

    def iter_requests(self, start_date: str, end_date: str):
        current = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        while current <= end:
            trade_date = current.strftime("%Y%m%d")
            for limit_type in self.limit_types:
                base = {"trade_date": trade_date, "limit_type": limit_type}
                if self.ts_codes:
                    for ts_code in self.ts_codes:
                        if self.exchanges:
                            for exchange in self.exchanges:
                                yield {**base, "ts_code": ts_code, "exchange": exchange}
                        else:
                            yield {**base, "ts_code": ts_code}
                elif self.exchanges:
                    for exchange in self.exchanges:
                        yield {**base, "exchange": exchange}
                else:
                    yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        # Once narrowed to a stock there is no documented pagination
        # dimension left; fail explicitly rather than accepting truncation.
        if params.get("ts_code"):
            return []
        if params.get("exchange"):
            return [
                {**params, "ts_code": code}
                for code in self.ts_codes
            ] if self.ts_codes else []

        exchanges = self.exchanges or list(self.DEFAULT_EXCHANGES)
        return [{**params, "exchange": exchange} for exchange in exchanges]

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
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
