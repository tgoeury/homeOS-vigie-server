"""Profils homeOS : de l'auteur d'un message Synology Chat au profil du portail.

Le portail tient les profils du foyer (sans mot de passe) ; un profil peut porter le pseudo
Synology Chat de la personne (`synology_chat`). Vigie s'en sert pour attacher le profil à
l'accusé « vu » ou au label posé depuis le chat. Telegram n'a pas d'équivalent : rien.

Le SDK `homeos_profiles` ne lève jamais (portail injoignable → None) ; on garde le résultat
en mémoire quelques minutes pour ne pas interroger le portail à chaque message.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from vigie_edge import homeos_profiles

FOUND_TTL_S = 300.0
MISSING_TTL_S = 60.0  # un auteur inconnu (ou un portail muet) est réessayé plus tôt

Lookup = Callable[[str], dict[str, Any] | None]


def _portal_configured() -> bool:
    return homeos_profiles.portal_url() is not None


class ProfileResolver:
    def __init__(
        self,
        lookup: Lookup | None = None,
        *,
        enabled: Callable[[], bool] = _portal_configured,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup: Lookup = lookup or homeos_profiles.find_by_synology
        self._enabled = enabled
        self._clock = clock
        self._cache: dict[str, tuple[float, str | None]] = {}
        self._lock = threading.Lock()

    def synology(self, user: str) -> str | None:
        """Id du profil homeOS dont le pseudo Synology Chat vaut `user`, sinon None."""
        key = user.strip().casefold()
        if not key or not self._enabled():
            return None
        now = self._clock()
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        profile = self._lookup(user.strip())
        pid = profile.get("id") if isinstance(profile, dict) else None
        found = pid if isinstance(pid, str) and pid else None
        with self._lock:
            self._cache[key] = (now + (FOUND_TTL_S if found else MISSING_TTL_S), found)
        return found
