"""Downloader for Tushare dc_index (DC概念/行业/地域板块分类)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class DcIndexDownloader(BaseDownloader):
    """Download DC sector indexes for each date and required index type."""

    api_name = "dc_index"
    doc_id = 362
    schema_version = "v2-interval-catalog"
    max_rows = 5000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = (
        "ts_code,trade_date,name,leading,leading_code,pct_change,leading_pct,"
        "total_mv,turnover_rate,up_num,down_num,idx_type,level"
    )
    # A catalogue row represents a board/type validity interval rather than a
    # daily snapshot.  Daily measures returned by the endpoint are retained
    # in raw responses but are not repeated in the compact catalogue.
    unique_key = ["ts_code", "idx_type"]
    interval_static_columns = ["ts_code", "name", "idx_type"]

    DEFAULT_IDX_TYPES = ("行业板块", "概念板块", "地域板块")
    _string_columns = [
        "ts_code",
        "trade_date",
        "name",
        "leading",
        "leading_code",
        "idx_type",
        "level",
    ]
    _numeric_columns = [
        "pct_change",
        "leading_pct",
        "total_mv",
        "turnover_rate",
        "up_num",
        "down_num",
    ]
    _integer_columns = ["up_num", "down_num"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        idx_types: Iterable[str] | None = None,
        names: Iterable[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean_values(ts_codes, sort=True)
        self.idx_types = self._clean_values(idx_types) or list(self.DEFAULT_IDX_TYPES)
        self.names = self._clean_values(names)

    @staticmethod
    def _clean_values(values: Iterable[str] | None, sort: bool = False) -> list[str]:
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
        return sorted(result) if sort else result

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
            for idx_type in self.idx_types:
                base = {"trade_date": trade_date, "idx_type": idx_type}
                if self.ts_codes:
                    for ts_code in self.ts_codes:
                        if self.names:
                            for name in self.names:
                                yield {**base, "ts_code": ts_code, "name": name}
                        else:
                            yield {**base, "ts_code": ts_code}
                elif self.names:
                    for name in self.names:
                        yield {**base, "name": name}
                else:
                    yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        if params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self.names:
            return [{**params, "name": name} for name in self.names]
        # ``name`` is documented but is not a finite, known universe, so do
        # not invent pagination when no code/name list was supplied.
        return []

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
