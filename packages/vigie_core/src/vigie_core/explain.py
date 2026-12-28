"""Messages déterministes : pourquoi une observation est jugée inhabituelle.

Aucun LLM ici. Le texte d'une alerte doit être exact, rapide et identique d'une
fois sur l'autre.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from vigie_core.types import SensorKind

_ACTIVE_LABEL = {
    SensorKind.DOOR_EXTERIOR: "ouverte",
    SensorKind.DOOR_INTERIOR: "ouverte",
    SensorKind.WINDOW: "ouverte",
    SensorKind.MOTION: "en détection",
    SensorKind.OTHER: "active",
}
_INACTIVE_LABEL = {
    SensorKind.DOOR_EXTERIOR: "fermée",
    SensorKind.DOOR_INTERIOR: "fermée",
    SensorKind.WINDOW: "fermée",
    SensorKind.MOTION: "au repos",
    SensorKind.OTHER: "inactive",
}


# Un service qui publie son résultat (sauvegarde, collecte) : 1 = en erreur.
SERVICE_WORDS = ("en erreur", "en ordre")

# Libellés propres à une catégorie de capteur, quand le type ne suffit pas.
_CATEGORY_LABELS = {
    "security": ("en alerte", "au repos"),
    "light": ("allumé", "éteint"),
    "energy": ("allumé", "éteint"),
    "service": SERVICE_WORDS,
}


def state_label(kind: SensorKind, state: int | None, category: str = "") -> str:
    if state is None:
        return "inconnu"
    if category in _CATEGORY_LABELS:
        return _CATEGORY_LABELS[category][0 if state == 1 else 1]
    return (_ACTIVE_LABEL if state == 1 else _INACTIVE_LABEL)[kind]


def format_duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes:02d}"
    days, hours = divmod(hours, 24)
    return f"{days} j {hours} h"


def format_clock(ts: float, tz: ZoneInfo) -> str:
    local = datetime.fromtimestamp(ts, tz)
    return f"{local.hour} h {local.minute:02d}"


def _percent(rate: float) -> str:
    pct = rate * 100
    if pct < 1:
        return "moins de 1 %"
    return f"{round(pct)} %"


def reasons(features: Mapping[str, float], typical_duration_s: float | None = None) -> list[str]:
    """Phrases courtes expliquant l'écart aux habitudes."""
    out: list[str] = []
    elapsed = math.expm1(features["elapsed_active_s_log"])
    if features["obs_kind"] >= 0.5:
        out.append(
            f"dans cet état {_percent(features['habit_active_rate'])} du temps à cette heure"
        )
        if features["habit_duration_pct"] >= 0.9 and typical_duration_s:
            out.append(
                f"durée habituelle {format_duration(typical_duration_s)}, "
                f"ici {format_duration(elapsed)}"
            )
    else:
        ratio = features["habit_activation_ratio"]
        if ratio < 0.2:
            out.append("presque jamais actionné sur ce créneau")
        elif ratio < 0.6:
            out.append("rarement actionné sur ce créneau")
    return out


def alert_text(
    *,
    sensor_name: str,
    kind: SensorKind,
    ts: float,
    tz: ZoneInfo,
    features: Mapping[str, float] | None,
    reason: str,
    typical_duration_s: float | None = None,
    detail: str | None = None,
) -> str:
    """Texte complet d'une alerte. `reason` ∈ override, rule, ml."""
    label = state_label(kind, 1)
    parts: list[str] = []
    elapsed = math.expm1(features["elapsed_active_s_log"]) if features else 0.0
    if elapsed >= 60:
        parts.append(f"{sensor_name} : {label} depuis {format_duration(elapsed)}.")
    else:
        parts.append(f"{sensor_name} : {label}.")

    context = f"Il est {format_clock(ts, tz)}"
    if features and features["weather_missing"] < 0.5:
        context += f", {round(features['outdoor_temp_c'])} °C dehors"
    parts.append(context + ".")

    if reason == "override":
        parts.append(f"Mode {detail or 'override'} actif.")
    elif reason == "rule":
        parts.append(f"Règle : {detail}." if detail else "Règle utilisateur.")
    elif features:
        why = reasons(features, typical_duration_s)
        if why:
            parts.append("Inhabituel : " + " ; ".join(why) + ".")
    return " ".join(parts)


def sensor_label(room: str, name: str) -> str:
    """Nom d'un capteur dans les règles : « Pièce-Nom » (le nom seul sans pièce)."""
    room, name = room.strip(), name.strip()
    return f"{room}-{name}" if room else name


def sensor_display_name(name: str, room: str) -> str:
    """Nom d'un capteur dans le chat et les alertes : « Nom - Pièce » (le nom seul sans pièce)."""
    name, room = name.strip(), room.strip()
    return f"{name} - {room}" if room else name


def format_measure(value: float | None, unit: str) -> str:
    if value is None:
        return "inconnu"
    text = f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{text} {unit}".strip()


def sensor_line(name: str, label: str, since: float | None, ts: float) -> str:
    """« Fenêtre chambre : fermée depuis 3 h 12. » ou « Frigo : 9,1 °C depuis 35 min. »"""
    if since is not None and ts - since >= 60:
        return f"{name} : {label} depuis {format_duration(ts - since)}."
    return f"{name} : {label}."


def rule_alert_text(
    *,
    name: str,
    severity: str,
    lines: list[str],
    ts: float,
    tz: ZoneInfo,
    temp_c: float | None,
) -> str:
    """Texte d'une alerte de règle : la règle, les capteurs qui la déclenchent, le contexte.

    `lines` : une phrase par capteur en cause (`sensor_line`).
    """
    head = f"Rappel : {name}." if severity == "reminder" else f"Règle « {name} »."
    parts = [head, *lines]
    context = f"Il est {format_clock(ts, tz)}"
    if temp_c is not None:
        context += f", {round(temp_c)} °C dehors"
    parts.append(context + ".")
    return " ".join(parts)
