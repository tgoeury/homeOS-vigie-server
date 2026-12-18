"""Historique des épisodes en mémoire, interrogeable « à la date t ».

Toutes les requêtes prennent un instant et ne regardent que ce qui le précède :
c'est ce qui garantit qu'une feature n'utilise jamais le futur, à l'entraînement
comme en service.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass, field

import numpy as np

from vigie_core.types import SensorKind, SensorRole


@dataclass(slots=True)
class SensorTrack:
    kind: SensorKind = SensorKind.OTHER
    role: SensorRole = SensorRole.TARGET
    starts: list[float] = field(default_factory=list)
    ends: list[float] = field(default_factory=list)  # math.inf tant que l'épisode est ouvert
    first_seen: float | None = None


class HouseHistory:
    def __init__(self) -> None:
        self.tracks: dict[int, SensorTrack] = {}
        self._transitions: list[float] = []

    # ── construction ────────────────────────────────────────────────────────
    def set_sensor(self, sensor_id: int, kind: SensorKind, role: SensorRole) -> None:
        track = self.tracks.setdefault(sensor_id, SensorTrack())
        track.kind, track.role = kind, role

    def remove_sensor(self, sensor_id: int) -> None:
        self.tracks.pop(sensor_id, None)
        self._rebuild_transitions()

    def load(
        self,
        sensor_id: int,
        episodes: list[tuple[float, float | None]],
        first_seen: float | None = None,
    ) -> None:
        """Remplace l'historique d'un capteur (démarrage, fin de backfill)."""
        track = self.tracks.setdefault(sensor_id, SensorTrack())
        ordered = sorted(episodes)
        track.starts = [s for s, _ in ordered]
        track.ends = [math.inf if e is None else e for _, e in ordered]
        candidates = [t for t in (first_seen, track.starts[0] if track.starts else None) if t]
        track.first_seen = min(candidates) if candidates else None
        self._rebuild_transitions()

    def open(self, sensor_id: int, ts: float) -> None:
        track = self.tracks.setdefault(sensor_id, SensorTrack())
        if track.ends and track.ends[-1] == math.inf:
            return  # déjà ouvert
        track.starts.append(ts)
        track.ends.append(math.inf)
        if track.first_seen is None:
            track.first_seen = ts
        insort(self._transitions, ts)

    def close(self, sensor_id: int, ts: float) -> None:
        track = self.tracks.get(sensor_id)
        if track is None:
            return
        if track.first_seen is None:
            track.first_seen = ts
        if track.ends and track.ends[-1] == math.inf:
            track.ends[-1] = ts
            insort(self._transitions, ts)

    def _rebuild_transitions(self) -> None:
        allts: list[float] = []
        for track in self.tracks.values():
            allts.extend(track.starts)
            allts.extend(e for e in track.ends if e != math.inf)
        allts.sort()
        self._transitions = allts

    # ── requêtes à la date t ────────────────────────────────────────────────
    def is_active(self, sensor_id: int, ts: float) -> bool:
        track = self.tracks.get(sensor_id)
        if track is None:
            return False
        i = bisect_right(track.starts, ts) - 1
        return i >= 0 and track.ends[i] > ts

    def count_active(self, ts: float, *, exclude: int, context: bool) -> tuple[int, int]:
        """(actifs, total) parmi les autres capteurs, cibles ou de contexte."""
        active = total = 0
        for sid, track in self.tracks.items():
            if sid == exclude:
                continue
            is_context = track.role == SensorRole.CONTEXT
            if is_context != context:
                continue
            total += 1
            active += self.is_active(sid, ts)
        return active, total

    def activations_between(self, sensor_id: int, t0: float, t1: float) -> int:
        """Nombre d'épisodes commencés dans [t0, t1)."""
        track = self.tracks.get(sensor_id)
        if track is None:
            return 0
        return max(0, bisect_left(track.starts, t1) - bisect_left(track.starts, t0))

    def prev_activation(self, sensor_id: int, before: float) -> float | None:
        track = self.tracks.get(sensor_id)
        if track is None:
            return None
        i = bisect_left(track.starts, before) - 1
        return track.starts[i] if i >= 0 else None

    def prev_deactivation(self, sensor_id: int, before: float) -> float | None:
        track = self.tracks.get(sensor_id)
        if track is None:
            return None
        i = bisect_left(track.ends, before) - 1
        return track.ends[i] if i >= 0 else None

    def transitions_between(self, t0: float, t1: float) -> int:
        return bisect_left(self._transitions, t1) - bisect_left(self._transitions, t0)

    def last_transition_before(self, ts: float) -> float | None:
        i = bisect_left(self._transitions, ts) - 1
        return self._transitions[i] if i >= 0 else None

    # ── vues d'ensemble ─────────────────────────────────────────────────────
    def episodes(self, sensor_id: int) -> np.ndarray:
        """Tableau (n, 2) début/fin ; fin = inf si en cours."""
        track = self.tracks.get(sensor_id)
        if track is None or not track.starts:
            return np.empty((0, 2), dtype=np.float64)
        return np.column_stack([track.starts, track.ends]).astype(np.float64)

    def first_seen(self) -> float | None:
        seen = [t.first_seen for t in self.tracks.values() if t.first_seen is not None]
        return min(seen) if seen else None

    def span_days(self, until: float) -> float:
        first = self.first_seen()
        return 0.0 if first is None else max(0.0, (until - first) / 86400)
