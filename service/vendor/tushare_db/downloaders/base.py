"""Small common base class for independent Tushare downloaders."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pandas as pd


class DownloaderError(RuntimeError):
    """Base error for downloader failures."""


class ApiError(DownloaderError):
    """Tushare returned a non-zero API code."""


class PaginationOverflow(DownloaderError):
    """A request reached the documented row limit without a safe split."""


class ResponseFormatError(DownloaderError):
    """Tushare returned an unexpected response shape."""


class BaseDownloader:
    """Common HTTP, retry, raw-file, SQLite, and state-file behavior."""

    api_name: str = ""
    doc_id: int = 0
    max_rows: int = 0
    actual_start: str | None = None
    fields: str = ""
    unique_key: list[str] = []
    schema_version: str = "v1"
    sleep_seconds: float = 0.5
    retry_delays: tuple[float, ...] = (30.0, 120.0, 600.0)
    max_split_depth: int = 8

    def __init__(
        self,
        token: str | None = None,
        data_root: str | os.PathLike[str] = "data",
        state_root: str | os.PathLike[str] = "state",
        endpoint: str | None = None,
        timeout: float = 30.0,
        retry_delays: Iterable[float] | None = None,
        sleep_seconds: float | None = None,
        database_url: str | None = None,
        database: Any | None = None,
    ) -> None:
        self.token = token or os.environ.get("TUSHARE_TOKEN")
        if not self.token:
            raise ValueError("TUSHARE_TOKEN is required")
        self.data_root = Path(data_root)
        self.state_root = Path(state_root)
        self.endpoint = endpoint or os.environ.get(
            "TUSHARE_ENDPOINT", "https://api.tushare.pro"
        )
        self.timeout = timeout
        if retry_delays is not None:
            self.retry_delays = tuple(retry_delays)
        if sleep_seconds is not None:
            self.sleep_seconds = max(0.0, float(sleep_seconds))
        # Business data always goes to SQLite.  The URL can be supplied by the
        # caller, overridden with TUSHARE_DATABASE_URL, or read from
        # config.toml.  Raw API responses and downloader state remain file
        # based, but there is no alternate file persistence path.
        self.database = database
        if self.database is None:
            from config import database_url as configured_database_url
            from database import Database

            self.database = Database(configured_database_url(database_url))
            self.database.create_all()

    # ----- Methods for subclasses -------------------------------------------------
    def iter_requests(self, start_date: str, end_date: str):
        raise NotImplementedError

    def split_request(self, params: dict[str, Any], response_rows: int) -> list[dict[str, Any]]:
        """Return smaller, documented requests for an overflowing request.

        The method belongs to each concrete downloader because only that class
        knows which Tushare parameters are safe split dimensions.
        """

        raise NotImplementedError(f"{self.api_name} must implement split_request()")

    def split_request_from_rows(
        self,
        params: dict[str, Any],
        response_rows: int,
        rows: list[list[Any]],
        columns: list[str],
    ) -> list[dict[str, Any]]:
        """Return split requests, optionally using values in a capped page.

        Most APIs can split from configured finite dimensions alone.  A few
        APIs (notably ``kpl_concept_cons``) expose the split key as a response
        field but do not provide a separate list endpoint; those downloaders
        override this hook to discover the keys in the capped response.
        """

        return self.split_request(params, response_rows)

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Normalize a response before writing it."""

        return frame

    def augment(self, frame: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
        """Add request-context columns that are not returned by an API."""

        return frame

    def date_from_params(self, params: dict[str, Any]) -> str | None:
        value = params.get("trade_date")
        if value is None:
            return None
        value = str(value)
        if len(value) == 8 and value.isdigit():
            return f"{value[:4]}-{value[4:6]}-{value[6:]}"
        return value

    # ----- Public entry point -----------------------------------------------------
    def download(
        self,
        start_date: str,
        end_date: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        end_date = end_date or start_date
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        if start > end:
            raise ValueError(f"start_date {start_date} is after end_date {end_date}")
        if self.actual_start and start < date.fromisoformat(self.actual_start):
            raise ValueError(
                f"{self.api_name} starts at {self.actual_start}; requested {start_date}"
            )
        state = self.load_state()
        completed = set(state.get("completed", []))
        # Preserve failures from earlier invocations.  A one-day retry must
        # not erase failures recorded for other dates.
        failed: list[dict[str, Any]] = list(state.get("failed", []))
        summary = {"api_name": self.api_name, "success": [], "failed": []}

        for request_date in self.iter_dates(start_date, end_date):
            if request_date in completed and not force:
                continue
            request_params: list[dict[str, Any]] = []
            progress_scope: dict[str, Any] = {}
            current_params: dict[str, Any] | None = None
            try:
                frames = []
                request_params = [dict(params) for params in self.iter_requests(request_date, request_date)]
                progress_scope = self._request_scope(request_params)
                if self.database is not None:
                    with self.database.session() as session:
                        self.database.mark_progress(
                            session,
                            self.api_name,
                            progress_scope,
                            request_date,
                            "running",
                        )
                for current_params in request_params:
                    params = current_params
                    rows, columns = self._fetch_with_split(params)
                    frame = pd.DataFrame(rows, columns=columns)
                    frames.append(self.augment(self.normalize(frame), current_params))
                merged = self._merge_frames(frames)
                self.save_result(request_date, merged, request_params=[progress_scope])
                completed.add(request_date)
                failed = [item for item in failed if item.get("date") != request_date]
                summary["success"].append(request_date)
                state["completed"] = sorted(completed)
                state["failed"] = failed
                state["last_success_date"] = request_date
                self.save_state(state)
            except Exception as exc:  # keep the next date/interface running
                item = {
                    "date": request_date,
                    "params": current_params,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                # A forced rerun can invalidate a previously completed date.
                # Do not leave it in both completed and failed.
                completed.discard(request_date)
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
                failed = [old for old in failed if old.get("date") != request_date]
                failed.append(item)
                summary["failed"].append(item)
                state["completed"] = sorted(completed)
                state["failed"] = failed
                self.save_state(state)
        return summary

    def iter_dates(self, start_date: str, end_date: str):
        """Default date iterator; subclasses may use a cached trade calendar."""

        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        current = start
        while current <= end:
            if current.weekday() < 5:
                yield current.isoformat()
            current = date.fromordinal(current.toordinal() + 1)

    # ----- HTTP and pagination ----------------------------------------------------
    def request(self, params: dict[str, Any]) -> tuple[list[list[Any]], list[str], dict[str, Any]]:
        return self.request_api(self.api_name, params, self.fields)

    def request_api(
        self,
        api_name: str,
        params: dict[str, Any],
        fields: str = "",
    ) -> tuple[list[list[Any]], list[str], dict[str, Any]]:
        """POST to an API, allowing a downloader to load a small supporting
        code universe without creating another downloader class."""

        payload = {
            "api_name": api_name,
            "token": self.token,
            "params": params,
            "fields": fields,
        }
        last_error: Exception | None = None
        for attempt in range(len(self.retry_delays) + 1):
            try:
                request = Request(
                    self.endpoint,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(request, timeout=self.timeout) as response:
                    raw_text = response.read().decode("utf-8")
                result = json.loads(raw_text)
                self._validate_response(result)
                if self.sleep_seconds:
                    time.sleep(self.sleep_seconds)
                return result["data"]["items"], result["data"]["fields"], result
            except HTTPError as exc:
                last_error = exc
                if exc.code not in {429, 500, 502, 503} or attempt >= len(self.retry_delays):
                    raise
            except (URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt >= len(self.retry_delays):
                    raise
            if self.retry_delays:
                time.sleep(self.retry_delays[attempt])
        raise DownloaderError(str(last_error))

    def _fetch_with_split(
        self,
        params: dict[str, Any],
        depth: int = 0,
        seen: set[str] | None = None,
    ) -> tuple[list[list[Any]], list[str]]:
        seen = seen or set()
        fingerprint = self._fingerprint(params)
        if fingerprint in seen:
            raise PaginationOverflow(f"repeated split request: {params}")
        seen.add(fingerprint)

        rows, columns, result = self.request(params)
        request_id = uuid.uuid4().hex
        self.save_raw(params, result, request_id)
        count = len(rows)
        if count < self.max_rows:
            return rows, columns
        if depth >= self.max_split_depth:
            raise PaginationOverflow(f"max split depth reached: {params}")

        children = self.split_request_from_rows(params, count, rows, columns)
        if not children:
            raise PaginationOverflow(
                f"{self.api_name} returned {count} rows (limit {self.max_rows}) "
                f"and has no safe split for params={params}"
            )
        child_rows: list[list[Any]] = []
        child_columns = columns
        for child in children:
            if self._fingerprint(child) == fingerprint:
                raise PaginationOverflow(f"split_request returned the same params: {child}")
            rows_part, child_columns = self._fetch_with_split(child, depth + 1, seen.copy())
            child_rows.extend(rows_part)
        return child_rows, child_columns

    @staticmethod
    def _validate_response(result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            raise ResponseFormatError("response is not an object")
        if result.get("code") != 0:
            raise ApiError(f"code={result.get('code')}, msg={result.get('msg', '')}")
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("fields"), list) or not isinstance(data.get("items"), list):
            raise ResponseFormatError("response data.fields/items are missing")
        width = len(data["fields"])
        if any(not isinstance(row, list) or len(row) != width for row in data["items"]):
            raise ResponseFormatError("an item width does not match data.fields")

    # ----- Files and state --------------------------------------------------------
    def save_raw(self, params: dict[str, Any], result: dict[str, Any], request_id: str) -> Path:
        date_key = self.date_from_params(params)
        if date_key:
            folder = self.data_root / "raw" / self.api_name / f"trade_date={date_key}"
        else:
            folder = self.data_root / "raw" / self.api_name / "snapshot"
        folder.mkdir(parents=True, exist_ok=True)
        raw_path = folder / f"request-{request_id}.json.gz"
        with gzip.open(raw_path, "wt", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False)
        safe_params = dict(params)
        with (folder / f"request-{request_id}.params.json").open("w", encoding="utf-8") as handle:
            json.dump(safe_params, handle, ensure_ascii=False, sort_keys=True, indent=2)
        return raw_path

    def save_result(
        self,
        request_date: str,
        frame: pd.DataFrame,
        *,
        request_params: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Persist a completed batch in the configured SQLite database."""

        if self.database is None:  # defensive guard for custom subclasses
            raise RuntimeError("SQLite database is required for business-data persistence")
        scope = self._request_scope(request_params or [])
        return self.database.save_frame(self.api_name, request_date, frame, scope)

    @staticmethod
    def _common_request_scope(request_params: list[dict[str, Any]]) -> dict[str, Any]:
        """Return the shared request dimensions for a completed batch."""

        if not request_params:
            return {}
        keys = set(request_params[0])
        for params in request_params[1:]:
            keys.intersection_update(params)
        return {
            key: request_params[0][key]
            for key in sorted(keys)
            if all(params.get(key) == request_params[0].get(key) for params in request_params)
        }

    def _request_scope(self, request_params: list[dict[str, Any]]) -> dict[str, Any]:
        """Return a stable scope, retaining explicit interval filters.

        A filtered snapshot may be split into many requests (for example one
        request per ``idx_type``). The common-parameter intersection would
        lose that filter and could close unrelated intervals, so downloader
        attributes are folded into the scope when present.
        """

        scope = self._common_request_scope(request_params)
        if self.api_name in {
            "ths_index", "dc_index", "tdx_index",
            "ths_member", "dc_member", "tdx_member",
        }:
            for attribute, parameter in (
                ("ts_codes", "ts_code"),
                ("index_codes", "ts_code"),
                ("idx_types", "idx_type"),
                ("names", "name"),
                ("con_codes", "con_code"),
            ):
                values = getattr(self, attribute, None)
                if values:
                    scope[parameter] = sorted({str(value) for value in values})
        return scope

    def _merge_frames(self, frames: list[pd.DataFrame]) -> pd.DataFrame:
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, ignore_index=True)

    def load_state(self) -> dict[str, Any]:
        path = self.state_root / f"{self.api_name}.json"
        if not path.exists():
            return {
                "api_name": self.api_name,
                "schema_version": self.schema_version,
                "fields_hash": hashlib.sha256(self.fields.encode()).hexdigest(),
                "completed": [],
                "failed": [],
            }
        with path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        expected_hash = hashlib.sha256(self.fields.encode()).hexdigest()
        if state.get("fields_hash") != expected_hash or state.get("schema_version") != self.schema_version:
            state["completed"] = []
            state["failed"] = []
            state["fields_hash"] = expected_hash
            state["schema_version"] = self.schema_version
        return state

    def save_state(self, state: dict[str, Any]) -> None:
        self.state_root.mkdir(parents=True, exist_ok=True)
        state["updated_at"] = datetime.now().astimezone().isoformat()
        path = self.state_root / f"{self.api_name}.json"
        temporary = path.with_suffix(f".json.tmp-{uuid.uuid4().hex}")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(temporary, path)

    @staticmethod
    def _fingerprint(params: dict[str, Any]) -> str:
        encoded = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
