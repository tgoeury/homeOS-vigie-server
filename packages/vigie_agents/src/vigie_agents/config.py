"""Configuration de vigie_agents, lue dans l'environnement (préfixe `VIGIE_AGENTS_`).

Les identifiants des fournisseurs suivent leurs variables habituelles, lues par Pydantic AI :
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `META_API_KEY`, et pour Microsoft
`AZURE_OPENAI_ENDPOINT` + `AZURE_OPENAI_API_KEY` + `OPENAI_API_VERSION`.
Un fournisseur sans identifiant est simplement indisponible.
"""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VIGIE_AGENTS_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8091
    # Modèle utilisé quand la requête n'en désigne pas : local par défaut.
    default_model: str = "ollama:llama3.2:3b"
    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    request_timeout_s: float = 90.0
    # Jeton partagé avec l'edge (VIGIE_AGENTS_TOKEN des deux côtés). Vide : aucun contrôle,
    # à réserver à une écoute sur 127.0.0.1.
    token: str = ""
    log_level: str = "INFO"


@lru_cache
def get_settings() -> AgentSettings:
    return AgentSettings()
