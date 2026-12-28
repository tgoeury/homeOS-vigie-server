"""Intégration homeOS : config.yml (installateur du portail) et profils homeOS."""

from __future__ import annotations

import asyncio
import logging
import runpy
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from edge_fixtures import AUTH, at
from fastapi.testclient import TestClient
from test_scenarios import setup_house
from vigie_edge import cli
from vigie_edge.app_settings import SynologySettings
from vigie_edge.chat.base import IncomingMessage
from vigie_edge.db.models import Alert, Label
from vigie_edge.homeos_config import ConfigError
from vigie_edge.profiles import ProfileResolver
from vigie_edge.services.runtime import Runtime
from vigie_edge.settings import CONFIG_SCHEMA, EdgeSettings, get_settings

SERVER = Path(__file__).resolve().parents[3]
EXAMPLE = SERVER / "config.example.yml"
# Fiche du catalogue, dans le dépôt du portail voisin (absente hors de l'arborescence homeOS).
FICHE = SERVER.parents[1] / "portal" / "app" / "catalog" / "vigie.yml"


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "config.yml"
    path.parent.mkdir()
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(path))
    for name in ("VIGIE_TZ", "VIGIE_AGENTS_URL", "VIGIE_LOG_LEVEL", "VIGIE_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    return path


# ── config.yml ──────────────────────────────────────────────────────────────
def test_yaml_config_source(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file.write_text(
        "tz: America/Montreal\nagents_url: http://192.168.1.50:8091\nlog_level: DEBUG\n"
    )
    cfg = EdgeSettings()
    assert cfg.tz == "America/Montreal"
    assert cfg.agents_url == "http://192.168.1.50:8091"
    assert cfg.log_level == "DEBUG"
    # L'environnement prime sur config.yml ; une variable vide ne l'efface pas.
    monkeypatch.setenv("VIGIE_TZ", "Europe/Paris")
    monkeypatch.setenv("VIGIE_AGENTS_URL", "")
    cfg = EdgeSettings()
    assert cfg.tz == "Europe/Paris"
    assert cfg.agents_url == "http://192.168.1.50:8091"
    # Les réglages de déploiement ne viennent pas de config.yml.
    assert "port" not in CONFIG_SCHEMA["properties"]


def test_starts_without_config(config_file: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="homeos_config"):
        cfg = EdgeSettings()
    assert cfg.tz == "Europe/Paris" and cfg.agents_url == ""
    assert any("absente" in r.getMessage() for r in caplog.records)


def test_bad_config_message(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file.write_text("tz: 3\nsecret_kee: abc\n")
    with pytest.raises(ConfigError) as caught:
        EdgeSettings()
    assert "tz : " in str(caught.value) and "secret_kee : clé inconnue" in str(caught.value)

    # Au démarrage : un message clair, pas de trace Python.
    get_settings.cache_clear()
    monkeypatch.setattr(sys, "argv", ["vigie-edge", "serve"])
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: pytest.fail("ne doit pas démarrer"))
    with pytest.raises(SystemExit) as exited:
        cli.main()
    get_settings.cache_clear()
    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "Configuration invalide" in err and "secret_kee : clé inconnue" in err
    assert "Traceback" not in err


def test_bad_env_value_message(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("VIGIE_PORT", "huit")
    get_settings.cache_clear()
    monkeypatch.setattr(sys, "argv", ["vigie-edge", "serve"])
    with pytest.raises(SystemExit):
        cli.main()
    get_settings.cache_clear()
    err = capsys.readouterr().err
    assert "port" in err and "Traceback" not in err


def test_config_example_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(EXAMPLE))
    cfg = EdgeSettings()
    assert cfg.tz == "Europe/Paris"
    keys = set(yaml.safe_load(EXAMPLE.read_text()))
    assert keys == set(CONFIG_SCHEMA["properties"])
    secrets = {k for k, v in CONFIG_SCHEMA["properties"].items() if v.get("x-homeos-secret")}
    assert secrets == {"secret_key", "bootstrap_token", "agents_token", "bundle_hmac_key"}
    for prop in CONFIG_SCHEMA["properties"].values():
        assert prop["title"] and prop["description"]


@pytest.mark.skipif(not FICHE.exists(), reason="dépôt du portail absent")
def test_catalog_entry_matches_the_service() -> None:
    fiche = yaml.safe_load(FICHE.read_text())
    assert fiche["config_schema"] == CONFIG_SCHEMA
    assert fiche["config_default"] == EXAMPLE.read_text()


def test_convert_env_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bascule : un vigie.env fictif devient un config.yml valide, commentaires compris."""
    tool = runpy.run_path(str(SERVER / "tools" / "convert_env.py"))
    old = tmp_path / "vigie.env"
    old.write_text(
        "# ancien fichier\nVIGIE_SECRET_KEY=cle-fictive\nVIGIE_TZ='America/Montreal'\n"
        "VIGIE_AGENTS_URL=\nVIGIE_PORT=8090\nVIGIE_PUBLIC_URL=http://x:8110\n"
    )
    new = tmp_path / "config" / "config.yml"
    assert tool["main"]([str(old), str(new)]) == 0
    text = new.read_text()
    assert "# Fuseau horaire du logement" in text and "cle-fictive" in text
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(new))
    monkeypatch.delenv("VIGIE_TZ", raising=False)
    monkeypatch.delenv("VIGIE_SECRET_KEY", raising=False)
    cfg = EdgeSettings()
    assert cfg.secret_key == "cle-fictive" and cfg.tz == "America/Montreal"
    assert cfg.agents_url == ""
    assert tool["main"]([str(old), str(new)]) == 1  # n'écrase jamais


# ── profils homeOS ──────────────────────────────────────────────────────────
PROFILES = {"tgoeury": {"id": "thomas", "pseudo": "Thomas", "synology_chat": "tgoeury"}}


@pytest.fixture
def synology(client: TestClient, runtime: Runtime) -> list[str]:
    """Webhook Synology actif ; les profils viennent d'un faux portail. Renvoie les appels."""
    calls: list[str] = []

    def lookup(name: str) -> dict[str, Any] | None:
        calls.append(name)
        return PROFILES.get(name)

    runtime.profiles = ProfileResolver(lookup=lookup, enabled=lambda: True)
    runtime.update_app_settings(
        runtime.app_settings.model_copy(
            update={"synology": SynologySettings(enabled=False, outgoing_tokens=["s3cret"])}
        )
    )
    return calls


def _say(client: TestClient, user: str, text: str) -> str:
    response = client.post(
        "/api/v1/chat/synology/webhook", data={"token": "s3cret", "username": user, "text": text}
    )
    assert response.status_code == 200
    return str(response.json()["text"])


def _ml_alert(client: TestClient, runtime: Runtime, broker_db: Path) -> None:
    ids = setup_house(client, runtime, broker_db)
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)  # porte ouverte à 3 h
    runtime.engine.flush(t + 3)


def test_synology_author_mapped_to_profile(
    client: TestClient, runtime: Runtime, broker_db: Path, synology: list[str]
) -> None:
    _ml_alert(client, runtime, broker_db)
    assert "classée anormale" in _say(client, "tgoeury", "anormal")
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["answered_by"] == "tgoeury" and alert["homeos_profile_id"] == "thomas"
    with runtime.sf() as session:
        label = session.query(Label).order_by(Label.id.desc()).first()
        assert label is not None and label.homeos_profile_id == "thomas"
    # Le profil est mis en cache : un second message n'interroge pas le portail.
    _say(client, "tgoeury", "/etat")
    assert synology == ["tgoeury"]


def test_unknown_author_no_profile(
    client: TestClient, runtime: Runtime, broker_db: Path, synology: list[str]
) -> None:
    _ml_alert(client, runtime, broker_db)
    assert "classée normale" in _say(client, "inconnu42", "normal")
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["answered_by"] == "inconnu42" and alert["homeos_profile_id"] is None


def test_telegram_and_generic_messages_have_no_profile(runtime: Runtime) -> None:
    calls: list[str] = []
    runtime.profiles = ProfileResolver(
        lookup=lambda n: calls.append(n) or PROFILES.get(n), enabled=lambda: True
    )
    message = IncomingMessage("telegram", "tgoeury", "/aide")
    assert asyncio.run(runtime.profile_of(message)) is None
    assert calls == []


def test_portal_down_leaves_chat_working(
    client: TestClient,
    runtime: Runtime,
    broker_db: Path,
    synology: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Le vrai SDK, contre un portail qui ne répond pas : aucune exception, pas de profil.
    monkeypatch.setenv("HOMEOS_PORTAL_URL", "http://127.0.0.1:9")
    runtime.profiles = ProfileResolver()
    _ml_alert(client, runtime, broker_db)
    assert "classée anormale" in _say(client, "tgoeury", "anormal")
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["homeos_profile_id"] is None


def test_resolver_disabled_without_portal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOMEOS_PORTAL_URL", raising=False)
    resolver = ProfileResolver(lookup=lambda n: pytest.fail("le portail n'est pas configuré"))
    assert resolver.synology("tgoeury") is None


def test_app_answer_carries_the_profile(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    _ml_alert(client, runtime, broker_db)
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    url = f"/api/v1/alerts/{alert['id']}/answer"
    bad = client.post(url, headers=AUTH, json={"value": "normal", "homeos_profile_id": "Pas Bon"})
    assert bad.status_code == 422
    answered = client.post(
        url, headers=AUTH, json={"value": "normal", "homeos_profile_id": "thomas"}
    ).json()
    assert answered["homeos_profile_id"] == "thomas"
    label = client.post(
        "/api/v1/labels",
        headers=AUTH,
        json={
            "observation_id": alert["observation_id"],
            "value": "abnormal",
            "source": "android",
            "homeos_profile_id": "zoe",
        },
    )
    assert label.status_code == 201 and label.json()["homeos_profile_id"] == "zoe"


def test_state_gives_the_portal_url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOMEOS_PORTAL_URL", raising=False)
    assert client.get("/api/v1/state", headers=AUTH).json()["homeos_portal_url"] is None
    monkeypatch.setenv("HOMEOS_PORTAL_URL", "http://192.168.1.19/")
    state = client.get("/api/v1/state", headers=AUTH).json()
    assert state["homeos_portal_url"] == "http://192.168.1.19"


def test_migration_keeps_existing_rows(tmp_path: Path) -> None:
    """Une base en révision 0006 (prod actuelle) passe en 0007 sans rien perdre."""
    from alembic import command
    from alembic.config import Config
    from vigie_edge.db.session import MIGRATIONS_DIR, make_engine, migrate

    engine = make_engine(tmp_path / "vigie.db")
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    with engine.begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "0006")
    with sqlite3.connect(tmp_path / "vigie.db") as raw:
        raw.execute(
            "INSERT INTO audit_log (ts, actor, action, detail) VALUES (1, 'web', 'essai', '{}')"
        )
    migrate(engine)
    with engine.connect() as connection:
        columns = {
            table: {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
            for table in ("alert", "label")
        }
    assert "homeos_profile_id" in columns["alert"] and "homeos_profile_id" in columns["label"]
    with engine.connect() as connection:
        kept = connection.exec_driver_sql("SELECT action FROM audit_log").scalar()
    assert kept == "essai"
    assert Alert.__table__.c.homeos_profile_id.nullable


def test_page_renders_when_portal_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Page web : balise du sélecteur de profil si le portail est configuré, même injoignable."""
    from vigie_edge.main import create_app

    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html><head></head><body>Vigie</body></html>")
    monkeypatch.setenv("HOMEOS_PORTAL_URL", "http://127.0.0.1:9")
    cfg = EdgeSettings(data_dir=tmp_path / "data", background=False, static_dir=tmp_path)
    with TestClient(create_app(cfg)) as web:
        page = web.get("/rules")
        assert page.status_code == 200 and "Vigie" in page.text
        assert "profile-picker.js" in page.text and 'data-service="vigie"' in page.text
        monkeypatch.delenv("HOMEOS_PORTAL_URL")
        assert "profile-picker.js" not in web.get("/").text
