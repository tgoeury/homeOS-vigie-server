"""Règles utilisateur : un petit langage déclaratif, validé, évalué sans LLM.

Format v2 (`RuleSpec`) : une condition logique, arbre de `all` (ET), `any` (OU) et `not`
(NON), dont les feuilles portent sur :

- `state`        : l'état d'un ou plusieurs capteurs binaires (« au moins un » ou « tous »),
                   éventuellement maintenu depuis plus de `for_s` secondes ;
- `measure`      : la valeur d'un capteur de mesure (en dessous, au-dessus, dans ou hors
                   d'une plage), éventuellement depuis plus de `for_s` secondes ;
- `silence`      : un ou plusieurs capteurs dont plus rien n'arrive depuis `for_s` secondes
                   (sonde à plat, sauvegarde qui n'a pas tourné) ;
- `outdoor_temp` : la température extérieure (en dessous, au-dessus) ;
- `raining`      : la pluie ;
- `time`         : une plage horaire locale, qui peut enjamber minuit.

Deux façons de déclencher :

- `at` renseigné : la condition est vérifiée une fois, à cette heure-là (« à 21 h, si… ») ;
- sinon, **dès que** la condition devient vraie ; puis de nouveau chaque fois qu'un capteur
  supplémentaire la rend vraie (une porte s'ouvre alors qu'une fenêtre l'était déjà), mais
  jamais deux fois pour la même situation.

Gravité : `threat` (menace : relancée tant que personne n'en a accusé réception) ou
`reminder` (rappel : un seul message, rien n'est attendu).

Le format v1 (`RuleDefinition`, trois types figés) reste accepté partout : il est converti
en v2 (`upgrade`). Les agents du chat le produisent encore.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, model_validator

ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]
MAX_DEPTH = 6
MAX_CONDITIONS = 40
_DAY_NAMES = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]


# ── format v1 (historique) ──────────────────────────────────────────────────
class TimeWindow(BaseModel):
    """Plage horaire locale ; peut enjamber minuit (22:00 → 06:00)."""

    start: time
    end: time

    def contains(self, t: time) -> bool:
        if self.start <= self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end


class WeatherPredicate(BaseModel):
    outdoor_temp_below: float | None = None
    outdoor_temp_above: float | None = None
    is_raining: bool | None = None


class RuleDefinition(BaseModel):
    """Format v1 : trois types figés, un seul état surveillé. Converti en v2 par `upgrade`."""

    type: Literal["state_at_time", "state_during_window", "state_for_duration"]
    sensor_ids: list[int] = Field(default_factory=list, description="vide = tous les capteurs")
    state: Literal[0, 1] = 1
    at: time | None = None
    window: TimeWindow | None = None
    duration_s: int | None = Field(default=None, gt=0)
    days: list[int] = Field(default_factory=lambda: list(ALL_DAYS), description="0 = lundi")
    weather: WeatherPredicate | None = None
    repeat: Literal["once", "daily"] = "daily"

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if self.type == "state_at_time" and self.at is None:
            raise ValueError("`at` est requis pour une règle state_at_time")
        if self.type == "state_during_window" and self.window is None:
            raise ValueError("`window` est requis pour une règle state_during_window")
        if self.type == "state_for_duration" and self.duration_s is None:
            raise ValueError("`duration_s` est requis pour une règle state_for_duration")
        _check_days(self.days)
        return self


# ── format v2 ───────────────────────────────────────────────────────────────
class StateCondition(BaseModel):
    """État d'un ou plusieurs capteurs binaires."""

    op: Literal["state"]
    sensor_ids: list[int] = Field(
        default_factory=list, description="vide = tous les capteurs surveillés"
    )
    state: Literal[0, 1] = Field(default=1, description="1 = ouvert / actif, 0 = fermé / inactif")
    quantifier: Literal["any", "all"] = Field(
        default="any", description="any : au moins un capteur ; all : tous"
    )
    for_s: int | None = Field(default=None, gt=0, description="dans cet état depuis au moins")


