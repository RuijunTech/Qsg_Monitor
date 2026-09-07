"""Downloader for Tushare tdx_index (通达信板块信息)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class TdxIndexDownloader(BaseDownloader):
    api_name = "tdx_index"
    doc_id = 376
    schema_version = "v2-interval-catalog"
    max_rows = 1000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = "ts_code,trade_date,name,idx_type,idx_count,total_share,float_share,total_mv,float_mv"
    # Store one row per board validity interval instead of one row per date.
    unique_key = ["ts_code", "idx_type"]
    interval_static_columns = ["ts_code", "name", "idx_type"]
    _string_columns = ["ts_code", "trade_date", "name", "idx_type"]
    _numeric_columns = ["idx_count", "total_share", "float_share", "total_mv", "float_mv"]
    _integer_columns = ["idx_count"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, idx_types: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.idx_types = self._clean(idx_types)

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
            for idx_type in self.idx_types or [None]:
                scoped = {**base, **({"idx_type": idx_type} if idx_type else {})}
                if self.ts_codes:
                    for code in self.ts_codes:
                        yield {**scoped, "ts_code": code}
                else:
                    yield scoped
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
        """Discover board codes from a capped date/category response."""

        children = self.split_request(params, response_rows)
        if children:
            return children
        if response_rows < self.max_rows:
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
            if code and code.lower() != "nan" and not params.get("ts_code")
        ]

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
