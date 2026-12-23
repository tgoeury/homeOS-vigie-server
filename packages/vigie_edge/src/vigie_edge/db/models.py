"""Schéma de `vigie.db`, la base propre au module.

Convention : `state = 1` est l'état remarquable (ouvert, actif, détecté). Tous les
horodatages sont en epoch UTC (secondes, REAL).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[int]: JSON, list[str]: JSON}  # noqa: RUF012


class Source(Base):
    __tablename__ = "source"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(120))
    config_enc: Mapped[str] = mapped_column(Text)  # JSON chiffré (Fernet)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[float] = mapped_column(Float)


class Sensor(Base):
    __tablename__ = "sensor"
    __table_args__ = (UniqueConstraint("source_id", "external_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    external_key: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(120))
    room: Mapped[str] = mapped_column(String(120), default="")
    kind: Mapped[str] = mapped_column(String(32), default="other")
    role: Mapped[str] = mapped_column(String(16), default="target")
    invert: Mapped[bool] = mapped_column(Boolean, default=False)
    debounce_s: Mapped[float] = mapped_column(Float, default=2.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Historique initial pris dans une autre source (ex. capteur MQTT, passé lu dans Datasette).
    backfill_source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    backfill_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cursor_ts: Mapped[float] = mapped_column(
        Float, default=0.0
    )  # dernier point lu (sources interrogées)
    last_seen_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    state: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state_since: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float)
    # binary : état 0/1, épisodes, modèle ; numeric : mesure, utilisée par les règles seulement.
    value_type: Mapped[str] = mapped_column(String(16), default="binary", server_default="binary")
    # opening, presence, security, light, environment, energy, other (sources/catalog.py).
    # Un capteur de sécurité suit les règles seulement : ni modèle, ni mode override.
    category: Mapped[str] = mapped_column(String(16), default="other", server_default="opening")
    unit: Mapped[str] = mapped_column(String(16), default="", server_default="")
    # Texte libre lu par les agents du chat : à quoi sert ce capteur, ce qu'il surveille.
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Passage à 0/1 d'un capteur binaire au paramétrage manuel (vigie_core.signal.ValueMap).
    value_map: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)  # dernière mesure
    value_ts: Mapped[float | None] = mapped_column(Float, nullable=True)


class Measurement(Base):
    """Relevé d'un capteur de mesure. Pas d'épisode : la valeur et son horodatage."""

    __tablename__ = "measurement"
    __table_args__ = (UniqueConstraint("sensor_id", "ts"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensor.id", ondelete="CASCADE"))
    ts: Mapped[float] = mapped_column(Float)
    value: Mapped[float] = mapped_column(Float)
    origin: Mapped[str] = mapped_column(String(16), default="live")  # live | backfill


class Event(Base):
    """Transition débouncée."""

    __tablename__ = "event"
    __table_args__ = (UniqueConstraint("sensor_id", "ts"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensor.id", ondelete="CASCADE"))
    ts: Mapped[float] = mapped_column(Float)
    state: Mapped[int] = mapped_column(Integer)
    origin: Mapped[str] = mapped_column(String(16))  # live | backfill


class Episode(Base):
    __tablename__ = "episode"
    __table_args__ = (Index("ix_episode_sensor_start", "sensor_id", "start_ts"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensor.id", ondelete="CASCADE"))
    start_ts: Mapped[float] = mapped_column(Float)
    end_ts: Mapped[float | None] = mapped_column(Float, nullable=True)


class Observation(Base):
    """Unité scorée : un capteur, un instant, un contexte."""

    __tablename__ = "observation"
    __table_args__ = (
        Index("ix_observation_ts", "ts"),
        Index("ix_observation_episode", "episode_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensor.id", ondelete="CASCADE"))
    episode_id: Mapped[int] = mapped_column(ForeignKey("episode.id", ondelete="CASCADE"))
    ts: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(16))  # transition | tick
    features: Mapped[dict[str, Any]] = mapped_column(JSON)
    schema_version: Mapped[int] = mapped_column(Integer)
    model_version: Mapped[str] = mapped_column(String(64))
    score: Mapped[float] = mapped_column(Float)
    raw_score: Mapped[float] = mapped_column(Float)
    threshold: Mapped[float] = mapped_column(Float)
    decision: Mapped[bool] = mapped_column(Boolean, default=False)
    decided_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    override_active: Mapped[bool] = mapped_column(Boolean, default=False)
    # Score du challenger en mode fantôme : journalisé, jamais utilisé pour alerter.
    shadow_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    shadow_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shadow_alert: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class Label(Base):
    """Ajout seul : une correction crée une nouvelle ligne, le dernier label fait foi."""

    __tablename__ = "label"
    __table_args__ = (
        Index("ix_label_observation", "observation_id"),
        UniqueConstraint("client_id", name="uq_label_client_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    observation_id: Mapped[int] = mapped_column(ForeignKey("observation.id", ondelete="CASCADE"))
    value: Mapped[str] = mapped_column(String(16))  # normal | abnormal
    source: Mapped[str] = mapped_column(String(16))  # web | android | chat
    user: Mapped[str] = mapped_column(String(120), default="")
    # Profil homeOS de l'auteur (portail), quand il est connu ; `user` garde le nom d'origine.
    homeos_profile_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    sampling_reason: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[float] = mapped_column(Float)
    # Identifiant choisi par le client : rejouer le même envoi (file hors ligne) ne crée
    # pas de doublon.
    client_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Alert(Base):
    __tablename__ = "alert"
    __table_args__ = (Index("ix_alert_status", "status"), Index("ix_alert_ts", "ts"))
    id: Mapped[int] = mapped_column(primary_key=True)
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensor.id", ondelete="CASCADE"))
    observation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ts: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(String(16))  # override | rule | ml
    # threat : menace, relancée tant que personne n'en accuse réception ; reminder : rappel,
    # un seul message, rien n'est attendu (statut « notified »).
    severity: Mapped[str] = mapped_column(String(16), default="threat", server_default="threat")
    detail: Mapped[str] = mapped_column(String(255), default="")
    dedupe_key: Mapped[str] = mapped_column(String(255), unique=True)
    message: Mapped[str] = mapped_column(Text)
    # pending → sent → (reminded) → answered | unanswered
    status: Mapped[str] = mapped_column(String(16), default="pending")
    delivery: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending|done|skipped|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    reminded_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    answered_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    answered_by: Mapped[str] = mapped_column(String(120), default="")
    # Profil homeOS de qui a répondu (auteur Synology Chat reconnu, choix de l'application).
    homeos_profile_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolved_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class Mode(Base):
    """Mode override : `armed` alerte sur toute activation du périmètre."""

    __tablename__ = "mode"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    type: Mapped[str] = mapped_column(String(16), default="armed")
    scope_all: Mapped[bool] = mapped_column(Boolean, default=True)
    sensor_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    activated_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class Rule(Base):
    __tablename__ = "rule"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    definition: Mapped[dict[str, Any]] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[float] = mapped_column(Float)
    last_fired_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class Bundle(Base):
    """Bundle de modèles reçu du lab."""

    __tablename__ = "bundle"
    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON)
    # active : décide ; shadow : score sans alerter ; archived : retour arrière possible ;
    # removed : fichiers supprimés.
    status: Mapped[str] = mapped_column(String(16))
    installed_at: Mapped[float] = mapped_column(Float)
    activated_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    self_test: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Weather(Base):
    __tablename__ = "weather"
    ts: Mapped[float] = mapped_column(Float, primary_key=True)
    temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    humidity: Mapped[float | None] = mapped_column(Float, nullable=True)
    wind_speed: Mapped[float | None] = mapped_column(Float, nullable=True)
    raining: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    origin: Mapped[str] = mapped_column(String(32), default="")


class Setting(Base):
    __tablename__ = "setting"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON, chiffré quand il contient des secrets


class ApiToken(Base):
    __tablename__ = "api_token"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[float] = mapped_column(Float)
    last_used_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[float] = mapped_column(Float)
    actor: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
