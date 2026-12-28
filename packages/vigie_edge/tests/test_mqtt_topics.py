"""Source MQTT générique : n'importe quel message du broker, et la règle « rien reçu depuis »."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import aiomqtt
import pytest
from edge_fixtures import AUTH
from fastapi.testclient import TestClient
from pydantic import ValidationError
from vigie_edge.services.runtime import Runtime
from vigie_edge.sources import parse_config
from vigie_edge.sources.base import MqttTopicsConfig, RawPoint
from vigie_edge.sources.mqtt_topics import MqttTopicsSource

BACKUP = "homeos-events/file_transfer/backup-escarcelle"
H = 3600.0


def message(topic: str, payload: Any, retain: bool = False) -> SimpleNamespace:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(topic=aiomqtt.Topic(topic), payload=raw.encode(), retain=retain)


def event(state: str, ts: float) -> dict[str, Any]:
    at = datetime.fromtimestamp(ts, UTC).isoformat()
    return {"service": "file_transfer", "state": state, "message": "", "at": at, "details": {}}


class FakeClient:
    """Le broker : livre une liste de messages puis se tait."""

    def __init__(self, messages: list[SimpleNamespace], end: bool = True) -> None:
        self.subscribed: list[str] = []
        self._messages, self._end = messages, end

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        self.subscribed.append(topic)

    @property
    async def messages(self) -> Any:
        for m in self._messages:
            yield m
        if not self._end:
            await asyncio.sleep(3600)


def source_with(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> MqttTopicsSource:
    source = MqttTopicsSource(MqttTopicsConfig(host="broker"))
    monkeypatch.setattr(source, "_client", lambda: client)
    return source


def read(source: MqttTopicsSource, keys: list[str]) -> list[RawPoint]:
    async def run() -> list[RawPoint]:
        return [p async for p in source.stream(keys)]

    return asyncio.run(run())


def test_stream_reads_whole_messages_fields_and_wildcards(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = FakeClient(
        [
            message("cave/pompe", "ON"),
            message("cave/sonde", {"air": {"temp": 11.5}}),
            message("cave/sonde", {"autre": 1}),
            message("cave/pompe", ""),  # topic effacé : ce n'est pas un message
        ]
    )
    source = source_with(monkeypatch, broker)
    ready: list[bool] = []
    source.on_ready = lambda: ready.append(True)
    points = read(source, ["cave/pompe", "cave/sonde::air.temp", "cave/#"])
    assert [(p.key, p.value) for p in points] == [
        ("cave/pompe", "ON"),
        ("cave/#", "ON"),
        ("cave/sonde::air.temp", 11.5),
        ("cave/#", '{"air": {"temp": 11.5}}'),
        ("cave/#", '{"autre": 1}'),
    ]
    assert all(abs(p.ts - time.time()) < 5 and p.dated and not p.retained for p in points)
    assert set(broker.subscribed) == {"cave/pompe", "cave/sonde", "cave/#"} and ready == [True]


def test_retained_message_keeps_its_own_date(monkeypatch: pytest.MonkeyPatch) -> None:
    then = float(int(time.time() - 5 * H))
    broker = FakeClient(
        [
            message(BACKUP, event("error", then), retain=True),
            message("homeos-registry/vigie/state", "online", retain=True),
            message(BACKUP, event("ok", time.time() + 9 * H), retain=True),  # horloge en avance
        ]
    )
    dated, undated, future = read(
        source_with(monkeypatch, broker), [f"{BACKUP}::state", "homeos-registry/vigie/state"]
    )
    assert (dated.ts, dated.value, dated.retained, dated.dated) == (then, "error", True, True)
    assert undated.retained and not undated.dated
    assert future.ts <= time.time()


def test_discovery_proposes_events_presence_measures_and_plain_topics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = FakeClient(
        [
            message(BACKUP, event("ok", time.time()), retain=True),
            message("homeos-registry/portal/state", "online", retain=True),
            message("cave/temperature", "11.5"),
            message("cave/journal", "x" * 500),
        ],
        end=False,
    )
    source = source_with(monkeypatch, broker)
    found = {s.key: s for s in asyncio.run(source.discover(wait_s=0.2))}
    assert broker.subscribed == ["#"]
    backup = found[f"{BACKUP}::state"]
    assert (backup.value_type, backup.category, backup.current_state) == ("binary", "service", 0)
    assert backup.suggested_value_map == {"true_values": ["error"], "false_values": ["ok"]}
    assert backup.suggested_name == "file_transfer · backup-escarcelle"
    presence = found["homeos-registry/portal/state"]
    assert presence.suggested_value_map["true_values"] == ["offline"]  # type: ignore[index]
    probe = found["cave/temperature"]
    assert probe.value_type == "numeric" and probe.current_value == 11.5
    log = found["cave/journal"]
    assert log.value_type == "message" and len(log.label) < 160


def test_topic_filter_is_checked() -> None:
    assert parse_config({"type": "mqtt_topics", "host": "h"}).filter == "#"  # type: ignore[union-attr]
    for bad in ("a/#/b", "a/b+", ""):
        with pytest.raises(ValidationError):
            parse_config({"type": "mqtt_topics", "host": "h", "filter": bad})


# ── de bout en bout, par l'API et le moteur ─────────────────────────────────
def make_source(client: TestClient, type_: str = "mqtt_topics") -> int:
    created = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "Broker", "config": {"type": type_, "host": "h"}},
    )
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


def post_sensor(client: TestClient, source_id: int, **fields: object) -> Any:
    return client.post("/api/v1/sensors", headers=AUTH, json={"source_id": source_id, **fields})


def backup_sensor(client: TestClient) -> int:
    created = post_sensor(
        client,
        make_source(client),
        external_key=f"{BACKUP}::state",
        name="Sauvegarde Escarcelle",
        value_type="binary",
        category="service",
        debounce_s=0,
        value_map={"true_values": ["error"], "false_values": ["ok"]},
    )
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


def add_rule(client: TestClient, when: dict[str, Any]) -> dict[str, Any]:
    created = client.post(
        "/api/v1/rules", headers=AUTH, json={"name": "Sauvegarde", "definition": {"when": when}}
    )
    assert created.status_code == 201, created.text
    return dict(created.json())


def rule_alerts(client: TestClient) -> list[str]:
    found = client.get("/api/v1/alerts", headers=AUTH).json()
    return [a["message"] for a in found if a["reason"] == "rule"]


def replay(ts: float, value: str, dated: bool = True) -> RawPoint:
    return RawPoint("k", ts, value, retained=True, dated=dated)


def test_backup_error_alerts_once_even_after_a_restart(
    client: TestClient, runtime: Runtime
) -> None:
    sid, engine, now = backup_sensor(client), runtime.engine, time.time()
    rule = add_rule(client, {"op": "state", "sensor_ids": [sid], "state": 1})
    assert rule["description"] == "dès que « Sauvegarde Escarcelle » est en erreur"
    engine.receive(sid, RawPoint("k", now - 24 * H, "ok"), now=now - 24 * H)
    engine.receive(sid, RawPoint("k", now, "error"), now=now)
    engine.flush(now)
    engine.tick(now + 31)
    [text] = rule_alerts(client)
    assert "Sauvegarde Escarcelle : en erreur" in text
    engine.persist()
    engine.load(now + 60)  # redémarrage : le broker republie le message retenu
    engine.receive(sid, replay(now - 1, "error"), now=now + 60)
    engine.tick(now + 120)
    assert len(rule_alerts(client)) == 1
    # Ni habitudes, ni modes, ni export d'apprentissage, ni « un capteur est ouvert ».
    assert sid not in engine.history.tracks and not engine.sensors[sid].in_model
    export = client.get("/api/v1/export/dataset", headers=AUTH, params={"since": 0}).json()
    assert export["sensors"] == []
    anything = add_rule(client, {"op": "state", "state": 1})
    engine.tick(now + 200)
    rules = {r["id"]: r for r in client.get("/api/v1/rules", headers=AUTH).json()}
    assert rules[anything["id"]]["last_fired_at"] is None


def test_event_missed_while_stopped_is_caught_from_the_retained_message(
    client: TestClient, runtime: Runtime
) -> None:
    sid, engine, now = backup_sensor(client), runtime.engine, time.time()
    add_rule(client, {"op": "state", "sensor_ids": [sid], "state": 1})
    engine.receive(sid, RawPoint("k", now - 24 * H, "ok"), now=now - 24 * H)
    engine.receive(sid, replay(now - 5 * H, "error"), now=now)
    engine.flush(now)
    engine.tick(now + 31)
    assert len(rule_alerts(client)) == 1
    assert engine.sensors[sid].last_seen == now - 5 * H


def test_silence_counts_from_the_message_date(client: TestClient, runtime: Runtime) -> None:
    sid, engine, now = backup_sensor(client), runtime.engine, time.time()
    rule = add_rule(client, {"op": "silence", "sensor_ids": [sid], "for_s": 26 * 3600})
    assert rule["description"].endswith("n'a rien envoyé depuis plus de 26 h")
    engine.set_link(sid and engine.sensors[sid].source_id, True, now - 2 * H)
    engine.receive(sid, replay(now - 27 * H, "ok"), now=now - 2 * H)
    # Un message retenu sans date ne prouve pas que le service est vivant.
    engine.receive(sid, replay(now, "ok", dated=False), now=now)
    engine.tick(now)
    [text] = rule_alerts(client)
    assert "Sauvegarde Escarcelle : aucun message depuis 1 j 3 h." in text
    engine.tick(now + 40)
    assert len(rule_alerts(client)) == 1


def test_never_heard_counts_from_creation_and_a_dead_link_is_named(
    client: TestClient, runtime: Runtime
) -> None:
    source_id = make_source(client)
    made = post_sensor(
        client, source_id, external_key="cave/#", name="Cave", value_type="message"
    ).json()
    assert made["category"] == "service" and made["state_label"] == "aucun message"
    engine, now = runtime.engine, time.time()
    add_rule(client, {"op": "silence", "sensor_ids": [made["id"]], "for_s": 7200})
    engine.set_link(source_id, True, now)
    engine.set_link(source_id, False, now + 60)
    engine.set_link(source_id, False, now + 7000)  # toujours coupée : le compte continue
    engine.tick(now + 7100)
    assert rule_alerts(client) == []
    engine.tick(now + 7300)
    [text] = rule_alerts(client)
    assert "Cave : aucun message reçu depuis son ajout (2 h 01), source injoignable." in text


def test_message_sensor_only_tracks_reception(client: TestClient, runtime: Runtime) -> None:
    source_id = make_source(client)
    sid = post_sensor(
        client, source_id, external_key="cave/journal", name="Journal", value_type="message"
    ).json()["id"]
    now = time.time()
    runtime.engine.receive(sid, RawPoint("k", now, "n'importe quoi"), now=now)
    runtime.engine.persist()
    sensor = client.get("/api/v1/sensors", headers=AUTH).json()[0]
    assert sensor["last_seen_ts"] == pytest.approx(now) and sensor["state"] is None
    assert sensor["state_label"].startswith("reçu il y a")
    refused = client.post(
        "/api/v1/rules",
        headers=AUTH,
        json={"name": "x", "definition": {"when": {"op": "state", "sensor_ids": [sid]}}},
    )
    assert refused.status_code == 422
    assert runtime.build_agent_context()["sensors"] == []
    assert "Journal : reçu il y a" in runtime.commands.handle("t", "/etat").text
    assert "Journal" not in runtime.commands.handle("t", "/ouverts").text


def test_unexpected_value_still_counts_as_heard(client: TestClient, runtime: Runtime) -> None:
    sid, now = backup_sensor(client), time.time()
    runtime.engine.receive(sid, RawPoint("k", now, "running"), now=now)
    rt = runtime.engine.sensors[sid]
    assert rt.last_seen == now and rt.state is None


def test_sensor_shapes_the_source_cannot_serve_are_refused(client: TestClient) -> None:
    topics, zigbee = make_source(client), make_source(client, "mqtt_z2m")
    base = {"name": "x"}
    joker = post_sensor(client, topics, external_key="a/+/b", value_type="binary", **base)
    assert joker.status_code == 422 and "joker" in joker.text
    assert (
        post_sensor(client, zigbee, external_key="a/b", value_type="message", **base).status_code
        == 422
    )
    assert (
        post_sensor(client, topics, external_key="a/#/b", value_type="message", **base).status_code
        == 422
    )


def test_unreachable_broker_is_never_shown_up_to_date(
    client: TestClient, runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = backup_sensor(client)
    source_id = runtime.engine.sensors[sid].source_id
    seen: list[bool | None] = []

    class Dead(FakeClient):
        async def __aenter__(self) -> FakeClient:
            seen.append(runtime.source_status[source_id].ok)
            raise ConnectionError("refusé")

    monkeypatch.setattr(MqttTopicsSource, "_client", lambda self: Dead([]))

    async def run() -> None:
        task = asyncio.create_task(runtime._run_source(source_id, "Broker"))
        await asyncio.sleep(0.3)
        task.cancel()

    asyncio.run(run())
    assert seen == [None] and runtime.source_status[source_id].ok is False
    assert runtime.engine.links[source_id][0] is False
