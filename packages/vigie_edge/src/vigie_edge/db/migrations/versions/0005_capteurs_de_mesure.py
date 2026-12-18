"""capteurs de mesure

Revision ID: 0005
Revises: 0004

Un capteur peut être une mesure continue (température du réfrigérateur…) : nature, unité,
dernière valeur, et table des relevés. Un capteur binaire peut porter une conversion en 0/1
propre (valeurs choisies, seuil). Une description libre sert aux agents du chat.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sensor", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("value_type", sa.String(length=16), nullable=False, server_default="binary")
        )
        batch_op.add_column(
            sa.Column("unit", sa.String(length=16), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("description", sa.Text(), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("value_map", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("value", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("value_ts", sa.Float(), nullable=True))
    op.create_table(
        "measurement",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sensor_id", sa.Integer(), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(["sensor_id"], ["sensor.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sensor_id", "ts"),
    )


def downgrade() -> None:
    op.drop_table("measurement")
    with op.batch_alter_table("sensor", schema=None) as batch_op:
        for column in ("value_ts", "value", "value_map", "description", "unit", "value_type"):
            batch_op.drop_column(column)
