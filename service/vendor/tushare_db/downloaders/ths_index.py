"""Downloader for Tushare ths_index (同花顺概念和行业指数目录)."""

from __future__ import annotations

import gzip
import json
from datetime import date
from pathlib import Path
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class ThsIndexDownloader(BaseDownloader):
    """Download the current THS index catalogue as dated snapshots.

    ``ths_index`` does not expose a trade-date parameter.  The date supplied
    to :meth:`download` is therefore the local snapshot date used for state,
    raw files, and the SQLite interval record.  Keeping the normal
    ``BaseDownloader`` entry point means the CLI can resume and force-refresh
    snapshots in exactly the same way as date-based APIs.
    """

    api_name = "ths_index"
    doc_id = 259
    schema_version = "v2-interval-catalog"
    max_rows = 5000
    actual_start = None
    # The endpoint is permission-gated but does not publish a separate quota
    # in the API response; retain explicit metadata for future tuning.
    rpm_limit = None
    daily_limit = None
    fields = "ts_code,name,count,exchange,list_date,type"
    # ``snapshot_date`` belongs to the old raw snapshot layout.  The compact
    # catalogue is keyed by the THS code and carries its own validity period.
    unique_key = ["ts_code"]
    interval_static_columns = ["ts_code", "name", "exchange", "list_date", "type"]

    _string_columns = ["ts_code", "name", "exchange", "list_date", "type"]

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(ts_codes, str):
            ts_codes = [ts_codes]
        self.ts_codes = (
            sorted({str(code).strip() for code in ts_codes if str(code).strip()})
            if ts_codes
            else []
        )
        self._snapshot_date: str | None = None

    def iter_dates(self, start_date: str, end_date: str):
        """Yield every requested calendar date, including weekends.

        A snapshot is not tied to a trading calendar, so filtering weekends
        (as the default date iterator does) would silently skip valid runs.
        """

        current = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        while current <= end:
            yield current.isoformat()
            current = date.fromordinal(current.toordinal() + 1)

    def iter_requests(self, start_date: str, end_date: str):
        # The default request is the documented full snapshot.  A caller may
        # optionally provide a finite ts_code universe (for example through
        # the common CLI flag), in which case one request is made per code.
        self._snapshot_date = start_date
        if self.ts_codes:
            for ts_code in self.ts_codes:
                yield {"ts_code": ts_code}
        else:
            yield {}

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        # Filtering by each requested code is the only finite, documented
        # split available when the caller supplied a code universe.
        return [{**params, "ts_code": code} for code in self.ts_codes]

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in self._string_columns:
            frame[column] = frame[column].astype("string")
        frame["count"] = pd.to_numeric(frame["count"], errors="coerce").astype("Int64")
        return frame

    def _get_snapshot_date(self) -> str:
        value = self._snapshot_date
        if value:
            return value
        # Direct calls to _fetch_with_split/save_raw are useful in tests and
        # diagnostics; use today's local date when no download context exists.
        return date.today().isoformat()

    def save_raw(self, params: dict, result: dict, request_id: str) -> Path:
        """Save a response under the snapshot-date partition."""

        snapshot_date = self._get_snapshot_date()
        folder = self.data_root / "raw" / self.api_name / f"snapshot_date={snapshot_date}"
        folder.mkdir(parents=True, exist_ok=True)
        raw_path = folder / f"request-{request_id}.json.gz"
        with gzip.open(raw_path, "wt", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False)
        # params deliberately contains only the documented (empty) API
        # parameters; token is never written to the sidecar file.
        with (folder / f"request-{request_id}.params.json").open(
            "w", encoding="utf-8"
        ) as handle:
            json.dump(dict(params), handle, ensure_ascii=False, sort_keys=True, indent=2)
        return raw_path
