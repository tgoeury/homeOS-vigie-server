"""Connecteur Synology Chat.

Envoi : *webhook entrant* du canal dédié — tous les membres du canal reçoivent l'alerte.
Réception : *webhook sortant* du même canal (ou bot), que Synology Chat appelle en POST
`application/x-www-form-urlencoded` avec un jeton ; la réponse JSON `{"text": ...}` est
publiée dans le canal.

Le NAS présente d'ordinaire un certificat que rien ne reconnaît : on l'épingle (`ca_cert_pem`)
plutôt que de désactiver la vérification.
"""

from __future__ import annotations

import json
import ssl
from urllib.parse import urlsplit

import httpx

from vigie_edge.app_settings import SynologySettings
from vigie_edge.chat.base import IncomingMessage
from vigie_edge.security import constant_time_in


class SynologyError(RuntimeError):
    pass


def _verify(settings: SynologySettings) -> ssl.SSLContext | bool:
    if settings.ca_cert_pem.strip():
        context = ssl.create_default_context(cadata=settings.ca_cert_pem)
        # Le certificat par défaut de DSM n'est pas auto-signé : il est émis par une autorité
        # propre au NAS (« Synology Inc. CA »), que le NAS ne présente pas. On fait donc
        # confiance au certificat épinglé lui-même, même s'il n'est pas une racine.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        # Seul ce certificat est accepté. Le nom d'hôte n'est pas contrôlé, le NAS étant
        # joint par son adresse IP.
        context.check_hostname = False
        return context
    return settings.verify_tls


class SynologyChat:
    name = "synology"

    def __init__(self, settings: SynologySettings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(verify=_verify(settings), timeout=10.0)

    async def send(self, text: str) -> None:
        if not self._settings.incoming_url:
            raise SynologyError("webhook entrant non configuré")
        response = await self._client.post(
            self._settings.incoming_url, data={"payload": json.dumps({"text": text})}
        )
        response.raise_for_status()
        body = response.json()
        if not body.get("success", False):
            raise SynologyError(f"Synology Chat a refusé le message : {body.get('error')}")

    async def close(self) -> None:
        await self._client.aclose()

    def parse_incoming(self, form: dict[str, str]) -> IncomingMessage | None:
        """Valide le jeton d'un appel sortant et en extrait le message. None si refusé."""
        if not constant_time_in(form.get("token", ""), self._settings.outgoing_tokens):
            return None
        text = form.get("text", "").strip()
        trigger = form.get("trigger_word", "")
        # Le mot déclencheur fait partie du texte : on ne le retire que s'il sert de préfixe
        # technique (ex. « td »), pas quand c'est la réponse elle-même (« normal »).
        if trigger and text.lower().startswith(trigger.lower() + " "):
            text = text[len(trigger) :].strip()
        user = form.get("username") or form.get("user_id") or "inconnu"
        return IncomingMessage("synology", user, text)


def fetch_certificate(incoming_url: str) -> str:
    """Récupère le certificat présenté par le NAS, pour l'épingler (confiance au premier usage)."""
    parts = urlsplit(incoming_url)
    if parts.scheme != "https" or not parts.hostname:
        raise SynologyError("l'URL du webhook doit être en https")
    return ssl.get_server_certificate((parts.hostname, parts.port or 443), timeout=10)