class MeasureCondition(BaseModel):
    """Valeur d'un capteur de mesure (température du réfrigérateur…)."""

    op: Literal["measure"]
    sensor_id: int
    cmp: Literal["below", "above", "between", "outside"]
    value: float = Field(description="seuil ; borne basse pour between / outside")
    high: float | None = Field(default=None, description="borne haute pour between / outside")
    for_s: int | None = Field(default=None, gt=0, description="vraie depuis au moins")

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        if self.cmp in ("between", "outside") and (self.high is None or self.high <= self.value):
            raise ValueError("une plage demande une borne haute supérieure à la borne basse")
        return self

    def holds(self, v: float) -> bool:
        if self.cmp == "below":
            return v < self.value
        if self.cmp == "above":
            return v > self.value
        assert self.high is not None
        inside = self.value <= v <= self.high
        return inside if self.cmp == "between" else not inside


class SilenceCondition(BaseModel):
    """Au moins un des capteurs n'a rien envoyé depuis longtemps (« aucun message depuis »)."""

    op: Literal["silence"]
    sensor_ids: list[int] = Field(min_length=1)
    for_s: int = Field(ge=60, description="rien reçu depuis au moins")


class OutdoorTempCondition(BaseModel):
    op: Literal["outdoor_temp"]
    cmp: Literal["below", "above"]
    value: float


class RainCondition(BaseModel):
    op: Literal["raining"]
    value: bool = True


class TimeCondition(BaseModel):
    """Plage horaire locale ; peut enjamber minuit."""

    op: Literal["time"]
    start: time
    end: time

    def contains(self, t: time) -> bool:
        return TimeWindow(start=self.start, end=self.end).contains(t)


class AllCondition(BaseModel):
    """ET : toutes les conditions."""

    op: Literal["all"]
    items: list[Condition] = Field(min_length=1)


class AnyCondition(BaseModel):
    """OU : au moins une des conditions."""

    op: Literal["any"]
    items: list[Condition] = Field(min_length=1)


class NotCondition(BaseModel):
    """NON."""

    op: Literal["not"]
    item: Condition


Condition = Annotated[
    StateCondition
    | MeasureCondition
    | SilenceCondition
    | OutdoorTempCondition
    | RainCondition
    | TimeCondition
    | AllCondition
    | AnyCondition
    | NotCondition,
    Field(discriminator="op"),
]
AllCondition.model_rebuild()
AnyCondition.model_rebuild()
NotCondition.model_rebuild()


class RuleSpec(BaseModel):
    """Règle v2. Un dictionnaire au format v1 est converti à la validation."""

    version: Literal[2] = 2
    when: Condition
    at: time | None = Field(
        default=None, description="vérifiée une fois à cette heure ; vide = dès que vraie"
    )
    days: list[int] = Field(default_factory=lambda: list(ALL_DAYS), description="0 = lundi")
    severity: Literal["threat", "reminder"] = Field(
        default="threat", description="threat : menace, relancée ; reminder : simple rappel"
    )
    repeat: Literal["once", "daily"] = Field(
        default="daily", description="once : désactivée après le premier déclenchement"
    )

    @model_validator(mode="before")
    @classmethod
    def _upgrade_v1(cls, data: Any) -> Any:
        if isinstance(data, RuleDefinition):
            return upgrade(data).model_dump()
        if isinstance(data, dict) and "type" in data and "when" not in data:
            return upgrade(RuleDefinition.model_validate(data)).model_dump()
        return data

    @model_validator(mode="after")
    def _check(self) -> Self:
        _check_days(self.days)
        conditions = list(walk(self.when))
        if len(conditions) > MAX_CONDITIONS:
            raise ValueError(f"règle trop longue : {MAX_CONDITIONS} conditions au plus")
        if _depth(self.when) > MAX_DEPTH:
            raise ValueError(f"règle trop imbriquée : {MAX_DEPTH} niveaux au plus")
        if not any(
            isinstance(c, StateCondition | MeasureCondition | SilenceCondition) for c in conditions
        ):
            raise ValueError("une règle doit porter sur au moins un capteur")
        return self


def _check_days(days: list[int]) -> None:
    if not days or any(d < 0 or d > 6 for d in days):
        raise ValueError("`days` doit contenir des jours entre 0 (lundi) et 6 (dimanche)")


def walk(cond: Condition) -> Iterable[Condition]:
    """Toutes les conditions de l'arbre, la racine comprise."""
    yield cond
    if isinstance(cond, AllCondition | AnyCondition):
        for item in cond.items:
            yield from walk(item)
    elif isinstance(cond, NotCondition):
        yield from walk(cond.item)


