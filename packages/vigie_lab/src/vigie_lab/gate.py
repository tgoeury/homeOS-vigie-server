"""Porte de promotion : le nouveau bundle devient-il champion, ou reste-t-il challenger ?

Un challenger n'est pas jeté : il est installé en mode fantôme sur l'edge, où il score sans
alerter. On compare ainsi les deux modèles sur des données réelles avant de choisir.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from vigie_core.bundle import BundleError, BundleScorer

from vigie_lab.train import MAX_BUNDLE_BYTES, TrainResult, average_precision

AP_MARGIN = 0.02  # bruit toléré sur la précision moyenne avant de parler de régression
MAX_RATE_FACTOR = 1.5
MAX_SENSOR_SHARE = 0.6
MIN_ALERTS_FOR_SHARE = 10


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class GateResult:
    passed: bool
    reference: str  # à quoi le bundle a été comparé
    checks: list[Check] = field(default_factory=list)

    def summary(self) -> str:
        failed = [c for c in self.checks if not c.ok]
        if not failed:
            return f"promu champion (comparé à {self.reference})"
        return "challenger : " + " ; ".join(c.detail for c in failed)


def gate(result: TrainResult, champion: BundleScorer | None) -> GateResult:
    m = result.metrics
    checks: list[Check] = []

    size = m["bundle_bytes"]
    checks.append(Check("taille", size < MAX_BUNDLE_BYTES, f"bundle de {size / 1e6:.1f} Mo"))
    try:
        test = BundleScorer.load(result.bundle_dir).self_test()
        checks.append(Check("auto-test", True, f"écart {test['max_gap']:.1e}"))
    except BundleError as exc:
        checks.append(Check("auto-test", False, str(exc)))

    # Ne pas régresser par rapport à ce qui tourne : le champion s'il existe, sinon le
    # profil d'habitudes, que l'edge sert sans bundle.
    if champion is not None:
        reference = f"champion {champion.version}"
        ref_ap = average_precision(result.test_y, champion.predict(result.test_x))
    else:
        reference = "profil d'habitudes seul"
        ref_ap = m["habit_proxy_ap"]
    ap = m["proxy_ap"]
    if math.isfinite(ref_ap):
        checks.append(
            Check(
                "qualité",
                ap >= ref_ap - AP_MARGIN,
                f"PR-AUC {ap:.3f} contre {ref_ap:.3f} pour le {reference}",
            )
        )

    rate, budget = m["replay_alerts_per_day"], m["budget_per_day"]
    checks.append(
        Check(
            "taux d'alertes",
            rate <= MAX_RATE_FACTOR * budget,
            f"{rate:.2f} alerte(s) par jour au rejeu, budget {budget:g}",
        )
    )
    if m["replay_alerts"] >= MIN_ALERTS_FOR_SHARE:
        share = m["replay_top_sensor_share"]
        checks.append(
            Check(
                "concentration",
                share <= MAX_SENSOR_SHARE,
                f"{share:.0%} des alertes rejouées sur un seul capteur",
            )
        )
    return GateResult(all(c.ok for c in checks), reference, checks)
