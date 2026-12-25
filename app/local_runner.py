"""Runner lokal terpadu: FastAPI + APScheduler + Telegram Bot (opsional) dalam 1 proses."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Optional

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import Settings, get_settings
from app.core.security import configure_http_logging
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.session import get_session_factory, init_db
from app.main import app as fastapi_app
from app.modules.boost_scheduler import run_auto_boost
from app.modules.profit_radar import get_profit_summary, reconcile_pending_profits
from app.modules.reactive_promo import evaluate_and_maybe_launch_reactive_promo
from app.modules.telegram_bot import (
    TelegramNotifier,
    build_promo_approval_markup_dict,
    build_telegram_dispatcher,
)

logger = logging.getLogger(__name__)


async def _job_auto_boost(settings: Settings) -> None:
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
        logger.exception("Local job Auto-Boost gagal.")
    finally:
        await client.aclose()


async def _job_reactive_promo_check(settings: Settings) -> None:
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
        logger.exception("Local job Reactive Promo gagal.")
    finally:
        await client.aclose()


async def _job_daily_profit_digest(settings: Settings) -> None:
    if not settings.shopee_shop_id:
        return
    factory = get_session_factory()
    notifier = TelegramNotifier(settings)
    try:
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
    except Exception:
        logger.exception("Local job Daily Profit Digest gagal.")


def build_local_scheduler(settings: Settings) -> AsyncIOScheduler:
    """Bangun AsyncIOScheduler dengan jadwal inti Fase 1."""
    scheduler = AsyncIOScheduler(timezone="Asia/Jakarta")
    scheduler.add_job(
        _job_auto_boost,
        trigger=IntervalTrigger(hours=4),
        args=[settings],
        id="auto_boost",
        name="Auto-Boost Shopee 4-Jam",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_reactive_promo_check,
        trigger=IntervalTrigger(hours=6),
        args=[settings],
        id="reactive_promo_check",
        name="Evaluasi Promo Reaktif 6-Jam",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_daily_profit_digest,
        trigger=CronTrigger(hour=21, minute=0, timezone="Asia/Jakarta"),
        args=[settings],
        id="daily_profit_digest",
        name="Ringkasan Profit Harian 21:00 WIB",
        replace_existing=True,
    )
    scheduler.add_job(
        reconcile_pending_profits,
        trigger=IntervalTrigger(minutes=5),
        args=[settings],
        id="reconcile_pending_profits",
        replace_existing=True,
    )
    return scheduler


async def run_local_app(settings: Optional[Settings] = None) -> None:
    """Jalankan FastAPI, APScheduler, dan (jika terkonfigurasi) Telegram Bot polling."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    configure_http_logging()

    cfg = settings or get_settings()
    await init_db()

    scheduler = build_local_scheduler(cfg)
    scheduler.start()
    logger.info(
        "APScheduler lokal aktif dengan %d job: %s",
        len(scheduler.get_jobs()),
        [j.id for j in scheduler.get_jobs()],
    )

    bot = None
    bot_task: Optional[asyncio.Task[None]] = None
    if cfg.telegram_bot_token.strip():
        from aiogram import Bot

        bot = Bot(token=cfg.telegram_bot_token.strip())
        dp = build_telegram_dispatcher(cfg)
        bot_task = asyncio.create_task(
            dp.start_polling(bot, handle_signals=False),
            name="telegram-bot-polling",
        )
        logger.info("Telegram Bot polling dimulai.")
    else:
        logger.info(
            "TELEGRAM_BOT_TOKEN kosong; menjalankan FastAPI + APScheduler tanpa Telegram Bot."
        )

    uvicorn_config = uvicorn.Config(
        fastapi_app,
        host=cfg.local_host,
        port=cfg.local_port,
        log_level="info",
    )
    server = uvicorn.Server(uvicorn_config)

    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        logger.info("Menerima sinyal berhenti; memulai graceful shutdown...")
        server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_shutdown)

    try:
        await server.serve()
    finally:
        if bot_task is not None:
            bot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bot_task
        if bot is not None:
            await bot.session.close()
        if scheduler.running:
            scheduler.shutdown(wait=False)
        logger.info("AlwaysToUs local runner berhenti bersih.")


if __name__ == "__main__":
    asyncio.run(run_local_app())
