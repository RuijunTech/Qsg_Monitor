"""SQLAlchemy models for the 22 Tushare APIs.

The model catalogue is generated from ``docs/api_specs.json`` so that the
database schema follows the same public API inventory as the downloaders.  A
small set of catalogue/member APIs intentionally use validity intervals
instead of one row per daily snapshot; those overrides are declared below.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import DateTime, Float, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base shared by all business and bookkeeping models."""


class RequestCache(Base):
    __tablename__ = "request_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_name: Mapped[str] = mapped_column(String(64), nullable=False)
    params_json: Mapped[str] = mapped_column(String, nullable=False)
    params_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("api_name", "params_hash", name="uq_request_cache_api_hash"),
        Index("ix_request_cache_api_name", "api_name"),
    )


class DownloadProgress(Base):
    """Idempotency/checkpoint records for one API/scope/date unit."""

    __tablename__ = "download_progress"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_name: Mapped[str] = mapped_column(String(64), nullable=False)
    request_scope: Mapped[str] = mapped_column(String, nullable=False, default="{}")
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    data_date: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "api_name", "scope_hash", "data_date", name="uq_download_progress_unit"
        ),
        Index("ix_download_progress_lookup", "api_name", "data_date", "status"),
    )


# APIs whose business rows describe validity rather than a daily fact.
INTERVAL_API_FIELDS: dict[str, list[str]] = {
    "ths_index": ["ts_code", "name", "exchange", "list_date", "type", "start_date", "end_date", "last_seen_date"],
    "dc_index": ["ts_code", "name", "idx_type", "start_date", "end_date", "last_seen_date"],
    "tdx_index": ["ts_code", "name", "idx_type", "start_date", "end_date", "last_seen_date"],
    "ths_member": ["ts_code", "con_code", "con_name", "start_date", "end_date", "last_seen_date"],
    "dc_member": ["ts_code", "con_code", "name", "start_date", "end_date", "last_seen_date"],
    "tdx_member": ["ts_code", "con_code", "con_name", "start_date", "end_date", "last_seen_date"],
}

INTERVAL_UNIQUE_KEYS: dict[str, tuple[str, ...]] = {
    "ths_index": ("ts_code", "start_date"),
    "dc_index": ("ts_code", "idx_type", "start_date"),
    # TDX can expose the same board code in more than one category.  Keep the
    # category in the interval identity just as DC does.
    "tdx_index": ("ts_code", "idx_type", "start_date"),
    "ths_member": ("ts_code", "con_code", "start_date"),
    "dc_member": ("ts_code", "con_code", "start_date"),
    "tdx_member": ("ts_code", "con_code", "start_date"),
}

SNAPSHOT_APIS = {"hm_list"}

REQUEST_CONTEXT_FIELDS: dict[str, list[str]] = {
    "limit_list_ths": ["request_market"],
    "limit_list_d": ["request_exchange"],
    "stk_auction": ["request_ts_type"],
    "ths_hot": ["request_market", "request_is_new"],
    "dc_hot": ["request_market", "request_hot_type", "request_is_new"],
    "kpl_list": ["request_tag"],
}

UNIQUE_KEYS: dict[str, tuple[str, ...]] = {
    "top_list": ("trade_date", "ts_code", "reason"),
    "top_inst": ("trade_date", "ts_code", "exalter", "side", "reason"),
    "limit_list_ths": ("trade_date", "ts_code", "limit_type", "request_market"),
    "limit_list_d": ("trade_date", "ts_code", "limit", "request_exchange"),
    "limit_step": ("trade_date", "ts_code", "nums"),
    "limit_cpt_list": ("trade_date", "ts_code"),
    "ths_daily": ("trade_date", "ts_code"),
    "dc_daily": ("trade_date", "ts_code"),
    "stk_auction": ("trade_date", "ts_code", "request_ts_type"),
    "hm_list": ("snapshot_date", "name"),
    "hm_detail": ("trade_date", "ts_code", "hm_name", "hm_orgs"),
    "ths_hot": ("trade_date", "rank_time", "data_type", "ts_code", "request_market", "request_is_new"),
    "dc_hot": ("trade_date", "rank_time", "data_type", "ts_code", "request_market", "request_hot_type", "request_is_new"),
    "tdx_daily": ("trade_date", "ts_code"),
    "kpl_list": ("trade_date", "ts_code", "request_tag"),
    "kpl_concept_cons": ("trade_date", "ts_code", "con_code"),
}


def _load_specs() -> list[dict[str, Any]]:
    path = Path(__file__).resolve().parent / "docs" / "api_specs.json"
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)["apis"]


API_SPECS: dict[str, dict[str, Any]] = {
    spec["api"]: spec for spec in _load_specs()
}


def api_query_fields(api_name: str) -> set[str]:
    """Return public fields accepted by the local query service.

    API input/output fields are both useful query dimensions. ``start_date``
    and ``end_date`` are additionally accepted as local range predicates for
    interval tables even when the remote endpoint exposes only ``trade_date``.
    """

    spec = API_SPECS[api_name]
    input_spec = spec.get("input", {})
    return {
        *input_spec.get("required", []),
        *input_spec.get("optional", []),
        *spec.get("output", []),
        *INTERVAL_API_FIELDS.get(api_name, []),
        "start_date",
        "end_date",
        # Local query context accepted for every API. For interval tables it
        # is the point-in-time predicate; for snapshot/fact tables it maps to
        # the corresponding stored date column.
        "trade_date",
        "snapshot_date",
    }


