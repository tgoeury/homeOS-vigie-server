"""Point d'entrée : `vigie-lab train | check | drift | serve | snapshot`."""

from __future__ import annotations

import argparse
import json
import sys


def main() -> None:
    parser = argparse.ArgumentParser(prog="vigie-lab")
    sub = parser.add_subparsers(dest="command", required=True)
    train = sub.add_parser("train", help="Entraînement complet, puis envoi du bundle à l'edge")
    train.add_argument("--no-push", action="store_true", help="Ne pas envoyer le bundle")
    sub.add_parser("check", help="Réentraîne si un déclencheur le justifie")
    sub.add_parser("drift", help="Mesure la dérive et l'envoie à l'edge")
    sub.add_parser("snapshot", help="Prend un instantané des données de l'edge")
    sub.add_parser("serve", help="Lance les flows Prefect planifiés")
    args = parser.parse_args()

    from vigie_lab import pipeline
    from vigie_lab.config import get_settings
    from vigie_lab.edge import EdgeClient
    from vigie_lab.homeos_config import ConfigError

    try:
        cfg = get_settings()
    except ConfigError as exc:
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    edge = EdgeClient(cfg)
    if args.command == "serve":
        from vigie_lab.flows import serve_all

        serve_all()
        return
    if args.command == "snapshot":
        print(pipeline.take_snapshot(cfg, edge))
        return
    if args.command == "train":
        result = pipeline.run_training(cfg, edge, "lancement manuel", push=not args.no_push)
    elif args.command == "check":
        result = pipeline.run_check(cfg, edge) or {"résultat": "rien ne justifie un réentraînement"}
    else:
        result = pipeline.run_drift(cfg, edge)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
