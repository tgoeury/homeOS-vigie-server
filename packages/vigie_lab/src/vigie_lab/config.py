"""Configuration du lab : environnement (préfixe `VIGIE_LAB_`), puis `config.yml` de homeOS."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from vigie_lab.homeos_config import ConfigError, load_config

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")


# Schéma de config.yml, repris tel quel par la fiche du catalogue
# (portal/app/catalog/vigie_lab.yml).
CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "edge_url": {
            "type": "string",
            "x-homeos-required": True,
            "title": "Adresse de Vigie",
            "description": "Adresse du service Vigie, port publié compris. Indispensable.",
            "examples": ["http://192.168.1.50:8110"],
        },
        "edge_token": {
            "type": "string",
            "x-homeos-required": True,
            "title": "Jeton du lab",
            "description": "Jeton de portée « Lab », à créer dans Vigie : Paramètres → Jetons "
            "d'accès.",
            "x-homeos-secret": True,
        },
        "bundle_hmac_key": {
            "type": "string",
            "x-homeos-required": True,
            "title": "Clé de signature des modèles",
            "description": "Même valeur que dans la configuration de Vigie : elle refuse un "
            "modèle non signé avec cette clé.",
            "x-homeos-secret": True,
        },
        "new_labels_trigger": {
            "type": "integer",
            "title": "Nouvelles classifications",
            "description": "Réentraîner après ce nombre de nouvelles classifications.",
            "minimum": 1,
        },
        "max_age_days": {
            "type": "number",
            "title": "Âge maximal des modèles (jours)",
            "description": "Réentraîner quand le dernier entraînement est plus ancien.",
            "exclusiveMinimum": 0,
        },
    },
}


class HomeosYamlSource(PydanticBaseSettingsSource):
    """`config.yml` de homeOS : absent → rien (défauts), invalide → `ConfigError`."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # tout est lu d'un bloc dans __call__

    def __call__(self) -> dict[str, Any]:
        return load_config({}, schema=CONFIG_SCHEMA)


class LabSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VIGIE_LAB_", env_file=".env", extra="ignore")

    data_dir: Path = Path("lab_data")
    edge_url: str = "http://127.0.0.1:8090"
    edge_token: str = ""  # jeton de portée « lab », créé dans la page web
    # Secret partagé avec l'edge (VIGIE_BUNDLE_HMAC_KEY) : l'edge refuse un bundle non signé.
    bundle_hmac_key: str = ""
    mlflow_uri: str = ""  # vide : base SQLite dans data_dir
    experiment: str = "vigie"
    model_name: str = "vigie-ensemble"
    # Déclencheurs de réentraînement (vérifiés toutes les 30 minutes).
    new_labels_trigger: int = 10
    max_age_days: float = 7.0
    check_minutes: int = 30
    drift_hours: int = 24
    log_level: str = "INFO"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            HomeosYamlSource(settings_cls),
            file_secret_settings,
        )

    @property
    def tracking_uri(self) -> str:
        return self.mlflow_uri or f"sqlite:///{(self.data_dir / 'mlflow.db').resolve()}"

    @property
    def artifact_root(self) -> str:
        return (self.data_dir / "mlartifacts").resolve().as_uri()


@lru_cache
def get_settings() -> LabSettings:
    cfg = LabSettings()
    if not cfg.edge_url:
        raise ConfigError("edge_url : l'adresse de Vigie est à renseigner")
    return cfg
