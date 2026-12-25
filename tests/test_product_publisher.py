"""Unit & integration tests untuk Modul Otomatisasi Upload Produk Baru."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import Base, ProductHPP
from app.modules.product_publisher import (
    ProductPublishInput,
    ProductPublishValidationError,
    ProductTierInput,
    ProductVariantInput,
    build_tier_variation_payload,
    parse_products_csv,
    publish_products_from_csv,
    publish_single_product,
    resolve_safe_local_path,
    validate_image_file,
    validate_product_margin,
)

FAKE_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
FAKE_PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


@pytest.fixture
def pub_settings(tmp_path: Path) -> Settings:
    tpl_file = tmp_path / "templates.json"
    tpl_file.write_text(
        json.dumps(
            {
                "fashion_kaos": {
                    "category_id": 100352,
                    "brand_id": 0,
                    "brand_name": "NoBrand",
                    "logistic_ids": [8003],
                    "attributes": [],
                }
            }
        ),
        encoding="utf-8",
    )
    return Settings(
        _env_file=None,
        app_env="test",
        shopee_host="https://openplatform.sandbox.test-stable.shopee.sg",
        shopee_partner_id=2000123,
        shopee_partner_key="sandbox_secret_key",
        shopee_shop_id=555001,
        token_encryption_key=Fernet.generate_key().decode(),
        admin_api_key="test-admin-api-key",
        min_safe_margin_pct=15.0,
        default_product_status="UNLIST",
        product_templates_path=str(tpl_file),
    )


@pytest_asyncio.fixture
async def pub_db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def test_validate_image_file_and_path_traversal_guard(tmp_path: Path) -> None:
    assert validate_image_file(FAKE_JPEG_BYTES, "produk.jpg") == "image/jpeg"
    assert validate_image_file(FAKE_PNG_BYTES, "produk.png") == "image/png"

    with pytest.raises(ProductPublishValidationError):
        validate_image_file(b"not-an-image-at-all", "fake.jpg")

    with pytest.raises(ProductPublishValidationError):
        validate_image_file(b"\xff\xd8\xff" + b"0" * (2 * 1024 * 1024 + 10), "huge.jpg")

    allowed = tmp_path / "assets"
    allowed.mkdir()
    ok_img = allowed / "kaos.jpg"
    ok_img.write_bytes(FAKE_JPEG_BYTES)
    assert resolve_safe_local_path("kaos.jpg", allowed) == ok_img.resolve()

    secret_outside = tmp_path / ".env"
    secret_outside.write_text("SECRET=1", encoding="utf-8")
    with pytest.raises(ProductPublishValidationError):
        resolve_safe_local_path("../.env", allowed)


def test_margin_guard_and_tier_variation_builder() -> None:
    ok, margin = validate_product_margin(
        hpp_idr=45000, selling_price_idr=100000, min_safe_margin_pct=15.0
    )
    assert ok is True
    assert margin == 46.5

    bad, low_margin = validate_product_margin(
        hpp_idr=80000, selling_price_idr=100000, min_safe_margin_pct=15.0
    )
    assert bad is False
    assert low_margin == 11.5

    tiers = [ProductTierInput(name="Ukuran", options=["S", "M", "L"])]
    variants = [
        ProductVariantInput(tier_values=["S"], sku_code="KS-S", hpp_idr=40000, selling_price_idr=90000, stock=5),
        ProductVariantInput(tier_values=["M"], sku_code="KS-M", hpp_idr=40000, selling_price_idr=90000, stock=8),
        ProductVariantInput(tier_values=["L"], sku_code="KS-L", hpp_idr=42000, selling_price_idr=95000, stock=6),
    ]
    tier_var, models = build_tier_variation_payload(tiers, variants)
    assert tier_var[0]["name"] == "Ukuran"
    assert [m["tier_index"] for m in models] == [[0], [1], [2]]
    assert models[2]["model_sku"] == "KS-L"


@pytest.mark.asyncio
async def test_publish_single_product_uploads_image_creates_unlist_with_variants_and_saves_hpp(
    pub_settings: Settings, pub_db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img_path = tmp_path / "kaos_hitam.jpg"
    img_path.write_bytes(FAKE_JPEG_BYTES)

    recorded_add_payloads: list[dict] = []
    recorded_tier_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/media_space/upload_image":
            return httpx.Response(
                200,
                json={"response": {"image_info": {"image_id": "img_shopee_001"}}},
            )
        if request.url.path == "/api/v2/product/add_item":
            body = json.loads(request.content.decode())
            recorded_add_payloads.append(body)
            return httpx.Response(200, json={"response": {"item_id": 900101}})
        if request.url.path == "/api/v2/product/init_tier_variation":
            body = json.loads(request.content.decode())
            recorded_tier_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "response": {
                        "item_id": 900101,
                        "model": [{"model_id": 7002, "tier_index": [1]}, {"model_id": 7001, "tier_index": [0]}],
                    }
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=pub_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(pub_settings, http_client=async_http)
    tm = TokenManager(pub_settings, client)
    await tm.exchange_code(pub_db_session, code="c_pub", shop_id=555001)

    draft = ProductPublishInput(
        product_name="Kaos Polos AlwaysToUs Hitam",
        description="Kaos katun combed 30s adem dan nyaman dipakai harian.",
        hpp_idr=42000,
        selling_price_idr=95000,
        stock=20,
        weight_kg=0.25,
        template_key="fashion_kaos",
        sku_code="AT-KAOS-BLK",
        image_paths=["kaos_hitam.jpg"],
        tiers=[ProductTierInput(name="Ukuran", options=["M", "L"])],
        variants=[
            ProductVariantInput(tier_values=["M"], sku_code="AT-KAOS-BLK-M", hpp_idr=42000, selling_price_idr=95000, stock=10),
            ProductVariantInput(tier_values=["L"], sku_code="AT-KAOS-BLK-L", hpp_idr=44000, selling_price_idr=99000, stock=10),
        ],
    )

    from app.modules import product_publisher

    record_hpp = product_publisher.upsert_product_hpp

    async def fail_on_variant(*args, **kwargs):
        if kwargs["model_id"]:
            raise RuntimeError("simulated cost write failure")
        return await record_hpp(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(product_publisher, "upsert_product_hpp", fail_on_variant)
        with pytest.raises(RuntimeError, match="simulated cost write failure"):
            await publish_single_product(
                pub_db_session, pub_settings, client, tm, draft, allowed_file_root=tmp_path,
            )
    await pub_db_session.rollback()

    res = await publish_single_product(
        pub_db_session,
        pub_settings,
        client,
        tm,
        draft,
        allowed_file_root=tmp_path,
    )
    assert len(recorded_add_payloads) == len(recorded_tier_payloads) == 1
    assert res.item_id == 900101
    assert res.item_status == "UNLIST"  # default aman
    assert res.image_ids == ["img_shopee_001"]
    assert res.model_ids == [7001, 7002]
    assert res.hpp_saved_count == 3  # 1 induk + 2 varian

    assert recorded_add_payloads[0]["category_id"] == 100352
    assert recorded_add_payloads[0]["item_status"] == "UNLIST"
    assert recorded_add_payloads[0]["logistic_info"] == [{"enabled": True, "logistic_id": 8003}]
    assert recorded_tier_payloads[0]["item_id"] == 900101

    # Pastikan HPP induk dan kedua varian otomatis masuk DB product_hpp
    saved_hpps = (
        await pub_db_session.execute(select(ProductHPP).where(ProductHPP.item_id == 900101))
    ).scalars().all()
    assert {(r.model_id, r.hpp_idr) for r in saved_hpps} == {
        (0, 42000.0),
        (7001, 42000.0),
        (7002, 44000.0),
    }
    await async_http.aclose()


@pytest.mark.asyncio
async def test_publish_products_from_csv_isolates_margin_failures_and_auto_fetches_logistics(
    pub_settings: Settings, pub_db_session: AsyncSession, tmp_path: Path
) -> None:
    img_path = tmp_path / "tas.png"
    img_path.write_bytes(FAKE_PNG_BYTES)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/token/get":
            return httpx.Response(
                200,
                json={"access_token": "tok_ok", "refresh_token": "ref_ok", "expire_in": 14400},
            )
        if request.url.path == "/api/v2/logistics/get_channel_list":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "logistics_channel_list": [
                            {"logistics_channel_id": 8005, "logistics_channel_name": "Reguler", "enabled": True},
                            {"logistics_channel_id": 8009, "logistics_channel_name": "Nonaktif", "enabled": False},
                        ]
                    }
                },
            )
        if request.url.path == "/api/v2/media_space/upload_image":
            return httpx.Response(200, json={"response": {"image_info": {"image_id": "img_csv_1"}}})
        if request.url.path == "/api/v2/product/add_item":
            return httpx.Response(200, json={"response": {"item_id": 900202}})
        return httpx.Response(404, json={"error": "not_found"})

    async_http = httpx.AsyncClient(
        base_url=pub_settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(pub_settings, http_client=async_http)
    tm = TokenManager(pub_settings, client)
    await tm.exchange_code(pub_db_session, code="c_csv", shop_id=555001)

    csv_text = (
        "product_name,description,hpp_idr,selling_price_idr,stock,weight_kg,category_id,item_status,image_paths\n"
        "Totebag Kanvas Tebal,Totebag kanvas tebal jahitan rapi untuk kuliah.,35000,85000,15,0.3,100040,NORMAL,tas.png\n"
        "Produk Margin Tipis,Produk ini harganya terlalu dekat dengan modal HPP.,85000,95000,5,0.2,100040,UNLIST,tas.png\n"
    )
    parsed = parse_products_csv(csv_text)
    assert len(parsed) == 2

    batch_res = await publish_products_from_csv(
        pub_db_session,
        pub_settings,
        client,
        tm,
        csv_text=csv_text,
        allowed_file_root=tmp_path,
    )
    assert batch_res.total_rows == 2
    assert batch_res.succeeded_count == 1
    assert batch_res.failed_count == 1
    assert batch_res.succeeded[0]["item_id"] == 900202
    assert batch_res.succeeded[0]["item_status"] == "NORMAL"
    assert "Margin Guard" in batch_res.failed[0]["error"]
    await async_http.aclose()


@pytest.mark.asyncio
async def test_publish_endpoints_require_api_key(
    pub_settings: Settings, pub_db_session: AsyncSession
) -> None:
    from app.config import get_settings
    from app.db.session import get_db_session
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: pub_settings

    async def _override_session():
        yield pub_db_session

    app.dependency_overrides[get_db_session] = _override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test.alwaystous.id") as ac:
        assert (await ac.get("/api/products/publish-metadata")).status_code == 401
        assert (await ac.post("/api/products/publish", json={})).status_code == 401
        assert (await ac.post("/api/products/publish-csv", json={})).status_code == 401
