"""Interface des connecteurs de chat."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    connector: str
    user: str
    text: str
    # Profil homeOS de l'auteur, quand il est connu (cf. vigie_edge.profiles).
    profile_id: str | None = None


class ChatConnector(Protocol):
    name: str

    async def send(self, text: str) -> None:
        """Publie un message dans le canal dédié. Lève une exception en cas d'échec."""
        ...
