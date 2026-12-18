"""Scénarios de bout en bout : source → capteurs → décision → alerte → réponse → label."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from edge_fixtures import AUTH, NOW, at
from fastapi.testclient import TestClient
from vigie_edge.app_settings import SynologySettings
from vigie_edge.chat.base import IncomingMessage
from vigie_edge.services.runtime import Runtime


def setup_house(client: TestClient, runtime: Runtime, broker_db: Path) -> dict[str, int]:
    """Parcours de l'assistant : source, découverte, capteurs, import de l'historique."""
    source = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "homeOS", "config": {"type": "sqlite_file", "path": str(broker_db)}},
    ).json()
    found = client.get(f"/api/v1/sources/{source['id']}/discover", headers=AUTH).json()
    ids: dict[str, int] = {}
    for series in found:
        if series["stale"]:
            continue
        sensor = client.post(
            "/api/v1/sensors",
            headers=AUTH,
            json={
                "source_id": source["id"],
                "external_key": series["key"],
                "name": series["suggested_name"],
                "kind": series["suggested_kind"],
                "invert": series["suggested_invert"],
            },
        ).json()
        ids[series["key"]] = sensor["id"]
        client.post(f"/api/v1/sensors/{sensor['id']}/backfill", headers=AUTH)
    runtime.engine.refit(NOW)
    return {
        "window": ids["window_chambre-fenetre_contact"],
        "door": ids["window_entree-porte_contact"],
    }


def test_requires_a_token(client: TestClient) -> None:
    assert client.get("/api/v1/state").status_code == 401
    bad = client.get("/api/v1/state", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401 and bad.headers["content-type"] == "application/problem+json"
    assert client.get("/health").json()["status"] == "ok"


def test_discovery_suggests_and_flags_stale(client: TestClient, broker_db: Path) -> None:
    source = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "homeOS", "config": {"type": "sqlite_file", "path": str(broker_db)}},
    ).json()
    assert client.post(f"/api/v1/sources/{source['id']}/test", headers=AUTH).json()["ok"]
    found = {
        s["key"]: s
        for s in client.get(f"/api/v1/sources/{source['id']}/discover", headers=AUTH).json()
    }
    assert "weather_snapshot" not in found  # non binaire
    door = found["window_entree-porte_contact"]
    assert door["suggested_kind"] == "door_exterior" and door["suggested_invert"] is True
    assert door["current_state"] == 0 and door["has_history"] and door["device_hint"] == "OPN2"
    assert found["window_vieux-capteur_contact"]["stale"] is True
    series = client.get(
        f"/api/v1/sources/{source['id']}/series?prefix=weather", headers=AUTH
    ).json()
    assert series == ["weather_sky", "weather_temperature"]


def test_backfill_builds_clean_history(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    ids = setup_house(client, runtime, broker_db)
    sensors = {s["id"]: s for s in client.get("/api/v1/sensors", headers=AUTH).json()}
    # 30 jours : 1 aération et 2 passages de porte par jour. Rebonds et battements écartés.
    assert sensors[ids["window"]]["episode_count"] == 30
    assert sensors[ids["door"]]["episode_count"] == 60
    assert sensors[ids["door"]]["state"] == 0
    # L'historique importé ne crée ni observation ni alerte.
    assert client.get("/api/v1/alerts", headers=AUTH).json() == []
    model = client.get("/api/v1/models/current", headers=AUTH).json()
    assert model["n_episodes"] == 90 and model["tier"] == 0 and model["span_days"] > 29
    heatmap = client.get(f"/api/v1/models/habits/{ids['window']}", headers=AUTH).json()["heatmap"]
    assert heatmap[0][8] > 0.3 and heatmap[0][3] < 0.02


def test_ml_alert_then_label_from_triage(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = setup_house(client, runtime, broker_db)
    engine = runtime.engine
    # Porte ouverte à 3 h du matin : jamais vu.
    t = at(1, 3.0)
    # L'envoi horodate l'alerte : l'horloge du service suit celle du scénario.
    monkeypatch.setattr("vigie_edge.services.runtime.time.time", lambda: t + 5)
    engine.ingest(ids["door"], t, "False", now=t)
    engine.flush(t + 2.5)
    alerts = client.get("/api/v1/alerts", headers=AUTH).json()
    assert len(alerts) == 1 and alerts[0]["reason"] == "ml" and alerts[0]["status"] == "pending"
    assert "presque jamais actionné sur ce créneau" in alerts[0]["message"]

    # Sans canal de chat, l'alerte suit quand même son cycle.
    asyncio.run(runtime.deliver_pending())
    engine.tick(t + 700)  # relance due : elle aussi « envoyée » dans le vide, faute de canal
    asyncio.run(runtime.deliver_pending())
    engine.tick(t + 4000)
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["status"] == "unanswered" and alert["delivery"] == "skipped"

    # Sans réponse : elle remonte en tête de la file de classification, avec la pièce du capteur.
    client.patch(f"/api/v1/sensors/{ids['door']}", headers=AUTH, json={"room": "Entrée"})
    queue = client.get("/api/v1/triage/next", headers=AUTH).json()
    assert queue[0]["sampling_reason"] == "alert" and queue[0]["alert_id"] == alert["id"]
    assert queue[0]["sensor_room"] == "Entrée"
    label = client.post(
        "/api/v1/labels",
        headers=AUTH,
        json={"observation_id": queue[0]["id"], "value": "abnormal", "sampling_reason": "alert"},
    )
    assert label.status_code == 201
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["status"] == "answered" and alert["label"] == "abnormal"
    model = client.get("/api/v1/models/current", headers=AUTH).json()
    assert model["labels_abnormal"] == 1 and model["alert_precision"] == 1.0


def test_routine_does_not_alert_but_window_left_open_does(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    ids = setup_house(client, runtime, broker_db)
    engine = runtime.engine
    # Aération habituelle de 8 h : rien.
    t = at(1, 8.0)
    engine.ingest(ids["window"], t, "False", now=t)
    engine.flush(t + 3)
    engine.tick(t + 600)
    assert client.get("/api/v1/alerts", headers=AUTH).json() == []
    # Mais elle reste ouverte : une seule alerte, pas une par tick.
    for minutes in range(15, 16 * 60, 10):
        engine.tick(t + minutes * 60)
    alerts = client.get("/api/v1/alerts", headers=AUTH).json()
    assert [a["reason"] for a in alerts] == ["ml"]
    assert "durée habituelle 30 min" in alerts[0]["message"]
    # La fermeture marque l'alerte comme résolue.
    t_close = t + 17 * 3600
    engine.ingest(ids["window"], t_close, "True", now=t_close)
    engine.flush(t_close + 3)
    assert client.get("/api/v1/alerts", headers=AUTH).json()[0]["resolved_at"] == t_close


def test_override_alerts_immediately_and_wins_over_ml(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = setup_house(client, runtime, broker_db)
    # L'horloge du service suit celle du scénario : l'expiration d'un mode en dépend.
    clock = [at(1, 7.4)]
    monkeypatch.setattr("vigie_edge.services.runtime.time.time", lambda: clock[0])
    mode = client.post("/api/v1/modes", headers=AUTH, json={"name": "Absent"}).json()
    client.post(f"/api/v1/modes/{mode['id']}/activate", headers=AUTH, json={})
    # Passage de porte de 7 h 30, parfaitement habituel : le mode Absent alerte quand même,
    # et sans attendre le debounce.
    t = at(1, 7.5)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    alerts = client.get("/api/v1/alerts", headers=AUTH).json()
    assert len(alerts) == 1 and alerts[0]["reason"] == "override"
    assert "Mode Absent actif" in alerts[0]["message"]
    # Le rebond puis la confirmation ne dupliquent pas l'alerte ; l'observation y est rattachée.
    runtime.engine.ingest(ids["door"], t + 0.3, "True", now=t + 0.3)
    runtime.engine.ingest(ids["door"], t + 0.6, "False", now=t + 0.6)
    runtime.engine.flush(t + 3)
    alerts = client.get("/api/v1/alerts", headers=AUTH).json()
    assert len(alerts) == 1 and alerts[0]["observation_id"] is not None
    # Périmètre restreint à la fenêtre : la porte n'alerte plus.
    client.put(
        f"/api/v1/modes/{mode['id']}",
        headers=AUTH,
        json={"name": "Absent", "scope_all": False, "sensor_ids": [ids["window"]]},
    )
    t2 = at(1, 18.0)
    clock[0] = t2 - 60
    client.post(f"/api/v1/modes/{mode['id']}/activate", headers=AUTH, json={"duration_s": 3600})
    runtime.engine.ingest(ids["door"], t + 30, "True", now=t + 30)
    runtime.engine.flush(t + 40)
    runtime.engine.ingest(ids["door"], t2, "False", now=t2)
    runtime.engine.flush(t2 + 3)
    assert len(client.get("/api/v1/alerts", headers=AUTH).json()) == 1
    # Expiration automatique.
    runtime.engine.tick(t2 + 3 * 3600 + 86400)
    assert client.get("/api/v1/modes", headers=AUTH).json()[0]["active"] is False


def test_rule_still_open_at_2230(client: TestClient, runtime: Runtime, broker_db: Path) -> None:
    ids = setup_house(client, runtime, broker_db)
    created = client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={
            "name": "Chambre encore ouverte",
            "definition": {"type": "state_at_time", "at": "22:30", "sensor_ids": [ids["window"]]},
        },
    )
    assert created.status_code == 201
    assert created.json()["description"].startswith("à 22:30")
    bad = client.post(
        "/api/v1/rules", headers=AUTH, json={"name": "x", "definition": {"type": "state_at_time"}}
    )
    assert bad.status_code == 422

    engine = runtime.engine
    t = at(1, 22.0)
    engine.ingest(ids["window"], t, "False", now=t)
    engine.flush(t + 3)
    engine.tick(at(1, 22.4))
    rule_alerts = lambda: [  # noqa: E731
        a for a in client.get("/api/v1/alerts", headers=AUTH).json() if a["reason"] == "rule"
    ]
    assert rule_alerts() == []
    engine.tick(at(1, 22.51))
    engine.tick(at(1, 22.6))
    fired = rule_alerts()
    assert len(fired) == 1 and "Règle « Chambre encore ouverte »" in fired[0]["message"]
    assert "ouverte depuis 30 min" in fired[0]["message"]
    assert fired[0]["severity"] == "threat" and "« vu »" in fired[0]["message"]
    # Enregistrée en v1, relue en v2.
    assert client.get("/api/v1/rules", headers=AUTH).json()[0]["definition"]["version"] == 2


def test_composite_rules_reminders_and_seen(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    ids = setup_house(client, runtime, broker_db)
    window_closed = {"op": "state", "sensor_ids": [ids["window"]], "state": 0, "quantifier": "all"}
    reminder = client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={
            "name": "Aérer la chambre",
            "definition": {"when": window_closed, "at": "21:00", "severity": "reminder"},
        },
    )
    assert reminder.status_code == 201
    assert reminder.json()["description"] == "à 21:00, si « Chambre fenêtre » est fermé"
    # Porte ouverte alors que la fenêtre ne l'est pas : (porte) ET NON (fenêtre ouverte).
    threat = {
        "op": "all",
        "items": [
            {"op": "state", "sensor_ids": [ids["door"]]},
            {"op": "not", "item": {"op": "state", "sensor_ids": [ids["window"]]}},
        ],
    }
    created = client.post(
        "/api/v1/rules", headers=AUTH, json={"name": "Porte seule", "definition": {"when": threat}}
    )
    assert created.status_code == 201
    unknown = {"when": {"op": "state", "sensor_ids": [999]}}
    assert (
        client.post(
            "/api/v1/rules", headers=AUTH, json={"name": "x", "definition": unknown}
        ).status_code
        == 422
    )

    engine = runtime.engine
    rule_alerts = lambda: [  # noqa: E731
        a for a in client.get("/api/v1/alerts", headers=AUTH).json() if a["reason"] == "rule"
    ]
    t = at(1, 20.0)
    engine.ingest(ids["window"], t, "True", now=t)  # contact fermé
    engine.flush(t + 3)
    engine.tick(at(1, 20.9))
    engine.tick(at(1, 21.02))
    [notice] = rule_alerts()
    assert notice["severity"] == "reminder" and notice["status"] == "notified"
    assert notice["message"].startswith(f"[#{notice['id']}] Rappel : Aérer la chambre.")
    assert "vu" not in notice["message"]

    t = at(1, 21.5)
    engine.ingest(ids["door"], t, "False", now=t)  # porte ouverte
    engine.flush(t + 3)
    engine.tick(at(1, 21.52))
    alert = next(a for a in rule_alerts() if a["detail"] == "Porte seule")
    assert alert["severity"] == "threat" and alert["sensor_name"] == "Entrée porte"
    # Sans canal de chat, l'alerte suit quand même son cycle ; puis elle est relancée.
    asyncio.run(runtime.deliver_pending())
    sent_at = next(a for a in rule_alerts() if a["id"] == alert["id"])["sent_at"]
    engine.tick(sent_at + 700)
    assert next(a for a in rule_alerts() if a["id"] == alert["id"])["status"] == "reminded"
    # Un rappel n'est jamais relancé.
    assert next(a for a in rule_alerts() if a["id"] == notice["id"])["status"] == "notified"

    reply = client.post("/api/v1/chat/messages", headers=AUTH, json={"text": "vu"}).json()
    assert f"alerte n° {alert['id']} vue" in reply["text"]
    assert next(a for a in rule_alerts() if a["id"] == alert["id"])["status"] == "answered"
    listing = client.post("/api/v1/chat/messages", headers=AUTH, json={"text": "/regles"}).json()
    assert (
        "Aérer la chambre (rappel)" in listing["text"] and "Porte seule (menace)" in listing["text"]
    )


def test_chat_commands_and_replies(client: TestClient, runtime: Runtime, broker_db: Path) -> None:
    ids = setup_house(client, runtime, broker_db)
    runtime.update_app_settings(
        runtime.app_settings.model_copy(
            update={"synology": SynologySettings(enabled=False, outgoing_tokens=["s3cret"])}
        )
    )
    url = "/api/v1/chat/synology/webhook"
    assert client.post(url, data={"token": "faux", "text": "/etat"}).status_code == 403

    def say(text: str) -> str:
        response = client.post(url, data={"token": "s3cret", "username": "thomas", "text": text})
        assert response.status_code == 200
        return str(response.json()["text"])

    assert "Tout est fermé" in say("/ouverts")
    assert "Mode Absent activé" in say("/mode absent on")
    assert client.get("/api/v1/modes", headers=AUTH).json()[0]["active"] is True
    assert "désactivé" in say("/mode absent off")
    assert "Aucune alerte en attente" in say("normal")
    assert "Je n'ai pas compris" in say("quel temps fait-il ?")

    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    assert "Entrée porte : ouverte" in say("/ouverts")
    reply = say("Anormal")
    assert "classée anormale" in reply and "thomas" in reply
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["status"] == "answered" and alert["label"] == "abnormal"
    assert alert["answered_by"] == "thomas"

    generic = client.post("/api/v1/chat/messages", headers=AUTH, json={"text": "/aide"})
    assert "Commandes" in generic.json()["text"]


def test_alert_is_sent_to_the_chat_channel(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = setup_house(client, runtime, broker_db)
    sent: list[str] = []

    class FakeChat:
        name = "synology"
        down = True

        async def send(self, text: str) -> None:
            if self.down:
                raise RuntimeError("NAS éteint")
            sent.append(text)

    fake = FakeChat()
    monkeypatch.setattr(runtime, "chat", lambda: fake)
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    # NAS éteint : l'envoi échoue, l'alerte reste à envoyer et sera retentée.
    assert asyncio.run(runtime.deliver_pending()) == 0
    assert client.get("/api/v1/alerts", headers=AUTH).json()[0]["delivery"] == "pending"
    fake.down = False
    runtime._send_after.clear()  # sans attendre le délai de nouvelle tentative
    assert asyncio.run(runtime.deliver_pending()) == 1
    assert sent[0].startswith("[#1] Entrée porte : ouverte.") and sent[0].endswith(
        "Normal ou anormal ?"
    )
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert alert["status"] == "sent" and alert["delivery"] == "done"
    # Relance après le délai, une seule fois.
    runtime.engine.tick(alert["sent_at"] + 700)
    asyncio.run(runtime.deliver_pending())
    asyncio.run(runtime.deliver_pending())
    assert len(sent) == 2 and sent[1].startswith("Relance — ")


def test_settings_mask_secrets_and_keep_them(client: TestClient) -> None:
    settings = client.get("/api/v1/settings", headers=AUTH).json()
    settings["synology"].update(
        enabled=True, incoming_url="https://nas/x?token=abc", outgoing_tokens=["t1"]
    )
    settings["alerts"]["budget_per_day"] = 5
    saved = client.put("/api/v1/settings", headers=AUTH, json=settings).json()
    assert saved["synology"]["incoming_url"] == "********"
    assert saved["synology"]["outgoing_tokens"] == ["********"]
    # Renvoyer les valeurs masquées ne doit pas écraser les secrets enregistrés.
    saved["location"]["latitude"] = 45.5
    client.put("/api/v1/settings", headers=AUTH, json=saved)
    runtime: Runtime = client.app.state.runtime  # type: ignore[attr-defined]
    assert runtime.app_settings.synology.incoming_url == "https://nas/x?token=abc"
    assert runtime.app_settings.synology.outgoing_tokens == ["t1"]
    assert (
        client.put(
            "/api/v1/settings", headers=AUTH, json={**saved, "alerts": {"budget_per_day": 9}}
        ).status_code
        == 422
    )


def test_label_replay_is_idempotent(client: TestClient, runtime: Runtime, broker_db: Path) -> None:
    """L'application mobile rejoue sa file hors ligne : le même envoi ne compte qu'une fois."""
    ids = setup_house(client, runtime, broker_db)
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    obs = client.get("/api/v1/observations", headers=AUTH).json()[0]
    body = {
        "observation_id": obs["id"],
        "value": "normal",
        "source": "android",
        "client_id": "a1b2c3d4-0001",
    }
    first = client.post("/api/v1/labels", headers=AUTH, json=body).json()
    again = client.post("/api/v1/labels", headers=AUTH, json=body).json()
    assert first["id"] == again["id"] and first["source"] == "android"
    assert client.get("/api/v1/models/current", headers=AUTH).json()["labels_normal"] == 1


def test_tokens_scopes(client: TestClient) -> None:
    created = client.post(
        "/api/v1/tokens", headers=AUTH, json={"name": "téléphone", "scopes": ["app"]}
    ).json()
    phone = {"Authorization": f"Bearer {created['token']}"}
    assert client.get("/api/v1/state", headers=phone).status_code == 200
    assert client.get("/api/v1/settings", headers=phone).status_code == 403
    assert client.get("/api/v1/export/dataset", headers=phone).status_code == 403
    client.delete(f"/api/v1/tokens/{created['id']}", headers=AUTH)
    assert client.get("/api/v1/state", headers=phone).status_code == 401


def test_state_survives_a_restart(tmp_path: Path, broker_db: Path) -> None:
    from edge_fixtures import TOKEN
    from vigie_edge.main import create_app
    from vigie_edge.settings import EdgeSettings

    cfg = EdgeSettings(
        data_dir=tmp_path / "d", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    with TestClient(create_app(cfg)) as first:
        rt: Runtime = first.app.state.runtime  # type: ignore[attr-defined]
        ids = setup_house(first, rt, broker_db)
        t = at(1, 9.0)
        rt.engine.ingest(ids["window"], t, "False", now=t)
        rt.engine.flush(t + 3)
    with TestClient(create_app(cfg)) as second:
        rt2: Runtime = second.app.state.runtime  # type: ignore[attr-defined]
        sensor = rt2.engine.sensors[ids["window"]]
        assert sensor.state == 1 and sensor.episode_id is not None
        assert rt2.engine.model.n_episodes == 91
        # La fermeture après redémarrage clôt bien l'épisode ouvert avant.
        rt2.engine.ingest(ids["window"], t + 600, "True", now=t + 600)
        rt2.engine.flush(t + 610)
        assert rt2.engine.sensors[ids["window"]].state == 0


def test_handle_chat_without_agents_falls_back(runtime: Runtime) -> None:
    reply = asyncio.run(runtime.handle_chat(IncomingMessage("generic", "u", "raconte-moi")))
    assert "Je n'ai pas compris" in reply and "/etat" in reply


def test_no_tick_or_rule_on_a_sensor_being_imported(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    """Pendant un import, l'état en mémoire est celui d'un instant passé : rien ne doit s'y fier."""
    ids = setup_house(client, runtime, broker_db)
    client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={"name": "Trop long", "definition": {"type": "state_for_duration", "duration_s": 60}},
    )
    engine = runtime.engine
    engine.set_importing(ids["window"], True)
    # Une page d'historique qui s'arrête sur une ouverture vieille de plusieurs jours.
    engine.ingest_many(ids["window"], [(at(0, 9.0), "False")], now=NOW + 86400)
    engine.flush(NOW + 86400)
    engine.tick(NOW + 86400)
    assert client.get("/api/v1/observations", headers=AUTH).json() == []
    assert client.get("/api/v1/alerts", headers=AUTH).json() == []
    # La suite de l'historique referme la fenêtre ; l'import terminé, tout reprend.
    engine.ingest_many(ids["window"], [(at(0, 9.5), "True")], now=NOW + 86400)
    engine.set_importing(ids["window"], False)
    engine.flush(NOW + 86400)
    engine.tick(NOW + 86400 + 60)
    assert engine.sensors[ids["window"]].state == 0
    assert client.get("/api/v1/alerts", headers=AUTH).json() == []


