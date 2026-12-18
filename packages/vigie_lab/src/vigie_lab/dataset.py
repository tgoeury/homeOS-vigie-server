"""Jeu d'entraînement : instantané de l'edge → observations rejouées, labels, anomalies injectées.

L'edge n'enregistre d'observations que pour les évènements vécus en direct. Le lab les
reconstitue donc sur tout l'historique, avec exactement le code de l'edge (`vigie_core`).
Le profil d'habitudes est réajusté chaque semaine sur le seul passé : une feature ne voit
jamais le futur, comme en service où l'edge le réajuste toutes les six heures.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from vigie_core.features import (
    FEATURE_NAMES,
    SCHEMA_VERSION,
    Site,
    WeatherPoint,
    WeatherSeries,
    compute_features,
)
from vigie_core.habit import HabitProfile
from vigie_core.history import HouseHistory
from vigie_core.types import ObservationKind, SensorKind, SensorRole

DAY = 86400.0
META = ["ts", "sensor_id", "episode_start", "kind", "y", "weight", "origin", "anomaly"]


@dataclass
class Snapshot:
    """Instantané exporté par l'edge (`GET /export/dataset`)."""

    data: dict[str, Any]
    rev: str  # empreinte du contenu : version des données

    @classmethod
    def from_export(cls, data: dict[str, Any]) -> Snapshot:
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        return cls(data, hashlib.sha256(canonical).hexdigest()[:16])

    def save(self, root: Path) -> Path:
        """Écrit l'instantané en Parquet, une table par fichier, dans un dossier daté."""
        stamp = datetime.fromtimestamp(self.data["exported_at"]).strftime("%Y%m%dT%H%M%S")
        folder = root / f"{stamp}-{self.rev}"
        folder.mkdir(parents=True, exist_ok=True)
        for table in ("sensors", "events", "episodes", "observations", "labels", "weather"):
            frame = pd.DataFrame(self.data.get(table, []))
            if table == "observations" and not frame.empty:
                frame["features"] = frame["features"].map(json.dumps)
            frame.to_parquet(folder / f"{table}.parquet", index=False)
        meta = {k: v for k, v in self.data.items() if not isinstance(v, list)}
        (folder / "meta.json").write_text(json.dumps({**meta, "rev": self.rev}, indent=2))
        return folder

    @classmethod
    def load(cls, folder: Path) -> Snapshot:
        meta = json.loads((folder / "meta.json").read_text())
        data: dict[str, Any] = {k: v for k, v in meta.items() if k != "rev"}
        for table in ("sensors", "events", "episodes", "observations", "labels", "weather"):
            frame = pd.read_parquet(folder / f"{table}.parquet")
            if table == "observations" and not frame.empty:
                frame["features"] = frame["features"].map(json.loads)
            data[table] = frame.to_dict("records")
        return cls(data, meta["rev"])

    # ── reconstruction de l'état du logement ────────────────────────────────
    @property
    def site(self) -> Site:
        site = self.data.get("site") or {}
        return Site(
            site.get("timezone", "Europe/Paris"), site.get("latitude"), site.get("longitude")
        )

    @property
    def now(self) -> float:
        return float(self.data["exported_at"])

    def history(self) -> HouseHistory:
        history = HouseHistory()
        first: dict[int, float] = {}
        for event in self.data["events"]:
            sid = int(event["sensor_id"])
            first[sid] = min(first.get(sid, math.inf), float(event["ts"]))
        episodes: dict[int, list[tuple[float, float | None]]] = {}
        for ep in self.data["episodes"]:
            end = ep.get("end_ts")
            ended = (
                None if end is None or (isinstance(end, float) and math.isnan(end)) else float(end)
            )
            episodes.setdefault(int(ep["sensor_id"]), []).append((float(ep["start_ts"]), ended))
        for sensor in self.data["sensors"]:
            sid = int(sensor["id"])
            history.set_sensor(sid, SensorKind(sensor["kind"]), SensorRole(sensor["role"]))
            history.load(sid, episodes.get(sid, []), first_seen=first.get(sid))
        return history

    def weather(self) -> WeatherSeries:
        series = WeatherSeries()
        for row in sorted(self.data["weather"], key=lambda r: r["ts"]):
            series.add(
                WeatherPoint(
                    float(row["ts"]),
                    _num(row.get("temp_c")),
                    _num(row.get("humidity")),
                    _num(row.get("wind_speed")),
                    None if row.get("raining") is None else bool(row["raining"]),
                )
            )
        return series


