"""Persist webhook delivery identity and retry state."""

import json
from hashlib import sha256

import sqlalchemy as sa
from alembic import op

revision = "0002_webhook_inbox"
down_revision = "0001_initial_phase1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        batch.add_column(sa.Column("delivery_key", sa.String(64)))
        batch.add_column(sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("claim_until", sa.DateTime(timezone=True)))
        batch.create_unique_constraint("uq_webhook_delivery_key", ["delivery_key"])
    if op.get_context().as_sql:
        return
    table = sa.table(
        "webhook_events", sa.column("id", sa.Integer), sa.column("payload", sa.JSON),
        sa.column("processed", sa.Boolean), sa.column("delivery_key", sa.String),
        sa.column("error_message", sa.Text),
    )
    connection = op.get_bind()
    # Utamakan salinan yang sudah selesai agar replay saat upgrade tidak mengirim notifikasi ulang.
    keys = set()
    for row in connection.execute(
        sa.select(table.c.id, table.c.payload).order_by(table.c.processed.desc(), table.c.id)
    ).all():
        canonical = json.dumps(row.payload, sort_keys=True, separators=(",", ":"))
        key = sha256(canonical.encode("utf-8")).hexdigest()
        if key in keys:
            values = {"processed": True, "error_message": "duplicate_delivery"}
        else:
            values = {"delivery_key": key}
            keys.add(key)
        connection.execute(table.update().where(table.c.id == row.id).values(**values))


def downgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        batch.drop_constraint("uq_webhook_delivery_key", type_="unique")
        batch.drop_column("claim_until")
        batch.drop_column("next_attempt_at")
        batch.drop_column("attempts")
        batch.drop_column("delivery_key")
