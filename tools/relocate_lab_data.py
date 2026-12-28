"""Prépare une copie de `lab_data/` pour Vigie Lab installé par homeOS.

    python tools/relocate_lab_data.py lab_data copie/

MLflow garde des chemins absolus dans sa base et dans les fichiers `MLmodel`. La copie les fait
pointer vers `/lab`, le dossier de données du conteneur : l'historique et le champion sont repris.
La source n'est jamais modifiée. Bibliothèque standard seulement.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from pathlib import Path

# Tout ce qui précède `/mlartifacts` dans un chemin absolu, `file://` mis à part : les anciens
# emplacements sont ainsi trouvés, même si le dossier a déjà été déplacé plusieurs fois.
_PREFIX = re.compile(r"""(?<![\w:/.-])(file://)?/[^\s"'<>]*?/mlartifacts(?=[/\s"']|$)""")
MAX_TEXT = 1024 * 1024


def rewrite(text: str, root: str) -> str:
    return _PREFIX.sub(lambda m: f"{m.group(1) or ''}{root}/mlartifacts", text)


def copy_database(src: Path, dst: Path, root: str) -> int:
    """Copie cohérente (journal WAL compris), puis réécriture de toutes les colonnes de texte."""
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    source.backup(target)
    source.close()
    changed = 0
    target.create_function("relocate", 1, lambda v: rewrite(v, root) if isinstance(v, str) else v)
    tables = [r[0] for r in target.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        for column in [r[1] for r in target.execute(f'PRAGMA table_info("{table}")')]:
            cursor = target.execute(
                f'UPDATE "{table}" SET "{column}" = relocate("{column}") '
                f"WHERE typeof(\"{column}\") = 'text' AND \"{column}\" LIKE '%/mlartifacts%' "
                f'AND relocate("{column}") <> "{column}"'
            )
            changed += cursor.rowcount
    target.commit()
    ok = target.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    target.close()
    if not ok:
        raise ValueError("base MLflow abîmée")
    return changed


def rewrite_files(folder: Path, root: str) -> int:
    changed = 0
    for path in folder.rglob("*"):
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_TEXT:
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # modèle binaire
        new = rewrite(text, root)
        if new != text:
            path.write_bytes(new.encode())
            changed += 1
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Copie de lab_data/ pour Vigie Lab (homeOS)")
    parser.add_argument("source", type=Path)
    parser.add_argument("copie", type=Path)
    parser.add_argument("--root", default="/lab", help="dossier des données dans le conteneur")
    parser.add_argument(
        "--db",
        default="mlflow-server.db",
        choices=["mlflow-server.db", "mlflow.db"],
        help="base écrite : mlflow.db pour un lab lancé hors Docker",
    )
    args = parser.parse_args(argv)
    src, dst, root = args.source.resolve(), args.copie.resolve(), args.root.rstrip("/")
    problem = None
    if not (src / "mlflow.db").is_file():
        problem = f"{src} : mlflow.db introuvable, ce n'est pas un dossier lab_data"
    elif dst == src or src in dst.parents:
        problem = "la copie doit être en dehors du dossier d'origine"
    elif dst.exists() and (not dst.is_dir() or any(dst.iterdir())):
        problem = f"{dst} n'est pas vide"
    if problem:
        print(f"✗ {problem}", file=sys.stderr)
        return 1
    skipped = shutil.ignore_patterns("work", "mlflow.db*", "mlflow-server.db*", "prefect")
    shutil.copytree(src, dst, ignore=skipped, dirs_exist_ok=True)
    try:
        rows = copy_database(src / "mlflow.db", dst / args.db, root)
    except (sqlite3.Error, ValueError) as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    files = rewrite_files(dst / "mlartifacts", root) if (dst / "mlartifacts").is_dir() else 0
    print(f"✓ {dst} : {rows} chemin(s) réécrit(s) dans la base, {files} fichier(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