def _depth(cond: Condition) -> int:
    if isinstance(cond, AllCondition | AnyCondition):
        return 1 + max(_depth(i) for i in cond.items)
    if isinstance(cond, NotCondition):
        return 1 + _depth(cond.item)
    return 1


def sensor_ids_of(spec: RuleSpec) -> set[int]:
    """Capteurs nommés par la règle (une condition sans capteur vise tous les capteurs)."""
    return state_sensor_ids(spec) | measure_sensor_ids(spec) | silence_sensor_ids(spec)


def state_sensor_ids(spec: RuleSpec) -> set[int]:
    return {sid for c in walk(spec.when) if isinstance(c, StateCondition) for sid in c.sensor_ids}


def measure_sensor_ids(spec: RuleSpec) -> set[int]:
    return {c.sensor_id for c in walk(spec.when) if isinstance(c, MeasureCondition)}


def silence_sensor_ids(spec: RuleSpec) -> set[int]:
    return {sid for c in walk(spec.when) if isinstance(c, SilenceCondition) for sid in c.sensor_ids}


def upgrade(rule: RuleDefinition) -> RuleSpec:
    """Convertit une règle v1 en v2, à comportement identique."""
    state = StateCondition(
        op="state",
        sensor_ids=list(rule.sensor_ids),
        state=rule.state,
        for_s=rule.duration_s if rule.type == "state_for_duration" else None,
    )
    items: list[Condition] = [state]
    if rule.type == "state_during_window":
        assert rule.window is not None
        items.insert(0, TimeCondition(op="time", start=rule.window.start, end=rule.window.end))
    if rule.weather is not None:
        w = rule.weather
        if w.outdoor_temp_below is not None:
            items.append(
                OutdoorTempCondition(op="outdoor_temp", cmp="below", value=w.outdoor_temp_below)
            )
        if w.outdoor_temp_above is not None:
            items.append(
                OutdoorTempCondition(op="outdoor_temp", cmp="above", value=w.outdoor_temp_above)
            )
        if w.is_raining is not None:
            items.append(RainCondition(op="raining", value=w.is_raining))
    when: Condition = items[0] if len(items) == 1 else AllCondition(op="all", items=items)
    return RuleSpec(
        when=when,
        at=rule.at if rule.type == "state_at_time" else None,
        days=list(rule.days),
        repeat=rule.repeat,
    )


def parse_rule(data: Any) -> RuleSpec:
    """Règle lue en base ou reçue d'un agent, au format v1 ou v2."""
    return RuleSpec.model_validate(data)


# ── évaluation ──────────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class SensorSnapshot:
    sensor_id: int
    state: int | None
    since: float | None  # début de l'état courant (epoch)


@dataclass(frozen=True, slots=True)
class Heard:
    """Dernières nouvelles d'un capteur, tous types confondus."""

    last: float  # dernier message (à défaut, ajout du capteur)
    link_since: float  # dernier changement de la liaison : démarrage, connexion, coupure


@dataclass(frozen=True, slots=True)
class WeatherNow:
    temp_c: float | None = None
    raining: bool | None = None


Witness = tuple[int, float]  # (capteur, début de son état) : ce qui rend la condition vraie
Reading = tuple[float, float]  # (horodatage, valeur) d'un capteur de mesure

# Après un démarrage ou une coupure, délai d'écoute avant de juger un silence : celui de la
# règle, plafonné ici (une tâche quotidienne n'attend pas un jour de plus à chaque redémarrage).
SILENCE_GRACE_S = 3600
MEASURE_MAX_AGE_S = 3 * 3600  # au-delà, la dernière valeur est périmée : condition non remplie


@dataclass(frozen=True, slots=True)
class RuleContext:
    now_local: datetime
    sensors: Mapping[int, SensorSnapshot]  # capteurs utilisables, par identifiant
    watched: frozenset[int]  # capteurs visés par une condition sans capteur nommé
    weather: WeatherNow | None = None
    # Relevés récents des capteurs de mesure, du plus ancien au plus récent.
    measures: Mapping[int, Sequence[Reading]] = field(default_factory=dict)
    measure_max_age_s: float = MEASURE_MAX_AGE_S
    heard: Mapping[int, Heard] = field(default_factory=dict)


