"""Downloader for Tushare ``kpl_concept_cons`` (开盘啦题材成分)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class KplConceptConsDownloader(BaseDownloader):
    api_name = "kpl_concept_cons"
    doc_id = 351
    max_rows = 3000
    actual_start = None
    rpm_limit = None
    daily_limit = 5000
    fields = "ts_code,name,con_name,con_code,trade_date,desc,hot_num"
    unique_key = ["trade_date", "ts_code", "con_code"]
    _string_columns = ["ts_code", "name", "con_name", "con_code", "trade_date", "desc"]
    _numeric_columns = ["hot_num"]
    _integer_columns = ["hot_num"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        con_codes: Iterable[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.con_codes = self._clean(con_codes, sort=True)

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
            if self.ts_codes:
                for ts_code in self.ts_codes:
                    if self.con_codes:
                        for con_code in self.con_codes:
                            yield {**base, "ts_code": ts_code, "con_code": con_code}
                    else:
                        yield {**base, "ts_code": ts_code}
            elif self.con_codes:
                for con_code in self.con_codes:
                    yield {**base, "con_code": con_code}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        # A request containing both dimensions is already at the finest
        # granularity available to this downloader.
        if params.get("ts_code") and params.get("con_code"):
            return []
        if params.get("ts_code") and self.con_codes:
            return [{**params, "con_code": code} for code in self.con_codes]
        if params.get("con_code") and self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self.con_codes:
            return [{**params, "con_code": code} for code in self.con_codes]
        return []

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover the next safe key from the capped response itself.

        Tushare has no offset/page parameter for this API.  When a broad
        request is capped at 3000 rows, its documented ``ts_code`` (concept
        code) values provide a finite set of follow-up requests.  If one
        concept is still capped, the constituent ``con_code`` values in that
        response provide the second and final split dimension.
        """

        children = self.split_request(params, response_rows)
        if children:
            return children
        if response_rows < self.max_rows:
            return []
        try:
            positions = {name: columns.index(name) for name in ("ts_code", "con_code")}
        except ValueError:
            return []

        def values(name: str) -> list[str]:
            position = positions[name]
            found = {
                str(row[position]).strip()
                for row in rows
                if len(row) > position and row[position] not in (None, "")
            }
            return sorted(value for value in found if value and value.lower() != "nan")

        if not params.get("ts_code"):
            return [{**params, "ts_code": code} for code in values("ts_code")]
        if not params.get("con_code"):
            return [{**params, "con_code": code} for code in values("con_code")]
        return []

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        # Older responses/examples used ``ts_name`` for the constituent name;
        # preserve it under the documented current field ``con_name``.
        if "con_name" not in frame.columns and "ts_name" in frame.columns:
            frame = frame.copy()
            frame["con_name"] = frame["ts_name"]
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
