"""Modul 2: Radar Profit Riil (Order + Escrow Shopee vs HPP Modal)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import OrderProfitRecord, ProductHPP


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


def calculate_order_profit(
    *,
    order_items: list[dict[str, Any]],
    hpp_map: dict[tuple[int, int], float],
    gross_amount_idr: float,
    escrow_amount_idr: float,
    shopee_fees_idr: float = 0.0,
    seller_voucher_idr: float = 0.0,
) -> ProfitCalculation:
    """Hitung laba bersih riil dan margin % untuk satu pesanan.

    Rumus:
        net_profit = escrow_amount - total_hpp
        margin_pct = (net_profit / gross_amount) * 100  (jika gross_amount > 0)
    """
    total_hpp = 0.0
    hpp_missing = False
    breakdown: list[dict[str, Any]] = []

    for item in order_items:
        item_id = int(item.get("item_id", 0))
        model_id = int(item.get("model_id", 0) or 0)
        qty = int(item.get("model_quantity_purchased", item.get("quantity", 1)) or 1)

        # Cari HPP spesifik (item_id, model_id), fallback ke (item_id, 0)
        unit_hpp = hpp_map.get((item_id, model_id))
        if unit_hpp is None:
            unit_hpp = hpp_map.get((item_id, 0))

        if unit_hpp is None:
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


async def load_hpp_map(session: AsyncSession) -> dict[tuple[int, int], float]:
    rows = (await session.execute(select(ProductHPP))).scalars().all()
    return {(int(r.item_id), int(r.model_id)): float(r.hpp_idr) for r in rows}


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
) -> ProductHPP:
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
            selling_price_idr=selling_price_idr,
            boost_priority=boost_priority,
            boost_enabled=boost_enabled,
        )
        session.add(record)
    else:
        record.product_name = product_name
        record.hpp_idr = hpp_idr
        if selling_price_idr > 0:
            record.selling_price_idr = selling_price_idr
        if sku_code:
            record.sku_code = sku_code
        record.boost_priority = boost_priority
        record.boost_enabled = boost_enabled

    await session.commit()
    await session.refresh(record)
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

    gross_amount = float(order.get("total_amount", 0.0) or 0.0)
    escrow_amount = gross_amount
    shopee_fees = 0.0
    seller_voucher = 0.0

    try:
        escrow_resp = await client.get_escrow_detail(
            access_token=access_token,
            shop_id=target_shop_id,
            order_sn=order_sn,
        )
        income = escrow_resp.get("response", {}).get("order_income", {})
        if income:
            escrow_amount = float(income.get("escrow_amount", gross_amount) or 0.0)
            shopee_fees = (
                float(income.get("commission_fee", 0.0) or 0.0)
                + float(income.get("service_fee", 0.0) or 0.0)
                + float(income.get("seller_transaction_fee", 0.0) or 0.0)
            )
            seller_voucher = float(income.get("voucher_from_seller", 0.0) or 0.0)
    except ShopeeAPIError:
        # Beberapa order baru (UNPAID) belum punya escrow detail final
        pass

    hpp_map = await load_hpp_map(session)
    calc = calculate_order_profit(
        order_items=order.get("item_list", []),
        hpp_map=hpp_map,
        gross_amount_idr=gross_amount,
        escrow_amount_idr=escrow_amount,
        shopee_fees_idr=shopee_fees,
        seller_voucher_idr=seller_voucher,
    )

    create_ts = int(order.get("create_time", 0) or 0)
    created_dt = (
        datetime.fromtimestamp(create_ts, tz=timezone.utc)
        if create_ts > 0
        else datetime.now(timezone.utc)
    )

    stmt = select(OrderProfitRecord).where(OrderProfitRecord.order_sn == order_sn)
    rec = (await session.execute(stmt)).scalar_one_or_none()
    if rec is None:
        rec = OrderProfitRecord(
            order_sn=order_sn,
            shop_id=target_shop_id,
            order_status=str(order.get("order_status", "UNKNOWN")),
            order_created_at=created_dt,
        )
        session.add(rec)

    rec.order_status = str(order.get("order_status", rec.order_status))
    rec.gross_amount_idr = calc.gross_amount_idr
    rec.escrow_amount_idr = calc.escrow_amount_idr
    rec.shopee_fees_idr = calc.shopee_fees_idr
    rec.seller_voucher_idr = calc.seller_voucher_idr
    rec.total_hpp_idr = calc.total_hpp_idr
    rec.net_profit_idr = calc.net_profit_idr
    rec.margin_pct = calc.margin_pct
    rec.hpp_missing = calc.hpp_missing
    rec.items_json = calc.items_breakdown

    await session.commit()
    await session.refresh(rec)
    return rec


async def get_profit_summary(
    session: AsyncSession,
    *,
    shop_id: int,
    days: int = 1,
) -> ProfitSummary:
    """Ringkas performa omzet, escrow, HPP, dan laba bersih dalam N hari terakhir."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = select(OrderProfitRecord).where(
        OrderProfitRecord.shop_id == shop_id,
        OrderProfitRecord.order_created_at >= since,
        OrderProfitRecord.order_status.notin_(["CANCELLED", "IN_CANCEL"]),
    )
    records = (await session.execute(stmt)).scalars().all()

    total_gross = sum(r.gross_amount_idr for r in records)
    total_escrow = sum(r.escrow_amount_idr for r in records)
    total_hpp = sum(r.total_hpp_idr for r in records)
    total_net = sum(r.net_profit_idr for r in records)
    avg_margin = round((total_net / total_gross) * 100.0, 2) if total_gross > 0 else 0.0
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
    )


async def get_hours_since_last_order(
    session: AsyncSession,
    *,
    shop_id: int,
) -> Optional[float]:
    """Hitung berapa jam sejak order valid terakhir masuk."""
    stmt = select(func.max(OrderProfitRecord.order_created_at)).where(
        OrderProfitRecord.shop_id == shop_id,
        OrderProfitRecord.order_status.notin_(["CANCELLED", "IN_CANCEL"]),
    )
    last_dt = (await session.execute(stmt)).scalar_one_or_none()
    if last_dt is None:
        return None
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - last_dt
    return round(delta.total_seconds() / 3600.0, 2)
