"""Le bag-of-models : chaque candidat est une paire (famille, hyperparamètres).

Tous sont réajustés à chaque entraînement. Un candidat dont l'export ONNX échoue, ou dont
les scores ONNX s'écartent de ceux de scikit-learn, est écarté de ce run : c'est tracé dans
MLflow, et le pipeline continue sans lui.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from sklearn.base import BaseEstimator
from sklearn.compose import ColumnTransformer
from sklearn.covariance import EllipticEnvelope
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.ensemble import (
    ExtraTreesClassifier,
    HistGradientBoostingClassifier,
    IsolationForest,
    RandomForestClassifier,
)
from sklearn.linear_model import LogisticRegression, RidgeClassifier
from sklearn.mixture import GaussianMixture
from sklearn.naive_bayes import GaussianNB
from sklearn.neighbors import KNeighborsClassifier, LocalOutlierFactor
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC, OneClassSVM
from sklearn.tree import DecisionTreeClassifier
from vigie_core.features import FEATURE_NAMES

# Features dont la valeur dépend du temps écoulé depuis l'installation, pas du comportement :
# `habit_n_obs_log` ne fait que croître. Un détecteur non supervisé verrait chaque mois des
# valeurs jamais vues, donc « anormales ». Elles restent dans le schéma (explications,
# habitudes) mais n'entrent pas dans les modèles appris, ni dans le suivi de dérive.
NON_STATIONARY = frozenset({"habit_n_obs_log"})
MODEL_COLUMNS = [i for i, name in enumerate(FEATURE_NAMES) if name not in NON_STATIONARY]


@dataclass(frozen=True)
class Candidate:
    name: str
    family: str
    build: Callable[[], BaseEstimator]
    supervised: bool
    # Lecture du score : méthode scikit-learn, sortie ONNX correspondante, colonne, sens.
    method: str  # decision_function | score_samples | predict_proba
    output: str
    column: int = -1
    sign: float = 1.0  # -1 : « plus grand = plus normal »
    onnx_options: dict[str, Any] = field(default_factory=dict)
    max_rows: int | None = None  # coût quadratique : on sous-échantillonne

    def pipeline(self) -> Pipeline:
        select = ColumnTransformer([("modele", "passthrough", MODEL_COLUMNS)], remainder="drop")
        return make_pipeline(select, StandardScaler(), self.build())


def _unsupervised() -> list[Candidate]:
    df = {"method": "decision_function", "output": "scores", "sign": -1.0, "supervised": False}
    out = [
        Candidate(
            f"iforest_{n}",
            "isolation_forest",
            partial(IsolationForest, n_estimators=n, random_state=0),
            **df,  # type: ignore[arg-type]
        )
        for n in (100, 200)
    ]
    out += [
        Candidate(
            f"lof_{k}",
            "local_outlier_factor",
            partial(LocalOutlierFactor, n_neighbors=k, novelty=True),
            max_rows=2000,
            **df,  # type: ignore[arg-type]
        )
        for k in (20, 50)
    ]
    out += [
        Candidate(
            f"ocsvm_{str(nu).replace('.', '')}",
            "one_class_svm",
            partial(OneClassSVM, nu=nu, gamma="scale"),
            max_rows=4000,
            **df,  # type: ignore[arg-type]
        )
        for nu in (0.02, 0.05)
    ]
    out += [
        Candidate(
            "elliptic",
            "elliptic_envelope",
            lambda: EllipticEnvelope(support_fraction=0.9, random_state=0),
            **df,  # type: ignore[arg-type]
        ),
    ]
    out += [
        Candidate(
            f"gmm_{c}",
            "gaussian_mixture",
            partial(
                GaussianMixture,
                n_components=c,
                covariance_type="full",
                reg_covar=1e-4,
                random_state=0,
            ),
            supervised=False,
            method="score_samples",
            output="score_samples",
            sign=-1.0,
            onnx_options={"score_samples": True},
        )
        for c in (4, 8)
    ]
    return out


def _supervised() -> list[Candidate]:
    proba = {
        "supervised": True,
        "method": "predict_proba",
        "output": "probabilities",
        "column": 1,
        "onnx_options": {"zipmap": False},
    }
    out = [
        Candidate(
            f"logreg_c{c}",
            "logistic_regression",
            partial(LogisticRegression, C=c, max_iter=2000, class_weight="balanced"),
            **proba,  # type: ignore[arg-type]
        )
        for c in (0.1, 1.0)
    ]
    out += [
        Candidate("lda", "linear_discriminant", LinearDiscriminantAnalysis, **proba),  # type: ignore[arg-type]
        Candidate(
            "ridge",
            "ridge_classifier",
            lambda: RidgeClassifier(class_weight="balanced"),
            supervised=True,
            method="decision_function",
            output="probabilities",
            column=0,
        ),
        Candidate(
            "tree_d5",
            "decision_tree",
            lambda: DecisionTreeClassifier(max_depth=5, class_weight="balanced", random_state=0),
            **proba,  # type: ignore[arg-type]
        ),
        Candidate(
            "rf",
            "random_forest",
            lambda: RandomForestClassifier(
                n_estimators=150, max_depth=8, class_weight="balanced", random_state=0
            ),
            **proba,  # type: ignore[arg-type]
        ),
        Candidate(
            "extra_trees",
            "extra_trees",
            lambda: ExtraTreesClassifier(
                n_estimators=150, max_depth=8, class_weight="balanced", random_state=0
            ),
            **proba,  # type: ignore[arg-type]
        ),
        Candidate(
            "hgb",
            "hist_gradient_boosting",
            lambda: HistGradientBoostingClassifier(max_iter=100, class_weight="balanced"),
            **proba,  # type: ignore[arg-type]
        ),
        Candidate(
            "svc",
            "svm_rbf",
            lambda: SVC(probability=True, class_weight="balanced", random_state=0),
            max_rows=4000,
            **proba,  # type: ignore[arg-type]
        ),
        Candidate(
            "knn_15",
            "k_neighbors",
            lambda: KNeighborsClassifier(n_neighbors=15, weights="distance"),
            max_rows=6000,
            **proba,  # type: ignore[arg-type]
        ),
        Candidate("gnb", "gaussian_naive_bayes", GaussianNB, **proba),  # type: ignore[arg-type]
        Candidate(
            "mlp",
            "mlp",
            lambda: MLPClassifier(hidden_layer_sizes=(16,), max_iter=500, random_state=0),
            **proba,  # type: ignore[arg-type]
        ),
    ]
    return out


def registry() -> list[Candidate]:
    return _unsupervised() + _supervised()
