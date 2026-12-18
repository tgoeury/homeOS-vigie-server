"""Du message libre à la réponse : routage, agent spécialisé, action proposée.

Le LLM traduit, il ne décide pas : il produit des structures validées. Toute action
revient à l'edge, qui la revalide et demande confirmation avant un effet de bord.
"""

from __future__ import annotations

import asyncio
import difflib
import re
import time
import unicodedata
from datetime import datetime
from datetime import time as dtime
from typing import Literal
from zoneinfo import ZoneInfo

import structlog
from pydantic import BaseModel
from pydantic_ai import Agent, ModelSettings, NativeOutput
from pydantic_ai.models import Model
from vigie_core.explain import format_clock, format_duration, format_measure, state_label
from vigie_core.rules import (
    AllCondition,
    Condition,
    MeasureCondition,
    OutdoorTempCondition,
    RuleDefinition,
    RuleSpec,
    StateCondition,
    TimeCondition,
    TimeWindow,
    WeatherPredicate,
    describe,
    upgrade,
)
from vigie_core.types import SensorKind

from vigie_agents import prompts
from vigie_agents.config import AgentSettings
from vigie_agents.models import build_model, is_local
from vigie_agents.schemas import (
    Action,
    AgentName,
    AlertReplyOutput,
    AnswerAlert,
    Context,
    Intent,
    InterpretRequest,
    InterpretResponse,
    ProposeRule,
    QuestionQuery,
    RouterOutput,
    RuleProposal,
    SensorCtx,
    SetAway,
)

log = structlog.get_logger(__name__)

HELP = (
    "Je peux répondre à une question sur les capteurs, créer une règle (« préviens-moi si… ») "
    "ou noter votre réponse à une alerte."
)
_KINDS = {
    "door_exterior": "porte extérieure",
    "door_interior": "porte intérieure",
    "window": "fenêtre",
    "motion": "détecteur de mouvement",
    "other": "capteur",
}
# Sur processeur, un seul appel au modèle local à la fois.
_LOCAL_LOCK = asyncio.Lock()
# Température nulle en local : une classification doit donner la même réponse à chaque fois.
# Les fournisseurs externes gardent leurs réglages (certains refusent ce paramètre).
_LOCAL_SETTINGS = ModelSettings(temperature=0.0)


class Models:
    """Résout le modèle de chaque agent, tel que l'utilisateur l'a affecté."""

    def __init__(self, request: InterpretRequest, settings: AgentSettings) -> None:
        self._request = request
        self._settings = settings
        self.used: dict[str, str] = {}

    def spec(self, agent: AgentName) -> str:
        return (
            self._request.routes.get(agent)
            or self._request.default_model
            or self._settings.default_model
        )

    def get(self, agent: AgentName) -> tuple[str, Model]:
        spec = self.spec(agent)
        self.used[agent] = spec
        return spec, build_model(spec, self._settings)


async def _structured[T: BaseModel](
    agent: AgentName, instructions: str, prompt: str, output: type[T], models: Models
) -> T:
    spec, model = models.get(agent)
    # En local, la sortie est contrainte par le schéma JSON à la génération ; ailleurs,
    # Pydantic AI choisit le mode adapté au modèle.
    output_type = NativeOutput(output) if is_local(spec) else output
    runner: Agent[None, T] = Agent(output_type=output_type, instructions=instructions, retries=2)
    if is_local(spec):
        async with _LOCAL_LOCK:
            result = await runner.run(prompt, model=model, model_settings=_LOCAL_SETTINGS)
    else:
        result = await runner.run(prompt, model=model)
    return result.output


