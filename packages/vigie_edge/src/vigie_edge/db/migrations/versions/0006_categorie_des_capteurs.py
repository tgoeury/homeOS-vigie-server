"""catégorie des capteurs

Revision ID: 0006
Revises: 0005

Catégorie d'un capteur : ouverture, présence, sécurité, éclairage, environnement, énergie,
autre. Les capteurs déjà suivis sont des contacts de portes et fenêtres : « opening ».
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sensor", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("category", sa.String(length=16), nullable=False, server_default="opening")
        )


def downgrade() -> None:
    with op.batch_alter_table("sensor", schema=None) as batch_op:
        batch_op.drop_column("category")
