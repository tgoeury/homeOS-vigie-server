"""Scoring de palier 0 embarqué : `HabitProfile` seul, sans entraînement ni lab.

Le score brut mesure l'écart aux habitudes du capteur :

- à l'ouverture, la rareté d'une activation sur ce créneau *par rapport au rythme
  propre du capteur* (un capteur rarement utilisé n'est pas anormal en soi) ;
- tant que c'est ouvert, la rareté de l'état à cette heure et le rang de la durée.

Il est ensuite converti en `p ∈ [0;1]` par la fonction de répartition empirique des
scores passés (« plus inhabituel que p % de l'historique »), puis seuillé. Le seuil
respecte un budget d'alertes par jour et un plancher absolu : sans plancher, le budget
serait consommé chaque jour même quand rien d'inhabituel ne se produit.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

RATIO_SCALE = 1.5
N_KNOTS = 101
MODEL_VERSION = "builtin-habit-0"


def baseline_raw(f: Mapping[str, float]) -> float:
    """Score brut dans [0;1] à partir des features d'habitude."""
    if f["obs_kind"] < 0.5:  # transition
        return math.exp(-RATIO_SCALE * f["habit_activation_ratio"])
    rarity = 1.0 - f["habit_active_rate"]
    return 0.5 * rarity + 0.5 * f["habit_duration_pct"]


@dataclass(frozen=True, slots=True)
class ScoreResult:
    score: float  # p calibré dans [0;1]
    raw: float
    threshold: float  # seuil exprimé dans l'échelle de p
    alert: bool
    model_version: str = MODEL_VERSION


@dataclass(frozen=True, slots=True)
class BaselineScorer:
    """Calibration (quantiles des scores bruts passés) et seuil."""

    knots: tuple[float, ...]  # N_KNOTS quantiles croissants des scores bruts
    raw_threshold: float
    n_calibration: int = 0

    @classmethod
    def default(cls, min_raw: float = 0.85) -> BaselineScorer:
        """Sans historique : calibration identité, seuil au plancher."""
        return cls(tuple(np.linspace(0.0, 1.0, N_KNOTS).tolist()), min_raw, 0)

    @classmethod
    def calibrate(
        cls,
        raw_scores: Sequence[float],
        episode_max_raw: Sequence[float],
        *,
        days: float,
        budget_per_day: float,
        min_raw: float,
    ) -> BaselineScorer:
        """Ajuste la calibration et le seuil sur un rejeu de l'historique.

        `episode_max_raw` : score brut maximal de chaque épisode rejoué. Une alerte par
        épisode au plus, donc le budget se compte en épisodes.
        """
        if len(raw_scores) < 50 or days <= 0:
            return cls.default(min_raw)
        knots = np.quantile(np.asarray(raw_scores, dtype=np.float64), np.linspace(0, 1, N_KNOTS))
        knots = np.maximum.accumulate(knots)
        allowed = max(1, round(budget_per_day * days))
        ordered = np.sort(np.asarray(episode_max_raw, dtype=np.float64))[::-1]
        budget_threshold = float(ordered[allowed]) if len(ordered) > allowed else 0.0
        return cls(
            tuple(float(k) for k in knots),
            max(min_raw, budget_threshold),
            len(raw_scores),
        )

    def _cdf(self, raw: float) -> float:
        return float(np.interp(raw, self.knots, np.linspace(0.0, 1.0, N_KNOTS)))

    def score(self, features: Mapping[str, float], sensitivity: float = 0.0) -> ScoreResult:
        """`sensitivity` ∈ [-1;1] décale le seuil : positif = plus d'alertes."""
        raw = baseline_raw(features)
        raw_threshold = min(0.999, max(0.0, self.raw_threshold - 0.1 * sensitivity))
        return ScoreResult(
            score=self._cdf(raw),
            raw=raw,
            threshold=self._cdf(raw_threshold),
            alert=raw >= raw_threshold,
        )