# ── rendu du contexte ───────────────────────────────────────────────────────
def render_context(ctx: Context, max_episodes: int = 60) -> str:
    tz = ZoneInfo(ctx.timezone)
    now = datetime.fromtimestamp(ctx.now, tz)
    days = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    lines = [
        f"Heure actuelle : {days[now.weekday()]} {now.day}/{now.month}, "
        f"{format_clock(ctx.now, tz)}."
    ]
    if ctx.outdoor_temp_c is not None:
        rain = "" if ctx.raining is None else (", il pleut" if ctx.raining else ", pas de pluie")
        lines.append(f"Météo extérieure : {round(ctx.outdoor_temp_c)} °C{rain}.")
    lines.append(
        "Mode actif : " + (", ".join(ctx.active_modes) if ctx.active_modes else "aucun") + "."
    )
    lines.append("État des capteurs :")
    for s in ctx.sensors:
        what = "mesure" if s.value_type == "numeric" else _KINDS.get(s.kind, "capteur")
        if s.category == "security":
            what = "capteur de sécurité"
        about = f" — {s.description}" if s.description else ""
        lines.append(f"- {s.name} ({what}) : {_reading(s, ctx)}{about}")
    if ctx.episodes:
        lines.append("Ouvertures des dernières 24 heures, de la plus récente à la plus ancienne :")
        for e in sorted(ctx.episodes, key=lambda e: e.start_ts, reverse=True)[:max_episodes]:
            ago = format_duration(ctx.now - e.start_ts)
            length = (
                "toujours en cours"
                if e.end_ts is None
                else f"pendant {format_duration(e.end_ts - e.start_ts)}"
            )
            lines.append(
                f"- {e.sensor_name} : à {format_clock(e.start_ts, tz)} (il y a {ago}), {length}"
            )
    else:
        lines.append("Aucune ouverture dans les dernières 24 heures.")
    if ctx.alerts:
        lines.append("Alertes des dernières 24 heures :")
        for a in ctx.alerts:
            lines.append(f"- {format_clock(a.ts, tz)} : {a.sensor_name} ({a.status})")
    else:
        lines.append("Aucune alerte dans les dernières 24 heures.")
    return "\n".join(lines)


def _reading(sensor: SensorCtx, ctx: Context) -> str:
    """« ouverte depuis 2 h 00 », « 4,9 °C (relevé il y a 12 min) »."""
    if sensor.value_type == "numeric":
        age = (
            f" (relevé il y a {format_duration(ctx.now - sensor.value_ts)})"
            if sensor.value_ts
            else ""
        )
        return format_measure(sensor.value, sensor.unit) + age
    kind = (
        SensorKind(sensor.kind)
        if sensor.kind in SensorKind._value2member_map_
        else SensorKind.OTHER
    )
    since = f" depuis {format_duration(ctx.now - sensor.state_since)}" if sensor.state_since else ""
    return f"{state_label(kind, sensor.state, sensor.category)}{since}"


# ── règles : de la proposition du modèle à une définition validée ───────────
# Mots familiers ramenés au mot du nom de capteur : « le frigo » désigne « Réfrigérateur ».
_SYNONYMS = {
    "frigo": "refrigerateur",
    "frigidaire": "refrigerateur",
    "congelo": "congelateur",
    "temp": "temperature",
}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    return " ".join(_SYNONYMS.get(w, w) for w in words)


def match_sensors(names: list[str], sensors: list[SensorCtx]) -> tuple[list[SensorCtx], list[str]]:
    """Rapproche les noms cités des capteurs réels. Renvoie (trouvés, noms inconnus)."""
    index = {_fold(s.name): s for s in sensors}
    found: list[SensorCtx] = []
    unknown: list[str] = []
    for name in names:
        key = _fold(name)
        match = index.get(key)
        if match is None:
            close = difflib.get_close_matches(key, list(index), n=1, cutoff=0.72)
            match = index[close[0]] if close else None
        if match is None:
            # Dernier recours : le nom cité est contenu dans un seul nom de capteur.
            inside = [s for k, s in index.items() if key and key in k]
            match = inside[0] if len(inside) == 1 else None
        if match is None:
            unknown.append(name)
        elif match not in found:
            found.append(match)
    return found, unknown


class RuleIncomplete(ValueError):
    """Il manque une information : le message est la question à poser à la personne."""


_TIME = re.compile(r"(?<!\d)(\d{1,2})\s*(?:h|:)\s*(\d{2})?(?!\d)", re.IGNORECASE)
_DURATION = re.compile(r"(\d+)\s*(h(?:eures?)?|min(?:utes?)?|mn)\b", re.IGNORECASE)


_WORD_TIMES = {"minuit": dtime(0, 0), "midi": dtime(12, 0)}
_TEMPERATURE = re.compile(r"moins de\s+(-?\d+(?:[.,]\d+)?)\s*(?:°|degr)", re.IGNORECASE)
# Tournures qui demandent sans ambiguïté d'être prévenu : inutile d'interroger le routeur.
_RULE_CUE = re.compile(
    r"\b(?:pr[ée]viens|alerte|avertis|signale|notifie|dis|rappelle)[- ]moi\b"
    r".*\b(?:si|quand|d[èe]s que|toute?s?)\b"
    r"|\b[êe]tre (?:pr[ée]venue?|averti|alert[ée])e?\b",
    re.IGNORECASE,
)