def test_alert_signal_is_published_after_commit(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Le signal qui réveille l'envoi ne doit partir qu'une fois l'alerte lisible en base."""
    ids = setup_house(client, runtime, broker_db)
    mode = client.post("/api/v1/modes", headers=AUTH, json={"name": "Absent"}).json()
    client.post(f"/api/v1/modes/{mode['id']}/activate", headers=AUTH, json={})
    visible: list[int] = []

    def on_publish(event: dict[str, object]) -> None:
        if event.get("type") == "alert":
            visible.append(len(client.get("/api/v1/alerts", headers=AUTH).json()))

    monkeypatch.setattr(runtime.bus, "publish", on_publish)
    t = at(1, 7.5)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    assert visible == [1]


# ── agents ──────────────────────────────────────────────────────────────────
def with_agents(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, answer: dict[str, object]
) -> list[dict]:
    """Branche un faux service d'agents qui renvoie `answer` et note ce qu'il reçoit."""
    received: list[dict] = []

    async def fake(payload: dict) -> dict:
        received.append(payload)
        return answer

    monkeypatch.setattr(runtime.cfg, "agents_url", "http://agents")
    monkeypatch.setattr(runtime, "_call_agents", fake)
    return received


def say(runtime: Runtime, text: str, user: str = "thomas") -> str:
    return asyncio.run(runtime.handle_chat(IncomingMessage("generic", user, text)))


def test_agent_rule_needs_an_explicit_yes(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = setup_house(client, runtime, broker_db)
    definition = {"type": "state_at_time", "at": "22:30", "sensor_ids": [ids["window"]]}
    received = with_agents(
        runtime,
        monkeypatch,
        {
            "reply": "Je propose la règle « Chambre le soir ».",
            "action": {"type": "propose_rule", "name": "Chambre le soir", "definition": definition},
        },
    )
    reply = say(runtime, "préviens-moi si la chambre est encore ouverte à 22h30")
    assert "Confirmez par « oui » ou « non »" in reply
    assert client.get("/api/v1/rules", headers=AUTH).json() == []  # rien sans confirmation

    # Le contexte transmis décrit le logement et porte le modèle choisi dans les paramètres.
    sent = received[0]
    assert sent["default_model"] == "ollama:llama3.2:3b"
    assert {s["name"] for s in sent["context"]["sensors"]} == {"Chambre fenêtre", "Entrée porte"}
    assert sent["context"]["pending_alert"] is None

    # « oui » d'une autre personne ne confirme pas la proposition de thomas.
    assert "Aucune alerte en attente" in say(runtime, "oui", user="marie")
    assert "Règle créée : à 22:30" in say(runtime, "oui")
    rules = client.get("/api/v1/rules", headers=AUTH).json()
    assert len(rules) == 1 and rules[0]["created_by"] == "chat:thomas"
    assert say(runtime, "/regles").startswith("• Chambre le soir")


def test_agent_proposal_can_be_refused_and_invalid_ones_are_dropped(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_house(client, runtime, broker_db)
    with_agents(
        runtime,
        monkeypatch,
        {"reply": "Activer le mode Absent ?", "action": {"type": "set_away", "active": True}},
    )
    assert "Confirmez" in say(runtime, "je pars")
    assert say(runtime, "non") == "Annulé."
    assert client.get("/api/v1/modes", headers=AUTH).json() == []
    say(runtime, "je pars")
    assert "Mode Absent activé" in say(runtime, "oui")

    # Une règle qui ne passe pas la validation de vigie_core n'est jamais mise en attente.
    with_agents(
        runtime,
        monkeypatch,
        {
            "reply": "x",
            "action": {
                "type": "propose_rule",
                "name": "x",
                "definition": {"type": "state_at_time"},
            },
        },
    )
    assert "règle invalide" in say(runtime, "fais une règle")
    assert "Aucune alerte en attente" in say(runtime, "oui")


def test_agent_answers_the_pending_alert(
    client: TestClient, runtime: Runtime, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = setup_house(client, runtime, broker_db)
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    received = with_agents(
        runtime,
        monkeypatch,
        {
            "reply": "Compris : c'est normal.",
            "action": {"type": "answer_alert", "alert_id": alert["id"], "value": "normal"},
        },
    )
    monkeypatch.setattr("vigie_edge.services.runtime.time.time", lambda: t + 60)
    assert say(runtime, "c'est moi, je sors le chien") == "Compris : c'est normal."
    assert received[0]["context"]["pending_alert"]["id"] == alert["id"]
    after = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert after["status"] == "answered" and after["label"] == "normal"


def test_agents_down_falls_back_to_commands(
    client: TestClient, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(payload: dict) -> dict:
        raise ConnectionError("Yoga éteint")

    monkeypatch.setattr(runtime.cfg, "agents_url", "http://agents")
    monkeypatch.setattr(runtime, "_call_agents", down)
    reply = say(runtime, "des fenêtres sont ouvertes ?")
    assert "indisponible" in reply and "/etat" in reply
    assert "Aucun capteur suivi" in say(
        runtime, "/etat"
    )  # le chemin déterministe ne dépend de rien
    status = client.get("/api/v1/agents/status", headers=AUTH).json()
    assert status == {"configured": True, "reachable": False, "default_model": "", "providers": []}


class FakeChannel:
    def __init__(self) -> None:
        self.posted: list[str] = []

    async def send(self, text: str) -> None:
        self.posted.append(text)


@pytest.mark.parametrize(
    ("models", "delay", "waiting"),
    [
        ({}, 0.0, "Un instant, je regarde…"),  # réponse tirée des données, sans modèle
        ({"questions": "ollama:llama3.2:3b"}, 0.0, "Un instant, je réfléchis…"),
        ({"questions": "ollama:llama3.2:3b"}, 0.3, "Un instant, je réfléchis…"),  # trop lent
    ],
)
def test_deferred_reply_says_whether_a_model_is_thinking(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    models: dict[str, str],
    delay: float,
    waiting: str,
) -> None:
    async def agents(payload: dict) -> dict:
        await asyncio.sleep(delay)
        return {"intent": "question", "reply": "Tout est fermé.", "models": models}

    channel = FakeChannel()
    monkeypatch.setattr(runtime.cfg, "agents_url", "http://agents")
    monkeypatch.setattr(runtime, "_call_agents", agents)
    monkeypatch.setattr(runtime, "chat", lambda: channel)
    monkeypatch.setattr("vigie_edge.services.runtime.QUICK_REPLY_S", 0.1)

    async def converse() -> str:
        message = IncomingMessage("synology", "thomas", "Quelqu'un est passé cette nuit ?")
        first = await runtime.handle_chat(message, defer=True)
        await asyncio.gather(*list(runtime._replies))
        return first

    assert asyncio.run(converse()) == waiting
    assert channel.posted == ["Tout est fermé."]


def test_a_close_missed_while_stopped_is_caught_up_not_alerted(
    tmp_path: Path, broker_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relevé réel : fenêtre refermée pendant l'arrêt du service, crue « ouverte depuis 14 h »."""
    import sqlite3

    from edge_fixtures import TOKEN
    from vigie_edge.main import create_app
    from vigie_edge.settings import EdgeSettings

    cfg = EdgeSettings(
        data_dir=tmp_path / "d", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    t_open = at(1, 8.0)
    with TestClient(create_app(cfg)) as first:
        rt: Runtime = first.app.state.runtime  # type: ignore[attr-defined]
        ids = setup_house(first, rt, broker_db)
        source_id = first.get("/api/v1/sources", headers=AUTH).json()[0]["id"]
        # Comme un capteur temps réel dont l'historique vit dans une autre source.
        with rt.sf() as session:
            from vigie_edge.db.models import Sensor

            row = session.get(Sensor, ids["window"])
            row.backfill_source_id, row.backfill_key = source_id, row.external_key
            session.commit()
        rt.engine.ingest(ids["window"], t_open, "False", now=t_open)
        rt.engine.flush(t_open + 3)
        assert rt.engine.sensors[ids["window"]].state == 1

    # Service arrêté : la fenêtre est refermée dix minutes plus tard. Seule la source le sait.
    db = sqlite3.connect(broker_db)
    db.execute(
        "INSERT INTO history (name, ts, value) VALUES (?, ?, ?)",
        ("window_chambre-fenetre_contact", t_open + 600, "True"),
    )
    db.commit()
    db.close()

    morning = t_open + 14 * 3600
    # L'horloge du service suit celle du scénario, quel que soit le jour où le test tourne.
    monkeypatch.setattr("vigie_edge.services.runtime.time.time", lambda: morning)
    with TestClient(create_app(cfg)) as second:
        rt2: Runtime = second.app.state.runtime  # type: ignore[attr-defined]
        sensor = rt2.engine.sensors[ids["window"]]
        # Avant tout rattrapage : l'état d'avant l'arrêt n'est pas tenu pour sûr.
        assert sensor.state == 1 and sensor.confirmed is False
        rt2.engine.tick(morning)
        assert second.get("/api/v1/alerts", headers=AUTH).json() == []

        assert asyncio.run(rt2.catch_up(source_id)) == 1
        sensor = rt2.engine.sensors[ids["window"]]
        assert sensor.state == 0 and sensor.state_since == t_open + 600 and sensor.confirmed
        rt2.engine.tick(morning + 60)
        assert second.get("/api/v1/alerts", headers=AUTH).json() == []
        episodes = second.get(
            f"/api/v1/episodes?sensor_id={ids['window']}&limit=1", headers=AUTH
        ).json()
        assert episodes[0]["end_ts"] - episodes[0]["start_ts"] == 600


def test_an_open_state_confirmed_by_the_source_resumes_ticks(
    tmp_path: Path, broker_db: Path
) -> None:
    from edge_fixtures import TOKEN
    from vigie_edge.main import create_app
    from vigie_edge.settings import EdgeSettings

    cfg = EdgeSettings(
        data_dir=tmp_path / "d", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    t_open = at(1, 8.0)
    with TestClient(create_app(cfg)) as first:
        rt: Runtime = first.app.state.runtime  # type: ignore[attr-defined]
        ids = setup_house(first, rt, broker_db)
        rt.engine.ingest(ids["window"], t_open, "False", now=t_open)
        rt.engine.flush(t_open + 3)
    with TestClient(create_app(cfg)) as second:
        rt2: Runtime = second.app.state.runtime  # type: ignore[attr-defined]
        rt2.engine.tick(t_open + 6 * 3600)
        assert (
            second.get("/api/v1/observations?limit=5", headers=AUTH).json()[0]["kind"]
            == "transition"
        )
        # Un battement de cœur « toujours ouverte » confirme l'état : la surveillance reprend.
        rt2.engine.ingest(ids["window"], t_open + 6 * 3600, "False", now=t_open + 6 * 3600)
        rt2.engine.tick(t_open + 6 * 3600 + 30)
        kinds = [o["kind"] for o in second.get("/api/v1/observations?limit=5", headers=AUTH).json()]
        assert kinds[0] == "tick"
        assert [a["reason"] for a in second.get("/api/v1/alerts", headers=AUTH).json()] == ["ml"]
