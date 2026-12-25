"""Reserve one unresolved promo per shop."""

import sqlalchemy as sa
from alembic import op

revision = "0004_promo_open_slot"
down_revision = "0003_profit_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("promo_runs") as batch:
        batch.add_column(sa.Column("open_shop_id", sa.BigInteger()))
        batch.add_column(sa.Column("updated_at", sa.DateTime(timezone=True),
                                   server_default=sa.func.now(), nullable=False))
        batch.create_unique_constraint("uq_promo_open_shop", ["open_shop_id"])


def downgrade() -> None:
    with op.batch_alter_table("promo_runs") as batch:
        batch.drop_constraint("uq_promo_open_shop", type_="unique")
        batch.drop_column("updated_at")
        batch.drop_column("open_shop_id")