def evaluate(cond: Condition, ctx: RuleContext) -> tuple[bool, frozenset[Witness]]:
    """Valeur de la condition, et les capteurs qui la rendent vraie."""
    if isinstance(cond, StateCondition):
        return _state(cond, ctx)
    if isinstance(cond, MeasureCondition):
        return _measure(cond, ctx)
    if isinstance(cond, SilenceCondition):
        silent = _silence(cond, ctx)
        return bool(silent), silent
    if isinstance(cond, AllCondition):
        witnesses: set[Witness] = set()
        for item in cond.items:
            ok, found = evaluate(item, ctx)
            if not ok:
                return False, frozenset()
            witnesses |= found
        return True, frozenset(witnesses)
    if isinstance(cond, AnyCondition):
        witnesses = set()
        any_ok = False
        for item in cond.items:
            ok, found = evaluate(item, ctx)
            if ok:
                any_ok = True
                witnesses |= found
        return any_ok, frozenset(witnesses)
    if isinstance(cond, NotCondition):
        ok, _ = evaluate(cond.item, ctx)
        return not ok, frozenset()
    if isinstance(cond, TimeCondition):
        return cond.contains(ctx.now_local.time()), frozenset()
    weather = ctx.weather
    if isinstance(cond, OutdoorTempCondition):
        # Météo inconnue : la condition n'est pas remplie (on ne déclenche pas à l'aveugle).
        if weather is None or weather.temp_c is None:
            return False, frozenset()
        if cond.cmp == "below":
            return weather.temp_c < cond.value, frozenset()
        return weather.temp_c > cond.value, frozenset()
    if weather is None or weather.raining is None:
        return False, frozenset()
    return weather.raining == cond.value, frozenset()


def _state(cond: StateCondition, ctx: RuleContext) -> tuple[bool, frozenset[Witness]]:
    scope = cond.sensor_ids or sorted(ctx.watched)
    known = [
        s
        for sid in scope
        if (s := ctx.sensors.get(sid)) is not None and s.state is not None and s.since is not None
    ]
    now_ts = ctx.now_local.timestamp()

    def holds(s: SensorSnapshot) -> bool:
        assert s.since is not None
        return s.state == cond.state and (cond.for_s is None or now_ts - s.since >= cond.for_s)

    if cond.quantifier == "all":
        # « Tous » : un capteur nommé dont l'état est inconnu empêche de conclure.
        if cond.sensor_ids and len(known) < len(scope):
            return False, frozenset()
        if not known or not all(holds(s) for s in known):
            return False, frozenset()
        return True, frozenset((s.sensor_id, s.since) for s in known if s.since is not None)
    hits = frozenset((s.sensor_id, s.since) for s in known if holds(s) and s.since is not None)
    return bool(hits), hits


def _measure(cond: MeasureCondition, ctx: RuleContext) -> tuple[bool, frozenset[Witness]]:
    readings = ctx.measures.get(cond.sensor_id) or ()
    now_ts = ctx.now_local.timestamp()
    if not readings or now_ts - readings[-1][0] > ctx.measure_max_age_s:
        return False, frozenset()  # valeur inconnue ou périmée : on ne conclut pas
    if not cond.holds(readings[-1][1]):
        return False, frozenset()
    # Début de la série de relevés qui remplissent la condition sans interruption.
    since = readings[-1][0]
    for ts, value in reversed(readings):
        if not cond.holds(value):
            break
        since = ts
    if cond.for_s is not None and now_ts - since < cond.for_s:
        return False, frozenset()
    return True, frozenset({(cond.sensor_id, since)})


def _silence(cond: SilenceCondition, ctx: RuleContext) -> frozenset[Witness]:
    now_ts = ctx.now_local.timestamp()
    grace = min(cond.for_s, SILENCE_GRACE_S)
    return frozenset(
        (sid, h.last)
        for sid in cond.sensor_ids
        if (h := ctx.heard.get(sid)) is not None
        and now_ts - h.last >= cond.for_s
        and now_ts - h.link_since >= grace
    )


