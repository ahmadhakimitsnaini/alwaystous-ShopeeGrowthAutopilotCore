"""Router OAuth callback dan Shopee Push Webhook (< 3 detik SLA)."""

from __future__ import annotations

import json
import logging
from hashlib import sha256
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.security import require_admin_api_key, verify_webhook_signature
from app.core.shopee_client import ShopeeAPIError, ShopeeClient
from app.core.token_manager import TokenManager
from app.db.models import WebhookEvent
from app.db.session import get_db_session

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_WEBHOOK_BYTES = 256 * 1024


async def dispatch_webhook_event(event_id: int, payload: dict[str, Any]) -> None:
    """Jalankan pemrosesan webhook secara asinkron di luar request HTTP."""
    from app.modules.webhook_processor import process_webhook_event

    await process_webhook_event(event_id)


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
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload too large")
        body.extend(chunk)
    raw_body = bytes(body)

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
        logger.warning("Webhook ditolak: signature tidak valid, bytes=%d.", len(raw_body))
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("data", {}), (dict, type(None))):
            raise ValueError("Payload webhook harus berbentuk objek.")
        code = int(payload["code"])
        shop_id = int(payload["shop_id"]) if payload.get("shop_id") is not None else None
        timestamp = int(payload["timestamp"]) if payload.get("timestamp") is not None else None
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    # Code 0 adalah ping verifikasi callback_url dari Shopee Console -> langsung balas 200 kosong
    if code == 0:
        logger.info("Shopee Push verification ping (code=0) berhasil diverifikasi.")
        return Response(status_code=200)

    delivery_key = sha256(canonical.encode("utf-8")).hexdigest()
    event = WebhookEvent(
        code=code,
        shop_id=shop_id,
        event_timestamp=timestamp,
        payload=payload,
        processed=False,
        delivery_key=delivery_key,
    )
    session.add(event)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if await session.scalar(select(WebhookEvent.id).where(
            WebhookEvent.delivery_key == delivery_key
        )) is None:
            raise
        return Response(status_code=200)

    if not settings.use_redis_queue:
        await session.refresh(event)
        background_tasks.add_task(dispatch_webhook_event, event.id, payload)

    return Response(status_code=200)
