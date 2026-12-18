"""Bundles du lab sur l'edge : réception, vérification, activation, retour arrière.

Rien n'entre sans passer, dans l'ordre : signature HMAC (le secret est partagé avec le
lab), extraction sans chemin hors du dossier, schéma de features identique à celui de
l'edge, auto-test (scores de référence rejoués, latence). Un bundle qui échoue n'est
jamais installé ; celui qui tournait continue.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import shutil
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from vigie_core.bundle import BundleError, BundleScorer, Manifest

from vigie_edge.db.models import AuditLog, Bundle
from vigie_edge.services.engine import Engine

log = structlog.get_logger(__name__)

MAX_ARCHIVE_BYTES = 40 * 1024 * 1024
KEEP_ARCHIVED = 3


class BundleRejected(ValueError):
    """Le bundle est refusé ; le message dit pourquoi."""


def _safe_extract(payload: bytes, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        for member in tar.getmembers():
            target = (dest / member.name).resolve()
            if not member.isfile() or dest.resolve() not in target.parents:
                raise BundleRejected(f"entrée d'archive refusée : {member.name}")
        tar.extractall(dest, filter="data")


class BundleStore:
    def __init__(
        self, root: Path, session_factory: sessionmaker[Session], engine: Engine, hmac_key: str
    ) -> None:
        self.root = root
        self._sf = session_factory
        self._engine = engine
        self._key = hmac_key

    # ── démarrage ───────────────────────────────────────────────────────────
    def load(self) -> None:
        """Recharge le bundle actif et le challenger. Un bundle illisible est désactivé."""
        active = shadow = None
        with self._sf() as session:
            for row in session.scalars(
                select(Bundle).where(Bundle.status.in_(("active", "shadow")))
            ):
                try:
                    scorer = BundleScorer.load(self.root / row.version)
                except (BundleError, OSError) as exc:
                    log.warning("bundle.unloadable", version=row.version, error=str(exc))
                    row.status = "archived"
                    continue
                if row.status == "active":
                    active = scorer
                else:
                    shadow = scorer
            session.commit()
        self._engine.set_bundles(active, shadow)

    # ── réception ───────────────────────────────────────────────────────────
    def install(self, payload: bytes, signature: str, mode: str, actor: str) -> Bundle:
        if mode not in ("active", "shadow"):
            raise BundleRejected("mode attendu : active ou shadow")
        if not self._key:
            raise BundleRejected("VIGIE_BUNDLE_HMAC_KEY n'est pas configuré : aucun bundle accepté")
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise BundleRejected("archive trop volumineuse")
        expected = hmac.new(self._key.encode(), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.strip().lower()):
            raise BundleRejected("signature invalide")

        self.root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=self.root, prefix=".reception-"))
        try:
            try:
                _safe_extract(payload, staging)
            except tarfile.TarError as exc:
                raise BundleRejected(f"archive illisible : {exc}") from exc
            try:
                manifest = Manifest.model_validate_json((staging / "manifest.json").read_text())
                scorer = BundleScorer.load(staging)
                test = scorer.self_test()
            except (BundleError, OSError, ValueError) as exc:
                raise BundleRejected(str(exc)) from exc
            final = self.root / manifest.version
            with self._sf() as session:
                if session.get(Bundle, manifest.version) is not None:
                    raise BundleRejected(f"le bundle {manifest.version} est déjà installé")
            if final.exists():
                shutil.rmtree(final)
            staging.rename(final)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        now = time.time()
        with self._sf() as session:
            row = Bundle(
                version=manifest.version,
                sha256=hashlib.sha256(payload).hexdigest(),
                manifest=manifest.model_dump(mode="json"),
                status="archived",
                installed_at=now,
                self_test=test,
            )
            session.add(row)
            session.add(
                AuditLog(
                    ts=now,
                    actor=actor,
                    action="bundle.install",
                    detail={"version": manifest.version, "mode": mode, **test},
                )
            )
            session.commit()
        log.info("bundle.installed", version=manifest.version, mode=mode, **test)
        if mode == "active":
            # Un nouveau champion rend caduc le challenger qui l'a précédé.
            with self._sf() as session:
                for row in session.scalars(select(Bundle).where(Bundle.status == "shadow")):
                    row.status = "archived"
                session.commit()
        return self.set_status(manifest.version, mode, actor)

    # ── changements d'état ──────────────────────────────────────────────────
    def set_status(self, version: str, status: str, actor: str) -> Bundle:
        """Rend un bundle actif ou challenger. L'ancien titulaire de ce rôle est archivé."""
        now = time.time()
        with self._sf() as session:
            row = session.get(Bundle, version)
            if row is None or row.status == "removed":
                raise BundleRejected(f"bundle {version} inconnu")
            for other in session.scalars(select(Bundle).where(Bundle.status == status)):
                if other.version != version:
                    other.status = "archived"
            row.status = status
            if status == "active":
                row.activated_at = now
            session.add(
                AuditLog(
                    ts=now, actor=actor, action=f"bundle.{status}", detail={"version": version}
                )
            )
            session.commit()
            self._prune(session)
        self.load()
        return row

    def use_builtin(self, actor: str) -> None:
        """Retour au modèle intégré : plus aucun bundle ne décide."""
        with self._sf() as session:
            for row in session.scalars(select(Bundle).where(Bundle.status == "active")):
                row.status = "archived"
            session.add(AuditLog(ts=time.time(), actor=actor, action="bundle.builtin", detail={}))
            session.commit()
        self.load()

    def drop_shadow(self, actor: str) -> None:
        with self._sf() as session:
            for row in session.scalars(select(Bundle).where(Bundle.status == "shadow")):
                row.status = "archived"
            session.add(AuditLog(ts=time.time(), actor=actor, action="bundle.unshadow", detail={}))
            session.commit()
        self.load()

    def _prune(self, session: Session) -> None:
        """Garde l'actif, le challenger et les trois derniers archivés ; supprime le reste."""
        archived = list(
            session.scalars(
                select(Bundle)
                .where(Bundle.status == "archived")
                .order_by(Bundle.installed_at.desc())
            )
        )
        for row in archived[KEEP_ARCHIVED:]:
            shutil.rmtree(self.root / row.version, ignore_errors=True)
            row.status = "removed"
        session.commit()

    def describe(self) -> list[dict[str, Any]]:
        with self._sf() as session:
            rows = session.scalars(
                select(Bundle)
                .where(Bundle.status != "removed")
                .order_by(Bundle.installed_at.desc())
            ).all()
            return [
                {
                    "version": r.version,
                    "status": r.status,
                    "installed_at": r.installed_at,
                    "activated_at": r.activated_at,
                    "tier": r.manifest.get("tier"),
                    "threshold": r.manifest.get("threshold"),
                    "metrics": r.manifest.get("metrics", {}),
                    "members": [
                        {"name": m["name"], "family": m["family"], "weight": m["weight"]}
                        for m in r.manifest.get("members", [])
                    ],
                    "self_test": r.self_test,
                }
                for r in rows
            ]
