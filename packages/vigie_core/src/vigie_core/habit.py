"""Profil d'habitudes : ce que chaque capteur fait d'ordinaire, créneau par créneau.

Trois statistiques par capteur, sur 168 créneaux heure-de-la-semaine (heure locale) :

- `active_rate`      : part du temps passée à l'état actif ;
- `activation_rate`  : activations par heure ;
- distribution des durées d'épisode, par plage de la journée.

Les créneaux sont peu peuplés (une douzaine d'heures observées par créneau sur trois
mois) : chaque taux est donc ramené vers le taux du capteur à la même heure tous jours
confondus, lui-même ramené vers celui des capteurs du même type. Un capteur neuf
hérite ainsi d'un comportement plausible dès le premier jour.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from vigie_core.history import HouseHistory
from vigie_core.types import SensorKind

HOW_BINS = 168
DAYPARTS = 4  # 0-6 h, 6-12 h, 12-18 h, 18-24 h
PRIOR_HOURS_HOD = 24.0  # force de l'a priori « type de capteur » sur le taux par heure du jour
PRIOR_HOURS_HOW = 6.0  # force de l'a priori « heure du jour » sur le créneau de la semaine
MIN_DURATIONS = 5
DEFAULT_ACTIVE_RATE = 0.05
DEFAULT_ACTIVATION_RATE = 0.1


def hour_of_week(ts: float, tz: ZoneInfo) -> int:
    dt = datetime.fromtimestamp(ts, tz)
    return dt.weekday() * 24 + dt.hour


def daypart(ts: float, tz: ZoneInfo) -> int:
    return datetime.fromtimestamp(ts, tz).hour // 6


@dataclass(slots=True)
class SensorHabit:
    active_rate: np.ndarray  # (168,) part du temps actif, lissée
    activation_rate: np.ndarray  # (168,) activations par heure, lissées
    mean_activation_rate: float  # activations par heure, toutes heures confondues
    durations: list[np.ndarray]  # par plage de la journée, triées
    all_durations: np.ndarray
    n_episodes: int


class HabitProfile:
    def __init__(
        self,
        tz_name: str,
        sensors: dict[int, SensorHabit],
        kind_active: dict[str, np.ndarray],
        kind_activation: dict[str, np.ndarray],
        kind_durations: dict[str, np.ndarray],
        kinds: dict[int, str],
        fitted_until: float,
    ) -> None:
        self.tz_name = tz_name
        self.tz = ZoneInfo(tz_name)
        self.sensors = sensors
        self.kind_active = kind_active
        self.kind_activation = kind_activation
        self.kind_durations = kind_durations
        self.kinds = kinds
        self.fitted_until = fitted_until

    # ── ajustement ──────────────────────────────────────────────────────────
    @classmethod
    def fit(cls, history: HouseHistory, until: float, tz_name: str) -> HabitProfile:
        """Ajuste le profil sur tout ce qui précède `until`."""
        tz = ZoneInfo(tz_name)
        raw: dict[int, dict[str, Any]] = {}
        kinds: dict[int, str] = {}

        for sid, track in history.tracks.items():
            kinds[sid] = track.kind.value
            if track.first_seen is None or track.first_seen >= until:
                continue
            grid_start = math.floor(track.first_seen / 3600) * 3600
            n_cells = max(1, math.ceil((until - grid_start) / 3600))
            cell_starts = grid_start + 3600.0 * np.arange(n_cells)
            bins = np.fromiter(
                (hour_of_week(t, tz) for t in cell_starts), dtype=np.int64, count=n_cells
            )

            exposure = np.full(n_cells, 3600.0)
            exposure[0] -= track.first_seen - grid_start
            exposure[-1] -= (cell_starts[-1] + 3600.0) - until
            active = np.zeros(n_cells)
            starts_count = np.zeros(n_cells)
            durations: list[list[float]] = [[] for _ in range(DAYPARTS)]

            for start, end in zip(track.starts, track.ends, strict=True):
                if start >= until:
                    continue
                closed = end != math.inf and end <= until
                stop = min(end, until)
                i0 = int((start - grid_start) // 3600)
                i1 = min(n_cells - 1, int((stop - grid_start) // 3600))
                starts_count[i0] += 1
                if i0 == i1:
                    active[i0] += stop - start
                else:
                    active[i0] += cell_starts[i0] + 3600.0 - start
                    active[i0 + 1 : i1] += 3600.0
                    active[i1] += stop - cell_starts[i1]
                if closed:
                    durations[daypart(start, tz)].append(end - start)

            raw[sid] = {
                "active": np.bincount(bins, weights=active, minlength=HOW_BINS),
                "exposure": np.bincount(bins, weights=exposure, minlength=HOW_BINS),
                "count": np.bincount(bins, weights=starts_count, minlength=HOW_BINS),
                "durations": [np.sort(np.asarray(d, dtype=np.float64)) for d in durations],
            }

        # A priori par type de capteur, par heure du jour (24 valeurs).
        kind_active: dict[str, np.ndarray] = {}
        kind_activation: dict[str, np.ndarray] = {}
        kind_durations: dict[str, np.ndarray] = {}
        for kind in SensorKind:
            members = [raw[s] for s, k in kinds.items() if k == kind.value and s in raw]
            if not members:
                continue
            exp = sum(m["exposure"] for m in members).reshape(7, 24).sum(0)
            act = sum(m["active"] for m in members).reshape(7, 24).sum(0)
            cnt = sum(m["count"] for m in members).reshape(7, 24).sum(0)
            safe = np.maximum(exp, 1.0)
            kind_active[kind.value] = np.where(exp > 0, act / safe, DEFAULT_ACTIVE_RATE)
            kind_activation[kind.value] = np.where(
                exp > 0, cnt / (safe / 3600), DEFAULT_ACTIVATION_RATE
            )
            kind_durations[kind.value] = np.sort(
                np.concatenate([d for m in members for d in m["durations"]] or [np.empty(0)])
            )

        sensors: dict[int, SensorHabit] = {}
        for sid, r in raw.items():
            kind_name = kinds[sid]
            exp_h = r["exposure"] / 3600.0  # heures observées par créneau
            exp_hod = exp_h.reshape(7, 24).sum(0)
            act_hod = (r["active"] / 3600.0).reshape(7, 24).sum(0)
            cnt_hod = r["count"].reshape(7, 24).sum(0)

            # Niveau 1 : heure du jour, ramenée vers le type de capteur.
            rate_hod = (act_hod + PRIOR_HOURS_HOD * kind_active[kind_name]) / (
                exp_hod + PRIOR_HOURS_HOD
            )
            lam_hod = (cnt_hod + PRIOR_HOURS_HOD * kind_activation[kind_name]) / (
                exp_hod + PRIOR_HOURS_HOD
            )
            # Niveau 2 : créneau de la semaine, ramené vers l'heure du jour.
            prior_rate = np.tile(rate_hod, 7)
            prior_lam = np.tile(lam_hod, 7)
            active_rate = (r["active"] / 3600.0 + PRIOR_HOURS_HOW * prior_rate) / (
                exp_h + PRIOR_HOURS_HOW
            )
            activation_rate = (r["count"] + PRIOR_HOURS_HOW * prior_lam) / (exp_h + PRIOR_HOURS_HOW)
            total_h = float(exp_h.sum())
            all_durations = np.sort(np.concatenate(r["durations"]))
            sensors[sid] = SensorHabit(
                active_rate=np.clip(active_rate, 0.0, 1.0),
                activation_rate=activation_rate,
                mean_activation_rate=float(r["count"].sum() / total_h) if total_h > 0 else 0.0,
                durations=r["durations"],
                all_durations=all_durations,
                n_episodes=int(r["count"].sum()),
            )

        return cls(tz_name, sensors, kind_active, kind_activation, kind_durations, kinds, until)

    # ── lecture ─────────────────────────────────────────────────────────────
    def _kind_prior(self, table: dict[str, np.ndarray], sensor_id: int, hod: int) -> float | None:
        kind = self.kinds.get(sensor_id)
        if kind is not None and kind in table:
            return float(table[kind][hod])
        return None

    def active_rate(self, sensor_id: int, ts: float) -> float:
        how = hour_of_week(ts, self.tz)
        habit = self.sensors.get(sensor_id)
        if habit is not None:
            return float(habit.active_rate[how])
        prior = self._kind_prior(self.kind_active, sensor_id, how % 24)
        return DEFAULT_ACTIVE_RATE if prior is None else prior

    def activation_rate(self, sensor_id: int, ts: float) -> float:
        how = hour_of_week(ts, self.tz)
        habit = self.sensors.get(sensor_id)
        if habit is not None:
            return float(habit.activation_rate[how])
        prior = self._kind_prior(self.kind_activation, sensor_id, how % 24)
        return DEFAULT_ACTIVATION_RATE if prior is None else prior

    def activation_ratio(self, sensor_id: int, ts: float) -> float:
        """Taux d'activation du créneau rapporté au taux moyen du capteur (1 = ordinaire)."""
        habit = self.sensors.get(sensor_id)
        if habit is None or habit.mean_activation_rate <= 0:
            return 1.0
        ratio = self.activation_rate(sensor_id, ts) / habit.mean_activation_rate
        return float(min(10.0, ratio))

    def duration_pct(self, sensor_id: int, episode_start: float, elapsed_s: float) -> float:
        """Rang de la durée courante dans les durées passées du capteur (0 = courte, 1 = longue)."""
        habit = self.sensors.get(sensor_id)
        sample: np.ndarray | None = None
        if habit is not None:
            part = habit.durations[daypart(episode_start, self.tz)]
            if len(part) >= MIN_DURATIONS:
                sample = part
            elif len(habit.all_durations) >= MIN_DURATIONS:
                sample = habit.all_durations
        if sample is None:
            pooled = self.kind_durations.get(self.kinds.get(sensor_id, ""))
            if pooled is None or len(pooled) < MIN_DURATIONS:
                return 0.5
            sample = pooled
        rank = int(np.searchsorted(sample, elapsed_s, side="right"))
        return (rank + 0.5) / (len(sample) + 1)

    def n_episodes(self, sensor_id: int) -> int:
        habit = self.sensors.get(sensor_id)
        return 0 if habit is None else habit.n_episodes

    def typical_duration_s(self, sensor_id: int) -> float | None:
        """Durée médiane d'un épisode, pour les messages d'explication."""
        habit = self.sensors.get(sensor_id)
        if habit is None or len(habit.all_durations) < MIN_DURATIONS:
            return None
        return float(np.median(habit.all_durations))

    def heatmap(self, sensor_id: int) -> list[list[float]] | None:
        """Part du temps actif, 7 jours × 24 heures (lundi en premier)."""
        habit = self.sensors.get(sensor_id)
        if habit is None:
            return None
        table: list[list[float]] = habit.active_rate.reshape(7, 24).round(4).tolist()
        return table
