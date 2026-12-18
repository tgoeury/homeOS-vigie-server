"""Point d'entrée : `vigie-agents serve`, `vigie-agents eval`."""

from __future__ import annotations

import argparse
import asyncio

import uvicorn

from vigie_agents.config import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="vigie-agents")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="Lance le service")
    evaluate = sub.add_parser("eval", help="Évalue un modèle sur le jeu d'énoncés français")
    evaluate.add_argument("--model", default=None, help="fournisseur:nom (défaut : modèle local)")
    evaluate.add_argument(
        "--judge", default=None, help="Modèle externe qui note les réponses libres"
    )
    evaluate.add_argument("--limit", type=int, default=None, help="Nombre maximal d'énoncés")
    args = parser.parse_args()

    cfg = get_settings()
    if args.command == "serve":
        uvicorn.run("vigie_agents.service:create_app", factory=True, host=cfg.host, port=cfg.port)
        return

    from vigie_agents.evals import run_eval

    asyncio.run(run_eval(cfg, args.model or cfg.default_model, args.judge, args.limit))


if __name__ == "__main__":
    main()
