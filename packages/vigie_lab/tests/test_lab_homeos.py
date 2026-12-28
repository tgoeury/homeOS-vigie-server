"""Vigie Lab comme service homeOS : config.yml, demandes relevées au démarrage, fiche, reprise."""

from __future__ import annotations

import json
import runpy
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml
from vigie_lab import cli, flows, pipeline
from vigie_lab.config import CONFIG_SCHEMA, LabSettings, get_settings
from vigie_lab.homeos_config import ConfigError

SERVER = Path(__file__).resolve().parents[3]
PORTAL = SERVER.parents[1] / "portal"
FICHE = PORTAL / "app" / "catalog" / "vigie_lab.yml"
EXAMPLE = SERVER / "deploy" / "lab" / "config.example.yml"
NOW = 1_800_000_000.0


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.yml"
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(path))
    monkeypatch.chdir(tmp_path)  # pas de .env du dépôt
    for name in ("EDGE_URL", "EDGE_TOKEN", "BUNDLE_HMAC_KEY"):
        monkeypatch.delenv(f"VIGIE_LAB_{name}", raising=False)
    return path


# ── configuration ───────────────────────────────────────────────────────────
def test_starts_without_config(config_file: Path) -> None:
    cfg = LabSettings()
    assert cfg.edge_url == "http://127.0.0.1:8090" and cfg.new_labels_trigger == 10


