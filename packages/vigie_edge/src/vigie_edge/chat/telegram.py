"""Connecteur Telegram : bot en interrogation longue (`getUpdates`), aucun port exposé.

- Les alertes partent dans chaque discussion autorisée (un groupe familial, en pratique).
  Une alerte du modèle porte deux boutons, « Normal » et « Anormal » : une réponse en un
  geste, qui marche aussi dans un groupe où le bot ne lit pas les messages ordinaires.
- Seules les discussions de la liste blanche sont écoutées. Les autres sont ignorées, mais
  mémorisées pour pouvoir les autoriser d'un clic dans la page web.
- Les messages transitent par les serveurs de Telegram : c'est le seul canal de chat qui
  sort du réseau local, et il est désactivé par défaut.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from vigie_edge.app_settings import TelegramSettings

API = "https://api.telegram.org"
POLL_TIMEOUT_S = 25


class TelegramError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Button:
    text: str
    data: str  # 64 octets au plus (limite de Telegram)


@dataclass(frozen=True, slots=True)
class Update:
    update_id: int
    chat_id: int
    chat_title: str
    user: str
    text: str = ""
    callback_id: str | None = None
    callback_data: str | None = None
    message_id: int | None = None
    message_text: str = ""


def _user(sender: dict[str, Any]) -> str:
    return str(sender.get("username") or sender.get("first_name") or sender.get("id") or "inconnu")


def parse_update(raw: dict[str, Any], bot_username: str = "") -> Update | None:
    """Message texte ou clic sur un bouton ; tout le reste est ignoré."""
    if "callback_query" in raw:
        query = raw["callback_query"]
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        return Update(
            update_id=int(raw["update_id"]),
            chat_id=int(chat.get("id", 0)),
            chat_title=str(chat.get("title") or chat.get("username") or ""),
            user=_user(query.get("from") or {}),
            callback_id=str(query["id"]),
            callback_data=str(query.get("data") or ""),
            message_id=message.get("message_id"),
            message_text=str(message.get("text") or ""),
        )
    message = raw.get("message") or raw.get("edited_message")
    if not message or "text" not in message:
        return None
    text = str(message["text"]).strip()
    # Dans un groupe, les commandes s'écrivent « /etat@nom_du_bot ».
    if bot_username and text.startswith("/"):
        head, _, rest = text.partition(" ")
        command, _, target = head.partition("@")
        if target and target.lower() != bot_username.lower():
            return None  # commande adressée à un autre bot
        text = f"{command} {rest}".strip()
    chat = message["chat"]
    return Update(
        update_id=int(raw["update_id"]),
        chat_id=int(chat["id"]),
        chat_title=str(chat.get("title") or chat.get("username") or chat.get("first_name") or ""),
        user=_user(message.get("from") or {}),
        text=text,
    )


class TelegramBot:
    name = "telegram"

    def __init__(
        self, settings: TelegramSettings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=f"{API}/bot{settings.bot_token}/",
            timeout=POLL_TIMEOUT_S + 10,
            transport=transport,
        )
        self.username = ""

    @property
    def chat_ids(self) -> list[int]:
        return list(self._settings.chat_ids)

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, **params: Any) -> Any:
        try:
            response = await self._client.post(method, json=params)
        except httpx.HTTPError as exc:
            raise TelegramError(f"Telegram injoignable : {type(exc).__name__}") from exc
        body = response.json() if response.content else {}
        if not body.get("ok"):
            # Le jeton du bot fait partie de l'URL : on ne remonte que la description.
            raise TelegramError(str(body.get("description") or f"erreur {response.status_code}"))
        return body.get("result")

    async def get_me(self) -> dict[str, Any]:
        me: dict[str, Any] = await self._call("getMe")
        self.username = str(me.get("username") or "")
        return me

    async def get_updates(self, offset: int, timeout: int = POLL_TIMEOUT_S) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = await self._call(
            "getUpdates",
            offset=offset,
            timeout=timeout,
            allowed_updates=["message", "callback_query"],
        )
        return result

    async def send_to(self, chat_id: int, text: str, buttons: list[Button] | None = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if buttons:
            params["reply_markup"] = {
                "inline_keyboard": [[{"text": b.text, "callback_data": b.data} for b in buttons]]
            }
        await self._call("sendMessage", **params)

    async def send(self, text: str, buttons: list[Button] | None = None) -> None:
        """Envoie dans toutes les discussions autorisées. Réussit si l'une d'elles reçoit."""
        if not self._settings.chat_ids:
            raise TelegramError("aucune discussion autorisée")
        errors = []
        for chat_id in self._settings.chat_ids:
            try:
                await self.send_to(chat_id, text, buttons)
            except TelegramError as exc:
                errors.append(f"{chat_id} : {exc}")
        if len(errors) == len(self._settings.chat_ids):
            raise TelegramError(" ; ".join(errors))

    async def typing(self, chat_id: int) -> None:
        await self._call("sendChatAction", chat_id=chat_id, action="typing")

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    async def close_buttons(self, chat_id: int, message_id: int, text: str) -> None:
        """Remplace le message d'alerte par sa version répondue, sans boutons."""
        await self._call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)


def alert_buttons(alert_id: int, reason: str) -> list[Button]:
    if reason == "ml":
        return [
            Button("✅ Normal", f"a:{alert_id}:normal"),
            Button("🚨 Anormal", f"a:{alert_id}:abnormal"),
        ]
    return [Button("👁 Vu", f"a:{alert_id}:seen")]


def parse_callback(data: str) -> tuple[int, str] | None:
    """`a:<alerte>:<normal|abnormal|seen>` → (alerte, verdict)."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "a" or not parts[1].isdigit():
        return None
    if parts[2] not in ("normal", "abnormal", "seen"):
        return None
    return int(parts[1]), parts[2]