def times_in(text: str) -> list[dtime]:
    """Heures citées dans un message, dans l'ordre : « 22h30 », « 6 h », « 23:15 », « minuit »."""
    found: list[tuple[int, dtime]] = []
    for match in _TIME.finditer(text):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if hour < 24 and minute < 60:
            found.append((match.start(), dtime(hour, minute)))
    for word, value in _WORD_TIMES.items():
        found.extend((m.start(), value) for m in re.finditer(rf"\b{word}\b", text, re.IGNORECASE))
    return [value for _, value in sorted(found)]


def duration_minutes_in(text: str) -> int:
    """Durée citée après « plus de », « depuis », « pendant » : « 2 heures », « 30 min »."""
    cue = r"(?:plus de|depuis|pendant|au[- ]del[aà] de)\s+"
    match = re.search(cue + _DURATION.pattern, text, re.IGNORECASE)
    if not match:
        return 0
    value, unit = int(match.group(1)), match.group(2).lower()
    return value * 60 if unit.startswith("h") else value


def temperature_below_in(text: str) -> float | None:
    match = _TEMPERATURE.search(text)
    return float(match.group(1).replace(",", ".")) if match else None


# Mots qui disent le genre du capteur, pas lequel : « la chambre 2 » suffit à désigner
# « Chambre 2 fenêtre ».
_GENERIC = {
    "fenetre",
    "fenetres",
    "porte",
    "portes",
    "capteur",
    "detecteur",
    "sonde",
    "temperature",
    "humidite",
    "mesure",
    "de",
    "la",
    "le",
    "du",
}
_AWAY_OFF = re.compile(
    r"\b(?:rentr[ée]e?s?|de retour|revenue?s?|je suis l[àa]|sommes l[àa])\b"
    r"|arr[êe]te[rz]? la surveillance|d[ée]sactive[rz]? (?:le mode )?absent",
    re.IGNORECASE,
)
_AWAY_ON = re.compile(
    r"\b(?:je pars|on part|nous partons|on s'en va|je m'en vais|je quitte|nous quittons)\b"
    r"|surveille tout|surveillance totale|active[rz]? (?:le mode )?absent",
    re.IGNORECASE,
)


def sensors_in(text: str, sensors: list[SensorCtx]) -> list[SensorCtx]:
    """Capteurs que le message désigne : tous les mots distinctifs du nom y figurent."""
    words = set(_fold(text).split())
    found: list[SensorCtx] = []
    for sensor in sensors:
        tokens = set(_fold(sensor.name).split())
        distinctive = tokens - _GENERIC or tokens
        if distinctive and distinctive <= words:
            found.append(sensor)
    return found


def quick_intent(text: str, alert_pending: bool) -> Intent | None:
    """Intention reconnue sans le modèle, quand la tournure ne laisse pas de doute.

    Un modèle de 3 milliards de paramètres se trompe d'intention une fois sur cinq ; ces
    tournures-là n'ont pas à en dépendre. Renvoie None quand il faut demander au modèle.
    """
    if _RULE_CUE.search(text):
        return "rule_request"
    if text.rstrip().endswith("?"):
        # Hors sujet compris : l'agent Questions répondra que les données ne le disent pas.
        return "question"
    if alert_pending:
        return None  # « c'est moi, je pars » répond d'abord à l'alerte
    if _AWAY_OFF.search(text):
        return "away_off"
    if _AWAY_ON.search(text):
        return "away_on"
    return None


def _clock(value: str) -> dtime | None:
    found = times_in(value)
    return found[0] if found else None


