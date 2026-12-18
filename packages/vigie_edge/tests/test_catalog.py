"""Catalogue de capteurs (lot 3) : découverte au-delà des contacts, capteurs de sécurité."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from edge_fixtures import AUTH, NOW
from fastapi.testclient import TestClient
from vigie_edge.services.runtime import Runtime
from vigie_edge.sources.base import MqttZ2MConfig
from vigie_edge.sources.catalog import entry_for_key
from vigie_edge.sources.mqtt_z2m import MqttZ2MSource

# Extrait du format réel de `zigbee2mqtt/bridge/devices` (sonde du réfrigérateur comprise).
DEVICES: list[dict[str, Any]] = [
    {"friendly_name": "Coordinator", "type": "Coordinator"},
    {
        "friendly_name": "TH10_frigo",
        "definition": {
            "model": "SNZB-02LD",
            "exposes": [
                {"type": "numeric", "property": "battery", "unit": "%", "access": 1},
                {"type": "numeric", "property": "temperature", "unit": "°C", "access": 1},
                {"type": "numeric", "property": "temperature_calibration", "access": 7},
                {"type": "numeric", "property": "linkquality", "unit": "lqi", "access": 1},
            ],
        },
    },
    {
        "friendly_name": "OPN1_bureau",
        "definition": {
            "model": "SNZB-04",
            "exposes": [
                {"type": "binary", "property": "contact", "access": 1},
                {"type": "binary", "property": "battery_low", "access": 1},
                {"type": "binary", "property": "tamper", "access": 1},
            ],
        },
    },
    {
        "friendly_name": "Fumee_cuisine",
        "definition": {
            "model": "HS1SA",
            "exposes": [{"type": "binary", "property": "smoke", "access": 1}],
        },
    },
    {
        "friendly_name": "Lampe_salon",
        "definition": {
            "model": "LED1836G9",
            "exposes": [
                {
                    "type": "light",
                    "features": [
                        {"type": "binary", "property": "state", "access": 7},
                        {"type": "numeric", "property": "brightness", "access": 7},
                    ],
                }
            ],
        },
    },
]


def test_mqtt_discovery_uses_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    source = MqttZ2MSource(MqttZ2MConfig(host="broker"))

    async def devices(wait_s: float = 4.0) -> list[dict[str, Any]]:
        return DEVICES

    monkeypatch.setattr(source, "_bridge_devices", devices)
    found = {s.key: s for s in asyncio.run(source.discover())}
    # Ni batterie, ni étalonnage, ni qualité de liaison, ni sabotage : seulement l'utile.
    assert set(found) == {
        "TH10_frigo/temperature",
        "OPN1_bureau/contact",
        "Fumee_cuisine/smoke",
        "Lampe_salon/state",
    }
    fridge = found["TH10_frigo/temperature"]
    assert (fridge.value_type, fridge.category, fridge.unit) == ("numeric", "environment", "°C")
    assert fridge.prop == "temperature" and fridge.device_hint == "TH10_frigo"
    contact = found["OPN1_bureau/contact"]
    assert contact.category == "opening" and contact.suggested_invert
    smoke = found["Fumee_cuisine/smoke"]
    assert smoke.category == "security" and smoke.type_label == "Détecteur de fumée"
    lamp = found["Lampe_salon/state"]
    assert lamp.category == "light" and lamp.suggested_role == "context"


def test_history_discovery_proposes_measures(client: TestClient, broker_db: Path) -> None:
    conn = sqlite3.connect(broker_db)
    conn.executemany(
        "INSERT INTO cache (key, value, unit, source, updated_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("sensor.frigo.temperature", "4.9", "°C", "SNZB02LD · Zigbee2MQTT · TH10_frigo", NOW),
            ("sensor.frigo.battery", "100", "%", "SNZB02LD · Zigbee2MQTT · TH10_frigo", NOW),
            ("sensor.cuisine.water_leak", "false", "", "SNZB-05 · Zigbee2MQTT · FUITE1", NOW),
        ],
    )
    conn.commit()
    conn.close()
    source = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "homeOS", "config": {"type": "sqlite_file", "path": str(broker_db)}},
    ).json()
    found = {
        s["key"]: s
        for s in client.get(f"/api/v1/sources/{source['id']}/discover", headers=AUTH).json()
    }
    fridge = found["sensor_frigo_temperature"]
    assert fridge["value_type"] == "numeric" and fridge["current_value"] == 4.9
    assert fridge["unit"] == "°C" and fridge["device_hint"] == "TH10_frigo"
    assert "sensor_frigo_battery" not in found
    leak = found["sensor_cuisine_water_leak"]
    assert leak["category"] == "security" and leak["type_label"] == "Détecteur de fuite d'eau"
    assert found["window_chambre-fenetre_contact"]["category"] == "opening"


def test_catalog_lookup_from_a_sensor_key() -> None:
    entry = entry_for_key("sensor_cuisine_water_leak")
    assert entry is not None and entry.category == "security"
    assert entry_for_key("Fumee_cuisine/smoke").label == "Détecteur de fumée"  # type: ignore[union-attr]
    assert entry_for_key("TH10_frigo/battery") is None


def test_security_sensor_alerts_always_and_stays_out_of_the_model(
    client: TestClient, runtime: Runtime, broker_db: Path
) -> None:
    source = client.post(
        "/api/v1/sources",
        headers=AUTH,
        json={"name": "homeOS", "config": {"type": "sqlite_file", "path": str(broker_db)}},
    ).json()
    smoke = client.post(
        "/api/v1/sensors",
        headers=AUTH,
        json={
            "source_id": source["id"],
            "external_key": "sensor_cuisine_smoke",
            "name": "Fumée cuisine",
            "category": "security",
        },
    ).json()
    [rule] = client.get("/api/v1/rules", headers=AUTH).json()
    assert rule["name"] == "Détecteur de fumée : Fumée cuisine" and rule["created_by"] == "système"
    assert rule["definition"]["severity"] == "threat"
    # Le mode Absent ne double pas l'alerte, le modèle ne la voit pas.
    mode = client.post("/api/v1/modes", headers=AUTH, json={"name": "Absent"}).json()
    client.post(f"/api/v1/modes/{mode['id']}/activate", headers=AUTH, json={})
    engine = runtime.engine
    t = NOW + 60
    engine.ingest(smoke["id"], t - 30, "false", now=t - 30)
    engine.flush(t - 25)
    engine.ingest(smoke["id"], t, "true", now=t)
    engine.flush(t + 3)
    alerts = client.get("/api/v1/alerts", headers=AUTH).json()
    assert [(a["reason"], a["severity"]) for a in alerts] == [("rule", "threat")]
    assert "Fumée cuisine : en alerte." in alerts[0]["message"]
    assert smoke["id"] not in engine.history.tracks
    assert client.get("/api/v1/observations", headers=AUTH).json() == []
    export = client.get("/api/v1/export/dataset", headers=AUTH, params={"since": 0}).json()
    assert export["sensors"] == [] and export["episodes"] == []
    # Supprimer le capteur supprime sa règle.
    client.delete(f"/api/v1/sensors/{smoke['id']}", headers=AUTH)
    assert client.get("/api/v1/rules", headers=AUTH).json() == []
