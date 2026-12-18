"""Bundle de modèles : produit par le lab, exécuté par l'edge.

Un bundle est un dossier autonome :

    manifest.json      version, schéma de features, palier, membres, poids, seuil, métriques
    members/<nom>.onnx un fichier par modèle appris (les membres « builtin » n'en ont pas)
    golden.json        vecteurs d'entrée et scores attendus, rejoués à l'installation

Chaque membre produit un score brut, orienté pour que « plus grand = plus anormal », puis
normalisé dans [0;1] : fonction de répartition empirique pour les détecteurs non
supervisés, calibration de Platt pour les classifieurs. La combinaison finale est calculée
ici, en numpy : moyenne pondérée (paliers 0 et 1) ou méta-modèle logistique (palier 2).

Ce module n'importe onnxruntime qu'au chargement d'un bundle qui contient des membres ONNX.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field

from vigie_core.baseline import ScoreResult, baseline_raw
from vigie_core.features import FEATURE_NAMES, SCHEMA_VERSION, as_dict, schema_hash

GOLDEN_TOLERANCE = 1e-3


class Calibration(BaseModel):
    """Passage du score brut orienté à [0;1]."""

    type: Literal["cdf", "platt", "identity"]
    knots: list[float] = Field(default_factory=list, description="cdf : quantiles croissants")
    a: float = 1.0  # platt : p = sigmoid(a·s + b)
    b: float = 0.0

    def apply(self, raw: np.ndarray) -> np.ndarray:
        if self.type == "cdf":
            knots = np.asarray(self.knots, dtype=np.float64)
            levels = np.linspace(0.0, 1.0, len(knots))
            return np.asarray(np.interp(raw, knots, levels), dtype=np.float64)
        if self.type == "platt":
            return np.asarray(1.0 / (1.0 + np.exp(-(self.a * raw + self.b))), dtype=np.float64)
        return np.asarray(np.clip(raw, 0.0, 1.0), dtype=np.float64)


class Member(BaseModel):
    name: str
    family: str  # ex. isolation_forest, logistic_regression, habit
    kind: Literal["onnx", "builtin"]
    supervised: bool = False
    file: str | None = None  # members/<nom>.onnx
    output: str = ""  # nom de la sortie ONNX à lire
    column: int = -1  # colonne de cette sortie
    sign: float = 1.0  # -1 si « plus grand = plus normal »
    calibration: Calibration
    weight: float = 0.0
    metrics: dict[str, float] = Field(default_factory=dict)


class Manifest(BaseModel):
    version: str
    created_at: float
    schema_version: int
    schema_hash: str
    tier: int
    combination: Literal["mean", "logistic"]
    intercept: float = 0.0  # combinaison logistique uniquement
    threshold: float
    members: list[Member]
    metrics: dict[str, float] = Field(default_factory=dict)
    training: dict[str, Any] = Field(default_factory=dict)


class BundleError(ValueError):
    """Bundle invalide, incompatible ou défaillant à l'auto-test."""


@dataclass
class _Runtime:
    session: Any
    input_name: str
    output_index: int


@dataclass
class BundleScorer:
    """Exécute un bundle. Même interface que `BaselineScorer.score`."""

    manifest: Manifest
    directory: Path
    _sessions: dict[str, _Runtime] = field(default_factory=dict)

    @classmethod
    def load(cls, directory: Path, threads: int = 1) -> BundleScorer:
        manifest = Manifest.model_validate_json((directory / "manifest.json").read_text())
        if manifest.schema_version != SCHEMA_VERSION or manifest.schema_hash != schema_hash():
            raise BundleError(
                f"schéma de features incompatible : bundle {manifest.schema_hash}, "
                f"edge {schema_hash()}"
            )
        scorer = cls(manifest, directory)
        onnx_members = [m for m in manifest.members if m.kind == "onnx"]
        if onnx_members:
            try:
                import onnxruntime as ort
            except ImportError as exc:  # pragma: no cover - dépend de l'installation
                raise BundleError("onnxruntime n'est pas installé") from exc
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads  # RPi : un cœur suffit et laisse les autres
            options.inter_op_num_threads = 1
            for member in onnx_members:
                if member.file is None:
                    raise BundleError(f"membre {member.name} sans fichier")
                session = ort.InferenceSession(
                    str(directory / member.file), options, providers=["CPUExecutionProvider"]
                )
                outputs = [o.name for o in session.get_outputs()]
                if member.output not in outputs:
                    raise BundleError(f"membre {member.name} : sortie {member.output} absente")
                scorer._sessions[member.name] = _Runtime(
                    session, session.get_inputs()[0].name, outputs.index(member.output)
                )
        return scorer

    @property
    def version(self) -> str:
        return self.manifest.version

    def member_scores(self, x: np.ndarray) -> dict[str, np.ndarray]:
        """Scores normalisés de chaque membre, pour une matrice (n, n_features)."""
        x = np.atleast_2d(np.asarray(x, dtype=np.float32))
        out: dict[str, np.ndarray] = {}
        for member in self.manifest.members:
            if member.kind == "builtin":
                raw = np.array([baseline_raw(as_dict(row)) for row in x], dtype=np.float64)
            else:
                rt = self._sessions[member.name]
                value = np.asarray(rt.session.run(None, {rt.input_name: x})[rt.output_index])
                if value.ndim == 2:
                    value = value[:, member.column]
                raw = value.astype(np.float64).ravel()
            out[member.name] = member.calibration.apply(member.sign * raw)
        return out

    def combine(self, members: dict[str, np.ndarray]) -> np.ndarray:
        m = self.manifest
        if m.combination == "logistic":
            z = m.intercept + sum(mb.weight * members[mb.name] for mb in m.members)
            return np.asarray(1.0 / (1.0 + np.exp(-z)), dtype=np.float64)
        total = sum(mb.weight for mb in m.members) or 1.0
        return np.asarray(sum(mb.weight * members[mb.name] for mb in m.members) / total)

    def predict(self, x: np.ndarray) -> np.ndarray:
        return self.combine(self.member_scores(x))

    def score(self, features: dict[str, float], sensitivity: float = 0.0) -> ScoreResult:
        """`sensitivity` ∈ [-1;1] décale le seuil : positif = plus d'alertes."""
        x = np.array([[features[name] for name in FEATURE_NAMES]], dtype=np.float32)
        p = float(self.predict(x)[0])
        threshold = min(0.999, max(0.0, self.manifest.threshold - 0.05 * sensitivity))
        return ScoreResult(
            score=p, raw=p, threshold=threshold, alert=p >= threshold, model_version=self.version
        )

    def self_test(self, max_latency_s: float = 0.15) -> dict[str, float]:
        """Rejoue golden.json. Lève BundleError si un score diverge ou si c'est trop lent."""
        golden = json.loads((self.directory / "golden.json").read_text())
        x = np.asarray(golden["inputs"], dtype=np.float32)
        expected = np.asarray(golden["scores"], dtype=np.float64)
        started = time.perf_counter()
        got = np.array([self.score(as_dict(row)).score for row in x])
        latency = (time.perf_counter() - started) / max(1, len(x))
        gap = float(np.max(np.abs(got - expected))) if len(x) else 0.0
        if not math.isfinite(gap) or gap > GOLDEN_TOLERANCE:
            raise BundleError(f"auto-test : écart de {gap:.2e} sur les vecteurs de référence")
        if latency > max_latency_s:
            raise BundleError(f"auto-test : {latency * 1000:.0f} ms par observation, trop lent")
        return {"max_gap": gap, "latency_s": latency}
