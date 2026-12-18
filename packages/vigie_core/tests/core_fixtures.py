"""Constantes et aides du jeu synthétique (aucune donnée réelle)."""

from datetime import datetime
from zoneinfo import ZoneInfo

TZ = "Europe/Paris"
WINDOW, DOOR, QUIET = 1, 2, 3


def local_ts(day: int, hour: float, month: int = 9) -> float:
    base = datetime(2026, month, 1, tzinfo=ZoneInfo(TZ)).timestamp()
    return base + (day - 1) * 86400 + hour * 3600
