"""Lab : entraînement, paliers, porte de promotion, bundle, MLflow et installation sur l'edge."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from lab_fixtures import add_labels, make_export
from vigie_core.bundle import BundleError, BundleScorer
from vigie_core.features import FEATURE_NAMES
from vigie_lab.config import LabSettings
from vigie_lab.dataset import House, Snapshot, inject_anomalies, labelled, replay
from vigie_lab.drift import alert_precision, drift_report, psi
from vigie_lab.edge import EdgeClient, sign
from vigie_lab.gate import gate
from vigie_lab.train import TrainConfig, archive, select_tier, train

FAST = ["iforest_100", "gmm_4", "lda", "logreg_c1.0", "tree_d5", "gnb"]
KEY = "cle-partagee-de-test"


@pytest.fixture(scope="module")
def export() -> dict:
    return make_export()


@pytest.fixture(scope="module")
def tier0(export: dict, tmp_path_factory: pytest.TempPathFactory):
    out = tmp_path_factory.mktemp("bundle0")
    return train(
        Snapshot.from_export(export),
        out,
        TrainConfig(only=FAST, n_injected=120),
        log=lambda _: None,
    )


# ── jeu de données ──────────────────────────────────────────────────────────
def test_replay_is_point_in_time_and_skips_the_burn_in(export: dict) -> None:
    house = House(Snapshot.from_export(export))
    obs = replay(house)
    assert obs.ts.min() >= house.first_seen() + 14 * 86400  # pas d'observation sans habitudes
    assert set(obs.kind) == {0, 1}  # ouvertures et « encore ouverte »
    # Une observation ne dépend pas de ce qui la suit : on retire la fin de l'historique.
    early = replay(
        House(Snapshot.from_export({**export, "exported_at": export["exported_at"] - 20 * 86400}))
    )
    common = obs[obs.ts < early.ts.max() - 7 * 86400].head(50)
    again = early.set_index(["sensor_id", "ts"]).loc[
        list(zip(common.sensor_id, common.ts, strict=True))
    ]
    assert np.allclose(
        common[list(FEATURE_NAMES)].to_numpy(), again[list(FEATURE_NAMES)].to_numpy()
    )


def test_injected_anomalies_cover_the_three_kinds(export: dict) -> None:
    house = House(Snapshot.from_export(export))
    injected = inject_anomalies(house, export["exported_at"] - 21 * 86400, n=60)
    assert set(injected.anomaly) == {"night", "long", "swap"} and (injected.y == 1).all()


def test_snapshot_roundtrip_is_versioned(export: dict, tmp_path: Path) -> None:
    snap = Snapshot.from_export(export)
    loaded = Snapshot.load(snap.save(tmp_path))
    assert loaded.rev == snap.rev and len(loaded.data["episodes"]) == len(export["episodes"])
    assert Snapshot.from_export({**export, "exported_at": 1.0}).rev != snap.rev


# ── entraînement ────────────────────────────────────────────────────────────
def test_tier0_trains_unsupervised_members_only(tier0) -> None:
    by_name = {c.name: c for c in tier0.candidates}
    assert tier0.tier == 0 and tier0.manifest.combination == "mean"
    assert by_name["logreg_c1.0"].status == "skipped"  # pas de labels
    assert by_name["habit"].status == "retained"
    assert all(m.weight == 1.0 for m in tier0.manifest.members)
    assert 0.0 < tier0.metrics["threshold"] <= 1.0
    # Le bundle écrit rejoue exactement ce que le lab a calculé.
    assert tier0.metrics["bundle_parity_gap"] < 1e-4


def test_bundle_scores_like_the_edge_expects(tier0) -> None:
    scorer = BundleScorer.load(tier0.bundle_dir)
    assert scorer.self_test()["max_gap"] < 1e-3
    result = scorer.score(dict(zip(FEATURE_NAMES, tier0.test_x[0].tolist(), strict=True)))
    assert 0.0 <= result.score <= 1.0 and result.model_version == tier0.version
    assert (
        scorer.score(
            dict(zip(FEATURE_NAMES, tier0.test_x[0].tolist(), strict=True)), sensitivity=1
        ).threshold
        < result.threshold
    )


def test_tampered_bundle_fails_its_self_test(tier0, tmp_path: Path) -> None:
    copy = tmp_path / "copie"
    with tarfile.open(fileobj=io.BytesIO(archive(tier0.bundle_dir)), mode="r:gz") as tar:
        tar.extractall(copy, filter="data")
    golden = json.loads((copy / "golden.json").read_text())
    golden["scores"][0] += 0.5
    (copy / "golden.json").write_text(json.dumps(golden))
    with pytest.raises(BundleError, match="écart"):
        BundleScorer.load(copy).self_test()


def test_tiers_follow_the_number_of_labels() -> None:
    cfg = TrainConfig()
    assert select_tier(0, 0, cfg) == 0
    assert select_tier(40, 3, cfg) == 0  # trop peu d'anormaux
    assert select_tier(40, 10, cfg) == 1
    assert select_tier(200, 30, cfg) == 2


def test_tier2_learns_a_nonnegative_meta_model(export: dict, tmp_path: Path) -> None:
    data = add_labels(export, n_normal=150, n_abnormal=40)
    assert len(labelled(Snapshot.from_export(data))) == 190
    result = train(
        Snapshot.from_export(data),
        tmp_path / "b",
        TrainConfig(only=FAST, n_injected=90),
        log=lambda _: None,
    )
    assert result.tier == 2 and result.manifest.combination == "logistic"
    assert all(m.weight >= 0 for m in result.manifest.members)
    assert any(m.supervised for m in result.manifest.members)
    assert result.metrics["bundle_parity_gap"] < 1e-4
    # Les membres écartés le sont avec une raison lisible.
    assert all(c.reason for c in result.candidates if c.status in ("dropped", "failed", "skipped"))


def test_a_member_whose_onnx_diverges_is_dropped(
    export: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un ONNX qui ne reproduit pas scikit-learn est écarté, et le run continue.
    (Relevé réel : LDA s'écarte de 0,15 sur certaines données avec skl2onnx 1.20.)"""
    import vigie_lab.train as train_module

    real = train_module.onnx_raw

    def drifting(candidate, payload, x):  # type: ignore[no-untyped-def]
        out = real(candidate, payload, x)
        return out + 0.5 if candidate.name == "gmm_4" else out

    monkeypatch.setattr(train_module, "onnx_raw", drifting)
    result = train(
        Snapshot.from_export(export),
        tmp_path / "b",
        TrainConfig(only=["gmm_4", "iforest_100"], n_injected=60),
        log=lambda _: None,
    )
    gmm = next(c for c in result.candidates if c.name == "gmm_4")
    assert gmm.status == "failed" and "parité" in gmm.reason
    assert "gmm_4" not in {m.name for m in result.manifest.members}
    assert result.manifest.members  # le bundle existe quand même


