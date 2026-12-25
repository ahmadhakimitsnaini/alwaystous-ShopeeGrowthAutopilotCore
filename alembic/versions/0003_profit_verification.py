"""Track explicit zero HPP and availability of Shopee escrow."""

import sqlalchemy as sa
from alembic import op

revision = "0003_profit_verification"
down_revision = "0002_webhook_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("product_hpp", sa.Column(
        "zero_hpp_confirmed", sa.Boolean(), server_default=sa.false(), nullable=False
    ))
    op.add_column("order_profit_records", sa.Column(
        "escrow_available", sa.Boolean(), server_default=sa.false(), nullable=False
    ))


def downgrade() -> None:
    with op.batch_alter_table("order_profit_records") as batch:
        batch.drop_column("escrow_available")
    with op.batch_alter_table("product_hpp") as batch:
        batch.drop_column("zero_hpp_confirmed")
