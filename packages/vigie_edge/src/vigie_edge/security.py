"""Jetons d'accès et chiffrement des secrets stockés en base."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from vigie_edge.db.models import ApiToken

SCOPES = ("admin", "app", "lab", "agents")
MASK = "********"


def hash_token(token: str) -> str:
    # Jeton à forte entropie (256 bits) : un hachage simple suffit, pas besoin de KDF lent.
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return "vigie_" + secrets.token_urlsafe(32)


def create_token(session: Session, name: str, scopes: list[str], token: str | None = None) -> str:
    token = token or new_token()
    session.add(
        ApiToken(name=name, token_hash=hash_token(token), scopes=scopes, created_at=time.time())
    )
    return token


def authenticate(session: Session, token: str) -> ApiToken | None:
    row = session.scalar(select(ApiToken).where(ApiToken.token_hash == hash_token(token)))
    if row is not None and (row.last_used_at is None or time.time() - row.last_used_at > 300):
        row.last_used_at = (
            time.time()
        )  # mis à jour au plus toutes les 5 min : pas d'écriture par requête
        session.commit()
    return row


def constant_time_in(candidate: str, allowed: list[str]) -> bool:
    return any(hmac.compare_digest(candidate.encode(), a.encode()) for a in allowed if a)


class Vault:
    """Chiffre les configurations qui contiennent des secrets (jetons de source, webhooks)."""

    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key.encode())

    @classmethod
    def from_settings(cls, secret_key: str, data_dir: Path) -> Vault:
        if secret_key:
            return cls(secret_key)
        # Sans VIGIE_SECRET_KEY, une clé est créée à côté de la base (droits 0600). Pratique
        # en développement ; en production, fournir la clé par l'environnement.
        path = data_dir / "secret.key"
        if not path.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(Fernet.generate_key())
        return cls(path.read_text().strip())

    def encrypt(self, data: dict[str, Any]) -> str:
        return self._fernet.encrypt(json.dumps(data).encode()).decode()

    def decrypt(self, blob: str) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(self._fernet.decrypt(blob.encode()))
        return result


def mask_secrets(data: dict[str, Any], secret_fields: set[str]) -> dict[str, Any]:
    """Copie où les champs secrets non vides sont masqués, pour les réponses d'API."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in secret_fields and value:
            out[key] = [MASK] * len(value) if isinstance(value, list) else MASK
        else:
            out[key] = value
    return out


def merge_secrets(
    new: dict[str, Any], old: dict[str, Any], secret_fields: set[str]
) -> dict[str, Any]:
    """Un champ secret renvoyé masqué par le client garde sa valeur enregistrée."""
    out = dict(new)
    for key in secret_fields:
        value = out.get(key)
        if value == MASK or (isinstance(value, list) and value and all(v == MASK for v in value)):
            out[key] = old.get(key)
    return out
