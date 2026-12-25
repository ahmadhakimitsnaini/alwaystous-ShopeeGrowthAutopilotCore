"""Save durable checkpoints for listing publication."""

import sqlalchemy as sa
from alembic import op

revision = "0005_publish_checkpoints"
down_revision = "0004_promo_open_slot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_publish_attempts",
        sa.Column("publication_key", sa.String(64), primary_key=True),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("item_id", sa.BigInteger()),
        sa.Column("item_name", sa.String(120), nullable=False),
        sa.Column("item_sku", sa.String(100), nullable=False),
        sa.Column("image_ids", sa.JSON(), nullable=False),
        sa.Column("model_ids", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("product_publish_attempts")
