"""Application FastAPI : API, flux SSE, métriques et SPA statique, dans un seul processus."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from vigie_edge import __version__, homeos_announce, homeos_profiles
from vigie_edge.api import config, live, mlops
from vigie_edge.services.runtime import Runtime
from vigie_edge.settings import EdgeSettings, get_settings

DEFAULT_STATIC = Path(__file__).parent / "static"


def announce(cfg: EdgeSettings) -> None:
    """Annonce l'edge au portail homeOS. Ne lève jamais (cf. homeos_announce)."""
    public = cfg.public_url.rstrip("/") or None
    homeos_announce.announce(
        "vigie",
        "Vigie",
        port=cfg.port,
        url=public,
        health_url=f"{public}/health" if public else None,
        description="Veille sur la maison : habitudes, règles, alertes",
        category="security",
        icon="shield",
        order=10,
        version=__version__,
        mqtt_host=cfg.registry_mqtt_host,
        mqtt_port=cfg.registry_mqtt_port,
    )


def create_app(cfg: EdgeSettings | None = None) -> FastAPI:
    cfg = cfg or get_settings()
    logging.basicConfig(level=cfg.log_level.upper(), format="%(message)s")
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[cfg.log_level.upper()]
        )
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = Runtime(cfg)
        app.state.runtime = runtime
        await runtime.start()
        if cfg.background and cfg.registry_mqtt_host:
            announce(cfg)
        try:
            yield
        finally:
            # Publie "stopped" (attente bornée à 2 s) hors de la boucle d'événements.
            await asyncio.to_thread(homeos_announce.stop_all)
            await runtime.stop()

    app = FastAPI(
        title="homeOS vigie — edge",
        version=__version__,
        description="Détection d'évènements anormaux sur capteurs binaires.",
        lifespan=lifespan,
    )

    @app.exception_handler(HTTPException)
    async def problem(_: Request, exc: HTTPException) -> JSONResponse:
        # Erreurs au format RFC 9457.
        return JSONResponse(
            status_code=exc.status_code,
            media_type="application/problem+json",
            content={"title": exc.detail, "status": exc.status_code},
        )

    @app.get("/health", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.include_router(config.router)
    app.include_router(live.router)
    app.include_router(mlops.router)

    static = cfg.static_dir or DEFAULT_STATIC
    if (static / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Response:
            # Toute route inconnue rend la SPA, qui gère sa propre navigation.
            if path.startswith("api/"):
                raise HTTPException(404, "Route inconnue")
            candidate = (static / path).resolve()
            if path and candidate.is_file() and static.resolve() in candidate.parents:
                return FileResponse(candidate)
            # Sélecteur de profil du portail (vide sans HOMEOS_PORTAL_URL) : il donne le thème.
            page = (static / "index.html").read_text(encoding="utf-8")
            tag = homeos_profiles.picker_tag("vigie")
            return HTMLResponse(
                page.replace("</head>", f"    {tag}\n  </head>", 1) if tag else page
            )

    return app
