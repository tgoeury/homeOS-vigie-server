"""Source MQTT générique : n'importe quel message du broker.

Clé d'un capteur : `topic`, ou `topic::champ` pour lire un champ d'un message JSON
(`homeos-events/file_transfer/backup-escarcelle::state`, `cave/sonde::air.temp`). Les jokers
MQTT (`+`, `#`) sont permis pour un capteur qui ne suit que l'arrivée des messages.

Lecture seule. Un message *retenu* est relu à chaque connexion : il est daté par son propre
champ (`at`, `timestamp`…) s'il en a un, jamais par l'heure de la relecture.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any, Literal

import aiomqtt
from vigie_core.signal import ValueMap, normalize, to_float

from vigie_edge.sources.base import (
    ConnectionReport,
    DiscoveredSeries,
    MqttTopicsConfig,
    RawPoint,
    valid_topic_filter,
)

FIELD_SEP = "::"
DISCOVER_WAIT_S = 6.0
DISCOVER_MAX = 500
SAMPLE_CHARS = 60
_DATE_FIELDS = ("at", "timestamp", "last_seen", "ts", "time")
# Messages propres à homeOS : (topic, champ, valeurs « en erreur », valeurs « en ordre »).
_EVENTS = ("homeos-events/+/+", "state", ["error"], ["ok"])
# « stopped » est un arrêt volontaire : ce n'est pas une panne.
_REGISTRY = ("homeos-registry/+/state", "", ["offline"], ["online", "stopped"])


def split_key(key: str) -> tuple[str, str]:
    """(topic, chemin du champ) ; chemin vide : le message entier."""
    topic, sep, path = key.rpartition(FIELD_SEP)
    return (topic, path) if sep else (key, "")


def key_error(key: str, value_type: str) -> str | None:
    """Pourquoi cette clé ne peut pas servir à un capteur de cette nature, ou None."""
    topic, _ = split_key(key)
    if not valid_topic_filter(topic):
        return "Topic MQTT invalide : + remplace un niveau entier, # finit le topic"
    if value_type != "message" and set("+#") & set(topic):
        return "Un joker (+ ou #) ne convient qu'à un capteur qui suit l'arrivée des messages"
    return None


class MqttTopicsSource:
    mode: Literal["poll", "stream"] = "stream"
    poll_s = 0.0
    on_ready: Callable[[], None] | None = None

    def __init__(self, config: MqttTopicsConfig) -> None:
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

    async def test(self) -> ConnectionReport:
        try:
            async with self._client() as client:
                await client.subscribe(self._config.filter)
        except Exception as exc:
            return ConnectionReport(False, f"Connexion impossible : {exc}")
        return ConnectionReport(True, "Connexion établie")

    async def discover(self, wait_s: float = DISCOVER_WAIT_S) -> list[DiscoveredSeries]:
        """Topics entendus pendant quelques secondes, messages retenus compris."""
        found: dict[str, DiscoveredSeries] = {}
        async with self._client() as client:
            await client.subscribe(self._config.filter)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(wait_s):
                    async for message in client.messages:
                        text = _text(message.payload)
                        if text and (len(found) < DISCOVER_MAX or message.topic.value in found):
                            found[message.topic.value] = _describe(message, text)
        return [found[topic] for topic in sorted(found)]

    async def fetch(self, keys: list[str], since: float, limit: int = 1000) -> list[RawPoint]:
        return []  # MQTT n'a pas d'historique

    async def stream(self, keys: list[str]) -> AsyncIterator[RawPoint]:
        """Flux des messages des clés demandées. Se termine sur déconnexion."""
        wanted = [(key, *split_key(key)) for key in keys]
        async with self._client() as client:
            for topic in dict.fromkeys(topic for _, topic, _ in wanted):
                await client.subscribe(topic, qos=1)
            if self.on_ready is not None:
                self.on_ready()
            async for message in client.messages:
                text = _text(message.payload)
                if not text:
                    continue  # message retenu effacé
                now = time.time()
                retained = bool(message.retain)
                date = _date(_json(text)) if retained else None
                for key, topic, path in wanted:
                    if not message.topic.matches(topic):
                        continue
                    value = _field(_json(text), path) if path else text
                    if value is None:
                        continue
                    yield RawPoint(
                        key,
                        now if date is None else min(date, now),
                        value,
                        retained=retained,
                        dated=not retained or date is not None,
                    )


def _text(payload: Any) -> str:
    if isinstance(payload, bytes | bytearray):
        return payload.decode(errors="replace").strip()
    return "" if payload is None else str(payload)


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _field(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def _date(data: Any) -> float | None:
    """Date portée par le message : ISO 8601 avec décalage, ou epoch en secondes ou ms."""
    if not isinstance(data, dict):
        return None
    for name in _DATE_FIELDS:
        raw = data.get(name)
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if parsed.tzinfo is not None:  # sans décalage, l'instant est ambigu
                return parsed.timestamp()
        elif isinstance(raw, int | float) and not isinstance(raw, bool):
            ts = raw / 1000 if raw > 1e11 else float(raw)
            if ts > 1e9:  # avant 2001 : un compteur, pas une date
                return ts
    return None


def _describe(message: aiomqtt.Message, text: str) -> DiscoveredSeries:
    topic = message.topic.value
    data = _json(text)
    sample = text if len(text) <= SAMPLE_CHARS else text[: SAMPLE_CHARS - 1] + "…"
    if isinstance(data, dict):
        sample = "champs : " + ", ".join(map(str, data))[: SAMPLE_CHARS - 9]
    out = DiscoveredSeries(
        key=topic,
        label=f"{topic[:80]} · {sample}",
        suggested_name=topic[:120],
        suggested_room="",
        suggested_kind="other",
        suggested_invert=False,
        last_update=_date(data) if message.retain else time.time(),
        category="service",
        value_type="message",
        type_label="Message MQTT",
    )
    for pattern, path, bad, good in (_EVENTS, _REGISTRY):
        value = _field(data, path) if path else text
        if message.topic.matches(pattern) and value is not None:
            service = topic.split("/")[1]
            out.key = f"{topic}{FIELD_SEP}{path}" if path else topic
            out.value_type = "binary"
            out.suggested_value_map = {"true_values": bad, "false_values": good}
            out.current_state = normalize(
                value, value_map=ValueMap(frozenset(bad), frozenset(good))
            )
            out.suggested_name = f"{service} · {topic.split('/')[2]}" if path else service
            out.suggested_room = "Services"
            out.type_label = "Résultat d'une tâche" if path else "Service en ligne"
            return out
    number = to_float(text)
    if number is not None:
        out.value_type, out.current_value, out.type_label = "numeric", number, "Valeur"
    elif (state := normalize(text)) is not None:
        out.value_type, out.current_state, out.type_label = "binary", state, "Marche / arrêt"
    return out
