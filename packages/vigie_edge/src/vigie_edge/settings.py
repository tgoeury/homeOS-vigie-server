"""Configuration d'infrastructure, lue dans l'environnement (préfixe `VIGIE_`).

Tout ce que l'utilisateur règle au quotidien (sources, capteurs, seuils, chat) vit
en base et s'édite dans la SPA : voir `app_settings.py`.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class EdgeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VIGIE_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    secret_key: str = ""  # clé Fernet ; générée dans data_dir si absente
    bootstrap_token: str = ""  # jeton admin initial ; généré et journalisé si absent
    host: str = "0.0.0.0"
    port: int = 8090
    tz: str = "Europe/Paris"
    log_level: str = "INFO"
    agents_url: str = ""  # service vigie_agents (optionnel)
    agents_token: str = ""  # jeton partagé avec vigie_agents
    # Secret partagé avec le lab : un bundle non signé avec cette clé est refusé.
    # Vide : aucun bundle n'est accepté.
    bundle_hmac_key: str = ""
    static_dir: Path | None = None  # build de la SPA ; défaut : vigie_edge/static
    background: bool = True  # boucles de fond ; désactivées dans les tests
    # Annonce au portail homeOS (registre MQTT, cf. portal/README.md). Vide = pas
    # d'annonce. Distinct des sources MQTT configurées en base : c'est le broker
    # de l'écosystème, connu avant d'ouvrir la base.
    registry_mqtt_host: str = ""
    registry_mqtt_port: int = 1883
    public_url: str = ""  # lien explicite vers la SPA ; vide = http://<hôte>:<port>/

    @property
    def db_path(self) -> Path:
        return self.data_dir / "vigie.db"


@lru_cache
def get_settings() -> EdgeSettings:
    return EdgeSettings()
