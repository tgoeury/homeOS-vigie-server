"""profils homeOS

Revision ID: 0007
Revises: 0006

Profil homeOS (portail) de qui a répondu à une alerte ou posé un label : auteur Synology
Chat reconnu par son pseudo, ou profil choisi dans l'application. Facultatif : les lignes
existantes et les auteurs inconnus restent à NULL.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("alert", "label"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(sa.Column("homeos_profile_id", sa.String(length=32), nullable=True))


def downgrade() -> None:
    for table in ("label", "alert"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_column("homeos_profile_id")
