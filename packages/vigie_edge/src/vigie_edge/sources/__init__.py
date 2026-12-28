"""Connecteurs de sources de données."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter

from vigie_edge.sources.base import (
    SECRET_FIELDS,
    ConnectionReport,
    DatasetteConfig,
    DiscoveredSeries,
    MqttTopicsConfig,
    MqttZ2MConfig,
    RawPoint,
    SourceConfig,
    SourceConnector,
    SqliteFileConfig,
)
from vigie_edge.sources.history_table import DatasetteSource, HistoryTableSource, SqliteFileSource
from vigie_edge.sources.mqtt_topics import MqttTopicsSource
from vigie_edge.sources.mqtt_z2m import MqttZ2MSource

_ADAPTER: TypeAdapter[SourceConfig] = TypeAdapter(SourceConfig)


def parse_config(data: dict[str, Any]) -> SourceConfig:
    return _ADAPTER.validate_python(data)


def build_source(config: SourceConfig) -> SourceConnector:
    if isinstance(config, DatasetteConfig):
        return DatasetteSource(config)
    if isinstance(config, SqliteFileConfig):
        return SqliteFileSource(config)
    if isinstance(config, MqttTopicsConfig):
        return MqttTopicsSource(config)
    return MqttZ2MSource(config)


__all__ = [
    "SECRET_FIELDS",
    "ConnectionReport",
    "DatasetteConfig",
    "DatasetteSource",
    "DiscoveredSeries",
    "HistoryTableSource",
    "MqttTopicsConfig",
    "MqttTopicsSource",
    "MqttZ2MConfig",
    "MqttZ2MSource",
    "RawPoint",
    "SourceConfig",
    "SourceConnector",
    "SqliteFileConfig",
    "SqliteFileSource",
    "build_source",
    "parse_config",
]
