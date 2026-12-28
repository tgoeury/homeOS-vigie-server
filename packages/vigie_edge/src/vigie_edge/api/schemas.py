"""Modèles d'entrée et de sortie de l'API. Le schéma OpenAPI qui en découle est le contrat."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from vigie_core.rules import RuleSpec
from vigie_core.types import LabelValue, SensorKind, SensorRole

from vigie_edge.app_settings import AppSettings
from vigie_edge.sources.catalog import Category

# Identifiant d'un profil homeOS, tel que le portail le fabrique.
ProfileId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]


class Orm(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ── sources ─────────────────────────────────────────────────────────────────
class SourceStatusOut(BaseModel):
    ok: bool | None
    message: str
    last_seen: float | None


class SourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    config: dict[str, Any] = Field(description="Configuration typée par son champ `type`")
    enabled: bool = True


class SourceOut(BaseModel):
    id: int
    type: str
    name: str
    enabled: bool
    config: dict[str, Any]
    status: SourceStatusOut
    sensor_count: int


class ConnectionReportOut(BaseModel):
    ok: bool
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class DiscoveredOut(BaseModel):
    key: str
    label: str
    suggested_name: str
    suggested_room: str
    suggested_kind: str
    suggested_invert: bool
    current_state: int | None
    last_update: float | None
    stale: bool
    has_history: bool
    device_hint: str
    prop: str = Field(description="propriété (contact, temperature…), pour l'appariement")
    category: str
    value_type: str
    unit: str
    type_label: str
    suggested_role: str
    current_value: float | None
    suggested_value_map: ValueMapIn | None = None
    sensor_id: int | None = Field(description="Capteur déjà créé pour cette série, s'il existe")


# ── capteurs ────────────────────────────────────────────────────────────────
class ValueMapIn(BaseModel):
    """Conversion en 0/1 d'un capteur binaire au paramétrage manuel."""

    true_values: list[str] = Field(default_factory=list, description="valeurs qui valent 1")
    false_values: list[str] = Field(default_factory=list, description="valeurs qui valent 0")
    threshold: float | None = Field(default=None, description="mesure : 1 au-delà du seuil")
    above: bool = Field(default=True, description="faux : 1 en dessous du seuil")


class SensorIn(BaseModel):
    source_id: int
    external_key: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=120)
    room: str = ""
    kind: SensorKind = SensorKind.OTHER
    role: SensorRole = SensorRole.TARGET
    invert: bool = False
    debounce_s: float = Field(default=2.0, ge=0.0, le=60.0)
    enabled: bool = True
    backfill_source_id: int | None = None
    backfill_key: str | None = None
    value_type: Literal["binary", "numeric", "message"] = Field(
        default="binary",
        description="numeric : mesure continue ; message : seule l'arrivée compte",
    )
    category: Category = Field(
        default="other",
        description="security : règle de menace créée ; service : résultat d'une tâche. "
        "Toutes deux hors modèle et modes",
    )
    unit: str = Field(default="", max_length=16)
    description: str = Field(default="", max_length=500, description="lue par les agents du chat")
    value_map: ValueMapIn | None = None


class SensorPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    room: str | None = None
    kind: SensorKind | None = None
    role: SensorRole | None = None
    invert: bool | None = None
    debounce_s: float | None = Field(default=None, ge=0.0, le=60.0)
    enabled: bool | None = None
    unit: str | None = Field(default=None, max_length=16)
    description: str | None = Field(default=None, max_length=500)
    category: Category | None = None


class SensorOut(Orm):
    id: int
    source_id: int
    external_key: str
    name: str
    room: str
    kind: str
    role: str
    invert: bool
    debounce_s: float
    enabled: bool
    state: int | None
    state_since: float | None
    last_seen_ts: float | None
    value_type: str
    category: str
    unit: str
    description: str
    value_map: ValueMapIn | None
    value: float | None
    value_ts: float | None
    state_label: str = Field(default="", description="état lisible ; pour une mesure, sa valeur")
    episode_count: int = 0


class BackfillOut(BaseModel):
    transitions: int


# ── état, historique ────────────────────────────────────────────────────────
class ModeIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type: Literal["armed", "muted"] = "armed"
    scope_all: bool = True
    sensor_ids: list[int] = Field(default_factory=list)


class ActivateIn(BaseModel):
    duration_s: int | None = Field(default=None, gt=0, description="Expiration automatique")


class ModeOut(Orm):
    id: int
    name: str
    type: str
    scope_all: bool
    sensor_ids: list[int]
    active: bool
    activated_at: float | None
    expires_at: float | None


class WeatherOut(BaseModel):
    ts: float
    temp_c: float | None
    humidity: float | None
    wind_speed: float | None
    raining: bool | None


