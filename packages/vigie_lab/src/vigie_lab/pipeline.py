"""Étapes du lab, en fonctions ordinaires : Prefect les orchestre (`flows`), les tests et la
ligne de commande les appellent directement."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pandas as pd
import structlog
from vigie_core.features import FEATURE_NAMES

from vigie_lab.config import LabSettings
from vigie_lab.dataset import DAY, House, Snapshot, replay
from vigie_lab.drift import alert_precision, drift_report
from vigie_lab.edge import EdgeClient
from vigie_lab.gate import gate
from vigie_lab.registry import load_alias, log_training
from vigie_lab.train import TrainConfig, archive, train

log = structlog.get_logger(__name__)


# ── état local du lab ───────────────────────────────────────────────────────
def _state_path(cfg: LabSettings) -> Path:
    return cfg.data_dir / "state.json"


def load_state(cfg: LabSettings) -> dict[str, Any]:
    path = _state_path(cfg)
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text())
    except ValueError:
        state = None
    if not isinstance(state, dict):
        log.warning("state.unreadable", path=str(path))
        return {}
    return state


def save_state(cfg: LabSettings, **values: Any) -> None:
    state = {**load_state(cfg), **values}
    path = _state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Remplacement d'un bloc : le lab peut être coupé à tout moment.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, path)


# ── instantané ──────────────────────────────────────────────────────────────
def take_snapshot(cfg: LabSettings, edge: EdgeClient) -> Path:
    snapshot = Snapshot.from_export(edge.export())
    folder = snapshot.save(cfg.data_dir / "snapshots")
    _dvc_add(folder)
    return folder


def _dvc_add(folder: Path) -> None:
    """Versionne l'instantané avec DVC si le dépôt l'utilise (`dvc init` fait). Facultatif :
    l'empreinte du contenu (`data_rev`) est de toute façon enregistrée dans MLflow."""
    if shutil.which("dvc") is None:
        return
    root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if root.returncode != 0 or not (Path(root.stdout.strip()) / ".dvc").exists():
        return
    result = subprocess.run(
        ["dvc", "add", str(folder)], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        log.warning("dvc.add_failed", error=result.stderr[-300:])


# ── décision de réentraîner ─────────────────────────────────────────────────
def should_train(cfg: LabSettings, state: dict[str, Any], edge_state: dict[str, Any]) -> str | None:
    """Raison de réentraîner, ou None. Les seuils sont ceux des guidelines (§10.2)."""
    last = float(state.get("last_trained_at") or 0.0)
    if not last:
        return "premier entraînement"
    requested = edge_state.get("requested_at")
    if requested and float(requested) > last:
        return "demande depuis la page web"
    new_labels = int(edge_state.get("labels", 0)) - int(state.get("labels_at_training", 0))
    if new_labels >= cfg.new_labels_trigger:
        return f"{new_labels} nouveaux labels"
    changed = edge_state.get("sensors_changed_at")
    if changed and float(changed) > last:
        return "capteur ajouté ou modifié"
    if state.get("drift_flagged_at", 0) > last:
        return "dérive détectée"
    if time.time() - last > cfg.max_age_days * DAY:
        return f"dernier entraînement vieux de plus de {cfg.max_age_days:g} jours"
    return None


# ── entraînement complet ────────────────────────────────────────────────────
def run_training(
    cfg: LabSettings, edge: EdgeClient, reason: str, *, push: bool = True
) -> dict[str, Any]:
    if push and not cfg.bundle_hmac_key:
        # Avant l'entraînement : sinon MLflow aurait un champion que Vigie n'a jamais reçu.
        raise RuntimeError("bundle_hmac_key n'est pas configuré : modèle impossible à signer")
    folder = take_snapshot(cfg, edge)
    snapshot = Snapshot.load(folder)
    budget = float(snapshot.data.get("budget_per_day") or 3.0)
    work = cfg.data_dir / "work" / folder.name
    if work.exists():
        shutil.rmtree(work)
    result = train(
        snapshot,
        work,
        TrainConfig(budget_per_day=budget),
        log=lambda m: log.info("train", detail=m),
    )
    champion = load_alias(cfg, "champion")
    verdict = gate(result, champion)
    payload = archive(result.bundle_dir)
    ids = log_training(cfg, result, verdict, folder, payload)
    reference = cfg.data_dir / "reference" / f"{result.version}.parquet"
    reference.parent.mkdir(parents=True, exist_ok=True)
    result.reference.sample(n=min(5000, len(result.reference)), random_state=0).to_parquet(
        reference
    )

    mode = "active" if verdict.passed else "shadow"
    if push:
        edge.push_bundle(payload, result.version, mode)
    labels = len(snapshot.data["labels"])
    save_state(
        cfg,
        last_trained_at=time.time(),
        labels_at_training=labels,
        last_version=result.version,
        last_mode=mode,
        **({"champion_version": result.version} if verdict.passed else {}),
    )
    report = {
        "type": "training",
        "ts": time.time(),
        "version": result.version,
        "reason": reason,
        "tier": result.tier,
        "mode": mode,
        "gate": verdict.summary(),
        "checks": [c.__dict__ for c in verdict.checks],
        "metrics": {k: round(v, 4) for k, v in result.metrics.items()},
        "members": [
            {"name": c.name, "status": c.status, "weight": round(c.weight, 3), "reason": c.reason}
            for c in result.candidates
        ],
        "mlflow": ids,
    }
    if push:
        edge.post_report(report)
    log.info("training.done", version=result.version, mode=mode, gate=verdict.summary())
    return report


def run_check(cfg: LabSettings, edge: EdgeClient) -> dict[str, Any] | None:
    reason = should_train(cfg, load_state(cfg), edge.training_state())
    if reason is None:
        return None
    return run_training(cfg, edge, reason)


# ── dérive ──────────────────────────────────────────────────────────────────
def drift_due(cfg: LabSettings, state: dict[str, Any], now: float) -> bool:
    """La mesure quotidienne est-elle à faire ? Jamais avant un premier entraînement."""
    if not (state.get("champion_version") or state.get("last_version")):
        return False
    return now - float(state.get("last_drift_at") or 0.0) >= cfg.drift_hours * 3600


def run_drift(cfg: LabSettings, edge: EdgeClient, days: float = 7.0) -> dict[str, Any]:
    state = load_state(cfg)
    version = state.get("champion_version") or state.get("last_version")
    if not version:
        raise RuntimeError("aucun entraînement : pas de référence pour mesurer une dérive")
    reference = pd.read_parquet(cfg.data_dir / "reference" / f"{version}.parquet")
    snapshot = Snapshot.from_export(edge.export())
    recent = replay(House(snapshot), since=snapshot.now - days * DAY)
    report: dict[str, Any] = {
        "type": "drift",
        "ts": time.time(),
        "version": version,
        "days": days,
        **drift_report(reference, recent[list(FEATURE_NAMES)]),
        **alert_precision(snapshot.data["labels"]),
    }
    if report["drifted"]:
        save_state(cfg, drift_flagged_at=time.time())
    edge.post_report(report)
    save_state(cfg, last_drift_at=time.time())
    return report
