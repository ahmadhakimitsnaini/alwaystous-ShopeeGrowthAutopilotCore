"""Async integration tests untuk TokenManager, Auto-Boost, Profit Radar, Reactive Promo, & Webhook."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import Base, OrderProfitRecord
from app.modules.boost_scheduler import run_auto_boost
from app.modules.profit_radar import (
    calculate_order_profit,
    get_profit_summary,
    upsert_product_hpp,
)
from app.modules.reactive_promo import (
    evaluate_and_maybe_launch_reactive_promo,
    stop_active_promos,
)


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        public_base_url="https://test.alwaystous.id",
        shopee_host="https://openplatform.sandbox.test-stable.shopee.sg",
        shopee_partner_id=2000123,
        shopee_partner_key="sandbox_secret_key",
        shopee_push_partner_key="sandbox_push_secret_key",
        shopee_shop_id=555001,
        token_encryption_key=Fernet.generate_key().decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        min_safe_margin_pct=15.0,
        cold_shop_hours=36,
        reactive_promo_auto_activate=False,
        reactive_promo_default_discount_pct=5.0,
        reactive_promo_min_basket_idr=50000,
    )


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_token_manager_exchange_and_auto_refresh(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={
                    "access_token": "tok_initial",
                    "refresh_token": "ref_initial",
                    "expire_in": 300,  # < 900s buffer agar memicu refresh saat diminta
                },
            )
        if request.url.path == "/api/v2/auth/access_token/get":
            return httpx.Response(
                200,
                json={
                    "access_token": "tok_refreshed",
                    "refresh_token": "ref_refreshed",
                    "expire_in": 14400,
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)
    tm = TokenManager(test_settings, client)

    cred = await tm.exchange_code(db_session, code="auth_code_1", shop_id=555001)
    assert cred.access_token_enc != "tok_initial"  # wajib terenkripsi di DB

    # Karena expire_in=300 < buffer 900s, get_valid_access_token wajib auto-refresh
    token = await tm.get_valid_access_token(db_session, 555001)
    assert token == "tok_refreshed"
    assert calls == ["/api/v2/auth/token/get", "/api/v2/auth/access_token/get"]
    await async_http.aclose()


@pytest.mark.asyncio
async def test_auto_boost_skips_cooldown_and_caps_5_slots(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    boosted_payloads: list[list[int]] = []

    for idx, item_id in enumerate([101, 102, 103, 104, 105, 106], start=1):
        await upsert_product_hpp(
            db_session,
            item_id=item_id,
            product_name=f"Produk {idx}",
            hpp_idr=30000,
            selling_price_idr=60000,
            boost_priority=10 - idx,
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/product/get_boosted_list":
            # 101 dan 102 sedang cooldown -> tersisa 3 slot dari maks 5
            return httpx.Response(
                200,
                json={"response": {"item_list": [{"item_id": 101}, {"item_id": 102}]}},
            )
        if request.url.path == "/api/v2/product/boost_item":
            body = json.loads(request.content.decode())
            boosted_payloads.append(body["item_id_list"])
            return httpx.Response(
                200,
                json={"response": {"success_list": {"item_id_list": body["item_id_list"]}, "failure_list": []}},
            )
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)
    tm = TokenManager(test_settings, client)
    await tm.exchange_code(db_session, code="c1", shop_id=555001)

    result = await run_auto_boost(db_session, test_settings, client, tm)
    assert result.skipped_in_cooldown == [101, 102]
    assert result.requested_item_ids == [103, 104, 105]
    assert result.success_item_ids == [103, 104, 105]
    assert boosted_payloads == [[103, 104, 105]]
    await async_http.aclose()


def test_profit_radar_calculation_and_missing_hpp() -> None:
    hpp_map = {(101, 0): 40000.0}
    calc = calculate_order_profit(
        order_items=[{"item_id": 101, "model_id": 0, "item_name": "Kaos", "model_quantity_purchased": 2}],
        hpp_map=hpp_map,
        gross_amount_idr=150000.0,
        escrow_amount_idr=136500.0,
        shopee_fees_idr=13500.0,
    )
    assert calc.total_hpp_idr == 80000.0
    assert calc.net_profit_idr == 56500.0
    assert calc.margin_pct == 37.67
    assert calc.hpp_missing is False

    calc_missing = calculate_order_profit(
        order_items=[{"item_id": 999, "model_id": 0, "item_name": "Baru", "model_quantity_purchased": 1}],
        hpp_map=hpp_map,
        gross_amount_idr=100000.0,
        escrow_amount_idr=91000.0,
    )
    assert calc_missing.hpp_missing is True


@pytest.mark.asyncio
async def test_reactive_promo_margin_guard_and_emergency_stop(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    # Kasus 1: Margin terlalu tipis (HPP 82rb, jual 100rb -> gross 18% - fee 8.5% = 9.5% < 15%)
    await upsert_product_hpp(
        db_session,
        item_id=201,
        product_name="Produk Margin Tipis",
        hpp_idr=82000,
        selling_price_idr=100000,
    )
    ev_blocked = await evaluate_and_maybe_launch_reactive_promo(db_session, test_settings)
    assert ev_blocked.should_trigger is True
    assert ev_blocked.safe_margin_ok is False
    assert ev_blocked.promo_run is None

    # Kasus 2: Margin sehat (HPP 45rb, jual 100rb -> gross 55% - fee 8.5% = 46.5%, setelah diskon 5% = 41.5%)
    await upsert_product_hpp(
        db_session,
        item_id=201,
        product_name="Produk Margin Sehat",
        hpp_idr=45000,
        selling_price_idr=100000,
    )

    ended_vouchers: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/voucher/add_voucher":
            return httpx.Response(200, json={"response": {"voucher_id": 778899}})
        if request.url.path == "/api/v2/voucher/end_voucher":
            body = json.loads(request.content.decode())
            ended_vouchers.append(body["voucher_id"])
            return httpx.Response(200, json={"response": {"voucher_id": body["voucher_id"]}})
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)
    tm = TokenManager(test_settings, client)
    await tm.exchange_code(db_session, code="c1", shop_id=555001)

    ev_active = await evaluate_and_maybe_launch_reactive_promo(
        db_session, test_settings, client, tm, force_activate=True
    )
    assert ev_active.safe_margin_ok is True
    assert ev_active.promo_run is not None
    assert ev_active.promo_run.status == "active"
    assert ev_active.promo_run.voucher_id == 778899

    # Uji tombol darurat /promo_off
    ended_codes = await stop_active_promos(db_session, test_settings, client, tm)
    assert len(ended_codes) == 1
    assert ended_vouchers == [778899]
    await async_http.aclose()


@pytest.mark.asyncio
async def test_profit_summary_excludes_cancelled_orders(db_session: AsyncSession) -> None:
    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            OrderProfitRecord(
                order_sn="ORD-VALID-1",
                shop_id=555001,
                order_status="COMPLETED",
                order_created_at=now - timedelta(hours=2),
                gross_amount_idr=100000,
                escrow_amount_idr=91000,
                total_hpp_idr=50000,
                net_profit_idr=41000,
                margin_pct=41.0,
                hpp_missing=False,
                items_json=[],
            ),
            OrderProfitRecord(
                order_sn="ORD-CANCEL-1",
                shop_id=555001,
                order_status="CANCELLED",
                order_created_at=now - timedelta(hours=1),
                gross_amount_idr=200000,
                escrow_amount_idr=180000,
                total_hpp_idr=100000,
                net_profit_idr=80000,
                margin_pct=40.0,
                hpp_missing=False,
                items_json=[],
            ),
        ]
    )
    await db_session.commit()

    summary = await get_profit_summary(db_session, shop_id=555001, days=1)
    assert summary.order_count == 1
    assert summary.total_net_profit_idr == 41000.0
    assert summary.avg_margin_pct == 41.0


@pytest.mark.asyncio
async def test_webhook_endpoint_verifies_hmac_signature(
    test_settings: Settings, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings
    from app.core import webhook_router
    from app.db.session import get_db_session
    from app.main import create_app

    dispatched: list[tuple[int, dict]] = []

    async def _fake_dispatch(event_id: int, payload: dict) -> None:
        dispatched.append((event_id, payload))

    monkeypatch.setattr(webhook_router, "dispatch_webhook_event", _fake_dispatch)

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: test_settings

    async def _override_session():
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session

    raw_body = b'{"code":1,"shop_id":555001,"timestamp":1700000000,"data":{}}'
    valid_sig = hmac.new(
        test_settings.effective_push_partner_key.encode(),
        f"{test_settings.webhook_callback_url}|{raw_body.decode()}".encode(),
        hashlib.sha256,
    ).hexdigest()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test.alwaystous.id") as ac:
        resp_bad = await ac.post(
            "/webhooks/shopee",
            content=raw_body,
            headers={"Authorization": "invalid_signature", "Content-Type": "application/json"},
        )
        assert resp_bad.status_code == 401

        resp_ok = await ac.post(
            "/webhooks/shopee",
            content=raw_body,
            headers={"Authorization": valid_sig, "Content-Type": "application/json"},
        )
        assert resp_ok.status_code == 200
        assert resp_ok.text == ""
        assert len(dispatched) == 1
        assert dispatched[0][1]["code"] == 1
