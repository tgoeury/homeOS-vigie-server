"""Orchestration Prefect : quand et dans quel ordre.

- `vigie-retrain-check` (toutes les 30 min) : réentraîne si un déclencheur le justifie ;
- `vigie-drift` (une fois par jour) : mesure la dérive et la précision des alertes ;
- `vigie-train` (à la demande) : entraînement complet.

Le lab n'est pas toujours allumé : `catch_up` relève les demandes dès son démarrage, sans attendre
le premier passage planifié (30 min pour les demandes, 24 h pour la dérive).
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx
import structlog
from prefect import flow, serve, task
from prefect.cache_policies import NO_CACHE

from vigie_lab import pipeline
from vigie_lab.config import get_settings
from vigie_lab.edge import EdgeClient
from vigie_lab.homeos_announce import announce, stop_all

log = structlog.get_logger(__name__)
API_WAIT = 180.0  # s : le serveur Prefect démarre en même temps que le lab


@task(name="training-state", retries=2, retry_delay_seconds=30, cache_policy=NO_CACHE)
def fetch_reason(force: bool) -> str | None:
    cfg = get_settings()
    if force:
        return "lancement manuel"
    return pipeline.should_train(cfg, pipeline.load_state(cfg), EdgeClient(cfg).training_state())


@task(name="train-gate-register-push", retries=1, retry_delay_seconds=60, cache_policy=NO_CACHE)
def train_task(reason: str) -> dict[str, Any]:
    cfg = get_settings()
    return pipeline.run_training(cfg, EdgeClient(cfg), reason)


@task(name="drift", retries=2, retry_delay_seconds=60, cache_policy=NO_CACHE)
def drift_task() -> dict[str, Any]:
    cfg = get_settings()
    return pipeline.run_drift(cfg, EdgeClient(cfg))


@flow(name="vigie-train", log_prints=True)
def train_flow(force: bool = True) -> dict[str, Any] | None:
    reason = fetch_reason(force)
    if reason is None:
        print("Rien ne justifie un réentraînement.")
        return None
    print(f"Entraînement : {reason}")
    return train_task(reason)


@flow(name="vigie-retrain-check", log_prints=True)
def retrain_check_flow() -> dict[str, Any] | None:
    return train_flow(force=False)


@flow(name="vigie-drift", log_prints=True)
def drift_flow() -> dict[str, Any]:
    return drift_task()


def catch_up() -> None:
    """Relève les demandes en attente. Ne lève jamais : Vigie injoignable, on réessaiera au
    prochain passage planifié."""
    cfg = get_settings()
    # La dérive d'abord : elle peut justifier un réentraînement.
    try:
        if pipeline.drift_due(cfg, pipeline.load_state(cfg), time.time()):
            drift_flow()
    except Exception as exc:
        log.warning("startup.drift_failed", error=str(exc))
    try:
        retrain_check_flow()
    except Exception as exc:
        log.warning("startup.check_failed", error=str(exc))


def announce_lab() -> None:
    """Annonce au portail homeOS ; rien hors de homeOS."""
    if not os.environ.get("HOMEOS_MQTT_HOST"):
        return
    announce(
        "vigie_lab",
        "Vigie Lab",
        description="Entraînement des modèles de Vigie",
        category="ai",
        icon="chart",
    )


def _wait_api() -> None:
    url = os.environ.get("PREFECT_API_URL")
    deadline = time.monotonic() + API_WAIT
    while url and time.monotonic() < deadline:
        try:
            if httpx.get(f"{url.rstrip('/')}/health", timeout=5).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)


def serve_all() -> None:
    cfg = get_settings()
    announce_lab()
    _wait_api()
    catch_up()
    deployments: list[Any] = [
        train_flow.to_deployment(name="manuel"),
        retrain_check_flow.to_deployment(name="planifie", interval=cfg.check_minutes * 60),
        drift_flow.to_deployment(name="quotidien", interval=cfg.drift_hours * 3600),
    ]
    try:
        serve(*deployments)
    finally:
        stop_all()
