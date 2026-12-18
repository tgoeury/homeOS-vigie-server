"""Aides de test : une source SQLite synthétique au schéma du data_broker, et un client d'API."""

from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Paris")
TOKEN = "vigie_test_admin_token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

# Les scénarios sont situés autour du jour réel, pas à une date fixe : une partie du code
# lit l'heure du système (fraîcheur d'une donnée, point « vécu » ou historique), et une
# date figée finirait par s'en éloigner.
_TODAY = datetime.now(TZ).date()


def at(day_offset: int, hour: float) -> float:
    """Instant situé `day_offset` jours avant ou après aujourd'hui, à l'heure locale donnée."""
    whole = int(hour)
    start = datetime.combine(_TODAY + timedelta(days=day_offset), time(whole), tzinfo=TZ)
    return start.timestamp() + (hour - whole) * 3600


# Aujourd'hui à midi, heure locale : l'instant « présent » des scénarios.
NOW = at(0, 12.0)


def make_broker_db(path: Path, days: int = 30) -> None:
    """Base au schéma homeOS : une fenêtre aérée chaque matin, une porte, de la météo.

    Les valeurs suivent les conventions réelles : texte 'True'/'False', contact = fermé,
    battements de cœur et rebonds de fermeture compris.
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, unit TEXT DEFAULT '',
                            source TEXT DEFAULT '', updated_at REAL NOT NULL);
        CREATE TABLE history (name TEXT NOT NULL, ts REAL NOT NULL, source TEXT DEFAULT '',
                              value TEXT NOT NULL, unit TEXT DEFAULT '', PRIMARY KEY (name, ts));
        """
    )
    rows: list[tuple[str, float, str]] = []
    for d in range(-days, 0):
        win, door = "window_chambre-fenetre_contact", "window_entree-porte_contact"
        rows += [(win, at(d, 0.5), "True"), (win, at(d, 8.0), "False"), (win, at(d, 8.5), "True")]
        for hour in (7.5, 18.0):
            t = at(d, hour)
            # Ouverture de 20 s, puis rebond True/False/True à la fermeture.
            rows += [(door, t, "False"), (door, t + 20, "True"), (door, t + 20.2, "False")]
            rows += [(door, t + 20.4, "True")]
        rows += [(door, at(d, 12.0), "True")]  # battement de cœur
        rows += [("weather_temperature", at(d, h), str(8.0 + h / 4)) for h in range(0, 24, 2)]
        rows += [("weather_sky", at(d, 0.0), "Couvert")]
    conn.executemany("INSERT INTO history (name, ts, value) VALUES (?, ?, ?)", rows)
    conn.executemany(
        "INSERT INTO cache (key, value, source, updated_at) VALUES (?, ?, ?, ?)",
        [
            ("window.chambre-fenetre.contact", "true", "SNZB-04 · Zigbee2MQTT · OPN1", NOW - 60),
            ("window.entree-porte.contact", "true", "SNZB-04 · Zigbee2MQTT · OPN2", NOW - 60),
            (
                "window.vieux-capteur.contact",
                "true",
                "SNZB-04 · Zigbee2MQTT · OPN9",
                NOW - 90 * 86400,
            ),
            ("weather.snapshot", '{"temperature": 9.5}', "openmeteo", NOW - 60),
        ],
    )
    conn.commit()
    conn.close()
