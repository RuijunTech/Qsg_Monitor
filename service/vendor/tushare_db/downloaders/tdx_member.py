"""Downloader for Tushare tdx_member (通达信板块成分)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class TdxMemberDownloader(BaseDownloader):
    api_name = "tdx_member"
    doc_id = 377
    schema_version = "v2-interval-history"
    max_rows = 3000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = "ts_code,trade_date,con_code,con_name"
    unique_key = ["ts_code", "con_code"]
    interval_static_columns = ["ts_code", "con_code", "con_name"]
    _string_columns = ["ts_code", "trade_date", "con_code", "con_name"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, con_codes: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.con_codes = self._clean(con_codes, sort=True)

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
            if self.ts_codes:
                for code in self.ts_codes:
                    for con_code in self.con_codes or [None]:
                        yield {**base, "ts_code": code, **({"con_code": con_code} if con_code else {})}
            elif self.con_codes:
                for con_code in self.con_codes:
                    yield {**base, "con_code": con_code}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        if params.get("ts_code") and params.get("con_code"):
            return []
        if params.get("ts_code"):
            return [{**params, "con_code": code} for code in self.con_codes]
        if params.get("con_code"):
            return [{**params, "ts_code": code} for code in self.ts_codes]
        return [{**params, "ts_code": code} for code in self.ts_codes]

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover board/constituent codes from a capped response.

        ``tdx_member`` has no offset parameter.  When a broad date request is
        capped at 3000 rows, the returned documented ``ts_code`` values are
        board codes and can be queried one by one.  If one board is still
        capped, its returned ``con_code`` values are the final safe split.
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
        expected = self.fields.split(",")
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in self._string_columns:
            frame[column] = frame[column].astype("string")
        return frame
