"""règles v2 et gravité des alertes

Revision ID: 0004
Revises: 0003

Les règles enregistrées au format v1 (trois types figés) sont réécrites au format v2
(arbre de conditions), à comportement identique. Les alertes gagnent une gravité :
`threat` (menace, relancée) ou `reminder` (rappel, un seul message).
"""

import json

import sqlalchemy as sa
from alembic import op
from vigie_core.rules import RuleDefinition
from vigie_core.rules import upgrade as upgrade_rule

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("alert", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("severity", sa.String(length=16), nullable=False, server_default="threat")
        )
    bind = op.get_bind()
    for rule_id, raw in bind.execute(sa.text("SELECT id, definition FROM rule")).all():
        definition = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(definition, dict) and "type" in definition and "when" not in definition:
            spec = upgrade_rule(RuleDefinition.model_validate(definition))
            bind.execute(
                sa.text("UPDATE rule SET definition = :d WHERE id = :i"),
                {"d": json.dumps(spec.model_dump(mode="json")), "i": rule_id},
            )


def downgrade() -> None:
    # Les règles v2 ne redescendent pas en v1 : un arbre de conditions n'a pas d'équivalent.
    with op.batch_alter_table("alert", schema=None) as batch_op:
        batch_op.drop_column("severity")
