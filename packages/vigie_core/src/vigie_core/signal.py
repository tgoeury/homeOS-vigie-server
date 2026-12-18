"""Du signal brut aux épisodes : normalisation, compression, debounce.

Convention : `state = 1` est l'état remarquable (ouvert, actif, détecté).
Le même code traite le temps réel (alimentation point par point) et le backfill.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

TRUTHY = frozenset({"true", "1", "on", "open", "opened", "active", "detected", "yes", "y"})
FALSY = frozenset({"false", "0", "off", "closed", "close", "inactive", "clear", "no", "n"})


@dataclass(frozen=True, slots=True)
class ValueMap:
    """Passage d'une valeur brute à 0/1 propre à un capteur (paramétrage manuel).

    - `true_values` / `false_values` : valeurs textuelles qui valent 1 / 0 (« armed »,
      « disarmed »…), comparées sans tenir compte de la casse ;
    - `threshold` : une mesure numérique vaut 1 au-dessus du seuil (`above`), ou en dessous.

    Sans réglage, la normalisation par défaut s'applique.
    """

    true_values: frozenset[str] = frozenset()
    false_values: frozenset[str] = frozenset()
    threshold: float | None = None
    above: bool = True

    def apply(self, raw: Any) -> bool | None:
        if self.true_values or self.false_values:
            text = str(raw).strip().strip('"').lower()
            if text in self.true_values:
                return True
            if text in self.false_values:
                return False
            if self.threshold is None:
                return None
        if self.threshold is not None:
            value = to_float(raw)
            if value is None:
                return None
            return value > self.threshold if self.above else value < self.threshold
        return None


def to_float(raw: Any) -> float | None:
    """Mesure numérique, ou None (les booléens ne sont pas des mesures)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip().strip('"').replace(",", "."))
        except ValueError:
            return None
    else:
        return None
    return value if value == value and abs(value) != float("inf") else None


def normalize(raw: Any, invert: bool = False, value_map: ValueMap | None = None) -> int | None:
    """Valeur brute → 0/1, ou None si elle n'est pas interprétable.

    `invert` porte la polarité du capteur : un contact Zigbee publie `contact = true`
    quand il est *fermé*, donc `invert=True` pour que 1 signifie « ouvert ».
    `value_map` remplace l'interprétation par défaut (valeurs choisies, seuil).
    """
    if value_map is not None and (
        value_map.true_values or value_map.false_values or value_map.threshold is not None
    ):
        mapped = value_map.apply(raw)
        return None if mapped is None else int(mapped != invert)
    if isinstance(raw, bool):
        value = raw
    elif isinstance(raw, int | float):
        value = raw != 0
    elif isinstance(raw, str):
        text = raw.strip().strip('"').lower()
        if text in TRUTHY:
            value = True
        elif text in FALSY:
            value = False
        else:
            return None
    else:
        return None
    return int(value != invert)


@dataclass(frozen=True, slots=True)
class Transition:
    ts: float
    state: int


class Debouncer:
    """Filtre les états plus courts que `debounce_s` et les valeurs répétées.

    Un changement d'état devient d'abord un *candidat*. Il est confirmé (émis) s'il tient
    au moins `debounce_s` ; un retour à l'état précédent avant ce délai l'annule (rebond).
    Les répétitions de la même valeur (battements de cœur) sont ignorées.
    """

    def __init__(self, debounce_s: float = 2.0, initial_state: int | None = None) -> None:
        self.debounce_s = debounce_s
        self.state = initial_state
        self._candidate: Transition | None = None

    @property
    def candidate(self) -> Transition | None:
        return self._candidate

    def feed(self, ts: float, state: int) -> list[Transition]:
        """Alimente un point ; renvoie les transitions confirmées par ce point."""
        if self.state is None:
            # Premier point : il fixe l'état. Un état initial actif ouvre un épisode.
            self.state = state
            return [Transition(ts, state)] if state == 1 else []

        cand = self._candidate
        if cand is None:
            if state != self.state:
                self._candidate = Transition(ts, state)
            return []

        if state == cand.state:
            return []  # répétition du candidat
        # Retour à l'état confirmé.
        if ts - cand.ts < self.debounce_s:
            self._candidate = None  # rebond : le candidat n'a pas tenu
            return []
        self.state = cand.state
        self._candidate = Transition(ts, state)
        return [cand]

    def flush(self, now: float) -> list[Transition]:
        """Confirme le candidat s'il a tenu `debounce_s`. À appeler régulièrement."""
        cand = self._candidate
        if cand is not None and now - cand.ts >= self.debounce_s:
            self.state = cand.state
            self._candidate = None
            return [cand]
        return []


def transitions_from_points(
    points: Iterable[tuple[float, Any]],
    *,
    invert: bool = False,
    debounce_s: float = 2.0,
    initial_state: int | None = None,
    now: float | None = None,
) -> list[Transition]:
    """Traitement par lot (backfill) : points `(ts, valeur brute)` triés → transitions."""
    deb = Debouncer(debounce_s, initial_state)
    out: list[Transition] = []
    last_ts: float | None = None
    for ts, raw in points:
        state = normalize(raw, invert)
        if state is None:
            continue
        out.extend(deb.feed(ts, state))
        last_ts = ts
    if last_ts is not None:
        out.extend(deb.flush(now if now is not None else last_ts + debounce_s))
    return out


def episodes_from_transitions(
    transitions: Iterable[Transition],
) -> list[tuple[float, float | None]]:
    """Transitions alternées → épisodes `(début, fin)` ; `fin` est None si en cours."""
    episodes: list[tuple[float, float | None]] = []
    start: float | None = None
    for tr in transitions:
        if tr.state == 1 and start is None:
            start = tr.ts
        elif tr.state == 0 and start is not None:
            episodes.append((start, tr.ts))
            start = None
    if start is not None:
        episodes.append((start, None))
    return episodes
