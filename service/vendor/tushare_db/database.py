"""Database and interval-query helpers for the SQLite data store."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import Engine, and_, create_engine, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import Session, sessionmaker
import pandas as pd

from config import DEFAULT_DATABASE_URL, database_url as configured_database_url
from models import API_MODELS, Base, DownloadProgress, INTERVAL_API_FIELDS, RequestCache, model_for_api

INTERVAL_SCHEMA_VERSIONS = {
    "ths_index": "v2-interval-catalog",
    "dc_index": "v2-interval-catalog",
    "tdx_index": "v2-interval-catalog",
    "ths_member": "v2-interval-history",
    "dc_member": "v2-interval-history",
    "tdx_member": "v2-interval-history",
}


def create_database_engine(database_url: str | None = None) -> Engine:
    """Create a SQLite engine with settings suitable for downloader workers."""

    url = configured_database_url(database_url)
    # SQLite does not create parent directories.  Make the project-local
    # ``data`` directory (or the parent of an explicit file URL) before the
    # first connection so a fresh checkout can run migrations directly.
    if url.startswith("sqlite:///") and not url.endswith(":memory:"):
        sqlite_path = url.removeprefix("sqlite:///")
        Path(sqlite_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine_kwargs = {"future": True, "connect_args": connect_args}
    # Avoid keeping idle SQLite file handles in a pool. This is especially
    # important on Windows where a temporary database cannot be removed while
    # a pooled connection remains open.
    if url.startswith("sqlite") and not url.endswith(":memory:"):
        engine_kwargs["poolclass"] = NullPool
    return create_engine(url, **engine_kwargs)


def make_session_factory(database_url: str | None = None):
    return sessionmaker(bind=create_database_engine(database_url), expire_on_commit=False)


def normalize_date(value: Any) -> str:
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value


def normalized_scope(params: dict[str, Any]) -> tuple[str, str]:
    """Return canonical scope JSON and its stable hash."""

    normalized = {
        key: normalize_date(value) if key.endswith("date") and value is not None else value
        for key, value in params.items()
        if value is not None
    }
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return payload, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def interval_predicate(model, query_date: str):
    """Filter a validity-interval model to records active on one date."""

    query_date = normalize_date(query_date)
    return and_(
        model.start_date <= query_date,
        or_(model.end_date.is_(None), model.end_date >= query_date),
    )


def interval_overlap_predicate(model, start_date: str, end_date: str):
    """Filter a validity-interval model to records overlapping a date range."""

    start_date, end_date = normalize_date(start_date), normalize_date(end_date)
    return and_(
        model.start_date <= end_date,
        or_(model.end_date.is_(None), model.end_date >= start_date),
    )


class Database:
    """Small repository facade used by downloaders and query services."""

    def __init__(self, database_url: str | None = None) -> None:
        self.engine = create_database_engine(database_url)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)

    def dispose(self) -> None:
        """Release pooled connections (useful for temporary DBs/tests)."""

        self.engine.dispose()

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self.sessions()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def upsert_rows(self, api_name: str, rows: list[dict[str, Any]], session: Session) -> int:
        """Idempotently persist normalized business rows in the caller's transaction."""

        if not rows:
            return 0
        model = model_for_api(api_name)
        columns = {column.name for column in model.__table__.columns}
        now = datetime.now().astimezone()
        values = []
        for row in rows:
            value = {
                key: self._clean_value(data)
                for key, data in row.items()
                if key in columns
            }
            # Snapshot/date context is part of the normalized business key.
            # Snapshot-only APIs (for example hm_list) do not return the
            # date themselves, so the downloader's observation date supplies
            # it at write time.
            if "snapshot_date" in columns and value.get("snapshot_date") is None:
                observation_date = row.get("data_date")
                if observation_date is None:
                    raise ValueError(
                        f"snapshot_date is required when inserting {api_name} rows"
                    )
                value["snapshot_date"] = normalize_date(observation_date)
            if "trade_date" in columns and value.get("trade_date") is None and row.get("data_date"):
                value["trade_date"] = normalize_date(row["data_date"])
            for key in value:
                if key.endswith("_date") and value.get(key):
                    value[key] = normalize_date(value[key])
            value.setdefault("source_api", api_name)
            value.setdefault("ingest_time", now)
            value.setdefault("schema_version", "v1")
            values.append(value)

        unique = next(
            (constraint for constraint in model.__table__.constraints if constraint.__class__.__name__ == "UniqueConstraint"),
            None,
        )
        if unique is None:
            session.execute(insert(model).values(values))
            return len(values)
        key_columns = [column.name for column in unique.columns]
        statement = insert(model).values(values)
        updated = {
            column.name: getattr(statement.excluded, column.name)
            for column in model.__table__.columns
            if column.name not in {"id", *key_columns}
        }
        session.execute(statement.on_conflict_do_update(index_elements=key_columns, set_=updated))
        return len(values)

    @staticmethod
    def _clean_value(value: Any) -> Any:
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        return value

    @staticmethod
    def _row_scope(api_name: str, row: Any, params: dict[str, Any]) -> bool:
        """Whether an existing interval row is covered by a request scope."""

        for key in ("idx_type", "ts_code", "con_code", "name"):
            requested = params.get(key)
            if requested is None:
                continue
            values = requested if isinstance(requested, (list, tuple, set)) else [requested]
            if str(getattr(row, key, "")) not in {str(value) for value in values}:
                return False
        return True

    def _upsert_interval_rows(
        self,
        api_name: str,
        frame: pd.DataFrame,
        data_date: str,
        request_params: dict[str, Any],
        session: Session,
    ) -> int:
        model = model_for_api(api_name)
        # A successful empty snapshot still proves that no rows in its scope
        # are currently present; closure is handled after row processing.
        if frame is None:
            frame = pd.DataFrame()
        source_fields = set(frame.columns)
        identity_fields = [field for field in ("ts_code", "idx_type", "con_code") if field in model.business_fields]
        static_fields = [field for field in model.business_fields if field not in {"start_date", "end_date", "last_seen_date"}]
        seen_identities: set[tuple[Any, ...]] = set()
        now = datetime.now().astimezone()

        def value(row: Any, field: str) -> Any:
            if field in source_fields:
                return self._clean_value(row[field])
            # API augmenters use the public context name; ORM columns use the
            # request_* names to keep independently filtered requests distinct.
            aliases = {
                "request_market": "market",
                "request_hot_type": "hot_type",
                "request_is_new": "is_new",
                "request_exchange": "exchange",
                "request_ts_type": "ts_type",
                "request_tag": "tag",
            }
            alias = aliases.get(field)
            return self._clean_value(row[alias]) if alias in source_fields else self._clean_value(request_params.get(field))

        for _, row in frame.iterrows():
            identity = tuple(value(row, field) for field in identity_fields)
            if any(item is None for item in identity):
                continue
            observed_date = normalize_date(value(row, "trade_date") or data_date)
            seen_identities.add(identity)
            if api_name == "ths_index":
                start = normalize_date(value(row, "list_date") or data_date)
                end = normalize_date(value(row, "out_date")) if value(row, "out_date") else None
            elif api_name == "ths_member":
                start = normalize_date(value(row, "in_date") or data_date)
                end = normalize_date(value(row, "out_date")) if value(row, "out_date") else None
            else:
                start = observed_date
                end = None
            static = {
                field: (
                    normalize_date(value(row, field))
                    if field.endswith("_date") and value(row, field)
                    else value(row, field)
                )
                for field in static_fields
                if field not in {"start_date", "end_date", "last_seen_date"}
            }
            # Do not carry API daily fields into a compact interval model.
            static["start_date"] = start
            static["end_date"] = end
            static["last_seen_date"] = observed_date
            static["source_api"] = api_name
            static["ingest_time"] = now
            static["schema_version"] = INTERVAL_SCHEMA_VERSIONS.get(api_name, "v1")

            filters = [getattr(model, field) == item for field, item in zip(identity_fields, identity)]
            open_row = session.scalar(select(model).where(*filters, model.end_date.is_(None)))
            if open_row is not None:
                same_static = all(self._clean_value(getattr(open_row, field)) == self._clean_value(static.get(field)) for field in static_fields if field not in {"start_date", "end_date", "last_seen_date"})
                explicit_start = value(row, "list_date") if api_name == "ths_index" else value(row, "in_date") if api_name == "ths_member" else None
                can_extend = (
                    api_name not in {"ths_index", "ths_member"}
                    or self._clean_value(open_row.start_date) == start
                    or explicit_start is None
                )
                if same_static and can_extend:
                    for field, item in static.items():
                        if field != "start_date":
                            setattr(open_row, field, item)
                    continue
                # THS gives the membership/listing date explicitly. Metadata
                # corrections with the same list date do not start a new
                # membership interval and must not conflict with its unique
                # ``ts_code + start_date`` key.
                if api_name == "ths_index" and self._clean_value(open_row.start_date) == start:
                    for field, item in static.items():
                        if field != "start_date":
                            setattr(open_row, field, item)
                    continue
                # A forced rerun of the same observation date may return a
                # corrected label. Keep the original interval key and update
                # that row instead of creating a duplicate start date.
                if self._clean_value(open_row.last_seen_date) == observed_date:
                    for field, item in static.items():
                        if field != "start_date":
                            setattr(open_row, field, item)
                    continue
                if open_row.last_seen_date:
                    open_row.end_date = open_row.last_seen_date

            # THS ``list_date`` is the original listing date.  A board that
            # disappears and later reappears must get a new interval row; if
            # the old closed row already uses that date, anchor the re-entry
            # at the current observation to satisfy the interval unique key.
            if end is None and session.scalar(
                select(model).where(*filters, model.start_date == start)
            ) is not None:
                start = normalize_date(data_date)
                static["start_date"] = start

            # A supplied historical interval (THS member out_date) may already
            # exist; update it rather than adding a duplicate snapshot row.
            closed = session.scalar(select(model).where(*filters, model.start_date == start, model.end_date == end))
            if closed is not None:
                for field, item in static.items():
                    setattr(closed, field, item)
            else:
                session.add(model(**static))

        # A successful snapshot (including an empty one) closes open rows in
        # its requested scope that disappeared.  Failed/partial snapshots do
        # not call this method and therefore cannot close history.
        open_rows = session.scalars(select(model).where(model.end_date.is_(None))).all()
        for old in open_rows:
            old_identity = tuple(self._clean_value(getattr(old, field)) for field in identity_fields)
            if self._row_scope(api_name, old, request_params) and old_identity not in seen_identities and old.last_seen_date:
                old.end_date = old.last_seen_date
        return len(seen_identities)

    def save_frame(
        self,
        api_name: str,
        data_date: str,
        frame: pd.DataFrame,
        request_params: dict[str, Any] | None = None,
    ) -> int:
        """Persist one completed downloader batch and mark its progress."""

        request_params = request_params or {}
        with self.session() as session:
            if api_name in INTERVAL_API_FIELDS:
                count = self._upsert_interval_rows(api_name, frame, data_date, request_params, session)
            else:
                rows = [] if frame is None or frame.empty else frame.where(pd.notna(frame), None).to_dict("records")
                aliases = {
                    "request_market": "market",
                    "request_hot_type": "hot_type",
                    "request_is_new": "is_new",
                    "request_exchange": "exchange",
                    "request_ts_type": "ts_type",
                    "request_tag": "tag",
                }
                for row in rows:
                    row["data_date"] = data_date
                    for target, source in aliases.items():
                        if target not in row or row[target] is None:
                            row[target] = row.get(source, request_params.get(source, request_params.get(target)))
                count = self.upsert_rows(api_name, rows, session)
            self.mark_progress(session, api_name, request_params, data_date, "success", row_count=count)
            return count

    def mark_progress(
        self,
        session: Session,
        api_name: str,
        request_params: dict[str, Any],
        data_date: str,
        status: str,
        *,
        row_count: int | None = None,
        error_message: str | None = None,
    ) -> None:
        scope, scope_hash = normalized_scope(request_params)
        now = datetime.now().astimezone()
        values = {
            "api_name": api_name,
            "request_scope": scope,
            "scope_hash": scope_hash,
            "data_date": normalize_date(data_date),
            "status": status,
            "row_count": row_count,
            "started_at": now if status == "running" else None,
            "finished_at": now if status in {"success", "failed"} else None,
            "error_message": error_message,
        }
        statement = insert(DownloadProgress).values(values)
        session.execute(
            statement.on_conflict_do_update(
                index_elements=["api_name", "scope_hash", "data_date"],
                set_={
                    "request_scope": statement.excluded.request_scope,
                    "status": statement.excluded.status,
                    "row_count": statement.excluded.row_count,
                    # A terminal update does not carry a new start time;
                    # preserve the timestamp written by the running state.
                    "started_at": func.coalesce(
                        statement.excluded.started_at, DownloadProgress.started_at
                    ),
                    "finished_at": statement.excluded.finished_at,
                    "error_message": statement.excluded.error_message,
                },
            )
        )

    def is_complete(self, api_name: str, request_params: dict[str, Any], data_date: str) -> bool:
        _, scope_hash = normalized_scope(request_params)
        with self.session() as session:
            record = session.scalar(
                select(DownloadProgress.status).where(
                    DownloadProgress.api_name == api_name,
                    DownloadProgress.scope_hash == scope_hash,
                    DownloadProgress.data_date == normalize_date(data_date),
                )
            )
        return record == "success"

    def distinct_values(
        self,
        api_name: str,
        field: str,
        *,
        query_date: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[str]:
        """Read a distinct code universe from normalized SQLite data."""

        model = model_for_api(api_name)
        column = getattr(model, field, None)
        if column is None:
            raise ValueError(f"{field!r} is not a column of {api_name}")
        predicates = []
        if getattr(model, "interval_model", False) and query_date:
            predicates.append(interval_predicate(model, query_date))
        for key, value in (filters or {}).items():
            filter_column = getattr(model, key, None)
            if filter_column is not None and value is not None:
                predicates.append(filter_column == value)
        with self.session() as session:
            values = session.scalars(select(column).where(*predicates).distinct()).all()
        return sorted({str(value) for value in values if value is not None and str(value).strip()})


def rows_for_params(session: Session, api_name: str, params: dict[str, Any]):
    """Build the SQLite query used by the query service and tests."""

    model = model_for_api(api_name)
    filters = []
    start_date = params.get("start_date")
    end_date = params.get("end_date")
    point_date = params.get("trade_date") or params.get("snapshot_date")
    if getattr(model, "interval_model", False):
        if start_date or end_date:
            # A single boundary is a point-in-time interval lookup; two
            # boundaries return every record whose validity overlaps them.
            filters.append(
                interval_overlap_predicate(
                    model, start_date or end_date, end_date or start_date
                )
            )
        elif point_date:
            filters.append(interval_predicate(model, point_date))
    else:
        # Daily facts use an inclusive date range on trade_date; static
        # snapshots use the analogous snapshot_date column.
        date_column = getattr(model, "trade_date", None)
        if date_column is None:
            date_column = getattr(model, "snapshot_date", None)
        if date_column is not None and start_date and end_date:
            filters.append(date_column >= normalize_date(start_date))
            filters.append(date_column <= normalize_date(end_date))
        elif date_column is not None and point_date:
            filters.append(date_column == normalize_date(point_date))
    # Public request dimensions are stored with a ``request_`` prefix on
    # business rows so that they cannot collide with similarly named API
    # output fields. Translate them back when building query predicates.
    aliases = {
        "market": "request_market",
        "hot_type": "request_hot_type",
        "is_new": "request_is_new",
        "exchange": "request_exchange",
        "ts_type": "request_ts_type",
        "tag": "request_tag",
    }
    for key, value in params.items():
        if key in {"start_date", "end_date", "trade_date", "snapshot_date"}:
            continue
        target_key = aliases.get(key, key)
        column = getattr(model, target_key, None)
        if column is None and target_key != key:
            column = getattr(model, key, None)
        if column is not None and value is not None:
            normalized = normalize_date(value) if key.endswith("date") else value
            if isinstance(normalized, (list, tuple, set)):
                filters.append(column.in_(list(normalized)))
            else:
                filters.append(column == normalized)
    return select(model).where(*filters)


__all__ = [
    "Database",
    "DEFAULT_DATABASE_URL",
    "create_database_engine",
    "make_session_factory",
    "normalize_date",
    "normalized_scope",
    "interval_predicate",
    "interval_overlap_predicate",
    "rows_for_params",
]