# ── porte de promotion ──────────────────────────────────────────────────────
def test_gate_compares_with_the_champion(tier0) -> None:
    alone = gate(tier0, None)
    assert alone.reference == "profil d'habitudes seul"
    assert {c.name for c in alone.checks} >= {"taille", "auto-test", "qualité", "taux d'alertes"}
    # Contre lui-même, le bundle ne régresse pas.
    same = gate(tier0, BundleScorer.load(tier0.bundle_dir))
    assert next(c for c in same.checks if c.name == "qualité").ok


# ── dérive ──────────────────────────────────────────────────────────────────
def test_drift_flags_a_shifted_feature() -> None:
    rng = np.random.default_rng(0)
    import pandas as pd

    ref = pd.DataFrame(rng.normal(size=(2000, len(FEATURE_NAMES))), columns=list(FEATURE_NAMES))
    cur = ref.sample(500, random_state=1).copy()
    cur["outdoor_temp_c"] += 3.0  # l'hiver arrive
    report = drift_report(ref, cur)
    assert [d["feature"] for d in report["drifted"]] == ["outdoor_temp_c"]
    assert psi(ref["tod_sin"].to_numpy(), cur["tod_sin"].to_numpy()) < 0.1
    labels = [
        {"id": 1, "observation_id": 1, "value": "normal", "sampling_reason": "alert"},
        {"id": 2, "observation_id": 1, "value": "abnormal", "sampling_reason": "alert"},
        {"id": 3, "observation_id": 2, "value": "normal", "sampling_reason": "alert"},
        {"id": 4, "observation_id": 3, "value": "abnormal", "sampling_reason": "random"},
    ]
    assert alert_precision(labels) == {"answered_alerts": 2, "alert_precision": 0.5}