def silent_witnesses(spec: RuleSpec, ctx: RuleContext) -> frozenset[Witness]:
    """Témoins dus à un silence : l'alerte les décrit autrement qu'un état ou une mesure."""
    return frozenset(
        w for c in walk(spec.when) if isinstance(c, SilenceCondition) for w in _silence(c, ctx)
    )


@dataclass(frozen=True, slots=True)
class RuleFiring:
    dedupe_key: str
    witnesses: tuple[Witness, ...]  # capteurs à citer dans l'alerte, du plus ancien au plus récent


@dataclass
class RuleTracker:
    """Mémoire d'une règle entre deux évaluations : est-elle déjà vraie, pour qui ?"""

    active: bool = False
    reported: set[Witness] = field(default_factory=set)

    def step(
        self, rule_id: int, spec: RuleSpec, *, prev_local: datetime, ctx: RuleContext
    ) -> list[RuleFiring]:
        """Déclenchements entre `prev_local` (exclu) et `ctx.now_local` (inclus)."""
        now_local = ctx.now_local
        if spec.at is not None:
            firings: list[RuleFiring] = []
            day = prev_local.date()
            while day <= now_local.date():
                target = datetime.combine(day, spec.at, tzinfo=now_local.tzinfo)
                if prev_local < target <= now_local and target.weekday() in spec.days:
                    ok, witnesses = evaluate(spec.when, ctx)
                    if ok:
                        firings.append(
                            RuleFiring(f"rule:{rule_id}:{day.isoformat()}", _ordered(witnesses))
                        )
                day += timedelta(days=1)
            return firings

        ok, witnesses = (
            evaluate(spec.when, ctx) if now_local.weekday() in spec.days else (False, frozenset())
        )
        if not ok:
            self.active = False
            self.reported.clear()
            return []
        fresh = witnesses - self.reported
        rising = not self.active
        self.active = True
        self.reported |= witnesses
        if not rising and not fresh:
            return []
        batch = _ordered(fresh or witnesses)
        return [RuleFiring(_dedupe_key(rule_id, batch, now_local), batch)]


def _ordered(witnesses: Iterable[Witness]) -> tuple[Witness, ...]:
    return tuple(sorted(witnesses, key=lambda w: (w[1], w[0])))


def _dedupe_key(rule_id: int, batch: tuple[Witness, ...], now_local: datetime) -> str:
    """Stable d'un redémarrage à l'autre : la même situation ne se signale pas deux fois."""
    if len(batch) == 1:
        sid, since = batch[0]
        return f"rule:{rule_id}:{sid}:{int(since)}"  # même clé qu'en v1
    if batch:
        digest = hashlib.sha1(
            ",".join(f"{sid}@{int(since)}" for sid, since in batch).encode()
        ).hexdigest()[:16]
        return f"rule:{rule_id}:{digest}"
    # Vraie sans capteur témoin (seul un NON porte sur les capteurs) : une fois par minute
    # de début d'activation, au plus.
    return f"rule:{rule_id}:t{int(now_local.timestamp() // 60)}"


# ── description en français ─────────────────────────────────────────────────
def describe(
    rule: RuleSpec | RuleDefinition,
    names: Mapping[int, str] | None = None,
    units: Mapping[int, str] | None = None,
    words: Mapping[int, tuple[str, str]] | None = None,
) -> str:
    """Reformulation française d'une règle, pour confirmation et affichage.

    `words` : mots des états 1 et 0 des capteurs qui ne s'ouvrent ni ne se ferment.
    """
    if isinstance(rule, RuleDefinition):
        return _describe_v1(rule)
    names = names or {}
    core = _phrase(rule.when, names, units or {}, words or {}, top=True)
    head = f"à {rule.at:%H:%M}, si {core}" if rule.at is not None else f"dès que {core}"
    if len(rule.days) < 7:
        head += " (les " + ", ".join(_DAY_NAMES[d] for d in sorted(rule.days)) + ")"
    return head


def _sensor_list(ids: list[int], names: Mapping[int, str], joiner: str) -> str:
    labels = [f"« {names.get(i, f'capteur {i}')} »" for i in ids]
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + f" {joiner} " + labels[-1]


def _duration(seconds: int) -> str:
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h" + (f" {rest:02d}" if rest else "")


def _number(value: float, unit: str) -> str:
    return f"{value:g}" + (f" {unit}" if unit else "")


