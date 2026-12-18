"""Routes MLOps : bundles du lab, état d'entraînement, rapports."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, File, Header, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from vigie_edge.api.deps import AdminDep, AppDep, LabDep, RuntimeDep, SessionDep
from vigie_edge.db.models import AuditLog, Bundle, Label, Observation, Setting
from vigie_edge.services.bundles import BundleRejected

router = APIRouter(prefix="/api/v1")
REPORTS_KEY = "mlops.reports"
REQUEST_KEY = "mlops.training_request"
LAB_SEEN_KEY = "mlops.lab_last_seen"
MAX_REPORTS = 30


class BundleOut(BaseModel):
    version: str
    status: str
    installed_at: float
    activated_at: float | None
    tier: int | None
    threshold: float | None
    metrics: dict[str, float]
    members: list[dict[str, Any]]
    self_test: dict[str, float]


class TrainingStateOut(BaseModel):
    labels: int
    last_label_at: float | None
    requested_at: float | None
    sensors_changed_at: float | None
    active_version: str | None
    shadow_version: str | None


class ShadowComparison(BaseModel):
    version: str
    since: float | None
    observations: int
    episodes: int
    active_alerts: int = Field(description="Épisodes signalés par le modèle actif")
    shadow_alerts: int = Field(description="Épisodes que le challenger aurait signalés")
    both: int
    shadow_alerts_labelled_abnormal: int
    shadow_alerts_labelled_normal: int


class MlopsStatusOut(BaseModel):
    bundles: list[BundleOut]
    builtin_active: bool
    reports: list[dict[str, Any]]
    requested_at: float | None
    lab_last_seen: float | None
    hmac_configured: bool
    shadow: ShadowComparison | None


def _setting(session: SessionDep, key: str, default: Any) -> Any:
    row = session.get(Setting, key)
    return json.loads(row.value) if row is not None else default


def _put_setting(session: SessionDep, key: str, value: Any) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)


# ── bundles ─────────────────────────────────────────────────────────────────
@router.post("/models/bundles", response_model=BundleOut, status_code=status.HTTP_201_CREATED)
async def upload_bundle(
    runtime: RuntimeDep,
    token: LabDep,
    archive: UploadFile = File(...),
    signature: str = Header(alias="X-Vigie-Signature"),
    mode: str = Query(default="shadow", pattern="^(active|shadow)$"),
) -> BundleOut:
    """Reçoit un bundle du lab : `active` (champion) ou `shadow` (challenger)."""
    payload = await archive.read()
    try:
        await asyncio.to_thread(runtime.bundles.install, payload, signature, mode, token.name)
    except BundleRejected as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Bundle refusé : {exc}") from exc
    runtime.bus.publish({"type": "model"})
    return BundleOut.model_validate(runtime.bundles.describe()[0])


@router.get("/models/bundles", response_model=list[BundleOut])
def list_bundles(runtime: RuntimeDep, _: AppDep) -> list[BundleOut]:
    return [BundleOut.model_validate(b) for b in runtime.bundles.describe()]


@router.post("/models/bundles/{version}/activate", response_model=BundleOut)
async def activate_bundle(version: str, runtime: RuntimeDep, token: AdminDep) -> BundleOut:
    """Promeut un challenger, ou revient à un bundle archivé."""
    try:
        await asyncio.to_thread(runtime.bundles.set_status, version, "active", token.name)
    except BundleRejected as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    runtime.bus.publish({"type": "model"})
    return next(
        BundleOut.model_validate(b) for b in runtime.bundles.describe() if b["version"] == version
    )


@router.post("/models/builtin", status_code=status.HTTP_204_NO_CONTENT)
async def use_builtin(runtime: RuntimeDep, token: AdminDep) -> None:
    """Retour au modèle intégré (profil d'habitudes)."""
    await asyncio.to_thread(runtime.bundles.use_builtin, token.name)
    runtime.bus.publish({"type": "model"})


@router.delete("/models/shadow", status_code=status.HTTP_204_NO_CONTENT)
async def drop_shadow(runtime: RuntimeDep, token: AdminDep) -> None:
    await asyncio.to_thread(runtime.bundles.drop_shadow, token.name)
    runtime.bus.publish({"type": "model"})


# ── lab ─────────────────────────────────────────────────────────────────────
@router.get("/mlops/training-state", response_model=TrainingStateOut)
def training_state(runtime: RuntimeDep, session: SessionDep, _: LabDep) -> TrainingStateOut:
    """Ce dont le lab a besoin pour décider de réentraîner."""
    _put_setting(session, LAB_SEEN_KEY, time.time())
    session.commit()
    labels, last = session.execute(select(func.count(Label.id), func.max(Label.created_at))).one()
    changed = session.scalar(select(func.max(AuditLog.ts)).where(AuditLog.action.like("sensor.%")))
    active = runtime.engine.bundle
    shadow = runtime.engine.shadow
    return TrainingStateOut(
        labels=labels or 0,
        last_label_at=last,
        requested_at=_setting(session, REQUEST_KEY, None),
        sensors_changed_at=changed,
        active_version=active.version if active else None,
        shadow_version=shadow.version if shadow else None,
    )


@router.post("/mlops/training-request", status_code=status.HTTP_202_ACCEPTED)
def request_training(session: SessionDep, token: AdminDep) -> dict[str, float]:
    """Demande un entraînement : le lab la verra à son prochain passage."""
    now = time.time()
    _put_setting(session, REQUEST_KEY, now)
    session.add(AuditLog(ts=now, actor=token.name, action="mlops.training_request", detail={}))
    session.commit()
    return {"requested_at": now}


@router.post("/mlops/reports", status_code=status.HTTP_204_NO_CONTENT)
def post_report(
    report: dict[str, Any], runtime: RuntimeDep, session: SessionDep, _: LabDep
) -> None:
    """Rapport du lab (entraînement ou dérive), gardé pour l'onglet MLOps."""
    if report.get("type") not in ("training", "drift"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "type de rapport inconnu")
    _put_setting(session, LAB_SEEN_KEY, time.time())
    reports = [report, *_setting(session, REPORTS_KEY, [])][:MAX_REPORTS]
    _put_setting(session, REPORTS_KEY, reports)
    session.commit()
    runtime.bus.publish({"type": "model"})


def _shadow_comparison(runtime: RuntimeDep, session: SessionDep) -> ShadowComparison | None:
    shadow = runtime.engine.shadow
    if shadow is None:
        return None
    row = session.get(Bundle, shadow.version)
    since = row.activated_at or row.installed_at if row else None
    observations = session.execute(
        select(
            Observation.id, Observation.episode_id, Observation.decided_by, Observation.shadow_alert
        ).where(Observation.shadow_version == shadow.version)
    ).all()
    latest: dict[int, str] = dict(
        session.execute(
            select(Label.observation_id, Label.value)
            .where(Label.observation_id.in_([o.id for o in observations]))
            .order_by(Label.id)
        ).all()
    )
    episodes: dict[int, dict[str, Any]] = {}
    for obs_id, episode, decided, shadow_alert in observations:
        e = episodes.setdefault(episode, {"active": False, "shadow": False, "labels": []})
        e["active"] |= decided == "ml"
        e["shadow"] |= bool(shadow_alert)
        if obs_id in latest:
            e["labels"].append(latest[obs_id])
    shadow_eps = [e for e in episodes.values() if e["shadow"]]
    return ShadowComparison(
        version=shadow.version,
        since=since,
        observations=len(observations),
        episodes=len(episodes),
        active_alerts=sum(e["active"] for e in episodes.values()),
        shadow_alerts=len(shadow_eps),
        both=sum(e["active"] and e["shadow"] for e in episodes.values()),
        shadow_alerts_labelled_abnormal=sum("abnormal" in e["labels"] for e in shadow_eps),
        shadow_alerts_labelled_normal=sum(
            bool(e["labels"]) and "abnormal" not in e["labels"] for e in shadow_eps
        ),
    )


@router.get("/mlops/status", response_model=MlopsStatusOut)
def mlops_status(runtime: RuntimeDep, session: SessionDep, _: AppDep) -> MlopsStatusOut:
    return MlopsStatusOut(
        bundles=[BundleOut.model_validate(b) for b in runtime.bundles.describe()],
        builtin_active=runtime.engine.bundle is None,
        reports=_setting(session, REPORTS_KEY, []),
        requested_at=_setting(session, REQUEST_KEY, None),
        lab_last_seen=_setting(session, LAB_SEEN_KEY, None),
        hmac_configured=bool(runtime.cfg.bundle_hmac_key),
        shadow=_shadow_comparison(runtime, session),
    )
