"""Dépendances FastAPI : accès au runtime, session, authentification par jeton."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from vigie_edge.db.models import ApiToken
from vigie_edge.security import authenticate
from vigie_edge.services.runtime import Runtime


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def get_session(runtime: RuntimeDep) -> Iterator[Session]:
    with runtime.sf() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    # Repli pour EventSource, qui ne sait pas poser d'en-tête.
    return request.query_params.get("token")


def require(*scopes: str) -> Callable[[Request, Runtime], ApiToken]:
    """Exige un jeton portant l'une des portées (un jeton `admin` passe partout)."""

    def dependency(request: Request, runtime: RuntimeDep) -> ApiToken:
        token = _bearer(request)
        if not token:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Jeton manquant")
        with runtime.sf() as session:
            row = authenticate(session, token)
        if row is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Jeton invalide")
        if "admin" not in row.scopes and not set(scopes) & set(row.scopes):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Portée insuffisante")
        return row

    return dependency


AdminDep = Annotated[ApiToken, Depends(require("admin"))]
AppDep = Annotated[ApiToken, Depends(require("app", "agents"))]
LabDep = Annotated[ApiToken, Depends(require("lab"))]
