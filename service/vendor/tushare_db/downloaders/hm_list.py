"""Downloader for Tushare hm_list (游资名录)."""

from __future__ import annotations

import gzip
import json
from datetime import date
from pathlib import Path
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class HmListDownloader(BaseDownloader):
    api_name = "hm_list"
    doc_id = 311
    max_rows = 1000
    actual_start = None
    rpm_limit = None
    daily_limit = None
    fields = "name,desc,orgs"
    unique_key = ["snapshot_date", "name"]

    def __init__(self, *args, names: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(names, str):
            names = [names]
        self.names = sorted({str(x).strip() for x in names if str(x).strip()}) if names else []
        self._snapshot_date: str | None = None

    def iter_dates(self, start_date: str, end_date: str):
        current, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        while current <= end:
            yield current.isoformat()
            current = date.fromordinal(current.toordinal() + 1)

    def iter_requests(self, start_date: str, end_date: str):
        self._snapshot_date = start_date
        if self.names:
            for name in self.names:
                yield {"name": name}
        else:
            yield {}

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("name"):
            return []
        return [{"name": name} for name in self.names]

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = self.fields.split(",")
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in expected:
            frame[column] = frame[column].astype("string")
        return frame

    def _snapshot(self) -> str:
        return self._snapshot_date or date.today().isoformat()

    def save_raw(self, params: dict, result: dict, request_id: str) -> Path:
        folder = self.data_root / "raw" / self.api_name / f"snapshot_date={self._snapshot()}"
        folder.mkdir(parents=True, exist_ok=True)
        raw_path = folder / f"request-{request_id}.json.gz"
        with gzip.open(raw_path, "wt", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False)
        with (folder / f"request-{request_id}.params.json").open("w", encoding="utf-8") as handle:
            json.dump(dict(params), handle, ensure_ascii=False, sort_keys=True, indent=2)
        return raw_path
