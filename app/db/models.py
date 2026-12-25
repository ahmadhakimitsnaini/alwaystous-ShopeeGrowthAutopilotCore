from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ShopCredential(Base):
    """Menyimpan token OAuth terenkripsi per toko Shopee."""

    __tablename__ = "shop_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    shop_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    access_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    access_token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    refresh_token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProductHPP(Base):
    """Master HPP (Harga Pokok Penjualan / Modal) per SKU/Item untuk Radar Profit."""

    __tablename__ = "product_hpp"
    __table_args__ = (UniqueConstraint("item_id", "model_id", name="uq_item_model"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    model_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    sku_code: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    hpp_idr: Mapped[float] = mapped_column(Float, nullable=False)
    zero_hpp_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    selling_price_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    boost_priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    boost_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OrderProfitRecord(Base):
    """Catatan laba bersih per pesanan hasil sinkronisasi Order + Escrow vs HPP."""

    __tablename__ = "order_profit_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_sn: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    shop_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    order_status: Mapped[str] = mapped_column(String(64), nullable=False)
    order_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)

    gross_amount_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    escrow_amount_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    escrow_available: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    shopee_fees_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    seller_voucher_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    total_hpp_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    net_profit_idr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    margin_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    hpp_missing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class BoostLog(Base):
    """Riwayat eksekusi Auto-Boost setiap siklus 4 jam."""

    __tablename__ = "boost_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    requested_item_ids: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    success_item_ids: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    failed_items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class PromoRun(Base):
    """Riwayat rekomendasi & aktivasi Promo Reaktif (Micro-Voucher)."""

    __tablename__ = "promo_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    open_shop_id: Mapped[Optional[int]] = mapped_column(BigInteger, unique=True)
    voucher_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    voucher_code: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="recommended", nullable=False)
    discount_pct: Mapped[float] = mapped_column(Float, nullable=False)
    min_basket_idr: Mapped[int] = mapped_column(Integer, nullable=False)
    estimated_margin_after_pct: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WebhookEvent(Base):
    """Audit log payload webhook masuk untuk idempotensi & debugging."""

    __tablename__ = "webhook_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    shop_id: Mapped[Optional[int]] = mapped_column(BigInteger, index=True, nullable=True)
    event_timestamp: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    delivery_key: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    claim_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ProductPublishAttempt(Base):
    """Checkpoint untuk publikasi yang melintasi Shopee dan database lokal."""

    __tablename__ = "product_publish_attempts"

    publication_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    shop_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    item_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    item_name: Mapped[str] = mapped_column(String(120), nullable=False)
    item_sku: Mapped[str] = mapped_column(String(100), nullable=False)
    image_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    model_ids: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    result: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
