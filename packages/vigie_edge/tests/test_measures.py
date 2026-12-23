"""Capteurs de mesure (lot 2) : import, règles, capteur silencieux, conversion en 0/1.

La sonde du réfrigérateur reproduit le comportement mesuré sur l'installation réelle : un
relevé toutes les 30 minutes environ, entre 4 et 6 °C, et des pics à plus de 10 °C quand la
porte reste ouverte quelques minutes.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from pathlib import Path

from edge_fixtures import AUTH, NOW, TOKEN, at
from fastapi.testclient import TestClient
from vigie_edge.db.models import Alert
from vigie_edge.main import create_app
from vigie_edge.services.runtime import Runtime, SourceStatus
from vigie_edge.settings import EdgeSettings

FRIDGE = "sensor_frigo_temperature"
LUX = "sensor_salon_illuminance"


def add_series(broker_db: Path) -> None:
    rows = []
    for d in (-2, -1):
        for half_hours in range(48):
            h = half_hours / 2
            value = 10.4 if (d, half_hours) == (-1, 38) else 4.0 + (half_hours % 5) * 0.5
            rows.append((FRIDGE, at(d, h), f"{value:.1f}"))
            rows.append((LUX, at(d, h), "180" if 8 <= h < 19 else "2"))
    conn = sqlite3.connect(broker_db)
    conn.executemany("INSERT INTO history (name, ts, value) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def make_source(client: TestClient, broker_db: Path) -> int:
    source = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "homeOS", "config": {"type": "sqlite_file", "path": str(broker_db)}},
    )
    return int(source.json()["id"])


def make_sensor(client: TestClient, source_id: int, **fields: object) -> dict:
    created = client.post("/api/v1/sensors", headers=AUTH, json={"source_id": source_id, **fields})
    assert created.status_code == 201, created.text
    sensor = created.json()
    backfill = client.post(f"/api/v1/sensors/{sensor['id']}/backfill", headers=AUTH)
    assert backfill.status_code == 200, backfill.text
    return sensor


def alerts(client: TestClient, reason: str) -> list[dict]:
    return [a for a in client.get("/api/v1/alerts", headers=AUTH).json() if a["reason"] == reason]


def test_fridge_probe_is_imported_and_watched_by_a_rule(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    add_series(broker_db)
    source_id = make_source(client, broker_db)
    fridge = make_sensor(
        client,
        source_id,
        external_key=FRIDGE,
        name="Réfrigérateur",
        room="Cuisine",
        value_type="numeric",
        unit="°C",
        description="Sonde dans le réfrigérateur ; au-dessus de 8 °C, la nourriture se gâte.",
    )
    sensor = next(
        s for s in client.get("/api/v1/sensors", headers=AUTH).json() if s["id"] == fridge["id"]
    )
    assert sensor["value_type"] == "numeric" and sensor["value"] is not None
    assert sensor["state"] is None and sensor["state_label"].endswith("°C")
    # Une mesure n'entre ni dans l'historique d'épisodes, ni dans l'export du lab.
    assert fridge["id"] not in runtime.engine.history.tracks
    export = client.get("/api/v1/export/dataset", headers=AUTH, params={"since": 0}).json()
    assert all(s["id"] != fridge["id"] for s in export["sensors"])

    # Une condition d'état sur une mesure est refusée, et l'inverse aussi.
    bad = {"when": {"op": "state", "sensor_ids": [fridge["id"]]}}
    assert (
        client.post(
            "/api/v1/rules", headers=AUTH, json={"name": "x", "definition": bad}
        ).status_code
        == 422
    )

    too_warm = {
        "op": "measure",
        "sensor_id": fridge["id"],
        "cmp": "above",
        "value": 8,
        "for_s": 1800,
    }
    rule = client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={"name": "Réfrigérateur trop chaud", "definition": {"when": too_warm}},
    )
    assert rule.status_code == 201
    assert rule.json()["description"] == (
        "dès que « Cuisine-Réfrigérateur » est au-dessus de 8 °C depuis plus de 30 min"
    )

    engine = runtime.engine
    # Relevés simulés, en direct. Porte ouverte : un pic bref, sans alerte.
    for hour, value in ((12.0, 5.0), (12.1, 10.6), (12.3, 5.2)):
        engine.ingest(fridge["id"], at(0, hour), str(value), now=at(0, hour))
    engine.tick(at(0, 12.35))
    assert alerts(client, "rule") == []
    # Panne : au-dessus de 8 °C depuis 13 h.
    for hour, value in ((13.0, 8.6), (13.25, 9.4)):
        engine.ingest(fridge["id"], at(0, hour), str(value), now=at(0, hour))
    engine.tick(at(0, 13.45))
    assert alerts(client, "rule") == []  # 27 minutes seulement
    engine.ingest(fridge["id"], at(0, 13.5), "10.1", now=at(0, 13.5))  # 30 minutes : alerte
    engine.tick(at(0, 13.55))
    [alert] = alerts(client, "rule")
    assert alert["severity"] == "threat" and alert["sensor_name"] == "Réfrigérateur"
    assert "Réfrigérateur - Cuisine : 10,1 °C depuis 30 min." in alert["message"]

    # La sonde se tait : au-delà de 3 h, alerte « capteur silencieux », une seule fois.
    engine.tick(at(0, 16.4))
    assert alerts(client, "silence") == []
    engine.tick(at(0, 16.6))
    engine.tick(at(0, 17.0))
    [silent] = alerts(client, "silence")
    assert "Réfrigérateur - Cuisine ne donne plus de nouvelles depuis 3 h" in silent["message"]
    assert silent["message"].endswith("Répondez « vu » pour en accuser réception.")
    # Une valeur périmée ne déclenche plus rien, même au-dessus du seuil.
    assert len(alerts(client, "rule")) == 1

    status = client.post("/api/v1/chat/messages", headers=AUTH, json={"text": "/etat"}).json()
    assert "• Réfrigérateur - Cuisine : 10,1 °C" in status["text"]


def test_manual_sensor_with_threshold_becomes_binary(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    """Paramétrage manuel : une luminosité au-dessus de 50 lx vaut « allumé »."""
    add_series(broker_db)
    source_id = make_source(client, broker_db)
    lamp = make_sensor(
        client,
        source_id,
        external_key=LUX,
        name="Salon éclairé",
        role="context",
        value_map={"threshold": 50, "above": True},
    )
    sensor = next(
        s for s in client.get("/api/v1/sensors", headers=AUTH).json() if s["id"] == lamp["id"]
    )
    assert sensor["value_type"] == "binary" and sensor["episode_count"] == 2  # un par jour
    assert sensor["value_map"]["threshold"] == 50
    engine = runtime.engine
    t = NOW + 60
    engine.ingest(lamp["id"], t, "0.5", now=t)  # lumière éteinte
    engine.flush(t + 3)
    assert engine.sensors[lamp["id"]].state == 0
    asyncio.run(runtime.deliver_pending())


def fridge_rows(start: float, end: float) -> list[tuple[str, float, str]]:
    """Un relevé de la sonde toutes les 30 minutes, de `start` à `end` inclus."""
    rows, ts = [], start
    while ts <= end:
        rows.append((FRIDGE, ts, "4.5"))
        ts += 1800
    return rows


def poll_once(runtime: Runtime, source_id: int) -> None:
    """Un cycle de la boucle de relevé d'une source : rattrapage série par série."""

    async def cycle() -> None:
        connector = runtime.build_connector(source_id)
        task = asyncio.create_task(runtime._poll(source_id, "homeOS", connector, SourceStatus()))
        while not runtime.engine.sensors or any(
            not rt.synced for rt in runtime.engine.sensors.values()
        ):
            await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await connector.close()

    asyncio.run(asyncio.wait_for(cycle(), timeout=30))


