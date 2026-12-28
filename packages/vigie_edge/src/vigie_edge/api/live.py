"""Routes d'exploitation : état, flux, historique, classification, alertes, modes, règles."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from vigie_core.baseline import MODEL_VERSION
from vigie_core.explain import SERVICE_WORDS, alert_text, sensor_display_name, sensor_label
from vigie_core.features import SCHEMA_VERSION, schema_hash
from vigie_core.rules import describe as describe_rule
from vigie_core.rules import measure_sensor_ids, parse_rule, sensor_ids_of, state_sensor_ids
from vigie_core.types import LabelValue, SensorKind

from vigie_edge import homeos_profiles
from vigie_edge.api.config import sensor_out
from vigie_edge.api.deps import AdminDep, AppDep, LabDep, RuntimeDep, SessionDep
from vigie_edge.api.schemas import (
    ActivateIn,
    AgentsStatusOut,
    AlertOut,
    AnswerIn,
    ChatIn,
    ChatOut,
    EpisodeOut,
    HabitOut,
    LabelIn,
    LabelOut,
    MessageOut,
    ModeIn,
    ModelOut,
    ModeOut,
    ObservationOut,
    RuleIn,
    RuleOut,
    StateOut,
    WeatherOut,
)
from vigie_edge.chat.base import IncomingMessage
from vigie_edge.chat.synology import SynologyChat
from vigie_edge.db.models import (
    Alert,
    AuditLog,
    Episode,
    Event,
    Label,
    Mode,
    Observation,
    Rule,
    Sensor,
    Weather,
)
from vigie_edge.services.engine import RULES_ONLY
from vigie_edge.services.runtime import Runtime

router = APIRouter(prefix="/api/v1")
TRIAGE_WINDOW_S = 14 * 86400


def _audit(session: SessionDep, actor: str, action: str, **detail: object) -> None:
    session.add(AuditLog(ts=time.time(), actor=actor, action=action, detail=dict(detail)))


# ── état et flux ────────────────────────────────────────────────────────────
def _latest_labels(session: SessionDep, observation_ids: list[int]) -> dict[int, str]:
    if not observation_ids:
        return {}
    rows = session.execute(
        select(Label.observation_id, Label.value)
        .where(Label.observation_id.in_(observation_ids))
        .order_by(Label.id)
    ).all()
    return dict(rows)  # le dernier label fait foi


def _triage_pool(session: SessionDep, now: float) -> list[Observation]:
    """Une observation par épisode récent non encore classé : celle au score le plus élevé."""
    labelled_episodes = select(Observation.episode_id).join(
        Label, Label.observation_id == Observation.id
    )
    rows = session.scalars(
        select(Observation)
        .where(
            Observation.ts >= now - TRIAGE_WINDOW_S,
            Observation.override_active.is_(False),
            Observation.episode_id.not_in(labelled_episodes),
        )
        .order_by(Observation.score.desc())
        .limit(3000)
    ).all()
    best: dict[int, Observation] = {}
    for obs in rows:
        best.setdefault(obs.episode_id, obs)
    return list(best.values())


@router.get("/state", response_model=StateOut)
def get_state(runtime: RuntimeDep, session: SessionDep, _: AppDep) -> StateOut:
    now = time.time()
    sensors = session.scalars(select(Sensor).order_by(Sensor.room, Sensor.name)).all()
    weather = session.scalars(select(Weather).order_by(Weather.ts.desc()).limit(1)).first()
    pending = session.scalar(
        select(func.count(Alert.id)).where(
            Alert.reason == "ml", Alert.status.in_(("pending", "sent", "reminded", "unanswered"))
        )
    )
    return StateOut(
        now=now,
        sensors=[sensor_out(session, s) for s in sensors],
        modes=[ModeOut.model_validate(m) for m in session.scalars(select(Mode).order_by(Mode.id))],
        weather=WeatherOut(
            ts=weather.ts,
            temp_c=weather.temp_c,
            humidity=weather.humidity,
            wind_speed=weather.wind_speed,
            raining=weather.raining,
        )
        if weather is not None and now - weather.ts < 3 * 3600
        else None,
        pending_alerts=pending or 0,
        triage_count=len(_triage_pool(session, now)),
        configured=bool(sensors),
        # Posée par le deployer homeOS ; l'application y lit la liste des profils.
        homeos_portal_url=homeos_profiles.portal_url(),
    )


@router.get("/stream")
async def stream(request: Request, runtime: RuntimeDep, _: AppDep) -> StreamingResponse:
    """Flux SSE : changements d'état, alertes, modes. Un battement toutes les 15 s."""

    async def events() -> AsyncIterator[str]:
        queue = runtime.bus.subscribe()
        try:
            yield ": connecté\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            runtime.bus.unsubscribe(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── historique ──────────────────────────────────────────────────────────────
