"""Entraînement : bag-of-models → ensemble par paliers → bundle.

Déroulé, pour un instantané :

1. reconstitution des observations (`dataset`), découpage temporel : les `test_days`
   derniers jours servent à l'évaluation, jamais au réglage ;
2. chaque candidat est ajusté sur la partie entraînement, exporté en ONNX, contrôlé
   (parité ONNX / scikit-learn) et évalué ;
3. le palier dépend du nombre de labels ; il fixe la sélection et la combinaison ;
4. les membres retenus sont réajustés sur toutes les données, le seuil est calé sur le
   budget d'alertes, puis le bundle est écrit et rejoué par `vigie_core.bundle`.

Avant les premiers labels, la qualité se mesure sur des anomalies injectées : c'est un
rappel de substitution, à lire comme un ordre de grandeur.
"""

from __future__ import annotations

import io
import json
import math
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import spearmanr
from skl2onnx import to_onnx
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import Pipeline
from vigie_core.baseline import baseline_raw
from vigie_core.bundle import BundleScorer, Calibration, Manifest, Member
from vigie_core.features import FEATURE_NAMES, SCHEMA_VERSION, as_dict, schema_hash

from vigie_lab.candidates import Candidate, registry
from vigie_lab.dataset import DAY, House, Snapshot, inject_anomalies, labelled, replay

PARITY_TOLERANCE = 1e-4
# Latence d'un membre mesurée sur la machine du lab. Le RPi 3 est environ 8 fois plus lent,
# et l'edge refuse un bundle au-delà de 150 ms par observation.
MEMBER_LATENCY_MS = 3.0
MAX_BUNDLE_BYTES = 20 * 1024 * 1024
N_KNOTS = 101


@dataclass
class TrainConfig:
    test_days: float = 21.0
    budget_per_day: float = 3.0
    floor_quantile: float = 0.995  # au moins aussi rare qu'une observation sur 200
    redundancy: float = 0.95  # corrélation de rang au-delà de laquelle deux membres font doublon
    stability: float = 0.8  # corrélation minimale entre deux ajustements d'un même membre
    weak_negative_age_days: float = 7.0
    weak_negative_weight: float = 0.2
    n_injected: int = 300
    tier1_labels: int = 30
    tier1_per_class: int = 5
    tier2_labels: int = 150
    tier2_abnormal: int = 25
    tier2_max_members: int = 8
    shrinkage_labels: float = 30.0
    seed: int = 0
    only: list[str] | None = None  # restreindre aux candidats nommés (tests)


@dataclass
class CandidateResult:
    name: str
    family: str
    supervised: bool
    status: str  # retained | dropped | failed | skipped
    reason: str = ""
    metrics: dict[str, float] = field(default_factory=dict)
    weight: float = 0.0


@dataclass
class TrainResult:
    version: str
    tier: int
    manifest: Manifest
    bundle_dir: Path
    candidates: list[CandidateResult]
    metrics: dict[str, float]
    test_x: np.ndarray  # matrice d'évaluation, pour comparer au champion
    test_y: np.ndarray
    reference: pd.DataFrame  # features d'entraînement : référence pour la dérive


# ── scores bruts, calibration, export ───────────────────────────────────────
def raw_scores(candidate: Candidate, model: Pipeline, x: np.ndarray) -> np.ndarray:
    """Score orienté : plus grand = plus anormal."""
    method = getattr(model, candidate.method)
    value = np.asarray(method(x), dtype=np.float64)
    if value.ndim == 2:
        value = value[:, candidate.column]
    return candidate.sign * value


def habit_raw(x: np.ndarray) -> np.ndarray:
    return np.array([baseline_raw(as_dict(row)) for row in x], dtype=np.float64)


def cdf_calibration(raw: np.ndarray) -> Calibration:
    knots = np.quantile(raw, np.linspace(0.0, 1.0, N_KNOTS))
    knots = np.maximum.accumulate(knots)
    # Des nœuds égaux rendraient l'interpolation ambiguë : on les écarte d'un epsilon.
    knots = knots + np.arange(N_KNOTS) * 1e-12 * max(1.0, float(np.abs(knots).max()))
    return Calibration(type="cdf", knots=[float(k) for k in knots])


