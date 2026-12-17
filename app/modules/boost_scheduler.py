"""Modul 1: Auto-Boost Terjadwal (maks. 5 SKU setiap 4 jam)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import BoostLog, ProductHPP

logger = logging.getLogger(__name__)
MAX_BOOST_SLOTS = 5


@dataclass
class BoostResult:
    shop_id: int
    requested_item_ids: list[int]
    success_item_ids: list[int]
    failed_items: list[dict[str, Any]]
    skipped_in_cooldown: list[int]


async def select_candidate_boost_items(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    access_token: str,
    shop_id: int,
) -> list[int]:
    """Pilih kandidat item_id untuk di-boost.

    Urutan prioritas:
    1. Tabel ProductHPP (boost_enabled=True, urut boost_priority DESC).
    2. Konfigurasi AUTO_BOOST_ITEM_IDS di .env.
    3. Fallback: ambil daftar produk NORMAL langsung dari Shopee API.
    """
    stmt = (
        select(ProductHPP.item_id)
        .where(ProductHPP.boost_enabled.is_(True))
        .order_by(desc(ProductHPP.boost_priority), ProductHPP.id.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    if rows:
        # Pertahankan urutan unik
        return list(dict.fromkeys(int(item_id) for item_id in rows))

    if settings.boost_item_id_list:
        return settings.boost_item_id_list

    resp = await client.get_item_list(
        access_token=access_token,
        shop_id=shop_id,
        offset=0,
        page_size=20,
        item_status="NORMAL",
    )
    items = resp.get("response", {}).get("item", [])
    return [int(item["item_id"]) for item in items if "item_id" in item]


async def run_auto_boost(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    shop_id: int | None = None,
) -> BoostResult:
    """Jalankan satu siklus Auto-Boost hingga 5 SKU yang tidak sedang cooldown."""
    target_shop_id = shop_id or settings.shopee_shop_id
    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    boosted_resp = await client.get_boosted_list(
        access_token=access_token,
        shop_id=target_shop_id,
    )
    active_boosted = boosted_resp.get("response", {}).get("item_list", [])
    cooldown_ids = {int(item["item_id"]) for item in active_boosted if "item_id" in item}
    available_slots = max(0, MAX_BOOST_SLOTS - len(cooldown_ids))

    candidates = await select_candidate_boost_items(
        session=session,
        settings=settings,
        client=client,
        access_token=access_token,
        shop_id=target_shop_id,
    )
    eligible = [item_id for item_id in candidates if item_id not in cooldown_ids]
    to_boost = eligible[:available_slots]

    success_ids: list[int] = []
    failed_items: list[dict[str, Any]] = []

    if to_boost:
        boost_resp = await client.boost_item(
            access_token=access_token,
            shop_id=target_shop_id,
            item_id_list=to_boost,
        )
        body = boost_resp.get("response", {})
        raw_success = body.get("success_list", [])
        if isinstance(raw_success, dict):
            raw_success = raw_success.get("item_id_list", [])
        success_ids = [int(i) for i in raw_success]
        failed_items = list(body.get("failure_list", []))

    log_entry = BoostLog(
        shop_id=target_shop_id,
        requested_item_ids=to_boost,
        success_item_ids=success_ids,
        failed_items=failed_items,
    )
    session.add(log_entry)
    await session.commit()

    logger.info(
        "Auto-Boost shop_id=%s: requested=%s success=%s cooldown=%s",
        target_shop_id,
        to_boost,
        success_ids,
        sorted(cooldown_ids),
    )
    return BoostResult(
        shop_id=target_shop_id,
        requested_item_ids=to_boost,
        success_item_ids=success_ids,
        failed_items=failed_items,
        skipped_in_cooldown=sorted(cooldown_ids),
    )
