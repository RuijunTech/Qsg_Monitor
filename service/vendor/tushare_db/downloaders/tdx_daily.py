"""Downloader for Tushare ``tdx_daily`` (通达信板块日行情)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class TdxDailyDownloader(BaseDownloader):
    api_name = "tdx_daily"
    doc_id = 378
    max_rows = 3000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = (
        "ts_code,trade_date,close,open,high,low,pre_close,change,pct_change,"
        "vol,amount,rise,vol_ratio,turnover_rate,swing,up_num,down_num,"
        "limit_up_num,limit_down_num,lu_days,3day,5day,10day,20day,60day,"
        "mtd,ytd,1year,pe,pb,float_mv,ab_total_mv,float_share,total_share,"
        "bm_buy_net,bm_buy_ratio,bm_net,bm_ratio"
    )
    unique_key = ["trade_date", "ts_code"]

    _string_columns = ["ts_code", "trade_date", "rise", "pe", "pb"]
    _integer_columns = [
        "up_num",
        "down_num",
        "limit_up_num",
        "limit_down_num",
        "lu_days",
    ]
    _numeric_columns = [
        "close", "open", "high", "low", "pre_close", "change", "pct_change",
        "vol", "amount", "vol_ratio", "turnover_rate", "swing", "3day", "5day",
        "10day", "20day", "60day", "mtd", "ytd", "1year", "float_mv",
        "ab_total_mv", "float_share", "total_share", "bm_buy_net", "bm_buy_ratio",
        "bm_net", "bm_ratio",
    ]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)

    @staticmethod
    def _clean(values: Iterable[str] | None, sort: bool = False) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        values = [str(value).strip() for value in values if str(value).strip()]
        result = list(dict.fromkeys(values))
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
                    yield {**base, "ts_code": ts_code}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        return [{**params, "ts_code": ts_code} for ts_code in self.ts_codes]

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover board codes from the capped broad daily response."""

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
            frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("Int64")
        return frame
