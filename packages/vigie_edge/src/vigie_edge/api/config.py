"""Routes de configuration : sources, capteurs, paramètres, jetons."""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, status
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from vigie_core.explain import format_duration, format_measure, state_label
from vigie_core.rules import RuleSpec, StateCondition, parse_rule, sensor_ids_of
from vigie_core.types import SensorKind

from vigie_edge.api.deps import AdminDep, AppDep, RuntimeDep, SessionDep
from vigie_edge.api.schemas import (
    BackfillOut,
    CertificateOut,
    ConnectionReportOut,
    DiscoveredOut,
    MessageOut,
    SensorIn,
    SensorOut,
    SensorPatch,
    SettingsOut,
    SourceIn,
    SourceOut,
    SourceStatusOut,
    TelegramChatOut,
    TelegramStatusOut,
    TokenCreated,
    TokenIn,
    TokenOut,
)
from vigie_edge.app_settings import SYNOLOGY_SECRETS, TELEGRAM_SECRETS, AppSettings
from vigie_edge.chat.synology import SynologyError, fetch_certificate
from vigie_edge.chat.telegram import TelegramError
from vigie_edge.db.models import ApiToken, AuditLog, Episode, Rule, Sensor, Source
from vigie_edge.security import create_token, mask_secrets, merge_secrets
from vigie_edge.services.runtime import Runtime, SourceStatus
from vigie_edge.sources import SECRET_FIELDS, HistoryTableSource, build_source, parse_config
from vigie_edge.sources.catalog import entry_for_key
from vigie_edge.sources.mqtt_topics import key_error

router = APIRouter(prefix="/api/v1")


def _audit(session: SessionDep, actor: str, action: str, **detail: object) -> None:
    session.add(AuditLog(ts=time.time(), actor=actor, action=action, detail=dict(detail)))


# ── sources ─────────────────────────────────────────────────────────────────
def _source_out(runtime: Runtime, session: SessionDep, row: Source) -> SourceOut:
    status_ = runtime.source_status.get(row.id, SourceStatus())
    count = session.scalar(select(func.count(Sensor.id)).where(Sensor.source_id == row.id)) or 0
    return SourceOut(
        id=row.id,
        type=row.type,
        name=row.name,
        enabled=row.enabled,
        config=mask_secrets(runtime.vault.decrypt(row.config_enc), SECRET_FIELDS),
        status=SourceStatusOut(ok=status_.ok, message=status_.message, last_seen=status_.last_seen),
        sensor_count=count,
    )


