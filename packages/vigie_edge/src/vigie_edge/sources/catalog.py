"""Catalogue des capteurs domotiques courants, indexé par nom de propriété.

Zigbee2MQTT nomme ses propriétés de façon standard (`contact`, `occupancy`, `smoke`,
`temperature`…), et la base homeOS reprend ces noms en fin de clé (`sensor.frigo.temperature`).
Le catalogue dit, pour chacune, ce qu'elle est et comment la suivre :

- `category` : ouverture, présence, sécurité, éclairage, environnement, énergie ;
- `value_type` : binaire (état 0/1, règles et modèle) ou mesure (règles seulement) ;
- `kind` : la colonne de type du schéma de features v1 où le capteur se range. Les types
  nouveaux n'ajoutent pas de colonne : un changement de schéma imposerait de réentraîner
  et rendrait les bundles installés incompatibles.

Une propriété absente du catalogue n'est pas proposée à la découverte : elle reste
accessible par le paramétrage manuel.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from vigie_core.types import SensorKind, SensorRole

Category = Literal[
    "opening", "presence", "security", "light", "environment", "energy", "service", "other"
]

CATEGORY_LABELS: dict[str, str] = {
    "opening": "Ouvertures",
    "presence": "Présence",
    "security": "Sécurité",
    "light": "Éclairage",
    "environment": "Environnement",
    "energy": "Énergie",
    "service": "Services",
    "other": "Autre",
}


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    label: str
    category: Category
    value_type: Literal["binary", "numeric"]
    kind: SensorKind = SensorKind.OTHER
    role: SensorRole = SensorRole.TARGET
    unit: str = ""
    invert: bool = False


def _security(label: str) -> CatalogEntry:
    # Hors du modèle et des modes : une règle de menace est créée avec le capteur.
    return CatalogEntry(label, "security", "binary")


def _measure(label: str, category: Category, unit: str) -> CatalogEntry:
    return CatalogEntry(label, category, "numeric", unit=unit)


CATALOG: dict[str, CatalogEntry] = {
    # Ouvertures : un contact Zigbee vaut `true` quand il est fermé.
    "contact": CatalogEntry("Ouverture", "opening", "binary", invert=True),
    # Présence : même mécanique d'habitudes que les ouvertures.
    "occupancy": CatalogEntry("Présence", "presence", "binary", SensorKind.MOTION),
    "presence": CatalogEntry("Présence", "presence", "binary", SensorKind.MOTION),
    "vibration": CatalogEntry("Vibration", "presence", "binary", SensorKind.MOTION),
    # Sécurité : alerte systématique.
    "smoke": _security("Détecteur de fumée"),
    "carbon_monoxide": _security("Détecteur de monoxyde de carbone"),
    "gas": _security("Détecteur de gaz"),
    "water_leak": _security("Détecteur de fuite d'eau"),
    "sos": _security("Bouton d'urgence"),
    # Éclairage : contexte pour les autres capteurs.
    "illuminance": _measure("Luminosité", "light", "lx"),
    "illuminance_lux": _measure("Luminosité", "light", "lx"),
    # Environnement.
    "temperature": _measure("Température", "environment", "°C"),
    "local_temperature": _measure("Température", "environment", "°C"),
    "humidity": _measure("Humidité", "environment", "%"),
    "soil_moisture": _measure("Humidité du sol", "environment", "%"),
    "pressure": _measure("Pression", "environment", "hPa"),
    "co2": _measure("CO₂", "environment", "ppm"),
    "voc": _measure("Composés organiques volatils", "environment", "ppb"),
    "pm25": _measure("Particules fines PM2,5", "environment", "µg/m³"),
    "formaldehyd": _measure("Formaldéhyde", "environment", "mg/m³"),
    # Énergie.
    "power": _measure("Puissance", "energy", "W"),
    "energy": _measure("Énergie consommée", "energy", "kWh"),
    "current": _measure("Courant", "energy", "A"),
}

# Une lampe ou une prise publie `state` (ON / OFF) : éclairage, en contexte.
LIGHT_STATE = CatalogEntry(
    "Lumière allumée", "light", "binary", SensorKind.OTHER, role=SensorRole.CONTEXT
)
SWITCH_STATE = CatalogEntry(
    "Appareil allumé", "energy", "binary", SensorKind.OTHER, role=SensorRole.CONTEXT
)


def lookup(prop: str, parent_type: str = "") -> CatalogEntry | None:
    """Entrée du catalogue pour une propriété ; `parent_type` : type Zigbee2MQTT englobant."""
    if prop == "state":
        if parent_type == "light":
            return LIGHT_STATE
        if parent_type == "switch":
            return SWITCH_STATE
        return None
    return CATALOG.get(prop)


def entry_for_key(key: str) -> CatalogEntry | None:
    """Entrée du catalogue d'après la clé d'un capteur : `appareil/smoke` (Zigbee2MQTT),
    `sensor_cuisine_water_leak` (série homeOS). La propriété la plus longue l'emporte."""
    for prop in sorted(CATALOG, key=len, reverse=True):
        if key == prop or any(key.endswith(sep + prop) for sep in ("/", ".", "_")):
            return CATALOG[prop]
    return None
