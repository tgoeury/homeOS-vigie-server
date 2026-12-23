"""Bascule homeOS : ancien vigie.env → config.yml de l'installateur du portail.

    python tools/convert_env.py <ancien vigie.env> <nouveau config.yml>

Part de config.example.yml (commentaires compris) et y reporte les valeurs VIGIE_<CLÉ> de
l'ancien fichier pour les clés de config.yml. Les réglages de déploiement (VIGIE_PORT,
VIGIE_DATA_DIR, annonce au portail…) sont posés par le deployer : ils sont signalés puis
ignorés. Les valeurs ne sont jamais affichées. N'écrase pas un fichier existant.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yml"
KEY_LINE = re.compile(r"^(?P<key>[a-z_]+):(?P<rest>.*)$")


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name.strip()] = value
    return values


def convert(env: dict[str, str], example: str) -> tuple[str, list[str], list[str]]:
    """(texte de config.yml, clés reprises, variables ignorées)."""
    keys = {m["key"] for line in example.splitlines() if (m := KEY_LINE.match(line))}
    taken: list[str] = []
    out: list[str] = []
    for line in example.splitlines():
        m = KEY_LINE.match(line)
        value = env.get(f"VIGIE_{m['key'].upper()}", "") if m else ""
        if m and value:
            line = f"{m['key']}: {json.dumps(value, ensure_ascii=False)}"
            taken.append(m["key"])
        out.append(line)
    ignored = sorted(
        name for name, v in env.items() if v and name.removeprefix("VIGIE_").lower() not in keys
    )
    return "\n".join(out) + "\n", taken, ignored


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write(__doc__ or "")
        return 2
    source, target = Path(argv[0]), Path(argv[1])
    if target.exists():
        sys.stderr.write(f"{target} existe déjà : rien n'est écrit.\n")
        return 1
    text, taken, ignored = convert(read_env(source), EXAMPLE.read_text(encoding="utf-8"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    print(f"{target} écrit. Clés reprises : {', '.join(taken) or 'aucune'}.")
    if ignored:
        print(f"Ignorées (déploiement, posées par homeOS) : {', '.join(ignored)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
