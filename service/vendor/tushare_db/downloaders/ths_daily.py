"""Downloader for Tushare ``ths_daily`` (同花顺概念板块行情)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class ThsDailyDownloader(BaseDownloader):
    """Download THS concept/sector index行情 one trade date at a time.

    The API is queried with its documented ``start_date``/``end_date``
    parameters. Keeping those dates equal for each request lets the common
    downloader commit one idempotent SQLite batch per trading day, while an
    optional ``ts_code`` list provides the safe overflow split dimension.
    """

    api_name = "ths_daily"
    doc_id = 260
    max_rows = 3000
    # The public documentation does not state a fixed historical start date.
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = (
        "ts_code,trade_date,close,open,high,low,pre_close,avg_price,change,"
        "pct_change,vol,turnover_rate,total_mv,float_mv"
    )
    unique_key = ["trade_date", "ts_code"]

    _string_columns = ["ts_code", "trade_date"]
    _numeric_columns = [
        "close",
        "open",
        "high",
        "low",
        "pre_close",
        "avg_price",
        "change",
        "pct_change",
        "vol",
        "turnover_rate",
        "total_mv",
        "float_mv",
    ]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(ts_codes, str):
            ts_codes = [ts_codes]
        self.ts_codes = (
            sorted({str(code).strip() for code in ts_codes if str(code).strip()})
            if ts_codes
            else []
        )

    def iter_dates(self, start_date: str, end_date: str):
        """Yield available trading dates, using a cached calendar when present."""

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
        """Generate one API request per calendar date in the range."""

        current = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        while current <= end:
            day = current.strftime("%Y%m%d")
            base = {"start_date": day, "end_date": day}
            if self.ts_codes:
                for ts_code in self.ts_codes:
                    yield {**base, "ts_code": ts_code}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        # Once a sector index is selected there is no documented second
        # dimension to page by; fail explicitly instead of accepting a
        # silently truncated response.
        if params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        return []

    def date_from_params(self, params: dict) -> str | None:
        """Use the request's start date for the raw trade-date partition."""

        value = (
            params.get("trade_date")
            or params.get("start_date")
            or params.get("end_date")
        )
        if value is None:
            return None
        value = str(value)
        if len(value) == 8 and value.isdigit():
            return f"{value[:4]}-{value[4:6]}-{value[6:]}"
        return value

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
        return frame
