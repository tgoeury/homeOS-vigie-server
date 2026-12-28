"""Orchestration asynchrone : boucles de fond autour du moteur synchrone.

Chaque boucle capture et journalise ses erreurs : une source en panne, un NAS éteint
ou une API météo muette dégradent un indicateur, jamais le service.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx
import structlog
from pydantic import ValidationError
from sqlalchemy import func, select
from vigie_core.explain import sensor_display_name
from vigie_core.features import WeatherPoint
from vigie_core.rules import describe, parse_rule, sensor_ids_of
from vigie_core.types import SensorRole

from vigie_edge import metrics
from vigie_edge.app_settings import AppSettings, load_app_settings, save_app_settings
from vigie_edge.bus import EventBus
from vigie_edge.chat.base import IncomingMessage
from vigie_edge.chat.commands import HELP, CommandHandler
from vigie_edge.chat.synology import SynologyChat
from vigie_edge.chat.telegram import (
    TelegramBot,
    TelegramError,
    alert_buttons,
    parse_callback,
    parse_update,
)
from vigie_edge.db.models import (
    Alert,
    ApiToken,
    AuditLog,
    Episode,
    Mode,
    Rule,
    Sensor,
    Setting,
    Source,
    Weather,
)
from vigie_edge.db.session import backup, make_engine, make_session_factory, migrate
from vigie_edge.profiles import ProfileResolver
from vigie_edge.security import Vault, create_token, hash_token
from vigie_edge.services.bundles import BundleStore
from vigie_edge.services.engine import Engine
from vigie_edge.settings import EdgeSettings
from vigie_edge.sources import HistoryTableSource, SourceConnector, build_source, parse_config

log = structlog.get_logger(__name__)

CATCH_UP_LAG_S = 6 * 3600.0
REFIT_PERIOD_S = 6 * 3600.0
WEATHER_PERIOD_S = 600.0
MAX_SEND_ATTEMPTS = 6
_OPEN_METEO_FIELDS = "temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation"
_RAIN_WORDS = ("pluie", "averse", "bruine", "orage", "neige", "rain", "shower", "drizzle", "snow")


PENDING_TTL_S = 600.0
AGENTS_TIMEOUT_S = 120.0
# Sans modèle, le service d'agents répond en quelques dizaines de millisecondes. On l'attend
# jusqu'à ce délai avant d'accuser réception : au-delà, c'est qu'un modèle travaille.
QUICK_REPLY_S = 0.8
WAITING_LOOKUP = "Un instant, je regarde…"  # réponse calculée à partir des données
WAITING_THINKING = "Un instant, je réfléchis…"  # un modèle de langage est consulté
_YES = {"oui", "o", "yes", "ok", "d'accord", "daccord", "vas-y", "confirme", "je confirme"}
_NO = {"non", "n", "no", "annule", "annuler", "stop"}


@dataclass(slots=True)
class PendingAction:
    """Action proposée par un agent, en attente du « oui » de la personne."""

    action: dict[str, Any]
    expires_at: float


@dataclass(slots=True)
class SourceStatus:
    ok: bool | None = None
    message: str = "en attente"
    last_seen: float | None = None


class Runtime:
    def __init__(self, cfg: EdgeSettings) -> None:
        self.cfg = cfg
        self.db = make_engine(cfg.db_path)
        migrate(self.db)
        self.sf = make_session_factory(self.db)
        self.vault = Vault.from_settings(cfg.secret_key, cfg.data_dir)
        self.bus = EventBus()
        with self.sf() as session:
            self._app_settings = load_app_settings(session, self.vault)
        self.engine = Engine(self.sf, lambda: self._app_settings, self.bus)
        self.commands = CommandHandler(self.engine, self.sf)
        self.profiles = ProfileResolver()
        self.source_status: dict[int, SourceStatus] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._source_tasks: dict[int, asyncio.Task[None]] = {}
        self._chat: SynologyChat | None = None
        self._send_after: dict[int, float] = {}
        self._pending_actions: dict[str, PendingAction] = {}
        self._telegram: TelegramBot | None = None
        self._telegram_changed = asyncio.Event()
        # Discussions qui ont écrit au bot sans être autorisées : proposées dans la page web.
        self.telegram_seen: dict[int, dict[str, Any]] = {}
        self.telegram_status: dict[str, Any] = {"ok": None, "message": "désactivé"}
        self._replies: set[asyncio.Task[Any]] = set()
        self._refit_needed = False
        self._ensure_bootstrap_token()
        self.engine.load()
        self.bundles = BundleStore(
            cfg.data_dir / "bundles", self.sf, self.engine, cfg.bundle_hmac_key
        )
        self.bundles.load()

    # ── paramètres ──────────────────────────────────────────────────────────
    @property
    def app_settings(self) -> AppSettings:
        return self._app_settings

    def update_app_settings(self, new: AppSettings) -> None:
        with self.sf() as session:
            save_app_settings(session, self.vault, new)
            session.commit()
        self._app_settings = new
        self._chat = None  # reconstruit au prochain envoi avec la nouvelle configuration
        self._telegram = None
        self._telegram_changed.set()  # la boucle d'interrogation repart avec le nouveau bot

    def _ensure_bootstrap_token(self) -> None:
        with self.sf() as session:
            if self.cfg.bootstrap_token:
                known = session.scalar(
                    select(ApiToken.id).where(
                        ApiToken.token_hash == hash_token(self.cfg.bootstrap_token)
                    )
                )
                if known is None:
                    create_token(session, "bootstrap", ["admin"], self.cfg.bootstrap_token)
                    session.commit()
            elif session.scalar(select(func.count(ApiToken.id))) == 0:
                token = create_token(session, "bootstrap", ["admin"])
                session.commit()
                # Affiché une seule fois : il n'est stocké que haché.
                print(
                    f"\n=== vigie — jeton administrateur initial ===\n{token}\n"
                    "Conservez-le : il ne sera plus affiché.\n",
                    file=sys.stderr,
                    flush=True,
                )

    # ── cycle de vie ────────────────────────────────────────────────────────
    async def start(self) -> None:
        self.bus.attach(asyncio.get_running_loop())
        if not self.cfg.background:
            return
        for loop in (
            self._flush_loop,
            self._tick_loop,
            self._notify_loop,
            self._telegram_loop,
            self._weather_loop,
            self._refit_loop,
            self._backup_loop,
        ):
            self._tasks.append(asyncio.create_task(loop(), name=loop.__name__))
        await self.restart_sources()

    async def stop(self) -> None:
        tasks = [*self._tasks, *self._source_tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Dernier point lu de chaque capteur : c'est de là que repartira le rattrapage.
        await asyncio.to_thread(self.engine.persist)
        if self._chat is not None:
            await self._chat.close()
        if self._telegram is not None:
            await self._telegram.close()
        self.db.dispose()

    async def _forever(self, name: str, period: float, step: Any) -> None:
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("loop.error", loop=name)
            await asyncio.sleep(period)

    async def _flush_loop(self) -> None:
        async def step() -> None:
            if self.engine.has_candidates():
                await asyncio.to_thread(self.engine.flush)

        await self._forever("flush", 0.5, step)

    async def _tick_loop(self) -> None:
        await self._forever("tick", 15.0, lambda: asyncio.to_thread(self.engine.tick))

    async def _refit_loop(self) -> None:
        last = time.time()

        async def step() -> None:
            nonlocal last
            if self._refit_needed or time.time() - last >= REFIT_PERIOD_S:
                self._refit_needed = False
                last = time.time()
                await asyncio.to_thread(self.engine.refit)
                self.bus.publish({"type": "model"})

        await self._forever("refit", 30.0, step)

    async def _backup_loop(self) -> None:
        async def step() -> None:
            folder = self.cfg.data_dir / "backups"
            dest = folder / f"vigie-{datetime.now():%Y%m%d}.db"
            if not dest.exists():
                await asyncio.to_thread(backup, self.db, dest)
                for old in sorted(folder.glob("vigie-*.db"))[:-7]:
                    old.unlink()

        await asyncio.sleep(3600)  # pas de sauvegarde d'une base tout juste créée
        await self._forever("backup", 3600.0, step)

    # ── sources ─────────────────────────────────────────────────────────────
    def build_connector(self, source_id: int) -> SourceConnector:
        with self.sf() as session:
            row = session.get(Source, source_id)
            if row is None:
                raise LookupError(f"source {source_id} inconnue")
            return build_source(parse_config(self.vault.decrypt(row.config_enc)))

    async def restart_sources(self) -> None:
        """Relance les tâches de collecte, après tout changement de source ou de capteur."""
        for task in self._source_tasks.values():
            task.cancel()
        await asyncio.gather(*self._source_tasks.values(), return_exceptions=True)
        self._source_tasks = {}
        if not self.cfg.background:
            return
        with self.sf() as session:
            rows = session.execute(select(Source.id, Source.name).where(Source.enabled)).all()
        for source_id, name in rows:
            self.source_status.setdefault(source_id, SourceStatus())
            self._source_tasks[source_id] = asyncio.create_task(
                self._run_source(source_id, name), name=f"source-{source_id}"
            )

    async def _run_source(self, source_id: int, name: str) -> None:
        status = self.source_status.setdefault(source_id, SourceStatus())
        backoff = 5.0
        while True:
            connector: SourceConnector | None = None
            try:
                connector = self.build_connector(source_id)
                if connector.mode == "poll":
                    await self._poll(source_id, name, connector, status)
                else:
                    await self._stream(source_id, name, connector, status)
                backoff = 5.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status.ok, status.message = False, str(exc) or exc.__class__.__name__
                self.engine.set_link(source_id, False)
                metrics.SOURCE_UP.labels(source=name).set(0)
                log.warning("source.error", source=name, error=status.message)
            finally:
                if connector is not None:
                    with contextlib.suppress(Exception):
                        await connector.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300.0)

    def _sensors_of(self, source_id: int) -> dict[str, Any]:
        return {
            rt.key: rt
            for rt in self.engine.sensors.values()
            if rt.source_id == source_id and rt.enabled
        }

    def _mark_ok(self, source_id: int, name: str, status: SourceStatus, seen: bool) -> None:
        self.engine.set_link(source_id, True)
        status.ok, status.message = True, "à jour"
        metrics.SOURCE_UP.labels(source=name).set(1)
        if seen:
            status.last_seen = time.time()
            metrics.SOURCE_LAST_SEEN.labels(source=name).set(status.last_seen)

    async def _drain(
        self, connector: SourceConnector, key: str, sensor_id: int, since: float
    ) -> int:
        """Lit tout l'historique d'une série depuis `since`, page par page."""
        transitions, cursor = 0, since
        # Entre deux pages, l'état en mémoire est celui d'un instant passé : le capteur est
        # marqué « en import » pour que ni tick ni règle ne s'appuient dessus.
        self.engine.set_importing(sensor_id, True)
        try:
            while True:
                page = await connector.fetch([key], cursor, 1000)
                if not page:
                    break
                transitions += await asyncio.to_thread(
                    self.engine.ingest_many, sensor_id, [(p.ts, p.value) for p in page]
                )
                cursor = page[-1].ts
                if len(page) < 1000:
                    break
        finally:
            self.engine.set_importing(sensor_id, False)
        return transitions

    async def _poll(
        self, source_id: int, name: str, connector: SourceConnector, status: SourceStatus
    ) -> None:
        while True:
            sensors = self._sensors_of(source_id)
            now = time.time()
            seen = False
            fresh = {}
            for key, rt in sensors.items():
                if now - rt.cursor > CATCH_UP_LAG_S:  # rattrapage : série par série
                    caught = await self._drain(connector, key, rt.id, rt.cursor)
                    self._refit_needed = self._refit_needed or caught > 0
                    seen = True
                else:
                    fresh[key] = rt
            if fresh:
                since = min(rt.cursor for rt in fresh.values())
                points = await connector.fetch(list(fresh), since, 1000)
                by_sensor: dict[int, list[tuple[float, Any]]] = {}
                for p in points:
                    rt = fresh.get(p.key)
                    if rt is not None and p.ts > rt.cursor:
                        by_sensor.setdefault(rt.id, []).append((p.ts, p.value))
                for sensor_id, pts in by_sensor.items():
                    await asyncio.to_thread(self.engine.ingest_many, sensor_id, pts)
                self.engine.mark_synced(rt.id for rt in fresh.values())
                seen = seen or bool(points)
            self._mark_ok(source_id, name, status, seen)
            await asyncio.sleep(connector.poll_s)

    async def _stream(
        self, source_id: int, name: str, connector: SourceConnector, status: SourceStatus
    ) -> None:
        sensors = self._sensors_of(source_id)
        if not sensors:
            self._mark_ok(source_id, name, status, False)
            await asyncio.sleep(3600)  # relancée par restart_sources() dès qu'un capteur arrive
            return
        await self.catch_up(source_id)
        # « À jour » une fois abonné : un broker injoignable ne doit pas l'être un instant.
        connector.on_ready = lambda: self._mark_ok(source_id, name, status, False)
        async for point in connector.stream(list(sensors)):
            rt = sensors.get(point.key)
            if rt is not None:
                await asyncio.to_thread(self.engine.receive, rt.id, point)
                self._mark_ok(source_id, name, status, True)
        raise ConnectionError("flux interrompu")

    async def catch_up(self, source_id: int) -> int:
        """Rattrape ce qu'une source temps réel a émis pendant que le service était arrêté.

        Un flux ne rejoue pas le passé : une fermeture manquée laisserait le capteur
        « ouvert » pendant des heures. Chaque capteur doté d'une source d'historique y
        relit donc ce qui suit son dernier point connu, avant que le flux ne reprenne.
        Un capteur sans source d'historique reste « non confirmé » jusqu'à son prochain
        message. Renvoie le nombre de transitions rattrapées.
        """
        with self.sf() as session:
            rows = session.execute(
                select(Sensor.id, Sensor.backfill_source_id, Sensor.backfill_key).where(
                    Sensor.source_id == source_id,
                    Sensor.enabled,
                    Sensor.backfill_source_id.is_not(None),
                )
            ).all()
        caught = 0
        connectors: dict[int, SourceConnector] = {}
        try:
            for sensor_id, history_id, key in rows:
                rt = self.engine.sensors.get(sensor_id)
                if rt is None or key is None or history_id is None or rt.state is None:
                    continue  # jamais importé : c'est le rôle de l'import initial
                try:
                    if history_id not in connectors:
                        connectors[history_id] = self.build_connector(history_id)
                    caught += await self._drain(connectors[history_id], key, sensor_id, rt.cursor)
                    self.engine.confirm(sensor_id)
                except Exception as exc:
                    log.warning("sensor.catch_up_failed", sensor_id=sensor_id, error=str(exc))
            caught += await asyncio.to_thread(self.engine.flush)
        finally:
            for connector in connectors.values():
                with contextlib.suppress(Exception):
                    await connector.close()
        if caught:
            self._refit_needed = True
            log.info("source.catch_up", source_id=source_id, transitions=caught)
        return caught

    async def backfill_sensor(self, sensor_id: int) -> int:
        """Importe l'historique initial d'un capteur depuis sa source d'historique."""
        with self.sf() as session:
            row = session.get(Sensor, sensor_id)
            if row is None:
                raise LookupError("capteur inconnu")
            source_id = row.backfill_source_id or row.source_id
            key = row.backfill_key or row.external_key
            live_source = row.source_id
        # Le flux temps réel est suspendu pendant l'import : un point d'aujourd'hui
        # ferait rejeter tout l'historique, plus ancien que l'état connu.
        task = self._source_tasks.pop(live_source, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        connector = self.build_connector(source_id)
        try:
            transitions = await self._drain(connector, key, sensor_id, 0.0)
            await asyncio.to_thread(self.engine.flush)
        finally:
            await connector.close()
            await self.restart_sources()
        self._refit_needed = True
        log.info("sensor.backfill", sensor_id=sensor_id, transitions=transitions)
        return transitions

    # ── météo ───────────────────────────────────────────────────────────────
    async def _weather_loop(self) -> None:
        await self._forever("weather", WEATHER_PERIOD_S, self.refresh_weather)

    async def refresh_weather(self) -> int:
        cfg = self._app_settings
        if cfg.weather.mode == "open_meteo":
            loc = cfg.location
            if loc.latitude is None or loc.longitude is None:
                return 0
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": loc.latitude,
                        "longitude": loc.longitude,
                        "current": _OPEN_METEO_FIELDS,
                    },
                )
                response.raise_for_status()
                current = response.json()["current"]
            point = WeatherPoint(
                ts=time.time(),
                temp_c=current.get("temperature_2m"),
                humidity=current.get("relative_humidity_2m"),
                wind_speed=current.get("wind_speed_10m"),
                raining=(current.get("precipitation") or 0) > 0,
            )
            return await asyncio.to_thread(self.engine.add_weather, [point], "open_meteo")

        if cfg.weather.mode == "source" and cfg.weather.source_id is not None:
            connector = self.build_connector(cfg.weather.source_id)
            try:
                if not isinstance(connector, HistoryTableSource):
                    raise TypeError("la météo ne peut venir que d'une source à historique")
                points = await _weather_from_series(connector, cfg, self.engine.latest_weather_ts())
            finally:
                await connector.close()
            return await asyncio.to_thread(self.engine.add_weather, points, "source")
        return 0

    # ── chat ────────────────────────────────────────────────────────────────
    def chat(self) -> SynologyChat | None:
        cfg = self._app_settings.synology
        if not cfg.enabled or not cfg.incoming_url:
            return None
        if self._chat is None:
            self._chat = SynologyChat(cfg)
        return self._chat

    def telegram(self) -> TelegramBot | None:
        cfg = self._app_settings.telegram
        if not cfg.enabled or not cfg.bot_token:
            return None
        if self._telegram is None:
            self._telegram = TelegramBot(cfg)
        return self._telegram

    async def handle_chat(self, message: IncomingMessage, *, defer: bool = False) -> str:
        """Répond à un message entrant.

        Ordre : confirmation d'une action en attente, puis chemin déterministe, puis agents.
        Avec `defer`, la réponse des agents (lente sur un modèle local) est publiée plus
        tard dans le canal, et un accusé de réception est renvoyé tout de suite.
        """
        key = f"{message.connector}:{message.user}"
        if message.profile_id is None:
            message = replace(message, profile_id=await self.profile_of(message))
        confirmation = await self._resolve_pending(key, message)
        if confirmation is not None:
            return confirmation
        reply = await asyncio.to_thread(
            self.commands.handle, message.user, message.text, profile_id=message.profile_id
        )
        if reply.handled:
            return reply.text
        if not self.cfg.agents_url:
            return "Je n'ai pas compris.\n" + HELP
        if defer and self.chat() is not None:
            answer = asyncio.create_task(self._ask_agents(key, message))
            # Le service d'agents ne dit qu'à la fin s'il a consulté un modèle : on lui laisse
            # le temps de répondre sans modèle, et l'accusé de réception le reflète.
            done, _ = await asyncio.wait({answer}, timeout=QUICK_REPLY_S)
            thinking = not done or answer.exception() is not None or answer.result()[1]
            for task in (answer, asyncio.create_task(self._reply_later(answer))):
                self._replies.add(task)
                task.add_done_callback(self._replies.discard)
            return WAITING_THINKING if thinking else WAITING_LOOKUP
        text, _ = await self._ask_agents(key, message)
        return text

    async def profile_of(self, message: IncomingMessage) -> str | None:
        """Profil homeOS de l'auteur : par son pseudo Synology Chat. Telegram : aucun."""
        if message.connector != "synology":
            return None
        return await asyncio.to_thread(self.profiles.synology, message.user)

    async def _reply_later(self, answer: asyncio.Task[tuple[str, bool]]) -> None:
        try:
            text, _ = await answer
        except Exception as exc:
            log.warning("chat.reply_failed", error=str(exc) or exc.__class__.__name__)
            return
        chat = self.chat()
        if chat is not None:
            try:
                await chat.send(text)
            except Exception as exc:
                log.warning("chat.reply_failed", error=str(exc))

    async def _resolve_pending(self, key: str, message: IncomingMessage) -> str | None:
        pending = self._pending_actions.get(key)
        if pending is None:
            return None
        if time.time() > pending.expires_at:
            del self._pending_actions[key]
            return None
        word = message.text.strip().lower().rstrip(" .!")
        if word in _NO:
            del self._pending_actions[key]
            return "Annulé."
        if word not in _YES:
            return None  # autre message : la proposition reste en attente
        del self._pending_actions[key]
        return await asyncio.to_thread(self._execute, pending.action, message.user)

    def _execute(self, action: dict[str, Any], user: str) -> str:
        """Exécute une action confirmée. Tout est revalidé ici : l'agent n'a fait que proposer."""
        if action["type"] == "set_away":
            command = "/mode absent on" if action["active"] else "/mode absent off"
            return self.commands.handle(user, command).text
        definition = parse_rule(action["definition"])  # v1 des agents → v2
        with self.sf() as session:
            names = dict(session.execute(select(Sensor.id, Sensor.name)).tuples().all())
            if not sensor_ids_of(definition) <= set(names):
                return "Cette règle vise un capteur qui n'existe plus. Rien n'a été créé."
            now = time.time()
            session.add(
                Rule(
                    name=str(action["name"])[:160],
                    definition=definition.model_dump(mode="json"),
                    created_by=f"chat:{user}",
                    created_at=now,
                )
            )
            session.add(
                AuditLog(
                    ts=now, actor=f"chat:{user}", action="rule.create", detail={"via": "agents"}
                )
            )
            session.commit()
        self.engine.reload_rules()
        return f"Règle créée : {describe(definition, names)}."

    def build_agent_context(self) -> dict[str, Any]:
        """Ce que les agents peuvent savoir du logement. vigie_agents ne rappelle jamais l'edge."""
        now = time.time()
        since = now - 86400
        with self.sf() as session:
            names = {
                sensor_id: sensor_display_name(name, room)
                for sensor_id, name, room in session.execute(
                    select(Sensor.id, Sensor.name, Sensor.room)
                ).all()
            }
            descriptions = dict(
                session.execute(select(Sensor.id, Sensor.description)).tuples().all()
            )
            episodes = session.execute(
                select(Episode.sensor_id, Episode.start_ts, Episode.end_ts)
                .where(Episode.start_ts >= since)
                .order_by(Episode.start_ts.desc())
                .limit(80)
            ).all()
            alerts = list(
                session.scalars(
                    select(Alert).where(Alert.ts >= since).order_by(Alert.ts.desc()).limit(20)
                )
            )
            modes = list(session.scalars(select(Mode.name).where(Mode.active)))
            weather = session.scalars(select(Weather).order_by(Weather.ts.desc()).limit(1)).first()

        def alert_ctx(a: Alert) -> dict[str, Any]:
            return {
                "id": a.id,
                "sensor_name": names.get(a.sensor_id, "?"),
                "ts": a.ts,
                "reason": a.reason,
                "status": a.status,
                "message": a.message,
            }

        waiting = next(
            (a for a in alerts if a.reason == "ml" and a.status in ("pending", "sent", "reminded")),
            None,
        )
        fresh = weather is not None and now - weather.ts < 3 * 3600
        return {
            "now": now,
            "timezone": self._app_settings.location.timezone,
            "sensors": [
                {
                    "id": rt.id,
                    "name": rt.label,
                    "room": rt.room,
                    "kind": rt.kind.value,
                    "state": rt.state,
                    "state_since": rt.state_since,
                    "value_type": rt.value_type,
                    "category": rt.category,
                    "unit": rt.unit,
                    "value": rt.value,
                    "value_ts": rt.value_ts,
                    "description": descriptions.get(rt.id, ""),
                }
                for rt in sorted(self.engine.sensors.values(), key=lambda r: r.label.lower())
                if rt.enabled
                and rt.value_type != "message"
                and (rt.role != SensorRole.CONTEXT or rt.numeric)
            ],
            "episodes": [
                {"sensor_name": names.get(sid, "?"), "start_ts": start, "end_ts": end}
                for sid, start, end in episodes
            ],
            "alerts": [alert_ctx(a) for a in alerts],
            "pending_alert": alert_ctx(waiting) if waiting else None,
            "active_modes": modes,
            "outdoor_temp_c": weather.temp_c if weather is not None and fresh else None,
            "raining": weather.raining if weather is not None and fresh else None,
        }

    def _agents_auth(self) -> dict[str, str]:
        token = self.cfg.agents_token
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _call_agents(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(
            timeout=AGENTS_TIMEOUT_S, headers=self._agents_auth()
        ) as client:
            response = await client.post(
                self.cfg.agents_url.rstrip("/") + "/v1/interpret", json=payload
            )
            response.raise_for_status()
            result: dict[str, Any] = response.json()
            return result

    async def _ask_agents(self, key: str, message: IncomingMessage) -> tuple[str, bool]:
        """Réponse des agents, et si un modèle de langage a servi à la produire."""
        llm = self._app_settings.llm
        payload = {
            "user": message.user,
            "text": message.text,
            "context": await asyncio.to_thread(self.build_agent_context),
            "default_model": llm.default_model,
            "routes": llm.routes,
        }
        try:
            result = await self._call_agents(payload)
        except Exception as exc:
            log.warning("agents.unavailable", error=str(exc) or exc.__class__.__name__)
            return "L'assistant est indisponible pour le moment.\n" + HELP, False
        return await self._apply_agents(key, message, result), bool(result.get("models"))

    async def _apply_agents(
        self, key: str, message: IncomingMessage, result: dict[str, Any]
    ) -> str:
        """Exécute ce que les agents proposent ; les actions engageantes attendent un « oui »."""
        reply = str(result.get("reply") or HELP)
        action = result.get("action")
        if not action:
            return reply
        if action.get("type") == "answer_alert":
            # Répondre à une alerte n'a pas d'effet irréversible : un nouveau label la corrige.
            await asyncio.to_thread(
                self.engine.answer_alert,
                int(action["alert_id"]),
                str(action["value"]),
                source="chat",
                user=message.user,
                profile_id=message.profile_id,
            )
            return reply
        if action.get("type") == "propose_rule":
            try:
                parse_rule(action.get("definition"))
            except ValidationError:
                return "L'assistant a proposé une règle invalide. Rien n'a été créé."
        elif action.get("type") != "set_away":
            return reply
        # Création de règle, changement de mode : rien ne se fait sans un « oui ».
        self._pending_actions[key] = PendingAction(action, time.time() + PENDING_TTL_S)
        return f"{reply}\nConfirmez par « oui » ou « non »."

    async def agents_status(self) -> dict[str, Any]:
        if not self.cfg.agents_url:
            return {"configured": False, "reachable": False, "default_model": "", "providers": []}
        try:
            async with httpx.AsyncClient(timeout=5.0, headers=self._agents_auth()) as client:
                response = await client.get(self.cfg.agents_url.rstrip("/") + "/v1/status")
                response.raise_for_status()
                return {"configured": True, "reachable": True, **response.json()}
        except Exception:
            return {"configured": True, "reachable": False, "default_model": "", "providers": []}

    async def _notify_loop(self) -> None:
        queue = self.bus.subscribe()
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    event = await asyncio.wait_for(queue.get(), timeout=5.0)
                    if event.get("type") != "alert":
                        continue
                try:
                    await self.deliver_pending()
                except Exception:
                    log.exception("loop.error", loop="notify")
        finally:
            self.bus.unsubscribe(queue)

    async def _send_alert(
        self, alert_id: int, reason: str, text: str, severity: str = "threat"
    ) -> list[str]:
        """Envoie une alerte sur chaque canal configuré. Renvoie les erreurs ; [] = au moins un
        canal l'a reçue, ou aucun canal n'est configuré."""
        channels: list[tuple[str, Any]] = []
        if (synology := self.chat()) is not None:
            channels.append(("synology", lambda: synology.send(text)))
        if (bot := self.telegram()) is not None:
            # Un rappel n'attend rien : pas de bouton.
            buttons = alert_buttons(alert_id, reason) if severity == "threat" else None
            channels.append(("telegram", lambda: bot.send(text, buttons)))
        errors: list[str] = []
        for name, send in channels:
            try:
                await send()
            except Exception as exc:
                errors.append(f"{name} : {str(exc) or exc.__class__.__name__}")
                metrics.NOTIFY_FAILURES.labels(connector=name).inc()
        if channels and len(errors) == len(channels):
            return errors
        return []

    def _has_channel(self) -> bool:
        return self.chat() is not None or self.telegram() is not None

    async def deliver_pending(self) -> int:
        """Remet aux canaux de chat les alertes en attente d'envoi. Renvoie le nombre d'envois
        réussis. Une alerte est remise si au moins un canal l'a reçue."""
        now = time.time()
        with self.sf() as session:
            pending = session.execute(
                select(
                    Alert.id,
                    Alert.message,
                    Alert.status,
                    Alert.attempts,
                    Alert.reason,
                    Alert.severity,
                )
                .where(Alert.delivery == "pending")
                .order_by(Alert.id)
            ).all()
        has_channel = self._has_channel()
        sent = 0
        for alert_id, message, status, attempts, reason, severity in pending:
            if self._send_after.get(alert_id, 0.0) > now:
                continue
            outcome = "skipped"
            if has_channel:
                text = ("Relance — " if status == "reminded" else "") + message
                errors = await self._send_alert(alert_id, reason, text, severity)
                if not errors:
                    outcome = "done"
                    sent += 1
                else:
                    log.warning("notify.failed", alert_id=alert_id, error=" ; ".join(errors))
                    if attempts + 1 < MAX_SEND_ATTEMPTS:
                        self._send_after[alert_id] = now + min(300.0, 5.0 * 2**attempts)
                        outcome = "pending"
                    else:
                        outcome = "failed"
            with self.sf() as session:
                alert = session.get(Alert, alert_id)
                if alert is None:
                    continue
                alert.attempts = attempts + (1 if has_channel else 0)
                alert.delivery = outcome
                if outcome != "pending":
                    # Même sans canal de chat, l'alerte suit son cycle : elle reste
                    # visible et classable dans la SPA.
                    self._send_after.pop(alert_id, None)
                    if alert.status == "pending":
                        alert.status, alert.sent_at = "sent", now
                    elif alert.status == "reminded":
                        alert.reminded_at = now
                session.commit()
        return sent

    # ── Telegram ────────────────────────────────────────────────────────────
    async def _telegram_loop(self) -> None:
        """Interrogation longue de Telegram. Repart dès que les paramètres changent."""
        backoff = 5.0
        while True:
            self._telegram_changed.clear()
            bot = self.telegram()
            if bot is None:
                self.telegram_status = {"ok": None, "message": "désactivé"}
                await self._telegram_changed.wait()
                continue
            try:
                if not bot.username:
                    await bot.get_me()
                await self.poll_telegram(bot)
                self.telegram_status = {"ok": True, "message": f"connecté (@{bot.username})"}
                backoff = 5.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.telegram_status = {"ok": False, "message": str(exc) or type(exc).__name__}
                log.warning("telegram.error", error=self.telegram_status["message"])
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._telegram_changed.wait(), timeout=backoff)
                backoff = min(backoff * 2, 300.0)

    async def poll_telegram(self, bot: TelegramBot, timeout: int = 25) -> int:
        """Un cycle d'interrogation. Renvoie le nombre de mises à jour traitées."""
        with self.sf() as session:
            row = session.get(Setting, "telegram.offset")
            offset = int(row.value) if row else 0
        updates = await bot.get_updates(offset, timeout=timeout)
        for raw in updates:
            offset = max(offset, int(raw["update_id"]) + 1)
            update = parse_update(raw, bot.username)
            if update is None:
                continue
            if update.chat_id not in bot.chat_ids:
                self.telegram_seen[update.chat_id] = {
                    "chat_id": update.chat_id,
                    "title": update.chat_title or update.user,
                    "seen_at": time.time(),
                }
                continue
            if update.callback_id is not None:
                await self._telegram_button(bot, update)
            elif update.text:
                task = asyncio.create_task(self._telegram_message(bot, update))
                self._replies.add(task)
                task.add_done_callback(self._replies.discard)
        if updates:
            with self.sf() as session:
                row = session.get(Setting, "telegram.offset")
                if row is None:
                    session.add(Setting(key="telegram.offset", value=str(offset)))
                else:
                    row.value = str(offset)
                session.commit()
        return len(updates)

    async def _telegram_message(self, bot: TelegramBot, update: Any) -> None:
        message = IncomingMessage("telegram", update.user, update.text)
        try:
            with contextlib.suppress(TelegramError):
                await bot.typing(update.chat_id)
            reply = await self.handle_chat(message)
            await bot.send_to(update.chat_id, reply)
        except Exception as exc:
            log.warning("telegram.reply_failed", error=str(exc))

    async def _telegram_button(self, bot: TelegramBot, update: Any) -> None:
        parsed = parse_callback(update.callback_data or "")
        if parsed is None:
            await bot.answer_callback(update.callback_id, "Action inconnue")
            return
        alert_id, verdict = parsed
        value = None if verdict == "seen" else verdict
        alert = await asyncio.to_thread(
            self.engine.answer_alert, alert_id, value, source="chat", user=update.user
        )
        if alert is None:
            await bot.answer_callback(update.callback_id, "Alerte introuvable")
            return
        word = {"normal": "✅ normal", "abnormal": "🚨 anormal", "seen": "👁 vu"}[verdict]
        await bot.answer_callback(update.callback_id, f"Noté : {word}")
        if update.message_id is not None:
            text = update.message_text.removesuffix(" Normal ou anormal ?")
            with contextlib.suppress(TelegramError):
                await bot.close_buttons(
                    update.chat_id, update.message_id, f"{text}\n— {word} ({update.user})"
                )