@router.get("/episodes", response_model=list[EpisodeOut])
def list_episodes(
    session: SessionDep,
    _: AppDep,
    sensor_id: int | None = None,
    since: float = 0.0,
    limit: int = Query(default=200, le=2000),
) -> list[Episode]:
    query = select(Episode).where(Episode.start_ts >= since)
    if sensor_id is not None:
        query = query.where(Episode.sensor_id == sensor_id)
    return list(session.scalars(query.order_by(Episode.start_ts.desc()).limit(limit)))


def _observations_out(
    runtime: Runtime, session: SessionDep, rows: list[Observation], reasons: dict[int, str]
) -> list[ObservationOut]:
    if not rows:
        return []
    sensors = {s.id: s for s in session.scalars(select(Sensor))}
    episodes = {
        e.id: e
        for e in session.scalars(
            select(Episode).where(Episode.id.in_({o.episode_id for o in rows}))
        )
    }
    labels = _latest_labels(session, [o.id for o in rows])
    alerts = dict(
        session.execute(
            select(Alert.observation_id, Alert.id).where(
                Alert.observation_id.in_([o.id for o in rows])
            )
        ).all()
    )
    habit = runtime.engine.model.habit
    tz = runtime.engine.site.tz
    out: list[ObservationOut] = []
    for obs in rows:
        sensor = sensors.get(obs.sensor_id)
        episode = episodes.get(obs.episode_id)
        if sensor is None or episode is None:
            continue
        features: dict[str, float] = obs.features
        out.append(
            ObservationOut(
                id=obs.id,
                sensor_id=obs.sensor_id,
                sensor_name=sensor.name,
                sensor_kind=sensor.kind,
                sensor_room=sensor.room,
                episode_id=obs.episode_id,
                episode_start=episode.start_ts,
                episode_end=episode.end_ts,
                ts=obs.ts,
                kind=obs.kind,
                score=obs.score,
                threshold=obs.threshold,
                decision=obs.decision,
                decided_by=obs.decided_by,
                explanation=alert_text(
                    sensor_name=sensor_display_name(sensor.name, sensor.room),
                    kind=SensorKind(sensor.kind),
                    ts=obs.ts,
                    tz=tz,
                    features=features,
                    reason="ml",
                    typical_duration_s=habit.typical_duration_s(sensor.id) if habit else None,
                ),
                outdoor_temp_c=features["outdoor_temp_c"]
                if features.get("weather_missing", 1.0) < 0.5
                else None,
                label=LabelValue(labels[obs.id]) if obs.id in labels else None,
                sampling_reason=reasons.get(obs.id, ""),
                alert_id=alerts.get(obs.id),
            )
        )
    return out


@router.get("/observations", response_model=list[ObservationOut])
def list_observations(
    runtime: RuntimeDep,
    session: SessionDep,
    _: AppDep,
    sensor_id: int | None = None,
    labelled: bool | None = None,
    limit: int = Query(default=100, le=1000),
) -> list[ObservationOut]:
    query = select(Observation)
    if sensor_id is not None:
        query = query.where(Observation.sensor_id == sensor_id)
    if labelled is not None:
        has_label = select(Label.observation_id)
        query = query.where(
            Observation.id.in_(has_label) if labelled else Observation.id.not_in(has_label)
        )
    rows = list(session.scalars(query.order_by(Observation.ts.desc()).limit(limit)))
    return _observations_out(runtime, session, rows, {})


