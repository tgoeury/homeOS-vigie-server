"""Schéma de features v1 — l'unique implémentation, pour l'entraînement et le service.

Le schéma ne contient aucune colonne par capteur : l'identité d'un capteur passe par
ses statistiques d'habitude. Un modèle reste donc valide quand on ajoute un capteur.

Un schéma publié est immuable : toute évolution crée `FEATURES_V2`, sans toucher à v1.
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from vigie_core.habit import HabitProfile
from vigie_core.history import HouseHistory
from vigie_core.solar import sun_elevation_deg
from vigie_core.types import ObservationKind, SensorKind

SCHEMA_VERSION = 1
SEASON_GATE_DAYS = 400  # en dessous, les features annuelles sont neutralisées
_LONG_AGO_S = 30 * 86400.0
_WEATHER_MAX_AGE_S = 3 * 3600.0

# (nom, valeur d'imputation). L'ordre fait partie du schéma.
FEATURES_V1: tuple[tuple[str, float], ...] = (
    ("tod_sin", 0.0),
    ("tod_cos", 0.0),
    ("dow_sin", 0.0),
    ("dow_cos", 0.0),
    ("is_weekend", 0.0),
    ("sun_elevation_deg", 0.0),
    ("is_dark", 0.0),
    ("doy_sin", 0.0),
    ("doy_cos", 0.0),
    ("obs_kind", 0.0),
    ("elapsed_active_s_log", 0.0),
    ("activations_1h", 0.0),
    ("activations_24h", 0.0),
    ("since_prev_activation_s_log", math.log1p(_LONG_AGO_S)),
    ("since_prev_deactivation_s_log", math.log1p(_LONG_AGO_S)),
    ("habit_active_rate", 0.05),
    ("habit_activation_rate", 0.1),
    ("habit_activation_ratio", 1.0),
    ("habit_duration_pct", 0.5),
    ("habit_n_obs_log", 0.0),
    ("others_active_count", 0.0),
    ("others_active_frac", 0.0),
    ("house_transitions_30m", 0.0),
    ("since_any_transition_s_log", math.log1p(_LONG_AGO_S)),
    ("context_active_count", 0.0),
    ("outdoor_temp_c", 12.0),
    ("outdoor_temp_delta_24h", 0.0),
    ("outdoor_humidity", 70.0),
    ("wind_speed", 5.0),
    ("is_raining", 0.0),
    ("weather_missing", 1.0),
    ("kind_door_exterior", 0.0),
    ("kind_door_interior", 0.0),
    ("kind_window", 0.0),
    ("kind_motion", 0.0),
    ("kind_other", 0.0),
)
FEATURE_NAMES: tuple[str, ...] = tuple(name for name, _ in FEATURES_V1)
_INDEX = {name: i for i, name in enumerate(FEATURE_NAMES)}
_DEFAULTS = np.array([default for _, default in FEATURES_V1], dtype=np.float32)


def schema_hash() -> str:
    payload = json.dumps({"version": SCHEMA_VERSION, "features": FEATURES_V1}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class WeatherPoint:
    ts: float
    temp_c: float | None = None
    humidity: float | None = None
    wind_speed: float | None = None
    raining: bool | None = None


@dataclass(slots=True)
class WeatherSeries:
    """Série météo triée, interrogeable à la date t."""

    _ts: list[float] = field(default_factory=list)
    _points: list[WeatherPoint] = field(default_factory=list)

    def add(self, point: WeatherPoint) -> None:
        if self._ts and point.ts <= self._ts[-1]:
            i = bisect_right(self._ts, point.ts)
            if i > 0 and self._ts[i - 1] == point.ts:
                self._points[i - 1] = point
                return
            self._ts.insert(i, point.ts)
            self._points.insert(i, point)
            return
        self._ts.append(point.ts)
        self._points.append(point)

    def at(self, ts: float, max_age_s: float = _WEATHER_MAX_AGE_S) -> WeatherPoint | None:
        i = bisect_right(self._ts, ts) - 1
        if i < 0 or ts - self._ts[i] > max_age_s:
            return None
        return self._points[i]

    def __len__(self) -> int:
        return len(self._ts)


@dataclass(frozen=True, slots=True)
class Site:
    tz_name: str = "Europe/Paris"
    latitude: float | None = None
    longitude: float | None = None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def as_dict(vector: np.ndarray) -> dict[str, float]:
    return {name: float(vector[i]) for i, name in enumerate(FEATURE_NAMES)}


def compute_features(
    *,
    sensor_id: int,
    ts: float,
    episode_start: float,
    obs_kind: ObservationKind,
    history: HouseHistory,
    habit: HabitProfile | None,
    weather: WeatherSeries | None,
    site: Site,
) -> np.ndarray:
    """Vecteur de features d'une observation, à partir de ce qui précède `ts` uniquement."""
    x = _DEFAULTS.copy()

    def put(name: str, value: float) -> None:
        x[_INDEX[name]] = value

    # ── temps, en heure locale ──────────────────────────────────────────────
    local = datetime.fromtimestamp(ts, site.tz)
    day_frac = (local.hour * 3600 + local.minute * 60 + local.second) / 86400
    put("tod_sin", math.sin(2 * math.pi * day_frac))
    put("tod_cos", math.cos(2 * math.pi * day_frac))
    week_frac = (local.weekday() + day_frac) / 7
    put("dow_sin", math.sin(2 * math.pi * week_frac))
    put("dow_cos", math.cos(2 * math.pi * week_frac))
    put("is_weekend", float(local.weekday() >= 5))
    if site.latitude is not None and site.longitude is not None:
        elevation = sun_elevation_deg(ts, site.latitude, site.longitude)
        put("sun_elevation_deg", elevation)
        put("is_dark", float(elevation < -6.0))
    else:
        put("is_dark", float(local.hour >= 22 or local.hour < 6))
    if history.span_days(ts) >= SEASON_GATE_DAYS:
        year_frac = (local.timetuple().tm_yday - 1 + day_frac) / 365.25
        put("doy_sin", math.sin(2 * math.pi * year_frac))
        put("doy_cos", math.cos(2 * math.pi * year_frac))

    # ── état du capteur ─────────────────────────────────────────────────────
    elapsed = max(0.0, ts - episode_start)
    put("obs_kind", float(obs_kind == ObservationKind.TICK))
    put("elapsed_active_s_log", math.log1p(elapsed))
    put("activations_1h", history.activations_between(sensor_id, ts - 3600, episode_start))
    put("activations_24h", history.activations_between(sensor_id, ts - 86400, episode_start))
    prev_start = history.prev_activation(sensor_id, episode_start)
    if prev_start is not None:
        put("since_prev_activation_s_log", math.log1p(episode_start - prev_start))
    prev_end = history.prev_deactivation(sensor_id, episode_start)
    if prev_end is not None:
        put("since_prev_deactivation_s_log", math.log1p(max(0.0, episode_start - prev_end)))

    # ── habitudes ───────────────────────────────────────────────────────────
    if habit is not None:
        put("habit_active_rate", habit.active_rate(sensor_id, ts))
        put("habit_activation_rate", habit.activation_rate(sensor_id, episode_start))
        put("habit_activation_ratio", habit.activation_ratio(sensor_id, episode_start))
        put("habit_duration_pct", habit.duration_pct(sensor_id, episode_start, elapsed))
        put("habit_n_obs_log", math.log1p(habit.n_episodes(sensor_id)))

    # ── maison ──────────────────────────────────────────────────────────────
    active, total = history.count_active(ts, exclude=sensor_id, context=False)
    put("others_active_count", active)
    put("others_active_frac", active / total if total else 0.0)
    recent = history.transitions_between(ts - 1800, ts)
    if episode_start >= ts - 1800:
        recent -= 1  # ne pas compter l'ouverture de l'épisode observé
    put("house_transitions_30m", max(0, recent))
    last_any = history.last_transition_before(episode_start)
    if last_any is not None:
        put("since_any_transition_s_log", math.log1p(episode_start - last_any))
    put("context_active_count", history.count_active(ts, exclude=sensor_id, context=True)[0])

    # ── météo ───────────────────────────────────────────────────────────────
    point = weather.at(ts) if weather is not None else None
    if point is not None and point.temp_c is not None:
        put("weather_missing", 0.0)
        put("outdoor_temp_c", point.temp_c)
        if point.humidity is not None:
            put("outdoor_humidity", point.humidity)
        if point.wind_speed is not None:
            put("wind_speed", point.wind_speed)
        if point.raining is not None:
            put("is_raining", float(point.raining))
        assert weather is not None
        before = weather.at(ts - 86400)
        if before is not None and before.temp_c is not None:
            put("outdoor_temp_delta_24h", point.temp_c - before.temp_c)

    # ── type de capteur ─────────────────────────────────────────────────────
    track = history.tracks.get(sensor_id)
    kind = track.kind if track is not None else SensorKind.OTHER
    put(f"kind_{kind.value}", 1.0)

    return x