# ── de bout en bout : lab → MLflow → edge ───────────────────────────────────
def edge_app(tmp_path: Path, hmac_key: str = KEY) -> TestClient:
    from vigie_edge.main import create_app
    from vigie_edge.settings import EdgeSettings

    cfg = EdgeSettings(
        data_dir=tmp_path / "edge",
        bootstrap_token="vigie_admin_" + "x" * 20,
        background=False,
        static_dir=tmp_path,
        bundle_hmac_key=hmac_key,
    )
    return TestClient(create_app(cfg))


ADMIN = {"Authorization": "Bearer vigie_admin_" + "x" * 20}


def push(client: TestClient, payload: bytes, signature: str, mode: str = "active"):
    return client.post(
        "/api/v1/models/bundles",
        params={"mode": mode},
        headers={**ADMIN, "X-Vigie-Signature": signature},
        files={"archive": ("b.tar.gz", payload, "application/gzip")},
    )


def test_edge_installs_only_signed_valid_bundles(tier0, tmp_path: Path) -> None:
    payload = archive(tier0.bundle_dir)
    with edge_app(tmp_path) as client:
        assert push(client, payload, "0" * 64).status_code == 422  # mauvaise signature
        # Signée mais d'un autre schéma de features : refusée.
        other = tmp_path / "autre"
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
            tar.extractall(other, filter="data")
        manifest = json.loads((other / "manifest.json").read_text())
        manifest["schema_hash"] = "0" * 16
        (other / "manifest.json").write_text(json.dumps(manifest))
        wrong = archive(other)
        refused = push(client, wrong, sign(wrong, KEY))
        assert refused.status_code == 422 and "schéma" in refused.json()["title"]
        # Signée mais qui tente d'écrire hors de son dossier : refusée.
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo("../evade.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        evil = buffer.getvalue()
        assert "refusée" in push(client, evil, sign(evil, KEY)).json()["title"]
        assert not (tmp_path / "edge" / "evade.txt").exists()
        response = push(client, payload, sign(payload, KEY))
        assert response.status_code == 201 and response.json()["status"] == "active"
        assert push(client, payload, sign(payload, KEY)).status_code == 422  # déjà installé
        model = client.get("/api/v1/models/current", headers=ADMIN).json()
        assert model["version"] == tier0.version and model["tier"] == 0
        # Retour au modèle intégré, puis réactivation du bundle archivé.
        assert client.post("/api/v1/models/builtin", headers=ADMIN).status_code == 204
        assert (
            client.get("/api/v1/models/current", headers=ADMIN).json()["version"]
            == "builtin-habit-0"
        )
        client.post(f"/api/v1/models/bundles/{tier0.version}/activate", headers=ADMIN)
        assert client.get("/api/v1/mlops/status", headers=ADMIN).json()["builtin_active"] is False
    # Sans secret configuré, l'edge refuse tout bundle.
    with edge_app(tmp_path / "sans", hmac_key="") as client:
        assert "VIGIE_BUNDLE_HMAC_KEY" in push(client, payload, sign(payload, KEY)).json()["title"]


def test_shadow_bundle_scores_without_alerting(tier0, tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).parents[2] / "vigie_edge" / "tests"))
    from edge_fixtures import at, make_broker_db

    broker = tmp_path / "cache.db"
    make_broker_db(broker)
    payload = archive(tier0.bundle_dir)
    with edge_app(tmp_path) as client:
        rt = client.app.state.runtime  # type: ignore[attr-defined]
        src = client.post(
            "/api/v1/sources",
            headers=ADMIN,
            json={"name": "s", "config": {"type": "sqlite_file", "path": str(broker)}},
        ).json()
        door = None
        for series in client.get(f"/api/v1/sources/{src['id']}/discover", headers=ADMIN).json():
            if series["stale"]:
                continue
            s = client.post(
                "/api/v1/sensors",
                headers=ADMIN,
                json={
                    "source_id": src["id"],
                    "external_key": series["key"],
                    "name": series["suggested_name"],
                    "kind": series["suggested_kind"],
                    "invert": True,
                },
            ).json()
            client.post(f"/api/v1/sensors/{s['id']}/backfill", headers=ADMIN)
            if "porte" in series["key"]:
                door = s["id"]
        assert push(client, payload, sign(payload, KEY), mode="shadow").status_code == 201
        t = at(1, 3.0)
        rt.engine.ingest(door, t, "False", now=t)
        rt.engine.flush(t + 3)
        obs = (
            rt.sf()
            .query(__import__("vigie_edge.db.models", fromlist=["Observation"]).Observation)
            .all()
        )
        assert obs[-1].model_version == "builtin-habit-0"  # le modèle intégré décide toujours
        assert obs[-1].shadow_version == tier0.version and obs[-1].shadow_score is not None
        status = client.get("/api/v1/mlops/status", headers=ADMIN).json()
        assert (
            status["shadow"]["observations"] == 1 and status["shadow"]["version"] == tier0.version
        )
        # Un nouveau champion retire le challenger devenu caduc.
        other = tmp_path / "champion"
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
            tar.extractall(other, filter="data")
        manifest = json.loads((other / "manifest.json").read_text())
        manifest["version"] = "vigie-champion"
        (other / "manifest.json").write_text(json.dumps(manifest))
        champion = archive(other)
        assert push(client, champion, sign(champion, KEY), mode="active").status_code == 201
        assert rt.engine.shadow is None and rt.engine.bundle.version == "vigie-champion"


