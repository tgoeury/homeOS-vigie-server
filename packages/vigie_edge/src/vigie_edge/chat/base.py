"""Interface des connecteurs de chat."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    connector: str
    user: str
    text: str


class ChatConnector(Protocol):
    name: str

    async def send(self, text: str) -> None:
        """Publie un message dans le canal dédié. Lève une exception en cas d'échec."""
        ...
