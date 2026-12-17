"""Pemroses asinkron event Shopee Push Webhook."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from app.config import get_settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import WebhookEvent
from app.db.session import get_session_factory
from app.modules.catalog_sync import check_low_stock_items
from app.modules.profit_radar import sync_single_order_profit
from app.modules.telegram_bot import TelegramNotifier

logger = logging.getLogger(__name__)

# Kode Push Mechanism umum Shopee Open Platform v2
PUSH_CODE_SHOP_AUTH = 1
PUSH_CODE_SHOP_DEAUTH = 2
PUSH_CODE_ORDER_STATUS = 3
PUSH_CODE_TRACKING_NO = 4
PUSH_CODE_BANNED_ITEM = 5


async def process_webhook_event(event_id: int, payload: dict[str, Any]) -> None:
    """Proses payload webhook di background dan kirim notifikasi Telegram yang relevan."""
    settings = get_settings()
    factory = get_session_factory()
    notifier = TelegramNotifier(settings)
    code = int(payload.get("code", -1))
    shop_id = int(payload.get("shop_id") or settings.shopee_shop_id or 0)
    data = payload.get("data") or {}

    async with factory() as session:
        event = (
            await session.execute(select(WebhookEvent).where(WebhookEvent.id == event_id))
        ).scalar_one_or_none()

        try:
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
                        warning = "\n⚠️ HPP belum lengkap!" if rec.hpp_missing else ""
                        await notifier.send(
                            f"📦 <b>Update Pesanan Shopee</b>\n"
                            f"Order: <code>{rec.order_sn}</code>\n"
                            f"Status: <b>{rec.order_status}</b>\n"
                            f"Omzet: Rp{rec.gross_amount_idr:,.0f}\n"
                            f"Est. Laba Bersih: <b>Rp{rec.net_profit_idr:,.0f} ({rec.margin_pct}%)</b>"
                            f"{warning}"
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
                                        f"• <b>{item.product_name}</b> (ID <code>{item.item_id}</code>): "
                                        f"sisa <b>{item.available_stock}</b> (batas ≤ {item.threshold})"
                                        for item in low_items
                                    )
                                    await notifier.send(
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
                    await notifier.send(
                        f"📦 Update pesanan diterima: order={order_sn}, status={order_status}"
                    )

            elif code == PUSH_CODE_BANNED_ITEM:
                item_id = data.get("item_id")
                await notifier.send(
                    f"🚨 <b>Peringatan Produk Diblokir/Pelanggaran</b>\nItem ID: <code>{item_id}</code>"
                )

            elif code == PUSH_CODE_SHOP_DEAUTH:
                await notifier.send(
                    f"⚠️ <b>Otorisasi Toko Dicabut</b>\nShop ID: <code>{shop_id}</code>. Segera lakukan otorisasi ulang."
                )

            if event is not None:
                event.processed = True
                await session.commit()

        except Exception as exc:
            logger.exception("Gagal memproses webhook event_id=%s code=%s", event_id, code)
            if event is not None:
                event.error_message = str(exc)[:500]
                await session.commit()
