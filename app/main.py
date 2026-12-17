"""Entry point FastAPI untuk AlwaysToUs Shopee Growth Autopilot Core."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.security import configure_http_logging, require_admin_api_key
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager, TokenNotFoundError
from app.core.webhook_router import router as shopee_router
from app.db.models import ProductHPP
from app.db.session import get_db_session, init_db
from app.modules.boost_scheduler import run_auto_boost
from app.modules.catalog_sync import check_low_stock_items, sync_shop_products
from app.modules.product_publisher import (
    ProductPublishInput,
    ProductPublishValidationError,
    fetch_publish_metadata,
    publish_products_from_csv,
    publish_single_product,
    resolve_safe_local_path,
)
from app.modules.profit_radar import get_profit_summary, upsert_product_hpp
from app.modules.reactive_promo import (
    evaluate_and_maybe_launch_reactive_promo,
    stop_active_promos,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
configure_http_logging()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    yield


class HPPInput(BaseModel):
    item_id: int = Field(..., gt=0)
    model_id: int = Field(default=0, ge=0)
    sku_code: str = ""
    product_name: str = Field(..., min_length=1, max_length=255)
    hpp_idr: float = Field(..., ge=0)
    selling_price_idr: float = Field(default=0.0, ge=0)
    boost_priority: int = 0
    boost_enabled: bool = True


class BatchCSVPublishInput(BaseModel):
    csv_text: str = ""
    csv_path: str = ""


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Shopee Open Platform API v2 Growth Autopilot Core (Fase 1 MVP).",
        lifespan=lifespan,
    )
    app.include_router(shopee_router)

    @app.get("/health", tags=["System"])
    async def health(cfg: Settings = Depends(get_settings)) -> dict[str, str]:
        return {
            "status": "ok",
            "app": cfg.app_name,
            "env": cfg.app_env,
        }

    @app.get("/api/hpp", tags=["Profit Radar"], dependencies=[Depends(require_admin_api_key)])
    async def list_hpp(session: AsyncSession = Depends(get_db_session)) -> list[dict[str, Any]]:
        rows = (await session.execute(select(ProductHPP))).scalars().all()
        return [
            {
                "item_id": r.item_id,
                "model_id": r.model_id,
                "sku_code": r.sku_code,
                "product_name": r.product_name,
                "hpp_idr": r.hpp_idr,
                "selling_price_idr": r.selling_price_idr,
                "boost_priority": r.boost_priority,
                "boost_enabled": r.boost_enabled,
            }
            for r in rows
        ]

    @app.post("/api/hpp", tags=["Profit Radar"], dependencies=[Depends(require_admin_api_key)])
    async def save_hpp(
        body: HPPInput,
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        rec = await upsert_product_hpp(
            session,
            item_id=body.item_id,
            model_id=body.model_id,
            sku_code=body.sku_code,
            product_name=body.product_name,
            hpp_idr=body.hpp_idr,
            selling_price_idr=body.selling_price_idr,
            boost_priority=body.boost_priority,
            boost_enabled=body.boost_enabled,
        )
        return {"status": "saved", "id": rec.id, "item_id": rec.item_id}

    @app.get(
        "/api/profit/summary",
        tags=["Profit Radar"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def profit_summary(
        days: int = 7,
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        summary = await get_profit_summary(session, shop_id=cfg.shopee_shop_id, days=days)
        return summary.__dict__

    @app.post(
        "/api/boost/run",
        tags=["Autopilot"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def trigger_boost(
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            res = await run_auto_boost(session, cfg, client, tm)
            return res.__dict__
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.post(
        "/api/promo/evaluate",
        tags=["Autopilot"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def evaluate_promo(
        force_activate: bool = False,
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            ev = await evaluate_and_maybe_launch_reactive_promo(
                session, cfg, client, tm, force_activate=force_activate
            )
            return {
                "should_trigger": ev.should_trigger,
                "safe_margin_ok": ev.safe_margin_ok,
                "hours_since_last_order": ev.hours_since_last_order,
                "baseline_margin_pct": ev.baseline_margin_pct,
                "estimated_margin_after_pct": ev.estimated_margin_after_pct,
                "recommended_discount_pct": ev.recommended_discount_pct,
                "reason": ev.reason,
                "voucher_code": ev.promo_run.voucher_code if ev.promo_run else None,
            }
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.post(
        "/api/promo/stop",
        tags=["Autopilot"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def emergency_stop_promo(
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            ended = await stop_active_promos(session, cfg, client, tm)
            return {"ended_voucher_codes": ended}
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.post(
        "/api/products/sync",
        tags=["Catalog"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def sync_products(
        item_ids: str = "",
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        extra_ids = [
            int(tok.strip())
            for tok in item_ids.split(",")
            if tok.strip().isdigit()
        ]
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            result = await sync_shop_products(
                session,
                cfg,
                client,
                tm,
                extra_item_ids=extra_ids or None,
            )
            return result.__dict__
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.get(
        "/api/products/low-stock",
        tags=["Catalog"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def list_low_stock_products(
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            items = await check_low_stock_items(session, cfg, client, tm)
            return {
                "threshold": cfg.low_stock_threshold,
                "low_stock_items": [item.__dict__ for item in items],
            }
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.get(
        "/api/products/publish-metadata",
        tags=["Product Publisher"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def get_publish_metadata(
        category_id: int = 0,
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            return await fetch_publish_metadata(
                session,
                cfg,
                client,
                tm,
                category_id=category_id or None,
            )
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.post(
        "/api/products/publish",
        tags=["Product Publisher"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def publish_product(
        body: ProductPublishInput,
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            result = await publish_single_product(session, cfg, client, tm, body)
            return result.__dict__
        except ProductPublishValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    @app.post(
        "/api/products/publish-csv",
        tags=["Product Publisher"],
        dependencies=[Depends(require_admin_api_key)],
    )
    async def publish_products_batch_csv(
        body: BatchCSVPublishInput,
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, Any]:
        from app.config import PROJECT_ROOT

        csv_content = body.csv_text.strip()
        if not csv_content and body.csv_path.strip():
            try:
                safe_csv = resolve_safe_local_path(body.csv_path.strip(), PROJECT_ROOT)
                csv_content = safe_csv.read_text(encoding="utf-8")
            except ProductPublishValidationError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        if not csv_content:
            raise HTTPException(
                status_code=422,
                detail="Sertakan csv_text atau csv_path lokal yang valid.",
            )

        client = ShopeeClient(cfg)
        try:
            tm = TokenManager(cfg, client)
            result = await publish_products_from_csv(
                session,
                cfg,
                client,
                tm,
                csv_text=csv_content,
            )
            return result.__dict__
        except ProductPublishValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (TokenNotFoundError, ShopeeAPIError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.aclose()

    return app


app = create_app()
