"""Sources adossées au schéma du data_broker homeOS : tables `cache` et `history`.

Deux transports pour le même SQL : Datasette (HTTP) et fichier SQLite monté en lecture
seule. Toutes les requêtes sont servies par l'index `(name, ts)` — égalité sur `name`,
plage sur `ts` — car Datasette impose une limite de temps d'environ une seconde.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

import httpx
from vigie_core.signal import normalize, to_float

from vigie_edge.sources.base import (
    ConnectionReport,
    DatasetteConfig,
    DiscoveredSeries,
    RawPoint,
    SqliteFileConfig,
    suggest,
)
from vigie_edge.sources.catalog import lookup

STALE_AFTER_S = 14 * 86400
PAGE = 1000  # plafond de lignes par réponse de Datasette


class HistoryTableSource:
    mode: Literal["poll", "stream"] = "poll"
    poll_s: float = 15.0
    on_ready: Callable[[], None] | None = None  # réservé aux flux
    history_table = "history"
    cache_table = "cache"

    async def _query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def close(self) -> None:
        return None

    async def test(self) -> ConnectionReport:
        try:
            await self._query("select 1 as ok", {})
            rows = await self._query(f"select count(*) as n from {self.cache_table}", {})
        except Exception as exc:
            return ConnectionReport(False, f"Connexion impossible : {exc}")
        return ConnectionReport(True, "Connexion établie", {"cache_keys": rows[0]["n"]})

    async def discover(self) -> list[DiscoveredSeries]:
        """Séries candidates, lues dans la table `cache` (petite) : états binaires, et mesures
        dont la propriété figure au catalogue."""
        rows = await self._query(f"select * from {self.cache_table} order by key", {})
        now = time.time()
        found: list[DiscoveredSeries] = []
        for row in rows:
            try:
                value = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            key = str(row["key"])
            parts = key.split(".")
            identifier = parts[1] if len(parts) >= 3 else key
            prop = parts[-1]
            entry = lookup(prop)
            measure = to_float(value) if not isinstance(value, bool) else None
            if isinstance(value, bool):
                if entry is not None and entry.value_type != "binary":
                    continue
            elif measure is None or entry is None or entry.value_type != "numeric":
                continue
            name, room, kind, invert = suggest(identifier, prop)
            if entry is not None and entry.category != "opening":
                kind, invert = entry.kind.value, entry.invert
                if entry.value_type == "numeric":
                    name = f"{name} — {entry.label.lower()}"
            series = key.replace(".", "_")
            has_history = bool(
                await self._query(
                    f"select 1 as x from {self.history_table} where name = :n limit 1",
                    {"n": series},
                )
            )
            updated = float(row["updated_at"]) if row["updated_at"] is not None else None
            source = str(row["source"] or "")
            found.append(
                DiscoveredSeries(
                    key=series,
                    label=key,
                    suggested_name=name,
                    suggested_room=room,
                    suggested_kind=kind,
                    suggested_invert=invert,
                    current_state=normalize(value, invert) if measure is None else None,
                    last_update=updated,
                    stale=updated is None or now - updated > STALE_AFTER_S,
                    has_history=has_history,
                    device_hint=source.rsplit("·", 1)[-1].strip() if "·" in source else "",
                    prop=prop,
                    category=entry.category if entry else "opening",
                    value_type="numeric" if measure is not None else "binary",
                    unit=str(row.get("unit") or (entry.unit if entry else "")),
                    type_label=entry.label if entry else "Ouverture",
                    suggested_role=entry.role.value if entry else "target",
                    current_value=measure,
                )
            )
        return found

    async def list_series(self, prefix: str = "") -> list[str]:
        """Noms des séries de `history`, par bonds d'index (un DISTINCT balaierait tout)."""
        sql = f"""
            with recursive s(name) as (
              select min(name) from {self.history_table} where name >= :p
              union all
              select (select min(name) from {self.history_table} where name > s.name)
              from s where s.name is not null
            )
            select name from s where name is not null and name >= :p and name < :q limit 1000
        """
        rows = await self._query(sql, {"p": prefix, "q": prefix + "￿" if prefix else "￿"})
        return [str(r["name"]) for r in rows]

    async def fetch(self, keys: list[str], since: float, limit: int = PAGE) -> list[RawPoint]:
        if not keys:
            return []
        if len(keys) == 1:
            sql = (
                f"select name, ts, value from {self.history_table} "
                "where name = :k0 and ts > :since order by ts limit :lim"
            )
        else:
            marks = ", ".join(f":k{i}" for i in range(len(keys)))
            sql = (
                f"select name, ts, value from {self.history_table} "
                f"where name in ({marks}) and ts > :since order by ts limit :lim"
            )
        params: dict[str, Any] = {f"k{i}": k for i, k in enumerate(keys)}
        params.update(since=since, lim=limit)
        rows = await self._query(sql, params)
        return [RawPoint(str(r["name"]), float(r["ts"]), r["value"]) for r in rows]

    async def fetch_all(self, key: str, since: float = 0.0) -> AsyncIterator[list[RawPoint]]:
        """Historique complet d'une série, page par page."""
        cursor = since
        while True:
            page = await self.fetch([key], cursor, PAGE)
            if not page:
                return
            yield page
            cursor = page[-1].ts
            if len(page) < PAGE:
                return

    async def latest(self, key: str) -> RawPoint | None:
        rows = await self._query(
            f"select name, ts, value from {self.history_table} "
            "where name = :k order by ts desc limit 1",
            {"k": key},
        )
        return (
            RawPoint(str(rows[0]["name"]), float(rows[0]["ts"]), rows[0]["value"]) if rows else None
        )

    def stream(self, keys: list[str]) -> AsyncIterator[RawPoint]:
        raise NotImplementedError("source interrogée : utiliser fetch()")


class DatasetteSource(HistoryTableSource):
    def __init__(self, config: DatasetteConfig) -> None:
        url = config.base_url.rstrip("/")
        self._url = (url[:-5] if url.endswith(".json") else url) + ".json"
        headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}
        self._client = httpx.AsyncClient(headers=headers, timeout=10.0)
        self.poll_s = config.poll_s
        self.history_table = config.history_table
        self.cache_table = config.cache_table

    async def _query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        query = {"sql": " ".join(sql.split()), "_shape": "array", **params}
        response = await self._client.get(self._url, params=query)
        if response.status_code in (401, 403):
            raise PermissionError("jeton Datasette refusé")
        if response.status_code == 400:
            raise RuntimeError(f"requête refusée par Datasette : {response.text[:200]}")
        response.raise_for_status()
        rows: list[dict[str, Any]] = response.json()
        return rows

    async def close(self) -> None:
        await self._client.aclose()


class SqliteFileSource(HistoryTableSource):
    def __init__(self, config: SqliteFileConfig) -> None:
        self._path = config.path
        self.poll_s = config.poll_s
        self.history_table = config.history_table
        self.cache_table = config.cache_table

    def _run(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    async def _query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._run, sql, params)
