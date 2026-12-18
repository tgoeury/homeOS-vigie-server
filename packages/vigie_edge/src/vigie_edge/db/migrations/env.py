"""Environnement Alembic : la connexion est fournie par l'application ou par la CLI."""

from alembic import context
from sqlalchemy import create_engine
from vigie_edge.db.models import Base

target_metadata = Base.metadata


def run() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:  # appel direct : `alembic -x db=... revision --autogenerate`
        url = context.get_x_argument(as_dictionary=True).get("db", "sqlite:///data/vigie.db")
        with create_engine(url).connect() as conn:
            _run(conn)
            conn.commit()
    else:
        _run(connection)


def _run(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run()
