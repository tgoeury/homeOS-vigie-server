"""Élévation solaire (approximation NOAA), sans dépendance.

Précision de l'ordre du demi-degré, largement suffisante pour distinguer jour,
crépuscule et nuit.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime


def sun_elevation_deg(ts: float, latitude: float, longitude: float) -> float:
    """Élévation du soleil en degrés à l'instant `ts` (epoch UTC)."""
    dt = datetime.fromtimestamp(ts, UTC)
    day_of_year = dt.timetuple().tm_yday
    hour = dt.hour + dt.minute / 60 + dt.second / 3600

    gamma = 2 * math.pi / 365 * (day_of_year - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    true_solar_min = (hour * 60 + eqtime + 4 * longitude) % 1440
    hour_angle = math.radians(true_solar_min / 4 - 180)
    lat = math.radians(latitude)
    cos_zenith = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(
        hour_angle
    )
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))
