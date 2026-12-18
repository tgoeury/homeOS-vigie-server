"""Configuration du lab, lue dans l'environnement (préfixe `VIGIE_LAB_`)."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")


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

    @property
    def tracking_uri(self) -> str:
        return self.mlflow_uri or f"sqlite:///{(self.data_dir / 'mlflow.db').resolve()}"

    @property
    def artifact_root(self) -> str:
        return (self.data_dir / "mlartifacts").resolve().as_uri()


@lru_cache
def get_settings() -> LabSettings:
    return LabSettings()
