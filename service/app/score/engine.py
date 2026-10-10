"""Orchestrate feature building, model inference, and persistence."""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from typing import Protocol

from .algorithm import LimitUpAlgorithm, ScoringAlgorithm, default_model_dir
from .features import FactorsLike, FeatureBuilder
from .repository import ScoreRepository
from .types import ScoreCycleResult, ScorePrediction


class ScoreRepositoryLike(Protocol):
    def upsert_scores(
        self,
        trade_date: str,
        strategy_id: str,
        predictions: Sequence[ScorePrediction],
    ) -> int:
        ...

    def board_pool(self, trade_date: str) -> set[str]:
        ...


class ScoreEngine:
    """Run one strategy scoring cycle in the current process."""

    def __init__(
        self,
        algorithm: ScoringAlgorithm,
        repository: ScoreRepositoryLike,
        *,
        features: FeatureBuilder | None = None,
    ) -> None:
        self.algorithm = algorithm
        self.repository = repository
        self._features = features

    @property
    def features(self) -> FeatureBuilder:
        if self._features is None:
            self._features = FeatureBuilder.from_env(
                self.algorithm.required_factors()
            )
        return self._features

    def preload(self) -> None:
        """Load the model and freeze its declared raw factor list."""
        if self._features is None:
            self._features = FeatureBuilder.from_env(
                self.algorithm.required_factors()
            )
        else:
            self.algorithm.preload()

    def run_cycle(
        self,
        factors: FactorsLike,
        trade_date: str,
        *,
        pool: Iterable[str] | None = None,
        persist: bool = True,
    ) -> ScoreCycleResult:
        """Score the full complete universe, then optionally filter by pool."""
        started = time.perf_counter()
        rows, incomplete = self.features.build_rows(factors, trade_date)
        predictions: tuple[ScorePrediction, ...] = ()
        written = 0

        if pool is not None:
            visible = set(pool)
            if not visible:
                elapsed = (time.perf_counter() - started) * 1000.0
                return ScoreCycleResult(0, incomplete, 0, predictions, elapsed)
        else:
            visible = None

        if rows:
            predicted = self.algorithm.score(rows, trade_date)
            if visible is not None:
                predicted = [
                    prediction for prediction in predicted if prediction.symbol in visible
                ]
            predictions = tuple(predicted)

            if persist:
                written = self.repository.upsert_scores(
                    trade_date,
                    self.algorithm.strategy_id,
                    predictions,
                )

        elapsed = (time.perf_counter() - started) * 1000.0
        return ScoreCycleResult(
            rows=len(rows),
            incomplete=incomplete,
            written=written,
            predictions=predictions,
            elapsed_ms=elapsed,
        )


def build_default_score_engine(
    model_dir: str | None = None,
    db_path: str | None = None,
) -> ScoreEngine:
    """Build the sole confirmed strategy, ``limit_up_v1``."""
    algorithm = LimitUpAlgorithm(model_dir or default_model_dir())
    return ScoreEngine(
        algorithm=algorithm,
        repository=ScoreRepository(db_path or ""),
        features=None,
    )