def platt_calibration(raw: np.ndarray, y: np.ndarray) -> Calibration:
    if len(np.unique(y)) < 2:
        return Calibration(type="identity")
    model = LogisticRegression(C=1e6, max_iter=1000).fit(raw.reshape(-1, 1), y)
    return Calibration(type="platt", a=float(model.coef_[0, 0]), b=float(model.intercept_[0]))


def export_onnx(candidate: Candidate, model: Pipeline, x: np.ndarray) -> bytes:
    options = {id(model.steps[-1][1]): candidate.onnx_options} if candidate.onnx_options else None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        onx = to_onnx(
            model, x[:1].astype(np.float32), options=options, target_opset={"": 17, "ai.onnx.ml": 3}
        )
    return bytes(onx.SerializeToString())


def onnx_raw(candidate: Candidate, payload: bytes, x: np.ndarray) -> np.ndarray:
    import onnxruntime as ort

    session = ort.InferenceSession(payload, providers=["CPUExecutionProvider"])
    names = [o.name for o in session.get_outputs()]
    value = np.asarray(
        session.run(None, {session.get_inputs()[0].name: x.astype(np.float32)})[
            names.index(candidate.output)
        ]
    )
    if value.ndim == 2:
        value = value[:, candidate.column]
    return candidate.sign * value.astype(np.float64).ravel()


def onnx_latency_ms(payload: bytes, x: np.ndarray) -> float:
    """Latence d'une observation isolée, comme en service (un appel par observation)."""
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    session = ort.InferenceSession(payload, options, providers=["CPUExecutionProvider"])
    name = session.get_inputs()[0].name
    rows = x.astype(np.float32)
    session.run(None, {name: rows[:1]})  # échauffement
    started = time.perf_counter()
    for row in rows:
        session.run(None, {name: row[None, :]})
    return (time.perf_counter() - started) / max(1, len(rows)) * 1000


# ── métriques ───────────────────────────────────────────────────────────────
def average_precision(y: np.ndarray, score: np.ndarray) -> float:
    if len(np.unique(y)) < 2:
        return float("nan")
    return float(average_precision_score(y, score))


def budget_threshold(scores: np.ndarray, episodes: np.ndarray, days: float, budget: float) -> float:
    """Seuil qui laisse passer au plus `budget` épisodes par jour (une alerte par épisode)."""
    if len(scores) == 0 or days <= 0:
        return 1.0
    per_episode = pd.Series(scores).groupby(episodes).max().sort_values(ascending=False).to_numpy()
    allowed = max(1, round(budget * days))
    return float(per_episode[allowed]) if len(per_episode) > allowed else 0.0


def bootstrap_ap(y: np.ndarray, score: np.ndarray, seed: int, n: int = 200) -> tuple[float, float]:
    """Intervalle à 90 % de la précision moyenne, par rééchantillonnage."""
    rng = np.random.default_rng(seed)
    values = []
    for _ in range(n):
        idx = rng.integers(0, len(y), len(y))
        if len(np.unique(y[idx])) == 2:
            values.append(average_precision_score(y[idx], score[idx]))
    if not values:
        return float("nan"), float("nan")
    return float(np.quantile(values, 0.05)), float(np.quantile(values, 0.95))


def select_tier(n_labels: int, n_abnormal: int, cfg: TrainConfig) -> int:
    n_normal = n_labels - n_abnormal
    if n_labels >= cfg.tier2_labels and n_abnormal >= cfg.tier2_abnormal:
        return 2
    if n_labels >= cfg.tier1_labels and min(n_abnormal, n_normal) >= cfg.tier1_per_class:
        return 1
    return 0


def nonneg_logistic(
    s: np.ndarray, y: np.ndarray, sample_weight: np.ndarray, l2: float = 1.0
) -> tuple[np.ndarray, float]:
    """Méta-modèle du palier 2 : régression logistique à coefficients positifs, régularisée."""
    k = s.shape[1]

    def loss(params: np.ndarray) -> tuple[float, np.ndarray]:
        w, b = params[:k], params[k]
        z = s @ w + b
        p = 1.0 / (1.0 + np.exp(-z))
        eps = 1e-9
        nll = -np.sum(sample_weight * (y * np.log(p + eps) + (1 - y) * np.log(1 - p + eps)))
        grad_z = sample_weight * (p - y)
        grad = np.concatenate([s.T @ grad_z + l2 * w, [grad_z.sum()]])
        return float(nll + 0.5 * l2 * w @ w), grad

    x0 = np.concatenate([np.full(k, 1.0 / k), [0.0]])
    bounds = [(0.0, None)] * k + [(None, None)]
    res = minimize(loss, x0, jac=True, method="L-BFGS-B", bounds=bounds)
    return res.x[:k], float(res.x[k])


