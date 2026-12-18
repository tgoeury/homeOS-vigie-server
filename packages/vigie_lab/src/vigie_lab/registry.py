"""MLflow : suivi des runs et registre du modèle `vigie-ensemble`.

Un run parent par entraînement, un run enfant par candidat. Le bundle est enregistré comme
modèle pyfunc ; les alias `champion` et `challenger` disent lequel sert et lequel est
observé en mode fantôme. (Les « stages » MLflow sont dépréciés : on ne s'en sert pas.)
"""

from __future__ import annotations

import math
import os
import subprocess
from pathlib import Path
from typing import Any

import mlflow
import mlflow.pyfunc
from mlflow import MlflowClient
from mlflow.exceptions import MlflowException
from vigie_core.bundle import BundleScorer

from vigie_lab.config import LabSettings
from vigie_lab.gate import GateResult
from vigie_lab.train import TrainResult


class BundleModel(mlflow.pyfunc.PythonModel):  # type: ignore[misc,name-defined]
    """Le bundle vu par MLflow : un modèle qui prend des features et rend un score."""

    def load_context(self, context: Any) -> None:
        self.scorer = BundleScorer.load(Path(context.artifacts["bundle"]))

    def predict(self, context, model_input, params=None):  # type: ignore[no-untyped-def]
        return self.scorer.predict(model_input.to_numpy())


def setup(cfg: LabSettings) -> MlflowClient:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(cfg.tracking_uri)
    if mlflow.get_experiment_by_name(cfg.experiment) is None:
        # Serveur MLflow distant : c'est lui qui range les artefacts.
        location = None if cfg.mlflow_uri.startswith("http") else cfg.artifact_root
        mlflow.create_experiment(cfg.experiment, artifact_location=location)
    mlflow.set_experiment(cfg.experiment)
    return MlflowClient()


def git_sha() -> str:
    if sha := os.environ.get("VIGIE_LAB_GIT_SHA"):
        return sha
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False
        )
        return out.stdout.strip() or "sans-commit"
    except OSError:
        return "inconnu"


def _finite(metrics: dict[str, float]) -> dict[str, float]:
    return {
        k: float(v) for k, v in metrics.items() if isinstance(v, int | float) and math.isfinite(v)
    }


def log_training(
    cfg: LabSettings, result: TrainResult, verdict: GateResult, snapshot_dir: Path, archive: bytes
) -> dict[str, str]:
    """Journalise le run et enregistre le modèle. Renvoie run_id et version du registre."""
    client = setup(cfg)
    with mlflow.start_run(run_name=result.version) as parent:
        mlflow.set_tags(
            {
                "bundle_version": result.version,
                "tier": str(result.tier),
                "gate": "champion" if verdict.passed else "challenger",
                "git_sha": git_sha(),
            }
        )
        mlflow.log_params(
            {
                "tier": result.tier,
                "data_rev": result.manifest.training.get("data_rev", ""),
                "schema_hash": result.manifest.schema_hash,
                "snapshot": snapshot_dir.name,
                "combination": result.manifest.combination,
                "members": ",".join(m.name for m in result.manifest.members),
            }
        )
        mlflow.log_metrics(_finite(result.metrics))
        mlflow.log_dict(
            {
                "passed": verdict.passed,
                "reference": verdict.reference,
                "checks": [c.__dict__ for c in verdict.checks],
            },
            "gate.json",
        )
        mlflow.log_dict({"candidates": [c.__dict__ for c in result.candidates]}, "candidates.json")
        for cand in result.candidates:
            with mlflow.start_run(run_name=cand.name, nested=True):
                mlflow.log_params(
                    {
                        "family": cand.family,
                        "supervised": cand.supervised,
                        "status": cand.status,
                        "reason": cand.reason[:250] or "-",
                    }
                )
                mlflow.log_metrics(_finite({**cand.metrics, "weight": cand.weight}))
        archive_path = cfg.data_dir / "bundles" / f"{result.version}.tar.gz"
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_path.write_bytes(archive)
        mlflow.log_artifact(str(archive_path), "bundle")
        info = mlflow.pyfunc.log_model(
            name="ensemble",
            python_model=BundleModel(),
            artifacts={"bundle": str(result.bundle_dir)},
            registered_model_name=cfg.model_name,
            pip_requirements=["vigie-core[scoring]"],
        )
        version = str(info.registered_model_version)
        alias = "champion" if verdict.passed else "challenger"
        client.set_registered_model_alias(cfg.model_name, alias, version)
        client.set_model_version_tag(cfg.model_name, version, "bundle_version", result.version)
        return {"run_id": parent.info.run_id, "model_version": version, "alias": alias}


def load_alias(cfg: LabSettings, alias: str) -> BundleScorer | None:
    """Bundle porté par un alias du registre, ou None s'il n'y en a pas encore."""
    client = setup(cfg)
    try:
        version = client.get_model_version_by_alias(cfg.model_name, alias)
    except MlflowException:
        return None
    local = Path(mlflow.artifacts.download_artifacts(f"models:/{cfg.model_name}/{version.version}"))
    manifest = next(local.rglob("manifest.json"), None)
    return BundleScorer.load(manifest.parent) if manifest else None
