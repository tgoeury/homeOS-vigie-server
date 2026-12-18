"""Logement synthétique pour le lab : un export tel que l'edge le produirait. Aucune donnée réelle."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from vigie_core.features import FEATURE_NAMES, SCHEMA_VERSION, as_dict
from vigie_core.types import ObservationKind
from vigie_lab.dataset import House, Snapshot

TZ = ZoneInfo("Europe/Paris")
# (id, nom, type, heure locale d'ouverture, durée en secondes)
SENSORS = [
    (1, "Chambre fenêtre", "window", 8.0, 1800.0),
    (2, "Entrée porte", "door_exterior", 7.5, 20.0),
    (3, "Salle de bains fenêtre", "window", 21.0, 600.0),
]


def make_export(days: int = 60, seed: int = 0) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    start = datetime(2026, 9, 1, tzinfo=TZ)
    events: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    for sid, _, _, hour, duration in SENSORS:
        events.append({"sensor_id": sid, "ts": start.timestamp(), "state": 0, "origin": "backfill"})
        for d in range(days):
            hours = [hour] + ([18.0] if sid == 2 else [])
            for h in hours:
                t = (start + timedelta(days=d)).timestamp() + (h + rng.normal(0, 0.25)) * 3600
                length = duration * float(rng.uniform(0.6, 1.6))
                episodes.append(
                    {"id": len(episodes) + 1, "sensor_id": sid, "start_ts": t, "end_ts": t + length}
                )
                events.append({"sensor_id": sid, "ts": t, "state": 1, "origin": "backfill"})
                events.append(
                    {"sensor_id": sid, "ts": t + length, "state": 0, "origin": "backfill"}
                )
    now = (start + timedelta(days=days)).timestamp()
    weather = [
        {
            "ts": start.timestamp() + h * 3600,
            "temp_c": 12 + 6 * math.sin(h / 24 * 2 * math.pi),
            "humidity": 70.0,
            "wind_speed": 5.0,
            "raining": False,
        }
        for h in range(days * 24)
    ]
    return {
        "exported_at": now,
        "site": {"timezone": "Europe/Paris", "latitude": 45.5, "longitude": 6.2},
        "budget_per_day": 3.0,
        "schema_version": SCHEMA_VERSION,
        "sensors": [
            {"id": sid, "name": name, "room": "", "kind": kind, "role": "target", "invert": True}
            for sid, name, kind, _, _ in SENSORS
        ],
        "events": events,
        "episodes": episodes,
        "observations": [],
        "labels": [],
        "weather": weather,
    }


def add_labels(
    export: dict[str, Any], n_normal: int, n_abnormal: int, seed: int = 0
) -> dict[str, Any]:
    """Ajoute des observations classées : ouvertures habituelles (normales), ouvertures en
    pleine nuit (anormales). Les features sont calculées comme l'edge l'aurait fait."""
    rng = np.random.default_rng(seed)
    house = House(Snapshot.from_export(export))
    habit = house.habit_at(house.snapshot.now - 20 * 86400)
    observations, labels = [], []
    episodes = [e for e in export["episodes"] if e["start_ts"] > house.snapshot.now - 40 * 86400]
    for i in range(n_normal + n_abnormal):
        ep = episodes[int(rng.integers(len(episodes)))]
        abnormal = i >= n_normal
        ts = ep["start_ts"] - (4 * 3600 + rng.uniform(0, 3600)) if abnormal else ep["start_ts"]
        if abnormal:
            local = datetime.fromtimestamp(ts, TZ)
            ts = local.replace(
                hour=int(rng.integers(1, 4)), minute=int(rng.integers(0, 59))
            ).timestamp()
        x = house.features(ep["sensor_id"], ts, ts, ObservationKind.TRANSITION, habit)
        oid = 1000 + i
        observations.append(
            {
                "id": oid,
                "sensor_id": ep["sensor_id"],
                "episode_id": 10_000 + i,
                "ts": ts,
                "kind": "transition",
                "features": as_dict(x),
                "schema_version": SCHEMA_VERSION,
            }
        )
        labels.append(
            {
                "id": i + 1,
                "observation_id": oid,
                "value": "abnormal" if abnormal else "normal",
                "weight": 1.0,
                "sampling_reason": "alert",
                "created_at": ts + 60,
            }
        )
    return {**export, "observations": observations, "labels": labels}


def as_matrix(rows: list[dict[str, float]]) -> np.ndarray:
    return np.array([[r[n] for n in FEATURE_NAMES] for r in rows], dtype=np.float32)