# ── entraînement ────────────────────────────────────────────────────────────
@dataclass
class _Fit:
    candidate: Candidate | None  # None : membre « habit » intégré
    name: str
    family: str
    supervised: bool
    eval_model: Pipeline | None = None
    calibration: Calibration | None = None
    eval_norm_train: np.ndarray | None = None
    eval_norm_test: np.ndarray | None = None
    oof_norm: np.ndarray | None = None  # scores normalisés hors-pli sur les données supervisées
    metrics: dict[str, float] = field(default_factory=dict)


def _subsample(
    x: np.ndarray, limit: int | None, rng: np.random.Generator, *rest: np.ndarray
) -> tuple[np.ndarray, ...]:
    if limit is None or len(x) <= limit:
        return (x, *rest)
    idx = np.sort(rng.choice(len(x), size=limit, replace=False))
    return (x[idx], *(r[idx] for r in rest))


def _xy(frame: pd.DataFrame) -> np.ndarray:
    return np.asarray(frame[list(FEATURE_NAMES)].to_numpy(dtype=np.float32))


def train(
    snapshot: Snapshot,
    out_dir: Path,
    cfg: TrainConfig | None = None,
    *,
    log: Any = print,
) -> TrainResult:
    cfg = cfg or TrainConfig()
    rng = np.random.default_rng(cfg.seed)
    started = time.time()
    house = House(snapshot)
    now = snapshot.now

    obs = replay(house).sort_values("ts", kind="stable").reset_index(drop=True)
    if len(obs) < 200:
        raise ValueError(f"trop peu d'observations rejouées ({len(obs)}) pour entraîner")
    lab = labelled(snapshot)
    abnormal_episodes = {
        (int(s), float(e))
        for s, e, y in zip(lab.sensor_id, lab.episode_start, lab.y, strict=True)
        if y == 1
    }
    # Une ouverture classée anormale ne doit pas apprendre la « normalité » aux détecteurs.
    keep = [
        (int(s), float(e)) not in abnormal_episodes
        for s, e in zip(obs.sensor_id, obs.episode_start, strict=True)
    ]
    obs = obs[keep].reset_index(drop=True)

    cut = now - cfg.test_days * DAY
    train_obs, test_obs = obs[obs.ts < cut], obs[obs.ts >= cut]
    if len(train_obs) < 100 or len(test_obs) < 20:
        raise ValueError("historique trop court pour séparer entraînement et évaluation")
    injected = inject_anomalies(house, cut, n=cfg.n_injected, seed=cfg.seed)
    eval_frame = pd.concat([test_obs.assign(y=0), injected], ignore_index=True)
    x_train, x_all = _xy(train_obs), _xy(obs)
    x_eval, y_eval = _xy(eval_frame), eval_frame.y.to_numpy(dtype=int)
    base_rate = float(y_eval.mean())
    log(
        f"observations rejouées : {len(obs)} "
        f"(entraînement {len(train_obs)}, test {len(test_obs)}) ; "
        f"anomalies injectées : {len(injected)} ; labels : {len(lab)}"
    )

    n_labels, n_abnormal = len(lab), int((lab.y == 1).sum()) if len(lab) else 0
    tier = select_tier(n_labels, n_abnormal, cfg)

    # Données supervisées : labels, plus des négatifs faibles (observations anciennes jamais
    # signalées), sous-pondérés. Triées dans le temps pour une validation qui ne triche pas.
    sup = pd.DataFrame()
    if tier >= 1:
        old = obs[obs.ts < now - cfg.weak_negative_age_days * DAY]
        n_weak = min(len(old), max(5 * n_labels, 500), 3000)
        weak = old.sample(n=n_weak, random_state=cfg.seed).assign(
            y=0, weight=cfg.weak_negative_weight, origin="weak"
        )
        sup = (
            pd.concat([lab, weak], ignore_index=True)
            .sort_values("ts", kind="stable")
            .reset_index(drop=True)
        )

    candidates = [c for c in registry() if cfg.only is None or c.name in cfg.only]
    fits: list[_Fit] = []
    results: list[CandidateResult] = []

    # Référence : le profil d'habitudes, ce que l'edge sert sans bundle.
    habit = _Fit(None, "habit", "habit", False)
    habit.calibration = cdf_calibration(habit_raw(x_train))
    habit.eval_norm_train = habit.calibration.apply(habit_raw(x_train[:3000]))
    habit.eval_norm_test = habit.calibration.apply(habit_raw(x_eval))
    habit.metrics["proxy_ap"] = average_precision(y_eval, habit.eval_norm_test)
    fits.append(habit)
    results.append(CandidateResult("habit", "habit", False, "retained", metrics=habit.metrics))

    for cand in candidates:
        result = CandidateResult(cand.name, cand.family, cand.supervised, "retained")
        results.append(result)
        if cand.supervised and tier == 0:
            result.status, result.reason = (
                "skipped",
                f"{n_labels} labels : palier 0, non supervisés seuls",
            )
            continue
        t0 = time.perf_counter()
        try:
            fit = _Fit(cand, cand.name, cand.family, cand.supervised)
            if not cand.supervised:
                (xs,) = _subsample(x_train, cand.max_rows, rng)
                model = cand.pipeline().fit(xs)
                fit.calibration = cdf_calibration(raw_scores(cand, model, xs))
            else:
                model, fit.calibration, oof_ap, oof = _fit_supervised(cand, sup, cfg, rng)
                fit.metrics["oof_ap"] = oof_ap
                fit.oof_norm = fit.calibration.apply(oof)
            fit.eval_model = model
            payload = export_onnx(cand, model, x_train)
            probe = x_eval[:1000]
            gap = float(
                np.max(
                    np.abs(
                        fit.calibration.apply(raw_scores(cand, model, probe))
                        - fit.calibration.apply(onnx_raw(cand, payload, probe))
                    )
                )
            )
            fit.metrics["parity_gap"] = gap
            fit.metrics["onnx_kb"] = len(payload) / 1024
            if not math.isfinite(gap) or gap > PARITY_TOLERANCE:
                raise RuntimeError(f"parité ONNX : écart {gap:.1e}")
            latency = onnx_latency_ms(payload, x_eval[:30])
            fit.metrics["latency_ms"] = latency
            if latency > MEMBER_LATENCY_MS:
                raise RuntimeError(f"trop lent pour le RPi : {latency:.1f} ms par observation ici")
            fit.eval_norm_train = fit.calibration.apply(raw_scores(cand, model, x_train[:3000]))
            fit.eval_norm_test = fit.calibration.apply(raw_scores(cand, model, x_eval))
            fit.metrics["proxy_ap"] = average_precision(y_eval, fit.eval_norm_test)
            fit.metrics["fit_s"] = time.perf_counter() - t0
            fits.append(fit)
        except Exception as exc:  # un candidat qui échoue n'arrête pas le pipeline
            result.status, result.reason = "failed", f"{type(exc).__name__} : {str(exc)[:160]}"
            continue
        result.metrics = fit.metrics

    # ── sélection et combinaison ────────────────────────────────────────────
    weights = _select(tier, fits, results, base_rate, sup, cfg, rng)
    retained = [f for f in fits if weights.get(f.name, 0.0) > 0]
    if not retained:
        retained, weights = [habit], {"habit": 1.0}
    intercept = weights.pop("__intercept__", 0.0)
    combination = "logistic" if tier == 2 else "mean"

    def combine(norms: dict[str, np.ndarray]) -> np.ndarray:
        stacked = sum(weights[f.name] * norms[f.name] for f in retained)
        if combination == "logistic":
            return np.asarray(1.0 / (1.0 + np.exp(-(intercept + stacked))), dtype=np.float64)
        total = sum(weights[f.name] for f in retained)
        return np.asarray(stacked / total, dtype=np.float64)

    eval_scores = combine({f.name: f.eval_norm_test for f in retained})  # type: ignore[misc]
    ap = average_precision(y_eval, eval_scores)
    ap_low, ap_high = bootstrap_ap(y_eval, eval_scores, cfg.seed)

    # ── ajustement final sur toutes les données ─────────────────────────────
    members: list[Member] = []
    final_norms: dict[str, np.ndarray] = {}
    final_models: dict[str, tuple[Candidate, Pipeline, Calibration]] = {}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "members").mkdir(exist_ok=True)
    for fit in retained:
        if fit.candidate is None:
            calibration = cdf_calibration(habit_raw(x_all))
            final_norms[fit.name] = calibration.apply(habit_raw(x_all))
            members.append(
                Member(
                    name="habit",
                    family="habit",
                    kind="builtin",
                    calibration=calibration,
                    weight=weights[fit.name],
                    metrics=fit.metrics,
                )
            )
            continue
        cand = fit.candidate
        if cand.supervised:
            model, calibration, _, _ = _fit_supervised(cand, sup, cfg, rng)
        else:
            (xs,) = _subsample(x_all, cand.max_rows, rng)
            model = cand.pipeline().fit(xs)
            calibration = cdf_calibration(raw_scores(cand, model, xs))
            # Stabilité : un membre dont les scores changent beaucoup d'un ajustement à
            # l'autre ne mérite pas la confiance qu'on lui accorde.
            assert fit.eval_model is not None
            rho = spearmanr(
                raw_scores(cand, fit.eval_model, x_eval[:2000]),
                raw_scores(cand, model, x_eval[:2000]),
            ).statistic
            fit.metrics["stability"] = float(rho)
        payload = export_onnx(cand, model, x_all)
        (out_dir / "members" / f"{cand.name}.onnx").write_bytes(payload)
        final_models[cand.name] = (cand, model, calibration)
        final_norms[fit.name] = calibration.apply(raw_scores(cand, model, x_all))
        members.append(
            Member(
                name=cand.name,
                family=cand.family,
                kind="onnx",
                supervised=cand.supervised,
                file=f"members/{cand.name}.onnx",
                output=cand.output,
                column=cand.column,
                sign=cand.sign,
                calibration=calibration,
                weight=weights[fit.name],
                metrics=fit.metrics,
            )
        )
        next(r for r in results if r.name == cand.name).metrics = fit.metrics

    # ── seuil : budget d'alertes et plancher ────────────────────────────────
    all_scores = combine(final_norms)
    recent = obs.ts.to_numpy() >= now - 30 * DAY
    days = min(30.0, (now - house.first_seen()) / DAY)
    episodes = (obs.sensor_id.astype(str) + ":" + obs.episode_start.astype(str)).to_numpy()
    thr_budget = budget_threshold(all_scores[recent], episodes[recent], days, cfg.budget_per_day)
    thr_floor = float(np.quantile(all_scores, cfg.floor_quantile))
    threshold = max(thr_budget, thr_floor)
    flagged = pd.Series(all_scores[recent] >= threshold).groupby(episodes[recent]).max()
    alerts = flagged[flagged]
    alert_sensors = pd.Series([e.split(":")[0] for e in alerts.index])
    top_share = (
        float(alert_sensors.value_counts(normalize=True).max()) if len(alert_sensors) else 0.0
    )
    eval_thr_recall = (
        float((eval_scores[y_eval == 1] >= threshold).mean())
        if (y_eval == 1).any()
        else float("nan")
    )

    metrics = {
        "proxy_ap": ap,
        "proxy_ap_low": ap_low,
        "proxy_ap_high": ap_high,
        "habit_proxy_ap": habit.metrics["proxy_ap"],
        "proxy_recall_at_threshold": eval_thr_recall,
        "proxy_base_rate": base_rate,
        "threshold": threshold,
        "threshold_budget": thr_budget,
        "threshold_floor": thr_floor,
        "replay_alerts_per_day": len(alerts) / days if days > 0 else 0.0,
        "replay_top_sensor_share": top_share,
        "replay_alerts": float(len(alerts)),
        "budget_per_day": cfg.budget_per_day,
        "n_observations": float(len(obs)),
        "n_labels": float(n_labels),
        "n_abnormal": float(n_abnormal),
        "n_members": float(len(members)),
        "train_s": time.time() - started,
    }
    version = "vigie-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    manifest = Manifest(
        version=version,
        created_at=time.time(),
        schema_version=SCHEMA_VERSION,
        schema_hash=schema_hash(),
        tier=tier,
        combination=combination,
        intercept=intercept,
        threshold=threshold,
        members=members,
        metrics=metrics,
        training={"data_rev": snapshot.rev, "exported_at": now, "test_days": cfg.test_days},
    )
    (out_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2))

    # Vecteurs de référence rejoués à l'installation, et contrôle du bundle complet :
    # ce que l'edge calculera doit être ce que le lab a mesuré.
    golden_idx = np.linspace(0, len(x_eval) - 1, num=min(20, len(x_eval))).astype(int)
    scorer = BundleScorer.load(out_dir)
    x_golden = x_eval[golden_idx]
    golden_scores = scorer.predict(x_golden)
    reference_norms = {
        name: calibration.apply(raw_scores(cand, model, x_golden))
        for name, (cand, model, calibration) in final_models.items()
    }
    if "habit" in final_norms:
        habit_member = next(m for m in members if m.name == "habit")
        reference_norms["habit"] = habit_member.calibration.apply(habit_raw(x_golden))
    gap = float(np.max(np.abs(golden_scores - combine(reference_norms))))
    if gap > PARITY_TOLERANCE:
        raise RuntimeError(f"le bundle ne reproduit pas l'ensemble scikit-learn (écart {gap:.1e})")
    (out_dir / "golden.json").write_text(
        json.dumps({"inputs": x_eval[golden_idx].tolist(), "scores": golden_scores.tolist()})
    )
    metrics["bundle_bytes"] = float(
        sum(p.stat().st_size for p in out_dir.rglob("*") if p.is_file())
    )
    metrics["bundle_parity_gap"] = gap
    manifest.metrics = metrics
    (out_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2))

    for result in results:
        result.weight = weights.get(result.name, 0.0)
    log(
        f"palier {tier}, {len(members)} membres, PR-AUC (anomalies injectées) "
        f"{ap:.3f} [{ap_low:.3f} ; {ap_high:.3f}]"
    )
    return TrainResult(
        version,
        tier,
        manifest,
        out_dir,
        results,
        metrics,
        x_eval,
        y_eval,
        train_obs[list(FEATURE_NAMES)].reset_index(drop=True),
    )


