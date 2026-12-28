"""Moteur de décision : du point brut à l'alerte.

    point brut → normalisation → debounce → évènement / épisode
               → observation (features + score) → override > règle > ML → alerte

Le moteur est synchrone et protégé par un verrou : un seul fil écrit dans la base à la
fois. Il n'appelle ni le réseau, ni le lab, ni un LLM. Les alertes sont déposées en base
avec `delivery = pending` ; c'est le notificateur (asynchrone) qui les remet au chat.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from vigie_core.baseline import BaselineScorer, ScoreResult, baseline_raw
from vigie_core.bundle import BundleScorer
from vigie_core.explain import (
    alert_text,
    format_duration,
    format_measure,
    rule_alert_text,
    sensor_display_name,
    sensor_line,
    state_label,
)
from vigie_core.features import (
    SCHEMA_VERSION,
    Site,
    WeatherPoint,
    WeatherSeries,
    as_dict,
    compute_features,
)
from vigie_core.habit import HabitProfile
from vigie_core.history import HouseHistory
from vigie_core.rules import (
    Heard,
    RuleContext,
    RuleSpec,
    RuleTracker,
    SensorSnapshot,
    WeatherNow,
    measure_sensor_ids,
    parse_rule,
    sensor_ids_of,
    silent_witnesses,
)
from vigie_core.signal import Debouncer, Transition, ValueMap, normalize, to_float
from vigie_core.types import ObservationKind, SensorKind, SensorRole

from vigie_edge import metrics
from vigie_edge.app_settings import AppSettings
from vigie_edge.bus import EventBus
from vigie_edge.db.models import (
    Alert,
    AuditLog,
    Episode,
    Event,
    Label,
    Measurement,
    Mode,
    Observation,
    Rule,
    Sensor,
    Weather,
)
from vigie_edge.sources.base import RawPoint

log = structlog.get_logger(__name__)

LIVE_MAX_LAG_S = 180.0  # au-delà, un point est de l'historique : ni observation ni alerte
SERIES_KEEP_S = 48 * 3600  # relevés de mesure gardés en mémoire pour les règles
MEASURE_STORE_EVERY_S = 600.0  # une valeur inchangée n'est réécrite qu'au plus toutes les 10 min
REPLAY_DAYS = 30
REPLAY_TICK_S = 900.0
REPLAY_MAX_TICKS = 96
OVERRIDE_DEDUPE_S = 30.0
RULES_PERIOD_S = 30.0
# Catégories hors du modèle, des modes et des habitudes.
RULES_ONLY = ("security", "service")
ASK_LABEL = " Normal ou anormal ?"
ASK_SEEN = " Répondez « vu » pour en accuser réception."


@dataclass(slots=True)
class SensorRuntime:
    id: int
    source_id: int
    key: str
    name: str
    kind: SensorKind
    role: SensorRole
    invert: bool
    enabled: bool
    debouncer: Debouncer
    state: int | None = None
    state_since: float | None = None
    episode_id: int | None = None
    episode_start: float | None = None
    last_seen: float | None = None
    cursor: float = 0.0
    dirty: bool = False  # last_seen / cursor à persister au prochain tick
    # Import d'historique en cours : l'état en mémoire est celui d'un instant passé.
    # Ni tick, ni règle, ni alerte tant que l'import n'est pas terminé.
    importing: bool = False
    # Vrai dès que la source a été relue depuis le démarrage (rattrapage ou relevé reçu) :
    # avant, `last_seen` est celui d'avant l'arrêt et le capteur paraîtrait muet à tort.
    synced: bool = False
    # Une alerte « capteur silencieux » est ouverte : le prochain relevé la résout.
    silence_open: bool = False
    # Faux au démarrage pour un capteur resté « actif » en base : le service a pu manquer sa
    # fermeture pendant l'arrêt. Ni tick ni règle tant qu'un point ou un rattrapage
    # d'historique n'a pas confirmé l'état.
    confirmed: bool = True
    # Capteur de mesure : pas d'état ni d'épisode, une valeur et ses relevés récents.
    value_type: str = "binary"
    category: str = "opening"
    unit: str = ""
    value_map: ValueMap | None = None
    value: float | None = None
    value_ts: float | None = None
    series: deque[tuple[float, float]] = field(default_factory=deque)
    stored_ts: float = 0.0  # dernier relevé écrit en base
    room: str = ""
    created: float = 0.0

    @property
    def last_news(self) -> float:
        """Dernier message ; jamais entendu : l'ajout du capteur sert de départ."""
        return self.last_seen if self.last_seen is not None else self.created

    @property
    def label(self) -> str:
        """Nom montré dans le chat, les alertes et aux agents : « Fenêtre - Bureau »."""
        return sensor_display_name(self.name, self.room)

    @property
    def numeric(self) -> bool:
        return self.value_type == "numeric"

    @property
    def in_model(self) -> bool:
        """Suivi par le modèle et les modes. Mesures, messages, sécurité, services : règles."""
        return self.value_type == "binary" and self.category not in RULES_ONLY


@dataclass(slots=True)
class ModeRuntime:
    id: int
    name: str
    type: str
    scope_all: bool
    sensor_ids: frozenset[int]
    expires_at: float | None

    def covers(self, sensor_id: int, ts: float) -> bool:
        if self.expires_at is not None and ts >= self.expires_at:
            return False
        return self.scope_all or sensor_id in self.sensor_ids


