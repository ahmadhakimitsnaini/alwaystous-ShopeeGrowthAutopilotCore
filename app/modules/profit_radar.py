"""Modul 2: Radar Profit Riil (Order + Escrow Shopee vs HPP Modal)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import OrderProfitRecord, ProductHPP
from app.db.session import get_session_factory

logger = logging.getLogger(__name__)


@dataclass
class ProfitCalculation:
    gross_amount_idr: float
    escrow_amount_idr: float
    shopee_fees_idr: float
    seller_voucher_idr: float
    total_hpp_idr: float
    net_profit_idr: float
    margin_pct: float
    hpp_missing: bool
    items_breakdown: list[dict[str, Any]]


@dataclass
class ProfitSummary:
    period_days: int
    order_count: int
    total_gross_idr: float
    total_escrow_idr: float
    total_hpp_idr: float
    total_net_profit_idr: float
    avg_margin_pct: float
    orders_missing_hpp: int
    verified_order_count: int
    pending_order_count: int
    pending_gross_idr: float
    orders_missing_escrow: int


EXCLUDED_ORDER_STATUSES = ("CANCELLED", "IN_CANCEL", "UNPAID", "UNKNOWN")


def has_verified_hpp(hpp_idr: float, zero_confirmed: bool) -> bool:
    return isfinite(hpp_idr) and (hpp_idr > 0 or (hpp_idr == 0 and zero_confirmed))


def is_profit_verified(record: OrderProfitRecord, *, require_completed: bool) -> bool:
    return bool(
        record.escrow_available and not record.hpp_missing
        and record.order_status not in EXCLUDED_ORDER_STATUSES
        and (not require_completed or record.order_status == "COMPLETED")
    )


def calculate_order_profit(
    *,
    order_items: list[dict[str, Any]],
    hpp_map: dict[tuple[int, int], float],
    gross_amount_idr: float,
    escrow_amount_idr: float,
    shopee_fees_idr: float = 0.0,
    seller_voucher_idr: float = 0.0,
    confirmed_zero_keys: set[tuple[int, int]] | None = None,
) -> ProfitCalculation:
    """Hitung laba bersih riil dan margin % untuk satu pesanan.

    Rumus:
        net_profit = escrow_amount - total_hpp
        margin_pct = (net_profit / gross_amount) * 100  (jika gross_amount > 0)
    """
    total_hpp = 0.0
    hpp_missing = not order_items
    breakdown: list[dict[str, Any]] = []

    for item in order_items:
        item_id = int(item.get("item_id", 0))
        model_id = int(item.get("model_id", 0) or 0)
        qty = int(item.get("model_quantity_purchased", item.get("quantity", 1)) or 1)

        # Cari HPP spesifik (item_id, model_id), fallback ke (item_id, 0)
        key = (item_id, model_id)
        if key not in hpp_map:
            key = (item_id, 0)
        unit_hpp = hpp_map.get(key)
        cost_verified = unit_hpp is not None and has_verified_hpp(
            unit_hpp, key in (confirmed_zero_keys or ())
        )
        if not cost_verified:
            hpp_missing = True
            unit_hpp = 0.0

        subtotal_hpp = unit_hpp * qty
        total_hpp += subtotal_hpp
        breakdown.append(
            {
                "item_id": item_id,
                "model_id": model_id,
                "item_name": item.get("item_name", ""),
                "qty": qty,
                "unit_hpp_idr": unit_hpp,
                "subtotal_hpp_idr": subtotal_hpp,
                "hpp_verified": cost_verified,
            }
        )

    net_profit = round(escrow_amount_idr - total_hpp, 2)
    margin_pct = round((net_profit / gross_amount_idr) * 100.0, 2) if gross_amount_idr > 0 else 0.0

    return ProfitCalculation(
        gross_amount_idr=round(gross_amount_idr, 2),
        escrow_amount_idr=round(escrow_amount_idr, 2),
        shopee_fees_idr=round(shopee_fees_idr, 2),
        seller_voucher_idr=round(seller_voucher_idr, 2),
        total_hpp_idr=round(total_hpp, 2),
        net_profit_idr=net_profit,
        margin_pct=margin_pct,
        hpp_missing=hpp_missing,
        items_breakdown=breakdown,
    )


async def upsert_product_hpp(
    session: AsyncSession,
    *,
    item_id: int,
    product_name: str,
    hpp_idr: float,
    selling_price_idr: float = 0.0,
    model_id: int = 0,
    sku_code: str = "",
    boost_priority: int = 0,
    boost_enabled: bool = True,
    zero_hpp_confirmed: bool = False,
    commit: bool = True,
) -> ProductHPP:
    if not isfinite(hpp_idr) or hpp_idr < 0 or (zero_hpp_confirmed and hpp_idr != 0):
        raise ValueError("HPP atau konfirmasi biaya nol tidak valid.")
    stmt = select(ProductHPP).where(
        ProductHPP.item_id == item_id,
        ProductHPP.model_id == model_id,
    )
    record = (await session.execute(stmt)).scalar_one_or_none()
    if record is None:
        record = ProductHPP(
            item_id=item_id,
            model_id=model_id,
            sku_code=sku_code,
            product_name=product_name,
            hpp_idr=hpp_idr,
            zero_hpp_confirmed=zero_hpp_confirmed,
            selling_price_idr=selling_price_idr,
            boost_priority=boost_priority,
            boost_enabled=boost_enabled,
        )
        session.add(record)
    else:
        record.product_name = product_name
        record.hpp_idr = hpp_idr
        record.zero_hpp_confirmed = zero_hpp_confirmed
        if selling_price_idr > 0:
            record.selling_price_idr = selling_price_idr
        if sku_code:
            record.sku_code = sku_code
        record.boost_priority = boost_priority
        record.boost_enabled = boost_enabled

    if commit:
        await session.commit()
        await session.refresh(record)
    else:
        await session.flush()
    return record


async def sync_single_order_profit(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    order_sn: str,
    shop_id: Optional[int] = None,
) -> OrderProfitRecord:
    """Tarik detail pesanan & escrow dari Shopee, lalu simpan catatan profit bersihnya."""
    started_at = datetime.now(timezone.utc)
    target_shop_id = shop_id or settings.shopee_shop_id
    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    detail_resp = await client.get_order_detail(
        access_token=access_token,
        shop_id=target_shop_id,
        order_sn_list=[order_sn],
    )
    orders = detail_resp.get("response", {}).get("order_list", [])
    if not orders:
        raise ValueError(f"Order {order_sn} tidak ditemukan di Shopee API.")
    order = orders[0]
    rec = await session.scalar(select(OrderProfitRecord).where(
        OrderProfitRecord.order_sn == order_sn, OrderProfitRecord.shop_id == target_shop_id
    ))

    gross_amount = float(order.get("total_amount", 0.0) or 0.0)
    status = str(order.get("order_status", "UNKNOWN"))
    escrow_available = bool(rec and rec.escrow_available and (
        status != "COMPLETED" or rec.order_status == "COMPLETED"
    ))
    escrow_amount = rec.escrow_amount_idr if escrow_available else 0.0
    shopee_fees = rec.shopee_fees_idr if escrow_available else 0.0
    seller_voucher = rec.seller_voucher_idr if escrow_available else 0.0

    try:
        escrow_resp = await client.get_escrow_detail(
            access_token=access_token,
            shop_id=target_shop_id,
            order_sn=order_sn,
        )
        income = escrow_resp.get("response", {}).get("order_income", {})
        reported_escrow = income.get("escrow_amount") if isinstance(income, dict) else None
        if reported_escrow not in (None, "") and isfinite(float(reported_escrow)):
            escrow_amount = float(reported_escrow)
            escrow_available = True
            shopee_fees = (
                float(income.get("commission_fee", 0.0) or 0.0)
                + float(income.get("service_fee", 0.0) or 0.0)
                + float(income.get("seller_transaction_fee", 0.0) or 0.0)
            )
            seller_voucher = float(income.get("voucher_from_seller", 0.0) or 0.0)
    except ShopeeAPIError:
        # Beberapa order baru (UNPAID) belum punya escrow detail final
        pass

    items = order.get("item_list") or []
    item_ids = {int(item.get("item_id", 0)) for item in items}
    costs = (await session.scalars(select(ProductHPP).where(ProductHPP.item_id.in_(item_ids)))).all()
    hpp_map = {(r.item_id, r.model_id): r.hpp_idr for r in costs}
    confirmed_zero_keys = {(r.item_id, r.model_id) for r in costs if r.zero_hpp_confirmed}
    for item in rec.items_json if rec is not None else []:
        if item.get("hpp_verified"):
            key = (item["item_id"], item["model_id"])
            hpp_map[key] = item["unit_hpp_idr"]
            if hpp_map[key] == 0:
                confirmed_zero_keys.add(key)
    calc = calculate_order_profit(
        order_items=items,
        hpp_map=hpp_map,
        gross_amount_idr=gross_amount,
        escrow_amount_idr=escrow_amount,
        shopee_fees_idr=shopee_fees,
        seller_voucher_idr=seller_voucher,
        confirmed_zero_keys=confirmed_zero_keys,
    )

    create_ts = int(order.get("create_time", 0) or 0)
    created_dt = (
        datetime.fromtimestamp(create_ts, tz=timezone.utc)
        if create_ts > 0
        else datetime.now(timezone.utc)
    )

    record_values = dict(
        order_status=status, gross_amount_idr=calc.gross_amount_idr,
        escrow_amount_idr=calc.escrow_amount_idr, escrow_available=escrow_available,
        shopee_fees_idr=calc.shopee_fees_idr, seller_voucher_idr=calc.seller_voucher_idr,
        total_hpp_idr=calc.total_hpp_idr,
        net_profit_idr=calc.net_profit_idr if escrow_available and not calc.hpp_missing else 0,
        margin_pct=calc.margin_pct if escrow_available and not calc.hpp_missing else 0,
        hpp_missing=calc.hpp_missing, items_json=calc.items_breakdown,
        synced_at=started_at,
    )
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(OrderProfitRecord).values(
        order_sn=order_sn, shop_id=target_shop_id, order_created_at=created_dt, **record_values,
    ).on_conflict_do_update(
        index_elements=[OrderProfitRecord.order_sn],
        set_=record_values,
        where=(OrderProfitRecord.synced_at <= started_at) & (OrderProfitRecord.shop_id == target_shop_id),
    )
    await session.execute(stmt)
    await session.commit()
    return (await session.scalars(select(OrderProfitRecord).where(
        OrderProfitRecord.order_sn == order_sn, OrderProfitRecord.shop_id == target_shop_id,
    ).execution_options(populate_existing=True))).one()


async def reconcile_pending_profits(settings: Settings) -> None:
    """Perbarui order historis/sementara, mulai dari yang paling lama diperiksa."""
    if not settings.shopee_shop_id:
        return
    factory = get_session_factory()
    due = datetime.now(timezone.utc) - timedelta(minutes=15)
    async with factory() as session:
        pending = [OrderProfitRecord.escrow_available.is_(False), OrderProfitRecord.hpp_missing.is_(True)]
        if settings.profit_require_completed:
            pending.append(OrderProfitRecord.order_status != "COMPLETED")
        numbers = (await session.scalars(
            select(OrderProfitRecord.order_sn).where(
                OrderProfitRecord.shop_id == settings.shopee_shop_id,
                OrderProfitRecord.order_status.notin_(["CANCELLED", "IN_CANCEL"]),
                OrderProfitRecord.synced_at <= due,
                or_(*pending),
            ).order_by(OrderProfitRecord.synced_at, OrderProfitRecord.id).limit(10)
        )).all()
    if not numbers:
        return
    client = ShopeeClient(settings)
    try:
        manager = TokenManager(settings, client)
        for order_sn in numbers:
            async with factory() as session:
                try:
                    await sync_single_order_profit(session, settings, client, manager, order_sn=order_sn)
                except Exception as exc:
                    await session.rollback()
                    logger.warning("Rekonsiliasi profit gagal (%s).", type(exc).__name__)
                    await session.execute(update(OrderProfitRecord).where(
                        OrderProfitRecord.order_sn == order_sn, OrderProfitRecord.synced_at <= due
                    ).values(synced_at=datetime.now(timezone.utc)))
                    await session.commit()
    finally:
        await client.aclose()


async def get_profit_summary(
    session: AsyncSession,
    *,
    shop_id: int,
    days: int = 1,
    require_completed: bool = True,
) -> ProfitSummary:
    """Ringkas performa omzet, escrow, HPP, dan laba bersih dalam N hari terakhir."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = select(OrderProfitRecord).where(
        OrderProfitRecord.shop_id == shop_id,
        OrderProfitRecord.order_created_at >= since,
        OrderProfitRecord.order_status.notin_(EXCLUDED_ORDER_STATUSES),
    )
    records = (await session.execute(stmt)).scalars().all()

    total_gross = sum(r.gross_amount_idr for r in records)
    verified = [r for r in records if is_profit_verified(r, require_completed=require_completed)]
    total_escrow = sum(r.escrow_amount_idr for r in verified)
    total_hpp = sum(r.total_hpp_idr for r in verified)
    total_net = sum(r.net_profit_idr for r in verified)
    verified_gross = sum(r.gross_amount_idr for r in verified)
    avg_margin = round((total_net / verified_gross) * 100.0, 2) if verified_gross > 0 else 0.0
    missing_hpp = sum(1 for r in records if r.hpp_missing)

    return ProfitSummary(
        period_days=days,
        order_count=len(records),
        total_gross_idr=round(total_gross, 2),
        total_escrow_idr=round(total_escrow, 2),
        total_hpp_idr=round(total_hpp, 2),
        total_net_profit_idr=round(total_net, 2),
        avg_margin_pct=avg_margin,
        orders_missing_hpp=missing_hpp,
        verified_order_count=len(verified),
        pending_order_count=len(records) - len(verified),
        pending_gross_idr=round(total_gross - verified_gross, 2),
        orders_missing_escrow=sum(not r.escrow_available for r in records),
    )


async def get_hours_since_last_order(
    session: AsyncSession,
    *,
    shop_id: int,
) -> Optional[float]:
    """Hitung berapa jam sejak order valid terakhir masuk."""
    stmt = select(func.max(OrderProfitRecord.order_created_at)).where(
        OrderProfitRecord.shop_id == shop_id,
        OrderProfitRecord.order_status.notin_(EXCLUDED_ORDER_STATUSES),
    )
    last_dt = (await session.execute(stmt)).scalar_one_or_none()
    if last_dt is None:
        return None
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - last_dt
    return round(delta.total_seconds() / 3600.0, 2)
