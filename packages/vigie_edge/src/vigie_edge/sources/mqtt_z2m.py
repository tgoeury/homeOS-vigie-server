"""Source Zigbee2MQTT : découverte des appareils et flux temps réel par MQTT.

Lecture seule : on s'abonne, on ne publie jamais. Les messages *retenus* sont ignorés
comme évènements — republiés au démarrage du broker, ils peuvent dater d'une session
précédente et seraient horodatés à maintenant.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

import aiomqtt

from vigie_edge.sources.base import (
    ConnectionReport,
    DiscoveredSeries,
    MqttZ2MConfig,
    RawPoint,
    suggest,
)
from vigie_edge.sources.catalog import lookup


class MqttZ2MSource:
    mode: Literal["poll", "stream"] = "stream"
    poll_s = 0.0
    on_ready: Callable[[], None] | None = None

    def __init__(self, config: MqttZ2MConfig) -> None:
        self._config = config

    def _client(self) -> aiomqtt.Client:
        return aiomqtt.Client(
            hostname=self._config.host,
            port=self._config.port,
            username=self._config.username or None,
            password=self._config.password or None,
            timeout=10,
        )

    async def close(self) -> None:
        return None

    async def _bridge_devices(self, wait_s: float = 4.0) -> list[dict[str, Any]]:
        topic = f"{self._config.base_topic}/bridge/devices"
        async with self._client() as client:
            await client.subscribe(topic)
            async with asyncio.timeout(wait_s):
                async for message in client.messages:
                    devices: list[dict[str, Any]] = json.loads(message.payload)
                    return devices
        return []

    async def test(self) -> ConnectionReport:
        try:
            devices = await self._bridge_devices()
        except TimeoutError:
            return ConnectionReport(
                False, "Broker joint, mais aucune liste d'appareils Zigbee2MQTT"
            )
        except Exception as exc:
            return ConnectionReport(False, f"Connexion impossible : {exc}")
        return ConnectionReport(True, "Connexion établie", {"devices": len(devices)})

    async def discover(self) -> list[DiscoveredSeries]:
        """Propriétés des appareils appairés que le catalogue connaît."""
        found: list[DiscoveredSeries] = []
        for device in await self._bridge_devices():
            friendly = device.get("friendly_name")
            definition = device.get("definition") or {}
            if not friendly or device.get("type") == "Coordinator":
                continue
            seen: set[str] = set()
            for parent, expose in _flatten(definition.get("exposes") or []):
                if not expose.get("access", 1) & 1 or expose.get("type") not in (
                    "binary",
                    "numeric",
                ):
                    continue
                prop = str(expose.get("property") or expose.get("name"))
                entry = lookup(prop, parent)
                if entry is None or prop in seen or entry.value_type != expose["type"]:
                    continue
                seen.add(prop)
                name, room, kind, invert = suggest(str(friendly), prop)
                if entry.category != "opening":
                    kind, invert = entry.kind.value, entry.invert
                    name = (
                        f"{name} — {entry.label.lower()}" if entry.value_type == "numeric" else name
                    )
                found.append(
                    DiscoveredSeries(
                        key=f"{friendly}/{prop}",
                        label=f"{friendly} · {prop} ({definition.get('model', '?')})",
                        suggested_name=name,
                        suggested_room=room,
                        suggested_kind=kind,
                        suggested_invert=invert,
                        device_hint=str(friendly),
                        prop=prop,
                        category=entry.category,
                        value_type=entry.value_type,
                        unit=str(expose.get("unit") or entry.unit),
                        type_label=entry.label,
                        suggested_role=entry.role.value,
                    )
                )
        return found

    async def fetch(self, keys: list[str], since: float, limit: int = 1000) -> list[RawPoint]:
        return []  # MQTT n'a pas d'historique

    async def stream(self, keys: list[str]) -> AsyncIterator[RawPoint]:
        """Flux des valeurs des clés `friendly_name/propriété`. Se termine sur déconnexion."""
        wanted: dict[str, list[str]] = {}
        for key in keys:
            friendly, _, prop = key.rpartition("/")
            wanted.setdefault(friendly, []).append(prop)
        base = self._config.base_topic
        async with self._client() as client:
            for friendly in wanted:
                await client.subscribe(f"{base}/{friendly}")
            if self.on_ready is not None:
                self.on_ready()
            async for message in client.messages:
                if message.retain:
                    continue
                friendly = message.topic.value[len(base) + 1 :]
                try:
                    payload = json.loads(message.payload)
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                now = time.time()
                for prop in wanted.get(friendly, []):
                    # Le moteur interprète la valeur selon le capteur (état ou mesure).
                    if prop in payload and payload[prop] is not None:
                        yield RawPoint(f"{friendly}/{prop}", now, payload[prop])


def _flatten(exposes: list[dict[str, Any]], parent: str = "") -> list[tuple[str, dict[str, Any]]]:
    """(type englobant, propriété) : `state` d'une lampe a pour parent `light`."""
    out: list[tuple[str, dict[str, Any]]] = []
    for expose in exposes:
        out.append((parent, expose))
        out.extend(_flatten(expose.get("features") or [], str(expose.get("type") or parent)))
    return out
