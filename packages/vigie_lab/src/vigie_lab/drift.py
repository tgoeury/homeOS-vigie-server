"""Dérive : les données d'aujourd'hui ressemblent-elles à celles de l'entraînement ?

Indice de stabilité de population (PSI) par feature, sur des classes de quantiles de la
référence. Au-delà de 0,2, la distribution a changé de façon notable : nouveau rythme de
vie, saison, capteur déplacé. Avec les labels, on suit aussi la précision des alertes.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from vigie_core.features import FEATURE_NAMES

from vigie_lab.candidates import NON_STATIONARY

PSI_ALERT = 0.2
BINS = 10


def psi(reference: np.ndarray, current: np.ndarray) -> float:
    edges = np.unique(np.quantile(reference, np.linspace(0, 1, BINS + 1)))
    if len(edges) < 3:  # feature quasi constante : comparer les valeurs elles-mêmes
        ref_share = float(np.mean(reference == np.median(reference)))
        cur_share = float(np.mean(current == np.median(reference)))
        pairs = [(ref_share, cur_share), (1 - ref_share, 1 - cur_share)]
    else:
        edges[0], edges[-1] = -np.inf, np.inf
        ref = np.histogram(reference, edges)[0] / len(reference)
        cur = np.histogram(current, edges)[0] / max(1, len(current))
        pairs = list(zip(ref, cur, strict=True))
    eps = 1e-4
    return float(sum((c - r) * np.log((c + eps) / (r + eps)) for r, c in pairs))


def drift_report(reference: pd.DataFrame, current: pd.DataFrame) -> dict[str, Any]:
    values = {
        name: psi(reference[name].to_numpy(), current[name].to_numpy())
        for name in FEATURE_NAMES
        if name in reference and name in current and name not in NON_STATIONARY
    }
    drifted: list[dict[str, Any]] = [
        {"feature": k, "psi": round(v, 3)}
        for k, v in sorted(values.items(), key=lambda kv: -kv[1])
        if v > PSI_ALERT
    ]
    return {
        "max_psi": round(max(values.values(), default=0.0), 3),
        "drifted": drifted,
        "n_reference": len(reference),
        "n_current": len(current),
    }


def alert_precision(labels: list[dict[str, Any]]) -> dict[str, Any]:
    """Part des alertes classées qui l'ont été « anormales » (dernier label par observation)."""
    latest: dict[int, dict[str, Any]] = {}
    for label in sorted(labels, key=lambda r: r["id"]):
        latest[int(label["observation_id"])] = label
    on_alerts = [lab for lab in latest.values() if lab.get("sampling_reason") == "alert"]
    abnormal = sum(1 for lab in on_alerts if lab["value"] == "abnormal")
    return {
        "answered_alerts": len(on_alerts),
        "alert_precision": round(abnormal / len(on_alerts), 3) if on_alerts else None,
    }
