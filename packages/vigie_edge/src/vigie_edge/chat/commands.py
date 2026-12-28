"""Chemin déterministe du chat : réponses aux alertes et commandes, sans LLM.

Toujours disponible, y compris quand le service d'agents est arrêté.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from vigie_core.explain import format_duration, format_measure, sensor_label, state_label
from vigie_core.rules import describe, parse_rule
from vigie_core.types import SensorRole

from vigie_edge.db.models import Alert, AuditLog, Mode, Rule, Sensor
from vigie_edge.services.engine import Engine

HELP = (
    "Commandes : /etat · /ouverts · /mode absent on|off · /regles · /aide.\n"
    "Pour répondre à une alerte : « normal » ou « anormal »"
    " (ou « normal 12 » pour l'alerte n° 12).\n"
    "Pour accuser réception d'une alerte de règle ou de mode : « vu » (ou « vu 12 »)."
)
_NORMAL = {"normal", "normale", "ok", "1", "oui", "rien", "ras"}
_ABNORMAL = {"anormal", "anormale", "alerte", "2", "non", "ko", "suspect"}
_SEEN = {"vu", "vue", "lu", "recu"}
AWAY_MODE = "Absent"


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text.strip().lower())


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    handled: bool = True


class CommandHandler:
    def __init__(self, engine: Engine, session_factory: sessionmaker[Session]) -> None:
        self._engine = engine
        self._sf = session_factory

    def handle(
        self, user: str, text: str, now: float | None = None, *, profile_id: str | None = None
    ) -> Reply:
        """`profile_id` : profil homeOS de l'auteur, attaché aux réponses aux alertes."""
        now = now if now is not None else time.time()
        folded = _fold(text)
        if not folded:
            return Reply(HELP)
        words = folded.lstrip("/").split(" ")
        head = words[0]

        if folded.startswith("/") or head in {"etat", "ouverts", "aide", "regles", "mode", "help"}:
            if head in {"aide", "help"}:
                return Reply(HELP)
            if head == "etat":
                return Reply(self._status(now, only_active=False))
            if head == "ouverts":
                return Reply(self._status(now, only_active=True))
            if head == "regles":
                return Reply(self._rules())
            if head == "mode":
                return self._mode(user, words[1:], now)
            return Reply("Commande inconnue. " + HELP)

        if head in _SEEN and len(words) <= 2:
            target = words[1].lstrip("#") if len(words) == 2 else ""
            if target and not target.isdigit():
                return Reply("", handled=False)
            return self._seen(user, int(target) if target else None, now, profile_id)

        verdict = "normal" if head in _NORMAL else "abnormal" if head in _ABNORMAL else None
        if verdict is not None and len(words) <= 2:
            alert_id = (
                int(words[1].lstrip("#"))
                if len(words) == 2 and words[1].lstrip("#").isdigit()
                else None
            )
            if len(words) == 2 and alert_id is None:
                return Reply("", handled=False)
            return self._answer(user, verdict, alert_id, now, profile_id)

        return Reply("", handled=False)  # texte libre : à confier aux agents s'ils sont là

    # ── réponses aux alertes ────────────────────────────────────────────────
    def _answer(
        self,
        user: str,
        verdict: str,
        alert_id: int | None,
        now: float,
        profile_id: str | None = None,
    ) -> Reply:
        with self._sf() as session:
            query = select(Alert).where(Alert.reason == "ml")
            if alert_id is not None:
                query = query.where(Alert.id == alert_id)
            else:
                query = query.where(Alert.status.in_(("sent", "reminded", "pending")))
            alert = session.scalars(query.order_by(Alert.ts.desc()).limit(1)).first()
        if alert is None:
            return Reply(
                "Aucune alerte en attente de réponse."
                if alert_id is None
                else f"Alerte n° {alert_id} introuvable."
            )
        self._engine.answer_alert(
            alert.id, verdict, source="chat", user=user, profile_id=profile_id, now=now
        )
        word = "normale" if verdict == "normal" else "anormale"
        return Reply(f"Noté par {user} : alerte n° {alert.id} classée {word}.")

    def _seen(
        self, user: str, alert_id: int | None, now: float, profile_id: str | None = None
    ) -> Reply:
        """Accusé de réception d'une alerte de règle ou de mode : arrête les relances."""
        with self._sf() as session:
            query = select(Alert).where(Alert.reason != "ml")
            if alert_id is not None:
                query = query.where(Alert.id == alert_id)
            else:
                query = query.where(Alert.status.in_(("sent", "reminded", "pending")))
            alert = session.scalars(query.order_by(Alert.ts.desc()).limit(1)).first()
        if alert is None:
            return Reply(
                "Aucune alerte en attente d'accusé de réception."
                if alert_id is None
                else f"Alerte n° {alert_id} introuvable, ou alerte du modèle (« normal » ou "
                "« anormal »)."
            )
        self._engine.answer_alert(
            alert.id, None, source="chat", user=user, profile_id=profile_id, now=now
        )
        return Reply(f"Noté par {user} : alerte n° {alert.id} vue.")

    # ── commandes ───────────────────────────────────────────────────────────
    def _status(self, now: float, *, only_active: bool) -> str:
        lines: list[str] = []
        sensors = sorted(self._engine.sensors.values(), key=lambda s: s.label.lower())
        for rt in sensors:
            if not rt.enabled or rt.role == SensorRole.CONTEXT:
                continue
            if rt.numeric:
                if not only_active:
                    age = (
                        f" (relevé il y a {format_duration(now - rt.value_ts)})"
                        if rt.value_ts
                        else ""
                    )
                    lines.append(f"• {rt.label} : {format_measure(rt.value, rt.unit)}{age}")
                continue
            if rt.category == "service" and only_active:
                continue  # « ouverts » : un service n'est pas une ouverture
            if rt.value_type == "message":
                seen = f"reçu il y a {format_duration(now - rt.last_seen)}" if rt.last_seen else ""
                lines.append(f"• {rt.label} : {seen or 'aucun message'}")
                continue
            if only_active and rt.state != 1:
                continue
            since = f" depuis {format_duration(now - rt.state_since)}" if rt.state_since else ""
            lines.append(f"• {rt.label} : {state_label(rt.kind, rt.state, rt.category)}{since}")
        if not lines:
            return "Tout est fermé." if only_active else "Aucun capteur suivi."
        modes = [m.name for m in self._engine._modes if m.type == "armed"]
        footer = f"\nMode actif : {', '.join(modes)}." if modes else ""
        return "\n".join(lines) + footer

    def _rules(self) -> str:
        with self._sf() as session:
            rules = session.scalars(select(Rule).where(Rule.enabled).order_by(Rule.id)).all()
            rows = session.execute(select(Sensor.id, Sensor.room, Sensor.name)).all()
        names = {sensor_id: sensor_label(room, name) for sensor_id, room, name in rows}
        if not rules:
            return "Aucune règle active."
        lines = []
        for r in rules:
            spec = parse_rule(r.definition)
            kind = "rappel" if spec.severity == "reminder" else "menace"
            lines.append(f"• {r.name} ({kind}) — {describe(spec, names)}")
        return "\n".join(lines)

    def _mode(self, user: str, args: list[str], now: float) -> Reply:
        if len(args) != 2 or args[0] != "absent" or args[1] not in {"on", "off"}:
            return Reply("Usage : /mode absent on|off")
        activate = args[1] == "on"
        with self._sf() as session:
            mode = session.scalar(select(Mode).where(Mode.name == AWAY_MODE))
            if mode is None:
                mode = Mode(name=AWAY_MODE, type="armed", scope_all=True, sensor_ids=[])
                session.add(mode)
            mode.active = activate
            mode.activated_at = now if activate else None
            mode.expires_at = None
            session.add(
                AuditLog(
                    ts=now,
                    actor=f"chat:{user}",
                    action="mode.activate" if activate else "mode.deactivate",
                    detail={"mode": AWAY_MODE},
                )
            )
            session.commit()
        self._engine.reload_modes()
        self._engine._bus.publish({"type": "modes"})
        if activate:
            return Reply("Mode Absent activé : toute ouverture sera signalée immédiatement.")
        return Reply("Mode Absent désactivé.")
