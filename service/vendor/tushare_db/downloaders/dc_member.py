"""Downloader for Tushare dc_member (DC概念板块成分)."""

from __future__ import annotations

import json
import gzip
import sys
from datetime import date
from pathlib import Path
from typing import Iterable

import pandas as pd

from .base import BaseDownloader, ResponseFormatError
from .dc_index import DcIndexDownloader


class DcMemberDownloader(BaseDownloader):
    """Download DC sector constituents one trading date at a time.

    A date-level request can exceed the endpoint's 5,000-row limit.  During a
    real download, sector codes are therefore discovered from the matching
    ``dc_index`` partition (or from the API when that partition is absent),
    and one request is made per sector.
    """

    api_name = "dc_member"
    doc_id = 363
    schema_version = "v2-interval-history"
    max_rows = 5000
    actual_start = "2024-12-20"
    rpm_limit = None
    daily_limit = None
    fields = "trade_date,ts_code,con_code,name"
    unique_key = ["ts_code", "con_code"]
    interval_static_columns = ["ts_code", "con_code", "name"]
    DEFAULT_IDX_TYPES = ("行业板块", "概念板块", "地域板块")

    def __init__(self, *args, ts_codes: Iterable[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(ts_codes, str):
            ts_codes = [ts_codes]
        self.ts_codes = (
            sorted({str(code).strip() for code in ts_codes if str(code).strip()})
            if ts_codes
            else []
        )
        self._auto_discover = False
        self._discovered_codes: dict[str, list[str]] = {}
        self._active_progress_scope: dict | None = None

    def download(
        self,
        start_date: str,
        end_date: str | None = None,
        force: bool = False,
    ) -> dict:
        """Download a range with one request per sector where possible.

        ``dc_member`` accepts ``start_date``/``end_date`` together with
        ``ts_code``.  Querying that range is substantially cheaper than
        issuing one request for every sector on every day.  Results are
        regrouped by date and written to the SQLite interval table before the
        dates are marked complete.
        """

        self._auto_discover = True
        try:
            end_date = end_date or start_date
            start = date.fromisoformat(start_date)
            end = date.fromisoformat(end_date)
            if start > end:
                raise ValueError(f"start_date {start_date} is after end_date {end_date}")
            if self.actual_start and start < date.fromisoformat(self.actual_start):
                raise ValueError(
                    f"{self.api_name} starts at {self.actual_start}; requested {start_date}"
                )

            requested_dates = list(self.iter_dates(start_date, end_date))
            state = self.load_state()
            completed = set(state.get("completed", []))
            failed: list[dict] = list(state.get("failed", []))
            summary = {"api_name": self.api_name, "success": [], "failed": []}
            for date_group in self._pending_date_groups(requested_dates, completed, force):
                try:
                    self._active_progress_scope = None
                    self._download_date_group(
                        date_group,
                        completed=completed,
                    )
                    for request_date in date_group:
                        failed = [
                            item for item in failed if item.get("date") != request_date
                        ]
                        if request_date not in summary["success"]:
                            summary["success"].append(request_date)
                        state["completed"] = sorted(completed)
                        state["failed"] = failed
                        state["last_success_date"] = request_date
                        self.save_state(state)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    if self.database is not None:
                        with self.database.session() as session:
                            for request_date in date_group:
                                self.database.mark_progress(
                                    session,
                                    self.api_name,
                                    self._active_progress_scope or {"ts_code": self.ts_codes or []},
                                    request_date,
                                    "failed",
                                    error_message=error,
                                )
                    for request_date in date_group:
                        completed.discard(request_date)
                        failed = [
                            item for item in failed if item.get("date") != request_date
                        ]
                        item = {
                            "date": request_date,
                            "params": {
                                "start_date": date_group[0].replace("-", ""),
                                "end_date": date_group[-1].replace("-", ""),
                            },
                            "error": error,
                        }
                        failed.append(item)
                        summary["failed"].append(item)
                    state["completed"] = sorted(completed)
                    state["failed"] = failed
                    self.save_state(state)
            return summary
        finally:
            self._auto_discover = False

    @staticmethod
    def _pending_date_groups(
        requested_dates: list[str], completed: set[str], force: bool
    ) -> list[list[str]]:
        """Split pending dates at completed dates to avoid needless refetches."""

        groups: list[list[str]] = []
        current: list[str] = []
        for request_date in requested_dates:
            if force or request_date not in completed:
                current.append(request_date)
            elif current:
                groups.append(current)
                current = []
        if current:
            groups.append(current)
        return groups

    def _download_date_group(
        self,
        date_group: list[str],
        *,
        completed: set[str],
    ) -> None:
        """Fetch one contiguous pending date group and split rows by date."""

        codes = self.ts_codes or self._discover_codes_for_range(
            date_group[0], date_group[-1], date_group
        )
        frames_by_date: dict[str, list[pd.DataFrame]] = {
            request_date: [] for request_date in date_group
        }
        start_key = date_group[0].replace("-", "")
        end_key = date_group[-1].replace("-", "")
        progress_scope = {
            "ts_code": codes,
            "start_date": start_key,
            "end_date": end_key,
        }
        self._active_progress_scope = progress_scope
        if self.database is not None:
            with self.database.session() as session:
                for request_date in date_group:
                    self.database.mark_progress(
                        session, self.api_name, progress_scope, request_date, "running"
                    )
        total = len(codes)
        print(
            f"[dc_member] {date_group[0]}..{date_group[-1]}: "
            f"{total} sector requests",
            file=sys.stderr,
            flush=True,
        )
        for index, ts_code in enumerate(codes, start=1):
            params = {
                "ts_code": ts_code,
                "start_date": start_key,
                "end_date": end_key,
            }
            rows, columns = self._fetch_with_split(params)
            frame = self.normalize(pd.DataFrame(rows, columns=columns))
            if not frame.empty:
                frame_dates = frame["trade_date"].map(self._date_key)
                for request_date in date_group:
                    part = frame.loc[frame_dates == request_date]
                    if not part.empty:
                        frames_by_date[request_date].append(part)
            if index == 1 or index == total or index % 50 == 0:
                print(
                    f"[dc_member] {date_group[0]}..{date_group[-1]}: "
                    f"{index}/{total} sectors",
                    file=sys.stderr,
                    flush=True,
                )

        for request_date in date_group:
            frames = frames_by_date[request_date]
            merged = self._merge_frames(frames)
            self.save_result(request_date, merged, request_params=[progress_scope])
            completed.add(request_date)

    @staticmethod
    def _date_key(value: str) -> str:
        value = str(value)
        if len(value) == 8 and value.isdigit():
            return f"{value[:4]}-{value[4:6]}-{value[6:]}"
        return value

    @staticmethod
    def _clean_codes(values: Iterable[object]) -> list[str]:
        return sorted({str(value).strip() for value in values if str(value).strip()})

    def _codes_from_local_index(self, trade_date: str) -> list[str] | None:
        """Read sector codes valid on ``trade_date`` from SQLite intervals."""

        try:
            values = self.database.distinct_values(
                "dc_index", "ts_code", query_date=trade_date
            )
        except Exception:
            return None
        codes = self._clean_codes(values)
        # An empty result means the local catalogue cannot discover a
        # universe for this date; let the API discovery path handle it.
        return codes or None

    def _discover_codes(self, trade_date: str) -> list[str]:
        """Discover the DC sector universe for one date."""

        trade_date = self._date_key(trade_date)
        if trade_date in self._discovered_codes:
            return self._discovered_codes[trade_date]

        local_codes = self._codes_from_local_index(trade_date)
        if local_codes is not None:
            self._discovered_codes[trade_date] = local_codes
            return local_codes

        discovered = self._discover_codes_from_api(trade_date)
        self._discovered_codes[trade_date] = discovered
        return discovered

    def _discover_codes_from_api(self, trade_date: str) -> list[str]:
        """Discover codes from dc_index without consulting local caches."""

        index_downloader = DcIndexDownloader(
            token=self.token,
            data_root=self.data_root,
            state_root=self.state_root,
            endpoint=self.endpoint,
            timeout=self.timeout,
            retry_delays=self.retry_delays,
            sleep_seconds=self.sleep_seconds,
            database=self.database,
        )
        codes: set[str] = set()
        for idx_type in self.DEFAULT_IDX_TYPES:
            rows, columns = index_downloader._fetch_with_split(
                {"trade_date": trade_date.replace("-", ""), "idx_type": idx_type}
            )
            if "ts_code" not in columns:
                raise ResponseFormatError("dc_index response does not contain ts_code")
            position = columns.index("ts_code")
            codes.update(
                str(row[position]).strip()
                for row in rows
                if row[position] is not None and str(row[position]).strip()
            )
        discovered = sorted(codes)
        return discovered

    def _discover_codes_for_range(
        self, start_date: str, end_date: str, date_group: list[str]
    ) -> list[str]:
        """Build a code universe covering all dates in a requested range."""

        codes: set[str] = set()
        for request_date in date_group:
            local_codes = self._codes_from_local_index(request_date)
            if local_codes:
                codes.update(local_codes)
        if codes:
            return sorted(codes)

        # With no local dc_index cache, discover each requested date.  This is
        # still far cheaper than requesting every member on every date and
        # preserves codes that were listed only temporarily.
        for request_date in date_group:
            codes.update(self._discover_codes_from_api(request_date))
        return sorted(codes)

    def iter_dates(self, start_date: str, end_date: str):
        """Yield available trading dates, using the cached calendar when present."""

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
            codes = self.ts_codes
            if not codes and self._auto_discover:
                codes = self._discover_codes(current.isoformat())
            if codes:
                for ts_code in codes:
                    yield {"trade_date": trade_date, "ts_code": ts_code}
            elif not self._auto_discover:
                yield {"trade_date": trade_date}
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        # The endpoint accepts a date range.  Split a large sector range by
        # date so the response is never silently truncated at 5,000 rows.
        if params.get("start_date") and params.get("end_date"):
            start = date.fromisoformat(self._date_key(params["start_date"]))
            end = date.fromisoformat(self._date_key(params["end_date"]))
            if start < end:
                midpoint = start.toordinal() + (
                    end.toordinal() - start.toordinal()
                ) // 2
                left_end = date.fromordinal(midpoint)
                right_start = date.fromordinal(midpoint + 1)
                return [
                    {**params, "end_date": left_end.strftime("%Y%m%d")},
                    {**params, "start_date": right_start.strftime("%Y%m%d")},
                ]
            return []
        # A request already narrowed to one sector has no documented second
        # pagination dimension.  Fail explicitly instead of accepting a
        # silently truncated response.
        if params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        if self._auto_discover:
            codes = self._discover_codes(self._date_key(params["trade_date"]))
            return [{**params, "ts_code": code} for code in codes]
        return []

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in expected:
            frame[column] = frame[column].astype("string")
        return frame

    def save_raw(self, params: dict, result: dict, request_id: str) -> Path:
        """Save range responses below their date range and sector code."""

        if params.get("start_date") and params.get("end_date"):
            start = self._date_key(params["start_date"])
            end = self._date_key(params["end_date"])
            ts_code = str(params.get("ts_code", "unknown"))
            folder = (
                self.data_root
                / "raw"
                / self.api_name
                / f"date_range={start}_to_{end}"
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
        return super().save_raw(params, result, request_id)

    def _merge_frames(self, frames: list[pd.DataFrame]) -> pd.DataFrame:
        if not frames:
            return self.normalize(pd.DataFrame())
        return super()._merge_frames(frames)
