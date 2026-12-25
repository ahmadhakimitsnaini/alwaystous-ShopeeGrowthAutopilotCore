"""ARQ Async Worker & Cron Scheduler untuk produksi (Redis)."""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.connections import RedisSettings

from app.config import get_settings
from app.core.security import configure_http_logging
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.session import get_session_factory, init_db
from app.modules.boost_scheduler import run_auto_boost
from app.modules.profit_radar import get_profit_summary, reconcile_pending_profits
from app.modules.reactive_promo import evaluate_and_maybe_launch_reactive_promo
from app.modules.telegram_bot import TelegramNotifier, build_promo_approval_markup_dict
from app.modules.webhook_processor import drain_webhook_inbox, process_webhook_event

logger = logging.getLogger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    configure_http_logging()
    await init_db()
    logger.info("ARQ Worker siap menjalankan tugas Shopee Growth Autopilot.")


async def cron_webhook_inbox(ctx: dict[str, Any]) -> None:
    await ctx["redis"].set("alwaystous:worker:heartbeat", "ok", ex=45)
    await drain_webhook_inbox()


async def task_process_webhook(ctx: dict[str, Any], event_id: int, payload: dict[str, Any]) -> None:
    """Tetap selesaikan job yang tersimpan dari versi antrean sebelumnya."""
    await process_webhook_event(event_id)


async def cron_auto_boost(ctx: dict[str, Any]) -> None:
    """Jalankan Auto-Boost setiap 4 jam sekali."""
    settings = get_settings()
    if not settings.shopee_shop_id:
        return
    factory = get_session_factory()
    client = ShopeeClient(settings)
    notifier = TelegramNotifier(settings)
    try:
        async with factory() as session:
            tm = TokenManager(settings, client)
            res = await run_auto_boost(session, settings, client, tm)
            if res.success_item_ids:
                await notifier.send(
                    f"🚀 <b>Auto-Boost 4-Jam Aktif</b>\n"
                    f"SKU di-boost: <code>{res.success_item_ids}</code>"
                )
    except Exception:
        logger.exception("Cron Auto-Boost gagal.")
    finally:
        await client.aclose()


async def cron_reactive_promo_check(ctx: dict[str, Any]) -> None:
    """Periksa apakah toko sedang dingin setiap 6 jam."""
    settings = get_settings()
    if not settings.shopee_shop_id:
        return
    factory = get_session_factory()
    client = ShopeeClient(settings)
    notifier = TelegramNotifier(settings)
    try:
        async with factory() as session:
            tm = TokenManager(settings, client)
            ev = await evaluate_and_maybe_launch_reactive_promo(session, settings, client, tm)
            if ev.should_trigger:
                markup = (
                    build_promo_approval_markup_dict(ev.promo_run.id)
                    if settings.reactive_promo_allow_shop_voucher
                    and ev.promo_run is not None and ev.promo_run.status == "recommended"
                    else None
                )
                await notifier.send(
                    f"🎯 <b>Radar Promo Reaktif</b>\n{ev.reason}",
                    reply_markup=markup,
                )
    except Exception:
        logger.exception("Cron Reactive Promo gagal.")
    finally:
        await client.aclose()


async def cron_daily_profit_digest(ctx: dict[str, Any]) -> None:
    """Kirim ringkasan profit harian ke Telegram jam 21:00 WIB (14:00 UTC)."""
    settings = get_settings()
    if not settings.shopee_shop_id:
        return
    factory = get_session_factory()
    notifier = TelegramNotifier(settings)
    async with factory() as session:
        summary = await get_profit_summary(
                session, shop_id=settings.shopee_shop_id, days=1,
                require_completed=settings.profit_require_completed,
            )
        await notifier.send(
            f"📊 <b>Ringkasan Harian AlwaysToUs</b>\n"
            f"Order valid: <b>{summary.order_count}</b>\n"
            f"Omzet: Rp{summary.total_gross_idr:,.0f}\n"
            f"Menunggu verifikasi: {summary.pending_order_count} order\n"
            f"Laba terverifikasi: <b>Rp{summary.total_net_profit_idr:,.0f} ({summary.avg_margin_pct}%)</b>"
        )


async def cron_reconcile_profits(ctx: dict[str, Any]) -> None:
    await reconcile_pending_profits(get_settings())


class WorkerSettings:
    functions = [task_process_webhook]
    cron_jobs = [
        cron(cron_webhook_inbox, second={0, 10, 20, 30, 40, 50}, timeout=900, run_at_startup=True),
        cron(cron_reconcile_profits, minute=set(range(0, 60, 5))),
        cron(cron_auto_boost, hour={0, 4, 8, 12, 16, 20}, minute=5),
        cron(cron_reactive_promo_check, hour={2, 8, 14, 20}, minute=15),
        cron(cron_daily_profit_digest, hour=14, minute=0),  # 21:00 WIB
    ]
    on_startup = startup
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
