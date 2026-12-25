"""Smoke test with disposable PostgreSQL and Redis instances."""

import asyncio
import os
from datetime import timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db.models import WebhookEvent, utcnow
from app.db.session import init_db
from app.modules import webhook_processor
from app.worker import cron_webhook_inbox


@pytest.mark.asyncio
async def test_postgres_migration_and_redis_worker_recover_abandoned_event(monkeypatch):
    postgres = os.getenv("ALWAYSTOUS_TEST_POSTGRES")
    redis_url = os.getenv("ALWAYSTOUS_TEST_REDIS")
    if not postgres or not redis_url:
        pytest.skip("Requires disposable PostgreSQL and Redis")
    engine = create_async_engine(postgres)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(webhook_processor, "get_session_factory", lambda: factory)
    settings = Settings(_env_file=None, app_env="test", use_redis_queue=True, redis_url=redis_url)
    monkeypatch.setattr(webhook_processor, "get_settings", lambda: settings)

    try:
        await init_db(engine)
        async with factory() as session:
            event = WebhookEvent(
                code=1, payload={"code": 1}, attempts=1,
                claim_until=utcnow() - timedelta(minutes=3),
            )
            session.add(event)
            await session.commit()
            event_id = event.id
        async with Redis.from_url(redis_url) as redis:
            await asyncio.gather(
                cron_webhook_inbox({"redis": redis}),
                webhook_processor.process_webhook_event(event_id),
            )
            assert await redis.exists("alwaystous:worker:heartbeat")
        async with factory() as session:
            event = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == event_id))
            assert event.processed and event.attempts == 2
            assert event.claim_until is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_promo_approval_claims_voucher_once(monkeypatch):
    from app.db.models import ProductHPP, PromoRun
    from app.modules import reactive_promo

    postgres = os.getenv("ALWAYSTOUS_TEST_POSTGRES")
    if not postgres:
        pytest.skip("Requires disposable PostgreSQL")
    engine = create_async_engine(postgres)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    shop_id = int(utcnow().timestamp() * 1000000)
    config = Settings(
        _env_file=None, app_env="test", shopee_shop_id=shop_id,
        reactive_promo_allow_shop_voucher=True,
    )
    got_catalog = asyncio.Event()
    catalog_calls = 0

    async def fake_live_skus(*args):
        nonlocal catalog_calls
        catalog_calls += 1
        if catalog_calls == 2:
            got_catalog.set()
        await asyncio.wait_for(got_catalog.wait(), timeout=5)
        return [ProductHPP(selling_price_idr=100000, hpp_idr=40000, zero_hpp_confirmed=False)]

    class StubShopee:
        calls = 0

        async def add_voucher(self, **kwargs):
            self.calls += 1
            return {"response": {"voucher_id": 555}}

    class StubToken:
        async def get_valid_access_token(self, *args):
            return "test-token"

    monkeypatch.setattr(reactive_promo, "_live_skus", fake_live_skus)
    client = StubShopee()

    async def approve(run_id):
        async with factory() as session:
            return await reactive_promo.activate_recommended_promo(
                session, config, client, StubToken(), promo_run_id=run_id,
            )

    try:
        await init_db(engine)
        async with factory() as session:
            now = utcnow()
            run = PromoRun(
                shop_id=shop_id, open_shop_id=shop_id, voucher_code="A1234",
                status="recommended", discount_pct=5, min_basket_idr=50000,
                estimated_margin_after_pct=46.5, starts_at=now, ends_at=now + timedelta(hours=4),
            )
            session.add(run)
            await session.commit()
        results = await asyncio.gather(approve(run.id), approve(run.id))
        assert sum(result.ok for result in results) == 1
        assert client.calls == 1
    finally:
        await engine.dispose()
