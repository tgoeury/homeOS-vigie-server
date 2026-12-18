"""Paramètres fonctionnels, stockés en base et édités dans la SPA."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from vigie_edge.db.models import Setting
from vigie_edge.security import Vault

_KEY = "app"
SYNOLOGY_SECRETS = {"incoming_url", "outgoing_tokens"}
TELEGRAM_SECRETS = {"bot_token"}


class LocationSettings(BaseModel):
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    timezone: str = "Europe/Paris"


class WeatherSettings(BaseModel):
    """`open_meteo` : appel direct par coordonnées ; `source` : séries d'une source existante."""

    mode: Literal["none", "open_meteo", "source"] = "none"
    source_id: int | None = None
    temperature_key: str = "weather_temperature"
    humidity_key: str = "weather_humidity"
    wind_speed_key: str = "weather_wind_speed"
    sky_key: str = "weather_sky"


class AlertSettings(BaseModel):
    budget_per_day: float = Field(default=3.0, ge=1.0, le=5.0)
    min_raw_score: float = Field(default=0.85, ge=0.5, le=0.99)
    sensitivity: float = Field(default=0.0, ge=-1.0, le=1.0)
    tick_interval_s: int = Field(default=300, ge=60, le=3600)
    reminder_s: int = Field(default=600, ge=60)
    timeout_s: int = Field(default=3600, ge=300)
    # Capteur de mesure surveillé par une règle de menace : alerte s'il se tait plus longtemps
    # (sonde du réfrigérateur : un relevé au moins toutes les 2 h, mesuré sur 7 jours).
    silence_after_s: int = Field(default=3 * 3600, ge=1800)


class SynologySettings(BaseModel):
    enabled: bool = False
    incoming_url: str = ""  # webhook entrant du canal dédié (contient un jeton)
    outgoing_tokens: list[str] = Field(default_factory=list)  # webhook sortant et/ou bot
    verify_tls: bool = True
    ca_cert_pem: str = ""  # certificat du NAS épinglé (auto-signé)


class LlmSettings(BaseModel):
    """Modèles de langage des agents du chat, désignés par `fournisseur:nom`.

    `routes` affecte un modèle à un agent (router, alert_reply, rules, questions) ; un agent
    sans affectation utilise `default_model`. Les données d'un agent ne partent que vers le
    modèle qui lui est affecté.
    """

    default_model: str = "ollama:llama3.2:3b"
    routes: dict[Literal["router", "alert_reply", "rules", "questions"], str] = Field(
        default_factory=dict
    )


class TelegramSettings(BaseModel):
    """Bot Telegram. Les messages passent par les serveurs de Telegram : désactivé par défaut."""

    enabled: bool = False
    bot_token: str = ""  # donné par @BotFather
    chat_ids: list[int] = Field(default_factory=list, description="Discussions autorisées")


class MlopsSettings(BaseModel):
    """Liens vers les interfaces du lab, affichés dans l'onglet MLOps."""

    mlflow_url: str = ""  # ex. http://yoga.local:5000
    prefect_url: str = ""  # ex. http://yoga.local:4200


class AppSettings(BaseModel):
    location: LocationSettings = Field(default_factory=LocationSettings)
    weather: WeatherSettings = Field(default_factory=WeatherSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    synology: SynologySettings = Field(default_factory=SynologySettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    mlops: MlopsSettings = Field(default_factory=MlopsSettings)


def load_app_settings(session: Session, vault: Vault) -> AppSettings:
    row = session.get(Setting, _KEY)
    if row is None:
        return AppSettings()
    return AppSettings.model_validate(vault.decrypt(row.value))


def save_app_settings(session: Session, vault: Vault, settings: AppSettings) -> None:
    blob = vault.encrypt(settings.model_dump(mode="json"))
    row = session.get(Setting, _KEY)
    if row is None:
        session.add(Setting(key=_KEY, value=blob))
    else:
        row.value = blob