_NUMBER = r"(-?\d+(?:[.,]\d+)?)"
# « dépasse 8 », « au-dessus de 8 °C », « moins de 12 degrés » ; pas « plus de 30 minutes ».
_ABOVE = re.compile(
    r"(?:d[ée]passe|au[- ]dessus de|plus de|sup[ée]rieure? [àa]|monte [àa])\s*"
    + _NUMBER
    + r"(?!\s*(?:min|mn|h\b|heure|jour|s\b|sec))",
    re.IGNORECASE,
)
_BELOW = re.compile(
    r"(?:en[- ]dessous de|moins de|inf[ée]rieure? [àa]|descend (?:sous|[àa])|sous)\s*"
    + _NUMBER
    + r"(?!\s*(?:min|mn|h\b|heure|jour|s\b|sec))",
    re.IGNORECASE,
)
_OUTDOOR = re.compile(r"dehors|[àa] l'ext[ée]rieur|ext[ée]rieure?", re.IGNORECASE)
_CLOSED = re.compile(r"\bferm[ée]e?s?\b", re.IGNORECASE)
_NOT_CLOSED = re.compile(r"\b(?:pas|plus|jamais) ferm", re.IGNORECASE)
_ALL = re.compile(r"\btou(?:te)?s\b", re.IGNORECASE)
_REMINDER = re.compile(r"\brappelle[- ]moi\b|\bpense [àa]\b|\bn'oublie pas\b", re.IGNORECASE)
_KIND_WORDS = {
    "fenetre": ("window",),
    "fenetres": ("window",),
    "porte": ("door_exterior", "door_interior"),
    "portes": ("door_exterior", "door_interior"),
}


Cmp = Literal["below", "above"]


def comparisons_in(text: str) -> list[tuple[Cmp, float, bool]]:
    """Seuils cités, dans l'ordre : (below|above, valeur, vise la température extérieure)."""
    found: list[tuple[int, Cmp, float, bool]] = []
    patterns: tuple[tuple[Cmp, re.Pattern[str]], ...] = (("above", _ABOVE), ("below", _BELOW))
    for cmp, pattern in patterns:
        for match in pattern.finditer(text):
            after = text[match.end() : match.end() + 30]
            outdoor = bool(_OUTDOOR.search(after))
            found.append((match.start(), cmp, float(match.group(1).replace(",", ".")), outdoor))
    return [(cmp, value, outdoor) for _, cmp, value, outdoor in sorted(found)]


def build_rule(
    proposal: RuleProposal, sensors: list[SensorCtx], text: str = ""
) -> tuple[ProposeRule, list[SensorCtx]]:
    """Construit une règle validée par `vigie_core` (format v2).

    **Le message fait foi.** Un petit modèle invente volontiers une plage horaire ou une
    durée : dès que le message cite une heure, une durée, un seuil, « fermé » ou « toutes »,
    c'est lui qui est retenu. Le modèle ne fournit que les capteurs et le nom. Sans message
    (appel direct, hors du pipeline), les champs du modèle servent (format v1, converti).
    Lève `RuleIncomplete` (avec la question à poser) s'il manque une information.
    """
    found, unknown = match_sensors(proposal.sensor_names, sensors)
    mentioned = sensors_in(text, sensors)
    if mentioned:
        found = mentioned
    elif unknown:
        known = ", ".join(s.name for s in sensors)
        raise RuleIncomplete(f"Je ne reconnais pas « {unknown[0]} ». Capteurs connus : {known}.")
    if not text.strip():
        return _build_from_proposal(proposal, found)

    binary = [s for s in found if s.value_type != "numeric"]
    measures = [s for s in found if s.value_type == "numeric"]
    if not binary and not measures:
        # « toutes les fenêtres » : les capteurs de ce genre, sans en nommer un.
        kinds = {k for w in _fold(text).split() for k in _KIND_WORDS.get(w, ())}
        binary = [s for s in sensors if s.kind in kinds and s.value_type != "numeric"]

    quoted = times_in(text)
    duration_s = duration_minutes_in(text) * 60 or None
    comparisons = comparisons_in(text)
    outdoor = [c for c in comparisons if c[2] or not measures]  # sans mesure : la météo
    local = [c for c in comparisons if c not in outdoor]
    if measures and not local:
        unit = measures[0].unit or "la valeur"
        raise RuleIncomplete(f"À partir de quel seuil ({unit}) dois-je prévenir ?")
    if len(measures) > 1 and len(local) != len(measures):
        raise RuleIncomplete(
            "Quel seuil pour quel capteur ? Une mesure à la fois, s'il vous plaît."
        )

    items: list[Condition] = []
    if len(quoted) >= 2:
        items.append(TimeCondition(op="time", start=quoted[0], end=quoted[1]))
    if binary or not measures:
        closed = bool(_CLOSED.search(text)) and not _NOT_CLOSED.search(text)
        items.append(
            StateCondition(
                op="state",
                sensor_ids=[s.id for s in binary],
                state=0 if closed else 1,
                quantifier="all" if _ALL.search(text) and len(binary) != 1 else "any",
                for_s=duration_s,
            )
        )
    for sensor, (cmp, value, _) in zip(measures, local, strict=False):
        items.append(
            MeasureCondition(
                op="measure",
                sensor_id=sensor.id,
                cmp=cmp,
                value=value,
                for_s=duration_s if not binary else None,
            )
        )
    for cmp, value, _ in outdoor[:1]:
        items.append(OutdoorTempCondition(op="outdoor_temp", cmp=cmp, value=value))

    at = quoted[0] if len(quoted) == 1 else None
    # Un état seul, sans heure ni durée ni autre condition, signalerait chaque ouverture : c'est
    # le rôle du mode Absent. On demande alors quand vérifier.
    if at is None and len(quoted) < 2 and not duration_s and not measures and not outdoor:
        raise RuleIncomplete("À quelle heure dois-je vérifier ?")
    when: Condition = items[0] if len(items) == 1 else AllCondition(op="all", items=items)
    spec = RuleSpec(when=when, at=at, severity="reminder" if _REMINDER.search(text) else "threat")
    names = {s.id: s.name for s in sensors}
    units = {s.id: s.unit for s in sensors}
    name = proposal.name.strip()[:160] or describe(spec, names, units).capitalize()[:160]
    return ProposeRule(name=name, definition=spec), binary + measures


def _build_from_proposal(
    proposal: RuleProposal, found: list[SensorCtx]
) -> tuple[ProposeRule, list[SensorCtx]]:
    """Sans message : les champs du modèle (format v1), convertis en v2."""
    ids = [s.id for s in found]
    below = proposal.outdoor_temp_below
    weather = WeatherPredicate(outdoor_temp_below=below) if below is not None else None
    if proposal.kind == "at_time":
        at = _clock(proposal.at)
        if at is None:
            raise RuleIncomplete("À quelle heure dois-je vérifier ?")
        legacy = RuleDefinition(type="state_at_time", sensor_ids=ids, at=at, weather=weather)
    elif proposal.kind == "during_window":
        start, end = _clock(proposal.window_start), _clock(proposal.window_end)
        if start is None or end is None:
            raise RuleIncomplete("Entre quelle heure et quelle heure ?")
        legacy = RuleDefinition(
            type="state_during_window",
            sensor_ids=ids,
            window=TimeWindow(start=start, end=end),
            weather=weather,
        )
    else:
        if proposal.duration_minutes <= 0:
            raise RuleIncomplete("Au bout de combien de temps dois-je prévenir ?")
        legacy = RuleDefinition(
            type="state_for_duration",
            sensor_ids=ids,
            duration_s=proposal.duration_minutes * 60,
            weather=weather,
        )
    name = proposal.name.strip()[:160] or describe(legacy).capitalize()
    return ProposeRule(name=name, definition=upgrade(legacy)), found


# ── questions : le modèle classe, le code répond ────────────────────────────
_ALERT_STATUS = {
    "pending": "envoi en cours",
    "sent": "en attente de réponse",
    "reminded": "relancée",
    "unanswered": "sans réponse",
    "answered": "répondue",
}
_Q_ALERTS = re.compile(r"\balertes?\b")
_Q_OPENINGS = re.compile(
    r"a t (?:elle|il) ete ouvert|ont (?:elles|ils) ete ouvert|a ete ouvert|s est ouvert"
    r"|\bpassages?\b|\bouvertures?\b|combien de fois|derniere fois"
)
_Q_STATE = re.compile(r"ouvert|ferme|depuis quand|\betat\b")
_Q_MEASURE = re.compile(
    r"temperature|degres|humidite|combien fait|chaud|froid|valeur|mesure|consomm|puissance"
)
_Q_OUTDOOR = re.compile(r"dehors|exterieur")
# Mot de la question → unité des mesures visées, quand aucun capteur n'est nommé.
_MEASURE_UNITS = {"temperature": "°C", "degres": "°C", "humidite": "%", "puissance": "W"}
_Q_HOURS = re.compile(r"(\d+)\s*(?:dernieres?\s*)?heures?")
UNKNOWN_QUESTION = (
    "Je ne peux répondre qu'à propos des capteurs, des mesures, des ouvertures et des alertes "
    "des dernières 24 heures."
)


