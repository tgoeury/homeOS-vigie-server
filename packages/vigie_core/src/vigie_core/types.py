"""Énumérations partagées."""

from enum import StrEnum


class SensorKind(StrEnum):
    DOOR_EXTERIOR = "door_exterior"
    DOOR_INTERIOR = "door_interior"
    WINDOW = "window"
    MOTION = "motion"
    OTHER = "other"


class SensorRole(StrEnum):
    """`target` : capteur surveillé ; `context` : simple contexte pour les autres."""

    TARGET = "target"
    CONTEXT = "context"
    BOTH = "both"


class ObservationKind(StrEnum):
    TRANSITION = "transition"
    TICK = "tick"


class LabelValue(StrEnum):
    NORMAL = "normal"
    ABNORMAL = "abnormal"
