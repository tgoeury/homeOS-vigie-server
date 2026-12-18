"""Orchestration Prefect : quand et dans quel ordre.

- `vigie-retrain-check` (toutes les 30 min) : réentraîne si un déclencheur le justifie ;
- `vigie-drift` (une fois par jour) : mesure la dérive et la précision des alertes ;
- `vigie-train` (à la demande) : entraînement complet.

Le Yoga n'est pas toujours allumé : un passage manqué n'est rattrapé qu'une fois, au réveil.
"""

from __future__ import annotations

from typing import Any

from prefect import flow, serve, task
from prefect.cache_policies import NO_CACHE

from vigie_lab import pipeline
from vigie_lab.config import get_settings
from vigie_lab.edge import EdgeClient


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


def serve_all() -> None:
    cfg = get_settings()
    deployments: list[Any] = [
        train_flow.to_deployment(name="manuel"),
        retrain_check_flow.to_deployment(name="planifie", interval=cfg.check_minutes * 60),
        drift_flow.to_deployment(name="quotidien", interval=cfg.drift_hours * 3600),
    ]
    serve(*deployments)