def _num(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return None if math.isnan(number) else number


class House:
    """Historique, météo et site, prêts à calculer des features à n'importe quelle date."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.history = snapshot.history()
        self.weather = snapshot.weather()
        self.site = snapshot.site
        self._habits: dict[float, HabitProfile] = {}

    def habit_at(self, cutoff: float) -> HabitProfile:
        if cutoff not in self._habits:
            self._habits[cutoff] = HabitProfile.fit(self.history, cutoff, self.site.tz_name)
        return self._habits[cutoff]

    def features(
        self, sensor_id: int, ts: float, start: float, kind: ObservationKind, habit: HabitProfile
    ) -> np.ndarray:
        return compute_features(
            sensor_id=sensor_id,
            ts=ts,
            episode_start=start,
            obs_kind=kind,
            history=self.history,
            habit=habit,
            weather=self.weather,
            site=self.site,
        )

    def targets(self) -> list[int]:
        return [sid for sid, t in self.history.tracks.items() if t.role != SensorRole.CONTEXT]

    def first_seen(self) -> float:
        return self.history.first_seen() or self.snapshot.now


def _frame(rows: list[tuple[np.ndarray, dict[str, Any]]]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=[*FEATURE_NAMES, *META])
    x = np.vstack([r[0] for r in rows])
    frame = pd.DataFrame(x, columns=list(FEATURE_NAMES))
    for column in META:
        frame[column] = [r[1].get(column) for r in rows]
    return frame


def replay(
    house: House,
    *,
    burn_in_days: float = 14.0,
    refit_days: float = 7.0,
    tick_s: float = 900.0,
    max_ticks: int = 96,
    since: float | None = None,
) -> pd.DataFrame:
    """Observations rejouées : une à chaque ouverture, puis toutes les 15 min tant que ça dure.

    Les observations des `burn_in_days` premiers jours sont écartées : pas encore d'habitudes.
    """
    now = house.snapshot.now
    start = house.first_seen() + burn_in_days * DAY
    rows: list[tuple[np.ndarray, dict[str, Any]]] = []
    cutoff = start
    while cutoff < now:
        if since is not None and cutoff + refit_days * DAY <= since:
            cutoff += refit_days * DAY  # fenêtre entièrement avant `since` : rien à rejouer
            continue
        habit = house.habit_at(cutoff)
        window_end = min(now, cutoff + refit_days * DAY)
        for sid in house.targets():
            track = house.history.tracks[sid]
            for ep_start, ep_end in zip(track.starts, track.ends, strict=True):
                if not cutoff <= ep_start < window_end:
                    continue
                if since is not None and ep_start < since:
                    continue
                meta = {"sensor_id": sid, "episode_start": ep_start, "y": -1, "weight": 0.0}
                x = house.features(sid, ep_start, ep_start, ObservationKind.TRANSITION, habit)
                rows.append((x, {**meta, "ts": ep_start, "kind": 0, "origin": "replay"}))
                stop = min(ep_end, now)
                for k in range(1, max_ticks + 1):
                    ts = ep_start + k * tick_s
                    if ts >= stop:
                        break
                    x = house.features(sid, ts, ep_start, ObservationKind.TICK, habit)
                    rows.append((x, {**meta, "ts": ts, "kind": 1, "origin": "replay"}))
        cutoff = window_end
    return _frame(rows)


def labelled(snapshot: Snapshot) -> pd.DataFrame:
    """Observations classées par l'utilisateur, avec les features calculées au moment même.

    Le dernier label de chaque observation fait foi. Les observations d'un autre schéma de
    features sont écartées.
    """
    starts = {int(ep["id"]): float(ep["start_ts"]) for ep in snapshot.data["episodes"]}
    latest: dict[int, dict[str, Any]] = {}
    for label in sorted(snapshot.data["labels"], key=lambda r: r["id"]):
        latest[int(label["observation_id"])] = label
    rows: list[tuple[np.ndarray, dict[str, Any]]] = []
    for obs in snapshot.data["observations"]:
        label = latest.get(int(obs["id"]))
        if label is None or int(obs["schema_version"]) != SCHEMA_VERSION:
            continue
        features = obs["features"]
        if any(name not in features for name in FEATURE_NAMES):
            continue
        x = np.array([features[name] for name in FEATURE_NAMES], dtype=np.float32)
        rows.append(
            (
                x,
                {
                    "ts": float(obs["ts"]),
                    "sensor_id": int(obs["sensor_id"]),
                    "episode_start": starts.get(int(obs["episode_id"]), float(obs["ts"])),
                    "kind": 1 if obs["kind"] == "tick" else 0,
                    "y": 1 if label["value"] == "abnormal" else 0,
                    "weight": float(label.get("weight") or 1.0),
                    "origin": "label",
                },
            )
        )
    return _frame(rows)


def inject_anomalies(house: House, since: float, *, n: int = 300, seed: int = 0) -> pd.DataFrame:
    """Anomalies synthétiques, pour mesurer un rappel avant d'avoir des labels.

    Trois sortes, tirées sur des épisodes réels postérieurs à `since` :
    - `night` : la même ouverture déplacée en pleine nuit (1 h – 4 h) ;
    - `long` : la même ouverture, encore en cours au bout de dix fois sa durée habituelle ;
    - `swap` : l'ouverture attribuée à un autre capteur, peu actif à cette heure.
    Elles ne servent qu'à l'évaluation, jamais à l'entraînement.
    """
    rng = np.random.default_rng(seed)
    tz = ZoneInfo(house.site.tz_name)
    habit = house.habit_at(since)
    pool = [
        (sid, start)
        for sid in house.targets()
        for start in house.history.tracks[sid].starts
        if start >= since
    ]
    if not pool:
        return _frame([])
    picks = rng.choice(len(pool), size=min(n, len(pool)), replace=False)
    targets = house.targets()
    rows: list[tuple[np.ndarray, dict[str, Any]]] = []
    for i, index in enumerate(picks):
        sid, start = pool[int(index)]
        kind = ("night", "long", "swap")[i % 3]
        if kind == "night":
            day = datetime.fromtimestamp(start, tz).date()
            minutes = int(rng.integers(60, 240))
            ts = datetime.combine(day, time(minutes // 60, minutes % 60), tzinfo=tz).timestamp()
            if house.history.is_active(sid, ts):
                continue
            x = house.features(sid, ts, ts, ObservationKind.TRANSITION, habit)
            meta = {"ts": ts, "sensor_id": sid, "episode_start": ts, "kind": 0}
        elif kind == "long":
            typical = habit.typical_duration_s(sid) or 1800.0
            ts = start + max(6 * 3600.0, 10 * typical)
            x = house.features(sid, ts, start, ObservationKind.TICK, habit)
            meta = {"ts": ts, "sensor_id": sid, "episode_start": start, "kind": 1}
        else:
            others = [o for o in targets if o != sid]
            if not others:
                continue
            other = min(others, key=lambda o: habit.activation_rate(o, start))
            x = house.features(other, start, start, ObservationKind.TRANSITION, habit)
            meta = {"ts": start, "sensor_id": other, "episode_start": start, "kind": 0}
        rows.append((x, {**meta, "y": 1, "weight": 1.0, "origin": "injected", "anomaly": kind}))
    return _frame(rows)