def _fit_supervised(
    cand: Candidate, sup: pd.DataFrame, cfg: TrainConfig, rng: np.random.Generator
) -> tuple[Pipeline, Calibration, float, np.ndarray]:
    """Ajuste un classifieur ; calibration de Platt sur des prédictions hors-pli temporelles."""
    x, y, w = _xy(sup), sup.y.to_numpy(dtype=int), sup.weight.to_numpy(dtype=float)
    oof = np.full(len(y), np.nan)
    for train_idx, test_idx in TimeSeriesSplit(n_splits=4).split(x):
        if len(np.unique(y[train_idx])) < 2:
            continue
        xs, ys, ws = _subsample(x[train_idx], cand.max_rows, rng, y[train_idx], w[train_idx])
        model = _fit_weighted(cand, xs, ys, ws)
        oof[test_idx] = raw_scores(cand, model, x[test_idx])
    known = ~np.isnan(oof)
    labelled_mask = known & (sup.origin.to_numpy() == "label")
    calibration = (
        platt_calibration(oof[known], y[known]) if known.any() else Calibration(type="identity")
    )
    oof_ap = (
        average_precision(y[labelled_mask], oof[labelled_mask])
        if labelled_mask.any()
        else float("nan")
    )
    xs, ys, ws = _subsample(x, cand.max_rows, rng, y, w)
    return _fit_weighted(cand, xs, ys, ws), calibration, oof_ap, oof


