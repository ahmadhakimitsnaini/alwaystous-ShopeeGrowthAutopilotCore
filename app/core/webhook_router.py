"""Router OAuth callback dan Shopee Push Webhook (< 3 detik SLA)."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.security import require_admin_api_key, verify_webhook_signature
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import WebhookEvent
from app.db.session import get_db_session

logger = logging.getLogger(__name__)
router = APIRouter()


async def dispatch_webhook_event(event_id: int, payload: dict[str, Any]) -> None:
    """Jalankan pemrosesan webhook secara asinkron di luar request HTTP."""
    from app.modules.webhook_processor import process_webhook_event

    await process_webhook_event(event_id=event_id, payload=payload)


@router.get(
    "/oauth/authorize-url",
    tags=["OAuth"],
    dependencies=[Depends(require_admin_api_key)],
)
async def get_authorize_url(
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Hasilkan tautan otorisasi toko Shopee (OAuth 2.0 step 1)."""
    if not settings.shopee_partner_id or not settings.shopee_partner_key:
        raise HTTPException(
            status_code=400,
            detail="SHOPEE_PARTNER_ID dan SHOPEE_PARTNER_KEY belum dikonfigurasi di .env",
        )
    client = ShopeeClient(settings)
    try:
        url = client.build_auth_partner_url()
        return {"authorize_url": url}
    finally:
        await client.aclose()


@router.get("/oauth/callback", tags=["OAuth"])
async def oauth_callback(
    code: str = Query(..., description="Authorization code dari Shopee"),
    shop_id: int = Query(..., description="Shop ID yang diotorisasi"),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Terima callback OAuth Shopee dan simpan token secara terenkripsi."""
    client = ShopeeClient(settings)
    try:
        manager = TokenManager(settings=settings, client=client)
        cred = await manager.exchange_code(session=session, code=code, shop_id=shop_id)
        return {
            "status": "authorized",
            "shop_id": cred.shop_id,
            "access_token_expires_at": cred.access_token_expires_at.isoformat(),
        }
    except ShopeeAPIError as exc:
        logger.exception("Gagal menukar OAuth code untuk shop_id=%s", shop_id)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        await client.aclose()


@router.post("/webhooks/shopee", tags=["Webhook"], status_code=200)
async def receive_shopee_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None, alias="Authorization"),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Terima Shopee Push Notification, verifikasi HMAC-SHA256, lalu proses di background.

    Wajib membalas HTTP 200 OK dengan body kosong dalam < 3 detik sesuai SLA Shopee Open Platform.
    """
    raw_body = await request.body()
    logger.info(
        "Webhook masuk: url=%s bytes=%d has_auth=%s",
        request.url,
        len(raw_body),
        bool(authorization),
    )

    # Gunakan PUBLIC_BASE_URL + path jika berada di balik reverse proxy / tunnel,
    # atau fallback ke str(request.url) saat pengujian langsung.
    candidate_urls = [settings.webhook_callback_url, str(request.url)]
    signature_valid = any(
        verify_webhook_signature(
            callback_url=url,
            raw_body=raw_body,
            received_authorization=authorization,
            partner_key=settings.effective_push_partner_key,
        )
        for url in candidate_urls
    )
    if not signature_valid:
        if settings.debug:
            logger.warning(
                "Webhook ditolak (debug): auth_len=%d auth_prefix=%s body=%s",
                len(authorization or ""),
                (authorization or "")[:16],
                raw_body.decode("utf-8", errors="replace")[:300],
            )
        else:
            logger.warning("Webhook ditolak: signature Authorization tidak valid.")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    code = int(payload.get("code", -1))
    # Code 0 adalah ping verifikasi callback_url dari Shopee Console -> langsung balas 200 kosong
    if code == 0:
        logger.info("Shopee Push verification ping (code=0) berhasil diverifikasi.")
        return Response(status_code=200)

    event = WebhookEvent(
        code=code,
        shop_id=payload.get("shop_id"),
        event_timestamp=payload.get("timestamp"),
        payload=payload,
        processed=False,
    )
    session.add(event)
    await session.commit()
    await session.refresh(event)

    # Delegasikan ke Redis ARQ jika aktif, jika tidak pakai FastAPI BackgroundTasks
    if settings.use_redis_queue:
        try:
            from arq import create_pool
            from arq.connections import RedisSettings

            pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            await pool.enqueue_job("task_process_webhook", event.id, payload)
            await pool.aclose()
        except Exception:
            logger.exception("Gagal enqueue ke Redis ARQ, fallback ke BackgroundTasks.")
            background_tasks.add_task(dispatch_webhook_event, event.id, payload)
    else:
        background_tasks.add_task(dispatch_webhook_event, event.id, payload)

    return Response(status_code=200)