def _value_map(raw: dict[str, Any] | None) -> ValueMap | None:
    """Conversion en 0/1 enregistrée pour un capteur (paramétrage manuel)."""
    if not raw:
        return None
    return ValueMap(
        true_values=frozenset(str(v).strip().lower() for v in raw.get("true_values") or []),
        false_values=frozenset(str(v).strip().lower() for v in raw.get("false_values") or []),
        threshold=raw.get("threshold"),
        above=bool(raw.get("above", True)),
    )


@dataclass(slots=True)
class ModelState:
    scorer: BaselineScorer = field(default_factory=BaselineScorer.default)
    habit: HabitProfile | None = None
    fitted_at: float | None = None
    n_episodes: int = 0
    span_days: float = 0.0
    replay_alerts_per_day: float = 0.0


class Engine:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Callable[[], AppSettings],
        bus: EventBus,
    ) -> None:
        self._sf = session_factory
        self._settings = settings
        self._bus = bus
        self._lock = threading.RLock()
        self.history = HouseHistory()
        self.weather = WeatherSeries()
        self.model = ModelState()
        self.sensors: dict[int, SensorRuntime] = {}
        self._modes: list[ModeRuntime] = []
        self._rules: list[tuple[int, str, RuleSpec]] = []
        self._rule_trackers: dict[int, tuple[RuleSpec, RuleTracker]] = {}
        self._last_obs: dict[int, float] = {}
        self._last_override: dict[int, tuple[float, int]] = {}
        self._last_rules_eval: float | None = None
        # Au-delà du délai de silence après le démarrage, un capteur jamais rattrapé (source
        # d'historique en panne) est jugé sur son dernier relevé connu.
        self._started_at = time.time()
        # Liaison de chaque source : (établie, depuis quand). Absente : jamais établie ni refusée.
        self.links: dict[int, tuple[bool, float]] = {}
        self._outbox: list[dict[str, Any]] = []
        # Bundles du lab : `bundle` décide, `shadow` score sans alerter (challenger).
        self.bundle: BundleScorer | None = None
        self.shadow: BundleScorer | None = None

    def set_bundles(self, active: BundleScorer | None, shadow: BundleScorer | None) -> None:
        with self._lock:
            self.bundle, self.shadow = active, shadow

    def _decide(self, features: dict[str, float], sensitivity: float) -> ScoreResult:
        """Score du modèle actif. Un bundle défaillant ne doit jamais empêcher une décision :
        on retombe alors sur le modèle intégré."""
        if self.bundle is not None:
            try:
                return self.bundle.score(features, sensitivity)
            except Exception:
                log.exception("bundle.score_failed", version=self.bundle.version)
        return self.model.scorer.score(features, sensitivity)

    def _emit(self, event: dict[str, Any]) -> None:
        """Met un signal en attente : il ne part qu'une fois la transaction validée.

        Publié trop tôt, il réveillerait le notificateur avant que l'alerte soit visible
        en base, et l'envoi attendrait la boucle suivante.
        """
        self._outbox.append(event)

    def _flush_events(self) -> None:
        events, self._outbox = self._outbox, []
        for event in events:
            self._bus.publish(event)

    # ── chargement ──────────────────────────────────────────────────────────
    @property
    def site(self) -> Site:
        loc = self._settings().location
        return Site(loc.timezone, loc.latitude, loc.longitude)

    def load(self, now: float | None = None) -> None:
        """Reconstruit l'état en mémoire depuis la base (démarrage)."""
        now = now if now is not None else time.time()
        with self._lock, self._sf() as session:
            self.history = HouseHistory()
            self.sensors = {}
            for row in session.scalars(select(Sensor)):
                self._register(session, row)
            self.weather = WeatherSeries()
            for w in session.scalars(select(Weather).order_by(Weather.ts)):
                self.weather.add(WeatherPoint(w.ts, w.temp_c, w.humidity, w.wind_speed, w.raining))
            self._reload_modes(session)
            self._reload_rules(session)
        self.refit(now)

    def _register(self, session: Session, row: Sensor) -> SensorRuntime:
        kind, role = SensorKind(row.kind), SensorRole(row.role)
        if row.value_type != "binary":
            return self._register_measure(session, row, kind, role)
        episodes = session.execute(
            select(Episode.start_ts, Episode.end_ts, Episode.id)
            .where(Episode.sensor_id == row.id)
            .order_by(Episode.start_ts)
        ).all()
        if row.category in RULES_ONLY:
            self.history.remove_sensor(row.id)  # règles seulement : hors des habitudes
        else:
            self.history.set_sensor(row.id, kind, role)
            first = session.scalar(select(func.min(Event.ts)).where(Event.sensor_id == row.id))
            self.history.load(row.id, [(s, e) for s, e, _ in episodes], first_seen=first)
        open_ep = next(((s, i) for s, e, i in reversed(episodes) if e is None), None)
        rt = SensorRuntime(
            id=row.id,
            source_id=row.source_id,
            key=row.external_key,
            name=row.name,
            room=row.room,
            kind=kind,
            role=role,
            invert=row.invert,
            enabled=row.enabled,
            debouncer=Debouncer(row.debounce_s, row.state),
            state=row.state,
            state_since=row.state_since,
            episode_id=open_ep[1] if open_ep else None,
            episode_start=open_ep[0] if open_ep else None,
            last_seen=row.last_seen_ts,
            cursor=row.cursor_ts,
            confirmed=row.state != 1,
            value_map=_value_map(row.value_map),
            category=row.category,
            created=row.created_at,
        )
        self.sensors[row.id] = rt
        return rt

    def _register_measure(
        self, session: Session, row: Sensor, kind: SensorKind, role: SensorRole
    ) -> SensorRuntime:
        """Capteur de mesure ou de messages : hors de l'historique d'épisodes et du modèle."""
        self.history.remove_sensor(row.id)
        since = (row.value_ts or 0.0) - SERIES_KEEP_S
        readings = session.execute(
            select(Measurement.ts, Measurement.value)
            .where(Measurement.sensor_id == row.id, Measurement.ts >= since)
            .order_by(Measurement.ts)
        ).all()
        rt = SensorRuntime(
            id=row.id,
            source_id=row.source_id,
            key=row.external_key,
            name=row.name,
            room=row.room,
            kind=kind,
            role=role,
            invert=False,
            enabled=row.enabled,
            debouncer=Debouncer(0.0, None),
            last_seen=row.last_seen_ts,
            cursor=row.cursor_ts,
            value_type=row.value_type,
            category=row.category,
            created=row.created_at,
            unit=row.unit,
            value=row.value,
            value_ts=row.value_ts,
            series=deque((ts, v) for ts, v in readings),
            stored_ts=readings[-1][0] if readings else 0.0,
            silence_open=session.scalar(
                select(Alert.id).where(
                    Alert.sensor_id == row.id,
                    Alert.reason == "silence",
                    Alert.resolved_at.is_(None),
                )
            )
            is not None,
        )
        self.sensors[row.id] = rt
        return rt

    def sync_sensor(self, sensor_id: int) -> None:
        """À appeler après création ou modification d'un capteur."""
        with self._lock, self._sf() as session:
            row = session.get(Sensor, sensor_id)
            if row is None:
                self.sensors.pop(sensor_id, None)
                self.history.remove_sensor(sensor_id)
                return
            previous = self.sensors.get(sensor_id)
            rt = self._register(session, row)
            if previous is not None and (previous.last_seen or 0.0) > (rt.last_seen or 0.0):
                rt.last_seen, rt.dirty = previous.last_seen, True  # pas encore écrit en base
            if previous is not None and previous.invert == rt.invert:
                rt.debouncer = previous.debouncer  # garder un candidat en cours
                rt.confirmed = previous.confirmed
                rt.debouncer.debounce_s = row.debounce_s

    def reload_modes(self) -> None:
        with self._lock, self._sf() as session:
            self._reload_modes(session)

    def reload_rules(self) -> None:
        with self._lock, self._sf() as session:
            self._reload_rules(session)

    def _reload_modes(self, session: Session) -> None:
        self._modes = [
            ModeRuntime(m.id, m.name, m.type, m.scope_all, frozenset(m.sensor_ids), m.expires_at)
            for m in session.scalars(select(Mode).where(Mode.active))
        ]

    def _reload_rules(self, session: Session) -> None:
        rules: list[tuple[int, str, RuleSpec]] = []
        for row in session.scalars(select(Rule).where(Rule.enabled)):
            try:
                rules.append((row.id, row.name, parse_rule(row.definition)))
            except ValueError as exc:  # règle illisible : ignorée, le reste tourne
                log.warning("rule.invalid", rule_id=row.id, error=str(exc))
        # Une règle inchangée garde sa mémoire (déjà vraie, pour quels capteurs).
        trackers: dict[int, tuple[RuleSpec, RuleTracker]] = {}
        for rule_id, _, spec in rules:
            kept = self._rule_trackers.get(rule_id)
            trackers[rule_id] = kept if kept and kept[0] == spec else (spec, RuleTracker())
        self._rules, self._rule_trackers = rules, trackers

    # ── ingestion ───────────────────────────────────────────────────────────
    def ingest(self, sensor_id: int, ts: float, raw: Any, now: float | None = None) -> None:
        self.ingest_many(sensor_id, [(ts, raw)], now)

    def set_link(self, source_id: int, up: bool, now: float | None = None) -> None:
        """Liaison d'une source établie ou coupée. Seul un changement est daté."""
        with self._lock:
            known = self.links.get(source_id)
            if known is None or known[0] != up:
                self.links[source_id] = (up, now if now is not None else time.time())

    def receive(self, sensor_id: int, point: RawPoint, now: float | None = None) -> int:
        """Point d'un flux. Un message retenu est relu à chaque connexion : déjà connu, il
        confirme l'état ; sans date, il ne vaut que pour l'état, pas comme signe de vie."""
        with self._lock:
            rt = self.sensors.get(sensor_id)
            if rt is None:
                return 0
            if point.retained and point.dated and point.ts <= (rt.last_seen or 0.0):
                rt.confirmed = True
                return 0
            if point.dated:
                return self.ingest_many(sensor_id, [(point.ts, point.value)], now)
            if rt.value_type != "binary":
                return 0
            seen, cursor = rt.last_seen, rt.cursor
            applied = self.ingest_many(sensor_id, [(point.ts, point.value)], now)
            rt.last_seen, rt.cursor = seen, cursor
            return applied

    def ingest_many(
        self, sensor_id: int, points: Iterable[tuple[float, Any]], now: float | None = None
    ) -> int:
        """Alimente un capteur avec des points triés. Renvoie le nombre de transitions."""
        now = now if now is not None else time.time()
        applied = 0
        with self._lock:
            rt = self.sensors.get(sensor_id)
            if rt is None or not rt.enabled:
                return 0
            if rt.numeric:
                return self._ingest_measures(rt, points, now)
            if rt.value_type == "message":  # seule l'arrivée compte
                rt.last_seen = max([rt.last_seen or 0.0, *(ts for ts, _ in points)])
                rt.dirty = True
                return 0
            with self._sf() as session:
                for ts, raw in points:
                    state = normalize(raw, rt.invert, rt.value_map)
                    if state is None:
                        if rt.category == "service":  # valeur imprévue, mais il a parlé
                            rt.last_seen, rt.dirty = max(rt.last_seen or 0.0, ts), True
                        continue
                    rt.last_seen = max(rt.last_seen or 0.0, ts)
                    rt.confirmed = True
                    rt.cursor = max(rt.cursor, ts)
                    rt.dirty = True
                    live = not rt.importing and now - ts <= LIVE_MAX_LAG_S
                    first_point = rt.debouncer.state is None
                    if (
                        live
                        and state == 1
                        and rt.debouncer.state == 0
                        and rt.debouncer.candidate is None
                    ):
                        self._override_immediate(session, rt, ts)
                    for tr in rt.debouncer.feed(ts, state):
                        # Le tout premier point fixe l'état : ce n'est pas un évènement vécu.
                        applied += self._apply(session, rt, tr, live and not first_point, now)
                    if first_point and state == 0 and rt.category == "service":
                        # « En ordre » dès le premier résultat, sans attendre une erreur.
                        self._apply(session, rt, Transition(ts, 0), False, now)
                session.commit()
                self._flush_events()
        return applied

    def _ingest_measures(
        self, rt: SensorRuntime, points: Iterable[tuple[float, Any]], now: float
    ) -> int:
        """Relevés d'un capteur de mesure. Renvoie le nombre de relevés enregistrés."""
        stored = 0
        live_change = False
        seen_before = rt.last_seen
        with self._sf() as session:
            for ts, raw in points:
                value = to_float(raw)
                if value is None or (rt.value_ts is not None and ts <= rt.value_ts):
                    continue
                rt.last_seen = max(rt.last_seen or 0.0, ts)
                rt.cursor = max(rt.cursor, ts)
                rt.dirty = True
                changed = value != rt.value
                rt.value, rt.value_ts = value, ts
                # Une valeur inchangée n'est réécrite que de temps en temps : la série reste
                # légère, et « depuis quand » reste juste à cet intervalle près.
                if changed or ts - rt.stored_ts >= MEASURE_STORE_EVERY_S:
                    live = not rt.importing and now - ts <= LIVE_MAX_LAG_S
                    session.add(
                        Measurement(
                            sensor_id=rt.id,
                            ts=ts,
                            value=value,
                            origin="live" if live else "backfill",
                        )
                    )
                    rt.stored_ts = ts
                    rt.series.append((ts, value))
                    stored += 1
                    live_change = live_change or live
            while rt.series and rt.series[0][0] < (rt.value_ts or now) - SERIES_KEEP_S:
                rt.series.popleft()
            if rt.silence_open and rt.last_seen != seen_before:
                self._resolve_silence(session, rt)
            row = session.get(Sensor, rt.id)
            if row is not None:
                row.value, row.value_ts = rt.value, rt.value_ts
            if live_change:
                self._emit(
                    {"type": "value", "sensor_id": rt.id, "value": rt.value, "ts": rt.value_ts}
                )
                self._eval_rules(session, now)
            session.commit()
            self._flush_events()
        return stored

    def _resolve_silence(self, session: Session, rt: SensorRuntime) -> None:
        """La sonde a reparlé : ses alertes « capteur silencieux » ne sont plus d'actualité."""
        for alert in session.scalars(
            select(Alert).where(
                Alert.sensor_id == rt.id,
                Alert.reason == "silence",
                Alert.resolved_at.is_(None),
            )
        ):
            alert.resolved_at = rt.last_seen
            log.info("alert.resolved", alert_id=alert.id, sensor=rt.name, reason="silence")
            self._emit({"type": "alert", "alert_id": alert.id, "status": alert.status})
        rt.silence_open = False

    def set_importing(self, sensor_id: int, importing: bool) -> None:
        with self._lock:
            rt = self.sensors.get(sensor_id)
            if rt is not None:
                rt.importing = importing
                # Fin d'un import : l'historique de la source est relu jusqu'au bout.
                rt.synced = rt.synced or not importing

    def mark_synced(self, sensor_ids: Iterable[int]) -> None:
        """La source a été relue pour ces capteurs, avec ou sans relevé nouveau."""
        with self._lock:
            for sensor_id in sensor_ids:
                rt = self.sensors.get(sensor_id)
                if rt is not None:
                    rt.synced = True

    def persist(self) -> None:
        """Écrit en base le dernier point lu de chaque capteur (arrêt du service)."""
        with self._lock, self._sf() as session:
            for rt in self.sensors.values():
                if rt.dirty:
                    row = session.get(Sensor, rt.id)
                    if row is not None:
                        row.last_seen_ts, row.cursor_ts = rt.last_seen, rt.cursor
                    rt.dirty = False
            session.commit()

    def confirm(self, sensor_id: int) -> None:
        """L'état connu a été vérifié auprès de la source (rattrapage sans nouveauté)."""
        with self._lock:
            rt = self.sensors.get(sensor_id)
            if rt is not None:
                rt.confirmed = True

    def flush(self, now: float | None = None) -> int:
        """Confirme les changements d'état qui ont tenu le debounce. Appelé en continu.

        Renvoie le nombre de transitions appliquées.
        """
        now = now if now is not None else time.time()
        applied = 0
        with self._lock:
            pending = [
                rt
                for rt in self.sensors.values()
                if rt.debouncer.candidate is not None and not rt.importing
            ]
            if not pending:
                return 0
            with self._sf() as session:
                for rt in pending:
                    for tr in rt.debouncer.flush(now):
                        live = now - tr.ts <= LIVE_MAX_LAG_S
                        applied += self._apply(session, rt, tr, live, now)
                session.commit()
                self._flush_events()
        return applied

    def has_candidates(self) -> bool:
        return any(
            rt.debouncer.candidate is not None and not rt.importing for rt in self.sensors.values()
        )

    def _apply(
        self, session: Session, rt: SensorRuntime, tr: Transition, live: bool, now: float
    ) -> bool:
        """Applique une transition. Renvoie faux si elle est ignorée (déjà connue)."""
        if rt.state_since is not None and tr.ts <= rt.state_since:
            return False  # point en retard : l'état connu est plus récent
        exists = session.scalar(select(Event.id).where(Event.sensor_id == rt.id, Event.ts == tr.ts))
        if exists is None:
            session.add(
                Event(
                    sensor_id=rt.id, ts=tr.ts, state=tr.state, origin="live" if live else "backfill"
                )
            )
        metrics.EVENTS.labels(origin="live" if live else "backfill").inc()

        if tr.state == 1:
            episode = Episode(sensor_id=rt.id, start_ts=tr.ts)
            session.add(episode)
            session.flush()
            rt.episode_id, rt.episode_start = episode.id, tr.ts
            if rt.in_model:
                self.history.open(rt.id, tr.ts)
        else:
            if rt.episode_id is not None:
                episode_row = session.get(Episode, rt.episode_id)
                if episode_row is not None:
                    episode_row.end_ts = tr.ts
                for alert in session.scalars(
                    select(Alert).where(
                        Alert.episode_id == rt.episode_id, Alert.resolved_at.is_(None)
                    )
                ):
                    alert.resolved_at = tr.ts
                self._last_obs.pop(rt.episode_id, None)
            if rt.in_model:
                self.history.close(rt.id, tr.ts)
            rt.episode_id = rt.episode_start = None

        rt.state, rt.state_since = tr.state, tr.ts
        row = session.get(Sensor, rt.id)
        if row is not None:
            row.state, row.state_since = tr.state, tr.ts

        if live:
            if (
                tr.state == 1
                and rt.role != SensorRole.CONTEXT
                and rt.in_model
                and rt.episode_id is not None
            ):
                self._observe(session, rt, tr.ts, ObservationKind.TRANSITION)
            self._emit({"type": "state", "sensor_id": rt.id, "state": tr.state, "since": tr.ts})
            self._eval_rules(session, now)
        return True

    # ── observation et décision ─────────────────────────────────────────────
    def _observe(
        self, session: Session, rt: SensorRuntime, ts: float, kind: ObservationKind
    ) -> None:
        assert rt.episode_id is not None and rt.episode_start is not None
        started = time.perf_counter()
        vector = compute_features(
            sensor_id=rt.id,
            ts=ts,
            episode_start=rt.episode_start,
            obs_kind=kind,
            history=self.history,
            habit=self.model.habit,
            weather=self.weather,
            site=self.site,
        )
        features = as_dict(vector)
        sensitivity = self._settings().alerts.sensitivity
        result = self._decide(features, sensitivity)
        shadow = None
        if self.shadow is not None:
            try:
                shadow = self.shadow.score(features, sensitivity)
            except Exception:
                log.exception("bundle.shadow_failed", version=self.shadow.version)
        metrics.INFERENCE_SECONDS.observe(time.perf_counter() - started)
        metrics.SCORE.observe(result.score)
        override = self._override_for(rt.id, ts)

        obs = Observation(
            sensor_id=rt.id,
            episode_id=rt.episode_id,
            ts=ts,
            kind=kind.value,
            features={k: round(v, 5) for k, v in features.items()},
            schema_version=SCHEMA_VERSION,
            model_version=result.model_version,
            score=result.score,
            raw_score=result.raw,
            threshold=result.threshold,
            override_active=override is not None,
            shadow_score=shadow.score if shadow else None,
            shadow_version=shadow.model_version if shadow else None,
            shadow_alert=shadow.alert if shadow else None,
        )
        session.add(obs)
        session.flush()
        self._last_obs[rt.episode_id] = ts

        if override is not None:
            obs.decided_by, obs.decision = "override", True
            if kind == ObservationKind.TRANSITION:
                self._attach_override_alert(session, rt, obs, override, features)
        elif result.alert and not self._muted(rt.id, ts):
            created = self._create_alert(
                session,
                rt,
                reason="ml",
                dedupe_key=f"ml:{rt.episode_id}",
                ts=ts,
                observation_id=obs.id,
                features=features,
            )
            if created is not None:
                obs.decided_by, obs.decision = "ml", True

    def _override_for(self, sensor_id: int, ts: float) -> ModeRuntime | None:
        return next((m for m in self._modes if m.type == "armed" and m.covers(sensor_id, ts)), None)

    def _muted(self, sensor_id: int, ts: float) -> bool:
        return any(m.type == "muted" and m.covers(sensor_id, ts) for m in self._modes)

    def _override_immediate(self, session: Session, rt: SensorRuntime, ts: float) -> None:
        """Sous override, l'ouverture alerte tout de suite, sans attendre le debounce."""
        mode = self._override_for(rt.id, ts)
        # Un capteur de sécurité a sa propre règle : le mode n'ajoute pas de doublon.
        if mode is None or rt.role == SensorRole.CONTEXT or not rt.in_model:
            return
        last = self._last_override.get(rt.id)
        if last is not None and ts - last[0] < OVERRIDE_DEDUPE_S:
            return
        alert = self._create_alert(
            session,
            rt,
            reason="override",
            dedupe_key=f"override:{mode.id}:{rt.id}:{int(ts * 10)}",
            ts=ts,
            observation_id=None,
            features=None,
            detail=mode.name,
        )
        if alert is not None:
            self._last_override[rt.id] = (ts, alert.id)

    def _attach_override_alert(
        self,
        session: Session,
        rt: SensorRuntime,
        obs: Observation,
        mode: ModeRuntime,
        features: dict[str, float],
    ) -> None:
        last = self._last_override.get(rt.id)
        if last is not None and abs(obs.ts - last[0]) < OVERRIDE_DEDUPE_S:
            alert = session.get(Alert, last[1])
            if alert is not None:
                alert.observation_id, alert.episode_id = obs.id, obs.episode_id
            return
        self._create_alert(
            session,
            rt,
            reason="override",
            dedupe_key=f"override:{mode.id}:{rt.id}:{int(obs.ts * 10)}",
            ts=obs.ts,
            observation_id=obs.id,
            features=features,
            detail=mode.name,
        )

    def _create_alert(
        self,
        session: Session,
        rt: SensorRuntime,
        *,
        reason: str,
        dedupe_key: str,
        ts: float,
        observation_id: int | None,
        features: dict[str, float] | None,
        detail: str = "",
        severity: str = "threat",
        text: str | None = None,
    ) -> Alert | None:
        if session.scalar(select(Alert.id).where(Alert.dedupe_key == dedupe_key)) is not None:
            return None
        if text is None:
            habit = self.model.habit
            text = alert_text(
                sensor_name=rt.label,
                kind=rt.kind,
                ts=ts,
                tz=self.site.tz,
                features=features,
                reason=reason,
                typical_duration_s=habit.typical_duration_s(rt.id) if habit else None,
                detail=detail or None,
            )
        alert = Alert(
            sensor_id=rt.id,
            observation_id=observation_id,
            episode_id=rt.episode_id,
            ts=ts,
            reason=reason,
            severity=severity,
            # Un rappel n'attend rien : il est seulement remis.
            status="notified" if severity == "reminder" else "pending",
            detail=detail,
            dedupe_key=dedupe_key,
            message=text,
        )
        session.add(alert)
        session.flush()
        if reason == "ml":
            alert.message = f"[#{alert.id}] {text}{ASK_LABEL}"
        elif reason in ("rule", "silence") and severity == "threat":
            alert.message = f"[#{alert.id}] {text}{ASK_SEEN}"
        else:
            alert.message = f"[#{alert.id}] {text}"
        metrics.ALERTS.labels(reason=reason).inc()
        log.info("alert.created", alert_id=alert.id, sensor=rt.name, reason=reason)
        self._emit({"type": "alert", "alert_id": alert.id, "reason": reason})
        return alert

    # ── règles ──────────────────────────────────────────────────────────────
    def _eval_rules(self, session: Session, now: float) -> None:
        if not self._rules:
            self._last_rules_eval = now
            return
        tz = self.site.tz
        prev = self._last_rules_eval if self._last_rules_eval is not None else now - 60
        prev_local = datetime.fromtimestamp(prev, tz)
        usable = {
            rt.id: rt
            for rt in self.sensors.values()
            if rt.enabled and not rt.importing and rt.confirmed
        }
        point = self.weather.at(now)
        binary = {sid: rt for sid, rt in usable.items() if rt.value_type == "binary"}
        ctx = RuleContext(
            now_local=datetime.fromtimestamp(now, tz),
            sensors={
                sid: SensorSnapshot(sid, rt.state, rt.state_since) for sid, rt in binary.items()
            },
            # Une condition sans capteur nommé vise les capteurs surveillés, pas le contexte.
            watched=frozenset(
                sid
                for sid, rt in binary.items()
                if rt.role != SensorRole.CONTEXT and rt.category != "service"
            ),
            weather=WeatherNow(point.temp_c, point.raining) if point else None,
            measures={sid: tuple(rt.series) for sid, rt in usable.items() if rt.numeric},
            measure_max_age_s=self._settings().alerts.silence_after_s,
            # Un état non confirmé n'empêche pas de savoir depuis quand le capteur se tait.
            heard={
                rt.id: Heard(rt.last_news, self._link_since(rt.source_id))
                for rt in self.sensors.values()
                if rt.enabled and not rt.importing
            },
        )
        for rule_id, name, spec in list(self._rules):
            tracker = self._rule_trackers[rule_id][1]
            fired = False
            for firing in tracker.step(rule_id, spec, prev_local=prev_local, ctx=ctx):
                silent = silent_witnesses(spec, ctx)
                witnesses = [
                    (self.sensors[sid], since)
                    for sid, since in firing.witnesses
                    if sid in self.sensors
                ]
                named = [
                    self.sensors[sid] for sid in sorted(sensor_ids_of(spec)) if sid in self.sensors
                ]
                candidates = [rt for rt, _ in witnesses] or named
                if not candidates:
                    log.warning("rule.no_sensor", rule_id=rule_id)
                    continue
                primary = candidates[0]  # l'alerte est rattachée au premier capteur en cause
                text = rule_alert_text(
                    name=name,
                    severity=spec.severity,
                    lines=[
                        self._describe_silence(rt, now)
                        if (rt.id, since) in silent
                        else self._describe_sensor(rt, since, now)
                        for rt, since in witnesses
                    ],
                    ts=now,
                    tz=tz,
                    temp_c=point.temp_c if point else None,
                )
                created = self._create_alert(
                    session,
                    primary,
                    reason="rule",
                    dedupe_key=firing.dedupe_key,
                    ts=now,
                    observation_id=None,
                    features=None,
                    detail=name,
                    severity=spec.severity,
                    text=text,
                )
                fired = fired or created is not None
            if fired:
                row = session.get(Rule, rule_id)
                if row is not None:
                    row.last_fired_at = now
                    if spec.repeat == "once":
                        row.enabled = False
                        self._rules = [r for r in self._rules if r[0] != rule_id]
        self._last_rules_eval = now

    def _link_since(self, source_id: int) -> float:
        link = self.links.get(source_id)
        return link[1] if link is not None else self._started_at

    def _describe_silence(self, rt: SensorRuntime, now: float) -> str:
        age = format_duration(now - rt.last_news)
        text = (
            f"{rt.label} : aucun message reçu depuis son ajout ({age})"
            if rt.last_seen is None
            else f"{rt.label} : aucun message depuis {age}"
        )
        link = self.links.get(rt.source_id)
        return text + (", source injoignable." if link is not None and not link[0] else ".")

    def _describe_sensor(self, rt: SensorRuntime, since: float | None, now: float) -> str:
        label = (
            format_measure(rt.value, rt.unit)
            if rt.numeric
            else state_label(rt.kind, rt.state, rt.category)
        )
        return sensor_line(rt.label, label, since, now)

    def _check_silence(self, session: Session, now: float) -> None:
        """Un capteur de mesure surveillé par une règle de menace qui se tait : on le dit.

        Sans relevé, la règle ne peut plus se déclencher : un congélateur en panne dont la
        sonde a une pile vide passerait inaperçu.
        """
        limit = self._settings().alerts.silence_after_s
        watched = {
            sid
            for _, _, spec in self._rules
            if spec.severity == "threat"
            for sid in measure_sensor_ids(spec)
        }
        for sid in sorted(watched):
            rt = self.sensors.get(sid)
            if rt is None or not rt.enabled or rt.importing or rt.last_seen is None:
                continue
            if not rt.synced and now - self._started_at < limit:
                continue  # redémarrage : l'historique n'est pas encore rattrapé
            silent = now - rt.last_seen
            if silent < limit:
                continue
            created = self._create_alert(
                session,
                rt,
                reason="silence",
                dedupe_key=f"silence:{sid}:{int(rt.last_seen)}",
                ts=now,
                observation_id=None,
                features=None,
                detail="capteur silencieux",
                text=(
                    f"{rt.label} ne donne plus de nouvelles depuis {format_duration(silent)} : "
                    "les règles qui le surveillent ne voient plus rien. Vérifiez sa pile ou sa "
                    "liaison."
                ),
            )
            rt.silence_open = rt.silence_open or created is not None

    # ── tâches périodiques ──────────────────────────────────────────────────
    def tick(self, now: float | None = None) -> None:
        """Ticks d'épisodes, règles, cycle de vie des alertes, modes expirés."""
        now = now if now is not None else time.time()
        cfg = self._settings().alerts
        with self._lock, self._sf() as session:
            for rt in self.sensors.values():
                if (
                    rt.enabled
                    and not rt.importing
                    and rt.confirmed
                    and rt.state == 1
                    and rt.episode_id is not None
                    and rt.role != SensorRole.CONTEXT
                    and rt.in_model
                ):
                    last = self._last_obs.get(rt.episode_id, rt.episode_start or now)
                    if now - last >= cfg.tick_interval_s:
                        self._observe(session, rt, now, ObservationKind.TICK)
                if rt.dirty:
                    row = session.get(Sensor, rt.id)
                    if row is not None:
                        row.last_seen_ts, row.cursor_ts = rt.last_seen, rt.cursor
                    rt.dirty = False

            if self._last_rules_eval is None or now - self._last_rules_eval >= RULES_PERIOD_S:
                self._eval_rules(session, now)
                self._check_silence(session, now)

            # Attendent une réponse : les alertes du modèle, les menaces des règles et les
            # capteurs silencieux.
            waiting = session.scalars(
                select(Alert).where(
                    Alert.status.in_(("sent", "reminded")),
                    (Alert.reason == "ml")
                    | (Alert.reason.in_(("rule", "silence")) & (Alert.severity == "threat")),
                )
            )
            for alert in waiting:
                if alert.reason == "silence" and alert.resolved_at is not None:
                    continue  # la sonde a reparlé : plus rien à attendre
                age = now - (alert.sent_at or alert.ts)
                if age >= cfg.timeout_s:
                    alert.status = "unanswered"
                    self._emit({"type": "alert", "alert_id": alert.id, "status": "unanswered"})
                elif alert.status == "sent" and age >= cfg.reminder_s:
                    alert.status, alert.delivery = "reminded", "pending"
                    self._emit({"type": "alert", "alert_id": alert.id, "status": "reminded"})

            expired = [m for m in self._modes if m.expires_at is not None and now >= m.expires_at]
            for mode in expired:
                row_mode = session.get(Mode, mode.id)
                if row_mode is not None:
                    row_mode.active = False
                session.add(
                    AuditLog(
                        ts=now, actor="system", action="mode.expired", detail={"mode": mode.name}
                    )
                )
            session.commit()
            self._flush_events()
            if expired:
                self._reload_modes(session)
                self._emit({"type": "modes"})
                self._flush_events()

    def add_weather(self, points: Iterable[WeatherPoint], origin: str) -> int:
        """Enregistre des relevés météo (une seule transaction). Renvoie le nombre ajouté."""
        added = 0
        with self._lock, self._sf() as session:
            for point in points:
                if session.get(Weather, point.ts) is None:
                    session.add(
                        Weather(
                            ts=point.ts,
                            temp_c=point.temp_c,
                            humidity=point.humidity,
                            wind_speed=point.wind_speed,
                            raining=point.raining,
                            origin=origin,
                        )
                    )
                    added += 1
                self.weather.add(point)
            session.commit()
            self._flush_events()
        return added

    def latest_weather_ts(self) -> float:
        with self._sf() as session:
            return float(session.scalar(select(func.max(Weather.ts))) or 0.0)

    # ── labels ──────────────────────────────────────────────────────────────
    def add_label(
        self,
        observation_id: int,
        value: str,
        *,
        source: str,
        user: str = "",
        sampling_reason: str = "",
        client_id: str | None = None,
        profile_id: str | None = None,
        now: float | None = None,
    ) -> Label | None:
        now = now if now is not None else time.time()
        with self._lock, self._sf() as session:
            if client_id is not None:
                known = session.scalar(select(Label).where(Label.client_id == client_id))
                if known is not None:
                    return known  # envoi rejoué : rien à refaire
            if session.get(Observation, observation_id) is None:
                return None
            label = Label(
                client_id=client_id,
                observation_id=observation_id,
                value=value,
                source=source,
                user=user,
                homeos_profile_id=profile_id,
                sampling_reason=sampling_reason,
                created_at=now,
            )
            session.add(label)
            # Un label vaut réponse pour les alertes en attente sur cette observation.
            for alert in session.scalars(
                select(Alert).where(
                    Alert.observation_id == observation_id,
                    Alert.status.in_(("pending", "sent", "reminded", "unanswered")),
                )
            ):
                alert.status, alert.answered_at, alert.answered_by = "answered", now, user
                alert.homeos_profile_id = profile_id
            session.commit()
            self._flush_events()
            metrics.LABELS.labels(value=value, source=source).inc()
            self._emit({"type": "label", "observation_id": observation_id})
            self._flush_events()
            return label

    def answer_alert(
        self,
        alert_id: int,
        value: str | None,
        *,
        source: str,
        user: str = "",
        profile_id: str | None = None,
        now: float | None = None,
    ) -> Alert | None:
        """Répond à une alerte. `value` None = simple accusé de réception (override, règle)."""
        now = now if now is not None else time.time()
        with self._lock, self._sf() as session:
            alert = session.get(Alert, alert_id)
            if alert is None:
                return None
            observation_id = alert.observation_id
            if alert.sent_at is not None:
                metrics.ALERT_RESPONSE_SECONDS.observe(max(0.0, now - alert.sent_at))
            alert.status, alert.answered_at, alert.answered_by = "answered", now, user
            alert.homeos_profile_id = profile_id
            session.commit()
            self._flush_events()
        if value is not None and observation_id is not None:
            self.add_label(
                observation_id,
                value,
                source=source,
                user=user,
                sampling_reason="alert",
                profile_id=profile_id,
                now=now,
            )
        self._emit({"type": "alert", "alert_id": alert_id, "status": "answered"})
        self._flush_events()
        return alert

    # ── modèle embarqué (palier 0) ──────────────────────────────────────────
    def refit(self, now: float | None = None) -> ModelState:
        """Réajuste le profil d'habitudes et recalibre le seuil sur un rejeu récent."""
        now = now if now is not None else time.time()
        cfg = self._settings().alerts
        site = self.site
        with self._lock:
            habit = HabitProfile.fit(self.history, now, site.tz_name)
            horizon = now - REPLAY_DAYS * 86400
            raws: list[float] = []
            episode_max: list[float] = []
            n_episodes = 0
            for sid, track in self.history.tracks.items():
                n_episodes += len(track.starts)
                if track.role == SensorRole.CONTEXT:
                    continue
                for start, end in zip(track.starts, track.ends, strict=True):
                    if start < horizon:
                        continue
                    stop = min(end, now)
                    best = self._replay_raw(
                        sid, start, start, ObservationKind.TRANSITION, habit, site
                    )
                    raws.append(best)
                    t, n = start + REPLAY_TICK_S, 0
                    while t < stop and n < REPLAY_MAX_TICKS:
                        raw = self._replay_raw(sid, start, t, ObservationKind.TICK, habit, site)
                        raws.append(raw)
                        best = max(best, raw)
                        t, n = t + REPLAY_TICK_S, n + 1
                    episode_max.append(best)
            span = self.history.span_days(now)
            days = min(float(REPLAY_DAYS), span)
            scorer = BaselineScorer.calibrate(
                raws,
                episode_max,
                days=days,
                budget_per_day=cfg.budget_per_day,
                min_raw=cfg.min_raw_score,
            )
            alerts = sum(m >= scorer.raw_threshold for m in episode_max)
            self.model = ModelState(
                scorer=scorer,
                habit=habit,
                fitted_at=now,
                n_episodes=n_episodes,
                span_days=span,
                replay_alerts_per_day=alerts / days if days > 0 else 0.0,
            )
            log.info(
                "model.refit",
                episodes=n_episodes,
                span_days=round(span, 1),
                calibration=len(raws),
                raw_threshold=round(scorer.raw_threshold, 3),
                replay_alerts_per_day=round(self.model.replay_alerts_per_day, 2),
            )
            return self.model

    def _replay_raw(
        self,
        sensor_id: int,
        start: float,
        ts: float,
        kind: ObservationKind,
        habit: HabitProfile,
        site: Site,
    ) -> float:
        vector = compute_features(
            sensor_id=sensor_id,
            ts=ts,
            episode_start=start,
            obs_kind=kind,
            history=self.history,
            habit=habit,
            weather=self.weather,
            site=site,
        )
        return baseline_raw(as_dict(vector))
