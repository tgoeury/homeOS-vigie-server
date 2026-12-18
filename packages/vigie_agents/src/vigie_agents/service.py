"""Service HTTP de vigie_agents. Sans état : tout le contexte arrive dans la requête."""

from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import asdict

import structlog
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic_ai.exceptions import AgentRunError, UserError

from vigie_agents import __version__
from vigie_agents.config import AgentSettings, get_settings
from vigie_agents.models import ModelError, provider_status
from vigie_agents.pipeline import interpret
from vigie_agents.schemas import InterpretRequest, InterpretResponse, ProviderOut, StatusOut


def create_app(settings: AgentSettings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(level=cfg.log_level.upper(), format="%(message)s")
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[cfg.log_level.upper()]
        )
    )
    app = FastAPI(title="homeOS vigie — agents", version=__version__)

    def authorized(request: Request) -> None:
        # Sans ce contrôle, n'importe qui sur le réseau pourrait consommer le modèle,
        # y compris les crédits d'un fournisseur externe.
        if not cfg.token:
            return
        sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(sent.encode(), cfg.token.encode()):
            raise HTTPException(401, "Jeton refusé")

    @app.get("/health", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/v1/status", response_model=StatusOut, dependencies=[Depends(authorized)])
    async def status() -> StatusOut:
        providers = await provider_status(cfg)
        return StatusOut(
            default_model=cfg.default_model, providers=[ProviderOut(**asdict(p)) for p in providers]
        )

    @app.post("/v1/interpret", response_model=InterpretResponse, dependencies=[Depends(authorized)])
    async def interpret_route(request: InterpretRequest) -> InterpretResponse:
        try:
            return await asyncio.wait_for(interpret(request, cfg), timeout=cfg.request_timeout_s)
        except (ModelError, UserError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "Le modèle n'a pas répondu à temps") from exc
        except AgentRunError as exc:
            raise HTTPException(
                502, f"Le modèle n'a pas produit de réponse exploitable : {exc}"
            ) from exc

    return app
