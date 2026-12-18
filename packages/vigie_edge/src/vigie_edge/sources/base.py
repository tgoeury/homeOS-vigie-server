"""Interface commune des sources de données. Toutes sont en lecture seule."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field
from vigie_core.types import SensorKind


@dataclass(frozen=True, slots=True)
class RawPoint:
    key: str
    ts: float
    value: Any


@dataclass(slots=True)
class DiscoveredSeries:
    key: str  # identifiant dans la source (external_key du capteur)
    label: str  # libellé brut, tel que la source le présente
    suggested_name: str
    suggested_room: str
    suggested_kind: str
    suggested_invert: bool
    current_state: int | None = None  # état normalisé (1 = remarquable), si connu
    last_update: float | None = None
    stale: bool = False  # donnée périmée : affichée en grisé
    has_history: bool = False
    device_hint: str = ""  # nom de l'appareil côté Zigbee2MQTT, pour le rapprochement
    prop: str = ""  # propriété (contact, temperature…) : rapprochement propriété par propriété
    category: str = "opening"
    value_type: str = "binary"
    unit: str = ""
    type_label: str = ""  # « Détecteur de fumée », « Température »…
    suggested_role: str = "target"
    current_value: float | None = None  # mesure courante, si connue


@dataclass(slots=True)
class ConnectionReport:
    ok: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)


class DatasetteConfig(BaseModel):
    type: Literal["datasette"] = "datasette"
    base_url: str = Field(description="URL de la base, ex. http://192.168.1.10:8001/cache")
    token: str = ""
    poll_s: float = Field(default=15.0, ge=5.0)
    history_table: str = "history"
    cache_table: str = "cache"


class SqliteFileConfig(BaseModel):
    type: Literal["sqlite_file"] = "sqlite_file"
    path: str
    poll_s: float = Field(default=10.0, ge=2.0)
    history_table: str = "history"
    cache_table: str = "cache"


class MqttZ2MConfig(BaseModel):
    type: Literal["mqtt_z2m"] = "mqtt_z2m"
    host: str
    port: int = 1883
    username: str = ""
    password: str = ""
    base_topic: str = "zigbee2mqtt"


SourceConfig = DatasetteConfig | SqliteFileConfig | MqttZ2MConfig
SECRET_FIELDS = {"token", "password"}


class SourceConnector(Protocol):
    """`mode` : `poll` (on interroge avec un curseur) ou `stream` (la source pousse)."""

    mode: Literal["poll", "stream"]
    poll_s: float

    async def test(self) -> ConnectionReport: ...
    async def discover(self) -> list[DiscoveredSeries]: ...
    async def fetch(self, keys: list[str], since: float, limit: int = 1000) -> list[RawPoint]: ...
    def stream(self, keys: list[str]) -> AsyncIterator[RawPoint]: ...
    async def close(self) -> None: ...


# ── suggestions à partir d'un identifiant de série ──────────────────────────────
_KIND_HINTS: tuple[tuple[str, SensorKind], ...] = (
    ("porte-entree", SensorKind.DOOR_EXTERIOR),
    ("entree-porte", SensorKind.DOOR_EXTERIOR),
    ("porte", SensorKind.DOOR_INTERIOR),
    ("door", SensorKind.DOOR_INTERIOR),
    ("fenetre", SensorKind.WINDOW),
    ("window", SensorKind.WINDOW),
    ("occupancy", SensorKind.MOTION),
    ("motion", SensorKind.MOTION),
    ("presence", SensorKind.MOTION),
)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


_ACCENTS = {
    "fenetre": "fenêtre",
    "entree": "entrée",
    "sejour": "séjour",
    "salle": "salle",
    "sdb": "salle de bains",
    "cellier": "cellier",
    "buanderie": "buanderie",
    "veranda": "véranda",
    "exterieur": "extérieur",
    "interieur": "intérieur",
}


def suggest(identifier: str, prop: str) -> tuple[str, str, str, bool]:
    """(nom, pièce, type, inversion) proposés pour une série ; tout reste modifiable."""
    folded = _fold(identifier)
    kind = next((k for hint, k in _KIND_HINTS if hint in folded), SensorKind.OTHER)
    # « chambre1-fenetre-2 » → « Chambre 1 fenêtre 2 »
    spaced = re.sub(r"(?<=[a-zA-Zéèê])(?=\d)", " ", identifier)
    words = [_ACCENTS.get(w.lower(), w) for w in re.split(r"[-_.\s]+", spaced) if w]
    name = " ".join(words)
    name = name[:1].upper() + name[1:] if name else identifier
    first = words[0] if words else ""
    room = " ".join([first, *(w for w in words[1:2] if w.isdigit())])
    room = room[:1].upper() + room[1:]
    # Un contact Zigbee vaut `true` quand il est fermé : 1 doit signifier « ouvert ».
    invert = _fold(prop) == "contact"
    return name, room, kind.value, invert
