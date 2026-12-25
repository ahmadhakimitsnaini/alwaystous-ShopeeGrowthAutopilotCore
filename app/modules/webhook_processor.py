"""Pemroses asinkron event Shopee Push Webhook."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from html import escape
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import WebhookEvent, utcnow
from app.db.session import get_session_factory
from app.modules.catalog_sync import check_low_stock_items
from app.modules.profit_radar import is_profit_verified, sync_single_order_profit
from app.modules.telegram_bot import TelegramNotifier

logger = logging.getLogger(__name__)

# Kode Push Mechanism umum Shopee Open Platform v2
PUSH_CODE_SHOP_AUTH = 1
PUSH_CODE_SHOP_DEAUTH = 2
PUSH_CODE_ORDER_STATUS = 3
PUSH_CODE_TRACKING_NO = 4
PUSH_CODE_BANNED_ITEM = 5


WEBHOOK_POLL_SECONDS = 10
PROCESSING_TIMEOUT_SECONDS = 75


def _available():
    now = utcnow()
    return (
        WebhookEvent.processed.is_(False),
        or_(WebhookEvent.claim_until.is_(None), WebhookEvent.claim_until <= now),
        or_(WebhookEvent.next_attempt_at.is_(None), WebhookEvent.next_attempt_at <= now),
    )


async def drain_webhook_inbox() -> None:
    """Pulihkan pengiriman yang belum dikerjakan atau kehilangan klaim."""
    async with get_session_factory()() as session:
        ids = (await session.scalars(
            select(WebhookEvent.id).where(*_available())
            .order_by(WebhookEvent.id).limit(10)
        )).all()
    for event_id in ids:
        await process_webhook_event(event_id)


async def poll_webhook_inbox() -> None:
    while True:
        try:
            await drain_webhook_inbox()
        except Exception:
            logger.exception("Gagal membaca kotak masuk webhook.")
        await asyncio.sleep(WEBHOOK_POLL_SECONDS)


async def process_webhook_event(event_id: int) -> None:
    """Klaim event di DB agar hanya satu pemroses yang menangani setiap pengiriman."""
    settings = get_settings()
    factory = get_session_factory()
    notifier = TelegramNotifier(settings)
    async with factory() as session:
        claim = await session.execute(
            update(WebhookEvent).where(WebhookEvent.id == event_id, *_available())
            .values(
                claim_until=utcnow() + timedelta(seconds=PROCESSING_TIMEOUT_SECONDS + 30),
                attempts=WebhookEvent.attempts + 1,
            ).returning(WebhookEvent.attempts, WebhookEvent.payload)
        )
        result = claim.one_or_none()
        await session.commit()
        if result is None:
            return
        attempt, stored_payload = result
        try:
            async with asyncio.timeout(PROCESSING_TIMEOUT_SECONDS):
                messages = await _handle_event(session, settings, notifier, stored_payload)
        except Exception as exc:
            await session.rollback()
            logger.warning("Webhook event_id=%s percobaan=%s gagal (%s).",
                           event_id, attempt, type(exc).__name__)
            values = {
                "next_attempt_at": utcnow() + timedelta(seconds=min(3600, 10 * 2 ** min(attempt, 9))),
                "error_message": type(exc).__name__,
            }
            messages = []
        else:
            values = {"processed": True, "error_message": None, "next_attempt_at": None}
        finished = await session.execute(
            update(WebhookEvent).where(WebhookEvent.id == event_id, WebhookEvent.attempts == attempt)
            .values(claim_until=None, **values).returning(WebhookEvent.id)
        )
        owns_claim = finished.scalar_one_or_none() is not None
        await session.commit()

    # Setelah commit agar replay dan restart tidak mengirim ulang notifikasi.
    if owns_claim:
        for message in messages:
            await notifier.send(message)


async def _handle_event(
    session: AsyncSession, settings: Settings, notifier: TelegramNotifier, payload: dict[str, Any],
) -> list[str]:
    code = int(payload.get("code", -1))
    shop_id = int(payload.get("shop_id") or settings.shopee_shop_id or 0)
    data = payload.get("data") or {}
    messages: list[str] = []

    if code == PUSH_CODE_ORDER_STATUS:
        order_sn = str(data.get("ordersn") or data.get("order_sn") or "")
        order_status = str(data.get("status") or "")
        if order_sn and shop_id:
            client = ShopeeClient(settings)
            try:
                tm = TokenManager(settings, client)
                rec = await sync_single_order_profit(
                    session,
                    settings,
                    client,
                    tm,
                    order_sn=order_sn,
                    shop_id=shop_id,
                )
                profit = "Laba menunggu verifikasi pesanan, escrow atau HPP."
                if is_profit_verified(rec, require_completed=settings.profit_require_completed):
                    profit = f"Laba terverifikasi: <b>Rp{rec.net_profit_idr:,.0f} ({rec.margin_pct}%)</b>"
                messages.append(
                    f"📦 <b>Update Pesanan Shopee</b>\n"
                    f"Order: <code>{escape(rec.order_sn)}</code>\n"
                    f"Status: <b>{escape(rec.order_status)}</b>\n"
                    f"Omzet: Rp{rec.gross_amount_idr:,.0f}\n"
                    f"{profit}"
                )
                if notifier.is_configured:
                    order_item_ids = [
                        int(item["item_id"])
                        for item in (rec.items_json or [])
                        if item.get("item_id")
                    ]
                    try:
                        low_items = await check_low_stock_items(
                            session,
                            settings,
                            client,
                            tm,
                            item_ids=order_item_ids or None,
                            shop_id=shop_id,
                        )
                        if low_items:
                            lines = "\n".join(
                                f"• <b>{escape(item.product_name)}</b> (ID <code>{item.item_id}</code>): "
                                f"sisa <b>{item.available_stock}</b> (batas ≤ {item.threshold})"
                                for item in low_items
                            )
                            messages.append(
                                f"⚠️ <b>Peringatan Stok Menipis</b>\n{lines}"
                            )
                    except Exception:
                        logger.warning(
                            "Gagal memeriksa stok menipis untuk order_sn=%s.",
                            order_sn,
                            exc_info=True,
                        )
            finally:
                await client.aclose()
        else:
            messages.append(
                f"📦 Update pesanan diterima: order={escape(order_sn)}, status={escape(order_status)}"
            )

    elif code == PUSH_CODE_BANNED_ITEM:
        item_id = data.get("item_id")
        messages.append(
            f"🚨 <b>Peringatan Produk Diblokir/Pelanggaran</b>\nItem ID: <code>{escape(str(item_id))}</code>"
        )

    elif code == PUSH_CODE_SHOP_DEAUTH:
        messages.append(
            f"⚠️ <b>Otorisasi Toko Dicabut</b>\nShop ID: <code>{shop_id}</code>. Segera lakukan otorisasi ulang."
        )
    return messages