def _attribute_name(field: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_]", "_", field)
    if not value or value[0].isdigit():
        value = f"field_{value}"
    return value


def _column_type(field: str):
    lower = field.lower()
    # Keep identifiers, labels, dates and enumerations textual even when a
    # short substring (for example ``pe`` in ``idx_type``) resembles a
    # numeric-field token.
    if (
        field in {
            "ts_code", "con_code", "trade_date", "snapshot_date", "start_date",
            "end_date", "last_seen_date", "name", "con_name", "ts_name",
            "exchange", "type", "idx_type", "leading", "leading_code", "level",
            "reason", "side", "status", "tag", "theme", "category", "industry",
            "description", "desc", "orgs", "hm_name", "hm_orgs", "data_type",
            "rank_time", "rise", "up_stat", "limit", "limit_type", "market_type",
            "request_market", "request_hot_type", "request_is_new", "request_exchange",
            "request_ts_type", "request_tag", "is_new", "lu_desc", "ld_desc", "pe", "pb",
        }
        or lower.endswith("_date")
        or lower.endswith("_code")
    ):
        return String
    if field in {"count", "rank", "open_num", "up_num", "down_num", "idx_count", "cons_nums", "up_nums", "days"} or lower.endswith("_num"):
        return Integer
    if any(token in lower for token in ("pct", "price", "amount", "value", "mv", "share", "vol", "rate", "change", "buy", "sell", "net", "swing", "ratio", "weight", "close", "open", "high", "low", "pe", "pb")):
        return Float
    return String


def _class_name(api_name: str) -> str:
    return "".join(part.capitalize() for part in api_name.split("_"))


def _build_model(spec: dict[str, Any]):
    api_name = spec["api"]
    if api_name in INTERVAL_API_FIELDS:
        fields = INTERVAL_API_FIELDS[api_name]
        unique = INTERVAL_UNIQUE_KEYS[api_name]
    else:
        fields = list(spec.get("output", []))
        fields.extend(REQUEST_CONTEXT_FIELDS.get(api_name, []))
        if api_name in SNAPSHOT_APIS and "snapshot_date" not in fields:
            fields.insert(0, "snapshot_date")
        unique = UNIQUE_KEYS.get(api_name, tuple(field for field in fields if field in {"trade_date", "snapshot_date", "ts_code"}))

    attrs: dict[str, Any] = {"__tablename__": api_name, "__module__": __name__}
    attrs["id"] = mapped_column(Integer, primary_key=True, autoincrement=True)
    for field in fields:
        col_type = _column_type(field)
        nullable = field not in {"ts_code", "trade_date", "snapshot_date", "start_date", "con_code"}
        if field == "end_date" or field == "last_seen_date":
            nullable = True
        attrs[_attribute_name(field)] = mapped_column(col_type, nullable=nullable, name=field)

    attrs["source_api"] = mapped_column(String(64), nullable=False, default=api_name)
    attrs["ingest_time"] = mapped_column(DateTime(timezone=True), nullable=False)
    attrs["schema_version"] = mapped_column(String(64), nullable=False, default="v1")

    indexes = [Index(f"ix_{api_name}_ts_code", "ts_code")] if "ts_code" in fields else []
    for date_field in ("trade_date", "snapshot_date", "start_date", "end_date"):
        if date_field in fields:
            indexes.append(Index(f"ix_{api_name}_{date_field}", date_field))
    # Interval lookups always constrain a code and a validity date.  A single
    # covering index keeps point-in-time queries efficient while the separate
    # date indexes above remain useful for range scans and administration.
    if api_name in INTERVAL_API_FIELDS and "ts_code" in fields:
        interval_index_fields = ["ts_code"]
        if "idx_type" in fields:
            interval_index_fields.append("idx_type")
        interval_index_fields.extend(["start_date", "end_date"])
        indexes.append(Index(f"ix_{api_name}_validity", *interval_index_fields))
    valid_unique = tuple(field for field in unique if field in fields)
    table_args: list[Any] = [*indexes]
    if valid_unique:
        table_args.append(UniqueConstraint(*valid_unique, name=f"uq_{api_name}_{'_'.join(valid_unique)}"))
    attrs["__table_args__"] = tuple(table_args)
    model = type(_class_name(api_name), (Base,), attrs)
    model.api_name = api_name
    model.business_fields = tuple(fields)
    model.interval_model = api_name in INTERVAL_API_FIELDS
    return model


API_MODELS: dict[str, type[Base]] = {}
for _spec in API_SPECS.values():
    _model = _build_model(_spec)
    API_MODELS[_spec["api"]] = _model
    globals()[_model.__name__] = _model


def model_for_api(api_name: str) -> type[Base]:
    try:
        return API_MODELS[api_name]
    except KeyError as exc:
        raise ValueError(f"unknown API: {api_name}") from exc


__all__ = [
    "Base",
    "RequestCache",
    "DownloadProgress",
    "API_SPECS",
    "SNAPSHOT_APIS",
    "API_MODELS",
    "api_query_fields",
    "model_for_api",
    *[model.__name__ for model in API_MODELS.values()],
]
