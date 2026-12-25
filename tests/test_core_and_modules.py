"""Async integration tests untuk TokenManager, Auto-Boost, Profit Radar, Reactive Promo, & Webhook."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
        admin_api_key="test-admin-api-key-secret",
        database_url="sqlite+aiosqlite:///:memory:",
        min_safe_margin_pct=15.0,
        cold_shop_hours=36,
        reactive_promo_auto_activate=False,
        reactive_promo_allow_shop_voucher=True,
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
        if request.url.path == "/api/v2/product/get_item_list":
            return httpx.Response(200, json={"response": {"item": [{"item_id": 201}],
                                                         "has_next_page": False}})
        if request.url.path == "/api/v2/product/get_item_base_info":
            return httpx.Response(200, json={"response": {"item_list": [{
                "item_id": 201, "has_model": False, "price_info": [{"current_price": 100000}],
            }]}})
        if request.url.path == "/api/v2/voucher/add_voucher":
            return httpx.Response(200, json={"response": {"voucher_id": 778899}})
        if request.url.path in {"/api/v2/voucher/end_voucher", "/api/v2/voucher/delete_voucher"}:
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
    assert 1 <= len(ev_active.promo_run.voucher_code) <= 5
    assert ev_active.promo_run.voucher_code.isalnum()

    # Uji tombol darurat /promo_off
    ended_codes = await stop_active_promos(db_session, test_settings, client, tm)
    assert len(ended_codes) == 1
    assert ended_vouchers == [778899]
    await async_http.aclose()


@pytest.mark.asyncio
async def test_reactive_promo_semi_auto_approve_and_dismiss_are_idempotent(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    from app.modules.reactive_promo import (
        activate_recommended_promo,
        dismiss_recommended_promo,
    )

    await upsert_product_hpp(
        db_session,
        item_id=202,
        product_name="Produk Semi Auto",
        hpp_idr=40000,
        selling_price_idr=100000,
    )

    add_voucher_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal add_voucher_calls
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/product/get_item_list":
            return httpx.Response(200, json={"response": {"item": [{"item_id": 202}],
                                                         "has_next_page": False}})
        if request.url.path == "/api/v2/product/get_item_base_info":
            return httpx.Response(200, json={"response": {"item_list": [{
                "item_id": 202, "has_model": False, "price_info": [{"current_price": 100000}],
            }]}})
        if request.url.path == "/api/v2/voucher/add_voucher":
            add_voucher_calls += 1
            return httpx.Response(200, json={"response": {"voucher_id": 889900}})
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)
    tm = TokenManager(test_settings, client)
    await tm.exchange_code(db_session, code="c_semi", shop_id=555001)

    # Mode default semi-otomatis: TIDAK boleh memanggil add_voucher sebelum disetujui
    ev = await evaluate_and_maybe_launch_reactive_promo(db_session, test_settings, client, tm)
    assert ev.should_trigger is True
    assert ev.safe_margin_ok is True
    assert ev.promo_run is not None
    assert ev.promo_run.status == "recommended"
    assert add_voucher_calls == 0

    await upsert_product_hpp(
        db_session, item_id=202, product_name="Produk Semi Auto",
        hpp_idr=95000, selling_price_idr=100000,
    )
    blocked = await activate_recommended_promo(
        db_session, test_settings, client, tm, promo_run_id=ev.promo_run.id
    )
    assert not blocked.ok and add_voucher_calls == 0
    await upsert_product_hpp(
        db_session, item_id=202, product_name="Produk Semi Auto",
        hpp_idr=40000, selling_price_idr=100000,
    )

    # Approve pertama -> panggil add_voucher sekali & status jadi active
    res_approve_1 = await activate_recommended_promo(
        db_session, test_settings, client, tm, promo_run_id=ev.promo_run.id
    )
    assert res_approve_1.ok is True
    assert res_approve_1.already_processed is False
    assert res_approve_1.status == "active"
    assert res_approve_1.promo_run is not None
    assert res_approve_1.promo_run.voucher_id == 889900
    assert add_voucher_calls == 1

    # Approve kedua (klik ulang) -> idempoten, TIDAK memanggil add_voucher lagi
    res_approve_2 = await activate_recommended_promo(
        db_session, test_settings, client, tm, promo_run_id=ev.promo_run.id
    )
    assert res_approve_2.ok is False
    assert res_approve_2.already_processed is True
    assert res_approve_2.status == "active"
    assert add_voucher_calls == 1

    # Uji alur dismiss + klik ulang idempoten pada PromoRun recommended baru
    ev2 = await evaluate_and_maybe_launch_reactive_promo(
        db_session,
        test_settings.model_copy(update={"shopee_shop_id": 555002}),
    )
    assert ev2.promo_run is not None
    assert ev2.promo_run.status == "recommended"

    res_dismiss_1 = await dismiss_recommended_promo(db_session, promo_run_id=ev2.promo_run.id)
    assert res_dismiss_1.ok is True
    assert res_dismiss_1.status == "dismissed"

    res_dismiss_2 = await dismiss_recommended_promo(db_session, promo_run_id=ev2.promo_run.id)
    assert res_dismiss_2.ok is False
    assert res_dismiss_2.already_processed is True
    assert res_dismiss_2.status == "dismissed"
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
                escrow_available=True,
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

        duplicate = await ac.post("/webhooks/shopee", content=raw_body, headers={"Authorization": valid_sig})
        assert duplicate.status_code == 200
        assert len(dispatched) == 1


@pytest.mark.asyncio
async def test_admin_endpoints_require_valid_api_key_while_public_routes_remain_open(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    from app.config import get_settings
    from app.db.session import get_db_session
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: test_settings

    async def _override_session():
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test.alwaystous.id") as ac:
        # 1. Endpoint publik /health tetap 200 tanpa X-API-Key
        resp_health = await ac.get("/health")
        assert resp_health.status_code == 200

        # 2. Seluruh endpoint admin wajib menolak 401 tanpa header atau dengan kunci salah
        protected_calls = [
            ("GET", "/api/hpp", None),
            ("POST", "/api/hpp", {"item_id": 1, "product_name": "Tes", "hpp_idr": 10000}),
            ("GET", "/api/profit/summary", None),
            ("POST", "/api/boost/run", None),
            ("POST", "/api/promo/evaluate", None),
            ("POST", "/api/promo/stop", None),
            ("GET", "/oauth/authorize-url", None),
        ]
        for method, path, payload in protected_calls:
            resp_no_key = await ac.request(method, path, json=payload)
            assert resp_no_key.status_code == 401, f"{method} {path} harus 401 tanpa X-API-Key"

            resp_bad_key = await ac.request(
                method,
                path,
                json=payload,
                headers={"X-API-Key": "wrong-api-key"},
            )
            assert resp_bad_key.status_code == 401, f"{method} {path} harus 401 dengan X-API-Key salah"

        # 3. Dengan X-API-Key valid, endpoint admin merespons 200
        valid_headers = {"X-API-Key": test_settings.admin_api_key}
        assert (await ac.get("/api/hpp", headers=valid_headers)).status_code == 200
        assert (await ac.get("/api/profit/summary", headers=valid_headers)).status_code == 200
        auth_url_resp = await ac.get("/oauth/authorize-url", headers=valid_headers)
        assert auth_url_resp.status_code == 200
        assert "authorize_url" in auth_url_resp.json()


@pytest.mark.asyncio
async def test_token_manager_parallel_refresh_executes_once_with_local_and_redis_lock(
    test_settings: Settings, tmp_path: Path
) -> None:
    db_file = tmp_path / "token_lock.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    refresh_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_expiring", "refresh_token": "ref_1", "expire_in": 120},
            )
        if request.url.path == "/api/v2/auth/access_token/get":
            refresh_calls += 1
            await asyncio.sleep(0.05)  # simulasi latensi jaringan agar 2 coroutine bertabrakan
            return httpx.Response(
                200,
                json={"access_token": "tok_fresh_once", "refresh_token": "ref_2", "expire_in": 14400},
            )
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)

    # Kasus A: Mode lokal (USE_REDIS_QUEUE=False) -> asyncio.Lock + double-checked locking
    tm_local = TokenManager(test_settings, client)
    async with factory() as seed_session:
        await tm_local.exchange_code(seed_session, code="code_seed", shop_id=555001)

    async def _worker_local() -> str:
        async with factory() as s:
            return await tm_local.get_valid_access_token(s, 555001)

    tokens_local = await asyncio.gather(_worker_local(), _worker_local())
    assert tokens_local == ["tok_fresh_once", "tok_fresh_once"]
    assert refresh_calls == 1

    # Kasus B: Mode Redis (USE_REDIS_QUEUE=True) -> menggunakan Redis lock key lock:shopee:token:{shop_id}
    lock_events: list[tuple[str, str, int]] = []
    shared_async_lock = asyncio.Lock()

    class _FakeRedisLock:
        def __init__(self, name: str, timeout: int) -> None:
            self.name = name
            self.timeout = timeout

        async def acquire(self, blocking: bool = True) -> bool:
            await shared_async_lock.acquire()
            lock_events.append(("acquire", self.name, self.timeout))
            return True

        async def release(self) -> None:
            lock_events.append(("release", self.name, self.timeout))
            shared_async_lock.release()

    class _FakeRedis:
        def lock(self, name: str, timeout: int = 30, blocking_timeout: int = 30) -> _FakeRedisLock:
            return _FakeRedisLock(name=name, timeout=timeout)

    redis_settings = test_settings.model_copy(update={"use_redis_queue": True})
    tm_redis = TokenManager(redis_settings, client, redis_client=_FakeRedis())
    refresh_calls = 0

    async with factory() as seed_session:
        await tm_redis.exchange_code(seed_session, code="code_seed_2", shop_id=555001)

    async def _worker_redis() -> str:
        async with factory() as s:
            return await tm_redis.get_valid_access_token(s, 555001)

    tokens_redis = await asyncio.gather(_worker_redis(), _worker_redis())
    assert tokens_redis == ["tok_fresh_once", "tok_fresh_once"]
    assert refresh_calls == 1
    assert ("acquire", "lock:shopee:token:555001", 90) in lock_events
    assert ("release", "lock:shopee:token:555001", 90) in lock_events

    await async_http.aclose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_catalog_sync_preserves_existing_hpp_and_detects_low_stock(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    from app.modules.catalog_sync import check_low_stock_items, sync_shop_products

    # Seed 1 produk lama yang sudah memiliki HPP manual 42.000
    await upsert_product_hpp(
        db_session,
        item_id=301,
        product_name="Nama Lama",
        hpp_idr=42000.0,
        selling_price_idr=70000.0,
        sku_code="SKU-OLD",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/product/get_item_list":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "item": [{"item_id": 301}, {"item_id": 302}],
                        "has_next_page": False,
                    }
                },
            )
        if request.url.path == "/api/v2/product/get_item_base_info":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "item_list": [
                            {
                                "item_id": 301,
                                "item_name": "Kaos Premium Updated",
                                "item_sku": "KAOS-301",
                                "price_info": [{"current_price": 85000.0}],
                                "stock_info_v2": {"summary_info": {"total_available_stock": 2}},
                            },
                            {
                                "item_id": 302,
                                "item_name": "Totebag Kanvas Baru",
                                "item_sku": "BAG-302",
                                "price_info": [{"current_price": 55000.0}],
                                "stock_info_v2": {"summary_info": {"total_available_stock": 10}},
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=test_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(test_settings, http_client=async_http)
    tm = TokenManager(test_settings, client)
    await tm.exchange_code(db_session, code="c_sync", shop_id=555001)

    sync_res = await sync_shop_products(db_session, test_settings, client, tm)
    assert sync_res.synced_count == 2
    assert sync_res.updated_count == 1
    assert sync_res.created_count == 1
    assert sync_res.missing_hpp_item_ids == [302]

    # Verifikasi HPP produk lama (301) TIDAK tertimpa 0, namun nama & harga jual terupdate
    from sqlalchemy import select
    from app.db.models import ProductHPP

    rows = {
        r.item_id: r
        for r in (await db_session.execute(select(ProductHPP))).scalars().all()
    }
    assert rows[301].hpp_idr == 42000.0
    assert rows[301].product_name == "Kaos Premium Updated"
    assert rows[301].selling_price_idr == 85000.0
    assert rows[302].hpp_idr == 0.0
    assert rows[302].selling_price_idr == 55000.0

    # Verifikasi deteksi stok menipis (threshold default=3 -> hanya item 301 dengan stok=2)
    low_stock = await check_low_stock_items(db_session, test_settings, client, tm)
    assert len(low_stock) == 1
    assert low_stock[0].item_id == 301
    assert low_stock[0].available_stock == 2
    assert low_stock[0].threshold == test_settings.low_stock_threshold
    await async_http.aclose()


@pytest.mark.asyncio
async def test_products_sync_and_low_stock_endpoints_protected_by_api_key(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    from app.config import get_settings
    from app.db.session import get_db_session
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: test_settings

    async def _override_session():
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test.alwaystous.id") as ac:
        assert (await ac.post("/api/products/sync")).status_code == 401
        assert (await ac.get("/api/products/low-stock")).status_code == 401


def test_local_runner_registers_expected_apscheduler_jobs(test_settings: Settings) -> None:
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    from app.local_runner import build_local_scheduler

    scheduler = build_local_scheduler(test_settings)
    jobs = {job.id: job for job in scheduler.get_jobs()}

    assert set(jobs.keys()) == {
        "auto_boost", "reactive_promo_check", "daily_profit_digest", "reconcile_pending_profits"
    }
    assert isinstance(jobs["auto_boost"].trigger, IntervalTrigger)
    assert jobs["auto_boost"].trigger.interval == timedelta(hours=4)
    assert isinstance(jobs["reactive_promo_check"].trigger, IntervalTrigger)
    assert jobs["reactive_promo_check"].trigger.interval == timedelta(hours=6)
    assert isinstance(jobs["daily_profit_digest"].trigger, CronTrigger)
    assert str(jobs["daily_profit_digest"].trigger.timezone) == "Asia/Jakarta"


@pytest.mark.asyncio
async def test_local_runner_starts_and_stops_cleanly_without_telegram_token(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import local_runner

    no_tg_settings = test_settings.model_copy(update={"telegram_bot_token": ""})
    init_called = False
    serve_called = False

    async def _fake_init_db() -> None:
        nonlocal init_called
        init_called = True

    async def _fake_serve(self) -> None:
        nonlocal serve_called
        serve_called = True

    monkeypatch.setattr(local_runner, "init_db", _fake_init_db)
    monkeypatch.setattr(local_runner.uvicorn.Server, "serve", _fake_serve)

    await local_runner.run_local_app(no_tg_settings)
    assert init_called is True
    assert serve_called is True


@pytest.mark.asyncio
async def test_webhook_processor_sends_low_stock_alert_on_order_update(
    test_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.db.models import WebhookEvent
    from app.modules import catalog_sync, profit_radar, webhook_processor

    db_file = tmp_path / "webhook_stock.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        ev = WebhookEvent(code=3, shop_id=555001, payload={
            "code": 3, "shop_id": 555001, "data": {"ordersn": "ORD-LOW-1", "status": "READY_TO_SHIP"}
        }, processed=False)
        s.add(ev)
        await s.commit()
        await s.refresh(ev)
        event_id = ev.id

    tg_settings = test_settings.model_copy(
        update={"telegram_bot_token": "fake:token", "telegram_admin_chat_id": "123456"}
    )
    sent_messages: list[str] = []

    async def _fake_send(self, text: str) -> bool:
        sent_messages.append(text)
        return True

    async def _fake_sync_order(session, settings, client, tm, *, order_sn: str, shop_id: int):
        return OrderProfitRecord(
            order_sn=order_sn,
            shop_id=shop_id,
            order_status="READY_TO_SHIP",
            order_created_at=datetime.now(timezone.utc),
            gross_amount_idr=100000.0,
            escrow_amount_idr=91000.0,
            total_hpp_idr=50000.0,
            net_profit_idr=41000.0,
            margin_pct=41.0,
            hpp_missing=False,
            items_json=[{"item_id": 301, "qty": 1}],
        )

    async def _fake_low_stock(session, settings, client, tm, *, item_ids=None, shop_id=None):
        assert item_ids == [301]
        return [
            catalog_sync.LowStockItem(
                item_id=301,
                product_name="Kaos Premium",
                available_stock=2,
                threshold=3,
            )
        ]

    monkeypatch.setattr(webhook_processor, "get_settings", lambda: tg_settings)
    monkeypatch.setattr(webhook_processor, "get_session_factory", lambda: factory)
    monkeypatch.setattr(webhook_processor.TelegramNotifier, "send", _fake_send)
    monkeypatch.setattr(webhook_processor, "sync_single_order_profit", _fake_sync_order)
    monkeypatch.setattr(webhook_processor, "check_low_stock_items", _fake_low_stock)

    await asyncio.gather(
        webhook_processor.process_webhook_event(event_id),
        webhook_processor.process_webhook_event(event_id),
    )

    assert len(sent_messages) == 2
    assert "ORD-LOW-1" in sent_messages[0]
    assert "Stok Menipis" in sent_messages[1]
    assert "Kaos Premium" in sent_messages[1]
    await engine.dispose()


def test_margin_guard_checks_lowest_sku_and_verifies_zero_hpp():
    from app.db.models import ProductHPP
    from app.modules.reactive_promo import evaluate_margin_safety

    missing = ProductHPP(selling_price_idr=100000, hpp_idr=0, zero_hpp_confirmed=False)
    thin = ProductHPP(selling_price_idr=100000, hpp_idr=95000, zero_hpp_confirmed=False)
    kwargs = dict(proposed_discount_pct=10, min_safe_margin_pct=15)
    assert evaluate_margin_safety(products=[missing, thin], **kwargs) == (False, 0, 0)
    missing.zero_hpp_confirmed = True
    assert evaluate_margin_safety(products=[missing, thin], **kwargs) == (False, -3.5, -13.5)

    order = dict(order_items=[{"item_id": 1}], hpp_map={(1, 0): 0},
                 gross_amount_idr=100000, escrow_amount_idr=90000)
    assert calculate_order_profit(**order).hpp_missing
    assert not calculate_order_profit(**order, confirmed_zero_keys={(1, 0)}).hpp_missing


@pytest.mark.asyncio
async def test_profit_is_reconciled_when_completed_order_receives_escrow(test_settings, db_session):
    from app.modules.profit_radar import sync_single_order_profit

    escrow = None

    def handler(request):
        if request.url.path.endswith("/auth/token/get"):
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r"})
        if request.url.path.endswith("/order/get_order_detail"):
            return httpx.Response(200, json={"response": {"order_list": [{
                "order_status": "COMPLETED", "total_amount": 100000,
                "item_list": [{"item_id": 104, "model_quantity_purchased": 1}],
            }]}})
        if request.url.path.endswith("/payment/get_escrow_detail"):
            income = {} if escrow is None else {"escrow_amount": escrow}
            return httpx.Response(200, json={"response": {"order_income": income}})
        return httpx.Response(404, json={"error": "unexpected_path"})

    async with httpx.AsyncClient(base_url=test_settings.shopee_host, transport=httpx.MockTransport(handler)) as http:
        client = ShopeeClient(test_settings, http_client=http)
        tm = TokenManager(test_settings, client)
        await tm.exchange_code(db_session, code="code", shop_id=test_settings.shopee_shop_id)
        await upsert_product_hpp(db_session, item_id=104, product_name="Sample", hpp_idr=70000)
        first = await sync_single_order_profit(db_session, test_settings, client, tm, order_sn="PENDING")
        assert not first.escrow_available
        summary = await get_profit_summary(db_session, shop_id=test_settings.shopee_shop_id)
        assert (summary.pending_order_count, summary.verified_order_count, summary.total_net_profit_idr) == (1, 0, 0)
        escrow = 85000
        for _ in range(2):
            await sync_single_order_profit(db_session, test_settings, client, tm, order_sn="PENDING")
        summary = await get_profit_summary(db_session, shop_id=test_settings.shopee_shop_id)
        assert (summary.pending_order_count, summary.verified_order_count, summary.total_net_profit_idr) == (0, 1, 15000)