def _get_source(session: SessionDep, source_id: int) -> Source:
    row = session.get(Source, source_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Source inconnue")
    return row


@router.get("/sources", response_model=list[SourceOut])
def list_sources(runtime: RuntimeDep, session: SessionDep, _: AppDep) -> list[SourceOut]:
    rows = session.scalars(select(Source).order_by(Source.id)).all()
    return [_source_out(runtime, session, r) for r in rows]


@router.post("/sources", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
async def create_source(
    body: SourceIn, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> SourceOut:
    try:
        config = parse_config(body.config)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, exc.errors(include_url=False)
        ) from exc
    row = Source(
        type=config.type,
        name=body.name,
        config_enc=runtime.vault.encrypt(config.model_dump()),
        enabled=body.enabled,
        created_at=time.time(),
    )
    session.add(row)
    _audit(session, token.name, "source.create", name=body.name, type=config.type)
    session.commit()
    await runtime.restart_sources()
    return _source_out(runtime, session, row)


@router.patch("/sources/{source_id}", response_model=SourceOut)
async def update_source(
    source_id: int, body: SourceIn, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> SourceOut:
    row = _get_source(session, source_id)
    merged = merge_secrets(body.config, runtime.vault.decrypt(row.config_enc), SECRET_FIELDS)
    try:
        config = parse_config(merged)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, exc.errors(include_url=False)
        ) from exc
    if config.type != row.type:
        raise HTTPException(status.HTTP_409_CONFLICT, "Le type d'une source ne se change pas")
    row.name, row.enabled = body.name, body.enabled
    row.config_enc = runtime.vault.encrypt(config.model_dump())
    _audit(session, token.name, "source.update", id=source_id)
    session.commit()
    await runtime.restart_sources()
    return _source_out(runtime, session, row)


@router.delete("/sources/{source_id}", response_model=MessageOut)
async def delete_source(
    source_id: int, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> MessageOut:
    row = _get_source(session, source_id)
    if session.scalar(select(func.count(Sensor.id)).where(Sensor.source_id == source_id)):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Des capteurs utilisent cette source : supprimez-les d'abord"
        )
    session.delete(row)
    _audit(session, token.name, "source.delete", id=source_id)
    session.commit()
    runtime.source_status.pop(source_id, None)
    await runtime.restart_sources()
    return MessageOut(message="Source supprimée")


@router.post("/sources/test", response_model=ConnectionReportOut)
async def test_config(body: SourceIn, _: AdminDep) -> ConnectionReportOut:
    """Teste une configuration avant de l'enregistrer."""
    try:
        connector = build_source(parse_config(body.config))
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, exc.errors(include_url=False)
        ) from exc
    try:
        return ConnectionReportOut(**asdict(await connector.test()))
    finally:
        await connector.close()


@router.post("/sources/{source_id}/test", response_model=ConnectionReportOut)
async def test_source(source_id: int, runtime: RuntimeDep, _: AdminDep) -> ConnectionReportOut:
    try:
        connector = runtime.build_connector(source_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    try:
        return ConnectionReportOut(**asdict(await connector.test()))
    finally:
        await connector.close()


@router.get("/sources/{source_id}/discover", response_model=list[DiscoveredOut])
async def discover(
    source_id: int, runtime: RuntimeDep, session: SessionDep, _: AdminDep
) -> list[DiscoveredOut]:
    """Séries binaires que la source propose, avec des valeurs suggérées modifiables."""
    _get_source(session, source_id)
    connector = runtime.build_connector(source_id)
    try:
        found = await connector.discover()
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Découverte impossible : {exc}") from exc
    finally:
        await connector.close()
    existing = dict(
        session.execute(
            select(Sensor.external_key, Sensor.id).where(Sensor.source_id == source_id)
        ).all()
    )
    for series in found:
        if series.key.endswith("/contact") and series.suggested_kind == SensorKind.OTHER.value:
            series.suggested_kind = SensorKind.WINDOW.value
    return [DiscoveredOut(**asdict(s), sensor_id=existing.get(s.key)) for s in found]


@router.get("/sources/{source_id}/series", response_model=list[str])
async def list_series(
    source_id: int, runtime: RuntimeDep, _: AdminDep, prefix: str = ""
) -> list[str]:
    """Noms de séries d'une source à historique (pour choisir les clés météo)."""
    connector = runtime.build_connector(source_id)
    try:
        if not isinstance(connector, HistoryTableSource):
            return []
        return await connector.list_series(prefix)
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Lecture impossible : {exc}") from exc
    finally:
        await connector.close()


# ── capteurs ────────────────────────────────────────────────────────────────
def sensor_out(session: SessionDep, row: Sensor) -> SensorOut:
    out = SensorOut.model_validate(row)
    if row.value_type == "numeric":
        out.state_label = format_measure(row.value, row.unit)
        return out
    if row.value_type == "message":
        seen = row.last_seen_ts
        out.state_label = (
            "aucun message"
            if seen is None
            else f"reçu il y a {format_duration(time.time() - seen)}"
        )
        return out
    out.state_label = state_label(SensorKind(row.kind), row.state, row.category)
    out.episode_count = (
        session.scalar(select(func.count(Episode.id)).where(Episode.sensor_id == row.id)) or 0
    )
    return out


def _get_sensor(session: SessionDep, sensor_id: int) -> Sensor:
    row = session.get(Sensor, sensor_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Capteur inconnu")
    return row


@router.get("/sensors", response_model=list[SensorOut])
def list_sensors(session: SessionDep, _: AppDep) -> list[SensorOut]:
    rows = session.scalars(select(Sensor).order_by(Sensor.room, Sensor.name)).all()
    return [sensor_out(session, r) for r in rows]


@router.post("/sensors", response_model=SensorOut, status_code=status.HTTP_201_CREATED)
async def create_sensor(
    body: SensorIn, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> SensorOut:
    source = _get_source(session, body.source_id)
    error = None
    if source.type == "mqtt_topics":
        error = key_error(body.external_key, body.value_type)
    elif body.value_type == "message":
        error = "Suivre l'arrivée des messages demande une source « MQTT, tous les messages »"
    if error is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, error)
    if body.value_type == "message":
        body.category = "service"
    if body.category == "security" and body.value_type != "binary":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Un capteur de sécurité est binaire"
        )
    row = Sensor(**body.model_dump(mode="json"), created_at=time.time())
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Cette série est déjà suivie") from exc
    _audit(session, token.name, "sensor.create", name=body.name, key=body.external_key)
    if row.category == "security":
        _add_security_rule(session, row)
    session.commit()
    await asyncio.to_thread(runtime.engine.sync_sensor, row.id)
    runtime.engine.reload_rules()
    await runtime.restart_sources()
    return sensor_out(session, row)


@router.patch("/sensors/{sensor_id}", response_model=SensorOut)
async def update_sensor(
    sensor_id: int, body: SensorPatch, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> SensorOut:
    row = _get_sensor(session, sensor_id)
    changes = body.model_dump(exclude_unset=True, mode="json")
    if changes.get("invert", row.invert) != row.invert and row.state is not None:
        # Changer la polarité invalide l'historique déjà interprété.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "La polarité ne se change pas sur un capteur qui a déjà des données : "
            "supprimez-le puis recréez-le",
        )
    for key, value in changes.items():
        setattr(row, key, value)
    _audit(session, token.name, "sensor.update", id=sensor_id, **changes)
    session.commit()
    await asyncio.to_thread(runtime.engine.sync_sensor, sensor_id)
    await runtime.restart_sources()
    return sensor_out(session, row)


@router.delete("/sensors/{sensor_id}", response_model=MessageOut)
async def delete_sensor(
    sensor_id: int, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> MessageOut:
    """Supprime le capteur et son historique dans `vigie.db`. La source n'est pas touchée."""
    row = _get_sensor(session, sensor_id)
    session.delete(row)
    _audit(session, token.name, "sensor.delete", id=sensor_id, name=row.name)
    # Les règles créées pour lui seul disparaissent avec lui.
    for rule in session.scalars(select(Rule).where(Rule.created_by == SYSTEM_ACTOR)):
        if sensor_ids_of(parse_rule(rule.definition)) == {sensor_id}:
            session.delete(rule)
    session.commit()
    runtime.engine.reload_rules()
    await asyncio.to_thread(runtime.engine.sync_sensor, sensor_id)
    await runtime.restart_sources()
    return MessageOut(message="Capteur supprimé")


SYSTEM_ACTOR = "système"


def _add_security_rule(session: SessionDep, sensor: Sensor) -> None:
    """Capteur de sécurité : une règle de menace sur-mesure, créée avec lui.

    Hors modèle et hors budget : un détecteur de fumée actif n'a pas à être « inhabituel ».
    """
    entry = entry_for_key(sensor.external_key)
    label = entry.label if entry is not None and entry.category == "security" else None
    spec = RuleSpec(
        when=StateCondition(op="state", sensor_ids=[sensor.id], state=1),
        severity="threat",
    )
    now = time.time()
    session.add(
        Rule(
            name=f"{label or 'Sécurité'} : {sensor.name}"[:160],
            definition=spec.model_dump(mode="json"),
            created_by=SYSTEM_ACTOR,
            created_at=now,
        )
    )
    session.add(
        AuditLog(
            ts=now,
            actor=SYSTEM_ACTOR,
            action="rule.create",
            detail={"via": "capteur de sécurité", "sensor_id": sensor.id},
        )
    )


@router.post("/sensors/{sensor_id}/backfill", response_model=BackfillOut)
async def backfill(
    sensor_id: int, runtime: RuntimeDep, session: SessionDep, _: AdminDep
) -> BackfillOut:
    """Importe l'historique disponible. Réservé à un capteur qui n'a encore aucun évènement."""
    row = _get_sensor(session, sensor_id)
    if row.state is not None or row.value_ts is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Ce capteur a déjà des données")
    try:
        transitions = await runtime.backfill_sensor(sensor_id)
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Import impossible : {exc}") from exc
    return BackfillOut(transitions=transitions)


# ── paramètres ──────────────────────────────────────────────────────────────
def _settings_out(settings: AppSettings) -> SettingsOut:
    data = settings.model_dump(mode="json")
    data["synology"] = mask_secrets(data["synology"], SYNOLOGY_SECRETS)
    data["telegram"] = mask_secrets(data["telegram"], TELEGRAM_SECRETS)
    return SettingsOut.model_validate(data)


@router.get("/settings", response_model=SettingsOut)
def get_app_settings(runtime: RuntimeDep, _: AdminDep) -> SettingsOut:
    return _settings_out(runtime.app_settings)


@router.put("/settings", response_model=SettingsOut)
async def put_app_settings(
    body: AppSettings, runtime: RuntimeDep, session: SessionDep, token: AdminDep
) -> SettingsOut:
    current = runtime.app_settings
    data = body.model_dump(mode="json")
    data["synology"] = merge_secrets(
        data["synology"], current.synology.model_dump(mode="json"), SYNOLOGY_SECRETS
    )
    data["telegram"] = merge_secrets(
        data["telegram"], current.telegram.model_dump(mode="json"), TELEGRAM_SECRETS
    )
    new = AppSettings.model_validate(data)
    await asyncio.to_thread(runtime.update_app_settings, new)
    _audit(session, token.name, "settings.update")
    session.commit()
    if new.alerts != current.alerts or new.location != current.location:
        await asyncio.to_thread(runtime.engine.refit)  # le seuil dépend du budget et du fuseau
    if new.weather != current.weather or new.location != current.location:
        try:
            await runtime.refresh_weather()
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Paramètres enregistrés, mais météo illisible : {exc}"
            ) from exc
    return _settings_out(new)


@router.post("/settings/synology/test", response_model=MessageOut)
async def test_synology(runtime: RuntimeDep, _: AdminDep) -> MessageOut:
    chat = runtime.chat()
    if chat is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Synology Chat n'est pas activé")
    try:
        await chat.send("vigie : message de test. Le canal est correctement relié.")
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Envoi impossible : {exc}") from exc
    return MessageOut(message="Message envoyé dans le canal")


@router.post("/settings/synology/certificate", response_model=CertificateOut)
async def synology_certificate(runtime: RuntimeDep, _: AdminDep) -> CertificateOut:
    """Lit le certificat présenté par le NAS, à vérifier puis épingler."""
    try:
        pem = await asyncio.to_thread(fetch_certificate, runtime.app_settings.synology.incoming_url)
    except (SynologyError, OSError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Certificat illisible : {exc}") from exc
    return CertificateOut(pem=pem)


@router.get("/settings/telegram", response_model=TelegramStatusOut)
def telegram_status(runtime: RuntimeDep, _: AdminDep) -> TelegramStatusOut:
    """État du bot, et discussions qui lui ont écrit sans être autorisées."""
    allowed = set(runtime.app_settings.telegram.chat_ids)
    seen = [c for c in runtime.telegram_seen.values() if c["chat_id"] not in allowed]
    return TelegramStatusOut(
        ok=runtime.telegram_status["ok"],
        message=runtime.telegram_status["message"],
        pending_chats=[TelegramChatOut.model_validate(c) for c in seen],
    )


@router.post("/settings/telegram/test", response_model=MessageOut)
async def test_telegram(runtime: RuntimeDep, _: AdminDep) -> MessageOut:
    bot = runtime.telegram()
    if bot is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Telegram n'est pas activé")
    try:
        me = await bot.get_me()
        await bot.send("vigie : message de test. Cette discussion recevra les alertes.")
    except TelegramError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Envoi impossible : {exc}") from exc
    return MessageOut(message=f"Message envoyé par @{me.get('username')}")


# ── jetons ──────────────────────────────────────────────────────────────────
@router.get("/tokens", response_model=list[TokenOut])
def list_tokens(session: SessionDep, _: AdminDep) -> list[ApiToken]:
    return list(session.scalars(select(ApiToken).order_by(ApiToken.id)))


@router.post("/tokens", response_model=TokenCreated, status_code=status.HTTP_201_CREATED)
def create_api_token(body: TokenIn, session: SessionDep, token: AdminDep) -> TokenCreated:
    secret = create_token(session, body.name, list(body.scopes))
    _audit(session, token.name, "token.create", name=body.name, scopes=list(body.scopes))
    session.commit()
    row = session.scalars(select(ApiToken).order_by(ApiToken.id.desc()).limit(1)).one()
    return TokenCreated(**TokenOut.model_validate(row).model_dump(), token=secret)


@router.delete("/tokens/{token_id}", response_model=MessageOut)
def delete_token(token_id: int, session: SessionDep, token: AdminDep) -> MessageOut:
    row = session.get(ApiToken, token_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Jeton inconnu")
    if row.id == token.id:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Impossible de révoquer le jeton en cours d'usage"
        )
    session.delete(row)
    _audit(session, token.name, "token.delete", id=token_id)
    session.commit()
    return MessageOut(message="Jeton révoqué")