def test_full_pipeline_logs_to_mlflow_and_pushes(
    export: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vigie_lab.train as train_module
    from vigie_lab import pipeline, registry

    cfg = LabSettings(data_dir=tmp_path / "lab", bundle_hmac_key=KEY)

    class FakeEdge(EdgeClient):
        def __init__(self) -> None:
            self.cfg = cfg
            self.pushed: list[tuple[str, str]] = []
            self.reports: list[dict] = []

        def export(self) -> dict:
            return export

        def training_state(self) -> dict:
            return {"labels": 0, "requested_at": None, "sensors_changed_at": None}

        def push_bundle(self, archive: bytes, version: str, mode: str) -> dict:
            self.pushed.append((version, mode))
            return {}

        def post_report(self, report: dict) -> None:
            self.reports.append(report)

    original = train_module.TrainConfig
    monkeypatch.setattr(
        pipeline, "TrainConfig", lambda **kw: original(only=FAST, n_injected=90, **kw)
    )
    edge = FakeEdge()
    assert pipeline.should_train(cfg, {}, edge.training_state()) == "premier entraînement"
    report = pipeline.run_training(cfg, edge, "test")
    assert edge.pushed == [(report["version"], report["mode"])]
    assert report["mlflow"]["alias"] in ("champion", "challenger")
    # Le registre MLflow porte le bundle sous son alias, rechargeable tel quel.
    loaded = registry.load_alias(cfg, report["mlflow"]["alias"])
    assert loaded is not None and loaded.version == report["version"]
    # Juste après un entraînement, rien ne justifie d'en relancer un.
    assert pipeline.should_train(cfg, pipeline.load_state(cfg), edge.training_state()) is None
    asked = {"labels": 0, "requested_at": 9e12, "sensors_changed_at": None}
    assert (
        pipeline.should_train(cfg, pipeline.load_state(cfg), asked) == "demande depuis la page web"
    )
    drift = pipeline.run_drift(cfg, edge)
    assert drift["type"] == "drift" and "max_psi" in drift
