"""Downloader for Tushare stk_auction (当日集合竞价)."""

from __future__ import annotations

import gzip
import json
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from .base import ApiError, BaseDownloader, PaginationOverflow


class StkAuctionDownloader(BaseDownloader):
    api_name = "stk_auction"
    doc_id = 369
    max_rows = 8000
    actual_start = "2025-01-01"
    # Code-first historical requests avoid one request per code per day.
    sleep_seconds = 0.1
    workers = 4
    # Tushare documents a hard limit of 500 requests/minute.  Running exactly
    # at that boundary is unsafe because the server uses a rolling window and
    # network scheduling introduces small bursts.  Keep a 20% headroom.
    requests_per_minute = 400
    rate_limit_cooldown_seconds = 65.0
    _global_rate_lock = threading.Lock()
    _global_next_request_time = 0.0
    rpm_limit = None
    daily_limit = None
    # ts_type is a request-only field, added back by augment() so STK/ETF rows
    # remain distinguishable in the merged daily file.
    fields = "ts_code,trade_date,vol,price,amount,pre_close,turnover_rate,volume_ratio,float_share"
    unique_key = ["trade_date", "ts_code", "ts_type"]
    DEFAULT_TS_TYPES = ("STK", "ETF")
    _string_columns = ["ts_code", "trade_date", "ts_type"]
    _numeric_columns = ["vol", "price", "amount", "pre_close", "turnover_rate", "volume_ratio", "float_share"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        ts_types: Iterable[str] | None = None,
        workers: int | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean(ts_codes, sort=True)
        self.ts_types = self._clean(ts_types) or list(self.DEFAULT_TS_TYPES)
        if workers is not None:
            self.workers = max(1, int(workers))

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
            for ts_type in self.ts_types:
                base = {"trade_date": current.strftime("%Y%m%d"), "ts_type": ts_type}
                if self.ts_codes:
                    for code in self.ts_codes:
                        yield {**base, "ts_code": code}
                else:
                    yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows or params.get("ts_code"):
            return []
        if self.ts_codes:
            return [{**params, "ts_code": code} for code in self.ts_codes]
        return []

    def split_request_from_rows(
        self,
        params: dict,
        response_rows: int,
        rows: list[list],
        columns: list[str],
    ) -> list[dict]:
        """Discover stock codes from a capped STK/ETF auction response."""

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

    # ----- Efficient historical download ---------------------------------------
    def request_api(
        self,
        api_name: str,
        params: dict[str, Any],
        fields: str = "",
    ) -> tuple[list[list[Any]], list[str], dict[str, Any]]:
        """Rate-limit every request and cool down after Tushare 40203.

        The limiter is class-wide so multiple downloader instances in one
        process (for example a retry command created by an orchestration
        wrapper) cannot independently consume the same ``stk_auction`` quota.
        A 65-second cooldown handles the server's rolling one-minute window;
        the failed request is then retried once through the normal HTTP path.
        """

        interval = 60.0 / float(self.requests_per_minute)
        for attempt in range(2):
            with type(self)._global_rate_lock:
                now = time.monotonic()
                wait = type(self)._global_next_request_time - now
                if wait > 0:
                    time.sleep(wait)
                    now = time.monotonic()
                type(self)._global_next_request_time = now + interval
            try:
                return super().request_api(api_name, params, fields)
            except ApiError as exc:
                # API errors are returned as HTTP 200 and therefore are not
                # retried by BaseDownloader.  Retry only the documented
                # frequency error; all other API errors remain actionable.
                if "code=40203" not in str(exc) or attempt:
                    raise
                time.sleep(self.rate_limit_cooldown_seconds)
        raise AssertionError("unreachable")

    def download(
        self,
        start_date: str,
        end_date: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Download auction history code-first for a date range.

        A broad daily request can contain thousands of rows.  Splitting that
        response into one request per code for every date is prohibitively
        slow.  The API also accepts ``start_date``/``end_date`` with
        ``ts_code``; this method uses one range request per code and partitions
        the returned rows into the normal daily SQLite batches.
        """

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
        failed: list[dict[str, Any]] = list(state.get("failed", []))
        pending = [item for item in requested_dates if force or item not in completed]
        summary: dict[str, Any] = {"api_name": self.api_name, "success": [], "failed": []}
        if not pending:
            return summary

        progress_scope = {"ts_type": self.ts_types}
        if self.database is not None:
            with self.database.session() as session:
                for request_date in pending:
                    self.database.mark_progress(
                        session, self.api_name, progress_scope, request_date, "running"
                    )

        # A normal year backfill is best served by one range.  For a small
        # retry set, avoid downloading all intervening dates merely to refresh
        # one or two failed days.
        if len(pending) > 20:
            intervals = [(pending[0], pending[-1])]
        else:
            # Coalesce nearby failed trading days (including a weekend gap)
            # into one range, while keeping widely separated retries small.
            intervals: list[tuple[str, str]] = []
            interval_start = interval_end = pending[0]
            for item in pending[1:]:
                if (date.fromisoformat(item) - date.fromisoformat(interval_end)).days <= 3:
                    interval_end = item
                else:
                    intervals.append((interval_start, interval_end))
                    interval_start = interval_end = item
            intervals.append((interval_start, interval_end))
        frames_by_date: dict[str, list[pd.DataFrame]] = {item: [] for item in pending}

        try:
            for ts_type in self.ts_types:
                codes = self.ts_codes or self._load_code_universe(ts_type)
                if not codes:
                    raise RuntimeError(f"no code universe available for ts_type={ts_type}")
                for interval_start, interval_end in intervals:
                    tasks = {}
                    executor = ThreadPoolExecutor(max_workers=self.workers)
                    total_tasks = len(codes)
                    completed_tasks = 0
                    try:
                        for code in codes:
                            future = executor.submit(
                                self._download_code_interval,
                                code,
                                ts_type,
                                interval_start,
                                interval_end,
                            )
                            tasks[future] = code
                        for future in as_completed(tasks):
                            completed_tasks += 1
                            if total_tasks >= 100 and (
                                completed_tasks % 100 == 0 or completed_tasks == total_tasks
                            ):
                                print(
                                    f"[stk_auction] {ts_type} {completed_tasks}/{total_tasks} codes",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            frame = future.result()
                            if frame.empty or "trade_date" not in frame.columns:
                                continue
                            for date_value, part in frame.groupby("trade_date", dropna=False):
                                date_key = self._date_key(date_value)
                                if date_key in frames_by_date:
                                    frames_by_date[date_key].append(part.copy())
                    except Exception:
                        for future in tasks:
                            future.cancel()
                        raise
                    finally:
                        executor.shutdown(wait=True, cancel_futures=True)
        except Exception as exc:
            if self.database is not None:
                with self.database.session() as session:
                    for request_date in pending:
                        self.database.mark_progress(
                            session,
                            self.api_name,
                            progress_scope,
                            request_date,
                            "failed",
                            error_message=f"{type(exc).__name__}: {exc}",
                        )
            for request_date in pending:
                completed.discard(request_date)
                failed = [item for item in failed if item.get("date") != request_date]
                item = {
                    "date": request_date,
                    "params": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                failed.append(item)
                summary["failed"].append(item)
            state["completed"] = sorted(completed)
            state["failed"] = failed
            self.save_state(state)
            return summary

        for request_date in pending:
            try:
                parts = frames_by_date.get(request_date, [])
                if not parts:
                    empty = self.augment(
                        self.normalize(pd.DataFrame(columns=self.fields.split(","))),
                        {"ts_type": self.ts_types[0] if self.ts_types else pd.NA},
                    )
                    parts = [empty]
                self.save_result(
                    request_date,
                    self._merge_frames(parts),
                    request_params=[{"ts_type": self.ts_types}],
                )
                completed.add(request_date)
                failed = [item for item in failed if item.get("date") != request_date]
                summary["success"].append(request_date)
                state["completed"] = sorted(completed)
                state["failed"] = failed
                state["last_success_date"] = request_date
                self.save_state(state)
            except Exception as exc:
                if self.database is not None:
                    with self.database.session() as session:
                        self.database.mark_progress(
                            session,
                            self.api_name,
                            progress_scope,
                            request_date,
                            "failed",
                            error_message=f"{type(exc).__name__}: {exc}",
                        )
                completed.discard(request_date)
                failed = [item for item in failed if item.get("date") != request_date]
                item = {
                    "date": request_date,
                    "params": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                failed.append(item)
                summary["failed"].append(item)
                state["completed"] = sorted(completed)
                state["failed"] = failed
                self.save_state(state)
        return summary

    def _download_code_interval(
        self,
        code: str,
        ts_type: str,
        interval_start: str,
        interval_end: str,
    ) -> pd.DataFrame:
        params = {
            "ts_code": code,
            "start_date": interval_start.replace("-", ""),
            "end_date": interval_end.replace("-", ""),
            "ts_type": ts_type,
        }
        rows, columns = self._fetch_range_with_split(params)
        return self.augment(
            self.normalize(pd.DataFrame(rows, columns=columns)),
            params,
        )

    def _fetch_range_with_split(
        self,
        params: dict[str, Any],
        depth: int = 0,
    ) -> tuple[list[list[Any]], list[str]]:
        rows, columns, result = self.request(params)
        self.save_raw(params, result, uuid.uuid4().hex)
        if len(rows) < self.max_rows:
            return rows, columns
        if depth >= self.max_split_depth:
            raise PaginationOverflow(f"max split depth reached: {params}")
        start = date.fromisoformat(params["start_date"])
        end = date.fromisoformat(params["end_date"])
        if start >= end:
            raise PaginationOverflow(
                f"{self.api_name} returned {len(rows)} rows for one date/code: {params}"
            )
        midpoint = start + (end - start) // 2
        left = {**params, "end_date": midpoint.strftime("%Y%m%d")}
        right = {**params, "start_date": (midpoint + timedelta(days=1)).strftime("%Y%m%d")}
        left_rows, left_columns = self._fetch_range_with_split(left, depth + 1)
        right_rows, right_columns = self._fetch_range_with_split(right, depth + 1)
        return left_rows + right_rows, right_columns or left_columns

    def _load_code_universe(self, ts_type: str) -> list[str]:
        """Load codes once from stock_basic/fund_basic for code-first history."""

        if ts_type == "STK":
            source_api = "stock_basic"
            queries = [{"list_status": status} for status in ("L", "D", "P")]
        else:
            source_api = "fund_basic"
            queries = [
                {"market": "E", "status": status}
                for status in ("L", "D", "I")
            ]
        found: set[str] = set()
        for query in queries:
            rows, columns, result = self.request_api(source_api, query, "ts_code")
            self._save_universe_raw(source_api, query, result)
            try:
                position = columns.index("ts_code")
            except ValueError:
                continue
            found.update(
                str(row[position]).strip()
                for row in rows
                if len(row) > position and row[position] not in (None, "")
            )
        return sorted(code for code in found if code and code.lower() != "nan")

    def _save_universe_raw(self, source_api: str, params: dict[str, Any], result: dict[str, Any]) -> Path:
        folder = self.data_root / "raw" / self.api_name / "code_universe" / source_api
        folder.mkdir(parents=True, exist_ok=True)
        request_id = uuid.uuid4().hex
        path = folder / f"request-{request_id}.json.gz"
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False)
        with (folder / f"request-{request_id}.params.json").open("w", encoding="utf-8") as handle:
            json.dump({"api_name": source_api, "params": params}, handle, ensure_ascii=False, indent=2)
        return path

    @staticmethod
    def _date_key(value: Any) -> str:
        text = str(value)
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        return text[:10]

    def save_raw(self, params: dict, result: dict, request_id: str) -> Path:
        if "start_date" in params and "end_date" in params:
            folder = (
                self.data_root
                / "raw"
                / self.api_name
                / f"date_range={params['start_date']}_{params['end_date']}"
                / f"ts_type={params.get('ts_type', 'NA')}"
            )
            folder.mkdir(parents=True, exist_ok=True)
            raw_path = folder / f"request-{request_id}.json.gz"
            with gzip.open(raw_path, "wt", encoding="utf-8") as handle:
                json.dump(result, handle, ensure_ascii=False)
            with (folder / f"request-{request_id}.params.json").open("w", encoding="utf-8") as handle:
                json.dump(dict(params), handle, ensure_ascii=False, sort_keys=True, indent=2)
            return raw_path
        return super().save_raw(params, result, request_id)

    def augment(self, frame: pd.DataFrame, params: dict) -> pd.DataFrame:
        frame = frame.copy()
        frame["ts_type"] = params.get("ts_type", pd.NA)
        frame["ts_type"] = frame["ts_type"].astype("string")
        return frame

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = self.fields.split(",")
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in ["ts_code", "trade_date"]:
            frame[column] = frame[column].astype("string")
        for column in self._numeric_columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame
