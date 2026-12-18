"""Contrat entre l'edge et vigie_agents, et sorties structurées des agents."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field
from vigie_core.rules import RuleSpec

AgentName = Literal["router", "alert_reply", "rules", "questions"]
AGENTS: tuple[AgentName, ...] = ("router", "alert_reply", "rules", "questions")


# ── contexte fourni par l'edge ──────────────────────────────────────────────
class SensorCtx(BaseModel):
    id: int
    name: str
    room: str = ""
    kind: str = "other"
    state: int | None = None
    state_since: float | None = None
    value_type: str = "binary"  # numeric : mesure (value, unit)
    category: str = "opening"
    unit: str = ""
    value: float | None = None
    value_ts: float | None = None
    description: str = ""  # écrite par l'utilisateur : à quoi sert le capteur


class EpisodeCtx(BaseModel):
    sensor_name: str
    start_ts: float
    end_ts: float | None = None


class AlertCtx(BaseModel):
    id: int
    sensor_name: str
    ts: float
    reason: str
    status: str
    message: str


class Context(BaseModel):
    """Tout ce qu'un agent peut savoir du logement. vigie_agents ne rappelle jamais l'edge."""

    now: float
    timezone: str = "Europe/Paris"
    sensors: list[SensorCtx] = Field(default_factory=list)
    episodes: list[EpisodeCtx] = Field(default_factory=list, description="Dernières 24 h")
    alerts: list[AlertCtx] = Field(default_factory=list, description="Dernières 24 h")
    pending_alert: AlertCtx | None = None
    active_modes: list[str] = Field(default_factory=list)
    outdoor_temp_c: float | None = None
    raining: bool | None = None


class InterpretRequest(BaseModel):
    user: str = ""
    text: str = Field(min_length=1, max_length=2000)
    context: Context
    default_model: str | None = None
    routes: dict[AgentName, str] = Field(
        default_factory=dict, description="Modèle affecté à chaque agent (fournisseur:nom)"
    )


# ── actions proposées à l'edge ──────────────────────────────────────────────
class AnswerAlert(BaseModel):
    type: Literal["answer_alert"] = "answer_alert"
    alert_id: int
    value: Literal["normal", "abnormal"]


class ProposeRule(BaseModel):
    """Règle à créer. L'edge demande confirmation à l'utilisateur avant de l'enregistrer."""

    type: Literal["propose_rule"] = "propose_rule"
    name: str
    definition: RuleSpec


class SetAway(BaseModel):
    type: Literal["set_away"] = "set_away"
    active: bool


Action = Annotated[AnswerAlert | ProposeRule | SetAway, Field(discriminator="type")]
Intent = Literal["alert_reply", "rule_request", "question", "away_on", "away_off", "other"]


class InterpretResponse(BaseModel):
    intent: Intent
    reply: str
    action: Action | None = None
    models: dict[str, str] = Field(default_factory=dict, description="Modèle utilisé par agent")
    latency_ms: int = 0


# ── sorties structurées des agents ──────────────────────────────────────────
class RouterOutput(BaseModel):
    intent: Intent = Field(description="Intention du message")


class AlertReplyOutput(BaseModel):
    verdict: Literal["normal", "abnormal", "unclear", "unrelated"] = Field(
        description="normal : voulu ou sans importance ; abnormal : inattendu ou inquiétant ; "
        "unrelated : le message ne répond pas à l'alerte"
    )


class QuestionQuery(BaseModel):
    """Ce que la personne veut savoir. La réponse, elle, est écrite par le code."""

    kind: Literal["open_now", "sensor_state", "measure", "openings", "alerts", "unknown"] = Field(
        description="open_now : ce qui est ouvert maintenant ; "
        "sensor_state : état d'un capteur précis ; measure : une mesure (température…) ; "
        "openings : ouvertures passées ; alerts : alertes récentes ; unknown : autre sujet"
    )
    sensor_names: list[str] = Field(default_factory=list, description="Noms exacts ; vide = tous")


class RuleProposal(BaseModel):
    """Proposition de règle, volontairement plate : un petit modèle la remplit plus sûrement.

    Ce que le modèle laisse vide est complété par extraction déterministe du message.
    """

    name: str = Field(default="", description="Nom court de la règle")
    kind: Literal["at_time", "during_window", "for_duration"] = Field(
        default="at_time",
        description="at_time : encore ouvert à une heure ; during_window : ouvert dans une plage ; "
        "for_duration : ouvert depuis trop longtemps",
    )
    sensor_names: list[str] = Field(default_factory=list, description="Noms exacts ; vide = tous")
    at: str = Field(default="", description="HH:MM, pour at_time")
    window_start: str = Field(default="", description="HH:MM, pour during_window")
    window_end: str = Field(default="", description="HH:MM, pour during_window")
    duration_minutes: int = Field(default=0, description="Pour for_duration")
    outdoor_temp_below: float | None = Field(
        default=None, description="Seulement s'il fait moins de N °C"
    )


# ── état des fournisseurs ───────────────────────────────────────────────────
class ProviderOut(BaseModel):
    id: str
    label: str
    configured: bool
    reachable: bool | None
    models: list[str]
    example: str


class StatusOut(BaseModel):
    default_model: str
    providers: list[ProviderOut]
