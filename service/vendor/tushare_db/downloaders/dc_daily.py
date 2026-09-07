"""Downloader for Tushare dc_daily (DC板块日行情)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class DcDailyDownloader(BaseDownloader):
    api_name = "dc_daily"
    doc_id = 382
    max_rows = 2000
    actual_start = "2020-01-01"
    rpm_limit = None
    daily_limit = None
    fields = "ts_code,trade_date,close,open,high,low,change,pct_change,vol,amount,swing,turnover_rate,category"
    unique_key = ["trade_date", "ts_code"]
    DEFAULT_IDX_TYPES = ("概念板块", "行业板块", "地域板块")
    _string_columns = ["ts_code", "trade_date", "category"]
    _numeric_columns = ["close", "open", "high", "low", "change", "pct_change", "vol", "amount", "swing", "turnover_rate"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        idx_types: Iterable[str] | None = None,
        names: Iterable[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.idx_types = self._clean(idx_types)  # empty means the API default/all categories
        self.names = self._clean(names)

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
            base = {"trade_date": current.strftime("%Y%m%d")}
            types = self.idx_types or [None]
            for idx_type in types:
                scoped = {**base, **({"idx_type": idx_type} if idx_type else {})}
                for name in self.names or [None]:
                    named = {**scoped, **({"name": name} if name else {})}
                    if self.ts_codes:
                        for code in self.ts_codes:
                            yield {**named, "ts_code": code}
                    else:
                        yield named
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self.names:
            return [{**params, "name": name} for name in self.names]
        return []

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover sector codes/names when a category response is capped."""

        children = self.split_request(params, response_rows)
        if children:
            return children
        if response_rows < self.max_rows:
            return []
        try:
            code_position = columns.index("ts_code")
        except ValueError:
            return []
        found = sorted(
            {
                str(row[code_position]).strip()
                for row in rows
                if len(row) > code_position and row[code_position] not in (None, "")
            }
        )
        found = [code for code in found if code and code.lower() != "nan"]
        if params.get("ts_code"):
            return []
        return [{**params, "ts_code": code} for code in found]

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
