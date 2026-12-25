"""Modul Sinkronisasi Katalog Produk & Deteksi Stok Menipis (Low-Stock Alert)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import ProductHPP

logger = logging.getLogger(__name__)
BASE_INFO_BATCH_SIZE = 50


@dataclass
class LowStockItem:
    item_id: int
    product_name: str
    available_stock: int
    threshold: int


@dataclass
class CatalogSyncResult:
    shop_id: int
    synced_count: int
    created_count: int
    updated_count: int
    missing_hpp_item_ids: list[int]
    items: list[dict[str, Any]]


def extract_item_price(item: dict[str, Any]) -> float:
    """Ambil harga jual aktif (IDR) dari struktur respons get_item_base_info."""
    price_info = item.get("price_info") or []
    if isinstance(price_info, list) and price_info:
        first = price_info[0] or {}
        for key in ("current_price", "original_price"):
            raw = first.get(key)
            if raw is not None:
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    continue
    return 0.0


def extract_available_stock(item: dict[str, Any]) -> Optional[int]:
    """Ambil total stok tersedia dari stock_info_v2.summary_info.total_available_stock."""
    stock_v2 = item.get("stock_info_v2")
    if isinstance(stock_v2, dict):
        summary = stock_v2.get("summary_info")
        if isinstance(summary, dict) and summary.get("total_available_stock") is not None:
            try:
                return int(summary["total_available_stock"])
            except (TypeError, ValueError):
                pass
        seller_stock = stock_v2.get("seller_stock")
        if isinstance(seller_stock, list) and seller_stock:
            try:
                return sum(int(entry.get("stock", 0) or 0) for entry in seller_stock)
            except (TypeError, ValueError):
                pass

    stock_legacy = item.get("stock_info")
    if isinstance(stock_legacy, list) and stock_legacy:
        try:
            return sum(int(entry.get("normal_stock", 0) or 0) for entry in stock_legacy)
        except (TypeError, ValueError):
            pass

    return None


async def fetch_normal_item_ids(
    client: ShopeeClient,
    *,
    access_token: str,
    shop_id: int,
    max_pages: int = 10,
    require_complete: bool = False,
) -> list[int]:
    """Ambil seluruh item_id berstatus NORMAL secara berhalaman."""
    item_ids: list[int] = []
    offset = 0
    for _ in range(max_pages):
        resp = await client.get_item_list(
            access_token=access_token,
            shop_id=shop_id,
            offset=offset,
            page_size=BASE_INFO_BATCH_SIZE,
            item_status="NORMAL",
        )
        body = resp.get("response", {})
        for raw_item in body.get("item", []):
            if "item_id" in raw_item:
                item_ids.append(int(raw_item["item_id"]))
        if require_complete and (
            not isinstance(body.get("item"), list) or not isinstance(body.get("has_next_page"), bool)
        ):
            raise ValueError("Shopee tidak mengonfirmasi halaman katalog.")
        if not body.get("has_next_page"):
            break
        next_offset = body.get("next_offset")
        if next_offset is None or int(next_offset) <= offset:
            if require_complete:
                raise ValueError("Kursor katalog Shopee tidak dapat dilanjutkan.")
            break
        offset = int(next_offset)
    else:
        if require_complete:
            raise ValueError("Katalog Shopee melebihi batas halaman pemeriksaan.")
    return list(dict.fromkeys(item_ids))


async def fetch_items_base_info(
    client: ShopeeClient,
    *,
    access_token: str,
    shop_id: int,
    item_ids: list[int],
) -> list[dict[str, Any]]:
    """Ambil detail produk dari Shopee API dalam batch 50 item."""
    items: list[dict[str, Any]] = []
    for idx in range(0, len(item_ids), BASE_INFO_BATCH_SIZE):
        batch = item_ids[idx : idx + BASE_INFO_BATCH_SIZE]
        resp = await client.get_item_base_info(
            access_token=access_token,
            shop_id=shop_id,
            item_id_list=batch,
        )
        items.extend(resp.get("response", {}).get("item_list", []))
    return items


async def sync_shop_products(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    shop_id: Optional[int] = None,
    extra_item_ids: Optional[list[int]] = None,
) -> CatalogSyncResult:
    """Sinkronkan produk NORMAL dari Shopee ke tabel product_hpp tanpa menimpa HPP lama."""
    target_shop_id = shop_id or settings.shopee_shop_id
    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    discovered_ids = await fetch_normal_item_ids(
        client,
        access_token=access_token,
        shop_id=target_shop_id,
    )
    existing_db_ids = [
        int(i)
        for i in (await session.execute(select(ProductHPP.item_id))).scalars().all()
        if int(i) > 0
    ]
    all_ids = list(
        dict.fromkeys(
            [
                *discovered_ids,
                *(extra_item_ids or []),
                *settings.boost_item_id_list,
                *existing_db_ids,
            ]
        )
    )
    if not all_ids:
        return CatalogSyncResult(
            shop_id=target_shop_id,
            synced_count=0,
            created_count=0,
            updated_count=0,
            missing_hpp_item_ids=[],
            items=[],
        )

    raw_items = await fetch_items_base_info(
        client,
        access_token=access_token,
        shop_id=target_shop_id,
        item_ids=all_ids,
    )

    created_count = 0
    updated_count = 0
    missing_hpp_ids: list[int] = []
    synced_summary: list[dict[str, Any]] = []

    for item in raw_items:
        item_id = int(item.get("item_id", 0) or 0)
        if item_id <= 0:
            continue
        product_name = str(item.get("item_name") or f"Produk {item_id}")[:255]
        sku_code = str(item.get("item_sku") or "")[:120]
        selling_price = extract_item_price(item)
        available_stock = extract_available_stock(item)

        stmt = select(ProductHPP).where(
            ProductHPP.item_id == item_id,
            ProductHPP.model_id == 0,
        )
        record = (await session.execute(stmt)).scalar_one_or_none()
        if record is None:
            record = ProductHPP(
                item_id=item_id,
                model_id=0,
                sku_code=sku_code,
                product_name=product_name,
                hpp_idr=0.0,
                selling_price_idr=selling_price,
                boost_priority=0,
                boost_enabled=True,
            )
            session.add(record)
            created_count += 1
        else:
            record.product_name = product_name
            if selling_price > 0:
                record.selling_price_idr = selling_price
            if sku_code:
                record.sku_code = sku_code
            updated_count += 1

        if float(record.hpp_idr) <= 0.0 and not record.zero_hpp_confirmed:
            missing_hpp_ids.append(item_id)

        synced_summary.append(
            {
                "item_id": item_id,
                "product_name": record.product_name,
                "sku_code": record.sku_code,
                "hpp_idr": float(record.hpp_idr),
                "selling_price_idr": float(record.selling_price_idr),
                "available_stock": available_stock,
            }
        )

    await session.commit()
    logger.info(
        "Sinkronisasi katalog shop_id=%s selesai: synced=%d created=%d updated=%d missing_hpp=%d",
        target_shop_id,
        len(synced_summary),
        created_count,
        updated_count,
        len(missing_hpp_ids),
    )
    return CatalogSyncResult(
        shop_id=target_shop_id,
        synced_count=len(synced_summary),
        created_count=created_count,
        updated_count=updated_count,
        missing_hpp_item_ids=missing_hpp_ids,
        items=synced_summary,
    )


async def check_low_stock_items(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    item_ids: Optional[list[int]] = None,
    shop_id: Optional[int] = None,
    threshold: Optional[int] = None,
) -> list[LowStockItem]:
    """Periksa stok SKU dari Shopee API dan kembalikan SKU dengan stok <= ambang batas."""
    target_shop_id = shop_id or settings.shopee_shop_id
    effective_threshold = settings.low_stock_threshold if threshold is None else threshold
    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    target_ids: list[int]
    if item_ids:
        target_ids = list(dict.fromkeys(int(i) for i in item_ids if int(i) > 0))
    else:
        db_ids = (await session.execute(select(ProductHPP.item_id))).scalars().all()
        target_ids = list(dict.fromkeys([*(int(i) for i in db_ids), *settings.boost_item_id_list]))
        if not target_ids:
            target_ids = await fetch_normal_item_ids(
                client,
                access_token=access_token,
                shop_id=target_shop_id,
            )

    if not target_ids:
        return []

    raw_items = await fetch_items_base_info(
        client,
        access_token=access_token,
        shop_id=target_shop_id,
        item_ids=target_ids,
    )

    low_items: list[LowStockItem] = []
    for item in raw_items:
        item_id = int(item.get("item_id", 0) or 0)
        stock = extract_available_stock(item)
        if item_id <= 0 or stock is None:
            continue
        if stock <= effective_threshold:
            low_items.append(
                LowStockItem(
                    item_id=item_id,
                    product_name=str(item.get("item_name") or f"Produk {item_id}"),
                    available_stock=stock,
                    threshold=effective_threshold,
                )
            )
    return low_items