class StateOut(BaseModel):
    now: float
    sensors: list[SensorOut]
    modes: list[ModeOut]
    weather: WeatherOut | None
    pending_alerts: int
    triage_count: int
    configured: bool
    homeos_portal_url: str | None = Field(
        default=None,
        description="Adresse du portail homeOS (profils du foyer) ; absent hors de homeOS",
    )


class EpisodeOut(Orm):
    id: int
    sensor_id: int
    start_ts: float
    end_ts: float | None


class ObservationOut(BaseModel):
    id: int
    sensor_id: int
    sensor_name: str
    sensor_kind: str
    sensor_room: str = ""
    episode_id: int
    episode_start: float
    episode_end: float | None
    ts: float
    kind: str
    score: float
    threshold: float
    decision: bool
    decided_by: str | None
    explanation: str
    outdoor_temp_c: float | None
    label: LabelValue | None
    sampling_reason: str = ""
    alert_id: int | None = None


class LabelIn(BaseModel):
    observation_id: int
    value: LabelValue
    sampling_reason: str = ""
    source: Literal["web", "android"] = "web"
    client_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=64,
        description="Identifiant d'idempotence : le même envoi rejoué renvoie le label déjà créé",
    )
    homeos_profile_id: ProfileId | None = Field(
        default=None, description="Profil homeOS de qui classe (choisi dans l'application)"
    )


class LabelOut(Orm):
    id: int
    observation_id: int
    value: str
    source: str
    user: str
    homeos_profile_id: str | None = None
    created_at: float


class AlertOut(BaseModel):
    id: int
    sensor_id: int
    sensor_name: str
    ts: float
    reason: str
    severity: str = Field(description="threat : menace ; reminder : rappel")
    detail: str
    message: str
    status: str = Field(
        description="pending, sent, reminded, answered, unanswered ; notified pour un rappel"
    )
    delivery: str
    observation_id: int | None
    sent_at: float | None
    answered_at: float | None
    answered_by: str
    homeos_profile_id: str | None = Field(
        default=None, description="Profil homeOS de qui a répondu, quand il est connu"
    )
    resolved_at: float | None
    label: LabelValue | None


class AnswerIn(BaseModel):
    value: LabelValue | None = Field(
        default=None, description="Absent : simple accusé de réception, sans label"
    )
    homeos_profile_id: ProfileId | None = Field(
        default=None, description="Profil homeOS de qui répond (choisi dans l'application)"
    )


# ── règles ──────────────────────────────────────────────────────────────────
class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    definition: RuleSpec = Field(description="Format v2 ; une règle v1 est convertie")
    enabled: bool = True


class RuleOut(BaseModel):
    id: int
    name: str
    definition: RuleSpec
    enabled: bool
    description: str
    created_by: str
    created_at: float
    last_fired_at: float | None


# ── paramètres, jetons ──────────────────────────────────────────────────────
class SettingsOut(AppSettings):
    pass


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[Literal["admin", "app", "lab", "agents"]] = Field(min_length=1)


class TokenOut(Orm):
    id: int
    name: str
    scopes: list[str]
    created_at: float
    last_used_at: float | None


class TokenCreated(TokenOut):
    token: str = Field(description="Affiché une seule fois")


class MessageOut(BaseModel):
    ok: bool = True
    message: str = ""


class CertificateOut(BaseModel):
    pem: str


# ── modèle ──────────────────────────────────────────────────────────────────
class ModelOut(BaseModel):
    version: str
    tier: int = Field(description="Palier de l'ensemble (0 = habitudes seules)")
    schema_version: int
    schema_hash: str
    fitted_at: float | None
    n_episodes: int
    span_days: float
    n_calibration: int
    threshold: float
    raw_threshold: float
    replay_alerts_per_day: float
    budget_per_day: float
    labels_normal: int
    labels_abnormal: int
    alerts_answered: int
    alert_precision: float | None = Field(
        description="Part des alertes ML répondues qui ont été jugées anormales"
    )


class HabitOut(BaseModel):
    sensor_id: int
    n_episodes: int
    typical_duration_s: float | None
    heatmap: list[list[float]] = Field(description="Part du temps actif, 7 jours × 24 heures")


class LlmProviderOut(BaseModel):
    id: str
    label: str
    configured: bool
    reachable: bool | None
    models: list[str]
    example: str


class AgentsStatusOut(BaseModel):
    configured: bool = Field(description="VIGIE_AGENTS_URL est renseigné")
    reachable: bool
    default_model: str = ""
    providers: list[LlmProviderOut] = Field(default_factory=list)


class TelegramChatOut(BaseModel):
    chat_id: int
    title: str
    seen_at: float


class TelegramStatusOut(BaseModel):
    ok: bool | None
    message: str
    pending_chats: list[TelegramChatOut] = Field(
        description="Discussions qui ont écrit au bot sans être autorisées"
    )


class ChatIn(BaseModel):
    user: str = "api"
    text: str


class ChatOut(BaseModel):
    text: str