# ── classification ──────────────────────────────────────────────────────────
@router.get("/triage/next", response_model=list[ObservationOut])
def triage_next(
    runtime: RuntimeDep, session: SessionDep, _: AppDep, limit: int = Query(default=20, le=100)
) -> list[ObservationOut]:
    """File de classification : alertes sans réponse d'abord, puis un mélange
    incertain / score élevé / hasard. Le motif de sélection accompagne chaque carte :
    il servira à corriger le biais de sélection à l'évaluation."""
    now = time.time()
    picked: list[Observation] = []
    reasons: dict[int, str] = {}

    def take(obs: Observation, reason: str) -> None:
        if obs.id not in reasons and len(picked) < limit:
            picked.append(obs)
            reasons[obs.id] = reason

    has_label = select(Label.observation_id)
    waiting = session.scalars(
        select(Observation)
        .join(Alert, Alert.observation_id == Observation.id)
        .where(
            Alert.reason == "ml",
            Alert.status.in_(("unanswered", "sent", "reminded")),
            Observation.id.not_in(has_label),
        )
        .order_by(Alert.status.desc(), Observation.ts.desc())
    ).all()
    for obs in waiting:
        take(obs, "alert")

    pool = [o for o in _triage_pool(session, now) if o.id not in reasons]
    room = limit - len(picked)
    if room > 0 and pool:
        uncertain = sorted(pool, key=lambda o: abs(o.score - o.threshold))
        top = sorted(pool, key=lambda o: o.score, reverse=True)
        shuffled = random.sample(pool, len(pool))
        for source, reason, share in (
            (uncertain, "uncertain", 0.5),
            (top, "top_score", 0.3),
            (shuffled, "random", 0.2),
        ):
            quota = max(1, round(room * share))
            for obs in [o for o in source if o.id not in reasons][:quota]:
                take(obs, reason)
    return _observations_out(runtime, session, picked, reasons)


@router.post("/labels", response_model=LabelOut, status_code=status.HTTP_201_CREATED)
async def add_label(body: LabelIn, runtime: RuntimeDep, token: AppDep) -> Label:
    label = await asyncio.to_thread(
        runtime.engine.add_label,
        body.observation_id,
        body.value.value,
        source=body.source,
        user=token.name,
        sampling_reason=body.sampling_reason,
        client_id=body.client_id,
        profile_id=body.homeos_profile_id,
    )
    if label is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Observation inconnue")
    return label


# ── alertes ─────────────────────────────────────────────────────────────────
def _alerts_out(session: SessionDep, rows: list[Alert]) -> list[AlertOut]:
    names = dict(session.execute(select(Sensor.id, Sensor.name)).all())
    labels = _latest_labels(session, [a.observation_id for a in rows if a.observation_id])
    return [
        AlertOut(
            id=a.id,
            sensor_id=a.sensor_id,
            sensor_name=names.get(a.sensor_id, "?"),
            ts=a.ts,
            reason=a.reason,
            severity=a.severity,
            detail=a.detail,
            message=a.message,
            status=a.status,
            delivery=a.delivery,
            observation_id=a.observation_id,
            sent_at=a.sent_at,
            answered_at=a.answered_at,
            answered_by=a.answered_by,
            homeos_profile_id=a.homeos_profile_id,
            resolved_at=a.resolved_at,
            label=LabelValue(labels[a.observation_id]) if a.observation_id in labels else None,
        )
        for a in rows
    ]


@router.get("/alerts", response_model=list[AlertOut])
def list_alerts(
    session: SessionDep,
    _: AppDep,
    open_only: bool = False,
    limit: int = Query(default=50, le=500),
) -> list[AlertOut]:
    query = select(Alert)
    if open_only:
        query = query.where(Alert.status.in_(("pending", "sent", "reminded", "unanswered")))
    rows = list(session.scalars(query.order_by(Alert.ts.desc()).limit(limit)))
    return _alerts_out(session, rows)


@router.post("/alerts/{alert_id}/answer", response_model=AlertOut)
async def answer_alert(
    alert_id: int, body: AnswerIn, runtime: RuntimeDep, session: SessionDep, token: AppDep
) -> AlertOut:
    alert = await asyncio.to_thread(
        runtime.engine.answer_alert,
        alert_id,
        body.value.value if body.value else None,
        source="web",
        user=token.name,
        profile_id=body.homeos_profile_id,
    )
    if alert is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Alerte inconnue")
    row = session.get(Alert, alert_id)
    assert row is not None
    return _alerts_out(session, [row])[0]


