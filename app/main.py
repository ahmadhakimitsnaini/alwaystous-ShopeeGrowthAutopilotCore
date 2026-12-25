"""Entry point FastAPI untuk AlwaysToUs Shopee Growth Autopilot Core."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.security import configure_http_logging, require_admin_api_key
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager, TokenNotFoundError
from app.core.webhook_router import router as shopee_router
from app.db.models import ProductHPP, ProductPublishAttempt, PromoRun, WebhookEvent, utcnow
from app.db.session import get_db_session, init_db
from app.modules.boost_scheduler import run_auto_boost
from app.modules.catalog_sync import check_low_stock_items, sync_shop_products
from app.modules.product_publisher import (
    ProductPublishInput,
    ProductPublishValidationError,
    fetch_publish_metadata,
    publish_products_from_csv,
    publish_single_product,
    reconcile_publication,
    resolve_safe_local_path,
)
from app.modules.profit_radar import get_profit_summary, upsert_product_hpp
from app.modules.reactive_promo import (
    evaluate_and_maybe_launch_reactive_promo,
    reconcile_voucher,
    stop_active_promos,
)
from app.modules.webhook_processor import poll_webhook_inbox

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
configure_http_logging()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    poller = None
    if not get_settings().use_redis_queue:
        poller = asyncio.create_task(poll_webhook_inbox())
    try:
        yield
    finally:
        if poller:
            poller.cancel()
            with suppress(asyncio.CancelledError):
                await poller


class HPPInput(BaseModel):
    item_id: int = Field(..., gt=0)
    model_id: int = Field(default=0, ge=0)
    sku_code: str = ""
    product_name: str = Field(..., min_length=1, max_length=255)
    hpp_idr: float = Field(..., ge=0, allow_inf_nan=False)
    zero_hpp_confirmed: bool = False
    selling_price_idr: float = Field(default=0.0, ge=0)
    boost_priority: int = 0
    boost_enabled: bool = True

    @model_validator(mode="after")
    def validate_zero_cost(self):
        if self.zero_hpp_confirmed and self.hpp_idr != 0:
            raise ValueError("Konfirmasi biaya nol hanya berlaku untuk HPP 0.")
        return self


class BatchCSVPublishInput(BaseModel):
    csv_text: str = ""
    csv_path: str = ""


class PublishReconciliationInput(BaseModel):
    item_id: int = Field(gt=0)


class VoucherReconciliationInput(BaseModel):
    voucher_code: str = Field(min_length=1, max_length=64)
    confirmed_status: Literal["active", "inactive"]
    voucher_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_active_id(self):
        if (self.confirmed_status == "active") != (self.voucher_id is not None):
            raise ValueError("Sertakan voucher_id hanya jika voucher terkonfirmasi aktif.")
        return self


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

    @app.get("/ready", tags=["System"])
    async def readiness(
        cfg: Settings = Depends(get_settings),
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, str]:
        try:
            oldest = await session.scalar(select(func.min(WebhookEvent.received_at)).where(
                WebhookEvent.processed.is_(False)
            ))
            if oldest is not None:
                age = utcnow().replace(tzinfo=None) - oldest.replace(tzinfo=None)
                if age > timedelta(minutes=15):
                    raise HTTPException(status_code=503, detail="Webhook backlog exceeds 15 minutes")
            if cfg.use_redis_queue:
                from redis.asyncio import Redis

                async with Redis.from_url(
                    cfg.redis_url, socket_connect_timeout=2, socket_timeout=2
                ) as redis:
                    if not await redis.exists("alwaystous:worker:heartbeat"):
                        raise HTTPException(status_code=503, detail="Worker heartbeat unavailable")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Readiness check failed") from exc
        return {"status": "ready"}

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
                "zero_hpp_confirmed": r.zero_hpp_confirmed,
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
            zero_hpp_confirmed=body.zero_hpp_confirmed,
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
        summary = await get_profit_summary(
            session, shop_id=cfg.shopee_shop_id, days=days,
            require_completed=cfg.profit_require_completed,
        )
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
                "promo_status": ev.promo_run.status if ev.promo_run else None,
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

    @app.get("/api/promo/runs", dependencies=[Depends(require_admin_api_key)])
    async def list_promo_runs(
        cfg: Settings = Depends(get_settings), session: AsyncSession = Depends(get_db_session),
    ) -> list[dict[str, Any]]:
        runs = (await session.scalars(select(PromoRun).where(
            PromoRun.shop_id == cfg.shopee_shop_id,
        ).order_by(PromoRun.id.desc()).limit(100))).all()
        return [
            {"id": run.id, "status": run.status, "voucher_code": run.voucher_code,
             "voucher_id": run.voucher_id, "ends_at": run.ends_at}
            for run in runs
        ]

    @app.post("/api/promo/runs/{promo_run_id}/reconcile", dependencies=[Depends(require_admin_api_key)])
    async def resolve_promo(
        promo_run_id: int, body: VoucherReconciliationInput,
        cfg: Settings = Depends(get_settings), session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, str]:
        state = await reconcile_voucher(
            session, promo_run_id=promo_run_id, shop_id=cfg.shopee_shop_id,
            voucher_code=body.voucher_code, voucher_id=body.voucher_id,
        )
        if state is None:
            raise HTTPException(status_code=409, detail="Promo belum dapat direkonsiliasi.")
        return {"status": state}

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

    @app.get("/api/products/publications", dependencies=[Depends(require_admin_api_key)])
    async def list_unresolved_publications(
        cfg: Settings = Depends(get_settings), session: AsyncSession = Depends(get_db_session),
    ) -> list[dict[str, Any]]:
        attempts = (await session.scalars(select(ProductPublishAttempt).where(
            ProductPublishAttempt.shop_id == cfg.shopee_shop_id,
            ProductPublishAttempt.status != "complete",
        ).order_by(ProductPublishAttempt.updated_at.desc()).limit(100))).all()
        return [
            {"publication_key": item.publication_key, "status": item.status, "item_id": item.item_id,
             "item_name": item.item_name, "item_sku": item.item_sku, "updated_at": item.updated_at}
            for item in attempts
        ]

    @app.post("/api/products/publications/{publication_key}/reconcile",
              dependencies=[Depends(require_admin_api_key)])
    async def resolve_publication(
        publication_key: str, body: PublishReconciliationInput,
        cfg: Settings = Depends(get_settings), session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, str]:
        client = ShopeeClient(cfg)
        try:
            state = await reconcile_publication(
                session, cfg, client, TokenManager(cfg, client), publication_key, body.item_id,
            )
            return {"status": state}
        except ProductPublishValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (ShopeeAPIError, TokenNotFoundError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await client.aclose()

    return app


app = create_app()
