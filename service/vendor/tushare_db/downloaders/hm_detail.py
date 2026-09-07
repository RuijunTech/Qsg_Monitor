"""Downloader for Tushare hm_detail (游资交易每日明细)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class HmDetailDownloader(BaseDownloader):
    api_name = "hm_detail"
    doc_id = 312
    max_rows = 2000
    actual_start = "2022-08-01"
    rpm_limit = None
    daily_limit = None
    fields = "trade_date,ts_code,ts_name,buy_amount,sell_amount,net_amount,hm_name,hm_orgs,tag"
    unique_key = ["trade_date", "ts_code", "hm_name", "hm_orgs"]
    _string_columns = ["trade_date", "ts_code", "ts_name", "hm_name", "hm_orgs", "tag"]
    _numeric_columns = ["buy_amount", "sell_amount", "net_amount"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, hm_names: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.hm_names = self._clean(hm_names)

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
                    if self.hm_names:
                        for hm_name in self.hm_names:
                            yield {**base, "ts_code": code, "hm_name": hm_name}
                    else:
                        yield {**base, "ts_code": code}
            elif self.hm_names:
                for hm_name in self.hm_names:
                    yield {**base, "hm_name": hm_name}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        if params.get("ts_code") and params.get("hm_name"):
            return []
        if params.get("ts_code"):
            return [{**params, "hm_name": name} for name in self.hm_names]
        if params.get("hm_name"):
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self.hm_names:
            return [{**params, "hm_name": name} for name in self.hm_names]
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        return []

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
