"""Project configuration loading.

The checked-in ``config.toml`` contains safe local defaults. Secrets such as
the Tushare token remain environment-only; ``TUSHARE_DATABASE_URL`` can
override the configured database URL for tests or deployments.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - supported on Python < 3.11
    tomllib = None  # type: ignore[assignment]


PROJECT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_ROOT / "config.toml"
DEFAULT_DATABASE_URL = "sqlite:///data/tushare.db"


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    config_path = Path(path or os.environ.get("TUSHARE_CONFIG_FILE", CONFIG_PATH))
    if not config_path.exists():
        return {}
    if tomllib is None:
        raise RuntimeError("Python 3.11+ is required to read config.toml")
    with config_path.open("rb") as handle:
        value = tomllib.load(handle)
    return value if isinstance(value, dict) else {}


def database_url(value: str | None = None) -> str:
    """Resolve database URL: explicit argument, environment, TOML, default."""

    if value:
        return value
    if configured := os.environ.get("TUSHARE_DATABASE_URL"):
        return configured
    configured = load_config().get("database", {}).get("url")
    return str(configured or DEFAULT_DATABASE_URL)


__all__ = ["CONFIG_PATH", "DEFAULT_DATABASE_URL", "database_url", "load_config"]
