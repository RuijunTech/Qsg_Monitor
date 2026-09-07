"""Downloader for Tushare ``limit_step`` (涨停股票连板天梯)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class LimitStepDownloader(BaseDownloader):
    """Download the daily consecutive-limit (连板) ladder."""

    api_name = "limit_step"
    doc_id = 356
    max_rows = 2000
    # The public page does not state an exact first date.  The project
    # specification uses 2020 as the conservative estimated start.
    actual_start = "2020-01-01"
    rpm_limit = 500
    daily_limit = None
    fields = "ts_code,name,trade_date,nums"
    unique_key = ["trade_date", "ts_code", "nums"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        nums: Iterable[str] | str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        if isinstance(ts_codes, str):
            ts_codes = [ts_codes]
        self.ts_codes = (
            sorted({str(code).strip() for code in ts_codes if str(code).strip()})
            if ts_codes
            else []
        )
        self.nums = self._clean_nums(nums)

    @staticmethod
    def _clean_nums(values: Iterable[str] | str | None) -> list[str]:
        """Normalize repeatable and comma-separated ``nums`` filters."""

        if values is None:
            return []
        if isinstance(values, (str, int, float)):
            values = [values]
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            for item in str(value).split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in seen:
                    result.append(cleaned)
                    seen.add(cleaned)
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
        nums = ",".join(self.nums)
        while current <= end:
            trade_date = current.strftime("%Y%m%d")
            base = {"trade_date": trade_date}
            if nums:
                base["nums"] = nums
            if self.ts_codes:
                for ts_code in self.ts_codes:
                    yield {**base, "ts_code": ts_code}
            else:
                yield base
            current = date.fromordinal(current.toordinal() + 1)

    @staticmethod
    def _num_parts(value: object) -> list[str]:
        if value is None:
            return []
        return [part.strip() for part in str(value).split(",") if part.strip()]

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []

        # The API supports comma-separated values for nums, so narrowing
        # those values is safe even when no stock-code universe was supplied.
        num_parts = self._num_parts(params.get("nums"))
        if not num_parts:
            # ``split_request`` is also useful in isolation (and is exercised
            # that way by callers/tests), so honor the constructor filter when
            # the broad request omitted the parameter.
            num_parts = list(self.nums)
        if len(num_parts) > 1:
            return [{**params, "nums": value} for value in num_parts]

        # A request already narrowed to one stock cannot be split further
        # without an undocumented pagination parameter.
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
        for column in ("ts_code", "name", "trade_date", "nums"):
            frame[column] = frame[column].astype("string")
        return frame
