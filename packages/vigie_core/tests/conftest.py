"""Jeu synthétique déterministe : un logement régulier, sans aucune donnée réelle."""

import pytest
from core_fixtures import DOOR, QUIET, WINDOW, local_ts
from vigie_core.history import HouseHistory
from vigie_core.types import SensorKind, SensorRole


@pytest.fixture
def house() -> HouseHistory:
    """28 jours : une fenêtre aérée chaque matin, une porte utilisée matin et soir."""
    history = HouseHistory()
    history.set_sensor(WINDOW, SensorKind.WINDOW, SensorRole.TARGET)
    history.set_sensor(DOOR, SensorKind.DOOR_EXTERIOR, SensorRole.TARGET)
    history.set_sensor(QUIET, SensorKind.WINDOW, SensorRole.TARGET)
    window, door = [], []
    for day in range(1, 29):
        window.append((local_ts(day, 8.0), local_ts(day, 8.5)))  # aération de 30 min
        for hour in (7.5, 8.75, 18.0, 18.5):
            door.append((local_ts(day, hour), local_ts(day, hour) + 20))
    history.load(WINDOW, window, first_seen=local_ts(1, 0))
    history.load(DOOR, door, first_seen=local_ts(1, 0))
    history.load(QUIET, [], first_seen=local_ts(1, 0))
    return history