def question_kind(text: str, mentioned: bool, measure: bool = False) -> str | None:
    """Type de question reconnu sans le modèle ; None s'il faut le lui demander.

    `measure` : la question nomme un capteur de mesure.
    """
    folded = _fold(text)
    if _Q_ALERTS.search(folded):
        return "alerts"
    if _Q_OPENINGS.search(folded):
        return "openings"
    if measure or _Q_MEASURE.search(folded):
        return "measure"
    if _Q_STATE.search(folded):
        return "sensor_state" if mentioned else "open_now"
    return None


def period_hours(text: str, ctx: Context) -> float:
    """Période visée par la question, bornée aux 24 heures que couvre le contexte."""
    folded = _fold(text)
    match = _Q_HOURS.search(folded)
    if match:
        return float(min(24, max(1, int(match.group(1)))))
    if "aujourd hui" in folded:
        local = datetime.fromtimestamp(ctx.now, ZoneInfo(ctx.timezone))
        return max(1.0, local.hour + local.minute / 60)
    if "cette nuit" in folded or "la nuit" in folded:
        return 12.0
    return 24.0


def _state_line(sensor: SensorCtx, ctx: Context) -> str:
    return f"{sensor.name} : {_reading(sensor, ctx)}"


def _measure_answer(sensors: list[SensorCtx], text: str, ctx: Context) -> str:
    folded = _fold(text)
    chosen = [s for s in sensors if s.value_type == "numeric"]
    if not chosen and _Q_OUTDOOR.search(folded):
        if ctx.outdoor_temp_c is None:
            return "Je ne connais pas la température extérieure en ce moment."
        return f"Dehors : {format_measure(ctx.outdoor_temp_c, '°C')}."
    if not chosen:
        units = {u for word, u in _MEASURE_UNITS.items() if word in folded}
        chosen = [
            s for s in ctx.sensors if s.value_type == "numeric" and (not units or s.unit in units)
        ]
    if not chosen:
        return "Aucune mesure n'est suivie pour cela."
    return "\n".join(_state_line(s, ctx) + "." for s in chosen)


def render_answer(
    kind: str, sensors: list[SensorCtx], hours: float, ctx: Context, text: str = ""
) -> str:
    """Réponse exacte, écrite à partir des données : aucun texte n'est généré par un modèle."""
    tz = ZoneInfo(ctx.timezone)
    if kind == "unknown":
        return UNKNOWN_QUESTION
    if kind == "measure":
        return _measure_answer(sensors, text, ctx)
    if kind == "sensor_state" and sensors:
        return "\n".join(_state_line(s, ctx) + "." for s in sensors)
    if kind in ("open_now", "sensor_state"):
        active = [s for s in ctx.sensors if s.state == 1 and s.value_type != "numeric"]
        if not active:
            return "Tout est fermé."
        return "Ouvert en ce moment :\n" + "\n".join(f"• {_state_line(s, ctx)}" for s in active)
    span = "24 dernières heures" if hours >= 24 else f"{round(hours)} dernières heures"
    if hours <= 1:
        span = "60 dernières minutes"
    since = ctx.now - hours * 3600
    if kind == "alerts":
        alerts = [a for a in ctx.alerts if a.ts >= since]
        if not alerts:
            return f"Aucune alerte dans les {span}."
        lines = [
            f"• {format_clock(a.ts, tz)} — {a.sensor_name} "
            f"({_ALERT_STATUS.get(a.status, a.status)})"
            for a in alerts[:8]
        ]
        return f"{len(alerts)} alerte(s) dans les {span} :\n" + "\n".join(lines)
    names = {s.name for s in sensors}
    episodes = sorted(
        (e for e in ctx.episodes if e.start_ts >= since and (not names or e.sensor_name in names)),
        key=lambda e: e.start_ts,
        reverse=True,
    )
    scope = ", ".join(s.name for s in sensors) if sensors else "aucun capteur"
    if not episodes:
        return (
            f"Aucune ouverture dans les {span} ({scope})."
            if sensors
            else f"Aucune ouverture dans les {span}."
        )
    lines = []
    for e in episodes[:6]:
        length = (
            "toujours en cours"
            if e.end_ts is None
            else f"pendant {format_duration(e.end_ts - e.start_ts)}"
        )
        lines.append(f"• {e.sensor_name} à {format_clock(e.start_ts, tz)}, {length}")
    more = f"\n… et {len(episodes) - 6} autres." if len(episodes) > 6 else ""
    return f"{len(episodes)} ouverture(s) dans les {span} :\n" + "\n".join(lines) + more


