"""Fournisseurs de modèles : Ollama en local, Anthropic, OpenAI, Meta et Microsoft en externe.

Un modèle se désigne par `fournisseur:nom`, par exemple `ollama:llama3.2:3b` ou
`anthropic:claude-opus-5-5`. Les données d'un agent ne partent que vers le modèle qui lui
est affecté : il n'y a aucune bascule automatique d'un fournisseur à l'autre.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx
from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.providers.ollama import OllamaProvider

from vigie_agents.config import AgentSettings

# Nom affiché, variables d'environnement requises, exemple de désignation.
PROVIDERS: dict[str, tuple[str, tuple[str, ...], str]] = {
    "ollama": ("Ollama (local)", (), "ollama:llama3.2:3b"),
    "anthropic": ("Anthropic", ("ANTHROPIC_API_KEY",), "anthropic:claude-opus-5-5"),
    "openai": ("OpenAI", ("OPENAI_API_KEY",), "openai:<modèle>"),
    "meta": ("Meta", ("META_API_KEY",), "meta:<modèle>"),
    "azure": (
        "Microsoft (Azure OpenAI)",
        ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "OPENAI_API_VERSION"),
        "azure:<déploiement>",
    ),
}


class ModelError(ValueError):
    """Désignation de modèle invalide ou fournisseur non configuré."""


def split_spec(spec: str) -> tuple[str, str]:
    provider, _, name = spec.partition(":")
    if provider not in PROVIDERS or not name:
        known = ", ".join(PROVIDERS)
        raise ModelError(
            f"Modèle « {spec} » invalide : attendu fournisseur:nom, fournisseur parmi {known}"
        )
    return provider, name


def is_local(spec: str) -> bool:
    return spec.startswith("ollama:")


def configured(provider: str) -> bool:
    return all(os.environ.get(var) for var in PROVIDERS[provider][1])


def build_model(spec: str, settings: AgentSettings) -> Model:
    provider, name = split_spec(spec)
    if not configured(provider):
        missing = ", ".join(v for v in PROVIDERS[provider][1] if not os.environ.get(v))
        raise ModelError(
            f"{PROVIDERS[provider][0]} n'est pas configuré (variables manquantes : {missing})"
        )
    if provider == "ollama":
        return OllamaModel(name, provider=OllamaProvider(base_url=settings.ollama_base_url))
    return infer_model(spec)


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    id: str
    label: str
    configured: bool
    reachable: bool | None  # None : non vérifié (les fournisseurs externes ne sont pas appelés)
    models: list[str]
    example: str


async def provider_status(settings: AgentSettings) -> list[ProviderStatus]:
    """État des fournisseurs. Seul Ollama est interrogé : c'est local et gratuit."""
    out: list[ProviderStatus] = []
    for provider, (label, _, example) in PROVIDERS.items():
        reachable: bool | None = None
        models: list[str] = []
        if provider == "ollama":
            base = settings.ollama_base_url.removesuffix("/v1").rstrip("/")
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    tags = (await client.get(f"{base}/api/tags")).json()
                models = [f"ollama:{m['name']}" for m in tags.get("models", [])]
                reachable = True
            except (httpx.HTTPError, ValueError):
                reachable = False
        out.append(
            ProviderStatus(provider, label, configured(provider), reachable, models, example)
        )
    return out