def _phrase(
    cond: Condition,
    names: Mapping[int, str],
    units: Mapping[int, str],
    words: Mapping[int, tuple[str, str]],
    top: bool = False,
) -> str:
    if isinstance(cond, StateCondition):
        word, plural = ("ouvert", "ouverts") if cond.state == 1 else ("fermé", "fermés")
        own = {words.get(sid) for sid in cond.sensor_ids}
        if len(own) == 1 and (pair := own.pop()) is not None:
            word = plural = pair[0 if cond.state == 1 else 1]
        if not cond.sensor_ids:
            subject = (
                "tous les capteurs surveillés sont"
                if cond.quantifier == "all"
                else "un capteur est"
            )
            text = f"{subject} {plural if cond.quantifier == 'all' else word}"
        elif len(cond.sensor_ids) == 1:
            text = f"{_sensor_list(cond.sensor_ids, names, 'et')} est {word}"
        elif cond.quantifier == "all":
            text = f"{_sensor_list(cond.sensor_ids, names, 'et')} sont tous {plural}"
        else:
            text = f"{_sensor_list(cond.sensor_ids, names, 'ou')} est {word}"
        if cond.for_s is not None:
            text += f" depuis plus de {_duration(cond.for_s)}"
        return text
    if isinstance(cond, MeasureCondition):
        unit = units.get(cond.sensor_id, "")
        subject = _sensor_list([cond.sensor_id], names, "et")
        if cond.cmp == "below":
            text = f"{subject} est en dessous de {_number(cond.value, unit)}"
        elif cond.cmp == "above":
            text = f"{subject} est au-dessus de {_number(cond.value, unit)}"
        else:
            assert cond.high is not None
            where = "entre" if cond.cmp == "between" else "hors de l'intervalle"
            text = f"{subject} est {where} {cond.value:g} et {_number(cond.high, unit)}"
        if cond.for_s is not None:
            text += f" depuis plus de {_duration(cond.for_s)}"
        return text
    if isinstance(cond, SilenceCondition):
        subject = _sensor_list(cond.sensor_ids, names, "ou")
        return f"{subject} n'a rien envoyé depuis plus de {_duration(cond.for_s)}"
    if isinstance(cond, OutdoorTempCondition):
        return f"il fait {'moins' if cond.cmp == 'below' else 'plus'} de {cond.value:g} °C dehors"
    if isinstance(cond, RainCondition):
        return "il pleut" if cond.value else "il ne pleut pas"
    if isinstance(cond, TimeCondition):
        return f"il est entre {cond.start:%H:%M} et {cond.end:%H:%M}"
    if isinstance(cond, NotCondition):
        return f"pas ({_phrase(cond.item, names, units, words, top=True)})"
    joiner = " et " if isinstance(cond, AllCondition) else " ou "
    text = joiner.join(_phrase(item, names, units, words) for item in cond.items)
    return text if top or len(cond.items) == 1 else f"({text})"


def _describe_v1(rule: RuleDefinition) -> str:
    state = "actif (ouvert)" if rule.state == 1 else "inactif (fermé)"
    if rule.type == "state_at_time":
        assert rule.at is not None
        core = f"à {rule.at:%H:%M}, si le capteur est {state}"
    elif rule.type == "state_during_window":
        assert rule.window is not None
        core = (
            f"entre {rule.window.start:%H:%M} et {rule.window.end:%H:%M}, si le capteur est {state}"
        )
    else:
        assert rule.duration_s is not None
        core = f"si le capteur reste {state} plus de {rule.duration_s // 60} min"
    extras: list[str] = []
    if rule.weather:
        if rule.weather.outdoor_temp_below is not None:
            extras.append(f"moins de {rule.weather.outdoor_temp_below:g} °C dehors")
        if rule.weather.outdoor_temp_above is not None:
            extras.append(f"plus de {rule.weather.outdoor_temp_above:g} °C dehors")
        if rule.weather.is_raining is not None:
            extras.append("il pleut" if rule.weather.is_raining else "il ne pleut pas")
    if len(rule.days) < 7:
        extras.append("les " + ", ".join(_DAY_NAMES[d] for d in sorted(rule.days)))
    return core + (" (" + " ; ".join(extras) + ")" if extras else "")
