"""Initial Phase 1 schema (6 core tables).

Revision ID: 0001_initial_phase1
Revises:
Create Date: 2026-12-18 02:10:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_phase1"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "shop_credentials",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("shop_name", sa.String(length=255), nullable=True),
        sa.Column("access_token_enc", sa.Text(), nullable=False),
        sa.Column("refresh_token_enc", sa.Text(), nullable=False),
        sa.Column("access_token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_shop_credentials_shop_id", "shop_credentials", ["shop_id"], unique=True
    )

    op.create_table(
        "product_hpp",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.Column("model_id", sa.BigInteger(), nullable=False),
        sa.Column("sku_code", sa.String(length=120), nullable=False),
        sa.Column("product_name", sa.String(length=255), nullable=False),
        sa.Column("hpp_idr", sa.Float(), nullable=False),
        sa.Column("selling_price_idr", sa.Float(), nullable=False),
        sa.Column("boost_priority", sa.Integer(), nullable=False),
        sa.Column("boost_enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("item_id", "model_id", name="uq_item_model"),
    )
    op.create_index("ix_product_hpp_item_id", "product_hpp", ["item_id"], unique=False)

    op.create_table(
        "order_profit_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_sn", sa.String(length=64), nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("order_status", sa.String(length=64), nullable=False),
        sa.Column("order_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gross_amount_idr", sa.Float(), nullable=False),
        sa.Column("escrow_amount_idr", sa.Float(), nullable=False),
        sa.Column("shopee_fees_idr", sa.Float(), nullable=False),
        sa.Column("seller_voucher_idr", sa.Float(), nullable=False),
        sa.Column("total_hpp_idr", sa.Float(), nullable=False),
        sa.Column("net_profit_idr", sa.Float(), nullable=False),
        sa.Column("margin_pct", sa.Float(), nullable=False),
        sa.Column("hpp_missing", sa.Boolean(), nullable=False),
        sa.Column("items_json", sa.JSON(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_order_profit_records_order_sn",
        "order_profit_records",
        ["order_sn"],
        unique=True,
    )
    op.create_index(
        "ix_order_profit_records_shop_id",
        "order_profit_records",
        ["shop_id"],
        unique=False,
    )
    op.create_index(
        "ix_order_profit_records_order_created_at",
        "order_profit_records",
        ["order_created_at"],
        unique=False,
    )

    op.create_table(
        "boost_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("requested_item_ids", sa.JSON(), nullable=False),
        sa.Column("success_item_ids", sa.JSON(), nullable=False),
        sa.Column("failed_items", sa.JSON(), nullable=False),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_boost_logs_shop_id", "boost_logs", ["shop_id"], unique=False)
    op.create_index(
        "ix_boost_logs_executed_at", "boost_logs", ["executed_at"], unique=False
    )

    op.create_table(
        "promo_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("voucher_id", sa.BigInteger(), nullable=True),
        sa.Column("voucher_code", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("discount_pct", sa.Float(), nullable=False),
        sa.Column("min_basket_idr", sa.Integer(), nullable=False),
        sa.Column("estimated_margin_after_pct", sa.Float(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_promo_runs_shop_id", "promo_runs", ["shop_id"], unique=False)
    op.create_index(
        "ix_promo_runs_voucher_id", "promo_runs", ["voucher_id"], unique=False
    )

    op.create_table(
        "webhook_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.Integer(), nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=True),
        sa.Column("event_timestamp", sa.BigInteger(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("processed", sa.Boolean(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_webhook_events_code", "webhook_events", ["code"], unique=False)
    op.create_index(
        "ix_webhook_events_shop_id", "webhook_events", ["shop_id"], unique=False
    )
    op.create_index(
        "ix_webhook_events_received_at", "webhook_events", ["received_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_events_received_at", table_name="webhook_events")
    op.drop_index("ix_webhook_events_shop_id", table_name="webhook_events")
    op.drop_index("ix_webhook_events_code", table_name="webhook_events")
    op.drop_table("webhook_events")

    op.drop_index("ix_promo_runs_voucher_id", table_name="promo_runs")
    op.drop_index("ix_promo_runs_shop_id", table_name="promo_runs")
    op.drop_table("promo_runs")

    op.drop_index("ix_boost_logs_executed_at", table_name="boost_logs")
    op.drop_index("ix_boost_logs_shop_id", table_name="boost_logs")
    op.drop_table("boost_logs")

    op.drop_index(
        "ix_order_profit_records_order_created_at", table_name="order_profit_records"
    )
    op.drop_index(
        "ix_order_profit_records_shop_id", table_name="order_profit_records"
    )
    op.drop_index(
        "ix_order_profit_records_order_sn", table_name="order_profit_records"
    )
    op.drop_table("order_profit_records")

    op.drop_index("ix_product_hpp_item_id", table_name="product_hpp")
    op.drop_table("product_hpp")

    op.drop_index("ix_shop_credentials_shop_id", table_name="shop_credentials")
    op.drop_table("shop_credentials")