async def _weather_from_series(
    connector: HistoryTableSource, cfg: AppSettings, since: float
) -> list[WeatherPoint]:
    """Assemble des relevés météo à partir de séries distinctes (une par grandeur)."""
    w = cfg.weather

    async def series(key: str) -> list[tuple[float, Any]]:
        out: list[tuple[float, Any]] = []
        if not key:
            return out
        cursor = since
        while True:
            page = await connector.fetch([key], cursor, 1000)
            out.extend((p.ts, p.value) for p in page)
            if len(page) < 1000:
                return out
            cursor = page[-1].ts

    temps = await series(w.temperature_key)
    others = {
        "humidity": await series(w.humidity_key),
        "wind": await series(w.wind_speed_key),
        "sky": await series(w.sky_key),
    }
    index = dict.fromkeys(others, 0)
    last: dict[str, Any] = dict.fromkeys(others)
    points: list[WeatherPoint] = []
    for ts, raw in temps:
        for name, values in others.items():
            while index[name] < len(values) and values[index[name]][0] <= ts:
                last[name] = values[index[name]][1]
                index[name] += 1
        sky = str(last["sky"]).lower() if last["sky"] is not None else None
        points.append(
            WeatherPoint(
                ts=ts,
                temp_c=_number(raw),
                humidity=_number(last["humidity"]),
                wind_speed=_number(last["wind"]),
                raining=any(word in sky for word in _RAIN_WORDS) if sky is not None else None,
            )
        )
    return points


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
