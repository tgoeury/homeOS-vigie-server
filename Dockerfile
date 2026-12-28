# syntax=docker/dockerfile:1
# Image vigie_edge : API, moteur de décision et page web dans un seul conteneur.
# Multi-architecture (amd64, arm64). Aucune donnée ni secret n'y est embarqué.

# ── 1. Page web : build statique, exécuté sur l'architecture de la machine de build ──
FROM --platform=$BUILDPLATFORM node:22-alpine AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-fund --no-audit
COPY web/ ./
RUN npx tsc --noEmit && npx vite build --outDir /static --emptyOutDir

# ── 2. Environnement Python, figé par uv.lock ──
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.25 /uv /bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages packages
# Seul vigie_edge et ses dépendances : ni la pile d'entraînement, ni celle des agents.
RUN uv sync --frozen --no-dev --no-editable --package vigie-edge
COPY --from=web /static /opt/venv/lib/python3.12/site-packages/vigie_edge/static

# ── 3. Image finale ──
FROM python:3.12-slim
RUN useradd --uid 1000 --create-home appuser && mkdir -p /app/data && chown appuser /app/data
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH VIGIE_DATA_DIR=/app/data VIGIE_HOST=0.0.0.0 VIGIE_PORT=8090 PYTHONUNBUFFERED=1
USER appuser
WORKDIR /app
VOLUME /app/data
EXPOSE 8090
# Sonde en bash : lancer un interpréteur Python toutes les 30 s coûtait ~40 fois plus de CPU.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD bash -c 'exec 3<>/dev/tcp/127.0.0.1/8090 && printf "GET /health HTTP/1.0\r\n\r\n" >&3 && read -r -t 4 _ c _ <&3 && [ "$c" = 200 ]' || exit 1
# Un seul worker, obligatoirement : ce processus détient les collecteurs et l'écriture en base.
CMD ["vigie-edge", "serve"]
