"""Downloader for Tushare top_inst (龙虎榜机构明细)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class TopInstDownloader(BaseDownloader):
    """Download institution-level 龙虎榜 rows one trade date at a time."""

    api_name = "top_inst"
    doc_id = 107
    max_rows = 10000
    # The doc page does not declare a separate historical start date.
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = (
        "trade_date,ts_code,exalter,side,buy,buy_rate,sell,sell_rate,"
        "net_buy,reason"
    )
    unique_key = ["trade_date", "ts_code", "exalter", "side", "reason"]

    _numeric_columns = ["buy", "buy_rate", "sell", "sell_rate", "net_buy"]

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
            if self.ts_codes:
                for ts_code in self.ts_codes:
                    yield {"trade_date": trade_date, "ts_code": ts_code}
            else:
                yield {"trade_date": trade_date}
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        if params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        return []

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in ("trade_date", "ts_code", "exalter", "side", "reason"):
            frame[column] = frame[column].astype("string")
        for column in self._numeric_columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame
