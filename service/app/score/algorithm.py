"""Scoring algorithm contract and the local limit_up implementation."""

from __future__ import annotations

import logging
from pathlib import Path
from threading import RLock
from typing import Any, Protocol

from .types import STRATEGY_ID_LIMIT_UP_V1, ScorePrediction

logger = logging.getLogger(__name__)

_LOCKS_GUARD = RLock()
_LOCKS_BY_MODEL_DIR: dict[str, RLock] = {}


def default_model_dir() -> Path:
    """Return the locally unpacked model directory."""
    return Path(__file__).resolve().parent / "model"


def _normalize_model_dir(model_dir: str | Path | None = None) -> Path:
    """Resolve aliases so one physical model directory has one lock."""
    path = Path(model_dir) if model_dir is not None else default_model_dir()
    return path.expanduser().resolve()


def _lock_for(model_dir: str | Path | None) -> RLock:
    """Return a process-wide lock shared by model directory."""
    key = str(_normalize_model_dir(model_dir))
    with _LOCKS_GUARD:
        return _LOCKS_BY_MODEL_DIR.setdefault(key, RLock())


class ScoringAlgorithm(Protocol):
    """Minimal interface for an in-process strategy algorithm."""

    strategy_id: str
    version: str

    def required_factors(self) -> list[str]:
        """Return required raw factor columns."""
        ...

    def score(
        self,
        rows: list[dict[str, Any]],
        trade_date: str,
    ) -> list[ScorePrediction]:
        """Score all complete rows."""
        ...


class LimitUpAlgorithm:
    """Adapter for the locally unpacked limit_up model."""

    strategy_id = STRATEGY_ID_LIMIT_UP_V1
    version = "1"

    def __init__(self, model_dir: str | Path | None = None) -> None:
        self.model_dir = _normalize_model_dir(model_dir)
        self._model: Any | None = None
        self._required_factors: list[str] | None = None
        self._lock = _lock_for(model_dir)

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def preload(self) -> None:
        """Load the model once, sharing a lock across engine restarts."""
        with self._lock:
            if self._model is not None:
                return

            from .limit_up.predict import get_model
            from .limit_up.preprocess import CROSS_FEATURE_NAMES

            model = get_model(str(self.model_dir))
            cross = set(CROSS_FEATURE_NAMES)
            self._model = model
            self._required_factors = [
                column for column in model.feature_names if column not in cross
            ]
            logger.info(
                "limit_up model loaded model_dir=%s features=%d raw_factors=%d",
                self.model_dir,
                len(model.feature_names),
                len(self._required_factors),
            )

    def required_factors(self) -> list[str]:
        self.preload()
        assert self._required_factors is not None
        return list(self._required_factors)

    def score(
        self,
        rows: list[dict[str, Any]],
        trade_date: str,
    ) -> list[ScorePrediction]:
        if not rows:
            return []

        import pandas as pd

        # The process-wide lock covers load and inference, including live/replay
        # restarts while an old asyncio.to_thread worker is still running.
        with self._lock:
            self.preload()
            assert self._model is not None

            for row in rows:
                row.setdefault("date", int(trade_date))
            output = self._model.predict(pd.DataFrame(rows), skip_invalid=True)
            if len(output) != len(rows):
                logger.warning(
                    "limit_up prediction row count mismatch input=%d output=%d",
                    len(rows),
                    len(output),
                )

            return [
                ScorePrediction(
                    symbol=str(item["symbol"]),
                    score=float(item["next_open_to_limit_rank"]),
                    seal_prob=float(item["prob_limit_close"]),
                )
                for _, item in output.iterrows()
            ]
