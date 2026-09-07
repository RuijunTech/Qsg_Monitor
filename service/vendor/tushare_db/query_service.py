"""SQLite-first queries with an injectable Tushare fallback."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
import logging
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.inspection import inspect

from database import Database, normalize_date, normalized_scope, rows_for_params
from models import API_MODELS, API_SPECS, RequestCache, api_query_fields


Fallback = Callable[[str, dict[str, Any]], list[dict[str, Any]]]


def model_to_dict(model: object) -> dict[str, Any]:
    return {column.key: getattr(model, column.key) for column in inspect(model).mapper.column_attrs}


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert a normalized DataFrame to JSON/ORM-safe row dictionaries."""

    if frame is None or frame.empty:
        return []
    return frame.where(pd.notna(frame), None).to_dict("records")


def make_tushare_fallback() -> Fallback:
    """Build the CLI fallback backed by an individual downloader request.

    It deliberately reuses each downloader's normal response validation,
    overflow splitting, raw-response retention and normalization logic.  The
    query date is local interval/snapshot context for APIs whose remote
    endpoint does not accept a date argument, so it is stripped from the API
    request while retained by :class:`QueryService` for the SQLite write.
    """

    def fetch(api_name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        from downloaders.registry import DOWNLOADERS

        spec = API_SPECS[api_name]
        input_spec = spec.get("input", {})
        input_fields = set(input_spec.get("required", [])) | set(input_spec.get("optional", []))
        request_params = {
            key: (
                str(value).replace("-", "")
                if key.endswith("date") and isinstance(value, str)
                else value
            )
            for key, value in params.items()
            if key in input_fields and value is not None
        }
        # Local point-date queries can target range-based endpoints as well;
        # constrain their remote request to that one day.
        if (
            params.get("trade_date") is not None
            and "trade_date" not in input_fields
            and {"start_date", "end_date"} <= input_fields
        ):
            one_day = normalize_date(params["trade_date"]).replace("-", "")
            request_params["start_date"] = one_day
            request_params["end_date"] = one_day
        if any(isinstance(value, (list, tuple, set, dict)) for value in request_params.values()):
            raise ValueError("automatic fallback accepts scalar API parameters only")

        downloader = DOWNLOADERS[api_name](token=None)
        observation_date = params.get("snapshot_date") or params.get("trade_date")
        if observation_date is not None and hasattr(downloader, "_snapshot_date"):
            downloader._snapshot_date = normalize_date(observation_date)
        if params.get("start_date") and params.get("end_date") and "trade_date" in input_fields and "trade_date" not in request_params:
            # Remote daily endpoints do not accept a range in one request;
            # execute one validated request per day and combine the facts.
            start = date.fromisoformat(normalize_date(params["start_date"]))
            end = date.fromisoformat(normalize_date(params["end_date"]))
            all_rows: list[dict[str, Any]] = []
            while start <= end:
                day_params = {**request_params, "trade_date": start.strftime("%Y%m%d")}
                rows, columns = downloader._fetch_with_split(day_params)
                frame = pd.DataFrame(rows, columns=columns)
                frame = downloader.augment(downloader.normalize(frame), day_params)
                all_rows.extend(_records(frame))
                start = date.fromordinal(start.toordinal() + 1)
            return all_rows

        rows, columns = downloader._fetch_with_split(request_params)
        frame = pd.DataFrame(rows, columns=columns)
        frame = downloader.augment(downloader.normalize(frame), request_params)
        return _records(frame)

    return fetch


class QueryService:
    """Query normalized SQLite data before optionally calling a fetch function.

    The fallback is intentionally injected.  Production callers can adapt a
    downloader/Tushare client while tests can provide a deterministic fake
    without network access.
    """

    def __init__(self, database: Database, fallback: Fallback | None = None) -> None:
        self.database = database
        self.fallback = fallback
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def _validate(api_name: str, params: dict[str, Any]) -> None:
        if api_name not in API_MODELS:
            raise ValueError(f"unknown API: {api_name}")
        if not isinstance(params, dict):
            raise TypeError("params must be a dictionary")
        allowed = api_query_fields(api_name)
        unknown = sorted(set(params) - allowed)
        if unknown:
            raise ValueError(f"unsupported query parameter(s) for {api_name}: {', '.join(unknown)}")

        def validate_date(name: str, value: Any) -> None:
            if isinstance(value, (list, tuple, set)):
                raise TypeError(f"{name} must be a single YYYYMMDD or YYYY-MM-DD string")
            values = [value]
            for item in values:
                if not isinstance(item, str):
                    raise TypeError(f"{name} must be a YYYYMMDD or YYYY-MM-DD string")
                try:
                    date.fromisoformat(normalize_date(item))
                except ValueError as exc:
                    raise ValueError(f"invalid {name}: {item}") from exc

        for key, value in params.items():
            if value is None:
                continue
            if key.endswith("date"):
                validate_date(key, value)
        start, end = params.get("start_date"), params.get("end_date")
        if isinstance(start, str) and isinstance(end, str):
            if date.fromisoformat(normalize_date(start)) > date.fromisoformat(normalize_date(end)):
                raise ValueError("start_date cannot be later than end_date")

    def query_models(
        self, api_name: str, params: dict[str, Any], *, allow_fallback: bool = True
    ) -> list[object]:
        self._validate(api_name, params)
        with self.database.session() as session:
            result = list(session.scalars(rows_for_params(session, api_name, params)))
            if result:
                return result

            scope_json, scope_hash = normalized_scope(params)
            empty = session.scalar(
                select(RequestCache).where(
                    RequestCache.api_name == api_name,
                    RequestCache.params_hash == scope_hash,
                )
            )
            if empty or not allow_fallback or self.fallback is None:
                return []

            try:
                rows = self.fallback(api_name, params)
            except Exception:
                self.logger.exception("fallback failed for api=%s params=%s", api_name, params)
                return []
            if rows:
                model = API_MODELS[api_name]
                if getattr(model, "interval_model", False):
                    # Interval rows need the observation date to merge/open/
                    # close validity intervals; do this through the same
                    # repository path used by downloaders.
                    data_date = (
                        params.get("trade_date")
                        or params.get("snapshot_date")
                        or params.get("start_date")
                    )
                    if data_date is None:
                        raise ValueError(
                            f"an observation date is required to cache interval API {api_name}"
                        )
                    self.database._upsert_interval_rows(
                        api_name,
                        pd.DataFrame(rows),
                        str(data_date),
                        params,
                        session,
                    )
                else:
                    observation_date = params.get("snapshot_date") or params.get("trade_date")
                    if observation_date is not None:
                        rows = [
                            {
                                **row,
                                **({
                                    "snapshot_date": observation_date
                                    if "snapshot_date" in model.__table__.columns
                                    and not row.get("snapshot_date")
                                    else row.get("snapshot_date"),
                                    "trade_date": observation_date
                                    if "trade_date" in model.__table__.columns
                                    and not row.get("trade_date")
                                    else row.get("trade_date"),
                                }),
                            }
                            for row in rows
                        ]
                    self.database.upsert_rows(api_name, rows, session)
                session.flush()
                return list(session.scalars(rows_for_params(session, api_name, params)))

            session.add(
                RequestCache(
                    api_name=api_name,
                    params_json=scope_json,
                    params_hash=scope_hash,
                    fetched_at=datetime.now().astimezone(),
                )
            )
            return []

    def query(
        self, api_name: str, params: dict[str, Any], *, allow_fallback: bool = True
    ) -> list[dict[str, Any]]:
        return [model_to_dict(model) for model in self.query_models(api_name, params, allow_fallback=allow_fallback)]


__all__ = ["QueryService", "make_tushare_fallback", "model_to_dict"]
