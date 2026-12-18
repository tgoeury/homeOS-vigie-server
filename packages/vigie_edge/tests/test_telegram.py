"""Connecteur Telegram, contre une fausse API Telegram : aucun appel réseau."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from edge_fixtures import AUTH, at
from fastapi.testclient import TestClient
from test_scenarios import setup_house
from vigie_edge.app_settings import TelegramSettings
from vigie_edge.chat.telegram import TelegramBot, parse_callback, parse_update
from vigie_edge.services.runtime import Runtime

FAMILY, STRANGER = -1001, 4242


class FakeTelegram:
    """Répond comme l'API Bot de Telegram et note chaque appel."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if self.down:
            raise httpx.ConnectError("réseau coupé")
        result: Any = True
        if method == "getMe":
            result = {"id": 1, "is_bot": True, "username": "vigie_maison_bot"}
        elif method == "getUpdates":
            result = [u for u in self.updates if u["update_id"] >= body.get("offset", 0)]
            self.updates = []
        elif method == "sendMessage":
            result = {"message_id": len(self.calls), "chat": {"id": body["chat_id"]}}
        return httpx.Response(200, json={"ok": True, "result": result})

    def sent(self, method: str = "sendMessage") -> list[dict[str, Any]]:
        return [body for name, body in self.calls if name == method]


def message(update_id: int, chat: int, text: str, user: str = "thomas") -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "chat": {"id": chat, "title": "Maison"},
            "from": {"username": user},
            "text": text,
        },
    }


def click(update_id: int, chat: int, data: str, text: str, user: str = "marie") -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"username": user},
            "data": data,
            "message": {"message_id": 99, "chat": {"id": chat}, "text": text},
        },
    }


@pytest.fixture
def telegram(runtime: Runtime) -> FakeTelegram:
    fake = FakeTelegram()
    cfg = TelegramSettings(enabled=True, bot_token="123:secret", chat_ids=[FAMILY])
    runtime.update_app_settings(runtime.app_settings.model_copy(update={"telegram": cfg}))
    runtime._telegram = TelegramBot(cfg, transport=httpx.MockTransport(fake.handler))
    return fake


def poll(runtime: Runtime) -> int:
    async def once() -> int:
        bot = runtime.telegram()
        assert bot is not None
        if not bot.username:
            await bot.get_me()
        count = await runtime.poll_telegram(bot, timeout=0)
        await asyncio.gather(*runtime._replies)  # réponses lancées en tâche de fond
        return count

    return asyncio.run(once())


def test_parsing_messages_commands_and_buttons() -> None:
    assert parse_update(message(1, 5, "/etat@vigie_maison_bot"), "vigie_maison_bot").text == "/etat"  # type: ignore[union-attr]
    assert parse_update(message(1, 5, "/etat@autre_bot"), "vigie_maison_bot") is None
    assert parse_update({"update_id": 3, "message": {"chat": {"id": 1}, "sticker": {}}}) is None
    update = parse_update(click(4, 5, "a:12:abnormal", "…"))
    assert update is not None and update.callback_data == "a:12:abnormal" and update.user == "marie"
    assert parse_callback("a:12:abnormal") == (12, "abnormal")
    assert parse_callback("a:x:normal") is None and parse_callback("autre") is None


def test_ml_alert_goes_to_every_channel_with_buttons(
    client: TestClient,
    runtime: Runtime,
    broker_db: Path,
    telegram: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = setup_house(client, runtime, broker_db)
    synology: list[str] = []

    class FakeSynology:
        name = "synology"

        async def send(self, text: str) -> None:
            synology.append(text)

    monkeypatch.setattr(runtime, "chat", lambda: FakeSynology())
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    assert asyncio.run(runtime.deliver_pending()) == 1
    sent = telegram.sent()
    assert len(synology) == 1 and len(sent) == 1 and sent[0]["chat_id"] == FAMILY
    buttons = sent[0]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["✅ Normal", "🚨 Anormal"]
    assert buttons[1]["callback_data"].endswith(":abnormal")


def test_one_channel_down_does_not_block_the_alert(
    client: TestClient, runtime: Runtime, broker_db: Path, telegram: FakeTelegram
) -> None:
    ids = setup_house(client, runtime, broker_db)
    telegram.down = True
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    # Telegram seul et injoignable : l'alerte reste à envoyer, elle sera retentée.
    assert asyncio.run(runtime.deliver_pending()) == 0
    assert client.get("/api/v1/alerts", headers=AUTH).json()[0]["delivery"] == "pending"


def test_a_button_click_labels_the_alert_and_closes_the_message(
    client: TestClient, runtime: Runtime, broker_db: Path, telegram: FakeTelegram
) -> None:
    ids = setup_house(client, runtime, broker_db)
    t = at(1, 3.0)
    runtime.engine.ingest(ids["door"], t, "False", now=t)
    runtime.engine.flush(t + 3)
    alert = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    telegram.updates = [click(10, FAMILY, f"a:{alert['id']}:abnormal", alert["message"])]
    assert poll(runtime) == 1
    after = client.get("/api/v1/alerts", headers=AUTH).json()[0]
    assert (
        after["status"] == "answered"
        and after["label"] == "abnormal"
        and after["answered_by"] == "marie"
    )
    assert telegram.sent("answerCallbackQuery")[0]["text"] == "Noté : 🚨 anormal"
    edited = telegram.sent("editMessageText")[0]["text"]
    assert edited.endswith("— 🚨 anormal (marie)") and "Normal ou anormal ?" not in edited
    # La mise à jour traitée n'est pas relue : l'offset est conservé en base.
    poll(runtime)
    assert telegram.sent("getUpdates")[-1]["offset"] == 11


def test_only_authorised_chats_are_heard(
    client: TestClient, runtime: Runtime, telegram: FakeTelegram
) -> None:
    telegram.updates = [
        message(20, STRANGER, "/mode absent on", user="intrus"),
        message(21, FAMILY, "/aide"),
    ]
    poll(runtime)
    assert client.get("/api/v1/modes", headers=AUTH).json() == []  # l'intrus n'a rien activé
    replies = telegram.sent()
    assert [r["chat_id"] for r in replies] == [FAMILY] and "Commandes" in replies[0]["text"]
    status = client.get("/api/v1/settings/telegram", headers=AUTH).json()
    assert status["pending_chats"][0]["chat_id"] == STRANGER  # proposé à l'autorisation


def test_token_is_masked_and_kept(
    client: TestClient, runtime: Runtime, telegram: FakeTelegram
) -> None:
    settings = client.get("/api/v1/settings", headers=AUTH).json()
    assert settings["telegram"]["bot_token"] == "********"
    settings["telegram"]["chat_ids"] = [FAMILY, STRANGER]
    client.put("/api/v1/settings", headers=AUTH, json=settings)
    assert runtime.app_settings.telegram.bot_token == "123:secret"
    assert runtime.app_settings.telegram.chat_ids == [FAMILY, STRANGER]