# ── modes override ──────────────────────────────────────────────────────────
def _get_mode(session: SessionDep, mode_id: int) -> Mode:
    row = session.get(Mode, mode_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mode inconnu")
    return row


def _modes_changed(runtime: Runtime) -> None:
    runtime.engine.reload_modes()
    runtime.bus.publish({"type": "modes"})


@router.get("/modes", response_model=list[ModeOut])
def list_modes(session: SessionDep, _: AppDep) -> list[Mode]:
    return list(session.scalars(select(Mode).order_by(Mode.id)))


@router.post("/modes", response_model=ModeOut, status_code=status.HTTP_201_CREATED)
def create_mode(body: ModeIn, session: SessionDep, token: AdminDep) -> Mode:
    if session.scalar(select(Mode.id).where(Mode.name == body.name)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Un mode porte déjà ce nom")
    row = Mode(**body.model_dump())
    session.add(row)
    _audit(session, token.name, "mode.create", name=body.name)
    session.commit()
    return row


@router.put("/modes/{mode_id}", response_model=ModeOut)
def update_mode(
    mode_id: int, body: ModeIn, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> Mode:
    row = _get_mode(session, mode_id)
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    _audit(session, token.name, "mode.update", id=mode_id)
    session.commit()
    _modes_changed(runtime)
    return row


@router.delete("/modes/{mode_id}", response_model=MessageOut)
def delete_mode(
    mode_id: int, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> MessageOut:
    session.delete(_get_mode(session, mode_id))
    _audit(session, token.name, "mode.delete", id=mode_id)
    session.commit()
    _modes_changed(runtime)
    return MessageOut(message="Mode supprimé")


@router.post("/modes/{mode_id}/activate", response_model=ModeOut)
def activate_mode(
    mode_id: int, body: ActivateIn, runtime: RuntimeDep, session: SessionDep, token: AppDep
) -> Mode:
    row = _get_mode(session, mode_id)
    now = time.time()
    row.active, row.activated_at = True, now
    row.expires_at = now + body.duration_s if body.duration_s else None
    _audit(session, token.name, "mode.activate", mode=row.name, duration_s=body.duration_s)
    session.commit()
    _modes_changed(runtime)
    return row


@router.post("/modes/{mode_id}/deactivate", response_model=ModeOut)
def deactivate_mode(mode_id: int, runtime: RuntimeDep, session: SessionDep, token: AppDep) -> Mode:
    row = _get_mode(session, mode_id)
    row.active, row.expires_at = False, None
    _audit(session, token.name, "mode.deactivate", mode=row.name)
    session.commit()
    _modes_changed(runtime)
    return row


# ── règles ──────────────────────────────────────────────────────────────────
def _sensor_names(session: Session) -> dict[int, str]:
    """Noms des capteurs dans les règles : « Pièce-Nom » (le nom seul sans pièce)."""
    rows = session.execute(select(Sensor.id, Sensor.room, Sensor.name)).all()
    return {sensor_id: sensor_label(room, name) for sensor_id, room, name in rows}


def _sensor_units(session: Session) -> dict[int, str]:
    return dict(session.execute(select(Sensor.id, Sensor.unit)).tuples().all())


def _sensor_words(session: Session) -> dict[int, tuple[str, str]]:
    ids = session.scalars(select(Sensor.id).where(Sensor.category == "service"))
    return dict.fromkeys(ids, SERVICE_WORDS)


def _rule_out(
    row: Rule,
    names: dict[int, str],
    units: dict[int, str],
    words: dict[int, tuple[str, str]],
) -> RuleOut:
    definition = parse_rule(row.definition)
    return RuleOut(
        id=row.id,
        name=row.name,
        definition=definition,
        enabled=row.enabled,
        description=describe_rule(definition, names, units, words),
        created_by=row.created_by,
        created_at=row.created_at,
        last_fired_at=row.last_fired_at,
    )


@router.get("/rules", response_model=list[RuleOut])
def list_rules(session: SessionDep, _: AppDep) -> list[RuleOut]:
    names, units = _sensor_names(session), _sensor_units(session)
    words = _sensor_words(session)
    return [
        _rule_out(r, names, units, words) for r in session.scalars(select(Rule).order_by(Rule.id))
    ]


def _check_rule_sensors(session: Session, body: RuleIn) -> None:
    kinds = dict(session.execute(select(Sensor.id, Sensor.value_type)).tuples().all())
    missing = sensor_ids_of(body.definition) - set(kinds)
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Capteur inconnu : {', '.join(str(i) for i in sorted(missing))}",
        )
    if any(kinds[i] == "message" for i in state_sensor_ids(body.definition)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Ce capteur ne suit que l'arrivée des messages : utilisez « Aucun message depuis »",
        )
    if any(kinds[i] == "numeric" for i in state_sensor_ids(body.definition)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Un capteur de mesure ne s'utilise que dans une condition de mesure",
        )
    if any(kinds[i] != "numeric" for i in measure_sensor_ids(body.definition)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Une condition de mesure demande un capteur de mesure",
        )


@router.post("/rules/describe", response_model=MessageOut)
def describe_rule_preview(body: RuleIn, session: SessionDep, _: AppDep) -> MessageOut:
    """Reformulation française d'une règle, sans l'enregistrer (aperçu de l'éditeur)."""
    _check_rule_sensors(session, body)
    return MessageOut(
        message=describe_rule(
            body.definition,
            _sensor_names(session),
            _sensor_units(session),
            _sensor_words(session),
        )
    )


@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(body: RuleIn, runtime: RuntimeDep, session: SessionDep, token: AppDep) -> RuleOut:
    _check_rule_sensors(session, body)
    row = Rule(
        name=body.name,
        definition=body.definition.model_dump(mode="json"),
        enabled=body.enabled,
        created_by=token.name,
        created_at=time.time(),
    )
    session.add(row)
    _audit(session, token.name, "rule.create", name=body.name)
    session.commit()
    runtime.engine.reload_rules()
    return _rule_out(row, _sensor_names(session), _sensor_units(session), _sensor_words(session))


@router.put("/rules/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: int, body: RuleIn, runtime: RuntimeDep, session: SessionDep, token: AppDep
) -> RuleOut:
    row = session.get(Rule, rule_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Règle inconnue")
    _check_rule_sensors(session, body)
    row.name, row.enabled = body.name, body.enabled
    row.definition = body.definition.model_dump(mode="json")
    _audit(session, token.name, "rule.update", id=rule_id)
    session.commit()
    runtime.engine.reload_rules()
    return _rule_out(row, _sensor_names(session), _sensor_units(session), _sensor_words(session))


@router.delete("/rules/{rule_id}", response_model=MessageOut)
def delete_rule(
    rule_id: int, runtime: RuntimeDep, session: SessionDep, token: AppDep
) -> MessageOut:
    row = session.get(Rule, rule_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Règle inconnue")
    session.delete(row)
    _audit(session, token.name, "rule.delete", id=rule_id)
    session.commit()
    runtime.engine.reload_rules()
    return MessageOut(message="Règle supprimée")


# ── modèle ──────────────────────────────────────────────────────────────────
@router.get("/models/current", response_model=ModelOut)
def current_model(runtime: RuntimeDep, session: SessionDep, _: AppDep) -> ModelOut:
    model = runtime.engine.model
    # Dernier label de chaque observation.
    latest = select(func.max(Label.id)).group_by(Label.observation_id)
    counts = dict(
        session.execute(
            select(Label.value, func.count(Label.id))
            .where(Label.id.in_(latest))
            .group_by(Label.value)
        ).all()
    )
    answered = session.execute(
        select(Label.value, func.count(Label.id))
        .join(Alert, Alert.observation_id == Label.observation_id)
        .where(Alert.reason == "ml", Label.id.in_(latest))
        .group_by(Label.value)
    ).all()
    by_value = dict(answered)
    total = sum(by_value.values())
    score = model.scorer.score(
        {"obs_kind": 1.0, "habit_active_rate": 0.0, "habit_duration_pct": 0.0}
    )
    bundle = runtime.engine.bundle
    return ModelOut(
        version=bundle.version if bundle else MODEL_VERSION,
        tier=bundle.manifest.tier if bundle else 0,
        schema_version=SCHEMA_VERSION,
        schema_hash=schema_hash(),
        fitted_at=model.fitted_at,
        n_episodes=model.n_episodes,
        span_days=model.span_days,
        n_calibration=model.scorer.n_calibration,
        threshold=bundle.manifest.threshold if bundle else score.threshold,
        raw_threshold=model.scorer.raw_threshold,
        replay_alerts_per_day=(
            bundle.manifest.metrics.get("replay_alerts_per_day", 0.0)
            if bundle
            else model.replay_alerts_per_day
        ),
        budget_per_day=runtime.app_settings.alerts.budget_per_day,
        labels_normal=counts.get("normal", 0),
        labels_abnormal=counts.get("abnormal", 0),
        alerts_answered=total,
        alert_precision=by_value.get("abnormal", 0) / total if total else None,
    )


@router.post("/models/refit", response_model=ModelOut)
async def refit_model(runtime: RuntimeDep, session: SessionDep, token: AdminDep) -> ModelOut:
    await asyncio.to_thread(runtime.engine.refit)
    return current_model(runtime, session, token)


@router.get("/models/habits/{sensor_id}", response_model=HabitOut)
def sensor_habit(sensor_id: int, runtime: RuntimeDep, _: AppDep) -> HabitOut:
    habit = runtime.engine.model.habit
    heatmap = habit.heatmap(sensor_id) if habit else None
    if habit is None or heatmap is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pas encore d'habitudes pour ce capteur")
    return HabitOut(
        sensor_id=sensor_id,
        n_episodes=habit.n_episodes(sensor_id),
        typical_duration_s=habit.typical_duration_s(sensor_id),
        heatmap=heatmap,
    )


# ── export pour le lab ──────────────────────────────────────────────────────
@router.get("/export/dataset")
def export_dataset(
    runtime: RuntimeDep, session: SessionDep, _: LabDep, since: float = 0.0
) -> dict[str, Any]:
    """Instantané des données d'apprentissage. Format provisoire, figé avec le lab (jalon M4)."""

    # Mesures, capteurs de sécurité et services servent aux règles, pas au modèle.
    learned = select(Sensor).where(
        Sensor.value_type == "binary", Sensor.category.not_in(RULES_ONLY)
    )
    ids = [s.id for s in session.scalars(learned)]

    def rows(model: Any, column: Any, by_sensor: bool = False) -> list[dict[str, Any]]:
        query = select(model).where(column >= since)
        if by_sensor:
            query = query.where(model.sensor_id.in_(ids))
        return [
            {c.name: getattr(r, c.name) for c in model.__table__.columns}
            for r in session.scalars(query.order_by(column))
        ]

    sensors = [
        {
            "id": s.id,
            "name": s.name,
            "room": s.room,
            "kind": s.kind,
            "role": s.role,
            "invert": s.invert,
        }
        for s in session.scalars(learned)
    ]
    return {
        "exported_at": time.time(),
        "site": runtime.app_settings.location.model_dump(),
        "budget_per_day": runtime.app_settings.alerts.budget_per_day,
        "schema_version": SCHEMA_VERSION,
        "schema_hash": schema_hash(),
        "sensors": sensors,
        "events": rows(Event, Event.ts, by_sensor=True),
        "episodes": rows(Episode, Episode.start_ts, by_sensor=True),
        "observations": rows(Observation, Observation.ts, by_sensor=True),
        "labels": rows(Label, Label.created_at),
        "weather": rows(Weather, Weather.ts),
    }


# ── agents ──────────────────────────────────────────────────────────────────
@router.get("/agents/status", response_model=AgentsStatusOut)
async def agents_status(runtime: RuntimeDep, _: AdminDep) -> AgentsStatusOut:
    """État du service d'agents et des fournisseurs de modèles qu'il peut joindre."""
    return AgentsStatusOut.model_validate(await runtime.agents_status())


# ── chat ────────────────────────────────────────────────────────────────────
@router.post("/chat/synology/webhook")
async def synology_webhook(request: Request, runtime: RuntimeDep) -> dict[str, str]:
    """Appelé par Synology Chat (webhook sortant ou bot). Authentifié par le jeton du formulaire."""
    form = {k: str(v) for k, v in (await request.form()).items()}
    connector = runtime.chat() or SynologyChat(runtime.app_settings.synology)
    message = connector.parse_incoming(form)
    if message is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Jeton refusé")
    # Une réponse des agents peut prendre des dizaines de secondes sur un modèle local :
    # elle est publiée plus tard dans le canal.
    return {"text": await runtime.handle_chat(message, defer=True)}


@router.post("/chat/messages", response_model=ChatOut)
async def chat_message(body: ChatIn, runtime: RuntimeDep, token: AppDep) -> ChatOut:
    """Connecteur générique : un message en JSON, la réponse en retour."""
    reply = await runtime.handle_chat(
        IncomingMessage("generic", body.user or token.name, body.text)
    )
    return ChatOut(text=reply)