async def answer_question(text: str, ctx: Context, models: Models) -> str:
    """Répond à une question. Le modèle n'est consulté que si la tournure ne suffit pas, et
    seulement pour dire *quelle* question est posée : un petit modèle qui rédige la réponse
    affirme des choses fausses (constaté : « l'entrée est ouverte » alors que tout était fermé)."""
    mentioned = sensors_in(text, ctx.sensors)
    measure = any(s.value_type == "numeric" for s in mentioned)
    kind = question_kind(text, bool(mentioned), measure)
    if kind is None:
        names = "\n".join(f"- {s.name}" for s in ctx.sensors)
        prompt = f"Capteurs du logement :\n{names}\n\nQuestion : {text}"
        query = await _structured("questions", prompts.QUESTIONS, prompt, QuestionQuery, models)
        kind = query.kind
        if not mentioned:
            mentioned, _ = match_sensors(query.sensor_names, ctx.sensors)
    return render_answer(kind, mentioned, period_hours(text, ctx), ctx, text)


# ── pipeline ────────────────────────────────────────────────────────────────
async def interpret(request: InterpretRequest, settings: AgentSettings) -> InterpretResponse:
    started = time.perf_counter()
    models = Models(request, settings)
    ctx = request.context
    text = request.text.strip()

    reply: str = ""
    action: Action | None = None
    intent: Intent | None = quick_intent(text, ctx.pending_alert is not None)

    if intent is None and ctx.pending_alert is not None:
        # Une alerte attend : on demande d'abord si le message y répond. Laisser le routeur
        # trancher mêlait les réponses d'alerte et les annonces de départ.
        prompt = f"Alerte : {ctx.pending_alert.message}\nMessage de la personne : {text}"
        verdict = (
            await _structured("alert_reply", prompts.ALERT_REPLY, prompt, AlertReplyOutput, models)
        ).verdict
        if verdict != "unrelated":
            intent = "alert_reply"
            if verdict == "unclear":
                reply = (
                    "Je n'ai pas compris votre réponse à l'alerte. "
                    "Répondez « normal » ou « anormal »."
                )
            else:
                action = AnswerAlert(alert_id=ctx.pending_alert.id, value=verdict)
                reply = (
                    "Compris : c'est normal." if verdict == "normal" else "Compris : c'est anormal."
                )
        elif _AWAY_OFF.search(text):
            intent = "away_off"
        elif _AWAY_ON.search(text):
            intent = "away_on"

    if intent is None:
        routed = (
            await _structured("router", prompts.ROUTER, f"Message : {text}", RouterOutput, models)
        ).intent
        # Le routeur ne décide jamais d'une réponse d'alerte : c'est fait au-dessus.
        intent = "other" if routed == "alert_reply" else routed

    if intent == "alert_reply":
        pass  # déjà traité

    elif intent == "rule_request":
        names = "\n".join(f"- {s.name}" for s in ctx.sensors)
        prompt = f"Capteurs disponibles :\n{names}\n\nDemande : {text}"
        proposal = await _structured("rules", prompts.RULES, prompt, RuleProposal, models)
        try:
            action, _ = build_rule(proposal, ctx.sensors, text)
        except RuleIncomplete as exc:
            reply = str(exc)
        else:
            labels = {s.id: s.name for s in ctx.sensors}
            units = {s.id: s.unit for s in ctx.sensors}
            summary = describe(action.definition, labels, units)
            gravity = "rappel" if action.definition.severity == "reminder" else "menace"
            reply = f"Je propose la règle « {action.name} » ({gravity}) : {summary}."

    elif intent in ("away_on", "away_off"):
        action = SetAway(active=intent == "away_on")
        reply = (
            "Je propose d'activer le mode Absent : toute ouverture sera signalée."
            if action.active
            else "Je propose de désactiver le mode Absent."
        )

    elif intent == "question":
        reply = await answer_question(text, ctx, models)

    else:
        reply = HELP

    latency = int((time.perf_counter() - started) * 1000)
    log.info("interpret", intent=intent, latency_ms=latency, models=models.used)
    return InterpretResponse(
        intent=intent, reply=reply, action=action, models=models.used, latency_ms=latency
    )