def _fit_weighted(cand: Candidate, x: np.ndarray, y: np.ndarray, w: np.ndarray) -> Pipeline:
    pipe = cand.pipeline()
    step = pipe.steps[-1][0]
    try:
        return pipe.fit(x, y, **{f"{step}__sample_weight": w})
    except TypeError:  # certains estimateurs n'acceptent pas de poids (k-NN, MLP)
        return cand.pipeline().fit(x, y)


def _select(
    tier: int,
    fits: list[_Fit],
    results: list[CandidateResult],
    base_rate: float,
    sup: pd.DataFrame,
    cfg: TrainConfig,
    rng: np.random.Generator,
) -> dict[str, float]:
    """Poids des membres selon le palier. Renseigne la raison de chaque mise à l'écart."""
    by_name = {r.name: r for r in results}

    def drop(name: str, reason: str) -> None:
        if name in by_name:
            by_name[name].status, by_name[name].reason = "dropped", reason

    pool = [f for f in fits if not f.supervised]
    if tier >= 1:
        pool += [f for f in fits if f.supervised]

    # Doit faire mieux que le hasard sur les anomalies injectées.
    floor = 1.5 * base_rate
    kept = []
    for f in pool:
        if f.metrics.get("proxy_ap", 0.0) <= floor and not f.supervised:
            drop(f.name, f"PR-AUC {f.metrics.get('proxy_ap', 0):.3f} : pas mieux que le hasard")
        else:
            kept.append(f)

    # Doublons : deux membres trop corrélés n'apportent qu'un avis ; on garde le meilleur.
    kept.sort(key=lambda f: f.metrics.get("oof_ap", f.metrics.get("proxy_ap", 0.0)), reverse=True)
    distinct: list[_Fit] = []
    for f in kept:
        twin = next(
            (
                d
                for d in distinct
                if spearmanr(f.eval_norm_train, d.eval_norm_train).statistic > cfg.redundancy
            ),
            None,
        )
        if twin is not None:
            drop(f.name, f"doublon de {twin.name}")
        else:
            distinct.append(f)

    if tier == 0:
        return {f.name: 1.0 for f in distinct}

    labelled_rows = sup.origin.to_numpy() == "label"
    ref = next((f.metrics.get("oof_ap", math.nan) for f in distinct if f.name == "habit"), math.nan)
    scores = {f.name: f.metrics.get("oof_ap", f.metrics.get("proxy_ap", 0.0)) for f in distinct}

    if tier == 1:
        n = float(labelled_rows.sum())
        reference = ref if math.isfinite(ref) else 0.0
        gains = {k: max(0.0, v - reference) if math.isfinite(v) else 0.0 for k, v in scores.items()}
        beating = {k: g for k, g in gains.items() if g > 0}
        for f in distinct:
            if f.supervised and f.name not in beating:
                drop(f.name, "ne bat pas la référence sur les labels")
        members = [f for f in distinct if not f.supervised or f.name in beating]
        total_gain = sum(beating.values()) or 1.0
        shrink = n / (n + cfg.shrinkage_labels)
        uniform = 1.0 / len(members)
        return {
            f.name: shrink * (beating.get(f.name, 0.0) / total_gain) + (1 - shrink) * uniform
            for f in members
        }

    # Palier 2 : méta-modèle sur les scores normalisés des 8 meilleurs, hors-pli.
    top = sorted(distinct, key=lambda f: scores[f.name], reverse=True)[: cfg.tier2_max_members]
    for f in distinct:
        if f not in top:
            drop(f.name, "hors des 8 meilleurs pour le méta-modèle")
    # Méta-modèle appris sur des scores hors-pli : un membre supervisé noté sur ses propres
    # données d'entraînement paraîtrait parfait. Les non supervisés n'ont pas vu les labels.
    x = _xy(sup)
    norms: list[np.ndarray] = []
    for f in top:
        assert f.calibration is not None
        if f.supervised:
            assert f.oof_norm is not None
            norms.append(f.oof_norm)
        elif f.candidate is None:
            norms.append(f.calibration.apply(habit_raw(x)))
        else:
            assert f.eval_model is not None
            norms.append(f.calibration.apply(raw_scores(f.candidate, f.eval_model, x)))
    s = np.column_stack(norms)
    rows = ~np.isnan(s).any(axis=1)  # le premier pli n'a pas de prédiction hors-pli
    w, b = nonneg_logistic(
        s[rows], sup.y.to_numpy(dtype=float)[rows], sup.weight.to_numpy(dtype=float)[rows]
    )
    weights = {f.name: float(wi) for f, wi in zip(top, w, strict=True)}
    for f in top:
        if weights[f.name] <= 1e-6:
            drop(f.name, "poids nul dans le méta-modèle")
            weights[f.name] = 0.0
    weights["__intercept__"] = b
    return weights


def archive(bundle_dir: Path) -> bytes:
    """Archive tar.gz du bundle, telle qu'elle est poussée à l'edge."""
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(bundle_dir.rglob("*")):
            if path.is_file():
                tar.add(path, arcname=str(path.relative_to(bundle_dir)))
    return buffer.getvalue()