def test_config_file_then_environment(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file.write_text("edge_url: http://10.0.0.5:8110\nmax_age_days: 3\n")
    assert LabSettings().edge_url == "http://10.0.0.5:8110" and LabSettings().max_age_days == 3
    monkeypatch.setenv("VIGIE_LAB_EDGE_URL", "http://10.0.0.6:8110")
    assert LabSettings().edge_url == "http://10.0.0.6:8110"


def test_bad_config_message(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file.write_text("edge_urll: x\n")
    with pytest.raises(ConfigError, match="edge_urll : clé inconnue"):
        LabSettings()
    for text, message in (("edge_urll: x\n", "clé inconnue"), ('edge_url: ""\n', "edge_url : ")):
        config_file.write_text(text)
        get_settings.cache_clear()
        monkeypatch.setattr(sys, "argv", ["vigie-lab", "serve"])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        get_settings.cache_clear()
        err = capsys.readouterr().err
        assert exited.value.code == 2 and message in err and "Traceback" not in err


def test_example_matches_schema(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(EXAMPLE))
    LabSettings()
    props = CONFIG_SCHEMA["properties"]
    assert set(yaml.safe_load(EXAMPLE.read_text())) == set(props)
    assert {k for k, v in props.items() if v.get("x-homeos-secret")} == {
        "edge_token",
        "bundle_hmac_key",
    }
    assert all(p["title"] and p["description"] for p in props.values())


@pytest.mark.skipif(not PORTAL.exists(), reason="dépôt du portail absent")
def test_sdk_copies_and_catalog_entry() -> None:
    for name in ("homeos_config.py", "homeos_announce.py"):
        copy = SERVER / "packages" / "vigie_lab" / "src" / "vigie_lab" / name
        assert copy.read_bytes() == (PORTAL / "sdk" / name).read_bytes()
    fiche = yaml.safe_load(FICHE.read_text())
    assert fiche["config_schema"] == CONFIG_SCHEMA
    assert fiche["config_default"] == EXAMPLE.read_text()


# ── demandes relevées au démarrage ──────────────────────────────────────────
def test_drift_due(tmp_path: Path) -> None:
    cfg = LabSettings(data_dir=tmp_path)
    assert not pipeline.drift_due(cfg, {}, NOW)  # aucun entraînement : pas de référence
    known = {"champion_version": "v1"}
    assert pipeline.drift_due(cfg, known, NOW)
    assert not pipeline.drift_due(cfg, {**known, "last_drift_at": NOW - 23 * 3600}, NOW)
    assert pipeline.drift_due(cfg, {**known, "last_drift_at": NOW - 24 * 3600}, NOW)


@pytest.fixture
def calls(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    done: list[str] = []
    monkeypatch.setattr(flows, "get_settings", lambda: LabSettings(data_dir=config_file.parent))
    monkeypatch.setattr(flows, "drift_flow", lambda: done.append("drift"))
    monkeypatch.setattr(flows, "retrain_check_flow", lambda: done.append("check"))
    return done


def test_catch_up_checks_requests_at_once(calls: list[str], config_file: Path) -> None:
    flows.catch_up()
    assert calls == ["check"]
    calls.clear()
    (config_file.parent / "state.json").write_text('{"champion_version": "v1"}')
    flows.catch_up()
    assert calls == ["drift", "check"]  # la dérive d'abord : elle peut justifier un entraînement


def test_catch_up_never_raises(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise ConnectionError("Vigie injoignable")

    monkeypatch.setattr(flows, "retrain_check_flow", boom)
    monkeypatch.setattr(flows.pipeline, "drift_due", lambda *a: True)
    monkeypatch.setattr(flows, "drift_flow", boom)
    flows.catch_up()


def test_state_survives_a_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LabSettings(data_dir=tmp_path)
    pipeline.save_state(cfg, last_version="v1")

    def cut(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline.os, "replace", cut)
    with pytest.raises(KeyboardInterrupt):
        pipeline.save_state(cfg, last_version="v2")
    assert pipeline.load_state(cfg) == {"last_version": "v1"}


def test_announce_only_inside_homeos(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(flows, "announce", lambda sid, *a, **k: seen.append(sid))
    monkeypatch.delenv("HOMEOS_MQTT_HOST", raising=False)
    flows.announce_lab()
    assert seen == []
    monkeypatch.setenv("HOMEOS_MQTT_HOST", "10.0.0.2")
    flows.announce_lab()
    assert seen == ["vigie_lab"]


# ── reprise de l'historique ─────────────────────────────────────────────────
def fake_lab(root: Path) -> Path:
    src = root / "lab_data"
    (src / "mlartifacts" / "1" / "m").mkdir(parents=True)
    (src / "work").mkdir()
    (src / "work" / "gros").write_text("x")
    (src / "state.json").write_text('{"champion_version": "v1"}')
    (src / "mlartifacts" / "1" / "m" / "MLmodel").write_text(
        "artifact_path: file:///vieux/lab_data/mlartifacts/1/m\nuri: /neuf/lab_data/mlartifacts/1\n"
    )
    (src / "mlartifacts" / "1" / "m" / "poids.onnx").write_bytes(b"\xff\x00/vieux/mlartifacts")
    con = sqlite3.connect(src / "mlflow.db")
    con.execute("CREATE TABLE runs (id INTEGER, artifact_uri TEXT, name TEXT)")
    con.executemany(
        "INSERT INTO runs VALUES (?, ?, ?)",
        [
            (1, "file:///vieux/lab_data/mlartifacts/1/a", "un"),
            (2, "/neuf/lab_data/mlartifacts/1/b", "deux"),
            (3, "mlflow-artifacts:/1/c", "trois"),
        ],
    )
    con.commit()
    con.close()
    return src


def relocate(*args: str) -> int:
    tool = runpy.run_path(str(SERVER / "tools" / "relocate_lab_data.py"))
    return int(tool["main"](list(args)))


def test_relocate_rewrites_every_old_prefix(tmp_path: Path) -> None:
    src, out = fake_lab(tmp_path), tmp_path / "copie"
    before = {p: p.read_bytes() for p in src.rglob("*") if p.is_file()}
    assert relocate(str(src), str(out)) == 0
    con = sqlite3.connect(out / "mlflow-server.db")
    assert [r[0] for r in con.execute("SELECT artifact_uri FROM runs ORDER BY id")] == [
        "file:///lab/mlartifacts/1/a",
        "/lab/mlartifacts/1/b",
        "mlflow-artifacts:/1/c",
    ]
    con.close()
    model = (out / "mlartifacts/1/m/MLmodel").read_text()
    assert model == "artifact_path: file:///lab/mlartifacts/1/m\nuri: /lab/mlartifacts/1\n"
    assert (out / "mlartifacts/1/m/poids.onnx").read_bytes() == b"\xff\x00/vieux/mlartifacts"
    assert json.loads((out / "state.json").read_text()) == {"champion_version": "v1"}
    assert not (out / "work").exists() and not (out / "mlflow.db").exists()
    assert {p: p.read_bytes() for p in src.rglob("*") if p.is_file()} == before


def test_relocate_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src, out = fake_lab(tmp_path), tmp_path / "copie"
    out.mkdir()
    (out / "x").write_text("à moi")
    assert relocate(str(src), str(out)) == 1 and "n'est pas vide" in capsys.readouterr().err
    assert relocate(str(tmp_path / "rien"), str(tmp_path / "b")) == 1
    assert relocate(str(src), str(src / "dedans")) == 1


def test_relocate_for_a_moved_repository(tmp_path: Path) -> None:
    src, out = fake_lab(tmp_path), tmp_path / "copie"
    assert relocate(str(src), str(out), "--root", "/neuf/lab_data", "--db", "mlflow.db") == 0
    assert (out / "mlflow.db").exists() and not (out / "mlflow-server.db").exists()


def test_damaged_state_never_stops_the_lab(calls: list[str], config_file: Path) -> None:
    (config_file.parent / "state.json").write_text('{"champion_ver')
    flows.catch_up()
    assert calls == ["check"]


def test_no_training_without_signing_key(tmp_path: Path) -> None:
    cfg = LabSettings(data_dir=tmp_path, bundle_hmac_key="")
    with pytest.raises(RuntimeError, match="bundle_hmac_key"):
        pipeline.run_training(cfg, None, "test")  # type: ignore[arg-type]
