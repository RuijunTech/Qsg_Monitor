"""Downloader for Tushare ``ths_member`` (同花顺概念板块成分)."""

from __future__ import annotations

import gzip
import json
import sys
from datetime import date
from pathlib import Path
from typing import Iterable

import pandas as pd

from .base import BaseDownloader, ResponseFormatError
from .ths_index import ThsIndexDownloader


class ThsMemberDownloader(BaseDownloader):
    """Download the latest constituents for every THS index as snapshots.

    ``ths_member`` has no date parameter.  The date passed to :meth:`download`
    is local snapshot context only.  When no ``ts_codes`` filter is supplied,
    the current THS index catalogue is fetched first and its ``ts_code``
    values are used as the member requests.
    """

    api_name = "ths_member"
    doc_id = 261
    schema_version = "v2-interval-history"
    # The endpoint documents a 6,000-point requirement rather than a clear
    # row cap; retain a conservative guard so an unexpectedly truncated
    # response is never accepted silently.
    max_rows = 6000
    actual_start = None
    rpm_limit = 200
    daily_limit = None
    # Keep comfortably below the documented 200 requests/minute limit while
    # avoiding unnecessary idle time between the many board requests.
    sleep_seconds = 0.35
    fields = "ts_code,con_code,con_name,weight,in_date,out_date,is_new"
    unique_key = ["ts_code", "con_code"]
    interval_static_columns = ["ts_code", "con_code", "con_name"]

    _string_columns = [
        "ts_code",
        "con_code",
        "con_name",
        "in_date",
        "out_date",
        "is_new",
    ]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        index_codes: Iterable[str] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean_codes(ts_codes)
        # ``index_codes`` is useful for callers that already have a catalogue
        # (and keeps discovery deterministic in tests); normal CLI use leaves
        # it unset and discovers codes from ths_index.
        self.index_codes = self._clean_codes(index_codes)
        self._discovered_codes: list[str] | None = None
        self._snapshot_date: str | None = None
        self._progress_total = 0
        self._progress_done = 0
        self._reuse_raw = True

    @staticmethod
    def _clean_codes(codes: Iterable[str] | None) -> list[str]:
        if isinstance(codes, str):
            codes = [codes]
        return (
            sorted({str(code).strip() for code in codes if str(code).strip()})
            if codes
            else []
        )

    def iter_dates(self, start_date: str, end_date: str):
        """Yield all requested calendar dates; snapshots are not trade dates."""

        current = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        while current <= end:
            yield current.isoformat()
            current = date.fromordinal(current.toordinal() + 1)

    def _discover_codes(self) -> list[str]:
        if self._discovered_codes is not None:
            return self._discovered_codes
        if self.index_codes:
            self._discovered_codes = self.index_codes
            return self._discovered_codes

        if self.database is not None:
            try:
                values = self.database.distinct_values(
                    "ths_index", "ts_code", query_date=self._get_snapshot_date()
                )
                if values:
                    self._discovered_codes = values
                    return values
            except Exception:
                pass

        # Use the existing ths_index implementation so the discovery request
        # has the correct API name and documented field list.  We do not call
        # its public ``download`` method, so discovery does not mutate the
        # separate ths_index state or create another progress unit.
        index_downloader = ThsIndexDownloader(
            token=self.token,
            data_root=self.data_root,
            state_root=self.state_root,
            endpoint=self.endpoint,
            timeout=self.timeout,
            retry_delays=self.retry_delays,
            sleep_seconds=self.sleep_seconds,
            database=self.database,
        )
        # Reuse the common fetch path so a catalogue response at its 5,000-row
        # limit is treated as an explicit overflow instead of being silently
        # truncated.  The discovery response is retained by the ths_index
        # downloader in its own raw-data partition.
        index_downloader._snapshot_date = self._get_snapshot_date()
        rows, columns = index_downloader._fetch_with_split({})
        frame = pd.DataFrame(rows, columns=columns)
        if "ts_code" not in frame.columns:
            raise ResponseFormatError("ths_index response does not contain ts_code")
        self._discovered_codes = self._clean_codes(frame["ts_code"].dropna().tolist())
        return self._discovered_codes

    def iter_requests(self, start_date: str, end_date: str):
        self._snapshot_date = start_date
        # Refresh the catalogue for each snapshot date.  ``ths_member`` is a
        # latest-components endpoint, so a multi-day run should not reuse one
        # day's index universe for every later snapshot.
        if not self.ts_codes and not self.index_codes:
            self._discovered_codes = None
        codes = self.ts_codes or self._discover_codes()
        self._progress_total = len(codes)
        self._progress_done = 0
        print(
            f"[ths_member] snapshot {start_date}: {self._progress_total} board requests",
            file=sys.stderr,
            flush=True,
        )
        for ts_code in codes:
            yield {"ts_code": ts_code}

    def download(
        self,
        start_date: str,
        end_date: str | None = None,
        force: bool = False,
    ) -> dict:
        # Reuse successful per-board raw responses after an interrupted run;
        # ``--force`` explicitly requests a fresh snapshot.
        self._reuse_raw = not force
        return super().download(start_date, end_date, force=force)

    def _cached_response(self, params: dict):
        if not self._reuse_raw or not params.get("ts_code"):
            return None
        folder = (
            self.data_root
            / "raw"
            / self.api_name
            / f"snapshot_date={self._get_snapshot_date()}"
            / f"ts_code={params['ts_code']}"
        )
        if not folder.exists():
            return None
        sidecars = sorted(
            folder.glob("*.params.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for sidecar in sidecars:
            try:
                with sidecar.open("r", encoding="utf-8") as handle:
                    if json.load(handle) != dict(params):
                        continue
                raw_path = sidecar.with_name(
                    sidecar.name.replace(".params.json", ".json.gz")
                )
                with gzip.open(raw_path, "rt", encoding="utf-8") as handle:
                    result = json.load(handle)
                self._validate_response(result)
                return result["data"]["items"], result["data"]["fields"]
            except (OSError, ValueError, json.JSONDecodeError, ResponseFormatError):
                continue
        return None

    def _fetch_with_split(self, params: dict, depth: int = 0, seen: set[str] | None = None):
        cached = self._cached_response(params)
        if cached is not None:
            rows, columns = cached
            if len(rows) >= self.max_rows:
                raise ResponseFormatError(
                    f"cached response reached the {self.max_rows}-row limit: {params}"
                )
        else:
            rows, columns = super()._fetch_with_split(params, depth=depth, seen=seen)
        self._progress_done += 1
        if (
            self._progress_done == 1
            or self._progress_done % 100 == 0
            or self._progress_done == self._progress_total
        ):
            print(
                f"[ths_member] snapshot {self._get_snapshot_date()}: "
                f"{self._progress_done}/{self._progress_total} completed",
                file=sys.stderr,
                flush=True,
            )
        return rows, columns

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        # There is no documented pagination/split dimension for one index.
        return []

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in self._string_columns:
            frame[column] = frame[column].astype("string")
        frame["weight"] = pd.to_numeric(frame["weight"], errors="coerce")
        return frame

    def _merge_frames(self, frames: list[pd.DataFrame]) -> pd.DataFrame:
        # An empty THS index catalogue is a valid empty snapshot.  Seed the
        # expected member columns so the SQLite interval upsert can close
        # constituents that disappeared from this complete snapshot.
        if not frames:
            return self.normalize(pd.DataFrame())
        return super()._merge_frames(frames)

    def _get_snapshot_date(self) -> str:
        return self._snapshot_date or date.today().isoformat()

    def save_raw(self, params: dict, result: dict, request_id: str) -> Path:
        """Save each member response below its snapshot and index code."""

        snapshot_date = self._get_snapshot_date()
        ts_code = str(params.get("ts_code", "unknown"))
        folder = (
            self.data_root
            / "raw"
            / self.api_name
            / f"snapshot_date={snapshot_date}"
            / f"ts_code={ts_code}"
        )
        folder.mkdir(parents=True, exist_ok=True)
        raw_path = folder / f"request-{request_id}.json.gz"
        with gzip.open(raw_path, "wt", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False)
        with (folder / f"request-{request_id}.params.json").open(
            "w", encoding="utf-8"
        ) as handle:
            json.dump(dict(params), handle, ensure_ascii=False, sort_keys=True, indent=2)
        return raw_path
