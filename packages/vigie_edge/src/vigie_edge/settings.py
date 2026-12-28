"""Configuration d'infrastructure : environnement (préfixe `VIGIE_`), puis `config.yml`.

Tout ce que l'utilisateur règle au quotidien (sources, capteurs, seuils, chat) vit
en base et s'édite dans la SPA : voir `app_settings.py`.

Ordre de priorité : arguments, environnement, `.env`, puis `config.yml` (posé par
l'installateur du portail homeOS, `HOMEOS_CONFIG_FILE` ou `/app/config/config.yml`).
`config.yml` ne porte que les réglages de `CONFIG_SCHEMA` ; les réglages de déploiement
(port, données, annonce au portail) restent des variables d'environnement.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from vigie_edge.homeos_config import load_config


def _prop(kind: str, title: str, description: str, **extra: Any) -> dict[str, Any]:
    return {"type": kind, "title": title, "description": description, **extra}


# Schéma de config.yml, repris tel quel par la fiche du catalogue (portal/app/catalog/vigie.yml).
CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "tz": _prop(
            "string",
            "Fuseau horaire",
            "Fuseau du logement, au format IANA (Europe/Paris) : heures des règles et des "
            "habitudes.",
            minLength=1,
            **{"x-homeos-shared": "logement.fuseau"},  # pré-rempli par le portail homeOS
        ),
        "log_level": _prop(
            "string",
            "Niveau de journalisation",
            "Détail des journaux du service : DEBUG, INFO (par défaut), WARNING ou ERROR.",
            enum=["DEBUG", "INFO", "WARNING", "ERROR"],
        ),
        "secret_key": _prop(
            "string",
            "Clé de chiffrement",
            "Clé Fernet qui chiffre les secrets rangés en base (jetons des sources, webhooks du "
            "chat). Vide : une clé est créée dans data/secret.key. À sauvegarder : sans elle, "
            "ces secrets sont illisibles. Reprendre celle de l'ancienne installation.",
            **{"x-homeos-secret": True},
        ),
        "bootstrap_token": _prop(
            "string",
            "Jeton administrateur initial",
            "Jeton qui ouvre la page web au premier démarrage. Vide : il est généré et affiché "
            "une seule fois dans le journal du service.",
            **{"x-homeos-secret": True},
        ),
        "agents_url": _prop(
            "string",
            "Adresse de l'assistant du chat",
            "Service vigie_agents, facultatif (ex. http://192.168.1.50:8091). Vide : le chat "
            "ne comprend que les commandes.",
            examples=["http://192.168.1.50:8091"],
        ),
        "agents_token": _prop(
            "string",
            "Jeton de l'assistant du chat",
            "Jeton partagé avec vigie_agents : le même des deux côtés.",
            **{"x-homeos-secret": True},
        ),
        "bundle_hmac_key": _prop(
            "string",
            "Clé de signature des modèles",
            "Secret partagé avec le lab d'entraînement : un bundle de modèles non signé avec "
            "cette clé est refusé. Vide : le modèle intégré reste en service, tout bundle est "
            "refusé.",
            **{"x-homeos-secret": True},
        ),
    },
}


class HomeosYamlSource(PydanticBaseSettingsSource):
    """`config.yml` de homeOS : absent → rien (défauts), invalide → `ConfigError`."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # tout est lu d'un bloc dans __call__

    def __call__(self) -> dict[str, Any]:
        return load_config({}, schema=CONFIG_SCHEMA)


class EdgeSettings(BaseSettings):
    # Une variable vide ne masque pas config.yml.
    model_config = SettingsConfigDict(
        env_prefix="VIGIE_", env_file=".env", extra="ignore", env_ignore_empty=True
    )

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
    def db_path(self) -> Path:
        return self.data_dir / "vigie.db"


@lru_cache
def get_settings() -> EdgeSettings:
    return EdgeSettings()
