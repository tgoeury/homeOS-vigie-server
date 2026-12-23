"""Point d'entrée : `vigie-edge serve`, `vigie-edge openapi`."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from vigie_edge.homeos_config import ConfigError
from vigie_edge.settings import EdgeSettings, get_settings


def load_settings() -> EdgeSettings:
    """Réglages du service ; une config invalide arrête le démarrage avec un message clair."""
    try:
        return get_settings()
    except ConfigError as exc:
        message = str(exc)
    except ValidationError as exc:
        # Variable d'environnement mal typée (VIGIE_PORT=huit…).
        message = "\n".join(
            f"  {'.'.join(str(part) for part in err['loc'])} : {err['msg']}" for err in exc.errors()
        )
    sys.stderr.write(f"Configuration invalide :\n{message}\n")
    raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(prog="vigie-edge")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="Lance le service")
    openapi = sub.add_parser("openapi", help="Écrit le contrat OpenAPI")
    openapi.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    if args.command == "serve":
        cfg = load_settings()
        # Un seul worker, obligatoirement : ce processus détient les collecteurs et
        # l'unique accès en écriture à la base.
        # Arrêt borné : un flux SSE ouvert (page web) retiendrait l'arrêt indéfiniment.
        # 5 s laisse au lifespan le temps de publier "stopped" et de fermer la base
        # avant le SIGKILL de `docker stop` (10 s).
        uvicorn.run(
            "vigie_edge.main:create_app",
            factory=True,
            host=cfg.host,
            port=cfg.port,
            workers=1,
            timeout_graceful_shutdown=5,
        )
        return

    from vigie_edge.main import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(EdgeSettings(data_dir=Path(tmp), background=False, static_dir=Path(tmp)))
        text = json.dumps(app.openapi(), indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