def watched_fridge(client: TestClient, broker_db: Path) -> int:
    """La sonde du réfrigérateur, importée et surveillée par une règle de menace."""
    source_id = make_source(client, broker_db)
    fridge = make_sensor(
        client,
        source_id,
        external_key=FRIDGE,
        name="Réfrigérateur",
        room="Cuisine",
        value_type="numeric",
        unit="°C",
    )
    too_warm = {"op": "measure", "sensor_id": fridge["id"], "cmp": "above", "value": 8}
    rule = client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={"name": "Réfrigérateur trop chaud", "definition": {"when": too_warm}},
    )
    assert rule.status_code == 201, rule.text
    return int(fridge["id"])


def test_silence_waits_for_the_catch_up_after_a_restart(tmp_path: Path, broker_db: Path) -> None:
    """Après un arrêt, la sonde paraît muette tant que son historique n'est pas rattrapé :
    pas d'alerte « capteur silencieux » avant ce rattrapage (incident du 2026-12-18)."""
    cfg = EdgeSettings(
        data_dir=tmp_path / "data", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    stopped_at = time.time() - 20 * 3600  # le service s'est arrêté il y a 20 h
    conn = sqlite3.connect(broker_db)
    conn.executemany(
        "INSERT INTO history (name, ts, value) VALUES (?, ?, ?)",
        fridge_rows(stopped_at - 12 * 3600, stopped_at),
    )
    conn.commit()
    with TestClient(create_app(cfg)) as client:
        fridge_id = watched_fridge(client, broker_db)

    # Pendant l'arrêt, la sonde a continué de relever : le data_broker a tout gardé.
    conn.executemany(
        "INSERT INTO history (name, ts, value) VALUES (?, ?, ?)",
        fridge_rows(stopped_at + 1800, time.time() - 60),
    )
    conn.commit()
    conn.close()

    with TestClient(create_app(cfg)) as client:
        runtime: Runtime = client.app.state.runtime  # type: ignore[attr-defined]
        engine = runtime.engine
        engine.tick(time.time())  # redémarrage : historique pas encore relu
        assert alerts(client, "silence") == []
        poll_once(runtime, engine.sensors[fridge_id].source_id)
        assert engine.sensors[fridge_id].last_seen > time.time() - 3600
        engine.tick(time.time() + 60)
        assert alerts(client, "silence") == []

        # Rattrapée, une sonde vraiment muette est signalée…
        engine.tick(time.time() + 4 * 3600)
        assert len(alerts(client, "silence")) == 1


def test_silence_is_reported_when_the_catch_up_never_comes(tmp_path: Path, broker_db: Path) -> None:
    """Une source d'historique en panne ne doit pas masquer le silence indéfiniment."""
    cfg = EdgeSettings(
        data_dir=tmp_path / "data", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    stopped_at = time.time() - 20 * 3600
    conn = sqlite3.connect(broker_db)
    conn.executemany(
        "INSERT INTO history (name, ts, value) VALUES (?, ?, ?)",
        fridge_rows(stopped_at - 12 * 3600, stopped_at),
    )
    conn.commit()
    conn.close()
    with TestClient(create_app(cfg)) as client:
        watched_fridge(client, broker_db)
    with TestClient(create_app(cfg)) as client:
        engine = client.app.state.runtime.engine  # type: ignore[attr-defined]
        engine.tick(time.time() + 2 * 3600)
        assert alerts(client, "silence") == []
        engine.tick(time.time() + 3 * 3600 + 60)  # délai de silence écoulé depuis le démarrage
        assert len(alerts(client, "silence")) == 1


def test_silence_alert_is_resolved_when_the_probe_speaks_again(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    fridge_id = watched_fridge(client, broker_db)
    engine = runtime.engine
    engine.ingest(fridge_id, at(0, 9.0), "4.5", now=at(0, 9.0))
    engine.tick(at(0, 12.5))
    [silent] = alerts(client, "silence")
    assert silent["resolved_at"] is None
    with runtime.sf() as session:  # remise faite : l'alerte attend une réponse
        row = session.get(Alert, silent["id"])
        assert row is not None
        row.status, row.sent_at = "sent", at(0, 12.5)
        session.commit()

    engine.ingest(fridge_id, at(0, 12.6), "4.6", now=at(0, 12.6))  # la sonde reparle
    [silent] = alerts(client, "silence")
    assert silent["resolved_at"] == at(0, 12.6)
    engine.tick(at(0, 13.0))  # plus de rappel pour un silence terminé
    [silent] = alerts(client, "silence")
    assert silent["status"] == "sent"
